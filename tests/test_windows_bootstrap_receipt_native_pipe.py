"""Fake-native contracts for the production Windows named-pipe transport adapters.

SOFTWARE_ONLY: WindowsReceiptChannelNative itself is never executed here -- it
requires a real Windows host and refuses closed on every other OS.  The
adapters (WindowsReceiptPipeServerTransport / WindowsReceiptPipeClientTransport)
are driven through an injected fake seam that mirrors the native surface
method-for-method, with byte-accurate stream semantics, kernel PID query
semantics, DACL readback, and injectable I/O or close failures.  What is proven
is adapter behavior: the pinned DACL plus its exact kernel readback and host
binding gate the pipe, peer PIDs come only from the seam's
GetNamedPipeClientProcessId / GetNamedPipeServerProcessId stand-ins, every frame
is length-prefix bounded, and failure or ambiguity in connect, I/O or close
reduces to UNKNOWN with safe_retry=false and a never-repeated one-shot close.
The fake seam also mirrors the persistent server-accept surface (begin_connect,
accept_connect, flush_pipe, rearm_connect, cancel_connect, connect_is_unsettled,
connect_is_immediate) with scripted answers and per-call counters, so the
gap-free and settle-before-disconnect rules of the adapter can be counted rather
than assumed; that dialect is driven in
tests/test_windows_receipt_persistent_accept.py.
No PASS here is native Windows acceptance.

Runnable without pytest:
    python -B -W error -m tests.test_windows_bootstrap_receipt_native_pipe
"""
from __future__ import annotations

import os
import sys
import threading
import time
import types

try:  # offline no-pytest runs: the imported fixture modules need decorators only
    import pytest  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - offline driver path
    class _ImportStub:
        def __getattr__(self, name):
            return self

        def __call__(self, *args, **kwargs):
            if len(args) == 1 and not kwargs and callable(args[0]):
                return args[0]
            return lambda fn: fn

    _stub = types.ModuleType("pytest")
    _stub.__getattr__ = lambda name: _ImportStub()
    sys.modules["pytest"] = _stub

from comsol_mcp import _windows_bootstrap_receipt_channel as ch
from tests.test_windows_bootstrap_receipt_channel import (
    CLIENT_PID, DAEMON_IMAGE, DAEMON_PID, Env, PIPE_NAME, raises)


class PipeObject:
    def __init__(self, name, sddl):
        self.name, self.sddl = name, sddl
        self.to_server, self.to_client = bytearray(), bytearray()
        self.server_closed, self.client_closed = False, False


class Handle:
    def __init__(self, pipe, side):
        self.pipe, self.side = pipe, side


