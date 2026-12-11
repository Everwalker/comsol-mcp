"""Offline fake-native tests for the OWNER side of the W30 startup admission
channel (_windows_bootstrap_admission_channel).

The kernel surface is a stand-in behind exactly the pinned ctypes table the
module declares (CreateNamedPipeW / ConnectNamedPipe / GetNamedPipeClientProcessId
/ overlapped transfers / OpenProcess / GetProcessTimes / QueryFullProcessImageNameW
/ GetSecurityInfo plus token/session queries on real self-relative SD bytes the repo's decode_sd
parses).  One end-to-end test drives the REAL shipped consumer
(_windows_service_admission.WindowsServiceStartupAdmission) against the real
owner channel through one shared fake pipe space.  These are software checks:
nothing here is, or may be reported as, native Windows, SCM or COMSOL evidence;
every native rule exercised is documentation-derived and Windows NOT_RUN.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import struct
import threading
import time

import pytest

from comsol_mcp import _windows_bootstrap_admission_channel as ch
from comsol_mcp import _windows_bootstrap_service_lifecycle as lifecycle
from comsol_mcp import _windows_bootstrap_service_quiescence as fence
from comsol_mcp import _windows_service_admission as adm
from comsol_mcp import _windows_t037_privileged_broker as broker
from comsol_mcp import _worker_ipc as ipc

C = ctypes
EPOCH = adm.FILETIME_EPOCH_100NS
PLAN = "a" * 64
SERVICE_A = "ComsolMCP_ControlDaemon"
SID_A = "S-1-5-80-10-20-30-40-50"
SERVICE_B = "ComsolMCP_RestrictedBroker"
SID_B = "S-1-5-80-11-21-31-41-51"
SYSTEM_SID = "S-1-5-18"
WRITE_RESTRICTED_SID = "S-1-5-33"
GROUP_ENABLED = 0x00000004
GROUP_ENABLED_BY_DEFAULT = 0x00000002
GROUP_OWNER = 0x00000008
GROUP_DENY_ONLY = 0x00000010
OWNER_PID = 4242
OWNER_BIRTH = EPOCH + 9_000_000_000
OWNER_IMAGE = r"C:\COMSOL\python312\tools\python.exe"
CLIENT_PID = 4300
CLIENT_BIRTH = EPOCH + 9_100_000_000
CLIENT_B_PID = 4310
CLIENT_B_BIRTH = EPOCH + 9_200_000_000
IMAGE_PATH = r"C:\COMSOL\python312\tools\python.exe"
IMAGE_BYTES = b"fake-interpreter-image-bytes"
GATE_HANDLES = {"admit": 901, "report": 902, "close": 903, "drained": 904}
BARRIER_ARGV = ('"C:\\COMSOL\\python312\\tools\\python.exe" -B -I -m '
                "comsol_mcp._control_daemon --windows-scm-service-name "
                + SERVICE_A + " --windows-scm-admission-barrier")


def sid_bytes(text):
    parts = text.split("-")
    values = [int(x) for x in parts[2:]]
    return (bytes((1, len(values) - 1)) + values[0].to_bytes(6, "big")
            + b"".join(v.to_bytes(4, "little") for v in values[1:]))


def build_sd(owner, group, aces):
    """A real self-relative SD blob the repo's decode_sd can parse."""
    sids = [sid_bytes(owner), sid_bytes(group)] + [sid_bytes(a[3]) for a in aces]
    cursor, offs = 20, []
    for sid in sids:
        offs.append(cursor)
        cursor += len(sid)
    dacl_off = cursor
    entries = []
    for kind, flags, mask, sid in aces:
        blob = sid_bytes(sid)
        entries.append(struct.pack("<BBHI", kind, flags, 8 + len(blob), mask) + blob)
    size = 8 + sum(len(item) for item in entries)
    acl = struct.pack("<BBHHH", 2, 0, size, len(aces), 0) + b"".join(entries)
    return (struct.pack("<BBHIIII", 1, 0, 0x9004, offs[0], offs[1], 0, dacl_off)
            + b"".join(sids) + acl)


def pinned_pipe_sd(sid):
    return build_sd("S-1-5-18", "S-1-5-32-544",
                    ((0, 0, 0x001F01FF, "S-1-5-18"), (0, 0, 0x0012019F, sid)))


def pinned_image_sd():
    return build_sd("S-1-5-18", "S-1-5-32-544", ((0, 0, 0x001F01FF, "S-1-5-18"),))


def integration_records(digest="b" * 64):
    return (
        {"protocol": ch.ADMISSION_PROTOCOL, "barrier_flag": adm.BARRIER_FLAG,
         "barrier_source_relpath": adm.CONSUMER_SOURCE_RELPATH,
         "barrier_source_sha256": digest, "service_name": SERVICE_A,
         "service_sid": SID_A, "plan_sha256": PLAN,
         "service_role": "primary", "primary_service_name": SERVICE_A,
         "bootstrap_request_path": None, "bootstrap_request_sha256": None},
        {"protocol": ch.ADMISSION_PROTOCOL, "barrier_flag": adm.BARRIER_FLAG,
         "barrier_source_relpath": adm.CONSUMER_SOURCE_RELPATH,
         "barrier_source_sha256": digest, "service_name": SERVICE_B,
         "service_sid": SID_B, "plan_sha256": PLAN,
         "service_role": "companion", "primary_service_name": SERVICE_A,
         "bootstrap_request_path": None, "bootstrap_request_sha256": None},
    )


def service_admission_pins():
    from comsol_mcp._windows_t037_native import canonical_security_descriptor_sha256
    image_sha = hashlib.sha256(IMAGE_BYTES).hexdigest()
    image_sd_sha = canonical_security_descriptor_sha256(pinned_image_sd())
    return {
        SERVICE_A: {"role": ch.ROLE_PRIMARY, "image_path": IMAGE_PATH,
                    "image_sha256": image_sha, "image_sd_sha256": image_sd_sha},
        SERVICE_B: {"role": ch.ROLE_COMPANION, "image_path": IMAGE_PATH,
                    "image_sha256": image_sha, "image_sd_sha256": image_sd_sha},
    }


def _process_record(birth, image, service_sid=None, *, session_id=0,
                    group_attributes=GROUP_ENABLED | GROUP_ENABLED_BY_DEFAULT | GROUP_OWNER,
                    restricted=False):
    groups = [] if service_sid is None else [(service_sid, group_attributes)]
    restricted_sids = ([(service_sid, GROUP_ENABLED), (WRITE_RESTRICTED_SID, GROUP_ENABLED)]
                       if restricted and service_sid else [])
    return {"birth": birth, "image": image, "session_id": session_id,
            "token_user": SYSTEM_SID, "groups": groups,
            "restricted_sids": restricted_sids}


class Pipe:
    def __init__(self, name, server_pid):
        self.name = name
        self.server_pid = server_pid
        self.sd = None
        self.connected = False
        self.client_pid = None
        self.to_client = []
        self.to_owner = []
        self.ops = []
        self.pending_connect = None
        self.pending_owner_read = None


class Core:
    def __init__(self):
        self.pipes = {}
        self.processes = {
            OWNER_PID: _process_record(OWNER_BIRTH, OWNER_IMAGE),
            CLIENT_PID: _process_record(CLIENT_BIRTH, IMAGE_PATH, SID_A, restricted=True),
            CLIENT_B_PID: _process_record(CLIENT_B_BIRTH, IMAGE_PATH, SID_B),
        }
        self.image_files = {IMAGE_PATH: IMAGE_BYTES}
        self.image_sds = {IMAGE_PATH: pinned_image_sd()}
        self.sd_allocs = {}


def _obj(ref):
    return getattr(ref, "_obj", ref)


def _hv(value):
    return int(getattr(value, "value", value) or 0) & 0xFFFFFFFFFFFFFFFF


PSEUDO = 0xFFFFFFFFFFFFFFFF


