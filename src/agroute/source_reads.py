"""Machine-wide reads shared by one snapshot, and results kept between snapshots.

A snapshot covers many repositories, while the runtime state the trackers read (Codex's thread table,
Antigravity's conversation summaries, `/proc/locks`, the live Claude processes) is machine-wide. A
`SourceReads` is made for one snapshot: each source is read once through `once`, whatever the number of
repositories. `fresh` also keeps a parsed result between snapshots, but only while the source's change
stamp is the one the result was read under, so a changed source is read again.
"""

from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Callable, Hashable
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
import time
from typing import Any, TypeVar

T = TypeVar("T")

_MISSING = object()

# What an unchanged source gave last time: `key -> (stamp, value)`. A value is only reused under the
# stamp it was read with, so keeping it never serves a changed source.
KEPT: dict[Hashable, tuple[Hashable, Any]] = {}
_KEPT_LOCK = threading.Lock()

def kept(key: Hashable, stamp: Hashable | None, load: Callable[[], T | None]) -> T | None:
    """`load()`, or the value an earlier call read under the same `stamp`.

    The stamp is taken before the read, so a source that changes during it differs from the stamp the
    next call sees and is read again. No stamp, or a `None` result (the source could not be read), is
    never kept.
    """
    if stamp is not None:
        found = KEPT.get(key)
        if found is not None and found[0] == stamp:
            return found[1]
    value = load()
    with _KEPT_LOCK:
        if stamp is not None and value is not None:
            KEPT[key] = (stamp, value)
        else:
            KEPT.pop(key, None)
    return value

# What `db_change_stamp` reads of each file of a SQLite database: (suffix, head bytes, tail bytes, mtime).
# The WAL index header (first 48 bytes of `-shm`) holds SQLite's change counter, which every commit bumps,
# so a write that only reaches the WAL, or rewrites a restarted WAL to the same size, still moves the stamp.
_DB_FILES = (("", 100, 0, True), ("-wal", 32, 24, True), ("-journal", 32, 24, True), ("-shm", 48, 0, False))


class SourceReads:
    """Reads shared by the repositories of one snapshot, plus a store that outlives it."""

    def __init__(self) -> None:
        self._once: dict[Hashable, tuple[bool, Any]] = {}
        self._lock = threading.RLock()

    def once(self, key: Hashable, load: Callable[[], T]) -> T:
        """Run `load` the first time `key` is asked for in this snapshot; later asks get that outcome.

        A failure is remembered for the snapshot too (every repository sees the same failed source and
        none retries it), and is forgotten with the snapshot, so the next one reads the source again.
        """
        with self._lock:
            found = self._once.get(key, _MISSING)
            if found is _MISSING:
                try:
                    found = (True, load())
                except Exception as exc:
                    found = (False, exc)
                self._once[key] = found
        ok, value = found  # type: ignore[misc]
        if not ok:
            raise value
        return value

    def fresh(self, key: Hashable, stamp: Hashable | None, load: Callable[[], T | None]) -> T | None:
        """Like `once`, and reuse the result of an earlier snapshot read under the same `stamp` (see `kept`)."""
        return self.once(("fresh", key), lambda: kept(key, stamp, load))


# Bounded pool of kept read-only descriptors for SQLite files and their sidecars.
# On Linux/POSIX, closing any descriptor of an inode drops all POSIX byte-range locks held by the
# process on that inode (including locks of SQLite connections in other threads). Reading headers and
# stamps through kept descriptors avoids closing while any connection in this process may hold a lock.
_MAX_KEPT_FDS = 64
_TARGET_KEPT_FDS = 48
_FD_LOCK = threading.Lock()
_KEPT_FDS: OrderedDict[tuple[int, int], int] = OrderedDict()
_PATH_TO_KEY: dict[str, tuple[int, int]] = {}
_DEFERRED_CLOSES: list[tuple[tuple[int, int], int]] = []
_ACTIVE_DB_INODES: Counter[tuple[int, int]] = Counter()


