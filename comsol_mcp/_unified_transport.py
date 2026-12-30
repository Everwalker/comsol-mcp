"""Multiplexed JSON-lines MCP transport for one local or SSH stdio frontend."""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout

_MAX_LINE = 64 * 1024 * 1024  # Allow inline base64 images.
_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def _frame(**fields) -> bytes:
    data = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False,
                      allow_nan=False).encode() + b"\n"
    if len(data) > _MAX_LINE:
        raise ValueError("MCP frame too large")
    return data


class _Channel:
    """One process generation. Never move pending work to a new generation."""

    def __init__(self, command, env):
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.outbox = queue.SimpleQueue()
        self.pending: dict[int, Future] = {}
        self.next_id = 1
        self.process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            self.outbox.put(_frame(id=0, method="initialize", params={
                "protocolVersion": _PROTOCOLS[0], "capabilities": {},
                "clientInfo": {"name": "comsol-unified", "version": "0.4.0"},
            }))
            for target in (self._write, self._read):
                threading.Thread(target=target, daemon=True).start()
        except Exception:
            self.close()
            raise

    def _write(self):
        # A blocked pipe must not prevent a caller from expiring the channel.
        try:
            with self.process.stdin as stream:
                while (data := self.outbox.get()) is not None:
                    if self.closed.is_set():
                        return
                    stream.write(data)
                    stream.flush()
        except Exception:
            self.close()

    def _read(self):
        try:
            with self.process.stdout as stream:
                while not self.closed.is_set():
                    line = stream.readline(_MAX_LINE + 1)
                    if len(line) > _MAX_LINE or not line.endswith(b"\n"):
                        return
                    message = json.loads(line)
                    if message.get("jsonrpc") != "2.0":
                        return
                    if "method" in message:
                        if "id" in message:
                            reply = ({"result": {}} if message["method"] == "ping" else
                                     {"error": {"code": -32601, "message": "Unsupported method"}})
                            self.outbox.put(_frame(id=message["id"], **reply))
                        continue
                    key = message["id"]
                    if type(key) is not int:
                        return
                    result = message.get("result")
                    if not self.ready.is_set():
                        # FastMCP advertises the SDK version. The gateway checks code_identity.
                        if (key != 0 or "error" in message or not isinstance(result, dict)
                                or result.get("protocolVersion") not in _PROTOCOLS):
                            return
                        self.outbox.put(_frame(method="notifications/initialized", params={}))
                        self.ready.set()
                        continue
                    if "error" not in message and not isinstance(result, dict):
                        return
                    with self.lock:
                        future = self.pending.pop(key)
                        if "error" in message:
                            future.set_exception(RuntimeError("MCP request failed"))
                        else:
                            future.set_result(result)
        except Exception:
            # Never forward untrusted protocol text or process diagnostics.
            pass
        finally:
            self.close()

    def call(self, name, arguments, deadline):
        if self.ready.wait(max(0, deadline - time.monotonic())):
            with self.lock:
                key = self.next_id
                self.next_id += 1
            try:
                data = _frame(id=key, method="tools/call",
                              params={"name": name, "arguments": arguments})
            except Exception:
                raise ValueError("Invalid or oversized MCP request") from None
            with self.lock:
                if self.closed.is_set():
                    raise ConnectionError("MCP frontend disconnected")
                if time.monotonic() < deadline:
                    future = self.pending[key] = Future()
                    self.outbox.put(data)
                else:
                    future = None
            if future is not None:
                try:
                    return future.result(max(0, deadline - time.monotonic()))
                except FutureTimeout:
                    pass
        self.close()
        raise TimeoutError("MCP frontend timed out")

    def close(self):
        with self.lock:
            if self.closed.is_set():
                return
            self.closed.set()
            self.ready.set()
            self.outbox.put(None)
            for future in self.pending.values():
                future.set_exception(ConnectionError("MCP frontend disconnected"))
            self.pending.clear()
        # Only the direct stdio child. Never signal a process group or stop jobs.
        try:
            self.process.terminate()
            self.process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class StdioBackend:
    def __init__(self, command: list[str], env: dict[str, str]):
        self._command = command.copy()
        self._env = env.copy()
        self._lock = threading.Lock()
        self._preflight = None
        self._channel: _Channel | None = None

    def set_preflight(self, check):
        """Run a read-only identity check once per process generation."""
        self._preflight = check

    def call(self, name: str, arguments: dict, timeout: float = 300) -> dict:
        deadline = time.monotonic() + timeout
        with self._lock:
            if self._channel is None or self._channel.closed.is_set():
                try:
                    candidate = _Channel(self._command, self._env)
                    if self._preflight:
                        try:
                            self._preflight(candidate.call("server_info", {}, min(deadline, time.monotonic()+90)))
                        except Exception:
                            candidate.close()
                            raise
                    self._channel = candidate
                except Exception:
                    raise ConnectionError("Cannot start MCP frontend") from None
            channel = self._channel
        return channel.call(name, arguments, deadline)

    def close(self):
        with self._lock:
            channel, self._channel = self._channel, None
        if channel is not None:
            channel.close()
