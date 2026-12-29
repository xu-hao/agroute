"""Cross-platform file lock tests (native POSIX / Win32 backend and injectable Win32 seam).

Keep this module free of Unix-only imports so it runs unmodified on native Windows CI.
"""

from __future__ import annotations

import ctypes
from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agroute import files, proc_locks, state, usage
from agroute.validation import AgRouteError


# ---------------------------------------------------------------------------
# Subprocess helper for real cross-process lock verification
# ---------------------------------------------------------------------------

_CHILD_LOCK_SCRIPT = """
import json, os, sys
from pathlib import Path
from agroute import proc_locks, usage

mode = sys.argv[1]
lock_path = Path(sys.argv[2])
open_mode = sys.argv[3]

if mode == "probe":
    handle = usage._open_usage_probe_lock(lock_path)
    assert handle is not None, "failed to open usage probe lock"
    proc_locks.lock_file(handle, shared=False)
    usage._write_lock_record(handle, failure=None, final=False)
    rec = usage._read_lock_record(handle)
    print(json.dumps({"event": "locked", "id": rec.get("id")}), flush=True)
    for line in sys.stdin:
        cmd = line.strip()
        if cmd == "write_final":
            wait = json.loads(sys.argv[4]) if len(sys.argv) > 4 else None
            usage._write_lock_record(handle, failure="provider probe failed", final=True, wait=wait)
            rec2 = usage._read_lock_record(handle)
            print(json.dumps({"event": "written", "id": rec2.get("id")}), flush=True)
        elif cmd == "release":
            proc_locks.unlock_file(handle)
            print(json.dumps({"event": "released"}), flush=True)
        elif cmd == "exit":
            break
    handle.close()
elif mode == "try_lock":
    shared = sys.argv[4] == "shared"
    with lock_path.open(open_mode) as handle:
        try:
            proc_locks.lock_file(handle, shared=shared)
        except BlockingIOError:
            print("CONTENDED", flush=True)
        else:
            proc_locks.unlock_file(handle)
            print("ACQUIRED", flush=True)
else:
    shared = mode == "shared"
    handle = lock_path.open(open_mode)
    proc_locks.lock_file(handle, shared=shared)
    print("LOCKED", flush=True)
    for line in sys.stdin:
        cmd = line.strip()
        if cmd == "release":
            proc_locks.unlock_file(handle)
            print("RELEASED", flush=True)
        elif cmd == "exit":
            break
    handle.close()
"""


def _spawn_lock_child(*args: str, cwd: Path | None = None) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD_LOCK_SCRIPT, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
    )


