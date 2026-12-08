"""Process identity probes with harmless child-process coverage."""
import ctypes
import errno
import os
import select
import subprocess
import sys
import time

import pytest

from comsol_mcp import _platform_process as processes


def test_windows_probe_never_uses_os_kill(monkeypatch):
    calls = []
    monkeypatch.setattr(processes, "_windows_process_identity", lambda pid: calls.append(pid) or {"alive": True, "start_epoch_ms": 7})
    monkeypatch.setattr(processes.os, "kill", lambda *_: (_ for _ in ()).throw(AssertionError("Windows probe must not signal")))
    assert processes.process_identity(99, platform_name="nt") == {"alive": True, "start_epoch_ms": 7}
    assert calls == [99]


def test_invalid_pid_is_dead_without_platform_probe(monkeypatch):
    monkeypatch.setattr(processes, "_windows_process_identity", lambda _: (_ for _ in ()).throw(AssertionError("invalid PID")))
    assert processes.process_identity(1, platform_name="nt") == {"alive": False, "start_epoch_ms": None}


def test_darwin_bsdinfo_ctypes_layout_matches_sdk_abi():
    # Verified against this host's SDK: PROC_PIDTBSDINFO=3,
    # PROC_PIDTBSDINFO_SIZE=136, pbi_pid=12, pbi_start_tvsec=120,
    # pbi_start_tvusec=128.
    info = processes._darwin_proc_bsdinfo_type()
    assert ctypes.sizeof(info) == 136
    assert info.pbi_pid.offset == 12
    assert info.pbi_start_tvsec.offset == 120
    assert info.pbi_start_tvusec.offset == 128


def test_darwin_probe_rejects_returned_identity_for_another_pid(monkeypatch):
    info_type = processes._darwin_proc_bsdinfo_type()

    def wrong_pid(_pid, flavor, arg, buffer, size):
        assert (flavor, arg, size) == (3, 0, 136)
        info = ctypes.cast(buffer, ctypes.POINTER(info_type)).contents
        info.pbi_pid = 4322
        info.pbi_status = 2
        info.pbi_start_tvsec = 1_790_000_000
        info.pbi_start_tvusec = 123_000
        return size

    monkeypatch.setattr(processes, "_darwin_proc_pidinfo", lambda: wrong_pid)
    assert processes.process_identity(4321, platform_name="darwin") == {
        "alive": True, "start_epoch_ms": None,
    }


@pytest.mark.parametrize(
    ("result", "call_errno", "stale_errno", "expected"),
    [
        (0, 0, errno.ESRCH, {"alive": True, "start_epoch_ms": None}),
        (135, errno.ESRCH, 0, {"alive": True, "start_epoch_ms": None}),
        (0, errno.EACCES, 0, {"alive": True, "start_epoch_ms": None}),
        (0, errno.ESRCH, 0, {"alive": False, "start_epoch_ms": None}),
    ],
)
def test_darwin_probe_uses_only_current_full_failure_errno(monkeypatch, result, call_errno,
                                                            stale_errno, expected):
    def response(_pid, _flavor, _arg, _buffer, _size):
        ctypes.set_errno(call_errno)
        return result

    monkeypatch.setattr(processes, "_darwin_proc_pidinfo", lambda: response)
    ctypes.set_errno(stale_errno)
    assert processes.process_identity(4321, platform_name="darwin") == expected


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS libproc")
def test_darwin_birth_is_stable_for_exact_harmless_child_and_clears_after_exit():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        first = processes.process_identity(child.pid)
        second = processes.process_identity(child.pid)
        assert first["alive"] is True
        assert type(first["start_epoch_ms"]) is int and first["start_epoch_ms"] > 0
        assert second == first
        assert processes.process_identity_matches(child.pid, first["start_epoch_ms"])
        # The exact birth is part of the ownership predicate; even a one-ms
        # mismatch rejects this otherwise live child.
        assert not processes.process_identity_matches(child.pid, first["start_epoch_ms"] + 1)
    finally:
        child.terminate()
        child.wait(timeout=5)
    dead = processes.process_identity(child.pid)
    assert dead["alive"] is False
    assert dead["start_epoch_ms"] is None
    assert not processes.process_identity_matches(child.pid, first["start_epoch_ms"])


def _wait_for_unreaped_zombie(child: subprocess.Popen, *, timeout_s: float = 5.0) -> bool:
    """True once this exact Popen child has exited but remains unreaped.

    On Darwin an exited child is represented by the kernel zombie marker:
    the Darwin identity query reports it as dead (SZOMB or ESRCH),
    kill(pid, 0) still succeeds because the process-table entry occupies
    the PID, and the Popen has not collected a return code.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if (child.returncode is None
                and processes.process_identity(child.pid)["alive"] is False):
            try:
                os.kill(child.pid, 0)
            except ProcessLookupError:
                return False  # already collected elsewhere; the window was missed
            return True
        time.sleep(0.02)
    return False


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS libproc")
def test_darwin_terminate_process_tree_confirms_unreaped_zombie_child():
    # T36.b regression: a terminated-but-unreaped Popen child is a zombie.
    # kill(pid, 0) still succeeds for it, so the old posix-only polling at
    # the terminate_process_tree identity checks kept reporting the dead
    # child as alive and the call expired as unconfirmed.  The
    # platform-native Darwin probe observes SZOMB and confirms termination
    # while the caller still owns (and reaps) the exact child.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        child.terminate()
        assert _wait_for_unreaped_zombie(child), "no unreaped-exit window was observed for the child"
        # The posix probe contract is unchanged: it cannot see the exit.
        assert processes.process_identity(child.pid, platform_name="posix")["alive"] is True
        started = time.monotonic()
        assert processes.terminate_process_tree(child.pid, timeout_s=5.0) is True
        assert time.monotonic() - started < 1.0
        # The owning Popen object collects its own child; afterwards this
        # test leaves no process-table entry of its own behind.
        assert child.wait(timeout=5) == -15
        with pytest.raises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
        assert processes.process_identity(child.pid)["alive"] is False
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS libproc")
def test_posix_platform_contract_stays_conservative_for_zombie_child():
    # The explicit posix probe must keep its documented conservative answer;
    # the Darwin fix above must not silently change that pinned contract.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        child.terminate()
        assert _wait_for_unreaped_zombie(child), "no unreaped-exit window was observed for the child"
        assert processes.terminate_process_tree(child.pid, timeout_s=0.4,
                                                platform_name="posix") is False
        assert child.wait(timeout=5) == -15
        with pytest.raises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS libproc")
def test_darwin_terminate_process_tree_escalates_sigkill_and_leaves_parent_reap():
    child = subprocess.Popen([sys.executable, "-u", "-c",
                              "import signal, time;"
                              "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
                              "print('ready', flush=True);"
                              "time.sleep(60)"], stdout=subprocess.PIPE, text=True)
    try:
        # Wait for the exact child to install SIG_IGN before the first SIGTERM.
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 5)[0]
        assert child.stdout.readline().strip() == "ready"
        assert processes.terminate_process_tree(child.pid, timeout_s=5.0) is True
        # Termination is confirmed while the entry is still this test's
        # unreaped zombie; the Popen wait then clears it.
        assert child.wait(timeout=5) == -9
        with pytest.raises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()