def _read_sd_at(address):
    """Read one self-relative SD out of real ctypes memory at a pointer."""
    head = bytes(C.string_at(address, 20))
    _rev, _rp, _ctl, owner, group, sacl, dacl = struct.unpack("<BBHIIII", head)
    ends = []
    for off in (owner, group):
        if off:
            nsub = C.string_at(address + off + 1, 1)[0]
            ends.append(off + 8 + 4 * nsub)
    if dacl:
        acl = bytes(C.string_at(address + dacl, 4))
        ends.append(dacl + struct.unpack("<H", acl[2:4])[0])
    return bytes(C.string_at(address, max(ends)))


def _token_info_bytes(info_class, process, base):
    if info_class == ch.TOKEN_SESSION_ID:
        return struct.pack("<I", process["session_id"])
    ptr_size = C.sizeof(C.c_void_p)
    ptr_fmt = "<Q" if ptr_size == 8 else "<I"
    row_size = C.sizeof(ch._ChannelSidAndAttributes)
    if info_class == ch.TOKEN_USER:
        rows = [(process["token_user"], 0)]
        array_offset = 0
        sid_offset = row_size
        raw = bytearray(sid_offset)
        for sid, _attrs in rows:
            blob = sid_bytes(sid)
            struct.pack_into(ptr_fmt, raw, array_offset, base + sid_offset)
            struct.pack_into("<I", raw, array_offset + ptr_size, 0)
            raw.extend(blob)
            sid_offset += len(blob)
        return bytes(raw)
    if info_class == ch.TOKEN_GROUPS:
        rows = list(process["groups"])
    elif info_class == ch.TOKEN_RESTRICTED_SIDS:
        rows = list(process["restricted_sids"])
    else:
        raise AssertionError("unexpected TOKEN_INFORMATION_CLASS " + str(info_class))
    alignment = C.alignment(ch._ChannelSidAndAttributes)
    array_offset = (4 + alignment - 1) & ~(alignment - 1)
    sid_offset = array_offset + row_size * len(rows)
    raw = bytearray(sid_offset)
    struct.pack_into("<I", raw, 0, len(rows))
    for index, (sid, attributes) in enumerate(rows):
        blob = sid_bytes(sid)
        row_offset = array_offset + row_size * index
        struct.pack_into(ptr_fmt, raw, row_offset, base + sid_offset)
        struct.pack_into("<I", raw, row_offset + ptr_size, attributes)
        raw.extend(blob)
        sid_offset += len(blob)
    return bytes(raw)


class FakeKernelBase:
    """Handle table, SD reads, process identity, events, overlapped bookkeeping."""

    def __init__(self, core, self_pid, self_birth, self_image):
        self.core = core
        self.self_pid = self_pid
        self.self_birth = self_birth
        self.self_image = self_image
        self.handles = {}
        self.next_handle = 0x1000
        self.last_error = 0
        self.calls = []

    def _new(self, kind, **kw):
        value = self.next_handle
        self.next_handle += 1
        self.handles[value] = {"kind": kind, **kw}
        return value

    def _entry(self, handle):
        return self.handles.get(_hv(handle))

    def _token_process(self, token):
        entry = self._entry(token)
        if not entry or entry["kind"] != "token":
            return None
        return self.core.processes.get(entry["pid"])

    def GetLastError(self):
        return self.last_error

    def CloseHandle(self, handle):
        value = _hv(handle)
        self.calls.append(("CloseHandle", value))
        entry = self.handles.get(value)
        if entry is None:
            self.last_error = 6
            return 0
        if entry.get("close_fail"):
            self.last_error = 5
            return 0
        del self.handles[value]
        return 1

    def GetCurrentProcessId(self):
        return self.self_pid

    def GetProcessTimes(self, handle, creation, exit_ref, kernel_ref, user_ref):
        value = _hv(handle)
        if value == PSEUDO:
            birth, image = self.self_birth, self.self_image
        else:
            entry = self._entry(handle)
            process = (self.core.processes.get(entry["pid"]) if entry and entry["kind"] == "process"
                       else None)
            if process is None:
                self.last_error = 87
                return 0
            birth, image = process["birth"], process["image"]
        arr = _obj(creation)
        arr[0] = birth & 0xFFFFFFFF
        arr[1] = birth >> 32
        for ref in (exit_ref, kernel_ref, user_ref):
            zeros = _obj(ref)
            zeros[0] = 0
            zeros[1] = 0
        return 1

    def QueryFullProcessImageNameW(self, handle, flags, buffer, length_ref):
        value = _hv(handle)
        if value == PSEUDO:
            image = self.self_image
        else:
            entry = self._entry(handle)
            if not entry or entry["kind"] != "process":
                self.last_error = 87
                return 0
            image = self.core.processes[entry["pid"]]["image"]
        data = image.encode("utf-16-le") + b"\x00\x00"
        # c_wchar width is platform-dependent; fill the buffer element-wise so
        # the fake answers like Windows regardless of the host's wchar size.
        for index, character in enumerate(image):
            buffer[index] = character
        buffer[len(image)] = "\x00"
        _obj(length_ref).value = len(image)
        return 1

    def OpenProcess(self, mask, inherit, pid):
        self.calls.append(("OpenProcess", pid, mask))
        process = self.core.processes.get(pid)
        if process is None:
            self.last_error = 87
            return None
        return self._new("process", pid=pid)

    def OpenProcessToken(self, process_handle, access, token_ref):
        entry = self._entry(process_handle)
        if (not entry or entry["kind"] != "process" or access != ch.TOKEN_QUERY
                or entry["pid"] not in self.core.processes):
            self.last_error = 6
            return 0
        _obj(token_ref).value = self._new("token", pid=entry["pid"])
        return 1

    def ProcessIdToSessionId(self, pid, session_ref):
        process = self.core.processes.get(pid)
        if process is None:
            self.last_error = 87
            return 0
        _obj(session_ref).value = process["session_id"]
        return 1

    def GetTokenInformation(self, token, info_class, buffer, size, needed_ref):
        process = self._token_process(token)
        if process is None:
            self.last_error = 6
            return 0
        base = 0 if buffer is None else C.addressof(_obj(buffer))
        raw = _token_info_bytes(info_class, process, base)
        _obj(needed_ref).value = len(raw)
        if base == 0 or size < len(raw):
            self.last_error = 122
            return 0
        C.memmove(base, raw, len(raw))
        return 1

    def WaitForSingleObject(self, handle, ms):
        entry = self._entry(handle)
        if entry and entry["kind"] == "event":
            return 0 if entry["event"].wait(ms / 1000.0) else 258
        self.last_error = 6
        return 0xFFFFFFFF

    def GetSecurityInfo(self, handle, object_type, security_info,
                        owner_ref, group_ref, dacl_ref, sacl_ref, descriptor_ref):
        entry = self._entry(handle)
        if entry and entry["kind"] == "pipe_server":
            sd = entry["pipe"].sd
        elif entry and entry["kind"] == "file":
            sd = self.core.image_sds.get(entry["path"])
        else:
            self.last_error = 6
            return 6
        if object_type != ch.SE_FILE_OBJECT or security_info != ch.SECURITY_OWNER_GROUP_DACL:
            self.last_error = 87
            return 87
        if sd is None:
            self.last_error = 87
            return 87
        alloc = C.create_string_buffer(sd, len(sd))
        address = C.addressof(alloc)
        self.core.sd_allocs[address] = alloc
        _obj(descriptor_ref).value = address
        self.calls.append(("GetSecurityInfo", _hv(handle), object_type, security_info, address))
        return 0

    def GetSecurityDescriptorLength(self, descriptor):
        return len(_read_sd_at(_hv(descriptor)))

    def ConvertStringSecurityDescriptorToSecurityDescriptorW(self, sddl, rev, slot_ref,
                                                             length_ref):
        self.calls.append(("ConvertSD", sddl))
        sid = sddl.rsplit(";;;", 1)[-1].rstrip(")")
        sd = self.pinned_pipe_sd_override or pinned_pipe_sd(sid)
        alloc = C.create_string_buffer(sd, len(sd))
        address = C.addressof(alloc)
        self.core.sd_allocs[address] = alloc
        _obj(slot_ref).value = address
        _obj(length_ref).value = len(sd)
        return 1

    pinned_pipe_sd_override = None

    def LocalFree(self, address):
        value = _hv(address)
        if value in self.core.sd_allocs:
            del self.core.sd_allocs[value]
            return None
        self.last_error = 6
        return C.c_void_p(value)

    def CreateEventW(self, sa, manual, initial, name):
        started = threading.Event()
        if initial:
            started.set()
        return self._new("event", event=started)

    def _op(self, pipe, overlapped_ref):
        ov = _obj(overlapped_ref)
        event = int(ov.h_event or 0)
        op = {"event": event, "tev": self.handles[event]["event"],
              "done": False, "aborted": False, "used": 0, "consumed": False}
        pipe.ops.append(op)
        return op

    def _match(self, pipe, overlapped_ref):
        event = int(_obj(overlapped_ref).h_event or 0)
        return next((op for op in pipe.ops if op["event"] == event), None)