def _own_posix_locked_inodes() -> set[int] | None:
    """Inodes on which this process holds or awaits a POSIX lock, or `None` if `/proc/locks` is unreadable."""
    pid = str(os.getpid())
    try:
        text = Path("/proc/locks").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    inodes: set[int] = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 6 and "POSIX" in fields[1:3] and pid in fields[4:6]:
            for field in fields[5:7]:
                parts = field.split(":")
                if len(parts) == 3:
                    try:
                        inodes.add(int(parts[2]))
                    except ValueError:
                        pass
                    break
    return inodes


def _can_close_locked(key: tuple[int, int], locked_inodes: set[int] | None) -> bool:
    return locked_inodes is not None and _ACTIVE_DB_INODES.get(key, 0) == 0 and key[1] not in locked_inodes


def _close_fd_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _retire_key_if_unreferenced_locked(key: tuple[int, int]) -> None:
    if key in _KEPT_FDS and key not in _PATH_TO_KEY.values():
        fd = _KEPT_FDS.pop(key)
        _DEFERRED_CLOSES.append((key, fd))


def _prune_kept_fds_locked(*, keep_key: tuple[int, int] | None = None) -> None:
    if not _DEFERRED_CLOSES and len(_KEPT_FDS) <= _MAX_KEPT_FDS:
        return
    locked_inodes = _own_posix_locked_inodes()
    if locked_inodes is None:
        return
    if _DEFERRED_CLOSES:
        still_deferred: list[tuple[tuple[int, int], int]] = []
        for key, fd in _DEFERRED_CLOSES:
            if _can_close_locked(key, locked_inodes):
                _close_fd_quietly(fd)
            else:
                still_deferred.append((key, fd))
        _DEFERRED_CLOSES[:] = still_deferred
    if len(_KEPT_FDS) <= _MAX_KEPT_FDS:
        return
    evicted: set[tuple[int, int]] = set()
    # Reclaim unlinked inodes first.
    for key, fd in list(_KEPT_FDS.items()):
        if key == keep_key or not _can_close_locked(key, locked_inodes):
            continue
        try:
            nlink = os.fstat(fd).st_nlink
        except OSError:
            nlink = 0
        if nlink == 0:
            _KEPT_FDS.pop(key, None)
            _close_fd_quietly(fd)
            evicted.add(key)
    # Then evict oldest LRU entries down to the target bound.
    if len(_KEPT_FDS) > _TARGET_KEPT_FDS:
        for key, fd in list(_KEPT_FDS.items()):
            if len(_KEPT_FDS) <= _TARGET_KEPT_FDS:
                break
            if key == keep_key or not _can_close_locked(key, locked_inodes):
                continue
            _KEPT_FDS.pop(key, None)
            _close_fd_quietly(fd)
            evicted.add(key)
    if evicted:
        for p, k in [item for item in _PATH_TO_KEY.items() if item[1] in evicted]:
            _PATH_TO_KEY.pop(p, None)


def _acquire_kept_fd_locked(path: Path, *, follow_symlinks: bool) -> tuple[tuple[int, int], int]:
    try:
        st = os.stat(path) if follow_symlinks else os.lstat(path)
    except FileNotFoundError:
        old_key = _PATH_TO_KEY.pop(str(path), None)
        if old_key is not None:
            _retire_key_if_unreferenced_locked(old_key)
            _prune_kept_fds_locked()
        raise
    if not follow_symlinks and stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "symbolic link", str(path))
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))

    path_key = str(path)
    key = (st.st_dev, st.st_ino)
    old_key = _PATH_TO_KEY.get(path_key)
    if old_key is not None and old_key != key:
        _PATH_TO_KEY[path_key] = key
        _retire_key_if_unreferenced_locked(old_key)

    fd = _KEPT_FDS.get(key)
    if fd is not None:
        _KEPT_FDS.move_to_end(key)
        _PATH_TO_KEY[path_key] = key
        return key, fd

    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
    if not follow_symlinks:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    new_fd = os.open(path, flags)
    try:
        fst = os.fstat(new_fd)
    except BaseException:
        _close_fd_quietly(new_fd)
        raise
    if not stat.S_ISREG(fst.st_mode):
        _close_fd_quietly(new_fd)
        raise OSError(errno.EINVAL, "not a regular file", str(path))

    actual_key = (fst.st_dev, fst.st_ino)
    existing = _KEPT_FDS.get(actual_key)
    if existing is not None:
        _DEFERRED_CLOSES.append((actual_key, new_fd))
        _KEPT_FDS.move_to_end(actual_key)
        fd = existing
    else:
        _KEPT_FDS[actual_key] = new_fd
        fd = new_fd
    _PATH_TO_KEY[path_key] = actual_key
    return actual_key, fd


