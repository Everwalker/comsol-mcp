"""Software boundary checks for private GUI directory-handle ownership."""
from __future__ import annotations

import ntpath

import pytest

from comsol_mcp._desktop_windows_workspace import WindowsGuiWorkspacePins


class FakeApi:
    def __init__(self):
        self.names = {"C:\\": (1, 1), "C:\\private": (1, 2)}
        self.handles = {}
        self.closed = []
        self.next = 0
        self.creations = []
        self.traversals = []
        self.junctions = set()

    def _handle(self, name):
        self.next += 1
        self.handles[self.next] = name
        return self.next

    def open_security_path(self, root, *, directory):
        assert directory
        parts = [part for part in root.split(ntpath.sep) if part]
        built = parts[0] + ntpath.sep
        chain = [self._handle(built)]
        for part in parts[1:]:
            built = ntpath.join(built, part)
            chain.append(self._handle(built))
        return chain

    def _open_relative(self, parent_handle, leaf, *, directory, list_directory=False):
        # Mirror of the publication adapter's verified relative open as the
        # traversal-pin helper uses it: the product must ask for the
        # share-checked FILE_LIST_DIRECTORY right on a directory; a junction
        # (or any reparse point) refuses the open.
        assert directory and list_directory is True
        path = ntpath.join(self.handles[parent_handle], leaf)
        if path in self.junctions:
            raise OSError(22, "reparse point encountered", path)
        self.traversals.append((self.handles[parent_handle], leaf))
        return self._handle(path)

    def open_child_directory(self, parent, leaf, *, add_directory=False):
        assert add_directory
        return self._handle(ntpath.join(self.handles[parent], leaf))

    def info(self, handle, *, directory):
        assert directory
        return self.names[self.handles[handle]], 0

    def named_identity(self, path, *, directory):
        assert directory
        return self.names[path]

    def create_child_directory(self, parent, leaf, *, add_directory=False):
        path = ntpath.join(self.handles[parent], leaf)
        if path in self.names:
            raise FileExistsError(path)
        self.names[path] = (1, len(self.names) + 1)
        self.creations.append((self.handles[parent], leaf, add_directory))
        return self._handle(path)

    def close(self, handle):
        self.closed.append(handle)


def _workspace(api, root="C:\\private"):
    verification = []

    def verify(root_path, *, directory, expected_identity=None):
        assert root_path == root and directory
        device, inode = api.names[root_path]
        identity = {"device": device, "inode": inode, "security_sha256": "a" * 64}
        if expected_identity is not None:
            assert expected_identity == identity
        verification.append(expected_identity)
        return {"identity": identity}

    return WindowsGuiWorkspacePins(root, api=api, verify=verify), verification


def test_workspace_is_created_only_relative_to_retained_parents():
    api = FakeApi()
    owner, verification = _workspace(api)
    owner.prepare()
    paths = owner.create("launch_0123456789abcdef")
    assert paths["prefs"] == "C:\\private\\launch_0123456789abcdef\\prefs"
    assert len(api.creations) == 7
    assert api.creations[0] == ("C:\\private", "launch_0123456789abcdef", True)
    assert len(verification) == 3
    assert not api.closed
    original_handles = list(owner.handles)
    owner.close()
    assert api.closed == list(reversed(original_handles))


def test_workspace_identity_drift_blocks_the_launch_and_retains_handles():
    api = FakeApi()
    owner, _ = _workspace(api)
    owner.prepare()
    owner.create("launch_0123456789abcdef")
    api.names["C:\\private\\launch_0123456789abcdef\\tmp"] = (1, 999)
    with pytest.raises(RuntimeError, match="identity or reparse"):
        owner.recheck()
    assert owner.handles and not api.closed


def test_workspace_creation_failure_keeps_the_original_owner():
    api = FakeApi()
    owner, _ = _workspace(api)
    owner.prepare()
    api.names["C:\\private\\launch_0123456789abcdef"] = (1, 99)
    with pytest.raises(FileExistsError):
        owner.create("launch_0123456789abcdef")
    assert owner.created and owner.handles and not api.closed
    with pytest.raises(RuntimeError, match="original prepared owner"):
        owner.create("launch_0123456789abcdef")


def test_workspace_root_replacement_after_verification_is_rejected_before_any_creation():
    class ReplacedAfterVerification(FakeApi):
        def open_security_path(self, root, *, directory):
            # Verification has captured the original identity before this
            # replacement, so the retained chain must not bind the new object.
            self.names[root] = (1, 999)
            return super().open_security_path(root, directory=directory)

    api = ReplacedAfterVerification()
    owner, _ = _workspace(api)
    with pytest.raises(RuntimeError, match="root identity changed"):
        owner.prepare()
    assert not api.creations and owner.handles and not api.closed


def test_workspace_root_ancestors_are_pinned_for_traversal_without_delete_sharing():
    api = FakeApi()
    api.names["C:\\private\\gui"] = (1, 5)
    owner, _ = _workspace(api, root="C:\\private\\gui")
    owner.prepare()
    # Every intermediate component is pinned relative to the retained chain
    # parent; the root itself is pinned by the writer handle above it.
    assert api.traversals == [("C:\\", "private")]
    assert [path for path, _handle in owner.ancestors] == ["C:\\private"]
    owner.create("launch_0123456789abcdef")
    retained = list(owner.handles)
    owner.close()
    # The ancestor pins join the same one-shot LIFO close; nothing is closed
    # twice and the earlier tests' close contract still holds.
    assert api.closed == list(reversed(retained))
    ancestor_handle = owner.ancestors[0][1]
    assert api.closed.count(ancestor_handle) == 1


def test_workspace_ancestor_junction_fails_closed_before_any_creation():
    api = FakeApi()
    api.names["C:\\private\\gui"] = (1, 5)
    api.junctions.add("C:\\private")
    owner, _ = _workspace(api, root="C:\\private\\gui")
    with pytest.raises(OSError):
        owner.prepare()
    assert not api.creations
    assert owner.handles and not owner.closed and not api.closed