class OwnerKernel(FakeKernelBase):
    def __init__(self, core):
        super().__init__(core, OWNER_PID, OWNER_BIRTH, OWNER_IMAGE)
        self.connect_never = set()
        self.write_mode = "ok"
        self.read_mode = "ok"
        self.connect_mode = "pending"  # pending | sync | never
        self.sync_client_pid = CLIENT_PID

    def CreateNamedPipeW(self, name_buf, access, pipe_mode, max_instances,
                         out_buffer, in_buffer, default_timeout, sa_ref):
        name = name_buf.value
        self.calls.append(("CreateNamedPipeW", name, access, pipe_mode, max_instances))
        if name in self.core.pipes:
            self.last_error = 5
            return None
        sa = _obj(sa_ref)
        sd_address = int(sa.lp_security_descriptor or 0)
        if sd_address == 0:
            raise AssertionError("CreateNamedPipeW was handed no security descriptor")
        sd = _read_sd_at(sd_address)
        if access != (ch.PIPE_ACCESS_DUPLEX | ch.FILE_FLAG_OVERLAPPED
                      | ch.FILE_FLAG_FIRST_PIPE_INSTANCE):
            raise AssertionError("channel did not pin first-instance overlapped duplex")
        if max_instances != 1:
            raise AssertionError("channel allowed more than one pipe instance")
        if pipe_mode != ch.PIPE_CREATE_PIPE_MODE:
            raise AssertionError("channel did not pin message-mode, blocking, local-only pipes")
        pipe = Pipe(name, self.self_pid)
        pipe.sd = sd
        self.core.pipes[name] = pipe
        return self._new("pipe_server", pipe=pipe)

    def ConnectNamedPipe(self, handle, overlapped_ref):
        entry = self._entry(handle)
        pipe = entry["pipe"]
        self.calls.append(("ConnectNamedPipe", pipe.name))
        if pipe.connected:
            self.last_error = 535
            return 0
        if self.connect_mode == "sync":
            pipe.connected = True
            pipe.client_pid = self.sync_client_pid
            return 1
        op = self._op(pipe, overlapped_ref)
        if pipe.name in self.connect_never:
            self.last_error = 997
            return 0
        pipe.pending_connect = op
        self.last_error = 997
        return 0

    def client_connect(self, name, pid):
        """Test hook: the kernel records a client connect on the owner's instance."""
        pipe = self.core.pipes[name]
        pipe.connected = True
        pipe.client_pid = pid
        op = pipe.pending_connect
        if op is not None:
            pipe.pending_connect = None
            op["done"] = True
            op["tev"].set()

    def GetNamedPipeClientProcessId(self, handle, out_ref):
        entry = self._entry(handle)
        pipe = entry["pipe"] if entry and entry["kind"] == "pipe_server" else None
        self.calls.append(("GetNamedPipeClientProcessId", pipe.name if pipe else "?"))
        if pipe is None or not pipe.connected or pipe.client_pid is None:
            self.last_error = 233
            return 0
        _obj(out_ref).value = pipe.client_pid
        return 1

    def GetOverlappedResult(self, handle, overlapped_ref, used_ref, wait_flag):
        self.calls.append(("GetOverlappedResult", wait_flag))
        pipe = self._entry(handle)["pipe"]
        op = self._match(pipe, overlapped_ref)
        if op is None:
            self.last_error = 87
            return 0
        if op["aborted"]:
            self.last_error = 995
            return 0
        if op.get("no_io"):
            # ERROR_PIPE_CONNECTED left no I/O to retrieve: the documented
            # answer is FALSE with ERROR_IO_PENDING.
            self.last_error = 997
            return 0
        if not op["done"]:
            self.last_error = 997
            return 0
        _obj(used_ref).value = op["used"]
        return 1

    def CancelIoEx(self, handle, overlapped_ref):
        pipe = self._entry(handle)["pipe"]
        op = self._match(pipe, overlapped_ref)
        if op is None or op["done"]:
            self.last_error = 0
            return 0
        op["aborted"] = True
        op["done"] = True
        pipe.pending_connect = None
        op["tev"].set()
        return 1

    def WriteFile(self, handle, buffer, size, used_ref, overlapped_ref):
        entry = self._entry(handle)
        if entry["kind"] != "pipe_server":
            self.last_error = 6
            return 0
        pipe = entry["pipe"]
        op = self._op(pipe, overlapped_ref)
        payload = bytes(buffer.raw[:size])
        self.calls.append(("WriteFile", pipe.name, size))
        mode = self.write_mode
        if mode == "fail":
            self.last_error = 109
            return 0
        if mode == "partial":
            op["done"] = True
            op["used"] = max(0, size - 7)
            _obj(used_ref).value = op["used"]
            op["tev"].set()
            return 1
        if mode == "stall":
            # The write is submitted and never completes on its own: only the
            # channel's bounded CancelIoEx may settle this OVERLAPPED.
            self.last_error = 997
            return 0
        pipe.to_client.append(payload)
        op["done"] = True
        op["used"] = size
        op["tev"].set()
        if mode == "pending_ok":
            self.last_error = 997
            return 0
        _obj(used_ref).value = size
        return 1

    def ReadFile(self, handle, buffer, size, used_ref, overlapped_ref):
        entry = self._entry(handle)
        if entry["kind"] == "file":
            data = self.core.image_files.get(entry["path"])
            if data is None:
                self.last_error = 2
                return 0
            count = max(0, min(size, len(data) - entry["pos"]))
            C.memmove(C.addressof(buffer), data[entry["pos"]:entry["pos"] + count], count)
            entry["pos"] += count
            _obj(used_ref).value = count
            return 1
        pipe = entry["pipe"]
        op = self._op(pipe, overlapped_ref)
        if self.read_mode == "never":
            self.last_error = 997
            return 0
        if self.read_mode == "broken":
            self.last_error = 109
            return 0
        if self.read_mode == "overlong":
            self.last_error = 234
            return 0
        if pipe.to_owner:
            message = pipe.to_owner.pop(0)
            if len(message) > size:
                self.last_error = 234
                return 0
            C.memmove(C.addressof(buffer), message, len(message))
            op["done"] = True
            op["used"] = len(message)
            _obj(used_ref).value = len(message)
            op["tev"].set()
            return 1
        pipe.pending_owner_read = (op, buffer, size, used_ref)
        self.last_error = 997
        return 0

    def CreateFileW(self, name_buf, access, share, sa, disposition, attributes, template):
        path = name_buf.value
        self.calls.append(("CreateFileW", path, access))
        if path in self.core.image_files:
            if (access != ch.IMAGE_FILE_ACCESS
                    or share != ch.FILE_SHARE_READ
                    or disposition != ch.OPEN_EXISTING):
                raise AssertionError("image pin did not use the bounded read-only handle policy")
            return self._new("file", path=path, pos=0)
        self.last_error = 2
        return None


