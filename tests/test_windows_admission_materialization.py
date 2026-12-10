"""SOFTWARE_ONLY W30 admission declaration and barrier-flag argv wiring.

These units run the real parse_plan -> prepare -> apply -> handoff -> install_companion
path over the pinned broker plan and prove two things.  First, the two services' actual
pinned SCM argv and command digests carry the barrier flag: the primary argv digest
pinned in the frozen profile, the primary service binPath readback, the broker identity
command-line digest and the companion binPath readback all bind the same flag.  Second,
the materialized gate declaration binds ONE approved source object
(python312/tools/Lib/site-packages/comsol_mcp/_windows_service_admission.py): the plan
FileIntent digest, the materialized node bytes, the fake tree content and the
declaration agree, the object is never runtime-mutable, and the real lifecycle
_admission_records plus the shipped fence binders accept the result.  A plan missing
the source object, carrying drifted source bytes, dropping or renaming the flag, or a
companion that drops the pinned flag, is refused at its exact gate before any SCM
effect.  Nothing here claims service start or stop capability: the in-service consumer
and the authenticated startup channel belong to the daemon/Broker owner and remain
BLOCKED, which these units assert explicitly.
"""
from __future__ import annotations

import ctypes as C
import json
import re
import socket
import subprocess

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp import _windows_bootstrap_service_lifecycle as lc
from comsol_mcp import _windows_bootstrap_service_quiescence as fence
from comsol_mcp._windows_t037_privileged_broker import config_core_sha256
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID
from tests.test_windows_bootstrap_broker_materialization import (
    BARRIER_BYTES, BROKER_SERVICE, BROKER_SID, BrokerWindows, broker_doc,
    materialized, parsed_profile, plan_for_companion)
from tests.test_windows_scm_config_materialization import HOST, recipe_doc


