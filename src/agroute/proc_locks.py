"""Cross-platform file lock acquisition and read-only Linux lock observation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
import ctypes
import errno
from functools import cached_property
import os
from pathlib import Path
import stat
import sys
import time
from typing import NamedTuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows lacks fcntl
    fcntl = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Cross-platform file lock acquisition (POSIX flock / Win32 LockFileEx)
# ---------------------------------------------------------------------------

# Sentinel byte locked on Windows: 1 byte at 1 GiB (0x4000_0000), strictly above
# every lock-file payload (notably the 64 KiB usage probe result record at bytes
# [0, 65536)) and strictly below the signed 32-bit boundary (0x7FFF_FFFF).
# Win32 byte-range locks are mandatory for I/O on overlapping bytes, so placing
# the sentinel beyond EOF keeps payload reads and truncations unblocked while
# preserving cross-handle and cross-process mutual exclusion without extending
# the file's logical size.
WIN32_LOCK_OFFSET = 0x4000_0000
WIN32_LOCK_LENGTH = 1

LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

ERROR_INVALID_FUNCTION = 1
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_HANDLE = 6
ERROR_NOT_ENOUGH_MEMORY = 8
ERROR_OUTOFMEMORY = 14
ERROR_WRITE_PROTECT = 19
ERROR_CRC = 23
ERROR_GEN_FAILURE = 31
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
ERROR_SHARING_BUFFER_EXCEEDED = 36
ERROR_UNEXP_NET_ERR = 59
ERROR_NETNAME_DELETED = 64
ERROR_INVALID_PARAMETER = 87
ERROR_NOT_LOCKED = 158
ERROR_IO_DEVICE = 1117
ERROR_NO_SYSTEM_RESOURCES = 1450

_MAX_UINT64 = (1 << 64) - 1
_UINT32_MASK = 0xFFFF_FFFF
_ACCESS_WINERRORS = frozenset({ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_WRITE_PROTECT})
_EINVAL_WINERRORS = frozenset({ERROR_INVALID_FUNCTION, ERROR_INVALID_PARAMETER})
_ENOMEM_WINERRORS = frozenset({ERROR_NOT_ENOUGH_MEMORY, ERROR_OUTOFMEMORY})
_ENOLCK_WINERRORS = frozenset({ERROR_SHARING_BUFFER_EXCEEDED, ERROR_NO_SYSTEM_RESOURCES})


class _Overlapped(ctypes.Structure):
    """Win32 OVERLAPPED structure layout matching both x86 (20 B) and x64 (32 B)."""

    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


class Win32LockApi(NamedTuple):
    """Injectable Win32 handle lookup and LockFileEx/UnlockFileEx entry points."""

    get_osfhandle: Callable[[int], int]
    lock_file_ex: Callable[..., int]
    unlock_file_ex: Callable[..., int]
    get_last_error: Callable[[], int]


_WIN32_LOCK_API: Win32LockApi | None = None
_DEFAULT_WIN32_LOCK_API: Win32LockApi | None = None


def _default_win32_lock_api() -> Win32LockApi:
    global _DEFAULT_WIN32_LOCK_API
    if _DEFAULT_WIN32_LOCK_API is not None:
        return _DEFAULT_WIN32_LOCK_API
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    lock_file_ex = kernel32.LockFileEx
    lock_file_ex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_Overlapped),
    ]
    lock_file_ex.restype = ctypes.c_int

    unlock_file_ex = kernel32.UnlockFileEx
    unlock_file_ex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_Overlapped),
    ]
    unlock_file_ex.restype = ctypes.c_int

    _DEFAULT_WIN32_LOCK_API = Win32LockApi(
        get_osfhandle=msvcrt.get_osfhandle,
        lock_file_ex=lock_file_ex,
        unlock_file_ex=unlock_file_ex,
        get_last_error=ctypes.get_last_error,
    )
    return _DEFAULT_WIN32_LOCK_API


def _active_win32_api(win32_api: Win32LockApi | None) -> Win32LockApi | None:
    if win32_api is not None:
        return win32_api
    if _WIN32_LOCK_API is not None:
        return _WIN32_LOCK_API
    if sys.platform == "win32":
        return _default_win32_lock_api()
    return None


def _fileno(handle: object) -> int:
    if isinstance(handle, int) and not isinstance(handle, bool):
        fd = handle
    elif hasattr(handle, "fileno"):
        fd = int(handle.fileno())
    else:
        raise TypeError(f"expected a file descriptor or file object with fileno(), got {type(handle).__name__}")
    if fd < 0:
        raise OSError(errno.EBADF, "bad file descriptor")
    return fd


def _validate_byte_range(offset: int, length: int) -> tuple[int, int, int, int]:
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or offset > _MAX_UINT64:
        raise ValueError(f"offset must be an unsigned 64-bit integer, got {offset!r}")
    if not isinstance(length, int) or isinstance(length, bool) or length <= 0 or length > _MAX_UINT64:
        raise ValueError(f"length must be a positive unsigned 64-bit integer, got {length!r}")
    if offset + length > (1 << 64):
        raise ValueError("byte range exceeds 64-bit file offset space")
    return (
        offset & _UINT32_MASK,
        (offset >> 32) & _UINT32_MASK,
        length & _UINT32_MASK,
        (length >> 32) & _UINT32_MASK,
    )


def _win32_handle(api: Win32LockApi, fd: int) -> int:
    os_handle = api.get_osfhandle(fd)
    invalid_handle = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
    if (
        not isinstance(os_handle, int)
        or isinstance(os_handle, bool)
        or os_handle in (0, -1, invalid_handle)
    ):
        raise OSError(errno.EBADF, "invalid Win32 file handle")
    return os_handle


def _win32_lock_error(winerror: int, *, operation: str) -> OSError:
    """Translate a Win32 error code into a Python OSError preserving contention vs access/I/O."""
    if winerror == ERROR_LOCK_VIOLATION:
        return BlockingIOError(errno.EAGAIN, f"{operation} failed: lock contention (WinError {winerror})")
    if winerror in _ACCESS_WINERRORS:
        return PermissionError(errno.EACCES, f"{operation} failed: access denied (WinError {winerror})")
    if winerror == ERROR_INVALID_HANDLE:
        return OSError(errno.EBADF, f"{operation} failed: invalid file handle (WinError {winerror})")
    if winerror in _EINVAL_WINERRORS:
        return OSError(errno.EINVAL, f"{operation} failed: invalid parameter or unsupported handle (WinError {winerror})")
    if winerror in _ENOMEM_WINERRORS:
        return OSError(errno.ENOMEM, f"{operation} failed: out of memory (WinError {winerror})")
    if winerror in _ENOLCK_WINERRORS:
        return OSError(errno.ENOLCK, f"{operation} failed: lock table exhausted (WinError {winerror})")
    return OSError(errno.EIO, f"{operation} failed: I/O error (WinError {winerror})")


def lock_file(
    handle: object,
    *,
    shared: bool = False,
    offset: int = WIN32_LOCK_OFFSET,
    length: int = WIN32_LOCK_LENGTH,
    win32_api: Win32LockApi | None = None,
) -> None:
    """Acquire a non-blocking shared or exclusive lock on an open file descriptor or handle.

    Raises `BlockingIOError` on ordinary lock contention and a non-`BlockingIOError`
    `OSError` (such as `PermissionError`, `EBADF`, or `EIO`) on access or I/O failures.
    """
    fd = _fileno(handle)
    off_low, off_high, len_low, len_high = _validate_byte_range(offset, length)
    api = _active_win32_api(win32_api)
    if api is not None:
        os_handle = _win32_handle(api, fd)
        flags = LOCKFILE_FAIL_IMMEDIATELY | (0 if shared else LOCKFILE_EXCLUSIVE_LOCK)
        overlapped = _Overlapped(Offset=off_low, OffsetHigh=off_high, hEvent=None)
        if not api.lock_file_ex(os_handle, flags, 0, len_low, len_high, ctypes.pointer(overlapped)):
            raise _win32_lock_error(int(api.get_last_error()), operation="LockFileEx")
        return
    if fcntl is None:
        raise OSError(errno.ENOSYS, "file locking is unavailable on this platform")
    fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)


def unlock_file(
    handle: object,
    *,
    offset: int = WIN32_LOCK_OFFSET,
    length: int = WIN32_LOCK_LENGTH,
    win32_api: Win32LockApi | None = None,
) -> None:
    """Release a lock acquired on an open file descriptor or handle.

    Unlocking an already-unlocked valid handle is a no-op on both POSIX and Windows.
    """
    fd = _fileno(handle)
    off_low, off_high, len_low, len_high = _validate_byte_range(offset, length)
    api = _active_win32_api(win32_api)
    if api is not None:
        os_handle = _win32_handle(api, fd)
        overlapped = _Overlapped(Offset=off_low, OffsetHigh=off_high, hEvent=None)
        if not api.unlock_file_ex(os_handle, 0, len_low, len_high, ctypes.pointer(overlapped)):
            winerror = int(api.get_last_error())
            if winerror == ERROR_NOT_LOCKED:
                return
            raise _win32_lock_error(winerror, operation="UnlockFileEx")
        return
    if fcntl is None:
        raise OSError(errno.ENOSYS, "file locking is unavailable on this platform")
    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def file_lock(
    handle: object,
    *,
    shared: bool = False,
    offset: int = WIN32_LOCK_OFFSET,
    length: int = WIN32_LOCK_LENGTH,
    win32_api: Win32LockApi | None = None,
):
    """Acquire a non-blocking shared or exclusive lock and always release it on exit."""
    lock_file(handle, shared=shared, offset=offset, length=length, win32_api=win32_api)
    try:
        yield
    finally:
        unlock_file(handle, offset=offset, length=length, win32_api=win32_api)


# ---------------------------------------------------------------------------
# Read-only Linux kernel lock observation shared by native trackers
# ---------------------------------------------------------------------------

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

            # Plain strings: one path object per open file of every process costs more than the reads.
            fd_dir = f"{entry}/fd"
            try:
                fd_names = os.listdir(fd_dir)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                unreadable_candidate = True
                continue

            inspected_any_pid = True
            for fd_name in fd_names:
                fd_link = f"{fd_dir}/{fd_name}"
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
                    fd_st = os.stat(fd_link)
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

    def confirm_lock_held(self, st: os.stat_result, locks: ProcLocksSnapshot) -> bool | None:
        if st.st_uid != self.my_uid:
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

        if fdinfo_error:
            return None
        if self.unreadable_candidate or not self.inspected_any_pid:
            return locks.confirm_via_rereads(st)
        return False


class _LocksRead(NamedTuple):
    raw: bytes
    chunks: tuple[bytes, ...]
    is_live_procfs: bool

    @property
    def single_atomic_read(self) -> bool:
        return len(self.chunks) <= 1 and len(self.raw) <= _PROC_LOCKS_ATOMIC_SINGLE_READ_MAX


def _strip_line_numbers(raw: bytes) -> list[str]:
    entries = []
    for line in raw.decode("ascii", "replace").splitlines():
        _, separator, entry = line.partition(":")
        entries.append((entry if separator else line).strip())
    return entries


def _prefix_preserved(previous: _LocksRead, current: _LocksRead) -> bool:
    """Check for losses before a seq_file boundary that could have skipped a lock."""
    if current.raw == previous.raw:
        return True
    prefix = previous.chunks[:-1]
    if not prefix or not all(chunk.endswith(b"\n") for chunk in prefix):
        return False
    # A duplicate in the last chunk must not mask a loss from an earlier chunk.
    entries = set(_strip_line_numbers(b"".join(prefix)))
    before = Counter(_strip_line_numbers(previous.raw))
    after = Counter(_strip_line_numbers(current.raw))
    return all(after[entry] >= before[entry] for entry in entries)


class _ObservedLocks:
    def __init__(self, raw: bytes) -> None:
        self.keys: set[tuple[int, int, int]] = set()
        self.inodes: set[int] = set()
        for line in raw.decode("ascii", errors="replace").splitlines():
            key = _parse_lock_line_key(line)
            if key is not None:
                self.keys.add(key)
                self.inodes.add(key[2])

    def contains(self, st: os.stat_result) -> bool:
        device = (os.major(st.st_dev), os.minor(st.st_dev))
        if (*device, st.st_ino) in self.keys:
            return True
        # Btrfs subvolumes can report a different device in stat() than in /proc/locks.
        return st.st_ino in self.inodes and not any(k[:2] == device for k in self.keys)


class ProcLocksSnapshot(_ObservedLocks):
    """One scan's initial observations and lazy verification of multi-chunk misses."""

    def __init__(self, proc_root: Path, first: _LocksRead) -> None:
        self.proc_root = proc_root
        self.first = first
        super().__init__(first.raw)
        self.single_atomic_read = first.single_atomic_read
        self.is_live_procfs = first.is_live_procfs
        self._fd_index: _ProcFdLockIndex | None = None

    def confirm_via_fdinfo(self, st: os.stat_result) -> bool | None:
        if self._fd_index is None:
            self._fd_index = _ProcFdLockIndex.build(self.proc_root)
        return self._fd_index.confirm_lock_held(st, self)

    @cached_property
    def _rereads(self) -> tuple[list[_ObservedLocks], bool]:
        # Keep later evidence separate so another file cannot bypass its UID or fdinfo checks.
        # Match btrfs device visibility per pass, even if a device appears in a later pass.
        passes: list[bytes] = []
        stable = False
        previous = self.first
        for attempt in range(20):
            if attempt >= 4:
                time.sleep(0.002)
            current = _read_locks_once(self.proc_root / "locks")
            if current is None or not current.is_live_procfs:
                break
            # Include the stabilizing pass too. A recovered lock always wins.
            passes.append(current.raw)
            if current.single_atomic_read or _prefix_preserved(previous, current):
                stable = True
                break
            previous = current
        return [_ObservedLocks(raw) for raw in passes], stable

    def confirm_via_rereads(self, st: os.stat_result) -> bool | None:
        if not self.is_live_procfs:
            return None
        observed, stable = self._rereads
        if any(snapshot.contains(st) for snapshot in observed):
            return True
        return False if stable else None


def _read_locks_once(locks_path: Path) -> _LocksRead | None:
    fd = -1
    total_bytes = 0
    chunks: list[bytes] = []
    try:
        fd = os.open(locks_path, os.O_RDONLY)
        st = os.fstat(fd)
        while True:
            chunk = os.read(fd, _PROC_LOCKS_READ_CHUNK_BYTES)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > _MAX_PROC_LOCKS_BYTES:
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
        if data and not data.endswith(b"\n"):
            return None
        is_live_procfs = stat.S_ISREG(st.st_mode) and st.st_size == 0 and total_bytes > 0
        return _LocksRead(data, tuple(chunks), is_live_procfs)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def read_proc_locks(proc_root: Path) -> ProcLocksSnapshot | None:
    """Read a bounded initial snapshot, or return None if unreadable or truncated."""
    first = _read_locks_once(proc_root / "locks")
    return ProcLocksSnapshot(proc_root, first) if first is not None else None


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
    if locks.contains(st):
        return True
    if locks.single_atomic_read:
        return False
    return locks.confirm_via_fdinfo(st)
