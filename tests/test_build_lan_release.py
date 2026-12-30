from io import BytesIO
from zipfile import ZipFile

import pytest

from tools import build_lan_release as release


def original(payload=b"dependency"):
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("wheelhouse/dep.whl", payload)
        archive.writestr("wheelhouse/comsol_mcp-0.2.0-py3-none-any.whl", b"old")
        archive.writestr("evidence/receipt.json", b"old")
        archive.writestr(release.LOCK, (
            f"dep==1 --hash=sha256:{release.digest(b'dependency')}\n"
            "# Locally built application wheel, pinned by the bundle manifest.\n"
            "comsol-mcp==0.2.0\n"
        ))
    return data.getvalue()


def test_reject_untrusted_base_and_wrong_dependency():
    with pytest.raises(ValueError, match="SHA256"):
        release.dependencies(original(), "wrong")
    corrupt = original(b"wrong")
    with pytest.raises(ValueError, match="requirements.lock"):
        release.dependencies(corrupt, release.digest(corrupt))


@pytest.mark.parametrize("include_docs", [True, False])
def test_rebuild(tmp_path, monkeypatch, include_docs):
    base = original()
    for platform in release.BASES:
        monkeypatch.setitem(release.BASES, platform, release.digest(base))
        (tmp_path / f"comsol-mcp-v0.2.0-{platform}-offline.zip").write_bytes(base)
    monkeypatch.setattr(release, "build_wheel", lambda root, stage: b"new")
    (tmp_path / "LICENSE").write_bytes(b"license")
    extras = {"docs/lan.md", "docs/lan.en.md", "docs/v0.4.0-validation.md",
              "examples/codex_config.macos.toml", "examples/lan/client.json.example",
              "examples/lan/windows/hermes.json", "examples/lan/windows/codex.toml"}
    if include_docs:
        for name in extras:
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"example")
    results = []
    for run in ("first", "second"):
        out = tmp_path / run
        release.build(tmp_path, tmp_path, out)
        results.append((out / "SHA256SUMS.txt").read_bytes())
        assert len(results[-1].splitlines()) == 3
        for line in results[-1].decode().splitlines():
            checksum, name = line.split()
            assert checksum == release.digest((out / name).read_bytes())
        assert len(list(out.glob("*.zip"))) == 2
        for bundle in out.glob("*.zip"):
            with ZipFile(bundle) as archive:
                expected = {"LICENSE", "README_OFFLINE_INSTALL.txt", release.LOCK,
                            "wheelhouse/dep.whl", "wheelhouse/" + release.WHEEL}
                assert set(archive.namelist()) == expected | (extras if include_docs else set())
                assert archive.read("wheelhouse/" + release.WHEEL) == b"new"
                lock = archive.read(release.LOCK).decode()
                guide = archive.read("README_OFFLINE_INSTALL.txt").decode()
                assert "docs/lan.md" in guide and "docs/lan.en.md" in guide
                if "win-amd64" in bundle.name:
                    assert "install.ps1" in guide and "-Comsol2027" in guide
                else:
                    assert "pip install --no-index" in guide
                assert "0.2.0" not in lock
                assert f"comsol-mcp==0.4.0 --hash=sha256:{release.digest(b'new')}" in lock
    assert results[0] == results[1]


def test_wrong_version(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.2.0"')
    with pytest.raises(ValueError, match="0.4.0"):
        release.build_wheel(tmp_path, tmp_path)
