"""Package source snapshot taken once when this process imports the control code."""
from __future__ import annotations

import hashlib
from pathlib import Path


def package_code_identity(root: Path) -> str:
    digest = hashlib.sha256()
    # Path sorting folds case on Windows. Order the same manifest by its
    # exact relative components on both hosts before hashing any bytes.
    files = sorted((
        path for path in root.rglob("*")
        if path.suffix in {".py", ".java", ".json"}
        and "__pycache__" not in path.relative_to(root).parts
        and path.is_file()
    ), key=lambda path: path.relative_to(root).parts)
    if not files:
        raise RuntimeError("COMSOL MCP package sources are unavailable for identity verification")
    for path in files:
        name = path.relative_to(root).as_posix().encode("utf-8")
        content_hash = hashlib.sha256(path.read_bytes()).digest()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(content_hash)
    return "sha256:" + digest.hexdigest()


LOADED_CODE_IDENTITY = package_code_identity(Path(__file__).resolve().parent)
