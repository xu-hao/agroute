"""Archive permissions and member types are checked at the release script boundary."""
import importlib.util
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("verify_wheel", ROOT / "scripts/verify-wheel.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)
VERSION = verify.read_checkout_version(ROOT)


def _write_tar(
    archive: Path,
    entries: list[tuple[str, int, bytes, str, bytes]],
) -> None:
    """Create a .tar.gz with (name, mode, tar_type, linkname, data) entries."""
    with tarfile.open(archive, "w:gz") as output:
        for name, mode, tar_type, linkname, data in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            info.type = tar_type
            info.linkname = linkname
            if tar_type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                info.size = len(data)
                import io

                output.addfile(info, io.BytesIO(data))
            else:
                output.addfile(info)


def _write_zip(
    archive: Path,
    entries: list[tuple[str, int, int, bytes]],
) -> None:
    """Create a .whl zip with (name, file_type, mode, data) entries."""
    with zipfile.ZipFile(archive, "w") as output:
        for name, file_type, mode, data in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = (file_type | mode) << 16
            if file_type == stat.S_IFDIR:
                info.external_attr |= 0x10
            output.writestr(info, data)


@pytest.mark.parametrize(
    "kind,member,mode,expected_kind,expected_mode",
    [
        ("wheel", "agroute/__init__.py", 0o600, "file", "0644"),
        ("sdist", "agroute-1/AGENTS.md", 0o600, "file", "0644"),
        ("sdist", "agroute-1/scripts/", 0o704, "dir", "0755"),
        ("sdist", "agroute-1/", 0o700, "dir", "0755"),
        ("sdist", "agroute-1/AGENTS.md", 0o2644, "file", "0644"),
        ("sdist", "agroute-1/AGENTS.md", 0o755, "file", "0644"),
        ("sdist", "agroute-1/scripts/check", 0o644, "file", "0755"),
        ("wheel", f"agroute-{VERSION}.dist-info/METADATA", 0o600, "file", "0644"),
        ("sdist", "agroute-1/PKG-INFO", 0o755, "file", "0644"),
    ],
)
def test_private_archive_member(tmp_path, kind, member, mode, expected_kind, expected_mode):
    archive = tmp_path / ("sample.whl" if kind == "wheel" else "sample.tar.gz")
    if kind == "wheel":
        file_type = stat.S_IFDIR if expected_kind == "dir" else stat.S_IFREG
        _write_zip(archive, [(member, file_type, mode, b"" if expected_kind == "dir" else b"content")])
    else:
        tar_type = tarfile.DIRTYPE if expected_kind == "dir" else tarfile.REGTYPE
        _write_tar(archive, [(member, mode, tar_type, "", b"")])
    pattern = rf"{re.escape(member.rstrip('/'))} \({expected_kind}, {mode:04o}; expected {expected_kind} {expected_mode}\)"
    with pytest.raises(AssertionError, match=pattern):
        verify.check_modes(archive)


def test_exempt_generated_members_accepted(tmp_path):
    sdist = tmp_path / "sample.tar.gz"
    _write_tar(
        sdist,
        [
            ("agroute-1/", 0o755, tarfile.DIRTYPE, "", b""),
            ("agroute-1/PKG-INFO", 0o644, tarfile.REGTYPE, "", b"Metadata-Version: 2.1\n"),
        ],
    )
    verify.check_modes(sdist)

    wheel = tmp_path / "sample.whl"
    dist_info = f"agroute-{VERSION}.dist-info"
    _write_zip(
        wheel,
        [
            (f"{dist_info}/", stat.S_IFDIR, 0o755, b""),
            (f"{dist_info}/METADATA", stat.S_IFREG, 0o644, b"Metadata-Version: 2.1\n"),
            (f"{dist_info}/licenses/LICENSE", stat.S_IFREG, 0o644, b"MIT\n"),
        ],
    )
    verify.check_modes(wheel)


def test_tracked_symlink_accepted(tmp_path):
    archive = tmp_path / "sample.tar.gz"
    _write_tar(archive, [("agroute-1/CLAUDE.md", 0o777, tarfile.SYMTYPE, "AGENTS.md", b"")])
    verify.check_modes(archive)


def test_staged_symlink_not_in_head(tmp_path):
    repo = tmp_path / "repo"
    pkg_dir = repo / "src" / "agroute"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")

    git_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo), *args],
            env=git_env,
            check=True,
        )

    git("init", "-q")
    git("add", "src/agroute/__init__.py", "README.md")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init")

    (repo / "staged_link").symlink_to("README.md")
    git("add", "staged_link")

    good = tmp_path / "good.tar.gz"
    _write_tar(good, [("agroute-0.1.0/staged_link", 0o777, tarfile.SYMTYPE, "README.md", b"")])
    verify.check_modes(good, root=repo)

    bad = tmp_path / "bad.tar.gz"
    _write_tar(bad, [("agroute-0.1.0/staged_link", 0o777, tarfile.SYMTYPE, "OTHER.md", b"")])
    with pytest.raises(AssertionError, match=r"agroute-0\.1\.0/staged_link \(symlink, .*expected symlink target 'README\.md'"):
        verify.check_modes(bad, root=repo)


def test_symlink_wrong_target_refused(tmp_path):
    archive = tmp_path / "sample.tar.gz"
    _write_tar(archive, [("agroute-1/CLAUDE.md", 0o777, tarfile.SYMTYPE, "README.md", b"")])
    with pytest.raises(AssertionError, match=r"agroute-1/CLAUDE\.md \(symlink, .*expected symlink target 'AGENTS\.md'"):
        verify.check_modes(archive)


