"""Project capture and durable project state have independent roots."""

from contextlib import contextmanager, nullcontext
import errno
import json
import os
from pathlib import Path
import re
import secrets
import subprocess

from .file_boundary import (
    can_write_dir,
    can_write_file,
    is_windows,
    path_is_relative_to,
    paths_equal,
)
from .files import TEMPORARY_NAME, atomic_write, expand_path, locked, parse_json, read_regular, resolve_path
from .validation import AgRouteError

KNOWN_STORE_ENTRIES = {
    "usage.json",
    "usage.lock",
    "routes.sqlite3",
    "routes.sqlite3-wal",
    "routes.sqlite3-shm",
    "routes.sqlite3-journal",
    "store.json",
    "project.json",
    "project.lock",
    "prices.json",
    "prices.lock",
    "pre_plan.lock",
    "credit_calibration.json",
    "reservations.json",
}


class StoreWriteError(AgRouteError):
    """The selected store or its claim cannot be written."""


# The variables that name a repository instead of the one Git finds from the directory.
_GIT_PLACE_VARIABLES = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE")


def named_git_places() -> dict[str, str]:
    """The variables that name a repository. Git reads a relative path from the directory it works in."""
    return {name: os.environ[name] for name in _GIT_PLACE_VARIABLES if name in os.environ}


def git_path(root, option, *, environment=True):
    """The path `git rev-parse` prints. `environment=False` ignores variables that name a repository."""
    env = None if environment else {k: v for k, v in os.environ.items() if k not in _GIT_PLACE_VARIABLES}
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "rev-parse", option],
            capture_output=True,
            timeout=5,
            env=env,
        )
        # A path is bytes. Only the line end that git adds is not part of it.
        raw_out = result.stdout
        if is_windows():
            raw_out = raw_out.removesuffix(b"\r\n").removesuffix(b"\n")
        else:
            raw_out = raw_out.removesuffix(b"\n")
        path = os.fsdecode(raw_out)
        return (root / path).resolve() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


_LOGIN_USAGE_ENTRY = re.compile(r"^usage-(?:claude|codex)-[0-9a-f]{12}\.json$")


def validate_store(path):
    if not path.exists():
        return
    if not path.is_dir():
        raise AgRouteError(f"state: expected a directory at {path}")
    names = {entry.name for entry in path.iterdir() if not TEMPORARY_NAME.fullmatch(entry.name)}
    login_usage = {name for name in names if _LOGIN_USAGE_ENTRY.fullmatch(name)}
    if names and not ((names & KNOWN_STORE_ENTRIES) or login_usage):
        raise AgRouteError(f"state: refusing unrelated existing directory {path}")
    unclaimed = sorted((names & {"usage.json", "prices.json", "credit_calibration.json", "reservations.json", "routes.sqlite3"}) | login_usage) if "store.json" not in names else []
    if unclaimed:
        raise AgRouteError(f"state: refusing unclaimed store {unclaimed} at {path}")


