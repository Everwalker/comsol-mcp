"""Private temporary directory creation and platform mode regressions."""
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from comsol_mcp import _platform_win_fs as fs


class ReportedOs:
    def __init__(self, name):
        self.name = name

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.mark.parametrize(('platform', 'mode'), [('nt', 0o750), ('posix', 0o700)])
def test_private_mkdtemp_uses_platform_mode(tmp_path, monkeypatch, platform, mode):
    monkeypatch.setattr(fs, 'os', ReportedOs(platform))
    observed = []
    mkdir = os.mkdir
    def record(path, requested_mode=0o777, **kwargs):
        observed.append(requested_mode)
        return mkdir(path, requested_mode, **kwargs)
    monkeypatch.setattr(os, 'mkdir', record)
    directory = Path(fs.private_mkdtemp(prefix='test-', dir=tmp_path))
    assert directory.parent == tmp_path and directory.name.startswith('test-')
    assert observed == [mode]
    assert directory.is_dir()
    if platform == 'posix':
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_private_mkdtemp_collision_and_default_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(fs.tempfile, 'gettempdir', lambda: str(tmp_path))
    values = iter(['a' * 12, 'b' * 12])
    monkeypatch.setattr(fs.secrets, 'token_hex', lambda n: next(values))
    existing = tmp_path / ('tmp' + 'a' * 12)
    existing.mkdir()
    created = Path(fs.private_mkdtemp())
    assert existing.is_dir()
    assert created == tmp_path / ('tmp' + 'b' * 12)
    assert created.is_dir()


def test_private_mkdtemp_collision_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(fs.secrets, 'token_hex', lambda n: 'a' * 12)
    (tmp_path / ('tmp' + 'a' * 12)).mkdir()
    with pytest.raises(FileExistsError, match='unique'):
        fs.private_mkdtemp(dir=tmp_path)


@pytest.mark.parametrize('kind', ['model', 'desktop'])
def test_windows_save_staging_inherits_then_verifies_acl(tmp_path, monkeypatch, kind):
    from comsol_mcp import _desktop_service, _g3_managed_models, _host_scoped_provider

    project = tmp_path / 'project'
    project.mkdir()
    monkeypatch.setattr(fs, 'os', ReportedOs('nt'))
    monkeypatch.setattr(fs.tempfile, 'gettempdir', lambda: str(tmp_path))
    events = []
    mkdir = os.mkdir

    def record(path, mode=0o777, **kwargs):
        events.append(('mkdir', Path(path), mode))
        return mkdir(path, mode, **kwargs)

    def verify(path, *, directory, expected_identity=None):
        assert directory and path.is_dir() and not list(path.iterdir())
        events.append(('verify', path, expected_identity))
        return {'identity': {'file_id': 42},
                'security_semantics': 'windows-read-control-owner-dacl-persistent-acls'}

    monkeypatch.setattr(os, 'mkdir', record)
    monkeypatch.setattr(_host_scoped_provider, 'verify_private_path_security', verify)
    if kind == 'model':
        stage, identity = _g3_managed_models._private_model_staging(
            {'project_root': project}, 'model-save-')
    else:
        stage, identity = _desktop_service._create_private_save_copy_stage(
            SimpleNamespace(operation_id='save'))
    assert identity == {'file_id': 42}
    assert stage.parent == tmp_path.resolve()
    assert events == [('mkdir', stage, 0o750), ('verify', stage, None)]
