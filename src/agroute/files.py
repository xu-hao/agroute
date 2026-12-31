"""Atomic writes for backend-owned durable state."""

from contextlib import contextmanager
from contextvars import ContextVar
import errno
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

from .file_boundary import (
    ERROR_ACCESS_DENIED,
    ERROR_SHARING_VIOLATION,
    can_read_file,
    can_traverse_dir,
    canonical_path_key,
    harden_private_file,
    is_windows,
    local_data_home,
    read_regular_file,
)
from .proc_locks import lock_file, unlock_file
from .validation import AgRouteError

# The name `atomic_write` gives its temporary file. A killed process can leave one; nothing reads it.
TEMPORARY_NAME = re.compile(r"tmp[a-z0-9_]{8}")
JSON_DEPTH = 100  # far more than agroute writes, and far less than Python can read
LOCK_SECONDS = 120.0
_HELD_LOCKS: dict[tuple[object, ...], int] = {}  # file identity of each file locked here -> thread
_NO_WAIT_AFTER: ContextVar[float] = ContextVar("agroute_no_wait_after", default=math.inf)
# A mutable remaining sleep allowance shared by nested holds in the same context.
_MUTATION_SLEEP_BUDGET: ContextVar[list[float] | None] = ContextVar("agroute_mutation_sleep_budget", default=None)


def read_regular(path, *, limit: int | None = None, follow_symlinks: bool = True) -> bytes:
    """The content of a regular file. A FIFO or a device gives an `OSError`, and never a wait."""
    return read_regular_file(path, limit=limit, follow_symlinks=follow_symlinks)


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


def _lock_key(handle, path) -> tuple[object, ...]:
    info = os.fstat(handle.fileno())
    if info.st_ino:
        return (info.st_dev, info.st_ino)
    return ("path", canonical_path_key(os.path.realpath(os.fspath(path))))


@contextmanager
def locked(handle, path, seconds=None):
    """Hold the exclusive lock of an open lock file. The wait for another holder ends with an error."""
    key, thread = _lock_key(handle, path), threading.get_ident()
    if _HELD_LOCKS.get(key) == thread:
        # Waiting would never end: this very command holds the lock under another name.
        raise AgRouteError(f"{path} is the same file as another lock file that this command holds; delete it and try again")
    give_up = time.monotonic() + allowed_wait(LOCK_SECONDS if seconds is None else seconds)
    pause = 0.002
    while True:
        try:
            lock_file(handle, shared=False)
            break
        except BlockingIOError:
            if time.monotonic() > give_up:
                raise AgRouteError(f"another process holds {path}; try again when it has ended") from None
            time.sleep(pause)
            pause = min(pause * 2, 0.05)
    _HELD_LOCKS[key] = thread
    budget = _MUTATION_SLEEP_BUDGET.get()
    token = _MUTATION_SLEEP_BUDGET.set([0.985] if budget is None else budget)
    try:
        yield
    finally:
        _MUTATION_SLEEP_BUDGET.reset(token)
        if _HELD_LOCKS.get(key) == thread:
            _HELD_LOCKS.pop(key, None)
        unlock_file(handle)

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