class ConsumerKernel(FakeKernelBase):
    """The shipped consumer's kernel view over the SAME fake pipe space."""

    def __init__(self, core, argv=BARRIER_ARGV, pid=CLIENT_PID):
        super().__init__(core, pid, core.processes[pid]["birth"], core.processes[pid]["image"])
        self.argv = argv
        self._argv = C.create_unicode_buffer(argv)
        self.gates = {handle: {"mask": (0x00100000 if role in ("admit", "close")
                                        else 0x00000002),
                               "event": threading.Event()}
                      for role, handle in GATE_HANDLES.items()}

    def GetCommandLineW(self):
        return C.addressof(self._argv)

    def CreateFileW(self, name_buf, access, share, sa, disposition, attributes, template):
        name = name_buf.value
        self.calls.append(("CreateFileW", name, access))
        pipe = self.core.pipes.get(name)
        if pipe is None:
            self.last_error = 2
            return None
        if access != (0x80000000 | 0x40000000):
            raise AssertionError("consumer did not open GENERIC_READ|GENERIC_WRITE")
        if not pipe.connected:
            pipe.connected = True
            pipe.client_pid = self.self_pid
            op = pipe.pending_connect
            if op is not None:
                pipe.pending_connect = None
                op["done"] = True
                op["tev"].set()
        return self._new("pipe_client", pipe=pipe)

    def GetNamedPipeServerProcessId(self, handle, out_ref):
        entry = self._entry(handle)
        if not entry or entry["kind"] != "pipe_client":
            self.last_error = 233
            return 0
        _obj(out_ref).value = entry["pipe"].server_pid
        return 1

    def ReadFile(self, handle, buffer, size, used_ref, overlapped_ref):
        entry = self._entry(handle)
        if not entry or entry["kind"] != "pipe_client":
            self.last_error = 6
            return 0
        pipe = entry["pipe"]
        deadline = time.monotonic() + 20.0
        while not pipe.to_client:
            if time.monotonic() >= deadline:
                self.last_error = 121
                return 0
            time.sleep(0.005)
        message = pipe.to_client.pop(0)
        if len(message) > size:
            self.last_error = 234
            return 0
        C.memmove(C.addressof(buffer), message, len(message))
        _obj(used_ref).value = len(message)
        return 1

    def WriteFile(self, handle, buffer, size, used_ref, overlapped_ref):
        entry = self._entry(handle)
        if not entry or entry["kind"] != "pipe_client":
            self.last_error = 6
            return 0
        pipe = entry["pipe"]
        payload = buffer if isinstance(buffer, (bytes, bytearray)) else bytes(buffer.raw[:size])
        pending = pipe.pending_owner_read
        if pending is not None:
            op, server_buffer, capacity, server_used = pending
            pipe.pending_owner_read = None
            if len(payload) > capacity:
                self.last_error = 234
                return 0
            C.memmove(C.addressof(server_buffer), payload, len(payload))
            _obj(server_used).value = len(payload)
            op["done"] = True
            op["used"] = len(payload)
            op["tev"].set()
        else:
            pipe.to_owner.append(payload)
        _obj(used_ref).value = size
        return 1

    def WaitForSingleObject(self, handle, ms):
        gate = self.gates.get(_hv(handle))
        if gate is not None:
            if not gate["mask"] & 0x00100000:
                self.last_error = 5
                return 0xFFFFFFFF
            return 0 if gate["event"].wait(ms / 1000.0) else 258
        return super().WaitForSingleObject(handle, ms)

    def SetEvent(self, handle):
        gate = self.gates.get(_hv(handle))
        if gate is None:
            self.last_error = 6
            return 0
        if not gate["mask"] & 0x00000002:
            self.last_error = 5
            return 0
        gate["event"].set()
        return 1


def owner_table(kernel):
    return {key: (lambda *args, _f=getattr(kernel, key): _f(*args))
            for _d, _e, key in ch.CHANNEL_NATIVE_EXPORTS}


def consumer_table(kernel):
    return {key: (lambda *args, _f=getattr(kernel, key): _f(*args))
            for _d, _e, key in adm.ADMISSION_NATIVE_EXPORTS}


def build(digest="b" * 64, kernel=None, core=None, **factory):
    core = core or Core()
    kernel = kernel or OwnerKernel(core)
    channel = ch.create_owner_admission_channel(
        integration_records=integration_records(digest), native=owner_table(kernel),
        service_admission_pins=factory.pop("service_admission_pins",
                                           service_admission_pins()),
        provision_servers=factory.pop("provision_servers", True), **factory)
    return kernel, channel


