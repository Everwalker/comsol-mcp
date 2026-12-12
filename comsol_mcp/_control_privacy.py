"""Private control files: read-only Windows ACL admission and original fd use.

No ACL setter, service action or credential enters this module's public errors.
The log reader uses the original descriptor and the platform's private-file
verifier for both live and archived diagnostics.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading
import time
from ._platform_win_fs import private_mkdir

_LIMIT = 64 * 1024
_LOG_BYTES = 4 * 1024 * 1024
_LOG_BLOCK = 64 * 1024
_ERROR_LOG_LOCK = threading.Lock()
_SEAL = object()
_RETAINED = []
_FENCED = set()


class ControlPrivacyError(RuntimeError):
    def __init__(self):
        super().__init__("Private control path verification failed")


def _is_windows():
    return os.name == "nt"


def _hold(error, *roots):
    # Strong private roots, including an uncertain fd/API owner and original
    # traceback. Never serialize these, retry, or close them during unwinding.
    _RETAINED.append((error, error.__traceback__, roots))
    raise ControlPrivacyError() from None


def retain_operation(error, *roots):
    """Retain existing control resources without issuing a cleanup operation."""
    _RETAINED.append((error, error.__traceback__, roots))


def _absolute(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ControlPrivacyError()
    return path


def _within_home(home, consume, *, expected_identity=None):
    from ._host_scoped_provider import _with_control_private_path
    key = os.fspath(_absolute(home)).casefold()
    if key in _FENCED:
        raise ControlPrivacyError()
    try:
        return _with_control_private_path(_absolute(home), directory=True,
            expected_identity=expected_identity,
            consume=lambda api, leaf, meta: consume(meta))
    except BaseException as error:
        _FENCED.add(key)
        _hold(error, home, consume)


def prepare_home(value, *, create):
    """Only exclusive new directory creation; never repair existing Windows ACLs."""
    home = _absolute(value)
    key = os.fspath(home).casefold()
    if key in _FENCED:
        raise ControlPrivacyError()
    if not _is_windows():
        raise ControlPrivacyError()  # POSIX entrypoints retain their old path.
    try:
        home.lstat()
    except FileNotFoundError:
        if not create:
            raise ControlPrivacyError() from None
        parent = home.parent
        try:
            parent.lstat()
        except FileNotFoundError:
            prepare_home(parent, create=True)
        # Parent pins survive mkdir and validation of the inherited child DACL.
        def make(_meta):
            private_mkdir(home, exist_ok=False)
            return _within_home(home, lambda _child: home)
        return _within_home(parent, make)
    except BaseException as error:
        _FENCED.add(key)
        _hold(error, home)
    return _within_home(home, lambda _meta: home)


class _OriginalFile:
    def __init__(self, path):
        self.path = path
        self.fd = None
        self.state = "NEW"
        self.error = None

    def fileno(self):
        if self.state != "OPEN":
            raise ControlPrivacyError()
        return self.fd

    def open(self, flags):
        self.state = "OPEN_ENTERED"
        self.fd = os.open(self.path, flags | getattr(os, "O_BINARY", 0)
                          | getattr(os, "O_NOFOLLOW", 0), 0o600)
        self.state = "OPEN"

    def close(self):
        self.state = "CLOSE_ENTERED_UNKNOWN"
        os.close(self.fd)
        self.state = "CLOSED"


def _named_file(path):
    value = path.lstat()
    if (not stat.S_ISREG(value.st_mode) or stat.S_ISLNK(value.st_mode)
            or getattr(value, "st_file_attributes", 0) & 0x400
            or value.st_nlink != 1):
        raise ControlPrivacyError()
    return value


def _verify_fd(file, *, expected_identity=None):
    from ._host_scoped_provider import (_assert_opened_path_security,
                                       _CONTROL_PRIVACY_ACCESS)
    named = _named_file(file.path)
    opened = os.fstat(file.fd)
    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
        raise ControlPrivacyError()
    return _assert_opened_path_security(file.path, file.fd, opened,
        directory=False, expected_identity=expected_identity,
        _control_access=_CONTROL_PRIVACY_ACCESS)


def _fingerprint(file):
    value = os.fstat(file.fd)
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns,
            value.st_ctime_ns, value.st_nlink)


def _read_bytes(file):
    before = _fingerprint(file)
    if before[2] <= 0 or before[2] > _LIMIT:
        raise ControlPrivacyError()
    chunks = []
    total = 0
    while True:
        block = os.read(file.fd, min(65536, _LIMIT + 1 - total))
        if not block:
            break
        total += len(block)
        if total > _LIMIT:
            raise ControlPrivacyError()
        chunks.append(block)
    if _fingerprint(file) != before:
        raise ControlPrivacyError()
    return b"".join(chunks)


def _file_read(path):
    file = _OriginalFile(path)
    try:
        file.open(os.O_RDONLY)
        admission = _verify_fd(file)
        raw = _read_bytes(file)
        _verify_fd(file, expected_identity=admission["identity"])
        file.close()
        return raw, admission
    except BaseException as error:
        file.error = error
        _hold(error, file)


class _Endpoint(dict):
    def __init__(self, seal, value, home, root_identity, file_identity, digest):
        if seal is not _SEAL:
            raise ControlPrivacyError()
        super().__init__(value)
        self._original_value = copy.deepcopy(value)
        self._home = home
        self._root_identity = copy.deepcopy(root_identity)
        self._file_identity = copy.deepcopy(file_identity)
        self._digest = digest


def _parse(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ControlPrivacyError()
            value[key] = item
        return value
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if type(value) is not dict:
        raise ControlPrivacyError()
    return value


def read_endpoint(home):
    home = _absolute(home)
    def read(meta):
        path = home / "control.json"
        try:
            _named_file(path)
        except FileNotFoundError:
            return None
        raw, admission = _file_read(path)
        return _Endpoint(_SEAL, _parse(raw), home, meta["identity"],
                         admission["identity"], hashlib.sha256(raw).hexdigest())
    return _within_home(home, read)


def request_if_current(endpoint, submit):
    """Revalidate the exact confidential object before network submission."""
    if not isinstance(endpoint, _Endpoint):
        return submit(endpoint)  # Existing separately verified SCM route.
    def request(_meta):
        if dict(endpoint) != endpoint._original_value:
            raise ControlPrivacyError()
        raw, admission = _file_read(endpoint._home / "control.json")
        if (admission["identity"] != endpoint._file_identity
                or hashlib.sha256(raw).hexdigest() != endpoint._digest
                or _parse(raw) != endpoint._original_value):
            raise ControlPrivacyError()
        return copy.deepcopy(endpoint._original_value)
    admitted = _within_home(endpoint._home, request,
                            expected_identity=endpoint._root_identity)
    # Only immutable authenticated metadata is used after verification. Keep
    # transport exceptions intact; never relabel an entered RPC as not submitted.
    return submit(admitted)


def _in_log_home(home, use):
    if _is_windows():
        return _within_home(home, use)
    info = home.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ControlPrivacyError()
    return use(None)


def _log_flags(path):
    flags = os.O_RDWR | os.O_APPEND | getattr(os, "O_NONBLOCK", 0)
    try:
        _named_file(path)
    except FileNotFoundError:
        flags |= os.O_CREAT | os.O_EXCL
    return flags


def with_log(home, launch):
    # Non-filesystem storage adapters supply their own stream. Never turn
    # such an object into a local name or grant it a writable host descriptor.
    if not _is_windows() and not isinstance(home, (str, os.PathLike)):
        with (home / "control.log").open("rb") as stream:
            return launch(stream)
    home = _absolute(home)
    def open_log(_meta):
        path = home / "control.log"
        file = _OriginalFile(path)
        try:
            file.open(_log_flags(path))
            _verify_fd(file)
            return file
        except BaseException as error:
            if not _is_windows():
                if file.state == "OPEN":
                    file.close()
                raise ControlPrivacyError() from None
            file.error = error
            _hold(error, file)
    file = _in_log_home(home, open_log)
    if not _is_windows():
        try:
            return launch(file)
        finally:
            file.close()
    try:
        result = launch(file)
    except BaseException as error:
        # The existing platform-specific spawn error and action remain exact.
        # No descriptor cleanup follows an uncertain original constructor.
        retain_operation(error, file)
        _FENCED.add(os.fspath(home).casefold())
        raise
    try:
        file.close()
    except BaseException as error:
        _FENCED.add(os.fspath(home).casefold())
        _hold(error, file)
    return result


@contextmanager
def _log_file(path, flags):
    file = _OriginalFile(path)
    file.open(flags | getattr(os, "O_NONBLOCK", 0))
    try:
        yield file
    except BaseException as error:
        if _is_windows():
            _hold(error, file)
        file.close()
        raise
    file.close()


def _archive_identity(path, header, expected_bytes):
    """Never replace an unrelated file, including a different log's archive."""
    try:
        _named_file(path)
    except FileNotFoundError:
        return None
    with _log_file(path, os.O_RDONLY) as previous:
        identity = _verify_fd(previous)["identity"]
        size = os.fstat(previous.fd).st_size - len(header)
        if (not 0 < size <= _LOG_BYTES
                or (expected_bytes is not None and size != expected_bytes)
                or os.read(previous.fd, len(header)) != header):
            raise ControlPrivacyError()
        return identity, size


