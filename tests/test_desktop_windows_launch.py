"""Session-1 private-desktop COMSOL GUI launch and release paths.

These tests are the software boundary only: no COMSOL process is ever started
and real Session-1 Windows acceptance stays NOT_RUN.  The fakes expose exactly
the call shape the product owner requires from the Win32 primitives, so the
offline suite checks that the enforced WPF flag and the pinned image reach the
OS CreateProcess call, that the pre-Create order (enforce, pin, reauthorize,
mark, desktop DACL pin + readback, Job flag readback) is enforced, that the
owner never treats a constructed argv as an OS receipt, that every post-Create
failure is UNKNOWN with safe_retry false and its raw handles held, and that
release closes handles only after member and exit proofs.
"""
from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import threading
import types
from unittest.mock import patch as env_patch

import pytest

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._desktop_service import (
    AVAILABLE,
    MODEL_BINDING_UNKNOWN,
    DesktopOperationError,
    MetadataOnlyDesktopAdapter,
)
import comsol_mcp._desktop_windows_launch as launch_module
from comsol_mcp._desktop_windows import COMSOL_WPF_HWACCELERATION_DISABLE_FLAG as FLAG
from comsol_mcp._desktop_windows_launch import (
    DESKTOP_RIGHTS_MASK,
    WindowsGuiLaunchPolicy,
    WindowsGuiNativeGateway,
    WindowsSessionOneGuiLaunchOwner,
    load_windows_gui_launch_profile,
)

BACKSLASH = chr(92)
CONFORMING_SID = "S-1-5-21-700-1001"


class FakeWorkspacePins:
    def __init__(self, root):
        self.root = Path(root)
        self.closed = False

    def prepare(self):
        pass

    def create(self, leaf):
        launch_root = self.root / leaf
        launch_root.mkdir(parents=True, exist_ok=False)
        for child in ("prefs", "tmp", "cwd", "profile/Roaming", "profile/Local"):
            (launch_root / child).mkdir(parents=True, exist_ok=False)

    def recheck(self):
        pass

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self):
        self.now_value = 0.0

    def now(self) -> float:
        return self.now_value

    def advance(self, seconds: float) -> None:
        self.now_value += seconds


class FakeGuiGateway:
    """Records every native call in order; mirrors one launch lifecycle faithfully."""

    def __init__(self, *, session=1, station="WinSta0", product_version="6.4.0.293",
                 pid=4242, child_pid=4243, window_after_polls=1, create_error=None,
                 desktop_error=None, sid=CONFORMING_SID, child_sid=None, child_session=None,
                 existing_desktops=(), security_overrides=None, kill_on_close=True,
                 job_readback_error=None, child_image=None, child_identity_mismatch=False,
                 command_line_override=None, unproven_pids=(), desktop_still_present=False,
                 release_keeps_members=False, image_reparse=False, events=None,
                 pin_error=None, relative_open_error=None, pin_close_error=False,
                 pin_volume_mismatch=False):
        self.session = session
        self.station = station
        self.product_version = product_version
        self.pid = pid
        self.child_pid = child_pid
        self.window_after_polls = window_after_polls
        self.create_error = create_error
        self.desktop_error = desktop_error
        self.sid = sid
        self.child_sid = child_sid or sid
        self.child_session = child_session or session
        self.existing_desktops = set(existing_desktops)
        self.security_overrides = dict(security_overrides or {})
        self.kill_on_close = kill_on_close
        self.job_readback_error = job_readback_error
        self.child_image = child_image
        self.child_identity_mismatch = child_identity_mismatch
        self.command_line_override = command_line_override
        self.unproven_pids = set(unproven_pids)
        self.desktop_still_present = desktop_still_present
        self.release_keeps_members = release_keeps_members
        self.image_reparse = image_reparse
        self.events = events
        self.pin_error = pin_error
        self.relative_open_error = relative_open_error
        self.pin_close_error = pin_close_error
        self.pin_volume_mismatch = pin_volume_mismatch
        self._pin_close_raised = False
        self._open_count = 0
        self.calls: list[tuple[str, dict]] = []
        self._pin_paths: dict[int, str] = {}
        self.created_desktops: list[tuple[str, str]] = []
        self.closed: list[str] = []
        self.polls = 0
        self.members: set[int] = set()
        self.open_handles: set[int] = set()
        self.exited = False
        self.close_posted: list[int] | None = None
        self.member_pins: set[int] = set()
        self.last_create: dict = {}
        self.probe_closes = 0
        self._handle_paths: dict[int, str] = {}
        self._next_handle = 100
        self.closed_image_pin_handles: list[int] = []

    def _next(self) -> int:
        self._next_handle += 1
        self.open_handles.add(self._next_handle)
        return self._next_handle

    def _record(self, event: str, **fields) -> None:
        self.calls.append((event, fields))
        if self.events is not None:
            self.events.append("gw:" + event)

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    @property
    def create_process_calls(self) -> list[dict]:
        return [fields for name, fields in self.calls if name == "create_process"]

    def self_session_id(self) -> int:
        self._record("self_session_id")
        return self.session

    def window_station_name(self) -> str:
        self._record("window_station_name")
        return self.station

    def self_token_user_sid(self) -> str:
        self._record("self_token_user_sid")
        return self.sid

    def workspace_pins(self, root):
        return FakeWorkspacePins(root)

    def file_product_version(self, path: str) -> str:
        self._record("file_product_version", path=path)
        return self.product_version

    def open_image(self, path: str) -> int:
        self._open_count += 1
        handle = self._next()
        # Bytes are read from the handle's file, exactly like the real handle:
        # the pinned digest always describes the file this handle names.
        self._handle_paths[handle] = str(path)
        self._record("open_image", path=str(path))
        return handle

    def open_image_ancestor_pins(self, image_path: str):
        """Mirror the real gateway chain: drive-like root then each ancestor.

        The fake keeps the same lifecycle shape as the real pinning gateway:
        one retained handle per ancestor directory object, returned with its
        identity, unwound exactly once on failure (or retained as an
        ambiguous DesktopNativeCallUnknown when configured).
        """
        self._record("open_image_ancestor_pins", path=str(image_path))
        if self.pin_error is not None:
            raise self.pin_error
        # Slice the original path so handle paths stay exact: the digest is
        # later read from the leaf handle's real file, like the real gateway.
        original = str(image_path)
        separator = BACKSLASH if BACKSLASH in original else "/"
        chain: list[str] = []
        current = original
        while True:
            parent = current.rsplit(separator, 1)[0]
            if parent == current:
                break
            if (not parent or parent == separator
                    or (len(parent) == 2 and parent[1] == ":")):
                chain.append(parent or separator)
                break
            chain.append(parent)
            current = parent
        chain.reverse()
        handles = []
        for component in chain:
            handle = self._next()
            self._pin_paths[handle] = component
            handles.append(handle)
        identities = [self._pin_identity(position) for position in range(len(handles))]
        return handles, identities

    def _pin_identity(self, position: int) -> dict:
        return {"volume_serial": 112 if (self.pin_volume_mismatch and position == 0) else 111,
                "file_index": 7000 + position, "size": 0, "attributes": 0x10,
                "reparse_point": False}

    def open_image_relative_to_pin(self, parent_pin, leaf: str) -> int:
        self._record("open_image_relative_to_pin", parent=int(parent_pin), leaf=str(leaf))
        if self.relative_open_error is not None:
            raise self.relative_open_error
        parent = self._pin_paths.get(int(parent_pin))
        assert parent is not None, "relative image open must bind a retained ancestor pin"
        self._open_count += 1
        handle = self._next()
        separator = BACKSLASH if BACKSLASH in parent else "/"
        self._handle_paths[handle] = parent.rstrip(separator) + separator + str(leaf)
        return handle

    def close_image_pins(self, handles) -> None:
        while handles:
            handle = int(handles[-1])
            if self.pin_close_error and not self._pin_close_raised:
                self._pin_close_raised = True
                self.closed.append("image_ancestor_pin_unconfirmed")
                raise OSError("image ancestor pin close is unconfirmed")
            handles.pop()
            self.closed.append("image_ancestor_pin")
            self.closed_image_pin_handles.append(handle)
            self.open_handles.discard(handle)

    def image_sha256_from_handle(self, handle) -> str:
        self._record("image_sha256_from_handle", handle=int(handle))
        data = Path(self._handle_paths[int(handle)]).read_bytes()
        return hashlib.sha256(data).hexdigest()

    def file_identity(self, handle) -> dict:
        handle = int(handle)
        if handle in self._pin_paths:
            return self._pin_identity(list(self._pin_paths).index(handle))
        path = self._handle_paths[int(handle)]
        self._record("file_identity", path=path)
        digest = hashlib.sha256(path.encode("utf-8")).hexdigest()
        # The first open is the pinned image; a later open is the child's copy of
        # that path, which is the handle pair the owner compares.
        is_child = self._open_count > 1
        return {
            "volume_serial": 222 if (self.child_identity_mismatch and is_child) else 111,
            "file_index": int(digest[:8], 16),
            "size": len(Path(path).read_bytes()),
            "attributes": 0x20,
            "reparse_point": self.image_reparse and not is_child,
        }

    def close_file_handle(self, handle) -> None:
        # The pinned image handle belongs to the owner's retained set; the
        # transient child-image probe handle is counted apart, so a test can
        # assert both that nothing leaked and that the pinned handle stayed
        # open through an ACTIVE or HELD launch.
        if int(handle) == self.pinned_image_handle:
            self.closed.append("image_file")
        else:
            self.probe_closes += 1
        self.open_handles.discard(int(handle))

    @property
    def pinned_image_handle(self) -> int:
        return min(self._handle_paths)

    def desktop_exists(self, name: str) -> bool:
        self._record("desktop_exists", name=name)
        return name in self.existing_desktops

    def create_desktop(self, name: str, owner_sid: str) -> int:
        self._record("create_desktop", name=name, owner_sid=owner_sid)
        if self.desktop_error is not None:
            raise self.desktop_error
        self.created_desktops.append((name, owner_sid))
        return self._next()

    def desktop_security(self, handle) -> dict:
        self._record("desktop_security", handle=int(handle))
        security = {
            "name": "COMSOLMCP_GUI_D_" + str(self.created_desktops[-1][0].split("_D_", 1)[1]),
            "owner_sid": self.sid,
            "dacl_present": True,
            "dacl_defaulted": False,
            "dacl_protected": True,
            "ace_count": 1,
            "aces": [{"ace_type": 0, "ace_flags": 0, "mask": DESKTOP_RIGHTS_MASK, "sid": self.sid}],
        }
        security.update(self.security_overrides)
        return security

    def close_desktop(self, handle: int) -> bool:
        self.closed.append("desktop")
        self.open_handles.discard(int(handle))
        return True

    def desktop_absent(self, name: str) -> bool:
        self._record("desktop_absent", name=name)
        return not self.desktop_still_present

    def create_kill_on_close_job(self, name: str):
        self._record("create_kill_on_close_job", name=name)
        return self._next()

    def close_job(self, job) -> None:
        self.closed.append("job")

    def job_kill_on_close_verified(self, job) -> bool:
        self._record("job_kill_on_close_verified")
        if self.job_readback_error is not None:
            raise self.job_readback_error
        return self.kill_on_close

    def job_member_pids(self, job) -> set[int]:
        if self.job_readback_error is not None:
            raise self.job_readback_error
        return set(self.members)

    def create_process(self, image_path, argv, env, cwd, desktop_path) -> dict:
        self._record("create_process", image_path=image_path, argv=list(argv),
                     env=dict(env), cwd=cwd, desktop_path=desktop_path)
        if self.create_error is not None:
            raise self.create_error
        self.last_create = {"image_path": image_path, "argv": list(argv)}
        return {"pid": self.pid, "process_handle": self._next(), "thread_handle": self._next()}

    def assign_to_job(self, job, process_handle) -> None:
        self._record("assign_to_job")
        self.members.add(self.pid)

    def resume_thread(self, thread_handle) -> int:
        self._record("resume_thread")
        self.members.add(self.child_pid)
        return 1

    def close_thread_handle(self, thread_handle) -> None:
        pass

    def process_birth(self, process_handle) -> str:
        self._record("process_birth")
        return "UTC:2026-12-09T00:00:00.000000Z"

    def process_session_id(self, pid: int) -> int:
        return self.child_session

    def process_token_user_sid(self, pid: int) -> str:
        return self.child_sid

    def close_process_handle(self, process_handle) -> None:
        self.closed.append("launcher_process")

    def child_image_path(self, process_handle) -> str:
        self._record("child_image_path")
        return str(self.child_image or self.last_create["image_path"])

    def process_command_line(self, process_handle) -> str:
        self._record("process_command_line")
        if self.command_line_override is not None:
            return self.command_line_override
        image = self.last_create["image_path"]
        return subprocess.list2cmdline([image] + list(self.last_create["argv"][1:]))

    def process_exit_state(self, process_handle) -> dict:
        self._record("process_exit_state")
        if not self.exited:
            return {"exited": False, "exit_code": None}
        return {"exited": True, "exit_code": 0}

    def member_proof(self, pid, allowed_images, session_id, min_birth_unix=None, expected_owner_sid=None) -> dict:
        self._record("member_proof", pid=int(pid), session_id=int(session_id),
                     min_birth_unix=min_birth_unix)
        row = {"pid": int(pid), "image": str(self.last_create["image_path"]),
               "session": int(session_id), "birth_utc": "UTC:2026-12-09T00:00:00.000000Z",
               "birth_unix": 1767000000.0, "token_user_sid": self.sid}
        if int(pid) in self.unproven_pids:
            row.update(proven=False, reason="image_not_in_launch_tree_allowlist")
            return row
        row["proven"] = True
        return row

    def pin_member_process(self, pid):
        self._record("pin_member_process", pid=int(pid))
        self.member_pins.add(int(pid))
        return ("member", int(pid))

    def close_member_process(self, handle):
        self._record("close_member_process", pid=handle[1])
        self.member_pins.remove(handle[1])

    def post_close_windows(self, desktop_handle, pids) -> int:
        self._record("post_close_windows", pids=sorted(int(pid) for pid in pids))
        assert self.member_pins == set(pids)
        self.close_posted = sorted(int(pid) for pid in pids)
        if not self.release_keeps_members:
            self.members = set()
            self.exited = True
        return 1

    def enumerate_desktop_windows(self, desktop_handle, pids) -> list[dict]:
        self.polls += 1
        if self.polls > self.window_after_polls and self.child_pid in {int(p) for p in pids}:
            return [{"hwnd": 65536, "pid": self.child_pid, "title": "COMSOL Multiphysics 6.4"}]
        return []



