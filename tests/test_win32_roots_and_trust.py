"""Cross-platform tests for Windows user-data roots, path comparison, security descriptors, and file boundaries (#440).

Exercises both the injectable Win32 ctypes seam on Linux and real native Windows
behavior (NTFS ACLs, security descriptors, junctions/symlinks, SQLite WAL sidecars,
and token ledger traversal) on `windows-latest`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import types

import pytest

from agroute import AgRouteError, Router, load_config
from agroute.config import resolve_user_config_path
from agroute import file_boundary as fb
from agroute.files import (
    atomic_write,
    read_regular,
    repository_is_open,
    shared_spool_dir,
    spool_root,
)
from agroute import source_reads
from agroute.state import StoreWriteError, claim, default_state_directory, identity_locked, require_writable_store, roots
from agroute import token_ledger
from agroute.trust import (
    ConfigApproval,
    DefaultStore,
    _open_store,
    _read_store,
    approvals_path,
    config_home,
    store_fault,
)


USER_SID = "S-1-5-21-1000-2000-3000-1001"
OTHER_SID = "S-1-5-21-1000-2000-3000-1002"


def _make_fake_win32_api(
    *,
    user_sid: str = USER_SID,
    owner_sid: str = USER_SID,
    file_owner_sid: str | None = None,
    dacl_present: bool = True,
    dacl_is_null: bool = False,
    aces: tuple[tuple[int, int, str], ...] | None = None,
    file_type: int = fb.FILE_TYPE_DISK,
    file_attributes: int = 0,
    volume_serial: int = 0x12345678,
    file_index: int = 0,
    access_fn=None,
    dacl_calls: list[tuple[str, str]] | None = None,
) -> fb.Win32FileApi:
    effective_file_owner = user_sid if file_owner_sid is None else file_owner_sid
    effective_aces = (
        (
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, user_sid),
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, fb.WIN32_SID_SYSTEM),
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, fb.WIN32_SID_ADMINISTRATORS),
        )
        if aces is None
        else aces
    )

    def get_current_user_sids() -> tuple[str, str]:
        return (user_sid, owner_sid)

    def get_handle_security(fd: int) -> fb.Win32FileSecurityInfo:
        return fb.Win32FileSecurityInfo(
            owner_sid=effective_file_owner,
            dacl_present=dacl_present,
            dacl_is_null=dacl_is_null,
            aces=effective_aces,
        )

    def set_path_owner_only_dacl(path_str: str, sid: str) -> None:
        if dacl_calls is not None:
            dacl_calls.append((path_str, sid))

    def get_handle_info(fd: int) -> fb.Win32HandleInfo:
        st = os.fstat(fd)
        return fb.Win32HandleInfo(
            file_type=file_type,
            file_attributes=file_attributes,
            volume_serial=volume_serial,
            file_index=file_index or st.st_ino,
        )

    def check_path_access(path_str: str, desired_access: int, is_dir: bool) -> bool:
        if access_fn is not None:
            return bool(access_fn(path_str, desired_access, is_dir))
        return True

    return fb.Win32FileApi(
        get_current_user_sids=get_current_user_sids,
        get_handle_security=get_handle_security,
        set_path_owner_only_dacl=set_path_owner_only_dacl,
        get_handle_info=get_handle_info,
        check_path_access=check_path_access,
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


# ---------------------------------------------------------------------------
# 1. Windows user-data roots (roaming APPDATA vs local LOCALAPPDATA)
# ---------------------------------------------------------------------------


def test_windows_roaming_and_local_roots_are_distinct_and_honor_env(tmp_path):
    roaming = tmp_path / "Roaming Root"
    local = tmp_path / "Local Root"
    env = {"APPDATA": str(roaming), "LOCALAPPDATA": str(local)}

    cfg_root = fb.roaming_config_home(env=env, platform="win32")
    data_root = fb.local_data_home(env=env, platform="win32")
    assert cfg_root == roaming
    assert data_root == local
    assert cfg_root != data_root


def test_windows_incomplete_env_fallbacks_preserve_roaming_vs_local(tmp_path):
    home = tmp_path / "User Home"
    cfg_root = fb.roaming_config_home(env={}, home=home, platform="win32")
    data_root = fb.local_data_home(env={}, home=home, platform="win32")
    assert cfg_root == home / "AppData" / "Roaming"
    assert data_root == home / "AppData" / "Local"
    assert cfg_root != data_root

    # Empty strings are treated the same as unset.
    assert fb.roaming_config_home(env={"APPDATA": ""}, home=home, platform="win32") == home / "AppData" / "Roaming"
    assert fb.local_data_home(env={"LOCALAPPDATA": ""}, home=home, platform="win32") == home / "AppData" / "Local"


def test_windows_missing_env_and_missing_home_raises_agroute_error(monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError("no home"))))
    with pytest.raises(AgRouteError, match="APPDATA"):
        fb.roaming_config_home(env={}, platform="win32")
    with pytest.raises(AgRouteError, match="LOCALAPPDATA"):
        fb.local_data_home(env={}, platform="win32")


def test_windows_roots_through_public_helpers_and_explicit_overrides(tmp_path, monkeypatch):
    roaming = tmp_path / "José Roaming"
    local = tmp_path / "Café Local"
    roaming.mkdir()
    local.mkdir()
    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", "win32")
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("AGROUTE_USER_CONFIG", raising=False)
    monkeypatch.delenv("AGROUTE_SPOOL_DIR", raising=False)
    monkeypatch.delenv("AGROUTE_DISABLE_SPOOL", raising=False)

    assert config_home() == roaming
    assert resolve_user_config_path() == (roaming / "agroute" / "config.toml").resolve()
    assert approvals_path() == (roaming / "agroute" / "approvals.json").resolve()
    assert spool_root() == (local / "agroute").resolve()
    assert shared_spool_dir() == (local / "agroute").resolve()

    # Explicit overrides still take precedence on Windows.
    explicit_cfg = tmp_path / "custom config" / "my.toml"
    explicit_spool = tmp_path / "custom spool"
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(explicit_cfg))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(explicit_spool))
    assert resolve_user_config_path() == explicit_cfg.resolve()
    assert spool_root() == explicit_spool.resolve()

    # AGROUTE_DISABLE_SPOOL disables shared spool.
    monkeypatch.setenv("AGROUTE_DISABLE_SPOOL", "1")
    assert shared_spool_dir() is None


def test_posix_roots_unchanged(tmp_path):
    home = tmp_path / "posix-home"
    assert fb.roaming_config_home(env={}, home=home, platform="linux") == home / ".config"
    assert fb.local_data_home(env={}, home=home, platform="linux") == home / ".local" / "share"
    assert fb.roaming_config_home(env={"XDG_CONFIG_HOME": str(tmp_path / "xc")}, home=home, platform="linux") == tmp_path / "xc"
    assert fb.local_data_home(env={"XDG_DATA_HOME": str(tmp_path / "xd")}, home=home, platform="linux") == tmp_path / "xd"


# ---------------------------------------------------------------------------
# 2. Windows path comparisons, extended prefixes, Unicode & spaces
# ---------------------------------------------------------------------------


def test_win32_path_prefix_stripping_and_comparisons():
    assert fb.strip_win32_extended_prefix(r"\\?\C:\Users\Alice\Repo") == r"C:\Users\Alice\Repo"
    assert fb.strip_win32_extended_prefix(r"\\?\UNC\server\share\dir") == r"\\server\share\dir"
    assert fb.strip_win32_extended_prefix(r"\\?\Volume{1234}\file") == r"\\?\Volume{1234}\file"

    assert fb.paths_equal(r"C:\Work\Café Project", r"c:/work/café project", platform="win32")
    assert fb.paths_equal(r"\\?\C:\Work\Repo", r"c:\work\repo\\", platform="win32")
    assert not fb.paths_equal(r"C:\Work\Repo", r"D:\Work\Repo", platform="win32")

    assert fb.path_is_relative_to(r"\\?\c:\Repo\Sub Dir\agroute.toml", r"C:/repo", platform="win32")
    assert not fb.path_is_relative_to(r"C:\RepoOther\agroute.toml", r"C:\Repo", platform="win32")
    assert not fb.path_is_relative_to(r"D:\Repo\agroute.toml", r"C:\Repo", platform="win32")

    assert fb.relative_posix_or_str(
        r"\\?\c:\Repo\Sub Dir\agroute.toml", r"C:/repo", platform="win32"
    ) == "Sub Dir/agroute.toml"
    assert fb.relative_posix_or_str(
        r"D:\Outside\agroute.toml", r"C:\Repo", platform="win32"
    ) == r"D:\Outside\agroute.toml"


def test_open_store_refuses_approval_inside_project_with_win32_case_and_prefix(monkeypatch):
    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", "win32")
    with pytest.raises(AgRouteError, match="APPDATA"):
        _open_store(Path(r"\\?\c:\Users\Test\Repo\agroute\approvals.json"), guarded=(Path(r"C:/Users/Test/Repo"),))


def test_unicode_and_spaces_in_project_and_worktree_identity(tmp_path, monkeypatch):
    roaming = tmp_path / "Roaming Café"
    local = tmp_path / "Local Spool テスト"
    roaming.mkdir()
    local.mkdir()
    if sys.platform == "win32":
        monkeypatch.setenv("APPDATA", str(roaming))
        monkeypatch.setenv("LOCALAPPDATA", str(local))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(roaming))
        monkeypatch.setenv("XDG_DATA_HOME", str(local))
    monkeypatch.delenv("AGROUTE_SPOOL_DIR", raising=False)

    repo = tmp_path / "My Repo Café"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    wt = tmp_path / "Linked Worktree テスト"
    _git(repo, "worktree", "add", "-b", "wt-branch", str(wt))

    other = tmp_path / "Other Repo"
    other.mkdir()
    _git(other, "init", "-b", "main")

    cfg_main = load_config(project=repo)
    with identity_locked(cfg_main):
        claim(cfg_main)
    cfg_main_after = load_config(project=repo)
    cfg_wt = load_config(project=wt)
    cfg_other = load_config(project=other)

    assert cfg_main_after.project_identity
    assert cfg_wt.project_identity == cfg_main_after.project_identity
    assert fb.paths_equal(cfg_wt.state_root, cfg_main_after.state_root)
    assert not fb.paths_equal(cfg_other.state_root, cfg_main_after.state_root)
    assert cfg_other.project_identity != cfg_main_after.project_identity


# ---------------------------------------------------------------------------
# 3. Injectable Win32 security descriptors (owner, DACL, ACE ordering)
# ---------------------------------------------------------------------------


def test_win32_security_descriptor_accepts_owner_system_admins_and_readonly_users(tmp_path):
    target = tmp_path / "approvals.json"
    target.write_text(json.dumps({"format": "agroute-config-approvals-v1", "approvals": []}), encoding="utf-8")

    # Owner + SYSTEM + Administrators + Users read-only -> allowed
    api = _make_fake_win32_api(
        aces=(
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, USER_SID),
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, fb.WIN32_SID_SYSTEM),
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, fb.WIN32_SID_ADMINISTRATORS),
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_READ, fb.WIN32_SID_USERS),
        )
    )
    fd = fb.open_regular_file(target, follow_symlinks=False, win32_api=api)
    try:
        fb.verify_private_file_fd(fd, target, win32_api=api)
    finally:
        os.close(fd)

    # Elevated runner where TokenOwner is BUILTIN\Administrators -> accepted as owner
    admin_owner_api = _make_fake_win32_api(
        user_sid=USER_SID,
        owner_sid=fb.WIN32_SID_ADMINISTRATORS,
        file_owner_sid=fb.WIN32_SID_ADMINISTRATORS,
    )
    fd = fb.open_regular_file(target, follow_symlinks=False, win32_api=admin_owner_api)
    try:
        fb.verify_private_file_fd(fd, target, win32_api=admin_owner_api)
    finally:
        os.close(fd)


def test_win32_security_descriptor_rejects_unexpected_owner(tmp_path, monkeypatch):
    target = tmp_path / "approvals.json"
    target.write_text(json.dumps({"format": "agroute-config-approvals-v1", "approvals": []}), encoding="utf-8")
    api = _make_fake_win32_api(file_owner_sid=OTHER_SID)
    monkeypatch.setattr(fb, "_WIN32_FILE_API", api)
    with pytest.raises(AgRouteError, match="belongs to another user"):
        _read_store(target)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"dacl_present": False},
        {"dacl_is_null": True},
        {"aces": ((fb.ACCESS_ALLOWED_ACE_TYPE, fb.FILE_WRITE_DATA, fb.WIN32_SID_EVERYONE),)},
        {"aces": ((fb.ACCESS_ALLOWED_ACE_TYPE, fb.FILE_APPEND_DATA, fb.WIN32_SID_USERS),)},
        {"aces": ((fb.ACCESS_ALLOWED_ACE_TYPE, fb.DELETE, fb.WIN32_SID_AUTHENTICATED_USERS),)},
        {"aces": ((fb.ACCESS_ALLOWED_ACE_TYPE, fb.WRITE_DAC, OTHER_SID),)},
        {"aces": ((fb.ACCESS_ALLOWED_ACE_TYPE, fb.WRITE_OWNER, OTHER_SID),)},
        {"aces": ((fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_WRITE, OTHER_SID),)},
    ],
)
def test_win32_security_descriptor_rejects_writable_by_others(tmp_path, monkeypatch, kwargs):
    target = tmp_path / "approvals.json"
    target.write_text(json.dumps({"format": "agroute-config-approvals-v1", "approvals": []}), encoding="utf-8")
    api = _make_fake_win32_api(**kwargs)
    monkeypatch.setattr(fb, "_WIN32_FILE_API", api)
    with pytest.raises(AgRouteError, match="other users can write it"):
        _read_store(target)


def test_win32_security_descriptor_respects_preceding_deny_ace(tmp_path, monkeypatch):
    target = tmp_path / "approvals.json"
    target.write_text(json.dumps({"format": "agroute-config-approvals-v1", "approvals": []}), encoding="utf-8")
    api = _make_fake_win32_api(
        aces=(
            (fb.ACCESS_DENIED_ACE_TYPE, fb.WIN32_WRITE_ACCESS_MASK, fb.WIN32_SID_USERS),
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_READ | fb.FILE_WRITE_DATA, fb.WIN32_SID_USERS),
            (fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, USER_SID),
        )
    )
    monkeypatch.setattr(fb, "_WIN32_FILE_API", api)
    assert _read_store(target) == []


@pytest.mark.parametrize("winerror", [fb.ERROR_ACCESS_DENIED, fb.ERROR_SHARING_VIOLATION])
def test_atomic_write_private_hardens_dacl_and_retries_reader_conflicts(tmp_path, monkeypatch, winerror):
    dacl_calls: list[tuple[str, str]] = []
    api = _make_fake_win32_api(dacl_calls=dacl_calls)
    monkeypatch.setattr(fb, "_WIN32_FILE_API", api)
    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", "win32")

    target = tmp_path / "approvals.json"
    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] == 1:
            err = PermissionError(errno.EACCES, "sharing violation")
            err.winerror = winerror
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    atomic_write(target, b'{"ok":true}\n', private=True)
    assert target.read_bytes() == b'{"ok":true}\n'
    assert attempts["n"] == 2
    assert len(dacl_calls) == 1 and dacl_calls[0][1] == USER_SID



# ---------------------------------------------------------------------------
# 4. Opened-file validation, reparse points, bounded reads, and access probes
# ---------------------------------------------------------------------------


def test_mutations_share_one_wait_budget_through_nested_locks(tmp_path, monkeypatch):
    from agroute import files

    clock, delays, calls = [0.0], [], {}

    def sleep(delay):
        delays.append(delay)
        clock[0] += delay

    monkeypatch.setattr(files, "time", types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", "win32")
    real_replace = os.replace

    def held_by_reader(source, target):
        calls[target] = calls.get(target, 0) + 1
        if calls[target] <= 8:
            error = PermissionError(errno.EACCES, "reader holds file")
            error.winerror = fb.ERROR_SHARING_VIOLATION
            raise error
        return real_replace(source, target)

    monkeypatch.setattr(os, "replace", held_by_reader)
    outer, inner = tmp_path / "outer.lock", tmp_path / "inner.lock"
    with outer.open("a+b") as first, inner.open("a+b") as second:
        with files.locked(first, outer):
            for index in range(6):
                with files.locked(second, inner):
                    try:
                        atomic_write(tmp_path / f"state-{index}.json", b"new", durable=False)
                    except PermissionError:
                        pass
    assert 0.9 <= sum(delays) <= 1.0
    assert len(calls) == 6


@pytest.mark.parametrize("other_work", ["ordinary", "nested-lock-wait"])
def test_retry_sleep_budget_survives_other_work(tmp_path, monkeypatch, other_work):
    from agroute import files

    clock = [0.0]
    monkeypatch.setattr(files, "time", types.SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    monkeypatch.setattr(files, "is_windows", lambda: True)
    outer, inner = tmp_path / "outer.lock", tmp_path / "inner.lock"
    real_lock, real_replace = files.lock_file, os.replace
    attempts = []

    def contended_lock(handle, **kwargs):
        if other_work == "nested-lock-wait" and Path(handle.name) == inner and clock[0] < 1.2:
            raise BlockingIOError("nested lock is held")
        return real_lock(handle, **kwargs)

    def brief_refusal(source, target):
        attempts.append(clock[0])
        if len(attempts) == 1:
            error = PermissionError(errno.EACCES, "brief reader")
            error.winerror = fb.ERROR_SHARING_VIOLATION
            raise error
        return real_replace(source, target)

    monkeypatch.setattr(files, "lock_file", contended_lock)
    monkeypatch.setattr(os, "replace", brief_refusal)
    target = tmp_path / "state.json"
    with outer.open("a+b") as first, inner.open("a+b") as second:
        with files.locked(first, outer):
            if other_work == "ordinary":
                clock[0] += 1.2
            with files.locked(second, inner):
                atomic_write(target, b"saved", durable=False)
    assert target.read_bytes() == b"saved"
    assert len(attempts) == 2 and attempts[0] >= 1.2


def test_atomic_cleanup_is_immediate_and_does_not_mask_primary_error(tmp_path, monkeypatch):
    from agroute import files

    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", "win32")
    primary = PermissionError(errno.EACCES, "primary replacement refusal")
    primary.winerror = fb.ERROR_SHARING_VIOLATION
    cleanup = PermissionError(errno.EACCES, "cleanup refusal")
    cleanup.winerror = fb.ERROR_ACCESS_DENIED
    delays, temporary_names, cleanup_calls = [], [], []
    real_unlink = os.unlink

    def replace(source, target):
        temporary_names.append(source)
        raise primary

    def unlink(name, **kwargs):
        cleanup_calls.append(name)
        raise cleanup

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", replace)
            patch.setattr(os, "unlink", unlink)
            patch.setattr(files.time, "sleep", delays.append)
            with pytest.raises(PermissionError) as caught:
                atomic_write(tmp_path / "state.json", b"new")
            assert caught.value is primary
            assert len(cleanup_calls) == 1
            assert 0.9 <= sum(delays) <= 1.0
    finally:
        if temporary_names:
            real_unlink(temporary_names[0])


def test_four_second_lock_waiter_survives_many_reader_conflicts(tmp_path, monkeypatch):
    from agroute import files

    monkeypatch.setattr(files, "is_windows", lambda: True)
    error = PermissionError(errno.EACCES, "reader holds file")
    error.winerror = fb.ERROR_SHARING_VIOLATION

    def refused(*args):
        raise error

    monkeypatch.setattr(os, "replace", refused)
    lock = tmp_path / "usage.lock"
    ready, acquired = threading.Event(), threading.Event()
    errors = []

    def holder():
        try:
            with lock.open("a+b") as handle, files.locked(handle, lock):
                ready.set()
                for index in range(6):
                    try:
                        atomic_write(tmp_path / f"write-{index}.json", b"new", durable=False)
                    except PermissionError:
                        pass
        except BaseException as exc:
            errors.append(exc)

    def waiter():
        try:
            with lock.open("a+b") as handle, files.locked(handle, lock, seconds=4):
                acquired.set()
        except BaseException as exc:
            errors.append(exc)

    first, second = threading.Thread(target=holder), threading.Thread(target=waiter)
    first.start()
    try:
        assert ready.wait(timeout=5)
        second.start()
    finally:
        first.join(timeout=15)
        if second.ident is not None:
            second.join(timeout=15)
    assert not first.is_alive() and not second.is_alive()
    assert errors == [] and acquired.is_set()


@pytest.mark.parametrize("platform,winerror", [
    ("win32", fb.ERROR_ACCESS_DENIED), ("win32", fb.ERROR_SHARING_VIOLATION),
    ("win32", 123), ("linux", fb.ERROR_ACCESS_DENIED),
])
@pytest.mark.parametrize("operation", ["atomic", "replace", "unlink"])
def test_state_mutation_persistent_refusal_preserves_original_error(tmp_path, monkeypatch, platform, winerror, operation):
    from agroute import files

    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", platform)
    errors, delays = [], []

    def refused(*args, **kwargs):
        error = PermissionError(errno.EACCES, "replacement refused")
        error.winerror = winerror
        errors.append(error)
        raise error

    if operation == "unlink":
        monkeypatch.setattr(Path, "unlink", refused)
    else:
        monkeypatch.setattr(os, "replace", refused)
    monkeypatch.setattr(files.time, "sleep", delays.append)
    store = tmp_path / "atomic-store"
    store.mkdir()
    target = store / "state.json"
    target.write_bytes(b"original")
    with pytest.raises(PermissionError) as caught:
        if operation == "atomic":
            atomic_write(target, b"replacement")
        elif operation == "replace":
            files.replace_file(store / "prepared", target)
        else:
            files.unlink_file(target)
    assert caught.value is errors[0]
    if platform == "win32" and winerror in (5, 32):
        assert len(errors) > 1
        assert 0.9 <= sum(delays) <= 1.0
    else:
        assert len(errors) == 1 and delays == []
    assert target.read_bytes() == b"original"
    assert list(store.iterdir()) == [target]


@pytest.mark.skipif(sys.platform != "win32", reason="requires real Windows file sharing")
@pytest.mark.parametrize("release_after", [0.2, None])
@pytest.mark.parametrize("operation", ["atomic", "replace", "unlink"])
def test_native_state_mutation_waits_for_reader_without_share_delete(tmp_path, release_after, operation):
    from ctypes import wintypes
    from agroute import files

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    target = tmp_path / "state.json"
    target.write_bytes(b"original")
    # Share reads and writes, deliberately omitting FILE_SHARE_DELETE (4).
    handle = kernel.CreateFileW(str(target), 0x80000000, 1 | 2, None, 3, 0, None)
    assert handle not in (None, ctypes.c_void_p(-1).value)
    release = None
    try:
        probe = tmp_path / "probe.json"
        probe.write_bytes(b"probe")
        with pytest.raises(PermissionError) as blocked:
            os.replace(probe, target)
        assert blocked.value.winerror == fb.ERROR_ACCESS_DENIED
        # A reader lasting longer than the old 85 ms retry window must not lose a write.
        if release_after is not None:
            release = threading.Timer(release_after, kernel.CloseHandle, args=(handle,))
            release.start()
        started = time.monotonic()
        def mutate():
            if operation == "atomic":
                atomic_write(target, b"replacement")
            elif operation == "replace":
                probe.write_bytes(b"replacement")
                files.replace_file(probe, target)
            else:
                files.unlink_file(target)

        if release_after is None:
            with pytest.raises(PermissionError) as refused:
                mutate()
            assert refused.value.winerror in (fb.ERROR_ACCESS_DENIED, fb.ERROR_SHARING_VIOLATION)
            assert 0.9 <= time.monotonic() - started < 2.0
            assert target.read_bytes() == b"original"
        else:
            mutate()
            assert time.monotonic() - started < 2.0
            if operation == "unlink":
                assert not target.exists()
            else:
                assert target.read_bytes() == b"replacement"
    finally:
        if release is None:
            kernel.CloseHandle(handle)
        else:
            release.join(timeout=2)


@pytest.mark.parametrize(
    "kwargs,expected_errno",
    [
        ({"file_type": fb.FILE_TYPE_PIPE}, errno.EINVAL),
        ({"file_type": fb.FILE_TYPE_CHAR}, errno.EINVAL),
        ({"file_attributes": fb.FILE_ATTRIBUTE_DIRECTORY}, errno.EISDIR),
        ({"file_attributes": fb.FILE_ATTRIBUTE_REPARSE_POINT}, errno.ELOOP),
    ],
)
def test_win32_open_regular_file_rejects_non_disk_or_reparse_handles(tmp_path, kwargs, expected_errno):
    target = tmp_path / "data.bin"
    target.write_bytes(b"hello world")
    api = _make_fake_win32_api(**kwargs)
    with pytest.raises(OSError) as exc_info:
        fb.open_regular_file(target, follow_symlinks=False, win32_api=api)
    assert exc_info.value.errno == expected_errno


def test_bounded_regular_read_and_symlink_rejection(tmp_path):
    target = tmp_path / "sample.bin"
    target.write_bytes(b"0123456789abcdef")
    assert read_regular(target, limit=6) == b"012345"
    assert read_regular(target) == b"0123456789abcdef"

    with pytest.raises(OSError):
        read_regular(tmp_path)

    link = tmp_path / "link.bin"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")
    assert read_regular(link, limit=4, follow_symlinks=True) == b"0123"
    with pytest.raises(OSError) as exc_info:
        read_regular(link, follow_symlinks=False)
    assert exc_info.value.errno == errno.ELOOP


def test_win32_access_probes_drive_state_and_trust_faults(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = tmp_path / "state"
    store.mkdir()
    (store / "store.json").write_text('{"format":"agroute-store-v1","project":"' + "a" * 32 + '"}\n', encoding="utf-8")

    # Deny write on store -> require_writable_store fails with StoreWriteError
    deny_write_api = _make_fake_win32_api(
        access_fn=lambda p, access, is_dir: not (access == fb.FILE_ADD_FILE and Path(p) == store)
    )
    monkeypatch.setattr(fb, "_WIN32_FILE_API", deny_write_api)
    cfg = load_config(project=repo, state_directory=store)
    cfg.project_identity = "a" * 32
    (repo / ".agroute").mkdir(exist_ok=True)
    (repo / ".agroute" / "project.json").write_text(
        json.dumps({"format": "agroute-project-v1", "id": "a" * 32}), encoding="utf-8"
    )
    with pytest.raises(StoreWriteError):
        require_writable_store(cfg)

    # Deny read on store directory -> store_fault reports Permission denied
    deny_read_dir_api = _make_fake_win32_api(
        access_fn=lambda p, access, is_dir: not (access == fb.FILE_LIST_DIRECTORY and Path(p) == store)
    )
    monkeypatch.setattr(fb, "_WIN32_FILE_API", deny_read_dir_api)
    fault = store_fault(repo, store)
    assert fault is not None and "Permission denied" in fault

    # Deny traverse on repo -> repository_is_open returns False
    deny_traverse_api = _make_fake_win32_api(
        access_fn=lambda p, access, is_dir: not (access == fb.FILE_TRAVERSE and Path(p) == repo)
    )
    monkeypatch.setattr(fb, "_WIN32_FILE_API", deny_traverse_api)
    assert not repository_is_open(repo, store)


# ---------------------------------------------------------------------------
# 5. Positional reads, SQLite WAL sidecar reads, and token_ledger traversal
# ---------------------------------------------------------------------------


def test_pread_seek_fallback_is_accurate_and_thread_safe(tmp_path):
    target = tmp_path / "blob.bin"
    payload = bytes(range(256)) * 400  # 102,400 bytes
    target.write_bytes(payload)

    fd = fb.open_regular_file(target, follow_symlinks=False)
    try:
        def check_slice(offset: int, length: int) -> None:
            got = fb.pread_fd(fd, length, offset, force_seek_fallback=True)
            assert got == payload[offset : offset + length]

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(check_slice, (i * 997) % (len(payload) - 128), 128) for i in range(80)]
            for fut in futs:
                fut.result()
    finally:
        fb.release_pread_lock(fd)
        os.close(fd)


def test_sqlite_wal_sidecar_reads_and_copy_under_win32_boundary(tmp_path, monkeypatch):
    if sys.platform != "win32":
        monkeypatch.setattr(fb, "_WIN32_FILE_API", _make_fake_win32_api())

    db_path = tmp_path / "routes.sqlite3"
    with source_reads.connect_db(db_path) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
        con.execute("INSERT INTO items VALUES (1, 'alpha')")
        con.commit()

        stamp1 = source_reads.db_change_stamp(db_path)
        assert stamp1 is not None

        con.execute("INSERT INTO items VALUES (2, 'beta')")
        con.commit()
        stamp2 = source_reads.db_change_stamp(db_path)
        assert stamp2 is not None and stamp2 != stamp1

        copied = tmp_path / "copy.sqlite3"
        source_reads.copy_db_file(db_path, copied)
        assert copied.read_bytes() == db_path.read_bytes()


def test_iter_dir_nofollow_and_token_ledger_traversal_on_win32_boundary(tmp_path, monkeypatch):
    if sys.platform != "win32":
        monkeypatch.setattr(fb, "_WIN32_FILE_API", _make_fake_win32_api())

    root = tmp_path / "sessions"
    sub = root / "2026"
    sub.mkdir(parents=True)
    good = sub / "rollout.jsonl"
    good.write_text('{"timestamp":"2026-12-29T00:00:00Z"}\n', encoding="utf-8")

    failures: list[object] = []
    found = list(token_ledger._files(root, failures.append))
    assert [Path(p) for p, _ in found] == [good]
    assert failures == []

    # Open via open_regular_file with expected_stat
    path_str, st = found[0]
    fd = fb.open_regular_file(path_str, follow_symlinks=False, expected_stat=st)
    with os.fdopen(fd, "rb") as handle:
        assert b"2026-12-29" in handle.read()


# ---------------------------------------------------------------------------
# 6. Native Windows tests (run on real windows-latest CI!)
# ---------------------------------------------------------------------------


def _run_icacls(path: Path, *args: str) -> None:
    subprocess.run(["icacls", str(path), *args], check=True, capture_output=True, text=True)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows NTFS security descriptors")
def test_native_win32_security_descriptors_and_icacls(tmp_path, monkeypatch):
    api = fb.active_win32_file_api()
    assert api is not None
    user_sid, owner_sid = api.get_current_user_sids()
    assert user_sid.startswith("S-1-")
    assert owner_sid.startswith("S-1-")

    # Approval file written by agroute passes native GetSecurityInfo verification.
    appdata = tmp_path / "AppData Roaming Café"
    appdata.mkdir()
    monkeypatch.setenv("APPDATA", str(appdata))
    approvals = approvals_path()
    atomic_write(
        approvals,
        json.dumps({"format": "agroute-config-approvals-v1", "approvals": []}) + "\n",
        private=True,
    )
    assert _read_store(approvals) == []

    # Granting Everyone (S-1-1-0) write access causes native security check to reject.
    try:
        _run_icacls(approvals, "/grant", "*S-1-1-0:(W)")
        with pytest.raises(AgRouteError, match="other users can write it"):
            _read_store(approvals)
    finally:
        _run_icacls(approvals, "/remove:g", "*S-1-1-0")

    # After removing Everyone write, it passes again.
    assert _read_store(approvals) == []

    # Granting BUILTIN\Users (S-1-5-32-545) write access is also rejected.
    try:
        _run_icacls(approvals, "/grant", "*S-1-5-32-545:(W)")
        with pytest.raises(AgRouteError, match="other users can write it"):
            _read_store(approvals)
    finally:
        _run_icacls(approvals, "/remove:g", "*S-1-5-32-545")
    assert _read_store(approvals) == []


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows NTFS ACLs")
def test_native_win32_inaccessible_storage_and_files(tmp_path):
    api = fb.active_win32_file_api()
    assert api is not None
    user_sid, _ = api.get_current_user_sids()

    locked_dir = tmp_path / "no-write-dir"
    locked_dir.mkdir()
    assert fb.can_write_dir(locked_dir)
    try:
        _run_icacls(locked_dir, "/deny", f"*{user_sid}:(WD)")
        assert not fb.can_write_dir(locked_dir)
    finally:
        _run_icacls(locked_dir, "/reset")
    assert fb.can_write_dir(locked_dir)

    secret = tmp_path / "no-read.json"
    secret.write_text("{}\n", encoding="utf-8")
    assert fb.can_read_file(secret)
    try:
        _run_icacls(secret, "/deny", f"*{user_sid}:(RD)")
        assert not fb.can_read_file(secret)
    finally:
        _run_icacls(secret, "/reset")
    assert fb.can_read_file(secret)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows NTFS junctions")
def test_native_win32_junction_reparse_point_refused(tmp_path):
    target_dir = tmp_path / "real-target"
    target_dir.mkdir()
    (target_dir / "hidden.jsonl").write_text('{"timestamp":"2026-12-29T00:00:00Z"}\n', encoding="utf-8")

    scan_root = tmp_path / "scan-root"
    scan_root.mkdir()
    junction = scan_root / "linked-dir"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target_dir)], check=True, capture_output=True)

    st = os.lstat(junction)
    assert fb.is_reparse_point(st)
    with pytest.raises(OSError) as exc_info:
        with fb.iter_dir_nofollow(junction):
            pass
    assert exc_info.value.errno == errno.ELOOP

    # token_ledger._files records the junction as a failure and never traverses into target_dir.
    failures: list[object] = []
    found = list(token_ledger._files(scan_root, failures.append))
    assert found == []
    assert len(failures) == 1
