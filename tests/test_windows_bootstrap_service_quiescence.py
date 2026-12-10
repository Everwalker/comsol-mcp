"""Offline model checks for the W30 admission barrier and the owner fence witness.

Run offline without pytest:  python3 -B tests/test_windows_bootstrap_service_quiescence.py

Contract these checks hold:

* capability() - the answer the lifecycle start gate consumes - refuses unless
  BOTH a pinned admission integration is bound AND the service's actual SCM
  binPath readback carries the declared barrier flag while the service stands
  stopped.  A protocol string in a config file never opens the start gate, and
  an integration record that omits the flag is itself refused.
* The owner's fence Job is limit-free at bind and at every later census, and the
  module never calls SetInformationJobObject on it: the documented effect of an
  over-limit association is that the process is TERMINATED, so an
  JOB_OBJECT_LIMIT_ACTIVE_PROCESS "backstop" could kill the very children the
  witness is supposed to count.  A limit found on the fence is a refusal.
* New births after the drain are DETECTED through the monotonic count of
  processes that ever associated with the fence, never prevented by terminating
  something; a refusal keeps admission closed and issues no STOP.
* Assignment is not retroactive and a parent-pid chain is only a hint, so the
  pre-bind window is removed by the barrier order instead of being observed.
* The gate objects are UNNAMED and owner-only, and the service reaches them only
  through HANDLEs duplicated into its own birth-proven process with exactly one
  documented event right each (SYNCHRONIZE 0x00100000 to wait, EVENT_MODIFY_STATE
  0x0002 to assert - never 0x10, which honors neither).  No name-based DACL
  separation is modelled at all, because this Bootstrap actor and the fenced
  services share the LocalSystem account, and the checks read the owner's token
  identity rather than assuming it differs from a service's.
* A pre-bind child that already exited is invisible to both the Job accounting
  (which starts at the bind) and a snapshot, so the census is not claimed to catch
  every past birth; the pinned flag plus the byte-pinned consumer source is what
  stands in front of that hole.
* The legacy name-based pin method refuses unnamed gates. The separate
  handed-handle consumer and authenticated channel need their own checks.

The kernel here is a model built from documented rules (implicit association of
a chain member's CreateProcess child, nested-Job aggregation, breakaway refusal
without JOB_OBJECT_LIMIT_BREAKAWAY_OK 0x800 or SILENT 0x1000, the 1816
over-limit association failure with the process terminated, a monotonic
total-association count, and a Job HANDLE that ordinary exits never signal).
Native Windows start/stop/restore acceptance is NOT_RUN and nothing here may be
reported as native PASS.
"""
from __future__ import annotations

import ctypes as C
import ast
import re
import struct
import sys
import traceback
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from comsol_mcp import _windows_host_bootstrap as b                     # noqa: E402
from comsol_mcp import _windows_bootstrap_service_quiescence as q       # noqa: E402
PRIMARY, COMPANION = "comsol.primary.service", "comsol.broker.service"


def test_native_gate_create_passes_a_security_attributes_pointer():
    """Exercise real ctypes argument conversion, not a permissive Python fake."""
    seen = {}
    create_proto = C.CFUNCTYPE(C.c_void_p, C.c_void_p, C.c_int32,
                               C.c_int32, C.c_wchar_p)
    close_proto = C.CFUNCTYPE(C.c_int32, C.c_void_p)

    @create_proto
    def create(security, manual, initial, name):
        attributes = C.cast(security, C.POINTER(b._SecurityAttributes)).contents
        seen.update(length=attributes.length,
                    descriptor=attributes.descriptor,
                    inherit=attributes.inherit,
                    manual=manual, initial=initial, name=name)
        return 12345

    @close_proto
    def close(handle):
        return 1

    native = b._Windows._test({"CreateEventW": create, "CloseHandle": close},
                              lambda: 0, seal=b._TEST_SEAL)
    handle = native.admission_gate_create(b"synthetic descriptor")
    assert seen == {"length": C.sizeof(b._SecurityAttributes),
                    "descriptor": seen["descriptor"], "inherit": 0,
                    "manual": 1, "initial": 0, "name": None}
    assert seen["descriptor"]
    handle.close()


def test_job_process_list_uses_pointer_width_for_every_native_pid():
    entry_type = b._job_process_id_list_type(2)
    assert entry_type.pids.offset == 8
    assert entry_type.pids.size == 2 * C.sizeof(C.c_size_t)
    native = struct.pack("<IIQQ" if C.sizeof(C.c_size_t) == 8 else "<IIII",
                         2, 2, 101, 202)
    entry = entry_type.from_buffer_copy(native)
    assert list(entry.pids) == [101, 202]


def test_job_process_list_rejects_a_truncated_successful_native_answer():
    def query(_job, _kind, output, _size, returned):
        entry = C.cast(output, C.POINTER(b._job_process_id_list_type(2))).contents
        entry.assigned = entry.listed = 1
        C.cast(returned, C.POINTER(b.DWORD))[0] = 8
        return 1

    native = b._Windows._test({"QueryInformationJobObject": query},
                              lambda: 0, seal=b._TEST_SEAL)
    job = type("Job", (), {"arg": lambda self: C.c_void_p(123)})()
    with pytest.raises(b.BootstrapError) as caught:
        native.fence_job_process_ids(job, capacity=2)
    assert caught.value.code == "FENCE_BOUNDS"
PRIMARY_SID, COMPANION_SID = "S-1-5-80-1-2-3-4-5", "S-1-5-80-9-8-7-6-5"
FLAG = "--windows-scm-admission-barrier"
BAD_FLAG = "--windows-scm-bootstrap-request"
SOURCE = "comsol_mcp/_windows_t037_privileged_broker.py"
SOURCE_SHA = "b" * 64
PLAN = "a" * 64
PRIMARY_PID, COMPANION_PID, BIRTH = 4100, 4200, 132_500_000_000_000_000
ERROR_ALREADY_EXISTS, ERROR_ACCESS_DENIED = 183, 5
ERROR_MORE_DATA, ERROR_NO_MORE_FILES = 234, 18
ERROR_NOT_ENOUGH_QUOTA = 1816


def policy_sd(owner, group, aces):
    """SOFTWARE_ONLY self-relative SD in the real Windows binary layout."""
    body = b""
    for kind, flags, mask, sid in aces:
        binary = b._sid_bytes(sid)
        body += struct.pack("<BBHI", kind, flags, 8 + len(binary), mask) + binary
    acl = struct.pack("<BBHHH", 2, 0, 8 + len(body), len(aces), 0) + body
    owner, group = b._sid_bytes(owner), b._sid_bytes(group)
    return (struct.pack("<BBHIIII", 1, 0, 0x9004, 20, 20 + len(owner), 0, 20 + len(owner) + len(group))
            + owner + group + acl)


def image(binary, *, state=1, pid=0):
    """The service-image readback shape capability() is answered against."""
    return {"binary": binary, "state": state, "pid": pid}


def record(name=PRIMARY, sid=PRIMARY_SID, *, request_path=None, request_sha256=None):
    return {"protocol": q.ADMISSION_PROTOCOL, "service_name": name, "service_sid": sid,
            "plan_sha256": PLAN, "barrier_flag": FLAG,
            "barrier_source_relpath": SOURCE, "barrier_source_sha256": SOURCE_SHA,
            "service_role": "primary" if name == PRIMARY else "companion",
            "primary_service_name": PRIMARY,
            "bootstrap_request_path": request_path,
            "bootstrap_request_sha256": request_sha256}