class FakeNative:
    """Byte-accurate stand-in for the WindowsReceiptChannelNative seam surface."""

    def __init__(self, *, server_pid=DAEMON_PID, client_pid=CLIENT_PID, readback=None,
                 fail_create=False, fail_open=False, fail_security=False,
                 fail_client_pid=False, fail_server_pid=False, connect_result="CONNECTED",
                 allow_write=True, begin_answer="PENDING", accept_answers=None,
                 cancel_answer="STOPPED", flush_answer="SETTLED",
                 disconnect_answer="OK", fail_begin=False, fail_accept=False,
                 fail_flush=False, fail_cancel=False, fail_rearm=False):
        self.pipes = {}
        self.server_pid, self.client_pid = server_pid, client_pid
        self.readback = readback
        self.fail_create, self.fail_open, self.fail_security = fail_create, fail_open, fail_security
        self.fail_client_pid, self.fail_server_pid = fail_client_pid, fail_server_pid
        self.fail_close = False
        self.connect_result = connect_result
        self.allow_write = allow_write
        self.close_calls = 0
        self.created_with = []
        # persistent server-accept script: what each seam call answers, and how
        # often the adapter actually asked
        self.begin_answer = begin_answer
        self.accept_answers = list(accept_answers or [])
        self.cancel_answer = cancel_answer
        self.flush_answer = flush_answer
        self.disconnect_answer = disconnect_answer
        self.fail_begin, self.fail_accept = fail_begin, fail_accept
        self.fail_flush, self.fail_cancel, self.fail_rearm = (fail_flush, fail_cancel,
                                                              fail_rearm)
        self.outstanding: dict = {}
        self.cancelled: set = set()
        # handles whose connect completed before it was armed: good connection,
        # no pending operation, and an event that is never signaled
        self.immediate: set = set()
        self.begin_calls = self.accept_calls = 0
        self.cancel_calls = self.disconnect_calls = self.flush_calls = 0

    def create_pipe(self, pipe_name, sddl):
        if self.fail_create:
            raise OSError("fixture CreateNamedPipeW failed")
        live = self.pipes.get(pipe_name)
        if live is not None and not live.server_closed:
            # FILE_FLAG_FIRST_PIPE_INSTANCE: a second live instance of the
            # pinned name is refused, exactly like the real flag.
            raise OSError("fixture: pinned name already has a live instance")
        pipe = PipeObject(pipe_name, sddl)
        self.pipes[pipe_name] = pipe
        self.created_with.append(sddl)
        return Handle(pipe, "server")

    def canonical_sddl(self, sddl):
        return sddl

    def pipe_security_sddl(self, handle):
        if self.fail_security:
            raise OSError("fixture GetSecurityInfo failed")
        return handle.pipe.sddl if self.readback is None else self.readback

    def open_pipe(self, pipe_name):
        if self.fail_open:
            raise OSError("fixture CreateFileW failed")
        pipe = self.pipes.get(pipe_name)
        if pipe is None or pipe.server_closed:
            raise OSError("fixture: no live pipe instance for the pinned name")
        return Handle(pipe, "client")

    def connect_pipe(self, handle, timeout_ms):
        return self.connect_result

    def _stream(self, handle):
        return handle.pipe.to_server if handle.side == "server" else handle.pipe.to_client

    def _peer_closed(self, handle):
        return handle.pipe.client_closed if handle.side == "server" else handle.pipe.server_closed

    def read_pipe(self, handle, size, timeout_ms):
        stream = self._stream(handle)
        deadline = time.monotonic() + min(timeout_ms, 10_000) / 1000.0
        while not stream:
            if self._peer_closed(handle):
                return b""
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.002)
        chunk = bytes(stream[:size])
        del stream[:size]
        return chunk

    def write_pipe(self, handle, data, timeout_ms):
        if not self.allow_write:
            return False
        target = handle.pipe.to_client if handle.side == "server" else handle.pipe.to_server
        target.extend(bytes(data))
        return True

    def pipe_client_pid(self, handle):
        if self.fail_client_pid:
            raise OSError("fixture GetNamedPipeClientProcessId failed")
        return self.client_pid

    def pipe_server_pid(self, handle):
        if self.fail_server_pid:
            raise OSError("fixture GetNamedPipeServerProcessId failed")
        return self.server_pid

    def close_pipe(self, handle):
        self.close_calls += 1
        if handle.side == "server":
            handle.pipe.server_closed = True
        else:
            handle.pipe.client_closed = True
        if self.fail_close:
            raise OSError("fixture CloseHandle failed")

    # -- persistent server-accept surface, mirroring the seam's stated rules --

    def begin_connect(self, handle):
        self.begin_calls += 1
        if self.fail_begin:
            raise OSError("fixture begin_connect gave no answer")
        if handle in self.outstanding:
            return "PENDING"  # the same operation, never a second ConnectNamedPipe
        if self.begin_answer not in ("PENDING", "CONNECTED", "FAILED", "UNKNOWN"):
            raise AssertionError("fixture begin_answer is outside the seam vocabulary")
        if self.begin_answer in ("PENDING", "CONNECTED"):
            # "CONNECTED" models ERROR_PIPE_CONNECTED: the client connected
            # before ConnectNamedPipe was called, so the connection is good while
            # no overlapped operation is pending and its event stays unsignaled
            self.outstanding[handle] = True
            if self.begin_answer == "CONNECTED":
                self.immediate.add(handle)
            return "PENDING"
        return self.begin_answer

    def accept_connect(self, handle, timeout_ms):
        self.accept_calls += 1
        if self.fail_accept:
            raise OSError("fixture accept_connect gave no answer")
        if handle not in self.outstanding:
            return "UNKNOWN"
        if handle in self.immediate:
            answer = "CONNECTED"  # no wait and no overlapped result exist for this
        else:
            answer = self.accept_answers.pop(0) if self.accept_answers else "STOPPED"
        if answer == "CONNECTED":
            self.outstanding.pop(handle, None)
            self.immediate.discard(handle)
        elif answer not in ("STOPPED", "UNKNOWN"):
            raise AssertionError("fixture accept answer is outside the seam vocabulary")
        return answer

    def connect_is_unsettled(self, handle):
        return handle in self.outstanding

    def connect_is_immediate(self, handle):
        # the seam is the only witness of whether its outstanding connect is a
        # real wait or a connection that completed before it was armed
        return handle in self.immediate

    def flush_pipe(self, handle):
        self.flush_calls += 1
        if self.fail_flush:
            raise OSError("fixture flush_pipe gave no answer")
        if self.flush_answer not in ("SETTLED", "UNKNOWN", "RUNNING"):
            raise AssertionError("fixture flush answer is outside the seam vocabulary")
        if self.flush_answer == "RUNNING":
            # a synchronous call that has not answered inside the caller's bound
            time.sleep(5.0)
            return "SETTLED"
        return self.flush_answer

    def rearm_connect(self, handle):
        self.disconnect_calls += 1
        if self.fail_rearm:
            raise OSError("fixture rearm_connect gave no answer")
        if handle in self.outstanding:
            return "UNKNOWN"
        if self.disconnect_answer not in ("OK", "FAILED"):
            raise AssertionError("fixture disconnect answer is outside the seam vocabulary")
        if self.disconnect_answer == "FAILED":
            # no documented FALSE status proves the previous client is gone
            return "UNKNOWN"
        return self.begin_connect(handle)

    def cancel_connect(self, handle):
        self.cancel_calls += 1
        if self.fail_cancel:
            raise OSError("fixture cancel_connect gave no answer")
        if handle not in self.outstanding or handle in self.cancelled:
            return "UNKNOWN"  # a cancellation is requested at most once
        if handle in self.immediate:
            # nothing was pending, so nothing is cancelled: the client simply
            # stands connected and unserved
            self.outstanding.pop(handle, None)
            self.immediate.discard(handle)
            self.cancelled.add(handle)
            return "CONNECTED"
        self.cancelled.add(handle)
        if self.cancel_answer not in ("STOPPED", "CONNECTED", "UNKNOWN"):
            raise AssertionError("fixture cancel answer is outside the seam vocabulary")
        if self.cancel_answer in ("STOPPED", "CONNECTED"):
            self.outstanding.pop(handle, None)
        return self.cancel_answer