def read_kept_file(
    path: Path, *, head: int = 0, tail: int = 0, follow_symlinks: bool = False,
) -> tuple[os.stat_result, bytes, bytes]:
    """Read `(fstat, head_bytes, tail_bytes)` of a regular file via a kept descriptor without closing it."""
    with _FD_LOCK:
        key, fd = _acquire_kept_fd_locked(path, follow_symlinks=follow_symlinks)
        st = os.fstat(fd)
        first = os.pread(fd, head, 0) if head else b""
        last = os.pread(fd, tail, max(0, st.st_size - tail)) if tail and st.st_size else b""
        _prune_kept_fds_locked(keep_key=key)
        return st, first, last


@contextmanager
def hold_db_inodes(db_path: Path):
    """Pin `db_path` and its `-shm` inode against kept-descriptor eviction while a SQLite connection is open."""
    pinned: list[tuple[int, int]] = []
    for candidate in (db_path, db_path.with_name(db_path.name + "-shm")):
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            pinned.append((st.st_dev, st.st_ino))
    if pinned:
        with _FD_LOCK:
            for key in pinned:
                _ACTIVE_DB_INODES[key] += 1
    try:
        yield
    finally:
        if pinned:
            with _FD_LOCK:
                for key in pinned:
                    _ACTIVE_DB_INODES[key] -= 1
                    if _ACTIVE_DB_INODES[key] <= 0:
                        _ACTIVE_DB_INODES.pop(key, None)
                _prune_kept_fds_locked()


def _file_stamp(path: Path, head: int, tail: int, with_mtime: bool) -> tuple | None | bool:
    """`(dev, ino, size, mtime, head, tail)` of one file; `False` when absent, `None` when unreadable."""
    try:
        st, first, last = read_kept_file(path, head=head, tail=tail, follow_symlinks=False)
        return (st.st_dev, st.st_ino, st.st_size, (st.st_mtime_ns, st.st_ctime_ns) if with_mtime else None, first, last)
    except FileNotFoundError:
        return False
    except OSError:
        return None


def db_change_stamp(db_path: Path) -> tuple | None:
    """A stamp of a SQLite database and its WAL, rollback journal and WAL index, or `None` if unreadable.

    Equal stamps mean nothing was committed in between: the main file's modified time alone is not
    enough, because a WAL-mode write leaves the main file alone until a checkpoint.
    """
    parts: list[Any] = []
    for suffix, head, tail, with_mtime in _DB_FILES:
        stamp = _file_stamp(db_path.with_name(db_path.name + suffix), head, tail, with_mtime)
        if stamp is None or (stamp is False and not suffix):
            return None
        parts.append(stamp)
    return tuple(parts)


# File times advance with the kernel's clock tick (10 ms at most), so a file changed in the tick it was
# read in can show the same size and times afterwards. As git does for its index, a file whose times are
# not yet two ticks old is not trusted to be unchanged: it is read again until they are.
_JUST_WRITTEN_NS = 20_000_000


def _clock_ns() -> int:
    """The clock file times are taken from."""
    try:
        return time.clock_gettime_ns(time.CLOCK_REALTIME_COARSE)
    except (AttributeError, OSError):
        return time.time_ns()