class GateKernel:
    """Modelled kernel32/advapi surface: jobs, UNNAMED events and their security,
    this process's own token, and DuplicateHandle with a granted-access mask.

    The handle table enforces the mask the way the object manager does: a handle
    without SYNCHRONIZE cannot be waited on (WAIT_FAILED plus
    ERROR_ACCESS_DENIED) and a handle without EVENT_MODIFY_STATE cannot be
    asserted, so a handed capability is exactly as strong as the mask it was
    duplicated with.
    """

    TOKEN_USER_CLASS = 1
    TOKEN_GROUPS_CLASS = 2
    EVENT_ALL = 0x1F0003

    def __init__(self):
        self.error = 0
        self.next_handle, self.handles = 9000, {}
        self.jobs, self.processes, self.events = {}, {}, {}
        self.snapshots, self.next_job, self.next_alloc = {}, 0, 50000
        self.set_limit_calls, self.open_rights, self.refusals = [], [], []
        self.preexisting, self.allocated = set(), {}
        self.tamper_sd = None
        self.handed = {}
        self.next_event = 0
        # The pinned production shape: this Bootstrap actor IS the SYSTEM account,
        # which is why no name-based DACL can separate it from a LocalSystem
        # service.  The logon SID here is a synthetic value, not a claim about the
        # real SYSTEM logon session's numeric SID.
        self.token_user = "S-1-5-18"
        self.token_groups = (("S-1-5-32-544", 0x00000006), ("S-1-5-11", 0x00000006),
                             ("S-1-5-5-1000-2000", 0xA0000000))
        self.permissive_sd = False

    def sdk(self):
        return {"CreateJobObjectW": self.create_job_object,
                "QueryInformationJobObject": self.query_information_job_object,
                "AssignProcessToJobObject": self.assign_process_to_job,
                "OpenProcess": self.open_process,
                "GetProcessTimes": self.get_process_times,
                "WaitForSingleObject": self.wait_for_single_object,
                "GetExitCodeProcess": self.get_exit_code_process,
                "CreateToolhelp32Snapshot": self.create_snapshot,
                "Process32FirstW": self.process32_first,
                "Process32NextW": self.process32_next,
                "CloseHandle": self.close_handle,
                "CreateEventW": self.create_event,
                "SetEvent": self.set_event,
                "ResetEvent": self.reset_event,
                "GetKernelObjectSecurity": self.get_kernel_object_security,
                "ConvertStringSecurityDescriptorToSecurityDescriptorW": self.convert_sd,
                "LocalFree": self.local_free,
                "OpenProcessToken": self.open_process_token,
                "GetTokenInformation": self.get_token_information,
                "DuplicateHandle": self.duplicate_handle}

    def add_process(self, pid, parent, birth=BIRTH):
        self.processes[pid] = {"ppid": parent, "birth": birth, "exit": None, "jobs": set()}

    def terminate(self, pid, code=0):
        self.processes[pid]["exit"] = code

    def job_entry(self, handle_key):
        return self.jobs[handle_key]

    def any_job(self):
        return next(iter(self.jobs.values()))

    def live(self, key):
        return {p for p in self.jobs[key]["joined"] if self.processes[p]["exit"] is None}

    def spawn(self, parent, child, *, breakaway=False, join=True):
        """CreateProcess for a child of a chain member, with the documented rules."""
        self.add_process(child, parent)
        parents = sorted(self.processes[parent]["jobs"])
        for key in parents:
            job = self.jobs[key]
            if breakaway and not job["flags"] & q.JOB_BREAKAWAY_FLAGS:
                self.error = ERROR_ACCESS_DENIED
                self.refusals.append((ERROR_ACCESS_DENIED, child, key))
                return False
            if job["flags"] & q.JOB_ACTIVE_PROCESS_LIMIT and len(self.live(key)) + 1 > job["limit"]:
                # Documented: the association fails AND the process is terminated.
                self.processes[child]["exit"] = ERROR_NOT_ENOUGH_QUOTA
                self.error = ERROR_NOT_ENOUGH_QUOTA
                self.refusals.append((ERROR_NOT_ENOUGH_QUOTA, child, key))
                return False
        self.error = 0
        if join:
            for key in parents:
                self.jobs[key]["joined"].append(child)
                self.processes[child]["jobs"].add(key)
        return True

    def report(self, name):
        """The service asserts on a gate through the HANDLE it was handed.

        The argument is the binding token the delivery carried; the mask recorded
        on the duplicated handle is what the object manager enforces, so an
        assert-only handle proves the handoff was scoped and a wait-only handle
        could never produce this signal at all.
        """
        value = self.handed[name]
        row = self.handles[value]
        assert row["granted"] & q.EVENT_RIGHT_MODIFY_STATE, "no modify right on that handle"
        return self.set_event(C.c_void_p(value))

    def service_wait(self, binding, timeout_ms=0):
        """Wait through a handed handle, to show what a wrong mask costs."""
        return self.wait_for_single_object(C.c_void_p(self.handed[binding]), timeout_ms)

    def unclosed(self):
        # Handles that live in the SERVICE process are not this owner's to close.
        return [row for row in self.handles.values()
                if not row["closed"] and not row.get("foreign")]

    def signaled(self, binding):
        """Signaled state of the gate object behind a binding token."""
        return self.events[self.handles[self.handed[binding]]["key"]]["signaled"]

    def _grant(self, kind, key):
        self.next_handle += 1
        self.handles[self.next_handle] = {"kind": kind, "key": key, "closed": False,
                                          "granted": self.EVENT_ALL}
        return self.next_handle

    def _row(self, arg, kind):
        row = self.handles[arg.value]
        assert row["kind"] == kind and not row["closed"], (kind, arg.value)
        return row

    def create_job_object(self, attributes, name):
        assert attributes is None and name is None, "the fence Job must stay unnamed"
        key = "job%d" % self.next_job
        self.next_job += 1
        self.jobs[key] = {"joined": [], "flags": 0, "limit": 0}
        self.error = 0
        return self._grant("job", key)

    def query_information_job_object(self, job_arg, cls, buffer, size, needed):
        row = self._row(job_arg, "job")
        job = self.jobs[row["key"]]
        live = self.live(row["key"])
        if cls == 9:
            limits = C.cast(buffer, C.POINTER(b._JobExtendedLimit))[0]
            limits.basic.limit_flags, limits.basic.active_process_limit = job["flags"], job["limit"]
            C.cast(needed, C.POINTER(b.DWORD))[0] = C.sizeof(limits)
            self.error = 0
            return 1
        if cls == 1:
            acc = C.cast(buffer, C.POINTER(b._JobAccounting))[0]
            acc.total_processes = len(job["joined"])
            acc.active_processes = len(live)
            acc.total_terminated_processes = len(job["joined"]) - len(live)
            C.cast(needed, C.POINTER(b.DWORD))[0] = C.sizeof(acc)
            self.error = 0
            return 1
        if cls == 3:
            capacity = (size - 8) // C.sizeof(C.c_size_t)
            if len(live) > capacity:
                self.error = ERROR_MORE_DATA
                return 0
            entry = C.cast(buffer, C.POINTER(b._job_process_id_list_type(capacity)))[0]
            entry.assigned = entry.listed = len(live)
            for index, pid in enumerate(sorted(live)):
                entry.pids[index] = pid
            C.cast(needed, C.POINTER(b.DWORD))[0] = 8 + C.sizeof(C.c_size_t) * len(live)
            self.error = 0
            return 1
        self.error = 87
        return 0

    def set_information_job_object(self, job_arg, cls, buffer, size):
        row = self._row(job_arg, "job")
        limits = C.cast(buffer, C.POINTER(b._JobExtendedLimit))[0]
        self.set_limit_calls.append((row["key"], int(limits.basic.limit_flags)))
        self.jobs[row["key"]]["flags"] = int(limits.basic.limit_flags)
        self.jobs[row["key"]]["limit"] = int(limits.basic.active_process_limit)
        self.error = 0
        return 1

    def assign_process_to_job(self, job_arg, process_arg):
        job_row, process_row = self._row(job_arg, "job"), self._row(process_arg, "process")
        self.jobs[job_row["key"]]["joined"].append(process_row["key"])
        self.processes[process_row["key"]]["jobs"].add(job_row["key"])
        self.error = 0
        return 1

    def open_process(self, access, inherit, pid):
        if pid not in self.processes:
            self.error = 87
            return 0
        self.open_rights.append((pid, access))
        self.error = 0
        return self._grant("process", pid)

    def get_process_times(self, process_arg, created, exited, kernel_time, user_time):
        row = self._row(process_arg, "process")
        birth = self.processes[row["key"]]["birth"]
        stamp = C.cast(created, C.POINTER(b._FileTime))[0]
        stamp.low, stamp.high = birth & 0xFFFFFFFF, birth >> 32
        self.error = 0
        return 1

    def wait_for_single_object(self, object_arg, timeout_ms):
        row = self.handles[object_arg.value]
        assert not row["closed"]
        if row["kind"] == "event" and not row["granted"] & q.EVENT_RIGHT_SYNCHRONIZE:
            # The object manager requires SYNCHRONIZE to wait; a handle handed
            # over with EVENT_MODIFY_STATE alone cannot observe the barrier.
            self.error = ERROR_ACCESS_DENIED
            return 0xFFFFFFFF
        if row["kind"] == "process":
            self.error = 0
            return 0 if self.processes[row["key"]]["exit"] is not None else 258
        if row["kind"] == "event":
            self.error = 0
            return 0 if self.events[row["key"]]["signaled"] else 258
        if row["kind"] == "job":
            self.error = 0
            return 258  # ordinary exits never signal a Job HANDLE
        self.error = 0
        return 258

    def get_exit_code_process(self, process_arg, out):
        row = self._row(process_arg, "process")
        state = self.processes[row["key"]]
        C.cast(out, C.POINTER(b.DWORD))[0] = 259 if state["exit"] is None else state["exit"]
        self.error = 0
        return 1


    def create_snapshot(self, flags, pid):
        rows = sorted((p, self.processes[p]["ppid"]) for p in self.processes
                      if self.processes[p]["exit"] is None)
        self.error = 0
        self.next_handle += 1
        key = self.next_handle
        self.handles[key] = {"kind": "snapshot", "key": key, "closed": False}
        self.snapshots[key] = {"rows": rows, "index": -1}
        return key

    def process32_first(self, snapshot_arg, entry_ptr):
        return self._snapshot_row(self.snapshots[self._row(snapshot_arg, "snapshot")["key"]], entry_ptr)

    def process32_next(self, snapshot_arg, entry_ptr):
        return self._snapshot_row(self.snapshots[self._row(snapshot_arg, "snapshot")["key"]], entry_ptr)

    def _snapshot_row(self, snapshot, entry_ptr):
        snapshot["index"] += 1
        if snapshot["index"] >= len(snapshot["rows"]):
            self.error = ERROR_NO_MORE_FILES
            return 0
        entry = C.cast(entry_ptr, C.POINTER(b._ProcessEntry32W))[0]
        entry.pid, entry.parent_pid = snapshot["rows"][snapshot["index"]]
        self.error = 0
        return 1

    def create_event(self, attributes, manual_reset, initial, name):
        assert name is None, "the W30 gate objects must be created without any name"
        attributes = C.cast(attributes, C.POINTER(b._SecurityAttributes)).contents
        storage = None
        if attributes.descriptor:
            address = attributes.descriptor
            header = C.string_at(address, 20)
            revision, _reserved, control, owner, group, sacl, dacl = struct.unpack("<BBHIIII", header)
            assert revision == 1 and not sacl and dacl and control & 0x8000
            acl_size = struct.unpack_from("<BBHHH", C.string_at(address + dacl, 8))[2]
            storage = C.string_at(address, dacl + acl_size)
        if name in self.preexisting:
            self.error = ERROR_ALREADY_EXISTS
            return 0
        self.next_event += 1
        key = "event%d" % self.next_event
        self.events[key] = {"sd": storage, "signaled": bool(initial), "manual": bool(manual_reset),
                            "name": None}
        self.error = 0
        return self._grant("event", key)

    def set_event(self, handle_arg):
        row = self._row(handle_arg, "event")
        if not row["granted"] & q.EVENT_RIGHT_MODIFY_STATE:
            self.error = ERROR_ACCESS_DENIED
            return 0
        self.events[row["key"]]["signaled"] = True
        self.error = 0
        return 1

    def reset_event(self, handle_arg):
        row = self._row(handle_arg, "event")
        if not row["granted"] & q.EVENT_RIGHT_MODIFY_STATE:
            self.error = ERROR_ACCESS_DENIED
            return 0
        self.events[row["key"]]["signaled"] = False
        self.error = 0
        return 1

    def duplicate_handle(self, source_process, source_handle, target_process, out,
                         desired, inherit, options):
        """DuplicateHandle with an explicit desired mask, kernel-faithfully.

        The duplicate lands in the TARGET process and carries exactly the
        requested mask, which must sit inside what the source handle already had.
        """
        source = self._row(source_handle, "event")
        self._row(target_process, "process")
        desired = int(getattr(desired, "value", desired))
        if desired & ~source["granted"]:
            self.error = ERROR_ACCESS_DENIED
            return 0
        value = self._grant("event", source["key"])
        self.handles[value]["granted"] = desired
        self.handles[value]["foreign"] = True
        C.cast(out, C.POINTER(C.c_void_p))[0] = value
        self.error = 0
        return 1

    def open_process_token(self, process, access, out):
        # The handle is written through the out pointer; the return is BOOL.
        value = self._grant("token", "self")
        C.cast(out, C.POINTER(C.c_void_p))[0] = value
        self.error = 0
        return 1

    def get_token_information(self, token, level, buffer, size, needed):
        """TOKEN_USER / TOKEN_GROUPS in the real x64 layout, inside the caller buffer."""
        self._row(token, "token")
        sids = [b._sid_bytes(sid) for sid, _attrs in self.token_groups]
        if int(level) == self.TOKEN_USER_CLASS:
            sid = b._sid_bytes(self.token_user)
            image = struct.pack("<Q", C.addressof(buffer) + 8) + sid
        elif int(level) == self.TOKEN_GROUPS_CLASS:
            head = 8 + 16 * len(sids)
            entries, blobs, offset = b"", b"", head
            for (_sid_text, attrs), sid in zip(self.token_groups, sids):
                entries += struct.pack("<QI4x", C.addressof(buffer) + offset, attrs)
                blobs += sid
                offset += len(sid)
            image = struct.pack("<I", len(sids)) + b"\x00" * 4 + entries + blobs
        else:
            self.error = 87
            return 0
        if len(image) > size:
            self.error = 122
            return 0
        C.memmove(buffer, image, len(image))
        C.cast(needed, C.POINTER(b.DWORD))[0] = len(image)
        self.error = 0
        return 1

    def get_kernel_object_security(self, handle_arg, information, buffer, size, needed):
        row = self._row(handle_arg, "event")
        raw = self.tamper_sd or self.events[row["key"]]["sd"]
        assert raw is not None and len(raw) <= size
        C.memmove(buffer, raw, len(raw))
        C.cast(needed, C.POINTER(b.DWORD))[0] = len(raw)
        self.error = 0
        return 1

    def convert_sd(self, sddl, revision, security_out, length_out):
        self.sd_requests.append(sddl)
        owner, group = "S-1-5-18", "S-1-5-32-544"
        assert sddl.startswith("O:SYG:BA"), "self-relative owner/group must be explicit"
        abbreviations = {"SY": "S-1-5-18", "BA": "S-1-5-32-544", "WD": "S-1-1-0",
                         "BU": "S-1-5-11", "LS": "S-1-5-19", "NS": "S-1-5-20"}
        generics = {"GA": 0x10000000, "GR": 0x80000000, "GW": 0x40000000, "GX": 0x0F00FF,
                    "GE": 0x000203FF}
        rows = [(1 if kind == "D" else 0, 0,
                 generics[mask] if not mask.startswith("0x") else int(mask, 16), sid.strip())
                for kind, mask, sid
                in re.findall(r"\(([AD]);;([A-Z]{2}|0x[0-9a-f]+);;;([^)]+)\)", sddl)]
        if self.permissive_sd:
            # A create/readback pair that agrees with itself but grants the world.
            rows = [(0, 0, 0xF01FF, "S-1-1-0")]
        raw = policy_sd(owner, group, [(kind, flags, mask, abbreviations.get(sid, sid))
                                       for kind, flags, mask, sid in rows])
        self.next_alloc += 1
        storage = C.create_string_buffer(raw, len(raw))
        self.allocated[self.next_alloc] = (storage, raw)
        C.cast(security_out, C.POINTER(C.c_void_p))[0] = C.addressof(storage)
        C.cast(length_out, C.POINTER(b.DWORD))[0] = len(raw)
        self.error = 0
        return 1

    def local_free(self, pointer):
        self.error = 0
        return 0

    def close_handle(self, object_arg):
        self._row(object_arg, self.handles[object_arg.value]["kind"])["closed"] = True
        self.error = 0
        return 1

    def job_of(self, handle):
        return self.job_entry(self.handles[handle.arg().value]["key"])


