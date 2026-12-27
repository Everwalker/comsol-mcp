"""Read-only reconciliation for a new Windows LAN deployment with private TEMP.

Never change a legacy entry. An opt-in installation can record an inactive
inventory, but a changed, in-use or unrecognized entry blocks new connections.
The current per-user endpoint locks continue to be shared across installations.
"""
import hashlib
import json
from pathlib import Path
import re
import stat


def _exclusive_read(path: Path) -> None:
    import win32con
    import win32file
    open_reparse_point = 0x00200000
    handle = win32file.CreateFile(str(path), win32con.GENERIC_READ, 0, None,
                                  win32con.OPEN_EXISTING, open_reparse_point, None)
    handle.Close()


def _identity(path: Path, *, directory: bool):
    info = path.lstat()
    if (getattr(info, 'st_file_attributes', 0) & 0x400 or
            not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            or (not directory and (info.st_nlink != 1 or info.st_size not in (0, 1)))):
        raise ValueError("unexpected legacy lock type")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def inventory(roots):
    rows = []
    for root in sorted(roots):
        try:
            before = _identity(root, directory=True)
        except FileNotFoundError:
            continue
        for folder, prefix in ((root, "server"), (root / "worker-endpoints", "endpoint")):
            try:
                directory = _identity(folder, directory=True)
            except FileNotFoundError:
                if folder == root:
                    raise
                continue
            for path in sorted(folder.iterdir()):
                if folder == root and path.name == "worker-endpoints":
                    continue
                if not re.fullmatch(prefix + "-[a-f0-9]{64}[.]lock", path.name):
                    raise ValueError("unknown legacy entry")
                identity = _identity(path, directory=False)
                _exclusive_read(path)
                if identity != _identity(path, directory=False):
                    raise ValueError("legacy file changed")
                rows.append((str(path), identity))
            if directory != _identity(folder, directory=True):
                raise ValueError("legacy directory changed")
            rows.append((str(folder), directory))
        if before != _identity(root, directory=True):
            raise ValueError("legacy root changed")
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def snapshot():
    from ._lock_coordination import _legacy_roots
    roots = _legacy_roots()
    return {"roots": [str(r) for r in roots], "identity": inventory(roots)}


def verify(config):
    from ._execution_contract import ExecutionContractError
    try:
        roots = tuple(Path(x) for x in config["roots"])
        if roots and all(p.is_absolute() and p.name == "comsol-mcp-user" for p in roots):
            if inventory(roots) == config["identity"]:
                return
    except Exception:
        pass
    raise ExecutionContractError("ENGINE_BUSY", "Legacy lock inventory changed or is in use. "
                                 "Reconcile the original ownership before connecting.", safe_retry=False)