def test_untracked_symlink_refused(tmp_path):
    archive = tmp_path / "sample.tar.gz"
    _write_tar(archive, [("agroute-1/rogue_link", 0o777, tarfile.SYMTYPE, "AGENTS.md", b"")])
    with pytest.raises(AssertionError, match=r"agroute-1/rogue_link \(symlink, .*expected tracked"):
        verify.check_modes(archive)


def test_regular_file_at_tracked_symlink_path_refused(tmp_path):
    archive = tmp_path / "sample.tar.gz"
    _write_tar(archive, [("agroute-1/CLAUDE.md", 0o644, tarfile.REGTYPE, "", b"not a link")])
    with pytest.raises(AssertionError, match=r"agroute-1/CLAUDE\.md \(file, 0644; expected symlink"):
        verify.check_modes(archive)


def test_symlink_at_tracked_regular_file_refused(tmp_path):
    archive = tmp_path / "sample.tar.gz"
    _write_tar(archive, [("agroute-1/AGENTS.md", 0o777, tarfile.SYMTYPE, "README.md", b"")])
    with pytest.raises(AssertionError, match=r"agroute-1/AGENTS\.md \(symlink, .*expected file 0644"):
        verify.check_modes(archive)


def test_wheel_symlink_refused(tmp_path):
    tracked_path = tmp_path / "tracked.whl"
    _write_zip(tracked_path, [("agroute/__init__.py", stat.S_IFLNK, 0o644, b"cli.py")])
    with pytest.raises(AssertionError, match=r"agroute/__init__\.py \(symlink, 0644; expected file 0644"):
        verify.check_modes(tracked_path)

    untracked_path = tmp_path / "untracked.whl"
    _write_zip(untracked_path, [("agroute/rogue_link.py", stat.S_IFLNK, 0o777, b"__init__.py")])
    with pytest.raises(AssertionError, match=r"agroute/rogue_link\.py \(symlink, 0777; expected tracked"):
        verify.check_modes(untracked_path)

    dist_info_link = tmp_path / "dist_info_link.whl"
    member = f"agroute-{VERSION}.dist-info/evil_link"
    _write_zip(dist_info_link, [(member, stat.S_IFLNK, 0o777, b"METADATA")])
    with pytest.raises(AssertionError, match=rf"{re.escape(member)} \(symlink,"):
        verify.check_modes(dist_info_link)


@pytest.mark.parametrize(
    "tar_type,type_label",
    [
        (tarfile.LNKTYPE, "hardlink"),
        (tarfile.FIFOTYPE, "fifo"),
        (tarfile.CHRTYPE, "char device"),
        (tarfile.BLKTYPE, "block device"),
    ],
)
def test_tar_special_member_types_refused(tmp_path, tar_type, type_label):
    archive = tmp_path / "sample.tar.gz"
    linkname = "agroute-1/README.md" if tar_type == tarfile.LNKTYPE else ""
    _write_tar(archive, [("agroute-1/AGENTS.md", 0o644, tar_type, linkname, b"")])
    pattern = rf"agroute-1/AGENTS\.md \({re.escape(type_label)}, 0644; expected file 0644\)"
    with pytest.raises(AssertionError, match=pattern):
        verify.check_modes(archive)


def test_zip_special_member_types_refused(tmp_path):
    archive = tmp_path / "sample.whl"
    _write_zip(archive, [("agroute/__init__.py", stat.S_IFIFO, 0o644, b"")])
    with pytest.raises(AssertionError, match=r"agroute/__init__\.py \(fifo, 0644; expected file 0644\)"):
        verify.check_modes(archive)


@pytest.mark.parametrize(
    "kind,member",
    [
        ("sdist", "agroute-1/stray.pyc"),
        ("sdist", "agroute-1/foo/bar.dist-info/evil.py"),
        ("sdist", f"agroute-1/agroute-{VERSION}.dist-info/evil.py"),
        ("sdist", "agroute-1/foo/PKG-INFO"),
        ("wheel", "agroute/stray.py"),
        ("wheel", "agroute/foo.dist-info/evil.py"),
        ("wheel", "agroute-999.dist-info/METADATA"),
        ("wheel", "evil_top.py"),
    ],
)
def test_untracked_member(tmp_path, kind, member):
    archive = tmp_path / ("sample.whl" if kind == "wheel" else "sample.tar.gz")
    if kind == "wheel":
        _write_zip(archive, [(member, stat.S_IFREG, 0o644, b"content")])
    else:
        _write_tar(archive, [(member, 0o644, tarfile.REGTYPE, "", b"")])
    with pytest.raises(AssertionError, match=rf"{re.escape(member)} \(file, 0644; expected"):
        verify.check_modes(archive)


def test_real_build_from_private_checkout(tmp_path):
    clone = tmp_path / "clone"
    dist_dir = tmp_path / "dist"

    def private_umask():
        os.umask(0o077)

    subprocess.run(["git", "clone", "--quiet", "--local", str(ROOT), str(clone)], preexec_fn=private_umask, check=True)
    subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(dist_dir)],
        cwd=clone,
        preexec_fn=private_umask,
        check=True,
    )
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1

    verify.check_modes(wheels[0], root=clone)
    verify.check_modes(sdists[0], root=clone)

    with tarfile.open(sdists[0]) as contents:
        modes = {
            member.name.split("/", 1)[1]: member.mode & 0o7777
            for member in contents
            if "/" in member.name
        }
    assert modes["scripts/check"] == 0o755
    assert modes["scripts/migrate-routes.py"] == 0o755