def fixture(missing=None):
    q._WITNESSES.clear()
    q._INTEGRATIONS.clear()
    kernel = GateKernel()
    kernel.sd_requests = []
    sdk = kernel.sdk()
    for name in (missing or ()):
        del sdk[name]
    backend = b._Windows._test(sdk, lambda: kernel.error, seal=b._TEST_SEAL)
    ticks = {"now": 0.0}
    waits = []
    q._fence_clock = lambda: ticks["now"]
    q._fence_wait = lambda seconds: (waits.append(seconds), ticks.update(now=ticks["now"] + seconds))
    _ACTIVE["kernel"] = kernel
    return kernel, backend, ticks, waits


CHANNEL = "daemon.startup-channel/v1"
SOURCE_PAIR = {"barrier_source_relpath": SOURCE, "barrier_source_sha256": SOURCE_SHA}
_ACTIVE = {}


def deliver(published, bindings, pid, birth):
    """Stand-in for the daemon's authenticated channel: it carries handle values.

    The real channel is owned by the daemon/Broker components and must itself
    authenticate the peer; this stub only moves the values into the modelled
    service handle namespace so the offline checks can see what was handed over.
    """
    kernel = _ACTIVE["kernel"]
    assert type(pid) is int and pid > 0 and type(birth) is int and birth > 0
    for role, value in published.items():
        kernel.handed[bindings[role]] = value


