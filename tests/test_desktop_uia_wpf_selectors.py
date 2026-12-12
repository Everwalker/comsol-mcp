"""WPF strict UIA selector routes for the Windows desktop adapter.

Selector properties validate through exactly one of two routes: an exact
non-empty AutomationId (optionally with exact ClassName and Name), or an
explicitly empty AutomationId bound to an exact non-empty ClassName and Name.
ControlType and FrameworkId always apply, and either route may pin the flat
'ancestor_automation_id' and/or 'ancestor_control_type_id' properties, which
must all hold of one single ancestor at or below the pinned search root,
never above it.  'ancestor_automation_id' must be non-empty; only the target
AutomationId on the ClassName route may be empty.
Wildcard characters '*' and '?' are refused in every selector string.
Fixtures mirror the observed shapes in the W24 private-desktop captures
uia_64.json and uia_63.json from
/Volumes/SSD/Comsol-MCP/.v54-audit-20261205/dev_v56/w24_win_probe_and_scm_verify/evidence.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import subprocess
from unittest.mock import Mock

import pytest

from comsol_mcp import _desktop_uia as uia
from comsol_mcp._desktop_selector_profile import (
    PROFILE_SCHEMA,
    validate_profile,
    validate_uia_properties,
)
from comsol_mcp._desktop_service import DesktopOperationError, WindowIdentity
from comsol_mcp._desktop_uia import WindowsUIAutomationGateway, _POWERSHELL


WINDOWS_ID = WindowIdentity("windows", "HWND:4a", 42, "UTC:2026-10-12T00:00:00.000000Z",
                            "S-1-5-21-100-200-300-1001", "WTS:2", "6.4.0.293")

# Observed 6.4 main window: WPF Window with an empty AutomationId; the root is
# reachable only because the native search uses TreeScope.Subtree.
WINDOW_64 = {"automation_id": "", "class_name": "Window",
             "name": "Untitled.mph - COMSOL Multiphysics",
             "control_type_id": 50032, "framework_id": "WPF"}
# Observed 6.3 main window: the same WPF Window exposing AutomationId
# ribbonWindow, with ClassName pinned alongside it on the AutomationId route.
WINDOW_63 = {"automation_id": "ribbonWindow", "class_name": "Window",
             "name": "Untitled.mph - COMSOL Multiphysics",
             "control_type_id": 50032, "framework_id": "WPF"}
# Observed active-model label: duplicate SubHeader ids make the exact Name
# decisive; MainWindow is the observed Custom (50025) ancestor.
MODEL_LABEL = {"automation_id": "SubHeader", "name": "Untitled.mph",
               "control_type_id": 50020, "framework_id": "WPF"}
MODEL_LABEL_ANCESTOR = dict(MODEL_LABEL, ancestor_automation_id="MainWindow",
                            ancestor_control_type_id=50025)
# Observed 6.4 File menu button on the ClassName route, pinned to the observed
# ToolBar ancestor with AutomationId barsRibbon and ControlType 50021.
FILE_MENU_64 = {"automation_id": "", "class_name": "RibbonApplicationButton", "name": "\u6587\u4ef6",
                "control_type_id": 50000, "framework_id": "WPF",
                "ancestor_automation_id": "barsRibbon", "ancestor_control_type_id": 50021}
# Observed 6.3 quick-access Save button pinned to the observed TitleBar
# ancestor (AutomationId titleBarPanel, ControlType 50037).
SAVE_63 = {"automation_id": "", "class_name": "BarButton", "name": "\u4fdd\u5b58",
           "control_type_id": 50000, "framework_id": "WPF",
           "ancestor_automation_id": "titleBarPanel", "ancestor_control_type_id": 50037}


def _selector(selector_id: str, properties: dict, *, pattern: str = "read", readback: str = "name"):
    return {"selector_id": selector_id, "kind": "uia", "properties": copy.deepcopy(properties),
            "readback": readback, "pattern": pattern}


def _profile(selectors: dict):
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {"schema": PROFILE_SCHEMA, "profile_id": "observed-wpf-test-r1", "platform": "windows",
            "comsol_version": "6.4.0.293", "os_build": "26100", "observed_at_utc": now,
            "observation_sha256": "a" * 64, "selectors": selectors, "node_paths": {}, "actions": {}}


def _validate(selectors: dict):
    return validate_profile(_profile(selectors), platform_name="windows",
                            comsol_version=WINDOWS_ID.comsol_version, os_build="26100")


def _validate_properties(properties: dict):
    return validate_uia_properties("active_model_label", properties, error_code="DESKTOP_PROFILE_INVALID")


def test_capture_shaped_wpf_routes_validate_and_freeze_exact_values():
    validated = _validate({
        "active_model_label": _selector("active_model_label", MODEL_LABEL_ANCESTOR),
        "show_model": _selector("show_model", FILE_MENU_64, pattern="invoke"),
    })
    assert validated["selectors"]["active_model_label"]["properties"] == MODEL_LABEL_ANCESTOR
    assert validated["selectors"]["show_model"]["properties"] == FILE_MENU_64
    root = _validate({"active_model_label": _selector("active_model_label", WINDOW_64)})
    assert root["selectors"]["active_model_label"]["properties"]["automation_id"] == ""
    aid_class = _validate({"active_model_label": _selector("active_model_label", WINDOW_63)})
    assert aid_class["selectors"]["active_model_label"]["properties"] == WINDOW_63
    save = _validate({"active_model_label": _selector("active_model_label", SAVE_63)})
    assert save["selectors"]["active_model_label"]["properties"] == SAVE_63


def test_automation_id_route_accepts_exact_class_name_pairing():
    assert _validate_properties(dict(WINDOW_63, class_name="Window")) == WINDOW_63
    label_with_class = _validate({"active_model_label": _selector(
        "active_model_label", dict(MODEL_LABEL, class_name="TextBlock"))})
    assert label_with_class["selectors"]["active_model_label"]["properties"]["class_name"] == "TextBlock"


@pytest.mark.parametrize("mutate", [
    lambda p: p.pop("class_name"),
    lambda p: p.pop("name"),
    lambda p: p.update(class_name=""),
    lambda p: p.update(name=""),
    lambda p: p.update(class_name=123),
    lambda p: p.update(name=True),
    lambda p: p.update(automation_id=None),
    lambda p: p.update(framework_id=""),
    lambda p: p.update(control_type_id=0),
    lambda p: p.update(control_type_id=True),
    lambda p: p.update(name_regex="Untitled"),
], ids=["no-class", "no-name", "empty-class", "empty-name", "int-class", "bool-name",
        "null-aid", "empty-framework", "zero-control-type", "bool-control-type", "regex-key"])
def test_empty_automation_id_requires_exact_class_and_name(mutate):
    properties = copy.deepcopy(WINDOW_64)
    mutate(properties)
    with pytest.raises(DesktopOperationError) as caught:
        _validate_properties(properties)
    assert caught.value.code == "DESKTOP_PROFILE_INVALID"


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(name=""),
    lambda p: p.update(name=False),
    lambda p: p.update(class_name=""),
    lambda p: p.update(control_type_id="50020"),
    lambda p: p.update(framework_id=None),
], ids=["empty-name", "bool-name", "empty-class", "string-control-type", "null-framework"])
def test_automation_id_route_still_requires_exact_optional_name_and_identity(mutate):
    properties = copy.deepcopy(MODEL_LABEL)
    mutate(properties)
    with pytest.raises(DesktopOperationError) as caught:
        _validate_properties(properties)
    assert caught.value.code == "DESKTOP_PROFILE_INVALID"


def test_missing_automation_id_key_is_rejected():
    properties = dict(MODEL_LABEL)
    del properties["automation_id"]
    with pytest.raises(DesktopOperationError) as caught:
        _validate_properties(properties)
    assert caught.value.code == "DESKTOP_PROFILE_INVALID"


@pytest.mark.parametrize("field,value", [
    ("automation_id", "File$mainfilemenu$save*"),
    ("name", "\u56fe\u50cf?"),
    ("class_name", "Bar*"),
    ("framework_id", "W?F"),
    ("ancestor_automation_id", "barsRibbon?"),
    ("ancestor_automation_id", "*"),
], ids=["aid-star", "name-question", "class-star", "framework-question",
        "ancestor-question", "ancestor-star"])
def test_wildcard_selector_strings_are_refused(field, value):
    properties = copy.deepcopy(FILE_MENU_64)
    properties[field] = value
    with pytest.raises(DesktopOperationError) as caught:
        _validate_properties(properties)
    assert caught.value.code == "DESKTOP_PROFILE_INVALID"
    assert "wildcard" in str(caught.value)
    with pytest.raises(DesktopOperationError) as profile_level:
        _validate({"show_model": _selector("show_model", properties, pattern="invoke")})
    assert profile_level.value.code == "DESKTOP_PROFILE_INVALID"


def test_exact_dollar_at_names_remain_valid():
    exact = {"automation_id": "Ribbon$results_tab@export$export_Image",
             "control_type_id": 50000, "framework_id": "WPF",
             "name": "\u56fe\u50cf", "class_name": "BarButton"}
    assert _validate_properties(exact) == exact


@pytest.mark.parametrize("ancestor_fields", [
    {"ancestor_control_type_id": 50021},
    {"ancestor_automation_id": "barsRibbon"},
    {"ancestor_automation_id": "barsRibbon", "ancestor_control_type_id": 50021},
], ids=["type-only", "id-only", "both-same-ancestor"])
def test_flat_ancestor_fields_validate_on_both_routes(ancestor_fields):
    for base in (FILE_MENU_64, MODEL_LABEL):
        properties = {k: v for k, v in base.items()
                      if k not in ("ancestor_automation_id", "ancestor_control_type_id")}
        properties.update(ancestor_fields)
        assert {k: properties[k] for k in ancestor_fields} == ancestor_fields
        assert _validate_properties(properties) == properties


@pytest.mark.parametrize("ancestor_field,value", [
    ("ancestor_control_type_id", 0),
    ("ancestor_control_type_id", -1),
    ("ancestor_control_type_id", True),
    ("ancestor_control_type_id", "50021"),
    ("ancestor_automation_id", 5),
    ("ancestor_automation_id", None),
    ("ancestor_automation_id", ""),
], ids=["zero", "negative", "bool", "string-type", "int-id", "null-id", "empty-id"])
def test_flat_ancestor_fields_are_strict(ancestor_field, value):
    properties = dict(FILE_MENU_64)
    properties[ancestor_field] = value
    with pytest.raises(DesktopOperationError) as caught:
        _validate_properties(properties)
    assert caught.value.code == "DESKTOP_PROFILE_INVALID"


def test_empty_ancestor_automation_id_is_refused_on_both_routes():
    for base in (FILE_MENU_64, MODEL_LABEL):
        properties = {k: v for k, v in base.items() if k != "ancestor_automation_id"}
        properties["ancestor_automation_id"] = ""
        with pytest.raises(DesktopOperationError) as caught:
            _validate_properties(properties)
        assert caught.value.code == "DESKTOP_PROFILE_INVALID"
        assert "empty ancestor_automation_id" in str(caught.value)
        with pytest.raises(DesktopOperationError) as profile_level:
            _validate({"show_model": _selector("show_model", properties, pattern="invoke")})
        assert profile_level.value.code == "DESKTOP_PROFILE_INVALID"


def test_legacy_nested_ancestors_key_is_rejected():
    properties = dict(WINDOW_64)
    properties["ancestors"] = [{"automation_id": "barsRibbon"}]
    with pytest.raises(DesktopOperationError) as caught:
        _validate_properties(properties)
    assert caught.value.code == "DESKTOP_PROFILE_INVALID"


def test_duplicate_class_route_selectors_are_rejected():
    with pytest.raises(DesktopOperationError) as caught:
        _validate({"active_model_label": _selector("active_model_label", FILE_MENU_64),
                   "show_model": _selector("show_model", FILE_MENU_64, pattern="invoke")})
    assert caught.value.code == "DESKTOP_PROFILE_DUPLICATE"


def test_validate_uia_properties_uses_the_caller_error_code():
    with pytest.raises(DesktopOperationError) as caught:
        validate_uia_properties("save_path", {"automation_id": "", "control_type_id": 50000,
                                              "framework_id": "WPF"}, error_code="SELECTOR_CHECK_PROBE")
    assert caught.value.code == "SELECTOR_CHECK_PROBE"
    assert _validate_properties(WINDOW_64) == WINDOW_64


class _NoCallRunner:
    def __init__(self):
        self.requests = []

    def __call__(self, request, **_kwargs):
        self.requests.append(request)
        return {}


@pytest.mark.parametrize("properties", [
    {"automation_id": "", "control_type_id": 50000, "framework_id": "WPF"},
    {"automation_id": "", "class_name": "BarButton", "control_type_id": 50000, "framework_id": "WPF"},
    {"automation_id": "x", "control_type_id": 50000},
    {"automation_id": "x", "control_type_id": 0, "framework_id": "WPF"},
    {"automation_id": "x*", "control_type_id": 50000, "framework_id": "WPF"},
    {"automation_id": "x", "control_type_id": 50000, "framework_id": "WPF", "name": "\u4fdd?"},
    {"automation_id": "x", "control_type_id": 50000, "framework_id": "WPF", "ancestor_automation_id": "bars*"},
    {"automation_id": "x", "control_type_id": 50000, "framework_id": "WPF", "ancestor_control_type_id": 0},
    {"automation_id": "x", "control_type_id": 50000, "framework_id": "WPF", "ancestor_automation_id": ""},
    {"automation_id": "", "class_name": "x", "name": "y", "control_type_id": 50000,
     "framework_id": "WPF", "ancestors": [{"automation_id": "z"}]},
], ids=["empty-aid-no-class", "empty-aid-no-name", "no-framework", "zero-type", "aid-wildcard",
        "name-wildcard", "ancestor-id-wildcard", "ancestor-type-zero", "empty-ancestor-id",
        "legacy-nested-ancestors"])
def test_gateway_rejects_route_violations_before_the_runner(properties):
    runner = _NoCallRunner()
    gateway = WindowsUIAutomationGateway(runner)
    selector = _selector("show_model", properties, pattern="invoke")
    with pytest.raises(DesktopOperationError) as read:
        gateway.read(WINDOWS_ID, selector)
    assert read.value.code == "DESKTOP_PROFILE_INVALID"
    with pytest.raises(DesktopOperationError) as invoke:
        gateway.invoke(WINDOWS_ID, selector)
    assert invoke.value.code == "DESKTOP_PROFILE_INVALID"
    with pytest.raises(DesktopOperationError) as set_value:
        gateway.set_value(WINDOWS_ID, selector, "value")
    assert set_value.value.code == "DESKTOP_PROFILE_INVALID"
    assert runner.requests == []


@pytest.mark.parametrize("selector", [
    {"properties": FILE_MENU_64},
    {"selector_id": "", "properties": FILE_MENU_64},
    "show_model",
], ids=["no-selector-id", "empty-selector-id", "bare-string"])
def test_gateway_rejects_selectors_without_identity_before_the_runner(selector):
    runner = _NoCallRunner()
    gateway = WindowsUIAutomationGateway(runner)
    with pytest.raises(DesktopOperationError) as caught:
        gateway.read(WINDOWS_ID, selector)
    assert caught.value.code == "DESKTOP_PROFILE_INVALID"
    assert runner.requests == []


def test_gateway_identity_rejection_precedes_selector_rejection():
    from dataclasses import replace

    runner = _NoCallRunner()
    gateway = WindowsUIAutomationGateway(runner)
    with pytest.raises(DesktopOperationError) as caught:
        gateway.read(replace(WINDOWS_ID, login_id="uid:501"), {"selector_id": "label"})
    assert caught.value.code == "WINDOW_IDENTITY_REJECTED"
    assert runner.requests == []


def test_gateway_forwards_class_route_ancestor_and_root_window_selectors_verbatim():
    requests = []

    def runner(request, **_kwargs):
        requests.append(request)
        if request["action"] == "read":
            return {"selector_id": request["selector"]["selector_id"], "value": "\u6587\u4ef6"}
        if request["action"] == "invoke":
            return {"selector_id": request["selector"]["selector_id"], "invoked": True}
        raise AssertionError(request["action"])

    gateway = WindowsUIAutomationGateway(runner)
    assert gateway.read(WINDOWS_ID, _selector("show_model", FILE_MENU_64)) == "\u6587\u4ef6"
    gateway.invoke(WINDOWS_ID, _selector("show_model", FILE_MENU_64, pattern="invoke"))
    gateway.read(WINDOWS_ID, _selector("active_model_label", WINDOW_64))
    gateway.read(WINDOWS_ID, _selector("active_model_label", WINDOW_63))
    assert len(requests) == 4
    assert requests[0]["selector"]["properties"] == FILE_MENU_64
    assert requests[1]["selector"]["properties"] == FILE_MENU_64
    assert requests[2]["selector"]["properties"] == WINDOW_64
    assert requests[2]["selector"]["properties"]["automation_id"] == ""
    assert requests[3]["selector"]["properties"] == WINDOW_63
    for request in requests:
        assert request["hwnd"] == 0x4A and request["process_id"] == 42


def test_gateway_shell_and_save_validate_every_named_selector():
    source = b"// exact WPF route shell probe"
    digest = hashlib.sha256(source).hexdigest()

    def shell_selectors(broken: str):
        names = {"shell_input": "input", "shell_run": "run", "shell_output": "output", "shell_busy": "busy"}
        selectors = {name: _selector(name, {"automation_id": aid, "control_type_id": 50000,
                                            "framework_id": "WPF"}) for name, aid in names.items()}
        selectors[broken] = _selector(broken, {"automation_id": "", "control_type_id": 50000,
                                               "framework_id": "WPF"})
        return selectors

    def ok_shell(request, **_kwargs):
        return {"executed": True, "source_sha256": request["source_sha256"], "output": "ok",
                "busy_observed": True, "output_changed": True}

    for broken in ("shell_input", "shell_run", "shell_output", "shell_busy"):
        calls = []
        gateway = WindowsUIAutomationGateway(lambda request, **kw: calls.append(request) or ok_shell(request, **kw))
        with pytest.raises(DesktopOperationError) as caught:
            gateway.execute_shell(WINDOWS_ID, shell_selectors(broken), source, digest)
        assert caught.value.code == "DESKTOP_PROFILE_INVALID"
        assert calls == []

    save_names = ("save_copy", "save_path", "save_confirm")
    for broken in save_names:
        calls = []
        gateway = WindowsUIAutomationGateway(lambda request, **kw: calls.append(request) or
                                             {"save_dialog_confirmed": True, "destination": request["destination"]})
        selectors = {name: _selector(name, {"automation_id": name, "control_type_id": 50000,
                                            "framework_id": "WPF"}) for name in save_names}
        selectors[broken] = _selector(broken, {"automation_id": "", "class_name": "Edit",
                                               "control_type_id": 50000, "framework_id": "WPF"})
        with pytest.raises(DesktopOperationError) as caught:
            gateway.save_copy(WINDOWS_ID, selectors, "C:\\stage.mph")
        assert caught.value.code == "DESKTOP_PROFILE_INVALID"
        assert calls == []

    calls = []
    gateway = WindowsUIAutomationGateway(lambda request, **kw: calls.append(request) or
                                         {"save_dialog_confirmed": True, "destination": request["destination"]})
    selectors = {name: _selector(name, {"automation_id": name, "control_type_id": 50000,
                                        "framework_id": "WPF"}) for name in save_names}
    gateway.save_copy(WINDOWS_ID, selectors, "C:\\stage.mph")
    assert len(calls) == 1 and set(calls[0]["selectors"]) == set(save_names)


@pytest.fixture
def uia_host(monkeypatch):
    host = Mock(return_value=subprocess.CompletedProcess([], 0, b"{}", b""))
    monkeypatch.setattr(uia.subprocess, "run", host)
    monkeypatch.setattr(uia.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("PATH", "")
    return host


def test_transport_fixed_command_and_utf8_stdin(uia_host):
    value = '目录 🧪\\窗口名.mph\n"$value"'
    response = {"selector_id": "title", "value": value}
    uia_host.return_value.stdout = json.dumps(response, ensure_ascii=False).encode("utf-8")
    assert WindowsUIAutomationGateway().read(WINDOWS_ID, _selector("title", WINDOW_63)) == value
    request = {"action": "shell_execute", "source": value, "destination": value}
    assert uia._run_powershell(request) == response
    first, last = uia_host.call_args_list
    command = last.args[0]
    line = subprocess.list2cmdline(command)
    assert len(line.encode("utf-16-le")) // 2 + 1 <= 32767
    assert command == first.args[0] == [
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL,
    ]
    assert last.kwargs["shell"] is False and "窗口名" not in line
    assert last.kwargs["input"] == json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def test_transport_utf16_command_limit_includes_quotes_and_nul(uia_host, monkeypatch):
    root = "C:\\Windows 🧪"
    command = [root + r"\System32\WindowsPowerShell\v1.0\powershell.exe",
               "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL]
    units = len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 + 1
    root += "x" * (32767 - units)
    monkeypatch.setenv("SystemRoot", root)
    assert uia._run_powershell({}) == {}
    monkeypatch.setenv("SystemRoot", root + "x")
    with pytest.raises(DesktopOperationError) as caught:
        uia._run_powershell({})
    assert caught.value.code == "UIA_COMMAND_LIMIT" and not caught.value.side_effect_started
    uia_host.assert_called_once()


def test_transport_checked_invocations_do_not_emit_booleans():
    script = _POWERSHELL.splitlines()
    assert not any(line.strip().startswith("Invoke-Exact ") for line in script)
    checked = _POWERSHELL.split("function Invoke-Checked", 1)[1].split("\n}", 1)[0]
    assert "$confirmed = Invoke-Exact $element $selector" in checked
    assert "if ($confirmed -isnot [bool] -or -not $confirmed) { throw " in checked
    assert "return " not in checked
    assert [line.strip() for line in script if line.strip().startswith("Invoke-Checked ")] == [
        "Invoke-Checked $element $sel", "Invoke-Checked $runElement $runSel",
        "Invoke-Checked $saveCopy $r.selectors.save_copy", "Invoke-Checked $buttons[0] $r.selectors.save_confirm",
    ]
    assert "$selected = Invoke-Exact $element $sel" in _POWERSHELL


def test_transport_single_utf8_response():
    assert "$utf8 = [System.Text.UTF8Encoding]::new($false, $true)" in _POWERSHELL
    assert _POWERSHELL.count("ConvertTo-Json") == 1
    assert "$reply = $utf8.GetBytes((ConvertTo-Json -InputObject $result -Compress -Depth 8))" in _POWERSHELL
    assert "[Console]::OpenStandardOutput().Write($reply, 0, $reply.Length)" in _POWERSHELL


@pytest.mark.parametrize("output,code", [
    (b'True\r\n{"invoked":true,"selector_id":"button"}', "UIA_READBACK_UNKNOWN"),
    (b'{"invoked":true,"selector_id":"button"}\n{}', "UIA_READBACK_UNKNOWN"),
    (b'{"invoked":false,"selector_id":"button"}', "UIA_READBACK_UNKNOWN"),
    (b'{"invoked":true,"selector_id":"button","value":"\xff"}', "UIA_READBACK_UNKNOWN"),
    (subprocess.CompletedProcess([], 1, b"{}", b"UIA_ACTION_UNVERIFIED"), "UIA_ACTION_UNVERIFIED"),
    (subprocess.TimeoutExpired("powershell", 1), "UIA_TIMEOUT"),
    (OSError("pipe error"), "UIA_UNAVAILABLE"),
])
def test_transport_uncertain_result_never_retries(uia_host, output, code):
    if isinstance(output, Exception):
        uia_host.side_effect = output
    else:
        uia_host.return_value = subprocess.CompletedProcess([], 0, output, b"") if isinstance(output, bytes) else output
    with pytest.raises(DesktopOperationError) as caught:
        WindowsUIAutomationGateway().invoke(WINDOWS_ID, _selector("button", SAVE_63, pattern="invoke"))
    assert caught.value.code == code
    assert caught.value.side_effect_started is True and caught.value.safe_retry is False
    uia_host.assert_called_once()


def test_native_script_searches_the_subtree_with_exact_flat_matching():
    assert "[System.Windows.Automation.TreeScope]::Subtree" in _POWERSHELL
    assert "TreeScope]::Descendants" not in _POWERSHELL
    assert ("PropertyCondition]::new([System.Windows.Automation.AutomationElement]::AutomationIdProperty, "
            "[string]$p.automation_id)") in _POWERSHELL
    assert ("PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ClassNameProperty, "
            "[string]$p.class_name)") in _POWERSHELL
    assert "$p.PSObject.Properties.Name -contains 'class_name'" in _POWERSHELL
    assert "function Test-AncestorMatch" in _POWERSHELL
    assert "function Test-SameElement" in _POWERSHELL
    assert "$left.GetRuntimeId()" in _POWERSHELL
    assert "function Test-AncestorMatch($element, $p, $expectedPid, $root)" in _POWERSHELL
    # A candidate equal to the search root (the pinned Window itself) has no
    # qualifying ancestor; the walk evaluates the root as the last possible
    # ancestor and then stops, never matching anything above it.
    assert "Test-SameElement $element $root" in _POWERSHELL
    assert "$atRoot = Test-SameElement $current $root" in _POWERSHELL
    assert "if ($atRoot) { return $false }" in _POWERSHELL
    # The exact ProcessId is enforced on every walked element, the search
    # root included; there is no root exemption from the pinned-PID check.
    assert "if ($current.Current.ProcessId -ne [int]$expectedPid) { return $false }" in _POWERSHELL
    assert "-not $atRoot -and" not in _POWERSHELL
    # Missing, empty, or unreadable RuntimeId identity is $null and fails the
    # ancestor check closed, rather than reading as "different element" and
    # letting the walk continue above the search root.
    assert "return $null" in _POWERSHELL
    assert "$null -eq $leftId -or $null -eq $rightId -or $leftId.Length -eq 0 -or $rightId.Length -eq 0" in _POWERSHELL
    assert "} catch {" in _POWERSHELL
    assert "$null -eq $candidateAtRoot -or $candidateAtRoot" in _POWERSHELL
    assert "if ($null -eq $atRoot) { return $false }" in _POWERSHELL
    assert "'ancestor_automation_id'" in _POWERSHELL
    assert "'ancestor_control_type_id'" in _POWERSHELL
    assert "[System.Windows.Automation.TreeWalker]::RawViewWalker" in _POWERSHELL
    assert "for ($depth = 0; $depth -lt 24; $depth++)" in _POWERSHELL
    assert "$walker.GetParent($current)" in _POWERSHELL
    assert "$current.Current.ProcessId -ne [int]$expectedPid" in _POWERSHELL
    assert "-cne [string]$p.ancestor_automation_id" in _POWERSHELL
    assert "-ne [int]$p.ancestor_control_type_id" in _POWERSHELL
    assert "Test-AncestorMatch $item $p $expectedPid $root" in _POWERSHELL
    # Subtree makes the pinned root Window itself a candidate; the per-candidate
    # pinned-PID and ControlType filters plus cardinality stay in force.
    assert "$item.Current.ProcessId -ne [int]$expectedPid" in _POWERSHELL
    assert "$item.Current.ControlType.Id -ne [int]$p.control_type_id" in _POWERSHELL
    assert "$matches.Count -ne 1" in _POWERSHELL
    assert "'UIA_SELECTOR_CARDINALITY:'" in _POWERSHELL
    # No wildcard/substring/regex operator may enter selector matching; missing
    # selectors fail as zero exact matches.
    assert " -like " not in _POWERSHELL
    assert " -match " not in _POWERSHELL
    assert " -clike " not in _POWERSHELL
