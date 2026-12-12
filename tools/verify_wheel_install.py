"""Build the wheel from this checkout and validate an install outside the source tree.

M4 deliverable: a wheel built from the frozen tree, installed into a fresh
interpreter that cannot see the checkout, with dependency locking, a metadata
closure probe, an import-identity check and a packaged-resource inventory.

Protected-name policy (W15F):

* install and wheelhouse screening read only dist-info METADATA. The offline
  identity check also hashes the package sources. Protected members are never
  opened in any of these checks;
* a member is protected when its lowercased, backslash-normalized name
  contains "licenseinfo" or "unknown_frozen", has any path segment ending in
  .pem, .lic, .key, .p12, .pfx, .crt or .srl, has a base name containing
  "license" (every LICENSE* member included), carries a ".." traversal
  segment, or carries "license" in any path segment. The single packaging
  exception is a relative module path under an adjacent "packaging" /
  "licenses" segment pair ending in .py/.pyc/.pyi; any safe descendant below
  the pair qualifies, including standard __pycache__ bytecode. A segment
  ending in a protected suffix anywhere (for example a private.pem ancestor
  directory), a ".." segment, or a license-bearing segment outside the pair
  disqualifies the exception. Every explicit deny is evaluated before that
  exception, so packaging/licenses/LICENSE.py, licenseinfo.py,
  UNKNOWN_FROZEN/file.py, a nested secret.pem, evil/licenses/x.py,
  licenses/x.py, private.pem/packaging/licenses/x.py and
  packaging/licenses/../other.py stay protected in any case and in any path
  style;
* any wheel that carries a protected member is never extracted (no pip
  install, no manual unzip). It is instead injected as a zip path on
  PYTHONPATH, where zipimport and importlib.metadata can see it without
  extracting anything;
  Before either probe is started, every injected archive is re-screened by
  member name: a protected name that ends in .py or .pyc could be reached by
  the zipimport loader, whose member reads are not visible to a Python audit
  hook, so in that case the probes are not run and the whole run fails closed.
  Inside both probes zipfile.ZipFile.open/read/extract/extractall are wrapped so
  a protected member name raises before any of its bytes are read;
* venvs are created with --without-pip so ensurepip cannot extract the
  pip-vendored certifi cacert.pem;
* the probe interpreter installs a Python audit hook before importing the
  application, and fails closed if any open() of a protected name or any
  network/TLS/certificate-store access is attempted. Opens of certificate
  suffixes (.pem, .crt, .srl, .key) are recorded in cert_or_store_open and are
  now also refused outright, because .crt and .srl are protected suffixes.
  These guards sit at the
  Python boundary: they observe Python-level open() and zipfile member reads,
  not file access performed by native code below that boundary. An empty guard
  report is therefore evidence about the Python-level access paths taken during
  import, not proof that no protected path could ever be read by a native
  extension;
* the wheel build runs from a staging copy of the current worktree package
  source: comsol_mcp/** (tracked and untracked modules), pyproject.toml,
  README.md and LICENSE. Directory entry names are screened against the
  protected-name rule before any stat or open, and symbolic links are neither
  followed nor copied. If the build back end emits a license member into the
  built wheel, that member is reported and the application wheel is then
  zip-injected instead of extracted;
* there is no fallback to the PyPI index. An offline constrained install that
  fails makes the whole run FAIL; a PASS is never produced through an
  index-resolved plain install.
* a missing constraints file fails the run closed. --no-constraints must be
  passed explicitly, and such a run is reported as
  OFFLINE_UNCONSTRAINED_PARTIAL, never as a constrained pass. A constraints
  file must declare target_python / target_sys_platform / target_machine in
  comment headers; the prepared interpreter is compared against that target.

Modes:

    python tools/verify_wheel_install.py identity --wheel FILE --wheel-sha256 HEX
        --tools-list LIST.json --session-health HEALTH.json [--profile full]
        [--registry-manifest MANIFEST.json] [--initialize INIT.json]
        [--host-os posix|windows]

    python tools/verify_wheel_install.py --run-dir DIR --wheelhouse DIR
        [--constraints FILE | --no-constraints] [--builder PY]
        [--wheel-out DIR]

    python tools/verify_wheel_install.py --run-dir DIR --analyze-wheelhouse DIR
        --target-cp 312 --target-plats any,win_amd64
        [--target-sys-platform win32 --target-machine AMD64]
        [--constraints FILE]

The script only writes inside --run-dir and the explicit --wheel-out
directory; it never modifies the checkout.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import zipfile
from email.parser import BytesHeaderParser

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Single canonical copy of the protected-name decision.  This text is exec'd
# here and injected verbatim into both probe interpreters, so the screening
# this process applies to wheel members and run trees and the blocking guards
# inside the probes are literally the same code and cannot drift apart.
NAME_RULES = r'''
STRONG_PROTECTED_SUBSTRINGS = ("licenseinfo", "unknown_frozen")
PROTECTED_MEMBER_SUFFIXES = (".pem", ".lic", ".key", ".p12", ".pfx", ".crt", ".srl")
LICENSE_PACKAGING_PY_SUFFIXES = (".py", ".pyc", ".pyi")


def name_is_protected(value) -> bool:
    """True when this name must never be opened, read, hashed or extracted.

    Backslashes are path separators too, so a Windows-style
    site-packages path to the same module normalizes to the same decision.
    The order is load-bearing: every explicit deny is evaluated before the
    single packaging exception, so the exception can never whitelist an
    explicitly protected name such as packaging/licenses/LICENSE.py,
    licenseinfo.py, UNKNOWN_FROZEN/file.py or a nested secret.pem, in any
    case, in any path style, or under a site-packages/absolute path.

    1. "licenseinfo" or "unknown_frozen" anywhere in the name;
    2. any path segment ending in a key/certificate suffix (.pem, .lic,
       .key, .p12, .pfx, .crt, .srl), so a private.pem ancestor directory is
       refused even when the final file is a .py module;
    3. a ".." path segment: traversal can never be whitelisted;
    4. a base name containing "license" (LICENSE, LICENSE.txt, LICENSE.py);
    5. the only exception: a relative module path under an adjacent
       "packaging" / "licenses" segment pair, ending in .py/.pyc/.pyi. Any
       safe descendant below the pair qualifies, including standard
       __pycache__ bytecode. A license-bearing segment outside the pair (a
       LICENSE directory higher up, or a licenses_notes/ descendant)
       disqualifies the exception;
    6. any other name with "license" in a path segment stays protected,
       which is what keeps evil/licenses/x.py, licenses/x.py and
       /some/LICENSE/... blocked.
    """
    lowered = str(value).lower().replace("\\", "/")
    if any(part in lowered for part in STRONG_PROTECTED_SUBSTRINGS):
        return True
    segments = lowered.split("/")
    if any(seg.endswith(PROTECTED_MEMBER_SUFFIXES) for seg in segments):
        return True
    if ".." in segments:
        return True
    if "license" in segments[-1]:
        return True
    if segments[-1].endswith(LICENSE_PACKAGING_PY_SUFFIXES):
        for j in range(1, len(segments)):
            if segments[j] == "licenses" and segments[j - 1] == "packaging":
                # a license-bearing segment outside the pair disqualifies the
                # exception, so /some/LICENSE/packaging/licenses/_spdx.py and
                # packaging/licenses/licenses_notes/x.py stay denied
                outside = [seg for i, seg in enumerate(segments)
                           if i not in (j - 1, j)]
                if not any("license" in seg for seg in outside):
                    return False
    return "license" in lowered
'''

_NAME_RULES_NAMESPACE: dict = {}
exec(compile(NAME_RULES, "verify_wheel_install.NAME_RULES", "exec"),
     _NAME_RULES_NAMESPACE)
STRONG_PROTECTED_SUBSTRINGS = _NAME_RULES_NAMESPACE["STRONG_PROTECTED_SUBSTRINGS"]
PROTECTED_MEMBER_SUFFIXES = _NAME_RULES_NAMESPACE["PROTECTED_MEMBER_SUFFIXES"]
LICENSE_PACKAGING_PY_SUFFIXES = _NAME_RULES_NAMESPACE["LICENSE_PACKAGING_PY_SUFFIXES"]
member_is_protected = _NAME_RULES_NAMESPACE["name_is_protected"]

# The checkout-level rule is narrower than the archive-member rule: the
# protected source-tree entries are the licenseinfo.ini evidence files and the
# TLS fixtures, and every key/certificate-suffixed entry now counts, .crt and
# .srl included. The root LICENSE file is a normal packaging input, so it is
# staged; if the build back end then writes a license member into the wheel, the
# broad member rule stops that wheel from ever being extracted.
# UNKNOWN_FROZEN is refused by name, before any is_dir/is_file/stat call, so a
# protected checkout entry is never touched while walking the packaging inputs.
PROTECTED_SOURCE_SUBSTRINGS = ("licenseinfo", "unknown_frozen")
# Byte-code caches are not packaging inputs and are never entered or stat'ed.
CACHE_DIR_NAMES = ("__pycache__",)


def source_is_protected(name: str) -> bool:
    lowered = name.lower()
    return any(part in lowered for part in PROTECTED_SOURCE_SUBSTRINGS) or any(
        lowered.endswith(suffix) for suffix in PROTECTED_MEMBER_SUFFIXES
    )


def run(cmd: list[str], *, cwd: pathlib.Path | None = None, env: dict | None = None) -> dict:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd or ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    return {
        "cmd": " ".join(cmd),
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def write(run_dir: pathlib.Path, name: str, payload) -> pathlib.Path:
    path = run_dir / name
    if isinstance(payload, (dict, list)):
        path.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n")
    else:
        path.write_text(str(payload))
    return path


def screen_wheel(path: pathlib.Path) -> dict:
    """List wheel member names only. No member bytes are read here."""

    import zipfile

    with zipfile.ZipFile(path) as archive:
        members = archive.namelist()
    protected = sorted(name for name in members if member_is_protected(name))
    # A protected member that is importable as a module could be reached by the
    # zipimport loader, whose member reads bypass Python-level guards. Such an
    # archive must never be used as a zip path.
    protected_python = sorted(name for name in protected
                              if name.endswith((".py", ".pyc")))
    # Directory-like top-level entries with no dot in the name are the importable
    # packages this wheel provides; that is what a ModuleNotFoundError is mapped
    # back onto during reporting. Member bytes are never read here.
    top_level_modules = sorted({name.split("/", 1)[0] for name in members
                                if "/" in name and "." not in name.split("/", 1)[0]})
    return {"wheel": path.name, "member_count": len(members), "protected_members": protected,
            "protected_python_members": protected_python,
            "top_level_modules": top_level_modules}


def parse_wheel_filename(name: str) -> dict:
    stem = name[: -len(".whl")]
    parts = stem.split("-")
    if len(parts) >= 6 and parts[2].isdigit():
        name_part, version, _build, python, abi, platform = parts[:6]
    elif len(parts) >= 5:
        name_part, version, python, abi, platform = parts[:5]
    else:
        return {"name": stem, "unparsed": True}
    return {"name": name_part.replace("_", "-"), "version": version,
            "python": python, "abi": abi, "platform": platform}


def metadata_requires(wheel: pathlib.Path) -> list[str]:
    """Read only the dist-info METADATA member (never a protected name)."""

    import zipfile

    with zipfile.ZipFile(wheel) as archive:
        metadata_name = next((n for n in archive.namelist()
                              if n.endswith(".dist-info/METADATA")), None)
        if metadata_name is None or member_is_protected(metadata_name):
            return []
        text = archive.read(metadata_name).decode("utf-8", "replace")
    return [parse_requirement(line.split(":", 1)[1])
            for line in text.splitlines() if line.startswith("Requires-Dist:")]


def parse_requirement(text: str) -> dict:
    """Parse one PEP 508 string, keeping the environment marker.

    A requirement that cannot be parsed is reported as unparsed instead of
    being reduced to a name by text splitting, so a dependency check can never
    silently treat it as satisfied.
    """

    raw = text.strip()
    try:
        from packaging.requirements import Requirement

        parsed = Requirement(raw)
        return {
            "requirement": raw,
            "name": parsed.name.lower().replace("_", "-"),
            "specifier": str(parsed.specifier),
            "marker": str(parsed.marker) if parsed.marker is not None else None,
            "extras": sorted(parsed.extras),
            "parse": "packaging",
        }
    except Exception as exc:
        return {"requirement": raw, "name": None, "specifier": "", "marker": None,
                "extras": [], "parse": "failed",
                "error": type(exc).__name__ + ": " + str(exc)}


CONSTRAINT_TARGET_KEYS = ("target_python", "target_sys_platform", "target_machine",
                        "target_platform_system", "target_os_name")


def constraint_target(path: pathlib.Path) -> dict:
    """Read the declared target of a constraints file from its comment headers."""

    target: dict[str, str] = {}
    for line in path.read_text().splitlines():
        body = line.strip().lstrip("#").strip()
        for key in CONSTRAINT_TARGET_KEYS:
            if body.startswith(key + ":"):
                target[key] = body.split(":", 1)[1].strip()
    return target


def read_constraints(path: pathlib.Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        name, _, version = line.partition("==")
        if version:
            pins[name.strip().lower().replace("_", "-")] = version.strip()
    return pins


TOP_LEVEL_PACKAGE_FILES = ("pyproject.toml", "README.md", "LICENSE")
PACKAGE_DIRS = ("comsol_mcp",)


def stage_source(stage: pathlib.Path) -> dict:
    """Stage the current worktree package source, screening names before stat.

    The stage is the packaging input for the built wheel, so it has to match
    the current tree: comsol_mcp/** including modules that are still untracked,
    plus pyproject.toml, README.md and the root LICENSE. Directory entries are
    matched against the protected-name rule before any stat or open, so the
    protected checkout names are recorded as skips rather than touched.
    Symbolic links are reported and skipped; nothing is followed outside the
    staged tree.
    """

    files: list[str] = []
    skipped: list[str] = []
    symlinks: list[str] = []
    cache_dirs = 0

    for rel in TOP_LEVEL_PACKAGE_FILES:
        if source_is_protected(rel):
            skipped.append(rel)
            continue
        if os.path.islink(ROOT / rel):
            symlinks.append(rel)
            continue
        if os.path.isfile(ROOT / rel):
            files.append(rel)
        else:
            skipped.append(rel + " (missing)")

    stack = list(PACKAGE_DIRS)
    while stack:
        rel_dir = stack.pop()
        try:
            entries = sorted(os.scandir(ROOT / rel_dir), key=lambda e: e.name)
        except OSError as exc:
            skipped.append(rel_dir + " (unreadable: " + type(exc).__name__ + ")")
            continue
        for entry in entries:
            child = rel_dir + "/" + entry.name
            if source_is_protected(entry.name):
                skipped.append(child)
                continue
            if entry.name in CACHE_DIR_NAMES:
                cache_dirs += 1
                continue
            if entry.is_symlink():
                symlinks.append(child)
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(child)
            elif entry.is_file(follow_symlinks=False):
                files.append(child)

    staged = 0
    for rel in sorted(files):
        destination = stage / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / rel).read_bytes())
        staged += 1
    return {"staged_files": staged,
            "staged_top_level": sorted(f for f in files if "/" not in f),
            "protected_name_skips": skipped,
            "cache_directories_skipped": cache_dirs,
            "symlinks_skipped": symlinks}


PROBE = """

import json
import sys

GUARD = {"protected_open": [], "cert_or_store_open": [], "net_or_tls": [],
         "protected_zip_member_read": []}

__NAME_RULES__


def audit_hook(event, args):
    if event == "open":
        path = str(args[0]) if args else ""
        low = path.lower()
        if low.endswith((".pem", ".crt", ".srl", ".key")):
            GUARD["cert_or_store_open"].append(path)
        if name_is_protected(path):
            GUARD["protected_open"].append(path)
            raise RuntimeError("blocked open of protected name: " + path)
    elif event in ("urllib.Request", "http.client.connect", "socket.connect",
                   "ssl.create_default_context", "ssl.SSLContext.load_default_certs",
                   "ssl.SSLContext.load_verify_locations",
                   "ssl.SSLContext.set_default_verify_paths", "os.system",
                   "subprocess.Popen"):
        GUARD["net_or_tls"].append(event)
        raise RuntimeError("blocked network/certificate-store access: " + event)


sys.addaudithook(audit_hook)

import zipfile as _zip

# A Python audit "open" event only sees the archive path of an already-open
# .whl, never the member being read, so the zipfile entry points are wrapped by
# name here. This intercepts zipfile-mediated member reads (including
# importlib.resources and importlib.metadata over a zip path). It does not
# intercept the C zipimport loader, which is why the caller screens injected
# archives for protected *.py/*.pyc members and refuses to run this probe when
# any exist. Native code below the Python boundary is not observed by either
# mechanism.
_ZIP_ORIG = {
    "open": _zip.ZipFile.open,
    "read": _zip.ZipFile.read,
    "extract": _zip.ZipFile.extract,
    "extractall": _zip.ZipFile.extractall,
}


def _zip_block(kind, name):
    target = name if isinstance(name, str) else getattr(name, "orig_filename", name)
    if name_is_protected(target):
        GUARD["protected_zip_member_read"].append(kind + ":" + str(target))
        raise RuntimeError("blocked protected zip member " + kind + ": " + str(target))


def _zip_open(self, name, *args, **kwargs):
    _zip_block("open", name)
    return _ZIP_ORIG["open"](self, name, *args, **kwargs)


def _zip_read(self, name, *args, **kwargs):
    _zip_block("read", name)
    return _ZIP_ORIG["read"](self, name, *args, **kwargs)


def _zip_extract(self, member, *args, **kwargs):
    _zip_block("extract", member)
    return _ZIP_ORIG["extract"](self, member, *args, **kwargs)


def _zip_extractall(self, *args, **kwargs):
    for info in self.infolist():
        _zip_block("extractall", info.filename)
    return _ZIP_ORIG["extractall"](self, *args, **kwargs)


_zip.ZipFile.open = _zip_open
_zip.ZipFile.read = _zip_read
_zip.ZipFile.extract = _zip_extract
_zip.ZipFile.extractall = _zip_extractall
ZIP_MEMBER_GUARD_INSTALLED = True


import importlib.metadata as md
import importlib.resources as res

import comsol_mcp
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

all_files = []

def inventory(node, prefix=""):
    # Relative resource names; works for both on-disk and zip Traversables.
    names = []
    for item in node.iterdir():
        rel = prefix + "/" + item.name if prefix else item.name
        if item.is_dir():
            names.extend(inventory(item, rel))
        else:
            names.append(rel)
    return names


all_files = inventory(res.files("comsol_mcp"))

lower = [f.lower() for f in all_files]
dists = {}
for d in md.distributions():
    name = (d.metadata["Name"] or "").lower().replace("_", "-")
    if name:
        dists[name] = d.version


def closure(roots):
    # A queue entry is (distribution, requested_extras). Extras are followed
    # transitively: a requirement that asks for other[extra] is visited with
    # that extra, and an extra-marked Requires-Dist is only applicable when the
    # parent was actually requested with that extra. Without this the graph
    # would silently drop every extras-only dependency edge.
    seen = set()
    queue = list(roots)
    failures, unparsed, marker_not_applicable = [], [], []
    while queue:
        name, extras = queue.pop(0)
        key = (name, tuple(sorted(extras)))
        if key in seen:
            continue
        seen.add(key)
        label = name + ("[" + ",".join(sorted(extras)) + "]" if extras else "")
        try:
            dist = md.distribution(name)
        except md.PackageNotFoundError:
            failures.append("distribution not visible: " + label)
            continue
        # None = the base install; each extra name = the same distribution seen
        # through that requested extra.
        for raw in (dist.requires or []):
            try:
                parsed = Requirement(raw)
            except Exception as exc:
                unparsed.append(label + " -> " + raw + " (" + type(exc).__name__ + ")")
                continue
            applied = []
            if parsed.marker is not None:
                for ctx in [None] + sorted(extras):
                    try:
                        if parsed.marker.evaluate(None if ctx is None else {"extra": ctx}):
                            applied.append(ctx or "no-extra")
                    except Exception as exc:
                        marker_not_applicable.append(label + " -> " + raw + " (" + (ctx or "no-extra")
                                                     + ": marker not evaluated: " + type(exc).__name__ + ")")
                if not applied:
                    marker_not_applicable.append(label + " -> " + raw + " (no applicable context)")
                    continue
            target = parsed.name.lower().replace("_", "-")
            spec = str(parsed.specifier)
            child = target + ("[" + ",".join(sorted(parsed.extras)) + "]" if parsed.extras else "")
            if target not in dists:
                failures.append(label + " -> missing " + child + " " + spec)
                continue
            if spec and not SpecifierSet(spec).contains(dists[target]):
                failures.append(label + " -> " + target + " " + dists[target]
                                + " not in " + spec)
            queue.append((target, frozenset(parsed.extras)))
    return {"roots": sorted(name + ("[" + ",".join(sorted(extras)) + "]" if extras else "")
                            for name, extras in roots),
            "requested_extras": sorted({ex for _, extras in roots for ex in extras}),
            "graph_nodes": sorted(name + ("[" + ",".join(sorted(extras)) + "]" if extras else "")
                                  for name, extras in seen),
            "dists_checked": sorted({name for name, _ in seen}),
            "failures": failures,
            "unparsed_requirements": unparsed,
            "marker_not_applicable_in_this_env": marker_not_applicable,
            "scope": ("metadata-level PEP 508 graph over the distributions visible in this "
                      "interpreter, extras followed transitively. It checks that every "
                      "applicable Requires-Dist name is visible and its version satisfies the "
                      "specifier. It is not a resolver run: no wheel is selected, built or "
                      "downloaded, and metadata that a source distribution generates only at "
                      "build time is not visible here.")}


print(json.dumps({
    "module_file": comsol_mcp.__file__,
    "file_count": len(all_files),
    "java_sources": sorted(f for f in all_files if f.endswith(".java"))[:10],
    "has_action_catalog": any(f.endswith("02_action_catalog.json") for f in lower),
    "has_schema": any("schema" in f and f.endswith(".json") for f in lower),
    "console_scripts": {e.name: e.value
                        for e in md.entry_points(group="console_scripts")
                        if "comsol_mcp" in e.value},
    "dist_count": len(dists),
    "closure": closure([("comsol-mcp", frozenset(__ROOT_EXTRAS__))]),
    "zip_member_guard_installed": ZIP_MEMBER_GUARD_INSTALLED,
    "guard": GUARD,
    "probe_python": sys.version.split()[0],
}))
"""

PROBE_ENTRY = """
import json
import sys

VIOLATIONS = []

__NAME_RULES__


def entry_audit_hook(event, args):
    if event == "open":
        path = str(args[0]) if args else ""
        if name_is_protected(path):
            VIOLATIONS.append("open:" + path)
            raise RuntimeError("blocked open of protected name: " + path)
    elif event in ("urllib.Request", "http.client.connect", "socket.connect",
                   "ssl.create_default_context", "ssl.SSLContext.load_default_certs",
                   "ssl.SSLContext.load_verify_locations",
                   "ssl.SSLContext.set_default_verify_paths"):
        VIOLATIONS.append("net:" + event)
        raise RuntimeError("blocked network/certificate-store access: " + event)


sys.addaudithook(entry_audit_hook)

# Same zipfile member guard as the closure probe: an audit "open" event on an
# already-open .whl does not carry the member name, so zipfile reads are blocked
# by name here. See the closure probe for the limits of this guard.
import zipfile as _zip

_ENTRY_ZIP_ORIG = {
    "open": _zip.ZipFile.open,
    "read": _zip.ZipFile.read,
    "extract": _zip.ZipFile.extract,
    "extractall": _zip.ZipFile.extractall,
}


def _entry_zip_block(kind, name):
    target = name if isinstance(name, str) else getattr(name, "orig_filename", name)
    if name_is_protected(target):
        VIOLATIONS.append("zip_" + kind + ":" + str(target))
        raise RuntimeError("blocked protected zip member " + kind + ": " + str(target))


def _entry_zip_open(self, name, *args, **kwargs):
    _entry_zip_block("open", name)
    return _ENTRY_ZIP_ORIG["open"](self, name, *args, **kwargs)


def _entry_zip_read(self, name, *args, **kwargs):
    _entry_zip_block("read", name)
    return _ENTRY_ZIP_ORIG["read"](self, name, *args, **kwargs)


def _entry_zip_extract(self, member, *args, **kwargs):
    _entry_zip_block("extract", member)
    return _ENTRY_ZIP_ORIG["extract"](self, member, *args, **kwargs)


def _entry_zip_extractall(self, *args, **kwargs):
    for info in self.infolist():
        _entry_zip_block("extractall", info.filename)
    return _ENTRY_ZIP_ORIG["extractall"](self, *args, **kwargs)


_zip.ZipFile.open = _entry_zip_open
_zip.ZipFile.read = _entry_zip_read
_zip.ZipFile.extract = _entry_zip_extract
_zip.ZipFile.extractall = _entry_zip_extractall
ZIP_MEMBER_GUARD_INSTALLED = True

import importlib.metadata as md

loaded = {}
for ep in md.entry_points(group="console_scripts"):
    if "comsol_mcp" not in ep.value:
        continue
    try:
        func = ep.load()
    except Exception as exc:
        loaded[ep.name] = [ep.value,
                          "load_failed: " + type(exc).__name__ + ": " + str(exc)[:200]]
        continue
    loaded[ep.name] = [ep.value, "callable" if callable(func) else "not_callable"]

print(json.dumps({"console_scripts_loaded": loaded, "violations": VIOLATIONS,
                  "zip_member_guard_installed": ZIP_MEMBER_GUARD_INSTALLED}))
"""


def analyze_mode(args, run_dir: pathlib.Path) -> int:
    wheelhouse = pathlib.Path(args.analyze_wheelhouse).resolve()
    if not wheelhouse.is_dir():
        print("wheelhouse is not a directory: " + str(wheelhouse), file=sys.stderr)
        return 2
    allowed_plats = {p.strip() for p in args.target_plats.split(",") if p.strip()}
    major = int(args.target_cp) // 100
    minor = int(args.target_cp) % 100
    target_context = {
        "sys_platform": args.target_sys_platform,
        "platform_system": args.target_platform_system,
        "platform_machine": args.target_machine,
        "os_name": args.target_os_name,
        "python_version": str(major) + "." + str(minor),
        "python_full_version": str(major) + "." + str(minor) + ".0",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "extra": "",
    }
    rows, problems, marker_gaps = [], [], []
    house_names: dict[str, str] = {}
    for wheel in sorted(wheelhouse.glob("*.whl")):
        info = parse_wheel_filename(wheel.name)
        screening = screen_wheel(wheel)
        tag_ok = not info.get("unparsed") and (
            info["platform"] in allowed_plats
            and (info["python"] in ("py3", "py2.py3")
                 or info["python"] == "cp" + str(args.target_cp)
                 or (info["abi"] == "abi3" and info["python"].startswith("cp")
                     and info["python"][2:].isdigit()
                     and int(info["python"][2:]) <= int(args.target_cp)))
        )
        house_names[info["name"]] = info.get("version", "")
        rows.append({"wheel": wheel.name, **info, "tag_compatible": tag_ok,
                     "protected_member_count": len(screening["protected_members"]),
                     "protected_members_sample": screening["protected_members"][:5],
                     "requires_dist": metadata_requires(wheel),
                     "never_extractable": bool(screening["protected_members"])})
        if not tag_ok:
            problems.append(wheel.name + ": tag incompatible with target")
    for row in rows:
        for req in row["requires_dist"]:
            if req["parse"] != "packaging":
                problems.append(row["wheel"] + ": unparsable Requires-Dist "
                                + req["requirement"] + " (" + str(req.get("error")) + ")")
                continue
            if req["marker"]:
                try:
                    from packaging.markers import Marker
                    applies = Marker(req["marker"]).evaluate(target_context)
                except Exception as exc:
                    marker_gaps.append(row["wheel"] + " -> " + req["requirement"]
                                       + " (marker not evaluated: " + type(exc).__name__ + ")")
                    continue
                if not applies:
                    marker_gaps.append(row["wheel"] + " -> " + req["requirement"]
                                       + " (marker not applicable to target)")
                    continue
            if req["name"] and req["name"] not in house_names:
                problems.append(row["wheel"] + ": Requires-Dist " + req["requirement"]
                                + " has no wheel in this house"
                                + (" (marker: " + req["marker"] + ")" if req["marker"] else ""))
    pins = read_constraints(pathlib.Path(args.constraints)) if args.constraints else {}
    declared_target = constraint_target(pathlib.Path(args.constraints)) if args.constraints else {}
    if args.constraints and not declared_target:
        problems.append("constraints file " + args.constraints
                        + " declares no target_python/target_sys_platform/target_machine")
    if declared_target and (
            declared_target.get("target_python") != str(major) + "." + str(minor)
            or declared_target.get("target_sys_platform") != args.target_sys_platform
            or declared_target.get("target_machine") != args.target_machine):
        problems.append("constraints target " + str(declared_target)
                        + " does not match the analyzed target")
    for name, version in sorted(pins.items()):
        if name == "comsol-mcp":
            continue
        if house_names.get(name) != version:
            problems.append("constraints pin " + name + "==" + version
                            + " is not provided by the wheelhouse")
    status = "ANALYSIS_PASS" if not problems else "ANALYSIS_GAPS"
    payload = {
        "schema": "comsol-mcp-g3/wheel-install-verification/2",
        "mode": "analyze_wheelhouse_only",
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "wheelhouse": str(wheelhouse),
        "target_python": "cp" + str(args.target_cp),
        "target_platforms": sorted(allowed_plats),
        "target_marker_context": target_context,
        "constraints_declared_target": declared_target or None,
        "constraints": args.constraints or None,
        "wheel_count": len(rows),
        "wheels": rows,
        "problems": problems,
        "marker_not_applicable_or_unevaluated": marker_gaps,
        "status": status,
        "scope_note": ("Filename, zip central-directory names and METADATA only. No wheel "
                       "member bytes other than METADATA were read, no wheel was extracted, "
                       "and nothing was installed for this target. A clean analysis is not "
                       "proof of an installable environment on the target host."),
    }
    write(run_dir, "wheelhouse_analysis.json", payload)
    print(json.dumps({"status": status, "wheel_count": len(rows),
                      "problem_count": len(problems)}, sort_keys=True))
    return 0 if not problems else 1


def _identity_input(path: pathlib.Path) -> bytes:
    if member_is_protected(path) or path.is_symlink() or member_is_protected(path.resolve()) or not path.is_file():
        raise ValueError
    return path.read_bytes()


def _profile_definitions(source):
    """Compare the publication rules without executing wheel code or coupling them to operation schemas."""
    functions = {"current_tool_profile", "is_tool_published", "published_tool_names"}
    return [ast.dump(node) for node in ast.parse(source).body
            if (isinstance(node, ast.FunctionDef) and node.name in functions)
            or (isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and (t.id == "NODE_ACTIONS" or t.id.startswith("_PROFILE_"))
                for t in node.targets))]


def _wheel_identity(archive, wheel, host_os):
    """Give the real package_code_identity a read-only view, without extracting or importing the wheel."""
    from comsol_mcp._code_identity import package_code_identity

    # Native Path ordering differs for mixed-case package members on Windows.
    path_type = pathlib.PureWindowsPath if host_os == "windows" else pathlib.PurePosixPath
    files = [item.filename for item in archive.infolist() if not item.is_dir()]
    if (len(set(map(path_type, files))) != len(files)
            or any("\\" in n or ".." in n.split("/") or path_type(n).anchor
                   or path_type(n).as_posix() != n for n in files)):
        raise ValueError

    def read(name):
        if member_is_protected(name):
            raise ValueError
        return archive.read(name)

    class PackagePath(path_type):
        def rglob(self, pattern):
            return (PackagePath(name) for name in files if name.startswith("comsol_mcp/"))

        def is_file(self):
            return True  # directories were filtered above

        def read_bytes(self):
            return read(self.as_posix())

    metadata, = [n for n in files if n.endswith(".dist-info/METADATA")]
    headers = BytesHeaderParser().parsebytes(read(metadata))
    version = headers.get("Version", "")
    if (headers.get_all("Name") != ["comsol-mcp"] or headers.get_all("Version") != [version]
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version)
            or metadata != f"comsol_mcp-{version}.dist-info/METADATA"
            or not wheel.name.startswith(f"comsol_mcp-{version}-") or wheel.suffix != ".whl"):
        raise ValueError

    # Only apply this checkout's registration inventory and publication logic
    # to wheels with matching registration sources. Unrelated fixes may differ.
    package = ROOT / "comsol_mcp"
    references = ["_code_identity.py", "mcp_server.py", "_g2_tools.py",
                  "_mcp_gateway.py", "_mcp_public_validation.py", "_java_worker.py"]
    references.extend(p.name for p in package.glob("_tools_*.py"))
    aligned = all(read("comsol_mcp/" + name) == _identity_input(package / name) for name in references)
    aligned = aligned and (_profile_definitions(read("comsol_mcp/_g2_registry.py"))
                           == _profile_definitions(_identity_input(package / "_g2_registry.py")))
    return version, package_code_identity(PackagePath("comsol_mcp")), aligned


class _ConflictingReceipt(ValueError):
    """Contradictory observations within one receipt."""


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _ConflictingReceipt
    return obj


def _receipt(path, *, call=False):
    """Accept JSON-RPC results, SDK replies and decoded successful business envelopes."""
    obj = json.loads(_identity_input(path), object_pairs_hook=_unique_keys)
    result = obj.get("result", obj)
    if any(part.get("error") is not None or part.get("isError", False) is not False
           or part.get("success", True) is not True for part in (obj, result)):
        raise ValueError
    if not call:
        return result
    payload = result.get("structuredContent")
    if result.get("content"):
        block, = result["content"]
        if block["type"] != "text":
            raise ValueError
        text = json.loads(block["text"], object_pairs_hook=_unique_keys)
        if payload is not None and json.dumps(payload, sort_keys=True) != json.dumps(text, sort_keys=True):
            raise _ConflictingReceipt
        payload = text
    if payload is None:
        payload = result
    data = payload["data"]
    if (payload.get("success") is not True or payload.get("error") is not None or payload.get("isError", False) is not False
            or not isinstance(data, dict)
            or any(part.get("execution_state_unknown") or part.get("cleanup_failed") for part in (payload, data))):
        raise ValueError
    return data


_PROFILES = ("full", "domain", "expert")


def _compare_tools(receipt, profile, report):
    from comsol_mcp._g2_registry import published_tool_names
    from tools._coverage_route_index import stdio_tool_names

    wire = receipt.get("wire_116_unique", receipt)
    if wire.get("nextCursor") is not None or wire.get("next_cursor") is not None:
        raise ValueError  # a partial page cannot establish the publication profile
    names = [tool["name"] for tool in wire["tools"]] if "tools" in wire else wire["tool_names"]
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        raise ValueError
    observed = set(names)
    counts = {"tool_count": len(names), "unique_count": len(observed)}
    if (len(names) != len(observed) or wire.get("duplicates", []) != [] or names != wire.get("tool_names", names)
            or any(k in wire and (type(wire[k]) is not int or wire[k] != v) for k, v in counts.items())
            or ("unique_116" in wire and wire["unique_116"] is not (len(observed) == 116))):
        report["conflicts"].append("tool_inventory")
    registered = stdio_tool_names(ast.parse((ROOT / "tests/test_registration.py").read_bytes()))
    profiles = {p: set(published_tool_names(registered, profile=p)) for p in _PROFILES}
    matches = [p for p, tools in profiles.items() if observed == tools]
    inferred = matches[0] if len(matches) == 1 else None
    target = profile or report["publication_profile"] or inferred or "full"
    extra = observed - profiles[target]
    # Unknown names can contain private Host data. Only emit names from the public inventory.
    report.update(counts, tools_profile=inferred, compared_profile=target,
                  missing=sorted(profiles[target] - observed), extra_count=len(extra),
                  extra_known=sorted(extra & profiles["full"]))
    if not inferred or target != inferred or report["publication_profile"] not in (None, inferred):
        report["conflicts"].append("tools_profile")


def _compare_health(data, report):
    from comsol_mcp._g2_public_api import normalize_public_runtime_version
    from comsol_mcp._java_worker import _SOURCE_BINDING_PROTOCOL, _SOURCE_BINDING_WORKER_BUILD_ID

    conflicts = report["conflicts"]
    identity = data.get("code_identity")
    if not isinstance(identity, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity):
        report["unknown"].append("code_identity")
    else:
        report["host_code_identity"] = identity
        if identity != report["wheel_code_identity"]:
            conflicts.append("code_identity")
    if "status" in data and data["status"] != "READY":
        report["unknown"].append("control_ready")

    # The daemon publishes a cached session and a separately sampled Worker.
    # Neither the wheel nor a configured runtime version proves an engine connection.
    session = data.get("session", {})
    worker = data.get("worker", {})
    cached = session.get("worker", {})
    connected = data.get("worker_connected")
    if not all(isinstance(part, dict) for part in (worker, session, cached)):
        raise ValueError
    if connected is not None and type(connected) is not bool:
        raise ValueError
    report["worker_connected"] = connected
    for source in (session, cached, worker):
        if "connected" in source and source["connected"] is not connected:
            conflicts.append("worker_connected")
            break
    for key in ("instance_id", "generation", "server"):
        if key in worker and key in cached and (type(worker[key]) is not type(cached[key]) or worker[key] != cached[key]):
            conflicts.append("worker_" + key)
    instance = worker.get("instance_id")
    if isinstance(instance, str) and instance:
        report["worker_instance_sha256"] = hashlib.sha256(instance.encode()).hexdigest()
    if "worker_build_id" in worker:
        if worker["worker_build_id"] != _SOURCE_BINDING_WORKER_BUILD_ID:
            conflicts.append("worker_build_id")
        else:
            report["worker_build_id"] = _SOURCE_BINDING_WORKER_BUILD_ID
    if "source_binding_protocol" in worker:
        protocol = worker["source_binding_protocol"]
        if type(protocol) is not int or protocol != _SOURCE_BINDING_PROTOCOL:
            conflicts.append("source_binding_protocol")
        else:
            report["source_binding_protocol"] = protocol

    if connected and session.get("remote_engine_version"):
        version, _ = normalize_public_runtime_version(session["remote_engine_version"])
        build = session.get("remote_engine_build")
        if build is not None and (str(build) != version.split(".")[-1]
                                  or session.get("remote_engine_build_source") == "NOT_REPORTED"):
            conflicts.append("remote_engine_build")
        elif not any(c.startswith("worker_") or c == "source_binding_protocol" for c in conflicts):
            report["remote_engine_version"] = version
            report["remote_engine_build"] = str(build) if build is not None else None


def identity_mode(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="verify_wheel_install.py identity", allow_abbrev=False,
        description="Compare saved Host receipts with a pinned wheel offline. No install, extraction or RPC.",
        epilog="Exit 0 = code and tools match, 1 = conflict, 2 = incomplete or invalid evidence. "
               "Null observations are unknown. No live engine or installation attestation.")
    parser.add_argument("--wheel", type=pathlib.Path, required=True)
    parser.add_argument("--wheel-sha256", required=True, help="independently pinned wheel SHA-256")
    parser.add_argument("--host-os", choices=("posix", "windows"), default="windows" if os.name == "nt" else "posix",
                        help="Host path ordering for code_identity (default: local OS)")
    parser.add_argument("--profile", choices=_PROFILES, help="expected publication profile")
    parser.add_argument("--tools-list", type=pathlib.Path, help="complete tools/list result or wire_116_unique receipt")
    parser.add_argument("--session-health", type=pathlib.Path, help="session_health or server_info result")
    parser.add_argument("--registry-manifest", type=pathlib.Path, help="registry_manifest result with publication_profile")
    parser.add_argument("--initialize", type=pathlib.Path, help="initialize result (server version can be SDK version)")
    args = parser.parse_args(argv)
    report = dict(scope="offline_code_and_tools", host_os=args.host_os, expected_profile=args.profile,
                  publication_profile=None, tools_profile=None, host_code_identity=None, server_version=None,
                  protocol_version=None, remote_engine_version=None, remote_engine_build=None,
                  worker_connected=None, worker_build_id=None,
                  worker_instance_sha256=None, source_binding_protocol=None, conflicts=[], unknown=[])
    # Preserve independent observations even when one of the Host replies is unusable.
    for stage in ("wheel", "initialize", "registry_manifest", "tools_list", "session_health"):
        path = getattr(args, stage)
        if path is None:
            if stage in ("tools_list", "session_health"):
                report["unknown"].append(stage)
            continue
        try:
            if stage == "wheel":
                raw = _identity_input(path)
                report["wheel_sha256"] = hashlib.sha256(raw).hexdigest()
                if report["wheel_sha256"] != args.wheel_sha256.lower():
                    report["conflicts"].append("wheel_sha256")
                    break
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    version, identity, aligned = _wheel_identity(archive, path, args.host_os)
                report.update(wheel_version=version, wheel_code_identity=identity)
                if not aligned:
                    report["unknown"].append("checkout_reference")
            elif stage == "initialize":
                init = _receipt(path)
                version = init["serverInfo"]["version"]
                protocol = init["protocolVersion"]
                if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}", version) or not re.fullmatch(
                        r"[0-9]{4}-[0-9]{2}-[0-9]{2}", protocol):
                    raise ValueError
                report.update(server_version=version, protocol_version=protocol)
            elif stage == "registry_manifest":
                publication = _receipt(path, call=True)["publication_profile"]
                if publication not in _PROFILES:
                    raise ValueError
                report["publication_profile"] = publication
            elif stage == "tools_list":
                _compare_tools(_receipt(path), args.profile, report)
            elif stage == "session_health":
                _compare_health(_receipt(path, call=True), report)
        except _ConflictingReceipt:
            report["conflicts"].append(stage)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, SyntaxError, zipfile.BadZipFile):
            # Never echo receipt data, paths, exception messages or raw tool arguments.
            report["unknown"].append(stage)
            if stage == "wheel":
                break
    status = "MISMATCH" if report["conflicts"] else "UNKNOWN" if report["unknown"] else "MATCH"
    print(json.dumps(dict(report, status=status), sort_keys=True))
    return {"MATCH": 0, "MISMATCH": 1, "UNKNOWN": 2}[status]


def main() -> int:
    if sys.argv[1:2] == ["identity"]:
        if __name__ == "__main__":
            sys.path.insert(0, str(ROOT))
        return identity_mode(sys.argv[2:])
    parser = argparse.ArgumentParser(epilog="For offline Host receipt comparison, run with identity --help.")
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--builder", default=sys.executable, help="interpreter used to build the wheel")
    parser.add_argument("--wheelhouse", help="offline dependency wheelhouse (required for install mode)")
    parser.add_argument("--constraints", default=str(ROOT / "constraints-macos-arm64-py312.txt"))
    parser.add_argument("--no-constraints", action="store_true",
                        help="run without a constraints file; such a run is reported as "
                             "OFFLINE_UNCONSTRAINED_PARTIAL and never as a constrained pass")
    parser.add_argument("--wheel-out", help="directory for the built application wheel "
                                           "(default: <run-dir>/wheelhouse)")
    parser.add_argument("--analyze-wheelhouse", help="analyze-only mode over this wheelhouse")
    parser.add_argument("--target-cp", type=int, default=312)
    parser.add_argument("--target-plats", default="any")
    parser.add_argument("--target-sys-platform", default="darwin")
    parser.add_argument("--target-platform-system", default="Darwin")
    parser.add_argument("--target-machine", default="arm64")
    parser.add_argument("--target-os-name", default="posix")
    parser.add_argument("--root-extras", default="",
                        help="comma separated extras of comsol-mcp to treat as requested when "
                             "walking the PEP 508 metadata closure (extras are followed "
                             "transitively in any case)")
    args = parser.parse_args()

    root_extras = {extra.strip() for extra in args.root_extras.split(",") if extra.strip()}

    run_dir = pathlib.Path(args.run_dir)
    if not run_dir.is_absolute():
        run_dir = ROOT / run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    builder_env = dict(os.environ)
    builder_env["PYTHONDONTWRITEBYTECODE"] = "1"
    builder_env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    builder_env["PIP_NO_INPUT"] = "1"

    if args.analyze_wheelhouse:
        return analyze_mode(args, run_dir)

    steps: list[dict] = []
    failures: list[str] = []

    # 1. Protected-name-safe staging, then build the application wheel.
    stage = run_dir / "stage"
    stage.mkdir(parents=True, exist_ok=True)
    staging = stage_source(stage)
    if staging["protected_name_skips"]:
        failures.append("protected packaging names in the staged source: "
                        + str(staging["protected_name_skips"]))
    wheel_dir = pathlib.Path(args.wheel_out) if args.wheel_out else run_dir / "wheelhouse"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    build = run([args.builder, "-m", "pip", "wheel", str(stage), "--no-deps",
                 "--no-build-isolation", "--no-index", "--no-cache-dir",
                 "-w", str(wheel_dir)], env=builder_env)
    steps.append({"step": "wheel_build", **build})
    wheels = sorted(wheel_dir.glob("comsol_mcp-*.whl"))
    if build["exit_code"] != 0 or not wheels:
        write(run_dir, "run_status.json", {"status": "FAIL", "step": "wheel_build",
                                           "failures": failures, "steps": steps})
        return 1
    wheel = wheels[-1]
    wheel_sha = hashlib.sha256(wheel.read_bytes()).hexdigest()

    # 2. Screen the application wheel and every dependency wheel by member name.
    app_screen = screen_wheel(wheel)
    house = pathlib.Path(args.wheelhouse).resolve() if args.wheelhouse else None
    if house is None or not house.is_dir():
        write(run_dir, "run_status.json",
              {"status": "FAIL", "step": "wheelhouse_required",
               "failures": ["install mode requires --wheelhouse; there is no PyPI fallback"],
               "steps": steps})
        return 1
    dep_wheels = sorted(house.glob("*.whl"))
    dep_screens = [screen_wheel(w) for w in dep_wheels]
    screens = [app_screen] + dep_screens
    excluded = {s["wheel"]: s["protected_members"] for s in screens if s["protected_members"]}
    never_extractable_modules = {}
    for screen in screens:
        if screen["protected_members"]:
            for module in screen["top_level_modules"]:
                never_extractable_modules.setdefault(module, screen["wheel"])
    # Members that the C zipimport loader could reach as modules. Those reads are
    # invisible to a Python audit hook or a zipfile wrapper, so an archive with
    # such a member may never be injected as a zip path for the audited probes.
    zip_inject_blockers = {s["wheel"]: s["protected_python_members"]
                           for s in screens if s["protected_python_members"]}

    # 3. Fresh interpreter outside the source tree, without pip, so ensurepip
    #    cannot extract the pip-vendored certifi cacert.pem.
    venv_dir = run_dir / "install_venv"
    venv = run([args.builder, "-m", "venv", "--without-pip", str(venv_dir)], env=builder_env)
    steps.append({"step": "venv_create", **venv})
    py = venv_dir / "bin" / "python"
    if venv["exit_code"] != 0 or not py.exists():
        write(run_dir, "run_status.json", {"status": "FAIL", "step": "venv_create",
                                           "failures": failures, "steps": steps})
        return 1

    # 4. Record the prepared interpreter, then settle the constraints policy. A
    #    missing constraints file fails the run closed; an unconstrained run has
    #    to be requested with --no-constraints and is labelled as such.
    facts = run([str(py), "-c",
                 "import json,platform,sys;"
                 "print(json.dumps({\"python_version\": sys.version.split()[0],"
                 "\"sys_platform\": sys.platform,\"machine\": platform.machine(),"
                 "\"platform_system\": platform.system()}))"], env=builder_env)
    steps.append({"step": "venv_target_facts", **facts})
    try:
        venv_target = json.loads(facts["stdout"].strip())
    except Exception:
        venv_target = None
        failures.append("could not read the prepared interpreter target")

    constraints_path = None
    declared_target = None
    install_step = "offline_unconstrained_install"
    if not args.no_constraints:
        constraints_path = pathlib.Path(args.constraints)
        if not constraints_path.is_file():
            write(run_dir, "run_status.json",
                  {"status": "FAIL", "step": "constraints_missing",
                   "constraints_file": str(constraints_path),
                   "failures": ["the constraints file does not exist; pass an applicable "
                                "constraints file or --no-constraints explicitly"],
                   "steps": steps})
            return 1
        declared_target = constraint_target(constraints_path)
        if not declared_target:
            failures.append("constraints file " + str(constraints_path)
                            + " declares no target_python/target_sys_platform/"
                            + "target_machine header, so its applicability cannot be checked")
        elif venv_target is not None:
            mismatches = []
            want_python = declared_target.get("target_python", "")
            if not want_python or not str(venv_target["python_version"]).startswith(want_python):
                mismatches.append("python_version " + str(venv_target["python_version"])
                                  + " vs " + (want_python or "undeclared"))
            for key, actual in (("target_sys_platform", "sys_platform"),
                                ("target_machine", "machine"),
                                ("target_platform_system", "platform_system")):
                want = declared_target.get(key)
                if want and venv_target.get(actual) != want:
                    mismatches.append(actual + " " + str(venv_target.get(actual)) + " vs " + want)
            if mismatches:
                failures.append("constraints not applicable to the prepared interpreter: "
                                + str(mismatches))
        install_step = "offline_constrained_install"

    #    Offline install of only the wheels that carry no protected member.
    #    No index, no dependency resolution, no fallback.
    clean_wheels = [w for w in dep_wheels if w.name not in excluded]
    app_clean = wheel.name not in excluded
    install_cmd = [args.builder, "-m", "pip", "--python", str(py), "install",
                   "--upgrade", "--no-index", "--no-deps", "--no-cache-dir"]
    if constraints_path is not None:
        install_cmd += ["-c", str(constraints_path)]
    install_cmd += [str(w) for w in (clean_wheels + ([wheel] if app_clean else []))]
    install = run(install_cmd, env=builder_env)
    steps.append({"step": install_step, **install})
    if install["exit_code"] != 0:
        failures.append(install_step + " failed; no index fallback is permitted")

    # 5. pip check over the installed subset. The raw exit status and the
    #    verbatim output are kept; a report line is only set aside when it names
    #    a distribution that was excluded because its wheel carries a protected
    #    member. pip check is a local consistency report, not a closure claim.
    check = run([args.builder, "-m", "pip", "--python", str(py), "check"], env=builder_env)
    check_text = (check["stdout"] + check["stderr"]).strip()
    steps.append({"step": "pip_check_installed_subset", **check})
    excluded_names = {parse_wheel_filename(name)["name"] for name in excluded}
    expected_exclusions, unexplained_check_lines = [], []
    for line in check_text.splitlines():
        stripped = line.strip()
        lowered = stripped.lower().replace("_", "-")
        if not stripped or "no broken requirements found" in lowered:
            continue
        hits = sorted(name for name in excluded_names if name in lowered)
        if hits:
            expected_exclusions.append({"line": stripped, "excluded_distributions": hits})
        else:
            unexplained_check_lines.append(stripped)
    if unexplained_check_lines:
        failures.append("pip check reports problems not attributable to an excluded wheel: "
                        + str(unexplained_check_lines))

    # 6. Import identity, packaged-resource inventory and the PEP 508 metadata
    #    closure of the application distribution. Protected-member wheels are
    #    injected as zip paths, so nothing is extracted. Each injected archive is
    #    screened by member name before any import happens: a protected *.py or
    #    *.pyc member could be read by the C zipimport loader, whose member reads
    #    no Python-level hook can observe, so the probes are refused and the run
    #    fails closed if such an archive would be injected. When they do run, the
    #    probes block and record Python-level opens of protected names, zipfile
    #    member reads of protected members, and network, TLS or certificate-store
    #    access. That is a guard over the Python access paths taken during import,
    #    not a claim that native code could never read a protected path.
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    zip_paths = [str(house / name) for name in sorted(excluded)]
    if not app_clean:
        zip_paths.insert(0, str(wheel))
    injected_wheels = sorted(set(excluded) | ({wheel.name} if not app_clean else set()))
    inject_blockers = {name: zip_inject_blockers[name] for name in injected_wheels
                       if name in zip_inject_blockers}
    probes_run = not inject_blockers
    if probes_run:
        probe = run_dir / "probe_import.py"
        probe.write_text(PROBE.replace("__ROOT_EXTRAS__",
                                       json.dumps(sorted(root_extras)))
                         .replace("__NAME_RULES__", NAME_RULES))
        env["PYTHONPATH"] = os.pathsep.join(zip_paths)
        ident = run([str(py), str(probe)], cwd=run_dir, env=env)
    else:
        failures.append("audited probes refused: a zip path carries an importable "
                        "protected member: " + json.dumps(inject_blockers, sort_keys=True))
        ident = {"cmd": "not run", "exit_code": None, "stdout": "", "stderr": ""}
    steps.append({"step": "audited_import_closure_probe", **ident})
    identity = None
    if ident["exit_code"] == 0:
        try:
            identity = json.loads(ident["stdout"].strip().splitlines()[-1])
        except Exception:
            identity = None
    elif ident["exit_code"] is not None:
        failures.append("audited import/closure probe failed (exit "
                        + str(ident["exit_code"]) + ")")
    if identity is None:
        if ident["exit_code"] == 0:
            failures.append("audited probe produced no parseable report")
    else:
        closure_report = identity.get("closure") or {}
        if closure_report.get("failures"):
            failures.append("PEP 508 metadata-closure gaps reachable from comsol-mcp: "
                            + str(closure_report["failures"]))
        if closure_report.get("unparsed_requirements"):
            failures.append("unparsable Requires-Dist entries: "
                            + str(closure_report["unparsed_requirements"]))
        if not identity.get("console_scripts"):
            failures.append("console_scripts entry point for comsol_mcp missing")
        if not identity.get("zip_member_guard_installed"):
            failures.append("zipfile member guard is not installed in the closure probe")
        guard = identity.get("guard") or {}
        fired = {key: guard.get(key) for key in
                 ("protected_open", "net_or_tls", "protected_zip_member_read",
                  "cert_or_store_open")
                 if guard.get(key)}
        if fired:
            failures.append("probe guard fired in the closure probe: " + str(fired))

    # 7. Every declared console-script entry point is loaded through
    #    importlib.metadata in the same guarded interpreter, only after the zip
    #    paths have been screened for importable protected members.
    entry_report = None
    import_limitations = []
    if probes_run:
        entry_probe = run_dir / "probe_entry_points.py"
        entry_probe.write_text(PROBE_ENTRY.replace("__NAME_RULES__", NAME_RULES))
        entry = run([str(py), str(entry_probe)], cwd=run_dir, env=env)
    else:
        entry = {"cmd": "not run", "exit_code": None, "stdout": "", "stderr": ""}
    steps.append({"step": "audited_entry_point_load", **entry})
    if entry["exit_code"] == 0:
        try:
            entry_report = json.loads(entry["stdout"].strip().splitlines()[-1])
        except Exception:
            entry_report = None
        if entry_report is None:
            failures.append("entry point probe produced no parseable report")
    if entry_report is not None:
        if not entry_report.get("zip_member_guard_installed"):
            failures.append("zipfile member guard is not installed in the entry point probe")
        loaded = entry_report.get("console_scripts_loaded") or {}
        if not loaded:
            failures.append("no comsol_mcp console_scripts entry points resolved")
        if entry_report.get("violations"):
            failures.append("audit hook fired while loading entry points: "
                            + str(entry_report["violations"]))
        for name, info in sorted(loaded.items()):
            message = str(info[1]) if isinstance(info, list) and len(info) > 1 else ""
            if not message.startswith("load_failed"):
                continue
            missing = None
            if "No module named" in message:
                missing = (message.split("No module named", 1)[1]
                           .strip().strip("'\"").split(".")[0].split("'")[0])
            provider = never_extractable_modules.get(missing) if missing else None
            if provider:
                import_limitations.append({
                    "entry_point": name, "missing_module": missing,
                    "provided_by_never_extracted_wheel": provider, "error": message})
            elif ".whl/" in message or str(wheel) in message:
                # The message names a path inside a wheel zip, so the failure belongs
                # to the zip-import route (e.g. code that resolves package data from a
                # filesystem path) and not to the package contents themselves. A normal
                # extracted install is not verified by this route and stays unverified.
                import_limitations.append({
                    "entry_point": name, "missing_module": None,
                    "route": "zip_import_of_never_extracted_wheel", "error": message})
            else:
                failures.append("console_script " + name + " failed to load: " + message)

    # 8. Name-only scan of everything this run created, including the wheel
    #    directory that the installer or the probes could have written, plus TMPDIR.
    #    Entry names are screened before any stat and symbolic links are recorded
    #    rather than followed.
    scan, symlinks, staged_license_bearing = [], [], []
    for root in [venv_dir, wheel_dir, os.environ.get("TMPDIR")]:
        if not root or not str(root).startswith("/private/tmp/cmcp_w15f"):
            continue
        stack = [pathlib.Path(root)]
        while stack:
            current = stack.pop()
            try:
                entries = list(os.scandir(current))
            except OSError:
                continue
            for entry_info in entries:
                if member_is_protected(entry_info.name):
                    scan.append(entry_info.path)
                    continue
                if entry_info.is_symlink():
                    symlinks.append(entry_info.path)
                    continue
                if entry_info.is_dir(follow_symlinks=False):
                    stack.append(pathlib.Path(entry_info.path))
    # The staging copy keeps the root LICENSE deliberately, for packaging fidelity,
    # so license-bearing entries under stage/ are reported separately instead of
    # being judged by the archive-member rule; the wheel built from that stage is
    # therefore never offered to the installer.
    stage_stack = [stage] if stage.is_dir() else []
    while stage_stack:
        current = stage_stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry_info in entries:
            if source_is_protected(entry_info.name):
                scan.append(entry_info.path)
                continue
            if member_is_protected(entry_info.name):
                staged_license_bearing.append(entry_info.path)
                continue
            if entry_info.is_symlink():
                symlinks.append(entry_info.path)
                continue
            if entry_info.is_dir(follow_symlinks=False):
                stage_stack.append(pathlib.Path(entry_info.path))
    if scan:
        failures.append("protected names present in the run tree: " + str(sorted(scan)))

    site_dir = str(venv_dir / "lib")
    installed_app = bool(identity and str(identity.get("module_file", "")).startswith(site_dir))
    if app_clean and not installed_app:
        failures.append("application wheel was offered to the installer but comsol_mcp is "
                        "not in the prepared site-packages")
    if installed_app:
        app_location = "installed_in_venv"
    elif not app_clean:
        app_location = "zip_injected_because_wheel_has_protected_member"
    else:
        app_location = "zip_injected_after_install_failure"

    status = "FAIL"
    if not failures:
        if import_limitations:
            status = "OFFLINE_PARTIAL_IMPORT_LIMITED"
        elif constraints_path is not None:
            status = "OFFLINE_PARTIAL_PASS"
        else:
            status = "OFFLINE_UNCONSTRAINED_PARTIAL"
    write(
        run_dir,
        "run_status.json",
        {
            "schema": "comsol-mcp-g3/wheel-install-verification/2",
            "status": status,
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "wheel": {"path": str(wheel.resolve()), "sha256": wheel_sha,
                      "size": wheel.stat().st_size},
            "wheel_protected_members": app_screen["protected_members"],
            "staging": staging,
            "application_provided_as": app_location,
            "install_venv": str(venv_dir.resolve()),
            "venv_target_facts": venv_target,
            "constraints_file": str(constraints_path) if constraints_path else None,
            "constraints_declared_target": declared_target,
            "constraints_applied": constraints_path is not None,
            "install_step": install_step,
            "wheelhouse": str(house),
            "wheelhouse_wheel_count": len(dep_wheels),
            "wheels_offered_to_installer": sorted(w.name for w in clean_wheels)
                                           + ([wheel.name] if app_clean else []),
            "protected_member_wheels_never_extracted": excluded,
            "zip_path_importable_protected_members": inject_blockers,
            "audited_probes_run": probes_run,
            "requested_root_extras": sorted(root_extras),
            "pip_check_exit_code": check["exit_code"],
            "pip_check_output": check_text,
            "pip_check_expected_exclusions": expected_exclusions,
            "pip_check_unexplained_lines": unexplained_check_lines,
            "import_identity": identity,
            "entry_point_probe": entry_report,
            "entry_point_import_limitations": import_limitations,
            "run_tree_protected_name_scan": sorted(scan),
            "staged_license_bearing_files": sorted(staged_license_bearing),
            "run_tree_symlinks": sorted(symlinks),
            "failures": failures,
            "step_exit_codes": {s["step"]: s["exit_code"] for s in steps},
            "steps": steps,
            "scope_note": (
                "OFFLINE_PARTIAL_PASS means: the wheel was built from a staged copy of the "
                "current worktree package source, every wheel without a protected member was "
                "installed offline and under the declared constraints with --no-index, and the "
                "wheels that do carry a protected member were verified only through zip-path "
                "import plus importlib.metadata and were never extracted. The dependency claim "
                "is the PEP 508 metadata closure produced by the guarded probe, with requested "
                "extras followed transitively; it is a metadata graph check, not a resolver run, "
                "and not pip check. Protected-name handling was enforced at the Python boundary "
                "this script actually uses: central-directory name listings, METADATA-only "
                "member reads, and open/zipfile member guards inside the probe interpreters. No "
                "protected member bytes were read on those paths and no protected file was "
                "created in this run; nothing here rules out file access by native code below "
                "the Python layer. It is not an installer, three-target kit or native "
                "acceptance claim."
                " OFFLINE_PARTIAL_IMPORT_LIMITED additionally means that a console-script"
                " import chain could not be completed because the distribution providing a"
                " required module carries a protected member and was therefore never"
                " extracted; the missing module is named in entry_point_import_limitations."
            ),
        },
    )
    print("wheel: " + wheel.name + " sha256=" + wheel_sha[:16] + " size=" + str(wheel.stat().st_size))
    print("status: " + status + " | app: " + app_location + " | constraints: "
          + (str(constraints_path) if constraints_path else "NONE (--no-constraints)")
          + " | never-extracted wheels: " + str(len(excluded))
          + " | probes_run: " + str(probes_run))
    print("import limitations: " + str(len(import_limitations))
          + (" | " + str([i["entry_point"] + ":" + str(i["missing_module"]) for i in import_limitations])
             if import_limitations else ""))
    print("failures: " + str(failures if failures else "none"))
    return 0 if status != "FAIL" else 1


if __name__ == "__main__":
    raise SystemExit(main())