def ack_bytes(plan=PLAN, relpath=adm.CONSUMER_SOURCE_RELPATH):
    return json.dumps({"protocol": adm.ADMISSION_PROTOCOL, "ack": "ADMISSION_FRAME_RECEIVED",
                       "plan_sha256": plan, "consumer_source_relpath": relpath},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def attest_and_deliver(channel, service=SERVICE_A, pid=CLIENT_PID, birth=CLIENT_BIRTH,
                       kernel=None, published=None, push_ack=True):
    kernel.client_connect(adm.admission_channel_name(service), pid)
    assert channel._attest(pid, birth) is True
    if push_ack:
        kernel.core.pipes[adm.admission_channel_name(service)].to_owner.append(ack_bytes())
    return channel._deliver(dict(published or GATE_HANDLES),
                            fence.gate_names(PLAN, service), pid, birth)


# ------------------------------------------------------------------ the servers

def test_pinned_first_instance_servers_and_names():
    kernel, channel = build()
    names = {adm.admission_channel_name(SERVICE_A), adm.admission_channel_name(SERVICE_B)}
    created = [row for row in kernel.calls if row[0] == "CreateNamedPipeW"]
    assert {row[1] for row in created} == names
    assert all(row[4] == 1 for row in created)
    assert all(row[2] == 0x40080003 and row[3] == 0x0000000E for row in created)
    status = channel.integrity()
    assert {row["service_name"] for row in status["services"]} == {SERVICE_A, SERVICE_B}
    assert all(row["pipe_created"] for row in status["services"])
    # a second channel over the same pipe space cannot take the first instance
    second = ch.WindowsBootstrapAdmissionChannel(records=integration_records(),
                                                 native=owner_table(OwnerKernel(kernel.core)),
                                                 service_admission_pins=service_admission_pins())
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        second.create_servers()
    assert caught.value.code == "ADMISSION_CHANNEL_PIPE_CREATE_FAILED"
    assert caught.value.safe_retry is False


@pytest.mark.parametrize("winerror", [5, 87])
@pytest.mark.parametrize("invalid_handle", [-1, (1 << 64) - 1, None])
def test_pipe_create_invalid_handle_refuses_without_retry(winerror, invalid_handle):
    kernel = OwnerKernel(Core())
    calls = []

    def fail_create(name_buf, access, pipe_mode, max_instances,
                    out_buffer, in_buffer, default_timeout, sa_ref):
        calls.append((name_buf, access, pipe_mode, max_instances,
                      out_buffer, in_buffer, default_timeout, sa_ref))
        kernel.last_error = winerror
        return invalid_handle

    kernel.CreateNamedPipeW = fail_create
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        build(kernel=kernel)
    assert caught.value.code == "ADMISSION_CHANNEL_PIPE_CREATE_FAILED"
    assert caught.value.safe_retry is False
    assert f"winerror {winerror}" in str(caught.value)
    assert ("already exists" in str(caught.value)) == (winerror == 5)
    assert len(calls) == 1
    assert calls[0][1] == 0x40080003
    assert kernel.core.pipes == {}
    assert kernel.core.sd_allocs == {}


def test_pipe_sd_drift_refuses_before_any_handoff():
    kernel = OwnerKernel(Core())
    kernel.pinned_pipe_sd_override = build_sd(
        "S-1-5-18", "S-1-5-32-544",
        ((0, 0, 0x10000000, "S-1-5-18"), (0, 0, 0x0012019F, SID_A),
         (0, 0, 0x0012019F, "S-1-5-32-544")))
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        build(kernel=kernel)
    assert caught.value.code == "ADMISSION_CHANNEL_PIPE_SD_DRIFT"
    assert kernel.core.pipes == {}


def test_unprotected_pipe_dacl_refuses_even_when_aces_match():
    kernel = OwnerKernel(Core())
    descriptor = bytearray(pinned_pipe_sd(SID_A))
    control = int.from_bytes(descriptor[2:4], "little") & ~0x1000
    descriptor[2:4] = control.to_bytes(2, "little")
    kernel.pinned_pipe_sd_override = bytes(descriptor)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        build(kernel=kernel)
    assert caught.value.code == "ADMISSION_CHANNEL_PIPE_SD_DRIFT"


def test_record_split_with_pinned_consumer_refuses():
    records = [dict(row) for row in integration_records()]
    records[0]["barrier_flag"] = "--something-else"
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.WindowsBootstrapAdmissionChannel(records=records, native=owner_table(OwnerKernel(Core())))
    assert caught.value.code == "ADMISSION_CHANNEL_RECORD_SPLIT"


def test_request_pin_is_carried_by_the_primary_channel_record_only():
    records = [dict(row) for row in integration_records()]
    path = r"C:\Protected\ComsolMCP_fixture\profiles\bootstrap-request.json"
    records[0]["bootstrap_request_path"] = path
    records[0]["bootstrap_request_sha256"] = "d" * 64
    channel = ch.WindowsBootstrapAdmissionChannel(
        records=records, native=owner_table(OwnerKernel(Core())),
        service_admission_pins=service_admission_pins())
    services = {row["service_name"]: row for row in channel.integrity()["services"]}
    assert services[SERVICE_A]["bootstrap_request_path"] == path
    assert services[SERVICE_A]["bootstrap_request_sha256"] == "d" * 64
    assert services[SERVICE_B]["bootstrap_request_path"] is None
    assert services[SERVICE_B]["bootstrap_request_sha256"] is None
    channel.close()

    records[1]["bootstrap_request_path"] = path
    records[1]["bootstrap_request_sha256"] = "d" * 64
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.WindowsBootstrapAdmissionChannel(
            records=records, native=owner_table(OwnerKernel(Core())),
            service_admission_pins=service_admission_pins())
    assert caught.value.code == "ADMISSION_CHANNEL_REQUEST_PIN"


# ------------------------------------------- factory-supplied service pins

def test_factory_requires_independent_service_pins_and_roles():
    # No pins at all: the channel refuses before touching any native surface.
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.WindowsBootstrapAdmissionChannel(records=integration_records(),
                                            native=owner_table(OwnerKernel(Core())))
    assert caught.value.code == "ADMISSION_CHANNEL_PINS_REQUIRED"
    # The companion's identity must be its OWN pin, never the primary's.
    missing = dict(service_admission_pins())
    missing.pop(SERVICE_B)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.WindowsBootstrapAdmissionChannel(records=integration_records(),
                                            native=owner_table(OwnerKernel(Core())),
                                            service_admission_pins=missing)
    assert caught.value.code == "ADMISSION_CHANNEL_PINS_SET"
    # Role is a factory fact and must name both roles exactly once.
    same_roles = service_admission_pins()
    same_roles[SERVICE_B]["role"] = ch.ROLE_PRIMARY
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.WindowsBootstrapAdmissionChannel(records=integration_records(),
                                            native=owner_table(OwnerKernel(Core())),
                                            service_admission_pins=same_roles)
    assert caught.value.code == "ADMISSION_CHANNEL_ROLE_SET"


def mutated_pin_channel(mutate, service=SERVICE_A):
    pins = service_admission_pins()
    mutate(pins[service])
    kernel = OwnerKernel(Core())
    _, channel = build(kernel=kernel, service_admission_pins=pins)
    kernel.client_connect(adm.admission_channel_name(service), CLIENT_PID)
    return kernel, channel


def test_image_path_drift_from_the_factory_pin_refuses():
    _, channel = mutated_pin_channel(
        lambda pin: pin.update(image_path=r"C:\COMSOL\other\python.exe"))
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_IMAGE_PATH_DRIFT"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED
    # the refused path closed the image HANDLE exactly once: close() leaks nothing
    assert channel.close()["unknown_close_retained"] == 0


def test_image_content_digest_drift_from_the_factory_pin_refuses():
    _, channel = mutated_pin_channel(lambda pin: pin.update(image_sha256="f" * 64))
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_IMAGE_DIGEST_DRIFT"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED
    assert channel.close()["unknown_close_retained"] == 0


def test_image_descriptor_digest_drift_from_the_factory_pin_refuses():
    _, channel = mutated_pin_channel(lambda pin: pin.update(image_sd_sha256="e" * 64))
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_IMAGE_SD_DIGEST_DRIFT"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED
    assert channel.close()["unknown_close_retained"] == 0
def test_lifecycle_channel_keys_match_and_servers_gate_binding():
    kernel, channel = build(provision_servers=False)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel.lifecycle_channel()
    assert caught.value.code == "ADMISSION_CHANNEL_SERVERS_UNCREATED"
    channel.create_servers()
    binding = channel.lifecycle_channel()
    assert set(binding) == set(lifecycle.CHANNEL_KEYS)
    assert fence.PROVENANCE_PATTERN.fullmatch(binding["provenance"])
    assert channel.lifecycle_channel() == binding


# ------------------------------------------------------------------- attestation

def test_attest_proves_kernel_peer_and_pins_image():
    kernel, channel = build()
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    assert channel._attest(CLIENT_PID, CLIENT_BIRTH) is True
    assert channel._attest(CLIENT_PID, CLIENT_BIRTH) is True  # idempotent, re-verified
    proven = channel.status()[SERVICE_A]["proven"]
    assert proven["image_sha256"] == hashlib.sha256(IMAGE_BYTES).hexdigest()
    assert proven["image_size"] == len(IMAGE_BYTES)
    assert proven["handle_retained"] is True
    assert ("OpenProcess", CLIENT_PID, ch.PROCESS_QUERY_LIMITED_INFORMATION) in kernel.calls


def test_attest_proves_session_zero_localsystem_and_sid_attributes():
    kernel, channel = build()
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    assert channel._attest(CLIENT_PID, CLIENT_BIRTH) is True
    proven = channel.status()[SERVICE_A]["proven"]
    assert proven["session_id"] == 0
    assert proven["token_user"] == SYSTEM_SID
    assert proven["service_sid"] == SID_A and proven["service_sid_enabled"] is True
    # CLIENT_PID carries the write-restricted form, which the channel accepts.
    assert proven["restricted_sids"] == [SID_A, WRITE_RESTRICTED_SID]


def test_non_session_zero_peer_refuses():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["session_id"] = 1
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_SESSION_REFUSED"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED
    assert channel.close()["unknown_close_retained"] == 0


def test_non_local_system_token_user_refuses():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["token_user"] = "S-1-5-21-1-2-3-4"
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_TOKEN_USER_REFUSED"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED
    assert channel.close()["unknown_close_retained"] == 0


def test_deny_only_service_sid_refuses():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["groups"] = [(SID_A, GROUP_ENABLED | GROUP_DENY_ONLY)]
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_SERVICE_SID_REFUSED"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_service_sid_missing_from_groups_refuses():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["groups"] = [(SID_B, GROUP_ENABLED)]
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_SERVICE_SID_REFUSED"


def test_fully_restricted_token_refuses():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["restricted_sids"] = [(SID_A, GROUP_ENABLED)]
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_RESTRICTED_TOKEN_REFUSED"


def test_primary_without_the_restricted_service_token_is_refused():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["restricted_sids"] = []
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_RESTRICTED_TOKEN_REFUSED"


def test_token_sid_pointer_outside_the_returned_buffer_is_never_dereferenced():
    kernel = OwnerKernel(Core())
    original = kernel.GetTokenInformation

    def corrupted(token, info_class, buffer, size, needed):
        result = original(token, info_class, buffer, size, needed)
        if result and info_class == ch.TOKEN_USER:
            C.cast(buffer, C.POINTER(C.c_void_p))[0] = 1
        return result

    kernel.GetTokenInformation = corrupted
    _, channel = build(kernel=kernel)
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.safe_retry is False
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_companion_with_a_restricted_service_token_is_refused():
    kernel, channel = build()
    # The first entry is the primary; connect it before the companion entry.
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    kernel.core.processes[CLIENT_B_PID]["restricted_sids"] = [
        (SID_B, GROUP_ENABLED), (WRITE_RESTRICTED_SID, GROUP_ENABLED)]
    kernel.client_connect(adm.admission_channel_name(SERVICE_B), CLIENT_B_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_B_PID, CLIENT_B_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_RESTRICTED_TOKEN_REFUSED"


def test_restricted_token_missing_the_service_sid_refuses():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["restricted_sids"] = [(WRITE_RESTRICTED_SID, GROUP_ENABLED)]
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_RESTRICTED_TOKEN_REFUSED"


def test_attest_wrong_pid_kills_the_attempt():
    kernel, channel = build()
    kernel.core.processes[9999] = {"birth": CLIENT_BIRTH, "image": IMAGE_PATH}
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), 9999)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_ATTEST_PEER_MISMATCH"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_attest_wrong_birth_kills_the_attempt():
    kernel, channel = build()
    kernel.core.processes[CLIENT_PID]["birth"] = EPOCH + 1
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_ATTEST_PEER_MISMATCH"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_retained_image_path_drift_kills_the_channel():
    kernel, channel = build()
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    assert channel._attest(CLIENT_PID, CLIENT_BIRTH) is True
    kernel.core.processes[CLIENT_PID]["image"] = r"C:\COMSOL\other\python.exe"
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_IMAGE_DRIFT"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_retained_image_descriptor_drift_kills_the_channel():
    kernel, channel = build()
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    assert channel._attest(CLIENT_PID, CLIENT_BIRTH) is True
    kernel.core.image_sds[IMAGE_PATH] = build_sd(
        "S-1-5-18", "S-1-5-32-544", ((0, 0, 0x001F01FF, SID_A),))
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_IMAGE_SD_DRIFT"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_attest_refuses_non_tcb_peer_image():
    kernel, channel = build()
    kernel.core.image_sds[IMAGE_PATH] = build_sd("S-1-5-32-544", "S-1-5-32-544",
                                                 ((0, 0, 0x001F01FF, "S-1-5-32-544"),))
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_IMAGE_SD_REFUSED"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_no_client_is_a_bounded_terminal_refusal(monkeypatch):
    monkeypatch.setattr(ch, "CONNECT_LIMIT_S", 0.05)
    kernel, channel = build()
    kernel.connect_never.add(adm.admission_channel_name(SERVICE_A))
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._attest(CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_ACCEPT_NO_CLIENT"
    assert caught.value.safe_retry is False
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_NO_CLIENT


# --------------------------------------------------------------------- delivery

def test_happy_delivery_frame_matches_the_pinned_facts():
    kernel, channel = build()
    attest_and_deliver(channel, kernel=kernel)
    frame = json.loads(channel.status()[SERVICE_A]["frame_bytes"])
    assert set(frame) == set(adm.FRAME_KEYS)
    assert frame["protocol"] == ch.ADMISSION_PROTOCOL
    assert frame["barrier_flag"] == adm.BARRIER_FLAG
    assert frame["barrier_source_relpath"] == adm.CONSUMER_SOURCE_RELPATH
    assert frame["barrier_source_sha256"] == "b" * 64
    assert frame["plan_sha256"] == PLAN
    assert frame["service_name"] == SERVICE_A and frame["service_sid"] == SID_A
    assert frame["owner_pid"] == OWNER_PID and frame["owner_birth_100ns"] == OWNER_BIRTH
    assert frame["owner_image_path"] == OWNER_IMAGE
    assert frame["own_pid"] == CLIENT_PID and frame["own_birth_100ns"] == CLIENT_BIRTH
    assert frame["bindings"] == fence.gate_names(PLAN, SERVICE_A)
    assert frame["handles"] == GATE_HANDLES
    # the shipped validator accepts the produced frame verbatim
    checked = adm.validate_admission_frame(
        frame, service_name=SERVICE_A, service_sid=SID_A,
        own={"pid": CLIENT_PID, "birth_100ns": CLIENT_BIRTH},
        consumer_sha="b" * 64, gate_names=fence.gate_names(PLAN, SERVICE_A))
    assert checked["plan_sha256"] == PLAN
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_DELIVERED


def test_delivery_before_attestation_refuses_without_effect():
    kernel, channel = build()
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_DELIVERY_PEER_UNPROVEN"
    assert kernel.core.pipes[adm.admission_channel_name(SERVICE_A)].to_client == []


def test_replay_is_unknown_and_never_retried():
    kernel, channel = build()
    attest_and_deliver(channel, kernel=kernel)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_DELIVERY_REPLAY_UNKNOWN"
    assert caught.value.safe_retry is False
    assert len(kernel.core.pipes[adm.admission_channel_name(SERVICE_A)].to_client) == 1


def test_binding_drift_and_handle_drift_refuse_the_frame():
    kernel, channel = build()
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_B),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_DELIVERY_BINDING_DRIFT"
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED
    kernel2 = OwnerKernel(Core())
    _, channel2 = build(kernel=kernel2)
    kernel2.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel2._attest(CLIENT_PID, CLIENT_BIRTH)
    drifted = dict(GATE_HANDLES)
    drifted["close"] = drifted["admit"]
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel2._deliver(drifted, fence.gate_names(PLAN, SERVICE_A), CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_DELIVERY_HANDLES_REFUSED"


def test_birth_drift_on_the_retained_handle_kills_before_write():
    kernel, channel = build()
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    kernel.core.processes[CLIENT_PID]["birth"] = CLIENT_BIRTH + 1
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_PEER_BIRTH_DRIFT"
    assert kernel.core.pipes[adm.admission_channel_name(SERVICE_A)].to_client == []


def test_partial_frame_write_is_unknown():
    kernel, channel = build()
    kernel.write_mode = "partial"
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_FRAME_PARTIAL_UNKNOWN"
    assert caught.value.safe_retry is False
    assert channel.status()[SERVICE_A]["state"] == ch.STATE_FAILED


def test_ack_drift_is_unknown_and_blocks_any_replay():
    kernel, channel = build()
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    kernel.core.pipes[adm.admission_channel_name(SERVICE_A)].to_owner.append(
        ack_bytes(plan="c" * 64))
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_ACK_DRIFT_UNKNOWN"
    assert caught.value.safe_retry is False
    with pytest.raises(ch.OwnerAdmissionChannelError) as second:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert second.value.safe_retry is False


def test_missing_ack_is_unknown_within_the_io_bound(monkeypatch):
    monkeypatch.setattr(ch, "IO_LIMIT_S", 0.05)
    kernel, channel = build()
    kernel.read_mode = "never"
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_ACK_UNKNOWN"
    assert caught.value.safe_retry is False


def test_stalled_frame_write_is_cancelled_settled_and_unknown(monkeypatch):
    monkeypatch.setattr(ch, "IO_LIMIT_S", 0.05)
    kernel, channel = build()
    kernel.write_mode = "stall"
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_FRAME_WRITE_UNKNOWN"
    assert caught.value.safe_retry is False
    # exactly one write was submitted and it is the one that was cancelled;
    # nothing is re-issued and the pipe carries no partial message.
    pipe = kernel.core.pipes[adm.admission_channel_name(SERVICE_A)]
    writes = [row for row in kernel.calls if row[0] == "WriteFile"]
    assert len(writes) == 1
    assert writes[0][1] == adm.admission_channel_name(SERVICE_A)
    assert pipe.to_client == []
    assert any(op["aborted"] for op in pipe.ops)


def test_unsettled_cancel_never_blocks_or_closes_its_live_pipe(monkeypatch):
    monkeypatch.setattr(ch, "IO_LIMIT_S", 0.01)
    monkeypatch.setattr(ch, "CANCEL_CONFIRM_MS", 10)
    kernel = OwnerKernel(Core())
    kernel.write_mode = "stall"
    kernel.CancelIoEx = lambda _handle, _overlapped: 1  # no completion signal
    _, channel = build(kernel=kernel)
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    pipe_handle = channel._entries[SERVICE_A]["pipe_handle"]
    with pytest.raises(ch.OwnerAdmissionChannelUnknown):
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown):
        channel.close()
    assert ("CloseHandle", pipe_handle) not in kernel.calls
    assert not any(row[0] == "GetOverlappedResult" and row[1] == 1 for row in kernel.calls)


