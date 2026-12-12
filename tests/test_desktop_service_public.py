"""In-process public Desktop tools with the T45 software window and Worker."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from comsol_mcp._desktop_macos import MacOSDesktopAdapter
from comsol_mcp._desktop_platforms import versioned_native_profile
from test_t45_desktop_public_route_20261108 import _call, route


@pytest.mark.parametrize("trusted", [True, False])
def test_public_status_distinguishes_missing_profile_and_macos_permissions(route, trusted):
    harness, tools = route
    gateway = SimpleNamespace(permissions=lambda: {
        "accessibility_trusted": trusted, "screen_capture_allowed": False,
    })
    harness.daemon.desktop.adapter = MacOSDesktopAdapter(
        profile_path="", gateway=gateway, identity_observer=harness.adapter,
    )
    data = _call(tools, "desktop_status", project_id="p").structuredContent["data"]
    assert data["status"] == ("UNSUPPORTED_CONTROL" if trusted else "BLOCKED_PERMISSION")
    assert data["windows"][0]["window_ref"] is None
    gaps = data["adapter"]["operation_gaps"]
    assert gaps["desktop.capture"].startswith("BLOCKED_PERMISSION")
    for name in ("desktop.bind", "desktop.show_model", "desktop.select_node", "desktop.capture"):
        assert "selector profile" in gaps[name] and "UNAVAILABLE" in gaps[name]
        assert ("Accessibility" in gaps[name]) is (not trusted)
        assert ("Screen Recording" in gaps[name]) is (name == "desktop.capture")
    assert not harness.worker.trace


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_public_window_ref_does_not_certify_controls_or_mask_capture_denial(route, platform):
    harness, tools = route
    status = {**versioned_native_profile(platform), "platform": platform,
              "selector_profile": "INSTALLED_REQUIRES_EXACT_HOST_MATCH",
              "permission_status": "AVAILABLE", "control_status": "AVAILABLE", "metadata_status": "AVAILABLE"}
    if platform == "macos":
        status.update(accessibility_trusted=True, screen_capture_allowed=False)
    harness.adapter.status = lambda runtime_id=None: status
    data = _call(tools, "desktop_status", project_id="p").structuredContent["data"]
    assert data["status"] == "AVAILABLE" and data["windows"][0]["window_ref"]
    assert data["windows"][0]["model_binding"] == "UNKNOWN"
    assert data["adapter"]["native_evidence"] == "NOT_RUN"
    gaps = data["adapter"]["operation_gaps"]
    assert "model_ref" in gaps["desktop.bind"]
    assert "show_model" in gaps["desktop.show_model"]
    assert "NodePath" in gaps["desktop.select_node"]
    assert gaps["desktop.select_node"].startswith("UNVERIFIED")
    assert gaps["desktop.capture"].startswith("BLOCKED_PERMISSION" if platform == "macos" else "UNVERIFIED")
    assert ("Screen Recording" in gaps["desktop.capture"]) is (platform == "macos")
    assert "PROJECT_WRITE" in gaps["desktop.capture"]
    assert gaps["desktop.action"] == status["operation_gaps"]["desktop.action"]
    assert not harness.worker.trace


def test_public_status_reports_when_no_window_matches_the_installed_profile(route):
    harness, tools = route
    harness.adapter.status = lambda runtime_id=None: {
        **versioned_native_profile("windows"), "platform": "windows",
        "selector_profile": "INSTALLED_REQUIRES_EXACT_HOST_MATCH",
        "permission_status": "AVAILABLE", "control_status": "AVAILABLE", "metadata_status": "AVAILABLE",
    }
    window = harness.adapter.windows["WINDOW:1"]
    harness.adapter.windows["WINDOW:1"] = replace(window, control_status="UNSUPPORTED_CONTROL")
    data = _call(tools, "desktop_status", project_id="p").structuredContent["data"]
    assert data["windows"][0]["window_ref"] is None
    assert data["status"] == "UNSUPPORTED_CONTROL"
    assert "selector profile" in data["adapter"]["operation_gaps"]["desktop.bind"]


def test_public_denial_explains_identity_prerequisites_before_claim(route):
    harness, tools = route
    for name, arguments, hint in (
        ("desktop_bind", {"model_ref": "untyped"}, "model_ref"),
        ("desktop_show_model", {"model_ref": "untyped"}, "model_ref"),
        ("desktop_select_node", {"path": {"segments": [{"accessor": "geometry"}]}}, "desktop.bind"),
        ("desktop_capture", {"region": "window"}, "desktop.bind"),
    ):
        result = _call(tools, name, project_id="p", window_ref=harness.window,
                       idempotency_key=name, **arguments)
        error = result.structuredContent["error"]
        assert result.isError and error["code"] == "PERMISSION_REQUIRED"
        assert "HOST_CONTROL" in error["message"] and hint in error["message"]
    assert harness.daemon.store.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0
    assert not harness.worker.trace


def test_public_show_rechecks_profile_before_handing_off_to_worker(route):
    harness, tools = route
    ref = harness.service.ledger.bind_model("fixture", ownership="mcp_owned", fingerprint="b" * 64)
    harness.backend.model_project_binding = lambda _: {"attribution": "PROJECT_BOUND", "project_id": "p"}
    harness.adapter.status = lambda runtime_id=None: {
        **versioned_native_profile("windows"), "platform": "windows", "selector_profile": "UNTRUSTED",
        "permission_status": "AVAILABLE", "control_status": "UNSUPPORTED_CONTROL", "metadata_status": "AVAILABLE",
    }
    result = _call(tools, "desktop_show_model", project_id="p", window_ref=harness.window,
                   model_ref=json.dumps(ref.as_dict()), idempotency_key="show")
    payload = result.structuredContent
    assert result.isError and payload["execution"]["status"] == "FAILED"
    assert payload["error"]["code"] == "UNSUPPORTED_CONTROL"
    assert "UNTRUSTED" in payload["error"]["message"]
    assert not harness.worker.trace and not harness.adapter.show_model_calls