def _stop_child(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _probe_child_lock_attempt(lock_path: Path, *, open_mode: str = "rb", shared: bool = False) -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _CHILD_LOCK_SCRIPT,
            "try_lock",
            str(lock_path),
            open_mode,
            "shared" if shared else "exclusive",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# Stateful Win32 byte-range lock simulator for Linux + cross-platform tests
# ---------------------------------------------------------------------------


class _FakeWin32LockEnv:
    """In-memory simulator of Win32 LockFileEx / UnlockFileEx semantics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fd_to_handle: dict[int, int] = {}
        self._handle_to_file: dict[int, tuple[int, int]] = {}
        self._next_handle = 0x100
        # file_key -> list of (os_handle, start, end, exclusive)
        self._ranges: dict[tuple[int, int], list[tuple[int, int, int, bool]]] = {}
        self._last_error = threading.local()
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.forced_lock_error: int | None = None
        self.forced_unlock_error: int | None = None
        self.forced_osfhandle: int | None = None

    def _set_error(self, code: int) -> None:
        self._last_error.code = code

    def get_last_error(self) -> int:
        return int(getattr(self._last_error, "code", 0))

    def get_osfhandle(self, fd: int) -> int:
        if self.forced_osfhandle is not None:
            return self.forced_osfhandle
        st = os.fstat(fd)
        file_key = (st.st_dev, st.st_ino)
        with self._lock:
            existing = self._fd_to_handle.get(fd)
            if existing is not None and self._handle_to_file.get(existing) == file_key:
                return existing
            handle = self._next_handle
            self._next_handle += 4
            self._fd_to_handle[fd] = handle
            self._handle_to_file[handle] = file_key
            return handle

    @staticmethod
    def _overlapped_fields(overlapped_ptr) -> tuple[int, int, int, int, object]:
        ov = overlapped_ptr.contents
        return (ov.Internal, ov.InternalHigh, ov.Offset, ov.OffsetHigh, ov.hEvent)

    def lock_file_ex(
        self,
        hfile: int,
        flags: int,
        reserved: int,
        len_low: int,
        len_high: int,
        overlapped_ptr,
    ) -> int:
        internal, internal_high, off_low, off_high, h_event = self._overlapped_fields(overlapped_ptr)
        offset = (off_high << 32) | off_low
        length = (len_high << 32) | len_low
        self.calls.append(
            (
                "LockFileEx",
                {
                    "hfile": hfile,
                    "flags": flags,
                    "reserved": reserved,
                    "len_low": len_low,
                    "len_high": len_high,
                    "offset_low": off_low,
                    "offset_high": off_high,
                    "offset": offset,
                    "length": length,
                    "internal": internal,
                    "internal_high": internal_high,
                    "h_event": h_event,
                },
            )
        )
        assert reserved == 0, f"dwReserved must be 0, got {reserved}"
        assert internal == 0 and internal_high == 0 and h_event is None
        if self.forced_lock_error is not None:
            self._set_error(self.forced_lock_error)
            return 0
        exclusive = bool(flags & proc_locks.LOCKFILE_EXCLUSIVE_LOCK)
        start, end = offset, offset + length
        with self._lock:
            file_key = self._handle_to_file.get(hfile)
            if file_key is None:
                self._set_error(proc_locks.ERROR_INVALID_HANDLE)
                return 0
            entries = self._ranges.setdefault(file_key, [])
            for holder, h_start, h_end, h_excl in entries:
                if not (start < h_end and h_start < end):
                    continue
                if holder == hfile:
                    if exclusive or h_excl:
                        self._set_error(proc_locks.ERROR_LOCK_VIOLATION)
                        return 0
                elif exclusive or h_excl:
                    self._set_error(proc_locks.ERROR_LOCK_VIOLATION)
                    return 0
            entries.append((hfile, start, end, exclusive))
            return 1

    def unlock_file_ex(
        self,
        hfile: int,
        reserved: int,
        len_low: int,
        len_high: int,
        overlapped_ptr,
    ) -> int:
        internal, internal_high, off_low, off_high, h_event = self._overlapped_fields(overlapped_ptr)
        offset = (off_high << 32) | off_low
        length = (len_high << 32) | len_low
        self.calls.append(
            (
                "UnlockFileEx",
                {
                    "hfile": hfile,
                    "reserved": reserved,
                    "len_low": len_low,
                    "len_high": len_high,
                    "offset_low": off_low,
                    "offset_high": off_high,
                    "offset": offset,
                    "length": length,
                    "internal": internal,
                    "internal_high": internal_high,
                    "h_event": h_event,
                },
            )
        )
        assert reserved == 0, f"dwReserved must be 0, got {reserved}"
        assert internal == 0 and internal_high == 0 and h_event is None
        if self.forced_unlock_error is not None:
            self._set_error(self.forced_unlock_error)
            return 0
        start, end = offset, offset + length
        with self._lock:
            file_key = self._handle_to_file.get(hfile)
            if file_key is None:
                self._set_error(proc_locks.ERROR_INVALID_HANDLE)
                return 0
            entries = self._ranges.get(file_key, [])
            for idx, (holder, h_start, h_end, _h_excl) in enumerate(entries):
                if holder == hfile and h_start == start and h_end == end:
                    entries.pop(idx)
                    return 1
            self._set_error(proc_locks.ERROR_NOT_LOCKED)
            return 0

    def release_fd(self, fd: int) -> None:
        with self._lock:
            hfile = self._fd_to_handle.pop(fd, None)
            if hfile is None:
                return
            file_key = self._handle_to_file.pop(hfile, None)
            if file_key is not None and file_key in self._ranges:
                self._ranges[file_key] = [entry for entry in self._ranges[file_key] if entry[0] != hfile]

    def read_conflicts_for(self, fd: int, start: int, length: int) -> bool:
        """Return True if another handle holds a mandatory exclusive lock overlapping [start, start+length)."""
        st = os.fstat(fd)
        file_key = (st.st_dev, st.st_ino)
        end = start + length
        with self._lock:
            me = self._fd_to_handle.get(fd)
            for holder, h_start, h_end, h_excl in self._ranges.get(file_key, ()):
                if holder != me and h_excl and start < h_end and h_start < end:
                    return True
            return False

    def api(self) -> proc_locks.Win32LockApi:
        return proc_locks.Win32LockApi(
            get_osfhandle=self.get_osfhandle,
            lock_file_ex=self.lock_file_ex,
            unlock_file_ex=self.unlock_file_ex,
            get_last_error=self.get_last_error,
        )


def _minimal_state_config(state_root: Path, identity_path: Path, project_identity: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        state_root=state_root,
        identity_path=identity_path,
        project_identity=project_identity,
        agents={
            "claude": {"enabled": True, "usage_probe_cmd": []},
            "codex": {"enabled": False, "usage_probe_cmd": []},
            "agy": {"enabled": False, "usage_probe_cmd": []},
        },
    )


# ---------------------------------------------------------------------------
# 1. Real platform backend tests (POSIX on Linux/macOS, real Win32 on Windows)
# ---------------------------------------------------------------------------


def test_real_backend_shared_and_exclusive_contention_across_independent_handles(tmp_path: Path) -> None:
    lock_path = tmp_path / "sample.lock"
    with lock_path.open("a+b") as h1, lock_path.open("a+b") as h2, lock_path.open("a+b") as h3:
        # Exclusive blocks both exclusive and shared on independent handles.
        proc_locks.lock_file(h1, shared=False)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h2, shared=False)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h2, shared=True)

        # Locking the sentinel byte does not extend logical file size.
        assert os.fstat(h1.fileno()).st_size == 0

        proc_locks.unlock_file(h1)
        # Idempotent unlock on an already-unlocked valid handle.
        proc_locks.unlock_file(h1)

        # Multiple shared locks coexist while blocking exclusive acquisition.
        proc_locks.lock_file(h1, shared=True)
        proc_locks.lock_file(h2, shared=True)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h3, shared=False)

        # Releasing one shared holder still leaves h2 blocking exclusive.
        proc_locks.unlock_file(h1)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h3, shared=False)

        # Releasing the last shared holder allows exclusive acquisition.
        proc_locks.unlock_file(h2)
        proc_locks.lock_file(h3, shared=False)
        proc_locks.unlock_file(h3)


def test_real_backend_releases_lock_on_exception(tmp_path: Path) -> None:
    lock_path = tmp_path / "release.lock"
    with lock_path.open("a+b") as h1, lock_path.open("a+b") as h2:
        for shared in (False, True):
            with pytest.raises(RuntimeError, match="boom"):
                with proc_locks.file_lock(h1, shared=shared):
                    with pytest.raises(BlockingIOError):
                        proc_locks.lock_file(h2, shared=False)
                    raise RuntimeError("boom")
            proc_locks.lock_file(h2, shared=False)
            proc_locks.unlock_file(h2)

        with pytest.raises(RuntimeError, match="files-boom"):
            with files.locked(h1, lock_path):
                with pytest.raises(BlockingIOError):
                    proc_locks.lock_file(h2, shared=False)
                raise RuntimeError("files-boom")

        # Released both OS lock and thread alias registry.
        with files.locked(h1, lock_path):
            pass
        proc_locks.lock_file(h2, shared=False)
        proc_locks.unlock_file(h2)


def test_real_backend_cross_process_contention_and_retry_after_release(tmp_path: Path) -> None:
    lock_path = tmp_path / "cross_proc.lock"

    # Exclusive holder blocks both exclusive and shared, then retry succeeds after release.
    child = _spawn_lock_child("exclusive", str(lock_path), "a+b")
    try:
        assert child.stdout is not None and child.stdin is not None
        assert child.stdout.readline().strip() == "LOCKED"
        with lock_path.open("a+b") as parent_h:
            with pytest.raises(BlockingIOError):
                proc_locks.lock_file(parent_h, shared=False)
            with pytest.raises(BlockingIOError):
                proc_locks.lock_file(parent_h, shared=True)

            acquired = threading.Event()
            errors: list[BaseException] = []

            def wait_for_lock() -> None:
                try:
                    with files.locked(parent_h, lock_path, seconds=10.0):
                        acquired.set()
                except BaseException as exc:  # pragma: no cover - diagnostic capture
                    errors.append(exc)

            worker = threading.Thread(target=wait_for_lock)
            worker.start()
            time.sleep(0.05)
            assert not acquired.is_set()

            child.stdin.write("release\n")
            child.stdin.flush()
            assert child.stdout.readline().strip() == "RELEASED"

            worker.join(timeout=15.0)
            assert not worker.is_alive()
            assert not errors
            assert acquired.is_set()
    finally:
        _stop_child(child)

    # Shared holder permits another process's shared lock while blocking exclusive.
    shared_child = _spawn_lock_child("shared", str(lock_path), "a+b")
    try:
        assert shared_child.stdout is not None and shared_child.stdin is not None
        assert shared_child.stdout.readline().strip() == "LOCKED"
        with lock_path.open("a+b") as parent_h:
            proc_locks.lock_file(parent_h, shared=True)
            proc_locks.unlock_file(parent_h)
            with pytest.raises(BlockingIOError):
                proc_locks.lock_file(parent_h, shared=False)

            shared_child.stdin.write("release\n")
            shared_child.stdin.flush()
            assert shared_child.stdout.readline().strip() == "RELEASED"

            proc_locks.lock_file(parent_h, shared=False)
            proc_locks.unlock_file(parent_h)
    finally:
        _stop_child(shared_child)


@pytest.mark.parametrize("how", ["exit", "kill"])
def test_real_backend_cross_process_retry_after_exit_or_kill(tmp_path: Path, how: str) -> None:
    lock_path = tmp_path / f"proc_{how}.lock"
    child = _spawn_lock_child("exclusive", str(lock_path), "a+b")
    try:
        assert child.stdout is not None and child.stdin is not None
        assert child.stdout.readline().strip() == "LOCKED"
        with lock_path.open("a+b") as parent_h:
            with pytest.raises(BlockingIOError):
                proc_locks.lock_file(parent_h, shared=False)
            if how == "exit":
                child.stdin.write("exit\n")
                child.stdin.flush()
            else:
                child.kill()
            child.wait(timeout=30)

            with files.locked(parent_h, lock_path, seconds=5.0):
                assert _probe_child_lock_attempt(lock_path, open_mode="a+b") == "CONTENDED"
            assert _probe_child_lock_attempt(lock_path, open_mode="a+b") == "ACQUIRED"
    finally:
        _stop_child(child)


def test_real_backend_files_locked_timeout_reports_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "busy.lock"
    child = _spawn_lock_child("exclusive", str(lock_path), "a+b")
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "LOCKED"
        with lock_path.open("a+b") as parent_h:
            with pytest.raises(AgRouteError, match="another process holds") as exc_info:
                with files.locked(parent_h, lock_path, seconds=0.05):
                    pass
            assert str(lock_path) in str(exc_info.value)
    finally:
        _stop_child(child)


def test_real_backend_same_file_alias_hardlink_and_zero_inode_fallback(tmp_path: Path, monkeypatch) -> None:
    lock_a = tmp_path / "project.lock"
    lock_b = tmp_path / "usage.lock"
    lock_a.write_bytes(b"")
    os.link(lock_a, lock_b)

    with lock_a.open("a+b") as ha, lock_b.open("a+b") as hb:
        t0 = time.monotonic()
        with files.locked(ha, lock_a, seconds=30.0):
            with pytest.raises(AgRouteError, match="is the same file as another lock file"):
                with files.locked(hb, lock_b, seconds=30.0):
                    pass
        assert time.monotonic() - t0 < 5.0

    # Zero-inode fallback: distinct paths must not collide, while equivalent realpaths do.
    lock_c = tmp_path / "distinct_c.lock"
    lock_d = tmp_path / "distinct_d.lock"
    real_fstat = os.fstat

    def zero_ino_fstat(fd: int):
        st = real_fstat(fd)
        return SimpleNamespace(st_dev=st.st_dev, st_ino=0, st_mode=st.st_mode, st_size=st.st_size)

    monkeypatch.setattr(os, "fstat", zero_ino_fstat)
    alias_c = tmp_path / "sub" / ".." / "distinct_c.lock"
    (tmp_path / "sub").mkdir()
    with lock_c.open("a+b") as hc, lock_d.open("a+b") as hd, alias_c.open("a+b") as h_alias:
        with files.locked(hc, lock_c, seconds=1.0):
            with files.locked(hd, lock_d, seconds=1.0):
                pass
            with pytest.raises(AgRouteError, match="is the same file as another lock file"):
                with files.locked(h_alias, alias_c, seconds=1.0):
                    pass


def test_real_backend_readonly_handle_and_state_identity_locked(tmp_path: Path, monkeypatch) -> None:
    meta_dir = tmp_path / "git-meta"
    meta_dir.mkdir()
    state_root = tmp_path / "selected-state"
    state_root.mkdir()
    project_id = "0123456789abcdef0123456789abcdef"
    identity_path = meta_dir / "agroute-project.json"
    identity_lock = meta_dir / "agroute-project.lock"
    identity_path.write_text(
        json.dumps({"format": "agroute-project-v1", "id": project_id}) + "\n",
        encoding="utf-8",
    )
    identity_lock.write_bytes(b"")

    # Direct read-only handle ("rb" -> GENERIC_READ on Windows) supports exclusive locking.
    with identity_lock.open("rb") as ro1, identity_lock.open("rb") as ro2:
        proc_locks.lock_file(ro1, shared=False)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(ro2, shared=False)
        assert _probe_child_lock_attempt(identity_lock, open_mode="rb") == "CONTENDED"
        proc_locks.unlock_file(ro1)
        assert _probe_child_lock_attempt(identity_lock, open_mode="rb") == "ACQUIRED"

    # Case A: read-only identity lock file even when _is_writable_dir reports True (Windows ACL / READONLY case).
    os.chmod(identity_lock, 0o444)
    try:
        cfg = _minimal_state_config(state_root, identity_path, project_identity=project_id)
        with state.identity_locked(cfg):
            assert _probe_child_lock_attempt(identity_lock, open_mode="rb") == "CONTENDED"
        assert _probe_child_lock_attempt(identity_lock, open_mode="rb") == "ACQUIRED"

        # Case B: _is_writable_dir reports False and identity lock exists -> read-only open of identity_lock.
        monkeypatch.setattr(state, "_is_writable_dir", lambda _p: False)
        with state.identity_locked(cfg):
            assert _probe_child_lock_attempt(identity_lock, open_mode="rb") == "CONTENDED"
        assert _probe_child_lock_attempt(identity_lock, open_mode="rb") == "ACQUIRED"
    finally:
        os.chmod(identity_lock, 0o600)

    # Case C: _is_writable_dir reports False and identity lock does not exist -> falls back to state_root/project.lock.
    identity_lock.unlink()
    cfg = _minimal_state_config(state_root, identity_path, project_identity=project_id)
    with state.identity_locked(cfg):
        fallback_lock = state_root / "project.lock"
        assert fallback_lock.is_file()
        assert _probe_child_lock_attempt(fallback_lock, open_mode="a+b") == "CONTENDED"
    assert _probe_child_lock_attempt(state_root / "project.lock", open_mode="a+b") == "ACQUIRED"


def test_real_backend_usage_probe_lock_preserves_concurrent_reads_and_wait_record(
    tmp_path: Path, monkeypatch
) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    cfg = _minimal_state_config(state_root, tmp_path / "project.json")
    lock_path = usage._usage_probe_lock_path(cfg, "claude")
    assert lock_path is not None

    now_dt = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
    wait_fields = usage.failed_check_wait(now_dt, 2)
    child = _spawn_lock_child("probe", str(lock_path), "r+b", json.dumps(wait_fields))
    try:
        assert child.stdout is not None and child.stdin is not None
        first_msg = json.loads(child.stdout.readline())
        assert first_msg["event"] == "locked" and isinstance(first_msg["id"], str)

        # While the child holds the exclusive lock, lock acquisition contends,
        # yet concurrent readers still read the bounded result record cleanly.
        with lock_path.open("rb") as probe_h:
            with pytest.raises(BlockingIOError):
                proc_locks.lock_file(probe_h, shared=False)
            assert usage._read_lock_record(probe_h).get("id") == first_msg["id"]
        assert usage.read_usage_probe_record(cfg, "claude").get("id") == first_msg["id"]

        # Start a waiter that polls while the child keeps holding the exclusive lock.
        result: dict[str, object] = {}

        def run_waiter() -> None:
            with usage._acquire_usage_probe_locks(
                cfg,
                ["claude"],
                notify_wait=False,
                accept_results=True,
                final_only=True,
            ) as locks:
                result["locked"] = locks.is_locked("claude")
                result["reused_failure"] = locks.reused_failure("claude")

        waiter = threading.Thread(target=run_waiter)
        waiter.start()
        time.sleep(0.15)
        assert waiter.is_alive()

        # Child overwrites the bounded record while still holding the exclusive lock.
        child.stdin.write("write_final\n")
        child.stdin.flush()
        second_msg = json.loads(child.stdout.readline())
        assert second_msg["event"] == "written" and second_msg["id"] != first_msg["id"]

        # Waiter observes the final failure while child STILL owns the lock.
        waiter.join(timeout=15.0)
        assert not waiter.is_alive()
        assert result == {"locked": False, "reused_failure": "provider probe failed"}

        # Freshness / automatic wait metadata remains readable while still locked.
        rec = usage.read_usage_probe_record(cfg, "claude")
        assert rec["id"] == second_msg["id"]
        due, failures = usage.recorded_wait(rec, now_dt + timedelta(seconds=10))
        assert failures == 2
        assert due == now_dt + timedelta(seconds=120)
        assert lock_path.stat().st_size < 4096

        child.stdin.write("release\n")
        child.stdin.flush()
        assert json.loads(child.stdout.readline())["event"] == "released"
    finally:
        _stop_child(child)


def test_real_backend_lock_file_open_preserves_regular_and_link_checks(tmp_path: Path, monkeypatch) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    cfg = _minimal_state_config(state_root, tmp_path / "project.json")

    # Directory is rejected by both open helpers and read_usage_probe_record.
    dir_lock = tmp_path / "dir.lock"
    dir_lock.mkdir()
    assert usage._open_usage_probe_lock(dir_lock) is None
    assert usage._open_usage_probe_lock_no_nofollow(dir_lock) is None

    # Read-only regular file is skipped for write-lock opens but still readable as a record.
    ro_lock = usage._usage_probe_lock_path(cfg, "claude")
    assert ro_lock is not None
    ro_lock.parent.mkdir(parents=True, exist_ok=True)
    ro_lock.write_text(json.dumps({"id": "ro-1", "failure": None, "final": True}), encoding="utf-8")
    os.chmod(ro_lock, 0o444)
    try:
        assert usage._open_usage_probe_lock(ro_lock) is None
        assert usage._open_usage_probe_lock_no_nofollow(ro_lock) is None
        assert usage.read_usage_probe_record(cfg, "claude")["id"] == "ro-1"
    finally:
        os.chmod(ro_lock, 0o600)
        ro_lock.unlink()

    # files.read_regular preserves exact bytes (including CRLF and Ctrl+Z) and rejects dirs.
    raw_file = tmp_path / "binary.dat"
    raw_bytes = b"line1\r\n\x1aline2\n"
    raw_file.write_bytes(raw_bytes)
    assert files.read_regular(raw_file) == raw_bytes
    with pytest.raises(OSError) as dir_exc:
        files.read_regular(dir_lock)
    assert dir_exc.value.errno == errno.EINVAL

    # Symlinks (existing target and dangling) must never be followed or created.
    target = tmp_path / "target.txt"
    target.write_text("preserve\n", encoding="utf-8")
    symlink_existing = tmp_path / "link_existing.lock"
    symlink_dangling = tmp_path / "link_dangling.lock"
    dangling_target = tmp_path / "must_not_exist.txt"
    try:
        symlink_existing.symlink_to(target)
        symlink_dangling.symlink_to(dangling_target)
    except OSError:
        if sys.platform != "win32":
            raise
    else:
        assert usage._open_usage_probe_lock(symlink_existing) is None
        assert usage._open_usage_probe_lock_no_nofollow(symlink_existing) is None
        assert target.read_text(encoding="utf-8") == "preserve\n"
        assert usage._open_usage_probe_lock(symlink_dangling) is None
        assert usage._open_usage_probe_lock_no_nofollow(symlink_dangling) is None
        assert not dangling_target.exists()

        # Also verify read_usage_probe_record refuses a symlink at the lock path.
        ro_lock.symlink_to(target)
        try:
            assert usage.read_usage_probe_record(cfg, "claude") == {}
        finally:
            ro_lock.unlink()

    # On POSIX, FIFOs are rejected without blocking by both open helpers.
    if hasattr(os, "mkfifo"):
        fifo_lock = tmp_path / "fifo.lock"
        os.mkfifo(fifo_lock)
        assert usage._open_usage_probe_lock(fifo_lock) is None
        assert usage._open_usage_probe_lock_no_nofollow(fifo_lock) is None


@pytest.mark.skipif(sys.platform != "win32", reason="exercises real Win32 kernel32.LockFileEx on Windows")
def test_windows_real_win32_backend_and_byte_range_isolation(tmp_path: Path) -> None:
    import msvcrt

    assert proc_locks._WIN32_LOCK_API is None
    api = proc_locks._active_win32_api(None)
    assert api is not None
    assert api.get_osfhandle is msvcrt.get_osfhandle
    assert api.get_last_error is ctypes.get_last_error

    probe_file = tmp_path / "win32_range.lock"
    payload = b'{"id":"win32-check","failure":null,"final":true}'
    probe_file.write_bytes(payload)

    with probe_file.open("r+b") as h1, probe_file.open("rb") as h2:
        # Locking byte 0 blocks concurrent reads on Windows (mandatory lock violation).
        proc_locks.lock_file(h1, shared=False, offset=0, length=1)
        try:
            with pytest.raises(OSError):
                os.lseek(h2.fileno(), 0, os.SEEK_SET)
                os.read(h2.fileno(), len(payload))
        finally:
            proc_locks.unlock_file(h1, offset=0, length=1)

        # Locking the sentinel byte at WIN32_LOCK_OFFSET keeps [0, 65536) readable
        # without growing the file's logical size.
        proc_locks.lock_file(h1, shared=False)
        try:
            with pytest.raises(BlockingIOError):
                proc_locks.lock_file(h2, shared=False)
            os.lseek(h2.fileno(), 0, os.SEEK_SET)
            assert os.read(h2.fileno(), 65536) == payload
            assert os.fstat(h1.fileno()).st_size == len(payload)
        finally:
            proc_locks.unlock_file(h1)


# ---------------------------------------------------------------------------
# 2. Injectable Win32 ctypes seam tests (exercised on Linux and Windows)
# ---------------------------------------------------------------------------


def test_win32_seam_flags_overlapped_and_64bit_range_encoding(tmp_path: Path) -> None:
    env = _FakeWin32LockEnv()
    api = env.api()
    lock_path = tmp_path / "seam.lock"

    with lock_path.open("a+b") as handle:
        proc_locks.lock_file(handle, shared=False, win32_api=api)
        proc_locks.unlock_file(handle, win32_api=api)
        proc_locks.lock_file(handle, shared=True, offset=0x1_0000_0002, length=0x2_0000_0003, win32_api=api)
        proc_locks.unlock_file(handle, offset=0x1_0000_0002, length=0x2_0000_0003, win32_api=api)

    assert len(env.calls) == 4
    op0, args0 = env.calls[0]
    assert op0 == "LockFileEx"
    assert args0["flags"] == (proc_locks.LOCKFILE_EXCLUSIVE_LOCK | proc_locks.LOCKFILE_FAIL_IMMEDIATELY)
    assert args0["offset_low"] == proc_locks.WIN32_LOCK_OFFSET
    assert args0["offset_high"] == 0
    assert args0["len_low"] == 1 and args0["len_high"] == 0

    op1, args1 = env.calls[1]
    assert op1 == "UnlockFileEx"
    assert args1["offset_low"] == proc_locks.WIN32_LOCK_OFFSET and args1["offset_high"] == 0
    assert args1["len_low"] == 1 and args1["len_high"] == 0

    op2, args2 = env.calls[2]
    assert op2 == "LockFileEx"
    assert args2["flags"] == proc_locks.LOCKFILE_FAIL_IMMEDIATELY
    assert args2["offset_low"] == 2 and args2["offset_high"] == 1
    assert args2["len_low"] == 3 and args2["len_high"] == 2

    op3, args3 = env.calls[3]
    assert op3 == "UnlockFileEx"
    assert args3["offset_low"] == 2 and args3["offset_high"] == 1
    assert args3["len_low"] == 3 and args3["len_high"] == 2

    # Input validation for ranges and descriptors.
    with lock_path.open("a+b") as handle:
        for bad_offset, bad_length in (
            (-1, 1),
            (0, 0),
            (0, -5),
            (1 << 64, 1),
            ((1 << 64) - 1, 2),
            (True, 1),
            (0, False),
        ):
            with pytest.raises(ValueError):
                proc_locks.lock_file(handle, offset=bad_offset, length=bad_length, win32_api=api)
    with pytest.raises(TypeError):
        proc_locks.lock_file(True, win32_api=api)
    with pytest.raises(TypeError):
        proc_locks.lock_file("not-a-handle", win32_api=api)
    with pytest.raises(OSError) as bad_fd:
        proc_locks.lock_file(-1, win32_api=api)
    assert bad_fd.value.errno == errno.EBADF


def test_win32_seam_shared_exclusive_contention_and_idempotent_unlock(tmp_path: Path) -> None:
    env = _FakeWin32LockEnv()
    api = env.api()
    lock_path = tmp_path / "seam_matrix.lock"

    with lock_path.open("a+b") as h1, lock_path.open("a+b") as h2, lock_path.open("a+b") as h3:
        proc_locks.lock_file(h1, shared=False, win32_api=api)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h2, shared=False, win32_api=api)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h2, shared=True, win32_api=api)

        # Bytes [0, 65536) remain free of mandatory lock overlap while sentinel byte is held.
        assert not env.read_conflicts_for(h2.fileno(), 0, usage._LOCK_RECORD_MAX_BYTES)
        assert env.read_conflicts_for(h2.fileno(), proc_locks.WIN32_LOCK_OFFSET, 1)

        proc_locks.unlock_file(h1, win32_api=api)
        # Second unlock gets ERROR_NOT_LOCKED and succeeds cleanly (idempotent).
        proc_locks.unlock_file(h1, win32_api=api)

        proc_locks.lock_file(h1, shared=True, win32_api=api)
        proc_locks.lock_file(h2, shared=True, win32_api=api)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h3, shared=False, win32_api=api)
        proc_locks.unlock_file(h1, win32_api=api)
        with pytest.raises(BlockingIOError):
            proc_locks.lock_file(h3, shared=False, win32_api=api)
        proc_locks.unlock_file(h2, win32_api=api)

        with pytest.raises(RuntimeError, match="seam-exc"):
            with proc_locks.file_lock(h3, shared=False, win32_api=api):
                with pytest.raises(BlockingIOError):
                    proc_locks.lock_file(h1, shared=False, win32_api=api)
                raise RuntimeError("seam-exc")
        proc_locks.lock_file(h1, shared=False, win32_api=api)
        proc_locks.unlock_file(h1, win32_api=api)


@pytest.mark.parametrize(
    ("winerror", "expected_type", "expected_errno"),
    [
        (proc_locks.ERROR_LOCK_VIOLATION, BlockingIOError, errno.EAGAIN),
        (proc_locks.ERROR_ACCESS_DENIED, PermissionError, errno.EACCES),
        (proc_locks.ERROR_SHARING_VIOLATION, PermissionError, errno.EACCES),
        (proc_locks.ERROR_WRITE_PROTECT, PermissionError, errno.EACCES),
        (proc_locks.ERROR_INVALID_HANDLE, OSError, errno.EBADF),
        (proc_locks.ERROR_INVALID_PARAMETER, OSError, errno.EINVAL),
        (proc_locks.ERROR_INVALID_FUNCTION, OSError, errno.EINVAL),
        (proc_locks.ERROR_NOT_ENOUGH_MEMORY, OSError, errno.ENOMEM),
        (proc_locks.ERROR_OUTOFMEMORY, OSError, errno.ENOMEM),
        (proc_locks.ERROR_SHARING_BUFFER_EXCEEDED, OSError, errno.ENOLCK),
        (proc_locks.ERROR_NO_SYSTEM_RESOURCES, OSError, errno.ENOLCK),
        (proc_locks.ERROR_IO_DEVICE, OSError, errno.EIO),
        (proc_locks.ERROR_CRC, OSError, errno.EIO),
        (proc_locks.ERROR_GEN_FAILURE, OSError, errno.EIO),
        (proc_locks.ERROR_UNEXP_NET_ERR, OSError, errno.EIO),
        (proc_locks.ERROR_NETNAME_DELETED, OSError, errno.EIO),
    ],
)
def test_win32_seam_distinguishes_contention_from_access_and_io_errors(
    tmp_path: Path,
    winerror: int,
    expected_type: type[OSError],
    expected_errno: int,
) -> None:
    env = _FakeWin32LockEnv()
    api = env.api()
    lock_path = tmp_path / "errors.lock"
    with lock_path.open("a+b") as handle:
        env.forced_lock_error = winerror
        with pytest.raises(expected_type) as exc_info:
            proc_locks.lock_file(handle, shared=False, win32_api=api)
        assert exc_info.value.errno == expected_errno
        if winerror != proc_locks.ERROR_LOCK_VIOLATION:
            assert not isinstance(exc_info.value, BlockingIOError)

        # UnlockFileEx also surfaces non-ERROR_NOT_LOCKED failures.
        env.forced_lock_error = None
        env.forced_unlock_error = winerror
        with pytest.raises(expected_type) as unlock_exc:
            proc_locks.unlock_file(handle, win32_api=api)
        assert unlock_exc.value.errno == expected_errno


def test_win32_seam_rejects_invalid_osfhandle_values(tmp_path: Path) -> None:
    env = _FakeWin32LockEnv()
    api = env.api()
    lock_path = tmp_path / "bad_handle.lock"
    invalid_unsigned = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
    with lock_path.open("a+b") as handle:
        for bogus in (0, -1, invalid_unsigned):
            env.forced_osfhandle = bogus
            with pytest.raises(OSError) as lock_exc:
                proc_locks.lock_file(handle, win32_api=api)
            assert lock_exc.value.errno == errno.EBADF
            assert not isinstance(lock_exc.value, BlockingIOError)
            with pytest.raises(OSError) as unlock_exc:
                proc_locks.unlock_file(handle, win32_api=api)
            assert unlock_exc.value.errno == errno.EBADF
    assert env.calls == []


def test_win32_seam_routes_files_locked_and_state_identity_locked(tmp_path: Path, monkeypatch) -> None:
    env = _FakeWin32LockEnv()
    monkeypatch.setattr(proc_locks, "_WIN32_LOCK_API", env.api())

    lock_path = tmp_path / "routed.lock"
    with lock_path.open("a+b") as h1, lock_path.open("a+b") as h2:
        # Retry succeeds once the first handle releases through Win32 UnlockFileEx.
        proc_locks.lock_file(h1, shared=False)

        def release_soon() -> None:
            time.sleep(0.05)
            proc_locks.unlock_file(h1)

        releaser = threading.Thread(target=release_soon)
        releaser.start()
        with files.locked(h2, lock_path, seconds=2.0):
            pass
        releaser.join(timeout=5.0)
        assert any(op == "LockFileEx" for op, _ in env.calls)
        assert any(op == "UnlockFileEx" for op, _ in env.calls)

        # Access and I/O errors propagate immediately without retrying until timeout.
        for code, exc_type in (
            (proc_locks.ERROR_ACCESS_DENIED, PermissionError),
            (proc_locks.ERROR_IO_DEVICE, OSError),
        ):
            env.calls.clear()
            env.forced_lock_error = code
            t0 = time.monotonic()
            with pytest.raises(exc_type):
                with files.locked(h2, lock_path, seconds=5.0):
                    pass
            assert time.monotonic() - t0 < 1.0
            assert len(env.calls) == 1
        env.forced_lock_error = None

    # state.identity_locked works through the Win32 seam, including read-only project metadata.
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    state_root = tmp_path / "state"
    state_root.mkdir()
    project_id = "fedcba9876543210fedcba9876543210"
    identity_path = meta_dir / "agroute-project.json"
    identity_lock = meta_dir / "agroute-project.lock"
    identity_path.write_text(
        json.dumps({"format": "agroute-project-v1", "id": project_id}) + "\n",
        encoding="utf-8",
    )
    identity_lock.write_bytes(b"")
    os.chmod(identity_lock, 0o444)
    try:
        cfg = _minimal_state_config(state_root, identity_path, project_identity=project_id)
        env.calls.clear()
        with state.identity_locked(cfg):
            with identity_lock.open("rb") as contender:
                with pytest.raises(BlockingIOError):
                    proc_locks.lock_file(contender, shared=False)
        assert [op for op, _ in env.calls[:2]] == ["LockFileEx", "LockFileEx"]
        assert env.calls[-1][0] == "UnlockFileEx"
    finally:
        os.chmod(identity_lock, 0o600)


def test_win32_seam_routes_usage_probe_locks_and_separates_non_contention_errors(
    tmp_path: Path, monkeypatch
) -> None:
    env = _FakeWin32LockEnv()
    monkeypatch.setattr(proc_locks, "_WIN32_LOCK_API", env.api())

    spool = tmp_path / "spool"
    spool.mkdir()
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    cfg = _minimal_state_config(state_root, tmp_path / "project.json")
    lock_path = usage._usage_probe_lock_path(cfg, "claude")
    assert lock_path is not None

    # 1. Contention polls while reading the bounded record outside the sentinel byte.
    holder = usage._open_usage_probe_lock(lock_path)
    assert holder is not None
    try:
        proc_locks.lock_file(holder, shared=False)
        usage._write_lock_record(holder, failure=None, final=False)

        outcome: dict[str, object] = {}

        def waiter_fn() -> None:
            with usage._acquire_usage_probe_locks(
                cfg,
                ["claude"],
                notify_wait=False,
                accept_results=True,
                final_only=True,
            ) as locks:
                outcome["locked"] = locks.is_locked("claude")
                outcome["failure"] = locks.reused_failure("claude")

        waiter = threading.Thread(target=waiter_fn)
        waiter.start()
        time.sleep(0.08)
        assert waiter.is_alive()

        # Verify simulator confirms [0, 65536) is unblocked for another handle while locked.
        with lock_path.open("rb") as observer:
            assert not env.read_conflicts_for(observer.fileno(), 0, usage._LOCK_RECORD_MAX_BYTES)
            assert env.read_conflicts_for(observer.fileno(), proc_locks.WIN32_LOCK_OFFSET, 1)

        usage._write_lock_record(holder, failure="win32 seam shared failure", final=True)
        waiter.join(timeout=10.0)
        assert not waiter.is_alive()
        assert outcome == {"locked": False, "failure": "win32 seam shared failure"}
    finally:
        proc_locks.unlock_file(holder)
        holder.close()

    # 2. Access and I/O errors drop locking immediately rather than waiting for probe timeout.
    for code in (proc_locks.ERROR_ACCESS_DENIED, proc_locks.ERROR_IO_DEVICE):
        env.forced_lock_error = code
        t0 = time.monotonic()
        with usage._acquire_usage_probe_locks(cfg, ["claude"], notify_wait=False) as locks:
            assert not locks.is_locked("claude")
            assert locks.reused_failure("claude") is None
        assert time.monotonic() - t0 < 2.0
    env.forced_lock_error = None


def test_linux_proc_locks_observation_stays_separate_from_win32_acquisition(
    tmp_path: Path, monkeypatch
) -> None:
    env = _FakeWin32LockEnv()
    monkeypatch.setattr(proc_locks, "_WIN32_LOCK_API", env.api())

    fake_proc = tmp_path / "fake-proc"
    fake_proc.mkdir()
    (fake_proc / "locks").write_text("1: FLOCK  ADVISORY  WRITE 123 00:01:42 0 EOF\n", encoding="utf-8")
    target = tmp_path / "observed.lock"
    target.write_bytes(b"")

    snap = proc_locks.read_proc_locks(fake_proc)
    assert snap is not None
    if hasattr(os, "major") and hasattr(os, "minor"):
        assert proc_locks.lock_held(target, snap) is False
    assert env.calls == []
