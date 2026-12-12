from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import sys
import struct
import tempfile
from types import ModuleType
import unittest
import zlib
from unittest import mock

from comsol_mcp import _artifact_store as artifact_store
from comsol_mcp import _g3_managed_models as models
from comsol_mcp import _windows_parameter_publish as win_publish
from comsol_mcp._artifact_store import ArtifactStore, artifact_read, authorized_artifact_project_scope
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._g2_artifact_reads import dispatch as dispatch_artifact_read
from comsol_mcp._g3_w18 import _stage_and_publish_image
from comsol_mcp._managed_backend import ManagedBackend
from tests.test_windows_model_publish import _FilesystemAdapter, _Handle, _pin_parent


class FakeWorker:
    def __init__(self, root: Path) -> None:
        self.project_root = root


@unittest.skipUnless(
    os.name == "posix" and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd,
    "POSIX descriptor-relative scoped artifact tests",
)
class ScopedArtifactMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._legacy_before = set(ArtifactStore._REGISTERED_ARTIFACTS)
        self._scoped_before = set(artifact_store._PROJECT_REGISTERED_ARTIFACTS)
        self._identity_before = dict(artifact_store._PROJECT_ARTIFACT_IDENTITIES)
        self._digest_before = dict(artifact_store._PROJECT_ARTIFACT_DIGESTS)
        self._hash_before = dict(artifact_store._WHOLE_FILE_HASH_CACHE)
        with artifact_store._ARTIFACT_REGISTRY_LOCK:
            ArtifactStore._REGISTERED_ARTIFACTS.clear()
            artifact_store._PROJECT_REGISTERED_ARTIFACTS.clear()
            artifact_store._PROJECT_ARTIFACT_IDENTITIES.clear()
            artifact_store._PROJECT_ARTIFACT_DIGESTS.clear()
        artifact_store._WHOLE_FILE_HASH_CACHE.clear()

    def tearDown(self) -> None:
        with artifact_store._ARTIFACT_REGISTRY_LOCK:
            ArtifactStore._REGISTERED_ARTIFACTS.clear()
            ArtifactStore._REGISTERED_ARTIFACTS.update(self._legacy_before)
            artifact_store._PROJECT_REGISTERED_ARTIFACTS.clear()
            artifact_store._PROJECT_REGISTERED_ARTIFACTS.update(self._scoped_before)
            artifact_store._PROJECT_ARTIFACT_IDENTITIES.clear()
            artifact_store._PROJECT_ARTIFACT_IDENTITIES.update(self._identity_before)
            artifact_store._PROJECT_ARTIFACT_DIGESTS.clear()
            artifact_store._PROJECT_ARTIFACT_DIGESTS.update(self._digest_before)
        artifact_store._WHOLE_FILE_HASH_CACHE.clear()
        artifact_store._WHOLE_FILE_HASH_CACHE.update(self._hash_before)

    @staticmethod
    def _tmpdir():
        return tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())

    @staticmethod
    @contextmanager
    def _managed_scope(root: Path, project_id: str):
        class BackendStub:
            _project_root_context = ContextVar(f"test_project_root_{project_id}", default=None)
            _project_root_binding_context = ContextVar(f"test_project_binding_{project_id}", default=None)
            service = None

        state_stub = ModuleType("comsol_mcp._state")

        @contextmanager
        def state_scope(_root):
            yield _root

        state_stub.project_workflow_state_scope = state_scope
        with mock.patch.dict(sys.modules, {"comsol_mcp._state": state_stub}):
            with ManagedBackend.project_root_scope(BackendStub(), root, project_id=project_id):
                yield

    def test_legacy_register_preserves_missing_path_return_and_query_but_does_not_authorize_read(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            target = root / "not-created-yet.bin"
            returned = ArtifactStore.register_artifact(target)
            self.assertEqual(returned, str(target.resolve()))
            self.assertTrue(ArtifactStore.is_registered_artifact(target))
            self.assertFalse(target.exists())

            target.write_bytes(b"synthetic")
            with self._managed_scope(root, "project-A"):
                with self.assertRaises(ExecutionContractError) as error:
                    artifact_read(FakeWorker(root), "", {
                        "artifact_id": str(target), "project_id": "project-A",
                        "require_registered": False, "offset": 0, "length": 4,
                    })
            self.assertEqual(error.exception.code, "ACCESS_VIOLATION")

    def test_replaced_project_root_name_does_not_reuse_the_old_binding_registration(self) -> None:
        from comsol_mcp._project_root import close_binding_releasing, open_project_root_binding

        with self._tmpdir() as temp:
            parent = Path(temp)
            root = parent / "project-root"
            root.mkdir()
            target = root / "artifact.bin"
            target.write_bytes(b"registered bytes")
            binding = open_project_root_binding(root)
            try:
                with authorized_artifact_project_scope("project-A", binding):
                    ArtifactStore.register_artifact(target)
                    moved = parent / "moved-original-root"
                    root.rename(moved)
                    root.mkdir()
                    replacement = root / "artifact.bin"
                    replacement.write_bytes(b"replacement bytes")

                    self.assertFalse(ArtifactStore.is_registered_for_current_project(
                        replacement, worker_root=root,
                    ))
                    with self.assertRaises(ExecutionContractError) as error:
                        artifact_read(FakeWorker(root), "", {
                            "artifact_id": str(replacement), "offset": 0, "length": 4,
                        })
                    self.assertEqual(error.exception.code, "ACCESS_VIOLATION")
            finally:
                close_binding_releasing(binding, None)

    def test_real_path_writers_register_in_current_project_and_block_same_or_nested_path_cross_project(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            nested = root / "nested-project"
            nested.mkdir()

            store = ArtifactStore(root)
            with self._managed_scope(root, "project-A"):
                exported = store.export_field_data(
                    "nested-project/from-export.json", {"values": [1, 2], "status": {"ok": True}}
                )
                target = Path(exported["file_path"])
                self.assertTrue(ArtifactStore.is_registered_artifact(target))
                self.assertTrue(ArtifactStore.is_registered_for_current_project(target, worker_root=root))
                read = artifact_read(FakeWorker(root), "", {
                    "artifact_id": str(target), "project_id": "project-B", "offset": 0, "length": 8,
                })
                self.assertEqual(base64.b64decode(read["data_base64"]), target.read_bytes()[:8])

                # The production W18 image publisher has the same legacy
                # registration call; the authenticated scope adds its project key.
                staging = root / ".render-stage.png"
                image_target = root / "nested-project" / "render.png"
                image_target.parent.mkdir(parents=True, exist_ok=True)
                staging.write_bytes(self._one_pixel_png())
                _stage_and_publish_image(
                    ArtifactStore(root), staging, image_target,
                    allow_overwrite=False, expected_fmt="png",
                )
                self.assertTrue(ArtifactStore.is_registered_for_current_project(image_target, worker_root=root))

            for project_id, current_root in (
                ("project-B", root),
                ("nested-project-B", nested),
            ):
                with self._managed_scope(current_root, project_id):
                    self.assertFalse(ArtifactStore.is_registered_for_current_project(target, worker_root=current_root))
                    with self.assertRaises(ExecutionContractError) as error:
                        artifact_read(FakeWorker(current_root), "", {
                            "artifact_id": str(target), "project_id": "project-A", "offset": 0, "length": 4,
                        })
                self.assertEqual(error.exception.code, "ACCESS_VIOLATION")

            ArtifactStore.unregister_artifact(target)
            self.assertFalse(ArtifactStore.is_registered_artifact(target))
            with self._managed_scope(root, "project-A"):
                self.assertFalse(ArtifactStore.is_registered_for_current_project(target, worker_root=root))

    @staticmethod
    def _one_pixel_png() -> bytes:
        def chunk(kind: bytes, payload: bytes) -> bytes:
            return (struct.pack(">I", len(payload)) + kind + payload
                    + struct.pack(">I", binascii.crc32(kind + payload) & 0xFFFFFFFF))

        header = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
        scanline = b"\x00\x11\x22\x33\xff"
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                + chunk(b"IDAT", zlib.compress(scanline)) + chunk(b"IEND", b""))

    def test_g2_public_inspect_uses_project_authority_without_forcing_outer_project(self) -> None:
        class FakeAuthority:
            def __init__(self, root: Path) -> None:
                self.root = root
                self.calls = []

            def authorize_operation(self, project_id: str, permission: str):
                self.calls.append((project_id, permission))
                return {"project_id": project_id, "workspace": str(self.root)}

        class FakeStore:
            def __init__(self, artifact_id: str, record: dict):
                self.artifact_id = artifact_id
                self.record = record

            def get_project_artifact_metadata(self, artifact_id, *, project_id, **_scope):
                return self.record if project_id == "project-A" and artifact_id == self.artifact_id else None

            def get_operation(self, _operation_id):
                return None

            def operation_job(self, _operation_id):
                return None

        with self._tmpdir() as temp:
            root = Path(temp)
            digest = hashlib.sha256(b"fake artifact").hexdigest()
            record = {
                "schema_version": 2,
                "artifact_id": digest,
                "sha256": digest,
                "path": f"g2_artifacts/registered/{digest}.bin",
                "size": 13,
                "file_identity": {"device": 1, "inode": 2, "size": 13, "mtime_ns": 4},
                "role": "synthetic",
                "classification": "test-only",
            }

            class FakeDaemon:
                pass

            daemon = FakeDaemon()
            daemon.project_authority = FakeAuthority(root)
            daemon.store = FakeStore(digest, record)

            with mock.patch("comsol_mcp._g2_artifact_reads._capture_project_host",
                            return_value=("e" * 64, set(), [], None)), \
                 mock.patch("comsol_mcp._g2_artifact_reads._recheck_project_host"), \
                 mock.patch("comsol_mcp._artifact_store.resolve_registered_artifact",
                            return_value={"sha256": digest, "size": 13, "path": str(root / "fake.bin"),
                                          "relative_path": record["path"]}):
                result = dispatch_artifact_read(
                    daemon, "artifact.inspect",
                    {"project_id": "project-A", "artifact_id": digest},
                    {"request_id": "synthetic-request"},
                )
                self.assertEqual(result["data"]["project_id"], "project-A")
                self.assertEqual(daemon.project_authority.calls,
                                 [("project-A", "inspect"), ("project-A", "inspect")])

                with self.assertRaises(ExecutionContractError) as mismatch:
                    dispatch_artifact_read(
                        daemon, "artifact.inspect",
                        {"project_id": "project-A", "artifact_id": digest},
                        {"project_id": "project-B"},
                    )
                self.assertEqual(mismatch.exception.code, "PROJECT_IDENTITY_MISMATCH")

                # Same workspace path does not make project B inherit A's row.
                with self.assertRaises(ExecutionContractError) as cross_project:
                    dispatch_artifact_read(
                        daemon, "artifact.inspect",
                        {"project_id": "project-B", "artifact_id": digest},
                        {"project_id": "project-B"},
                    )
                self.assertEqual(cross_project.exception.code, "ARTIFACT_NOT_FOUND")

    def test_fake_windows_metadata_cannot_reuse_a_stale_whole_file_hash(self) -> None:
        with self._tmpdir() as temp:
            path = Path(temp) / "same-inode.bin"
            path.write_bytes(b"AAAA1111")
            old_mtime = path.stat().st_mtime_ns
            artifact_store._WHOLE_FILE_HASH_CACHE.clear()

            with mock.patch.object(artifact_store.sys, "platform", "win32"):
                first = artifact_store._read_pinned_chunk(path, 0, 4)
                first_identity = artifact_store._file_identity(path.stat())
                with path.open("r+b") as handle:
                    handle.seek(0)
                    handle.write(b"BBBB2222")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.utime(path, ns=(path.stat().st_atime_ns, old_mtime))
                second_identity = artifact_store._file_identity(path.stat())
                second = artifact_store._read_pinned_chunk(path, 0, 4)

            self.assertEqual(first_identity, second_identity)
            self.assertEqual(first["whole_file_sha256"], hashlib.sha256(b"AAAA1111").hexdigest())
            self.assertEqual(second["whole_file_sha256"], hashlib.sha256(b"BBBB2222").hexdigest())
            self.assertEqual(second["data_bytes"], b"BBBB")
            self.assertNotEqual(first["whole_file_sha256"], second["whole_file_sha256"])

    def test_fake_windows_chunk_and_digest_come_from_the_same_stream_pass(self) -> None:
        with self._tmpdir() as temp:
            path = Path(temp) / "rewrite-during-read.bin"
            path.write_bytes(b"AAAA1111")
            original_mtime = path.stat().st_mtime_ns
            handle = path.open("rb")
            before = os.fstat(handle.fileno())

            class RewriteAtEof:
                changed = False

                def read(self, size=-1):
                    block = handle.read(size)
                    if block == b"" and not self.changed:
                        path.write_bytes(b"BBBB2222")
                        os.utime(path, ns=(path.stat().st_atime_ns, original_mtime))
                        self.changed = True
                    return block

                def fileno(self):
                    return handle.fileno()

                def seek(self, *args):
                    return handle.seek(*args)

                def close(self):
                    handle.close()

            artifact_store._WHOLE_FILE_HASH_CACHE.clear()
            with mock.patch.object(artifact_store.sys, "platform", "win32"), \
                 mock.patch.object(artifact_store, "_open_pinned_artifact",
                                  return_value=(RewriteAtEof(), before)):
                result = artifact_store._read_pinned_chunk(path, 0, 4)

            self.assertTrue(path.read_bytes().startswith(b"BBBB"))
            self.assertEqual(result["data_bytes"], b"AAAA")
            self.assertEqual(result["whole_file_sha256"], hashlib.sha256(b"AAAA1111").hexdigest())

    @staticmethod
    @contextmanager
    def _at_overwrite(action):
        # Inject at the actual commit boundary on both sides of the regression.
        replace, exchange = os.replace, models._exchange_names
        with mock.patch.object(artifact_store.os, "replace", side_effect=lambda *a: action(lambda: replace(*a))), \
                mock.patch.object(models, "_exchange_names", side_effect=lambda *a: action(lambda: exchange(*a))):
            yield

    def test_authorized_field_overwrite_publishes_verified_bytes(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            for fmt in ("json", "csv"):
                target = root / ("field." + fmt)
                target.write_bytes(b"old value")
                with self._managed_scope(root, "project-A"):
                    result = ArtifactStore(root).export_field_data(
                        target.name, {"values": [9], "status": {"ok": True}}, fmt=fmt, allow_overwrite=True)
                    self.assertEqual(result["file_path"], str(target))
                    self.assertTrue(ArtifactStore.is_registered_for_current_project(target, worker_root=root))
                self.assertNotEqual(target.read_bytes(), b"old value")
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), result["sha256"])
                self.assertEqual(list(root.glob(f".{target.name}.*")), [])

    def test_overwrite_check_to_replace_race_preserves_concurrent_bytes(self) -> None:
        for change in ("write", "same_size_restored_mtime", "rename"):
            with self.subTest(change=change), self._tmpdir() as temp:
                root = Path(temp)
                target = root / "replace-race.json"
                target.write_bytes(b"old value")
                writer = b"new value" if change == "same_size_restored_mtime" else b"concurrent writer"
                injected = False

                def race_before_commit(commit):
                    nonlocal injected
                    if not injected:
                        injected = True
                        if change == "rename":
                            other = root / "other"
                            other.write_bytes(writer)
                            os.rename(other, target)
                        else:
                            before = target.stat()
                            target.write_bytes(writer)
                            if change == "same_size_restored_mtime":
                                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                    return commit()

                with self._at_overwrite(race_before_commit):
                    try:
                        with self.assertRaises(ExecutionContractError) as error:
                            ArtifactStore(root).export_field_data(
                                target.name, {"values": [9], "status": {"ok": True}}, allow_overwrite=True)
                    finally:
                        self.assertTrue(injected)
                        self.assertEqual(target.read_bytes(), writer)
                self.assertEqual(error.exception.code, "DESTINATION_CHANGED")
                self.assertEqual(error.exception.details["final_state"], "ROLLED_BACK")
                self.assertFalse(error.exception.safe_retry)
                self.assertFalse(ArtifactStore.is_registered_artifact(target))
                self.assertEqual(list(root.glob(f".{target.name}.*")), [])

    def test_overwrite_interrupted_rollback_preserves_both_names(self) -> None:
        for failure in ("rollback_failure", "later_writer", "during_rollback"):
            with self.subTest(failure=failure), self._tmpdir() as temp:
                root = Path(temp)
                target = root / "race.json"
                target.write_bytes(b"old value")
                calls = 0

                def interrupt(commit):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        target.write_bytes(b"first writer")
                        commit()
                        if failure == "later_writer":
                            target.write_bytes(b"later writer")
                        return
                    if failure == "rollback_failure":
                        raise OSError("rollback interrupted")
                    target.write_bytes(b"later writer")
                    commit()

                with self._at_overwrite(interrupt), self.assertRaises(ExecutionContractError) as error:
                    ArtifactStore(root).export_field_data(
                        target.name, {"values": [9], "status": {"ok": True}}, allow_overwrite=True)
                self.assertEqual(calls, 1 if failure == "later_writer" else 2)
                self.assertEqual(error.exception.code, "ARTIFACT_PUBLISH_UNKNOWN")
                self.assertEqual(error.exception.stage, "post_dispatch")
                self.assertFalse(error.exception.safe_retry)
                details = error.exception.details
                self.assertEqual(details["final_state"], "UNKNOWN")
                self.assertEqual(details["destination"], target.name)
                retained = root / details["staging_path"]
                self.assertFalse(ArtifactStore.is_registered_artifact(target))
                if failure == "rollback_failure":
                    self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), details["sha256"])
                    self.assertEqual(retained.read_bytes(), b"first writer")
                elif failure == "later_writer":
                    self.assertEqual(target.read_bytes(), b"later writer")
                    self.assertEqual(retained.read_bytes(), b"first writer")
                else:
                    self.assertEqual(target.read_bytes(), b"first writer")
                    self.assertEqual(retained.read_bytes(), b"later writer")

    def test_overwrite_parent_swap_keeps_recovery_in_open_directory(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            parent, moved = root / "out", root / "moved"
            parent.mkdir()
            target = parent / "field.json"
            target.write_bytes(b"original")

            def swap_parent(commit):
                parent.rename(moved)
                parent.mkdir()
                target.write_bytes(b"foreign")
                return commit()

            with self._at_overwrite(swap_parent), self.assertRaises(ExecutionContractError) as error:
                ArtifactStore(root).export_field_data(
                    "out/field.json", {"values": [9], "status": {"ok": True}}, allow_overwrite=True)
            self.assertEqual(error.exception.code, "ARTIFACT_PUBLISH_UNKNOWN")
            self.assertFalse(error.exception.safe_retry)
            details = error.exception.details
            self.assertEqual(details["parent_identity"], [moved.stat().st_dev, moved.stat().st_ino])
            self.assertEqual((moved / Path(details["staging_path"]).name).read_bytes(), b"original")
            self.assertEqual(hashlib.sha256((moved / target.name).read_bytes()).hexdigest(), details["sha256"])
            self.assertEqual(list(parent.iterdir()), [target])
            self.assertEqual(target.read_bytes(), b"foreign")
            self.assertFalse(ArtifactStore.is_registered_artifact(target))

    def test_windows_field_overwrite_with_synthetic_handles(self) -> None:
        # Run the actual no-clobber stream publisher. Only the Win32 handle
        # operations and drive path are simulated on private POSIX files.
        class Adapter(_FilesystemAdapter):
            # Python stat and FileIdInfo can carry a different volume identity
            # from the legacy handle API. Never compare across the two.
            @staticmethod
            def _legacy(identity):
                return identity[0] ^ (1 << 40), identity[1]

            def source_fingerprint(self, handle):
                identity, *rest = super().source_fingerprint(handle)
                return self._legacy(identity), *rest

            def info(self, handle):
                identity, size = super().info(handle)
                return self._legacy(identity), size

            def child_identity(self, parent, leaf):
                return self._legacy(super().child_identity(parent, leaf))

            def full_identity(self, handle):
                return super().source_fingerprint(handle)[0]

            def relative_full_identity(self, parent, leaf):
                return super().child_identity(parent, leaf)

            def create_owned(self, parent, leaf):
                path = parent / leaf
                path.touch(exist_ok=False)
                return _Handle(path)

            def named_identity(self, path, *, directory):
                st = Path(path).stat()
                return st.st_dev, st.st_ino

            def read_chunk(self, handle, size):
                with handle.path.open("rb") as source:
                    source.seek(getattr(handle, "offset", 0))
                    block = source.read(size)
                    handle.offset = source.tell()
                    return block

            def write(self, handle, block):
                with handle.path.open("ab") as stream:
                    stream.write(block)

            def flush(self, handle):
                with handle.path.open("ab") as stream:
                    os.fsync(stream.fileno())

            def open_existing_for_delete(self, parent, leaf):
                if leaf == target.name:
                    if fault == "unavailable":
                        raise OSError("no exclusive handle")
                    if fault == "changed":
                        stamp = target.stat()
                        target.write_bytes(b"new value")
                        os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                return super().open_existing_for_delete(parent, leaf)

            def rename(self, handle, parent, leaf):
                renames.append(leaf)
                if leaf == target.name and fault == "collision":
                    target.write_bytes(b"foreign writer")
                super().rename(handle, parent, leaf)
                if leaf != target.name and fault == "lost_ack":
                    raise OSError("backup rename acknowledgement lost")

            def open_source_for_snapshot(self, parent, leaf):
                if fault == "after_publish":
                    target.write_bytes(b"foreign writer")
                    raise OSError("published file no longer held")
                return super().open_existing_for_delete(parent, leaf)

        for fault in ("ok", "changed", "unavailable", "lost_ack", "collision", "after_publish"):
            with self.subTest(fault=fault), self._tmpdir() as temp:
                root = Path(temp)
                target = root / "field.json"
                target.write_bytes(b"old value")
                renames = []
                api = Adapter()

                def pin(root, destination, *, add_file=True, _api=None):
                    return _pin_parent(root, destination, add_file=add_file, _api=api)

                with self._managed_scope(root, "project-A"), \
                        mock.patch.object(artifact_store.sys, "platform", "win32"), \
                        mock.patch.object(win_publish, "pinned_parent", side_effect=pin), \
                        mock.patch.object(win_publish, "validate_paths", return_value=(str(root), (target.name,))), \
                        mock.patch.object(os, "replace", side_effect=AssertionError("blind overwrite")):
                    def export():
                        return ArtifactStore(root).export_field_data(
                            target.name, {"values": [9], "status": {"ok": True}}, allow_overwrite=True)

                    if fault == "ok":
                        result = export()
                        self.assertEqual(renames[1:], [target.name])
                        self.assertEqual(list(root.iterdir()), [target])
                        self.assertNotEqual(target.read_bytes(), b"old value")
                        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), result["sha256"])
                        self.assertTrue(ArtifactStore.is_registered_artifact(target))
                        self.assertTrue(ArtifactStore.is_registered_for_current_project(target, worker_root=root))
                        continue
                    with self.assertRaises(ExecutionContractError) as error:
                        export()
                self.assertFalse(ArtifactStore.is_registered_artifact(target))
                self.assertFalse(error.exception.safe_retry)
                details = error.exception.details
                stage = root / details["staging_path"]
                self.assertEqual(hashlib.sha256(stage.read_bytes()).hexdigest(), details["sha256"])
                if fault in ("unavailable", "changed"):
                    self.assertEqual(renames, [])
                    self.assertEqual(details["final_state"], "NOT_PUBLISHED")
                    self.assertEqual(error.exception.code, "DESTINATION_CHANGED" if fault == "changed" else "OVERWRITE_UNSAFE")
                    self.assertEqual(target.read_bytes(), b"new value" if fault == "changed" else b"old value")
                    continue
                self.assertEqual(error.exception.code, "ARTIFACT_PUBLISH_UNKNOWN")
                self.assertEqual(error.exception.stage, "post_dispatch")
                self.assertEqual(details["final_state"], "UNKNOWN")
                self.assertFalse(details["safe_retry"])
                self.assertTrue(details["visibility_gap_possible"])
                self.assertFalse(details["atomic_path_replacement"])
                self.assertEqual(details["destination"], target.name)
                self.assertEqual((root / details["recovery_path"]).read_bytes(), b"old value")
                if fault == "lost_ack":
                    self.assertEqual(len(renames), 1)
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(renames[1:], [target.name])
                    self.assertEqual(target.read_bytes(), b"foreign writer")

    def test_unsupported_overwrite_refuses_before_replacement(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            target = root / "unsupported.json"
            target.write_bytes(b"old value")
            with mock.patch.object(artifact_store.sys, "platform", "unsupported"), \
                    self.assertRaises(ExecutionContractError) as error:
                ArtifactStore(root).export_field_data(
                    target.name, {"values": [9], "status": {"ok": True}}, allow_overwrite=True)
            self.assertEqual(error.exception.code, "OVERWRITE_PLATFORM_UNSUPPORTED")
            self.assertEqual(target.read_bytes(), b"old value")
            self.assertEqual(list(root.iterdir()), [target])

    def test_overwrite_exception_after_publication_reports_unknown(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            target = root / "post-publish-failure.json"
            target.write_bytes(b"old value")

            def publish_then_race_and_fail(commit):
                commit()
                target.write_bytes(b"concurrent writer")
                raise OSError("synthetic failure after publication")

            with self._at_overwrite(publish_then_race_and_fail):
                with self.assertRaises(ExecutionContractError) as error:
                    ArtifactStore(root).export_field_data(
                        target.name, {"values": [10], "status": {"ok": True}}, allow_overwrite=True,
                    )

            self.assertEqual(error.exception.code, "ARTIFACT_PUBLISH_UNKNOWN")
            self.assertFalse(error.exception.safe_retry)
            self.assertEqual(error.exception.stage, "post_dispatch")
            self.assertEqual(target.read_bytes(), b"concurrent writer")
            self.assertEqual(list(root.glob(f".{target.name}.backup.*")), [])
            self.assertEqual((root / error.exception.details["staging_path"]).read_bytes(), b"old value")

    def test_overwrite_exception_preserves_uncommitted_staging_bytes(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            target = root / "unconfirmed-overwrite.json"
            target.write_bytes(b"old value")
            with self._at_overwrite(mock.Mock(side_effect=OSError("synthetic interruption"))):
                with self.assertRaises(ExecutionContractError) as error:
                    ArtifactStore(root).export_field_data(
                        target.name, {"values": [10], "status": {"ok": True}}, allow_overwrite=True,
                    )
            self.assertEqual(error.exception.code, "ARTIFACT_PUBLISH_UNKNOWN")
            self.assertEqual(target.read_bytes(), b"old value")
            stage = root / error.exception.details["staging_path"]
            self.assertTrue(stage.is_file())
            self.assertEqual(hashlib.sha256(stage.read_bytes()).hexdigest(), error.exception.details["sha256"])

    def test_no_clobber_exception_after_publication_reports_unknown(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            target = root / "no-clobber-lost-ack.json"
            real_link = os.link

            def publish_then_fail(source, destination):
                real_link(source, destination)
                raise OSError("synthetic failure after link")

            with mock.patch.object(artifact_store.os, "link", side_effect=publish_then_fail):
                with self.assertRaises(ExecutionContractError) as error:
                    ArtifactStore(root).export_field_data(
                        target.name, {"values": [10], "status": {"ok": True}}, allow_overwrite=True,
                    )
            self.assertEqual(error.exception.code, "ARTIFACT_PUBLISH_UNKNOWN")
            self.assertEqual(error.exception.stage, "post_dispatch")
            self.assertFalse(error.exception.safe_retry)
            stage = root / error.exception.details["staging_path"]
            self.assertTrue(stage.is_file())
            self.assertEqual(stage.read_bytes(), target.read_bytes())

    def test_no_clobber_exception_preserves_uncommitted_staging_bytes(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            target = root / "unconfirmed-link.json"
            with mock.patch.object(artifact_store.os, "link", side_effect=OSError("synthetic interruption")):
                with self.assertRaises(ExecutionContractError) as error:
                    ArtifactStore(root).export_field_data(
                        target.name, {"values": [10], "status": {"ok": True}},
                    )
            self.assertEqual(error.exception.code, "ARTIFACT_PUBLISH_UNKNOWN")
            self.assertFalse(error.exception.safe_retry)
            self.assertFalse(target.exists())
            self.assertTrue((root / error.exception.details["staging_path"]).is_file())

    def test_no_clobber_restore_primitive_preserves_concurrent_target_and_backup(self) -> None:
        with self._tmpdir() as temp:
            root = Path(temp)
            target = root / "rollback-target.bin"
            backup = root / "rollback-backup.bin"
            target.write_bytes(b"concurrent writer")
            backup.write_bytes(b"old backup")
            with self.assertRaises(FileExistsError):
                artifact_store._rename_no_clobber(backup, target)
            self.assertEqual(target.read_bytes(), b"concurrent writer")
            self.assertEqual(backup.read_bytes(), b"old backup")


if __name__ == "__main__":
    unittest.main()
