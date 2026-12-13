"""Private, loopback-only COMSOL Server process ownership adapters.

The daemon keeps these handles in memory and the lifecycle store keeps only a
schema-checked process identity. A persisted PID is never sufficient to start,
stop, or adopt a Server after the original Popen handle has been lost.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import ntpath
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Iterable, Mapping

from ._platform_process import process_identity
from ._platform_win_fs import private_mkdir
from ._process_diagnostics import write_startup_diagnostic
from ._windows_system import windows_system_executable
from ._session_context import (
    CanonicalSocket,
    OwnedServerProcessIdentity,
    SessionRuntimeConfig,
    session_state_directory,
)


class OwnedServerError(RuntimeError):
    """A Server lifecycle action could not be proven safe or complete."""

    def __init__(self, message: str, *, handle: "ManagedServerHandle | None" = None,
                 uncertain: bool = False, diagnostic_persistence_failed: bool = False,
                 startup_exception_type: str | None = None, startup_errno: int | None = None,
                 startup_winerror: int | None = None):
        super().__init__(message)
        self.handle = handle
        self.uncertain = uncertain
        self.diagnostic_persistence_failed = diagnostic_persistence_failed
        self.startup_exception_type = startup_exception_type
        self.startup_errno = startup_errno
        self.startup_winerror = startup_winerror


def _safe_exception_type(exception: BaseException) -> str:
    name = type(exception).__name__
    if (not name or not (name[0].isascii() and (name[0].isalpha() or name[0] == "_"))
            or not all(char.isascii() and (char.isalnum() or char == "_") for char in name[1:])
            or len(name) > 128):
        return "UnclassifiedError"
    return name


def _safe_error_code(exception: BaseException, attribute: str) -> int | None:
    try:
        value = getattr(exception, attribute, None)
    except Exception:
        return None
    if type(value) is int and -(2**31) <= value < 2**32:
        return value
    return None


class _StartupObservationError(OwnedServerError):
    """Startup observation persistence failed after a child was created."""


@dataclass(frozen=True)
class ServerDirectories:
    root: Path
    private_installation: Path
    runtime: Path
    preferences: Path
    temporary: Path
    recovery: Path
    logs: Path
    port_file: Path
    log_file: Path


def _server_directories(root: Path) -> ServerDirectories:
    return ServerDirectories(
        root=root,
        private_installation=root / "installation",
        runtime=root / "runtime",
        preferences=root / "preferences",
        temporary=root / "tmp",
        recovery=root / "recovery",
        logs=root / "logs",
        port_file=root / "runtime" / "server.port",
        log_file=root / "logs" / "mphserver.log",
    )


@dataclass
class ManagedServerHandle:
    """Exact in-memory Popen plus independently verified Server endpoint."""

    process: Any
    runtime_id: str
    executable: str
    directories: ServerDirectories
    endpoint: CanonicalSocket | None = None
    process_identity: OwnedServerProcessIdentity | None = None
    start_epoch_ms: int | None = None
    log_handle: Any = None
    retired: bool = False
    suspended_launch_recovery: Any = None
    network_intent: Any = None
    expected_endpoint: CanonicalSocket | None = None
    launch_argv: tuple[str, ...] = ()


ListenerRow = tuple[int, CanonicalSocket]
ProcessIdentityReader = Callable[[int], Mapping[str, Any]]
ListenerReader = Callable[[int], Iterable[ListenerRow]]


def _safe_directory(path: Path, *, parents: bool = True) -> Path:
    if path.is_symlink():
        raise OwnedServerError("owned Server state path cannot be a symlink")
    private_mkdir(path, parents=parents, exist_ok=True)
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise OwnedServerError("owned Server state path is not a directory")
    if os.name != "nt":
        # Windows os.chmod only toggles the read-only attribute, so it cannot
        # restrict this directory the way 0o700 does on POSIX. The Windows
        # create mode 0o750 keeps an inheritable DACL that the package ACL
        # verifier accepts.
        try:
            os.chmod(resolved, 0o700)
        except OSError as exc:
            raise OwnedServerError("owned Server state permissions could not be restricted") from exc
    return resolved


def create_server_directories(runtime: SessionRuntimeConfig, project_id: str,
                              session_id: str) -> ServerDirectories:
    """Create a fresh private state root below the already trusted session root."""
    session_root = session_state_directory(runtime.session_state_root, project_id, session_id)
    _safe_directory(session_root)
    root = session_root / "owned-server"
    if root.exists() or root.is_symlink():
        raise OwnedServerError("owned Server state already exists; refusing an implicit restart")
    private_mkdir(root)
    directories = _server_directories(root)
    for path in (
        directories.private_installation, directories.runtime,
        directories.preferences, directories.temporary,
        directories.recovery, directories.logs,
    ):
        _safe_directory(path, parents=False)
    return directories


def owned_server_preferences_directory(
    runtime: SessionRuntimeConfig,
    project_id: str,
    session_id: str,
    process_identity: OwnedServerProcessIdentity,
    *,
    platform_name: str | None = None,
    server_handle: ManagedServerHandle | None = None,
    process_factory: Any = None,
) -> Path:
    """Resolve the existing preference directory for this exact owned Server.

    The Server's ``-login auto`` credentials are stored in its preference
    tree.  A Worker attaching to that Server must use the same private tree
    when it connects without explicit credentials.  This helper only verifies
    the already-created session/Server paths; it never creates or copies
    preferences and never reads the login file.
    """
    if not isinstance(runtime, SessionRuntimeConfig):
        raise OwnedServerError("owned Server runtime identity is unavailable")
    if not isinstance(process_identity, OwnedServerProcessIdentity):
        raise OwnedServerError("exact owned Server process identity is unavailable")
    try:
        session_root = session_state_directory(
            runtime.session_state_root, project_id, session_id,
        )
        owned_root = session_root / "owned-server"
        preferences = owned_root / "preferences"
        if (owned_root.is_symlink() or not owned_root.is_dir()
                or preferences.is_symlink() or not preferences.is_dir()):
            raise OwnedServerError("owned Server preference directory is missing or aliased")
        session_root_real = session_root.resolve(strict=True)
        owned_root_real = owned_root.resolve(strict=True)
        preferences_real = preferences.resolve(strict=True)
        if (owned_root_real.parent != session_root_real
                or preferences_real.parent != owned_root_real):
            raise OwnedServerError("owned Server preference directory escapes its session scope")

        directories = _server_directories(owned_root_real)
        command = build_server_command(
            directories, platform_name=platform_name or sys.platform,
            validate_launcher=False, server_np=process_identity.server_np,
            process_factory=process_factory,
        )
        expected_executable = Path(command[0]).resolve(strict=True)
        observed_executable = Path(process_identity.executable).resolve(strict=True)
        if observed_executable != expected_executable:
            raise OwnedServerError("owned Server process belongs to a different session or runtime path")
        selected_platform = platform_name or sys.platform
        if selected_platform in {"win32", "nt", "windows"}:
            if _t037_network_intent(process_factory) is not None:
                from ._windows_t037 import _native_g2_session_launch_owner

                owner = (_native_g2_session_launch_owner(server_handle.process)
                         if isinstance(server_handle, ManagedServerHandle) else None)
                manifest = getattr(getattr(process_factory, "profile", None), "prepared_launch", None)
                rows = ([row for row in manifest.vendor_files if row.get("role") == "server_image"]
                        if manifest is not None else [])
                argv_digest = hashlib.sha256(json.dumps(
                    command, ensure_ascii=False, separators=(",", ":"),
                ).encode("utf-8")).hexdigest()
                if (owner is None or server_handle.retired or owner.role != "server"
                        or owner.session_factory is not process_factory
                        or process_factory.session_id != session_id
                        or owner.process._owner is not server_handle
                        or server_handle.process_identity != process_identity
                        or server_handle.runtime_id != runtime.runtime_id
                        or process_identity.runtime_id != runtime.runtime_id
                        or server_handle.directories != directories
                        or owner.pid != process_identity.pid
                        or server_handle.start_epoch_ms != process_identity.start_epoch_ms
                        or process_identity.birth != f"start_epoch_ms:{process_identity.start_epoch_ms}"
                        or owner.birth_filetime_100ns // 10000 - 11644473600000 != process_identity.start_epoch_ms
                        or tuple(command) != owner.argv or tuple(command) != server_handle.launch_argv
                        or argv_digest != owner.argv_sha256 or argv_digest != process_identity.launch_argv_sha256
                        or ntpath.normcase(owner.image_path) != ntpath.normcase(str(command[0]))
                        or ntpath.normcase(server_handle.executable) != ntpath.normcase(str(command[0]))
                        or len(rows) != 1 or rows[0].get("target") != manifest.server_image
                        or rows[0].get("source_sha256") != owner.profile.server_image_sha256
                        or rows[0].get("target_sha256") != owner.profile.server_image_sha256
                        or owner.image_sha256 != owner.profile.server_image_sha256
                        or process_identity.executable_sha256 != owner.image_sha256
                        or _sha256(expected_executable) != owner.image_sha256):
                    raise OwnedServerError("prepared T037 Server owner, manifest, image or argv does not match")
                birth, exited = owner.api.process_times(owner.process_handle)
                if (birth != owner.birth_filetime_100ns or exited is not None
                        or owner.process.poll() is not None):
                    raise OwnedServerError("prepared T037 Server original handle is not live")
                return preferences_real
            runtime_executable = (
                Path(runtime.installation_root).resolve(strict=True)
                / "bin" / "win64" / "comsolmphserver.exe"
            ).resolve(strict=True)
            if expected_executable != runtime_executable:
                try:
                    expected_copy = (owned_root / "installation" / "bin" / "win64"
                                     / "comsolmphserver.exe").resolve(strict=True)
                    copy_info = expected_copy.lstat()
                    source_info = runtime_executable.lstat()
                    if (expected_executable != expected_copy or not expected_copy.is_file()
                            or expected_copy.is_symlink() or source_info.st_nlink != 1
                            or copy_info.st_nlink != 1
                            or getattr(copy_info, "st_file_attributes", 0) & 0x400
                            or getattr(source_info, "st_file_attributes", 0) & 0x400
                            or _sha256(expected_copy) != _sha256(runtime_executable)):
                        raise OwnedServerError("owned Server regular copy differs from the bound runtime installation image")
                except OwnedServerError:
                    raise
                except Exception as exc:
                    raise OwnedServerError("owned Server regular copy could not be bound to the original runtime installation") from exc
        return preferences_real
    except OwnedServerError:
        raise
    except Exception as exc:
        raise OwnedServerError("owned Server preference binding could not be verified") from exc


_WINDOWS_PRIVILEGE_NOT_HELD = 1314
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_private_tree_link(info: os.stat_result) -> bool:
    """True for a symlink or an NTFS junction/reparse point."""
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT))


def _remove_link_or_junction(path: Path) -> None:
    """Drop a link entry itself and never the tree its target points at.

    ``rmdir`` goes first because Windows removes a junction or a directory
    symlink that way, while POSIX reports ``ENOTDIR`` for the same path and the
    ``unlink`` below takes over. Neither call can walk through the alias.
    """
    try:
        os.rmdir(path)
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass


def _drop_private_tree_alias(path: Path) -> bool:
    """Remove ``path`` when it is a link, junction or non-directory entry.

    Returns True when the caller must not descend into ``path``, including when
    the entry is already gone or cannot be inspected. The check uses ``lstat``,
    so an alias that leaves the private view is dropped as a single entry.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return True
    if _is_private_tree_link(info):
        _remove_link_or_junction(path)
        return True
    if not stat.S_ISDIR(info.st_mode):
        try:
            os.unlink(path)
        except OSError:
            pass
        return True
    return False