def attest(pid, birth):
    kernel = _ACTIVE["kernel"]
    return kernel.processes.get(pid, {}).get("birth") == birth


def expect(code, call):
    try:
        call()
    except BaseException as exc:
        assert getattr(exc, "code", None) is not None, type(exc).__name__ + ": " + str(exc)
        assert exc.code == code, "expected " + code + ", got " + str(exc.code) + ": " + str(exc)
        return exc
    raise AssertionError("expected " + code + ", the call returned normally")


def test_owner_token_sid_bounds_are_checked_before_native_memory_reads():
    # Both the TOKEN_USER and TOKEN_GROUPS paths must reject a partial SID
    # header or body before asking ctypes to read beyond the returned length.
    for group in (False, True):
        for short_header in (False, True):
            _kernel, backend, _ticks, _waits = fixture()
            used = 48
            blob = C.create_string_buffer(64)
            base = C.addressof(blob)
            offset = used - 1 if short_header else used - 8
            if group:
                rows = b._TokenGroups.from_buffer(blob)
                rows.count = 1
                rows.first.sid = base + offset
            else:
                C.c_void_p.from_buffer(blob).value = base + offset
            if not short_header:
                blob[offset:offset + 2] = b"\x01\x0f"  # 68 bytes required
            backend._token_buffer = lambda _token, _level: (blob, used)
            original_read = C.string_at

            def bounded_read(address, length):
                assert base <= address and address + length <= base + used, \
                    "ctypes attempted an out-of-bounds SID read"
                return original_read(address, length)

            C.string_at = bounded_read
            try:
                expect("TOKEN_BOUNDS", backend._own_token_groups if group else backend._own_user_sid)
            finally:
                C.string_at = original_read


def test_owner_token_group_with_a_null_sid_is_not_silently_ignored():
    _kernel, backend, _ticks, _waits = fixture()
    blob = C.create_string_buffer(64)
    rows = b._TokenGroups.from_buffer(blob)
    rows.count = 1
    rows.first.sid = None
    backend._token_buffer = lambda _token, _level: (blob, C.sizeof(rows))
    expect("TOKEN_BOUNDS", backend._own_token_groups)


def started(kernel, backend, name=PRIMARY, sid=PRIMARY_SID, pid=PRIMARY_PID):
    """Take one service to admitted through the real handoff order.

    Unnamed gates -> channel/attester bound -> fence bind on the birth-proven
    process -> gate HANDLEs duplicated into exactly that process -> the service
    asserts through its handed handle -> admission opens.
    """
    q.bind_integration(backend, record(name, sid))
    bindings = q.gate_names(PLAN, name)
    kernel.add_process(pid, 600)
    q.provision(backend, name)
    # Exercise the actual Windows backend adapter, not only the fence helper:
    # lifecycle passes all three authenticated-channel arguments through it.
    b._Windows.service_child_admission_delivery(
        backend, name, deliver, provenance=CHANNEL, attester=attest,
        attester_source=SOURCE_PAIR)
    q.bind(backend, name, pid, BIRTH)
    q.handoff(backend, name)
    kernel.report(bindings["report"])
    q.await_report(backend, name)
    q.admit(backend, name)
    return bindings


def test_the_shipped_install_declares_no_barrier_and_refuses_every_start():
    kernel, backend, _ticks, _waits = fixture()
    exc = expect("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
                 lambda: q.capability(backend, PRIMARY, image("python.exe service.py")))
    assert not kernel.handles and not backend.owner.calls, exc
    q.bind_integration(backend, record())
    answer = q.capability(backend, PRIMARY, image("python.exe service.py " + FLAG))
    assert answer["child_quiescence_available"] is True


def test_a_pinned_string_alone_never_opens_the_start_gate():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    expect("ADMISSION_BARRIER_IMAGE_UNBOUND", lambda: q.capability(backend, PRIMARY, {"state": 1}))
    expect("ADMISSION_BARRIER_FLAG_ABSENT", lambda: q.capability(backend, PRIMARY,
                                                                image("python.exe service.py")))
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(backend, PRIMARY, image("python.exe service.py " + FLAG + " " + BAD_FLAG)))
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(backend, PRIMARY,
                                image('python.exe service.py "' + BAD_FLAG + '" ' + FLAG)))
    expect("ADMISSION_BARRIER_SERVICE_NOT_STOPPED",
           lambda: q.capability(backend, PRIMARY, image("python.exe service.py " + FLAG, state=4, pid=77)))
    assert not kernel.handles


