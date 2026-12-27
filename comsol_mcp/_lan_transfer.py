"""One transfer per binary stdio session. Only control records are JSON."""
from __future__ import annotations

from contextlib import closing, suppress
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from ._artifact_store import (
    ArtifactStore, _pinned_artifact_blocks, _publish_project_chunks_no_clobber,
)
from ._project_root import ProjectRootBinding
from ._windows_parameter_publish import validate_paths


def _record(stream):
    line = stream.readline(16385)
    if len(line) > 16384 or not line.endswith(b"\n"):
        raise ValueError("missing or oversized transfer record")
    value = json.loads(line.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("invalid transfer record")
    return value


def _write(stream, record):
    stream.write(json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n")
    stream.flush()


def _remote(direction, remote):
    if direction not in ("put", "get") or not isinstance(remote, str) or "\\" in remote:
        raise ValueError("expected put/get and a slash-separated project path")
    # Apply the same Windows component rules before launch and at admission.
    _, parts = validate_paths("C:\\", remote)
    if len(parts) < 2 or any(p.startswith(".") or p.split(".", 1)[0].endswith(" ")
                             for p in parts):
        raise ValueError("expected a file below a project directory")


def _metadata(stream):
    meta = _record(stream)
    size, digest = meta.get("size"), meta.get("sha256")
    if (set(meta) != {"size", "sha256"} or type(size) is not int or not 0 < size < 2**63
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError("invalid file metadata")
    return meta


def _send(stream, binding, path):
    parts = Path(path).parts
    digest, size = binding.hash_file(parts)
    if not size:
        raise ValueError("empty files cannot be published")
    meta = {"sha256": digest, "size": size}
    _write(stream, meta)
    observed = hashlib.sha256()
    with closing(_pinned_artifact_blocks(binding, parts)) as blocks:
        for block in blocks:
            size -= len(block)
            if size < 0:
                raise ValueError("source grew during transfer")
            observed.update(block)
            stream.write(block)
    if size or observed.hexdigest() != digest:
        raise ValueError("source changed during transfer")
    # EOF alone cannot distinguish a failed final source check from success.
    stream.write(b"END\n")
    stream.flush()
    return meta


def _finish(stream, process=None):
    if stream.read(1):
        raise ValueError("unexpected trailing data")
    if process is not None and process.wait():
        raise RuntimeError("transfer command failed")


def _receive(stream, binding, path, process=None):
    meta = _metadata(stream)

    def chunks():
        remaining = meta["size"]
        while remaining:
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                raise EOFError("incomplete transfer")
            remaining -= len(block)
            yield block
        if stream.read(4) != b"END\n":
            raise ValueError("missing transfer terminator")
        # A failed SSH exit must prevent local publication even after all bytes.
        _finish(stream, process)

    _publish_project_chunks_no_clobber(
        binding.path, path, chunks(), expected_sha256=meta["sha256"],
        expected_size=meta["size"], expected_project_identity=binding.identity,
    )
    return meta


def transfer_server(root: Path) -> int:
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    try:
        request = _record(source)
        direction, path = request["direction"], request["remote"]
        _remote(direction, path)
        with closing(ProjectRootBinding.open(root)) as binding:
            if direction == "put":
                receipt = _receive(source, binding, path)
            else:
                _finish(source)
                ArtifactStore(root).resolve_safe_path(path, allow_overwrite=True)
                _send(sink, binding, path)
        if direction == "put":
            _write(sink, receipt)
        return 0
    except Exception as exc:
        print("transfer failed:", type(exc).__name__, file=sys.stderr)
        return 1


def transfer_client(command: list[str], direction: str, local: Path, remote: str) -> dict:
    """Run a trusted argv without a shell. Never retry a lost upload receipt."""
    _remote(direction, remote)
    local = local.absolute()
    if ".." in local.parts or not local.name or local.name.startswith("~"):
        raise ValueError("invalid local path")
    with closing(ProjectRootBinding.open(local.parent)) as binding:
        ArtifactStore(binding.path).resolve_safe_path(local.name, allow_overwrite=direction == "put")
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                _write(process.stdin, {"direction": direction, "remote": remote})
                if direction == "put":
                    sent = _send(process.stdin, binding, local.name)
                process.stdin.close()
                if direction == "get":
                    return _receive(process.stdout, binding, local.name, process)
                receipt = _metadata(process.stdout)
                _finish(process.stdout, process)
                if receipt != sent:
                    raise ValueError("upload receipt mismatch")
                return receipt
            except BaseException:
                # Let the peer see EOF and remove its own incomplete staging file.
                with suppress(BrokenPipeError):
                    process.stdin.close()
                process.stdout.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                raise
