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
    ("sdist", "agroute-1/AGENTS.md", 0o2644),
    ("sdist", "agroute-1/AGENTS.md", 0o755),
    ("sdist", "agroute-1/scripts/check", 0o644),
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
    with pytest.raises(AssertionError, match=rf"{member.rstrip('/')} \({mode:04o}; expected"):
        verify.check_modes(archive)


def test_untracked_member(tmp_path):
    archive = tmp_path / "sample.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        info = tarfile.TarInfo("agroute-1/stray.pyc")
        info.mode = 0o644
        info.size = 0
        output.addfile(info)
    with pytest.raises(AssertionError, match=r"stray.pyc \(0644; expected tracked file\)"):
        verify.check_modes(archive)


def test_real_build_from_private_checkout(tmp_path):
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    clone = tmp_path / "clone"
    def private_umask():
        os.umask(0o077)
    subprocess.run(["git", "clone", "--quiet", "--local", str(root), str(clone)], preexec_fn=private_umask, check=True)
    subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--outdir", str(tmp_path / "dist")], cwd=clone, preexec_fn=private_umask, check=True)
    for archive in (tmp_path / "dist").iterdir():
        subprocess.run([sys.executable, "-c", "import runpy,sys; mod=runpy.run_path(sys.argv[1]); mod['check_modes'](__import__('pathlib').Path(sys.argv[2]))", str(clone / "scripts/verify-wheel.py"), str(archive)], cwd=clone, check=True)