def test_only_the_exact_pinned_primary_request_argument_is_allowed():
    path = r"C:\Protected\ComsolMCP_fixture\profiles\bootstrap-request.json"
    sha256 = "c" * 64
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record(request_path=path, request_sha256=sha256))
    command = "python.exe service.py " + b.subprocess.list2cmdline([BAD_FLAG, path]) + " " + FLAG
    assert q.capability(backend, PRIMARY, image(command))["child_quiescence_available"] is True

    wrong = "python.exe service.py " + b.subprocess.list2cmdline(
        [BAD_FLAG, path + ".substituted"]) + " " + FLAG
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(backend, PRIMARY, image(wrong)))
    duplicate = command + " " + b.subprocess.list2cmdline([BAD_FLAG, path])
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(backend, PRIMARY, image(duplicate)))
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(backend, PRIMARY, image(command + " " + BAD_FLAG + "=" + path)))
    quoted = 'python.exe service.py "' + BAD_FLAG + '" ' + b.subprocess.list2cmdline([path]) + " " + FLAG
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(backend, PRIMARY, image(quoted)))
    expect("ADMISSION_BARRIER_REQUEST_ABSENT",
           lambda: q.capability(backend, PRIMARY, image("python.exe service.py " + FLAG)))

    companion_kernel, companion_backend, _ticks, _waits = fixture()
    q.bind_integration(companion_backend, record(COMPANION, COMPANION_SID))
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(companion_backend, COMPANION,
                                image("python.exe service.py " + BAD_FLAG + " " + path + " " + FLAG)))
    expect("ADMISSION_BARRIER_AUTOSTART_REQUEST",
           lambda: q.capability(companion_backend, COMPANION,
                                image("python.exe service.py " + BAD_FLAG + "=" + path + " " + FLAG)))
    assert not kernel.handles and not companion_kernel.handles


def test_partial_or_companion_request_integration_pin_is_refused():
    _kernel, backend, _ticks, _waits = fixture()
    partial = record(request_path=r"C:\Protected\request.json")
    expect("ADMISSION_INTEGRATION_REQUEST_PIN",
           lambda: q.bind_integration(backend, partial))
    companion = record(COMPANION, COMPANION_SID,
                       request_path=r"C:\Protected\request.json", request_sha256="c" * 64)
    expect("ADMISSION_INTEGRATION_REQUEST_PIN",
           lambda: q.bind_integration(backend, companion))


def test_an_integration_without_the_barrier_flag_is_refused():
    _kernel, backend, _ticks, _waits = fixture()
    stale = {"protocol": q.ADMISSION_PROTOCOL, "service_name": PRIMARY,
             "service_sid": PRIMARY_SID, "plan_sha256": PLAN}
    expect("ADMISSION_INTEGRATION", lambda: q.bind_integration(backend, stale))
    loose = dict(stale, barrier_flag="not-a-flag")
    expect("ADMISSION_INTEGRATION", lambda: q.bind_integration(backend, loose))
    expect("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
           lambda: q.capability(backend, PRIMARY, image("python.exe service.py " + FLAG)))


def test_a_backend_without_the_witness_surface_refuses_before_any_effect():
    kernel, backend, _ticks, _waits = fixture(missing=("CreateEventW", "GetKernelObjectSecurity"))
    q.bind_integration(backend, record())
    exc = expect("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
                 lambda: q.capability(backend, PRIMARY, image("python.exe service.py " + FLAG)))
    assert "CreateEventW" in str(exc) and not kernel.handles


def test_provision_creates_four_unnamed_owner_only_gate_objects():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    q.provision(backend, PRIMARY)
    assert len(kernel.events) == len(q.GATE_ROLES)
    assert all(row["manual"] and not row["signaled"] and row["name"] is None
               for row in kernel.events.values())
    decoded = [b.decode_sd(row["sd"]) for row in kernel.events.values()]
    assert all(row["owner"] == "S-1-5-18" and row["group"] == "S-1-5-32-544" for row in decoded)
    # No grant to built-in administrators and no grant to any service SID: this
    # owner and a LocalSystem service share the account, so such a grant would
    # advertise a separation that does not exist.  The barrier is unnamed instead.
    for row in decoded:
        assert row["aces"] == ((0, 0, 0x001F0003, "S-1-5-18"),), row["aces"]
        assert row["control"] & 0x1000  # SE_DACL_PROTECTED
    assert kernel.sd_requests == ["O:SYG:BAD:P(A;;0x001f0003;;;SY)"] * len(q.GATE_ROLES)
    identity = q._witness(backend).gates[PRIMARY]["owner_identity"]
    assert identity["user_sid"] == "S-1-5-18" and identity["administrators_enabled"] is True
    assert identity["logon_sid"] == "S-1-5-5-1000-2000"
    expect("FENCE_GATE_ALREADY_PROVISIONED", lambda: q.provision(backend, PRIMARY))
    # The token HANDLEs the identity read opened are legitimately closed;
    # every gate object HANDLE this owner acquired is not.
    assert not any(row["closed"] for row in kernel.handles.values()
                   if row["kind"] == "event")


def test_a_mismatched_readback_and_a_permissive_shape_are_both_refused():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.tamper_sd = policy_sd("S-1-5-18", "S-1-5-32-544", [(0, 0, 0xF01FF, "S-1-1-0")])
    expect("FENCE_GATE_SD", lambda: q.provision(backend, PRIMARY))
    assert not kernel.unclosed()
    # A backend that hands back the bytes it was asked for, but built them from a
    # DACL open to everyone, is caught by the semantic shape check rather than by
    # byte equality alone.
    kernel.tamper_sd = None
    kernel.permissive_sd = True
    expect("FENCE_GATE_SD", lambda: q.provision(backend, PRIMARY))
    assert not kernel.unclosed() and PRIMARY not in q._witness(backend).gates


def test_gate_readback_accepts_only_the_same_protected_policy_in_a_different_layout():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    original = policy_sd("S-1-5-18", "S-1-5-32-544", [(0, 0, 0x001F0003, "S-1-5-18")])
    owner_offset, group_offset, acl_offset = b.decode_sd(original)["offsets"]
    owner, group, acl = (original[owner_offset:group_offset],
                         original[group_offset:acl_offset], original[acl_offset:])
    # Self-relative descriptors may place their ACL and SIDs at different
    # offsets while representing the same owner, group, flags and ACEs.
    kernel.tamper_sd = (struct.pack("<BBHIIII", 1, 0, 0x9004,
                                    20 + len(acl), 20 + len(acl) + len(owner), 0, 20)
                        + acl + owner + group)
    assert kernel.tamper_sd != original
    q.provision(backend, PRIMARY)
    assert kernel.sd_requests == ["O:SYG:BAD:P(A;;0x001f0003;;;SY)"] * len(q.GATE_ROLES)


def test_the_barrier_order_is_enforced_in_both_directions():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.add_process(PRIMARY_PID, 600)
    q.provision(backend, PRIMARY)
    bindings = q.gate_names(PLAN, PRIMARY)
    q.bind_delivery(backend, PRIMARY, deliver, provenance=CHANNEL, attester=attest,
                    attester_source=SOURCE_PAIR)
    # Nothing may be injected before the fence proved which process the service is.
    expect("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE", lambda: q.handoff(backend, PRIMARY))
    # And no arrival can be credited before a handle exists inside that process.
    expect("FENCE_GATE_NOT_HANDED_OFF", lambda: q.await_report(backend, PRIMARY))
    expect("FENCE_NOT_BOUND", lambda: q.admit(backend, PRIMARY))
    expect("FENCE_GATE_NOT_CLOSED", lambda: q.await_drained(backend, PRIMARY))
    q.bind(backend, PRIMARY, PRIMARY_PID, BIRTH)
    q.handoff(backend, PRIMARY)
    expect("FENCE_BOUND_AFTER_HANDOFF", lambda: q.bind(backend, PRIMARY, PRIMARY_PID, BIRTH))
    kernel.report(bindings["report"])
    q.await_report(backend, PRIMARY)
    q.admit(backend, PRIMARY)
    expect("FENCE_BOUND_AFTER_ADMISSION", lambda: q.bind(backend, PRIMARY, PRIMARY_PID, BIRTH))
    assert set(kernel.handed) == set(bindings.values())