def _private_tree_entries(path: Path) -> list[os.DirEntry] | None:
    """Enumerate ``path`` only while it is an ordinary directory in the view.

    Returns None whenever the caller must not descend. Windows has neither
    ``O_NOFOLLOW`` nor ``O_DIRECTORY``, so the reparse-point check in
    ``_drop_private_tree_alias`` stays the guard and the enumeration is done by
    path. Only the Windows teardown uses this any more; the POSIX teardown walks
    pinned descriptors instead, because a path named again can be redirected.
    """
    if _drop_private_tree_alias(path):
        return None
    try:
        with os.scandir(path) as scan:
            return list(scan)
    except OSError:
        return None


def _drop_private_tree_entry(parent_fd: int, name: str) -> bool:
    """Drop ``name`` inside ``parent_fd`` unless it is a plain subdirectory.

    Returns True when the caller must not descend into the entry, including when
    it has already disappeared. The entry is classified and removed relative to
    ``parent_fd``, the descriptor of the directory that actually holds it, so a
    rename of one of its ancestors cannot move the removal somewhere else.
    """
    try:
        info = os.lstat(name, dir_fd=parent_fd)
    except OSError:
        return True
    if not _is_private_tree_link(info) and stat.S_ISDIR(info.st_mode):
        return False
    try:
        os.unlink(name, dir_fd=parent_fd)
    except OSError:
        pass
    return True


def _remove_private_tree_contents(parent_fd: int) -> None:
    """Remove everything inside the already pinned directory ``parent_fd``.

    Each subdirectory is opened with ``O_NOFOLLOW`` from its parent descriptor
    and walked from that descriptor, mirroring ``shutil._rmtree_safe_fd``: one
    descriptor stays open per depth level and every later ``lstat``, ``unlink``
    and ``rmdir`` names its entry relative to a descriptor this call already
    holds. A subdirectory replaced by a link after it was inspected fails the
    ``O_NOFOLLOW`` open and is then dropped as an entry instead of being walked.
    """
    try:
        with os.scandir(parent_fd) as scan:
            names = [entry.name for entry in scan]
    except OSError:
        return
    for name in names:
        if _drop_private_tree_entry(parent_fd, name):
            continue
        try:
            child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=parent_fd)
        except OSError:
            _drop_private_tree_entry(parent_fd, name)
            continue
        try:
            _remove_private_tree_contents(child_fd)
        finally:
            try:
                os.close(child_fd)
            except OSError:
                pass
        # The entry may have been swapped for an alias while it was walked;
        # rmdir below cannot follow such an alias, so drop it as an entry first.
        if _drop_private_tree_entry(parent_fd, name):
            continue
        try:
            os.rmdir(name, dir_fd=parent_fd)
        except OSError:
            pass


def _remove_private_tree_by_path(root: Path) -> None:
    """Remove a private view bottom-up by path, the Windows-only teardown.

    Windows reports an NTFS junction with ``S_IFDIR`` and gives no ``O_NOFOLLOW``
    or ``O_DIRECTORY``, so the only available guard is to re-inspect every
    directory with ``lstat`` before it is enumerated and to drop every link or
    junction as a single entry whose target is left untouched.
    """
    stack: list[tuple[Path, bool]] = [(root, False)]
    while stack:
        current, children_done = stack.pop()
        if children_done:
            try:
                os.rmdir(current)
            except OSError:
                pass
            continue
        entries = _private_tree_entries(current)
        if entries is None:
            continue
        stack.append((current, True))
        for entry in entries:
            stack.append((current / entry.name, False))


def _remove_private_tree(root: Path) -> None:
    """Remove a private view bottom-up, never following a link out of it.

    ``shutil.rmtree`` is unsafe for these views. On Windows an NTFS junction is
    reported by ``lstat`` as an ordinary directory, so its walk descends through
    a junction inside the private view and deletes files inside the inspected
    COMSOL installation, and a root that is itself an alias is walked the same
    way. Naming each entry again by path is unsafe for the same reason: if an
    ancestor already enumerated is renamed away and replaced by a link to an
    outside tree, a later ``lstat`` or ``open`` of ``ancestor/child`` resolves
    through that link and deletes inside the outside tree. The POSIX teardown
    therefore pins one descriptor per depth level and resolves every entry with
    ``dir_fd``, so nothing is re-resolved through a path that changed underneath
    it. The root itself is opened with ``O_NOFOLLOW`` and removed only while the
    path still names the very object that was opened.
    """
    if _drop_private_tree_alias(root):
        return
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        _remove_private_tree_by_path(root)
        return
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        # The root became an alias or vanished while it was being opened.
        _drop_private_tree_alias(root)
        return
    try:
        opened = os.fstat(root_fd)
        _remove_private_tree_contents(root_fd)
    finally:
        try:
            os.close(root_fd)
        except OSError:
            pass
    # Leave a replacement alone: a different object now standing at ``root``
    # belongs to someone else, and its target is never this call's view.
    try:
        current = os.lstat(root)
    except OSError:
        return
    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
        return
    try:
        os.rmdir(root)
    except OSError:
        pass


def _private_directory_link(destination: Path, origin: Path) -> None:
    """Alias a source directory inside the private installation view.

    ``symlink_to`` stays first so existing behaviour is unchanged. A Medium
    integrity Windows token has no ``SeCreateSymbolicLinkPrivilege``, so
    ``symlink_to`` fails there with ``WinError 1314``; an NTFS junction needs no
    special privilege, and a regular directory copy remains as the last resort.
    """
    try:
        destination.symlink_to(origin, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) != _WINDOWS_PRIVILEGE_NOT_HELD:
            raise
        try:
            import _winapi

            # CreateJunction(src_path, dst_path) links dst_path -> src_path.
            _winapi.CreateJunction(str(origin), str(destination))
        except OSError:
            shutil.copytree(origin, destination, dirs_exist_ok=True)