def read_identity(path):
    try:
        value = parse_json(read_regular(path))
    except (OSError, ValueError) as exc:
        number = getattr(exc, "errno", None)
        if number in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return ""  # none yet
        if isinstance(exc, PermissionError):
            raise AgRouteError(f"state: unable to read {path}: {exc.strerror}") from exc
        raise AgRouteError(f"state: invalid project identity at {path} ({exc})") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"format", "id"}
        or value["format"] != "agroute-project-v1"
        or not isinstance(value["id"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", value["id"])
    ):
        raise AgRouteError(f"state: invalid project identity at {path}")
    return value["id"]


def _is_writable_dir(path: Path) -> bool:
    return can_write_dir(path)


def store_write_error(config, path, exc=None):
    detail = f" ({path}: {exc})" if exc is not None else f" ({path})"
    return StoreWriteError(
        f"state: cannot write selected store {config.state_root}{detail}; "
        "make it writable or select a writable store with --state-dir PATH (or AGROUTE_STATE_DIR)"
    )


def require_writable_store(config):
    """Reject a plan that cannot persist its route in the selected store."""
    check(config)
    if not _is_writable_dir(config.state_root):
        raise store_write_error(config, config.state_root)
    for name in ("pre_plan.lock", "usage.lock", "routes.sqlite3"):
        path = config.state_root / name
        if path.exists() and not can_write_file(path):
            raise store_write_error(config, path)
    if not config.project_identity and not _is_writable_dir(config.identity_path.parent):
        raise AgRouteError(
            f"state: cannot create project identity at {config.identity_path}; "
            "make the project Git metadata writable to establish its identity before planning"
        )


def default_state_directory(project, common):
    """`(path, delivered, guarded)` of the default store of `project`, a resolved path. A link that leads
    back to itself stays as it is: `roots` reports it when this store is the selected one.

    Git never delivers a `.git` entry. `guarded`: this place was not reached through one, so its
    files may have come with a repository or an archive. That is a directory outside Git, a project
    inside a directory laid out as a Git directory, which can be an ordinary committed one, and a
    Git directory that only `GIT_DIR` or `GIT_COMMON_DIR` names. `delivered`: another run could reach
    the same place in such a way.
    """
    if common is None:
        return Path(os.path.realpath(project / ".agroute")), True, True
    store = Path(os.path.realpath(common / "agroute"))
    if common.name == ".git":
        return store, False, False
    named = any(os.environ.get(name) for name in _GIT_PLACE_VARIABLES)
    git_dir = git_path(project, "--absolute-git-dir", environment=False)
    guarded = (
        git_dir is None
        or path_is_relative_to(project, git_dir)
        or (named and not paths_equal(git_path(project, "--git-common-dir", environment=False), common))
    )
    # A directory above the checkout can also be called `.git`, so the path alone decides only
    # when nothing else speaks against it.
    return store, guarded or ".git" not in common.parts, guarded


def roots(project, *, explicit=False, state_directory=None, validate=True):
    """`(capture root, store, identity path, identity, default_state_directory(...))`."""
    project = Path(project).resolve()
    common = git_path(project, "--git-common-dir")
    default = default_state_directory(project, common)
    if not explicit:
        checkout = git_path(project, "--show-toplevel")
        if checkout:
            project = checkout
    identity_path = common / "agroute-project.json" if common else project / ".agroute/project.json"
    env_state = os.environ.get("AGROUTE_STATE_DIR")
    if state_directory is not None:
        store = resolve_path(expand_path(state_directory, "--state-dir"), "--state-dir")
    elif env_state is not None:
        store = resolve_path(expand_path(env_state, "AGROUTE_STATE_DIR"), "AGROUTE_STATE_DIR")
    else:
        store = resolve_path(default[0], "state")
    if validate:
        validate_selected_store(project, store)
    return project, store, identity_path, read_identity(identity_path), default


def validate_selected_store(project, store):
    if path_is_relative_to(project, store):
        raise AgRouteError("state: directory must not equal or contain the project capture root")
    if store.exists():
        validate_store(store)


def check(config):
    path = config.state_root / "store.json"
    # Before the identity, which is written first: another process may be creating both.
    claimed = path.exists()
    identity = read_identity(config.identity_path)
    if config.project_identity and config.project_identity != identity:
        raise AgRouteError("state: this project's identity changed or is missing")
    config.project_identity = identity
    if claimed:
        try:
            existing = parse_json(read_regular(path))
        except (OSError, ValueError) as exc:
            raise AgRouteError(f"state: invalid store identity at {path} ({exc})") from exc
        if not identity or existing != {"format": "agroute-store-v1", "project": identity}:
            raise AgRouteError(
                f"state: store belongs to another project or lacks this project's identity: {config.state_root}"
            )


@contextmanager
def pre_plan_locked(config):
    """Serialize admission with publication without holding any reader or SQLite lock."""
    path = config.state_root / "pre_plan.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError as exc:
        raise store_write_error(config, path, exc) from exc
    # Another plan can hold it for as long as its `pre_plan` hook runs.
    with handle, locked(handle, path, seconds=600.0):
        yield


@contextmanager
def identity_locked(config):
    check(config)
    identity_lock = config.identity_path.with_suffix(".lock")
    writable_identity_dir = _is_writable_dir(config.identity_path.parent)
    if not config.project_identity and not writable_identity_dir:
        raise AgRouteError(
            f"state: cannot create project identity at {config.identity_path}; "
            "make the project Git metadata writable to establish its identity before writing state"
        )
    # Both POSIX flock and Win32 LockFileEx (with GENERIC_READ) permit an exclusive lock
    # on a read-only descriptor/handle. Existing writers keep using the same project lock
    # when Git metadata becomes read-only.
    read_only_lock = not writable_identity_dir and identity_lock.exists()
    path = identity_lock if writable_identity_dir or read_only_lock else config.state_root / "project.lock"
    try:
        if not read_only_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = path.open("rb" if read_only_lock else "a+b")
        except OSError as open_exc:
            if (
                not read_only_lock
                and config.project_identity
                and path == identity_lock
                and (isinstance(open_exc, PermissionError) or open_exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS))
            ):
                if identity_lock.is_file() and identity_lock.parent != config.state_root:
                    handle = identity_lock.open("rb")
                elif not identity_lock.exists() and identity_lock != config.state_root / "project.lock":
                    path = config.state_root / "project.lock"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    handle = path.open("a+b")
                else:
                    raise
            else:
                raise
    except OSError as exc:
        # Another store does not help when the place of the identity cannot be used.
        place = config.identity_path.parent
        try:
            resolve_path(place, "state")
        except AgRouteError as unreadable:  # such as a link to itself
            raise StoreWriteError(str(unreadable)) from exc
        if place.is_symlink() and not place.exists():
            raise StoreWriteError(
                f"state: {place} is a symbolic link to a missing directory, and agr stores the identity of the "
                "project there; create that directory or delete the link"
            ) from exc
        if place.exists() and not place.is_dir():
            raise StoreWriteError(
                f"state: {place} is not a directory, and agr stores the identity of the project there; move it away"
            ) from exc
        raise store_write_error(config, path, exc) from exc
    with handle, locked(handle, path):
        check(config)
        yield


def claim(config):
    """Called after data validation, under both project identity and storage locks."""
    check(config)
    path = config.state_root / "store.json"
    default = getattr(config, "default_store", None)
    if path.exists() and (default is None or not default.creation_was_cut_short(config)):
        return
    with default.recorded_creation(config) if default is not None else nullcontext():
        if not config.project_identity:
            config.project_identity = secrets.token_hex(16)
            try:
                atomic_write(
                    config.identity_path,
                    json.dumps({"format": "agroute-project-v1", "id": config.project_identity}, sort_keys=True) + "\n",
                )
            except OSError as exc:
                config.project_identity = ""
                raise AgRouteError(
                    f"state: cannot create project identity at {config.identity_path}: {exc}; "
                    "make the project Git metadata writable before writing state"
                ) from exc
        try:
            atomic_write(
                path,
                json.dumps({"format": "agroute-store-v1", "project": config.project_identity}, sort_keys=True) + "\n",
            )
        except OSError as exc:
            raise store_write_error(config, path, exc) from exc