def _rotate_log(file, identity):
    # Preserve the live inode, including the Windows no-delete share. Stage
    # only the newest window even if an old installation left a huge log.
    before = _fingerprint(file)
    name = file.path.name
    header = f"# comsol-mcp {name} v1 {before[0]}:{before[1]}\n".encode("ascii")
    archive = file.path.with_name(name + ".1")
    # Tracebacks can roll early to keep the next record together.
    prior_size = None if name == "control-errors.log" else _LOG_BYTES
    old = _archive_identity(archive, header, prior_size)
    length = min(before[2], _LOG_BYTES)
    temporary = file.path.with_name(name + ".1.tmp")
    with _log_file(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL) as stage:
        staged = _verify_fd(stage)["identity"]
        if os.write(stage.fd, header) != len(header):
            raise ControlPrivacyError()
        os.lseek(file.fd, before[2] - length, os.SEEK_SET)
        remaining = length
        while remaining:
            block = os.read(file.fd, min(_LOG_BLOCK, remaining))
            if not block or os.write(stage.fd, block) != len(block):
                raise ControlPrivacyError()
            remaining -= len(block)
        os.fsync(stage.fd)
        _verify_fd(stage, expected_identity=staged)
    # An older daemon might still append without our lock. Check before
    # replacing the previous generation, then again before truncating.
    _verify_fd(file, expected_identity=identity)
    if (_fingerprint(file) != before or _archive_identity(temporary, header, length) != (staged, length)
            or _archive_identity(archive, header, prior_size) != old):
        raise ControlPrivacyError()
    os.replace(temporary, archive)
    if not _is_windows():
        directory = os.open(archive.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    if _archive_identity(archive, header, length) != (staged, length):
        raise ControlPrivacyError()
    _verify_fd(file, expected_identity=identity)
    if _fingerprint(file) != before:
        raise ControlPrivacyError()
    os.ftruncate(file.fd, 0)


@contextmanager
def _locked_log(file):
    # Concurrent starters share this same, never-renamed file. Serialize the
    # size decision, archive publication and append across processes.
    if _is_windows():
        import msvcrt
        os.lseek(file.fd, 0, os.SEEK_SET)
        lock = lambda: msvcrt.locking(file.fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        lock = lambda: fcntl.flock(file.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # Allow a short-lived contender to finish. Never wait indefinitely on
    # another process or repeat any part of an entered write.
    for attempt in range(11):
        try:
            lock()
            break
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN) or attempt == 10:
                raise
            time.sleep(0.01)
    if _is_windows():
        yield
        # As in the other Windows control operations, never issue further
        # native calls on an uncertain owner. The reader then only drains.
        os.lseek(file.fd, 0, os.SEEK_SET)
        msvcrt.locking(file.fd, msvcrt.LK_UNLCK, 1)
    else:
        try:
            yield
        finally:
            fcntl.flock(file.fd, fcntl.LOCK_UN)


def _append_log(file, block):
    with _locked_log(file):
        _write_locked_log(file, block)


def _write_locked_log(file, block):
    identity = _verify_fd(file)["identity"]
    available = _LOG_BYTES - os.fstat(file.fd).st_size
    if available < 0 or (file.path.name == "control-errors.log" and available < len(block)):
        _rotate_log(file, identity)
        available = _LOG_BYTES
    while block:
        if not available:
            _rotate_log(file, identity)
            available = _LOG_BYTES
        count = min(len(block), available)
        os.lseek(file.fd, 0, os.SEEK_END)
        if os.write(file.fd, block[:count]) != count:
            raise ControlPrivacyError()
        block = block[count:]
        available -= count


def _trace_blocks(lines):
    # Never join an entire traceback or encode a giant exception message in
    # one allocation. Keep UTF-8 characters intact at rotation boundaries.
    limit = min(_LOG_BLOCK, _LOG_BYTES)
    step = max(1, limit // 6)  # A lone surrogate needs six ASCII bytes when escaped.
    block = bytearray()
    for line in lines:
        for start in range(0, len(line), step):
            part = line[start:start + step].encode("utf-8", "backslashreplace")
            if block and len(block) + len(part) > limit:
                yield block
                block = bytearray()
            block.extend(part)
    if block:
        yield block


def write_error_log(home, lines):
    """Serialize one original exception chain. Let its caller classify any I/O fault."""
    home = _absolute(home)
    path = home / "control-errors.log"

    def append(_meta):
        with _log_file(path, _log_flags(path)) as file:
            _verify_fd(file)
            with _locked_log(file):
                for block in _trace_blocks(lines):
                    _write_locked_log(file, block)

    # Listener threads may race on first creation as well as on later writes.
    with _ERROR_LOG_LOCK:
        _in_log_home(home, append)


def _drain_log(home):
    """A failed sink must still drain stdout/stderr, without replay or fallback."""
    if _is_windows():
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)
        msvcrt.setmode(1, os.O_BINARY)
    file = _OriginalFile(home / "control.log")
    file.fd, file.state = 1, "OPEN"
    failed = False
    block = b""  # Bound a pre-existing oversize log even for a quiet daemon.
    while True:
        if not failed:
            try:
                if block or os.fstat(file.fd).st_size > _LOG_BYTES:
                    _in_log_home(home, lambda _: _append_log(file, block))
            except Exception:
                failed = True
        block = os.read(0, _LOG_BLOCK)
        if not block:
            return int(failed)


def publish_endpoint(home, endpoint):
    """Validate an empty exclusive temp before writing any secret bytes."""
    home = _absolute(home)
    payload = json.dumps(endpoint).encode("utf-8")
    if not 0 < len(payload) <= _LIMIT:
        raise ControlPrivacyError()
    def publish(_meta):
        temporary = home / "control.json.tmp"
        target = home / "control.json"
        file = _OriginalFile(temporary)
        try:
            try:
                _named_file(target)
            except FileNotFoundError:
                previous = None
            else:
                # A restart may replace its old endpoint, but never blindly
                # overwrite a reparse, hardlink or independently unsafe file.
                previous_raw, previous_admission = _file_read(target)
                previous = (previous_raw, previous_admission["identity"])
            file.open(os.O_RDWR | os.O_CREAT | os.O_EXCL)
            admission = _verify_fd(file)
            if os.fstat(file.fd).st_size != 0:
                raise ControlPrivacyError()
            if os.write(file.fd, payload) != len(payload):
                raise ControlPrivacyError()
            os.fsync(file.fd)
            os.lseek(file.fd, 0, os.SEEK_SET)
            if _read_bytes(file) != payload:
                raise ControlPrivacyError()
            _verify_fd(file, expected_identity=admission["identity"])
            file.close()  # The original CRT fd must release its no-delete share.
            if previous is None:
                try:
                    target.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise ControlPrivacyError()
            else:
                current_raw, current_admission = _file_read(target)
                if (current_raw, current_admission["identity"]) != previous:
                    raise ControlPrivacyError()
            # Parents remain SDK-pinned; their verified DACL admits only trusted
            # writers. Singleton publication is not a hostile same-UID sandbox.
            temporary.replace(target)
            raw, final = _file_read(target)
            if raw != payload or final["identity"] != admission["identity"]:
                raise ControlPrivacyError()
        except BaseException as error:
            file.error = error
            _hold(error, file)
    return _within_home(home, publish)


if __name__ == "__main__":
    raise SystemExit(_drain_log(_absolute(sys.argv[1])))