def test_channel_fences_after_an_unknown_answer(monkeypatch):
    monkeypatch.setattr(ch, "IO_LIMIT_S", 0.05)
    kernel, channel = build()
    kernel.read_mode = "never"
    kernel.client_connect(adm.admission_channel_name(SERVICE_A), CLIENT_PID)
    channel._attest(CLIENT_PID, CLIENT_BIRTH)
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                         CLIENT_PID, CLIENT_BIRTH)
    assert caught.value.code == "ADMISSION_ACK_UNKNOWN"
    # the whole channel is fenced: the other service's attest and any later
    # binding both answer UNKNOWN, safe_retry=False, with the first code.
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as later:
        channel._attest(CLIENT_B_PID, CLIENT_B_BIRTH)
    assert later.value.code == "ADMISSION_ACK_UNKNOWN"
    assert later.value.safe_retry is False
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as bound:
        channel.lifecycle_channel()
    assert bound.value.code == "ADMISSION_ACK_UNKNOWN"


# ----------------------------------------------------------------------- close

def test_close_retains_refused_handles_without_retry():
    kernel, channel = build()
    pipe_handle = next(value for value, entry in kernel.handles.items()
                       if entry["kind"] == "pipe_server")
    kernel.handles[pipe_handle]["close_fail"] = True
    with pytest.raises(ch.OwnerAdmissionChannelUnknown) as caught:
        channel.close()
    assert caught.value.code == "ADMISSION_CHANNEL_CLOSE_UNKNOWN"
    assert channel.unknown_close_retained[0]["released"] == "UNKNOWN"
    assert channel.unknown_close_retained[0]["retried"] is False
    with pytest.raises(ch.OwnerAdmissionChannelUnknown):
        channel.close()
    assert [row for row in kernel.calls if row == ("CloseHandle", pipe_handle)] == [
        ("CloseHandle", pipe_handle)]


