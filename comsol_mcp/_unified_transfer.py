"""Single-shot project transfers over the caller's fixed SSH command."""
from contextlib import closing
from pathlib import Path
import re
import subprocess
from threading import Event, Timer
import unicodedata

from ._artifact_store import ArtifactStore
from ._lan_transfer import _finish, _metadata, _receive, _remote, _send, _write
from ._project_root import ProjectRootBinding
from ._windows_parameter_publish import PublishError

_TIMEOUT_SECONDS = 300
_ALLOWED = {".mph", ".csv", ".txt", ".png", ".jpg", ".jpeg", ".dat", ".json"}
_PRIVATE = re.compile(
    r"secret|credential|token|password|passwd|api[._ -]?key|private[._ -]?key|"
    r"id_(rsa|dsa|ecdsa|ed25519)|"
    r"(?:^|[._ -])(?:auth|oauth|login|cookies?|prefs|preferences|config|settings|"
    r"transactions|control|manifest|mcp|env|ssh|keys?|pem|exe|bat|cmd|ps1|dll|"
    r"sh|py|js|vbs|com|scr|msi)(?:[._ -]|$)"
)


def _validate(direction, path):
    try:
        _remote(direction, path)
    except PublishError as exc:
        raise ValueError("invalid project path") from exc
    if Path(path).suffix.lower() not in _ALLOWED:
        raise ValueError("unsupported project file type")
    for part in path.split("/"):
        name = unicodedata.normalize("NFKC", part).casefold()
        if (name.startswith((".", " ", "venv", "comsol_prefs", "comsol-server-home",
                             "comsol_mcp", "__pycache__", "site-packages", "dist-packages"))
                or _PRIVATE.search(name) or any(unicodedata.category(c).startswith("C") for c in name)):
            raise ValueError("protected project path")


def transfer(command: list[str], direction: str, root: Path, local: str, remote: str) -> dict:
    """Return verified size and SHA-256. A lost put receipt leaves remote state unknown."""
    _validate(direction, local)
    _validate(direction, remote)
    with closing(ProjectRootBinding.open(root)) as binding:
        ArtifactStore(binding.path).resolve_safe_path(local, allow_overwrite=direction == "put")
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            expired = Event()

            def abort():
                if process.poll() is None:
                    expired.set()
                    process.kill()

            # Cover blocked pipe reads/writes as well as the final SSH wait.
            timer = Timer(_TIMEOUT_SECONDS, abort)
            timer.start()
            try:
                _write(process.stdin, {"direction": direction, "remote": remote})
                if direction == "put":
                    sent = _send(process.stdin, binding, local)
                process.stdin.close()
                if direction == "get":
                    return _receive(process.stdout, binding, local, process)
                receipt = _metadata(process.stdout)
                _finish(process.stdout, process)
                if receipt != sent:
                    raise ValueError("upload receipt mismatch")
                return receipt
            except BaseException as exc:
                process.kill()
                if expired.is_set():
                    raise TimeoutError("transfer timed out, outcome unknown") from exc
                raise
            finally:
                timer.cancel()
                timer.join()
