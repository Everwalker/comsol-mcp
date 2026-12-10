"""Fixed Windows ABI checks for the receipt pipe's ctypes surface."""

import ctypes
from types import SimpleNamespace

import pytest

from comsol_mcp import _windows_bootstrap_receipt_channel as channel
from tests.test_windows_bootstrap_receipt_native_abi import FakeDLL


def test_pipe_open_mode_uses_only_documented_create_named_pipe_flags():
    # Duplex already grants FILE_GENERIC_READ, which contains READ_CONTROL.
    # READ_CONTROL is not itself an allowed dwOpenMode flag in CreateNamedPipeW.
    assert channel._RECEIPT_PIPE_OPEN_MODE == 0x40080003


def test_client_open_waits_for_rearm_without_replaying_a_transfer(monkeypatch):
    native = object.__new__(channel.WindowsReceiptChannelNative)
    kernel = FakeDLL()
    kernel.CreateFileW.returns(-1, -1, 101, -1, 102)
    native._fn = {"CreateFileW": kernel.CreateFileW}
    errors = iter((231, 2, 231))
    monkeypatch.setattr(native, "_last_error", lambda: next(errors))
    clock = [0.0]
    sleeps = []

    def sleep(delay):
        sleeps.append(delay)
        clock[0] += delay

    monkeypatch.setattr(channel, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    assert native.open_pipe(r"\\.\pipe\receipt") == 101
    # A separate session after disconnect may encounter the rearm window again.
    assert native.open_pipe(r"\\.\pipe\receipt") == 102
    assert len(kernel.CreateFileW.calls) == 5
    assert len(sleeps) == 3
    assert all(0 < delay <= channel.RECEIPT_PIPE_OPEN_RETRY_INTERVAL_S for delay in sleeps)
    assert all(call[4:6] == (3, 0x40000000) for call in kernel.CreateFileW.calls)


@pytest.mark.parametrize("error", [2, 231])
def test_client_open_retry_is_bounded(monkeypatch, error):
    native = object.__new__(channel.WindowsReceiptChannelNative)
    kernel = FakeDLL()
    kernel.CreateFileW.returns(-1)
    kernel.CreateFileW.default = -1
    native._fn = {"CreateFileW": kernel.CreateFileW}
    monkeypatch.setattr(native, "_last_error", lambda: error)
    clock = [0.0]
    monkeypatch.setattr(channel, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    monkeypatch.setattr(channel, "RECEIPT_PIPE_OPEN_WAIT_S", 0.05)
    with pytest.raises(channel.ReceiptChannelError) as exc:
        native.open_pipe(r"\\.\pipe\receipt")
    assert exc.value.code == "RECEIPT_CHANNEL_PIPE_OPEN_UNKNOWN"
    assert exc.value.safe_retry is False
    assert len(kernel.CreateFileW.calls) == 3
    assert clock[0] == pytest.approx(0.05)


def test_client_open_does_not_retry_other_errors(monkeypatch):
    native = object.__new__(channel.WindowsReceiptChannelNative)
    kernel = FakeDLL()
    kernel.CreateFileW.returns(-1)
    native._fn = {"CreateFileW": kernel.CreateFileW}
    monkeypatch.setattr(native, "_last_error", lambda: 5)
    with pytest.raises(channel.ReceiptChannelError) as exc:
        native.open_pipe(r"\\.\pipe\receipt")
    assert exc.value.safe_retry is False
    assert len(kernel.CreateFileW.calls) == 1


def test_security_query_is_bound_from_documented_advapi_export(monkeypatch):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    assert native._fn["GetSecurityInfo"] is advapi.GetSecurityInfo
    assert len(advapi.GetSecurityInfo.argtypes) == 8
    assert "GetSecurityInfo" not in kernel.protos


def test_pipe_security_readback_uses_file_object_and_frees_descriptor_once(monkeypatch):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    seen = []

    def security(handle, object_type, info, owner, group, dacl, sacl, descriptor):
        assert (handle, object_type, info) == (0x3333, 1, 4)
        assert (owner, group, dacl, sacl) == (None, None, None, None)
        descriptor._obj.value = 0x1111

    advapi.GetSecurityInfo.returns(0).then(security)
    monkeypatch.setattr(native, "_sd_to_sddl", lambda descriptor: seen.append(descriptor.value)
                        or "D:P(A;;GA;;;SY)")
    assert native.pipe_security_sddl(0x3333) == "D:P(A;;GA;;;SY)"
    assert seen == [0x1111]
    assert len(kernel.LocalFree.calls) == 1


def test_failed_pipe_security_query_retains_unconfirmed_output(monkeypatch):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    native.unproven_native_allocations = []

    def partial(_handle, _type, _info, _owner, _group, _dacl, _sacl, descriptor):
        descriptor._obj.value = 0x1111

    advapi.GetSecurityInfo.returns(5).then(partial)
    with pytest.raises(channel.ReceiptChannelError) as error:
        native.pipe_security_sddl(0x3333)
    assert error.value.safe_retry is False
    assert native.unproven_native_allocations
    assert not kernel.LocalFree.calls


def test_descriptor_to_string_has_five_win32_arguments_and_requests_dacl(monkeypatch):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    convert = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
    assert convert.argtypes == [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(ctypes.c_uint32)]

    def render(descriptor, revision, requested, output, size):
        assert descriptor == 0x1111
        assert revision == 1 and requested == 0x4  # DACL_SECURITY_INFORMATION
        output._obj.value = "D:P(A;;GA;;;SY)"
        size._obj.value = len(output._obj.value) + 1

    convert.returns(1).then(render)
    assert native._sd_to_sddl(0x1111) == "D:P(A;;GA;;;SY)"
    assert len(convert.calls) == 1 and len(kernel.LocalFree.calls) == 1


def test_rendered_sddl_accepts_extra_nul_padding_within_reported_buffer(monkeypatch):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    value = "D:P(A;;GA;;;SY)"
    storage = ctypes.create_unicode_buffer(value, len(value) + 3)

    def render(_descriptor, _revision, _requested, output, size):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(storage)
        size._obj.value = len(storage)

    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.returns(1).then(render)
    assert native._sd_to_sddl(0x1111) == value
    assert len(kernel.LocalFree.calls) == 1


def test_failed_sddl_localfree_is_unknown_and_retains_allocation(monkeypatch):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    native.unproven_native_allocations = []

    def render(_descriptor, _revision, _requested, output, size):
        output._obj.value = "D:P(A;;GA;;;SY)"
        size._obj.value = len(output._obj.value) + 1

    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.returns(1).then(render)
    kernel.LocalFree.returns(0x1111)
    with pytest.raises(channel.ReceiptChannelError) as error:
        native._sd_to_sddl(0x1111)
    assert error.value.safe_retry is False
    assert len(kernel.LocalFree.calls) == 1
    assert len(native.unproven_native_allocations) == 1
    assert native.unproven_native_allocations[0][0] == "local_allocation"


@pytest.mark.parametrize("direction", ["to_string", "from_string"])
def test_failed_sddl_conversion_keeps_any_returned_pointer(monkeypatch, direction):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    native.unproven_native_allocations = []
    monkeypatch.setattr(native, "_last_error", lambda: 5)
    if direction == "to_string":
        def partial(_descriptor, _revision, _requested, output, _size):
            output._obj.value = "D:P(A;;GA;;;SY)"

        advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.returns(0).then(partial)
        convert = lambda: native._sd_to_sddl(0x1111)
    else:
        def partial(_sddl, _revision, output, _size):
            output._obj.value = 0x2222

        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(0).then(partial)
        convert = lambda: native._convert_sddl("D:P(A;;GA;;;SY)")
    with pytest.raises(channel.ReceiptChannelError) as error:
        convert()
    assert error.value.safe_retry is False
    assert native.unproven_native_allocations
    assert not kernel.LocalFree.calls


@pytest.mark.parametrize("size", [0, 1_048_577])
def test_successful_sddl_render_with_unbounded_length_is_not_dereferenced(monkeypatch, size):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()

    def render(_descriptor, _revision, _requested, output, result_size):
        output._obj.value = "D:P(A;;GA;;;SY)"
        result_size._obj.value = size

    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.returns(1).then(render)
    with pytest.raises(channel.ReceiptChannelError) as error:
        native._sd_to_sddl(0x1111)
    assert error.value.safe_retry is False
    assert len(kernel.LocalFree.calls) == 1


@pytest.mark.parametrize("size", [0, 1_048_577])
def test_successful_sddl_parse_with_invalid_descriptor_size_is_freed_and_refused(monkeypatch, size):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()

    def convert(_sddl, _revision, output, result_size):
        output._obj.value = 0x1111
        result_size._obj.value = size

    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(convert)
    with pytest.raises(channel.ReceiptChannelError) as error:
        native._convert_sddl("D:P(A;;GA;;;SY)")
    assert error.value.safe_retry is False
    assert len(kernel.LocalFree.calls) == 1
    assert not kernel.CreateNamedPipeW.calls


def test_orphan_limit_keeps_the_last_live_overlapped_buffer(monkeypatch):
    monkeypatch.setattr(channel, "_RECEIPT_ORPHANED_OVERLAPPED", [])
    monkeypatch.setattr(channel, "_RECEIPT_ORPHANED_OVERLAPPED_BOUND", 1)
    monkeypatch.setattr(channel, "_RECEIPT_ORPHAN_FENCED", False, raising=False)
    native = object.__new__(channel.WindowsReceiptChannelNative)
    first_buffer, second_buffer = bytearray(b"first"), bytearray(b"second")
    native._release_overlapped(100, (object(), 11), (first_buffer,), False)
    with pytest.raises(channel.ReceiptChannelError) as error:
        native._release_overlapped(101, (object(), 12), (second_buffer,), False)
    assert error.value.safe_retry is False
    assert len(channel._RECEIPT_ORPHANED_OVERLAPPED) == 2
    assert channel._RECEIPT_ORPHANED_OVERLAPPED[-1][1][0] is second_buffer
    assert channel._RECEIPT_ORPHAN_FENCED is True
    with pytest.raises(channel.ReceiptChannelError):
        native._new_overlapped()


def test_failed_overlapped_event_close_is_unknown(monkeypatch):
    native = object.__new__(channel.WindowsReceiptChannelNative)
    kernel = FakeDLL()
    kernel.CloseHandle.returns(0)
    native._fn = {"CloseHandle": kernel.CloseHandle}
    native.unproven_native_allocations = []
    with pytest.raises(channel.ReceiptChannelError) as error:
        native._release_overlapped(100, (object(), 11), (), True)
    assert error.value.safe_retry is False
    assert len(kernel.CloseHandle.calls) == 1
    assert native.unproven_native_allocations


def test_pipe_handle_is_retained_if_descriptor_release_fails(monkeypatch):
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    native.unproven_native_allocations = []

    def convert(_sddl, _revision, output, size):
        output._obj.value = 0x1111
        size._obj.value = 128

    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(convert)
    kernel.CreateNamedPipeW.returns(0x2222)
    kernel.LocalFree.returns(0x1111)
    with pytest.raises(channel.ReceiptChannelError) as error:
        native.create_pipe("example", "D:P(A;;GA;;;SY)")
    assert error.value.safe_retry is False
    assert ("pipe_handle", 0x2222) in native.unproven_native_allocations
    assert len(kernel.CreateNamedPipeW.calls) == len(kernel.LocalFree.calls) == 1
    assert not kernel.CloseHandle.calls


@pytest.mark.parametrize("method,arguments,operation", [
    ("connect_pipe", (), "ConnectNamedPipe"),
    ("read_pipe", (8,), "ReadFile"),
    ("write_pipe", (b"payload",), "WriteFile"),
])
def test_exception_during_native_io_retains_potentially_live_operation(
        monkeypatch, method, arguments, operation):
    monkeypatch.setattr(channel, "_RECEIPT_ORPHANED_OVERLAPPED", [])
    monkeypatch.setattr(channel, "_RECEIPT_ORPHAN_FENCED", False)
    native = object.__new__(channel.WindowsReceiptChannelNative)
    kernel = FakeDLL()

    def ambiguous_call(*_args):
        raise OSError("native result unavailable")

    native._fn = {operation: ambiguous_call, "CloseHandle": kernel.CloseHandle}
    native.unproven_native_allocations = []
    monkeypatch.setattr(native, "_new_overlapped",
                        lambda: (channel.WindowsReceiptChannelNative._OVERLAPPED(), 11))
    with pytest.raises(OSError):
        getattr(native, method)(100, *arguments)
    assert len(channel._RECEIPT_ORPHANED_OVERLAPPED) == 1
    assert not kernel.CloseHandle.calls


@pytest.mark.parametrize("initial_wait,result,error,expected", [
    (258, 1, 0, "CONNECTED"),  # the client won the cancellation race
    (258, 0, 995, "TIMEOUT"),  # cancellation completed without a client
    (258, 0, 109, "FAILED"),   # a broken pipe is not a proven idle timeout
    (0xFFFFFFFF, 0, 995, "FAILED"),  # WAIT_FAILED is not a timeout
])
def test_connect_timeout_distinguishes_a_racing_client_from_cancellation(
        monkeypatch, initial_wait, result, error, expected):
    monkeypatch.setattr(channel, "_RECEIPT_ORPHANED_OVERLAPPED", [])
    native = object.__new__(channel.WindowsReceiptChannelNative)
    kernel = FakeDLL()
    kernel.ConnectNamedPipe.returns(0)
    kernel.WaitForSingleObject.returns(initial_wait, 0)
    kernel.CancelIoEx.returns(1)
    kernel.GetOverlappedResult.returns(result)
    native._fn = {name: getattr(kernel, name) for name in
                  ("ConnectNamedPipe", "WaitForSingleObject", "CancelIoEx",
                   "GetOverlappedResult", "CloseHandle")}
    native.unproven_native_allocations = []
    monkeypatch.setattr(native, "_new_overlapped",
                        lambda: (channel.WindowsReceiptChannelNative._OVERLAPPED(), 11))
    errors = iter((997, error))
    monkeypatch.setattr(native, "_last_error", lambda: next(errors))
    assert native.connect_pipe(100, 5) == expected
    assert len(kernel.CancelIoEx.calls) == 1
    assert len(kernel.CloseHandle.calls) == 1


# ---------------------------------------------------------------------------
# persistent server-accept ABI: ONE outstanding ConnectNamedPipe re-entered by
# successive bounded polls, one shutdown cancellation, and the documented
# ERROR_PIPE_CONNECTED case where the client connected before the call armed it.
# SOFTWARE_ONLY: no DLL is loaded and no pipe object exists here; what is pinned
# is which export the seam calls, with how many arguments, and how many times.
# ---------------------------------------------------------------------------

_PERSISTENT_EXPORTS = ("ConnectNamedPipe", "WaitForSingleObject", "GetOverlappedResult",
                       "CancelIoEx", "DisconnectNamedPipe", "FlushFileBuffers",
                       "CloseHandle")


@pytest.mark.parametrize("export", ["DisconnectNamedPipe", "FlushFileBuffers"])
def test_session_rearm_and_peer_read_exports_are_bound_from_kernel32(export, monkeypatch):
    # FlushFileBuffers is what proves the peer read the RESULT before any
    # DisconnectNamedPipe discards unread data, so a missing binding would turn
    # every session end into UNKNOWN on a real host while the fakes kept passing.
    kernel, advapi = FakeDLL(), FakeDLL()
    monkeypatch.setattr(channel, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(channel.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
                        raising=False)
    native = channel.WindowsReceiptChannelNative()
    bound = native._fn[export]
    assert bound is getattr(kernel, export)
    assert bound.argtypes == [ctypes.c_void_p]
    assert bound.restype == ctypes.c_int32
    assert export not in advapi.protos


def _persistent_native(monkeypatch, kernel, errors):
    """A seam instance with scripted exports and no DLL behind them."""
    monkeypatch.setattr(channel, "_RECEIPT_ORPHANED_OVERLAPPED", [])
    monkeypatch.setattr(channel, "_RECEIPT_ORPHAN_FENCED", False, raising=False)
    native = object.__new__(channel.WindowsReceiptChannelNative)
    native._fn = {name: getattr(kernel, name) for name in _PERSISTENT_EXPORTS}
    native._connects = {}
    native.unproven_native_allocations = []
    kernel.CloseHandle.returns(1)
    monkeypatch.setattr(native, "_new_overlapped",
                        lambda: (channel.WindowsReceiptChannelNative._OVERLAPPED(), 11))
    queue = iter(errors)
    monkeypatch.setattr(native, "_last_error", lambda: next(queue))
    return native


def test_flush_pipe_only_a_true_return_proves_the_peer_read(monkeypatch):
    kernel = FakeDLL()
    kernel.FlushFileBuffers.returns(1, 0)
    native = _persistent_native(monkeypatch, kernel, ())
    assert native.flush_pipe(100) == "SETTLED"
    # FALSE only says the call failed: a vanished client and a client that read
    # everything are indistinguishable, so no delivery may be inferred
    assert native.flush_pipe(100) == "UNKNOWN"
    assert len(kernel.FlushFileBuffers.calls) == 2
    assert [call[0] for call in kernel.FlushFileBuffers.calls] == [100, 100]


def test_flush_pipe_without_a_return_value_is_unknown(monkeypatch):
    kernel = FakeDLL()

    def ambiguous(_handle):
        raise OSError("no FlushFileBuffers result")

    native = _persistent_native(monkeypatch, kernel, ())
    native._fn["FlushFileBuffers"] = ambiguous
    assert native.flush_pipe(100) == "UNKNOWN"


def test_immediate_connect_is_answered_without_waiting_on_an_unsignaled_event(monkeypatch):
    # Microsoft's named-pipe example SetEvent on ERROR_PIPE_CONNECTED precisely
    # because no operation is pending and the event stays unsignaled; the seam has
    # no operation to wait on here, so WaitForSingleObject must never be called.
    kernel = FakeDLL()
    kernel.ConnectNamedPipe.returns(0)
    native = _persistent_native(monkeypatch, kernel, (channel._RECEIPT_ERROR_PIPE_CONNECTED,))
    assert native.begin_connect(100) == "PENDING"
    assert native.connect_is_unsettled(100) is True
    assert native.connect_is_immediate(100) is True   # occupied, not a waiting listener
    assert native.accept_connect(100, 250) == "CONNECTED"
    assert not kernel.WaitForSingleObject.calls       # no wait on an event that never fires
    assert not kernel.GetOverlappedResult.calls       # and no overlapped result exists
    assert not kernel.CancelIoEx.calls
    assert native.connect_is_unsettled(100) is False
    assert native.connect_is_immediate(100) is False
    assert len(kernel.CloseHandle.calls) == 1         # the event is released once


def test_cancelling_an_immediate_connect_reports_the_client_without_cancel_io(monkeypatch):
    kernel = FakeDLL()
    kernel.ConnectNamedPipe.returns(0)
    native = _persistent_native(monkeypatch, kernel, (channel._RECEIPT_ERROR_PIPE_CONNECTED,))
    assert native.begin_connect(100) == "PENDING"
    assert native.cancel_connect(100) == "CONNECTED"
    assert not kernel.CancelIoEx.calls                # nothing was pending to cancel
    assert native.connect_is_unsettled(100) is False
    assert len(kernel.CloseHandle.calls) == 1


def test_successive_idle_polls_re_enter_one_connect_and_cancel_nothing(monkeypatch):
    kernel = FakeDLL()
    kernel.ConnectNamedPipe.returns(0)
    kernel.WaitForSingleObject.returns(258, 258, 258, 0)
    kernel.CancelIoEx.returns(1)
    kernel.GetOverlappedResult.returns(0)
    native = _persistent_native(monkeypatch, kernel,
                                (channel._RECEIPT_ERROR_IO_PENDING,  # arm
                                 channel._RECEIPT_ERROR_OPERATION_ABORTED))  # cancel
    assert native.begin_connect(100) == "PENDING"
    for _round in range(3):
        assert native.accept_connect(100, 250) == "STOPPED"
        assert native.connect_is_unsettled(100) is True
        assert native.connect_is_immediate(100) is False
    assert len(kernel.ConnectNamedPipe.calls) == 1    # one operation, three polls
    assert len(kernel.WaitForSingleObject.calls) == 3
    assert not kernel.CancelIoEx.calls                # an idle round cancels nothing
    assert not kernel.DisconnectNamedPipe.calls
    assert not kernel.CloseHandle.calls               # nothing was released
    # asking again while it is outstanding is the same operation, never a second one
    assert native.begin_connect(100) == "PENDING"
    assert len(kernel.ConnectNamedPipe.calls) == 1
    # only the requested shutdown cancels, and exactly once
    assert native.cancel_connect(100) == "STOPPED"
    assert len(kernel.CancelIoEx.calls) == 1
    assert native.cancel_connect(100) == "UNKNOWN"    # no second cancellation attempt
    assert len(kernel.CancelIoEx.calls) == 1
    assert len(kernel.CloseHandle.calls) == 1


def test_a_failed_wait_is_retained_as_unknown_and_never_cancelled_by_the_poll(monkeypatch):
    kernel = FakeDLL()
    kernel.ConnectNamedPipe.returns(0)
    # the second (post-cancellation) confirmation wait fails too, so the
    # cancellation is unsettled and the operation is kept, not released
    kernel.WaitForSingleObject.returns(0xFFFFFFFF, 0xFFFFFFFF)
    native = _persistent_native(monkeypatch, kernel, (channel._RECEIPT_ERROR_IO_PENDING,))
    assert native.begin_connect(100) == "PENDING"
    assert native.accept_connect(100, 250) == "UNKNOWN"
    assert not kernel.CancelIoEx.calls
    assert not kernel.CloseHandle.calls               # the event stays referenced
    assert native.connect_is_unsettled(100) is True
    assert len(channel._RECEIPT_ORPHANED_OVERLAPPED) == 1  # kept until process exit
    assert channel._RECEIPT_ORPHANED_OVERLAPPED[0][2] == 100
    # the retained operation is still addressable for the shutdown cancel only
    kernel.CancelIoEx.returns(1)
    assert native.cancel_connect(100) == "UNKNOWN"
    assert len(kernel.CancelIoEx.calls) == 1
    assert native.connect_is_unsettled(100) is True
    assert len(channel._RECEIPT_ORPHANED_OVERLAPPED) == 1  # orphaned once, not twice
    assert not kernel.CloseHandle.calls               # nothing was released


@pytest.mark.parametrize("status", [109, 232, 5])
def test_a_failed_disconnect_never_rearms_the_same_instance(monkeypatch, status):
    # FALSE from DisconnectNamedPipe only says the call failed.  No documented
    # status proves the previous client is gone -- ConnectNamedPipe itself answers
    # ERROR_NO_DATA or ERROR_PIPE_CONNECTED for an instance never disconnected --
    # so re-arming on any FALSE could hand the next session to the old client.
    kernel = FakeDLL()
    kernel.DisconnectNamedPipe.returns(0)
    native = _persistent_native(monkeypatch, kernel, (status,))
    assert native.rearm_connect(100) == "UNKNOWN"
    assert not kernel.ConnectNamedPipe.calls
    assert len(kernel.DisconnectNamedPipe.calls) == 1
    assert native.connect_is_unsettled(100) is False  # nothing was submitted


def test_rearm_after_a_proven_disconnect_uses_the_same_handle_once(monkeypatch):
    kernel = FakeDLL()
    kernel.DisconnectNamedPipe.returns(1)
    kernel.ConnectNamedPipe.returns(0)
    native = _persistent_native(monkeypatch, kernel, (channel._RECEIPT_ERROR_IO_PENDING,))
    assert native.rearm_connect(100) == "PENDING"
    assert [(call[0], call[1] is not None) for call in kernel.ConnectNamedPipe.calls] == [(100, True)]
    assert native.connect_is_unsettled(100) is True
    # a connect that is already outstanding blocks any re-arm of that instance
    assert native.rearm_connect(100) == "UNKNOWN"
    assert len(kernel.DisconnectNamedPipe.calls) == 1
    assert len(kernel.ConnectNamedPipe.calls) == 1