def _policy(tmp_path: Path, *, image_bytes: bytes = b"fake pinned launcher image",
            window_wait_s: float = 0.5, release_wait_s: float = 1.0, **overrides) -> WindowsGuiLaunchPolicy:
    image = tmp_path / "comsol.exe"
    image.write_bytes(image_bytes)
    values = {
        "image_path": str(image),
        "expected_product_version": "6.4.0.293",
        "expected_image_sha256": hashlib.sha256(image_bytes).hexdigest(),
        "workspace_root": str(tmp_path / "ws"),
        "window_needle": "COMSOL Multiphysics",
        "window_wait_s": window_wait_s,
        "release_wait_s": release_wait_s,
    }
    values.update(overrides)
    return WindowsGuiLaunchPolicy(**values)


def _owner(gateway: FakeGuiGateway, policy: WindowsGuiLaunchPolicy):
    clock = FakeClock()
    return WindowsSessionOneGuiLaunchOwner(policy, gateway, clock=clock.now, sleep=clock.advance,
                                          wall_clock=lambda: launch_module._utc_text_to_unix(
                                              "UTC:2026-12-09T00:00:00.000000Z"))


def _launch_root(policy: WindowsGuiLaunchPolicy, operation_id: str) -> Path:
    return Path(policy.workspace_root) / (
        "launch_" + hashlib.sha256(operation_id.encode("utf-8")).hexdigest()[:16])


def _operation_count(daemon: ControlDaemon) -> int:
    return daemon.store.db.execute("SELECT count(*) FROM operations").fetchone()[0]


# -- the enforced argv and pinned image reach the OS boundary ----------------


def test_desktop_name_has_private_per_launch_randomness(tmp_path):
    policy = _policy(tmp_path)
    gateway = FakeGuiGateway()
    owner = _owner(gateway, policy)
    owner.launch({"project_id": "project-test", "operation_id": "op-launch-random"}, lambda: None)
    name = gateway.created_desktops[0][0]
    prefix = "COMSOLMCP_GUI_D_op-launch-random_"
    assert name.startswith(prefix)
    suffix = name[len(prefix):]
    assert len(suffix) == 32 and all(char in "0123456789abcdef" for char in suffix)


def test_happy_launch_passes_the_enforced_argv_and_private_desktop_to_create_process(tmp_path):
    policy = _policy(tmp_path)
    gateway = FakeGuiGateway()
    owner = _owner(gateway, policy)
    gate = []
    receipt = owner.launch({"project_id": "project-test", "operation_id": "op-launch-1"}, lambda: gate.append("authorize+mark"))

    creates = gateway.create_process_calls
    assert len(creates) == 1 and gate == ["authorize+mark"] * 3
    call = creates[0]
    launch_root = _launch_root(policy, "op-launch-1")
    # The WPF flag is the first token after the pinned launcher image, exactly
    # the shape enforced by enforce_comsol_wpf_launch_command, and it is this
    # argv (never a caller-supplied variant) that reaches Process Create.
    assert call["argv"] == [
        policy.image_path, FLAG,
        "-prefsdir", str(launch_root / "prefs"),
        "-tmpdir", str(launch_root / "tmp"),
    ]
    assert call["image_path"] == policy.image_path
    desktop_name = gateway.created_desktops[0][0]
    assert call["desktop_path"] == "WinSta0" + BACKSLASH + desktop_name
    assert Path(call["env"]["TEMP"]).is_dir()
    assert Path(call["argv"][3]).is_dir() and Path(call["argv"][5]).is_dir()
    # The desktop is created only with the owner's own SID as the DACL subject.
    assert gateway.created_desktops == [(desktop_name, CONFORMING_SID)]
    assert receipt["verified"] is True and receipt["launch_state"] == "ACTIVE"
    assert receipt["launcher_pid"] == gateway.pid
    assert receipt["process_birth"] == "UTC:2026-12-09T00:00:00.000000Z"
    assert receipt["token_user_sid"] == CONFORMING_SID
    assert receipt["window"]["pid"] == gateway.child_pid
    assert receipt["window"] == {"pid": gateway.child_pid, "hwnd": 65536}
    assert receipt["argv"][1] == FLAG
    assert receipt["kill_on_job_close_read_back"] is True
    # Read-back evidence, not constructed values.
    assert receipt["image_path_observed"] == policy.image_path
    assert receipt["image_file_identity"] == (111, receipt["image_file_identity"][1],
                                             len(b"fake pinned launcher image"))
    assert FLAG in receipt["os_command_line"]
    assert receipt["desktop_security"]["aces"] == [
        {"ace_type": 0, "ace_flags": 0, "mask": DESKTOP_RIGHTS_MASK, "sid": CONFORMING_SID}]
    assert gateway.closed == [] and gateway.probe_closes == 1
    assert receipt["handle_holds"] == {"image_file": True, "desktop": True, "job": True,
                                       "launcher_process": True, "workspace_pins": True,
                                       "image_ancestor_pins": True}
    assert owner.state()["workspace_pins_retained"] is True
    assert owner.state()["image_ancestor_pins_retained"] is True
    assert owner.state()["handles_retained"] == ["desktop", "image_file", "job", "launcher_process"]


