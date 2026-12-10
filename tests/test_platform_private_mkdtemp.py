"""Private temporary directory creation and platform mode regressions."""
import os
from pathlib import Path
import stat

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