def server_transport(env, native):
    """One one-shot receipt transport; the gap-free dialect is driven elsewhere."""
    return ch.WindowsReceiptPipeServerTransport(authority=env.authority, native=native,
                                                identity_api=env.machine.api(DAEMON_PID),
                                                persistent_accept=False)


def ack_frame(env):
    row = env.machine.rows[DAEMON_PID]
    return ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "ACK",
                            "server_nonce": ch.new_nonce(),
                            "service_name": env.authority.primary_service_name,
                            "service_sid": env.authority.primary_service_sid,
                            "pid": DAEMON_PID,
                            "process_start_epoch_ms": row["creation_epoch_ms"],
                            "process_start_filetime_hex": row["creation_filetime_hex"]})


def test_native_seam_requires_windows_and_adapters_refuse_missing_inputs():
    if os.name == "nt":  # pragma: no cover - exercised only on a real Windows host
        ch.WindowsReceiptChannelNative()
    else:
        raises(lambda: ch.WindowsReceiptChannelNative(), "RECEIPT_CHANNEL_WINDOWS_REQUIRED")
    raises(lambda: ch.WindowsReceiptPipeServerTransport(authority=None, native=FakeNative(),
                                                        identity_api=None),
           "RECEIPT_CHANNEL_TRANSPORT_REQUIRED")
    raises(lambda: ch.WindowsReceiptPipeServerTransport(authority=None, native=None,
                                                        identity_api=None),
           "RECEIPT_CHANNEL_TRANSPORT_REQUIRED")
    raises(lambda: ch.WindowsReceiptPipeClientTransport(pipe_name=r"\\flake\pipe",
                                                        native=FakeNative()),
           "RECEIPT_CHANNEL_AUTHORITY_INVALID")
    raises(lambda: ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME, native=None),
           "RECEIPT_CHANNEL_TRANSPORT_REQUIRED")