def test_readback_and_pin_checks_all_run_before_the_os_process_create(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-order-2"}, lambda: None)
    names = gateway.names
    for required in ("desktop_exists", "create_desktop", "desktop_security",
                     "job_kill_on_close_verified", "open_image_ancestor_pins",
                     "open_image_relative_to_pin", "image_sha256_from_handle",
                     "file_identity"):
        assert required in names
        assert names.index(required) < names.index("create_process")
    # The digest is only ever bound after every ancestor object is pinned and
    # the leaf is opened relative to that pin chain.
    assert (names.index("open_image_ancestor_pins") < names.index("open_image_relative_to_pin")
            < names.index("image_sha256_from_handle"))
    assert names.index("desktop_exists") < names.index("create_desktop")
    assert names.index("create_desktop") < names.index("desktop_security")
    assert names.index("create_kill_on_close_job") < names.index("job_kill_on_close_verified")
    # The OS receipts are read from the held handles after Process Create.
    for readback in ("child_image_path", "process_command_line", "process_birth"):
        assert names.index("create_process") < names.index(readback)


def test_real_gateway_create_process_composes_suspended_create_with_flag_first(tmp_path, monkeypatch):
    """The actual gateway CreateProcess call keeps the flag at token position 2."""
    recorded: dict[str, object] = {}

    class FakeStartupInfo:
        def __init__(self):
            self.lpDesktop = None

    def fake_create_process(app, cmdline, pa, ta, inherit, flags, env, cwd, startup):
        recorded.update(app=app, cmdline=cmdline, flags=flags, env=dict(env),
                        cwd=cwd, desktop=startup.lpDesktop)
        return object(), object(), 4242, 4243

    fake_module = types.SimpleNamespace(
        STARTUPINFO=FakeStartupInfo,
        CREATE_SUSPENDED=0x4,
        CREATE_UNICODE_ENVIRONMENT=0x400,
        CREATE_NO_WINDOW=0x8000000,
        CreateProcess=fake_create_process,
    )
    monkeypatch.setitem(sys.modules, "win32process", fake_module)
    image = str(tmp_path / "comsol.exe")
    desktop_path = "WinSta0" + BACKSLASH + "COMSOLMCP_GUI_D_x"
    argv = [image, FLAG, "-prefsdir", str(tmp_path / "p"), "-tmpdir", str(tmp_path / "t")]
    created = WindowsGuiNativeGateway().create_process(image, argv, {"PATH": "x"}, str(tmp_path),
                                                       desktop_path)

    assert created["pid"] == 4242
    assert recorded["app"] == image
    assert recorded["cmdline"] == subprocess.list2cmdline(argv)
    assert recorded["cmdline"].split()[1] == FLAG
    assert recorded["flags"] == (0x4 | 0x400 | 0x8000000)
    assert recorded["desktop"] == desktop_path
    assert recorded["env"] == {"PATH": "x"}


def test_image_pin_denies_write_and_delete_sharing(monkeypatch):
    import ctypes

    class CreateFile:
        argtypes = None
        restype = None

        def __call__(self, *args):
            self.args = args
            return 42

    class Kernel:
        CreateFileW = CreateFile()

    kernel = Kernel()
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: kernel, raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", lambda _value: None, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)
    gateway = launch_module.WindowsGuiNativeGateway()
    assert gateway.open_image(r"C:\COMSOL\comsol.exe") == 42
    assert kernel.CreateFileW.args[2] == 0x00000001  # FILE_SHARE_READ only


def test_member_proof_checks_exact_image_and_user_and_closes_the_token(monkeypatch):
    import ctypes
    from ctypes import wintypes
    from datetime import datetime, timezone

    closed = []
    values = {"image": r"C:\COMSOL\comsol.exe", "sid": "S-1-5-21-111"}
    win32api = types.SimpleNamespace(
        OpenProcess=lambda *_args: 42,
        CloseHandle=lambda handle: closed.append(int(handle)),
    )
    win32con = types.SimpleNamespace(PROCESS_QUERY_LIMITED_INFORMATION=0x1000, TOKEN_QUERY=8)
    win32process = types.SimpleNamespace(
        GetProcessTimes=lambda _handle: {"CreationTime": datetime(2026, 1, 1, tzinfo=timezone.utc)})
    win32security = types.SimpleNamespace(
        TokenUser=1,
        OpenProcessToken=lambda *_args: 43,
        GetTokenInformation=lambda *_args: (values["sid"], 0),
        ConvertSidToStringSid=lambda sid: sid,
    )

    class Kernel:
        def ProcessIdToSessionId(self, _pid, output):
            ctypes.cast(output, ctypes.POINTER(wintypes.DWORD))[0] = 1
            return 1

    for name, module in (("win32api", win32api), ("win32con", win32con),
                         ("win32process", win32process), ("win32security", win32security)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: Kernel(), raising=False)
    gateway = launch_module.WindowsGuiNativeGateway()
    monkeypatch.setattr(gateway, "child_image_path", lambda _handle: values["image"])
    allowed = (r"C:\COMSOL\comsol.exe",)

    assert gateway.member_proof(42, allowed, 1, 0, "S-1-5-21-111")["proven"] is True
    assert closed == [43, 42]
    values["image"] = r"C:\OTHER\comsol.exe"
    assert gateway.member_proof(42, allowed, 1, 0, "S-1-5-21-111")["proven"] is False
    values["image"] = allowed[0]
    values["sid"] = "S-1-5-21-222"
    assert gateway.member_proof(42, allowed, 1, 0, "S-1-5-21-111")["proven"] is False


def test_native_desktop_creator_thread_exits_before_return(monkeypatch):
    gateway = launch_module.WindowsGuiNativeGateway()
    caller = threading.current_thread()
    creators = []

    def create_on_thread(_name, _sid):
        creators.append(threading.current_thread())
        return 123

    monkeypatch.setattr(gateway, "_create_desktop_on_calling_thread", create_on_thread, raising=False)
    assert gateway.create_desktop("private", CONFORMING_SID) == 123
    assert len(creators) == 1 and creators[0] is not caller
    assert not creators[0].is_alive()


def test_native_desktop_creator_keeps_unknown_handle_on_worker_error(monkeypatch):
    gateway = launch_module.WindowsGuiNativeGateway()
    creators = []
    unknown = launch_module.DesktopNativeCallUnknown("unconfirmed", handle=123)

    def fail_on_thread(_name, _sid):
        creators.append(threading.current_thread())
        raise unknown

    monkeypatch.setattr(gateway, "_create_desktop_on_calling_thread", fail_on_thread, raising=False)
    with pytest.raises(launch_module.DesktopNativeCallUnknown) as raised:
        gateway.create_desktop("private", CONFORMING_SID)
    assert raised.value is unknown and raised.value.handle == 123
    assert len(creators) == 1 and not creators[0].is_alive()


def test_desktop_gateway_protects_dacl_and_fences_reused_name(monkeypatch):
    import ctypes

    calls = []
    last_error = {"value": 0, "create_error": 0}

    class Function:
        argtypes = None
        restype = None

        def __init__(self, name):
            self.name = name

        def __call__(self, *args):
            calls.append((self.name, args))
            if self.name == "ConvertStringSidToSidW":
                ctypes.cast(args[1], ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(11)
            elif self.name == "SetEntriesInAclW":
                ctypes.cast(args[3], ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(22)
                return 0
            elif self.name == "CreateDesktopW":
                last_error["value"] = last_error["create_error"]
                return 123
            elif self.name == "LocalFree":
                return 11 if last_error.get("free_fails") else 0
            return 1

    class Library:
        def __init__(self, names):
            for name in names:
                setattr(self, name, Function(name))

    libraries = {
        "advapi32": Library(("ConvertStringSidToSidW", "SetEntriesInAclW",
                             "InitializeSecurityDescriptor", "SetSecurityDescriptorDacl",
                             "SetSecurityDescriptorControl")),
        "kernel32": Library(("LocalFree",)),
        "user32": Library(("CreateDesktopW",)),
    }
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_kw: libraries[name], raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", lambda value: last_error.update(value=value), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error["value"], raising=False)
    gateway = launch_module.WindowsGuiNativeGateway()

    assert gateway.create_desktop("gui-owned", CONFORMING_SID) == 123
    controls = [args for name, args in calls if name == "SetSecurityDescriptorControl"]
    assert len(controls) == 1 and controls[0][1:] == (0x1000, 0x1000)
    assert sum(name == "LocalFree" for name, _ in calls) == 2

    last_error["create_error"] = 183  # ERROR_ALREADY_EXISTS
    with pytest.raises(launch_module.DesktopExistingHandleUnknown) as raised:
        gateway.create_desktop("gui-owned", CONFORMING_SID)
    assert raised.value.handle == 123

    last_error["create_error"] = 0
    last_error["free_fails"] = True
    with pytest.raises(launch_module.DesktopNativeCallUnknown) as raised:
        gateway.create_desktop("gui-owned", CONFORMING_SID)
    assert raised.value.handle == 123
    assert raised.value.allocations


def test_enforcement_precedes_pinning_grant_and_process_create(tmp_path, monkeypatch):
    events: list[str] = []
    policy = _policy(tmp_path)
    gateway = FakeGuiGateway(events=events)
    owner = _owner(gateway, policy)
    real_enforce = launch_module.enforce_comsol_wpf_launch_command

    def spy(command):
        events.append("enforce")
        return real_enforce(command)

    monkeypatch.setattr(launch_module, "enforce_comsol_wpf_launch_command", spy)
    owner.launch({"project_id": "project-test", "operation_id": "op-order"}, lambda: events.append("authorize+mark"))

    assert events.index("enforce") < events.index("gw:file_identity")
    assert events.index("enforce") < events.index("authorize+mark")
    assert events.index("authorize+mark") < events.index("gw:desktop_exists")
    assert events.index("gw:desktop_exists") < events.index("gw:create_process")


def test_launch_rechecks_authority_after_desktop_and_before_process_create(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    calls = []

    def check():
        calls.append("check")
        if len(calls) == 2:
            raise PermissionError("grant revoked")

    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-revoked"}, check)
    assert calls == ["check", "check"]
    assert gateway.create_process_calls == []
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"


# -- Session-1, pinned shape, and workspace gates ---------------------------


def test_session_zero_owner_refuses_before_any_os_creation(tmp_path):
    gateway = FakeGuiGateway(session=0)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-session0"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_SESSION_MISMATCH"
    assert raised.value.safe_retry is False
    assert "Session-0" in str(raised.value)
    for forbidden in ("create_desktop", "create_process", "create_kill_on_close_job"):
        assert forbidden not in gateway.names
    assert owner.state()["phase"] == "IDLE"


def _write_profile(tmp_path: Path, values: dict) -> Path:
    path = tmp_path / "gui_launch_profile.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    return path


def _valid_profile_values(tmp_path: Path) -> dict:
    return {
        "schema": "comsol-mcp.windows-gui-launch-profile/v1",
        "image_path": str(tmp_path / "bin" / "win64" / "comsol.exe"),
        "expected_product_version": "6.4.0.293",
        "expected_image_sha256": "a" * 64,
        "workspace_root": str(tmp_path / "ws"),
    }


def test_trusted_gui_profile_is_parsed_from_the_pinned_read(tmp_path, monkeypatch):
    import comsol_mcp._desktop_selector_profile as security_module

    expected = _valid_profile_values(tmp_path)
    reads = []
    monkeypatch.setattr(security_module, "_read_private_profile",
                        lambda path: (reads.append(str(path)) or (expected, "a" * 64)))
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_kw: pytest.fail("unpinned profile read"))
    policy = launch_module.load_trusted_windows_gui_launch_profile(tmp_path / "profile.json")
    assert reads == [str(tmp_path / "profile.json")]
    assert policy.image_path == expected["image_path"]


def test_profile_cannot_carry_argv_or_unknown_fields(tmp_path):
    values = {**_valid_profile_values(tmp_path), "argv": ["/evil"]}
    with pytest.raises(DesktopOperationError) as raised:
        load_windows_gui_launch_profile(_write_profile(tmp_path, values))
    assert raised.value.code == "DESKTOP_LAUNCH_PROFILE_INVALID"


@pytest.mark.parametrize("image_name", ["comsolmphclient.exe", "comsolmphserver.exe", "comsolbatch.exe"])
def test_only_the_field_verified_launcher_image_is_accepted(tmp_path, image_name):
    values = _valid_profile_values(tmp_path)
    values["image_path"] = str(tmp_path / "bin" / image_name)
    with pytest.raises(DesktopOperationError) as raised:
        load_windows_gui_launch_profile(_write_profile(tmp_path, values))
    assert raised.value.code == "DESKTOP_LAUNCH_NOT_WPF_DESKTOP"


def test_release_wait_is_still_closed_schema(tmp_path):
    values = {**_valid_profile_values(tmp_path), "release_wait_s": 99999}
    with pytest.raises(DesktopOperationError) as raised:
        load_windows_gui_launch_profile(_write_profile(tmp_path, values))
    assert raised.value.code == "DESKTOP_LAUNCH_PROFILE_INVALID"
    policy = load_windows_gui_launch_profile(
        _write_profile(tmp_path, {**_valid_profile_values(tmp_path), "release_wait_s": 30}))
    assert policy.release_wait_s == 30.0


def test_image_version_and_digest_mismatches_refuse_before_any_create(tmp_path):
    gateway = FakeGuiGateway(product_version="6.3.0.290")
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-version"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_IMAGE_VERSION_MISMATCH"

    gateway_two = FakeGuiGateway()
    owner_two = _owner(gateway_two, _policy(tmp_path, expected_image_sha256="b" * 64))
    with pytest.raises(DesktopOperationError) as raised_two:
        owner_two.launch({"project_id": "project-test", "operation_id": "op-digest"}, lambda: None)
    assert raised_two.value.code == "DESKTOP_LAUNCH_IMAGE_DIGEST_MISMATCH"

    for gateway_row in (gateway, gateway_two):
        for forbidden in ("create_desktop", "create_process"):
            assert forbidden not in gateway_row.names
        assert "image_file" in gateway_row.closed
    assert owner.state()["phase"] == "IDLE" and owner_two.state()["phase"] == "IDLE"


def test_reparse_point_in_image_path_chain_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    image = real / "comsol.exe"
    image.write_bytes(b"fake pinned launcher image")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    policy = WindowsGuiLaunchPolicy(
        image_path=str(link / "comsol.exe"), expected_product_version="6.4.0.293",
        expected_image_sha256=hashlib.sha256(b"fake pinned launcher image").hexdigest(),
        workspace_root=str(tmp_path / "ws"), window_needle="COMSOL Multiphysics",
        window_wait_s=0.5, release_wait_s=1.0)
    gateway = FakeGuiGateway()
    owner = _owner(gateway, policy)
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-reparse"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_PATH_REPARSE"
    assert gateway.names == ["self_session_id", "window_station_name", "self_token_user_sid"]


def test_image_handle_naming_a_reparse_point_is_refused(tmp_path):
    gateway = FakeGuiGateway(image_reparse=True)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-reparse-handle"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_PATH_REPARSE"
    assert "create_process" not in gateway.names


def test_existing_launch_workspace_is_not_reused(tmp_path):
    policy = _policy(tmp_path)
    _launch_root(policy, "op-ws-taken").mkdir(parents=True)
    gateway = FakeGuiGateway()
    owner = _owner(gateway, policy)
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-ws-taken"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_WORKSPACE_TAKEN"
    assert raised.value.safe_retry is False
    assert "create_process" not in gateway.names


def test_workspace_partial_failure_is_marked_and_fenced(tmp_path, monkeypatch):
    policy = _policy(tmp_path)
    owner = _owner(FakeGuiGateway(), policy)
    marks = []
    original_mkdir = Path.mkdir

    def partial_mkdir(path, *args, **kwargs):
        if path.name == "prefs":
            raise OSError("simulated partial workspace")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", partial_mkdir)
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-partial-workspace"},
                     lambda: marks.append("marked"))
    assert marks == ["marked"]
    assert raised.value.side_effect_started is True
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"


# -- desktop DACL pinning and Job readback ----------------------------------


def test_existing_desktop_name_is_refused_because_create_would_reuse_it(tmp_path, monkeypatch):
    nonce = "a" * 32
    monkeypatch.setattr(launch_module.secrets, "token_hex", lambda _count: nonce)
    gateway = FakeGuiGateway(existing_desktops=["COMSOLMCP_GUI_D_op-taken_" + nonce])
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-taken"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_DESKTOP_NAME_TAKEN"
    assert "create_desktop" not in gateway.names and "create_process" not in gateway.names


def test_missing_desktop_name_entropy_refuses_before_creating_objects(tmp_path, monkeypatch):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))

    def unavailable(_count):
        raise OSError("no random source")

    monkeypatch.setattr(launch_module.secrets, "token_hex", unavailable)
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-no-entropy"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_ENTROPY_UNAVAILABLE"
    assert raised.value.safe_retry is False
    assert "create_desktop" not in gateway.names and "create_process" not in gateway.names