def resolve_path(path, setting: str, *, denied_ok=False) -> Path:
    """`path` without symbolic links. It need not exist, but a path that can never be read, such as a
    link that leads back to itself, is an error that names `setting`. With `denied_ok` a missing
    permission is left to the code that opens the path."""
    try:
        resolved = Path(path).resolve()  # for such a link a RuntimeError or, since Python 3.13, the link
        try:
            resolved.stat()
        except (FileNotFoundError, NotADirectoryError):
            pass
        except PermissionError:
            if not denied_ok:
                raise
        return resolved
    except (OSError, RuntimeError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or exc
        raise AgRouteError(f"{setting}: unable to read {path}: {reason}") from exc


def read_stdin(command: str, stream=None) -> str:
    """The text of the standard input, which must be valid UTF-8 also where Python would let other bytes pass."""
    stream = sys.stdin if stream is None else stream
    if stream is None:
        raise AgRouteError(f"{command}: the standard input is closed")
    try:
        text = stream.read()
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:  # the C locale and Python's UTF-8 mode turn unknown bytes into lone surrogates
            text = text.encode(getattr(stream, "encoding", None) or "utf-8", "surrogateescape").decode("utf-8")
        return text
    except (OSError, ValueError) as exc:
        raise AgRouteError(f"{command}: unable to read the standard input: {exc}") from exc


def repository_is_open(capture_root, state_root) -> bool:
    """Whether a registered repository still exists and permits access to what `agr` reads there."""
    checkout, store = Path(capture_root), Path(state_root)
    if not (os.path.exists(checkout) or os.path.exists(store)):
        return False
    journals = (checkout / ".git/howhard", checkout / ".howhard", store.parent / "howhard")
    for place in (checkout, checkout / ".git", store, *journals):
        try:
            st = os.stat(os.path.join(place, "."))  # also fails for a directory that cannot be entered
            if stat.S_ISDIR(st.st_mode) and not can_traverse_dir(place):
                return False
        except (PermissionError, ValueError):  # the latter for a name that no file can have
            return False
        except OSError:
            pass
    files = [store / "routes.sqlite3", *(place / name for place in journals for name in ("outcomes.jsonl", "pending.jsonl"))]
    return all(can_read_file(name) for name in files if os.path.exists(name))


def spool_root() -> Path:
    """The per-user directory for data that all repositories share."""
    env = os.environ.get("AGROUTE_SPOOL_DIR")
    if env:
        return resolve_path(expand_path(env, "AGROUTE_SPOOL_DIR"), "AGROUTE_SPOOL_DIR", denied_ok=True)
    return resolve_path(local_data_home() / "agroute", "shared data directory", denied_ok=True)


def shared_spool_dir(config=None) -> Path | None:
    """Return the shared spool when the selected state can use it."""
    if getattr(config, "explicit_state", False) or os.environ.get("AGROUTE_DISABLE_SPOOL"):
        return None
    return spool_root()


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


_WIN32_MUTATION_RETRY_DELAYS = (0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.3)


def _retry_file_mutation(operation, *args, **kwargs):
    """Share 985 ms of retry sleep within one lock hold; preserve the first refusal."""
    delays = iter(_WIN32_MUTATION_RETRY_DELAYS if is_windows() else ())
    budget = _MUTATION_SLEEP_BUDGET.get()
    if budget is None:
        budget = [0.985]
    first_error = None
    while True:
        try:
            return operation(*args, **kwargs)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION):
                raise
            if first_error is None:
                first_error = exc
            delay = next(delays, None)
            if delay is None:
                raise first_error
            delay = min(delay, budget[0], allowed_wait(math.inf))
            if delay <= 0:
                raise first_error
            budget[0] = max(0.0, budget[0] - delay)
            time.sleep(delay)


def replace_file(source, destination):
    """Replace a state file, allowing a bounded wait for Windows reader handles."""
    return _retry_file_mutation(os.replace, source, destination)


def unlink_file(path, *, missing_ok=False):
    """Remove a state file with the same bounded Windows reader tolerance."""
    return _retry_file_mutation(Path(path).unlink, missing_ok=missing_ok)


def atomic_write(path, data, *, durable=True, private=False):
    """Replace `path` with `data` in one step. `durable=False` skips the flush to disk, for a file
    whose loss in a power failure only costs reading its source again. `private=True` restricts
    the replacement file's permissions to the current user before moving it into place."""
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
        if private:
            harden_private_file(name)
        replace_file(name, path)
    finally:
        primary_error = sys.exception()
        if name and os.path.exists(name):
            try:
                os.unlink(name)  # Best effort: cleanup never spends another retry budget.
            except FileNotFoundError:
                pass
            except OSError:
                if primary_error is None:
                    raise