# ------------------------------------------------ the bind_delivery seam check

def test_forged_callable_pair_fails_the_seam_check():
    kernel, channel = build()
    binding = channel.lifecycle_channel()
    forged = {"delivery": lambda *args: {}, "provenance": channel.provenance,
              "attester": lambda pid, birth: True,
              "attester_source": channel.attester_source()}
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.verify_owner_channel_binding(forged, channel)
    assert caught.value.code == "ADMISSION_CHANNEL_BINDING_FOREIGN"

    _, other = build()
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.verify_owner_channel_binding(channel.lifecycle_channel(), other)
    assert caught.value.code == "ADMISSION_CHANNEL_BINDING_FOREIGN"

    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.verify_owner_channel_binding(binding, object())
    assert caught.value.code == "ADMISSION_CHANNEL_INSTANCE_FOREIGN"

    assert ch.verify_owner_channel_binding(binding, channel)["plan_sha256"] == PLAN
    channel.close()
    with pytest.raises(ch.OwnerAdmissionChannelRefused) as caught:
        ch.verify_owner_channel_binding(binding, channel)
    assert caught.value.code == "ADMISSION_CHANNEL_BINDING_CLOSED"


# ------------------------------------------------------------- end-to-end loop

class LoopBarrier:
    """The shape BrokerBirthAdmissionBarrier exposes, over the fake gate rights."""

    def __init__(self, record, kernel):
        self.record = record
        self.kernel = kernel
        self.roles = tuple(GATE_HANDLES)
        self.handles = None
        self.pinned = False
        self.pinning = None
        self.reported = False
        self.frozen = False
        self.drained_acknowledged = False

    def adopt_handed_handles(self, handles):
        assert set(handles) == set(self.roles)
        self.handles = {role: int(handles[role]) for role in self.roles}
        self.pinned = True
        self.pinning = "OWNER_HANDED_DUPLICATED_HANDLES"

    def verify_handed_rights(self):
        for role, waits in (("admit", True), ("report", False),
                            ("close", True), ("drained", False)):
            handle = self.handles[role]
            if waits:
                answer = self.kernel.WaitForSingleObject(handle, 0)
                assert answer in (0, 258)
                assert not self.kernel.SetEvent(handle)
                assert self.kernel.GetLastError() == 5
            else:
                assert self.kernel.WaitForSingleObject(handle, 0) == 0xFFFFFFFF
                assert self.kernel.GetLastError() == 5
                assert self.kernel.SetEvent(handle)

    def report_barrier_arrived(self):
        assert self.kernel.SetEvent(self.handles["report"])
        self.reported = True

    def inflight(self):
        return 0

    def freeze_and_drain(self, *, limit_s=0.0):
        self.frozen = True
        self.drained_acknowledged = True
        return {"drained": True, "safe_retry": True}


def test_full_loop_real_consumer_accepts_the_real_channel():
    core = Core()
    owner_kernel = OwnerKernel(core)
    channel = ch.create_owner_admission_channel(
        integration_records=integration_records(digest=adm.consumer_source_sha256()[1]),
        native=owner_table(owner_kernel),
        service_admission_pins=service_admission_pins())
    consumer_kernel = ConsumerKernel(core)
    consumer = adm.WindowsServiceStartupAdmission(
        native=adm.WindowsAdmissionNative(fn=consumer_table(consumer_kernel)),
        service_name=SERVICE_A, service_sid=SID_A,
        barrier_builder=lambda record: LoopBarrier(record, consumer_kernel),
        channel_limit_s=10.0, admit_limit_s=15.0, drain_limit_s=5.0)
    channel.create_servers()
    consumer.start()
    try:
        assert channel._attest(CLIENT_PID, CLIENT_BIRTH) is True
        delivered = channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                                     CLIENT_PID, CLIENT_BIRTH)
        assert delivered["delivered"] is True
        consumer_kernel.gates[GATE_HANDLES["admit"]]["event"].set()
        deadline = time.monotonic() + 15.0
        while consumer.state != adm.STATE_CONFIRMED and time.monotonic() < deadline:
            time.sleep(0.01)
        status = consumer.status()
        assert status["state"] == adm.STATE_CONFIRMED, status["reason"]
        proofs = status["proofs"]
        assert proofs["argv_no_autostart_flag"] is True
        assert proofs["argv_autostart_request_pinned"] is False  # no request was supplied
        assert all(value for name, value in proofs.items()
                   if name != "argv_autostart_request_pinned"), proofs
        assert status["plan_sha256"] == PLAN
        assert status["owner"] == {"pid": OWNER_PID, "birth_100ns": OWNER_BIRTH,
                                   "image_path": OWNER_IMAGE}
        assert channel.status()[SERVICE_A]["state"] == ch.STATE_DELIVERED
        assert channel.status()[SERVICE_A]["delivered"]["ack"]["ack"] == \
            "ADMISSION_FRAME_RECEIVED"
        assert consumer_kernel.gates[GATE_HANDLES["report"]]["event"].is_set()
    finally:
        consumer.stop_watchers()
        channel.close()
    closed = channel.close()
    assert closed["unknown_close_retained"] == 0
    assert consumer.state == adm.STATE_CONFIRMED


