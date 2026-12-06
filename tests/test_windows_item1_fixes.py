"""Item 1 Windows fixes: private mkdir mode, junction fallback, path budget.

A production module's ``os`` reference is replaced by a proxy that reports
``name = "nt"`` and otherwise delegates to the real module, so the Windows
branches run on this host without switching pathlib to WindowsPath. These are
software checks only; they use no COMSOL and no Windows host.
"""
from __future__ import annotations

import errno
import hashlib
import os as real_os
from pathlib import Path
import shutil
import stat
import sys
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

import pytest

from comsol_mcp import _control_privacy as privacy
from comsol_mcp import _host_scoped_provider as provider
from comsol_mcp import _platform_win_fs as platform_win_fs
from comsol_mcp import _session_server as session_server
from comsol_mcp import _windows_t037_launch_inputs as launch_inputs
from comsol_mcp import _windows_worker_bootstrap as prepared
from comsol_mcp._platform_win_fs import private_mkdir, private_mkdir_mode
from comsol_mcp._session_context import runtime_state_root, session_state_directory
from comsol_mcp._session_server import (
    OwnedServerError,
    _is_private_tree_link,
    _private_directory_link,
    _remove_private_tree,
    _utf16_units_with_nul,
    _windows_long_paths_enabled,
    prepare_prepared_t037_installation,
    prepare_private_loopback_installation,
    windows_owned_server_path_budget,
)

# Observed on COMSOL 6.4 build 293 in win_v54_live_report.md section 6.
OBSERVED_OSGI_TAIL = (
    "configuration/comsol/org.eclipse.equinox.launcher/"
    "org.eclipse.equinox.launcher.win32.win32.x86_64_1.2.1300.v20250331-1702/"
    "eclipse_11911.dll"
)


class ReportedWindowsOs:
    """Reports a Windows host for one module and forwards everything else."""

    name = "nt"

    def __getattr__(self, attribute):
        return getattr(real_os, attribute)


class RefusingChmodOs(ReportedWindowsOs):
    """A Windows host where any chmod call is a defect."""

    def chmod(self, path, mode, **kwargs):
        raise AssertionError("os.chmod on Windows cannot restrict an NTFS ACL")


def _installation(root: Path) -> Path:
    (root / "bin/servers/webbridge/conf").mkdir(parents=True)
    (root / "bin/servers/webbridge/conf/server.xml").write_text(
        '<Server><Service><Connector port="2036" address="0.0.0.0" /></Service></Server>',
        encoding="utf-8",
    )
    (root / "bin/comsol").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (root / "bin/win64").mkdir()
    (root / "bin/win64/comsolmphserver.exe").write_bytes(b"synthetic launcher")
    (root / "lib").mkdir()
    (root / "lib/comsol.jar").write_bytes(b"synthetic jar")
    return root


def _winerror(exception: OSError, code: int) -> OSError:
    exception.winerror = code
    return exception


def _no_symbolic_privilege(path, target, *args, **kwargs):
    raise _winerror(
        PermissionError(errno.EACCES, "client does not hold the required privilege"), 1314)


