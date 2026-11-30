"""Download and extract a prebuilt ``llama.cpp`` binary into Sluice's data directory.

Only invoked when neither Hermes' built-in ``llama.cpp`` nor a system ``llama-server``
is available and the user explicitly runs ``install llamacpp``.
"""

from __future__ import annotations

import os
import platform
import shutil
import stat
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import httpx

from .config import plugin_data_dir

RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"


def _asset_matchers() -> tuple[str, ...]:
    system = platform.system().lower()
    machine = platform.machine().lower()
    is_arm = machine in ("arm64", "aarch64")
    if system == "linux":
        return ("bin-ubuntu-x64", "ubuntu-x64") if not is_arm else ("bin-ubuntu-arm64", "ubuntu-arm64")
    if system == "darwin":
        return ("bin-macos-arm64", "macos-arm64") if is_arm else ("bin-macos-x64", "macos-x64")
    if system == "windows":
        return ("bin-win-cpu-x64", "win-cpu-x64")
    return ()


def _pick_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    for needle in _asset_matchers():
        for asset in assets:
            name = str(asset.get("name") or "").lower()
            if needle in name and (name.endswith(".tar.gz") or name.endswith(".tgz") or name.endswith(".zip")):
                return asset
    return None


def install_llamacpp(target_dir: Path | None = None) -> Path:
    dest = (target_dir or Path(plugin_data_dir()) / "llamacpp").resolve()
    dest.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "Sluice/1.0", "Accept": "application/vnd.github+json"}
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        release = client.get(RELEASES_API, headers=headers)
        release.raise_for_status()
        assets = (release.json() or {}).get("assets") or []
        asset = _pick_asset(assets)
        if asset is None:
            raise RuntimeError(
                f"no prebuilt llama.cpp archive found for {platform.system()} {platform.machine()}"
            )
        archive_path = dest / str(asset["name"])
        with client.stream("GET", str(asset["browser_download_url"]), headers=headers, timeout=300.0) as resp:
            resp.raise_for_status()
            with archive_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    fh.write(chunk)

    try:
        if archive_path.name.endswith(".zip"):
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(dest)
        else:
            with tarfile.open(archive_path, "r:gz") as tf:
                tf.extractall(dest, filter="data")
    finally:
        archive_path.unlink(missing_ok=True)

    # Flatten nested build/bin folder if the archive unpacked one level deep.
    server_bin = next(dest.rglob("llama-server*"), None)
    if server_bin is None or not server_bin.is_file():
        raise RuntimeError(f"llama-server binary not found inside extracted archive in {dest}")
    if server_bin.parent != dest:
        for item in list(server_bin.parent.iterdir()):
            target = dest / item.name
            if not target.exists():
                shutil.move(str(item), str(target))
        server_bin = dest / server_bin.name

    for exe in dest.glob("llama*"):
        if exe.is_file():
            mode = exe.stat().st_mode
            exe.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return server_bin


def main() -> int:
    try:
        server = install_llamacpp()
        print(f"installed llama.cpp server at {server}")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