def prepare_private_loopback_installation(source_root: Path, private_root: Path, *,
                                          platform_name: str | None = None) -> dict[str, Any]:
    """Build an isolated installation view and bind its private WebBridge XML to loopback.

    macOS root files are linked; the launcher, regular bin files and mutable
    ``bin/servers`` tree are copied. Other platforms retain root-file copies.
    """
    selected_platform = platform_name or sys.platform
    source = Path(source_root).resolve(strict=True)
    target = Path(private_root)
    if not source.is_dir() or not (source / "bin").is_dir():
        raise OwnedServerError("inspected COMSOL installation has no bin directory")
    target_preexisting = target.exists()
    if target.is_symlink():
        raise OwnedServerError("private COMSOL installation root cannot be a symlink")
    if target_preexisting and (not target.is_dir() or any(target.iterdir())):
        raise OwnedServerError("private COMSOL installation root must be a fresh empty directory")
    if target == source or target.is_relative_to(source):
        raise OwnedServerError("private COMSOL installation cannot be inside the inspected source tree")
    source_xml = source / "bin" / "servers" / "webbridge" / "conf" / "server.xml"
    if not source_xml.is_file() or source_xml.is_symlink():
        raise OwnedServerError("installed WebBridge server.xml is missing or aliased")
    source_digest_before = _sha256(source_xml)
    private_mkdir(target, parents=True, exist_ok=target_preexisting)
    try:
        for entry in source.iterdir():
            if entry.name == "bin":
                continue
            destination = target / entry.name
            if entry.is_dir() and not entry.is_symlink():
                _private_directory_link(destination, entry)
            elif entry.is_symlink():
                resolved_origin = entry.resolve(strict=True)
                if resolved_origin.is_dir():
                    _private_directory_link(destination, resolved_origin)
                else:
                    destination.symlink_to(resolved_origin)
            elif entry.is_file():
                if selected_platform in {"darwin", "mac", "macos"}:
                    destination.symlink_to(entry)
                else:
                    shutil.copy2(entry, destination)
            else:
                raise OwnedServerError(f"unsupported COMSOL installation root entry: {entry.name}")

        private_bin = target / "bin"
        private_mkdir(private_bin)
        for entry in (source / "bin").iterdir():
            destination = private_bin / entry.name
            if entry.name == "servers":
                shutil.copytree(entry, destination, symlinks=True)
            elif entry.is_dir() and not entry.is_symlink():
                _private_directory_link(destination, entry)
            elif entry.is_symlink():
                resolved_origin = entry.resolve(strict=True)
                if resolved_origin.is_dir():
                    _private_directory_link(destination, resolved_origin)
                else:
                    destination.symlink_to(resolved_origin)
            else:
                shutil.copy2(entry, destination)

        private_xml = private_bin / "servers" / "webbridge" / "conf" / "server.xml"
        tree = ET.parse(private_xml)
        connectors = tree.findall(".//Connector")
        if len(connectors) != 1:
            raise OwnedServerError(
                f"expected exactly one WebBridge Connector, found {len(connectors)}",
            )
        connectors[0].set("address", "127.0.0.1")
        tree.write(private_xml, encoding="UTF-8", xml_declaration=True)
        reparsed = ET.parse(private_xml)
        verified = reparsed.findall(".//Connector")
        if len(verified) != 1 or verified[0].get("address") != "127.0.0.1":
            raise OwnedServerError("private WebBridge Connector failed loopback readback")
        source_digest_after = _sha256(source_xml)
        if source_digest_after != source_digest_before:
            raise OwnedServerError("inspected installation server.xml changed during shadow preparation")
        return {
            "installed_server_config_sha256_before": source_digest_before,
            "installed_server_config_sha256_after": source_digest_after,
            "private_server_config_sha256": _sha256(private_xml),
            "private_connector_address": "127.0.0.1",
            "install_tree_mutated": False,
        }
    except BaseException:
        # The target belongs to this invocation and has not been exposed to a
        # launched process. Remove only its newly created private files, and
        # never descend through a junction that points back at the source tree.
        _remove_private_tree(target)
        raise


def prepare_prepared_t037_installation(source_root: Path, private_root: Path, manifest: Any) -> dict[str, Any]:
    """Copy only the installer-pinned finite vendor inventory as regular files."""
    from ._windows_t037_launch_inputs import verify_regular_directory, verify_regular_file
    from . import _windows_worker_bootstrap as prepared
    if (type(manifest) is not prepared.PreparedLaunchManifest
            or manifest._seal is not prepared._MANIFEST_SEAL):
        raise OwnedServerError("prepared T037 view requires the exact loaded protected installer manifest")
    VENDOR_PREFIX = prepared.VENDOR_PREFIX
    source = Path(source_root)
    target = Path(private_root)
    try:
        verify_regular_directory(source)
        verify_regular_directory(target)
    except Exception as exc:
        raise OwnedServerError("prepared T037 roots must be ordinary non-reparse directories") from exc
    if (not source.is_absolute() or not target.is_absolute() or any(target.iterdir())):
        raise OwnedServerError("prepared T037 Server roots must be the exact original source and a fresh private view")
    if os.path.normcase(os.path.normpath(os.fspath(source))) != os.path.normcase(manifest.vendor_source_root):
        raise OwnedServerError("prepared T037 Server source root differs from the protected installer manifest")
    copied = []
    try:
        for row in manifest.vendor_files:
            source_path = Path(row["source_path"])
            prepared_path = Path(manifest.installation_prefix, *row["target"].split("/"))
            if (os.path.normcase(os.path.normpath(os.fspath(source_path))) != os.path.normcase(
                    os.path.normpath(os.fspath(source / Path(*row["source"].split("/")))))):
                raise OwnedServerError("prepared vendor origin path differs from the original COMSOL runtime")
            verify_regular_file(source_path, size=row["source_size"], sha256=row["source_sha256"])
            verify_regular_file(prepared_path, size=row["target_size"], sha256=row["target_sha256"])
            if not row["target"].casefold().startswith(VENDOR_PREFIX.casefold()):
                raise OwnedServerError("prepared vendor target escaped the fixed regular-copy view")
            relative = row["target"][len(VENDOR_PREFIX):]
            destination = target.joinpath(*relative.split("/"))
            directory = destination.parent
            missing = []
            cursor = directory
            while cursor != target:
                try:
                    info = cursor.lstat()
                except FileNotFoundError:
                    missing.append(cursor)
                    cursor = cursor.parent
                    continue
                if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & 0x400):
                    raise OwnedServerError("prepared private vendor parent is not an ordinary directory")
                break
            for item in reversed(missing):
                private_mkdir(item)
                verify_regular_directory(item)
            try:
                destination.lstat()
            except FileNotFoundError:
                pass
            else:
                raise OwnedServerError("prepared private vendor file collided with a prior path")
            with prepared_path.open("rb") as source_stream, destination.open("xb") as target_stream:
                shutil.copyfileobj(source_stream, target_stream, length=1024 * 1024)
            verify_regular_file(destination, size=row["target_size"], sha256=row["target_sha256"])
            copied.append(relative)
        expected = {row["target"][len(VENDOR_PREFIX):] for row in manifest.vendor_files}
        expected_dirs = {""}
        for relative in expected:
            parts = relative.split("/")[:-1]
            expected_dirs.update("/".join(parts[:index]) for index in range(1, len(parts) + 1))
        actual_files, actual_dirs = set(), {""}
        pending = [target]
        while pending:
            parent = pending.pop()
            with os.scandir(parent) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    info = path.lstat()
                    if (stat.S_ISLNK(info.st_mode)
                            or getattr(info, "st_file_attributes", 0) & 0x400):
                        raise OwnedServerError("prepared private vendor view contains a symlink or reparse point")
                    relative = path.relative_to(target).as_posix()
                    if stat.S_ISDIR(info.st_mode):
                        actual_dirs.add(relative)
                        verify_regular_directory(path)
                        pending.append(path)
                    elif stat.S_ISREG(info.st_mode):
                        actual_files.add(relative)
                    else:
                        raise OwnedServerError("prepared private vendor view contains a non-regular object")
        if (actual_files != expected or actual_dirs != expected_dirs
                or len(copied) != len(expected)):
            raise OwnedServerError("prepared private vendor view differs from its complete finite inventory")
        server_config = next(row for row in manifest.vendor_files if row["role"] == "server_config")
        return {"source_root": str(source), "private_root": str(target),
                "vendor_file_count": len(copied), "vendor_targets_sha256": hashlib.sha256(
                    json.dumps(sorted(copied), separators=(",", ":")).encode()).hexdigest(),
                "private_server_config_sha256": server_config["target_sha256"],
                "install_tree_mutated": False, "view_kind": "FINITE_REGULAR_COPIES"}
    except BaseException:
        _remove_private_tree(target)
        raise


