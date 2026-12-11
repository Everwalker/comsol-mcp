"""Local administrator TCB for one *new* Windows SCM/private-tree namespace.

Not imported by the MCP runtime. JSON is installation intent, never a T037,
profile, child, resume or native-issuer capability. The original in-process
installer and its retained SDK handles/journal are required for restoration.
There is deliberately no process-spawn or privilege-enabling API.  The only
start/stop surface is the W30 bounded service lifecycle in the private
_windows_bootstrap_service_lifecycle module: it is reachable only through the
original in-process owner that installed the pair, requires both exact approved
plan digests plus the complete static install-tree/ACL/identity comparison
immediately before any start, opens query-plus-start or query-plus-stop service
handles per operation, refuses every STOP until the exact original runtime
resource owner proves that service's private desktop/Job children quiescent,
retains the ORIGINAL process HANDLE of each started service so its actual
termination is proven (an SCM stopped report alone never claims a stop), never
retries an ambiguous start or stop, and adds no SCM right to any installed
service security descriptor.

Input is an approved, already offline-materialized normal CPython prefix
(pip --no-index runs in the separate packaging step), JDK and bundle inventory.
This module copies bytes, not archives or executable installation scripts.
"""
from __future__ import annotations

import ctypes as C
from dataclasses import dataclass, replace
import hashlib
import io
from itertools import chain
import json
import ntpath
import os
import re
import struct
import subprocess
import threading
import time
import zipfile

SCHEMA = "comsol-mcp.windows-initial-host-bootstrap/1"
SCHEMA_V2 = "comsol-mcp.windows-initial-host-bootstrap/2"
SCHEMA_V3 = "comsol-mcp.windows-initial-host-bootstrap/3"
MAX_PLAN = 2 * 1024 * 1024
MAX_FILES = 8192
MAX_FILE = 2 * 1024**3
MAX_BOOTSTRAP_REQUEST = 2 * 1024**2
MAX_TOTAL = 8 * 1024**3
MAX_ARCHIVE = 256 * 1024**2
MAX_SD = 65536
MAX_SCM_BUFFER = 8192
# Owned nodes are snapshotted in chunks this size, so one pin close records chunk
# references and one changed handle slot re-draws a single chunk.
NODE_BINDING_CHUNK = 64
SY = "S-1-5-18"
BA = "S-1-5-32-544"
# The ControlDaemon's ``--home`` is exactly this installer-owned directory (see
# service_argv), so the only unlisted children this owner can ever observe there
# are the product of a real owned service run.  These four closed names are the
# ONLY ones a restore may clean; everything else under service-state -- a
# directory, a SQLite -wal/-shm sidecar, control.json, an .scm-endpoint stage
# file, a log, any other or foreign name -- stays preserved and refuses.
_DAEMON_HOME_RELATIVE = "service-state"
_DAEMON_HOME_CLEANUP_FILES = frozenset({
    "control.lock", "docs_index.sqlite3",
    "control-daemon-identity.json", "control_daemon_identity.json"})
# A configured client may have only read-only rights on an artifact.
_DAEMON_HOME_READ_ONLY_CEILING = 0x1200A9
PRIVILEGES = ("SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege",
              "SeIncreaseQuotaPrivilege", "SeChangeNotifyPrivilege")
SDK_SOURCES = (
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-createservicew",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-changeserviceconfig2w",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/ns-winsvc-service_required_privileges_infow",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/ns-winsvc-service_sid_info",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-queryserviceobjectsecurity",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-closeservicehandle",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-deleteservice",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-enumdependentservicesw",
    "https://learn.microsoft.com/en-us/windows/win32/api/winsvc/ns-winsvc-service_failure_actionsw",
    "https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_disposition_info",
    "https://learn.microsoft.com/en-us/windows/win32/api/aclapi/nf-aclapi-setsecurityinfo",
    "https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createdirectoryw",
    "https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-setfileinformationbyhandle",
    "https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew",
    "https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-getfileinformationbyhandleex",
    "https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_id_info",
    "https://learn.microsoft.com/en-us/windows/win32/api/fileapi/ns-fileapi-by_handle_file_information",
)
_SEAL = object()
_TEST_SEAL = object()
_retained = []
_lock = threading.RLock()
DWORD = C.c_uint32
BOOL = C.c_int32
HANDLE = C.c_void_p

# Live W25 evidence (instrumented_fixed_lifecycle.json): SCM name removal completes
# asynchronously after DeleteService and can remain openable briefly after the last
# original handle close.  The one-shot restore therefore observes this bounded
# window instead of trusting a single post-delete lookup.  Wait/clock hooks are
# module-private so tests replace the passage of time without touching the guards.
SERVICE_DELETE_OBSERVATION_LIMIT_S = 10.0
SERVICE_DELETE_POLL_INTERVAL_S = 0.25


def _service_delete_clock():
    return time.monotonic()


def _service_delete_wait(seconds):
    time.sleep(seconds)


class BootstrapError(RuntimeError):
    def __init__(self, code, message, *, owner=None):
        super().__init__(message)
        self.code, self.owner = code, owner


class KnownSdkFailure(BootstrapError):
    def __init__(self, function, error):
        super().__init__("SDK_KNOWN_FAILURE", f"{function} failed: Win32 {error}")
        self.function, self.winerror = function, error


