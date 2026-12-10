"""Pinned, handle-relative workspace for a Windows private-desktop launch."""
from __future__ import annotations

import ntpath
from typing import Any, Callable


def _open_traversal_pin(api: Any, parent_handle: Any, part: str) -> Any:
    """One share-checked traversal pin opened relative to a retained parent.

    Reuses the publication adapter's verified relative NtCreateFile open
    (bound to RootDirectory, OBJ_CASE_INSENSITIVE|OBJ_DONT_REPARSE, and a
    directory share mode that already omits FILE_SHARE_DELETE) and
    additionally requests FILE_LIST_DIRECTORY, a file-access right that
    enters the object's share-access table so the held pin blocks renames.
    """
    return api._open_relative(parent_handle, part, directory=True, list_directory=True)


class WindowsGuiImageAncestorPins:
    """Retain every ancestor directory object of the pinned GUI image.

    The gateway opens the drive root through CreateFileW, then each further
    component relative to the retained parent with OBJ_DONT_REPARSE, always
    requesting FILE_TRAVERSE and a share mode that omits FILE_SHARE_DELETE.
    While a pin is held the OS refuses any rename or delete of that directory
    object, closing the ancestor-swap window in which CreateProcess could
    resolve the pinned image name to a different file.  Handles close only in
    a proven release or a determinate pre-effect refusal, each exactly once;
    an unconfirmed close leaves every remaining original handle retained.
    """

    def __init__(self, image_path: str, *, gateway: Any):
        self.image_path = str(image_path)
        self.gateway = gateway
        self.handles: list[Any] = []
        self.identities: list[dict] = []
        self.closed = False

    def prepare(self) -> None:
        if self.handles or self.closed:
            raise RuntimeError("image ancestor pins are one-shot")
        self.handles, self.identities = self.gateway.open_image_ancestor_pins(self.image_path)

    def last_pin(self) -> Any:
        if not self.handles or self.closed:
            raise RuntimeError("image ancestor pins are not active")
        return self.handles[-1]

    def volume_serials(self) -> tuple[int, ...]:
        if not self.identities:
            return ()
        return tuple(int(row["volume_serial"]) for row in self.identities)

    def close(self) -> None:
        if self.closed:
            return
        # Each close removes its entry only on success, so an unconfirmed
        # close raises with the remaining original handles still retained.
        self.gateway.close_image_pins(self.handles)
        if self.handles:
            raise RuntimeError("image ancestor pin close is unconfirmed; originals retained")
        self.closed = True


