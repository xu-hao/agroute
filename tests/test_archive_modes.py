"""Archive permissions are checked at the release script boundary."""
import importlib.util
from pathlib import Path
import tarfile
import zipfile

import pytest

spec = importlib.util.spec_from_file_location("verify_wheel", Path(__file__).resolve().parents[1] / "scripts/verify-wheel.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


@pytest.mark.parametrize("kind,member,mode", [
    ("wheel", "agroute/private.py", 0o600),
    ("sdist", "agroute-1/private.py", 0o600),
    ("sdist", "agroute-1/private/", 0o704),
])
def test_private_archive_member(tmp_path, kind, member, mode):
    archive = tmp_path / ("sample.whl" if kind == "wheel" else "sample.tar.gz")
    if kind == "wheel":
        with zipfile.ZipFile(archive, "w") as output:
            info = zipfile.ZipInfo(member)
            info.external_attr = (0o100000 | mode) << 16
            output.writestr(info, b"content")
    else:
        with tarfile.open(archive, "w:gz") as output:
            info = tarfile.TarInfo(member)
            info.mode = mode
            info.type = tarfile.DIRTYPE if member.endswith("/") else tarfile.REGTYPE
            if info.isfile():
                info.size = 0
            output.addfile(info)
    with pytest.raises(AssertionError, match=rf"{member.rstrip('/')} \({mode:04o}\)"):
        verify.check_modes(archive)