def test_desktop_name_race_retains_the_returned_handle_and_fences_launch(tmp_path):
    gateway = FakeGuiGateway(desktop_error=launch_module.DesktopExistingHandleUnknown(999))
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-desktop-race"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert "desktop" in owner.state()["handles_retained"]
    assert gateway.closed == []
    assert gateway.create_process_calls == []


def test_desktop_creation_exception_remains_unknown_without_automatic_cleanup(tmp_path):
    gateway = FakeGuiGateway(desktop_error=RuntimeError("ambiguous wrapper failure"))
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-desktop-error"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert "image_file" in owner.state()["handles_retained"]
    assert gateway.closed == []
    assert gateway.create_process_calls == []


@pytest.mark.parametrize("override", [
    {"dacl_protected": False},
    {"dacl_defaulted": True},
    {"aces": [{"ace_type": 0, "ace_flags": 0, "mask": 0x000F01FF, "sid": "S-1-5-18"}]},
    {"aces": [{"ace_type": 0, "ace_flags": 0, "mask": 0x0001, "sid": CONFORMING_SID}]},
    {"aces": [{"ace_type": 0, "ace_flags": 0x02, "mask": DESKTOP_RIGHTS_MASK, "sid": CONFORMING_SID},
              {"ace_type": 0, "ace_flags": 0, "mask": DESKTOP_RIGHTS_MASK, "sid": CONFORMING_SID}],
     "ace_count": 2},
    {"owner_sid": "S-1-5-18"},
])
def test_unverified_desktop_acl_refuses_and_closes_only_our_desktop(tmp_path, override):
    gateway = FakeGuiGateway(security_overrides=override)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-acl"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_DESKTOP_UNVERIFIED"
    assert raised.value.safe_retry is False
    assert "desktop" in gateway.closed and "job" not in gateway.closed
    assert "desktop_absent" in gateway.names
    assert "create_process" not in gateway.names
    assert owner.state()["phase"] == "IDLE"


def test_unverified_desktop_acl_with_unproven_close_holds_the_state(tmp_path):
    gateway = FakeGuiGateway(security_overrides={"dacl_protected": False},
                             desktop_still_present=True)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-acl-held"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"


@pytest.mark.parametrize("trigger", ["acl", "job_create", "job_limit", "release"])
@pytest.mark.parametrize("outcome", ["false", "raises", "still_present"])
def test_unproven_private_desktop_close_is_held_and_never_retried(tmp_path, trigger, outcome):
    """A false/ambiguous CloseDesktop or non-absence cannot become success."""
    class CloseUnproven(FakeGuiGateway):
        def __init__(self):
            super().__init__(
                security_overrides={"dacl_protected": False} if trigger == "acl" else None,
                kill_on_close=trigger != "job_limit",
                desktop_still_present=outcome == "still_present")
            self.desktop_close_attempts = 0

        def create_kill_on_close_job(self, name):
            if trigger == "job_create":
                raise OSError("injected Job creation failure")
            return super().create_kill_on_close_job(name)

        def close_desktop(self, handle):
            self.desktop_close_attempts += 1
            if outcome == "raises":
                raise OSError("injected indeterminate CloseDesktop")
            if outcome == "false":
                return False
            return super().close_desktop(handle)

    gateway = CloseUnproven()
    owner = _owner(gateway, _policy(tmp_path))
    launch = {"project_id": "project-test", "operation_id": "op-close-unknown"}
    if trigger == "release":
        owner.launch(launch, lambda: None)
        effect = lambda: owner.release(
            {"project_id": "project-test", "operation_id": "op-close-release"}, lambda: None)
    else:
        effect = lambda: owner.launch(launch, lambda: None)
    with pytest.raises(DesktopOperationError) as refused:
        effect()
    assert refused.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert refused.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    if outcome == "still_present" and trigger != "release":
        assert "desktop" not in owner.state()["handles_retained"]
    with pytest.raises(DesktopOperationError):
        owner.release({"project_id": "project-test", "operation_id": "op-close-retry"}, lambda: None)
    assert gateway.desktop_close_attempts == 1


@pytest.mark.parametrize("site", ["exists", "absence_before_birth", "absence_after_release"])
def test_desktop_probe_close_unknown_retains_probe_handle(tmp_path, site):
    class ProbeCloseUnknown(FakeGuiGateway):
        def __init__(self):
            super().__init__(security_overrides={"dacl_protected": False}
                             if site == "absence_before_birth" else None)
            self.probe_close_attempts = 0

        def desktop_exists(self, name):
            if site == "exists":
                self.probe_close_attempts += 1
                raise launch_module.DesktopNativeCallUnknown("probe close unknown", handle=0x123456789)
            return super().desktop_exists(name)

        def desktop_absent(self, name):
            self.probe_close_attempts += 1
            raise launch_module.DesktopNativeCallUnknown("probe close unknown", handle=0x123456789)

    gateway = ProbeCloseUnknown()
    owner = _owner(gateway, _policy(tmp_path))
    launch = {"project_id": "project-test", "operation_id": "op-probe-unknown"}
    if site == "absence_after_release":
        owner.launch(launch, lambda: None)
        effect = lambda: owner.release(
            {"project_id": "project-test", "operation_id": "op-probe-release"}, lambda: None)
    else:
        effect = lambda: owner.launch(launch, lambda: None)
    with pytest.raises(DesktopOperationError) as refused:
        effect()
    assert refused.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert refused.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert "desktop_probe" in owner.state()["handles_retained"]
    with pytest.raises(DesktopOperationError):
        owner.release({"project_id": "project-test", "operation_id": "op-probe-retry"}, lambda: None)
    assert gateway.probe_close_attempts == 1