def test_a_birth_before_the_bind_is_refused_and_every_object_is_retained():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.add_process(PRIMARY_PID, 600)
    kernel.add_process(4310, PRIMARY_PID)
    q.provision(backend, PRIMARY)
    q.bind_delivery(backend, PRIMARY, deliver, provenance=CHANNEL, attester=attest,
                    attester_source=SOURCE_PAIR)
    expect("FENCE_PREBIND_BIRTH", lambda: q.bind(backend, PRIMARY, PRIMARY_PID, BIRTH))
    # The four owner gate objects plus the Job and process HANDLE of the refused
    # bind attempt all stay open: a refused lifecycle keeps its own evidence.
    assert len(kernel.jobs) == 1 and len(kernel.unclosed()) == 6, kernel.unclosed()


def test_a_recycled_pid_is_never_bound():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.add_process(PRIMARY_PID, 600, birth=BIRTH + 7_000_000)
    q.provision(backend, PRIMARY)
    q.bind_delivery(backend, PRIMARY, deliver, provenance=CHANNEL, attester=attest,
                    attester_source=SOURCE_PAIR)
    expect("FENCE_BIRTH_MISMATCH", lambda: q.bind(backend, PRIMARY, PRIMARY_PID, BIRTH))
    expect("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE", lambda: q.handoff(backend, PRIMARY))


def test_the_full_route_proves_and_retires_without_ever_arming_a_kernel_limit():
    kernel, backend, _ticks, _waits = fixture()
    names = started(kernel, backend)
    assert kernel.spawn(PRIMARY_PID, 4401) and kernel.spawn(4401, 4402)
    expect("FENCE_GATE_NOT_DRAINED", lambda: q.prove(backend, PRIMARY, PRIMARY_PID))
    q.close_gate(backend, PRIMARY)
    assert not kernel.signaled(names["admit"]) and kernel.signaled(names["close"])
    expect("FENCE_GATE_NOT_DRAINED", lambda: q.prove(backend, PRIMARY, PRIMARY_PID))
    kernel.report(names["drained"])
    q.await_drained(backend, PRIMARY)
    # Every live chain member must be observed on its own original HANDLE, so the
    # children exit only while the census is already running.
    pending = [4402, 4401]

    def step(seconds):
        _ticks["now"] += seconds
        if pending:
            kernel.terminate(pending.pop(0))

    q._fence_wait = step
    answer = q.prove(backend, PRIMARY, PRIMARY_PID)
    assert answer["live_child_pids"] == () and answer["proven_by"] == q.PROVEN_BY
    entry = q._witness(backend).entries[PRIMARY]
    assert entry["proven"]["children_witnessed"] == 2
    kernel.terminate(PRIMARY_PID)
    assert q.retire(backend, PRIMARY) is True
    assert not kernel.unclosed() and q.proven_retired(backend)
    assert kernel.set_limit_calls == [], "the fence never sets any kernel limit"
    assert all(job["flags"] == 0 for job in kernel.jobs.values())
    assert all(pid == PRIMARY_PID or access == b.FENCE_PROCESS_RIGHTS
               or access in (0x1000 | 0x100000, 0x0040 | 0x1000)
               for pid, access in kernel.open_rights)

class ConsumerApi:
    """The broker-side api surface this owner's record must be usable with."""

    SYNCHRONIZE, EVENT_MODIFY_STATE = 0x00100000, 0x00000002

    def __init__(self, command_line):
        self.command_line = command_line
        self.error = 0

    def service_config(self, name):
        return {"service_name": name, "service_command_line": self.command_line}

    def open_event(self, name, mask):
        # The owner registers no name at all, so an OpenEventW by binding token
        # finds nothing: ERROR_FILE_NOT_FOUND, no handle.
        self.error = 2
        return 0

    def last_error(self):
        return self.error

    def close_handle(self, handle):
        return 1


def test_the_two_sides_agree_on_rights_and_legacy_name_pin_refuses_unnamed_gates():
    """The old name-based pin is not the separate handed-handle route."""
    from comsol_mcp import _windows_t037_privileged_broker as broker
    assert q.GATE_RIGHT_SPLIT == frozenset({broker.ADMISSION_RIGHT_SYNCHRONIZE,
                                            broker.ADMISSION_RIGHT_EVENT_MODIFY_STATE})
    assert broker.ADMISSION_RIGHT_SYNCHRONIZE == 0x00100000
    assert broker.ADMISSION_RIGHT_EVENT_MODIFY_STATE == 0x00000002
    api = ConsumerApi("C:" + chr(92) + "python.exe C:" + chr(92) + "svc.py " + FLAG)
    barrier = broker.BrokerBirthAdmissionBarrier.for_installed_service(api, record())
    assert barrier.names == q.gate_names(PLAN, PRIMARY)
    expect("HOST_BROKER_ADMISSION_GATE_UNAVAILABLE", lambda: barrier.pin())
    # A flag that only appears inside another token still selects nothing.
    glued = ConsumerApi("C:" + chr(92) + "python.exe svc.py x" + FLAG + "y")
    expect("HOST_BROKER_ADMISSION_BARRIER_FLAG_MISSING",
           lambda: broker.BrokerBirthAdmissionBarrier.for_installed_service(glued, record()))
    autostart = ConsumerApi("C:" + chr(92) + "python.exe svc.py " + FLAG + " " + BAD_FLAG)
    expect("HOST_BROKER_ADMISSION_AUTOSTART_FLAG_PRESENT",
           lambda: broker.BrokerBirthAdmissionBarrier.for_installed_service(autostart, record()))
    wrong = dict(record(), protocol="w30-admission-barrier/v9")
    expect("HOST_BROKER_ADMISSION_INTEGRATION_INVALID",
           lambda: broker.BrokerBirthAdmissionBarrier(api, integration=wrong,
                                                      gate_names=q.gate_names(PLAN, PRIMARY)))


def test_a_flag_that_is_only_part_of_another_token_selects_nothing():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    glued = "C:" + chr(92) + "python.exe svc.py x" + FLAG + "y " + FLAG[-1:] + "extra"
    expect("ADMISSION_BARRIER_FLAG_ABSENT", lambda: q.capability(backend, PRIMARY, image(glued)))
    assert not kernel.handles


def test_a_cooperative_birth_after_admission_lands_inside_the_owner_fence():
    kernel, backend, _ticks, _waits = fixture()
    started(kernel, backend)
    assert kernel.spawn(PRIMARY_PID, 4401) and kernel.spawn(4401, 4402)
    entry = q._witness(backend).entries[PRIMARY]
    assert set(kernel.job_of(entry["job"])["joined"]) == {PRIMARY_PID, 4401, 4402}


