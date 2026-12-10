"""Owner lifecycle for image-ancestor pins: order, retention, and unwind.

These tests use the FakeGuiGateway pin lifecycle (mirrors of the real
gateway's exact call shapes) to prove that every image ancestor is pinned
before the digest is bound and before any OS object is created, that pins
survive the effect and are closed exactly once only on a proven release or a
determinate refusal, and that ambiguous native states are HELD with their
original handles retained and never replayed.  This is the software boundary
only; native Windows pinning acceptance stays NOT_RUN.
"""
from __future__ import annotations

import pytest

from comsol_mcp._desktop_service import DesktopOperationError
from comsol_mcp._desktop_windows_launch import DesktopNativeCallUnknown
from tests.test_desktop_windows_launch import FakeGuiGateway, _owner, _policy


def test_ancestors_are_pinned_before_the_digest_and_the_leaf_is_relative(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-pins", "operation_id": "op-pin-order"}, lambda: None)
    names = gateway.names
    assert "open_image" not in names  # no full-path image open remains in the flow
    assert (names.index("open_image_ancestor_pins") < names.index("open_image_relative_to_pin")
            < names.index("image_sha256_from_handle") < names.index("create_process"))
    assert owner.state()["image_ancestor_pins_retained"] is True
    # Both the pinned leaf and the post-create probe bind the deepest pin.
    relative = [fields for name, fields in gateway.calls
                if name == "open_image_relative_to_pin"]
    assert len(relative) == 2
    assert relative[0]["parent"] == relative[1]["parent"]
    assert relative[0]["leaf"] == relative[1]["leaf"]


def test_release_closes_each_image_ancestor_pin_exactly_once(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-pins", "operation_id": "op-pin-release"}, lambda: None)
    pin_count = len(gateway._pin_paths)
    assert pin_count >= 2
    receipt = owner.release({"project_id": "project-pins", "operation_id": "op-pin-release-end"},
                            lambda: None)
    assert receipt["handles_closed"].count("image_ancestor_pins") == 1
    assert gateway.closed.count("image_ancestor_pin") == pin_count
    assert owner.state()["image_ancestor_pins_retained"] is False
    assert gateway.open_handles.isdisjoint(set(gateway._pin_paths))


def test_held_launch_retains_the_pins_without_retry(tmp_path):
    gateway = FakeGuiGateway(child_identity_mismatch=True)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-pins", "operation_id": "op-pin-held"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    state = owner.state()
    assert state["phase"] == "HELD" and state["image_ancestor_pins_retained"] is True
    assert "image_ancestor_pin" not in gateway.closed
    assert len(gateway.open_handles & set(gateway._pin_paths)) == len(gateway._pin_paths)


def test_deterministic_pin_failure_refuses_before_any_os_object(tmp_path):
    gateway = FakeGuiGateway(pin_error=OSError("ancestor is a junction"))
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-pins", "operation_id": "op-pin-junction"},
                     lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_IMAGE_PIN_UNAVAILABLE"
    assert raised.value.safe_retry is True
    for forbidden in ("create_desktop", "create_kill_on_close_job", "create_process"):
        assert forbidden not in gateway.names
    assert owner.state()["phase"] == "IDLE"


def test_ambiguous_pin_output_is_held_and_retained(tmp_path):
    gateway = FakeGuiGateway(pin_error=DesktopNativeCallUnknown(
        "NtCreateFile pin open returned a handle with an error status",
        handle=0x777, allocations=(("image_ancestor_pin", 0x776),)))
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-pins", "operation_id": "op-pin-ambiguous"},
                     lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    assert owner._image_ancestor_pins.handles == [0x777, 0x776]
    assert owner.state()["image_ancestor_pins_retained"] is True
    assert gateway.create_process_calls == []
    assert gateway.closed == []


def test_pins_spanning_two_volumes_refuse_before_any_os_object(tmp_path):
    gateway = FakeGuiGateway(pin_volume_mismatch=True)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-pins", "operation_id": "op-pin-volume"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_IMAGE_PIN_UNAVAILABLE"
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "IDLE"
    assert gateway.closed.count("image_ancestor_pin") == len(gateway._pin_paths)


def test_leaf_open_refusal_unwinds_every_prior_pin(tmp_path):
    gateway = FakeGuiGateway(relative_open_error=OSError("reparse leaf refused"))
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-pins", "operation_id": "op-leaf-refused"},
                     lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_IMAGE_UNREADABLE"
    assert raised.value.safe_retry is True
    assert owner.state()["phase"] == "IDLE"
    assert gateway.closed.count("image_ancestor_pin") == len(gateway._pin_paths)
    assert "open_image_relative_to_pin" in gateway.names


def test_unconfirmed_pin_close_on_a_determinate_refusal_holds_originals(tmp_path):
    gateway = FakeGuiGateway(pin_close_error=True)
    owner = _owner(gateway, _policy(tmp_path, expected_image_sha256="b" * 64))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-pins", "operation_id": "op-pin-close-unknown"},
                     lambda: None)
    # The digest refusal is determinate, but an unconfirmed pin close is not:
    # the owner holds the remaining pins and is never retried.
    assert owner.state()["phase"] == "HELD"
    assert owner.state()["image_ancestor_pins_retained"] is True
    assert gateway.closed.count("image_ancestor_pin_unconfirmed") == 1
    with pytest.raises(DesktopOperationError) as replay:
        owner.launch({"project_id": "project-pins", "operation_id": "op-pin-close-replay"},
                     lambda: None)
    assert replay.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
