#!/usr/bin/env python3
"""
Builds a complete, self-contained offline Windows x64 deployment zip containing:
  1. Application code, configs, scenarios, web UI, tests, and launcher/installer scripts
  2. runtime/python/ — official Python 3.12.10 Windows x64 Embeddable with all required
     Python packages pre-extracted into Lib/site-packages (zero-install, zero-internet)
  3. wheelhouse/ — offline .whl packages for Python 3.11, 3.12, and 3.13 (win_amd64)
     plus requirements-offline.txt for offline .venv installations

Usage:
    python build_offline_bundle.py
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

PYTHON_EMBED_VERSION = "3.12.10"
PYTHON_EMBED_URL = f"https://www.python.org/ftp/python/{PYTHON_EMBED_VERSION}/python-{PYTHON_EMBED_VERSION}-embed-amd64.zip"

APP_FILES = [
    "config.json",
    "config.demo.json",
    "server.py",
    "scenario_runner.py",
    "test_client.py",
    "start_server.bat",
    "start_multi_servers.bat",
    "install_offline.bat",
    "requirements.txt",
    "requirements-offline.txt",
    "README.md",
    "OFFLINE_INSTALL.md",
]

APP_DIRS = [
    "config",
    "scenarios",
    "simulator",
    "web",
    "tests",
]

IGNORE_NAMES = {"__pycache__", ".pytest_cache", ".DS_Store"}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".tmp"}

# Exact runtime wheels pre-extracted into bundled Python 3.12 site-packages
PTH_CONTENT = "python312.zip\r\n.\r\nLib\\site-packages\r\n..\\..\r\nimport site\r\n"


def to_crlf(path: Path) -> None:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n")
    path.write_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_embed_python(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    embed_zip = cache_dir / f"python-{PYTHON_EMBED_VERSION}-embed-amd64.zip"
    if not embed_zip.exists():
        print(f"[INFO] Downloading {PYTHON_EMBED_URL} ...")
        urllib.request.urlretrieve(PYTHON_EMBED_URL, embed_zip)
    else:
        print(f"[INFO] Using cached {embed_zip.name}")
    return embed_zip


def ensure_wheelhouse(wheel_dir: Path, req_file: Path, pip_exe: str) -> None:
    wheel_dir.mkdir(parents=True, exist_ok=True)
    existing = list(wheel_dir.glob("*.whl"))
    if existing:
        print(f"[INFO] Using {len(existing)} cached wheels in {wheel_dir}")
        return
    print("[INFO] Downloading win_amd64 wheels for Python 3.12...")
    subprocess.run(
        [
            pip_exe, "download", "-r", str(req_file),
            "--dest", str(wheel_dir),
            "--platform", "win_amd64",
            "--python-version", "3.12",
            "--only-binary=:all:",
        ],
        check=True,
    )
    for py_ver in ("3.11", "3.13"):
        print(f"[INFO] Downloading win_amd64 binary cffi wheel for Python {py_ver}...")
        subprocess.run(
            [
                pip_exe, "download", "cffi==2.1.1",
                "--dest", str(wheel_dir),
                "--platform", "win_amd64",
                "--python-version", py_ver,
                "--only-binary=:all:",
                "--no-deps",
            ],
            check=True,
        )


def copy_app_tree(repo_root: Path, stage_dir: Path) -> None:
    for rel in APP_FILES:
        src = repo_root / rel
        if not src.exists():
            raise FileNotFoundError(f"Required file missing: {src}")
        dst = stage_dir / rel
        shutil.copy2(src, dst)
        if dst.suffix.lower() == ".bat":
            to_crlf(dst)

    for rel_dir in APP_DIRS:
        src_dir = repo_root / rel_dir
        if not src_dir.exists():
            raise FileNotFoundError(f"Required directory missing: {src_dir}")
        for item in src_dir.rglob("*"):
            if item.is_dir():
                continue
            if any(part in IGNORE_NAMES for part in item.parts):
                continue
            if item.suffix in IGNORE_SUFFIXES:
                continue
            dst = stage_dir / item.relative_to(repo_root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dst)

    (stage_dir / "logs").mkdir(parents=True, exist_ok=True)


def install_embed_and_site_packages(embed_zip: Path, wheel_dir: Path, stage_dir: Path) -> list[str]:
    py_dir = stage_dir / "runtime" / "python"
    site_dir = py_dir / "Lib" / "site-packages"
    site_dir.mkdir(parents=True, exist_ok=True)

    print(f"[INFO] Extracting Python {PYTHON_EMBED_VERSION} embeddable into runtime/python/ ...")
    with zipfile.ZipFile(embed_zip) as zf:
        zf.extractall(py_dir)

    pth_file = py_dir / "python312._pth"
    pth_file.write_bytes(PTH_CONTENT.encode("utf-8"))

    # Copy all wheels to wheelhouse/, and extract cp312-compatible wheels into site-packages/
    wh_dst = stage_dir / "wheelhouse"
    wh_dst.mkdir(parents=True, exist_ok=True)

    installed_wheels: list[str] = []
    for whl in sorted(wheel_dir.glob("*.whl")):
        shutil.copy2(whl, wh_dst / whl.name)
        name = whl.name
        # Skip non-3.12 cffi wheels during site-packages extraction (still kept in wheelhouse/)
        if name.startswith("cffi-") and "-cp312-" not in name:
            continue
        with zipfile.ZipFile(whl) as zf:
            for member in zf.namelist():
                if ".data/" in member:
                    raise RuntimeError(f"Wheel {name} contains .data/ entry requiring pip: {member}")
            zf.extractall(site_dir)
        installed_wheels.append(name)

    return installed_wheels


def build_zip(stage_dir: Path, output_zip: Path) -> None:
    if output_zip.exists():
        output_zip.unlink()
    print(f"[INFO] Creating {output_zip.name} ...")
    root_folder = stage_dir.name
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for item in sorted(stage_dir.rglob("*")):
            if item.is_dir():
                continue
            arcname = f"{root_folder}/{item.relative_to(stage_dir).as_posix()}"
            zf.write(item, arcname)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build offline Windows x64 deployment bundle")
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    parser.add_argument("--bundle-name", type=str, default="opc-ua-server-offline-win-x64")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent
    out_dir = args.output_dir if args.output_dir.is_absolute() else (repo_root / args.output_dir)
    cache_dir = out_dir / "_cache"
    wheel_dir = out_dir / "_wheelhouse_win"
    stage_dir = out_dir / args.bundle_name
    output_zip = out_dir / f"{args.bundle_name}.zip"
    checksum_file = out_dir / f"{args.bundle_name}.zip.sha256"

    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    pip_exe = str(Path(sys.executable).parent / "pip")
    if not Path(pip_exe).exists():
        pip_exe = "pip"

    req_file = repo_root / "requirements-offline.txt"
    if not req_file.exists():
        req_file = repo_root / "requirements.txt"

    embed_zip = ensure_embed_python(cache_dir)
    ensure_wheelhouse(wheel_dir, req_file, pip_exe)
    copy_app_tree(repo_root, stage_dir)
    installed = install_embed_and_site_packages(embed_zip, wheel_dir, stage_dir)

    build_zip(stage_dir, output_zip)
    digest = sha256_file(output_zip)
    checksum_file.write_text(f"{digest}  {output_zip.name}\n", encoding="utf-8")

    # Write manifest inside stage_dir (for reference) and print summary
    size_mb = output_zip.stat().st_size / (1024 * 1024)
    print("\n============================================================")
    print(f"Built      : {output_zip}")
    print(f"Size       : {size_mb:.2f} MB")
    print(f"SHA-256    : {digest}")
    print(f"Preinstall : {len(installed)} wheels extracted into runtime/python/Lib/site-packages")
    for w in installed:
        print(f"  - {w}")
    print(f"Wheelhouse : {len(list((stage_dir / 'wheelhouse').glob('*.whl')))} total wheels (py3.11 / 3.12 / 3.13 win_amd64)")
    print("============================================================")


if __name__ == "__main__":
    main()