def _recording_mkdir(monkeypatch, observed: list[int]) -> None:
    original = real_os.mkdir

    def record(path, mode=0o777, *, dir_fd=None):
        observed.append(mode)
        if dir_fd is None:
            original(path, mode)
        else:
            original(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(real_os, "mkdir", record)


# --------------------------------------------------------------------------
# Fix 1: CPython mode=0o700 emits an Owner Rights (S-1-3-4) DACL on Windows
# --------------------------------------------------------------------------

def test_private_mkdir_mode_prefers_the_inheriting_windows_mode(monkeypatch):
    monkeypatch.setattr(real_os, "name", "nt")
    assert private_mkdir_mode() == 0o750
    monkeypatch.setattr(real_os, "name", "posix")
    assert private_mkdir_mode() == 0o700


def test_private_mkdir_keeps_posix_mode_and_mkdir_semantics(tmp_path):
    created = tmp_path / "private"
    private_mkdir(created)
    assert stat.S_IMODE(created.stat().st_mode) == 0o700
    with pytest.raises(FileExistsError):
        private_mkdir(created)
    private_mkdir(created, exist_ok=True)

    nested = tmp_path / "deep" / "deeper" / "leaf"
    with pytest.raises(FileNotFoundError):
        private_mkdir(nested)
    private_mkdir(nested, parents=True, exist_ok=True)
    assert nested.is_dir()
    with pytest.raises(FileExistsError):
        private_mkdir(nested, parents=True)


def test_private_mkdir_supports_descriptor_relative_creation(tmp_path):
    descriptor = real_os.open(tmp_path, real_os.O_RDONLY)
    try:
        private_mkdir("staged", dir_fd=descriptor)
    finally:
        real_os.close(descriptor)
    staged = tmp_path / "staged"
    assert staged.is_dir()
    assert stat.S_IMODE(staged.stat().st_mode) == 0o700


def test_private_mkdir_uses_the_inheriting_mode_under_nt(monkeypatch, tmp_path):
    monkeypatch.setattr(platform_win_fs, "os", ReportedWindowsOs())
    observed: list[int] = []
    _recording_mkdir(monkeypatch, observed)
    private_mkdir(tmp_path / "home")
    assert observed == [0o750]


def test_prepare_home_creates_with_the_inheriting_mode_and_never_chmods(
        monkeypatch, tmp_path):
    monkeypatch.setattr(privacy, "os", ReportedWindowsOs())
    monkeypatch.setattr(platform_win_fs, "os", ReportedWindowsOs())
    monkeypatch.setattr(
        provider, "_with_control_private_path",
        lambda path, *, directory, consume, expected_identity=None:
            consume(object(), object(), {"identity": "fixture-identity"}),
    )
    root = tmp_path / "state"
    root.mkdir()
    observed: list[int] = []
    _recording_mkdir(monkeypatch, observed)
    home = root / "control-private"
    with patch.object(real_os, "chmod", side_effect=AssertionError("mode repair")):
        assert privacy.prepare_home(home, create=True) == home
    assert observed == [0o750]
    assert home.is_dir()


def test_safe_directory_keeps_posix_restriction_and_skips_windows_chmod(
        monkeypatch, tmp_path):
    narrow = tmp_path / "state"
    narrow.mkdir(mode=0o755)
    assert stat.S_IMODE(
        session_server._safe_directory(narrow, parents=False).stat().st_mode) == 0o700

    monkeypatch.setattr(session_server, "os", RefusingChmodOs())
    restricted = session_server._safe_directory(tmp_path / "win-state", parents=False)
    assert restricted.is_dir()


# --------------------------------------------------------------------------
# Fix 2: Medium IL WinError 1314 and the junction/copy fallback
# --------------------------------------------------------------------------

def test_directory_link_falls_back_to_a_junction_without_symbolic_privilege(
        tmp_path, monkeypatch):
    source = _installation(tmp_path / "installed")
    private = tmp_path / "private"
    junctions: list[tuple[str, str]] = []

    def create_junction(src, dst):
        junctions.append((src, dst))
        # A directory symlink is the closest host stand-in for a junction.
        real_os.symlink(src, dst)

    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setattr(Path, "symlink_to", _no_symbolic_privilege)
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(CreateJunction=create_junction))

    receipt = prepare_private_loopback_installation(source, private, platform_name="win32")

    assert set(junctions) == {
        (str(source / "lib"), str(private / "lib")),
        (str(source / "bin" / "win64"), str(private / "bin" / "win64")),
    }
    assert (private / "lib").is_symlink()
    assert (private / "lib" / "comsol.jar").read_bytes() == b"synthetic jar"
    assert receipt["private_connector_address"] == "127.0.0.1"
    assert receipt["install_tree_mutated"] is False


def _refused_junction(src, dst):
    raise _winerror(PermissionError(errno.EACCES, "junction refused"), 1314)


def _denied_symlink(path, target, *args, **kwargs):
    raise _winerror(PermissionError(errno.EACCES, "denied"), 5)