def test_job_without_kill_on_close_flag_is_determinate_and_starts_nothing(tmp_path):
    gateway = FakeGuiGateway(kill_on_close=False)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-nokill"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_JOB_NOT_KILL_ON_CLOSE"
    assert raised.value.safe_retry is False
    assert "job" in gateway.closed and "desktop" in gateway.closed
    assert "create_process" not in gateway.names
    assert owner.state()["phase"] == "IDLE"


def test_job_readback_failure_holds_the_created_job(tmp_path):
    gateway = FakeGuiGateway(job_readback_error=OSError("QueryInformationJobObject failed"))
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-jobquery"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert gateway.closed == [], "an unreadable Job must never be closed"
    assert "create_process" not in gateway.names



# -- anything after Process Create is UNKNOWN and holds its handles ---------


def test_process_create_wrapper_error_is_unknown_and_keeps_every_handle(tmp_path):
    """A wrapper can raise after the OS call created the process: never assume absence."""
    gateway = FakeGuiGateway(create_error=RuntimeError("wrapper failed after CreateProcessW"))
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-createfail"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.side_effect_started is True
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert gateway.closed == []
    assert gateway.open_handles, "desktop, Job, and image handles must stay open"
    assert owner.state()["handles_retained"] == ["desktop", "image_file", "job"]

    with pytest.raises(DesktopOperationError) as second:
        owner.launch({"project_id": "project-test", "operation_id": "op-replay"}, lambda: None)
    assert second.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert second.value.safe_retry is False
    assert len(gateway.create_process_calls) == 1