def _sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


_MAX_OWNED_SERVER_NP = 64


def _validate_server_np(server_np: int | None) -> int | None:
    if server_np is None:
        return None
    if type(server_np) is not int or not 1 <= server_np <= _MAX_OWNED_SERVER_NP:
        raise OwnedServerError(f"owned Server server_np must be an integer in [1, {_MAX_OWNED_SERVER_NP}] or null")
    return server_np


def _t037_network_intent(process_factory):
    """Only the exact in-process T037 factory can supply fixed listener data."""
    from ._windows_t037 import T037SessionProcessFactory
    if type(process_factory) is T037SessionProcessFactory:
        return T037SessionProcessFactory.network_intent.fget(process_factory)
    if isinstance(process_factory, T037SessionProcessFactory):
        raise OwnedServerError("fixed listener factory subclasses/proxies are not accepted")
    return None


def build_server_command(directories: ServerDirectories, *, platform_name: str | None = None,
                         validate_launcher: bool = True, server_np: int | None = None,
                         process_factory: Any = None) -> list[str]:
    intent = _t037_network_intent(process_factory)
    selected = platform_name or sys.platform
    root = directories.private_installation
    if selected in {"darwin", "mac", "macos"}:
        launcher = root / "bin" / "comsol"
        prefix = [str(launcher), "mphserver"]
    elif selected in {"win32", "nt", "windows"}:
        manifest = getattr(getattr(process_factory, "profile", None), "prepared_launch", None)
        if intent is not None:
            from . import _windows_worker_bootstrap as prepared
            if (type(manifest) is not prepared.PreparedLaunchManifest
                    or manifest._seal is not prepared._MANIFEST_SEAL
                    or not manifest.server_image.startswith(prepared.VENDOR_PREFIX)):
                raise OwnedServerError("T037 Server requires the exact original protected vendor image")
            launcher_text = ntpath.join(manifest.installation_prefix, *manifest.server_image.split("/"))
            if ntpath.commonpath((ntpath.normcase(launcher_text),
                                  ntpath.normcase(manifest.prepared_vendor_root))) != ntpath.normcase(
                                      manifest.prepared_vendor_root):
                raise OwnedServerError("T037 Server image escaped the original protected vendor root")
            launcher = Path(launcher_text)
        else:
            launcher = root / "bin" / "win64" / "comsolmphserver.exe"
        prefix = [str(launcher)]
    else:
        raise OwnedServerError("owned COMSOL Server launcher is not verified for this platform")
    if validate_launcher and not launcher.is_file():
        raise OwnedServerError("private COMSOL Server launcher is missing")
    selected_np = _validate_server_np(server_np)
    np_arguments = ["-np", str(selected_np)] if selected_np is not None else []
    return [
        *prefix, *np_arguments,
        "-port", str(intent.server_listen_port if intent is not None else 0), "-portfile", str(directories.port_file),
        "-prefsdir", str(directories.preferences), "-tmpdir", str(directories.temporary),
        "-recoverydir", str(directories.recovery), "-login", "auto", "-silent", "-multi", "on",
    ]


_WINDOWS_MAX_PATH_UNITS_WITH_NUL = 260
_WINDOWS_MAX_COMMAND_LINE_UNITS_WITH_NUL = 32767


def _utf16_units_with_nul(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2 + 1


_WINDOWS_LONG_PATHS_REGISTRY_KEY = r"SYSTEM\CurrentControlSet\Control\FileSystem"
_WINDOWS_LONG_PATHS_REGISTRY_VALUE = "LongPathsEnabled"

# COMSOL generates an OSGi/Equinox subtree inside ``-prefsdir`` that none of the
# inspected paths above covers. This is the deepest generated file observed on
# COMSOL 6.4 build 293 (6.3 build 290 differs only in the bundle version and the
# DLL build), measured as 274 UTF-16 units including NUL from an 11-character
# installation root. The tail below is joined to ``preferences`` with a Windows
# separator, so the count is the same on any host that runs this Windows guard.
_WINDOWS_OSGI_PREFERENCES_TAIL = (
    "configuration\\comsol\\org.eclipse.equinox.launcher"
    "\\org.eclipse.equinox.launcher.win32.win32.x86_64_1.2.1300.v20250331-1702"
    "\\eclipse_11911.dll"
)


def _windows_long_paths_enabled() -> bool | None:
    """Read LongPathsEnabled, or return None when it cannot be observed."""
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            _WINDOWS_LONG_PATHS_REGISTRY_KEY) as key:
            value, _value_type = winreg.QueryValueEx(key, _WINDOWS_LONG_PATHS_REGISTRY_VALUE)
    except OSError:
        return None
    return value == 1


def windows_owned_server_path_budget(session_state_root: Path, project_id: str,
                                     session_id: str, *, server_np: int | None = None,
                                     process_factory: Any = None) -> dict[str, Any]:
    """Preflight every Windows-owned Server path before any child can start.

    The 260-unit path bound is a conservative compatibility guard for COMSOL's
    legacy path consumers. CreateProcessW's independent command-line ceiling is
    checked separately. The project/session hash directory is constructed by
    the same identity helper used by the runtime launcher.

    The generated OSGi/Equinox subtree below ``preferences`` is reported
    separately because no root length keeps it inside 260 UTF-16 units. On a
    live Windows host that subtree is only launchable while the OS reports
    ``LongPathsEnabled=1``, so the preflight refuses to start a Server without it.
    """
    session_root = session_state_directory(Path(session_state_root), project_id, session_id)
    root = session_root / "owned-server"
    directories = _server_directories(root)
    command = build_server_command(
        directories, platform_name="windows", validate_launcher=False, server_np=server_np,
        process_factory=process_factory,
    )
    state_root = Path(session_state_root)
    server_home = state_root.parent.parent
    path_values = {
        "server_home": server_home,
        "session_state_root": state_root,
        "sessions_root": state_root / "sessions",
        "session_directory": session_root,
        "owned_server_cwd": directories.root,
        "private_installation": directories.private_installation,
        "launcher": Path(command[0]),
        # COMSOL's launcher loads this bundled GraphicsMagick image DLL by an absolute
        # path during startup. Keep this observed dependency inside the same
        # legacy MAX_PATH budget; the executable alone is not sufficient.
        "critical_image_library": (
            directories.private_installation / "ext" / "graphicsmagick" /
            "win64" / "CORE_RL_magick_.dll"
        ),
        "runtime_directory": directories.runtime,
        "port_file": directories.port_file,
        "preferences": directories.preferences,
        "temporary": directories.temporary,
        "recovery": directories.recovery,
        "logs": directories.logs,
        "log_file": directories.log_file,
        # COMSOL writes solver output below recovery using its PID and two
        # generated Java-long decimal values. Budget the observed filename
        # shape at the maximum widths (10 PID digits, 20 digits per long),
        # rather than checking only the recovery directory itself.
        "native_recovery_solution_file": (
            directories.recovery /
            "MPHRecovery9999999999date Sep 29 2026 10-04 PM.mph" /
            f"solution{'9' * 20}.mphbin{'9' * 20}"
        ),
    }
    path_units = {name: _utf16_units_with_nul(str(path))
                  for name, path in path_values.items()}
    too_long = [(name, units) for name, units in path_units.items()
                if units > _WINDOWS_MAX_PATH_UNITS_WITH_NUL]
    if too_long:
        name, units = too_long[0]
        raise OwnedServerError(
            "Windows COMSOL Server path budget exceeded: "
            f"{name} requires {units} UTF-16 units including NUL "
            f"(limit {_WINDOWS_MAX_PATH_UNITS_WITH_NUL})",
        )
    command_line_units = _utf16_units_with_nul(subprocess.list2cmdline(command))
    if command_line_units > _WINDOWS_MAX_COMMAND_LINE_UNITS_WITH_NUL:
        raise OwnedServerError(
            "Windows COMSOL Server command-line budget exceeded: "
            f"{command_line_units} UTF-16 units including NUL "
            f"(limit {_WINDOWS_MAX_COMMAND_LINE_UNITS_WITH_NUL})",
        )
    osgi_preferences_units = _utf16_units_with_nul(
        str(directories.preferences) + "\\" + _WINDOWS_OSGI_PREFERENCES_TAIL,
    )
    osgi_exceeds_legacy_260 = osgi_preferences_units > _WINDOWS_MAX_PATH_UNITS_WITH_NUL
    long_paths_enabled = _windows_long_paths_enabled()
    if os.name == "nt" and osgi_exceeds_legacy_260 and long_paths_enabled is not True:
        raise OwnedServerError(
            "Windows COMSOL Server path budget exceeded: the generated OSGi Equinox "
            f"subtree under preferences requires {osgi_preferences_units} UTF-16 units "
            f"including NUL (limit {_WINDOWS_MAX_PATH_UNITS_WITH_NUL}). LongPathsEnabled=1 "
            "is required because COMSOL generates this subtree inside -prefsdir and no "
            "session root length keeps it under the legacy 260-unit bound.",
        )
    return {
        "path_limit_utf16_units_including_nul": _WINDOWS_MAX_PATH_UNITS_WITH_NUL,
        "path_utf16_units_including_nul": path_units,
        "command_line_limit_utf16_units_including_nul": _WINDOWS_MAX_COMMAND_LINE_UNITS_WITH_NUL,
        "command_line_utf16_units_including_nul": command_line_units,
        "osgi_preferences_subtree_estimated_units_with_nul": osgi_preferences_units,
        "osgi_subtree_exceeds_legacy_260": osgi_exceeds_legacy_260,
        "windows_long_paths_enabled": long_paths_enabled,
    }


