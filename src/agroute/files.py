"""Atomic writes for backend-owned durable state."""

import json
import os
from pathlib import Path
import sys
import tempfile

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
            os.stat(os.path.join(place, "."))  # also fails for a directory that cannot be entered
        except PermissionError:
            return False
        except OSError:
            pass
    files = [store / "routes.sqlite3", *(place / name for place in journals for name in ("outcomes.jsonl", "pending.jsonl"))]
    return all(os.access(name, os.R_OK) for name in files if os.path.exists(name))


def spool_root() -> Path:
    """The per-user directory for data that all repositories share."""
    env = os.environ.get("AGROUTE_SPOOL_DIR")
    if env:
        return resolve_path(expand_path(env, "AGROUTE_SPOOL_DIR"), "AGROUTE_SPOOL_DIR", denied_ok=True)
    xdg = os.environ.get("XDG_DATA_HOME")
    base = expand_path(xdg, "XDG_DATA_HOME") if xdg else Path.home() / ".local" / "share"
    return resolve_path(base / "agroute", "shared data directory", denied_ok=True)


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
