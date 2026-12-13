"""Read-only Linux lock observation shared by native trackers."""

from __future__ import annotations

import os
from pathlib import Path
import stat

_PROC_LOCKS_READ_CHUNK_BYTES = 64 * 1024
_PROC_LOCKS_ATOMIC_SINGLE_READ_MAX = 3584
_MAX_PROC_LOCKS_BYTES = 4 << 20


def _parse_lock_line_key(line: str) -> tuple[int, int, int] | None:
    """Extract `(major, minor, inode)` from a `/proc/locks` or `fdinfo` `lock:` line."""
    for field in line.split():
        parts = field.split(":")
        if len(parts) != 3:
            continue
        try:
            return (int(parts[0], 16), int(parts[1], 16), int(parts[2]))
        except ValueError:
            continue
    return None


def _proc_task_state(pid_dir: Path) -> str:
    """Return the single-letter task state from `<proc_root>/<pid>/stat`, or `""` if unavailable."""
    try:
        raw_stat = (pid_dir / "stat").read_text(encoding="utf-8", errors="replace")
        rp = raw_stat.rfind(")")
        if rp >= 0:
            rest = raw_stat[rp + 1 :].split()
            if rest:
                return rest[0]
    except OSError:
        pass
    return ""


class _ProcFdLockIndex:
    """Read-only per-scan `<proc_root>/<pid>/fd` + `fdinfo/<fd>` lock verifier immune to `/proc/locks` churn."""

    def __init__(
        self,
        *,
        my_uid: int | None,
        fds_by_dev_ino: dict[tuple[int, int], list[tuple[Path, str]]],
        inspected_any_pid: bool,
        unreadable_candidate: bool,
    ) -> None:
        self.my_uid = my_uid
        self.fds_by_dev_ino = fds_by_dev_ino
        self.inspected_any_pid = inspected_any_pid
        self.unreadable_candidate = unreadable_candidate

    @classmethod
    def build(cls, proc_root: Path) -> _ProcFdLockIndex:
        my_uid = os.geteuid() if hasattr(os, "geteuid") else None
        fds_by_dev_ino: dict[tuple[int, int], list[tuple[Path, str]]] = {}
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            return cls(
                my_uid=my_uid,
                fds_by_dev_ino=fds_by_dev_ino,
                inspected_any_pid=False,
                unreadable_candidate=True,
            )

        inspected_any_pid = False
        unreadable_candidate = False

        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                pid_st = entry.stat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                unreadable_candidate = True
                continue
            if my_uid is not None and pid_st.st_uid != my_uid:
                continue

            if _proc_task_state(entry) in ("Z", "X"):
                # Kernel `exit_files()` closes all FDs and releases flocks before `EXIT_ZOMBIE`.
                continue

            fd_dir = entry / "fd"
            try:
                fd_names = os.listdir(fd_dir)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                unreadable_candidate = True
                continue

            inspected_any_pid = True
            for fd_name in fd_names:
                fd_link = fd_dir / fd_name
                try:
                    target = os.readlink(fd_link)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    unreadable_candidate = True
                    continue
                if target.startswith(("socket:", "pipe:", "anon_inode:", "memfd:")):
                    continue
                try:
                    fd_st = fd_link.stat()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    unreadable_candidate = True
                    continue
                if not stat.S_ISREG(fd_st.st_mode):
                    continue
                fds_by_dev_ino.setdefault((fd_st.st_dev, fd_st.st_ino), []).append((entry, fd_name))

        return cls(
            my_uid=my_uid,
            fds_by_dev_ino=fds_by_dev_ino,
            inspected_any_pid=inspected_any_pid,
            unreadable_candidate=unreadable_candidate,
        )

    def confirm_lock_held(self, st: os.stat_result) -> bool | None:
        if self.my_uid is not None and st.st_uid != self.my_uid:
            return None
        want_key = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        want_ino = st.st_ino
        fdinfo_error = False

        for pid_dir, fd_name in self.fds_by_dev_ino.get((st.st_dev, st.st_ino), ()):
            fdinfo_path = pid_dir / "fdinfo" / fd_name
            try:
                fdinfo_text = fdinfo_path.read_text(encoding="ascii", errors="replace")
            except (FileNotFoundError, ProcessLookupError):
                if os.path.lexists(pid_dir / "fd" / fd_name):
                    fdinfo_error = True
                continue
            except OSError:
                fdinfo_error = True
                continue

            for line in fdinfo_text.splitlines():
                if not line.startswith("lock:"):
                    continue
                key = _parse_lock_line_key(line)
                if key is not None and (key == want_key or key[2] == want_ino):
                    return True

        if fdinfo_error or self.unreadable_candidate or not self.inspected_any_pid:
            return None
        return False


class ProcLocksSnapshot:
    """Observed `<proc_root>/locks` keys with lazy `<proc_root>/<pid>/fdinfo` absence verification."""

    def __init__(
        self,
        proc_root: Path,
        keys: set[tuple[int, int, int]],
        inodes: set[int],
        *,
        single_atomic_read: bool,
    ) -> None:
        self.proc_root = proc_root
        self.keys = keys
        self.inodes = inodes
        self.single_atomic_read = single_atomic_read
        self._fd_index: _ProcFdLockIndex | None = None

    def confirm_via_fdinfo(self, st: os.stat_result) -> bool | None:
        if self._fd_index is None:
            self._fd_index = _ProcFdLockIndex.build(self.proc_root)
        return self._fd_index.confirm_lock_held(st)


def read_proc_locks(proc_root: Path) -> ProcLocksSnapshot | None:
    """Read `<proc_root>/locks` up to `_MAX_PROC_LOCKS_BYTES`, or `None` if unreadable/truncated."""
    locks_path = proc_root / "locks"
    fd = -1
    chunk_count = 0
    total_bytes = 0
    chunks: list[bytes] = []
    try:
        fd = os.open(locks_path, os.O_RDONLY)
        while True:
            chunk = os.read(fd, _PROC_LOCKS_READ_CHUNK_BYTES)
            if not chunk:
                break
            chunk_count += 1
            total_bytes += len(chunk)
            if total_bytes > _MAX_PROC_LOCKS_BYTES:
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
        if data and not data.endswith(b"\n"):
            return None
        text = data.decode("ascii", errors="replace")
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    keys: set[tuple[int, int, int]] = set()
    inodes: set[int] = set()
    for line in text.splitlines():
        key = _parse_lock_line_key(line)
        if key is not None:
            keys.add(key)
            inodes.add(key[2])
    single_atomic_read = chunk_count == 0 or (
        chunk_count == 1 and total_bytes <= _PROC_LOCKS_ATOMIC_SINGLE_READ_MAX
    )
    return ProcLocksSnapshot(proc_root, keys, inodes, single_atomic_read=single_atomic_read)


def lock_held(lock_path: Path, locks: ProcLocksSnapshot | None) -> bool | None:
    """Return held, reliably absent, or unknown without acquiring a provider lock."""
    try:
        st = lock_path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if locks is None:
        return None
    key = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    if key in locks.keys:
        return True
    # Btrfs subvolumes can report a different device in stat() than in /proc/locks.
    same_device = any((k[0], k[1]) == (key[0], key[1]) for k in locks.keys)
    if not same_device and st.st_ino in locks.inodes:
        return True
    if locks.single_atomic_read:
        return False
    return locks.confirm_via_fdinfo(st)