def test_directory_link_copies_when_junction_creation_also_fails(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "leaf").mkdir()
    (origin / "leaf" / "payload").write_bytes(b"synthetic payload")
    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setattr(Path, "symlink_to", _no_symbolic_privilege)
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(CreateJunction=_refused_junction))

    destination = tmp_path / "alias"
    _private_directory_link(destination, origin)

    assert destination.is_dir() and not destination.is_symlink()
    assert (destination / "leaf" / "payload").read_bytes() == b"synthetic payload"


def test_directory_link_keeps_unrelated_symlink_errors(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setattr(Path, "symlink_to", _denied_symlink)

    with pytest.raises(OSError) as caught:
        _private_directory_link(tmp_path / "alias", origin)

    assert caught.value.winerror == 5
    assert not (tmp_path / "alias").exists()


def test_directory_link_keeps_symlink_when_the_privilege_exists(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(
        CreateJunction=lambda src, dst: pytest.fail("junction used although symlink_to works")))

    destination = tmp_path / "alias"
    _private_directory_link(destination, origin)

    assert destination.is_symlink()


def test_mid_build_failure_rolls_back_without_touching_the_source_tree(tmp_path, monkeypatch):
    source = _installation(tmp_path / "installed")
    marker = source / "lib" / "comsol.jar"
    marker_digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    private = tmp_path / "private"
    junctions: list[str] = []

    def create_junction(src, dst):
        junctions.append(src)
        real_os.symlink(src, dst)

    original_copytree = shutil.copytree

    def fail_servers_copy(origin, destination, *args, **kwargs):
        if Path(origin) == source / "bin" / "servers":
            raise OSError("synthetic mid-build copy failure")
        return original_copytree(origin, destination, *args, **kwargs)

    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setattr(Path, "symlink_to", _no_symbolic_privilege)
    monkeypatch.setattr(shutil, "copytree", fail_servers_copy)
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(CreateJunction=create_junction))

    with pytest.raises(OSError, match="synthetic mid-build copy failure"):
        prepare_private_loopback_installation(source, private, platform_name="win32")

    # The root-loop junction exists before the failure is reached.
    assert str(source / "lib") in junctions
    assert not private.exists()
    assert (source / "lib").is_dir()
    assert marker.is_file()
    assert hashlib.sha256(marker.read_bytes()).hexdigest() == marker_digest


def test_reparse_point_is_a_link_for_the_teardown():
    class ReparseDirectory:
        st_mode = stat.S_IFDIR | 0o750
        st_file_attributes = 0x400

    class PlainDirectory:
        st_mode = stat.S_IFDIR | 0o750

    assert _is_private_tree_link(ReparseDirectory())
    assert not _is_private_tree_link(PlainDirectory())


def test_private_tree_teardown_removes_links_but_never_their_targets(tmp_path):
    source = tmp_path / "installed"
    source.mkdir()
    (source / "lib").mkdir()
    marker = source / "lib" / "comsol.jar"
    marker.write_bytes(b"synthetic jar")
    view = tmp_path / "private"
    (view / "bin").mkdir(parents=True)
    (view / "bin" / "comsol").write_text("copy", encoding="utf-8")
    (view / "bin" / "nested").mkdir()
    (view / "lib").symlink_to(source / "lib", target_is_directory=True)

    _remove_private_tree(view)

    assert not view.exists()
    assert marker.is_file() and marker.read_bytes() == b"synthetic jar"


def test_private_tree_symlink_root_keeps_the_outside_directory(tmp_path):
    """A private root that is itself an alias loses only the alias entry."""
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "comsol.jar"
    marker.write_bytes(b"synthetic jar")
    view = tmp_path / "private"
    view.symlink_to(outside, target_is_directory=True)

    _remove_private_tree(view)

    assert not view.is_symlink() and not view.exists()
    assert outside.is_dir()
    assert marker.is_file() and marker.read_bytes() == b"synthetic jar"


class ReparseDirectoryStat:
    """How Windows ``lstat`` describes an NTFS junction."""

    st_mode = stat.S_IFDIR | 0o755
    st_file_attributes = session_server._FILE_ATTRIBUTE_REPARSE_POINT


