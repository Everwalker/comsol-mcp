"""Offline constructor coverage: no native function is ever executed here."""
import ctypes
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from comsol_mcp import _windows_bootstrap_admission_channel as admission
from comsol_mcp import _windows_bootstrap_receipt_channel as receipt_channel
from comsol_mcp import _windows_bootstrap_receipt_store as receipt_store
from comsol_mcp import _windows_loopback_exemption as loopback
from comsol_mcp import _windows_t037_broker as scm
from comsol_mcp import _windows_t037_native as policy
from comsol_mcp import _windows_t037_privileged_broker as broker
from comsol_mcp import _windows_t037_wfp as wfp


class NativeFunction:
    def __call__(self, *args):
        raise AssertionError("a constructor must not execute a native function")


class NativeLibrary:
    def __init__(self, exports=None):
        self.exports = exports
        self.functions = {}

    def __getattr__(self, name):
        if self.exports is not None and name not in self.exports:
            raise AttributeError(name)
        return self.functions.setdefault(name, NativeFunction())


@pytest.fixture
def libraries(monkeypatch):
    loaded = {}

    def load(name, **kwargs):
        assert kwargs.get("use_last_error") is True
        return loaded.setdefault(name, NativeLibrary())

    monkeypatch.setattr(ctypes, "WinDLL", load, raising=False)
    return loaded


def test_broker_real_constructor_binds_all_exports_and_signatures(monkeypatch, libraries):
    monkeypatch.setattr(broker, "os", SimpleNamespace(name="nt"))
    # Only the pinned real export names exist; aliases must be resolved correctly.
    for dll in ("kernel32", "advapi32"):
        libraries[dll] = NativeLibrary({export for source, _, export in broker.NATIVE_EXPORTS
                                        if source == dll})
    configure = Mock(wraps=broker.configure_broker_native_signatures)
    monkeypatch.setattr(broker, "configure_broker_native_signatures", configure)
    api = broker.CtypesBrokerIdentityApi()
    assert api._kernel is libraries["kernel32"]
    assert set(api._fn) == set(broker.NATIVE_SIGNATURE_NAMES)
    for dll, key, export in broker.NATIVE_EXPORTS:
        assert api._fn[key] is libraries[dll].functions[export]
        assert api._fn[key].argtypes is not None
        assert api._fn[key].restype is not None
    assert api._fn["GetFileSize"] is libraries["kernel32"].functions["GetFileSizeEx"]
    configure.assert_called_once_with(api._fn)


@pytest.mark.parametrize("dll,export", sorted({(dll, export) for dll, _, export in broker.NATIVE_EXPORTS}))
def test_broker_real_constructor_refuses_each_missing_export(monkeypatch, libraries, dll, export):
    monkeypatch.setattr(broker, "os", SimpleNamespace(name="nt"))
    for name in ("kernel32", "advapi32"):
        exports = {item for source, _, item in broker.NATIVE_EXPORTS if source == name}
        if name == dll:
            exports.remove(export)
        libraries[name] = NativeLibrary(exports)
    with pytest.raises(AttributeError, match=export):
        broker.CtypesBrokerIdentityApi()


def test_broker_table_checks_dlls_and_conflicting_duplicate_keys(monkeypatch):
    with pytest.raises(ValueError, match="advapi32"):
        broker._native_table({"kernel32": NativeLibrary()})
    libraries = {name: NativeLibrary() for name in ("kernel32", "advapi32")}
    row = broker.NATIVE_EXPORTS[0]
    monkeypatch.setattr(broker, "NATIVE_EXPORTS", (row, row))
    assert broker._native_table(libraries)[row[1]] is libraries[row[0]].functions[row[2]]
    monkeypatch.setattr(broker, "NATIVE_EXPORTS", (row, ("advapi32", row[1], row[2])))
    with pytest.raises(ValueError, match="conflicting native export"):
        broker._native_table(libraries)
    assert not libraries["kernel32"].functions or set(libraries["kernel32"].functions) == {row[2]}
    assert not libraries["advapi32"].functions


@pytest.mark.parametrize("module,constructor,expected", [
    (admission, admission.default_channel_native_table, {"kernel32", "advapi32"}),
    (receipt_channel, receipt_channel.WindowsReceiptChannelNative, {"kernel32", "advapi32"}),
    (scm, scm.CtypesWindowsScmApi, {"kernel32", "advapi32"}),
    (wfp, wfp.CtypesWindowsWfpMutationApi, {"kernel32", "advapi32", "fwpuclnt"}),
    (loopback, loopback.FirewallapiLoopbackApi, {"Firewallapi.dll", "advapi32.dll"}),
    (receipt_store, receipt_store.WindowsNativeReceiptStoreIO, {"kernel32", "advapi32", "ntdll"}),
])
def test_other_windows_native_constructors(monkeypatch, libraries, module, constructor, expected):
    if hasattr(module, "os"):
        monkeypatch.setattr(module, "os", SimpleNamespace(name="nt"))
    if module is receipt_store:
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    if module is wfp:
        monkeypatch.setattr(policy, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(policy, "sys", SimpleNamespace(platform="win32"))
    result = constructor()
    assert result is not None
    assert set(libraries) == expected
    for library in libraries.values():
        assert library.functions
        for fn in library.functions.values():
            assert fn.argtypes is not None
            # Some APIs legitimately return void (restype=None).
            assert "restype" in vars(fn)