def test_a_birth_that_followed_the_drain_acknowledgment_refuses_the_stop():
    kernel, backend, _ticks, _waits = fixture()
    names = started(kernel, backend)
    q.close_gate(backend, PRIMARY)
    kernel.report(names["drained"])
    q.await_drained(backend, PRIMARY)
    # A worker born and finished entirely between two censuses: it is inside the
    # fence, but it joined after the service acknowledged its drain.
    assert kernel.spawn(PRIMARY_PID, 4500)
    kernel.terminate(4500)
    expect("FENCE_BIRTH_AFTER_DRAIN", lambda: q.prove(backend, PRIMARY, PRIMARY_PID))
    assert not kernel.signaled(names["admit"])
    assert kernel.signaled(names["close"])
    expect("FENCE_READMIT_FORBIDDEN", lambda: q.readmit(backend, PRIMARY))
    assert not kernel.signaled(names["admit"]) and kernel.signaled(names["close"])
    assert kernel.processes[4500]["exit"] == 0, "the witness never terminated anything"
    assert kernel.set_limit_calls == []


def test_a_new_association_between_the_proof_and_the_stop_refuses_the_retirement():
    kernel, backend, _ticks, _waits = fixture()
    names = started(kernel, backend)
    q.close_gate(backend, PRIMARY)
    kernel.report(names["drained"])
    q.await_drained(backend, PRIMARY)
    q.prove(backend, PRIMARY, PRIMARY_PID)
    assert kernel.spawn(PRIMARY_PID, 4600)
    kernel.terminate(4600)
    kernel.terminate(PRIMARY_PID)
    expect("FENCE_BIRTH_DURING_STOP", lambda: q.retire(backend, PRIMARY))
    assert not q.proven_retired(backend)


def test_a_child_that_stays_live_is_never_terminated_and_refuses_the_stop():
    kernel, backend, _ticks, _waits = fixture()
    names = started(kernel, backend)
    assert kernel.spawn(PRIMARY_PID, 4700)
    q.close_gate(backend, PRIMARY)
    kernel.report(names["drained"])
    q.await_drained(backend, PRIMARY)
    expect("FENCE_CHILDREN_STILL_LIVE", lambda: q.prove(backend, PRIMARY, PRIMARY_PID))
    assert kernel.processes[4700]["exit"] is None, "the observation never kills a live child"
    assert not kernel.signaled(names["admit"]) and kernel.signaled(names["close"])


def test_a_foreign_active_process_limit_on_the_fence_refuses_the_census():
    kernel, backend, _ticks, _waits = fixture()
    names = started(kernel, backend)
    entry = q._witness(backend).entries[PRIMARY]
    job = kernel.job_of(entry["job"])
    job["flags"], job["limit"] = q.JOB_ACTIVE_PROCESS_LIMIT, 1
    q.close_gate(backend, PRIMARY)
    kernel.report(names["drained"])
    q.await_drained(backend, PRIMARY)
    exc = expect("FENCE_FOREIGN_JOB_LIMIT", lambda: q.prove(backend, PRIMARY, PRIMARY_PID))
    assert "terminated" in str(exc)
    job["flags"] = q.JOB_BREAKAWAY_FLAGS
    expect("FENCE_BREAKAWAY_ARMED", lambda: q.prove(backend, PRIMARY, PRIMARY_PID))


def test_a_descendant_that_was_never_inside_the_fence_refuses_the_stop():
    kernel, backend, _ticks, _waits = fixture()
    names = started(kernel, backend)
    assert kernel.spawn(PRIMARY_PID, 4800, join=False)
    q.close_gate(backend, PRIMARY)
    kernel.report(names["drained"])
    q.await_drained(backend, PRIMARY)
    expect("FENCE_ESCAPED_DESCENDANTS", lambda: q.prove(backend, PRIMARY, PRIMARY_PID))
    assert not kernel.signaled(names["admit"]) and kernel.signaled(names["close"])
    assert kernel.processes[4800]["exit"] is None


def test_retirement_refuses_before_the_proof_and_while_the_chain_is_live():
    kernel, backend, _ticks, _waits = fixture()
    names = started(kernel, backend)
    expect("FENCE_NOT_PROVEN", lambda: q.retire(backend, PRIMARY))
    q.close_gate(backend, PRIMARY)
    kernel.report(names["drained"])
    q.await_drained(backend, PRIMARY)
    q.prove(backend, PRIMARY, PRIMARY_PID)
    expect("FENCE_CHAIN_NOT_EMPTY", lambda: q.retire(backend, PRIMARY))
    kernel.terminate(PRIMARY_PID)
    assert q.retire(backend, PRIMARY) is True
    assert not kernel.unclosed() and q.proven_retired(backend)


def test_both_service_fences_must_retire_before_the_pair_is_proven():
    kernel, backend, _ticks, _waits = fixture()
    started(kernel, backend, PRIMARY, PRIMARY_SID, PRIMARY_PID)
    started(kernel, backend, COMPANION, COMPANION_SID, COMPANION_PID)
    assert not q.proven_retired(backend)
    for name, pid in ((PRIMARY, PRIMARY_PID), (COMPANION, COMPANION_PID)):
        names = q.gate_names(PLAN, name)
        q.close_gate(backend, name)
        kernel.report(names["drained"])
        q.await_drained(backend, name)
        q.prove(backend, name, pid)
    assert not q.proven_retired(backend)
    kernel.terminate(PRIMARY_PID)
    q.retire(backend, PRIMARY)
    assert not q.proven_retired(backend)
    kernel.terminate(COMPANION_PID)
    q.retire(backend, COMPANION)
    assert q.proven_retired(backend) and not kernel.unclosed()


def test_no_kernel_no_new_birth_fence_and_no_completion_port_stream_is_reachable():
    _kernel, backend, _ticks, _waits = fixture()
    source = Path(q.__file__).read_text()
    for name in ("PostQueuedCompletionStatus", "GetQueuedCompletionStatus", "CreateIoCompletionPort",
                 "SetInformationJobObject"):
        assert name not in {getattr(node, "id", None) or getattr(node, "attr", None)
                            for node in ast.walk(ast.parse(source))}, name
    # The kernel model still offers SetInformationJobObject, so a refusal to use
    # it has to be shown by behaviour, not by an absent stub.
    assert not hasattr(q, "unarm") and not hasattr(b._Windows, "fence_job_set_limits")
    assert not hasattr(backend, "service_child_witness_unarm")
    assert "SetInformationJobObject" not in q.FENCE_SDK_FUNCTIONS
    assert q.JOB_ACTIVE_PROCESS_LIMIT == 0x8, "kept only to refuse a limit, never to set one"


def test_the_gate_rights_are_the_documented_event_right_values():
    kernel, backend, _ticks, _waits = fixture()
    assert q.EVENT_RIGHT_SYNCHRONIZE == 0x00100000 == b.EVENT_RIGHT_SYNCHRONIZE
    assert q.EVENT_RIGHT_MODIFY_STATE == 0x00000002 == b.EVENT_RIGHT_MODIFY_STATE
    assert q.GATE_RIGHT_SPLIT == frozenset({0x00100000, 0x00000002})
    # 0x10 is not an event right: it must not appear as a granted mask anywhere.
    assert 0x10 not in set(q.GATE_SERVICE_MASKS.values()) | set(q.GATE_HOST_MASKS.values())
    for role in q.GATE_ROLES:
        assert {q.GATE_SERVICE_MASKS[role], q.GATE_HOST_MASKS[role]} == set(q.GATE_RIGHT_SPLIT)
    # Each side's right is the one its operation actually needs.
    assert all(q.GATE_SERVICE_MASKS[role] == q.EVENT_RIGHT_SYNCHRONIZE
               for role in ("admit", "close"))
    assert all(q.GATE_SERVICE_MASKS[role] == q.EVENT_RIGHT_MODIFY_STATE
               for role in ("report", "drained"))
    assert not kernel.handles


