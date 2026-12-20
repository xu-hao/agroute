"""The files of the snapshot cache: what one process derived from unchanged sources, for the next one.

Like git's index, the cache only saves work: every entry carries the change stamp of the source it was
read from and is used only while that stamp is the same, so a missing, unreadable, truncated or
other-format file means a slower read with the same result, never an error. A file is replaced by
renaming a complete temporary file over it, so a reader never waits and never sees a partial file, and
two writers leave one of their two complete files. A file is read only when it was written by this very
source code, and when nobody but the user running this process could have written it.
"""

from __future__ import annotations

from contextlib import contextmanager
import gc
import hashlib
import mmap
import os
from pathlib import Path
import pickle
import stat
import struct
import sys
import tempfile
from typing import Any
import zlib

from . import __version__

CACHE_DIR = "snapshot-cache"
FACTS_FILE = "facts.bin"  # what the trackers read from runtime files: no prompt or message text
STORE_FILE_PREFIX = "routes-"  # one file per repository: its stored records and the entries built from them
TEMPORARY_PREFIX = ".tmp-"
_MAGIC: list[bytes | None] = []
_FRAME = struct.Struct(">QI")  # payload length, CRC-32 of the payload
# The only classes a cache file may name. Everything else in it is built-in data.
_ALLOWED_GLOBALS = frozenset({
    ("datetime", "datetime"),
    ("datetime", "timezone"),
    ("datetime", "timedelta"),
    ("builtins", "frozenset"),
    ("builtins", "set"),
    ("agroute.routes", "_RouteRecords"),
    ("agroute.native_codex", "_ThreadIndex"),
    ("agroute.native_agy", "_Summaries"),
})


_DECODED = [False]


@contextmanager
def loading():
    """Hold the garbage collector off while cache files are decoded, then spare it their objects.

    Decoding makes a great many objects and none of them garbage, so a collection in the middle only
    walks them all, and so would the next few after it. They are moved to the oldest generation
    unexamined instead (`gc.freeze` then `gc.unfreeze`), where only a full collection looks at them.
    """
    collecting = gc.isenabled()
    gc.disable()
    _DECODED[0] = False
    try:
        yield
    finally:
        if _DECODED[0]:
            gc.freeze()
            gc.unfreeze()
        if collecting:
            gc.enable()


def _source_digest() -> str | None:
    """A digest of this package's source files, each by its name below the package and its content.

    `None` when they cannot be listed and read (a package that is not a directory of source files).
    """
    root = os.path.dirname(os.path.abspath(__file__))
    found: list[str] = []
    digest = hashlib.blake2b(digest_size=16)
    try:
        pending = [root]
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.name.endswith(".py"):
                        found.append(entry.path)
                    elif entry.name != "__pycache__" and entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
        for path in sorted(found):
            with open(path, "rb") as handle:
                content = handle.read()
            digest.update(b"%s\0%d\0" % (os.fsencode(os.path.relpath(path, root)), len(content)))
            digest.update(content)
    except OSError:
        return None
    return digest.hexdigest() if found else None


def magic() -> bytes | None:
    """The first line of every cache file this process reads or writes; `None` when it uses no cache.

    The line carries a digest of agroute's own source, taken once, when the process first uses the
    cache. A file written by any other code starts differently and is not read: another release, a
    development build with the same version number, or the next version of a process that is still
    running. Nobody has to remember to raise a format number. Another Python version writes another
    line too, and without readable source files there is no cache at all.
    """
    if not _MAGIC:
        source = _source_digest()
        _MAGIC.append(None if source is None else (
            f"agroute-snapshot-cache agroute={__version__} source={source} "
            f"python={sys.version_info[0]}.{sys.version_info[1]}\n"
        ).encode("ascii"))
    return _MAGIC[0]


def _private(status: os.stat_result) -> bool:
    """Whether the file or directory belongs to the user this process runs as and nobody else may write it."""
    return status.st_uid == os.geteuid() and not status.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


class _Unpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        if (module, name) not in _ALLOWED_GLOBALS:
            raise pickle.UnpicklingError(f"{module}.{name} is not cache data")
        return super().find_class(module, name)


def load(path: Path) -> Any | None:
    """The value saved at `path`, or `None` for a file that is absent or not a complete current-format one.

    A file that someone else owns or may write, or that lies in such a directory, is absent too: what it
    holds is shown as it is, so it is taken only from where nobody else could have put it.
    """
    first = magic()
    fd = -1
    try:
        if first is None or not _private(os.stat(path.parent)):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        status = os.fstat(fd)
        head = len(first) + _FRAME.size
        if not stat.S_ISREG(status.st_mode) or not _private(status) or status.st_size < head:
            return None
        # Mapped, not read: the checksum and the decoder walk the page cache without a copy of the file.
        with mmap.mmap(fd, 0, prot=mmap.PROT_READ) as mapped:
            with memoryview(mapped) as data:
                if data[: len(first)] != first:
                    return None
                length, checksum = _FRAME.unpack_from(data, len(first))
                with data[head:] as payload:
                    if len(payload) != length or zlib.crc32(payload) != checksum:
                        return None
            mapped.seek(head)
            value = _Unpickler(mapped).load()
            _DECODED[0] = True
            return value
    except Exception:  # whatever is wrong with a cache file, the sources are read instead
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def save(path: Path, value: Any) -> bool:
    """Replace `path` with `value`; `False` when it could not be written (the cache is then just older).

    Nothing is written into a directory that someone else owns or may write: `load` would not read it.
    """
    first = magic()
    temporary = None
    try:
        if first is None:
            return False
        payload = pickle.dumps(value, protocol=5)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not _private(os.stat(path.parent)):
            return False
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=TEMPORARY_PREFIX)  # created with mode 0600
        with os.fdopen(fd, "wb") as handle:
            handle.write(first)
            handle.write(_FRAME.pack(len(payload), zlib.crc32(payload)))
            handle.write(payload)
        os.replace(temporary, path)
        return True
    except Exception:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return False
