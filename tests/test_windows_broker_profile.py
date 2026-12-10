"""The companion's identity is part of the pinned host policy."""
from dataclasses import replace

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._windows_host_change import _normalize_supported_actions
from tests.test_windows_host_change import _profile
from tests.test_windows_w15_loopback import loopback_manifest


def _broker(**changes):
    values = {
        "service_name": "ComsolMCP_Broker_1",
        "service_start_name": "LocalSystem",
        "service_sid": "S-1-5-80-3581144472-189456294-431191884-367324597-1426451689",
        "service_sid_type": "UNRESTRICTED",
        "binary_path": r"C:\COMSOL\broker\python.exe",
        "binary_sha256": "1" * 64,
        "binary_security_descriptor_sha256": "2" * 64,
        "command_line_sha256": "3" * 64,
        "config_path": r"C:\COMSOL\broker\broker.json",
        "config_sha256": "4" * 64,
        "config_security_descriptor_sha256": "5" * 64,
        "service_security_descriptor_sha256": "6" * 64,
        "pipe_name": r"\\.\pipe\comsol-mcp-broker-1",
        "pipe_security_descriptor_sha256": "7" * 64,
    }
    values.update(changes)
    return resources.WindowsHostBrokerIdentity(**values)


def _with_broker(broker):
    profile = _profile()
    return replace(profile, windows_isolation=replace(profile.windows_isolation, broker=broker))


def test_companion_identity_round_trips_and_changes_the_profile_hash():
    original = _profile()
    profile = _with_broker(_broker())
    assert profile.windows_isolation.service_sid_type == "RESTRICTED"
    assert profile.windows_isolation.broker.service_sid_type == "UNRESTRICTED"
    assert resources.parse_host_resource_profile(profile.as_dict()) == profile
    assert profile.sha256 != original.sha256
    assert "broker" not in original.as_dict()["windows_isolation"]
    assert resources.parse_host_resource_profile(original.as_dict()) == original


@pytest.mark.parametrize("changes", [
    {"service_name": "ComsolHost"},
    {"service_sid": "S-1-5-21-1001"},
    {"service_sid": "S-1-5-80-1-2-3-4-5"},
    {"service_sid": "s-1-5-80-3581144472-189456294-431191884-367324597-1426451689"},
    {"service_sid": "S-1-5-80-1-2-3-4-4294967296"},
    {"service_sid_type": "RESTRICTED"},
    {"service_start_name": "OtherAccount"},
    {"binary_path": r"C:\COMSOL\broker\..\python.exe"},
    {"config_path": r"\\remote\share\broker.json"},
    {"binary_sha256": "F" * 64},
    {"config_security_descriptor_sha256": ""},
    {"pipe_name": r"\\remote\pipe\broker"},
    {"pipe_name": r"\\.\pipe\nested\broker"},
])
def test_companion_refuses_unsafe_or_non_distinct_identity(changes):
    with pytest.raises(ValueError):
        _with_broker(_broker(**changes))


def test_companion_fields_are_closed_and_bound_to_hash():
    profile = _with_broker(_broker())
    document = profile.as_dict()
    document["windows_isolation"]["broker"]["extra"] = "not allowed"
    with pytest.raises(ValueError):
        resources.parse_host_resource_profile(document)
    changed = _with_broker(_broker(pipe_security_descriptor_sha256="8" * 64))
    assert changed.sha256 != profile.sha256


def test_companion_does_not_weaken_primary_service_sid_type():
    profile = _with_broker(_broker())
    with pytest.raises(ValueError):
        replace(profile, windows_isolation=replace(profile.windows_isolation, service_sid_type="UNRESTRICTED"))


def test_companion_sid_must_belong_to_the_pinned_scm_name():
    with pytest.raises(ValueError):
        _with_broker(_broker(service_name="ComsolMCP_Other"))


def test_existing_admission_plan_rejects_changed_broker_security_pin():
    profile = _with_broker(_broker())
    plan = resources.build_host_change_plan(
        profile, change_manifest=[loopback_manifest(profile)], operator_inputs={})
    _normalize_supported_actions(plan, profile)
    changed = _with_broker(_broker(pipe_security_descriptor_sha256="8" * 64))
    with pytest.raises(ExecutionContractError):
        _normalize_supported_actions(plan, changed)