class WindowsGuiWorkspacePins:
    """Retain a verified private root and exclusively created child directories.

    The Windows publication adapter opens each ancestor without delete sharing
    and creates each child relative to the retained parent handle.  Callers
    must keep this object alive until the GUI has exited; no destructor closes
    handles on an unknown outcome.
    """

    def __init__(self, root: str, *, api: Any, verify: Callable[..., dict]):
        self.root = str(root)
        self.api = api
        self.verify = verify
        self.handles: list[Any] = []
        self.identities: list[tuple[str, Any, tuple[int, int]]] = []
        self.ancestors: list[tuple[str, Any]] = []
        self.root_identity: dict | None = None
        self.writer: Any = None
        self.created = False
        self.closed = False

    def _remember(self, path: str, handle: Any) -> Any:
        self.handles.append(handle)
        identity, _ = self.api.info(handle, directory=True)
        if self.api.named_identity(path, directory=True) != identity:
            raise RuntimeError("workspace directory name differs from its retained handle")
        self.identities.append((path, handle, identity))
        return handle

    def prepare(self) -> None:
        if self.handles or self.closed:
            raise RuntimeError("workspace preparation is one-shot")
        evidence = self.verify(self.root, directory=True)
        root_identity = evidence.get("identity") if isinstance(evidence, dict) else None
        if not isinstance(root_identity, dict):
            raise RuntimeError("workspace root has no verified identity")
        chain = self.api.open_security_path(self.root, directory=True)
        if not chain:
            raise RuntimeError("workspace root returned an empty pinned chain")
        self.handles.extend(chain)
        actual, _ = self.api.info(chain[-1], directory=True)
        if actual != (root_identity.get("device"), root_identity.get("inode")):
            raise RuntimeError("workspace root identity changed after private ACL verification")
        drive, tail = ntpath.splitdrive(self.root.replace("/", "\\"))
        if not drive or not tail.startswith("\\"):
            raise RuntimeError("workspace root is not an absolute local drive path")
        # The READ_CONTROL chain above verifies ACLs but never enters the
        # share-access table, so it does not by itself block renames.  Pin
        # each intermediate component (the root itself is pinned by the
        # writer below) relative to its retained parent with a share-checked
        # traversal right and no delete sharing.
        components = [part for part in tail[1:].split("\\") if part]
        if len(chain) - 1 != len(components):
            raise RuntimeError("workspace root chain does not match its components")
        # Joining a bare drive letter is drive-relative in ntpath; start from
        # the root form so names match the chain-verified paths exactly.
        ancestor_path = drive + "\\"
        for index, part in enumerate(components[:-1]):
            pin = _open_traversal_pin(self.api, chain[index], part)
            self.handles.append(pin)
            pinned, _ = self.api.info(pin, directory=True)
            chain_identity, _ = self.api.info(chain[index + 1], directory=True)
            if pinned != chain_identity:
                raise RuntimeError("workspace ancestor pin is not the chain-verified directory")
            ancestor_path = ntpath.join(ancestor_path, part)
            if self.api.named_identity(ancestor_path, directory=True) != pinned:
                raise RuntimeError("workspace ancestor pin name identity drifted")
            self.ancestors.append((ancestor_path, pin))
        leaf = ntpath.basename(self.root.rstrip("\\/"))
        if len(chain) == 1:
            writer = self.api.open(drive + "\\", directory=True, add_directory=True,
                                   read_control=True)
        else:
            writer = self.api.open_child_directory(chain[-2], leaf, add_directory=True)
        self._remember(self.root, writer)
        if self.identities[-1][2] != actual:
            raise RuntimeError("workspace writer is not the verified private root")
        self.root_identity = dict(root_identity)
        self.verify(self.root, directory=True, expected_identity=self.root_identity)
        self.writer = writer

    def create(self, leaf: str) -> dict[str, str]:
        if self.writer is None or self.created or self.closed:
            raise RuntimeError("workspace creation requires the original prepared owner")
        if (not isinstance(leaf, str) or not leaf.startswith("launch_")
                or len(leaf) != len("launch_") + 16
                or any(char not in "0123456789abcdef" for char in leaf[len("launch_"):])):
            raise ValueError("workspace launch name is not canonical")
        # Mark before any native creation: a failed call may still have made
        # an object or produced an unclassified output handle.
        self.created = True
        root_path = ntpath.join(self.root, leaf)
        launch = self._remember(root_path,
                                self.api.create_child_directory(self.writer, leaf, add_directory=True))
        paths = {"root": root_path}
        for name in ("prefs", "tmp", "cwd"):
            path = ntpath.join(root_path, name)
            self._remember(path, self.api.create_child_directory(launch, name))
            paths[name] = path
        profile_path = ntpath.join(root_path, "profile")
        profile = self._remember(profile_path,
                                 self.api.create_child_directory(launch, "profile", add_directory=True))
        for name in ("Roaming", "Local"):
            path = ntpath.join(profile_path, name)
            self._remember(path, self.api.create_child_directory(profile, name))
            paths[name] = path
        self.recheck()
        return paths

    def recheck(self) -> None:
        if self.writer is None or self.root_identity is None or self.closed:
            raise RuntimeError("workspace pins are not active")
        self.verify(self.root, directory=True, expected_identity=self.root_identity)
        for path, handle, expected in self.identities:
            actual, _ = self.api.info(handle, directory=True)
            if actual != expected or self.api.named_identity(path, directory=True) != expected:
                raise RuntimeError("workspace directory identity or reparse state changed")

    def close(self) -> None:
        if self.closed:
            return
        # Remove an entry only after its own close succeeds. A partial failure
        # therefore retains every remaining original handle for reconciliation.
        while self.handles:
            handle = self.handles[-1]
            self.api.close(handle)
            self.handles.pop()
        self.closed = True


def new_workspace_pins(root: str) -> WindowsGuiWorkspacePins:
    from ._host_scoped_provider import verify_private_path_security
    from ._windows_parameter_publish import _API

    return WindowsGuiWorkspacePins(root, api=_API(), verify=verify_private_path_security)