@pytest.fixture(autouse=True)
def no_native(monkeypatch):
    def refused(*args, **kwargs):
        pytest.fail("SOFTWARE_ONLY: actual SDK/process/network prohibited")
    monkeypatch.setattr(C, "WinDLL", refused, raising=False)
    monkeypatch.setattr(subprocess, "Popen", refused)
    monkeypatch.setattr(subprocess, "run", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    monkeypatch.setattr(b, "_retained", [])
    monkeypatch.setattr(b, "_retained_companions", [])
    monkeypatch.setattr(n, "host_domains", lambda: dict(HOST))


def installed_pair():
    """Materialize, hand off, and install the companion over the SAME pinned bytes."""
    original, backend, _result = materialized()
    original.handoff_runtime()
    raw, _doc = plan_for_companion(original)
    original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    return original, backend, raw


def test_both_pinned_scm_commands_carry_the_barrier_flag_once():
    original, backend, _raw = installed_pair()
    flag = b.ADMISSION_BARRIER_FLAG
    assert original.intent.argv.count(flag) == 1 and original.intent.argv[-1] == flag
    # Pinned primary binPath readback carries the flag and equals the plan command.
    assert original.service_image["binary"] == original.intent.command_line
    assert original.service_image["binary"].endswith(flag)
    # The frozen profile pins the launcher argv digest over the flag-bearing argv.
    profile = parsed_profile(original)
    launcher = next(i for i in profile.host_resource_profile.launch_images
                    if i.role == "launcher")
    assert launcher.argv_sha256 == b.digest(b.canonical(list(original.intent.argv)))
    # The companion SCM readback and the profile broker command pin bind the same
    # flag-bearing command line.
    companion = original._companion
    assert companion.intent.argv[-1] == flag
    assert backend.services[BROKER_SERVICE]["binary"] == companion.intent.command_line
    assert backend.services[BROKER_SERVICE]["binary"].endswith(flag)
    identity = profile.host_resource_profile.windows_isolation.broker
    assert identity.command_line_sha256 == b.digest(
        companion.intent.command_line.encode("utf-8"))
    assert original.restore()["state"] == "RESTORED" and backend.services == {}


def test_the_declaration_binds_one_approved_source_object_end_to_end():
    original, backend, _result = materialized()
    config = original._configuration
    admission = config.broker["admission"]
    assert set(admission) == {"protocol", "barrier_flag", "barrier_source_relpath",
                              "barrier_source_sha256", "bootstrap_request_path",
                              "bootstrap_request_sha256"}
    assert admission["protocol"] == fence.ADMISSION_PROTOCOL
    assert admission["barrier_flag"] == b.ADMISSION_BARRIER_FLAG
    assert admission["barrier_source_relpath"] == b.BARRIER_SOURCE_RELATIVE
    assert admission["bootstrap_request_path"] is None
    assert admission["bootstrap_request_sha256"] is None
    assert re.fullmatch(fence.BARRIER_FLAG_PATTERN, admission["barrier_flag"])
    assert fence.valid_barrier_source(admission["barrier_source_relpath"])
    row = next(f for f in original.intent.files if f.path == b.BARRIER_SOURCE_RELATIVE)
    assert (row.size, row.sha256) == (len(BARRIER_BYTES), b.digest(BARRIER_BYTES))
    node = original.nodes[b.BARRIER_SOURCE_RELATIVE]
    destination = original.intent.destination(b.BARRIER_SOURCE_RELATIVE)
    # One raw source object: approved plan row, materialized node readback, actual
    # tree bytes and the declaration digest all agree.
    assert node.image.sha256 == row.sha256 == admission["barrier_source_sha256"]
    assert b.digest(backend.tree[destination]["data"]) == row.sha256
    assert not node.image.directory and node.image.size == row.size
    # The consumer is byte-pinned, never runtime-mutable; the runtime class stays
    # exactly the store plus the ledger directory.
    assert b.BARRIER_SOURCE_RELATIVE not in original.runtime_mutable
    assert set(original.runtime_mutable) == {m.BROKER_STORE_RELATIVE,
                                             config.broker["state_relative"]}
    # The declaration is plan/materialization-pinned, not hidden inside the broker
    # config file, whose closed schema stays bound cycle-free through its core.
    document = json.loads(dict(config.resolved.files)[m.BROKER_CONFIG_PATH])
    assert "admission" not in document
    assert config_core_sha256(document) == config._broker_core


def test_source_stays_pinned_through_companion_install_and_static_compare():
    original, backend, _raw = installed_pair()
    row = next(f for f in original.intent.files if f.path == b.BARRIER_SOURCE_RELATIVE)
    original._compare()  # the full static comparison the lifecycle re-runs before effect
    assert original.nodes[b.BARRIER_SOURCE_RELATIVE].image.sha256 == row.sha256
    records = lc._admission_records(original)
    assert all(record["barrier_source_sha256"] == row.sha256 for record in records)


def test_the_pair_feeds_the_real_record_builder_and_fence_binders():
    original, backend, _raw = installed_pair()
    records = lc._admission_records(original)
    assert [record["service_name"] for record in records] == [
        BROKER_SERVICE, original.intent.service_name]
    row = next(f for f in original.intent.files if f.path == b.BARRIER_SOURCE_RELATIVE)
    for record, sid in ((records[0], BROKER_SID), (records[1], SERVICE_SID)):
        assert record["protocol"] == fence.ADMISSION_PROTOCOL
        assert record["barrier_flag"] == b.ADMISSION_BARRIER_FLAG
        assert record["barrier_source_relpath"] == b.BARRIER_SOURCE_RELATIVE
        assert record["barrier_source_sha256"] == row.sha256
        assert record["service_sid"] == sid
        assert record["plan_sha256"] == original.intent.sha256
        assert record["primary_service_name"] == original.intent.service_name
        assert record["bootstrap_request_path"] is None
        assert record["bootstrap_request_sha256"] is None
    assert [record["service_role"] for record in records] == ["companion", "primary"]
    # The shipped backend entry point re-proves the exact record shape through the
    # fence owner, with no fixture stand-in.
    for record in records:
        b._Windows.service_child_admission_integration(backend, record)
    # No availability claim: the authenticated startup channel and pinned handoff
    # attester belong to the daemon/Broker owner and are unwired here, so the start
    # stays BLOCKED even with a complete declaration.
    with pytest.raises(b.BootstrapError) as caught:
        lc._admission_channel(original)
    assert caught.value.code == "ADMISSION_CHANNEL_UNBOUND"


@pytest.mark.parametrize("mutation,code", [
    ("missing_source", "CONFIG_BROKER"),
    ("renamed_source", "CONFIG_BROKER"),
    ("empty_source", "CONFIG_BROKER"),
    ("archive_role_source", "CONFIG_BROKER"),
    ("flag_dropped", "PLAN_COMMAND"),
    ("flag_renamed", "PLAN_COMMAND")])
def test_missing_or_inconsistent_barrier_pieces_refuse_the_plan_itself(mutation, code):
    doc, _source, _server = broker_doc()
    if mutation == "missing_source":
        doc["files"] = [row for row in doc["files"]
                        if row["path"] != b.BARRIER_SOURCE_RELATIVE]
    for row in doc["files"]:
        if row["path"] != b.BARRIER_SOURCE_RELATIVE:
            continue
        if mutation == "renamed_source":
            row["path"] = "python312/tools/Lib/site-packages/comsol_mcp/other_admission.py"
        elif mutation == "empty_source":
            row["size"], row["sha256"] = 0, b.digest(b"")
        elif mutation == "archive_role_source":
            row["role"] = "python_archive"
    if mutation == "flag_dropped":
        doc["service_argv"] = list(doc["service_argv"])[:-1]
        doc["quoted_command_line"] = b.subprocess.list2cmdline(doc["service_argv"])
    elif mutation == "flag_renamed":
        doc["service_argv"][-1] = "--w30-birth-barrier"
        doc["quoted_command_line"] = b.subprocess.list2cmdline(doc["service_argv"])
    # parse_plan is backend-free: every authoring error here closes before any handle
    # or SCM object could exist, and no fallback argv or declaration is emitted.
    with pytest.raises(b.BootstrapError) as caught:
        b.parse_plan(b.canonical(doc))
    assert caught.value.code == code


def test_drifted_consumer_source_bytes_refuse_before_any_installation():
    doc, source, server = broker_doc()
    source[b.BARRIER_SOURCE_RELATIVE] = b"tampered consumer bytes"
    plan = b.parse_plan(b.canonical(doc))
    backend = BrokerWindows(source, server,
                            {plan.service_name: SERVICE_SID, BROKER_SERVICE: BROKER_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    with pytest.raises(b.BootstrapError) as caught:
        original.prepare()
    assert caught.value.code == "SOURCE_BYTES"
    assert backend.service is None and BROKER_SERVICE not in backend.services


def test_the_companion_cannot_drop_the_pinned_flag_before_any_scm_write():
    original, backend, _result = materialized()
    original.handoff_runtime()
    raw, doc = plan_for_companion(original)
    doc["argv"] = doc["argv"][:-1]
    doc["quoted_command_line"] = b.subprocess.list2cmdline(doc["argv"])
    raw = b.canonical(doc)
    created = [row for row in backend.calls if row[0] == "CreateServiceW"]
    with pytest.raises(b.BootstrapError) as caught:
        original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    assert caught.value.code == "COMPANION_PLAN_COMMAND"
    assert [row for row in backend.calls if row[0] == "CreateServiceW"] == created
    assert BROKER_SERVICE not in backend.services


def test_the_companion_cannot_add_an_unpinned_flag_to_a_plain_plan():
    doc, source, server = recipe_doc()
    plan = b.parse_plan(b.canonical(doc))
    backend = BrokerWindows(source, server, {plan.service_name: SERVICE_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    original.handoff_runtime()
    _raw, doc = plan_for_companion(original, config_relative=m.CONFIG_PATHS[1])
    doc["argv"] = list(doc["argv"]) + [b.ADMISSION_BARRIER_FLAG]
    doc["quoted_command_line"] = b.subprocess.list2cmdline(doc["argv"])
    raw = b.canonical(doc)
    with pytest.raises(b.BootstrapError) as caught:
        original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    assert caught.value.code == "COMPANION_PLAN_COMMAND"
    assert BROKER_SERVICE not in backend.services


def test_a_plain_plan_keeps_its_exact_argv_and_no_declaration():
    doc, source, server = recipe_doc()
    plan = b.parse_plan(b.canonical(doc))
    assert plan.argv == b.service_argv(PREFIX, plan.service_name, version=2)
    assert b.ADMISSION_BARRIER_FLAG not in plan.argv
    assert plan.command_line == b.subprocess.list2cmdline(list(plan.argv))
    backend = BrokerWindows(source, server, {plan.service_name: SERVICE_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    assert original._configuration.broker is None
    assert backend.services[plan.service_name]["binary"] == plan.command_line
    original.handoff_runtime()
    assert original.restore()["state"] == "RESTORED"


def test_the_barrier_flag_never_reaches_a_v1_argv():
    plain = b.service_argv(PREFIX, "ComsolMCP_x", version=2)
    assert b.ADMISSION_BARRIER_FLAG not in plain
    with pytest.raises(b.BootstrapError) as caught:
        b.service_argv(PREFIX, "ComsolMCP_x", version=1, admission_barrier=True)
    assert caught.value.code == "PLAN_SCHEMA"


def test_the_materialized_declaration_is_sealed_after_compile():
    original, backend, _result = materialized()
    config = original._configuration
    config.broker["admission"]["barrier_source_sha256"] = "0" * 64
    with pytest.raises(b.BootstrapError) as caught:
        config.check_original(original)
    assert caught.value.code == "CONFIG_ORIGIN"
    config.broker["admission"]["barrier_source_sha256"] = next(
        f.sha256 for f in original.intent.files if f.path == b.BARRIER_SOURCE_RELATIVE)
    config.check_original(original)


def test_the_plan_pins_match_the_shipped_fence_owner_and_in_service_consumer():
    # The plan side, the fence owner and the installed consumer module restate the
    # same protocol, flag and source path on purpose; drift here is a failure, not
    # a protocol split.
    from comsol_mcp import _windows_service_admission as admission
    assert b.ADMISSION_BARRIER_FLAG == admission.BARRIER_FLAG
    assert b.BARRIER_SOURCE_RELATIVE == admission.CONSUMER_SOURCE_RELPATH
    assert admission.ADMISSION_PROTOCOL == fence.ADMISSION_PROTOCOL
    assert re.fullmatch(fence.BARRIER_FLAG_PATTERN, b.ADMISSION_BARRIER_FLAG)
    assert fence.valid_barrier_source(b.BARRIER_SOURCE_RELATIVE)
    assert admission.FORBIDDEN_AUTOSTART_FLAG == fence.BARRIER_FORBIDDEN_AUTOSTART_FLAG
