"""Machine-wide reads shared by one snapshot, and results kept between snapshots.

A snapshot covers many repositories, while the runtime state the trackers read (Codex's thread table,
Antigravity's conversation summaries, `/proc/locks`, the live Claude processes) is machine-wide. A
`SourceReads` is made for one snapshot: each source is read once through `once`, whatever the number of
repositories. `fresh` also keeps a parsed result between snapshots, but only while the source's change
stamp is the one the result was read under, so a changed source is read again.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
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


def _file_stamp(path: Path, head: int, tail: int, with_mtime: bool) -> tuple | None | bool:
    """`(dev, ino, size, mtime, head, tail)` of one file; `False` when absent, `None` when unreadable."""
    fd = -1
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode):
            return None  # a symlinked file is never followed, so its stamp says nothing
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        first = os.pread(fd, head, 0)
        last = os.pread(fd, tail, max(0, st.st_size - tail)) if tail and st.st_size else b""
        return (st.st_dev, st.st_ino, st.st_size, (st.st_mtime_ns, st.st_ctime_ns) if with_mtime else None, first, last)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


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


def file_stamp(path: Path | str) -> tuple | None:
    """`(dev, ino, size, mtime_ns, ctime_ns)` of a regular file, or `None` for a symlink or what cannot be stat'ed."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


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