def test_a_handed_handle_carries_exactly_one_right_and_a_wrong_mask_is_dead():
    kernel, backend, _ticks, _waits = fixture()
    bindings = started(kernel, backend)
    gate = q._witness(backend).gates[PRIMARY]
    assert gate["handed_values"] == {role: kernel.handed[bindings[role]] for role in q.GATE_ROLES}
    masks = {role: kernel.handles[kernel.handed[bindings[role]]]["granted"] for role in q.GATE_ROLES}
    assert masks == q.GATE_SERVICE_MASKS, "each duplicate carries only its role's right"
    # The wait-only handles really can wait (the owner's own admission gate is
    # signaled after admit) and really cannot assert.
    assert kernel.service_wait(bindings["admit"]) == 0
    assert kernel.set_event(C.c_void_p(kernel.handed[bindings["admit"]])) == 0
    assert kernel.error == ERROR_ACCESS_DENIED
    # An assert-only handle cannot be waited on at all: that is the exact failure
    # the old 0x10 grant produced on a real host, reproduced on the mask.
    assert kernel.service_wait(bindings["report"]) == 0xFFFFFFFF
    assert kernel.error == ERROR_ACCESS_DENIED
    # The owner's own created handle keeps full rights, so the owner can still
    # observe the barrier it made; the restriction is on what the service holds.
    owner_report = q._witness(backend).gates[PRIMARY]["events"]["report"]
    assert backend.admission_event_wait(owner_report, 0) is True
    backend.admission_event_reset(owner_report)
    assert backend.admission_event_wait(owner_report, 0) is False


def test_the_handoff_needs_channel_pinned_attester_and_a_true_answer():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.add_process(PRIMARY_PID, 600)
    q.provision(backend, PRIMARY)
    q.bind(backend, PRIMARY, PRIMARY_PID, BIRTH)
    expect("ADMISSION_DELIVERY_UNBOUND", lambda: q.handoff(backend, PRIMARY))
    expect("ADMISSION_DELIVERY_UNBOUND",
           lambda: q.bind_delivery(backend, PRIMARY, deliver, provenance="x",
                                   attester=attest, attester_source=SOURCE_PAIR))
    expect("ADMISSION_DELIVERY_UNBOUND",
           lambda: q.bind_delivery(backend, PRIMARY, deliver, provenance=CHANNEL,
                                   attester=None, attester_source=SOURCE_PAIR))
    loose = {"barrier_source_relpath": SOURCE, "barrier_source_sha256": "0" * 64}
    expect("ADMISSION_DELIVERY_ATTESTER_UNPINNED",
           lambda: q.bind_delivery(backend, PRIMARY, deliver, provenance=CHANNEL,
                                   attester=attest, attester_source=loose))
    q.bind_delivery(backend, PRIMARY, deliver, provenance=CHANNEL, attester=attest,
                    attester_source=SOURCE_PAIR)
    kernel.processes[PRIMARY_PID]["birth"] += 1
    expect("FENCE_GATE_ATTESTATION_REFUSED", lambda: q.handoff(backend, PRIMARY))
    assert not kernel.handed, "an unproven peer receives no handle"
    kernel.processes[PRIMARY_PID]["birth"] = BIRTH
    assert set(q.handoff(backend, PRIMARY)) == set(q.GATE_ROLES)


def test_an_already_exited_pre_bind_birth_leaves_the_census_blind():
    """The documented blind spot, kept visible instead of claimed away.

    A worker that lived and died entirely before the bind never joined the
    owner's Job (its accounting starts at the bind) and is absent from a
    point-in-time snapshot, so the census cannot refuse that stop.  What closes
    the hole is not kernel detection but the byte-pinned, binPath-selected service
    that refuses births before it is handed a barrier, which is why capability()
    requires the flag and the pinned consumer source.
    """
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.add_process(PRIMARY_PID, 600)
    kernel.add_process(4900, PRIMARY_PID)
    kernel.terminate(4900)
    q.provision(backend, PRIMARY)
    q.bind_delivery(backend, PRIMARY, deliver, provenance=CHANNEL, attester=attest,
                    attester_source=SOURCE_PAIR)
    q.bind(backend, PRIMARY, PRIMARY_PID, BIRTH)
    entry = q._witness(backend).entries[PRIMARY]
    job = kernel.job_of(entry["job"])
    # The exited birth is simply absent: the snapshot only lists live processes,
    # and the Job total only counts associations made after the bind.
    assert 4900 not in job["joined"]
    assert all(pid != 4900 for pid, _parent in backend.process_snapshot())
    assert backend.fence_job_accounting(entry["job"])[0] == 1
    # The same blind spot is why a bare protocol declaration cannot open a start.
    expect("ADMISSION_BARRIER_FLAG_ABSENT",
           lambda: q.capability(backend, PRIMARY, image("python.exe service.py")))


def test_the_owner_identity_is_read_from_the_live_token_or_refuses():
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.token_groups = tuple(row for row in kernel.token_groups
                                if not row[1] & 0xA0000000)
    kernel.token_user = "S-1-5-21-1-2-3-4"
    expect("GATE_IDENTITY", lambda: q.provision(backend, PRIMARY))
    assert not kernel.events, "no barrier is created behind an owner it cannot name"
    kernel.token_user = "S-1-5-18"
    kernel.token_groups = kernel.token_groups + (("S-1-5-5-1-1", 0xA0000000),
                                                 ("S-1-5-5-2-2", 0xA0000000))
    expect("GATE_IDENTITY", lambda: q.provision(backend, PRIMARY))
    kernel.token_groups = (("S-1-5-32-544", 0x00000006), ("S-1-5-5-7-8", 0xA0000000))
    assert q.provision(backend, PRIMARY) is not None
    identity = q._witness(backend).gates[PRIMARY]["owner_identity"]
    assert identity["logon_sid"] == "S-1-5-5-7-8" and identity["user_sid"] == "S-1-5-18"


def test_localsystem_owner_without_a_logon_sid_still_provisions_unnamed_events():
    # Microsoft documents that a LocalSystem token can lack a logon SID; these
    # unnamed handles need the measured user SID, not a fabricated logon SID.
    kernel, backend, _ticks, _waits = fixture()
    q.bind_integration(backend, record())
    kernel.token_groups = tuple(row for row in kernel.token_groups
                                if not row[1] & 0xA0000000)
    q.provision(backend, PRIMARY)
    identity = q._witness(backend).gates[PRIMARY]["owner_identity"]
    assert identity["user_sid"] == "S-1-5-18" and identity["logon_sid"] is None


def test_owner_deny_only_administrators_group_is_not_reported_enabled():
    kernel, backend, _ticks, _waits = fixture()
    kernel.token_groups = (("S-1-5-32-544", 0x00000014),)
    identity = backend.gate_owner_identity()
    assert identity["user_sid"] == "S-1-5-18"
    assert identity["administrators_enabled"] is False


def test_a_token_surface_that_cannot_be_read_refuses_before_any_effect():
    kernel, backend, _ticks, _waits = fixture(missing=("GetTokenInformation",))
    q.bind_integration(backend, record())
    exc = expect("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
                 lambda: q.capability(backend, PRIMARY, image("python.exe service.py " + FLAG)))
    assert "GetTokenInformation" in str(exc) and not kernel.events


CHECKS = sorted((name, obj) for name, obj in list(globals().items())
                if name.startswith("test_") and callable(obj))


def main():
    failures = []
    for name, check in CHECKS:
        try:
            check()
        except BaseException as exc:
            failures.append((name, exc))
            traceback.print_exc()
    print("w30 admission barrier checks: %d run, %d failed" % (len(CHECKS), len(failures)))
    for name, exc in failures:
        print("FAIL", name, type(exc).__name__, exc)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

