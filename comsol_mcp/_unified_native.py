"""Prefer native tools for official COMSOL 2027 Java shell and live solver controls.
Only win2027 is supported. Start explicitly and retain the ID in this session.
Closing the gateway detaches the frontend. Only an explicit discard stops the owner.
"""
import json
import re
import subprocess
import threading
import time

from mcp import types

from ._unified_transport import StdioBackend
from ._code_identity import LOADED_CODE_IDENTITY

_DESCRIPTIONS = {
    "native_session": "Start the official session first. Pass its instance_id for status or stop. "
                      "Save work before stop, which requires discard=true and loses unsaved changes.",
    "native_java_shell": "Prefer for official Java API work. Read native_get_agent_instructions first. "
                         "Code can modify the model. Never replay an uncertain call.",
    "native_get_model_java_history": "Inspect the current model's Java history before editing.",
    "native_get_agent_instructions": "Read official usage instructions before writing Java code.",
    "native_get_solver_log": "Read the last lines of solver output, including during a solve.",
    "native_cancel_command": "Request cancellation during a command. Verify interruption separately.",
    "native_stop_command": "Request a command stop during execution. This does not close the session "
                           "or guarantee interruption.",
}
NAMES = frozenset(_DESCRIPTIONS)
_ID = r"^[0-9a-f]{32}$"


def tools() -> list[types.Tool]:
    result = []
    for name, description in _DESCRIPTIONS.items():
        props = {"instance_id": {"type": "string", "pattern": _ID}}
        if name == "native_java_shell":
            props["code"] = {"type": "string", "minLength": 1}
        elif name == "native_get_solver_log":
            props["lines"] = {"type": "integer", "minimum": 1}
        elif name == "native_session":
            props.update(action={"type": "string", "enum": ["start", "status", "stop"]},
                         discard={"type": "boolean"})
        schema = dict(type="object", properties=props, additionalProperties=False,
                      required=["action"] if name == "native_session" else list(props))
        result.append(types.Tool(name=name, description="win2027 only. " + description,
                                 inputSchema=schema))
    return result


def _reply(**data):
    return types.CallToolResult(isError=not data["success"], structuredContent=data,
                                content=[types.TextContent(type="text", text=json.dumps(data))])


def _error(message):
    return _reply(success=False, status="ERROR", error=message)


class Native:
    def __init__(self, commands: dict[str, list[str]], env: dict[str, str]):
        self._commands = {key: list(argv) for key, argv in commands.items()}
        self._env = env.copy()
        self._lock = threading.RLock()
        self._instance = None
        self._backend = None
        self._active = 0

    def _detach(self):
        backend, self._backend = self._backend, None
        if backend is not None:
            backend.close()

    def close(self):
        with self._lock:
            self._instance = None
            self._detach()

    def _control(self, action):
        body = {"instance_id": self._instance, "discard": True} if action == "stop" else {}
        proc = subprocess.run(self._commands[action], env=self._env, input=json.dumps(body) + "\n",
                              encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout={"start": 180, "status": 30, "stop": 75}[action], check=True)
        receipt = json.loads(proc.stdout)
        if (not isinstance(receipt, dict) or type(receipt.get("success")) is not bool
                or (receipt["success"] and receipt.get("code_identity") != LOADED_CODE_IDENTITY)
                or receipt.get("status") not in ("READY", "STARTING", "STOPPED", "ERROR")):
            raise ValueError("Invalid lifecycle receipt")
        return receipt

    def _probe(self, instance):
        deadline = time.monotonic() + 75
        backend = StdioBackend([*self._commands["stdio"], instance], self._env)
        try:
            for name, args in (("get-agent-instructions", {}), ("java-shell", {"code": "model.label()"})):
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    result = types.CallToolResult.model_validate(backend.call(name, args, timeout=remaining))
                    text = "".join(c.text for c in result.content if c.type == "text").strip()
                    if (text and not result.isError and
                            (not args or not re.search(r"exception|client.required|not connected|"
                                                       r"no .*client|client.*(?:must|required|connect)|^error", text, re.I))):
                        break
                    time.sleep(max(0, min(5, deadline - time.monotonic())))
        except Exception:
            backend.close()
            raise
        self._backend = backend
        self._instance = instance

    def _session(self, args):
        action = args.get("action")
        if action == "start":
            if set(args) != {"action"}:
                return _error("Start takes only action")
            if self._backend is not None:
                return _error("Already started. Check status before stopping")
        elif action in ("status", "stop"):
            if not self._instance or args.get("instance_id") != self._instance:
                return _error("Expected instance_id from this session's start")
            if action == "stop" and args.get("discard") is not True:
                return _error("Stop requires discard=true")
            if args.keys() - {"action", "instance_id", "discard"}:
                return _error("Unexpected session arguments")
        else:
            return _error("Unknown session action")
        if action != "status" and self._active:
            return _error("Busy. Check the running command")
        if action == "stop":
            self._detach()
        receipt = self._control(action)
        instance = receipt.get("instance_id")
        status = receipt["status"]
        if action != "start" and instance != self._instance:
            self.close()
            return _error("Instance mismatch. Check owner state")
        if not receipt["success"] or status == "ERROR":
            return _reply(**{**receipt, "success": False})
        if action == "start":
            if (status != "READY" or not isinstance(instance, str)
                    or not re.fullmatch(_ID, instance)
                    or (self._instance and instance != self._instance)):
                return _error("Expected READY and matching instance_id")
            self._instance = instance
            try:
                self._probe(instance)
            except Exception:
                return _reply(success=False, status="NOT_READY", instance_id=instance,
                              error="Official Desktop not ready or already attached. Verify owner before stopping.")
        elif status == "STOPPED":
            self.close()
        elif action == "stop":
            return _error("Stop unconfirmed. Check status")
        elif status != "READY":
            self._detach()
        return _reply(**receipt)

    def call(self, name: str, args: dict) -> types.CallToolResult:
        if name not in NAMES or not isinstance(args, dict):
            return _error("Invalid native request")
        with self._lock:
            if name == "native_session":
                try:
                    return self._session(args)
                except Exception:
                    return _error("Lifecycle or readiness check failed. Owner state unknown")
            backend = self._backend
            if backend is None or args.get("instance_id") != self._instance:
                return _error("Start first and use the returned instance_id")
            params = dict(args)
            del params["instance_id"]
            if name == "native_java_shell":
                if set(params) != {"code"} or not isinstance(params["code"], str) or not params["code"].strip():
                    return _error("Expected Java code")
            elif name == "native_get_solver_log":
                if set(params) != {"lines"} or type(params["lines"]) is not int or params["lines"] < 1:
                    return _error("Expected a positive integer line count")
            elif params:
                return _error("Unexpected native arguments")
            self._active += 1
        try:
            raw = backend.call(name.removeprefix("native_").replace("_", "-"), params)
            return types.CallToolResult.model_validate(raw)
        except Exception:
            with self._lock:
                if backend is self._backend:
                    self._detach()
            return _error("Command outcome unknown. Do not replay. Check status and start explicitly")
        finally:
            with self._lock:
                self._active -= 1
