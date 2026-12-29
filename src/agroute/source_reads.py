"""Machine-wide reads shared by one snapshot, and results kept between snapshots.

A snapshot covers many repositories, while the runtime state the trackers read (Codex's thread table,
Antigravity's conversation summaries, `/proc/locks`, the live Claude processes) is machine-wide. A
`SourceReads` is made for one snapshot: each source is read once through `once`, whatever the number of
repositories. `fresh` also keeps a parsed result between snapshots, but only while the source's change
stamp is the one the result was read under, so a changed source is read again.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from typing import Any, TypeVar

from .file_boundary import (
    active_win32_file_api,
    canonical_path_key,
    is_reparse_point,
    open_regular_file,
    pread_fd,
    release_pread_lock,
)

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


_DB_LOCK = threading.Lock()
_HELD_DBS: dict[str, list[Any]] = {}  # resolved db path -> [open_connections, {(dev, ino): fd}, [extra_fds]]


def _db_key(path: Path) -> str:
    resolved = canonical_path_key(os.path.realpath(path))
    return resolved[:-4] if resolved.endswith("-shm") else resolved


def _pread(fd: int, head: int, tail: int) -> tuple[os.stat_result, bytes, bytes]:
    st = os.fstat(fd)
    return (
        st,
        pread_fd(fd, head, 0) if head else b"",
        pread_fd(fd, tail, max(0, st.st_size - tail)) if tail and st.st_size else b"",
    )


@contextmanager
def hold_db(path: Path):
    """Hold `path` so direct opens of it or its `-shm` are not closed while a SQLite connection is open."""
    key = _db_key(path)
    with _DB_LOCK:
        entry = _HELD_DBS.setdefault(key, [0, {}, []])
        entry[0] += 1
    try:
        yield entry
    finally:
        with _DB_LOCK:
            entry[0] -= 1
            if entry[0] == 0:
                _HELD_DBS.pop(key)
                # Close under _DB_LOCK so every fd closes before any new connection can take a lock.
                for fd in (*entry[1].values(), *entry[2]):
                    release_pread_lock(fd)
                    try:
                        os.close(fd)
                    except OSError:
                        pass


@contextmanager
def connect_db(path: Path, database: str | Path | None = None, **kwargs):
    """Open a SQLite connection on `path` while holding its registry count."""
    with hold_db(path):
        con = sqlite3.connect(path if database is None else database, **kwargs)
        try:
            yield con
        finally:
            con.close()


@contextmanager
def _db_fd(path: Path, *, follow_symlinks: bool = False):
    if active_win32_file_api() is not None:
        # Win32 byte-range locks are per-handle, so closing a direct read handle never drops
        # a SQLite connection's locks and avoids holding sidecar files open past con.close().
        fd = open_regular_file(path, follow_symlinks=follow_symlinks)
        try:
            yield fd
        finally:
            release_pread_lock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        return
    st = os.stat(path) if follow_symlinks else os.lstat(path)
    if not follow_symlinks and is_reparse_point(st):
        raise OSError(errno.ELOOP, "symbolic link", str(path))
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    ino_key = (st.st_dev, st.st_ino)
    with hold_db(path) as entry:
        with _DB_LOCK:
            fd = entry[1].get(ino_key)
        if fd is None:
            fd = open_regular_file(path, follow_symlinks=follow_symlinks)
            try:
                fst = os.fstat(fd)
            except BaseException:
                os.close(fd)
                raise
            actual_key = (fst.st_dev, fst.st_ino)
            with _DB_LOCK:
                if actual_key not in entry[1]:
                    entry[1][actual_key] = fd
                else:
                    entry[2].append(fd)
        yield fd


def read_db_file(
    path: Path, *, head: int = 0, tail: int = 0, follow_symlinks: bool = False,
) -> tuple[os.stat_result, bytes, bytes]:
    """Read `(fstat, head_bytes, tail_bytes)` of a regular DB/sidecar file without closing it while held."""
    with _db_fd(path, follow_symlinks=follow_symlinks) as fd:
        return _pread(fd, head, tail)


def copy_db_file(src: Path, dst: Path) -> None:
    """Copy a regular DB/sidecar file via positional reads without closing `src` while a connection is open."""
    with _db_fd(src, follow_symlinks=False) as fd, open(dst, "wb") as out:
        offset = 0
        while chunk := pread_fd(fd, 65536, offset):
            out.write(chunk)
            offset += len(chunk)


def _file_stamp(path: Path, head: int, tail: int, with_mtime: bool) -> tuple | None | bool:
    """`(dev, ino, size, mtime, head, tail)` of one file; `False` when absent, `None` when unreadable."""
    try:
        st, first, last = read_db_file(path, head=head, tail=tail, follow_symlinks=False)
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
    if is_reparse_point(st):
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
        fd = open_regular_file(path, follow_symlinks=True)
        with os.fdopen(fd, "rb") as handle:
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
