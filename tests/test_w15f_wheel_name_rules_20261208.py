"""Negative and positive controls for the W15F wheel protected-name rules.

Every control in this file is a string only.  No file, wheel or archive whose
name matches the user deny list (*licenseinfo*, .lic/.key/.pem/.p12/.pfx,
UNKNOWN_FROZEN, and the certificate suffixes .crt/.srl) is created, opened,
hashed or modified by these tests.  The rules are exercised through the single
NAME_RULES text that tools/verify_wheel_install.py execs here and injects
verbatim into both probe interpreters.
"""
from __future__ import annotations

import ast
import importlib.util
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE_PATH = _ROOT / "tools" / "verify_wheel_install.py"

_spec = importlib.util.spec_from_file_location(
    "verify_wheel_install_under_test", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
vwi = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = vwi
_spec.loader.exec_module(vwi)


# Every name here must be screened as protected by the archive-member rule and
# blocked by both probe guards.  This is the explicit-deny set the packaging
# exception is never allowed to override.
EXPLICIT_DENY = (
    # user deny list: licenseinfo evidence, key material, UNKNOWN_FROZEN
    "licenseinfo.ini", "LICENSEINFO.INI", "evidence/licenseinfo.ini",
    "secret.pem", "NESTED/UPPER.PEM", "a/b/c/secret.pem",
    "auth.lic", "server.KEY", "bundle.P12", "store.pfx",
    "UNKNOWN_FROZEN", "unknown_frozen_blob", "UNKNOWN_FROZEN/file.py",
    "site-packages/pkg/UNKNOWN_FROZEN/notes.py",
    # certificate suffixes: refused, not merely recorded, since W15F hardening
    "server.crt", "Nested/Server.CRT", "ca.srl", "serial.SRL",
    "site-packages/certify/certs/server.crt", "fixtures/serial.srl",
    # every LICENSE* member stays rejected, including inside the exception
    "LICENSE", "License.txt", "LICENSE.md",
    "comsol_mcp-0.1.16.dist-info/licenses/LICENSE",
    # deny-priority controls: the licenses-directory exception must not reach
    "packaging/licenses/LICENSE.py", "Packaging/Licenses/LICENSE.PY",
    "licenses/LICENSE", "licenses/licenseinfo.py",
    "licenses/UNKNOWN_FROZEN/file.py",
    "licenses/nested/secret.pem", "licenses/secret.key", "licenses/server.CRT",
    "site-packages/pkg/certs/secret.pem",
    "site-packages/pkg/licenses/certs/server.crt",
    "/Volumes/SSD/example/site-packages/pkg/certs/secret.pem",
    # outside the exception scope: a module root, or non-Python files that
    # still carry a license-bearing segment
    "licenses.py", "licenses/NOTICE.txt", "licenses/README.rst",
    "licenses/__pycache__/LICENSE.cpython-312.pyc",
    "my_licenses_dir/blob", "license/notes",
    # exception scope: only a licenses directory whose immediate parent segment
    # is exactly "packaging" is in scope; every other licenses ancestor stays
    "evil/licenses/x.py", "licenses/x.py",
    "comsol_mcp/licenses/__init__.py", "pkg/licenses/NOTICE.pyi",
    "other_licenses/x.py", "licenses_dir/x.py",
    # path traversal is never inside the exception, in either path style
    "packaging/licenses/../other.py", "packaging/licenses/x/../y.py",
    "packaging/../licenses/x.py",
    r"packaging\licenses\..\other.py",
    # a license-bearing segment outside the pair disqualifies the exception
    "/some/LICENSE/packaging/licenses/_spdx.py",
    "some/LICENSE/packaging/licenses/__pycache__/_spdx.cpython-312.pyc",
    "my_licenses/packaging/licenses/x.py",
    "packaging/licenses/licenses_notes/x.py",
    "packaging/licenses/LICENSE/x.py",
    # any segment ending in a protected suffix is refused, even as an
    # ancestor directory of an otherwise clean .py/.pyc module
    "private.pem/packaging/licenses/x.py",
    "PRIVATE.PEM/packaging/licenses/__pycache__/x.cpython-312.pyc",
    r"C:\keys\server.key\packaging\licenses\x.py",
    r"evil\licenses\x.py", r"licenses\x.py",
    r"C:\site-packages\packaging\licenses\secret.PEM",
    r"C:\site-packages\packaging\licenses\sub\LICENSE.py",
)

# The only allowed packaging exception: a relative module path under an
# adjacent packaging/licenses segment pair, ending .py/.pyc/.pyi, with any
# safe descendant below the pair and with posix or Windows separators. The
# strong names above are always refused first.
PACKAGING_PYTHON_ALLOWED = (
    "packaging/licenses/__init__.py",
    "packaging/licenses/NOTICE.pyi",
    "packaging/licenses/router.py",
    "pkg/packaging/licenses/router.py",
    "opt/pkg/packaging/licenses/router.PY",
    # safe descendants below the pair are ordinary package modules
    "packaging/licenses/sub/deep.py",
    "packaging/licenses/sub/deeper/router.pyi",
    "packaging/licenses/__pycache__/_spdx.cpython-312.pyc",
    "pkg/packaging/licenses/__pycache__/_spdx.cpython-312.pyc",
    # the standard site-packages layout, Windows path style included
    r"C:\repo\venv\Lib\site-packages\packaging\licenses\_spdx.py",
    r"venv\Lib\site-packages\packaging\licenses\__pycache__\_spdx.cpython-312.pyc",
)

NOT_PROTECTED_AT_ALL = (
    "pyproject.toml", "README.md", "comsol_mcp/_server.py",
    "comsol_mcp-0.1.16.dist-info/METADATA",
    "certifi-2026.7.22.dist-info/RECORD",
)


def test_explicit_deny_names_are_protected():
    for name in EXPLICIT_DENY:
        assert vwi.member_is_protected(name), name


def test_licenses_directory_python_exception_is_narrow():
    for name in PACKAGING_PYTHON_ALLOWED:
        assert not vwi.member_is_protected(name), name


def test_plain_packaging_names_are_not_protected():
    for name in NOT_PROTECTED_AT_ALL:
        assert not vwi.member_is_protected(name), name


def test_source_rule_denies_list_but_stages_the_root_license():
    for name in ("licenseinfo.ini", "LICENSEINFO.INI", "UNKNOWN_FROZEN",
                 "unknown_frozen_blob", "ca.crt", "serial.SRL", "ca.pem",
                 "server.key", "auth.lic", "bundle.P12", "store.pfx"):
        assert vwi.source_is_protected(name), name
    # The root LICENSE document is a normal packaging input (not on the user
    # deny list); LICENSE* still stays refused inside any built wheel.
    for name in ("LICENSE", "pyproject.toml", "README.md", "_server.py"):
        assert not vwi.source_is_protected(name), name


@pytest.mark.parametrize(
    ("template", "audit_name", "zip_name", "state_name"),
    [(vwi.PROBE, "audit_hook", "_zip_block", "GUARD"),
     (vwi.PROBE_ENTRY, "entry_audit_hook", "_entry_zip_block", "VIOLATIONS")],
)
def test_embedded_probe_guards_block_protected_names_without_file_io(
        template, audit_name, zip_name, state_name):
    """Exercise the actual probe guard bodies with names only, never files."""
    source = template.replace("__NAME_RULES__", vwi.NAME_RULES).replace("__ROOT_EXTRAS__", "[]")
    parsed = ast.parse(source)
    assignments = {"STRONG_PROTECTED_SUBSTRINGS", "PROTECTED_MEMBER_SUFFIXES",
                   "LICENSE_PACKAGING_PY_SUFFIXES", state_name}
    functions = {"name_is_protected", audit_name, zip_name}
    selected = [node for node in parsed.body
                if (isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id in assignments
                            for target in node.targets))
                or (isinstance(node, ast.FunctionDef) and node.name in functions)]
    namespace = {}
    exec(compile(ast.Module(body=selected, type_ignores=[]), "probe_guard", "exec"), namespace)
    for name in EXPLICIT_DENY:
        with pytest.raises(RuntimeError):
            namespace[audit_name]("open", (name,))
        with pytest.raises(RuntimeError):
            namespace[zip_name]("read", name)
    for name in PACKAGING_PYTHON_ALLOWED + NOT_PROTECTED_AT_ALL:
        namespace[audit_name]("open", (name,))
        namespace[zip_name]("read", name)
