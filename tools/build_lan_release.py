"""Offline 0.4.0 build. Use CPython 3.12 + setuptools 80.9.0 for repeatability.

Place both original v0.2.0 offline archives in --base-dir. No network or
COMSOL required. Use a new or empty output directory for each candidate.
"""
import argparse
import hashlib
import os
from io import BytesIO
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
BASES = {
    "macos-arm64": "1fa021fb02afbae7e376a51ea1fc97d87dc154d6412c6c4f15dec1bee0c285d2",
    "win-amd64": "7eb5e2bbdb343448c5b6f85bd36996f471b3c2b4bba9b4cc52a0fe3cab633b20",
}
WHEEL = "comsol_mcp-0.4.0-py3-none-any.whl"
LOCK = "locks/requirements.lock"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def build_wheel(root, stage):
    project = tomllib.loads((root / "pyproject.toml").read_text())
    if project["project"]["version"] != "0.4.0":
        raise ValueError("expected pyproject version 0.4.0")
    patterns = project["tool"]["setuptools"]["package-data"]["comsol_mcp"]
    sources = {}
    for pattern in ["**/*.py", *patterns]:
        for path in (root / "comsol_mcp").glob(pattern):
            rel = path.relative_to(root)
            if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
                continue
            if path.resolve() != path:
                raise ValueError(f"linked source: {rel}")
            sources[rel.as_posix()] = path.read_bytes()
    for name, data in sources.items():
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for name in ("README.md", "LICENSE", "pyproject.toml"):
        shutil.copyfile(root / name, stage / name)
    subprocess.run(
        [sys.executable, "-IB", "-c", "from setuptools.build_meta import build_wheel; build_wheel('dist')"],
        cwd=stage, check=True, env=dict(os.environ, SOURCE_DATE_EPOCH="946684800"),
    )
    wheel = stage / "dist" / WHEEL
    with ZipFile(wheel) as archive:
        actual = {n: archive.read(n) for n in archive.namelist() if n.startswith("comsol_mcp/")}
        if actual != sources:
            raise ValueError("wheel package differs from staged Python, data or Java files")
    return wheel.read_bytes()


def dependencies(base, expected):
    if digest(base) != expected:
        raise ValueError("v0.2.0 archive SHA256 mismatch")
    with ZipFile(BytesIO(base)) as archive:
        lock = archive.read(LOCK).decode().split("# Locally built application wheel")[0].rstrip()
        wheels = {n: archive.read(n) for n in archive.namelist()
                  if n.startswith("wheelhouse/") and n.endswith(".whl")
                  and not n.startswith("wheelhouse/comsol_mcp-")}
    if sorted(map(digest, wheels.values())) != sorted(re.findall(r"--hash=sha256:([a-f0-9]{64})", lock)):
        raise ValueError("dependency wheels differ from requirements.lock")
    return wheels, lock


def build(root, base_dir, output):
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("use an empty output directory")
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        stage = Path(tmp).resolve()
        wheel = build_wheel(root, stage)
        common = {"wheelhouse/" + WHEEL: wheel, "LICENSE": (root / "LICENSE").read_bytes()}
        for pattern in ("docs/lan.md", "docs/lan.en.md", "docs/v0.4.0-validation.md",
                        "examples/codex_config.macos.toml", "examples/lan/**/*"):
            for path in root.glob(pattern):
                rel = path.relative_to(root)
                if not path.is_file() or any(p.startswith(".") or p == "__pycache__" for p in rel.parts):
                    continue
                if path.resolve() != path or path.suffix.lower() not in {
                    ".md", ".example", ".template", ".json", ".toml", ".yaml", ".yml", ".ps1", ".sh", ".py", ".txt"
                }:
                    raise ValueError(f"review LAN example before packaging: {rel}")
                common[rel.as_posix()] = path.read_bytes()
        sums = {WHEEL: digest(wheel)}
        for platform, expected in BASES.items():
            base = base_dir / f"comsol-mcp-v0.2.0-{platform}-offline.zip"
            files, lock = dependencies(base.read_bytes(), expected)
            files.update(common)
            files[LOCK] = f"{lock}\ncomsol-mcp==0.4.0 --hash=sha256:{sums[WHEEL]}\n".encode()
            setup = (
                "Windows workstation or LAN host: use examples/lan/install.ps1.\n"
                "Configure Codex or Hermes from examples/lan/windows/.\n"
                "It creates the venv, lan.json and per-version project/runtime directories.\n"
                "Pass -Comsol2027 with the actual installation root for v2027.\n"
                if platform == "win-amd64" else
                "Mac: use examples/lan/ for SSH or examples/codex_config.macos.toml for local 6.4.\n"
                "Create a fresh Python 3.12 virtual environment.\n"
                "From the extracted bundle root, with that environment active, run:\n"
                "python -m pip install --no-index --only-binary=:all: --find-links wheelhouse "
                "--require-hashes -r locks/requirements.lock\npython -m pip check\n"
            )
            files["README_OFFLINE_INSTALL.txt"] = (
                f"COMSOL MCP 0.4.0 | {platform} | CPython 3.12\n"
                "Verify the archive SHA256 before extracting.\n"
                "Setup, first run and rollback: docs/lan.en.md (English) or docs/lan.md (Chinese).\n"
                f"{setup}"
                f"Dependency source: {base.name} SHA256 {expected}\n"
            ).encode()
            name = f"comsol-mcp-v0.4.0-{platform}-offline.zip"
            with ZipFile(stage / name, "w") as archive:
                for member, data in sorted(files.items()):
                    archive.writestr(ZipInfo(member), data)
            sums[name] = digest((stage / name).read_bytes())
        (output / WHEEL).write_bytes(wheel)
        for name in sums:
            if name != WHEEL:
                (stage / name).rename(output / name)
        (output / "SHA256SUMS.txt").write_bytes(
            "".join(f"{value}  {name}\n" for name, value in sums.items()).encode()
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    build(ROOT, args.base_dir, args.output_dir)