@pytest.mark.parametrize("previous_count", [0, 2, -1, None, True])
def test_unexpected_resume_suspend_count_fences_and_keeps_thread_handle(tmp_path, previous_count):
    class UnexpectedResume(FakeGuiGateway):
        def resume_thread(self, thread_handle):
            self._record("resume_thread")
            self.members.add(self.child_pid)
            return previous_count

        def close_thread_handle(self, thread_handle):
            self._record("close_thread_handle")

    gateway = UnexpectedResume()
    owner = _owner(gateway, _policy(tmp_path))
    request = {"project_id": "project-test", "operation_id": "op-resume-unknown"}
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch(request, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert "launcher_thread" in owner.state()["handles_retained"]
    assert gateway.names.count("resume_thread") == 1
    assert "close_thread_handle" not in gateway.names
    with pytest.raises(DesktopOperationError):
        owner.launch(request, lambda: None)
    assert gateway.names.count("resume_thread") == 1


def test_native_resume_gateway_returns_the_previous_suspend_count(monkeypatch):
    monkeypatch.setitem(sys.modules, "win32process", types.SimpleNamespace(
        ResumeThread=lambda _handle: 2))
    assert WindowsGuiNativeGateway().resume_thread(123) == 2


def test_release_closes_retained_thread_only_after_original_process_exit(tmp_path):
    class HeldThread(FakeGuiGateway):
        def resume_thread(self, thread_handle):
            super().resume_thread(thread_handle)
            return 2

        def close_thread_handle(self, thread_handle):
            self._record("close_thread_handle")

    gateway = HeldThread()
    owner = _owner(gateway, _policy(tmp_path))
    request = {"project_id": "project-test", "operation_id": "op-held-thread"}
    with pytest.raises(DesktopOperationError):
        owner.launch(request, lambda: None)
    receipt = owner.release(request, lambda: None)
    assert receipt["verified"] is True
    assert gateway.names.count("close_thread_handle") == 1
    assert gateway.names.index("process_exit_state") < gateway.names.index("close_thread_handle")
    assert "launcher_thread" in receipt["handles_closed"]
    assert owner.state()["handles_retained"] == []


def test_unknown_thread_handle_close_blocks_release_without_reclose(tmp_path):
    class UnknownClose(FakeGuiGateway):
        def close_thread_handle(self, thread_handle):
            self._record("close_thread_handle")
            raise OSError("thread handle close outcome unknown")

    gateway = UnknownClose()
    owner = _owner(gateway, _policy(tmp_path))
    request = {"project_id": "project-test", "operation_id": "op-thread-close-unknown"}
    with pytest.raises(DesktopOperationError):
        owner.launch(request, lambda: None)
    assert owner.state()["phase"] == "HELD"
    with pytest.raises(DesktopOperationError) as refused:
        owner.release(request, lambda: None)
    assert refused.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert "launcher_thread" in owner.state()["handles_retained"]
    assert gateway.names.count("close_thread_handle") == 1
    assert "post_close_windows" not in gateway.names


def test_window_timeout_fences_unknown_and_holds_every_handle(tmp_path):
    gateway = FakeGuiGateway(window_after_polls=10 ** 9)
    owner = _owner(gateway, _policy(tmp_path, window_wait_s=0.5))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-nowindow"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.side_effect_started is True
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert gateway.closed == [] and gateway.probe_closes == 1
    assert gateway.open_handles, "desktop, Job, and child handles must stay open while held"
    assert owner.state()["handles_retained"] == ["desktop", "image_file", "job", "launcher_process"]

    with pytest.raises(DesktopOperationError) as second:
        owner.launch({"project_id": "project-test", "operation_id": "op-replay"}, lambda: None)
    assert second.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert second.value.safe_retry is False
    assert len(gateway.create_process_calls) == 1


def test_identity_mismatch_after_create_holds_instead_of_replaying(tmp_path):
    gateway = FakeGuiGateway(child_sid="S-1-5-21-700-9999")
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-sid"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert gateway.closed == []
    assert len(gateway.create_process_calls) == 1


def test_child_image_probe_close_unknown_never_resumes_or_recloses(tmp_path):
    class UncertainProbeClose(FakeGuiGateway):
        def close_file_handle(self, handle):
            if int(handle) != self.pinned_image_handle:
                self.probe_closes += 1
                raise OSError("probe handle close outcome is unknown")
            super().close_file_handle(handle)

    gateway = UncertainProbeClose()
    owner = _owner(gateway, _policy(tmp_path))
    request = {"project_id": "project-test", "operation_id": "op-probe-close"}
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch(request, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert "child_image_file" in owner.state()["handles_retained"]
    assert "resume_thread" not in gateway.names
    with pytest.raises(DesktopOperationError) as release:
        owner.release(request, lambda: None)
    assert release.value.safe_retry is False
    assert gateway.probe_closes == 1
    assert "post_close_windows" not in gateway.names


def test_child_image_and_command_line_readbacks_must_match_the_pinned_launch(tmp_path):
    cases = {
        "wrong child image path": FakeGuiGateway(child_image="C:" + BACKSLASH + "other"
                                                 + BACKSLASH + "comsol.exe"),
        "swapped image file behind the path": FakeGuiGateway(child_identity_mismatch=True),
        "command line without the pinned flag": FakeGuiGateway(
            command_line_override=subprocess.list2cmdline(
                ["C:" + BACKSLASH + "x" + BACKSLASH + "comsol.exe", "-something"])),
        "command line with the flag in the wrong position": FakeGuiGateway(
            command_line_override=subprocess.list2cmdline(
                [str(_policy(tmp_path).image_path), "-prefsdir", "p", FLAG])),
    }
    for index, (label, gateway) in enumerate(cases.items()):
        owner = _owner(gateway, _policy(tmp_path))
        with pytest.raises(DesktopOperationError) as raised:
            # Each case needs its own durable identity: one workspace per launch.
            owner.launch({"project_id": "project-test", "operation_id": "op-readback-" + str(index)}, lambda: None)
        assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN", label
        assert raised.value.safe_retry is False, label
        assert owner.state()["phase"] == "HELD", label
        # Nothing is closed while HELD; the child-image probe handle is opened
        # (and closed) only when the child image path already matched.
        assert gateway.closed == [] and gateway.probe_closes <= 1, label
        assert len(gateway.create_process_calls) == 1, label


class CommandLineUnreadable(FakeGuiGateway):
    def process_command_line(self, process_handle):
        self._record("process_command_line")
        raise OSError("ReadProcessMemory failed")


def test_unreadable_os_command_line_is_unknown_not_a_pass(tmp_path):
    gateway = CommandLineUnreadable()
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-cmdline"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert "create_process" in gateway.names
    assert "process_command_line" in gateway.names
    assert owner.state()["phase"] == "HELD" and gateway.closed == []


def test_one_owner_holds_at_most_one_active_gui_tree(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-first"}, lambda: None)
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-second"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_ALREADY_ACTIVE"
    assert raised.value.safe_retry is False
    assert len(gateway.create_process_calls) == 1


def test_gui_launch_uses_an_unnamed_job_that_cannot_adopt_an_existing_name(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    receipt = owner.launch({"project_id": "project-a", "operation_id": "op-job"}, lambda: None)
    job_calls = [fields for event, fields in gateway.calls if event == "create_kill_on_close_job"]
    assert job_calls == [{"name": None}]
    assert receipt["job_name"] is None
    with pytest.raises(ValueError):
        launch_module.WindowsGuiNativeGateway().create_kill_on_close_job("named-job")


def test_native_unnamed_job_uses_empty_string_for_pywin32(monkeypatch):
    calls = []
    job = object()
    limits = {"BasicLimitInformation": {"LimitFlags": 4}}
    fake = types.SimpleNamespace(
        JobObjectExtendedLimitInformation=9,
        CreateJobObject=lambda security, name: calls.append((security, name)) or job,
        QueryInformationJobObject=lambda handle, kind: limits,
        SetInformationJobObject=lambda handle, kind, value: calls.append((handle, kind, value)),
    )
    monkeypatch.setitem(sys.modules, "win32job", fake)
    gateway = launch_module.WindowsGuiNativeGateway()
    assert gateway.create_kill_on_close_job(None) is job
    assert calls == [(None, ""), (job, 9, limits)]
    assert limits["BasicLimitInformation"]["LimitFlags"] == 0x2004
    with pytest.raises(ValueError, match="fresh unnamed Job"):
        gateway.create_kill_on_close_job("named")
    assert len(calls) == 2


def test_release_refuses_a_different_project_without_touching_the_owned_gui(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-a", "operation_id": "op-project-a"}, lambda: None)
    with pytest.raises(DesktopOperationError) as raised:
        owner.release({"project_id": "project-b", "operation_id": "op-project-b"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_PROJECT_MISMATCH"
    assert raised.value.safe_retry is False
    assert gateway.close_posted is None
    assert gateway.closed == []
    assert owner.state()["phase"] == "ACTIVE"


def test_gui_owner_requires_a_project_before_creating_any_resource(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"operation_id": "op-no-project"}, lambda: None)
    assert raised.value.code == "INVALID_REQUEST"
    assert gateway.create_process_calls == []
    assert gateway.created_desktops == []


def test_concurrent_gui_launches_cannot_create_two_processes(tmp_path):
    entered = threading.Event()
    second_entered = threading.Event()
    release = threading.Event()

    class BlockingGateway(FakeGuiGateway):
        def __init__(self):
            super().__init__()
            self.entries = 0

        def create_process(self, *args, **kwargs):
            self.entries += 1
            if self.entries == 1:
                entered.set()
            else:
                second_entered.set()
            if not release.wait(3):
                raise RuntimeError("test timed out waiting to release fake process creation")
            return super().create_process(*args, **kwargs)

    gateway = BlockingGateway()
    owner = _owner(gateway, _policy(tmp_path))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(owner.launch, {"project_id": "project-a", "operation_id": "op-first-thread"}, lambda: None)
        assert entered.wait(3)
        second = pool.submit(owner.launch, {"project_id": "project-a", "operation_id": "op-second-thread"}, lambda: None)
        try:
            assert not second_entered.wait(0.25)
        finally:
            release.set()
        assert first.result(timeout=3)["verified"] is True
        with pytest.raises(DesktopOperationError) as raised:
            second.result(timeout=3)
    assert raised.value.code == "DESKTOP_LAUNCH_ALREADY_ACTIVE"
    assert gateway.entries == 1


# -- release / reconcile path ----------------------------------------------


class ExitUnproven(FakeGuiGateway):
    def post_close_windows(self, desktop_handle, pids):
        self._record("post_close_windows", pids=sorted(int(pid) for pid in pids))
        self.close_posted = sorted(int(pid) for pid in pids)
        self.members = set()  # Job empties, but the launcher handle never signals
        return 1


def _expected_image_close_log(gateway):
    opened_pins = list(gateway._pin_paths)
    assert gateway.closed_image_pin_handles == list(reversed(opened_pins))
    return ["image_file", *(["image_ancestor_pin"] * len(opened_pins))]


def _expected_release_close_log(gateway):
    return [*_expected_image_close_log(gateway), "launcher_process", "job", "desktop"]


def test_release_proves_members_then_closes_handles_and_refuses_new_launch(tmp_path):
    gateway = FakeGuiGateway()
    policy = _policy(tmp_path)
    owner = _owner(gateway, policy)
    launch = owner.launch({"project_id": "project-test", "operation_id": "op-rel"}, lambda: None)
    events: list[str] = []
    receipt = owner.release({"project_id": "project-test", "operation_id": "op-rel-2"}, lambda: events.append("mark_effect"))

    member_pids = [launch["launcher_pid"], gateway.child_pid]
    assert receipt["release_state"] == "RELEASED"
    assert receipt["released_pids"] == sorted(member_pids)
    assert receipt["close_windows_posted"] == 1
    assert receipt["launcher_exit_code"] == 0
    assert receipt["desktop_absent_after_close"] is True
    assert gateway.close_posted == sorted(member_pids)
    assert [row["proven"] for row in receipt["member_proofs"]] == [True, True]
    # Proofs come first, the coordinator marks only after them, and only then is
    # a window signalled.
    proofs = [index for index, name in enumerate(gateway.names) if name == "member_proof"]
    assert proofs and gateway.names.index("post_close_windows") > max(proofs)
    assert events == ["mark_effect"]
    assert gateway.closed == _expected_release_close_log(gateway)
    assert "desktop_absent" in gateway.names
    assert owner.state()["phase"] == "RELEASED" and owner.state()["handles_retained"] == []

    second = owner.release({"project_id": "project-test", "operation_id": "op-rel-3"}, lambda: events.append("again"))
    assert second == receipt and events == ["mark_effect"]
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-after-release"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_ALREADY_RELEASED"
    assert len(gateway.create_process_calls) == 1


@pytest.mark.parametrize("member_image,accepted", [
    ("ComsolUI.exe", True), ("comsolmphclient.exe", True),
    ("cmd.exe", False), ("comsolmphserver.exe", False), ("other/ComsolUI.exe", False),
])
@pytest.mark.parametrize("windows_path", [False, True])
def test_release_requires_allowed_member_image(tmp_path, member_image, accepted, windows_path):
    class MemberImageGateway(FakeGuiGateway):
        def member_proof(self, pid, allowed_images, session_id, min_birth_unix=None, expected_owner_sid=None):
            row = super().member_proof(pid, allowed_images, session_id, min_birth_unix, expected_owner_sid)
            if owner._phase != "ACTIVE":
                return row
            if int(pid) == self.child_pid:
                row["image"] = (directory + "\\" + member_image.replace("/", "\\")
                                if windows_path else str(tmp_path / member_image))
            else:
                row["image"] = image
            return row

    gateway = MemberImageGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "launch-image"}, lambda: None)
    directory = r"C:\Program Files\COMSOL\bin\win64"
    image = directory + r"\comsol.exe" if windows_path else str(tmp_path / "comsol.exe")
    owner._launch_identity["image_path"] = image
    request = {"project_id": "project-test", "operation_id": "release-image"}
    if accepted:
        assert owner.release(request, lambda: None)["release_state"] == "RELEASED"
        assert gateway.close_posted
    else:
        with pytest.raises(DesktopOperationError) as raised:
            owner.release(request, lambda: None)
        assert raised.value.code == "DESKTOP_RELEASE_MEMBER_UNPROVEN"
        assert gateway.close_posted is None and gateway.closed == []
        assert owner.state()["phase"] == "HELD"


def test_adapter_constructs_only_one_gui_owner_under_concurrent_launch(monkeypatch):
    import time
    import comsol_mcp._desktop_windows as adapter_module
    import comsol_mcp._host_scoped_provider as provider_module

    barrier = threading.Barrier(2)
    owners = []

    class Owner:
        def __init__(self, *_args):
            time.sleep(0.05)
            owners.append(self)

        def launch(self, _request, _callback):
            return self

    monkeypatch.setattr(adapter_module.sys, "platform", "win32")
    monkeypatch.setenv(launch_module.GUI_LAUNCH_PROFILE_ENV, "protected-profile")
    monkeypatch.setattr(provider_module, "verify_private_path_security", lambda *_a, **_kw: None)
    monkeypatch.setattr(launch_module, "load_trusted_windows_gui_launch_profile", lambda _path: object())
    monkeypatch.setattr(launch_module, "WindowsGuiNativeGateway", lambda: object())
    monkeypatch.setattr(launch_module, "WindowsSessionOneGuiLaunchOwner", Owner)
    adapter = adapter_module.WindowsDesktopAdapter()

    def invoke():
        barrier.wait(timeout=5)
        return adapter.launch_session1_gui({"project_id": "project-a"}, lambda: None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=5) for future in (pool.submit(invoke), pool.submit(invoke))]
    assert len(owners) == 1
    assert results == [owners[0], owners[0]]


def test_release_marks_effect_after_proofs_and_before_any_window_signal(tmp_path):
    gateway = FakeGuiGateway()
    events: list[str] = []
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-rel-order"}, lambda: events.append("launch-mark"))
    owner.release({"project_id": "project-test", "operation_id": "op-rel-order-2"}, lambda: events.append("release-mark"))
    assert events == ["launch-mark", "launch-mark", "launch-mark", "release-mark"]
    assert events.index("release-mark") >= 0
    proof_index = max(index for index, name in enumerate(gateway.names) if name == "member_proof")
    close_index = gateway.names.index("post_close_windows")
    assert proof_index < close_index
    assert max(index for index, name in enumerate(gateway.names) if name == "pin_member_process") < proof_index
    assert min(index for index, name in enumerate(gateway.names) if name == "close_member_process") > close_index
    assert not gateway.member_pins


def test_release_refuses_changed_job_membership_before_window_signal(tmp_path):
    class ChangedMembership(FakeGuiGateway):
        def pin_member_process(self, pid):
            handle = super().pin_member_process(pid)
            self.members.add(9999)
            return handle

    gateway = ChangedMembership()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "launch-membership-change"}, lambda: None)
    with pytest.raises(DesktopOperationError) as raised:
        owner.release({"project_id": "project-test", "operation_id": "release-membership-change"}, lambda: None)
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert gateway.close_posted is None and gateway.closed == [] and not gateway.member_pins


def test_release_never_recloses_ambiguous_member_pin(tmp_path):
    class UnknownPinClose(FakeGuiGateway):
        def close_member_process(self, handle):
            self._record("close_member_process", pid=handle[1])
            raise OSError("member handle close result is unknown")

    gateway = UnknownPinClose()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "launch-pin-unknown"}, lambda: None)
    for operation_id in ("release-pin-unknown", "release-pin-retry"):
        with pytest.raises(DesktopOperationError) as raised:
            owner.release({"project_id": "project-test", "operation_id": operation_id}, lambda: None)
        assert raised.value.safe_retry is False
    assert gateway.names.count("post_close_windows") == 1
    assert gateway.names.count("close_member_process") == 1
    assert owner.state()["phase"] == "HELD"
    assert owner.state()["release_member_pins_retained"] > 0
    assert gateway.closed == []


def test_native_member_pin_closes_the_owned_pyhandle(monkeypatch):
    calls = []

    class Handle:
        def Close(self):
            calls.append(("close", self))

    handle = Handle()
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(PROCESS_QUERY_LIMITED_INFORMATION=0x1000))
    monkeypatch.setitem(sys.modules, "win32api", types.SimpleNamespace(
        OpenProcess=lambda access, inherit, pid: calls.append(("open", access, inherit, pid)) or handle))
    gateway = launch_module.WindowsGuiNativeGateway()
    assert gateway.pin_member_process(4242) is handle
    gateway.close_member_process(handle)
    assert calls == [("open", 0x1000, False, 4242), ("close", handle)]


