"""Private directory creation that stays admissible to the Windows ACL gate.

CPython 3.12 treats Windows ``mode=0o700`` specially: instead of inheriting the
parent DACL it installs a protected DACL that grants ``OW`` (Owner Rights,
``S-1-3-4``) file-all access. ``_host_scoped_provider._validate_windows_acl_policy``
compares every allow-ACE trustee SID with the daemon SID plus ``S-1-5-18`` and
``S-1-5-32-544``, so it refuses that directory with
``HOST_PROVIDER_CONFIG_INVALID``. Creating the same directory with ``0o750``
leaves the inherited parent DACL in place and passes that verifier. POSIX keeps
the existing ``0o700``, so no POSIX permission semantics change here.

The verifier itself is unchanged and still refuses an unexpected trustee.
"""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import tempfile

_PRIVATE_MODE_POSIX = 0o700
_PRIVATE_MODE_WINDOWS = 0o750


def private_mkdir_mode() -> int:
    """Return the private create mode that the platform's own gate accepts."""
    return _PRIVATE_MODE_WINDOWS if os.name == "nt" else _PRIVATE_MODE_POSIX


def private_mkdir(path, *, parents: bool = False, exist_ok: bool = False,
                  dir_fd: int | None = None) -> None:
    """Create a private directory with the mode the platform's own gate accepts.

    The caller's own ``mkdir`` is used, so a ``Path``, a ``Path`` subclass or an
    equivalent stand-in keeps its behaviour. A plain ``str`` is the one input
    that has no ``mkdir``, so it is wrapped in ``Path`` and the caller keeps the
    same ``NotADirectoryError``/``FileNotFoundError`` shape it would get from
    ``Path(str).mkdir``. ``parents``, ``exist_ok`` and ``FileExistsError`` keep
    their standard meaning. ``dir_fd`` goes straight to ``os.mkdir``, which
    takes both a ``str`` and a path object, because ``Path.mkdir`` takes no
    ``dir_fd`` on the target Python; that form is only supported with
    ``exist_ok=False``, which is what its callers use. No ``chmod`` is issued:
    Windows ``os.chmod`` only toggles the read-only file attribute, so it cannot
    restrict an NTFS ACL.
    """
    mode = private_mkdir_mode()
    if dir_fd is None:
        if isinstance(path, str):
            path = Path(path)
        path.mkdir(mode=mode, parents=parents, exist_ok=exist_ok)
        return
    os.mkdir(path, mode, dir_fd=dir_fd)


def private_mkdtemp(prefix: str = "tmp", dir: str | os.PathLike[str] | None = None) -> str:
    """Create an exclusive random directory; Windows inherits its parent's ACL.

    Inheritance alone does not prove privacy: callers must use a private parent
    or verify the resulting ACL before placing sensitive data in the directory.
    """
    parent = os.fsdecode(os.fspath(dir)) if dir is not None else tempfile.gettempdir()
    if os.path.basename(prefix) != prefix or not prefix:
        raise ValueError("prefix must be a nonempty filename component")
    for _ in range(100):
        candidate = os.path.join(parent, prefix + secrets.token_hex(6))
        try:
            private_mkdir(candidate, parents=False, exist_ok=False)
        except FileExistsError:
            continue
        return candidate
    raise FileExistsError("could not create a unique private temporary directory")
