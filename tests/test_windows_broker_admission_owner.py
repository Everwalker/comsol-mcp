"""The broker must use the independently pinned original installer identity."""
from types import SimpleNamespace

import pytest

from comsol_mcp import _windows_service_admission as admission
from comsol_mcp import _windows_t037_privileged_broker as broker


def publication():
    return {"installer_pid": 412,
            "installer_birth_filetime_hex": "01e0000000000000",
            "installer_image_path": r"C:\Protected\python.exe",
            "installer_image_sha256": "1" * 64,
            "installer_image_security_sha256": "2" * 64}


def test_broker_startup_uses_pinned_original_owner_instance(monkeypatch):
    seen = {}

    class Consumer:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def start(self):
            seen["started"] = True

    monkeypatch.setattr(admission, "WindowsServiceStartupAdmission", Consumer)
    api = SimpleNamespace(command_line=lambda: "python " + admission.BARRIER_FLAG)
    identity = SimpleNamespace(service_name="Broker", service_sid="S-1-5-80-123")
    server = SimpleNamespace(bind_startup_admission=lambda obj: seen.update(bound=obj))
    backend = SimpleNamespace(require_birth_admission_barrier=lambda: seen.update(required=True))
    instance = broker._startup_admission_for_broker(
        api, identity=identity, server=server, backend=backend, native=object(),
        owner_publication=publication())
    assert seen["owner_pin"] == admission.owner_pin_from_receipt_channel(publication())
    assert seen["bound"] is instance and seen["started"] and seen["required"]


def test_broker_barrier_refuses_missing_original_owner_pin():
    api = SimpleNamespace(command_line=lambda: "python " + admission.BARRIER_FLAG)
    identity = SimpleNamespace(service_name="Broker", service_sid="S-1-5-80-123")
    with pytest.raises(admission.ServiceAdmissionRefused):
        broker._startup_admission_for_broker(
            api, identity=identity, server=object(), backend=object(), native=object(),
            owner_publication=None)