@pytest.mark.parametrize("observed,allowed", [("d" * 64, True), ("e" * 64, False)])
def test_owner_request_pin_passes_real_channel_receiver_and_dispatch(monkeypatch, observed, allowed):
    from types import SimpleNamespace
    from comsol_mcp import _control_daemon as daemon
    from comsol_mcp import _windows_t037_bootstrap as bootstrap
    from comsol_mcp._windows_t037_broker import WindowsScmError

    path = r"C:\Protected\ComsolMCP_fixture\profiles\bootstrap-request.json"
    records = [dict(row) for row in integration_records(adm.consumer_source_sha256()[1])]
    records[0].update(bootstrap_request_path=path, bootstrap_request_sha256="d" * 64)
    core = Core()
    owner_kernel = OwnerKernel(core)
    channel = ch.create_owner_admission_channel(
        integration_records=records, native=owner_table(owner_kernel),
        service_admission_pins=service_admission_pins())
    consumer_kernel = ConsumerKernel(core, argv=BARRIER_ARGV +
                                     ' --windows-scm-bootstrap-request "' + path + '"')
    consumer = adm.WindowsServiceStartupAdmission(
        native=adm.WindowsAdmissionNative(fn=consumer_table(consumer_kernel)),
        service_name=SERVICE_A, service_sid=SID_A, pinned_request_path=path,
        barrier_builder=lambda record: LoopBarrier(record, consumer_kernel),
        channel_limit_s=10.0, admit_limit_s=15.0, drain_limit_s=5.0)
    calls = []
    monkeypatch.setattr(bootstrap, "validate_bootstrap_document", lambda *_: (
        calls.append("read") or SimpleNamespace(source_sha256=observed, phase="APPLY")))
    monkeypatch.setattr(bootstrap, "submit_parsed_bootstrap", lambda *_: calls.append("submit") or "ok")
    channel.create_servers()
    consumer.start()
    try:
        assert channel._attest(CLIENT_PID, CLIENT_BIRTH)
        assert channel._deliver(dict(GATE_HANDLES), fence.gate_names(PLAN, SERVICE_A),
                                CLIENT_PID, CLIENT_BIRTH)["delivered"]
        frame = json.loads(channel.status()[SERVICE_A]["frame_bytes"])
        assert frame["bootstrap_request_path"] == path
        assert frame["bootstrap_request_sha256"] == "d" * 64
        consumer_kernel.gates[GATE_HANDLES["admit"]]["event"].set()
        assert consumer.await_admission_open(limit_s=15)["open"]
        assert consumer._owner_approved_bootstrap_sha256 == "d" * 64
        product = SimpleNamespace(_startup_admission=consumer, _post_admission_bootstrap=None,
                                  _windows_t037_profile=object())
        if allowed:
            assert daemon._dispatch_post_admission_bootstrap(product, object(), path, observed) == "ok"
            assert calls == ["read", "submit"]
        else:
            with pytest.raises(WindowsScmError) as exc:
                daemon._dispatch_post_admission_bootstrap(product, object(), path, observed)
            assert exc.value.code == "SCM_BOOTSTRAP_OWNER_DIGEST_UNPROVEN"
            assert calls == []
    finally:
        consumer.stop_watchers()
        for thread in consumer._threads:
            thread.join(timeout=6)
            assert not thread.is_alive()
        channel.close()


# ------------------------------------------------- fixed native ABI constants
# These numbers are not implementation choices: they are the documented
# winbase.h / winnt.h / winerror.h / winsockcpl values the pinned native table
# calls against.  A change here silently corrupts real CreateNamedPipeW,
# GetTokenInformation or overlapped behavior on the Windows matrix, so the
# module pins them exactly once and this test pins the module.

def test_native_abi_fixed_constants_are_the_documented_values():
    assert ch.PIPE_ACCESS_DUPLEX == 0x00000003
    assert ch.FILE_FLAG_OVERLAPPED == 0x40000000
    assert ch.FILE_FLAG_FIRST_PIPE_INSTANCE == 0x00080000
    assert ch.FILE_FLAG_FIRST_PIPE_INSTANCE == broker.FILE_FLAG_FIRST_PIPE_INSTANCE
    assert ch.FILE_FLAG_FIRST_PIPE_INSTANCE == ipc.WindowsPipeNativeApi.FILE_FLAG_FIRST_PIPE_INSTANCE
    assert ch.PIPE_TYPE_MESSAGE == 0x00000004
    assert ch.PIPE_READMODE_MESSAGE == 0x00000002
    assert ch.PIPE_WAIT == 0x00000000
    assert ch.PIPE_REJECT_REMOTE_CLIENTS == 0x00000008
    assert ch.PIPE_CREATE_PIPE_MODE == 0x0000000E
    assert ch.SE_FILE_OBJECT == 0x00000001
    assert ch.SECURITY_OWNER_GROUP_DACL == 0x00000007  # OWNER | GROUP | DACL
    assert ch.SDDL_REVISION_1 == 1
    assert ch.MAX_SD_BYTES == 65536
    assert ch.PROCESS_QUERY_LIMITED_INFORMATION == 0x00001000
    assert ch.FILE_SHARE_READ == 0x00000001
    assert ch.FILE_SHARE_DELETE == 0x00000004
    assert ch.IMAGE_FILE_ACCESS == (0x00000001 | 0x00000080 | 0x00020000 | 0x00100000)
    assert ch.OPEN_EXISTING == 3
    assert ch.FILE_ATTRIBUTE_NORMAL == 0x00000080
    assert ch.TOKEN_QUERY == 0x00000008
    assert (ch.TOKEN_USER, ch.TOKEN_GROUPS, ch.TOKEN_RESTRICTED_SIDS,
            ch.TOKEN_SESSION_ID) == (1, 2, 11, 12)
    assert ch.SE_GROUP_ENABLED == 0x00000004
    assert ch.SE_GROUP_USE_FOR_DENY_ONLY == 0x00000010
    assert ch.ERROR_IO_PENDING == 997
    assert ch.ERROR_PIPE_CONNECTED == 535
    assert ch.ERROR_OPERATION_ABORTED == 995
    assert ch.ERROR_INSUFFICIENT_BUFFER == 122
    assert ch.WAIT_OBJECT_0 == 0x00000000
    assert ch.WAIT_TIMEOUT == 0x00000102
    assert ch.WAIT_FAILED == 0xFFFFFFFF
    # Specific bits, because Windows maps GENERIC_* at object creation and the
    # readback can never echo a pinned generic mask.
    assert ch.PIPE_OWNER_ACE_MASK == 0x001F01FF     # FILE_ALL_ACCESS
    assert ch.PIPE_CLIENT_ACE_MASK == 0x0012019F     # FGENERIC_READ | FGENERIC_WRITE
    assert ch.LOCAL_SYSTEM_SID == "S-1-5-18"
    assert ch.WRITE_RESTRICTED_SID == "S-1-5-33"


def test_overlapped_struct_is_the_x64_winbase_layout():
    # winbase.h OVERLAPPED: Internal, InternalHigh (pointer-wide), the 8-byte
    # Offset union, then hEvent. On the project's x64/aarch64 matrix that is
    # 32 bytes with hEvent at offset 24; a wrong layout hands the kernel a
    # dangling event and corrupts completion. This host is LP64, same layout.
    item = ch._ChannelOverlapped
    assert C.sizeof(C.c_void_p) == 8
    assert C.sizeof(item) == 32
    assert getattr(item, "offset").offset == 16
    assert getattr(item, "offset_high").offset == 20
    assert getattr(item, "h_event").offset == 24


def test_pipe_sd_sddl_is_the_pinned_protected_two_ace_local_shape():
    sddl = ch.pipe_sd_sddl(SID_B)
    assert sddl.startswith("O:SYG:BAD:P")
    assert sddl.count("(A;;") == 2
    assert "(A;;0x1f01ff;;;S-1-5-18)" in sddl
    assert "(A;;0x12019f;;;" + SID_B + ")" in sddl
