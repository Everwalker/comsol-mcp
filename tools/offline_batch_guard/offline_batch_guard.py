"""Offline batch guard for a manually reviewed allowlist of pure-software pytest files.

Delivery shape. This is a helper for pre-screening a set that a human already read:
it runs one pinned-interpreter pytest child per shard, samples that child's current
resident size on its own timer through the handle it owns, and stops the batch when
the memory ceiling, the wall clock, a refused node, or a lost sampler is crossed.

Guarantees
  * selection comes only from an explicit reviewed allowlist, pinned by sha256;
    directories, globs, paths outside the tests root, and extra pytest options are
    refused, so nothing can silently widen what is collected
  * output and basetemp roots must be fresh, so an old receipt can never be re-read
    as a new result
  * the parent samples from just after spawn until the child exits, so start-up,
    import, collection, a hanging single test and shutdown are all covered even when
    the child has written no witness row at all
  * a batch with no executed test, or with everything skipped, is reported
    no_execution; unguarded runs are reported not_guarded; neither can be a pass
  * only the Popen handle this process created is ever signalled: terminate, then kill
    after the grace window. No name lookup, no process group, no other pid

Not guaranteed (read before use)
  * it is not a sandbox and not a hard memory ceiling: between two samples the child
    can grow past the limit, and it neither samples nor stops processes the test
    itself starts. Whole files and their imports need human review.
  * the child high-water mark and the parent's sampled current resident size are two
    different quantities and are recorded separately.
"""
import argparse
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = "COMSOL_MCP_OFFLINE_BATCH_GUARD_V3"
WITNESS_PLUGIN = "comsol_offline_witness"
FIXED_MARKER = "not comsol_server"
DEFAULT_LIMIT_MIB = 1200
DEFAULT_SHARD_SIZE = 8
DEFAULT_SAMPLE_S = 0.2
DEFAULT_GRACE_S = 5.0
DEFAULT_TIMEOUT_S = 600.0
DEFAULT_MAX_SAMPLE_FAILURES = 3
MAX_LOG_BYTES = 2 * 1024 * 1024
PROC_PIDTASKINFO = 4
TASKINFO_BYTES = 168
SELF_SAMPLE_MIN = 512 * 1024
EXIT_OK = 0
EXIT_OVER_LIMIT = 2
EXIT_TIMEOUT = 3
EXIT_TEST_FAILURE = 4
EXIT_LOST_CONTACT = 5
EXIT_REFUSED = 6
EXIT_FORBIDDEN_NODE = 7
EXIT_NO_EXECUTION = 8
EXIT_NOT_GUARDED = 9
EXIT_NO_SAMPLE = 10
ATTRIBUTION_NOTE = ("node and phase come from the last witness row at or before the "
                    "sample that set the peak; that row lags the running node by at "
                    "most one node and is absent during start-up, import and collection")


class SamplerError(Exception):
    pass


class Refused(ValueError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(65536)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def artifact(path: Path) -> dict | None:
    if not path.is_file():
        return None
    return {"path": str(path), "sha256": sha256_file(path), "bytes": path.stat().st_size}


def _libproc():
    # macOS keeps libproc in the dyld shared cache, so a path existence check can fail
    # even when loading works. Load by name first, then by absolute path.
    last = "unknown"
    for candidate in ("libproc.dylib", "/usr/lib/libproc.dylib"):
        try:
            lib = ctypes.CDLL(candidate)
            lib.proc_pidinfo.restype = ctypes.c_int
            lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                         ctypes.c_void_p, ctypes.c_int]
            return lib
        except OSError as exc:
            last = str(exc)
    raise SamplerError("libproc could not be loaded: " + last)


def sample_libproc_taskinfo(pid: int, ps_path: str) -> int:
    lib = _libproc()
    buf = ctypes.create_string_buffer(TASKINFO_BYTES)
    written = lib.proc_pidinfo(int(pid), PROC_PIDTASKINFO, 0, buf, TASKINFO_BYTES)
    if written is None or written < 16:
        raise SamplerError("proc_pidinfo returned " + str(written) + " bytes for pid " + str(pid))
    words = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint64))
    rss = int(words[1])
    if rss <= 0:
        raise SamplerError("non-positive resident size for pid " + str(pid))
    return rss


