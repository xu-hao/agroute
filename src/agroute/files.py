"""Atomic writes for backend-owned durable state."""

from contextlib import contextmanager
from contextvars import ContextVar
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
import time

from .validation import AgRouteError

# The name `atomic_write` gives its temporary file. A killed process can leave one; nothing reads it.
TEMPORARY_NAME = re.compile(r"tmp[a-z0-9_]{8}")
JSON_DEPTH = 100  # far more than agroute writes, and far less than Python can read
LOCK_SECONDS = 120.0
_HELD_LOCKS: dict[tuple[int, int], int] = {}  # (device, inode) of each file locked here -> thread
_NO_WAIT_AFTER: ContextVar[float] = ContextVar("agroute_no_wait_after", default=math.inf)


def read_regular(path) -> bytes:
    """The content of a regular file. A FIFO or a device gives an `OSError`, and never a wait."""
    def require(mode):
        if not stat.S_ISREG(mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))

    require(os.stat(path).st_mode)
    with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as handle:
        require(os.fstat(handle.fileno()).st_mode)
        return handle.read()


def parse_json(data):
    """`json.loads`, with a `ValueError` for data nested deeper than `JSON_DEPTH`.

    How deep `json.loads` can read depends on the caller. A fixed limit gives every reader the same answer.
    """
    try:
        value = json.loads(data)
    except RecursionError:
        raise ValueError("JSON is nested too deeply") from None
    brackets = ("[", "{") if isinstance(data, str) else (b"[", b"{")
    if sum(data.count(bracket) for bracket in brackets) > JSON_DEPTH:
        level = [value]
        for _ in range(JSON_DEPTH + 1):
            level = [
                child for item in level if isinstance(item, (dict, list))
                for child in (item.values() if isinstance(item, dict) else item)
            ]
        if level:
            raise ValueError("JSON is nested too deeply")
    return value


@contextmanager
def waiting_at_most(seconds):
    """Share one limit between all waits of the body. When it has passed, a lock is tried only once."""
    token = _NO_WAIT_AFTER.set(min(_NO_WAIT_AFTER.get(), time.monotonic() + seconds))
    try:
        yield
    finally:
        _NO_WAIT_AFTER.reset(token)


def allowed_wait(seconds) -> float:
    """`seconds`, or what `waiting_at_most` leaves of them."""
    return max(0.0, min(seconds, _NO_WAIT_AFTER.get() - time.monotonic()))


@contextmanager
def locked(handle, path, seconds=None):
    """Hold the exclusive lock of an open lock file. The wait for another holder ends with an error."""
    info = os.fstat(handle.fileno())
    key, thread = (info.st_dev, info.st_ino), threading.get_ident()
    if _HELD_LOCKS.get(key) == thread:
        # Waiting would never end: this very command holds the lock under another name.
        raise AgRouteError(f"{path} is the same file as another lock file that this command holds; delete it and try again")
    give_up = time.monotonic() + allowed_wait(LOCK_SECONDS if seconds is None else seconds)
    pause = 0.002
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() > give_up:
                raise AgRouteError(f"another process holds {path}; try again when it has ended") from None
            time.sleep(pause)
            pause = min(pause * 2, 0.05)
    _HELD_LOCKS[key] = thread
    try:
        yield
    finally:
        _HELD_LOCKS.pop(key, None)
        fcntl.flock(handle, fcntl.LOCK_UN)

from .validation import AgRouteError


def expand_path(path, setting: str, *, base=None) -> Path:
    """The value of a path setting, with a leading `~` or `~user` expanded.

    A `~name` that is no user is the file or directory of that name in `base`, the working directory
    by default, when it exists. `./~name` always means that. `Path` drops the `./`, so expand a
    setting only once.
    """
    raw = os.fspath(path)
    literal = Path(raw)
    if raw.startswith("~"):
        try:
            return literal.expanduser()
        except RuntimeError as exc:
            if not (Path(base or ".") / literal).exists():
                raise AgRouteError(
                    f"{setting}: {raw!r} not found: no file or directory has that name, "
                    "and it names no known home directory"
                ) from exc
    return literal


def spool_root() -> Path:
    """The per-user directory for data that all repositories share."""
    env = os.environ.get("AGROUTE_SPOOL_DIR")
    if env:
        return expand_path(env, "AGROUTE_SPOOL_DIR").resolve()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = expand_path(xdg, "XDG_DATA_HOME") if xdg else Path.home() / ".local" / "share"
    return (base / "agroute").resolve()


def names_are_utf8() -> bool:
    return sys.getfilesystemencoding().lower().replace("-", "") == "utf8"


def same_name_in_utf8(path) -> bool:
    """Whether Python reads the name `path` here as it does in a UTF-8 locale, where names are stored."""
    return names_are_utf8() or str(path).isascii()


def append_jsonl(path, item):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(item, sort_keys=True) + "\n").encode("utf-8")
    with path.open("ab") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def atomic_write(path, data, *, durable=True):
    """Replace `path` with `data` in one step. `durable=False` skips the flush to disk, for a file
    whose loss in a power failure only costs reading its source again."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            name = handle.name
            handle.write(data)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)