class JunctionRootOs:
    """Reports the private root as a junction and records every walk attempt.

    Windows gives a junction ``S_IFDIR`` plus the reparse attribute, and a walk
    started at the junction reaches the target tree. The physical stand-in here
    is a directory symlink, so the proxy supplies the Windows attribute, makes
    ``rmdir`` drop only the junction entry, and turns any enumeration of the
    junction into a walk of the outside tree.
    """

    name = "nt"

    def __init__(self, junction: Path, target: Path) -> None:
        self.junction = junction
        self.target = target
        self.enumerated: list[str] = []
        self.opened: list[str] = []

    def __getattr__(self, attribute):
        return getattr(real_os, attribute)

    def lstat(self, path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == self.junction:
            return ReparseDirectoryStat()
        return real_os.lstat(path, *args, **kwargs)

    def open(self, path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == self.junction:
            self.opened.append(str(path))
        return real_os.open(path, *args, **kwargs)

    def scandir(self, path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == self.junction:
            self.enumerated.append(str(path))
            return real_os.scandir(self.target, *args, **kwargs)
        return real_os.scandir(path, *args, **kwargs)

    def rmdir(self, path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == self.junction:
            real_os.unlink(self.junction)
            return
        real_os.rmdir(path, *args, **kwargs)


def test_private_tree_junction_root_is_dropped_without_being_enumerated(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "comsol.jar"
    marker.write_bytes(b"synthetic jar")
    view = tmp_path / "private"
    real_os.symlink(outside, view)
    junction_os = JunctionRootOs(view, outside)
    monkeypatch.setattr(session_server, "os", junction_os)

    _remove_private_tree(view)

    assert junction_os.enumerated == []
    assert junction_os.opened == []
    assert not view.is_symlink() and not view.exists()
    assert outside.is_dir()
    assert marker.is_file() and marker.read_bytes() == b"synthetic jar"


class SwapRootOnOpenOs:
    """Replaces an ordinary private root with an alias as it is opened to walk."""

    def __init__(self, root: Path, target: Path) -> None:
        self.root = root
        self.target = target
        self.descriptors_opened = 0
        self.enumerated: list[str] = []

    def __getattr__(self, attribute):
        return getattr(real_os, attribute)

    def open(self, path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == self.root:
            self.descriptors_opened += 1
            shutil.rmtree(self.root)
            real_os.symlink(self.target, self.root)
        return real_os.open(path, *args, **kwargs)

    def scandir(self, path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == self.root:
            self.enumerated.append(str(path))
        return real_os.scandir(path, *args, **kwargs)


def test_private_tree_root_swapped_between_inspection_and_walk(tmp_path, monkeypatch):
    """The no-follow descriptor window between lstat and the walk stays closed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "comsol.jar"
    marker.write_bytes(b"synthetic jar")
    view = tmp_path / "private"
    (view / "bin").mkdir(parents=True)
    swap_os = SwapRootOnOpenOs(view, outside)
    monkeypatch.setattr(session_server, "os", swap_os)

    _remove_private_tree(view)

    # The POSIX walk takes the descriptor path, which is what the swap races.
    assert swap_os.descriptors_opened == 1
    assert swap_os.enumerated == []
    assert not view.is_symlink() and not view.exists()
    assert marker.is_file() and marker.read_bytes() == b"synthetic jar"


class SwapQueuedChildOnWalkOs:
    """Turns a queued subdirectory into an alias at the instant its walk starts.

    The swap is armed on whichever entry point the teardown uses, so the
    pre-fix path that enumerated the queued path directly is raced too, and so
    is the descriptor walk's window between inspecting a child and opening it.
    """

    def __init__(self, child: Path, target: Path) -> None:
        self.child = child
        self.target = target
        self.swapped = False

    def __getattr__(self, attribute):
        return getattr(real_os, attribute)

    def _swap_once(self) -> None:
        if not self.swapped:
            self.swapped = True
            shutil.rmtree(self.child)
            real_os.symlink(self.target, self.child)

    def _names_child(self, path, kwargs) -> bool:
        """True when this call addresses the child under either walk design."""
        if isinstance(path, int):
            return False
        if Path(path) == self.child:
            return True
        # The descriptor walk names the child relative to its pinned parent.
        return kwargs.get("dir_fd") is not None and str(path) == self.child.name

    def open(self, path, *args, **kwargs):
        if self._names_child(path, kwargs):
            self._swap_once()
        return real_os.open(path, *args, **kwargs)

    def scandir(self, path, *args, **kwargs):
        if self._names_child(path, kwargs):
            self._swap_once()
        return real_os.scandir(path, *args, **kwargs)


def test_queued_private_subdirectory_swapped_for_an_alias_stays_contained(
        tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "comsol.jar"
    marker.write_bytes(b"synthetic jar")
    view = tmp_path / "private"
    (view / "bin").mkdir(parents=True)
    (view / "bin" / "comsol").write_text("copy", encoding="utf-8")
    swap_os = SwapQueuedChildOnWalkOs(view / "bin", outside)
    monkeypatch.setattr(session_server, "os", swap_os)

    _remove_private_tree(view)

    assert swap_os.swapped is True
    assert not view.exists()
    assert outside.is_dir()
    assert marker.is_file() and marker.read_bytes() == b"synthetic jar"


class LateAncestorSwapOs:
    """Renames a scanned private directory and aliases it as its child is inspected.

    The swap is armed on the inspection of the queued child, which is the first
    thing the teardown does once the parent has been enumerated. A walk that
    then resolves the child by full path reads the parent path again, and the
    parent path now names ``outside``, so its removals land in the outside tree.
    """

    def __init__(self, view: Path, child: Path, moved: Path, outside: Path) -> None:
        self.view = view
        self.child = child
        self.moved = moved
        self.outside = outside
        self.swapped = False

    def __getattr__(self, attribute):
        return getattr(real_os, attribute)

    def _swap_once(self) -> None:
        if not self.swapped:
            self.swapped = True
            real_os.rename(self.view, self.moved)
            real_os.symlink(self.outside, self.view)

    def _names_child(self, path, kwargs) -> bool:
        if isinstance(path, int):
            return False
        if Path(path) == self.child:
            return True
        return kwargs.get("dir_fd") is not None and str(path) == self.child.name

    def lstat(self, path, *args, **kwargs):
        if self._names_child(path, kwargs):
            self._swap_once()
        return real_os.lstat(path, *args, **kwargs)


def test_scanned_ancestor_swapped_for_an_alias_keeps_the_outside_tree(tmp_path, monkeypatch):
    """A parent renamed away cannot redirect child removals into an alias."""
    outside = tmp_path / "outside"
    (outside / "child").mkdir(parents=True)
    marker = outside / "child" / "external_marker"
    marker.write_bytes(b"precious outside file")
    view = tmp_path / "private"
    (view / "child").mkdir(parents=True)
    inner = view / "child" / "private_copy"
    inner.write_text("copy", encoding="utf-8")
    moved = tmp_path / "swapped-away-view"
    swap_os = LateAncestorSwapOs(view, view / "child", moved, outside)
    monkeypatch.setattr(session_server, "os", swap_os)

    _remove_private_tree(view)

    assert swap_os.swapped is True
    # The outside tree keeps its entry and its file.
    assert outside.is_dir() and (outside / "child").is_dir()
    assert marker.is_file() and marker.read_bytes() == b"precious outside file"
    # The tree this call created is still emptied, reached through the root
    # descriptor it opened before the rename, and the alias left in its place by
    # the swap is not removed as if it were this call's own view.
    assert moved.is_dir()
    assert not (moved / "child").exists()
    assert not inner.exists()
    assert view.is_symlink()


class DescriptorCallProbeOs:
    """Records which paths the teardown names, and whether descriptors balance.

    Every call that carries a ``dir_fd`` resolves inside a directory the walk
    already holds open; any other path argument is a name the walk re-resolves
    from the filesystem and can therefore be redirected.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.descriptor_calls = 0
        self.named_paths: list[str] = []
        self.descriptors_opened = 0
        self.descriptors_closed = 0

    def __getattr__(self, attribute):
        return getattr(real_os, attribute)

    def _record(self, path, kwargs) -> None:
        if kwargs.get("dir_fd") is not None:
            self.descriptor_calls += 1
        elif not isinstance(path, int) and Path(path) != self.root:
            self.named_paths.append(str(path))

    def lstat(self, path, *args, **kwargs):
        self._record(path, kwargs)
        return real_os.lstat(path, *args, **kwargs)

    def open(self, path, *args, **kwargs):
        if not isinstance(path, int):
            self.descriptors_opened += 1
        self._record(path, kwargs)
        return real_os.open(path, *args, **kwargs)

    def scandir(self, path, *args, **kwargs):
        self._record(path, kwargs)
        return real_os.scandir(path, *args, **kwargs)

    def unlink(self, path, *args, **kwargs):
        self._record(path, kwargs)
        return real_os.unlink(path, *args, **kwargs)

    def rmdir(self, path, *args, **kwargs):
        self._record(path, kwargs)
        return real_os.rmdir(path, *args, **kwargs)

    def close(self, fd):
        self.descriptors_closed += 1
        return real_os.close(fd)


def test_nested_private_tree_is_removed_through_pinned_descriptors(tmp_path, monkeypatch):
    """Nested directories and internal links are dropped without re-resolving paths."""
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    file_marker = outside / "vendor.jar"
    file_marker.write_bytes(b"precious vendor file")
    directory_marker = outside / "deep" / "vendor.jar"
    directory_marker.write_bytes(b"precious vendor file")
    view = tmp_path / "private"
    (view / "a" / "b" / "c").mkdir(parents=True)
    (view / "a" / "copy").write_text("copy", encoding="utf-8")
    (view / "a" / "b" / "c" / "leaf").write_text("leaf", encoding="utf-8")
    (view / "a" / "b" / "dir_link").symlink_to(outside / "deep", target_is_directory=True)
    (view / "a" / "b" / "c" / "nested_link").symlink_to(outside, target_is_directory=True)
    (view / "a" / "file_link").symlink_to(file_marker)
    (view / "a" / "gone_link").symlink_to(view / "a" / "missing")
    probe_os = DescriptorCallProbeOs(view)
    monkeypatch.setattr(session_server, "os", probe_os)

    _remove_private_tree(view)

    assert not view.exists()
    assert outside.is_dir() and (outside / "deep").is_dir()
    assert file_marker.is_file() and directory_marker.is_file()
    # No entry below the root is named by path, and no descriptor is leaked.
    assert probe_os.descriptor_calls > 0
    assert probe_os.named_paths == []
    assert probe_os.descriptors_opened == probe_os.descriptors_closed


def test_loopback_rollback_after_root_swap_keeps_the_outside_tree(tmp_path, monkeypatch):
    source = _installation(tmp_path / "installed")
    private = tmp_path / "private"
    outside = tmp_path / "outside-vendor"
    outside.mkdir()
    marker = outside / "vendor.jar"
    marker.write_bytes(b"precious vendor file")
    moved = tmp_path / "swapped-away-view"
    source_marker = source / "lib" / "comsol.jar"
    source_digest = hashlib.sha256(source_marker.read_bytes()).hexdigest()
    original_copytree = shutil.copytree

    def swap_root_then_fail(origin, destination, *args, **kwargs):
        if Path(origin) != source / "bin" / "servers":
            return original_copytree(origin, destination, *args, **kwargs)
        # The private root is replaced by an alias to a tree this invocation
        # never created, and the build then fails and rolls back.
        real_os.rename(private, moved)
        real_os.symlink(outside, private)
        raise OSError("synthetic mid-build copy failure")

    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setattr(Path, "symlink_to", _no_symbolic_privilege)
    monkeypatch.setattr(shutil, "copytree", swap_root_then_fail)
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(
        CreateJunction=lambda src, dst: real_os.symlink(src, dst)))

    with pytest.raises(OSError, match="synthetic mid-build copy failure"):
        prepare_private_loopback_installation(source, private, platform_name="win32")

    assert not private.is_symlink() and not private.exists()
    assert outside.is_dir()
    assert marker.is_file() and marker.read_bytes() == b"precious vendor file"
    assert moved.is_dir()
    assert hashlib.sha256(source_marker.read_bytes()).hexdigest() == source_digest


def _t037_view_inputs(tmp_path: Path):
    """Smallest manifest-backed prepared T037 view the guard accepts."""
    root = Path(str(tmp_path.resolve()))
    source = root / "original-comsol"
    install = root / "protected-install"
    private = root / "session-view"
    for directory in (source, install, private):
        directory.mkdir()
    contents = {"bin/comsolserver.exe": b"synthetic server image",
                "bin/servers/webbridge/conf/server.xml": b"<Server/>"}
    rows = []
    for relative, raw in contents.items():
        role = "server_config" if relative.endswith("server.xml") else "server_image"
        source_path = source / relative
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_bytes(raw)
        prepared_path = install / "prepared" / "vendor" / relative
        prepared_path.parent.mkdir(parents=True, exist_ok=True)
        prepared_path.write_bytes(raw)
        rows.append(MappingProxyType({
            "source": relative, "target": "prepared/vendor/" + relative, "role": role,
            "source_path": str(source_path), "source_size": len(raw),
            "source_sha256": hashlib.sha256(raw).hexdigest(), "target_size": len(raw),
            "target_sha256": hashlib.sha256(raw).hexdigest()}))
    manifest = prepared.PreparedLaunchManifest(
        path=str(install / "prepared/launch-manifest.json"), installation_prefix=str(install),
        service_profile_sha256="c" * 64, plan_sha256="d" * 64, vendor_source_root=str(source),
        vendor_files=tuple(rows), server_image=rows[0]["target"], server_config=rows[1]["target"],
        version_file=rows[0]["target"], ordered_classpath=(rows[0]["target"],),
        worker_source=prepared.WORKER_SOURCE,
        worker_source_sha256=prepared.WORKER_SOURCE_SHA256,
        worker_source_pin=MappingProxyType({}), jdk_files=MappingProxyType({}),
        generated_classes=(), role_cwds=MappingProxyType({}),
        role_cwd_facts=MappingProxyType({}), runtime_temporaries=MappingProxyType({}),
        configuration_files=(), _seal=prepared._MANIFEST_SEAL)
    return source, private, manifest


def test_prepared_t037_rollback_after_root_swap_keeps_the_outside_tree(
        tmp_path, monkeypatch):
    source, private, manifest = _t037_view_inputs(tmp_path)
    outside = private.parent / "outside-vendor"
    outside.mkdir()
    marker = outside / "vendor.jar"
    marker.write_bytes(b"precious vendor file")
    moved = private.parent / "swapped-away-view"
    original_verify = launch_inputs.verify_regular_file
    verifications = 0

    def swap_root_then_fail(path, *, size, sha256):
        nonlocal verifications
        verifications += 1
        if verifications == 3:
            # One vendor file is already copied when the private root is swapped
            # for an alias to a tree this invocation never created.
            real_os.rename(private, moved)
            real_os.symlink(outside, private)
            raise OSError("synthetic root swap during the prepared copy")
        return original_verify(path, size=size, sha256=sha256)

    monkeypatch.setattr(launch_inputs, "verify_regular_file", swap_root_then_fail)

    with pytest.raises(OSError, match="synthetic root swap during the prepared copy"):
        prepare_prepared_t037_installation(source, private, manifest)

    assert not private.is_symlink() and not private.exists()
    assert outside.is_dir()
    assert marker.is_file() and marker.read_bytes() == b"precious vendor file"
    assert moved.is_dir()


# --------------------------------------------------------------------------
# Fix 3: the generated OSGi subtree inside -prefsdir
# --------------------------------------------------------------------------

# Never created: the preflight is pure path arithmetic, so the control home is a
# fixed absolute path rather than a TMPDIR-derived one. A TMPDIR-derived home
# fails on hosts whose temporary directory resolves longer than the ceiling
# below (macOS maps /var/folders/... onto /private/var/folders/...), and once
# the home is too long the 16 inspected paths cross the 260-unit bound by
# themselves, so the guard under test never runs. The floor is as real as the
# ceiling: the generated OSGi tail only crosses 260 units when the home is at
# least 19 units long, so a shorter root would report no overflow at all.
_WINDOWS_ITEM1_CONTROL_HOME = "/private/tmp/cmcp-item1-0000"
_WINDOWS_ITEM1_HOME_FLOOR_UNITS = 19
_WINDOWS_ITEM1_HOME_CEILING_UNITS = 53


def _short_windows_state_root() -> Path:
    # Keeping the resolved home between those bounds is what leaves the OSGi
    # tail as the only part of the budget that crosses 260 UTF-16 units.
    control_home = Path(_WINDOWS_ITEM1_CONTROL_HOME)
    resolved_units = len(str(control_home.resolve()))
    assert _WINDOWS_ITEM1_HOME_FLOOR_UNITS <= resolved_units <= _WINDOWS_ITEM1_HOME_CEILING_UNITS
    return runtime_state_root(control_home, platform_name="Windows")


def test_path_budget_reports_the_osgi_subtree_honestly():
    state_root = _short_windows_state_root()
    budget = windows_owned_server_path_budget(state_root, "project", "session")

    assert budget["path_limit_utf16_units_including_nul"] == 260
    assert budget["command_line_limit_utf16_units_including_nul"] == 32767
    assert len(budget["path_utf16_units_including_nul"]) == 16
    assert session_server._WINDOWS_OSGI_PREFERENCES_TAIL.replace("\\", "/") == OBSERVED_OSGI_TAIL
    assert len(OBSERVED_OSGI_TAIL) == 139

    preferences = (session_state_directory(state_root, "project", "session")
                   / "owned-server" / "preferences")
    # preferences keeps its own count and NUL, plus one separator and the tail.
    assert budget["osgi_preferences_subtree_estimated_units_with_nul"] == (
        _utf16_units_with_nul(str(preferences)) + 140)
    assert budget["osgi_subtree_exceeds_legacy_260"] is True
    assert budget["windows_long_paths_enabled"] is None


@pytest.mark.parametrize("observed_flag", [False, None])
def test_osgi_overflow_without_proven_long_paths_refuses_before_launch(
        monkeypatch, observed_flag):
    state_root = _short_windows_state_root()
    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setattr(session_server, "_windows_long_paths_enabled", lambda: observed_flag)

    with pytest.raises(OwnedServerError, match="LongPathsEnabled=1") as caught:
        windows_owned_server_path_budget(state_root, "project", "session")

    assert "OSGi Equinox" in str(caught.value)


def test_osgi_overflow_with_long_paths_enabled_reports_without_refusal(monkeypatch):
    state_root = _short_windows_state_root()
    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setattr(session_server, "_windows_long_paths_enabled", lambda: True)

    budget = windows_owned_server_path_budget(state_root, "project", "session")

    assert budget["osgi_subtree_exceeds_legacy_260"] is True
    assert budget["windows_long_paths_enabled"] is True


def _fake_winreg(values, *, wrong_location=False):
    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_key(hive, sub_key):
        if (wrong_location or hive != "HKLM"
                or sub_key != session_server._WINDOWS_LONG_PATHS_REGISTRY_KEY
                or "LongPathsEnabled" not in values):
            raise OSError("registry location or value is absent")
        return Key()

    def query_value(key, name):
        return values[name], 4

    return SimpleNamespace(HKEY_LOCAL_MACHINE="HKLM", OpenKey=open_key, QueryValueEx=query_value)


@pytest.mark.parametrize("values,expected", [
    ({"LongPathsEnabled": 1}, True),
    ({"LongPathsEnabled": 0}, False),
    ({}, None),
])
def test_long_paths_flag_reads_only_the_pinned_registry_value(
        monkeypatch, values, expected):
    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    monkeypatch.setitem(sys.modules, "winreg", _fake_winreg(values))
    assert _windows_long_paths_enabled() is expected


def test_long_paths_flag_is_unknown_on_posix_and_when_the_key_is_unreachable(monkeypatch):
    monkeypatch.setitem(sys.modules, "winreg",
                        _fake_winreg({"LongPathsEnabled": 1}, wrong_location=True))
    assert _windows_long_paths_enabled() is None
    monkeypatch.setattr(session_server, "os", ReportedWindowsOs())
    assert _windows_long_paths_enabled() is None