def sample_procfs_statm(pid: int, ps_path: str) -> int:
    path = "/proc/" + str(int(pid)) + "/statm"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            fields = handle.read().split()
    except OSError as exc:
        raise SamplerError("cannot read " + path + ": " + str(exc))
    if len(fields) < 2:
        raise SamplerError("short statm for pid " + str(pid))
    try:
        page = int(os.sysconf("SC_PAGE_SIZE"))
    except (ValueError, OSError):
        page = 4096
    rss = int(fields[1]) * page
    if rss <= 0:
        raise SamplerError("non-positive resident size for pid " + str(pid))
    return rss


def sample_ps_binary(pid: int, ps_path: str) -> int:
    try:
        done = subprocess.run([ps_path, "-o", "rss=", "-p", str(int(pid))],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SamplerError("ps sampler could not run: " + str(exc))
    if done.returncode != 0:
        raise SamplerError("ps sampler exit " + str(done.returncode) + ": "
                           + (done.stdout or "").strip()[:120])
    text = (done.stdout or "").strip()
    try:
        rss = int(text.split()[-1]) * 1024
    except ValueError:
        raise SamplerError("ps sampler output is not a number: " + text[:120])
    if rss <= 0:
        raise SamplerError("ps sampler gave non-positive rss for pid " + str(pid))
    return rss


SAMPLERS = {"libproc_taskinfo": sample_libproc_taskinfo, "procfs_statm": sample_procfs_statm,
            "ps_binary": sample_ps_binary}


def choose_sampler(name: str, ps_path: str) -> dict:
    # The sampler has to succeed on this machine before any child starts. Failure here
    # is a refusal; there is no silent fallback and no guarded-looking pass.
    if name == "none":
        return {"name": "none", "verified": False, "self_sample_bytes": None, "errors": ["not_guarded"]}
    if name != "auto" and name not in SAMPLERS:
        raise SamplerError("unknown sampler: " + name)
    order = list(SAMPLERS) if name == "auto" else [name]
    errors = []
    for candidate in order:
        try:
            value = SAMPLERS[candidate](os.getpid(), ps_path)
            if candidate != "ps_binary" and value < SELF_SAMPLE_MIN:
                raise SamplerError("implausible self sample of " + str(value) + " bytes")
            return {"name": candidate, "verified": True, "self_sample_bytes": value, "errors": errors}
        except SamplerError as exc:
            errors.append(candidate + ": " + str(exc))
    raise SamplerError("; ".join(errors))


def child_environment(repo: Path, tool_dir: Path, out: Path, tmp: Path) -> dict:
    # A closed environment: no inherited pytest option, no plugin autoload, nothing that
    # could change what is collected.
    return {
        "HOME": str(out),
        "TMPDIR": str(tmp), "TEMP": str(tmp), "TMP": str(tmp),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "C", "LC_ALL": "C", "TZ": "UTC",
        "PYTHONPATH": str(repo) + os.pathsep + str(tool_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "PYTEST_DEBUG_TEMPROOT": str(tmp),
    }


def resolve_allowlist(repo: Path, files, file_list) -> list:
    raw = []
    if file_list:
        for line in Path(file_list).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                raw.append(line)
    raw.extend(files or [])
    if not raw:
        raise Refused("an explicit reviewed allowlist is required; the guard never collects a tree")
    tests_root = (repo / "tests").resolve()
    resolved = []
    for entry in raw:
        if any(char in entry for char in "*?[]"):
            raise Refused("glob entries are refused: " + entry)
        if entry.startswith("/") or entry.startswith(str(repo)) or ".." in Path(entry).parts:
            raise Refused("allowlist entries must stay inside the repository tests root: " + entry)
        path = (repo / entry)
        if path.is_dir():
            raise Refused("directories are refused, only single files: " + entry)
        path = path.resolve()
        if path.parent != tests_root or path.suffix != ".py":
            raise Refused("only .py files directly under tests/ are accepted: " + entry)
        if not path.is_file():
            raise Refused("listed file does not exist: " + entry)
        rel = str(path.relative_to(repo))
        if rel in resolved:
            raise Refused("duplicate allowlist entry: " + rel)
        resolved.append(rel)
    return resolved


def pinned_interpreter(python: str, interpreter_root: str) -> dict:
    path = Path(python)
    if not path.is_file() or not os.access(str(path), os.X_OK):
        raise Refused("pinned interpreter is not an executable file")
    real = path.resolve()
    root = Path(interpreter_root).resolve()
    if root not in real.parents and real != root:
        raise Refused("interpreter resolves outside --interpreter-root: " + str(real))
    return {"requested": str(path), "realpath": str(real), "root": str(root)}


def fresh_root(path: Path, repo: Path, label: str) -> Path:
    target = path.resolve()
    if target.exists():
        if target.is_dir() and any(target.iterdir()):
            raise Refused(label + " must be empty so an old receipt cannot be re-read: " + str(target))
    else:
        try:
            target.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise Refused(label + " could not be created fresh: " + str(exc))
    if repo in target.parents or target in repo.parents:
        raise Refused(label + " must not sit inside or contain the repository: " + str(target))
    return target


def preflight(interpreter: str, env: dict, out: Path) -> dict:
    receipt = {}
    for name, argv in (("python", [interpreter, "-B", "-c", "import sys; print(sys.version); print(sys.executable)"]),
                       ("pytest", [interpreter, "-B", "-m", "pytest", "--version"])):
        try:
            done = subprocess.run(argv, cwd=str(out), env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, timeout=60)
            receipt[name] = {"returncode": done.returncode, "text": (done.stdout or "").strip()[:300]}
        except (OSError, subprocess.SubprocessError) as exc:
            receipt[name] = {"returncode": None, "error": str(exc)[:200]}
    return receipt


PHASE_BY_KIND = {"collect_end": "collection_done", "node_start": "test_body",
                 "node_end": "test_done", "forbidden": "refused_node",
                 "summary": "session_summary", "session_end": "session_end"}


def witness_state(path: Path) -> dict:
    state = {"rows": 0, "high_water_bytes": 0, "node": "", "phase": "pre_collect_or_import",
             "forbidden_node": "", "summary": None, "session_exit_status": None,
             "last_row_kind": "none", "malformed_rows": 0}
    if not path.is_file():
        return state
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            state["rows"] += 1
            try:
                row = json.loads(line)
            except ValueError:
                state["malformed_rows"] += 1
                continue
            kind = str(row.get("kind", ""))
            state["last_row_kind"] = kind
            value = int(row.get("high_water_bytes", 0))
            if value > state["high_water_bytes"]:
                state["high_water_bytes"] = value
            if kind == "forbidden":
                state["forbidden_node"] = str(row.get("node", ""))
            elif kind == "summary":
                state["summary"] = json.loads(row.get("node", "{}"))
            elif kind == "session_end":
                state["session_exit_status"] = int(row.get("node", "-1"))
            elif kind in PHASE_BY_KIND:
                state["phase"] = PHASE_BY_KIND[kind]
                state["node"] = str(row.get("node", ""))
    return state


def stop_exact(proc, grace_s: float) -> bool:
    """terminate then kill, only on the handle this guard created."""
    if proc.poll() is not None:
        return False
    proc.terminate()
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        time.sleep(min(0.05, max(0.001, grace_s / 4)))
    proc.kill()
    proc.wait()
    return True


def run_batch(index: int, batch: list, args, repo: Path, out: Path, env: dict, sampler) -> dict:
    witness = out / ("witness_batch_%03d.jsonl" % index)
    log = out / ("batch_%03d.log" % index)
    forbidden = [needle for needle in (args.forbid_node or []) if needle]
    batch_env = dict(env, COMSOL_MCP_WITNESS_PATH=str(witness),
                     COMSOL_MCP_FORBIDDEN_NODES=chr(10).join(forbidden))
    command = [args.python, "-B", "-m", "pytest", "-q", "-s",
               "-p", "no:cacheprovider", "-p", WITNESS_PLUGIN, "-m", FIXED_MARKER,
               "--basetemp", str(Path(args.basetemp_root) / ("batch_%03d" % index))]
    command.extend(batch)
    limit_bytes = int(args.limit_mib) * 1024 * 1024
    started = time.monotonic()
    stopped_by = "none"
    escalated = False
    samples = 0
    sample_failures = 0
    consecutive_failures = 0
    last_sampler_error = ""
    current_bytes = 0
    peak_current_bytes = 0
    early_samples = 0
    peak_attribution = None
    state = witness_state(witness)
    with log.open("wb") as sink:
        proc = subprocess.Popen(command, cwd=str(repo), env=batch_env, stdout=sink,
                                stderr=subprocess.STDOUT)
        while True:
            # read attribution first so a peak latched in this iteration
            # carries the freshest node or phase available
            state = witness_state(witness)
            guarded = sampler["name"] != "none"
            if guarded:
                try:
                    current_bytes = SAMPLERS[sampler["name"]](proc.pid, args.ps_path)
                    consecutive_failures = 0
                    if current_bytes < SELF_SAMPLE_MIN:
                        # a sample taken while the child is still forking or execing is not
                        # a usable memory reading; keep it out of the peak and say so
                        early_samples += 1
                    else:
                        samples += 1
                        if current_bytes > peak_current_bytes:
                            # latch the attribution at the moment the peak is set
                            peak_current_bytes = current_bytes
                            peak_attribution = {"source": "parent_sampled_current_rss",
                                                "sample_index": samples,
                                                "t_s": round(time.monotonic() - started, 3),
                                                "latched_node": state["node"],
                                                "latched_phase": state["phase"],
                                                "latched_last_row": state["last_row_kind"],
                                                "uncertainty": ATTRIBUTION_NOTE}

                except SamplerError as exc:
                    sample_failures += 1
                    last_sampler_error = str(exc)[:200]
                    if proc.poll() is None:
                        consecutive_failures += 1
            if guarded and peak_current_bytes > limit_bytes:
                stopped_by = "over_limit"
                escalated = stop_exact(proc, args.grace_s)
                break
            if any(needle in state["node"] or needle in state["forbidden_node"] for needle in forbidden):
                stopped_by = "forbidden_node"
                escalated = stop_exact(proc, args.grace_s)
                break
            if guarded and consecutive_failures >= args.max_sample_failures and proc.poll() is None:
                stopped_by = "lost_contact"
                escalated = stop_exact(proc, args.grace_s)
                break
            if time.monotonic() - started > args.timeout_s:
                stopped_by = "timeout"
                escalated = stop_exact(proc, args.grace_s)
                break
            if proc.poll() is not None:
                break
            time.sleep(args.sample_interval_s)
        returncode = proc.wait()
    state = witness_state(witness)
    truncated = False
    if log.stat().st_size > MAX_LOG_BYTES:
        log.write_bytes(log.read_bytes()[-MAX_LOG_BYTES:])
        truncated = True
    summary = state["summary"]
    executed = int(summary["executed"]) if summary else 0
    collected = int(summary["collected"]) if summary else -1
    if stopped_by != "none":
        status = stopped_by
    elif summary is not None and (collected <= 0 or executed <= 0):
        # nothing actually ran, or everything was skipped: never a pass
        status = "no_execution"
    elif sampler["name"] == "none":
        status = "unguarded_finished"
    elif returncode != 0:
        status = "failed"
    elif summary is None:
        status = "no_execution"
    else:
        status = "pass"
    if (status == "pass" and sampler["name"] != "none"
            and (samples == 0 or peak_current_bytes <= 0)):
        # the guard never got one usable memory reading for this child, so a
        # green pytest exit is not evidence of a guarded pass
        status = "no_sample"
    return {
        "batch": index,
        "files": batch,
        "pid": proc.pid,
        "status": status,
        "returncode": returncode,
        "stopped_by": stopped_by,
        "escalated_to_kill": escalated,
        "limit_bytes": limit_bytes,
        "sampler": sampler["name"],
        "samples": samples,
        "sample_failures": sample_failures,
        "consecutive_sample_failures_at_stop": consecutive_failures,
        "last_sampler_error": last_sampler_error,
        "parent_current_rss_bytes": current_bytes,
        "parent_sampled_peak_bytes": peak_current_bytes,
        "sample_gate": ("not_applicable" if sampler["name"] == "none"
                        else ("fail" if samples == 0 else "ok")),
        "sample_quality": {"usable_samples": samples,
                          "early_or_unusable_samples": early_samples,
                          "sample_interval_s": args.sample_interval_s,
                          "note": "the peak is a maximum over usable samples only; growth between two samples is invisible, so it is a lower bound and never a cap"},
        "parent_peak_attribution": peak_attribution,
        "child_high_water_bytes": state["high_water_bytes"],
        "peak_sources": {"parent_sampled_current_rss": peak_current_bytes,
                         "child_reported_high_water": state["high_water_bytes"],
                         "uncertainty": ("peak_current is the maximum of parent samples "
                                         "and can miss a growth that happened between two "
                                         "samples; high_water is the child process maximum "
                                         "that never decreases; the two are not comparable")},
        "witness_rows": state["rows"],
        "witness_last_row_kind": state["last_row_kind"],
        "witness_session_exit_status": state["session_exit_status"],
        "attribution_node_at_stop": state["node"],
        "attribution_phase_at_stop": state["phase"],
        "attribution_uncertainty": ATTRIBUTION_NOTE,
        "execution_summary": summary,
        "collected": collected,
        "executed": executed,
        "elapsed_s": round(time.monotonic() - started, 3),
        "command": command,
        "log_truncated": truncated,
        "artifacts": {"log": artifact(log), "witness": artifact(witness)},
    }


def build_parser():
    parser = argparse.ArgumentParser(description="offline batch guard for a reviewed allowlist")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--interpreter-root", required=True)
    parser.add_argument("--files", nargs="+")
    parser.add_argument("--file-list")
    parser.add_argument("--reviewed-manifest-sha256", required=True,
                       help="sha256 of the reviewed allowlist this run is allowed to execute")
    parser.add_argument("--shard-size", type=int, default=DEFAULT_SHARD_SIZE)
    parser.add_argument("--limit-mib", type=int, default=DEFAULT_LIMIT_MIB)
    parser.add_argument("--sample-interval-s", type=float, default=DEFAULT_SAMPLE_S)
    parser.add_argument("--grace-s", type=float, default=DEFAULT_GRACE_S)
    parser.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S)
    parser.add_argument("--max-sample-failures", type=int, default=DEFAULT_MAX_SAMPLE_FAILURES)
    parser.add_argument("--sampler", default="auto")
    parser.add_argument("--ps-path", default="/bin/ps")
    parser.add_argument("--forbid-node", action="append", default=[])
    parser.add_argument("--continue-after-stop", action="store_true")
    parser.add_argument("--basetemp-root", required=True)
    parser.add_argument("--out", required=True)
    # Kept only so that an attempt to widen the run is refused with the guard's own
    # exit code instead of an uncontrolled pytest invocation.
    parser.add_argument("--pytest-arg", action="append", default=[])
    parser.add_argument("--marker")
    parser.add_argument("--no-guard", action="store_true")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    problems = []
    if args.pytest_arg:
        problems.append("--pytest-arg is refused: extra pytest options can change what is collected")
    if args.marker is not None and args.marker != FIXED_MARKER:
        problems.append("--marker is fixed to: " + FIXED_MARKER)
    for name in ("limit_mib", "shard_size", "max_sample_failures"):
        if getattr(args, name) <= 0:
            problems.append("--" + name.replace("_", "-") + " must be positive")
    for name in ("sample_interval_s", "grace_s", "timeout_s"):
        if getattr(args, name) <= 0:
            problems.append("--" + name.replace("_", "-") + " must be positive")
    digest = (args.reviewed_manifest_sha256 or "").strip().lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        problems.append("--reviewed-manifest-sha256 must be 64 hex characters")
    repo = Path(args.repo).resolve()
    if not (repo / "tests").is_dir():
        problems.append("--repo has no tests directory")
    if problems:
        print(json.dumps({"schema": SCHEMA, "status": "refused", "errors": problems}, sort_keys=True))
        return EXIT_REFUSED
    out = Path(args.out)
    basetemp = Path(args.basetemp_root)
    try:
        files = resolve_allowlist(repo, args.files, args.file_list)
        interpreter = pinned_interpreter(args.python, args.interpreter_root)
        canonical = chr(10).join(files) + chr(10)
        if hashlib.sha256(canonical.encode("utf-8")).hexdigest() != digest:
            raise Refused("allowlist does not match the reviewed manifest sha256: computed "
                          + hashlib.sha256(canonical.encode("utf-8")).hexdigest())
        out = fresh_root(out, repo, "--out")
        tmp = out / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        basetemp = fresh_root(basetemp, repo, "--basetemp-root")
    except (OSError, ValueError, Refused) as exc:
        print(json.dumps({"schema": SCHEMA, "status": "refused", "errors": [str(exc)]}, sort_keys=True))
        return EXIT_REFUSED
    try:
        sampler = choose_sampler("none" if args.no_guard else args.sampler, args.ps_path)
    except SamplerError as exc:
        print(json.dumps({"schema": SCHEMA, "status": "refused",
                          "errors": ["no verified sampler on this machine: " + str(exc)]}, sort_keys=True))
        return EXIT_REFUSED
    tool_dir = Path(__file__).resolve().parent
    env = child_environment(repo, tool_dir, out, tmp)
    batches = [files[start:start + args.shard_size] for start in range(0, len(files), args.shard_size)]
    results = []
    halted_after = None
    for index, batch in enumerate(batches):
        row = run_batch(index, batch, args, repo, out, env, sampler)
        results.append(row)
        if row["stopped_by"] != "none" and not args.continue_after_stop:
            halted_after = index
            break
    counts = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    first_nonzero = next((row["batch"] for row in results if row["status"] != "pass"), None)
    # a batch with no usable parent sample is never a pass, but a real test failure
    # keeps its own exit code so earlier behaviour stays readable
    severity = [("over_limit", EXIT_OVER_LIMIT), ("lost_contact", EXIT_LOST_CONTACT),
                ("timeout", EXIT_TIMEOUT), ("forbidden_node", EXIT_FORBIDDEN_NODE),
                ("no_execution", EXIT_NO_EXECUTION), ("failed", EXIT_TEST_FAILURE),
                ("no_sample", EXIT_NO_SAMPLE)]
    exit_code = EXIT_OK
    for name, code in severity:
        if name in counts:
            exit_code = code
            break
    if args.no_guard and exit_code == EXIT_OK:
        exit_code = EXIT_NOT_GUARDED
    usable_total = sum(row['samples'] for row in results)
    batches_without_sample = [row['batch'] for row in results
                              if row['sampler'] != 'none' and row['samples'] == 0]
    if sampler['name'] == 'none':
        sample_gate = 'not_applicable'
    else:
        sample_gate = 'fail' if batches_without_sample else 'ok'
    # second, independent marker: the receipt summary carries the same gate
    if sample_gate == 'fail' and exit_code == EXIT_OK:
        exit_code = EXIT_NO_SAMPLE
    if sampler['name'] == 'none':
        protection_claim = 'NONE_do_not_treat_as_guarded_pass'
    elif sample_gate == 'fail' or 'no_sample' in counts:
        protection_claim = 'NONE_no_usable_parent_sample'
    else:
        protection_claim = 'parent_sampled_current_rss'
    summary_status = 'pass'

    if exit_code != EXIT_OK:
        summary_status = "not_guarded" if exit_code == EXIT_NOT_GUARDED else "fail"
    summary = {
        "schema": SCHEMA,
        "status": summary_status,
        "exit_code": exit_code,
        "guard": sampler["name"],
        "sampler": sampler,
        'protection_claim': protection_claim,
        'sample_integrity': {
            'guard_mode': sampler['name'] != 'none',
            'usable_parent_samples_total': usable_total,
            'batches_without_usable_sample': batches_without_sample,
            'gate': sample_gate,
            'note': 'a guarded run with no usable parent sample is never a pass',
        },
        "selection": {"mode": "reviewed_allowlist", "manifest_sha256": digest,
                      "files": files, "shard_size": args.shard_size, "marker": FIXED_MARKER},
        "repo": str(repo),
        "interpreter": interpreter,
        "versions": preflight(args.python, env, out),
        "limit_bytes": int(args.limit_mib) * 1024 * 1024,
        "sample_interval_s": args.sample_interval_s,
        "max_sample_failures": args.max_sample_failures,
        "grace_s": args.grace_s,
        "timeout_s": args.timeout_s,
        "forbid_node": list(args.forbid_node),
        "continue_after_stop": bool(args.continue_after_stop),
        "out": str(out),
        "basetemp_root": str(basetemp),
        "batches_planned": len(batches),
        "halted_after_batch": halted_after,
        "first_nonzero_batch": first_nonzero,
        "counts": counts,
        "batches": results,
    }
    receipt = out / "receipt.json"
    receipt.write_text(json.dumps(summary, indent=1, sort_keys=True) + chr(10), encoding="utf-8")
    print(json.dumps({"schema": SCHEMA, "status": summary_status, "exit_code": exit_code,
                      "sample_gate": sample_gate, "usable_parent_samples": usable_total,
                      "guard": sampler["name"], "counts": counts,
                      "first_nonzero_batch": first_nonzero,
                      "halted_after_batch": halted_after, "receipt": artifact(receipt)},
                     sort_keys=True)[:1000])
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