def _parse_lsof_rows(output: str) -> list[ListenerRow]:
    rows: list[ListenerRow] = []
    pid: int | None = None
    for line in output.splitlines():
        if not line:
            continue
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            endpoint = line[1:].removeprefix("TCP ").removesuffix(" (LISTEN)")
            try:
                address, port_text = _split_address_port(endpoint)
                rows.append((pid, CanonicalSocket(address, int(port_text))))
            except (TypeError, ValueError):
                raise OwnedServerError("lsof returned a malformed listener row") from None
    return rows


def _split_address_port(value: str) -> tuple[str, str]:
    text = value.strip()
    if text.startswith("["):
        closing = text.rfind("]:")
        if closing < 0:
            raise ValueError("malformed bracketed socket")
        return text[1:closing], text[closing + 2:]
    address, sep, port = text.rpartition(":")
    if not sep or not address:
        raise ValueError("malformed socket")
    return address, port


# Read-only macOS listener inventory ceilings. The retry values below are
# ceilings only: every retry must also fit inside the ready deadline that
# start() already reserved, so no constant here extends the startup budget and
# the existing 5 s and 45 s bounds stay as they are.
_DARWIN_LISTENER_TIMEOUT_S = 5.0
_DARWIN_LISTENER_RETRY_PAUSE_S = 0.25
_DARWIN_LISTENER_RETRY_ATTEMPTS = 2
_DARWIN_LISTENER_MIN_RETRY_BUDGET_S = 1.0
_DARWIN_LISTENER_PLATFORM_NAMES = frozenset({"darwin", "mac", "macos"})

# Capability marker of the product's own budgeted reader.  Eligibility is checked by
# object identity, so an injected callable cannot qualify by setting a flag on itself.
_LISTENER_READER_CAPABILITY = object()


def _darwin_listener_budget(timeout_s: Any) -> float:
    """Reject an unbounded or enlarged per-call timeout for the lsof inventory."""
    if (type(timeout_s) not in (int, float) or isinstance(timeout_s, bool)
            or not 0.0 < float(timeout_s) <= _DARWIN_LISTENER_TIMEOUT_S):
        raise OwnedServerError("macOS listener inventory timeout budget is invalid")
    return float(timeout_s)


def _darwin_listener_rows(port: int,
                          *, timeout_s: float = _DARWIN_LISTENER_TIMEOUT_S) -> list[ListenerRow]:
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
        capture_output=True, text=True, check=False,
        timeout=_darwin_listener_budget(timeout_s),
    )
    if result.returncode not in (0, 1):
        raise OwnedServerError("lsof listener inventory failed")
    return _parse_lsof_rows(result.stdout)


