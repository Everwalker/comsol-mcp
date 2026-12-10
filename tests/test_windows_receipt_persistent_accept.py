"""Persistent server-accept contracts for the receipt lane's idle listener.

SOFTWARE_ONLY fake-native evidence.  Nothing here touches a Windows host: the
adapter (WindowsReceiptPipeServerTransport in its persistent dialect) is driven
through the scripted fake seam of
tests/test_windows_bootstrap_receipt_native_pipe.py, whose persistent methods
mirror the seam's stated answers and count every call.  What is proven is the
adapter's bookkeeping: one outstanding connect survives many bounded idle polls
with nothing cancelled, closed or re-created; a shutdown cancellation is asked
for at most once and its answer is then only ever repeated; a client that wins
the cancellation race stays visible as a lost APPLY rather than a clean stop; an
unprovable poll or cancellation fences the listener, retains the operation and
refuses any close of that handle; a served session is never disconnected until
the peer is proved to have read what the sink wrote, and only a settled session
returns the SAME instance to a pending connect.  The busy window a live session
creates is asserted, not argued away.  None of this is native Windows
acceptance: the real ConnectNamedPipe / DisconnectNamedPipe / FlushFileBuffers
behavior on a host stays NOT_RUN.
The settle witness that makes session reuse safe at all is taken exactly once per
session, by result_read_proven(); end_session() only consumes that recorded
answer, and a session whose read was never proved keeps its pipe handle forever.
An arming race is kept visible as a distinct status rather than being counted as
idle readiness: connect_is_immediate()/client_arrived() say the pinned instance is
already occupied by an unserved client, which is preserved (never replayed) and is
answered by the next accept() without a wait or a cancellation.

Runnable without pytest:
    python -B -W error -m tests.test_windows_receipt_persistent_accept
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

from comsol_mcp import _windows_bootstrap_receipt_channel as ch
from tests.test_windows_bootstrap_receipt_channel import (
    CLIENT_PID, DAEMON_IMAGE, DAEMON_PID, Env, PIPE_NAME, raises)
from tests.test_windows_bootstrap_receipt_native_pipe import FakeNative, server_transport


def gap_free_transport(env, native):
    return ch.WindowsReceiptPipeServerTransport(authority=env.authority, native=native,
                                                identity_api=env.machine.api(DAEMON_PID),
                                                persistent_accept=True)


def test_connected_session_cannot_be_closed_without_read_proof():
    with Env() as env:
        native = FakeNative(accept_answers=["CONNECTED"])
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.accept(1) == "CONNECTED"
        held = transport._handle
        frame = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "RESULT"})
        transport.write_frame(frame)
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0
        assert transport._close_unconfirmed_handles == [held]
        assert bytes(native.pipes[PIPE_NAME].to_client) == frame


def test_no_new_frame_can_be_written_after_session_read_proof():
    with Env() as env:
        native = FakeNative(accept_answers=["CONNECTED"])
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.accept(1) == "CONNECTED"
        assert transport.result_read_proven() is True
        frame = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "RESULT"})
        raises(lambda: transport.write_frame(frame), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert bytes(native.pipes[PIPE_NAME].to_client) == b""


def test_open_arms_one_connect_and_keeps_a_client_that_connected_first():
    with Env() as env:
        # ERROR_PIPE_CONNECTED at arm time is a good connection with no pending
        # operation and an unsignaled event: the next poll must answer it, never
        # wait on an event no kernel operation will ever signal
        native = FakeNative(begin_answer="CONNECTED")
        transport = gap_free_transport(env, native)
        transport.open()
        assert native.begin_calls == 1 and native.accept_calls == 0
        assert transport.listen_proved() is True
        assert native.immediate and native.outstanding
        # the instance is OCCUPIED, not free: readiness for the next accept() and
        # idleness are separate facts and are answered separately
        assert transport.client_arrived() is True
        assert transport.accept(1) == "CONNECTED"
        assert transport.client_arrived() is False   # the arrival became the session
        assert transport.peer_pid() == CLIENT_PID
        assert native.immediate == set() and native.outstanding == {}
        assert native.begin_calls == 1 and native.cancel_calls == 0


def test_an_arrived_client_is_never_counted_as_a_waiting_listener():
    with Env() as env:
        # a client that connected before the arm call must never be mistaken for
        # an idle round, and must never be quietly consumed or cancelled away
        native = FakeNative(begin_answer="CONNECTED")
        transport = gap_free_transport(env, native)
        transport.open()
        held = transport._handle
        assert transport.client_arrived() is True
        assert native.accept_calls == 0           # nothing consumed it on its own
        assert native.cancel_calls == 0           # and nothing cancelled it
        # shutdown with that client still unserved is NOT a clean stop
        assert transport.cancel_pending() == "CONNECTED"
        assert transport.cancel_pending() == "CONNECTED"
        assert native.cancel_calls == 1           # the seam is asked exactly once
        assert native.outstanding == {}           # the seam holds nothing in flight
        assert transport._unserved_connect is True
        assert transport.listen_proved() is False
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0            # the handle is retained, never closed
        assert transport._close_unconfirmed_handles == [held]
        # an unresolved close does not erase the fact that a client connected and
        # was never served
        assert transport.client_arrived() is True


def test_the_rearm_can_already_meet_the_next_client():
    with Env() as env:
        # DisconnectNamedPipe then ConnectNamedPipe is not atomic: the next
        # transfer can land inside that window, and the re-arm must record the
        # arrival instead of claiming a freshly idle listener
        native = FakeNative(begin_answer="CONNECTED")
        transport = gap_free_transport(env, native)
        transport.open()
        held = transport._handle
        assert transport.accept(1) == "CONNECTED"
        assert transport.client_arrived() is False
        assert transport.result_read_proven() is True
        transport.end_session()
        assert (native.disconnect_calls, native.begin_calls) == (1, 2)
        assert transport._handle is held
        assert transport.client_arrived() is True
        assert transport.listen_proved() is True
        assert transport.accept(1) == "CONNECTED"
        assert transport.client_arrived() is False
        assert native.begin_calls == 2            # no extra ConnectNamedPipe per poll
        assert native.accept_calls == 2


def test_next_client_waits_across_settled_session_disconnect_and_rearm(monkeypatch):
    with Env() as env:
        native = FakeNative(begin_answer="CONNECTED")
        server = gap_free_transport(env, native)
        server.open()
        held = server._handle
        assert server.accept(1) == "CONNECTED"
        server.write_frame(ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "RESULT"}))
        # FakeNative's flush answer models the peer-read witness; it is not a
        # claim about real Windows delivery.
        assert server.result_read_proven() is True

        client_native = object.__new__(ch.WindowsReceiptChannelNative)
        calls = []

        def open_file(*args):
            calls.append(args)
            return -1 if native.disconnect_calls == 0 else 42

        client_native._fn = {"CreateFileW": open_file}
        monkeypatch.setattr(client_native, "_last_error", lambda: 231)
        clock = [0.0]

        def sleep(delay):
            clock[0] += delay
            server.end_session()

        monkeypatch.setattr(ch, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
        assert client_native.open_pipe(PIPE_NAME) == 42
        assert len(calls) == 2
        assert (native.flush_calls, native.disconnect_calls, native.begin_calls) == (1, 1, 2)
        assert server._handle is held
        assert server.accept(1) == "CONNECTED"


def test_idle_rounds_re_enter_one_connect_and_touch_nothing():
    with Env() as env:
        native = FakeNative(accept_answers=["STOPPED"] * 40)
        transport = gap_free_transport(env, native)
        transport.open()
        held = transport._handle
        for _ in range(40):
            assert transport.accept(1) == "STOPPED"
            assert transport.listen_proved() is True
            assert transport._handle is held
        assert (native.begin_calls, native.accept_calls) == (1, 40)
        assert native.cancel_calls == 0
        assert native.disconnect_calls == 0
        assert native.close_calls == 0
        assert native.connect_is_unsettled(held) is True


def test_clean_shutdown_cancels_once_and_releases_once():
    with Env() as env:
        native = FakeNative()
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.cancel_pending() == "STOPPED"
        assert transport.cancel_pending() == "STOPPED"      # the recorded answer only
        assert native.cancel_calls == 1
        assert transport.listen_proved() is False
        transport.close()
        transport.close()
        assert native.close_calls == 1
        assert native.outstanding == {}


def test_cancellation_race_reports_an_unserved_client_instead_of_a_clean_stop():
    with Env() as env:
        native = FakeNative(cancel_answer="CONNECTED")
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.cancel_pending() == "CONNECTED"
        assert transport._unserved_connect is True
        assert transport.cancel_pending() == "CONNECTED"
        assert native.cancel_calls == 1
        # an unserved client may still hold unread data, so this handle is
        # retained rather than released, and the refusal never turns into a close
        held = transport._handle
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0
        assert transport._close_unconfirmed_handles == [held]


def test_a_failed_wait_is_unknown_and_is_never_reported_as_an_idle_round():
    with Env() as env:
        native = FakeNative(accept_answers=["UNKNOWN"], cancel_answer="UNKNOWN")
        transport = gap_free_transport(env, native)
        transport.open()
        held = transport._handle
        assert transport.accept(1) == "UNKNOWN"
        assert transport.listen_proved() is False
        raises(lambda: transport.accept(1), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert (native.accept_calls, native.begin_calls) == (1, 1)
        assert native.cancel_calls == 0 and native.disconnect_calls == 0
        # the only permitted next step is the shutdown cancellation, exactly once
        assert transport.cancel_pending() == "UNKNOWN"
        assert transport.cancel_pending() == "UNKNOWN"
        assert native.cancel_calls == 1
        # an unsettled connect makes this handle uncloseable, now and forever
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0
        assert transport._close_unconfirmed_handles == [held]


def test_an_unproved_peer_read_keeps_the_data_and_retains_the_handle():
    with Env() as env:
        # FlushFileBuffers FALSE is not a delivery proof: the client may already
        # be gone with the RESULT still unread inside the pipe
        native = FakeNative(accept_answers=["CONNECTED"], flush_answer="UNKNOWN")
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.accept(1) == "CONNECTED"
        frame = ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "ACK"})
        transport.write_frame(frame)
        assert bytes(native.pipes[PIPE_NAME].to_client) == frame
        assert transport.result_read_proven() is False
        assert native.flush_calls == 1              # the witness is taken once, here
        raises(lambda: transport.end_session(), "RECEIPT_CHANNEL_SESSION_UNSETTLED")
        assert native.flush_calls == 1
        assert native.disconnect_calls == 0      # unread pipe data is never discarded
        assert native.begin_calls == 1           # and the listener is never re-armed
        assert transport.listen_proved() is False
        assert bytes(native.pipes[PIPE_NAME].to_client) == frame  # still undelivered
        raises(lambda: transport.end_session(), "RECEIPT_CHANNEL_SESSION_UNSETTLED")
        assert native.flush_calls == 1           # the settle attempt is never retried
        held = transport._handle
        assert transport.cancel_pending() == "UNKNOWN"
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0           # no close is ever attempted, let alone twice
        assert transport._close_unconfirmed_handles == [held]


def test_a_failed_disconnect_never_rearms_the_instance():
    with Env() as env:
        native = FakeNative(accept_answers=["CONNECTED"], disconnect_answer="FAILED")
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.accept(1) == "CONNECTED"
        assert transport.result_read_proven() is True
        raises(lambda: transport.end_session(), "RECEIPT_CHANNEL_PIPE_REARM_UNKNOWN")
        # no documented FALSE status proves the old client is gone, so nothing may
        # be armed that the previous client could still be handed
        assert native.begin_calls == 1 and native.disconnect_calls == 1
        assert transport.listen_proved() is False
        raises(lambda: transport.accept(1), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        # the RESULT was proved read, so releasing this instance is safe
        transport.close()
        assert native.close_calls == 1


def test_an_unfinished_settle_leaves_nothing_to_disconnect_or_close():
    with Env() as env:
        native = FakeNative(accept_answers=["CONNECTED"], flush_answer="RUNNING")
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.accept(1) == "CONNECTED"
        # the settle bound is enforced from outside a call that has none of its own
        assert transport.result_read_proven(settle_wait_ms=10) is False
        raises(lambda: transport.end_session(), "RECEIPT_CHANNEL_SESSION_UNSETTLED")
        assert native.disconnect_calls == 0
        assert transport.cancel_pending() == "UNKNOWN"
        held = transport._handle
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0
        assert transport._close_unconfirmed_handles == [held]


def test_a_settled_session_returns_the_same_instance_to_a_pending_connect():
    with Env() as env:
        native = FakeNative(accept_answers=["CONNECTED", "STOPPED"])
        transport = gap_free_transport(env, native)
        transport.open()
        held = transport._handle
        assert transport.accept(1) == "CONNECTED"
        assert transport.listen_proved() is False   # the busy window is a real window
        assert native.connect_is_unsettled(held) is False
        assert transport.result_read_proven() is True
        assert native.flush_calls == 1
        transport.end_session()
        assert (native.disconnect_calls, native.begin_calls) == (1, 2)
        assert transport._handle is held            # the SAME instance, never re-created
        assert transport.listen_proved() is True
        assert transport.accept(1) == "STOPPED"
def test_the_read_witness_is_taken_once_and_only_while_connected():
    with Env() as env:
        native = FakeNative(accept_answers=["CONNECTED", "STOPPED"])
        transport = gap_free_transport(env, native)
        transport.open()
        raises(lambda: transport.result_read_proven(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert native.flush_calls == 0             # no live session, no witness
        assert transport.accept(1) == "CONNECTED"
        assert transport.result_read_proven() is True
        assert transport.result_read_proven() is True
        assert native.flush_calls == 1             # one witness answers the session
        transport.end_session()
        raises(lambda: transport.result_read_proven(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert native.flush_calls == 1
        assert transport.accept(1) == "STOPPED"


def test_end_session_without_the_witness_refuses_and_retains_the_handle():
    with Env() as env:
        native = FakeNative(accept_answers=["CONNECTED"])
        transport = gap_free_transport(env, native)
        transport.open()
        assert transport.accept(1) == "CONNECTED"
        raises(lambda: transport.end_session(), "RECEIPT_CHANNEL_SESSION_UNSETTLED")
        assert native.flush_calls == 0             # end_session never settles itself
        assert native.disconnect_calls == 0
        raises(lambda: transport.result_read_proven(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert native.flush_calls == 0             # a refused settle is never retried
        held = transport._handle
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        raises(lambda: transport.close(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0
        assert transport._close_unconfirmed_handles == [held]


def test_a_full_receipt_session_runs_over_the_persistent_listener():
    with Env() as env:
        receipt = env.applied()
        native = FakeNative(accept_answers=["CONNECTED", "STOPPED"])
        server = gap_free_transport(env, native)
        server.open()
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
                assert server.accept(ch.RECEIPT_PIPE_ACCEPT_WAIT_MS) == "CONNECTED"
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
        assert holder["sink_result"]["status"] == "ACCEPTED"
        assert server.listen_proved() is False      # a live session owns the instance
        assert server.result_read_proven() is True
        server.end_session()
        assert native.disconnect_calls == 1
        assert server.listen_proved() is True
        assert server.accept(1) == "STOPPED"
        client.close()
        assert native.close_calls == 1  # the client and server have separate handles
        assert server.cancel_pending() == "STOPPED"
        server.close()
        assert native.close_calls == 2


def test_a_seam_without_the_persistent_surface_refuses_closed():
    with Env() as env:
        class LegacySeam(FakeNative):
            begin_connect = None

        native = LegacySeam()
        transport = gap_free_transport(env, native)
        raises(lambda: transport.open(), "RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN")
        # nothing can be proved about an arm that never answered, so the created
        # pipe is retained rather than closed under an unknown submit
        assert native.close_calls == 0
        assert len(transport._close_unconfirmed_handles) == 1
        raises(lambda: transport.open(), "RECEIPT_CHANNEL_CLOSE_UNKNOWN")
        assert native.close_calls == 0


def test_a_seam_that_fails_to_arm_releases_the_created_pipe_once():
    with Env() as env:
        native = FakeNative(begin_answer="FAILED")
        transport = gap_free_transport(env, native)
        raises(lambda: transport.open(), "RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN")
        assert native.close_calls == 1
        assert transport.listen_proved() is False
        raises(lambda: transport.open(), "RECEIPT_CHANNEL_TRANSPORT_STATE")


def test_the_one_shot_dialect_makes_no_gap_free_claim():
    with Env() as env:
        native = FakeNative()
        transport = server_transport(env, native)   # persistent_accept=False
        transport.open()
        assert transport.listen_proved() is False   # it never holds a pending instance
        raises(lambda: transport.end_session(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        raises(lambda: transport.result_read_proven(), "RECEIPT_CHANNEL_TRANSPORT_STATE")
        assert native.begin_calls == 0 and native.disconnect_calls == 0
        assert transport.accept(1) is True          # the historical bool dialect
        assert native.accept_calls == 0


TESTS = [
    test_open_arms_one_connect_and_keeps_a_client_that_connected_first,
    test_an_arrived_client_is_never_counted_as_a_waiting_listener,
    test_the_rearm_can_already_meet_the_next_client,
    test_idle_rounds_re_enter_one_connect_and_touch_nothing,
    test_clean_shutdown_cancels_once_and_releases_once,
    test_cancellation_race_reports_an_unserved_client_instead_of_a_clean_stop,
    test_a_failed_wait_is_unknown_and_is_never_reported_as_an_idle_round,
    test_an_unproved_peer_read_keeps_the_data_and_retains_the_handle,
    test_a_failed_disconnect_never_rearms_the_instance,
    test_an_unfinished_settle_leaves_nothing_to_disconnect_or_close,
    test_a_settled_session_returns_the_same_instance_to_a_pending_connect,
    test_the_read_witness_is_taken_once_and_only_while_connected,
    test_end_session_without_the_witness_refuses_and_retains_the_handle,
    test_a_full_receipt_session_runs_over_the_persistent_listener,
    test_a_seam_without_the_persistent_surface_refuses_closed,
    test_a_seam_that_fails_to_arm_releases_the_created_pipe_once,
    test_the_one_shot_dialect_makes_no_gap_free_claim,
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

