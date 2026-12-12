import hashlib
import io
import zipfile
from contextlib import contextmanager

import httpx
import pytest

from sluice import llamacpp_install as installer
from sluice.backends._http import new_client


def test_vendor_client_disables_redirects():
    with new_client() as client:
        assert not client.follow_redirects


@pytest.mark.parametrize("valid", [True, False])
def test_installer_verifies_before_extracting(tmp_path, monkeypatch, valid):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("bin/llama-server.exe", b"fixture")
    data = buf.getvalue()
    suffix = "win-cpu-x64.zip"
    monkeypatch.setattr(installer.platform, "system", lambda: "Windows")
    monkeypatch.setattr(installer.platform, "machine", lambda: "AMD64")
    monkeypatch.setitem(installer.ARCHIVES, ("Windows", "x64"), (suffix, hashlib.sha256(data).hexdigest()))

    @contextmanager
    def stream(method, url, **kwargs):
        assert url.endswith(f"/{installer.RELEASE}/llama-{installer.RELEASE}-bin-{suffix}")
        yield httpx.Response(200, request=httpx.Request(method, url), content=data if valid else data + b"x")

    monkeypatch.setattr(httpx, "stream", stream)
    dest = tmp_path / "install"
    if valid:
        assert installer.install_llamacpp(dest).read_bytes() == b"fixture"
    else:
        with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
            installer.install_llamacpp(dest)
        assert not dest.exists()