def test_server_open_requires_pinned_dacl_exact_readback_and_host_binding():
    with Env() as env:
        pinned = ch.build_pipe_sddl(env.authority)
        ok = FakeNative()
        transport = server_transport(env, ok)
        transport.open()
        assert ok.pipes[PIPE_NAME].sddl == pinned
        assert ok.created_with == [pinned]
        raises(lambda: transport.open(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        raises(lambda: server_transport(env, ok).open(),
               "RECEIPT_CHANNEL_PIPE_CREATE_FAILED")  # second live instance of the name
        loose = FakeNative(readback=pinned + "(A;;GA;;;IU)")
        raises(lambda: server_transport(env, loose).open(),
               "RECEIPT_CHANNEL_PIPE_DACL_READBACK_MISMATCH")
        unreadable = FakeNative(fail_security=True)
        raises(lambda: server_transport(env, unreadable).open(),
               "RECEIPT_CHANNEL_PIPE_SECURITY_UNKNOWN")
        other_host = FakeNative(server_pid=DAEMON_PID + 1)
        raises(lambda: server_transport(env, other_host).open(),
               "RECEIPT_CHANNEL_PIPE_HOST_UNBOUND")
        unprovable = FakeNative(fail_server_pid=True)
        raises(lambda: server_transport(env, unprovable).open(),
               "RECEIPT_CHANNEL_PIPE_HOST_PID_UNKNOWN")
        failed = FakeNative(fail_create=True)
        raises(lambda: server_transport(env, failed).open(),
               "RECEIPT_CHANNEL_PIPE_CREATE_FAILED")


def test_frame_exchange_and_kernel_peer_pid_from_the_seam_only():
    with Env() as env:
        native = FakeNative()
        transport = server_transport(env, native)
        transport.open()
        raises(lambda: transport.read_frame(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        raises(lambda: transport.peer_pid(), "RECEIPT_CHANNEL_PEER_PID_UNKNOWN")
        timed = FakeNative(connect_result="TIMEOUT")
        timed_transport = server_transport(env, timed)
        timed_transport.open()
        assert timed_transport.accept(1) is False
        raises(lambda: timed_transport.accept(1), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        timed_transport.close()
        assert transport.accept(1) is True
        hello = env.hello(ch.new_nonce())
        native.pipes[PIPE_NAME].to_server.extend(hello)
        assert transport.read_frame() == hello
        assert transport.peer_pid() == CLIENT_PID
        ack = ack_frame(env)
        transport.write_frame(ack)
        assert bytes(native.pipes[PIPE_NAME].to_client) == ack
        native.fail_client_pid = True
        raises(lambda: transport.peer_pid(), "RECEIPT_CHANNEL_PEER_PID_UNKNOWN")


def test_frame_bounds_and_partial_streams_reduce_to_unknown_without_retry():
    with Env() as env:
        def opened():
            native = FakeNative()
            transport = server_transport(env, native)
            transport.open()
            transport.accept(1)
            return native, transport

        native, transport = opened()
        oversized = (ch.MAX_CHANNEL_FRAME_BYTES + 1).to_bytes(4, "big") + b"junk"
        native.pipes[PIPE_NAME].to_server.extend(oversized)
        raises(lambda: transport.read_frame(), "RECEIPT_CHANNEL_PIPE_FRAME_TOO_LARGE")
        raises(lambda: transport.read_frame(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        native, transport = opened()
        native.pipes[PIPE_NAME].to_server.extend((100).to_bytes(4, "big") + b"short")
        native.pipes[PIPE_NAME].client_closed = True
        raises(lambda: transport.read_frame(), "RECEIPT_CHANNEL_PIPE_READ_UNKNOWN")
        raises(lambda: transport.read_frame(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        native, transport = opened()
        before = bytes(native.pipes[PIPE_NAME].to_client)
        raises(lambda: transport.write_frame(b"\x00\x00\xff\xff" + b"body"),
               "RECEIPT_CHANNEL_FRAME_INVALID")
        raises(lambda: transport.write_frame(b"not-a-frame-at-all"),
               "RECEIPT_CHANNEL_FRAME_INVALID")
        assert bytes(native.pipes[PIPE_NAME].to_client) == before
        native.allow_write = False
        good = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "ACK"})
        raises(lambda: transport.write_frame(good), "RECEIPT_CHANNEL_PIPE_WRITE_UNKNOWN")


def test_client_transport_bounds_replies_and_refuses_use_after_close():
    with Env() as env:
        native = FakeNative()
        transport = server_transport(env, native)
        transport.open()
        transport.accept(1)
        client = ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME, native=native)
        raises(lambda: client.peer_pid(), "RECEIPT_CHANNEL_PEER_PID_UNKNOWN")
        unopenable = FakeNative(fail_open=True)
        raises(lambda: ch.WindowsReceiptPipeClientTransport(
            pipe_name=PIPE_NAME, native=unopenable).request(
                ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "HELLO"})),
            "RECEIPT_CHANNEL_PIPE_OPEN_UNKNOWN")
        reply = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "ACK"})
        native.pipes[PIPE_NAME].to_client.extend(reply)
        hello = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "HELLO"})
        assert client.request(hello) == reply
        assert client.peer_pid() == DAEMON_PID
        assert bytes(native.pipes[PIPE_NAME].to_server) == hello
        native.pipes[PIPE_NAME].to_client.extend((ch.MAX_CHANNEL_FRAME_BYTES + 1)
                                                 .to_bytes(4, "big"))
        raises(lambda: client.request(hello), "RECEIPT_CHANNEL_PIPE_FRAME_TOO_LARGE")
        client.close()
        client.close()
        raises(lambda: client.request(hello), "RECEIPT_CHANNEL_TRANSPORT_STATE")