def _stat_stamp(st: os.stat_result) -> tuple:
    """`(dev, ino, size, mtime_ns, ctime_ns)`, with a mark no later stamp equals while the file is just written."""
    stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if max(st.st_mtime_ns, st.st_ctime_ns) + _JUST_WRITTEN_NS >= _clock_ns():
        return stamp + (("just-written", time.monotonic_ns()),)
    return stamp


def file_stamp(path: Path | str) -> tuple | None:
    """What identifies one state of a regular file (see `_stat_stamp`); `None` for a symlink or what cannot be stat'ed."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return None
    return _stat_stamp(st)


_FINGERPRINT_BYTES = 4096  # as the Claude tracker digests of a transcript, ending at its saved offset


def parse_jsonl(data: bytes, fields: Callable[[dict], Any]) -> list:
    """`fields(object)` for each line of `data` that is a JSON object; other lines are skipped."""
    rows = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(fields(item))
    return rows


def _fingerprint_before(handle, offset: int) -> bytes:
    handle.seek(max(0, offset - _FINGERPRINT_BYTES))
    return hashlib.blake2b(handle.read(min(_FINGERPRINT_BYTES, offset)), digest_size=16).digest()


def appended_rows(key: Hashable, path: Path | str, fields: Callable[[dict], Any]) -> tuple[list, bool]:
    """`(rows, changed)`: the `fields` of each line of an append-only JSONL file, and whether it was read.

    The rows are kept under `key` while the file is unchanged, and the caller does not modify them. A
    file that only grew is read from where the last read ended: the same file (device and inode), at
    least as long, with the same last bytes before that offset. Anything else, a shortened, rewritten
    or replaced file, is read again in full. An unfinished last line is read again next time.
    """
    held = KEPT.get(key)
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")  # opening a FIFO would wait for its writer
    except OSError:
        with _KEPT_LOCK:
            return [], KEPT.pop(key, None) is not None
    stamp = _stat_stamp(st)
    if held is not None and held[0] == stamp:
        _, _, rows, tail = held[1]
        return (rows + tail if tail else rows), False
    rows: list = []
    consumed = 0
    try:
        with open(path, "rb") as handle:
            if held is not None and held[0][:2] == stamp[:2]:
                was_consumed, fingerprint, was_rows, _ = held[1]
                if 0 < was_consumed <= st.st_size and _fingerprint_before(handle, was_consumed) == fingerprint:
                    rows, consumed = was_rows, was_consumed
            handle.seek(consumed)
            data = handle.read()
            whole = data.rfind(b"\n") + 1
            if whole:
                rows = rows + parse_jsonl(data[:whole], fields)
                consumed += whole
            tail = parse_jsonl(data[whole:], fields) if whole < len(data) else []
            fingerprint = _fingerprint_before(handle, consumed)
    except OSError:
        return [], False
    with _KEPT_LOCK:
        KEPT[key] = (stamp, (consumed, fingerprint, rows, tail))
    return (rows + tail if tail else rows), True


# A directory listing is only trusted when the directory had stood unchanged for this long before it was
# read: a change within the file system's timestamp granularity of that read would leave the time as it was.
_RACY_SECONDS = 2.0


def listing(path: Path | str) -> frozenset[str] | None:
    """The names in a directory, kept between calls while the directory's change time is the same.

    A name added or removed moves the directory's modified time, so an unchanged time means an unchanged
    listing, unless the change came within `_RACY_SECONDS` of the read; such a listing is read again next
    time. `None` when the directory cannot be listed.
    """
    key = ("listing", str(path))
    try:
        st = os.stat(path)
    except OSError:
        return None
    stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
    found = KEPT.get(key)
    if found is not None and found[0] == stamp:
        return found[1]
    started = time.time()
    try:
        names = frozenset(os.listdir(path))
    except OSError:
        return None
    if started - st.st_mtime > _RACY_SECONDS and started - st.st_ctime > _RACY_SECONDS:
        with _KEPT_LOCK:
            KEPT[key] = (stamp, names)
    else:
        with _KEPT_LOCK:
            KEPT.pop(key, None)
    return names
