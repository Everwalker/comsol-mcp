"""Deterministic paths for Windows inbox executables.

These paths deliberately do not depend on PATH, which may be empty or contain
untrusted command names in a private control-plane process.
"""
from __future__ import annotations

import ntpath
import os


_DEFAULT_WINDOWS_ROOT = r"C:\Windows"


def windows_system_root() -> str:
    """Return the configured absolute Windows root, with standard fallbacks."""
    for key in ("SystemRoot", "WINDIR"):
        root = os.environ.get(key)
        if isinstance(root, str) and root and ntpath.isabs(root):
            return root
    return _DEFAULT_WINDOWS_ROOT


def windows_system_executable(*parts: str) -> str:
    """Build a System32 executable path without consulting PATH."""
    if (not parts or any(type(part) is not str or not part or part in {".", ".."}
                         or "/" in part or "\\" in part or ntpath.splitdrive(part)[0]
                         for part in parts)):
        raise ValueError("Windows system executable path components must be simple relative names")
    return ntpath.join(windows_system_root(), "System32", *parts)