def test_client_rechecks_the_kernel_server_pid_and_fences_drift():
    with Env() as env:
        native = FakeNative()
        server = server_transport(env, native)
        server.open()
        client = ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME, native=native)
        hello = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "HELLO"})
        native.pipes[PIPE_NAME].to_client.extend(
            ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "ACK"}))
        client.request(hello)
        assert client.peer_pid() == DAEMON_PID
        native.server_pid += 1
        raises(lambda: client.peer_pid(), "RECEIPT_CHANNEL_PEER_PID_UNKNOWN")
        before = bytes(native.pipes[PIPE_NAME].to_server)
        raises(lambda: client.request(hello), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert bytes(native.pipes[PIPE_NAME].to_server) == before
        client.close()
        server.close()


def test_one_shot_close_holds_ambiguity_as_unknown_forever():
    with Env() as env:
        native = FakeNative()
        transport = server_transport(env, native)
        transport.open()
        transport.close()
        transport.close()
        assert native.close_calls == 1
        raises(lambda: transport.open(), "RECEIPT_CHANNEL_TRANSPORT_STATE")

        native2 = FakeNative()
        transport2 = server_transport(env, native2)
        transport2.open()
        unproven_server_handle = transport2._handle
        native2.fail_close = True
        raises(lambda: transport2.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert transport2._close_unconfirmed_handles == [unproven_server_handle]
        raises(lambda: transport2.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native2.close_calls == 1  # the failed close is never repeated
        raises(lambda: transport2.open(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")

        native3 = FakeNative()
        transport3 = server_transport(env, native3)
        transport3.open()
        transport3.accept(1)
        client = ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME, native=native3)
        native3.pipes[PIPE_NAME].to_client.extend(
            ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "ACK"}))
        hello = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "HELLO"})
        client.request(hello)
        unproven_client_handle = client._handle
        native3.fail_close = True
        raises(lambda: client.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert client._close_unconfirmed_handles == [unproven_client_handle]
        raises(lambda: client.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native3.close_calls == 1
        raises(lambda: client.request(hello), "RECEIPT_CHANNEL_TRANSPORT_STATE")


def test_peer_identity_and_accept_failures_are_fenced_without_a_second_native_attempt():
    with Env() as env:
        bad_security = FakeNative(fail_security=True)
        bad_security.fail_close = True
        bad_server = server_transport(env, bad_security)
        raises(lambda: bad_server.open(), "RECEIPT_CHANNEL_PIPE_SECURITY_UNKNOWN")
        assert len(bad_server._close_unconfirmed_handles) == 1
        assert bad_server._close_unconfirmed_handles[0].side == "server"
        raises(lambda: bad_server.open(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert bad_security.close_calls == 1

        native = FakeNative()
        server = server_transport(env, native)
        server.open()
        calls = []

        def unknown_accept(handle, timeout):
            calls.append((handle, timeout))
            raise OSError("ConnectNamedPipe outcome unknown")

        native.connect_pipe = unknown_accept
        raises(lambda: server.accept(1), "RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN")
        raises(lambda: server.accept(1), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert len(calls) == 1

        client_native = FakeNative()
        client_server = server_transport(env, client_native)
        client_server.open()
        client_native.fail_server_pid = True
        client_native.fail_close = True
        client = ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME, native=client_native)
        hello = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "HELLO"})
        raises(lambda: client.request(hello), "RECEIPT_CHANNEL_PEER_PID_UNKNOWN")
        assert len(client._close_unconfirmed_handles) == 1
        assert client._close_unconfirmed_handles[0].side == "client"
        raises(lambda: client.request(hello), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert client_native.close_calls == 1


def test_server_and_client_refuse_reuse_after_ambiguous_io():
    with Env() as env:
        native = FakeNative()
        server = server_transport(env, native)
        server.open()
        server.accept(1)
        native.allow_write = False
        frame = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "ACK"})
        raises(lambda: server.write_frame(frame), "RECEIPT_CHANNEL_PIPE_WRITE_UNKNOWN")
        native.allow_write = True
        raises(lambda: server.write_frame(frame), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert not native.pipes[PIPE_NAME].to_client

        other_native = FakeNative()
        other_server = server_transport(env, other_native)
        other_server.open()
        other_server.accept(1)
        client = ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME, native=other_native)
        other_native.allow_write = False
        raises(lambda: client.request(frame), "RECEIPT_CHANNEL_PIPE_WRITE_UNKNOWN")
        other_native.allow_write = True
        raises(lambda: client.request(frame), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert not other_native.pipes[PIPE_NAME].to_server


def test_full_receipt_session_over_the_native_transport_adapters():
    with Env() as env:
        receipt = env.applied()
        native = FakeNative()
        server = server_transport(env, native)
        server.open()  # creation is local; the accept loop waits for the owner below
        client_transport = ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME,
                                                                native=native)
        client = ch.BootstrapReceiptTransferClient(
            installer=env.installer, receipt=receipt, signing=env.signing,
            transport_factory=lambda: client_transport,
            identity_api=env.machine.api(CLIENT_PID),
            expected_primary_binary_path=DAEMON_IMAGE)
        holder = {}

        def serve():
            try:
                server.accept()
                holder["sink_result"] = env.sink.serve_session(server)
            except BaseException as exc:
                holder["sink_error"] = exc

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            client.open()
            holder["record"] = client.transfer()
        except BaseException as exc:
            holder["client_error"] = exc
        thread.join(30)
        assert holder.get("client_error") is None, holder.get("client_error")
        assert holder.get("sink_error") is None, holder.get("sink_error")
        assert thread.is_alive() is False
        assert holder["sink_result"]["status"] == "ACCEPTED"
        assert holder["record"]["phase"] == "APPLY"
        assert holder["record"]["owner_pid"] == CLIENT_PID
        assert holder["record"]["daemon_pid"] == DAEMON_PID
        assert client.pending_state() == "ACCEPTED"
        raises(lambda: client.open(), "RECEIPT_CHANNEL_SESSION_ACTIVE")
        client.close()
        server.close()
        # The original receipt had its one opening attempt; a fresh client over
        # fresh adapters is fenced before any byte moves.
        second_transport = ch.WindowsReceiptPipeClientTransport(pipe_name=PIPE_NAME,
                                                                native=native)
        second = ch.BootstrapReceiptTransferClient(
            installer=env.installer, receipt=receipt, signing=env.signing,
            transport_factory=lambda: second_transport,
            identity_api=env.machine.api(CLIENT_PID),
            expected_primary_binary_path=DAEMON_IMAGE)
        raises(lambda: second.open(), "RECEIPT_CHANNEL_RECEIPT_ONE_SHOT")


TESTS = [
    test_native_seam_requires_windows_and_adapters_refuse_missing_inputs,
    test_server_open_requires_pinned_dacl_exact_readback_and_host_binding,
    test_frame_exchange_and_kernel_peer_pid_from_the_seam_only,
    test_frame_bounds_and_partial_streams_reduce_to_unknown_without_retry,
    test_client_transport_bounds_replies_and_refuses_use_after_close,
    test_one_shot_close_holds_ambiguity_as_unknown_forever,
    test_full_receipt_session_over_the_native_transport_adapters,
]

if __name__ == "__main__":
    failures = 0
    for case in TESTS:
        try:
            case()
            print("PASS", case.__name__)
        except Exception as exc:  # noqa: BLE001 - offline driver
            failures += 1
            print("FAIL", case.__name__, repr(exc))
    raise SystemExit(1 if failures else 0)

