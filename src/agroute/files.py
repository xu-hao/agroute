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