def fail(code, message):
    raise BootstrapError(code, message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _fields(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        fail("PLAN_SCHEMA", "closed fields required")


def _hex(value):
    if type(value) is not str or not re.fullmatch("[0-9a-f]{64}", value):
        fail("PLAN_HASH", "lowercase SHA-256 required")
    return value


def _part(value):
    if (not value or value in {".", ".."} or value[-1] in " ."
            or any(ord(c) < 32 or c in '<>:"/\\|?*~' for c in value)
            or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", value)):
        fail("PLAN_PATH", "noncanonical or reserved Windows path component")


def _absolute(value):
    if type(value) is not str or len(value) > 220 or not re.match(r"^[A-Z]:\\", value):
        fail("PLAN_PATH", "bounded local absolute drive path required")
    parts = value[3:].split("\\")
    if not parts:
        fail("PLAN_PATH", "a drive root cannot be the namespace")
    for part in parts:
        _part(part)
    if ntpath.normpath(value) != value:
        fail("PLAN_PATH", "canonical Windows path required")
    return value


def _relative(value):
    if type(value) is not str or len(value) > 200 or "\\" in value:
        fail("PLAN_PATH", "bounded slash-separated relative inventory path required")
    parts = value.split("/")
    for part in parts:
        _part(part)
    if len(parts) > 20:
        fail("PLAN_PATH", "inventory depth exceeds bound")
    return value


def _within(left, right):
    return left.casefold() == right.casefold() or left.casefold().startswith(right.casefold() + "\\")


@dataclass(frozen=True)
class FileIntent:
    path: str
    size: int
    sha256: str
    role: str


@dataclass(frozen=True)
class BootstrapIntent:
    """Immutable intent only; constructed data is not an installer owner."""
    prefix: str
    source_root: str
    service_name: str
    files: tuple[FileIntent, ...]
    materials: tuple[tuple[str, str], ...]
    argv: tuple[str, ...]
    command_line: str
    sha256: str
    schema: str = SCHEMA
    original_raw: bytes = b""
    provisioning: bytes = b""
    prepared_launch: object = None
    bootstrap_request: str | None = None
    bootstrap_request_relative: str | None = None
    bootstrap_request_sha256: str | None = None
    bootstrap_request_size: int | None = None

    @property
    def directories(self):
        answer = {"", "profiles", "service-state"}
        for item in self.files:
            parts = item.path.split("/")[:-1]
            answer.update("/".join(parts[:n]) for n in range(1, len(parts) + 1))
        if self.prepared_launch is not None:
            answer.update(self.prepared_launch.directories)
        return tuple(sorted(answer, key=lambda p: (p.count("/"), len(p), p)))

    def destination(self, relative):
        return self.prefix if not relative else ntpath.join(self.prefix, *relative.split("/"))


def _bootstrap_request(prefix, value):
    """Absolute Bootstrap request path, or None when the plan binds none.

    Only ``profiles`` and ``service-state`` are accepted: those are the two
    protected trees the installer owns, and the SCM request reader
    (``_windows_t037_bootstrap.read_private_bootstrap``) needs an absolute
    canonical path inside one of them.
    """
    if value is None:
        return None
    _relative(value)
    if value.split("/")[0] not in {"profiles", "service-state"}:
        fail("PLAN_PATH", "Bootstrap request must sit directly under profiles or service-state")
    path = ntpath.join(prefix, *value.split("/"))
    if len(path) > 240:
        fail("PLAN_PATH", "Bootstrap request path exceeds the installed prefix length bound")
    return path


### W30 pre-birth admission barrier plan pins.
# The pinned binPath switch that selects the barrier-aware start path in BOTH
# installed services.  It appears in a Bootstrap plan only when that plan's
# provisioning recipe carries the broker section, and the materialization then
# declares this exact flag in the pinned broker-profile admission block.  The
# protocol identity and the flag-shape pattern belong to
# _windows_bootstrap_service_quiescence; the lifecycle and the fence verify
# this flag against the pinned AND live SCM binPath of each service, so the
# declaration can never stand in for the installed launch command.
ADMISSION_BARRIER_FLAG = "--windows-scm-admission-barrier"
# The installed owned object holding the barrier consumer's bytes.  A
# broker-enabled plan must carry exactly this approved inventory FileIntent,
# materialize it as a byte-pinned install-tree node, and keep it out of the
# runtime-mutable class; naming any other or runtime-writable object as the
# barrier consumer is refused by the lifecycle's pinned-source check.
BARRIER_SOURCE_RELATIVE = (
    "python312/tools/Lib/site-packages/comsol_mcp/_windows_service_admission.py")


def service_argv(prefix, name, *, version=1, bootstrap_request=None, admission_barrier=False):
    if admission_barrier and version not in {2, 3}:
        fail("PLAN_SCHEMA", "only a broker-enabled version 2/3 Bootstrap argv may carry the admission barrier flag")
    if bootstrap_request is not None and version != 3:
        fail("PLAN_SCHEMA", "only the version 3 Bootstrap argv may bind a Bootstrap request")
    if version in {2, 3}:
        argv = [ntpath.join(prefix, "python312", "tools", "python.exe"), "-B", "-I",
                "-m", "comsol_mcp._control_daemon", "--home",
                ntpath.join(prefix, "service-state"), "--windows-scm-service-name", name,
                "--windows-t037-profile", ntpath.join(prefix, "profiles", "trusted-profile.json"),
                "--host-provider-config", ntpath.join(prefix, "profiles", "host-provider.json"),
                "--memory-resource-config", ntpath.join(prefix, "profiles", "memory-resource.json"),
                "--disk-resource-config", ntpath.join(prefix, "profiles", "disk-resource.json")]
        if bootstrap_request is not None:
            argv += ["--windows-scm-bootstrap-request", _bootstrap_request(prefix, bootstrap_request)]
        if admission_barrier:
            argv += [ADMISSION_BARRIER_FLAG]
        return tuple(argv)
    if version != 1:
        fail("PLAN_SCHEMA", "unsupported Bootstrap argv version")
    return (ntpath.join(prefix, "python312", "tools", "python.exe"), "-B", "-I",
            "-m", "comsol_mcp._control_daemon", "--home",
            ntpath.join(prefix, "service-state"), "--windows-t037-profile",
            ntpath.join(prefix, "profiles", "trusted-profile.json"),
            "--windows-scm-service-name", name)


def parse_plan(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_PLAN:
        fail("PLAN_BYTES", "bounded UTF-8 JSON bytes required")

    def pairs(items):
        result = {}
        for k, v in items:
            if k in result:
                fail("PLAN_DUPLICATE", "duplicate JSON field")
            result[k] = v
        return result

    try:
        doc = json.loads(raw, object_pairs_hook=pairs,
                         parse_constant=lambda _: fail("PLAN_JSON", "nonfinite JSON"))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise BootstrapError("PLAN_JSON", "invalid bounded JSON") from exc
    version = (3 if type(doc) is dict and doc.get("schema") == SCHEMA_V3 else
               2 if type(doc) is dict and doc.get("schema") == SCHEMA_V2 else 1)
    # ``bootstrap_request`` is the only optional plan field, and only in V3.
    # A barrier-enabled primary must bind an immutable path and digest object;
    # the historical path-only spelling remains limited to non-barrier plans.
    has_request = version == 3 and "bootstrap_request" in doc
    _fields(doc, {"schema", "prefix", "source_root", "service_name", "files",
                  "materials", "runtime_layout", "service_argv", "quoted_command_line"}
            | ({"provisioning"} if version in {2, 3} else set())
            | ({"prepared_launch"} if version == 3 else set())
            | ({"bootstrap_request"} if has_request else set()))
    if doc["schema"] not in {SCHEMA, SCHEMA_V2, SCHEMA_V3} or doc["runtime_layout"] != "CPYTHON312_NORMAL_OFFLINE_MATERIALIZED":
        fail("PLAN_SCHEMA", "only the initial normal-CPython materialized layout is supported")
    name = doc["service_name"]
    if type(name) is not str or not re.fullmatch(r"ComsolMCP_[A-Za-z0-9_-]{1,60}", name):
        fail("PLAN_SERVICE", "one explicit new ComsolMCP service namespace required")
    prefix, source = _absolute(doc["prefix"]), _absolute(doc["source_root"])
    if (ntpath.basename(prefix) != name or _within(source, prefix) or _within(prefix, source)):
        fail("PLAN_NAMESPACE", "new prefix must match the service and be disjoint from its source")
    provisioning = doc.get("provisioning")
    admission_barrier = (version in {2, 3} and type(provisioning) is dict
                         and "broker" in provisioning)
    request_relative = request_sha256 = request_size = None
    if has_request:
        request_document = doc["bootstrap_request"]
        if admission_barrier:
            _fields(request_document, {"path", "sha256"})
            request_relative = _relative(request_document["path"])
            request_sha256 = _hex(request_document["sha256"])
            if request_relative.split("/")[0] != "profiles":
                fail("PLAN_BOOTSTRAP_REQUEST", "a barrier-bound request must live in the protected profiles tree")
        else:
            if type(request_document) is not str:
                fail("PLAN_SCHEMA", "a non-barrier Bootstrap request retains the V3 relative-path spelling")
            request_relative = _relative(request_document)
    _fields(doc["materials"], {"python_nupkg_sha256", "bundle_sha256", "jdk_inventory_sha256"})
    materials = {k: _hex(v) for k, v in doc["materials"].items()}
    rows = doc["files"]
    if type(rows) is not list or not 6 <= len(rows) <= MAX_FILES:
        fail("PLAN_INVENTORY", "finite runtime/JDK/material inventory required")
    files, names, total = [], set(), 0
    for row in rows:
        _fields(row, {"path", "size", "sha256", "role"})
        p = _relative(row["path"])
        allowed_roots = {"python312", "jdk11", "offline", "materials"}
        if version == 1 or (admission_barrier and request_relative is not None):
            allowed_roots.add("profiles")
        if (p.casefold() in names or ntpath.basename(p).casefold() == "pyvenv.cfg"
                # V1 materializes its own approved inventory, so a companion
                # configuration may be a pinned profiles/ row.  V2/V3 own that
                # subtree through configuration materialization, except for the
                # one explicit V3 admission-barrier request object.
                or p.split("/")[0] not in allowed_roots
                or (p.split("/")[0] == "profiles" and version != 1
                    and (not admission_barrier or p != request_relative))
                or len(ntpath.join(prefix, *p.split("/"))) > 240):
            fail("PLAN_INVENTORY", "duplicate, venv, out-of-root or overlong inventory entry")
        if type(row["size"]) is not int or not 0 <= row["size"] <= MAX_FILE:
            fail("PLAN_INVENTORY", "positive bounded file size required")
        if row["role"] not in {"python", "runtime", "jdk", "python_archive", "bundle_archive"}:
            fail("PLAN_INVENTORY", "unsupported material role")
        sha256 = _hex(row["sha256"])
        if row["size"] == 0 and (row["role"] != "runtime"
                or not p.startswith("python312/tools/Lib/")
                or p.casefold().endswith((".exe", ".dll", ".pyd", ".jar", ".class"))
                or sha256 != digest(b"")):
            fail("PLAN_INVENTORY", "empty files require exact normal Python Lib runtime data")
        if (row["role"] == "jdk") != p.startswith("jdk11/"):
            fail("PLAN_INVENTORY", "JDK role must match its exact subtree")
        names.add(p.casefold())
        total += row["size"]
        files.append(FileIntent(p, row["size"], sha256, row["role"]))
    if total > MAX_TOTAL:
        fail("PLAN_INVENTORY", "total install bytes exceed bound")
    for p in names:
        if any("/".join(p.split("/")[:n]) in names for n in range(1, len(p.split("/")))):
            fail("PLAN_COLLISION", "file/directory inventory collision")
    by_path = {x.path: x for x in files}
    required = {"python312/tools/python.exe", "python312/tools/python312.dll",
                "python312/tools/Lib/site-packages/comsol_mcp/_control_daemon.py",
                "jdk11/bin/java.exe", "materials/python.nupkg", "materials/offline.zip"}
    if not required <= by_path.keys():
        fail("PLAN_INVENTORY", "normal Python, installed MCP, JDK and original archives are required")
    if any(by_path[p].size == 0 for p in required):
        fail("PLAN_INVENTORY", "required entrypoints and archives must be nonempty")
    for p, role in (("python312/tools/python.exe", "python"), ("materials/python.nupkg", "python_archive"),
                    ("materials/offline.zip", "bundle_archive")):
        if by_path[p].role != role:
            fail("PLAN_INVENTORY", "material role binding mismatch")
    if (by_path["materials/python.nupkg"].sha256 != materials["python_nupkg_sha256"]
            or by_path["materials/offline.zip"].sha256 != materials["bundle_sha256"]):
        fail("PLAN_HASH", "archive hashes do not bind the approved inventory")
    jdk = [{"path": f.path[len("jdk11/"):], "size": f.size, "sha256": f.sha256}
           for f in files if f.role == "jdk"]
    if digest(canonical(sorted(jdk, key=lambda r: r["path"]))) != materials["jdk_inventory_sha256"]:
        fail("PLAN_HASH", "JDK inventory digest mismatch")
    if request_sha256 is not None:
        request_rows = [item for item in files if item.path == request_relative]
        if (len(request_rows) != 1 or request_rows[0].role != "runtime"
                or not 1 <= request_rows[0].size <= MAX_BOOTSTRAP_REQUEST
                or request_rows[0].sha256 != request_sha256):
            fail("PLAN_BOOTSTRAP_REQUEST",
                 "the V3 request path and digest must match exactly one bounded, nonempty runtime inventory row")
        request_size = request_rows[0].size
        from . import _windows_scm_config_materialization as config_materialization
        reserved_request_paths = set(map(str, config_materialization.CONFIG_PATHS))
        reserved_request_paths.add(str(config_materialization.BROKER_CONFIG_PATH))
        if request_relative in reserved_request_paths:
            fail("PLAN_BOOTSTRAP_REQUEST", "the request may not replace a generated configuration object")
    # A broker-enabled plan binds the admission barrier into BOTH service launch
    # commands, so the primary argv carries the pinned flag; a plan without the
    # broker section keeps its exact historical argv.  The presence test is
    # shape-only here: validate_recipe below parses the broker section closed.
    argv = service_argv(prefix, name, version=version, bootstrap_request=request_relative,
                        admission_barrier=admission_barrier)
    command_line = subprocess.list2cmdline(argv)  # formatting only: never executed
    if doc["service_argv"] != list(argv) or doc["quoted_command_line"] != command_line:
        fail("PLAN_COMMAND", "exact original argv array and Windows quoted command line required")
    prepared_launch = None
    if version in {2, 3}:
        from ._windows_scm_config_materialization import validate_recipe
        validate_recipe(doc["provisioning"], prefix=prefix, service_name=name, files=files, argv=argv,
                        prepared_launch_required=version == 3)
    if version == 3:
        from ._windows_worker_bootstrap import validate_recipe as validate_prepared_launch
        prepared_launch = validate_prepared_launch(doc["prepared_launch"], prefix=prefix,
                                                  source_root=source, files=files)
    return BootstrapIntent(prefix, source, name, tuple(sorted(files, key=lambda f: f.path)),
                           tuple(sorted(materials.items())), argv, command_line,
                          digest(raw) if version in {2, 3} else digest(canonical(doc)),
                          doc["schema"], raw if version in {2, 3} else b"",
                          canonical(doc["provisioning"]) if version in {2, 3} else b"",
                          prepared_launch, _bootstrap_request(prefix, request_relative),
                          request_relative, request_sha256, request_size)


def _sid(raw, offset=0):
    if not 0 <= offset <= len(raw) - 8 or raw[offset] != 1 or raw[offset + 1] > 15:
        fail("SD_BOUNDS", "invalid bounded SID")
    end = offset + 8 + 4 * raw[offset + 1]
    if end > len(raw):
        fail("SD_BOUNDS", "SID exceeds buffer")
    nums = [str(int.from_bytes(raw[offset + 2:offset + 8], "big"))]
    nums += [str(v) for v in struct.unpack("<" + "I" * raw[offset + 1], raw[offset + 8:end])]
    return "S-1-" + "-".join(nums), end


def _sid_bytes(text):
    parts = text.split("-")
    if len(parts) < 3 or parts[:2] != ["S", "1"] or len(parts) > 18:
        fail("SD_SID", "invalid SID text")
    values = [int(x) for x in parts[2:]]
    return bytes((1, len(values) - 1)) + values[0].to_bytes(6, "big") + b"".join(
        n.to_bytes(4, "little") for n in values[1:])


def decode_sd(raw, *, allow_null_group=False):
    """Bounded self-relative SD/standard ACE parser; raw bytes remain primary."""
    if type(raw) is not bytes or not 20 <= len(raw) <= MAX_SD:
        fail("SD_BOUNDS", "bounded serialized SD required")
    revision, _, control, owner, group, sacl, dacl = struct.unpack_from("<BBHIIII", raw)
    if revision != 1 or not control & 0x8000 or not control & 4 or not dacl or sacl:
        fail("SD_SHAPE", "self-relative owner/group/non-null DACL without SACL required")
    if any(n < 20 or n >= len(raw) for n in (owner, dacl)) or (
            group == 0 and not allow_null_group) or (group and (group < 20 or group >= len(raw))):
        fail("SD_BOUNDS", "SD offset outside serialized bytes")
    owner_sid, _ = _sid(raw, owner)
    group_sid = _sid(raw, group)[0] if group else None
    if dacl + 8 > len(raw):
        fail("SD_BOUNDS", "ACL header outside SD")
    rev, _, size, count, _ = struct.unpack_from("<BBHHH", raw, dacl)
    if rev not in (2, 4) or not 8 <= size <= len(raw) - dacl or count > 128:
        fail("SD_BOUNDS", "bounded ACL required")
    cursor, aces = dacl + 8, []
    for _ in range(count):
        if cursor + 8 > dacl + size:
            fail("SD_BOUNDS", "ACE header outside ACL")
        kind, flags, length, mask = struct.unpack_from("<BBHI", raw, cursor)
        if kind not in (0, 1) or length < 16 or cursor + length > dacl + size:
            fail("SD_SHAPE", "only bounded standard allow/deny ACEs supported")
        sid, end = _sid(raw, cursor + 8)
        if end != cursor + length:
            fail("SD_SHAPE", "unexpected ACE trailing bytes")
        aces.append((kind, flags, mask, sid))
        cursor += length
    if cursor != dacl + size:
        fail("SD_SHAPE", "unexpected ACL trailing bytes")
    return {"owner": owner_sid, "group": group_sid, "control": control,
            "aces": tuple(aces), "offsets": (owner, group, dacl)}


def check_security(raw, *, directory=False, service=False, service_sid=None, parent=False):
    sd = decode_sd(raw)
    if sd["owner"] not in {SY, BA}:
        fail("SD_OWNER", "SYSTEM/Administrators TCB owner required; no privilege is acquired here")
    if parent:
        # Inherit-only ACEs do not authorize parent mutation. Unknown/object
        # ACEs are rejected by decode_sd rather than guessed safe.
        write = 0x10000000 | 0x40000000 | 0x000D0156
        for kind, flags, mask, sid in sd["aces"]:
            if kind == 0 and not flags & 8 and sid not in {SY, BA} and mask & write:
                fail("PARENT_WRITABLE", "parent is writable outside the administrator TCB")
        return
    if sd["owner"] != SY or sd["group"] != BA or (not service and not sd["control"] & 0x1000):
        fail("SD_POLICY", "SYSTEM-owned protected code/config security required")
    flags, full = (0 if service or not directory else 3), (0xF01FF if service else 0x1F01FF)
    expected = {(0, flags, full, SY), (0, flags, full, BA)}
    if service_sid is not None:
        if not re.fullmatch(r"S-1-5-80-(\d+-){4}\d+", service_sid):
            fail("SERVICE_SID", "actual LookupAccountName service SID namespace required")
        # Service-object access bits differ from file access bits: grant the
        # restricted daemon only READ_CONTROL, QUERY_CONFIG and QUERY_STATUS.
        # In particular it cannot change, start or stop the companion service.
        expected.add((0, flags, 0x20005 if service else 0x1200A9, service_sid))
    if len(sd["aces"]) != len(expected) or set(sd["aces"]) != expected:
        fail("SD_POLICY", "exact TCB control and optional least-privilege service SID DACL required")


def _zip_inventory(raw):
    if not 0 < len(raw) <= MAX_ARCHIVE:
        fail("MATERIAL_ARCHIVE", "archive bytes exceed bound")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
        seen, total = set(), 0
        rows = archive.infolist()
        if len(rows) > MAX_FILES:
            fail("MATERIAL_ARCHIVE", "archive entry count exceeds bound")
        for row in rows:
            name = row.filename.rstrip("/")
            _relative(name)
            if name.casefold() in seen or row.flag_bits & 1 or (row.external_attr >> 16) & 0o170000 == 0o120000:
                fail("MATERIAL_ARCHIVE", "archive duplicate, encryption or symlink")
            seen.add(name.casefold())
            total += row.file_size
            if row.file_size > MAX_FILE or total > MAX_TOTAL:
                fail("MATERIAL_ARCHIVE", "archive expansion exceeds finite budget")
        return archive
    except (zipfile.BadZipFile, OSError) as exc:
        raise BootstrapError("MATERIAL_ARCHIVE", "invalid approved archive") from exc


def _normal_python_pe(raw):
    """Require AMD64 PE importing python312.dll, not a venv redirector."""
    if len(raw) < 256 or raw[:2] != b"MZ":
        fail("PYTHON_IMAGE", "normal CPython AMD64 PE required")
    pe = struct.unpack_from("<I", raw, 60)[0]
    if pe + 264 > len(raw) or raw[pe:pe + 4] != b"PE\0\0":
        fail("PYTHON_IMAGE", "invalid PE header")
    machine, sections = struct.unpack_from("<HH", raw, pe + 4)
    optional = struct.unpack_from("<H", raw, pe + 20)[0]
    opt = pe + 24
    if machine != 0x8664 or not 1 <= sections <= 96 or optional < 128 or struct.unpack_from("<H", raw, opt)[0] != 0x20B:
        fail("PYTHON_IMAGE", "normal CPython PE32+ AMD64 required")
    table = opt + optional
    if table + sections * 40 > len(raw):
        fail("PYTHON_IMAGE", "section table exceeds image")

    def offset(rva, size):
        for n in range(sections):
            base = table + n * 40
            virtual_size, virtual, raw_size, physical = struct.unpack_from("<IIII", raw, base + 8)
            delta = rva - virtual
            if 0 <= delta and delta + size <= min(virtual_size or raw_size, raw_size):
                if physical + delta + size <= len(raw):
                    return physical + delta
        fail("PYTHON_IMAGE", "PE RVA outside finite raw sections")

    rva, size = struct.unpack_from("<II", raw, opt + 120)
    if not rva or not 20 <= size <= 65536:
        fail("PYTHON_IMAGE", "bounded import descriptors required")
    imports = []
    for n in range(min(size // 20, 256)):
        descriptor = struct.unpack_from("<IIIII", raw, offset(rva + n * 20, 20))
        if not any(descriptor):
            if "python312.dll" not in imports:
                fail("PYTHON_IMAGE", "venv/indirect launcher is not the normal Python DLL importer")
            return
        start = offset(descriptor[3], 1)
        end = raw.find(b"\0", start, min(start + 128, len(raw)))
        if end < 0:
            fail("PYTHON_IMAGE", "unterminated import name")
        imports.append(raw[start:end].decode("ascii").lower())
    fail("PYTHON_IMAGE", "unterminated bounded import table")


def _binding(fn):
    return (getattr(fn, "__self__", None), getattr(fn, "__func__", fn))


# Records an argument slot that held bulk output storage the holder no longer keeps.
_RELEASED_OUTPUT_STORAGE = "RELEASED_OUTPUT_STORAGE"


class _Call:
    """Held before dispatch, including original function, args and output storage."""
    def __init__(self, owner, name, fn, args, mode, outputs=()):
        self.owner, self.name, self.fn, self.args = owner, name, fn, args
        self.mode, self.outputs = mode, outputs
        self.raw_result, self.scalar, self.error = None, None, None
        self.state = "NOT_INVOKED"
        owner.calls.append(self)
        owner._registered_calls.add(self)

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        # Any write, including a caller's direct assignment, routes through the
        # owner so its uncertainty index stays exact without re-scanning.
        self.owner._transition_call(self, value)
        self._state = value

    def run(self):
        if self.state == "SUCCEEDED":
            return self.scalar
        if self.state != "NOT_INVOKED":
            fail("SDK_NO_REPEAT", "unreturned/failed original SDK call cannot be replayed")
        self.state = "INVOKING"
        try:
            self.raw_result = self.fn(*self.args)
            value = getattr(self.raw_result, "value", self.raw_result)
            if value is None and self.mode in {"HANDLE", "LOCALFREE"}:
                value = 0
            if type(value) is not int or not -(1 << 63) <= value < (1 << 64):
                fail("SDK_RETURN", "invalid original SDK scalar")
            if self.mode == "BOOL" and not -(1 << 31) <= value <= 0xFFFFFFFF:
                fail("SDK_RETURN", "invalid BOOL return")
            if self.mode in {"DWORD", "COUNT"} and not 0 <= value <= 0xFFFFFFFF:
                fail("SDK_RETURN", "invalid BOOL/DWORD return")
            if self.mode in {"RESUME_COUNT", "WAIT_RESULT"} and not 0 <= value <= 0xFFFFFFFF:
                fail("SDK_RETURN", "invalid raw installer compiler DWORD")
            self.scalar = value
            success = (value != 0 if self.mode in {"BOOL", "COUNT"} else value == 0
                       if self.mode in {"DWORD", "LOCALFREE"} else
                       value != 0xFFFFFFFF if self.mode == "RESUME_COUNT" else
                       value in {0, 258} if self.mode == "WAIT_RESULT" else
                       value not in {0, -1, (1 << 64) - 1})
            if not success:
                error = self.owner.api.last_error()
                if type(error) is not int or not 0 <= error <= 0xFFFFFFFF:
                    fail("SDK_ERROR", "invalid original GetLastError")
                self.error = value if self.mode in {"DWORD", "RESUME_COUNT", "WAIT_RESULT"} else error
                self.state = "KNOWN_FAILURE"
                raise KnownSdkFailure(self.name, self.error)
            self.state = "SUCCEEDED"
            return value
        except KnownSdkFailure:
            raise
        except BaseException:
            self.state = "UNKNOWN"
            raise

    def release_buffers(self):
        """Forget the declared output storage, but only on a terminal outcome.

        Bulk transient I/O scratch (64 KiB read/write/final path/security
        descriptor/SCM/token buffers) is the only caller that opts in, so a full
        COMSOL-tree install no longer pins one scratch buffer per SDK call. Only the
        objects this call declared as its own output storage are dropped; the
        argument tuple keeps its arity, so the recorded handle/int/byref arguments
        stay inspectable and an emptied slot is marked instead of silently shifted.
        The outcome is already final at SUCCEEDED or KNOWN_FAILURE, and the caller
        still holds its own reference to any storage it has not finished copying out.
        A call that is still INVOKING or UNKNOWN keeps its complete original args and
        outputs, which is the fail-closed record an unresolved native transfer
        requires.
        """
        if self.state not in {"SUCCEEDED", "KNOWN_FAILURE"}:
            return
        declared = self.outputs
        self.args = tuple(_RELEASED_OUTPUT_STORAGE
                          if any(value is output for output in declared) else value
                          for value in self.args)
        self.outputs = ()


class _Handle:
    def __init__(self, owner, opened, closer_name, closer, parent=None, slot=None,
                 result_from_output=False):
        self.owner, self.opened, self.value = owner, opened, None
        self.original_value, self.argument, self.parent = None, None, parent
        self.closer_name, self.closer = closer_name, closer
        self.original_binding, self.slot = _binding(self.closer), slot
        self.result_from_output = result_from_output
        self.close_call, self.closed = None, False
        self.state = "PENDING"
        owner.handles.append(self)
        owner._registered_handles.add(self)
        if parent is not None:
            owner._children_by_parent.setdefault(parent, []).append(self)

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        self.owner._transition_handle(self, value)
        self._state = value

    def adopt(self, value):
        # A slot-delivered result must equal the exact output slot, and the
        # producing call must report success in its documented mode: BOOL
        # non-zero as before, or DWORD zero only for GetSecurityInfo's
        # LocalAlloc descriptor output. No other acquisition gains this route.
        output_success = (self.slot is not None and self.slot.value == value
            and (self.opened.mode == "BOOL" and self.opened.scalar != 0
                 or self.opened.name == "GetSecurityInfo"
                 and self.opened.mode == "DWORD" and self.opened.scalar == 0))
        call_matches = (self.opened.state == "SUCCEEDED" and
            (output_success if self.result_from_output else self.opened.scalar == value))
        if (self.state != "PENDING" or type(value) is not int or not 0 < value < (1 << 64) - 1
                or not call_matches):
            fail("HANDLE_UNKNOWN", "original pending handle transfer is invalid")
        self.original_value = self.value = value
        self.argument = HANDLE(value)
        self.state = "ACQUIRED"
        return self

    def arg(self):
        if (self.state != "ACQUIRED" or self.closed or type(self.value) is not int or self.value != self.original_value
                or self.argument.value != self.original_value
                or (self.slot is not None and self.slot.value != self.original_value)):
            fail("HANDLE_DRIFT", "original SDK handle/storage drifted")
        return self.argument

    def close(self, *, retry_known=False):
        self.owner.check()
        if _binding(self.owner.api.function(self.closer_name)) != self.original_binding:
            fail("CLOSER_DRIFT", "original closer binding changed")
        if self.closed:
            return
        if any(not child.closed for child in self.owner._children_by_parent.get(self, ())):
            fail("CHILD_RETAINED", "parent handle still has an unresolved original child")
        arg = self.arg()
        if self.close_call is not None and self.close_call.state == "KNOWN_FAILURE" and retry_known:
            # A BOOL failure (notably INVALID_HANDLE) does not establish that
            # an original SCM/kernel handle still exists. LocalFree uniquely
            # returns the still-allocated original HLOCAL on documented failure.
            if self.closer_name != "LocalFree" or self.close_call.scalar != self.original_value:
                fail("CLOSE_RETRY_UNPROVEN", "SDK failure does not prove the original resource remains open")
            self.close_call = None
        if self.close_call is None:
            self.close_call = _Call(self.owner, self.closer_name, self.closer, (arg,),
                                    "LOCALFREE" if self.closer_name == "LocalFree" else "BOOL")
        self.close_call.run()
        # If bookkeeping raises, the confirmed scalar remains in the original
        # call holder; recovery reuses it, not the native closer.
        self.owner.checkpoint("close_confirmed", self)
        self.closed = True


class _Owner:
    def __init__(self, api):
        self.api, self.calls, self.handles, self.log = api, [], [], []
        self.thread = threading.get_ident()
        self.uncertain = False
        # Uncertainty is indexed rather than re-scanned: check() runs on every
        # SDK call, and _Call/_Handle state writes all pass through
        # _transition_call/_transition_handle, so the index stays exact.
        self._uncertain_calls, self._uncertain_handles = set(), set()
        # Membership and the parent/child edge are indexed for the same reason: an
        # eligibility check must not rescan the append-only audit history. _Call and
        # _Handle compare by identity, so set/dict keys answer exactly what `x in list`
        # answered, and every entry is registered by the constructor that appends it.
        self._registered_calls, self._registered_handles = set(), set()
        self._children_by_parent = {}

    def checkpoint(self, event, original):
        self.log.append((event, original))

    def _transition_call(self, call, value):
        if value in {"UNKNOWN", "INVOKING"}:
            self._uncertain_calls.add(call)
        else:
            self._uncertain_calls.discard(call)

    def _transition_handle(self, handle, value):
        if value in {"UNKNOWN", "PENDING"}:
            self._uncertain_handles.add(handle)
        else:
            self._uncertain_handles.discard(handle)

    def check(self):
        if self.thread != threading.get_ident():
            fail("OWNER_THREAD", "original installer thread required")
        if self.uncertain:
            fail("OWNER_UNKNOWN", "installer side-effect/output uncertainty retains original resources")
        if self._uncertain_calls:
            fail("SDK_UNKNOWN", "original output/result transfer remains unknown")
        if self._uncertain_handles:
            fail("HANDLE_UNKNOWN", "original handle acquisition/registration remains unknown")

    def call(self, name, args, mode="BOOL", outputs=(), release_buffers_on_terminal=False):
        self.check()
        call = _Call(self, name, self.api.function(name), args, mode, outputs)
        if not release_buffers_on_terminal:
            # Default: the holder keeps every original argument and output object
            # for the whole installer lifetime, exactly as before.
            return call.run()
        try:
            return call.run()
        finally:
            # Bulk scratch only: the outcome is already SUCCEEDED/KNOWN_FAILURE or
            # else UNKNOWN/INVOKING, and release_buffers() keeps the latter intact.
            call.release_buffers()

    def acquire(self, name, args, closer, parent=None, keepalive=()):
        self.check()
        original_closer = self.api.function(closer)
        call = _Call(self, name, self.api.function(name), args, "HANDLE", (original_closer, *keepalive))
        handle = _Handle(self, call, closer, original_closer, parent)
        try:
            return handle.adopt(call.run())
        except KnownSdkFailure:
            handle.closed, handle.state = True, "NO_OUTPUT"
            raise
        except BaseException:
            handle.state = "UNKNOWN"
            raise

    def close_all(self):
        self.check()
        for handle in reversed(self.handles):
            if not handle.closed:
                handle.close()


@dataclass(frozen=True)
class NodeImage:
    # FILE_ID_INFO: full 64-bit volume serial and all 128 opaque ID bits.
    identity: tuple[int, int]
    directory: bool
    size: int
    sha256: str | None
    raw_sd: bytes
    attributes: int
    links: int
    file_times: tuple[int, int] = ()


@dataclass
class _Node:
    path: str
    relative: str
    handle: _Handle
    image: NodeImage | None = None
    bridge_handle: _Handle | None = None
    runtime_handle: _Handle | None = None
    delete_handle: _Handle | None = None
    label: bytes | None = None
    compiler_readonly_swapped: bool = False


@dataclass(frozen=True)
class _PinClose:
    """In-process pre-dispatch references for one pre-destructive pin close.

    ``nodes`` is the persistent chunk-tree root holding the same per-node
    handle-binding rows the whole-map copy made, and ``nodes_len`` is their
    total row count. Recording a close costs one reference to that root, so a
    later chunk re-draw can never move a recorded snapshot underneath it.
    """
    phase: str
    node: _Node
    role: str
    handle: _Handle
    opened: _Call
    argument: object
    value: int
    closer: object
    opened_args: tuple
    calls_len: int
    handles_len: int
    nodes: "_ChunkTree"
    nodes_len: int


_MISSING_BINDING_ROW = (None,) * 6


def _runtime_seal(spec):
    """Hash-free one-shot identity for the runtime-mutable owned-object class."""
    return tuple(sorted((relative, entry["kind"], tuple(sorted(entry["children"].items())))
                        for relative, entry in spec.items()))


class _ChunkTree(tuple):
    """Persistent balanced chunk tree stored entirely in built-in tuples.

    ``_ChunkTree`` is a ``tuple`` subclass with ``__slots__ = ()`` whose four
    items are ``(chunk count, left, right, chunk)``: capture costs one
    reference, ``updated`` copies only the root-to-leaf path holding a chunk
    while sharing every other node, and iteration yields the chunk tuples in
    order and stays lazy, which is what ``_known_pin_close`` consumes. The
    storage is built-in tuple items and an instance has no dictionary, so
    neither item assignment nor ``object.__setattr__`` can rewrite a recorded
    root or any shared interior node: a recorded close keeps exactly the rows
    it captured, as immutable as the nested tuples the old whole-map copy
    produced. The tree is a cache, never a trust anchor: acceptance still
    comes only from ``_known_pin_close`` re-drawing and comparing every live
    row, and no mutable revision counter inside it is ever consulted.
    """
    __slots__ = ()

    def __new__(cls, chunk_count, left, right, chunk):
        return tuple.__new__(cls, (chunk_count, left, right, chunk))

    @property
    def size(self):
        return self[0]

    @property
    def left(self):
        return self[1]

    @property
    def right(self):
        return self[2]

    @property
    def chunk(self):
        return self[3]

    def __len__(self):
        return self[0]

    def __iter__(self):
        if self[3] is not None:
            yield self[3]
        elif self[0]:
            yield from self[1]
            yield from self[2]

    def updated(self, index, chunk):
        """Return the tree with chunk ``index`` replaced; this root never changes."""
        if not 0 <= index < self[0]:
            raise IndexError("binding chunk index is outside the live tree")
        if self[3] is not None:
            return _ChunkTree(1, None, None, chunk)
        if index < self[1].size:
            return _ChunkTree(self[0], self[1].updated(index, chunk), self[2], None)
        return _ChunkTree(self[0], self[1],
                          self[2].updated(index - self[1].size, chunk), None)


_EMPTY_CHUNK_TREE = _ChunkTree(0, None, None, None)


def _chunk_tree_from(chunks):
    if not chunks:
        return _EMPTY_CHUNK_TREE

    def build(low, high):
        if high - low == 1:
            return _ChunkTree(1, None, None, chunks[low])
        middle = (low + high) // 2
        left, right = build(low, middle), build(middle, high)
        return _ChunkTree(left.size + right.size, left, right, None)

    return build(0, len(chunks))


class Bootstrap:
    """Original local admin owner; never reconstructable from a receipt/dict."""
    def __init__(self, intent, backend, *, seal):
        if seal not in {_SEAL, _TEST_SEAL} or type(intent) is not BootstrapIntent:
            fail("ORIGINAL_OWNER", "private installer construction required")
        if seal is _SEAL and type(backend) is not _Windows:
            fail("ORIGINAL_OWNER", "native installation has no caller backend injection")
        self._seal, self.intent, self.backend = seal, intent, backend
        self.owner = backend.owner
        self._original_intent, self._original_backend, self._original_owner = intent, backend, self.owner
        self._original_schema, self._approved_raw = intent.schema, intent.original_raw
        self._original_prepared_launch = intent.prepared_launch
        self.state, self.sources, self.vendor_sources, self.anchors, self.nodes = "NEW", {}, {}, {}, {}
        self.manager = self.service = self.service_image = self.service_sid = None
        self.apply_started = self.restore_started = False
        self.handoff_started = False
        self._pin_close = None
        self._pin_close_ack = None
        self._binding_order = None
        self._binding_chunk_of = {}
        self._binding_chunks = _EMPTY_CHUNK_TREE
        self._restore_phase = None
        self._companion = None
        self._companion_restored = False
        # The W30 owner-created fence witness for the started pair.  Only the
        # lifecycle that bound it keeps a reference; _compare re-checks this
        # object itself rather than trusting any diagnostic string.
        self._child_witness = None
        self.children_state = "NEVER_STARTED"
        self._installer_compiler_state = "NEVER_STARTED"
        self._original_compiler_record = None
        self._compiler_record = None
        self._retention_registered = False
        self._configuration = None
        self._original_configuration = None
        self._configuration_ack = None
        self.loaded_configs = None
        self._companion_broker_binding = None
        # W30 bounded service lifecycle state owned by this original owner.
        # phase NEVER means no owned service was ever started here; RUNNING and
        # STOPPED carry the exact per-service liveness records ({state, pid,
        # birth}) proven by the owner; AMBIGUOUS is terminal fail-closed after
        # an unresolved start/stop attempt.  Authority is never stored here.
        # "processes" keeps the ORIGINAL retained process HANDLE opened for each
        # started service pid, so a later pid reuse can never stand in for the
        # process this owner started, and "exit" records the exit code proven on
        # that same HANDLE after a claimed stop.
        self._lifecycle = {"phase": "NEVER", "primary": None, "companion": None,
                           "processes": {}, "exit": {}}
        # The original-Bootstrap-owned objects whose BYTES become runtime-writable
        # after the static handoff (OperationStore target, broker claim-ledger
        # directory).  Identity, parent, LABEL and security descriptor stay
        # installer-pinned forever; only materialization may register this class.
        self.runtime_mutable = {}
        self._runtime_mutable_seal = None
        self._runtime_children_observed = {}
        self._runtime_children_cleaned = []
        # W30 daemon-home (service-state) cleanup children: (relative, name) ->
        # the object identity proven by the last pre-destructive read-only
        # observation, plus the evidence row of each child restore deleted.  The
        # closed name set is the module constant; nothing here ever creates or
        # registers one of them as runtime-mutable.
        self._daemon_home_observed = {}
        self._daemon_home_cleaned = []
        # (relative, name) -> original object identity of each ledger child THIS
        # owner created through its audited SDK create path.  A ledger child with
        # no entry here was never proven created by this owner, so it is never
        # deleted -- no name or self-reported-ACL cleanup exists any more.
        self._runtime_child_proofs = {}
        # (relative, name) -> the retained original CREATE_NEW HANDLE of each
        # broker ledger child this owner audited.  It holds READ|WRITE (never
        # DELETE) at share READ|WRITE: the missing FILE_SHARE_DELETE on its share
        # mask is what blocks rename/delete of the created name (rename/delete is
        # itself a DELETE-carrying, share-checked open, blocked by any existing
        # handle that lacks FILE_SHARE_DELETE regardless of that handle's access),
        # while dropping DELETE keeps the broker journal's rw open (Windows SQLite
        # VFS: GENERIC rw, share READ|WRITE) coexisting -- a retained DELETE
        # handle conflicts bidirectionally with any open that does not share
        # DELETE.  Restore deletes only after re-proving the creation identity,
        # through a fresh compared DELETE pin bridged to the retained object.
        self._runtime_child_handles = {}
        # Completion record of the closed broker-ledger provisioning chain: None
        # until provision_broker_claim_ledger passes an independent normal
        # BrokerEffectClaimJournal open.  One provisioning per original owner.
        self._ledger_provision = None

    @property
    def children_state(self):
        return self._children_state

    @children_state.setter
    def children_state(self, value):
        # This installer has no child-start or child-drained API. Losing its
        # original never-started state cannot be reversed by a caller flag.
        # QUIESCENT_PROVEN is written only by the W30 lifecycle AFTER the
        # owner-created fence witness bound at start retired with its full
        # proof (limit-free owner Job chain with an empty live set, no
        # association entering after the acceptance, proven process and chain
        # termination).  It is only a diagnostic: _compare independently
        # re-checks the bound witness object before any restore.
        if type(value) is not str or value not in {"NEVER_STARTED", "UNKNOWN", "LIVE",
                                                   "QUIESCENT_PROVEN"}:
            fail("CHILDREN_UNPROVEN", "closed diagnostic child states only; no caller proof wrapper")
        if hasattr(self, "_children_state") and self._children_state != "NEVER_STARTED" and value == "NEVER_STARTED":
            fail("CHILDREN_UNPROVEN", "a caller cannot reclassify children as never started")
        self._children_state = value

    def _lifecycle_exit_proven(self):
        """True only when every started service's retained HANDLE proved termination.

        A QueryServiceStatusEx stopped/pid-zero report is not evidence that the
        process object this owner started exited, nor that its pid was not
        recycled.  The claim is only settled when the original HANDLE opened at
        that start signaled, reported a real exit code, and was then known-closed.
        """
        for key in ("primary", "companion"):
            handle = self._lifecycle["processes"].get(key)
            record = self._lifecycle["exit"].get(key)
            if (handle is None or not handle.closed or handle.close_call is None
                    or handle.close_call.state != "SUCCEEDED" or type(record) is not dict
                    or set(record) != {"pid", "birth", "exit_code", "handle_closed"}
                    or record["handle_closed"] is not True
                    or type(record["pid"]) is not int or not 0 < record["pid"] <= 0xFFFFFFFF
                    or type(record["birth"]) is not int or not 0 < record["birth"] < 1 << 64
                    or type(record["exit_code"]) is not int
                    or not 0 <= record["exit_code"] <= 0xFFFFFFFF):
                return False
        return True

    def _child_witness_proven(self):
        """True only when THIS owner's fence witness completed its full proof.

        The diagnostic QUIESCENT_PROVEN child state is never trusted alone:
        restore re-checks that the object bound by this owner's own start (not
        a caller-supplied stand-in) proved a limit-free owner chain with an
        empty live child set, no association entering after the acceptance, and
        signaled termination of every chain member before its handles were
        known-closed.
        """
        witness = self._child_witness
        return witness is not None and witness.proven_retired() is True

    @property
    def installer_compiler_state(self):
        return self._installer_compiler_state

    def _set_installer_compiler_state(self, value, record):
        transitions = {
            "NEVER_STARTED": {"BIRTH_PENDING", "FAILED_NO_CHILD", "UNKNOWN"},
            "BIRTH_PENDING": {"SUSPENDED", "FAILED_NO_CHILD", "UNKNOWN"},
            "SUSPENDED": {"RESUMED", "UNKNOWN"},
            "RESUMED": {"EXIT_KNOWN", "LIVE", "UNKNOWN"},
            "LIVE": {"EXIT_KNOWN", "UNKNOWN"},
            "EXIT_KNOWN": {"RETIRED", "UNKNOWN"},
            "RETIRED": set(), "FAILED_NO_CHILD": set(), "UNKNOWN": set(),
        }
        if value not in transitions.get(self._installer_compiler_state, set()):
            fail("COMPILER_STATE", "installer compiler state is independent and monotonic")
        if value != "UNKNOWN" and (record is None or record.owner is not self.owner):
            fail("COMPILER_OWNER", "compiler state must bind to this original Bootstrap owner")
        if value == "FAILED_NO_CHILD" and not record.failed_no_child_verified(self):
            fail("COMPILER_CREATE_UNKNOWN", "no-child state requires the original failed CREATE outputs and confirmed closes")
        if value == "RETIRED" and not record.retirement_verified(self):
            fail("COMPILER_RETIREMENT", "retired state requires the original process/job/output/close proof")
        if self._compiler_record is None:
            self._compiler_record = record
            self._original_compiler_record = record
        elif record is not self._original_compiler_record:
            fail("COMPILER_OWNER", "compiler record cannot be replaced or reconstructed")
        self._installer_compiler_state = value
        self.owner.checkpoint("installer_compiler_" + value.casefold(), record)

    def _compiler_transition_guard(self):
        state = self._installer_compiler_state
        if state not in {"NEVER_STARTED", "RETIRED", "FAILED_NO_CHILD"}:
            fail("COMPILER_CHILD_UNKNOWN", "installer compiler lifetime/output/close state is not actually retired")
        if state == "FAILED_NO_CHILD":
            record = self._compiler_record
            if (record is None or record is not self._original_compiler_record
                    or record.owner is not self.owner or not record.failed_no_child_verified(self)):
                fail("COMPILER_CREATE_UNKNOWN", "known no-child proof does not bind original zero outputs and closes")
        if state == "RETIRED":
            record = self._compiler_record
            if (record is None or record is not self._original_compiler_record
                    or record.owner is not self.owner or not record.retirement_verified(self)):
                fail("COMPILER_RETIREMENT", "actual original compiler/job/output/close retirement proof is incomplete")

    def _retain(self):
        if not self._retention_registered:
            _retained.append(self)
            self._retention_registered = True

    def _guard(self, states):
        if (self._seal not in {_SEAL, _TEST_SEAL} or self.state not in states
                or self.intent is not self._original_intent or self.backend is not self._original_backend
                or self.owner is not self._original_owner or self.backend.owner is not self.owner
                or self.owner.api is not self.backend):
            fail("ORIGINAL_OWNER", "original installer state is not eligible")
        self.owner.check()
        if self.intent.schema != self._original_schema:
            fail("PLAN_DRIFT", "original plan version changed")
        if self.intent.prepared_launch is not self._original_prepared_launch:
            fail("PLAN_DRIFT", "original prepared-launch recipe object changed")
        if self._original_schema in {SCHEMA_V2, SCHEMA_V3} and (self.intent.original_raw != self._approved_raw
                or parse_plan(self._approved_raw) != self.intent):
            fail("PLAN_DRIFT", "original approved V2 raw bytes and typed intent differ")
        if self._original_schema in {SCHEMA_V2, SCHEMA_V3} and self._original_configuration is not None and (
                self._configuration is not self._original_configuration
                or self._original_configuration.original is not self):
            fail('CONFIG_ORIGIN', 'copied/replaced Bootstrap or configuration owner is ineligible')

    def prepare(self):
        self._guard({"NEW"})
        self._retain()
        try:
            p = self.intent
            self.manager = self.backend.manager(False)
            if not self.backend.service_absent(self.manager, p.service_name):
                fail("SERVICE_EXISTS", "initial service namespace must be absent")
            if not self.backend.absent(p.prefix):
                fail("PREFIX_EXISTS", "initial prefix must be absent, including empty directories")
            # Pin every ancestor through the exact source root and destination
            # parent. No existing directory or unrelated ACL is ever modified.
            paths = set()
            roots = [p.source_root, ntpath.dirname(p.prefix)]
            if p.prepared_launch is not None:
                roots.append(p.prepared_launch.vendor_source_root)
            for path in roots:
                while len(path) > 3:
                    paths.add(path)
                    path = ntpath.dirname(path)
                paths.add(path)
            for path in sorted(paths, key=lambda x: (len(x), x)):
                handle = self.backend.open_node(path, True, protect_ancestor=True)
                image = self.backend.image(handle, path, True)
                self.anchors[path] = (handle, image)
            parent = ntpath.dirname(p.prefix)
            check_security(self.anchors[parent][1].raw_sd, parent=True)
            source_paths = set()
            for f in p.files:
                path = ntpath.join(p.source_root, *f.path.split("/"))
                directory = ntpath.dirname(path)
                while _within(directory, p.source_root) and directory != p.source_root:
                    source_paths.add(directory)
                    directory = ntpath.dirname(directory)
            if p.prepared_launch is not None:
                for row in p.prepared_launch.vendor_files:
                    path = ntpath.join(p.prepared_launch.vendor_source_root, *row.source.split("/"))
                    directory = ntpath.dirname(path)
                    while _within(directory, p.prepared_launch.vendor_source_root) and directory != p.prepared_launch.vendor_source_root:
                        source_paths.add(directory)
                        directory = ntpath.dirname(directory)
            for path in sorted(source_paths, key=lambda x: (len(x), x)):
                handle = self.backend.open_node(path, True, protect_ancestor=True)
                self.anchors[path] = (handle, self.backend.image(handle, path, True))
            for f in p.files:
                path = ntpath.join(p.source_root, *f.path.split("/"))
                handle = self.backend.open_node(path, False)
                image = self.backend.image(handle, path, False)
                if (image.size, image.sha256) != (f.size, f.sha256):
                    fail("SOURCE_BYTES", "actual pinned source bytes differ from approved inventory")
                self.sources[f.path] = (handle, image)
            if p.prepared_launch is not None:
                for row in p.prepared_launch.vendor_files:
                    path = ntpath.join(p.prepared_launch.vendor_source_root, *row.source.split("/"))
                    handle = self.backend.open_node(path, False)
                    image = self.backend.image(handle, path, False)
                    if (image.size, image.sha256) != (row.size, row.sha256):
                        fail("PREPARED_VENDOR_SOURCE", "original vendor source bytes differ from the fixed copy inventory")
                    if image.attributes & 0x400 or image.links != 1:
                        fail("PREPARED_VENDOR_SOURCE", "vendor inputs must be ordinary single-link files")
                    self.vendor_sources[row.source] = (handle, image)
            self._materials()
            if p.schema in {SCHEMA_V2, SCHEMA_V3}:
                from ._windows_scm_config_materialization import prepare_configuration
                prepare_configuration(self)
            self.state = "PREPARED_READONLY"
            return self
        except BaseException as exc:
            unknown = (any(c.state in {"UNKNOWN", "INVOKING"} for c in self.owner.calls)
                       or any(h.state in {"UNKNOWN", "PENDING"} for h in self.owner.handles))
            self.state = "UNKNOWN" if unknown else "PREPARE_REFUSED"
            self.owner.uncertain = unknown
            raise BootstrapError(getattr(exc, "code", "PREPARE_FAILED"), str(exc), owner=self) from exc

    def _materials(self):
        def read(path):
            h, image = self.sources[path]
            if image.size > MAX_ARCHIVE:
                fail("MATERIAL_BYTES", "material required for parser exceeds read bound")
            return self.backend.read(h, image.size)
        python = read("python312/tools/python.exe")
        _normal_python_pe(python)
        with _zip_inventory(read("materials/python.nupkg")) as z:
            for name in ("python.exe", "python312.dll"):
                path = "python312/tools/" + name
                try:
                    member = z.getinfo("tools/" + name)
                    if member.file_size != self.sources[path][1].size or member.file_size > MAX_ARCHIVE:
                        fail("PYTHON_LAYOUT", "normal Python member length differs from approved source")
                    with z.open(member) as stream:
                        raw = stream.read(member.file_size + 1)
                except KeyError as exc:
                    raise BootstrapError("PYTHON_LAYOUT", "normal Python nupkg member missing") from exc
                if digest(raw) != self.sources[path][1].sha256:
                    fail("PYTHON_LAYOUT", "normal Python exe/DLL must match the pinned original nupkg")
        with _zip_inventory(read("materials/offline.zip")):
            pass  # hashed, bounded original retained; no pip/script is executed

    def _service_state_policy_bound(self):
        """True only when the owned state directory reports the approved DACL.

        NTFS re-serializes the descriptor it was given and adds
        SE_DACL_AUTO_INHERITED to a DACL it assigned, so the readback is
        compared as policy, never as the template bytes.
        """
        config, node = self._configuration, self.nodes.get('service-state')
        if config is None or config.state_descriptor is None or node is None or node.image is None:
            return False
        from ._windows_scm_config_materialization import _same_security_policy
        return _same_security_policy(node.image.raw_sd, config.state_descriptor, allow_auto_inherited=True)

    def preview(self):
        self._guard({"PREPARED_READONLY", "INSTALLED_STOPPED_START_BLOCKED", "PARTIAL_KNOWN",
                     "RUNTIME_READ_PINNED_START_BLOCKED", "COMPANION_INSTALLED_START_BLOCKED",
                     "SERVICE_LIFECYCLE_RUNNING", "SERVICE_LIFECYCLE_STOPPED",
                     "SERVICE_LIFECYCLE_AMBIGUOUS"})
        return {"schema": self.intent.schema, "plan_sha256": self.intent.sha256,
                "state": self.state, "service_name": self.intent.service_name,
                "prefix": self.intent.prefix, "argv": list(self.intent.argv),
                "quoted_command_line": self.intent.command_line,
                "files": len(self.intent.files), "bytes": sum(f.size for f in self.intent.files),
                "required_privileges": list(PRIVILEGES), "SID_type": "RESTRICTED",
                "native_start": ("NOT_RUN_SYSTEM_RUNTIME_AND_POLICY_QUALIFICATION_REQUIRED" if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}
                    else "BLOCKED_TRUSTED_PROFILE_APPCONTAINER_PROJECT_NOT_MATERIALIZED"),
                "authority": "LOCAL_INSTALLER_ONLY_NOT_T037",
                "runtime": "NORMAL_OFFLINE_MATERIALIZED_PREFIX; NO_VENV; NO_PIP_EXECUTION",
                "static_runtime_read_pins": self.state == "RUNTIME_READ_PINNED_START_BLOCKED",
                "services_lifecycle": self._lifecycle["phase"],
                "service_state_write_acl": ("STATIC_BOUND_SERVICE_DATA_POLICY_NOT_NATIVE_VERIFIED"
                    if self._service_state_policy_bound() else "NOT_GRANTED_REQUIRES_LATER_EXPLICIT_SCOPE"),
                "trusted_profile_materialization": (
                    "NOT_PERFORMED" if (self._configuration is None
                                         or self._configuration.resolved is None)
                    else "STATIC_FIVE_FILES_WITH_PINNED_BROKER"
                    if self._configuration.broker is not None else "STATIC_FOUR_FILES_ONLY"),
                "token_precondition": self.backend.context(),
                "full_AppContainer_restore": "RESTORE_NOT_IMPLEMENTED_IN_EXISTING_LEAF",
                "apply_ready_package_claim": False}

    def _check_sources_anchors(self):
        for path, (handle, image) in self.anchors.items():
            if self.backend.image(handle, path, True) != image:
                fail("ANCHOR_DRIFT", "pinned source/parent directory identity or raw SD changed")
        for f in self.intent.files:
            handle, image = self.sources[f.path]
            path = ntpath.join(self.intent.source_root, *f.path.split("/"))
            if self.backend.image(handle, path, False) != image:
                fail("SOURCE_DRIFT", "pinned source bytes/identity/security changed")
        if self.intent.prepared_launch is not None:
            for row in self.intent.prepared_launch.vendor_files:
                handle, image = self.vendor_sources[row.source]
                path = ntpath.join(self.intent.prepared_launch.vendor_source_root, *row.source.split("/"))
                if self.backend.image(handle, path, False) != image:
                    fail("PREPARED_VENDOR_DRIFT", "original vendor source pin or security changed")

    def apply(self, *, approved_plan_sha256):
        self._guard({"PREPARED_READONLY"})
        if approved_plan_sha256 != self.intent.sha256 or type(approved_plan_sha256) is not str:
            fail("LOCAL_APPROVAL_REQUIRED", "explicit exact local administrator plan approval required")
        if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
            configuration = self._configuration
            if (self._seal is _SEAL and configuration is not None
                    and getattr(configuration, "receipts", None) is not None):
                # The receipt publication pins the original owner's actual
                # PID, full FILETIME, image and descriptor before config bytes
                # freeze.  Production constructs that native reader here;
                # no caller-supplied identity seam becomes installation trust.
                from ._windows_t037_privileged_broker import CtypesBrokerIdentityApi
                from ._windows_bootstrap_receipt_provision import attach_receipt_identity_api
                if configuration.receipt_identity_api is not None:
                    fail("CONFIG_RECEIPT_IDENTITY_REQUIRED",
                         "the native original owner constructs its own receipt identity API")
                attach_receipt_identity_api(self, CtypesBrokerIdentityApi())
            from ._windows_scm_config_materialization import apply_configuration
            return apply_configuration(self)
        context = self.backend.context()
        if not context.get("elevated_admin") or not context.get("can_assign_SYSTEM_owner"):
            fail("SYSTEM_OWNER_CONTEXT_REQUIRED", "already capable elevated token required; this installer enables no privileges")
        self._check_sources_anchors()
        if not self.backend.absent(self.intent.prefix) or not self.backend.service_absent(self.manager, self.intent.service_name):
            fail("NAMESPACE_COLLISION", "namespace changed since prepare")
        self.apply_started, self.state = True, "APPLYING"
        try:
            p = self.intent
            for relative in p.directories:
                path = p.destination(relative)
                handle = self.backend.create_directory(path, self.backend.sd(True), None)
                node = _Node(path, relative, handle)
                self.nodes[relative] = node
                node.image = self.backend.image(handle, path, True)
                check_security(node.image.raw_sd, directory=True)
            for f in p.files:
                path = p.destination(f.path)
                source, _ = self.sources[f.path]
                handle = self.backend.create_file(path, self.backend.sd(False), source, f.size)
                node = _Node(path, f.path, handle)
                self.nodes[f.path] = node
                node.image = self.backend.image(handle, path, False)
                check_security(node.image.raw_sd)
                if (node.image.size, node.image.sha256) != (f.size, f.sha256):
                    fail("INSTALL_READBACK", "new exclusive copy differs from approved bytes")
            writable_manager = self.backend.manager(True)
            self.service = self.backend.create_service(writable_manager, p)
            self.service_image = self.backend.service_image(self.service)
            self.backend.check_initial_service(self.service_image, p)
            for field, value in (("sid_type", 3), ("privileges", tuple(sorted(PRIVILEGES))),
                                 ("failure_actions", (0, "", "", ())), ("failure_flag", False)):
                before = self.service_image
                try:
                    self.backend.configure(self.service, field, value)
                except KnownSdkFailure:
                    if self.backend.service_image(self.service) != before:
                        fail("SCM_FAILURE_DRIFT", "failed configuration changed original postimage")
                    raise
                expected = {**before, field: value}
                actual = self.backend.service_image(self.service)
                if actual != expected:
                    fail("SCM_READBACK", "actual SCM configuration differs from exact expected postimage")
                self.service_image = actual
            before = self.service_image
            self.backend.service_security(self.service, self.backend.sd(False, service=True))
            actual = self.backend.service_image(self.service)
            check_security(actual["raw_sd"], service=True)
            if {k: v for k, v in actual.items() if k != "raw_sd"} != {k: v for k, v in before.items() if k != "raw_sd"}:
                fail("SCM_READBACK", "service base config changed during DACL setup")
            self.service_image = actual
            self.service_sid = self.backend.lookup_service_sid(p.service_name)
            for node in self.nodes.values():
                self.backend.file_security(node.handle, self.backend.sd(node.image.directory, service_sid=self.service_sid))
                image = self.backend.image(node.handle, node.path, node.image.directory)
                check_security(image.raw_sd, directory=image.directory, service_sid=self.service_sid)
                if (image.identity, image.sha256, image.size) != (node.image.identity, node.image.sha256, node.image.size):
                    fail("TREE_READBACK", "owned file identity/bytes changed during ACL setup")
                node.image = image
            self._compare()
            self.state = "INSTALLED_STOPPED_START_BLOCKED"
            return self.preview()
        except BaseException as exc:
            # No automatic rollback or write retry. A documented failure may
            # permit explicit rollback only if every known original postimage
            # is still exact; ambiguous outputs always remain retained.
            known = isinstance(exc, KnownSdkFailure)
            try:
                if not known:
                    raise exc
                self._compare()
                self.state = "PARTIAL_KNOWN"
            except BaseException:
                self.state = "UNKNOWN"
            if self.state == "UNKNOWN":
                self.owner.uncertain = True
            raise BootstrapError(getattr(exc, "code", "APPLY_UNKNOWN"), str(exc), owner=self) from exc

    def _original_handle(self, handle):
        scalar_matches = (handle.opened.scalar == handle.original_value if not handle.result_from_output
                          else handle.opened.mode == "BOOL" and handle.opened.scalar != 0
                          and handle.slot is not None and handle.slot.value == handle.original_value)
        if (type(handle) is not _Handle or handle.owner is not self.owner
                or handle not in self.owner._registered_handles
                or handle.opened not in self.owner._registered_calls
                or handle.opened.owner is not self.owner or handle.opened.state != "SUCCEEDED"
                or not scalar_matches):
            fail("ORIGINAL_HANDLE", "only the actual original SDK acquisition is eligible")
        if handle.closed:
            if (handle.close_call is None or handle.close_call.state != "SUCCEEDED"
                    or not handle.close_call.scalar):
                fail("CLOSE_UNPROVEN", "original HANDLE close is not confirmed")
        else:
            handle.arg()
            if handle.close_call is not None:
                fail("CLOSE_UNPROVEN", "unfinished/failed close cannot be treated as an open resource")

    def _mark_runtime_mutable(self, spec):
        """One-shot registration of the runtime-writable owned-object class.

        Only original materialization calls this, before any installer effect.
        The named objects keep their installer-pinned object identity, parent,
        LABEL and security descriptor for the whole lifetime; from the static
        handoff on, only their bytes (and, for the ledger directory, exactly
        the named broker-journal children) are runtime-owned.  Every later
        comparison still refuses substitution, reparse, hardlink, ACL or SID
        drift, and an unlisted child is always preserved rather than deleted.
        """
        if self.apply_started or self.handoff_started or self.restore_started:
            fail("RUNTIME_CLASS_LATE", "the runtime-mutable class is fixed before any installer effect")
        if type(spec) is not dict:
            fail("RUNTIME_CLASS_MALFORMED", "closed runtime-mutable mapping required")
        normalized = {}
        for relative, entry in spec.items():
            _relative(relative)
            if (type(entry) is not dict or set(entry) != {"kind", "children"}
                    or entry["kind"] not in {"file", "directory"} or type(entry["children"]) is not dict):
                fail("RUNTIME_CLASS_MALFORMED", "each entry needs a closed kind/children policy")
            children = {}
            for name, expected_sd in entry["children"].items():
                _part(name)
                if type(expected_sd) is not bytes:
                    fail("RUNTIME_CLASS_MALFORMED", "approved child security must be exact descriptor bytes")
                children[name] = expected_sd
            normalized[relative] = {"kind": entry["kind"], "children": children}
        seal = _runtime_seal(normalized)
        if self._runtime_mutable_seal is not None and seal != self._runtime_mutable_seal:
            fail("RUNTIME_CLASS_DRIFT", "the runtime-mutable class is one-shot per original owner")
        self._runtime_mutable_seal = seal
        self.runtime_mutable = normalized

    def _pin(self, node, handle, role):
        self._original_handle(handle)
        read = 0x20080 if node.image.directory else 0x80020000
        protected = node.image.directory and self._runtime_namespace_protected(node)
        if role == "delete":
            access, share = read | 0x10000, 5
        elif role == "bridge":
            access, share = read, 7
        else:
            # A runtime-mutable node is the deliberate WRITE-SHARING exception,
            # and the exception is exactly READ|WRITE: the owner keeps its
            # read-only HANDLE open so exactly the one known runtime writer may
            # hold the bytes.  The pin carries neither WRITE nor DELETE access
            # and grants no FILE_SHARE_DELETE, so no open can even be started
            # with the access a rename, delete or replacement needs, whatever
            # identity checks would later say.
            # A namespace-protected directory (the runtime-mutable ledger
            # directory and every owned ancestor of a runtime-mutable entry)
            # takes the SAME no-DELETE-share mask so approved child creation
            # and the SQLite/Broker sharing under it stay possible while
            # rename/delete of the pinned directory itself is refused at open
            # time; its runtime pin additionally holds the share-counted
            # FILE_LIST_DIRECTORY grant, making the pin itself a share-checked
            # party on the object.  Approved children remain governed by the
            # original-creation-proof policy, never by the directory mask
            # alone, and the native share behavior of the whole chain stays
            # NOT_RUN offline.
            access = read | (0x1 if protected else 0)
            share = 3 if protected or self._runtime_mutable_file(node) else 5
        args = handle.opened.args
        if (handle.opened.name != "CreateFileW" or len(args) != 7 or args[0] != node.path
                or args[1:5] != (access, share, None, 3)
                or args[5:] != (0x00200000 | (0x02000000 if node.image.directory else 0x80), None)):
            fail("PIN_ACCESS", "new pin must be its exact scoped readonly/DELETE SDK acquisition")

    def _runtime_mutable_file(self, node):
        entry = self.runtime_mutable.get(node.relative)
        return entry is not None and entry["kind"] == "file"

    def _runtime_namespace_protected(self, node):
        """True for a directory whose namespace must stay runtime-usable and unrenamable.

        The runtime-mutable ledger directory itself, and every owned ancestor
        directory that leads to a runtime-mutable entry, carries runtime opens:
        approved CREATE_NEW children (FILE_ADD_FILE on the parent, a
        share-COUNTED access checked against every live handle's share mask)
        and the broker journal's SQLite opens traversing the same path.  Such a
        directory gets the share READ|WRITE, no-DELETE-share runtime pin, so a
        rename/delete/replace open against the pinned directory cannot even
        start while the pin lives, yet the approved creates and shares
        succeed.  Other static directories keep the READ|DELETE static pin and
        the existing ordered DELETE-pin transition.
        """
        if not node.image.directory:
            return False
        entry = self.runtime_mutable.get(node.relative)
        if entry is not None and entry["kind"] == "directory":
            return True
        prefix = ntpath.normcase(node.path) + ntpath.sep
        return any(target is not None and ntpath.normcase(target.path).startswith(prefix)
                   for target in map(self.nodes.get, self.runtime_mutable))

    def _compare_node(self, node):
        if node.image is None:
            fail("TREE_DRIFT", "original created postimage is missing")
        self._original_handle(node.handle)  # never replace or rewrap the original writer
        if node.handle.closed and not self.handoff_started:
            successor = ((node.runtime_handle is not None and not node.runtime_handle.closed)
                         or (node.delete_handle is not None and not node.delete_handle.closed))
            if not (node.compiler_readonly_swapped and successor):
                fail("WRITER_UNPROVEN", "original writer was closed outside an explicit handoff")
        live = [] if node.handle.closed else [node.handle]
        for role, handle in (("bridge", node.bridge_handle), ("runtime", node.runtime_handle),
                             ("delete", node.delete_handle)):
            if handle is not None:
                self._pin(node, handle, role)
                if not handle.closed:
                    live.append(handle)
        if not live:
            fail("PIN_GAP", "no original owned HANDLE spans the known file object")
        mutable = self.handoff_started and node.relative in self.runtime_mutable
        for handle in live:
            image = self.backend.image(handle, node.path, node.image.directory)
            if (self._mutable_drift(image, node.image) if mutable else image != node.image):
                fail("TREE_DRIFT", "runtime-mutable identity/parent/kind/raw SD differ; only its bytes are runtime-owned"
                     if mutable else "original live HANDLE identity/bytes/raw SD differ")
            if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
                self._configuration.compare_label(node, handle)
        fresh = self.backend.fresh_image(node.path, node.image.directory)
        if self._mutable_drift(fresh, node.image) if mutable else fresh != node.image:
            fail("TREE_DRIFT", "runtime-mutable path now resolves to another object; fresh identity/raw SD differ"
                 if mutable else "fresh fileID/bytes/raw SD differ from original created postimage")

    @staticmethod
    def _mutable_drift(actual, expected):
        # A runtime-mutable object's bytes are deliberately not pinned after the
        # handoff; identity (volume+file id), kind, link count, LABEL-comparable
        # attributes and the exact raw security descriptor still must match.
        return (replace(actual, size=None, sha256=None, file_times=())
                != replace(expected, size=None, sha256=None, file_times=()))

    def _binding_row(self, key, node):
        return (key, node, node.handle, node.bridge_handle, node.runtime_handle,
                node.delete_handle)

    def _binding_chunk_rows(self, start):
        rows = []
        for key in self._binding_order[start:start + NODE_BINDING_CHUNK]:
            node = self.nodes.get(key)
            # A node taken out of the map keeps its position but can never match a
            # recorded row, so an acknowledgement against that pass just refuses.
            rows.append(_MISSING_BINDING_ROW if node is None else self._binding_row(key, node))
        return tuple(rows)

    def _node_binding_cache(self):
        """Live chunk cache, rebuilt from the map only when its size changed."""
        if self._binding_order is None or len(self.nodes) != len(self._binding_order):
            self._binding_order = tuple(self.nodes)
            self._binding_chunk_of = {key: index // NODE_BINDING_CHUNK
                                      for index, key in enumerate(self._binding_order)}
            self._binding_chunks = _chunk_tree_from([self._binding_chunk_rows(start)
                                                     for start in range(0,
                                                     len(self._binding_order), NODE_BINDING_CHUNK)])

    def _node_binding_snapshot(self):
        """Whole-cache tuple view of the live chunks; a test/diagnostic surface.

        ``_close_pin`` runs per node, so a whole-map copy there made the handoff
        and restore passes quadratic in owned nodes; close capture now takes the
        one-reference ``_node_binding_capture`` instead. This view keeps the same
        rows in the same order in NODE_BINDING_CHUNK-sized tuples, and unchanged
        chunks keep identity between calls.
        """
        self._node_binding_cache()
        return tuple(self._binding_chunks)

    def _node_binding_capture(self):
        """Immutable capture of the chunk rows for one pin close, at one reference.

        The live cache is a persistent tree, so capture costs only the current
        root and a changed handle slot re-draws only the path to that chunk;
        every recorded close keeps the exact rows it captured. If the node map
        itself changed since this pass began, the cache is rebuilt from the live
        map, which is what the old copy did on every close. ``_known_pin_close``
        re-draws and compares every live row, but only while an acknowledgement
        is being classified (at most one full pass per acknowledgement), so clean
        handoff and restore never re-scan the map per close and the accepted
        bindings are unchanged.  No mutable "nothing moved" revision gates that
        comparison: fault paths can bypass any assignment or map hook
        (object.__setattr__, unbound dict methods), and only the live re-draw
        detects that class of drift.
        """
        self._node_binding_cache()
        return self._binding_chunks

    def _refresh_node_binding(self, node):
        """Replace only the live root-to-leaf path holding this node's chunk."""
        index = self._binding_chunk_of.get(node.relative)
        if index is not None:
            self._binding_chunks = self._binding_chunks.updated(
                index, self._binding_chunk_rows(index * NODE_BINDING_CHUNK))

    def _close_pin(self, node, role, phase):
        if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
            # This node's binding plus the materialized manifest files are both
            # re-checked before a writer is consumed; the whole-tree passes stay
            # at apply, handoff entry and handoff exit.
            self._configuration.compare_manifest_node(node)
            self._configuration.compare_manifest_files()
        handle = getattr(node, role)
        self._pin_close_ack = None
        # owner.calls/owner.handles are append-only, so their lengths plus the
        # exact recorded call object identify the same history as a copy did.
        snapshot = self._node_binding_capture()
        self._pin_close = _PinClose(phase, node, role, handle, handle.opened, handle.argument,
            handle.original_value, handle.closer, handle.opened.args, len(self.owner.calls),
            len(self.owner.handles), snapshot, len(self._binding_order))
        handle.close()  # original _Handle/_Call cache and original native closer only
        self._pin_close = None

    def handoff_compiler_input(self, node):
        """Move one fixed compiler input image onto a compared read-only pin.

        Windows will not map an image while any handle still retains
        GENERIC_WRITE, so the create-time writer must be gone before the child
        is born. The shipped bridge-then-runtime order keeps a compared
        original HANDLE on the object across that close.
        """
        self._guard({"APPLYING"})
        if self.handoff_started or self.restore_started or node.compiler_readonly_swapped:
            fail("COMPILER_INPUT_HANDOFF", "one compiler-input writer handoff before the child")
        if node.handle is None or node.handle.closed or node.image is None or node.image.directory:
            fail("COMPILER_INPUT_HANDOFF", "only an open original regular-file writer can hand off")
        node.bridge_handle = self.backend.bridge_node(node.path, False)
        self._refresh_node_binding(node)
        self._compare_node(node)
        node.compiler_readonly_swapped = True
        node.handle.close()
        node.runtime_handle = self.backend.runtime_node(node.path, False)
        self._refresh_node_binding(node)
        self._compare_node(node)  # runtime pin preserves identity across the confirmed writer close
        node.bridge_handle.close()
        self._compare_node(node)

    def _known_pin_close(self):
        """Pure metadata validation; never consume raw_result or query/close an OS object."""
        f = self._pin_close
        if type(f) is not _PinClose:
            return False
        self._guard({"HANDING_OFF_STATIC_PINS", "HANDOFF_CLOSE_ACK_PENDING",
                     "RESTORING", "RESTORE_CLOSE_ACK_PENDING"})
        if (self.handoff_started is not True
                or (f.phase == "handoff" and (self.restore_started is not False or self._restore_phase is not None
                    or f.role not in {"handle", "bridge_handle"}
                    or self.state not in {"HANDING_OFF_STATIC_PINS", "HANDOFF_CLOSE_ACK_PENDING"}))
                or (f.phase == "restore" and (self.restore_started is not True
                    or self._restore_phase != "PRE_DESTRUCTIVE_CLOSE"
                    or f.role not in {"runtime_handle", "bridge_handle"}
                    or self.state not in {"RESTORING", "RESTORE_CLOSE_ACK_PENDING"}))
                or f.phase not in {"handoff", "restore"}):
            return False
        h, c = f.handle, f.handle.close_call
        if (type(h) is not _Handle or h.owner is not self.owner or h.state != "ACQUIRED"
                or h.opened is not f.opened or h.argument is not f.argument
                or type(h.original_value) is not int or h.original_value != f.value
                or h.value != f.value or h.argument.value != f.value
                or (h.slot is not None and h.slot.value != f.value)
                or h.opened.owner is not self.owner or h.opened.state != "SUCCEEDED"
                or h.opened.scalar != f.value or h.opened.args != f.opened_args
                or h.closer is not f.closer or h.closer_name != "CloseHandle"
                or _binding(f.closer) != h.original_binding
                or _binding(self.backend.function(h.closer_name)) != h.original_binding
                or type(c) is not _Call or c.owner is not self.owner or c.fn is not f.closer
                or c.name != h.closer_name or c.mode != "BOOL" or c.state != "SUCCEEDED"
                or type(c.scalar) is not int or not c.scalar
                or len(c.args) != 1 or c.args[0] is not f.argument
                or len(self.owner.calls) != f.calls_len + 1
                or self.owner.calls[f.calls_len] is not c
                or len(self.owner.handles) != f.handles_len):
            return False
        if self.state in {"HANDOFF_CLOSE_ACK_PENDING", "RESTORE_CLOSE_ACK_PENDING"}:
            if (self._pin_close_ack is None or self._pin_close_ack[0] is not f
                    or self._pin_close_ack[1] is not c or self._pin_close_ack[2] != c.scalar):
                return False
        if getattr(f.node, f.role) is not h:
            return False
        # Full live re-draw, consumed lazily so a drifted row rejects without
        # materializing the whole second row list; same per-row key plus slot
        # identity comparison the whole-map copy performed.
        if (len(self.nodes) != f.nodes_len
                or any(a[0] != z[0] or any(x is not y for x, y in zip(a[1:], z[1:]))
                       for a, z in zip((self._binding_row(key, n) for key, n in self.nodes.items()),
                                       chain.from_iterable(f.nodes)))):
            return False
        # No second unresolved release, even when a separate BOOL failure is known.
        return all(other is h or other.close_call is None or other.closed for other in self.owner.handles)

    def _acknowledged_pin_close(self):
        if self.state not in {"HANDOFF_CLOSE_ACK_PENDING", "RESTORE_CLOSE_ACK_PENDING"}:
            return None
        if not self._known_pin_close() or not self._pin_close.handle.closed:
            fail("CLOSE_ACK_REQUIRED", "exact original cached close must be acknowledged before restore")
        phase = self._pin_close.phase
        self._pin_close = None
        self._pin_close_ack = None
        self.state = "PARTIAL_KNOWN" if phase == "handoff" else "RESTORE_PRE_DESTRUCTIVE"
        return phase

    def handoff_runtime(self):
        """Static read pins only. No start, issuer, profile or runtime child authority."""
        self._guard({"INSTALLED_STOPPED_START_BLOCKED"})
        if self.handoff_started or self.restore_started:
            fail("HANDOFF_NO_REPEAT", "one original writer-to-read handoff only")
        try:
            self._compare()  # complete namespace/SCM/static inventory before any writer closes
            if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
                self._configuration.compare_generated_manifest()
            self.handoff_started, self.state = True, "HANDING_OFF_STATIC_PINS"
            for node in self.nodes.values():
                if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
                    self._configuration.compare_manifest_node(node)
                if node.compiler_readonly_swapped:
                    # This writer already handed off to its compared runtime pin
                    # before the fixed child mapped the image.
                    self._compare_node(node)
                    continue
                node.bridge_handle = self.backend.bridge_node(node.path, node.image.directory)
                self._refresh_node_binding(node)
                self._compare_node(node)
                self._close_pin(node, "handle", "handoff")
                self._compare_node(node)  # bridge preserves identity across confirmed writer close
                if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
                    self._configuration.compare_manifest_node(node)
                node.runtime_handle = (self.backend.runtime_node_mutable(node.path, node.image.directory)
                                       if self._runtime_mutable_file(node) or self._runtime_namespace_protected(node)
                                       else self.backend.runtime_node(node.path, node.image.directory))
                self._refresh_node_binding(node)
                self._compare_node(node)
                self._close_pin(node, "bridge_handle", "handoff")
                self._compare_node(node)
            if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
                self._configuration.compare_generated_manifest()
            self._compare()
            if any(not n.handle.closed or not n.bridge_handle.closed or n.runtime_handle.closed
                   for n in self.nodes.values()):
                fail("HANDOFF_INCOMPLETE", "all original writers/bridges must close before static read readiness")
            self.state = "RUNTIME_READ_PINNED_START_BLOCKED"
            return self.preview()
        except BaseException as exc:
            try:
                known_ack = self._known_pin_close()
            except BaseException:
                known_ack = False
            if known_ack:
                self._pin_close_ack = (self._pin_close, self._pin_close.handle.close_call,
                                       self._pin_close.handle.close_call.scalar)
                self.state = "HANDOFF_CLOSE_ACK_PENDING"
                raise BootstrapError("CLOSE_ACK_REQUIRED", str(exc), owner=self) from exc
            # A new read-open can fail definitively without an unknown effect.
            # Exact original comparisons may allow explicit restore, never a
            # second handoff attempt or automatic acquisition/close retry.
            try:
                if (not isinstance(exc, KnownSdkFailure)
                        or exc.function in {"CloseHandle", "CloseServiceHandle", "FindClose", "LocalFree"}):
                    raise exc
                self._compare()
                self.state = "PARTIAL_KNOWN"
            except BaseException:
                self.state, self.owner.uncertain = "UNKNOWN", True
            raise BootstrapError(getattr(exc, "code", "HANDOFF_UNKNOWN"), str(exc), owner=self) from exc

    def install_companion(self, raw, *, approved_companion_sha256):
        """The second (broker) service under this same original owner.

        The closed companion plan must bind this approved primary plan and carry
        its own exact local approval digest.  Installation is permitted only
        after every original writer has closed and the static runtime read pins
        exist, and it starts nothing: like the primary the service stays
        start-blocked.  From this point every original comparison proves both
        services, and restore discharges the companion owner before any primary
        SCM or install-tree deletion.
        """
        self._guard({"RUNTIME_READ_PINNED_START_BLOCKED", "COMPANION_INSTALLED_START_BLOCKED"})
        if self._companion is not None:
            fail("COMPANION_NO_REPEAT", "one companion install attempt per original bootstrap owner")
        intent = parse_companion_plan(raw, self.intent)
        if (type(approved_companion_sha256) is not str
                or approved_companion_sha256 != intent.sha256):
            fail("LOCAL_APPROVAL_REQUIRED",
                 "explicit exact local administrator companion plan approval required")
        if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
            # V2/V3 own the real broker config materialization, so the plan is re-proven against the
            # frozen profile/broker-config bytes before any SCM acquisition.  A V1 plan carries no
            # materialized broker identity and keeps its existing gate.
            from ._windows_scm_config_materialization import cross_validate_companion
            self._companion_broker_binding = cross_validate_companion(self, intent)
        self._companion = CompanionServiceInstaller(intent, self.intent, self.backend, seal=self._seal)
        receipt_core = (self._companion_broker_binding or {}).get("receipt_channel_core_sha256")
        if receipt_core is not None:
            from . import _windows_bootstrap_receipt_authority as receipt_authority
            from ._windows_bootstrap_receipt_channel import (
                WindowsReceiptChannelNative, WindowsReceiptPipeClientTransport)
            configuration = self._configuration
            document = receipt_authority.validate_receipt_channel_document(
                configuration._receipt_publication)
            signing = configuration._receipt_authority
            if (receipt_core != configuration._receipt_core
                    or receipt_core != receipt_authority.receipt_channel_core_sha256(document)
                    or document["expected_plan_sha256"] != self.intent.sha256
                    or document["primary_service_sid"].casefold() != intent.primary_service_sid.casefold()
                    or signing is None or document["verification_key_hex"] != signing.public_key.hex()
                    or configuration.receipt_identity_api is not configuration._receipt_api_seal):
                fail("COMPANION_RECEIPT_BIND", "receipt publication, original key or owner identity drifted")
            # Bind the SAME key pinned before configuration freeze before the
            # companion's first SCM effect.  The production transport uses a
            # native pipe adapter constructed here, never a caller callback.
            receipt_authority.bind_companion_receipt_authority(self, self._companion)
            native = (WindowsReceiptChannelNative() if self._seal is _SEAL
                      else getattr(self, "_test_receipt_pipe_native", None))
            if native is None:
                fail("COMPANION_RECEIPT_TRANSPORT_REQUIRED", "original receipt transport is unavailable")
            receipt_authority.CompanionReceiptAuthoritySession(
                installer=self._companion, identity_api=configuration.receipt_identity_api,
                transport_factory=lambda: WindowsReceiptPipeClientTransport(
                    pipe_name=document["pipe_name"], native=native))
        self._compare()  # the full static inventory/SCM proof precedes the first companion acquisition
        self._companion.prepare()
        self._companion.apply()
        self.state = "COMPANION_INSTALLED_START_BLOCKED"
        return {"state": self.state, "service_name": intent.service_name,
                "service_sid": self._companion.service_sid,
                "sid_type": self._companion.service_image["sid_type"],
                "primary_service_name": intent.primary_service_name,
                "primary_sid_type": self._companion.primary_image["sid_type"],
                "companion_plan_sha256": intent.sha256, "plan_sha256": self.intent.sha256,
                "native_start": "NOT_RUN"}

    def _verify_companion(self):
        installer = self._companion
        if installer is None:
            return
        if installer.state == "RESTORED":
            if not self.backend.service_absent(self.manager, installer.intent.service_name):
                fail("COMPANION_DELETE_UNKNOWN", "restored companion service name is not confirmed absent")
        elif installer.state in {"INSTALLED_STOPPED", "PARTIAL_KNOWN", "APPLYING", "RESTORING",
                                 "SERVICES_RUNNING", "SERVICES_STOPPED"}:
            installer.compare()
        elif installer.state in {"NEW", "PREPARED"}:
            # The companion attempt refused before its first SCM write; the
            # namespace must still be absent before any later comparison passes.
            if not self.backend.service_absent(self.manager, installer.intent.service_name):
                fail("COMPANION_EXISTS", "companion namespace changed after the refused install")
        else:
            # UNKNOWN or any other state proves nothing: fail closed and retain.
            fail("COMPANION_INSTALL_UNKNOWN", "companion install attempt state is neither absent nor installed")
        if installer.primary_image is not None:
            installer._verify_primary_untouched(
                None if self._lifecycle["phase"] == "NEVER" else self._lifecycle["primary"])

    def _compare(self):
        self.owner.check()
        if any(h.close_call is not None and not h.closed for h in self.owner.handles):
            fail("CLOSE_UNPROVEN", "an unfinished/failed original close forbids new transition or deletion")
        if self.children_state == "QUIESCENT_PROVEN":
            if not self._child_witness_proven():
                fail("CHILDREN_PROOF_UNBOUND",
                     "a proven-quiescent child diagnostic without the fence witness bound by THIS owner's "
                     "start is never accepted; the owned children remain unproven")
        elif self.children_state != "NEVER_STARTED":
            fail("CHILDREN_UNKNOWN", "live/unknown owned children forbid restore")
        self._compiler_transition_guard()
        self._check_sources_anchors()
        if self.intent.schema in {SCHEMA_V2, SCHEMA_V3}:
            self._configuration.check_original(self)
            self._configuration.compare_external()
        self._compare_bootstrap_request_pin()
        if "" not in self.nodes and not self.backend.absent(self.intent.prefix):
            fail("PREFIX_UNOWNED", "created or replaced prefix has no original acquired HANDLE")
        if self.service is not None:
            actual = self.backend.service_image(self.service)
            liveness = self._lifecycle["primary"]
            if self._lifecycle["phase"] == "NEVER":
                if (service_image_pinned_drift(actual, self.service_image)
                        or actual["state"] != 1 or actual["pid"] != 0 or actual.get("dependents")):
                    fail("SERVICE_DRIFT", "original service config/raw SD/status differs or is live")
                self.backend.compare_service_name(self.manager, self.intent.service_name, actual)
            else:
                drift = liveness_drift(actual, self.service_image, liveness)
                if drift:
                    fail("SERVICE_DRIFT", "original service differs outside the recorded liveness ("
                         + ",".join(drift) + ")")
                if liveness["state"] == 4:
                    process = self._lifecycle["processes"].get("primary")
                    if process is None or process.closed:
                        fail("PROCESS_HANDLE_UNRETAINED",
                             "a running owned service must stay bound to the ORIGINAL process HANDLE opened "
                             "at its start; re-opening a pid is never accepted as a birth witness")
                    if self.backend.process_birth(process) != liveness["birth"]:
                        fail("PROCESS_BIRTH_DRIFT",
                             "the retained service process HANDLE reports a creation time other than the "
                             "recorded original birth")
                    self.backend.compare_service_name_liveness(
                        self.manager, self.intent.service_name, actual, liveness)
                else:
                    self.backend.compare_service_name(self.manager, self.intent.service_name, actual)
        elif not self.backend.service_absent(self.manager, self.intent.service_name):
            fail("SERVICE_DRIFT", "unowned service exists; never adopt by name")
        self._verify_companion()
        # One pass indexes every owned child, so a directory check costs its own
        # child count rather than re-walking the whole owned namespace.
        children = {}
        for owned in self.nodes.values():
            children.setdefault(ntpath.dirname(owned.path), set()).add(ntpath.basename(owned.path))
        for relative, node in self.nodes.items():
            self._compare_node(node)
            if not node.image.directory:
                continue
            spec = self.runtime_mutable.get(relative)
            actual = self.backend.names(node.path)
            if spec is None:
                extras = actual - children.get(node.path, set())
                if relative == _DAEMON_HOME_RELATIVE and extras:
                    # The daemon-home exception is the ONLY unlisted namespace
                    # this owner may ever see: each name must be one closed
                    # cleanup name, one pinned read-only regular single-link
                    # non-reparse file, and carry this plan's state-policy ACL,
                    # under a settled stopped-and-exit-proven lifecycle.  A
                    # directory, a SQLite sidecar, control.json, a stage file, a
                    # foreign trustee or a DENY ACE stays preserved and refuses,
                    # exactly as every other unlisted child does.
                    self._observe_daemon_home_children(node, extras)
                    actual = actual - extras
                if actual != children.get(node.path, set()):
                    fail("EXTRA_CHILDREN", "new/unknown directory children are preserved")
                continue
            # A runtime-mutable directory may additionally hold exactly the
            # named broker-journal children.  Everything else -- including any
            # SQLite -wal/-shm sidecar -- is preserved and refuses restore.
            if actual - children.get(node.path, set()) - set(spec["children"]):
                fail("EXTRA_CHILDREN",
                     "unlisted child under a runtime-mutable directory is preserved; "
                     "SQLite sidecars and unknown ledger children are never auto-deleted")
            self._observe_runtime_children(relative, node.path, spec, actual)

    def _compare_bootstrap_request_pin(self):
        """Re-prove the V3 barrier request against its original static owner pin."""
        relative = self.intent.bootstrap_request_relative
        approved_path = self.intent.bootstrap_request
        approved_sha256 = self.intent.bootstrap_request_sha256
        approved_size = self.intent.bootstrap_request_size
        if approved_path is None:
            if relative is not None or approved_sha256 is not None or approved_size is not None:
                fail("BOOTSTRAP_REQUEST_PIN", "an absent request may not retain partial pin fields")
            return
        if type(relative) is not str or approved_path != self.intent.destination(relative):
            fail("BOOTSTRAP_REQUEST_PIN", "the absolute request path no longer equals its original relative intent")
        if approved_sha256 is None:
            broker = getattr(self._configuration, "broker", None)
            if type(broker) is dict:
                fail("BOOTSTRAP_REQUEST_PIN", "a barrier-enabled request cannot use the legacy path-only pin")
            if approved_size is not None:
                fail("BOOTSTRAP_REQUEST_PIN", "an unhashed request may not retain an approved size")
            return
        rows = [row for row in self.intent.files if row.path == relative]
        node = self.nodes.get(relative)
        if (self.intent.schema != SCHEMA_V3 or type(relative) is not str
                or not relative.startswith("profiles/")
                or type(approved_sha256) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", approved_sha256)
                or type(approved_size) is not int or not 1 <= approved_size <= MAX_BOOTSTRAP_REQUEST
                or len(rows) != 1 or rows[0].role != "runtime"
                or rows[0].size != approved_size or rows[0].sha256 != approved_sha256
                or node is None or node.image is None or node.image.directory
                or node.path != approved_path or node.image.size != approved_size
                or node.image.sha256 != approved_sha256 or relative in self.runtime_mutable):
            fail("BOOTSTRAP_REQUEST_PIN", "the V3 request is not one exact static path/size/SHA-256 owner pin")
        # The focused compare is intentionally repeated here even though the
        # full inventory pass below visits every node: lifecycle callers need an
        # explicit request-pin recheck at each Bootstrap._compare boundary.
        self._compare_node(node)

    def _observe_runtime_children(self, relative, path, spec, names_now):
        """Pre-destructive read-only proof of each approved present ledger child.

        Only a child this owner itself created through the audited
        provision_runtime_child path may ever be deleted later: its ORIGINAL
        creation identity must exist and the present object must still be that
        exact object.  A present child with no creation proof -- foreign,
        pre-existing, or created by a path this owner never audited, however
        exactly its name, kind or DACL matches -- is preserved and every later
        destructive phase refuses.  There is no name- or self-report-based
        cleanup at all.  The child is opened through this owner only for
        observation; its exact kind and inherited ledger security are verified,
        and its present identity is recorded so the later delete must find the
        same object.
        """
        for name in sorted(spec["children"]):
            if name not in names_now:
                continue
            proof = self._runtime_child_proofs.get((relative, name))
            if proof is None:
                fail("RUNTIME_CHILD_UNPROVEN",
                     "a ledger child exists that this owner never created through its audited "
                     "create path; foreign or pre-existing ledger objects are preserved and "
                     "restore is refused")
            child_path = ntpath.join(path, name)
            handle = self.backend.bridge_node(child_path, False)
            image = self.backend.image(handle, child_path, False)
            self._configuration.check_runtime_child(relative, name, image)
            handle.close()
            if image.identity != proof:
                fail("RUNTIME_CHILD_DRIFT",
                     "the ledger child is not the object this owner's audited create produced")
            self._runtime_children_observed[(relative, name)] = image.identity

    def _daemon_home_cleanup_allowed(self, relative):
        """Only a settled broker install may observe or clean daemon-home children.

        The ControlDaemon writes these files, and the only route by which a
        daemon ever ran under this owner is the W30 lifecycle of the installed
        primary/companion pair.  Without the broker there is no such route, so an
        unlisted service-state child is foreign.  A RUNNING or AMBIGUOUS phase, or
        a claimed STOP whose started processes never proved termination on their
        retained ORIGINAL process HANDLE, means a writer may still hold them.  No
        phase or exit claim here is a self-report: it is the same
        ``_lifecycle_exit_proven`` witness restore itself demands.
        """
        configuration = self._configuration
        return (relative == _DAEMON_HOME_RELATIVE
                and configuration is not None and getattr(configuration, "broker", None) is not None
                and self._lifecycle["phase"] == "STOPPED" and self._lifecycle_exit_proven())

    def _daemon_home_child_ceilings(self):
        """Closed trustee -> mask-ceiling map for one service-state child.

        The authority is THIS plan's pinned state policy, never the ACL the child
        reports about itself: the closed recipe format is re-validated, the
        service trustee must be the actual SCM-observed SID this owner installed,
        and the only additional trustee is the optional configured client, admitted
        at a read-only bit-subset ceiling.
        """
        from ._windows_scm_config_materialization import _state_policy
        configuration = self._configuration
        # Absent configuration/recipe/state_policy is not an authorization: the
        # closed validator below refuses it exactly as it refuses a malformed one.
        recipe = {} if configuration is None else configuration.recipe
        policy = recipe.get("state_policy", {})
        configured_sid = "" if configuration is None else configuration.service_sid
        try:
            _state_policy(policy)
        except BootstrapError as exc:
            fail("EXTRA_CHILDREN",
                 "the closed state policy that would authorize a daemon-home child ACL is unavailable: "
                 + str(exc))
        service_sid = self.service_sid
        if (type(service_sid) is not str or service_sid != configured_sid
                or not re.fullmatch(r"S-1-5-80-(\d+-){4}\d+", service_sid)):
            fail("EXTRA_CHILDREN", "the daemon-home ACL ceiling needs this owner's actual service SID")
        ceilings = {SY: None, BA: None, service_sid: None}
        if policy["client"] is not None:
            ceilings[policy["client"]["sid"]] = _DAEMON_HOME_READ_ONLY_CEILING
        return ceilings

    def _check_daemon_home_child(self, relative, name, image):
        """One closed cleanup child: pinned regular file plus closed owner/DACL.

        Kind, link count and reparse status are checked even though the bounded
        image read already refuses substitution, because this pass, not the
        reader, owns the deletion decision.  The security gate is structural:
        an approved owner and group, a present and non-empty DACL, no
        DENY or non-allow ACE, no trustee outside the closed plan set, and any
        configured client ACE within the read-only mask.
        """
        if relative != _DAEMON_HOME_RELATIVE or name not in _DAEMON_HOME_CLEANUP_FILES:
            fail("EXTRA_CHILDREN", "only the closed control.lock/docs-index/identity names under "
                 + _DAEMON_HOME_RELATIVE + " are ever cleaned; the unlisted child is preserved")
        if image.directory or image.links != 1 or image.attributes & 0x400:
            fail("EXTRA_CHILDREN", "a daemon-home cleanup child must be one pinned regular "
                 "single-link non-reparse file, never a directory or substitute")
        ceilings = self._daemon_home_child_ceilings()
        try:
            sd = decode_sd(image.raw_sd, allow_null_group=True)
        except BootstrapError as exc:
            fail("EXTRA_CHILDREN", "the daemon-home child descriptor is not one bounded owner/group/"
                 "DACL image parseable by this owner (no SACL, no object ACE): " + str(exc))
        if sd["owner"] not in {SY, BA, self.service_sid} or sd["group"] not in {None, SY, BA, self.service_sid}:
            fail("EXTRA_CHILDREN", "the daemon-home child has an unapproved owner or group")
        if not sd["control"] & 0x4 or not sd["aces"]:
            fail("EXTRA_CHILDREN", "the daemon-home child needs a present, non-empty explicit DACL")
        for kind, _flags, mask, sid in sd["aces"]:
            if kind != 0:
                fail("EXTRA_CHILDREN", "a DENY or non-allow ACE on a daemon-home child is never cleaned")
            if sid not in ceilings:
                fail("EXTRA_CHILDREN", "a foreign trustee ACE on a daemon-home child is never cleaned")
            ceiling = ceilings[sid]
            if ceiling is not None and mask & ~ceiling:
                fail("EXTRA_CHILDREN", "a daemon-home child ACE carries bits outside its pinned ceiling")

    def _observe_daemon_home_children(self, node, extras, *, recheck=False):
        """Pre-destructive read-only proof of every unlisted service-state child.

        Each name is one closed cleanup name, opened through this owner's own
        read-only acquisition, re-read as a bounded image and closed on every
        path; its object identity is recorded so the later DELETE pin must name
        the same object.  Nothing here adopts, repairs, closes a writer or
        deletes: an unallowed name, kind or ACL refuses and preserves it.
        """
        if not self._daemon_home_cleanup_allowed(node.relative):
            fail("EXTRA_CHILDREN",
                 "unlisted children under the daemon home are preserved unless this owner installed the "
                 "broker pair AND both started services proved actual termination after a settled STOP")
        if not extras <= _DAEMON_HOME_CLEANUP_FILES:
            fail("EXTRA_CHILDREN", "unknown daemon-home children are preserved")
        for name in sorted(extras):
            child_path = ntpath.join(node.path, name)
            try:
                handle = self.backend.bridge_node(child_path, False)
            except BootstrapError as exc:
                fail("EXTRA_CHILDREN", "the daemon-home child will not open read-only for this owner and is "
                     "preserved (cause " + str(exc.code) + ")")
            try:
                image = self.backend.image(handle, child_path, False)
                self._check_daemon_home_child(node.relative, name, image)
            except BootstrapError as exc:
                # A kind, link, path, reparse or security refusal is exactly the
                # disallowed-child case, and this pass ran no effect: it is
                # reported as EXTRA_CHILDREN so an unlisted child never hides a
                # different code, with the failed acquisition named as the cause.
                fail("EXTRA_CHILDREN", "the daemon-home child is not one closed pinned regular-file "
                     "cleanup candidate and is preserved (cause " + str(exc.code) + ")")
            finally:
                handle.close()
            key = (node.relative, name)
            if recheck and self._daemon_home_observed.get(key) != image.identity:
                fail("EXTRA_CHILDREN", "the daemon-home child changed since the pre-destructive comparison")
            self._daemon_home_observed[key] = image.identity

    def _cleanup_daemon_home_children(self, node, extras):
        """Delete each proven daemon-home child through its own fresh DELETE pin.

        Runs strictly before this owner touches the pinned service-state
        directory: a fresh compared DELETE acquisition, the same kind/link and
        security re-validation as the pre-destructive observation, the same
        object identity as that observation, then the disposition and the close
        through this owner.  A child that changed, was replaced, or no longer
        matches its ceiling is preserved and the pass refuses; no name-only or
        ACL-self-report cleanup exists, and none of these names is ever added to
        the runtime-mutable class.
        """
        for name in sorted(extras):
            child_path = ntpath.join(node.path, name)
            handle = None
            try:
                handle = self.backend.restore_node(child_path, False)
                image = self.backend.image(handle, child_path, False)
                self._check_daemon_home_child(node.relative, name, image)
                if self._daemon_home_observed.get((node.relative, name)) != image.identity:
                    fail("EXTRA_CHILDREN",
                         "the daemon-home child is not the object observed before deletion; it is preserved")
            except BootstrapError as exc:
                fail("EXTRA_CHILDREN", "the daemon-home child failed its fresh acquisition or pre-deletion "
                     "re-proof and is preserved (cause " + str(exc.code) + ")")
            else:
                self.backend.delete_node(handle)
            finally:
                if handle is not None:
                    handle.close()
            self._daemon_home_cleaned.append((node.relative, name, image.identity, image.size,
                                              image.sha256, digest(image.raw_sd)))

    def provision_runtime_child(self, relative, name):
        """The original owner's audited creation of one approved ledger child.

        This is the only path that can ever make a broker-journal ledger child
        deletable by this Bootstrap: the create runs through the owner's own
        audited SDK acquisition under the closed approved child security
        descriptor, the created object's identity is recorded as the creation
        proof, and observation plus deletion must each re-find that exact
        object.  One attempt per approved name per original owner, install-time
        only, before any runtime child observation.  Whether the ledger holds
        the broker journal's schema and anchor rows is the broker unit's
        contract; this owner binds only object identity and security.  The
        closed chain -- audited create plus the broker unit's own schema
        primitives plus a completion-proving normal journal open -- lives in
        _windows_bootstrap_ledger_provision.py and start_installed_services
        enforces it before any broker start; the provision_runtime_child_retained
        variant below keeps the original HANDLE retained for that chain.  A
        present ledger child this owner never created through one of these
        audited create paths has no proof, so restore preserves it and refuses;
        nothing is ever deleted by name.
        """
        return self._provision_runtime_child(relative, name, retain=False)

    def provision_runtime_child_retained(self, relative, name):
        """The original owner's audited CREATE_NEW whose original HANDLE is retained.

        Same one-shot creation-proof policy as provision_runtime_child, but the
        original acquisition stays open at access 0xC00E0000 (GENERIC READ|WRITE
        plus READ_CONTROL|WRITE_DAC|WRITE_OWNER, DELETE deliberately removed
        from the 0xC00F0000 write mask) and share READ|WRITE (no
        FILE_SHARE_DELETE), so the identity-preserving HANDLE pins the created
        object across the broker schema initialization.  Two independent halves
        matter, and both were needed: the HANDLE shares no DELETE, so a
        rename/delete open -- which must request DELETE -- is refused by the
        bidirectional share check while this HANDLE lives; and the HANDLE holds
        no DELETE itself, so any later open that lacks FILE_SHARE_DELETE (the
        broker journal's SQLite rw schema open at share READ|WRITE, per the
        upstream Windows VFS source; exact shipped SQLite version NOT_VERIFIED,
        and the broker's data-sharing pin) is no longer refused against it.
        Holding DELETE while sharing none would have blocked exactly those
        legitimate opens, which is the defect this closes.  Restore therefore
        deletes only through a fresh compared DELETE pin (see
        _cleanup_runtime_children).  The broker's attribute-only opens are exempt
        from the share check as NEW opens and prove nothing about replacement on
        their own.  Child substitution by another name still depends on the
        sealed ledger DACL plus fail-closed identity re-proof, never on this share
        mask alone.  Native Windows sharing behavior of the whole chain is NOT_RUN.
        """
        return self._provision_runtime_child(relative, name, retain=True)

    def _provision_runtime_child(self, relative, name, *, retain):
        self._guard({"INSTALLED_STOPPED_START_BLOCKED", "RUNTIME_READ_PINNED_START_BLOCKED",
                     "COMPANION_INSTALLED_START_BLOCKED"})
        if self.restore_started:
            fail("RUNTIME_CLASS_LATE", "ledger provisioning is install-time, never restore-time")
        spec = self.runtime_mutable.get(relative)
        if (type(name) is not str or spec is None or spec["kind"] != "directory"
                or name not in spec["children"]):
            fail("RUNTIME_CHILD_UNKNOWN", "only an approved child of the sealed ledger directory "
                 "can be provisioned")
        if (relative, name) in self._runtime_child_proofs:
            fail("RUNTIME_CHILD_NO_REPEAT", "one audited original provisioning per ledger child")
        parent = self.nodes.get(relative)
        if parent is None or parent.image is None or not parent.image.directory:
            fail("RUNTIME_CHILD_UNKNOWN", "the ledger directory needs its original pinned HANDLE")
        self._compare_node(parent)
        child_path = ntpath.join(parent.path, name)
        # READ|WRITE sharing, no DELETE grant and no FILE_SHARE_DELETE: see
        # provision_runtime_child_retained for the full sharing contract.
        extra = {"share": 3, "no_delete": True} if retain else {}
        try:
            # CREATE_NEW under the exact approved descriptor: a pre-existing
            # object of the same name is refused, never adopted or replaced.
            handle = self.backend._open(child_path, False, write=True, create=True,
                                        raw_sd=spec["children"][name], **extra)
        except BaseException as exc:
            if (self.owner.uncertain or any(h.state in {"UNKNOWN", "PENDING"} for h in self.owner.handles)
                    or any(c.state in {"UNKNOWN", "INVOKING"} for c in self.owner.calls)):
                self.state, self.owner.uncertain = "UNKNOWN", True
            raise BootstrapError(getattr(exc, "code", "RUNTIME_CHILD_PROVISION_UNKNOWN"),
                                 str(exc), owner=self) from exc
        if retain:
            self._runtime_child_handles[(relative, name)] = handle
        try:
            image = self.backend.image(handle, child_path, False)
            self._configuration.check_runtime_child(relative, name, image)
            if image.size != 0 or image.sha256 != digest(b""):
                fail("RUNTIME_CHILD_DRIFT",
                     "the audited CREATE_NEW returned a ledger object that is not empty")
            if not retain:
                handle.close()
        except BaseException as exc:
            # The create effect already happened; without recorded proof this
            # owner can never delete the object, so the pass ends UNKNOWN and
            # retained rather than pretending a clean refusal.
            if not self.owner.uncertain:
                self.state, self.owner.uncertain = "UNKNOWN", True
            raise BootstrapError(getattr(exc, "code", "RUNTIME_CHILD_PROVISION_UNKNOWN"),
                                 str(exc), owner=self) from exc
        self._runtime_child_proofs[(relative, name)] = image.identity
        self._runtime_children_observed[(relative, name)] = image.identity
        return {"state": self.state, "relative": relative, "name": name, "child_path": child_path,
                "identity_proven": True, "raw_sd_sha256": digest(image.raw_sd)}

    def _await_service_delete(self):
        await_scm_name_removal(self.backend, self.manager, self.intent.service_name, self.service_image)

    def restore(self):
        acknowledged_phase = self._acknowledged_pin_close()
        resuming = acknowledged_phase == "restore"
        if self._lifecycle["phase"] in {"RUNNING", "AMBIGUOUS"}:
            fail("LIFECYCLE_RUNNING_RESTORE_REFUSED",
                 "restore refuses while an owned service is running or a start/stop attempt is ambiguous")
        if self._lifecycle["phase"] == "STOPPED" and not self._lifecycle_exit_proven():
            fail("LIFECYCLE_EXIT_UNPROVEN",
                 "a claimed stop is restorable only when the retained original process HANDLE of every "
                 "started service proved actual termination; an SCM stopped report alone does not")
        self._guard({"INSTALLED_STOPPED_START_BLOCKED", "PARTIAL_KNOWN", "RUNTIME_READ_PINNED_START_BLOCKED",
                     "RESTORE_PRE_DESTRUCTIVE", "COMPANION_INSTALLED_START_BLOCKED",
                     "SERVICE_LIFECYCLE_STOPPED"})
        if (self.restore_started and not resuming) or not self.apply_started:
            fail("RESTORE_NO_REPEAT", "original one-shot restore only; no JSON/name adoption")
        try:
            self._compare()  # all comparisons precede the first destructive call
        except BaseException as exc:
            self.state = "UNKNOWN"
            self.owner.uncertain = True
            raise BootstrapError(getattr(exc, "code", "RESTORE_COMPARE_UNKNOWN"), str(exc), owner=self) from exc
        self.restore_started, self.state = True, "RESTORING"
        try:
            if self._companion is not None and not self._companion_restored:
                # The same original owner discharges the companion lifecycle --
                # strict re-comparison of both services included -- before this
                # owner may delete the primary service or any install-tree node.
                if self._companion.state in {"INSTALLED_STOPPED", "PARTIAL_KNOWN",
                                             "SERVICES_STOPPED"}:
                    self._companion.restore()
                elif self._companion.state not in {"NEW", "PREPARED"}:
                    fail("COMPANION_INSTALL_UNKNOWN",
                         "companion install attempt cannot be restored from this state")
                # NEW/PREPARED wrote no companion resource; the preceding
                # comparison already proved the namespace absent.
                self._companion_restored = True
            # A compiler-input writer is already closed, so its new DELETE pin
            # and runtime-pin close follow the same order as after a handoff.
            if self.handoff_started or any(node.compiler_readonly_swapped
                                           for node in self.nodes.values()):
                self._restore_phase = "ACQUIRE_DELETE" if not resuming else "PRE_DESTRUCTIVE_CLOSE"
                for node in self.nodes.values():
                    if not node.handle.closed or node.delete_handle is not None:
                        continue
                    if self._runtime_mutable_file(node) or self._runtime_namespace_protected(node):
                        # The mutable FILE pin shares only READ|WRITE and holds no
                        # DELETE access, so no DELETE pin can exist beside it.  The
                        # ordered owner transition is: open a bridge (READ access,
                        # READ|WRITE|DELETE sharing) on the SAME object while the
                        # runtime pin is still live, prove the bridge names it, then
                        # known-close the runtime pin, acquire the compared DELETE
                        # pin beside the bridge, and known-close the bridge last.
                        # What continuity here proves is OBJECT identity: an
                        # original owner HANDLE keeps the pinned object alive and
                        # identifiable for the whole transition, and every step
                        # below re-proves identity, final path, kind and raw SD
                        # against the original pin before any destructive call.
                        # It does NOT OS-lock the NAME: the bridge's own share
                        # mask admits another principal's DELETE-privileged open
                        # once the share=3 pin is closed, and an open on the
                        # parent directory pin never locks a child.  A rename,
                        # delete or recreate of the directory entry inside that
                        # window is not prevented by this handle. If a substitute
                        # remains at the next acquisition, its identity differs
                        # from the original pin and the pass ends UNKNOWN; a
                        # transient swap followed by swap-back is not excluded
                        # by these comparisons. Namespace protection must not
                        # be inferred from this test. Native Windows behaviour
                        # across that window remains NOT_RUN.
                        # A bridge still open from an interrupted handoff already
                        # pins this same object for the transition and is reused;
                        # an original owner HANDLE is never dropped from its slot.
                        if node.bridge_handle is None or node.bridge_handle.closed:
                            node.bridge_handle = self.backend.bridge_node(node.path,
                                                                          node.image.directory)
                        self._refresh_node_binding(node)
                        self._compare_node(node)
                    else:
                        node.delete_handle = self.backend.restore_node(node.path, node.image.directory)
                        self._refresh_node_binding(node)
                        self._compare_node(node)
                self._compare()  # every closed-writer object has a compared successor pin
                self._restore_phase = "PRE_DESTRUCTIVE_CLOSE"
                for node in reversed(tuple(self.nodes.values())):
                    runtime = node.runtime_handle
                    if runtime is not None and not runtime.closed:
                        self._close_pin(node, "runtime_handle", "restore")
                    if (node.handle.closed and node.delete_handle is None
                            and (self._runtime_mutable_file(node)
                                 or self._runtime_namespace_protected(node))):
                        # The runtime pin's close is now known, and the bridge keeps
                        # pinning the original object.  That no runtime writer
                        # remains on the file is proven by the DELETE acquisition
                        # itself: a still-joined writer sharing only READ|WRITE (as
                        # SQLite does) rejects this open with a sharing violation,
                        # which leaves this owner UNKNOWN with every object retained
                        # and is never retried.
                        # A runtime-mutable or ancestor-of-runtime DIRECTORY uses the
                        # same ordered transition: its share READ|WRITE no-DELETE pin
                        # can never hold DELETE access itself, so the compared DELETE
                        # pin is acquired only after that pin's known close and beside
                        # the bridge, which is what keeps an owner HANDLE on the object
                        # across the whole window.  Skipping this step would leave the
                        # directory with no successor pin at all (PIN_GAP) and would
                        # silently downgrade a protected directory to the static
                        # DELETE-pin route it is meant to avoid.
                        node.delete_handle = self.backend.restore_node(node.path, node.image.directory)
                        self._refresh_node_binding(node)
                        self._compare_node(node)
                    bridge = node.bridge_handle
                    if bridge is not None and not bridge.closed:
                        self._close_pin(node, "bridge_handle", "restore")
                self._compare()  # every closed runtime pin has a known original DELETE successor
            self._restore_phase = "DESTRUCTIVE"
            if self.service is not None:
                self.backend.delete_service(self.service)
                self.service.close()
                self._await_service_delete()
            removed = set()
            # parent path -> {child path: child basename}; a directory check then costs
            # only its own children, where it used to rescan every owned node.
            children = {}
            for owned in self.nodes.values():
                children.setdefault(ntpath.dirname(owned.path), {})[owned.path] = ntpath.basename(owned.path)
            for node in sorted(self.nodes.values(), key=lambda n: (len(n.path), n.path), reverse=True):
                self._compare_node(node)
                spec = self.runtime_mutable.get(node.relative) if node.image.directory else None
                expected_names = {name for path, name in children.get(node.path, {}).items()
                                  if path not in removed}
                names_now = self.backend.names(node.path) if node.image.directory else set()
                if node.image.directory and spec is None:
                    extras = names_now - expected_names
                    if node.relative == _DAEMON_HOME_RELATIVE and extras:
                        # Each closed daemon-home child is re-proved and deleted
                        # through its own fresh compared DELETE pin BEFORE this
                        # owner touches the pinned directory itself.  The
                        # runtime-mutable class, the store's SQLite sidecars and
                        # every other name stay outside this set: they are never
                        # pre-created, never registered, and never auto-deleted.
                        self._observe_daemon_home_children(node, extras, recheck=True)
                        self._cleanup_daemon_home_children(node, extras)
                        names_now = self.backend.names(node.path)
                    if names_now != expected_names:
                        fail("EXTRA_CHILDREN", "unexpected children appeared during restore; preserve them")
                if spec is not None:
                    if names_now - expected_names - set(spec["children"]):
                        fail("EXTRA_CHILDREN",
                             "unlisted child appeared under a runtime-mutable directory during restore")
                    self._cleanup_runtime_children(node, spec, names_now)
                    if self.backend.names(node.path) != expected_names:
                        fail("EXTRA_CHILDREN", "runtime ledger children did not close under this owner")
                handle = node.delete_handle if node.handle.closed else node.handle
                self.backend.delete_node(handle)
                handle.close()
                removed.add(node.path)
            if not self.backend.absent(self.intent.prefix):
                fail("PREFIX_DELETE_UNKNOWN", "original namespace is not confirmed absent")
            self.owner.close_all()
            self.state = "RESTORED"
            if self in _retained:
                _retained.remove(self)
            return {"state": "RESTORED", "authority": "ORIGINAL_IN_PROCESS_INSTALLER",
                    "source_archives_preserved": True, "native_start": "NOT_RUN"}
        except BaseException as exc:
            try:
                known_ack = self._known_pin_close()
            except BaseException:
                known_ack = False
            if known_ack:
                self._pin_close_ack = (self._pin_close, self._pin_close.handle.close_call,
                                       self._pin_close.handle.close_call.scalar)
                self.state = "RESTORE_CLOSE_ACK_PENDING"
                raise BootstrapError("CLOSE_ACK_REQUIRED", str(exc), owner=self) from exc
            self.state = "UNKNOWN"
            self.owner.uncertain = True
            raise BootstrapError("RESTORE_UNKNOWN", str(exc), owner=self) from exc

    def _cleanup_runtime_children(self, node, spec, names_now):
        """Hold-and-clean exactly this owner's audited-provisioned ledger children
        before their parent.

        Both services are already proven stopped with no process by the
        preceding comparisons, so no writer can hold these children.  Only a
        child whose original creation THIS owner audited is ever touched: the
        fresh owner-acquired delete pin must name the object recorded at
        creation and re-observed pre-destructively, under the inherited closed
        ledger security, before it is marked deleted and closed through this
        owner.  Any other present child already made the preceding comparison
        fail and is preserved.  The cleaned list is retained as restore
        evidence.
        """
        for name in sorted(spec["children"]):
            if name not in names_now:
                continue
            proof = self._runtime_child_proofs.get((node.relative, name))
            if proof is None:
                fail("RUNTIME_CHILD_UNPROVEN",
                     "only a ledger child this owner provisioned through its audited create "
                     "path may be deleted; anything else is preserved")
            child_path = ntpath.join(node.path, name)
            retained = self._runtime_child_handles.get((node.relative, name))
            if retained is not None and not retained.closed:
                # The retained HANDLE never carries DELETE (that grant would
                # conflict with every non-DELETE-sharing open, the broker's rw
                # journal included), so deletion runs through a fresh compared
                # DELETE pin.  Object-identity continuity across the close/
                # reopen window uses an owner bridge HANDLE acquired WHILE the
                # retained HANDLE is still open: it keeps the created object
                # referenced, so its volume+file id cannot be recycled to a
                # different object before the pin names it again.  Retained
                # image, creation proof, pre-destructive observation, bridge and
                # fresh pin must all name ONE object or nothing is deleted.
                # Any other surviving handle that does not share DELETE makes the
                # pin open fail by the bidirectional sharing rules, and a
                # swap-back inside the window is NOT excluded: both limits are
                # native-NOT_RUN, never claimed as OS locks.
                bridge = self.backend.bridge_node(child_path, False)
                try:
                    bridge_image = self.backend.image(bridge, child_path, False)
                    image = self.backend.image(retained, child_path, False)
                    self._configuration.check_runtime_child(node.relative, name, image)
                    observed = self._runtime_children_observed.get((node.relative, name))
                    if (observed is None or image.identity != observed or image.identity != proof
                            or bridge_image.identity != image.identity
                            or bridge_image.raw_sd != image.raw_sd):
                        fail("RUNTIME_CHILD_DRIFT",
                             "the retained CREATE_NEW HANDLE and the bridge no longer name the same "
                             "observed ledger object")
                    retained.close()
                    handle = self.backend.restore_node(child_path, False)
                    try:
                        fresh = self.backend.image(handle, child_path, False)
                        if (fresh.identity != bridge_image.identity
                                or fresh.raw_sd != bridge_image.raw_sd
                                or fresh.identity != proof):
                            fail("RUNTIME_CHILD_SWAP",
                                 "the fresh DELETE pin names a different object than the retained "
                                 "original; the created object is preserved and nothing is deleted")
                        self.backend.delete_node(handle)
                    finally:
                        handle.close()
                    self._runtime_children_cleaned.append((node.relative, name, fresh.identity,
                                                           fresh.size, fresh.sha256, digest(fresh.raw_sd)))
                finally:
                    bridge.close()
                continue
            handle = self.backend.restore_node(child_path, False)
            image = self.backend.image(handle, child_path, False)
            self._configuration.check_runtime_child(node.relative, name, image)
            observed = self._runtime_children_observed.get((node.relative, name))
            if observed is None or image.identity != observed or image.identity != proof:
                fail("RUNTIME_CHILD_DRIFT", "the ledger child is not the object observed before deletion")
            self.backend.delete_node(handle)
            handle.close()
            self._runtime_children_cleaned.append((node.relative, name, image.identity,
                                                   image.size, image.sha256, digest(image.raw_sd)))

    def abandon_readonly(self):
        self._guard({"PREPARED_READONLY", "PREPARE_REFUSED"})
        if self.apply_started:
            fail("ORIGINAL_OWNER", "installed resources require compare-and-restore")
        try:
            self.owner.close_all()
            self.state = "CLOSED_READONLY"
            if self in _retained:
                _retained.remove(self)
        except BaseException as exc:
            self.state = "UNKNOWN"
            self.owner.uncertain = True
            raise BootstrapError("CLOSE_UNKNOWN", str(exc), owner=self) from exc

    def acknowledge_configuration(self):
        """Original cached-success metadata only; never repeats a native setter."""
        from ._windows_scm_config_materialization import acknowledge_configuration
        return acknowledge_configuration(self)

    def load_configurations(self):
        """Normal four loaders under the original SYSTEM actor; no start/issuer."""
        from ._windows_scm_config_materialization import load_configurations
        return load_configurations(self)

    def start_installed_services(self, *, approved_plan_sha256, approved_companion_plan_sha256):
        """Bounded W30 lifecycle: start the installed companion, then the primary.

        Only this original in-process owner, presenting both exact approved plan
        digests it installed with, can start the installed pair; the lifecycle
        module states the full contract.  No receipt, daemon message or caller
        flag can substitute for the plan-digest authority, and nothing here
        changes an installed service security descriptor or SID pin.
        """
        from ._windows_bootstrap_service_lifecycle import start_installed_services
        return start_installed_services(self, approved_plan_sha256=approved_plan_sha256,
                                        approved_companion_plan_sha256=approved_companion_plan_sha256)

    def stop_installed_services(self, *, approved_plan_sha256, approved_companion_plan_sha256):
        """Stop the owned pair using the lifecycle's receipt-aware ordering."""
        from ._windows_bootstrap_service_lifecycle import stop_installed_services
        return stop_installed_services(self, approved_plan_sha256=approved_plan_sha256,
                                       approved_companion_plan_sha256=approved_companion_plan_sha256)

    def compare_installed_services(self):
        """Service-scoped read-only comparison of both installed services."""
        from ._windows_bootstrap_service_lifecycle import compare_installed_services
        return compare_installed_services(self)

    def provision_broker_claim_ledger(self, *, identity_api=None, state_directory=None,
                                      provision_generation=1):
        """Create and initialize the broker claim ledger as this original owner.

        Thin owner-level entry to the closed chain in
        _windows_bootstrap_ledger_provision.py: audited CREATE_NEW with the
        original HANDLE retained, the broker unit's own _open_db primitive for
        the current pinned schema, the provisioning binding written and read
        back through the retained HANDLE, exact fileID/parent/ACL re-proved
        before and after the SQLite writes, and completion proven only by an
        independent normal BrokerEffectClaimJournal open.  identity_api and
        state_directory exist for the software fixture (the model where object
        bytes live); production uses the frozen broker config values and the
        native identity API.
        """
        from ._windows_bootstrap_ledger_provision import provision_broker_claim_ledger
        return provision_broker_claim_ledger(self, identity_api=identity_api,
                                             state_directory=state_directory,
                                             provision_generation=provision_generation)


def retained_bootstrap_owners():
    return tuple(_retained)


def prepare(raw):
    """Native read-only prepare. Returns original owner, not wire authority."""
    with _lock:
        if _retained:
            fail("ORIGINAL_OWNER_RETAINED", "finish original installer before a new query/acquisition")
        intent = parse_plan(raw)
        backend = _Windows()
        return Bootstrap(intent, backend, seal=_SEAL).prepare()


def inspect(raw):
    original = prepare(raw)
    result = original.preview()
    original.abandon_readonly()
    return result


# Windows SDK winsvc.h/winnt.h/fileapi.h ABI. Fixed-width scalars also make
# software layout tests meaningful on a non-Windows development host.
class _FileTime(C.Structure):
    _fields_ = [("low", DWORD), ("high", DWORD)]


class _FileInfo(C.Structure):
    _fields_ = [("attributes", DWORD), ("creation", _FileTime), ("access", _FileTime),
                ("write", _FileTime), ("volume", DWORD), ("size_high", DWORD),
                ("size_low", DWORD), ("links", DWORD), ("index_high", DWORD),
                ("index_low", DWORD)]


class _FileIdInfo(C.Structure):
    _fields_ = [("volume", C.c_uint64), ("file_id", C.c_ubyte * 16)]


class _SecurityAttributes(C.Structure):
    _fields_ = [("length", DWORD), ("descriptor", HANDLE), ("inherit", BOOL)]


class _QueryConfig(C.Structure):
    _fields_ = [("service_type", DWORD), ("start_type", DWORD), ("error_control", DWORD),
                ("binary", HANDLE), ("group", HANDLE), ("tag", DWORD),
                ("dependencies", HANDLE), ("account", HANDLE), ("display", HANDLE)]


class _ServiceStatus(C.Structure):
    _fields_ = [(n, DWORD) for n in ("service_type", "state", "controls", "win32_exit",
                "service_exit", "checkpoint", "wait_hint", "pid", "flags")]


class _Dependent(C.Structure):
    _fields_ = [("name", HANDLE), ("display", HANDLE), ("status", DWORD * 7)]


class _Disposition(C.Structure):
    _fields_ = [("delete_file", C.c_ubyte)]


class _ControlStatus(C.Structure):
    # The legacy 7-DWORD SERVICE_STATUS buffer that ControlService writes.
    _fields_ = [(n, DWORD) for n in ("service_type", "state", "controls", "win32_exit",
                "service_exit", "checkpoint", "wait_hint")]


class _SidInfo(C.Structure):
    _fields_ = [("value", DWORD)]


class _PrivilegesInfo(C.Structure):
    _fields_ = [("names", HANDLE)]


class _FailureActions(C.Structure):
    _fields_ = [("reset", DWORD), ("reboot", HANDLE), ("command", HANDLE),
                ("count", DWORD), ("actions", HANDLE)]


class _Action(C.Structure):
    _fields_ = [("kind", DWORD), ("delay", DWORD)]


class _Luid(C.Structure):
    _fields_ = [("low", DWORD), ("high", C.c_int32)]


class _FindData(C.Structure):
    _fields_ = [("attributes", DWORD), ("creation", _FileTime), ("access", _FileTime),
                ("write", _FileTime), ("size_high", DWORD), ("size_low", DWORD),
                ("reserved0", DWORD), ("reserved1", DWORD),
                ("name", C.c_uint16 * 260), ("alternate", C.c_uint16 * 14)]


class _StartupInfoW(C.Structure):
    _fields_ = [("cb", DWORD), ("reserved", C.c_wchar_p), ("desktop", C.c_wchar_p),
        ("title", C.c_wchar_p), ("x", DWORD), ("y", DWORD), ("x_size", DWORD),
        ("y_size", DWORD), ("x_chars", DWORD), ("y_chars", DWORD), ("fill", DWORD),
        ("flags", DWORD), ("show", C.c_uint16), ("reserved_size", C.c_uint16),
        ("reserved_bytes", C.POINTER(C.c_ubyte)), ("stdin", HANDLE), ("stdout", HANDLE),
        ("stderr", HANDLE)]


class _StartupInfoExW(C.Structure):
    _fields_ = [("startup", _StartupInfoW), ("attributes", C.c_void_p)]


class _ProcessInformation(C.Structure):
    _fields_ = [("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]


def _raw_process_information_handle(structure, field):
    """Read the original ctypes HANDLE output with one explicit NULL convention."""
    if type(structure) is not _ProcessInformation or field not in {"process", "thread"}:
        fail("COMPILER_CREATE_OUTPUT", "original PROCESS_INFORMATION field required")
    value = getattr(structure, field)
    if value is None:
        return 0
    if type(value) is not int or not 0 < value < (1 << 64) - 1:
        fail("COMPILER_CREATE_OUTPUT", "original PROCESS_INFORMATION handle is not a legal non-NULL HANDLE")
    return value


class _JobBasicLimit(C.Structure):
    _fields_ = [("per_process_user_time", C.c_int64), ("per_job_user_time", C.c_int64),
        ("limit_flags", DWORD), ("minimum_working_set", C.c_size_t),
        ("maximum_working_set", C.c_size_t), ("active_process_limit", DWORD),
        ("affinity", C.c_size_t), ("priority_class", DWORD), ("scheduling_class", DWORD)]


class _IoCounters(C.Structure):
    _fields_ = [("read_operations", C.c_uint64), ("write_operations", C.c_uint64),
        ("other_operations", C.c_uint64), ("read_bytes", C.c_uint64),
        ("write_bytes", C.c_uint64), ("other_bytes", C.c_uint64)]


class _JobExtendedLimit(C.Structure):
    _fields_ = [("basic", _JobBasicLimit), ("io", _IoCounters),
        ("process_memory_limit", C.c_size_t), ("job_memory_limit", C.c_size_t),
        ("peak_process_memory", C.c_size_t), ("peak_job_memory", C.c_size_t)]


class _JobAccounting(C.Structure):
    _fields_ = [("total_user_time", C.c_int64), ("total_kernel_time", C.c_int64),
        ("this_period_user_time", C.c_int64), ("this_period_kernel_time", C.c_int64),
        ("total_page_faults", DWORD), ("total_processes", DWORD), ("active_processes", DWORD),
        ("total_terminated_processes", DWORD)]


# Process rights for the W30 fence bind: the access documented as required by
# AssignProcessToJobObject (PROCESS_TERMINATE + PROCESS_SET_QUOTA) plus the
# same query-plus-synchronize surface the retained lifecycle HANDLE uses.  The
# fence witness never calls TerminateProcess; terminate is requested only
# because the kernel assignment itself requires it, and the HANDLE is closed
# when the fence retires.
FENCE_PROCESS_RIGHTS = 0x0001 | 0x0100 | 0x1000 | 0x100000


# Event-object rights exactly as the object manager spells them (winbase.h /
# [MS-DTYP] section on object-specific rights): EVENT_QUERY_STATE 0x0001,
# EVENT_MODIFY_STATE 0x0002 and SYNCHRONIZE 0x00100000.  The SYNCHRONIZE bit is
# the generic right 0x00100000, NOT 0x00000010: an ACE that grants 0x10 on an
# event hands out a bit the event type does not define, so its holder can
# neither WaitForSingleObject (the kernel requires SYNCHRONIZE) nor SetEvent
# (it requires EVENT_MODIFY_STATE).  A barrier DACL written with 0x10 therefore
# cannot be waited on at all on a real host, which is why these literals are
# pinned here instead of being restated per call site.
EVENT_RIGHT_QUERY_STATE = 0x00000001
EVENT_RIGHT_MODIFY_STATE = 0x00000002
EVENT_RIGHT_SYNCHRONIZE = 0x00100000
TOKEN_QUERY_RIGHTS = 0x00000008
TOKEN_GROUPS_CLASS = 2
TOKEN_USER_CLASS = 1
SE_GROUP_ENABLED = 0x00000004
# SE_GROUP_LOGON_ID marks the one group SID that identifies the logon session
# the token belongs to (S-1-5-5-X-Y).  It is the anchor this owner can name for
# its own barrier objects: it is unique to this logon session, so a service
# started by the SCM - which always gets its own logon session - never holds it.
SE_GROUP_LOGON_ID = 0xA0000000
LOGON_SID_TEXT = r"S-1-5-5-\d+-\d+"


class _SidAndAttributes(C.Structure):
    _fields_ = [("sid", C.c_void_p), ("attributes", DWORD)]


class _TokenGroups(C.Structure):
    """TOKEN_GROUPS header; the variable array starts at the aligned offset."""
    _fields_ = [("count", DWORD), ("first", _SidAndAttributes)]


class _ProcessEntry32W(C.Structure):
    # Exact documented PROCESSENTRY32W (MSVC x64): the structure ENDS at
    # szExeFile[MAX_PATH]; no member follows it.  The documentation requires
    # the caller's dwSize to equal sizeof(PROCESSENTRY32W) -- 568 bytes,
    # alignment 8 on Win64.  The earlier layout declared a phantom trailing
    # WCHAR[256] member, so the owner passed an oversized dwSize of 1080 and
    # violated that documented contract; whether a particular Windows build
    # rejects an oversized dwSize, and with which error, is native behavior
    # this offline suite has NOT_RUN and does not claim.  The software-side
    # regression is pinned in tests/test_windows_original_owner_restore_fence_abi.py.
    # exe_file is declared as raw 2-byte units rather than c_wchar because
    # Windows WCHAR is 2 bytes while the macOS test host's c_wchar is 4; the
    # snapshot reads only pid/parent_pid and never the name bytes.
    _fields_ = [("size", DWORD), ("usage", DWORD), ("pid", DWORD),
                ("default_heap", C.c_size_t), ("module_count", DWORD),
                ("thread_count", DWORD), ("parent_pid", DWORD),
                ("priority_class_base", C.c_int32), ("flags", DWORD),
                ("exe_file", C.c_uint16 * 260)]


_JOB_PROCESS_ID_LIST_TYPES = {}


def _job_process_id_list_type(capacity):
    # JOBOBJECT_BASIC_PROCESS_ID_LIST with a bounded inline pid array.
    built = _JOB_PROCESS_ID_LIST_TYPES.get(capacity)
    if built is None:
        built = type("_JobProcessIdList" + str(capacity), (C.Structure,),
                     {"_fields_": [("assigned", DWORD), ("listed", DWORD),
                                    ("pids", C.c_size_t * capacity)]})
        _JOB_PROCESS_ID_LIST_TYPES[capacity] = built
    return built


class _HandleSlot:
    def __init__(self, structure, field):
        self.structure, self.field = structure, field

    @property
    def value(self):
        return _raw_process_information_handle(self.structure, self.field)


def _bounded_string(buffer, used, pointer, *, multi=False):
    if pointer is None:
        return () if multi else ""
    base = C.addressof(buffer)
    if (type(pointer) is not int or pointer % 2 or not base <= pointer < base + used
            or used > C.sizeof(buffer)):
        fail("SDK_POINTER", "SCM string pointer outside its original output buffer")
    raw = C.string_at(pointer, used - (pointer - base))
    values, cursor = [], 0
    while cursor + 2 <= len(raw):
        end = next((n for n in range(cursor, len(raw) - 1, 2) if raw[n:n + 2] == b"\0\0"), -1)
        if end < 0:
            break
        text = raw[cursor:end].decode("utf-16-le", "strict")
        if not multi:
            return text
        if not text:
            return tuple(values)
        values.append(text)
        if len(values) > 128:
            break
        cursor = end + 2
    fail("SDK_POINTER", "unterminated bounded SCM string/multi-string")


RUNTIME_STATUS_COUNTERS = ("win32_exit", "service_exit", "checkpoint", "wait_hint")
# The full QueryServiceStatusEx runtime-counter set the SCM legitimately changes
# on its own once an owned service has been started.  Used only by liveness_drift
# below, and only ever paired with an owner-recorded liveness observation; the
# stopped-only service_image_pinned_drift projection above intentionally keeps
# its narrower RUNTIME_STATUS_COUNTERS tolerance.
LIVENESS_STATUS_COUNTERS = ("state", "controls", "win32_exit", "service_exit",
                            "checkpoint", "wait_hint", "pid")


def _service_status_drift(actual, expected):
    # The status tuple must be exactly the nine DWORD members of _ServiceStatus;
    # a differently shaped, non-tuple or non-DWORD status is malformed drift
    # (fail closed).  Of the members only the runtime exit/checkpoint/wait-hint
    # counters may change; service type, state, controls, pid and flags match exactly.
    names = tuple(name for name, _ in _ServiceStatus._fields_)
    if (type(actual) is not tuple or type(expected) is not tuple
            or len(actual) != len(names) or len(expected) != len(names)):
        return True
    for name, a, e in zip(names, actual, expected):
        if type(a) is not int or not 0 <= a <= 0xFFFFFFFF:
            return True
        if type(e) is not int or not 0 <= e <= 0xFFFFFFFF:
            return True
        if name not in RUNTIME_STATUS_COUNTERS and a != e:
            return True
    return False


def service_image_pinned_drift(actual, expected):
    # Names of service-image fields differing beyond the allowed variance.  Only
    # the QueryServiceStatusEx runtime exit/checkpoint/wait-hint counters inside
    # the status tuple may vary between queries of a stopped owned service; every
    # static config field, raw security descriptor, account/SID binding, the
    # top-level state/pid, the dependents tuple and every other status member
    # must match exactly.  A differing key set, a missing status or a malformed
    # status tuple is itself drift.
    if set(actual) != set(expected):
        return sorted(set(actual) ^ set(expected))
    drift = [k for k in expected if k != "status" and actual[k] != expected[k]]
    if "status" not in actual or _service_status_drift(actual["status"], expected["status"]):
        drift.append("status")
    return sorted(drift)


def liveness_drift(actual, expected, liveness):
    """Field names of drift for a service whose liveness this owner recorded.

    Unlike service_image_pinned_drift this projection tolerates every
    QueryServiceStatusEx runtime counter (current state, controls accepted, the
    two exit codes, checkpoint, wait hint and process id) that Windows itself
    legitimately changes across a start/stop of an owned service.  The
    tolerance is bounded, never free: the observed state and pid must match the
    liveness observation this owner recorded exactly (RUNNING with the recorded
    pid, or STOPPED with pid zero), the status tuple must be the nine DWORD
    members and must mirror the top-level state/pid, and every static config
    field, the raw service SD, the dependents tuple, the service type and the
    status service-flags member stay pinned exactly.  The creation time (birth)
    of a recorded running pid is a separate actual GetProcessTimes witness the
    lifecycle owner performs; it is never inferred from these fields.
    """
    if (type(liveness) is not dict or set(liveness) != {"state", "pid", "birth"}
            or type(liveness["state"]) is not int or liveness["state"] not in {1, 4}
            or type(liveness["pid"]) is not int or not 0 <= liveness["pid"] <= 0xFFFFFFFF
            or type(liveness["birth"]) is not int or not 0 <= liveness["birth"] < 1 << 64
            or (liveness["state"] == 4) != (liveness["pid"] > 0)
            or (liveness["state"] == 4) != (liveness["birth"] > 0)):
        return ["liveness"]
    if set(actual) != set(expected):
        return sorted(set(actual) ^ set(expected))
    drift = set(key for key in expected if key not in {"status", "state", "pid"}
                and actual[key] != expected[key])
    names = tuple(name for name, _ in _ServiceStatus._fields_)
    status_a, status_e = actual.get("status"), expected.get("status")
    if (type(status_a) is not tuple or type(status_e) is not tuple
            or len(status_a) != len(names) or len(status_e) != len(names)):
        drift.add("status")
    else:
        for name, a, e in zip(names, status_a, status_e):
            if (type(a) is not int or not 0 <= a <= 0xFFFFFFFF
                    or type(e) is not int or not 0 <= e <= 0xFFFFFFFF):
                drift.add("status")
            elif name not in LIVENESS_STATUS_COUNTERS and a != e:
                drift.add("status")
        if (status_a[names.index("state")] != actual.get("state")
                or status_a[names.index("pid")] != actual.get("pid")):
            drift.add("status")
    observed_state, observed_pid = actual.get("state"), actual.get("pid")
    if liveness["state"] == 4:
        if observed_state != 4:
            drift.add("state")
        if type(observed_pid) is not int or observed_pid != liveness["pid"]:
            drift.add("pid")
    else:
        if observed_state != 1:
            drift.add("state")
        if observed_pid != 0:
            drift.add("pid")
    return sorted(drift)


class _Windows:
    """Real SDK backend. Injection exists only in tests through the private seal."""
    def __init__(self):
        if os.name != "nt" or C.sizeof(HANDLE) != 8:
            fail("WINDOWS_REQUIRED", "native bootstrap requires 64-bit Windows")
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self.advapi = C.WinDLL("advapi32", use_last_error=True)
        self.sdk = {}
        self._get_last_error = C.get_last_error
        P, W, D, B = HANDLE, C.c_wchar_p, DWORD, BOOL
        signatures = {
            "OpenSCManagerW": (self.advapi, P, [W, W, D]),
            "OpenServiceW": (self.advapi, P, [P, W, D]),
            "CreateServiceW": (self.advapi, P, [P, W, W, D, D, D, D, W, W, C.POINTER(D), W, W, W]),
            "CloseServiceHandle": (self.advapi, B, [P]),
            "ChangeServiceConfig2W": (self.advapi, B, [P, D, P]),
            "QueryServiceConfigW": (self.advapi, B, [P, P, D, C.POINTER(D)]),
            "QueryServiceConfig2W": (self.advapi, B, [P, D, P, D, C.POINTER(D)]),
            "QueryServiceStatusEx": (self.advapi, B, [P, D, P, D, C.POINTER(D)]),
            "EnumDependentServicesW": (self.advapi, B, [P, D, P, D, C.POINTER(D), C.POINTER(D)]),
            "QueryServiceObjectSecurity": (self.advapi, B, [P, D, P, D, C.POINTER(D)]),
            "SetServiceObjectSecurity": (self.advapi, B, [P, D, P]),
            "DeleteService": (self.advapi, B, [P]),
            "StartServiceW": (self.advapi, B, [P, D, C.POINTER(W)]),
            "ControlService": (self.advapi, B, [P, D, C.POINTER(_ControlStatus)]),
            "LookupAccountNameW": (self.advapi, B, [W, W, P, C.POINTER(D), W, C.POINTER(D), C.POINTER(D)]),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW": (self.advapi, B, [W, D, C.POINTER(P), C.POINTER(D)]),
            "GetKernelObjectSecurity": (self.advapi, B, [P, D, P, D, C.POINTER(D)]),
            "GetSecurityInfo": (self.advapi, D, [P, D, D, P, P, P, P, C.POINTER(P)]),
            "GetSecurityDescriptorLength": (self.advapi, D, [P]),
            "SetSecurityInfo": (self.advapi, D, [P, D, D, P, P, P, P]),
            "OpenProcess": (self.kernel, P, [D, B, D]),
            "OpenProcessToken": (self.advapi, B, [P, D, C.POINTER(P)]),
            "GetTokenInformation": (self.advapi, B, [P, D, P, D, C.POINTER(D)]),
            "DuplicateHandle": (self.kernel, B, [P, P, P, C.POINTER(P), D, B, D]),
            "CheckTokenMembership": (self.advapi, B, [P, P, C.POINTER(B)]),
            "LookupPrivilegeValueW": (self.advapi, B, [W, W, C.POINTER(_Luid)]),
            "CreateFileW": (self.kernel, P, [W, D, D, P, D, D, P]),
            "CreateDirectoryW": (self.kernel, B, [W, P]),
            "GetFileInformationByHandle": (self.kernel, B, [P, C.POINTER(_FileInfo)]),
            "GetFileInformationByHandleEx": (self.kernel, B, [P, C.c_int32, P, D]),
            "GetFinalPathNameByHandleW": (self.kernel, D, [P, W, D, D]),
            "ReadFile": (self.kernel, B, [P, P, D, C.POINTER(D), P]),
            "WriteFile": (self.kernel, B, [P, P, D, C.POINTER(D), P]),
            "SetFilePointerEx": (self.kernel, B, [P, C.c_int64, C.POINTER(C.c_int64), D]),
            "FlushFileBuffers": (self.kernel, B, [P]),
            "SetFileInformationByHandle": (self.kernel, B, [P, D, P, D]),
            "CloseHandle": (self.kernel, B, [P]),
            "CreateJobObjectW": (self.kernel, P, [P, W]),
            "SetInformationJobObject": (self.kernel, B, [P, D, P, D]),
            "AssignProcessToJobObject": (self.kernel, B, [P, P]),
            "CreateProcessW": (self.kernel, B, [W, C.c_wchar_p, P, P, B, D, P, W, P, P]),
            "ResumeThread": (self.kernel, D, [P]),
            "WaitForSingleObject": (self.kernel, D, [P, D]),
            "GetExitCodeProcess": (self.kernel, B, [P, C.POINTER(D)]),
            "QueryInformationJobObject": (self.kernel, B, [P, D, P, D, C.POINTER(D)]),
            "GetProcessTimes": (self.kernel, B, [P, C.POINTER(_FileTime), C.POINTER(_FileTime),
                                                  C.POINTER(_FileTime), C.POINTER(_FileTime)]),
            "CreateToolhelp32Snapshot": (self.kernel, P, [D, D]),
            "Process32FirstW": (self.kernel, B, [P, C.POINTER(_ProcessEntry32W)]),
            "Process32NextW": (self.kernel, B, [P, C.POINTER(_ProcessEntry32W)]),
            "CreateEventW": (self.kernel, P, [P, B, B, W]),
            "SetEvent": (self.kernel, B, [P]),
            "ResetEvent": (self.kernel, B, [P]),
            "InitializeProcThreadAttributeList": (self.kernel, B, [P, D, D, C.POINTER(C.c_size_t)]),
            "UpdateProcThreadAttribute": (self.kernel, B, [P, D, C.c_size_t, P, C.c_size_t, P, P]),
            "DeleteProcThreadAttributeList": (self.kernel, None, [P]),
            "GetSystemWindowsDirectoryW": (self.kernel, D, [W, D]),
            "GetSystemDirectoryW": (self.kernel, D, [W, D]),
            "LocalFree": (self.kernel, P, [P]),
            "FindFirstFileW": (self.kernel, P, [W, C.POINTER(_FindData)]),
            "FindNextFileW": (self.kernel, B, [P, C.POINTER(_FindData)]),
            "FindClose": (self.kernel, B, [P]),
        }
        for name, (library, result, args) in signatures.items():
            fn = getattr(library, name)
            fn.restype, fn.argtypes = result, args
            self.sdk[name] = fn
        self.owner = _Owner(self)
        self._context = None

    @classmethod
    def _test(cls, sdk, get_last_error, *, seal):
        if seal is not _TEST_SEAL:
            fail("TEST_SEAL", "private software adapter seal required")
        obj = object.__new__(cls)
        obj.kernel = obj.advapi = sdk
        obj.sdk, obj._get_last_error = dict(sdk), get_last_error
        obj.owner, obj._context = _Owner(obj), None
        return obj

    def function(self, name):
        return self.sdk[name]

    def last_error(self):
        return self._get_last_error()

    def system_roots(self):
        """Read the two original counted OS roots; never consult ambient env."""
        windows, system = C.create_unicode_buffer(32768), C.create_unicode_buffer(32768)
        wlen = self.owner.call("GetSystemWindowsDirectoryW", (windows, len(windows)), "COUNT", outputs=(windows,))
        slen = self.owner.call("GetSystemDirectoryW", (system, len(system)), "COUNT", outputs=(system,))
        if (not 0 < wlen < len(windows) or not 0 < slen < len(system)
                or len(windows.value) != wlen or len(system.value) != slen):
            fail("SYSTEM_ROOT_BOUNDS", "original counted shared Windows/System32 paths are incomplete")
        return windows.value, system.value

    def start_fixed_compiler(self, bootstrap, record):
        """Create one fixed suspended javac child under this Bootstrap owner."""
        if (record.owner is not self.owner or record.process_creation_attempted
                or bootstrap._compiler_record not in {None, record}):
            fail("COMPILER_OWNER", "one fixed compiler birth on the original owner is required")
        job = self.owner.acquire("CreateJobObjectW", (None, None), "CloseHandle")
        record.job = job
        limits = _JobExtendedLimit()
        limits.basic.limit_flags = 0x2008  # KILL_ON_JOB_CLOSE | ACTIVE_PROCESS
        limits.basic.active_process_limit = 1
        self.owner.call("SetInformationJobObject", (job.arg(), 9, C.byref(limits), C.sizeof(limits)),
                        outputs=(limits,))
        stdio_sa = _SecurityAttributes(C.sizeof(_SecurityAttributes), None, 1)
        stdio = self.owner.acquire("CreateFileW", ("NUL", 0xC0000000, 3, C.byref(stdio_sa), 3, 0x80, None),
                                   "CloseHandle", parent=job, keepalive=(stdio_sa,))
        record.stdio = stdio

        size = C.c_size_t(0)
        self.sdk["InitializeProcThreadAttributeList"](None, 2, 0, C.byref(size))
        sizing_error = self.last_error()
        if sizing_error != 122 or not 1 <= size.value <= 65536:
            for handle in (record.stdio, record.job):
                if handle is not None and not handle.closed: handle.close()
            fail("COMPILER_ATTRIBUTES", "bounded original process attribute-list size is unavailable")
        attributes = C.create_string_buffer(size.value)
        attr_ptr = C.cast(attributes, C.c_void_p)
        if not self.sdk["InitializeProcThreadAttributeList"](attr_ptr, 2, 0, C.byref(size)):
            error = self.last_error()
            for handle in (record.stdio, record.job):
                if handle is not None and not handle.closed: handle.close()
            raise KnownSdkFailure("InitializeProcThreadAttributeList", error)
        handle_list = (HANDLE * 1)(stdio.arg())
        policy = DWORD(1)  # PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY: restricted.
        try:
            if not self.sdk["UpdateProcThreadAttribute"](attr_ptr, 0, 0x00020002,
                    C.cast(handle_list, C.c_void_p), C.sizeof(handle_list), None, None):
                raise KnownSdkFailure("UpdateProcThreadAttribute(handle-list)", self.last_error())
            if not self.sdk["UpdateProcThreadAttribute"](attr_ptr, 0, 0x0002000E,
                    C.byref(policy), C.sizeof(policy), None, None):
                raise KnownSdkFailure("UpdateProcThreadAttribute(child-policy)", self.last_error())

            startup = _StartupInfoExW()
            startup.startup.cb = C.sizeof(_StartupInfoExW)
            startup.startup.flags = 0x100  # STARTF_USESTDHANDLES.
            startup.startup.stdin = stdio.arg()
            startup.startup.stdout = stdio.arg()
            startup.startup.stderr = stdio.arg()
            startup.attributes = attr_ptr
            process_info = _ProcessInformation()
            command_line = C.create_unicode_buffer(subprocess.list2cmdline(list(record.argv)))
            environment_rows = [key + "=" + record.environment[key]
                                for key in sorted(record.environment, key=str.casefold)]
            if (any("\0" in item for item in environment_rows)
                    or len(environment_rows) > 128 or sum(len(item) + 1 for item in environment_rows) > 32767):
                fail("COMPILER_ENVIRONMENT", "fixed compiler Unicode environment exceeds its bound")
            block = "\0".join(environment_rows) + "\0\0"
            environment = C.create_unicode_buffer(block, len(block))
            if (len(environment) != len(block) or environment[-2] != "\0"
                    or environment[-1] != "\0"):
                fail("COMPILER_ENVIRONMENT", "fixed Unicode environment must retain its exact double-NUL block")
            # CREATE_NO_WINDOW (0x08000000) combined with the restricted child-
            # process policy makes HotSpot fail at DLL init (0xC0000142) on
            # Windows 11 26300. Only the console flag is dropped; the handle
            # list and PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY stay armed.
            flags = 0x00000004 | 0x00080000 | 0x00000400
            args = (record.argv[0], command_line, None, None, True, flags,
                    C.cast(environment, C.c_void_p), record.cwd, C.byref(startup), C.byref(process_info))
            create = _Call(self.owner, "CreateProcessW", self.function("CreateProcessW"), args, "BOOL",
                           (process_info, startup, command_line, environment, attributes, handle_list, policy))
            record.process_info, record.startup = process_info, startup
            record.environment_buffer, record.command_buffer = environment, command_line
            pslot, tslot = _HandleSlot(process_info, "process"), _HandleSlot(process_info, "thread")
            process = _Handle(self.owner, create, "CloseHandle", self.function("CloseHandle"),
                              parent=job, slot=pslot, result_from_output=True)
            thread = _Handle(self.owner, create, "CloseHandle", self.function("CloseHandle"),
                             parent=process, slot=tslot, result_from_output=True)
            record.process, record.thread, record.create_call = process, thread, create
            record.process_creation_attempted = True
            bootstrap._set_installer_compiler_state("BIRTH_PENDING", record)
            try:
                create.run()
            except KnownSdkFailure:
                process_value = _raw_process_information_handle(process_info, "process")
                thread_value = _raw_process_information_handle(process_info, "thread")
                if process_value == 0 and thread_value == 0:
                    for pending in (thread, process):
                        pending.state, pending.closed = "NO_OUTPUT", True
                    self.close_fixed_compiler(record, bootstrap, failed_no_child=True)
                    bootstrap._set_installer_compiler_state("FAILED_NO_CHILD", record)
                else:
                    for pending in (thread, process): pending.state = "UNKNOWN"
                    self.owner.uncertain = True
                    bootstrap._set_installer_compiler_state("UNKNOWN", record)
                raise
            except BaseException:
                for pending in (thread, process): pending.state = "UNKNOWN"
                self.owner.uncertain = True
                bootstrap._set_installer_compiler_state("UNKNOWN", record)
                raise
            process_value = _raw_process_information_handle(process_info, "process")
            thread_value = _raw_process_information_handle(process_info, "thread")
            if not process_value or not thread_value:
                process.state = thread.state = "UNKNOWN"
                self.owner.uncertain = True
                bootstrap._set_installer_compiler_state("UNKNOWN", record)
                fail("COMPILER_CREATE_OUTPUT", "successful CreateProcessW returned incomplete original handles")
            process.adopt(process_value)
            thread.adopt(thread_value)
            assign = _Call(self.owner, "AssignProcessToJobObject", self.function("AssignProcessToJobObject"),
                           (job.arg(), process.arg()), "BOOL")
            record.assign_call = assign
            try:
                assign.run()
            except BaseException:
                self.owner.uncertain = True
                bootstrap._set_installer_compiler_state("UNKNOWN", record)
                raise
            bootstrap._set_installer_compiler_state("SUSPENDED", record)

            creation, exit_time, kernel, user = _FileTime(), _FileTime(), _FileTime(), _FileTime()
            birth_call = _Call(self.owner, "GetProcessTimes", self.function("GetProcessTimes"),
                (process.arg(), C.byref(creation), C.byref(exit_time), C.byref(kernel), C.byref(user)),
                "BOOL", (creation, exit_time, kernel, user))
            record.birth_call = birth_call
            birth_call.run()
            record.birth = (int(process_info.pid), (creation.high << 32) | creation.low)

            resume = _Call(self.owner, "ResumeThread", self.function("ResumeThread"),
                           (thread.arg(),), "RESUME_COUNT")
            record.resume_call = resume
            resume.run()
            if resume.scalar != 1:
                bootstrap._set_installer_compiler_state("UNKNOWN", record)
                fail("COMPILER_RESUME_COUNT", "original suspended compiler thread did not report prior count one")
            bootstrap._set_installer_compiler_state("RESUMED", record)
            wait = _Call(self.owner, "WaitForSingleObject", self.function("WaitForSingleObject"),
                         (process.arg(), 600000), "WAIT_RESULT")
            record.wait_call = wait
            wait.run()
            if wait.scalar == 258:
                bootstrap._set_installer_compiler_state("LIVE", record)
                fail("COMPILER_STILL_LIVE", "fixed compiler exceeded its one bounded wait")
            exit_code = DWORD()
            exit_call = _Call(self.owner, "GetExitCodeProcess", self.function("GetExitCodeProcess"),
                              (process.arg(), C.byref(exit_code)), "BOOL", (exit_code,))
            record.exit_call, record.exit_code = exit_call, None
            exit_call.run()
            record.exit_code = int(exit_code.value)
            if record.exit_code == 259:
                bootstrap._set_installer_compiler_state("UNKNOWN", record)
                fail("COMPILER_EXIT_UNKNOWN", "signaled process still reports STILL_ACTIVE")
            accounting, used = _JobAccounting(), DWORD()
            job_call = _Call(self.owner, "QueryInformationJobObject", self.function("QueryInformationJobObject"),
                (job.arg(), 1, C.byref(accounting), C.sizeof(accounting), C.byref(used)),
                "BOOL", (accounting, used))
            record.job_query_call = job_call
            job_call.run()
            if used.value != C.sizeof(accounting) or accounting.total_processes != 1 or accounting.active_processes != 0:
                bootstrap._set_installer_compiler_state("UNKNOWN", record)
                fail("COMPILER_JOB_RETIREMENT", "original Job does not prove one created and zero live children")
            record.job_total, record.job_active = int(accounting.total_processes), int(accounting.active_processes)
            bootstrap._set_installer_compiler_state("EXIT_KNOWN", record)
            return record
        finally:
            self.sdk["DeleteProcThreadAttributeList"](attr_ptr)
            if not record.process_creation_attempted:
                for handle in (record.stdio, record.job):
                    if handle is not None and not handle.closed and not self.owner.uncertain:
                        handle.close()

    def close_fixed_compiler(self, record, bootstrap, *, failed_no_child=False):
        if record.owner is not self.owner:
            fail("COMPILER_OWNER", "original installer compiler owner required")
        if failed_no_child:
            for handle in (record.stdio, record.job):
                if handle is not None and not handle.closed:
                    handle.close()
            return
        if bootstrap.installer_compiler_state != "EXIT_KNOWN":
            fail("COMPILER_EXIT_UNKNOWN", "only the original signaled and job-empty child can close")
        for handle in (record.thread, record.process, record.stdio, record.job):
            if handle is not None and not handle.closed:
                handle.close()

    def complete_fixed_compiler(self, record, bootstrap):
        if record.owner is not self.owner or record.output_capture is None:
            fail("COMPILER_OUTPUT_CAPTURE", "complete pinned output inventory required before retirement")
        bootstrap._set_installer_compiler_state("RETIRED", record)

    def manager(self, writable):
        return self.owner.acquire("OpenSCManagerW", (None, None, 3 if writable else 1),
                                  "CloseServiceHandle")

    def service_absent(self, manager, name):
        try:
            handle = self.owner.acquire("OpenServiceW", (manager.arg(), name, 0x20005),
                                        "CloseServiceHandle", manager)
        except KnownSdkFailure as exc:
            if exc.winerror == 1060:
                return True
            raise
        handle.close()
        return False

    def create_service(self, manager, plan):
        # No start/stop rights, dependencies, password, account creation or
        # executable shell. Original argv/quoted command line are both pinned.
        return self.owner.acquire("CreateServiceW",
            (manager.arg(), plan.service_name, plan.service_name, 0xF000F,
             0x10, 3, 1, plan.command_line, None, None, None, "LocalSystem", None),
            "CloseServiceHandle", manager)

    def _query(self, name, handle, level=None):
        buffer, needed = C.create_string_buffer(MAX_SCM_BUFFER), DWORD()
        args = (handle.arg(), buffer, len(buffer), C.byref(needed))
        if level is not None:
            args = (handle.arg(), level, buffer, len(buffer), C.byref(needed))
        self.owner.call(name, args, outputs=(buffer, needed), release_buffers_on_terminal=True)
        if not 4 <= needed.value <= len(buffer):
            fail("SDK_BOUNDS", "SCM output size outside original fixed buffer")
        return buffer, needed.value

    def _raw_sd(self, handle, service=False):
        if service:
            buffer, needed = C.create_string_buffer(MAX_SCM_BUFFER), DWORD()
            self.owner.call("QueryServiceObjectSecurity",
                            (handle.arg(), 7, buffer, MAX_SCM_BUFFER, C.byref(needed)),
                            outputs=(buffer, needed), release_buffers_on_terminal=True)
            if not 20 <= needed.value <= MAX_SCM_BUFFER:
                fail("SD_BOUNDS", "actual serialized SD size exceeds output storage")
            raw = bytes(buffer.raw[:needed.value])
            decode_sd(raw)
            return raw
        if handle.opened.name == "CreateFileW":
            # Use the documented file-object route GetSecurityInfo(handle, 1,
            # OWNER|GROUP|DACL = 7) with the four component outputs NULL because
            # only the complete self-relative descriptor is wanted, sized by
            # GetSecurityDescriptorLength and released exactly once by LocalFree.
            slot = HANDLE()
            original_closer = self.function("LocalFree")
            call = _Call(self.owner, "GetSecurityInfo", self.function("GetSecurityInfo"),
                         (handle.arg(), 1, 7, None, None, None, None, C.byref(slot)),
                         "DWORD", (slot, original_closer))
            self.owner.check()
            try:
                call.run()
            except BaseException:
                if slot.value is not None:
                    call.state = "UNKNOWN"
                raise
            if slot.value is None:
                call.state = "UNKNOWN"
                fail("SD_ALLOCATION_UNKNOWN", "GetSecurityInfo success delivered no original allocation")
            try:
                allocation = _Handle(self.owner, call, "LocalFree", original_closer, slot=slot,
                                     result_from_output=True).adopt(slot.value)
            except BaseException:
                call.state = "UNKNOWN"
                raise
            length = self.owner.call("GetSecurityDescriptorLength", (allocation.arg(),), "COUNT")
            if not 20 <= length <= MAX_SD:
                fail("SD_BOUNDS", "actual serialized SD size exceeds output storage")
            raw = C.string_at(allocation.arg(), length)
            allocation.close()
            decode_sd(raw)
            return raw
        # Kernel objects (the unnamed admission events) keep GetKernelObjectSecurity.
        buffer, needed = C.create_string_buffer(MAX_SD), DWORD()
        self.owner.call("GetKernelObjectSecurity", (handle.arg(), 7, buffer, MAX_SD, C.byref(needed)),
                        outputs=(buffer, needed), release_buffers_on_terminal=True)
        if not 20 <= needed.value <= MAX_SD:
            fail("SD_BOUNDS", "actual serialized SD size exceeds output storage")
        raw = bytes(buffer.raw[:needed.value])
        decode_sd(raw)
        return raw

    def service_image(self, handle):
        b, used = self._query("QueryServiceConfigW", handle)
        if used < C.sizeof(_QueryConfig):
            fail("SDK_BOUNDS", "SCM config header truncated")
        config = _QueryConfig.from_buffer(b)
        result = {"service_type": config.service_type, "start_type": config.start_type,
                  "error_control": config.error_control, "binary": _bounded_string(b, used, config.binary),
                  "group": _bounded_string(b, used, config.group), "tag": config.tag,
                  "dependencies": _bounded_string(b, used, config.dependencies, multi=True),
                  "account": _bounded_string(b, used, config.account),
                  "display": _bounded_string(b, used, config.display)}
        for level, field in ((5, "sid_type"), (4, "failure_flag")):
            b, used = self._query("QueryServiceConfig2W", handle, level)
            value = DWORD.from_buffer(b).value
            if field == "failure_flag" and value not in (0, 1):
                fail("SDK_BOUNDS", "invalid service failure flag")
            result[field] = bool(value) if field == "failure_flag" else value
        b, used = self._query("QueryServiceConfig2W", handle, 6)
        if used < C.sizeof(_PrivilegesInfo):
            fail("SDK_BOUNDS", "SCM privilege header truncated")
        privileges = _bounded_string(b, used, _PrivilegesInfo.from_buffer(b).names, multi=True)
        if len(privileges) != len(set(privileges)):
            fail("SDK_BOUNDS", "duplicate actual required privileges")
        result["privileges"] = tuple(sorted(privileges))
        b, used = self._query("QueryServiceConfig2W", handle, 2)
        if used < C.sizeof(_FailureActions):
            fail("SDK_BOUNDS", "SCM actions header truncated")
        actions = _FailureActions.from_buffer(b)
        if actions.count > 64:
            fail("SDK_BOUNDS", "service failure action count exceeds bound")
        copied = ()
        if actions.count:
            base = C.addressof(b)
            size = C.sizeof(_Action) * actions.count
            if not actions.actions or not base <= actions.actions <= base + used - size:
                fail("SDK_POINTER", "service action array outside original buffer")
            copied = tuple((a.kind, a.delay) for a in (_Action * actions.count).from_address(actions.actions))
        result["failure_actions"] = (actions.reset, _bounded_string(b, used, actions.reboot),
                                     _bounded_string(b, used, actions.command), copied)
        status, needed = _ServiceStatus(), DWORD()
        self.owner.call("QueryServiceStatusEx",
            (handle.arg(), 0, C.byref(status), C.sizeof(status), C.byref(needed)), outputs=(status, needed))
        if needed.value != C.sizeof(status):
            fail("SDK_BOUNDS", "service status output length mismatch")
        result.update({"state": status.state, "pid": status.pid,
                       "status": tuple(getattr(status, n) for n, _ in status._fields_),
                       "raw_sd": self._raw_sd(handle, True),
                       "dependents": self.dependents(handle)})
        return result

    def dependents(self, handle):
        buffer, needed, count = C.create_string_buffer(MAX_SCM_BUFFER), DWORD(), DWORD()
        self.owner.call("EnumDependentServicesW",
            (handle.arg(), 3, buffer, len(buffer), C.byref(needed), C.byref(count)),
            outputs=(buffer, needed, count), release_buffers_on_terminal=True)
        # On success pcbBytesNeeded may be zero; returned structures and all
        # pointed-to names must still fit the original fixed buffer.
        if needed.value > len(buffer) or count.value > 64 or count.value * C.sizeof(_Dependent) > len(buffer):
            fail("SDK_BOUNDS", "dependent service snapshot exceeds fixed count/byte budget")
        result = []
        for n in range(count.value):
            row = _Dependent.from_buffer(buffer, n * C.sizeof(_Dependent))
            result.append((_bounded_string(buffer, len(buffer), row.name),
                           _bounded_string(buffer, len(buffer), row.display), tuple(row.status)))
        return tuple(result)

    def check_initial_service(self, image, plan):
        expected = {"service_type": 0x10, "start_type": 3, "error_control": 1,
                    "binary": plan.command_line, "group": "", "tag": 0,
                    "dependencies": (), "account": "LocalSystem", "display": plan.service_name}
        if (any(image[k] != v for k, v in expected.items()) or image["state"] != 1
                or image["pid"] != 0 or image["dependents"]):
            fail("SCM_INITIAL_READBACK", "new service base config or stopped status differs")

    def create_companion_service(self, manager, intent):
        # Companion (broker) service object only: identical fixed SCM shape to the
        # primary except the plan-pinned start type.  No start/stop rights, no
        # dependencies, no load group, no password, no account creation, and no
        # executable shell is ever derived from the command line.
        return self.owner.acquire("CreateServiceW",
            (manager.arg(), intent.service_name, intent.display_name, 0xF000F,
             COMPANION_SERVICE_TYPE, intent.start_type, COMPANION_ERROR_CONTROL,
             intent.command_line, None, None, None, COMPANION_ACCOUNT, None),
            "CloseServiceHandle", manager)

    def check_companion_initial(self, image, intent):
        expected = {"service_type": COMPANION_SERVICE_TYPE, "start_type": intent.start_type,
                    "error_control": COMPANION_ERROR_CONTROL, "binary": intent.command_line,
                    "group": "", "tag": 0, "dependencies": (), "account": COMPANION_ACCOUNT,
                    "display": intent.display_name}
        if (any(image.get(k) != v for k, v in expected.items()) or image.get("state") != 1
                or image.get("pid") != 0 or image.get("dependents")):
            fail("COMPANION_READBACK", "new companion service base config or stopped status differs")

    def read_service_image(self, manager, name):
        # Read-only fresh SCM snapshot of a service this owner never created; used
        # to prove an untouched primary, never as an operation target.
        handle = self.owner.acquire("OpenServiceW", (manager.arg(), name, 0x2000D),
                                    "CloseServiceHandle", manager)
        image = self.service_image(handle)
        handle.close()
        return image

    def compare_service_name(self, manager, name, expected):
        fresh = self.owner.acquire("OpenServiceW", (manager.arg(), name, 0x2000D),
                                   "CloseServiceHandle", manager)
        actual = self.service_image(fresh)
        if (service_image_pinned_drift(actual, expected) or actual.get("state") != 1
                or actual.get("pid") != 0 or actual.get("dependents")):
            fail("SERVICE_DRIFT", "fresh SCM lookup differs from or is live against the original retained CreateService object")
        fresh.close()

    def service_lifecycle_handle(self, manager, name, *, start):
        # W30 bounded lifecycle acquisition: query-status plus exactly one
        # lifecycle right (SERVICE_START 0x10 or SERVICE_STOP 0x20).  No config,
        # security, delete or dependency right is ever requested on this path, and
        # no installed service security descriptor is ever changed by the lifecycle.
        return self.owner.acquire("OpenServiceW", (manager.arg(), name, 0x14 if start else 0x24),
                                  "CloseServiceHandle", manager)

    def start_service(self, handle):
        # One StartServiceW per attempt; the caller observes only status queries
        # afterwards and never repeats this call.
        self.owner.call("StartServiceW", (handle.arg(), 0, None))

    def stop_service(self, handle):
        # One ControlService(SERVICE_CONTROL_STOP) per attempt.
        status = _ControlStatus()
        self.owner.call("ControlService", (handle.arg(), 1, C.byref(status)), outputs=(status,))

    def service_status(self, handle):
        status, needed = _ServiceStatus(), DWORD()
        self.owner.call("QueryServiceStatusEx",
            (handle.arg(), 0, C.byref(status), C.sizeof(status), C.byref(needed)), outputs=(status, needed))
        if needed.value != C.sizeof(status):
            fail("SDK_BOUNDS", "service status output length mismatch")
        return {name: getattr(status, name) for name, _ in status._fields_}

    def compare_service_name_liveness(self, manager, name, expected, liveness):
        # Fresh name lookup through a query-only handle, bound to the exact liveness
        # this owner recorded: the same pinned config/raw SD surface, the recorded
        # state and pid, and no dependents.  Running-pid birth binding is the
        # separate actual GetProcessTimes witness the lifecycle owner performs.
        fresh = self.owner.acquire("OpenServiceW", (manager.arg(), name, 0x2000D),
                                   "CloseServiceHandle", manager)
        actual = self.service_image(fresh)
        drift = liveness_drift(actual, expected, liveness)
        if drift:
            fail("SERVICE_DRIFT", "fresh SCM lookup differs outside the recorded original liveness ("
                 + ",".join(drift) + ")")
        fresh.close()

    def open_service_process(self, pid):
        """Open and RETAIN the original HANDLE of one started service process.

        Exactly PROCESS_QUERY_LIMITED_INFORMATION (0x1000, the actual creation
        time) plus SYNCHRONIZE (0x100000, one bounded wait on the process
        object) is requested; no terminate, write, VM, duplicate or create
        right is ever asked for.  The HANDLE is deliberately not closed here: an
        open original HANDLE names that exact process object, so a later reuse
        of the same pid cannot substitute for the process this owner started.
        """
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            fail("PROCESS_BIRTH", "service process id is outside the DWORD range")
        return self.owner.acquire("OpenProcess", (0x1000 | 0x100000, False, pid), "CloseHandle")

    def process_birth(self, process):
        """Actual creation FILETIME read on the retained original process HANDLE."""
        if not isinstance(process, _Handle) or process.closed:
            fail("PROCESS_HANDLE_UNRETAINED", "process birth must be read on the retained original HANDLE")
        created, exited, kernel, user = _FileTime(), _FileTime(), _FileTime(), _FileTime()
        self.owner.call("GetProcessTimes", (process.arg(), C.byref(created), C.byref(exited),
                                            C.byref(kernel), C.byref(user)),
                        outputs=(created, exited, kernel, user))
        birth = created.low | (created.high << 32)
        if birth == 0:
            fail("PROCESS_BIRTH", "actual process creation time is zero")
        return birth

    def process_termination(self, process, *, timeout_ms):
        """Prove the retained process object actually terminated, or return None.

        The SCM stops a service asynchronously and reports pid zero as soon as
        the service dispatches STOP, which does not by itself prove the process
        exited or that its pid was not recycled.  WaitForSingleObject on the
        SYNCHRONIZE right of the HANDLE this owner retained at start is the
        actual termination witness; the exit code is then read on the same
        HANDLE.  WAIT_TIMEOUT returns None so the caller keeps the HANDLE and
        fails closed instead of re-opening a pid.
        """
        if not isinstance(process, _Handle) or process.closed:
            fail("PROCESS_HANDLE_UNRETAINED", "termination must be proven on the retained original HANDLE")
        waited = self.owner.call("WaitForSingleObject", (process.arg(), timeout_ms), "WAIT_RESULT")
        if waited == 258:  # WAIT_TIMEOUT: the process object is still live.
            return None
        if waited != 0:  # 0 == WAIT_OBJECT_0
            fail("PROCESS_WAIT", "unexpected wait result on the retained service process HANDLE")
        code = DWORD()
        self.owner.call("GetExitCodeProcess", (process.arg(), C.byref(code)), outputs=(code,))
        if code.value == 259:  # STILL_ACTIVE on a signaled object is contradictory.
            fail("PROCESS_EXIT_UNKNOWN", "the retained service process object signals yet still reports STILL_ACTIVE")
        return int(code.value)

    # W30 child-quiescence witness: the owner provisions a pre-birth admission
    # barrier (four unnamed, SD-pinned manual-reset events per service) BEFORE
    # StartServiceW, creates its own fence Job object and binds the
    # birth-proven service process into it after the service's authenticated
    # handshake but BEFORE admission opens, keeps that Job limit-free for its
    # whole life (no kernel limit is ever armed on it: an over-limit
    # association TERMINATES the process, so the active-process limit is never
    # used to observe a chain), and answers only from queries on that owned Job
    # object (never from Job object completion port messages, which are
    # documented as best-effort and cannot prove a complete child set).  The
    # shipped implementation and its exact limits -- the integration must be
    # bound from the pinned broker-profile admission declaration AND the
    # service's actual binPath must carry the declared barrier flag; native
    # behavior NOT_RUN -- live in
    # _windows_bootstrap_service_quiescence; a backend without that surface or
    # without a bound and binPath-verified integration refuses with
    # LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE, so an uninstrumented backend
    # keeps the historical fail-closed behaviour.
    def service_child_quiescence_capability(self, service_name, service_image):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.capability(self, service_name, service_image)

    def service_child_witness_bind(self, service_name, pid, birth):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.bind(self, service_name, pid, birth)

    def service_child_quiescence(self, service_name, pid):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.prove(self, service_name, pid)

    def service_child_witness_retire(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.retire(self, service_name)

    def service_child_admission_integration(self, record):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.bind_integration(self, record)

    def service_child_admission_provision(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.provision(self, service_name)

    def service_child_admission_report(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.await_report(self, service_name)

    def service_child_admission_admit(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.admit(self, service_name)

    def service_child_admission_close(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.close_gate(self, service_name)

    def service_child_admission_drained(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.await_drained(self, service_name)

    def service_child_admission_readmit(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.readmit(self, service_name)

    def service_child_admission_unprovision(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.unprovision(self, service_name)

    def service_child_admission_delivery(self, service_name, delivery, *, provenance,
                                         attester, attester_source):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.bind_delivery(self, service_name, delivery, provenance=provenance,
                                   attester=attester, attester_source=attester_source)

    def service_child_admission_handoff(self, service_name):
        from . import _windows_bootstrap_service_quiescence as fence
        return fence.handoff(self, service_name)

    def fence_job_open(self):
        return self.owner.acquire("CreateJobObjectW", (None, None), "CloseHandle")

    def fence_open_service_process(self, pid):
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            fail("FENCE_BIRTH", "service process id is outside the DWORD range")
        return self.owner.acquire("OpenProcess", (FENCE_PROCESS_RIGHTS, False, pid), "CloseHandle")

    def fence_assign(self, job, process):
        self.owner.call("AssignProcessToJobObject", (job.arg(), process.arg()))

    def fence_job_limits(self, job):
        limits, used = _JobExtendedLimit(), DWORD()
        self.owner.call("QueryInformationJobObject",
                        (job.arg(), 9, C.byref(limits), C.sizeof(limits), C.byref(used)),
                        "BOOL", outputs=(limits, used))
        if used.value != C.sizeof(limits):
            fail("FENCE_BOUNDS", "job extended-limit output length mismatch")
        return limits

    def fence_job_accounting(self, job):
        accounting, used = _JobAccounting(), DWORD()
        self.owner.call("QueryInformationJobObject",
                        (job.arg(), 1, C.byref(accounting), C.sizeof(accounting), C.byref(used)),
                        "BOOL", outputs=(accounting, used))
        if used.value != C.sizeof(accounting):
            fail("FENCE_BOUNDS", "job accounting output length mismatch")
        return (int(accounting.total_processes), int(accounting.active_processes),
                int(accounting.total_terminated_processes))

    def fence_job_process_ids(self, job, capacity=64):
        # Every live process in the fence chain, nested child Jobs included, on
        # the Job object THIS owner created.  A too-small buffer is a known
        # effect-free query failure (ERROR_MORE_DATA) and grows the bounded
        # array; the audit trail records every attempted call.
        while capacity <= 4096:
            entry_type = _job_process_id_list_type(capacity)
            entry, used = entry_type(), DWORD()
            try:
                self.owner.call("QueryInformationJobObject",
                                (job.arg(), 3, C.byref(entry), C.sizeof(entry), C.byref(used)),
                                "BOOL", outputs=(entry, used))
            except KnownSdkFailure as exc:
                if exc.winerror == 234:  # ERROR_MORE_DATA
                    capacity *= 4
                    continue
                raise
            if used.value < 8 or used.value > C.sizeof(entry):
                fail("FENCE_BOUNDS", "job process-id output length is inconsistent")
            assigned, listed = int(entry.assigned), int(entry.listed)
            if listed > capacity:
                capacity *= 4
                continue
            if used.value < entry_type.pids.offset + listed * C.sizeof(C.c_size_t):
                fail("FENCE_BOUNDS", "job process-id output truncates the reported PID list")
            if assigned > listed:
                capacity *= 4
                continue
            pids = tuple(int(pid) for pid in entry.pids[:listed])
            if any(not 0 < pid <= 0xFFFFFFFF for pid in pids) or len(set(pids)) != len(pids):
                fail("FENCE_BOUNDS", "job process-id output contains an invalid or duplicate PID")
            return pids
        fail("FENCE_PROCESS_LIST_BOUND", "the fence chain reports more processes than the bounded query holds")

    def fence_wait(self, handle, timeout_ms):
        result = self.owner.call("WaitForSingleObject", (handle.arg(), timeout_ms), "WAIT_RESULT")
        if result not in (0, 258):
            fail("FENCE_WAIT", "unexpected wait result on an owner fence object")
        return result == 0

    @staticmethod
    def _token_sid_from_buffer(buffer, used, address, label):
        """Copy a variable-length SID only after bounding every native read."""
        base = C.addressof(buffer)
        if (type(used) is not int or used < 8 or used > C.sizeof(buffer)
                or type(address) is not int or not base <= address <= base + used - 8):
            fail("TOKEN_BOUNDS", label + " SID header lies outside the returned token buffer")
        header = C.string_at(address, 2)
        if header[0] != 1 or not 1 <= header[1] <= 15:
            fail("TOKEN_BOUNDS", label + " SID header invalid")
        length = 8 + 4 * header[1]
        if address > base + used - length:
            fail("TOKEN_BOUNDS", label + " SID exceeds the returned token buffer")
        text, _end = _sid(C.string_at(address, length))
        return text

    def _own_token_groups(self):
        """Every (SID text, attributes) group row of THIS process's own token.

        Read live through OpenProcessToken(TOKEN_QUERY)+GetTokenInformation(TokenGroups),
        never from a cached profile: a barrier anchor has to describe the token
        that is actually creating the objects right now.
        """
        slot = HANDLE()
        original_closer = self.function("CloseHandle")
        call = _Call(self.owner, "OpenProcessToken", self.function("OpenProcessToken"),
                     (HANDLE(-1), TOKEN_QUERY_RIGHTS, C.byref(slot)), "BOOL", (slot, original_closer))
        self.owner.check()
        try:
            call.run()
        except BaseException:
            if slot.value is not None:
                call.state = "UNKNOWN"
            raise
        if slot.value is None:
            call.state = "UNKNOWN"
            fail("TOKEN_UNKNOWN", "SDK token result has no original handle")
        try:
            token = _Handle(self.owner, call, "CloseHandle", original_closer, slot=slot,
                            result_from_output=True).adopt(slot.value)
        except BaseException:
            call.state = "UNKNOWN"
            raise
        try:
            buffer, used = self._token_buffer(token, TOKEN_GROUPS_CLASS)
            groups = _TokenGroups.from_buffer(buffer)
            count, rows = int(groups.count), []
            if count > 2048:
                fail("TOKEN_BOUNDS", "token group count exceeds bound")
            step = C.sizeof(_SidAndAttributes)
            base = C.addressof(groups.first)
            if base + count * step > C.addressof(buffer) + used:
                fail("TOKEN_BOUNDS", "token group array exceeds original buffer")
            for index in range(count):
                entry = _SidAndAttributes.from_address(base + index * step)
                address = int(entry.sid or 0)
                if not address:
                    fail("TOKEN_BOUNDS", "token group SID pointer is null")
                text = self._token_sid_from_buffer(buffer, used, address, "token group")
                rows.append((text, int(entry.attributes)))
            return tuple(rows)
        finally:
            token.close()

    def _own_user_sid(self):
        """TOKEN_USER SID of THIS process, read live; never a cached profile."""
        slot = HANDLE()
        original_closer = self.function("CloseHandle")
        call = _Call(self.owner, "OpenProcessToken", self.function("OpenProcessToken"),
                     (HANDLE(-1), TOKEN_QUERY_RIGHTS, C.byref(slot)), "BOOL", (slot, original_closer))
        self.owner.check()
        try:
            call.run()
        except BaseException:
            if slot.value is not None:
                call.state = "UNKNOWN"
            raise
        if slot.value is None:
            call.state = "UNKNOWN"
            fail("TOKEN_UNKNOWN", "SDK token result has no original handle")
        try:
            token = _Handle(self.owner, call, "CloseHandle", original_closer, slot=slot,
                            result_from_output=True).adopt(slot.value)
        except BaseException:
            call.state = "UNKNOWN"
            raise
        try:
            buffer, used = self._token_buffer(token, TOKEN_USER_CLASS)
            if used < C.sizeof(HANDLE):
                fail("TOKEN_BOUNDS", "TOKEN_USER pointer is truncated")
            pointer = int(HANDLE.from_buffer(buffer).value or 0)
            return self._token_sid_from_buffer(buffer, used, pointer, "TOKEN_USER")
        finally:
            token.close()

    def gate_owner_identity(self):
        """This owner's real token identity: user SID, logon SID, BA membership.

        Read live, because the answer decides whether a NAMED barrier object
        could separate this owner from the service it fences, and the documented
        answer is that it cannot in this deployment.  Microsoft documents the
        SYSTEM logon session as having a fixed logon LUID, and a LocalSystem
        token as containing the built-in administrators group.  The pinned
        production configuration runs this Bootstrap actor
        (host.service_account_id == SY) AND the fenced services
        (policy.service_start_name == "LocalSystem") under the same account, so
        the two identities can share one logon session and their token SIDs can
        coincide. A LocalSystem token may have no logon SID at all; in that case
        None is recorded rather than inventing one. No grantee
        SID can be claimed to be held by one side and not the other, so no DACL
        - anchored on BA, on a logon SID or on anything else - is a sound way to
        give the host half of a barrier to one side alone.  The barrier objects
        are therefore unnamed and the service's capability is a duplicated
        HANDLE carrying one pinned event right.
        """
        groups = self._own_token_groups()
        user_sid = self._own_user_sid()
        logon = [text for text, attributes in groups
                 if attributes & SE_GROUP_LOGON_ID == SE_GROUP_LOGON_ID]
        if len(logon) > 1 or (not logon and user_sid != SY):
            fail("GATE_IDENTITY", "the owner token reports " + str(len(logon))
                 + " logon-session SID group(s); a non-SYSTEM owner needs exactly one")
        anchor = logon[0] if logon else None
        if anchor is not None and not re.fullmatch(LOGON_SID_TEXT, anchor):
            fail("GATE_IDENTITY", "the owner logon SID " + anchor
                 + " is not an S-1-5-5-X-Y logon SID, so its independence cannot be judged")
        return {"user_sid": user_sid, "logon_sid": anchor,
                "administrators_enabled": any(sid == BA and attributes & SE_GROUP_ENABLED
                                              and not attributes & 0x00000010  # USE_FOR_DENY_ONLY
                                              for sid, attributes in groups)}

    # Pre-birth admission barrier objects: UNNAMED manual-reset events this
    # owner creates and later known-closes.  An unnamed event has no entry in any
    # object namespace, so no process can OpenEventW it and no DACL grant is used
    # to separate the two sides - the pinned SYSTEM/LocalSystem configuration
    # cannot support such a separation (see gate_owner_identity).  The service's
    # capability is instead a HANDLE duplicated into its own birth-proven process
    # carrying exactly one event right, and the kernel enforces the granted mask
    # recorded in that process' handle table on every operation: a
    # SYNCHRONIZE-only handle can never SetEvent and an EVENT_MODIFY_STATE-only
    # handle can never be waited on.
    def admission_gate_sd(self):
        # Pin the protected owner-only event policy using EVENT_ALL_ACCESS
        # directly. Generic rights could be mapped to object-specific rights
        # during creation, and the returned self-relative layout need not match
        # the input byte-for-byte. Nothing is granted to administrators or a
        # service SID: these unnamed objects are handed over by handle only.
        return self._sd_bytes("O:SYG:BAD:P(A;;0x001f0003;;;SY)")

    def admission_gate_create(self, raw_sd):
        storage = C.create_string_buffer(raw_sd, len(raw_sd))
        sa = _SecurityAttributes(C.sizeof(_SecurityAttributes), C.addressof(storage), 0)
        # name == NULL: the event is created with no name in any namespace.
        return self.owner.acquire("CreateEventW", (C.byref(sa), True, False, None), "CloseHandle",
                                  keepalive=(storage, sa))

    def admission_gate_target(self, pid):
        """Open the birth-proven service process for exactly one handle handoff.

        PROCESS_DUP_HANDLE 0x0040 is the right DuplicateHandle needs on the
        TARGET process HANDLE; PROCESS_QUERY_LIMITED_INFORMATION 0x1000 lets this
        same HANDLE re-read the creation time before anything is injected.  No
        terminate, write, VM or create right is requested, and this HANDLE is
        closed when the handoff ends; the fence's own retained process HANDLE is
        never touched.
        """
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            fail("FENCE_BIRTH", "service process id is outside the DWORD range")
        return self.owner.acquire("OpenProcess", (0x0040 | 0x1000, False, pid), "CloseHandle")

    def admission_gate_publish(self, target, handle, desired_mask):
        """Duplicate ONE gate handle into the target process with a pinned mask.

        The duplicate lives in the SERVICE process, so this owner neither holds
        nor closes it, and the value returned is what the service uses.  The
        mask is what makes the handoff a capability rather than a secret: the
        kernel checks it on every operation through that handle.
        """
        if desired_mask not in {EVENT_RIGHT_SYNCHRONIZE, EVENT_RIGHT_MODIFY_STATE}:
            fail("GATE_RIGHT", "a handed gate handle carries exactly one documented event right")
        if not isinstance(target, _Handle) or target.closed:
            fail("HANDLE_UNRETAINED", "a gate handoff needs a retained handoff HANDLE")
        slot = HANDLE()
        # HANDLE(-1) is the GetCurrentProcess() pseudo handle: the source side.
        self.owner.call("DuplicateHandle",
                        (HANDLE(-1), handle.arg(), target.arg(), C.byref(slot),
                         DWORD(int(desired_mask)), False, 0),
                        "BOOL", outputs=(slot,))
        value = int(slot.value or 0)
        if value == 0:
            fail("GATE_PUBLISH_UNKNOWN", "DuplicateHandle reported success with no handle value")
        return value

    def admission_gate_readback(self, handle):
        # SECURITY_INFORMATION 7 == OWNER|GROUP|DACL, the same read the file and
        # service comparisons use; raw bytes remain primary.
        return self._raw_sd(handle)

    def admission_event_set(self, handle):
        self.owner.call("SetEvent", (handle.arg(),))

    def admission_event_reset(self, handle):
        self.owner.call("ResetEvent", (handle.arg(),))

    def admission_event_wait(self, handle, timeout_ms):
        result = self.owner.call("WaitForSingleObject", (handle.arg(), timeout_ms), "WAIT_RESULT")
        if result not in (0, 258):
            fail("GATE_WAIT", "unexpected wait result on an admission gate object")
        return result == 0

    def process_exit_code(self, process):
        if not isinstance(process, _Handle) or process.closed:
            fail("PROCESS_HANDLE_UNRETAINED", "an exit code must be read on a retained original HANDLE")
        code = DWORD()
        self.owner.call("GetExitCodeProcess", (process.arg(), C.byref(code)), outputs=(code,))
        if code.value == 259:
            fail("PROCESS_EXIT_UNKNOWN", "a signaled process object still reports STILL_ACTIVE")
        return int(code.value)

    def process_snapshot(self):
        """One bounded Toolhelp pass returning (pid, recorded-parent-pid) rows.

        The fence witness uses this only at bind time and at the quiescence gate
        to look for live descendants OUTSIDE the owner fence chain.  A snapshot
        is point-in-time bookkeeping: absence proves nothing on its own.  Only
        the owner's own Job object (its live process-id list plus its monotonic
        total-association count) supports any chain claim; this pass only hints
        at a process that was never inside the fence, never substitutes for that
        census and never classifies processes it cannot attribute.
        """
        snapshot = self.owner.acquire("CreateToolhelp32Snapshot", (0x00000002, 0), "CloseHandle")
        rows = []
        try:
            entry = _ProcessEntry32W()
            entry.size = C.sizeof(_ProcessEntry32W)
            first = True
            while True:
                try:
                    if first:
                        self.owner.call("Process32FirstW", (snapshot.arg(), C.byref(entry)),
                                        "BOOL", outputs=(entry,))
                        first = False
                    else:
                        self.owner.call("Process32NextW", (snapshot.arg(), C.byref(entry)),
                                        "BOOL", outputs=(entry,))
                except KnownSdkFailure as exc:
                    if exc.winerror == 18:  # ERROR_NO_MORE_FILES
                        break
                    raise
                rows.append((int(entry.pid), int(entry.parent_pid)))
                if len(rows) >= 16384:
                    fail("PROCESS_SNAPSHOT_BOUND", "the process-table pass exceeds its bounded row count")
        finally:
            snapshot.close()
        return tuple(rows)

    def configure(self, handle, field, value):
        keepalive = []
        if field == "sid_type":
            level, storage = 5, _SidInfo(value)
        elif field == "privileges":
            names = C.create_unicode_buffer("\0".join(value) + "\0")
            keepalive.append(names)
            level, storage = 6, _PrivilegesInfo(C.addressof(names))
        elif field == "failure_actions":
            empty, action = C.create_unicode_buffer(""), _Action(0, 0)
            keepalive.extend((empty, action))
            # NULL means "unchanged"; a non-NULL array with count zero deletes
            # failure actions. Empty strings explicitly delete old commands.
            level, storage = 2, _FailureActions(0, C.addressof(empty), C.addressof(empty), 0, C.addressof(action))
        elif field == "failure_flag":
            level, storage = 4, BOOL(value)
        else:
            fail("SCM_FIELD", "unsupported initial service field")
        self.owner.call("ChangeServiceConfig2W", (handle.arg(), level, C.byref(storage)),
                        outputs=(storage, *keepalive))

    def lookup_service_sid(self, name):
        sid, size = C.create_string_buffer(68), DWORD(68)
        domain, domain_size, use = C.create_unicode_buffer(256), DWORD(256), DWORD()
        self.owner.call("LookupAccountNameW", (None, "NT SERVICE\\" + name, sid, C.byref(size),
                        domain, C.byref(domain_size), C.byref(use)), outputs=(sid, size, domain, domain_size, use))
        if not 8 <= size.value <= 68 or domain_size.value > 256:
            fail("SERVICE_SID", "actual service SID output exceeds original buffers")
        # Windows leaves cbSid at the caller's input size on every successful
        # LookupAccountNameW (measured on 26300); only ERROR_MORE_DATA shrinks
        # it, so the parsed SID extent, not the buffer, is authoritative.
        actual, end = _sid(sid.raw[:size.value])
        if not 8 <= end <= size.value or not re.fullmatch(r"S-1-5-80-(\d+-){4}\d+", actual):
            fail("SERVICE_SID", "actual service account SID is not a service SID")
        return actual

    def sd(self, directory, *, service=False, service_sid=None):
        flags, mask = ("OICI" if directory and not service else ""), (0xF01FF if service else 0x1F01FF)
        sddl = f"O:SYG:BAD:P(A;{flags};0x{mask:x};;;SY)(A;{flags};0x{mask:x};;;BA)"
        if service_sid is not None:
            if not re.fullmatch(r"S-1-5-80-(\d+-){4}\d+", service_sid):
                fail("SERVICE_SID", "actual original service SID required")
            sid_mask = 0x20005 if service else 0x1200A9
            sddl += f"(A;{flags};0x{sid_mask:x};;;{service_sid})"
        raw = self._sd_bytes(sddl)
        check_security(raw, directory=directory, service=service, service_sid=service_sid)
        return raw

    def _sd_bytes(self, sddl):
        slot, length = HANDLE(), DWORD()
        original_closer = self.function("LocalFree")
        call = _Call(self.owner, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                     self.function("ConvertStringSecurityDescriptorToSecurityDescriptorW"),
                     (sddl, 1, C.byref(slot), C.byref(length)), "BOOL", (slot, length, original_closer))
        self.owner.check()
        try:
            call.run()
        except BaseException:
            if slot.value is not None:
                call.state = "UNKNOWN"
            raise
        if slot.value is None or not 20 <= length.value <= MAX_SD:
            call.state = "UNKNOWN"
            fail("SD_ALLOCATION_UNKNOWN", "original SDK SD allocation/size is invalid")
        try:
            allocation = _Handle(self.owner, call, "LocalFree", original_closer, slot=slot,
                           result_from_output=True).adopt(slot.value)
        except BaseException:
            call.state = "UNKNOWN"
            raise
        raw = C.string_at(allocation.arg(), length.value)
        allocation.close()
        return raw

    def service_security(self, handle, raw, *, service_sid=None):
        check_security(raw, service=True, service_sid=service_sid)
        storage = C.create_string_buffer(raw, len(raw))
        self.owner.call("SetServiceObjectSecurity", (handle.arg(), 7, storage), outputs=(storage,))

    def file_security(self, handle, raw):
        sd = decode_sd(raw)
        storage = C.create_string_buffer(raw, len(raw))
        base = C.addressof(storage)
        owner, group, dacl = sd["offsets"]
        self.owner.call("SetSecurityInfo", (handle.arg(), 1, 0x80000007,
                        HANDLE(base + owner), HANDLE(base + group), HANDLE(base + dacl), None),
                        "DWORD", outputs=(storage,))

    def _open(self, path, directory, *, write=False, create=False, raw_sd=None, share=None, delete=False,
              no_delete=False, list_directory=False):
        storage = C.create_string_buffer(raw_sd, len(raw_sd)) if raw_sd is not None else None
        sa = _SecurityAttributes(C.sizeof(_SecurityAttributes), C.addressof(storage), 0) if storage is not None else None
        access = 0xC00F0000 if write else (0x20080 if directory else 0x80020000)
        if list_directory:
            # FILE_LIST_DIRECTORY is the directory-form share-COUNTED access
            # (MS-FSA maps it to DIRECTORY_LIST, checked like FILE_READ_DATA).
            # Metadata-only opens do not participate in the share checks; a
            # retained directory pin needs a counted grant to deny DELETE.
            access |= 0x1
        if delete:
            access |= 0x10000
        if no_delete:
            # 0xC00F0000 already contains DELETE (0x00010000).  A retained
            # identity pin must NOT hold DELETE: under the bidirectional share
            # check, any later open whose share mode lacks FILE_SHARE_DELETE is
            # refused against an existing handle that was granted DELETE --
            # exactly how the broker journal's rw open failed.  Dropping the
            # grant keeps the namespace guard (this handle still shares no
            # DELETE) while letting share-correct opens coexist.
            access &= ~0x10000
        if share is None:
            share = 1 if write or not directory else 3
        flags = 0x00200000 | (0x02000000 if directory else 0x80)
        return self.owner.acquire("CreateFileW",
            (path, access, share, C.byref(sa) if sa is not None else None, 1 if create else 3, flags, None),
            "CloseHandle", keepalive=(storage, sa))

    def open_node(self, path, directory, *, protect_ancestor=False):
        if protect_ancestor and not directory:
            fail("PIN_ACCESS", "an ancestor pin must be a directory")
        # Retain READ|WRITE sharing for approved creates below this directory,
        # but omit DELETE sharing and request a share-counted directory right.
        return self._open(path, directory, list_directory=protect_ancestor)

    def capture_node(self, path, directory):
        # An object the compiler created is finalized with SetSecurityInfo and
        # may have to be deleted by restore, so it needs the create-path
        # WRITE_DAC/WRITE_OWNER/DELETE rights; open_node stays read-only.
        return self._open(path, directory, write=True, create=False)

    def bridge_node(self, path, directory):
        return self._open(path, directory, share=7)

    def runtime_node(self, path, directory):
        # READ|DELETE sharing permits a later *new* compared DELETE pin, while
        # no WRITE sharing admits a lingering writer or a writable file mapping.
        return self._open(path, directory, share=5)

    def runtime_node_mutable(self, path, directory):
        # The runtime-mutable class (and every namespace-protected ancestor
        # directory) is the deliberate WRITE-SHARING exception, and the
        # exception is exactly READ|WRITE: the
        # original owner keeps its read-only HANDLE on the exact object so the
        # one known runtime writer (the ControlDaemon store, which Windows
        # SQLite opens sharing READ|WRITE) may hold the bytes, while this pin
        # carries neither WRITE nor DELETE access itself.
        # A protected DIRECTORY additionally opens with FILE_LIST_DIRECTORY
        # (0x1, the directory form of share-counted FILE_READ_DATA) so the pin
        # itself participates in the MS-FSA share checks, and it holds NO
        # DELETE grant: under the bidirectional share rule a retained DELETE
        # grant would refuse every later open that does not share DELETE --
        # exactly the approved child creations (CREATE_NEW opens) and the
        # broker journal's SQLite rw opens this class must permit.
        # Granting no FILE_SHARE_DELETE is the point: FILE_SHARE_DELETE (the
        # previous share=7) let any DELETE-privileged open RENAME or DELETE the
        # same object out from under the pin and swap a new object back in,
        # which even a fresh post-hoc identity compare cannot close.  At share=3
        # Windows itself refuses any open that wants DELETE access against the
        # live pin, so rename, deletion and replacement cannot even start.  The
        # comparisons still re-prove this HANDLE's identity, final path, kind
        # and raw security descriptor on every pass.
        return self._open(path, directory, share=3, list_directory=bool(directory))

    def restore_node(self, path, directory):
        # A new SDK acquisition with DELETE but no WRITE/WRITE_DAC/WRITE_OWNER;
        # original Bootstrap comparison binds it before any deletion is allowed.
        return self._open(path, directory, delete=True, share=5)

    def absent(self, path):
        try:
            handle = self._open(path, True)
        except KnownSdkFailure as exc:
            if exc.winerror in (2, 3):
                return True
            raise
        handle.close()
        return False

    def _read_blocks(self, handle, size):
        if type(size) is not int or not 0 <= size <= MAX_FILE:
            fail("FILE_BOUNDS", "bounded actual file length required")
        self.owner.call("SetFilePointerEx", (handle.arg(), 0, None, 0))
        buffer, consumed = C.create_string_buffer(65536), 0
        while consumed < size:
            count = DWORD()
            requested = min(len(buffer), size - consumed)
            self.owner.call("ReadFile", (handle.arg(), buffer, requested, C.byref(count), None),
                            outputs=(buffer, count), release_buffers_on_terminal=True)
            if not 0 < count.value <= requested:
                fail("FILE_BOUNDS", "short/oversized native file read")
            consumed += count.value
            yield bytes(buffer.raw[:count.value])
        count = DWORD()
        self.owner.call("ReadFile", (handle.arg(), buffer, 1, C.byref(count), None),
                        outputs=(buffer, count), release_buffers_on_terminal=True)
        if count.value != 0:
            fail("FILE_DRIFT", "actual file exceeds pinned length")

    def read(self, handle, size):
        if size > MAX_ARCHIVE:
            fail("FILE_BOUNDS", "bounded parser material read required")
        return b"".join(self._read_blocks(handle, size))

    def _file_identity(self, handle):
        full = _FileIdInfo()
        try:
            # FILE_INFO_BY_HANDLE_CLASS.FileIdInfo = 18. The original call
            # holder owns this exact output buffer before native dispatch.
            self.owner.call("GetFileInformationByHandleEx",
                            (handle.arg(), 18, C.byref(full), C.sizeof(full)), outputs=(full,))
        except KnownSdkFailure as exc:
            if exc.winerror in (1, 50, 87, 120):
                raise BootstrapError("FILE_ID_CAPABILITY",
                    f"full FileIdInfo is required; no legacy identity fallback (Win32 {exc.winerror})") from exc
            raise
        # Treat the ID as opaque bytes; this lossless encoding assigns no
        # filesystem semantics to its high/low parts.
        return full.volume, int.from_bytes(bytes(full.file_id), "little")

    def image(self, handle, path, directory):
        identity = self._file_identity(handle)
        info = _FileInfo()
        self.owner.call("GetFileInformationByHandle", (handle.arg(), C.byref(info)), outputs=(info,))
        if info.attributes & 0x400 or bool(info.attributes & 0x10) != directory or (not directory and info.links != 1):
            fail("FILE_KIND", "no reparse points, hardlinks or file/directory substitution")
        final = C.create_unicode_buffer(32768)
        # Return is a character count (zero failure), never a BOOL conversion.
        length = self.owner.call("GetFinalPathNameByHandleW", (handle.arg(), final, len(final), 0),
                                 "COUNT", outputs=(final,), release_buffers_on_terminal=True)
        if not 0 < length < len(final):
            fail("FILE_PATH", "actual final path exceeds buffer")
        actual = final.value
        if actual.startswith("\\\\?\\"):
            actual = actual[4:]
        if ntpath.normcase(ntpath.normpath(actual)) != ntpath.normcase(ntpath.normpath(path)):
            fail("FILE_ESCAPE", "retained HANDLE does not resolve to exact canonical path")
        size = (info.size_high << 32) | info.size_low
        hasher = hashlib.sha256()
        if not directory:
            for block in self._read_blocks(handle, size):
                hasher.update(block)
        raw_sd = self._raw_sd(handle)
        after = _FileInfo()
        self.owner.call("GetFileInformationByHandle", (handle.arg(), C.byref(after)), outputs=(after,))
        after_identity = self._file_identity(handle)
        # Access time is not part of identity; reads can legitimately update it.
        def stable(x):
            return (x.attributes, x.size_high, x.size_low,
                    x.links, x.creation.low, x.creation.high, x.write.low, x.write.high)
        if identity != after_identity or stable(info) != stable(after):
            fail("FILE_DRIFT", "file identity/size/times changed during pinned read")
        return NodeImage(identity, directory,
                         0 if directory else size, None if directory else hasher.hexdigest(),
                         raw_sd, info.attributes, info.links,
                         () if directory else ((info.creation.high << 32) | info.creation.low,
                                               (info.write.high << 32) | info.write.low))

    def fresh_image(self, path, directory):
        # Retained installation handles include WRITE and DELETE access. The
        # readonly comparison must share both in addition to READ; it does not
        # request those rights or replace/close the original created owner.
        h = self._open(path, directory, share=7)
        result = self.image(h, path, directory)
        h.close()
        return result

    def create_directory(self, path, raw_sd, parent):
        check_security(raw_sd, directory=True)
        storage = C.create_string_buffer(raw_sd, len(raw_sd))
        sa = _SecurityAttributes(C.sizeof(_SecurityAttributes), C.addressof(storage), 0)
        self.owner.call("CreateDirectoryW", (path, C.byref(sa)), outputs=(storage, sa))
        # A failed/ambiguous open after successful mkdir cannot be adopted by
        # path. apply retains the original successful call and becomes UNKNOWN.
        return self._open(path, True, write=True)

    def create_file(self, path, raw_sd, source, size):
        handle = self._open(path, False, write=True, create=True, raw_sd=raw_sd)
        for block in self._read_blocks(source, size):
            buffer = C.create_string_buffer(block, len(block))
            consumed = 0
            while consumed < len(block):
                count = DWORD()
                self.owner.call("WriteFile", (handle.arg(), HANDLE(C.addressof(buffer) + consumed),
                    len(block) - consumed, C.byref(count), None),
                    outputs=(buffer, count), release_buffers_on_terminal=True)
                if not 0 < count.value <= len(block) - consumed:
                    fail("FILE_WRITE_UNKNOWN", "write count invalid after native write")
                consumed += count.value
        self.owner.call("FlushFileBuffers", (handle.arg(),))
        return handle

    def names(self, path):
        data = _FindData()
        try:
            find = self.owner.acquire("FindFirstFileW", (path + "\\*", C.byref(data)), "FindClose")
        except KnownSdkFailure as exc:
            if exc.winerror == 2:
                return set()
            raise
        answer = set()
        while True:
            raw = bytes(data.name)
            end = next((n for n in range(0, len(raw), 2) if raw[n:n + 2] == b"\0\0"), -1)
            if end < 0:
                fail("FIND_BOUNDS", "unterminated native child name")
            name = raw[:end].decode("utf-16-le")
            if name not in {".", ".."}:
                _part(name)
                if data.attributes & 0x400 or name.casefold() in {x.casefold() for x in answer}:
                    fail("FIND_REPARSE", "unexpected reparse/duplicate child preserved")
                answer.add(name)
                if len(answer) > MAX_FILES * 20:
                    fail("FIND_BOUNDS", "directory child count exceeds finite bound")
            try:
                self.owner.call("FindNextFileW", (find.arg(), C.byref(data)), outputs=(data,))
            except KnownSdkFailure as exc:
                if exc.winerror == 18:
                    break
                raise
        find.close()
        return answer

    def delete_service(self, handle):
        self.owner.call("DeleteService", (handle.arg(),))

    def delete_node(self, handle):
        deletion = _Disposition(1)  # SDK BOOLEAN, not Win32 BOOL
        self.owner.call("SetFileInformationByHandle",
                        (handle.arg(), 4, C.byref(deletion), C.sizeof(deletion)), outputs=(deletion,))

    def _token_buffer(self, token, level):
        # TOKEN_ELEVATION is exactly one DWORD; other token classes are variable-sized.
        size = C.sizeof(DWORD) if level == 20 else 65536
        buffer, needed = C.create_string_buffer(size), DWORD()
        self.owner.call("GetTokenInformation", (token.arg(), level, buffer, len(buffer), C.byref(needed)),
                        outputs=(buffer, needed), release_buffers_on_terminal=True)
        if not 4 <= needed.value <= len(buffer):
            fail("TOKEN_BOUNDS", "native token output exceeds bound")
        return buffer, needed.value

    def context(self):
        self.owner.check()  # re-read the actual token; never approve from a cached context
        slot = HANDLE()
        original_closer = self.function("CloseHandle")
        call = _Call(self.owner, "OpenProcessToken", self.function("OpenProcessToken"),
                     (HANDLE(-1), 8, C.byref(slot)), "BOOL", (slot, original_closer))
        self.owner.check()
        try:
            call.run()
        except BaseException:
            if slot.value is not None:
                call.state = "UNKNOWN"
            raise
        if slot.value is None:
            call.state = "UNKNOWN"
            fail("TOKEN_UNKNOWN", "SDK token result has no original handle")
        try:
            token = _Handle(self.owner, call, "CloseHandle", original_closer, slot=slot,
                       result_from_output=True).adopt(slot.value)
        except BaseException:
            call.state = "UNKNOWN"
            raise
        user, used = self._token_buffer(token, 1)
        ptr = HANDLE.from_buffer(user).value
        if not ptr or not C.addressof(user) <= ptr <= C.addressof(user) + used - 8:
            fail("TOKEN_BOUNDS", "TOKEN_USER SID pointer outside original buffer")
        text, _ = _sid(C.string_at(ptr, used - (ptr - C.addressof(user))))
        elevation, _ = self._token_buffer(token, 20)
        elevated = DWORD.from_buffer(elevation).value
        admin_sid, member = C.create_string_buffer(_sid_bytes(BA)), BOOL()
        self.owner.call("CheckTokenMembership", (None, admin_sid, C.byref(member)), outputs=(admin_sid, member))
        privileges, used = self._token_buffer(token, 3)
        count = DWORD.from_buffer(privileges).value
        if count > 128 or 4 + count * 12 > used:
            fail("TOKEN_BOUNDS", "TOKEN_PRIVILEGES count exceeds original buffer")
        luid = _Luid()
        self.owner.call("LookupPrivilegeValueW", (None, "SeRestorePrivilege", C.byref(luid)), outputs=(luid,))
        enabled = False
        for n in range(count):
            low, high, flags = struct.unpack_from("<IiI", privileges.raw, 4 + n * 12)
            if (low, high) == (luid.low, luid.high) and flags & 2:
                enabled = True
        result = {"elevated_admin": text == SY or bool(elevated and member.value),
                  "can_assign_SYSTEM_owner": text == SY or enabled,
                  "token_user_sid": text, "enables_privileges": False}
        token.close()
        return dict(result)


COMPANION_INTENT_SCHEMA = "comsol-mcp.windows-companion-service-intent/1"
COMPANION_SERVICE_TYPE = 0x10
COMPANION_ERROR_CONTROL = 1
COMPANION_ACCOUNT = "LocalSystem"
COMPANION_SID_TYPE = 1
COMPANION_PRIMARY_SID_TYPE = 3
COMPANION_START_TYPES = (2, 3)
COMPANION_MAX_ARGV = 32
COMPANION_SECRET_MARKERS = ("password", "passwd", "secret", "token", "credential", "apikey", "api_key")
_retained_companions: list = []


def await_scm_name_removal(backend, manager, name, image):
    # Observe the asynchronous SCM name removal after the original DeleteService
    # and original close already completed.  The destructive SCM act ran exactly
    # once through the original retained CreateService handle; this loop issues
    # no further mutation and every fresh lookup is a query-plus-close witness
    # held by the original owner, so a name-matching object is never adopted as
    # an operation target.  Each poll that still finds the name requires an exact
    # match of the pinned image on the queried surface (static config, config2
    # extras, raw SD, non-counter status members, stopped state/pid, no
    # dependents): any observed mismatch or unexpected SDK error fails closed
    # immediately.  A same-name replacement constructed byte-identically across
    # that queried surface is indistinguishable through these APIs (no
    # creation-time or instance nonce exists in them), so it can only extend the
    # bounded window; it cannot grant authority.  Proceeding requires
    # ERROR_SERVICE_DOES_NOT_EXIST (1060) on the fresh lookup; an unresolved
    # window fails closed with the owned resources retained.
    deadline = _service_delete_clock() + SERVICE_DELETE_OBSERVATION_LIMIT_S
    while True:
        try:
            backend.compare_service_name(manager, name, image)
        except KnownSdkFailure as exc:
            if exc.function == "OpenServiceW" and exc.winerror == 1060:
                return  # ERROR_SERVICE_DOES_NOT_EXIST: removal observed inside the window
            raise
        if _service_delete_clock() >= deadline:
            fail("SERVICE_DELETE_PENDING",
                 "marked service outlasted the bounded delete-observation window; retain resources")
        _service_delete_wait(SERVICE_DELETE_POLL_INTERVAL_S)


def _json_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            fail("COMPANION_PLAN_DUPLICATE", "duplicate JSON field")
        result[key] = value
    return result


@dataclass(frozen=True)
class CompanionIntent:
    """Immutable companion (broker) service intent; not an installer owner."""
    service_name: str
    display_name: str
    primary_service_name: str
    primary_service_sid: str
    service_sid: str
    binary_relative: str
    config_relative: str
    binary_path: str
    config_path: str
    argv: tuple
    command_line: str
    start_type: int
    service_sid_type: int
    binary_sha256: str
    binary_size: int
    binary_security_sha256: str
    config_sha256: str
    config_size: int
    config_security_sha256: str
    service_security_sha256: str
    sha256: str
    original_raw: bytes
    schema: str = COMPANION_INTENT_SCHEMA


def parse_companion_plan(raw, plan):
    """Closed companion intent bound to one approved primary Bootstrap plan."""
    if type(plan) is not BootstrapIntent:
        fail("COMPANION_PLAN", "an approved primary Bootstrap intent is required")
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_PLAN:
        fail("COMPANION_PLAN_BYTES", "bounded UTF-8 JSON bytes required")
    try:
        doc = json.loads(raw, object_pairs_hook=_json_pairs,
                         parse_constant=lambda value: fail("COMPANION_PLAN_JSON", "nonfinite JSON"))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise BootstrapError("COMPANION_PLAN_JSON", "invalid bounded JSON") from exc
    _fields(doc, {"schema", "service_name", "display_name", "primary_service_name",
                  "primary_service_sid", "service_sid", "binary_relative", "config_relative",
                  "argv", "quoted_command_line", "start_type", "service_sid_type",
                  "binary_sha256", "binary_size", "binary_security_sha256", "config_sha256",
                  "config_size", "config_security_sha256", "service_security_sha256"})
    if doc["schema"] != COMPANION_INTENT_SCHEMA:
        fail("COMPANION_PLAN_SCHEMA", "closed companion intent schema required")
    if type(doc["service_sid_type"]) is not int or doc["service_sid_type"] != COMPANION_SID_TYPE:
        fail("COMPANION_PLAN_SCHEMA", "the companion SID type must be pinned UNRESTRICTED")
    name, display = doc["service_name"], doc["display_name"]
    if (type(name) is not str or not re.fullmatch(r"ComsolMCP_[A-Za-z0-9_-]{1,60}", name)
            or type(display) is not str or not 1 <= len(display) <= 64
            or name.casefold() == plan.service_name.casefold()
            or doc["primary_service_name"] != plan.service_name):
        fail("COMPANION_PLAN_SERVICE", "one distinct new ComsolMCP companion namespace required")
    for field in ("service_sid", "primary_service_sid"):
        value = doc[field]
        if type(value) is not str or not re.fullmatch(r"S-1-5-80-(\d+-){4}\d+", value):
            fail("COMPANION_PLAN_SID", "pinned derived NT SERVICE SIDs required")
    if doc["service_sid"] == doc["primary_service_sid"]:
        fail("COMPANION_PLAN_SID", "companion and primary service SIDs must differ")
    if type(doc["start_type"]) is not int or doc["start_type"] not in COMPANION_START_TYPES:
        fail("COMPANION_PLAN_START", "only automatic or manual companion start is approved")
    binary_relative, config_relative = _relative(doc["binary_relative"]), _relative(doc["config_relative"])
    inventory = {item.path: item for item in plan.files}
    binary_row = inventory.get(binary_relative)
    if binary_row is None or binary_row.role != "python" or not binary_row.size:
        fail("COMPANION_PLAN_INVENTORY", "companion binary must be the approved installed Python entrypoint")
    if not config_relative.startswith("profiles/") or not config_relative.endswith(".json"):
        fail("COMPANION_PLAN_INVENTORY", "companion config must be a materialized profiles JSON")
    binary_path, config_path = plan.destination(binary_relative), plan.destination(config_relative)
    argv = doc["argv"]
    # The companion launch command mirrors the primary plan: when the approved
    # primary plan's pinned argv carries the admission barrier flag (which only
    # a broker-enabled plan can), the companion binPath must carry the SAME
    # flag, because the fence admits the births of BOTH services and neither
    # start may select the barrier path on one side alone.  A flag the plan
    # does not pin cannot be added here, and a pinned one cannot be dropped.
    expected_argv = [binary_path, "-B", "-I", "-m",
                     "comsol_mcp._windows_t037_privileged_broker", config_path]
    if ADMISSION_BARRIER_FLAG in plan.argv:
        expected_argv.append(ADMISSION_BARRIER_FLAG)
    if (type(argv) is not list or argv != expected_argv
            or any(type(arg) is not str or not arg for arg in argv)
            or any(marker in arg.casefold() for arg in argv for marker in COMPANION_SECRET_MARKERS)):
        fail("COMPANION_PLAN_COMMAND",
             "companion argv must name exactly the pinned broker module, config and barrier flag")
    command_line = subprocess.list2cmdline(argv)  # formatting only: never executed
    if doc["quoted_command_line"] != command_line:
        fail("COMPANION_PLAN_COMMAND", "exact argv array and Windows quoted command line required")
    for field in ("binary_sha256", "config_sha256", "binary_security_sha256", "config_security_sha256",
                  "service_security_sha256"):
        _hex(doc[field])
    for field in ("binary_size", "config_size"):
        if type(doc[field]) is not int or not 0 <= doc[field] <= MAX_FILE:
            fail("COMPANION_PLAN_BYTES", "bounded companion file sizes required")
    if doc["binary_size"] != binary_row.size or doc["binary_sha256"] != binary_row.sha256:
        fail("COMPANION_PLAN_HASH", "companion binary pin differs from the approved inventory")
    return CompanionIntent(name, display, plan.service_name, doc["primary_service_sid"], doc["service_sid"],
                           binary_relative, config_relative, binary_path, config_path, tuple(argv),
                           command_line, doc["start_type"], COMPANION_SID_TYPE, doc["binary_sha256"],
                           doc["binary_size"], doc["binary_security_sha256"], doc["config_sha256"],
                           doc["config_size"], doc["config_security_sha256"], doc["service_security_sha256"],
                           digest(raw), raw)


class CompanionServiceInstaller:
    """Second (broker) SCM service under the same original-owner rules.

    This owner creates, pins and removes only the companion service.  The primary
    service is read here and never mutated: its pinned RESTRICTED SID type and
    full service image are proved before the first write and again after the
    destructive SCM act, tolerating only the runtime status counters that Windows
    itself may change.
    """

    def __init__(self, intent, plan, backend, *, seal):
        if seal not in {_SEAL, _TEST_SEAL} or type(intent) is not CompanionIntent:
            fail("ORIGINAL_OWNER", "private companion installer construction required")
        if seal is _SEAL and type(backend) is not _Windows:
            fail("ORIGINAL_OWNER", "native companion installation has no caller backend injection")
        if type(plan) is not BootstrapIntent or plan.service_name != intent.primary_service_name:
            fail("ORIGINAL_OWNER", "companion intent must bind the approved primary plan")
        self._seal, self.intent, self.plan, self.backend = seal, intent, plan, backend
        self.owner = backend.owner
        if self.owner.api is not backend:
            fail("ORIGINAL_OWNER", "companion installer must use its backend owner")
        self.state = "NEW"
        self.manager = self.writable_manager = self.service = None
        self.service_image = self.primary_image = None
        self.service_sid = None
        self.file_images = None
        self.apply_started = self.restore_started = False
        self._retention_registered = False
        # Liveness records proven by the owning Bootstrap lifecycle; None until
        # the lifecycle has ever started this service.  They are never caller-set.
        # _process_handle is the ORIGINAL retained process HANDLE for this
        # companion's recorded running pid, held by the owning lifecycle.
        self._liveness = None
        self._primary_liveness = None
        self._process_handle = None
        # W30 companion effect receipts: the closed journals of readback-verified
        # SCM acts and the one-shot APPLY/RESTORE receipts minted only from them
        # by this owner (_windows_bootstrap_companion_receipts). They are never
        # caller-set and never adoptable from a dict, file or daemon bookkeeping.
        self._effect_journal = []
        self._restore_journal = []
        self._apply_receipt = None
        self._restore_receipt = None
        self._restore_pinned_image = None

    def _retain(self):
        if not self._retention_registered:
            _retained_companions.append(self)
            self._retention_registered = True

    def _guard(self, states):
        if (self._seal not in {_SEAL, _TEST_SEAL} or self.state not in states
                or self.owner is not self.backend.owner or self.owner.api is not self.backend):
            fail("ORIGINAL_OWNER", "original companion installer state is not eligible")
        self.owner.check()

    def _pinned_files(self):
        # The pinned bytes and DACL of both companion objects are read through the
        # same identity/SD machinery the primary install uses; nothing is adopted
        # from a path name alone.
        from ._windows_t037_native import canonical_security_descriptor_sha256
        images = {}
        # Two closed DACL policies are legitimate for the two companion objects, and the plan's
        # digest pin -- already re-proven against the trusted profile identity -- decides which one
        # is required: an installed code target carries the primary service SID's read right, while
        # a generated broker config keeps the installer's private SYSTEM/Administrators config
        # policy and is read by the broker's own LocalSystem token, never by the primary RESTRICTED
        # daemon.  An unapproved shape still fails closed.
        private_config_sd = canonical_security_descriptor_sha256(self.backend.sd(False))
        for path, size, sha256, sd_sha256 in (
                (self.intent.binary_path, self.intent.binary_size, self.intent.binary_sha256,
                 self.intent.binary_security_sha256),
                (self.intent.config_path, self.intent.config_size, self.intent.config_sha256,
                 self.intent.config_security_sha256)):
            handle = self.backend.open_node(path, False)
            try:
                image = self.backend.image(handle, path, False)
                if sd_sha256 == private_config_sd:
                    check_security(image.raw_sd)
                else:
                    check_security(image.raw_sd, service_sid=self.intent.primary_service_sid)
                if ((image.size, image.sha256) != (size, sha256)
                        or canonical_security_descriptor_sha256(image.raw_sd) != sd_sha256):
                    fail("COMPANION_FILE_PIN", "companion binary/config bytes or ACL differ from the pinned identity")
            except BaseException:
                # A refusal never retries and never leaves a lingering read pin:
                # closing is explicit, and a failed close still retains it.
                handle.close()
                raise
            images[path] = (image.identity, image.size, image.sha256, sd_sha256)
            handle.close()
        return images

    def _primary_snapshot(self):
        image = self.backend.read_service_image(self.manager, self.intent.primary_service_name)
        expected = {"sid_type": COMPANION_PRIMARY_SID_TYPE, "account": COMPANION_ACCOUNT,
                    "binary": self.plan.command_line, "service_type": 0x10, "start_type": 3,
                    "error_control": 1, "group": "", "tag": 0, "dependencies": (),
                    "display": self.plan.service_name}
        if any(image.get(k) != v for k, v in expected.items()):
            fail("PRIMARY_NOT_RESTRICTED",
                 "companion lifecycle requires the exact pinned primary RESTRICTED service")
        return image

    def _verify_primary_untouched(self, liveness=None):
        actual = self._primary_snapshot()
        drift = (service_image_pinned_drift(actual, self.primary_image) if liveness is None
                 else liveness_drift(actual, self.primary_image, liveness))
        if drift:
            fail("PRIMARY_SERVICE_DRIFT",
                 "primary service identity changed during the companion lifecycle: " + ",".join(drift))
        self.primary_image = actual

    def prepare(self):
        self._guard({"NEW"})
        self._retain()
        context = self.backend.context()
        if not (context.get("elevated_admin") and context.get("can_assign_SYSTEM_owner")):
            fail("ACTOR_NOT_SYSTEM", "the actual SYSTEM/elevated actor is required")
        # A process token identity is never treated as a service identity: both
        # service SIDs below come only from actual LookupAccountNameW results.
        self.manager = self.backend.manager(False)
        if not self.backend.service_absent(self.manager, self.intent.service_name):
            fail("COMPANION_EXISTS", "companion service namespace must be absent before install")
        self.primary_image = self._primary_snapshot()
        if self.backend.lookup_service_sid(self.intent.primary_service_name) != self.intent.primary_service_sid:
            fail("PRIMARY_SERVICE_SID", "actual primary service SID differs from the pinned identity")
        self.file_images = self._pinned_files()
        self.state = "PREPARED"
        return {"state": self.state, "service_name": self.intent.service_name,
                "primary_service_name": self.intent.primary_service_name,
                "primary_sid_type": self.primary_image["sid_type"],
                "intent_sha256": self.intent.sha256, "native_start": "NOT_RUN"}

    def compare(self):
        self._guard({"APPLYING", "INSTALLED_STOPPED", "PARTIAL_KNOWN", "RESTORING",
                     "SERVICES_RUNNING", "SERVICES_STOPPED"})
        actual = self.backend.service_image(self.service)
        if self._liveness is None:
            if (service_image_pinned_drift(actual, self.service_image) or actual["state"] != 1
                    or actual["pid"] != 0 or actual.get("dependents")):
                fail("COMPANION_SERVICE_DRIFT", "companion config/raw SD/status differs or is live")
            self.backend.compare_service_name(self.manager, self.intent.service_name, actual)
        else:
            drift = liveness_drift(actual, self.service_image, self._liveness)
            if drift:
                fail("COMPANION_SERVICE_DRIFT",
                     "companion differs outside the recorded original liveness (" + ",".join(drift) + ")")
            if self._liveness["state"] == 4:
                if self._process_handle is None or self._process_handle.closed:
                    fail("PROCESS_HANDLE_UNRETAINED",
                         "the running companion must stay bound to the ORIGINAL process HANDLE opened "
                         "at its start; re-opening a pid is never accepted as a birth witness")
                if self.backend.process_birth(self._process_handle) != self._liveness["birth"]:
                    fail("PROCESS_BIRTH_DRIFT",
                         "the retained companion process HANDLE reports a creation time other than the "
                         "recorded original birth")
                self.backend.compare_service_name_liveness(
                    self.manager, self.intent.service_name, actual, self._liveness)
            else:
                self.backend.compare_service_name(self.manager, self.intent.service_name, actual)
        if self.backend.lookup_service_sid(self.intent.service_name) != self.intent.service_sid:
            fail("COMPANION_SERVICE_SID", "actual companion service SID differs from the pinned identity")
        self.service_image = actual

    def apply(self):
        self._guard({"PREPARED"})
        if self.apply_started:
            fail("COMPANION_NO_REPEAT", "one companion install attempt per original owner")
        self.apply_started, self.state = True, "APPLYING"
        try:
            from . import _windows_bootstrap_companion_receipts as receipts
            self.file_images = self._pinned_files()  # re-pinned immediately before the SCM write
            self.writable_manager = self.backend.manager(True)
            self.service = self.backend.create_companion_service(self.writable_manager, self.intent)
            self.service_image = self.backend.service_image(self.service)
            self.backend.check_companion_initial(self.service_image, self.intent)
            receipts.record_effect(self, "SERVICE_CREATED_READBACK",
                                   receipts.image_digest(self.service_image))
            before = self.service_image
            self.backend.configure(self.service, "sid_type", COMPANION_SID_TYPE)
            actual = self.backend.service_image(self.service)
            # Same strict field projection the rest of the lifecycle uses: only the QueryServiceStatusEx
            # runtime exit/checkpoint/wait-hint counters may differ between two queries of this stopped
            # service.  Every config field, the raw SD, the SID binding and the remaining status members
            # must still be exact, and the service must still be stopped with no process.
            drift = service_image_pinned_drift(actual, {**before, "sid_type": COMPANION_SID_TYPE})
            if drift or actual["state"] != 1 or actual["pid"] != 0:
                fail("COMPANION_READBACK", "companion SID configuration postimage differs (" + ",".join(drift) + ") or is live")
            self.service_image = actual
            receipts.record_effect(self, "SID_TYPE_SET_READBACK", receipts.image_digest(actual))
            before = self.service_image
            self.backend.service_security(
                self.service, self.backend.sd(False, service=True, service_sid=self.intent.primary_service_sid),
                service_sid=self.intent.primary_service_sid)
            actual = self.backend.service_image(self.service)
            check_security(actual["raw_sd"], service=True, service_sid=self.intent.primary_service_sid)
            from ._windows_t037_native import canonical_security_descriptor_sha256
            # The DACL is the one field this step is allowed to change, and only to the pinned value.
            # Everything else goes through the pinned-drift projection, with the stopped/no-process
            # requirement stated explicitly instead of implied by whole-image equality.
            drift = [name for name in service_image_pinned_drift(actual, before) if name != "raw_sd"]
            if (drift or actual["state"] != 1 or actual["pid"] != 0
                    or canonical_security_descriptor_sha256(actual["raw_sd"])
                    != self.intent.service_security_sha256):
                fail("COMPANION_SECURITY_PIN", "companion service DACL or other config changed or differs ("
                     + ",".join(drift) + ")")
            self.service_image = actual
            receipts.record_effect(self, "SERVICE_DACL_PINNED_READBACK", receipts.image_digest(actual))
            self.service_sid = self.backend.lookup_service_sid(self.intent.service_name)
            if self.service_sid != self.intent.service_sid:
                fail("COMPANION_SERVICE_SID", "actual companion service SID differs from the pinned identity")
            receipts.record_effect(self, "SERVICE_SID_LOOKUP", digest(canonical(self.service_sid)))
            self.compare()
            receipts.record_effect(self, "FULL_COMPARE", receipts.image_digest(self.service_image))
            self._verify_primary_untouched()
            receipts.record_effect(self, "PRIMARY_UNTOUCHED", receipts.image_digest(self.primary_image))
            # The terminal readbacks are proven, so seal the APPLY receipt here,
            # before the state transition: no INSTALLED_STOPPED owner may exist
            # without its own effect receipt, and a mint failure leaves the
            # completed effect UNKNOWN (never a claimed APPLY without proof).
            self._apply_receipt = receipts.mint_apply_receipt(self)
            self.state = "INSTALLED_STOPPED"
            return {"state": self.state, "service_name": self.intent.service_name,
                    "service_sid": self.service_sid, "sid_type": self.service_image["sid_type"],
                    "primary_sid_type": self.primary_image["sid_type"],
                    "intent_sha256": self.intent.sha256, "native_start": "NOT_RUN",
                    "apply_receipt_sha256": self._apply_receipt.receipt_sha256,
                    "receipt_authority": "ORIGINAL_IN_PROCESS_OWNER_ONLY",
                    "host_change_receipt_linkage": "BLOCKED_RECEIPT_OWNER_UNPROVEN_ACROSS_PROCESSES"}
        except BaseException as exc:
            # No automatic rollback and no write retry: an ambiguous effect stays
            # UNKNOWN with every original resource retained.
            known = isinstance(exc, KnownSdkFailure)
            if self.service is None and isinstance(exc, BootstrapError):
                # A closed-plan refusal before the first companion SCM write:
                # nothing was created and the read pins are closed, so the
                # attempt is provably pre-effect rather than ambiguous.
                self.state = "PREPARED"
            try:
                if not known:
                    raise exc
                self.compare()
                self._verify_primary_untouched()
                self.state = "PARTIAL_KNOWN"
            except BaseException:
                self.state, self.owner.uncertain = "UNKNOWN", True
            raise BootstrapError(getattr(exc, "code", "COMPANION_APPLY_UNKNOWN"), str(exc),
                                 owner=self) from exc

    def restore(self):
        self._guard({"INSTALLED_STOPPED", "PARTIAL_KNOWN", "SERVICES_STOPPED"})
        if self._liveness is not None and self._liveness["state"] != 1:
            fail("LIFECYCLE_RUNNING_RESTORE_REFUSED",
                 "the companion was started by its owning lifecycle and is not proven stopped")
        if self.restore_started or not self.apply_started:
            fail("COMPANION_RESTORE_NO_REPEAT", "original one-shot companion restore only")
        from . import _windows_bootstrap_companion_receipts as receipts
        try:
            self.compare()  # every comparison precedes the first destructive call
            self._verify_primary_untouched(self._primary_liveness)
            receipts.record_effect(self, "PRE_DELETE_COMPARE", receipts.image_digest(self.service_image))
            receipts.record_effect(self, "PRIMARY_UNTOUCHED_PRE", receipts.image_digest(self.primary_image))
            if self._apply_receipt is not None:
                # Original-owner verification: this owner's own minted APPLY
                # receipt object, re-read against the live service through the
                # retained original handle, must still bind the exact effect.
                receipts.verify_apply_receipt(self, self._apply_receipt)
                receipts.record_effect(self, "APPLY_RECEIPT_VERIFIED", self._apply_receipt.receipt_sha256)
        except BaseException as exc:
            self.state, self.owner.uncertain = "UNKNOWN", True
            raise BootstrapError(getattr(exc, "code", "COMPANION_RESTORE_COMPARE_UNKNOWN"), str(exc),
                                 owner=self) from exc
        self.restore_started, self.state = True, "RESTORING"
        try:
            pinned = self.service_image
            self._restore_pinned_image = pinned
            self.backend.delete_service(self.service)
            receipts.record_effect(self, "DELETE_VIA_ORIGINAL_HANDLE", receipts.image_digest(pinned))
            self.service.close()
            receipts.record_effect(self, "HANDLE_KNOWN_CLOSED", receipts.image_digest(pinned))
            await_scm_name_removal(self.backend, self.manager, self.intent.service_name, pinned)
            if not self.backend.service_absent(self.manager, self.intent.service_name):
                fail("COMPANION_DELETE_UNKNOWN", "companion service name is not confirmed absent")
            receipts.record_effect(self, "NAME_ABSENT_READBACK",
                                   digest(canonical(self.intent.service_name)))
            self.file_images = self._pinned_files()
            receipts.record_effect(self, "FILES_REPINNED", receipts.file_pins_digest(self))
            self._verify_primary_untouched(self._primary_liveness)
            receipts.record_effect(self, "PRIMARY_UNTOUCHED_POST", receipts.image_digest(self.primary_image))
            if self._apply_receipt is not None:
                # RESTORE may only be sealed as the reversal of this owner's
                # proven APPLY; an unproven (PARTIAL_KNOWN) install is still
                # restorable but can never mint a RESTORE receipt.
                receipts.mint_restore_receipt(self)
            self.state = "RESTORED"
            if self in _retained_companions:
                _retained_companions.remove(self)
            return {"state": self.state, "service_name": self.intent.service_name,
                    "created_service_removed": True, "primary_sid_type": self.primary_image["sid_type"],
                    "primary_service_sid": self.intent.primary_service_sid,
                    "intent_sha256": self.intent.sha256, "native_start": "NOT_RUN",
                    "restore_receipt_sha256": (self._restore_receipt.receipt_sha256
                                               if self._restore_receipt is not None
                                               else "ABSENT_APPLY_UNPROVEN"),
                    "restore_source_apply_receipt_sha256": (self._apply_receipt.receipt_sha256
                                                            if self._apply_receipt is not None
                                                            else None),
                    "receipt_authority": "ORIGINAL_IN_PROCESS_OWNER_ONLY",
                    "host_change_receipt_linkage": "BLOCKED_RECEIPT_OWNER_UNPROVEN_ACROSS_PROCESSES"}
        except BaseException as exc:
            self.state, self.owner.uncertain = "UNKNOWN", True
            raise BootstrapError(getattr(exc, "code", "COMPANION_RESTORE_UNKNOWN"), str(exc),
                                 owner=self) from exc


def retained_companion_owners():
    return tuple(_retained_companions)