def _windows_listener_rows(port: int) -> list[ListenerRow]:
    script = (
        "$ErrorActionPreference='Stop'; "
        "try { "
        "$all=@(Get-NetTCPConnection -ErrorAction Stop); "
        f"$rows=@($all | Where-Object {{ $_.State -eq 'Listen' -and $_.LocalPort -eq {port} }} | "
        "Select-Object LocalAddress,LocalPort,OwningProcess); "
        "ConvertTo-Json -InputObject @($rows) -Compress "
        "} catch { "
        "[Console]::Error.WriteLine('Windows TCP listener inventory failed'); exit 1 "
        "}"
    )
    result = subprocess.run(
        [windows_system_executable("WindowsPowerShell", "v1.0", "powershell.exe"),
         "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, check=False, timeout=8,
    )
    if result.returncode != 0:
        raise OwnedServerError("Windows TCP listener inventory failed")
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise OwnedServerError("Windows TCP listener inventory was malformed") from exc
    if not isinstance(parsed, list):
        raise OwnedServerError("Windows TCP listener inventory was not an array")
    rows: list[ListenerRow] = []
    for row in parsed:
        if not isinstance(row, Mapping):
            raise OwnedServerError("Windows TCP listener row was malformed")
        try:
            pid = int(row["OwningProcess"])
            local_port = int(row["LocalPort"])
            address = str(row["LocalAddress"])
            rows.append((pid, CanonicalSocket(address, local_port)))
        except (KeyError, TypeError, ValueError) as exc:
            raise OwnedServerError("Windows TCP listener row was malformed") from exc
    return rows


def listener_rows(port: int, *, platform_name: str | None = None,
                  timeout_s: float | None = None) -> list[ListenerRow]:
    if type(port) is not int or not 1 <= port <= 65535:
        raise OwnedServerError("listener port is invalid")
    selected = platform_name or sys.platform
    if selected in _DARWIN_LISTENER_PLATFORM_NAMES:
        if timeout_s is None:
            return _darwin_listener_rows(port)
        return _darwin_listener_rows(port, timeout_s=timeout_s)
    if timeout_s is not None:
        raise OwnedServerError(
            "a listener inventory timeout budget is only accepted for the verified macOS inventory"
        )
    if selected in {"win32", "nt", "windows"}:
        return _windows_listener_rows(port)
    raise OwnedServerError("listener inventory is not verified for this platform")


def budgeted_listener_reader(platform_name: str, *,
                             inventory: Callable[..., Iterable[ListenerRow]] | None = None
                             ) -> Callable[..., Iterable[ListenerRow]]:
    """Issue the only listener reader the launcher is allowed to retry.

    Without an inventory argument this is the product's own read, which bounds the
    verified macOS lsof inventory with the per-call budget it is handed.  A test that
    needs a stand-in inventory passes it here: this factory is the documented trusted
    injection convention, so the capability marker below is issued by the module and
    retry eligibility cannot be claimed by a callable that sets an attribute on
    itself.  A reader that only sets accepts_timeout_budget, kept for diagnostics,
    keeps the baseline single call because the launcher cannot bound the execution
    time of an unknown callable.
    """

    def read(port: int, timeout_s: float | None = None) -> Iterable[ListenerRow]:
        if timeout_s is None:
            return (listener_rows(port, platform_name=platform_name) if inventory is None
                    else inventory(port))
        if inventory is None:
            return listener_rows(port, platform_name=platform_name, timeout_s=timeout_s)
        return inventory(port, timeout_s=timeout_s)

    read.accepts_timeout_budget = True  # type: ignore[attr-defined]
    read.listener_reader_capability = _LISTENER_READER_CAPABILITY  # type: ignore[attr-defined]
    return read


def _birth_identity(pid: int, read_process_identity: ProcessIdentityReader) -> tuple[str, int]:
    observed = read_process_identity(pid)
    birth = observed.get("start_epoch_ms") if isinstance(observed, Mapping) else None
    if (not isinstance(observed, Mapping) or observed.get("alive") is not True
            or type(birth) is not int or birth <= 0):
        raise OwnedServerError("exact live process birth identity is unavailable", uncertain=True)
    return f"start_epoch_ms:{birth}", birth


def _verified_loopback_listener(pid: int, port: int,
                                read_listeners: ListenerReader) -> tuple[CanonicalSocket, ...]:
    rows = list(read_listeners(port))
    if (len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != pid
            or rows[0][1] != CanonicalSocket("127.0.0.1", port)):
        raise OwnedServerError("listener inventory does not prove one exact owned loopback endpoint", uncertain=True)
    return (rows[0][1],)


class OwnedServerLauncher:
    """Start and retire a dedicated Server without process-global mutation."""

    def __init__(self, *, process_factory: Callable[..., Any] = subprocess.Popen,
                 process_identity_reader: ProcessIdentityReader = process_identity,
                 listener_reader: Callable[[int], Iterable[ListenerRow]] | None = None,
                 platform_name: str | None = None,
                 server_np: int | None = None,
                 ready_timeout_s: float = 45.0,
                 poll_interval_s: float = 0.2):
        self.process_factory = process_factory
        self.process_identity_reader = process_identity_reader
        self.platform_name = platform_name or sys.platform
        self.server_np = _validate_server_np(server_np)
        self.listener_reader = listener_reader or budgeted_listener_reader(self.platform_name)
        self.ready_timeout_s = ready_timeout_s
        self.poll_interval_s = poll_interval_s

    def _listener_inventory_attempts(self) -> int:
        """Retry ceiling for the startup listener inventory.

        Only the verified macOS path using the product's own budgeted reader may
        retry; every other platform and every injected reader keeps the baseline
        single call, including a reader that claims a timeout budget on itself.
        """
        if (self.platform_name not in _DARWIN_LISTENER_PLATFORM_NAMES
                or getattr(self.listener_reader, "listener_reader_capability", None)
                is not _LISTENER_READER_CAPABILITY):
            return 1
        return 1 + _DARWIN_LISTENER_RETRY_ATTEMPTS

    @staticmethod
    def _published_server_port(port_file: Path) -> int | None:
        try:
            value = int(port_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None
        return value if 1 <= value <= 65535 else None

    def _reconfirm_adoption_window(self, *, port: int, deadline: float, process: Any,
                                   process_pid: int, birth: str, start_epoch_ms: int,
                                   port_file: Path, retried: bool) -> None:
        """Re-read the adoption evidence right before the first outward READY.

        A listener proof can return inside the reserved window and still be stale by
        the time start() finishes the blocking identity preparation that follows it,
        because the argv and executable digests are computed after the proof.  During
        that interval the port file can be rewritten or removed while the same live
        child keeps listening on the older port, the child can exit, its birth can be
        recycled, or the ready window can close.  Publishing READY for any of those
        would bind the session to a socket the Server no longer publishes or hand out
        a late proof, so the published port, the retained child, its birth identity
        and the monotonic deadline are read again as the last step before the handle
        is exposed.  A failed re-confirmation keeps the UNKNOWN outcome with the
        preserved child handle; it never starts a second Server and never adopts some
        other listener.
        """
        if retried:
            if process.poll() is not None:
                raise OwnedServerError(
                    "owned COMSOL Server exited during its retried listener inventory")
            if self._published_server_port(port_file) != port:
                raise OwnedServerError(
                    "the published Server port changed during the retried listener inventory")
            current_birth, current_start = _birth_identity(process_pid, self.process_identity_reader)
            if current_birth != birth or current_start != start_epoch_ms:
                raise OwnedServerError(
                    "owned COMSOL Server birth identity changed during the retried inventory")
        if time.monotonic() >= deadline:
            raise OwnedServerError(
                "the reserved ready deadline expired before the listener proof was adopted")

    def _startup_listener_proof(self, port: int, *, deadline: float, process: Any,
                                process_pid: int, birth: str, start_epoch_ms: int,
                                port_file: Path) -> tuple[tuple[CanonicalSocket, ...], bool, bool]:
        """Prove the exact owned loopback listener for the freshly launched Server.

        Every call of the verified macOS inventory, the first one included, gets a
        per-call budget cut from the ready deadline that start() already reserved, so
        the inventory cannot run past that deadline; with no time left it is refused
        without being called. A transient subprocess timeout is retried at most twice:
        before a retry the same live child, its unchanged birth and its unchanged
        published port are confirmed.  Whether the gated macOS path ran and whether it
        had to retry is reported to start(), which then reads the same three facts
        plus the deadline once more, as late as possible, right before READY; the
        adoption evidence is read at that single point instead of twice here.
        Every other inventory outcome (permission or exec failure, empty inventory,
        malformed rows, a listener owned by another process) and every failed
        re-confirmation keeps the baseline single-call result, so the UNKNOWN outcome,
        the preserved child handle and the shutdown path stay as they were. Platform
        paths other than the verified macOS one, and injected readers of any kind,
        keep the baseline single un-budgeted call.
        """
        attempts_allowed = self._listener_inventory_attempts()
        gated = attempts_allowed > 1
        attempt = 0
        while True:
            attempt += 1
            if attempt == 1 and not gated:
                read_listeners = self.listener_reader
            else:
                # The budget is taken immediately before the call, so no inventory
                # call can outlive the ready deadline start() already reserved.
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise OwnedServerError(
                        "the reserved ready deadline expired before the listener inventory ran")
                call_budget = min(_DARWIN_LISTENER_TIMEOUT_S, remaining)

                def read_listeners(inventory_port: int, budget: float = call_budget
                                   ) -> Iterable[ListenerRow]:
                    return self.listener_reader(inventory_port, timeout_s=budget)
            try:
                listeners = _verified_loopback_listener(process_pid, port, read_listeners)
            except subprocess.TimeoutExpired:
                if attempt >= attempts_allowed:
                    raise
                if process.poll() is not None:
                    raise
                if self._published_server_port(port_file) != port:
                    raise
                retry_birth, retry_start = _birth_identity(process_pid, self.process_identity_reader)
                if retry_birth != birth or retry_start != start_epoch_ms:
                    raise
                if (deadline - time.monotonic()) <= (
                        _DARWIN_LISTENER_RETRY_PAUSE_S + _DARWIN_LISTENER_MIN_RETRY_BUDGET_S):
                    raise
                time.sleep(_DARWIN_LISTENER_RETRY_PAUSE_S)
                continue
            # The checks kept here only decide whether another attempt may start.  The
            # evidence that is actually adopted is confirmed by start() immediately
            # before READY, after the blocking digest work, so it is read once and as
            # late as possible instead of twice in a row here.
            return listeners, gated, attempt > 1

    def start(self, runtime: SessionRuntimeConfig, project_id: str, session_id: str, *,
              observation_sink: Callable[[Mapping[str, Any]], None] | None = None,
              process_factory: Callable[..., Any] | None = None,
              owner_handoff: Callable[..., None] | None = None) -> ManagedServerHandle:
        selected_process_factory = self.process_factory if process_factory is None else process_factory
        if not callable(selected_process_factory):
            raise OwnedServerError("owned Server process factory is not callable")
        preflight = getattr(selected_process_factory, "preflight", None)
        if callable(preflight):
            # Policy refusal must happen before private directory/log creation
            # and before any process API or fallback can run.
            preflight()
        network_intent = _t037_network_intent(selected_process_factory)
        prepared_manifest = None
        if network_intent is not None:
            prepared_manifest = getattr(selected_process_factory.profile, "prepared_launch", None)
            if prepared_manifest is None:
                raise OwnedServerError("T037 Server requires the original installer prepared-launch manifest")
            selected_process_factory.read_launch_os_roots()
        expected_endpoint = None
        if network_intent is not None:
            from ._windows_t037 import T037SessionProcessFactory
            if selected_process_factory.session_id != session_id:
                raise OwnedServerError("T037 fixed listener factory belongs to a different session")
            expected_endpoint = T037SessionProcessFactory.network_endpoint(selected_process_factory, "server")
        if self.platform_name in {"win32", "nt", "windows"}:
            windows_owned_server_path_budget(runtime.session_state_root, project_id, session_id,
                                             server_np=self.server_np, process_factory=selected_process_factory)
        directories = create_server_directories(runtime, project_id, session_id)
        if prepared_manifest is None:
            prepare_private_loopback_installation(runtime.installation_root, directories.private_installation,
                                                  platform_name=self.platform_name)
        command = build_server_command(directories, platform_name=self.platform_name,
                                       server_np=self.server_np, process_factory=selected_process_factory)
        if _t037_network_intent(selected_process_factory) != network_intent:
            raise OwnedServerError("T037 fixed listener profile changed before Server creation")
        # Resolve the executable before CreateProcess so no fallible path
        # lookup can occur in the interval between a child birth and retaining
        # its exact Popen handle.
        executable = command[0] if prepared_manifest is not None else str(Path(command[0]).resolve())
        if owner_handoff is not None:
            owner_handoff("PRE_CREATE", runtime=runtime,
                          process_factory=selected_process_factory, command=tuple(command),
                          executable=executable, directories=directories)
        log_handle = directories.log_file.open("ab", buffering=0)
        options: dict[str, Any] = {
            "cwd": str(directories.root), "stdin": subprocess.DEVNULL,
            "stdout": log_handle, "stderr": subprocess.STDOUT,
        }
        launch_inputs = None
        if prepared_manifest is not None:
            from ._windows_t037_launch_inputs import build_server_inputs, verify_role_cwd
            role_cwd = verify_role_cwd(prepared_manifest, "server")
            launch_inputs = build_server_inputs(selected_process_factory, runtime, directories, command,
                stdio=(subprocess.DEVNULL, log_handle, subprocess.STDOUT))
            if os.path.normcase(os.path.normpath(role_cwd)) != os.path.normcase(
                    os.path.normpath(launch_inputs.cwd)):
                log_handle.close()
                raise OwnedServerError("prepared Server role cwd differs from the submitted launch input")
            options.update(cwd=launch_inputs.cwd, env=dict(launch_inputs.environment),
                           executable=launch_inputs.executable,
                           creationflags=launch_inputs.creationflags)
        if self.platform_name in {"win32", "nt", "windows"}:
            options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            # Supplying lpApplicationName avoids CreateProcessW treating the
            # first command-line token as the executable and applying its
            # MAX_PATH module-token limit. Keep argv unchanged for COMSOL.
            options["executable"] = command[0]
        else:
            options["start_new_session"] = True

        def emit_observation(event: str, *, pid: int | None = None, birth: str | None = None,
                             exit_code: int | None = None, exception: BaseException | None = None,
                             error_category: str | None = None,
                             child_handle: ManagedServerHandle | None = None) -> None:
            exception_type = _safe_exception_type(exception) if exception is not None else None
            payload = {
                "schema": "COMSOL_OWNED_SERVER_STARTUP_DIAGNOSTIC_V1",
                "event": event,
                "observed_at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "project_id": project_id,
                "session_id": session_id,
                "runtime_id": runtime.runtime_id,
                "pid": pid,
                "birth": birth,
                "exit_code": exit_code,
                "exception_type": exception_type,
                "errno": _safe_error_code(exception, "errno") if exception is not None else None,
                "winerror": _safe_error_code(exception, "winerror") if exception is not None else None,
                "error_category": error_category,
            }
            try:
                safe_payload = write_startup_diagnostic(directories.root, payload)
                if observation_sink is not None:
                    observation_sink(safe_payload)
            except Exception:
                if child_handle is not None:
                    raise _StartupObservationError(
                        "owned COMSOL Server startup observation could not be persisted",
                        handle=child_handle, uncertain=True,
                    ) from None
                raise

        try:
            if launch_inputs is None:
                process = selected_process_factory(command, **options)
            else:
                from ._windows_t037_launch_inputs import activate_launch_inputs
                with activate_launch_inputs(selected_process_factory, launch_inputs):
                    process = selected_process_factory(command, **options)
        except Exception as exc:
            from ._windows_t037 import NativeSuspendedChildLaunchError
            if type(exc) is NativeSuspendedChildLaunchError:
                retained = ManagedServerHandle(process=None, runtime_id=runtime.runtime_id,
                                               executable=executable, directories=directories, log_handle=log_handle,
                                               network_intent=network_intent, expected_endpoint=expected_endpoint,
                                               launch_argv=tuple(command))
                retained.process = exc.transfer_to(retained)
                retained.suspended_launch_recovery = retained.process
                if owner_handoff is not None:
                    try:
                        owner_handoff("CHILD_HANDLE", handle=retained)
                    except Exception:
                        # The exact child remains attached to this original
                        # handle. The daemon will record UNKNOWN; it must not
                        # retrofit a fresh stop origin from the exception.
                        pass
                persistence_failed = False
                try:
                    emit_observation("STARTUP_UNKNOWN", pid=retained.process.pid,
                                     child_handle=retained, exception=exc,
                                     error_category="NATIVE_CHILD_CLEANUP_UNKNOWN")
                except Exception:
                    persistence_failed = True
                raise _StartupObservationError(
                    "native Server child creation/cleanup is uncertain; actual handle retained",
                    handle=retained, uncertain=True, diagnostic_persistence_failed=persistence_failed,
                    startup_exception_type=_safe_exception_type(exc)) from exc
            try:
                log_handle.close()
            except Exception:
                pass
            diagnostic_persistence_failed = False
            try:
                emit_observation(
                    "PROCESS_CREATE_FAILED", exception=exc,
                    error_category="PROCESS_CREATE_FAILED",
                )
            except Exception:
                # The original CreateProcess failure remains the lifecycle
                # result when no child handle exists to preserve, while its
                # safe type/codes remain available to the daemon.
                diagnostic_persistence_failed = True
            raise OwnedServerError(
                "COMSOL Server process creation failed before process identity was retained",
                diagnostic_persistence_failed=diagnostic_persistence_failed,
                startup_exception_type=_safe_exception_type(exc),
                startup_errno=_safe_error_code(exc, "errno"),
                startup_winerror=_safe_error_code(exc, "winerror"),
            ) from None
        process_pid = getattr(process, "pid", None)
        handle = ManagedServerHandle(
            process=process, runtime_id=runtime.runtime_id, executable=executable,
            directories=directories, log_handle=log_handle, network_intent=network_intent,
            expected_endpoint=expected_endpoint, launch_argv=tuple(command),
        )
        phase_category = "BIRTH_OBSERVATION_FAILED"
        terminal_observation_recorded = False
        try:
            from ._windows_t037 import _RetainedSuspendedChild
            if type(process) is _RetainedSuspendedChild:
                process.transfer_owner(process._api, handle)
            if owner_handoff is not None:
                owner_handoff("CHILD_HANDLE", handle=handle)
            emit_observation("PROCESS_CREATED", pid=process_pid, child_handle=handle)
            birth, start_epoch_ms = _birth_identity(process_pid, self.process_identity_reader)
            handle.start_epoch_ms = start_epoch_ms
            emit_observation("BIRTH_OBSERVED", pid=process_pid, birth=birth, child_handle=handle)
            deadline = time.monotonic() + self.ready_timeout_s
            port: int | None = None
            phase_category = "STARTUP_TIMEOUT"
            while time.monotonic() < deadline:
                observed_exit = process.poll()
                if observed_exit is not None:
                    if type(observed_exit) is int:
                        emit_observation(
                            "EXIT_OBSERVED", pid=process_pid,
                            birth=(f"start_epoch_ms:{handle.start_epoch_ms}" if handle.start_epoch_ms else None),
                            exit_code=observed_exit,
                            exception=OwnedServerError("child exited before listener proof"),
                            error_category="PROCESS_EXITED_BEFORE_READY", child_handle=handle,
                        )
                    else:
                        emit_observation(
                            "STARTUP_UNKNOWN", pid=process_pid,
                            exception=OwnedServerError("child exit status was malformed"),
                            error_category="STARTUP_UNKNOWN", child_handle=handle,
                        )
                    terminal_observation_recorded = True
                    raise OwnedServerError(
                        "task-owned COMSOL Server exited before listener proof",
                        handle=handle, uncertain=True,
                    )
                try:
                    published = directories.port_file.read_text(encoding="utf-8").strip()
                    if expected_endpoint is not None and (
                            not published.isascii() or not published.isdecimal()
                            or int(published) != expected_endpoint.port):
                        raise OwnedServerError("Server port file differs from its fixed T037 listener",
                                               handle=handle, uncertain=True)
                    value = int(published)
                    if 1 <= value <= 65535:
                        port = value
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(self.poll_interval_s)
            if port is None:
                raise OwnedServerError("task-owned COMSOL Server did not publish a valid port", handle=handle, uncertain=True)
            phase_category = "LISTENER_PROOF_FAILED"
            listeners, gated_inventory, retried_inventory = self._startup_listener_proof(
                port, deadline=deadline, process=process, process_pid=process_pid,
                birth=birth, start_epoch_ms=start_epoch_ms,
                port_file=directories.port_file,
            )
            phase_category = "PROCESS_IDENTITY_CHANGED"
            current_birth, current_start = _birth_identity(process_pid, self.process_identity_reader)
            if current_birth != birth or current_start != start_epoch_ms:
                raise OwnedServerError("COMSOL Server process identity changed during startup", handle=handle, uncertain=True)
            endpoint = CanonicalSocket("127.0.0.1", port)
            identity = OwnedServerProcessIdentity(
                pid=process_pid, birth=birth, executable=executable,
                listener_sockets=listeners, start_epoch_ms=start_epoch_ms,
                launch_argv_sha256=hashlib.sha256(json.dumps(
                    list(command), ensure_ascii=False, separators=(",", ":"),
                ).encode("utf-8")).hexdigest(),
                executable_sha256=_sha256(Path(executable)),
                runtime_id=runtime.runtime_id,
                server_np=self.server_np,
            )
            if gated_inventory:
                # Last gate before the first outward READY.  The birth re-check above
                # and the argv/executable digests can consume part of the reserved
                # window, and the port file or the retained child can change during
                # them, so the retry adoption evidence is read again here.  This
                # applies only to the verified macOS inventory path; the single-call
                # paths keep their previous behaviour unchanged.
                phase_category = "LISTENER_PROOF_FAILED"
                self._reconfirm_adoption_window(
                    port=port, deadline=deadline, process=process,
                    process_pid=process_pid, birth=birth,
                    start_epoch_ms=start_epoch_ms, port_file=directories.port_file,
                    retried=retried_inventory)
                phase_category = "PROCESS_IDENTITY_CHANGED"
            handle.endpoint = endpoint
            handle.process_identity = identity
            if owner_handoff is not None:
                owner_handoff("READY", handle=handle)
            emit_observation("READY", pid=process_pid, birth=birth, child_handle=handle)
            return handle
        except _StartupObservationError:
            raise
        except OwnedServerError as exc:
            if not terminal_observation_recorded:
                exit_code: Any = None
                try:
                    exit_code = process.poll()
                except Exception:
                    pass
                if type(exit_code) is int:
                    emit_observation(
                        "EXIT_OBSERVED", pid=process_pid,
                        birth=(f"start_epoch_ms:{handle.start_epoch_ms}" if handle.start_epoch_ms else None),
                        exit_code=exit_code,
                        exception=exc, error_category="PROCESS_EXITED_BEFORE_READY",
                        child_handle=handle,
                    )
                else:
                    emit_observation(
                        "STARTUP_UNKNOWN", pid=process_pid,
                        birth=(f"start_epoch_ms:{handle.start_epoch_ms}" if handle.start_epoch_ms else None),
                        exception=exc, error_category=phase_category, child_handle=handle,
                    )
            if exc.handle is None:
                exc.handle = handle
                exc.uncertain = True
            raise
        except Exception as exc:
            if not terminal_observation_recorded:
                exit_code = None
                try:
                    exit_code = process.poll()
                except Exception:
                    pass
                if type(exit_code) is int:
                    emit_observation(
                        "EXIT_OBSERVED", pid=process_pid,
                        birth=(f"start_epoch_ms:{handle.start_epoch_ms}" if handle.start_epoch_ms else None),
                        exit_code=exit_code,
                        exception=exc, error_category="PROCESS_EXITED_BEFORE_READY",
                        child_handle=handle,
                    )
                else:
                    emit_observation(
                        "STARTUP_UNKNOWN", pid=process_pid,
                        birth=(f"start_epoch_ms:{handle.start_epoch_ms}" if handle.start_epoch_ms else None),
                        exception=exc, error_category=phase_category, child_handle=handle,
                    )
            raise OwnedServerError("owned COMSOL Server start lacks complete process/listener proof",
                                   handle=handle, uncertain=True) from exc

    def stop(self, handle: ManagedServerHandle, *, timeout_s: float = 10.0) -> dict[str, Any]:
        if not isinstance(handle, ManagedServerHandle) or handle.retired:
            raise OwnedServerError("exact live owned Server handle is unavailable", uncertain=True)
        process = handle.process
        if handle.suspended_launch_recovery is not None:
            from ._windows_t037 import is_native_suspended_child
            if (handle.suspended_launch_recovery is not process or not is_native_suspended_child(process)):
                raise OwnedServerError("simplified native cleanup capability is unavailable", handle=handle, uncertain=True)
            try:
                result = process.cleanup_owned(handle, timeout=timeout_s)
            except Exception as exc:
                raise OwnedServerError("native suspended Server cleanup is unconfirmed; owner retained",
                                       handle=handle, uncertain=True) from exc
            handle.retired = True
            self._close_log(handle)
            return {"pid": process.pid, "birth_filetime_100ns": process.birth_filetime_100ns,
                    "exit_confirmed": True, "child_reaped": True, "returncode": result,
                    "server_stopped": True, "never_resumed_native_child": True}
        from ._windows_t037 import _RetainedSuspendedChild
        if type(process) is _RetainedSuspendedChild and (
                process._owner is not handle or not process._returned or not process._resume_confirmed):
            raise OwnedServerError("normal native stop requires the original successful Server owner",
                                   handle=handle, uncertain=True)
        identity = handle.process_identity
        endpoint = handle.endpoint
        if (identity is None or endpoint is None or getattr(process, "pid", None) != identity.pid
                or handle.start_epoch_ms != identity.start_epoch_ms):
            raise OwnedServerError("owned Server birth/listener evidence is incomplete", handle=handle, uncertain=True)
        try:
            observed_exit = process.poll()
        except Exception as exc:
            raise OwnedServerError("original Server HANDLE exit is unverified; owner retained",
                                   handle=handle, uncertain=True) from exc
        if observed_exit is not None:
            try:
                process.wait(timeout=0)
            except Exception as exc:
                raise OwnedServerError("owned Server exited but Popen reap is unconfirmed", handle=handle, uncertain=True) from exc
            if list(self.listener_reader(endpoint.port)):
                raise OwnedServerError("owned Server exited but its listener remains present", handle=handle, uncertain=True)
            self._close_original_native_child(handle)
            handle.retired = True
            self._close_log(handle)
            return {"pid": identity.pid, "birth": identity.birth, "exit_confirmed": True,
                    "child_reaped": True, "listener_absent": True, "returncode": process.returncode,
                    "server_stopped": True}

        self.verify(handle)
        try:
            process.terminate()  # exact Popen object, never a PID command
            try:
                returncode = process.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                still_same, still_start = _birth_identity(identity.pid, self.process_identity_reader)
                if still_same != identity.birth or still_start != identity.start_epoch_ms:
                    raise OwnedServerError("Server identity changed before forced reap", handle=handle, uncertain=True)
                process.kill()  # exact retained Popen object after birth recheck
                returncode = process.wait(timeout=timeout_s)
        except OwnedServerError:
            raise
        except Exception as exc:
            raise OwnedServerError("exact owned Server termination/reap failed", handle=handle, uncertain=True) from exc
        if process.poll() is None or returncode is None:
            raise OwnedServerError("owned Server child exit could not be confirmed", handle=handle, uncertain=True)
        if list(self.listener_reader(endpoint.port)):
            raise OwnedServerError("owned Server listener is still present after process exit", handle=handle, uncertain=True)
        self._close_original_native_child(handle)
        handle.retired = True
        self._close_log(handle)
        return {"pid": identity.pid, "birth": identity.birth, "exit_confirmed": True,
                "child_reaped": True, "listener_absent": True, "returncode": returncode,
                "server_stopped": True}

    @staticmethod
    def _close_original_native_child(handle: ManagedServerHandle) -> None:
        from ._windows_t037 import _RetainedSuspendedChild
        process = handle.process
        if type(process) is _RetainedSuspendedChild:
            try:
                process.close_owned(handle)
            except Exception as exc:
                raise OwnedServerError("original Server HANDLE release is unconfirmed; owner retained",
                                       handle=handle, uncertain=True) from exc

    def verify(self, handle: ManagedServerHandle) -> OwnedServerProcessIdentity:
        """Recheck live birth and the complete exact loopback listener before use."""
        if not isinstance(handle, ManagedServerHandle) or handle.retired:
            raise OwnedServerError("exact live owned Server handle is unavailable", uncertain=True)
        identity = handle.process_identity
        process = handle.process
        endpoint = handle.endpoint
        if (identity is None or endpoint is None or getattr(process, "pid", None) != identity.pid
                or handle.start_epoch_ms != identity.start_epoch_ms or process.poll() is not None):
            raise OwnedServerError("owned Server process handle is not a proven live birth", handle=handle, uncertain=True)
        current_birth, current_start = _birth_identity(identity.pid, self.process_identity_reader)
        if current_birth != identity.birth or current_start != identity.start_epoch_ms:
            raise OwnedServerError("live process no longer matches the retained Server birth", handle=handle, uncertain=True)
        current_listeners = _verified_loopback_listener(identity.pid, endpoint.port, self.listener_reader)
        if current_listeners != identity.listener_sockets:
            raise OwnedServerError("live listener set differs from the retained Server handle", handle=handle, uncertain=True)
        return identity

    @staticmethod
    def _close_log(handle: ManagedServerHandle) -> None:
        close = getattr(handle.log_handle, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