@pytest.mark.parametrize("method", ["close_job", "close_thread_handle", "close_process_handle"])
def test_native_owned_process_handles_are_not_converted_to_integers(monkeypatch, method):
    calls = []
    monkeypatch.setitem(sys.modules, "win32api", types.SimpleNamespace(CloseHandle=calls.append))
    handle = object()
    getattr(launch_module.WindowsGuiNativeGateway(), method)(handle)
    assert calls == [handle]


def test_release_with_an_unproven_member_nothing_is_closed_or_signalled(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-rel-unproven"}, lambda: None)
    gateway.unproven_pids.add(gateway.child_pid)
    with pytest.raises(DesktopOperationError) as raised:
        owner.release({"project_id": "project-test", "operation_id": "op-rel-unproven-2"}, lambda: None)
    assert raised.value.code == "DESKTOP_RELEASE_MEMBER_UNPROVEN"
    assert raised.value.side_effect_started is True
    assert raised.value.safe_retry is False
    assert gateway.close_posted is None
    assert gateway.closed == []
    assert owner.state()["phase"] == "HELD"
    assert owner.state()["handles_retained"] == ["desktop", "image_file", "job", "launcher_process"]


def test_release_wait_timeout_holds_instead_of_closing(tmp_path):
    gateway = FakeGuiGateway(release_keeps_members=True)
    owner = _owner(gateway, _policy(tmp_path, release_wait_s=1.0))
    owner.launch({"project_id": "project-test", "operation_id": "op-rel-timeout"}, lambda: None)
    with pytest.raises(DesktopOperationError) as raised:
        owner.release({"project_id": "project-test", "operation_id": "op-rel-timeout-2"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert gateway.close_posted, "proven members do receive WM_CLOSE"
    assert gateway.closed == [], "a timeout is never permission to close a kill-on-close Job"
    assert owner.state()["phase"] == "HELD"


def test_ambiguous_window_close_is_not_sent_again(tmp_path):
    class UnknownClose(FakeGuiGateway):
        def post_close_windows(self, desktop_handle, pids):
            self._record("post_close_windows", pids=sorted(pids))
            raise OSError("outcome of window close is unknown")

    gateway = UnknownClose()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-close-unknown"}, lambda: None)
    for operation_id in ("release-close-unknown", "release-close-again"):
        with pytest.raises(DesktopOperationError) as raised:
            owner.release({"project_id": "project-test", "operation_id": operation_id}, lambda: None)
        assert raised.value.safe_retry is False
        assert owner.state()["phase"] == "HELD"
    assert gateway.names.count("post_close_windows") == 1
    assert gateway.closed == []


def test_native_window_close_propagates_callback_failure(monkeypatch):
    import ctypes
    from ctypes import wintypes

    class EnumFunction:
        argtypes = None
        restype = None

        def __call__(self, _desktop, callback, _parameter):
            return callback(12345, 0)

    user32 = types.SimpleNamespace(EnumDesktopWindows=EnumFunction())
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: user32, raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", lambda _value: None, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(WM_CLOSE=0x10))
    monkeypatch.setitem(sys.modules, "win32process", types.SimpleNamespace(
        GetWindowThreadProcessId=lambda _hwnd: (1, 4242)))

    def fail_post(*_args):
        raise OSError("unknown message delivery")

    monkeypatch.setitem(sys.modules, "win32gui", types.SimpleNamespace(
        IsWindow=lambda _hwnd: True, PostMessage=fail_post))
    with pytest.raises(OSError, match="^private desktop close callback failed$"):
        launch_module.WindowsGuiNativeGateway().post_close_windows(99, {4242})
    monkeypatch.setitem(sys.modules, "win32gui", types.SimpleNamespace(
        IsWindowVisible=lambda _hwnd: True, GetWindowText=fail_post))
    with pytest.raises(OSError, match="^private desktop observation callback failed$"):
        launch_module.WindowsGuiNativeGateway().enumerate_desktop_windows(99, {4242})
    assert user32.EnumDesktopWindows.argtypes[2] is wintypes.LPARAM


@pytest.mark.parametrize("method,empty", [("enumerate_desktop_windows", []), ("post_close_windows", 0)])
@pytest.mark.parametrize("error", [0, 6])
def test_native_empty_desktop_and_invalid_handle(monkeypatch, method, empty, error):
    import ctypes
    from ctypes import wintypes

    last_error = [123]

    class EnumFunction:
        def __call__(self, desktop, _callback, parameter):
            assert (desktop, parameter, last_error[0]) == (99, 0, 0)
            last_error[0] = error
            return 0

    user32 = types.SimpleNamespace(EnumDesktopWindows=EnumFunction())
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: user32, raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", lambda value: last_error.__setitem__(0, value), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error[0], raising=False)
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(WM_CLOSE=0x10))
    monkeypatch.setitem(sys.modules, "win32process", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "win32gui", types.SimpleNamespace())
    call = getattr(launch_module.WindowsGuiNativeGateway(), method)
    if error:
        with pytest.raises(OSError, match=r"^EnumDesktopWindows failed: 6$"):
            call(99, {4242})
    else:
        assert call(99, {4242}) == empty
    assert user32.EnumDesktopWindows.argtypes[2] is wintypes.LPARAM


def test_reconcile_after_close_timeout_observes_exit_without_resignalling(tmp_path):
    gateway = FakeGuiGateway(release_keeps_members=True)
    owner = _owner(gateway, _policy(tmp_path, release_wait_s=1.0))
    owner.launch({"project_id": "project-test", "operation_id": "op-timeout-once"}, lambda: None)
    with pytest.raises(DesktopOperationError):
        owner.release({"project_id": "project-test", "operation_id": "release-timeout"}, lambda: None)
    gateway.members.clear()
    gateway.exited = True
    receipt = owner.release({"project_id": "project-test", "operation_id": "release-observe"}, lambda: None)
    assert receipt["release_state"] == "RELEASED"
    assert receipt["close_windows_posted"] == 1
    assert gateway.names.count("post_close_windows") == 1


def test_partial_handle_close_is_not_repeated(tmp_path):
    class UnknownProcessClose(FakeGuiGateway):
        def close_process_handle(self, handle):
            self._record("close_process_handle")
            raise OSError("process handle close outcome is unknown")

    gateway = UnknownProcessClose()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-partial-close"}, lambda: None)
    for operation_id in ("release-partial", "release-partial-again"):
        with pytest.raises(DesktopOperationError) as raised:
            owner.release({"project_id": "project-test", "operation_id": operation_id}, lambda: None)
        assert raised.value.safe_retry is False
    assert gateway.closed == _expected_image_close_log(gateway)
    assert owner.state()["handles_retained"] == ["desktop", "job", "launcher_process"]
    assert gateway.names.count("close_process_handle") == 1
    assert gateway.names.count("post_close_windows") == 1


@pytest.mark.parametrize("failing_query", ["member_proof", "process_exit_state"])
def test_release_query_exception_holds_owned_handles(tmp_path, failing_query):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-query-failure"}, lambda: None)

    def fail(*_args, **_kwargs):
        raise OSError("native read unavailable")

    setattr(gateway, failing_query, fail)
    with pytest.raises(DesktopOperationError) as caught:
        owner.release({"project_id": "project-test", "operation_id": "release-query-failure"}, lambda: None)
    assert caught.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert owner.state()["handles_retained"] == ["desktop", "image_file", "job", "launcher_process"]
    assert gateway.closed == []
    expected_posts = 1 if failing_query == "process_exit_state" else 0
    assert gateway.names.count("post_close_windows") == expected_posts


def test_release_requires_the_original_child_exit_to_be_proven(tmp_path):
    gateway = ExitUnproven()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-rel-exit"}, lambda: None)
    with pytest.raises(DesktopOperationError) as raised:
        owner.release({"project_id": "project-test", "operation_id": "op-rel-exit-2"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert raised.value.safe_retry is False
    assert gateway.closed == []
    assert owner.state()["phase"] == "HELD"


def test_desktop_still_observable_after_close_is_never_reported_released(tmp_path):
    gateway = FakeGuiGateway(desktop_still_present=True)
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-test", "operation_id": "op-rel-deskpresent"}, lambda: None)
    with pytest.raises(DesktopOperationError) as raised:
        owner.release({"project_id": "project-test", "operation_id": "op-rel-deskpresent-2"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert owner.state()["phase"] == "HELD"


def test_release_without_a_launch_is_refused(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.release({"project_id": "project-test", "operation_id": "op-rel-idle"}, lambda: None)
    assert raised.value.code == "DESKTOP_RELEASE_NOT_ACTIVE"
    assert gateway.names == []


def test_held_launch_is_reconciled_by_release_at_the_owner_level(tmp_path):
    gateway = FakeGuiGateway(window_after_polls=10 ** 9)
    owner = _owner(gateway, _policy(tmp_path, window_wait_s=0.5))
    with pytest.raises(DesktopOperationError):
        owner.launch({"project_id": "project-test", "operation_id": "op-held-then-released"}, lambda: None)
    assert owner.state()["phase"] == "HELD"
    receipt = owner.release({"project_id": "project-test", "operation_id": "op-held-reconcile"}, lambda: None)
    assert receipt["release_state"] == "RELEASED"
    assert gateway.closed == _expected_release_close_log(gateway)



# -- daemon / durable coordinator route ------------------------------------


class StubLaunchAdapter(MetadataOnlyDesktopAdapter):
    def __init__(self, *, raise_after_mark: DesktopOperationError | None = None,
                 release_receipt: dict | None = None):
        self.calls: list[dict] = []
        self.raise_after_mark = raise_after_mark
        self.release_receipt = release_receipt or {"verified": True, "release_state": "RELEASED",
                                                   "released_pids": [4242]}

    def status(self, runtime_id=None):
        return {"platform": "fixture", "permission_status": AVAILABLE,
                "control_status": AVAILABLE, "metadata_status": AVAILABLE}

    def enumerate_windows(self, runtime_id=None):
        return []

    def launch_session1_gui(self, request, before_process_create):
        record = {"request": dict(request), "events": []}
        self.calls.append(record)
        before_process_create()
        record["events"].append("mark_effect")
        if self.raise_after_mark is not None:
            raise self.raise_after_mark
        return {"verified": True, "launch_state": "ACTIVE", "launcher_pid": 4242,
                "argv": ["comsol.exe", FLAG], "argv_sha256": "a" * 64, "image_sha256": "b" * 64}

    def release_session1_gui(self, request, before_close):
        record = {"release": dict(request), "events": []}
        self.calls.append(record)
        before_close()
        record["events"].append("mark_effect")
        return dict(self.release_receipt)


def _granted_daemon(tmp_path, adapter):
    with env_patch.dict(os.environ, {"COMSOL_MCP_HOST_CONTROL": "1"}):
        daemon = ControlDaemon(tmp_path / "daemon", desktop_adapter=adapter)
    daemon.project_authority.authorize_operation = (
        lambda project, permission: {"project_id": project, "workspace": str(tmp_path)}
    )
    return daemon


def _gui_request(operation: str, key: str, **extra_arguments) -> dict:
    return {"operation": operation,
            "arguments": {"project_id": "project-a", "idempotency_key": key, **extra_arguments},
            "execution": {}}


def _launch_request(key: str, **extra_arguments) -> dict:
    return _gui_request("desktop.launch_session1_gui", key, **extra_arguments)


def _release_request(key: str, **extra_arguments) -> dict:
    return _gui_request("desktop.release_session1_gui", key, **extra_arguments)


@pytest.mark.parametrize("operation", ["desktop.launch_session1_gui", "desktop.release_session1_gui"])
def test_gui_owner_routes_refused_without_host_control_grant_before_any_claim(tmp_path, operation):
    adapter = StubLaunchAdapter()
    daemon = ControlDaemon(tmp_path / "daemon", desktop_adapter=adapter)
    try:
        response = daemon.dispatch(_gui_request(operation, "must-not-start"))
        assert response["success"] is False
        assert response["error"]["code"] == "PERMISSION_REQUIRED"
        assert "HOST_LAUNCH" in response["error"]["message"]
        assert adapter.calls == []
        assert _operation_count(daemon) == 0
    finally:
        daemon.close()


@pytest.mark.parametrize("operation", ["desktop.launch_session1_gui", "desktop.release_session1_gui"])
def test_gui_owner_routes_reject_forged_fields_and_selected_session(tmp_path, operation):
    adapter = StubLaunchAdapter()
    daemon = _granted_daemon(tmp_path, adapter)
    try:
        forged = daemon.dispatch(_gui_request(operation, "forged", argv=["evil.exe"], window_ref="w"))
        assert forged["success"] is False
        assert forged["error"]["code"] == "INVALID_REQUEST"
        assert "identity fields" in forged["error"]["message"]

        request = {"operation": operation,
                   "arguments": {"project_id": "project-a", "idempotency_key": "forged-session"},
                   "execution": {"session_id": "session-a"}}
        selected = daemon.dispatch(request)
        assert selected["success"] is False
        assert selected["error"]["code"] == "INVALID_REQUEST"
        assert "cannot select session_id" in selected["error"]["message"]
        assert adapter.calls == []
        assert _operation_count(daemon) == 0
    finally:
        daemon.close()


def test_launch_success_routes_through_daemon_and_replays_idempotently(tmp_path):
    adapter = StubLaunchAdapter()
    daemon = _granted_daemon(tmp_path, adapter)
    try:
        first = daemon.dispatch(_launch_request("gui-1"))
        assert first["success"] is True
        assert first["data"]["launch_state"] == "ACTIVE"
        assert first["execution"]["status"] == "SUCCEEDED"
        assert adapter.calls[0]["request"]["project_id"] == "project-a"
        assert (adapter.calls[0]["request"]["operation_id"]
                == first["execution"]["operation_id"])
        assert adapter.calls[0]["events"] == ["mark_effect"]
        replay = daemon.dispatch(_launch_request("gui-1"))
        assert replay["data"] == first["data"]
        assert len(adapter.calls) == 1
        assert _operation_count(daemon) == 1
    finally:
        daemon.close()


def test_release_success_routes_through_daemon_with_its_own_identity(tmp_path):
    adapter = StubLaunchAdapter()
    daemon = _granted_daemon(tmp_path, adapter)
    try:
        launch = daemon.dispatch(_launch_request("gui-rel"))
        assert launch["success"] is True
        released = daemon.dispatch(_release_request("gui-rel-out"))
        assert released["success"] is True
        assert released["data"]["release_state"] == "RELEASED"
        assert released["execution"]["status"] == "SUCCEEDED"
        assert adapter.calls[1]["release"]["operation_id"] == released["execution"]["operation_id"]
        assert adapter.calls[1]["events"] == ["mark_effect"]
        replay = daemon.dispatch(_release_request("gui-rel-out"))
        assert replay["data"] == released["data"]
        assert len(adapter.calls) == 2
    finally:
        daemon.close()


def test_post_mark_failure_is_durably_unknown_and_replayed(tmp_path):
    failure = DesktopOperationError(
        "DESKTOP_LAUNCH_STATE_UNKNOWN", "unresolved after Process Create",
        category=MODEL_BINDING_UNKNOWN, side_effect_started=True, safe_retry=False,
    )
    adapter = StubLaunchAdapter(raise_after_mark=failure)
    daemon = _granted_daemon(tmp_path, adapter)
    try:
        first = daemon.dispatch(_launch_request("gui-unknown"))
        assert first["success"] is False
        assert first["execution"]["status"] == "UNKNOWN"
        assert first["error"]["code"] == "DESKTOP_LAUNCH_STATE_UNKNOWN"
        assert first["error"]["safe_retry"] is False
        assert daemon.store.get_operation(first["execution"]["operation_id"])["status"] == "UNKNOWN"
        replay = daemon.dispatch(_launch_request("gui-unknown"))
        assert replay == first
        assert len(adapter.calls) == 1
    finally:
        daemon.close()


def test_owner_backed_daemon_unknown_fences_the_next_attempt_then_reconciles(tmp_path):
    gateway = FakeGuiGateway(window_after_polls=10 ** 9)
    owner = _owner(gateway, _policy(tmp_path, window_wait_s=0.5))

    class OwnerAdapter(StubLaunchAdapter):
        def launch_session1_gui(self, request, before_process_create):
            self.calls.append({"request": dict(request), "events": []})
            return owner.launch(request, before_process_create)

        def release_session1_gui(self, request, before_close):
            self.calls.append({"release": dict(request), "events": []})
            return owner.release(request, before_close)

    adapter = OwnerAdapter()
    daemon = _granted_daemon(tmp_path, adapter)
    try:
        first = daemon.dispatch(_launch_request("gui-owner-unknown"))
        assert first["execution"]["status"] == "UNKNOWN"
        assert first["error"]["safe_retry"] is False
        retry_new_key = daemon.dispatch(_launch_request("gui-owner-next"))
        assert retry_new_key["success"] is False
        assert retry_new_key["error"]["code"] == "DESKTOP_LAUNCH_STATE_UNKNOWN"
        assert retry_new_key["error"]["safe_retry"] is False
        assert len(gateway.create_process_calls) == 1

        # The same owner is the safe reconcile path for a fenced attempt.
        released = daemon.dispatch(_release_request("gui-owner-release"))
        assert released["success"] is True
        assert released["data"]["release_state"] == "RELEASED"
        assert gateway.closed == _expected_release_close_log(gateway)
        after = daemon.dispatch(_launch_request("gui-owner-after-release"))
        assert after["success"] is False
        assert after["error"]["code"] == "DESKTOP_LAUNCH_ALREADY_RELEASED"
        assert len(gateway.create_process_calls) == 1
    finally:
        daemon.close()


def test_default_platform_adapter_keeps_the_attach_first_surface(tmp_path):
    class NoLaunchAdapter(MetadataOnlyDesktopAdapter):
        def status(self, runtime_id=None):
            return {"platform": "fixture", "permission_status": AVAILABLE,
                    "control_status": AVAILABLE, "metadata_status": AVAILABLE}

        def enumerate_windows(self, runtime_id=None):
            return []

    daemon = _granted_daemon(tmp_path, NoLaunchAdapter())
    try:
        assert not hasattr(daemon.desktop.adapter, "launch_session1_gui")
        assert not hasattr(daemon.desktop.adapter, "release_session1_gui")
        first = daemon.dispatch(_launch_request("gui-attach-first"))
        assert first["success"] is False
        assert first["error"]["code"] == "UNSUPPORTED_CONTROL"
        assert first["execution"]["status"] == "FAILED"
        replay = daemon.dispatch(_launch_request("gui-attach-first"))
        assert replay == first
        released = daemon.dispatch(_release_request("gui-attach-first-release"))
        assert released["success"] is False
        assert released["error"]["code"] == "UNSUPPORTED_CONTROL"
        status = daemon.dispatch({"operation": "desktop.status",
                                  "arguments": {"project_id": "project-a"}, "execution": {}})
        assert status["success"] is True
    finally:
        daemon.close()


def test_other_desktop_routes_still_require_the_window_effect_authority(tmp_path):
    adapter = StubLaunchAdapter()
    daemon = _granted_daemon(tmp_path, adapter)
    try:
        captured = daemon.dispatch({"operation": "desktop.capture",
                                    "arguments": {"project_id": "project-a",
                                                  "idempotency_key": "cap-1",
                                                  "window_ref": "window-ref",
                                                  "region": "window"},
                                    "execution": {}})
        assert captured["success"] is False
        assert captured["error"]["code"] in {"PERMISSION_REQUIRED", "INVALID_REQUEST",
                                             "WINDOW_NOT_FOUND", "MODEL_IDENTITY_UNKNOWN"}
        assert adapter.calls == []
    finally:
        daemon.close()


@pytest.mark.parametrize("problem", ["duplicate", "unproven", "birth_changed"])
def test_private_launch_fences_uncertain_window(tmp_path, problem):
    class ChangingGateway(FakeGuiGateway):
        def enumerate_desktop_windows(self, desktop, members):
            rows = super().enumerate_desktop_windows(desktop, members)
            if rows and problem == "duplicate":
                rows.append(dict(rows[0], hwnd=123))
            return rows

        def member_proof(self, *args):
            row = super().member_proof(*args)
            if problem == "birth_changed" and self.names.count("member_proof") > 1:
                row["birth_utc"] = "UTC:2026-12-09T00:00:01.000000Z"
            return row

    gateway = ChangingGateway()
    if problem == "unproven":
        gateway.unproven_pids.add(gateway.child_pid)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as caught:
        owner.launch({"project_id": "project-test", "operation_id": "op-window"}, lambda: None)
    assert caught.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert owner.state()["phase"] == "HELD" and owner._active is None
    assert gateway.close_posted is None and not gateway.closed
