"""User-scoped lock locations and conservative checks for old locations."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import tempfile

from ._execution_contract import ExecutionContractError
from ._platform_win_fs import private_mkdir


def _user_home() -> Path:
    if os.name == "nt":
        return Path.home()
    import pwd
    return Path(pwd.getpwuid(os.geteuid()).pw_dir)


def lock_root() -> Path:
    """Return one namespace per user; an explicit override is an isolated namespace."""
    override = os.environ.get("COMSOL_MCP_LOCK_ROOT")
    return (Path(override).expanduser() if override else _user_home() / ".comsol-mcp" / "locks").absolute()


def prepare_lock_root(root: Path) -> None:
    """Create a private root, without repairing a foreign or non-private root."""
    if os.name == "nt":
        from ._control_privacy import ControlPrivacyError, prepare_home
        try:
            prepare_home(root, create=True)
        except ControlPrivacyError as exc:
            raise ExecutionContractError("PERMISSION_DENIED", "lock root ownership or ACL is not verified") from exc
        return
    private_mkdir(root, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ExecutionContractError("PERMISSION_DENIED", "lock root must be a real directory")
    if os.name != "nt" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
        raise ExecutionContractError("PERMISSION_DENIED", "lock root must be owned and private to this user")


def _legacy_roots() -> tuple[Path, ...]:
    """Known old tempfile namespaces, without creating or modifying them."""
    uid = str(os.getuid()) if hasattr(os, "getuid") else "user"
    bases = [tempfile.gettempdir(), os.environ.get("TMPDIR")]
    if os.name == "nt":
        bases.extend((os.environ.get("TEMP"), os.environ.get("TMP")))
    else:
        bases.append("/tmp")
    return tuple(dict.fromkeys(Path(base).resolve() / f"comsol-mcp-{uid}" for base in bases if base))


def check_legacy_lock(endpoint: str, *, worker: bool, explicit_root: bool = False) -> None:
    """Allow a clean legacy namespace, and refuse any unknown legacy entry.

    Inspect the whole known namespace, not just this endpoint: old owners or
    installations may use other endpoints. Never remove or modify old files.
    Unknown tempfile roots and old processes started after this check still
    require operators to fence old installations before mixing versions.
    """
    if os.name == "nt" and os.environ.get("COMSOL_LAN_PROFILE") and os.environ.get("COMSOL_LAN_ORIGINAL_LOCKS"):
        import json
        from ._lan_legacy import verify
        verify(json.loads(os.environ["COMSOL_LAN_ORIGINAL_LOCKS"]))
    try:
        roots = _legacy_roots()
    except (OSError, RuntimeError) as exc:
        raise ExecutionContractError("PERMISSION_DENIED", "legacy lock state cannot be inspected safely") from exc
    for root in roots:
        try:
            before = root.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ExecutionContractError("PERMISSION_DENIED", "legacy lock state cannot be inspected safely") from exc
        if (not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode)
                or getattr(before, "st_file_attributes", 0) & 0x400):
            raise ExecutionContractError(
                "ENGINE_BUSY", "legacy lock root is not an empty directory; reconcile its owner first",
                safe_retry=False, details={"legacy_lock_path": str(root)},
            )
        try:
            if os.name == "nt":
                with os.scandir(root) as entries:
                    entry = next(entries, None)
            else:
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(root, flags)
                try:
                    opened = os.fstat(fd)
                    if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                        raise OSError("legacy lock root changed during inspection")
                    with os.scandir(fd) as entries:
                        entry = next(entries, None)
                finally:
                    os.close(fd)
            after = root.lstat()
            if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
                raise OSError("legacy lock root changed during inspection")
        except OSError as exc:
            raise ExecutionContractError("PERMISSION_DENIED", "legacy lock state cannot be inspected safely") from exc
        if entry is not None:
            raise ExecutionContractError(
                "ENGINE_BUSY", "legacy lock entries exist; reconcile their owners before proceeding",
                safe_retry=False, details={"legacy_lock_path": str(root / entry.name)},
            )
