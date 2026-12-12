"""Download and extract a prebuilt ``llama.cpp`` binary into Sluice's data directory.

Only invoked when neither Hermes' built-in ``llama.cpp`` nor a system ``llama-server``
is available and the user explicitly runs ``install llamacpp``.
"""

from __future__ import annotations

import hashlib
import platform
import shutil
import stat
import sys
import tarfile
import zipfile
from pathlib import Path
from tempfile import TemporaryFile

import httpx

from .config import plugin_data_dir

RELEASE = "b13171"
# SHA-256 digests published with the ggml-org/llama.cpp release assets.
ARCHIVES = {
    ("Darwin", "arm64"): ("macos-arm64.tar.gz", "2aabc6be47f7287c30c734c6af2118a765b8e1db17bde84af3a34c134561d84b"),
    ("Darwin", "x64"): ("macos-x64.tar.gz", "bae9cd399cb4d676a85c736edbc7c0ef4e186a5be615efd0b8d17bdaaff04b86"),
    ("Linux", "arm64"): ("ubuntu-arm64.tar.gz", "3e4742f96a224d3e28f5eddb9e35dbe69927e63f9abde50fd42231038c4e237d"),
    ("Linux", "x64"): ("ubuntu-x64.tar.gz", "9dfd06783e12d2d03db426fa77497f380acea847b8b3ce1c24b9d6b11b401e9b"),
    ("Windows", "x64"): ("win-cpu-x64.zip", "5d91f747a77f5418ba825ec7f6b7a51c31fdbada720a51ad6ba3c3982525fbef"),
}


def install_llamacpp(target_dir: Path | None = None) -> Path:
    system, machine = platform.system(), platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(machine, machine)
    asset = ARCHIVES.get((system, arch))
    if asset is None:
        raise RuntimeError(f"no pinned llama.cpp archive for {system} {machine}")
    suffix, expected = asset
    url = f"https://github.com/ggml-org/llama.cpp/releases/download/{RELEASE}/llama-{RELEASE}-bin-{suffix}"
    dest = (target_dir or Path(plugin_data_dir()) / "llamacpp").resolve()
    digest = hashlib.sha256()
    with TemporaryFile() as archive:
        with httpx.stream("GET", url, timeout=300.0, follow_redirects=True) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(chunk_size=65536):
                digest.update(chunk)
                archive.write(chunk)
        if digest.hexdigest() != expected:
            raise RuntimeError(f"llama.cpp {RELEASE} {suffix} SHA-256 mismatch")
        archive.seek(0)
        dest.mkdir(parents=True, exist_ok=True)
        if suffix.endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(dest)
        else:
            with tarfile.open(fileobj=archive, mode="r:gz") as tf:
                tf.extractall(dest, filter="data")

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
