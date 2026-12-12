"""Exercise the production progress lifecycle on Windows without starting COMSOL."""
import base64
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from comsol_mcp._comsol_progress_capture import ComsolProgressCapture
from comsol_mcp._execution_contract import ExecutionContractError


@unittest.skipUnless(os.name == "nt", "requires native Windows handle sharing")
class WindowsProgress(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="mcp-win-progress-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / "项目 with spaces"
        self.root.mkdir()
        self.events = []
        self.stream = None

    def sink(self, path):
        if path is not None:
            self.stream = open(path, "wb")
            self.addCleanup(self.stream.close)
            return {"active": True}
        self.stream.close()
        return {"active": False, "disabled": True}

    def capture(self, operation):
        execution = dict(project_id="p", session_id="s", model_ref={"model_tag": "m"},
                         expected_revision=1)
        metadata = dict(execution=execution, operation=operation)
        op = dict(operation_id="op", request_id="r", idempotency_key="k",
                  request_hash="a" * 64, metadata=metadata)
        job = dict(operation_id="op", job_id="job", metadata=metadata, operation=op)
        store = SimpleNamespace(operation_job=lambda _: job,
                                add_event=lambda _, name, data: self.events.append((name, data)))
        worker = SimpleNamespace(client=lambda: SimpleNamespace(set_progress_log=self.sink))
        return ComsolProgressCapture(worker, store, self.root, operation_id="op",
                                     operation=operation, execution=execution,
                                     model_ref=execution["model_ref"], model_revision=1)

    def test_sink_close_read_and_remove(self):
        for operation in ("study.run", "mesh.convergence_study"):
            with self.subTest(operation=operation):
                self.events.clear()
                payload = b"step\n" * 2200
                with self.capture(operation):
                    self.stream.write(payload)
                chunks = [base64.b64decode(v["content_base64"]) for k, v in self.events
                          if k == "COMSOLProgressChunk"]
                self.assertEqual(b"".join(chunks), payload)
                self.assertTrue(self.events[-1][1]["cleanup_verified"])
                self.assertEqual(list(self.root.iterdir()), [])

    def test_unreleased_writer_retains_progress(self):
        with self.assertRaises(ExecutionContractError) as caught:
            with self.capture("study.run") as capture:
                writer = open(capture.log_path, "ab")
                self.addCleanup(writer.close)
                writer.write(b"still in use")
                writer.flush()
        self.assertEqual(caught.exception.code, "EXECUTION_STATE_UNKNOWN")
        self.assertFalse(caught.exception.details["cleanup_verified"])
        self.assertTrue(capture.log_path.exists())
