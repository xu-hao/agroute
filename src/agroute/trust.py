"""One approval per user before a project configuration can run a command or choose the state directory,
and before a default state directory that may have come with the files is used.

The approval is a consent record for the settings a repository ships. It does not protect against
a process that already runs as the user.
"""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys

from .file_boundary import (
    active_win32_file_api,
    can_read_dir,
    can_read_file,
    can_traverse_dir,
    can_write_dir,
    is_reparse_point,
    is_windows,
    open_regular_file,
    path_is_relative_to,
    paths_equal,
    relative_posix_or_str,
    roaming_config_home,
    verify_private_file_fd,
)
from .files import TEMPORARY_NAME, atomic_write, expand_path, locked, read_regular, resolve_path, unlink_file
from .state import StoreWriteError, default_state_directory, git_path, named_git_places
from .validation import AgRouteError, displayable

APPROVAL_FORMAT = "agroute-config-approval-v1"
STORE_FORMAT = "agroute-config-approvals-v1"
# What agroute can leave in a default state directory before it has recorded the store there: also
# `store.json`, and the temporary file of a write that was killed. Nothing here can hold a route or a
# command, and agroute never reads such a temporary file. Anything else needs a record.
_NO_STATE = frozenset({"project.json", "project.lock", "usage.lock", "prices.lock", "pre_plan.lock", "store.json"})
_LOCK_SECONDS = 8.0  # less than the time limit of a host for a hook


class ConfigApprovalError(AgRouteError):
    """A project or `--config` file sets a covered setting that the user has not approved."""

    def __init__(self, message, report):
        super().__init__(message)
        self.details = {"config_approval": report}


def config_home() -> Path:
    return roaming_config_home()


def approvals_path() -> Path:
    """The per-user approval file. It sits beside the user configuration, never in a repository."""
    return resolve_path(config_home() / "agroute" / "approvals.json", "config approval", denied_ok=True)


def covered_settings(override: dict) -> dict:
    """The settings of one project or `--config` file that need approval. Empty commands run nothing."""
    settings = {}
    hooks = override.get("hooks")
    if isinstance(hooks, dict) and hooks.get("pre_plan"):
        settings["hooks.pre_plan"] = list(hooks["pre_plan"])
    agents = override.get("agents")
    for name, spec in sorted(agents.items()) if isinstance(agents, dict) else ():
        if isinstance(spec, dict) and spec.get("usage_probe_cmd"):
            settings[f"agents.{name}.usage_probe_cmd"] = list(spec["usage_probe_cmd"])
    if "state_dir" in override:
        settings["state_dir"] = override["state_dir"]
    return settings


def _printable(text: str) -> str:
    """`text` with control and other unprintable characters escaped, safe to print on a terminal."""
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in text)


def _shell_word(path) -> str:
    """One shell argument: quoted, and without a raw control character or undecodable byte."""
    text = os.fspath(path)
    # Commands are printed on standard error. A character that it does not have is escaped too.
    encoding = getattr(sys.stderr, "encoding", None) or "utf-8"

    def plain(part):
        return part.isprintable() and part.encode(encoding, "ignore").decode(encoding) == part

    if plain(text):
        return shlex.quote(text)
    # The `$'...'` form of bash, zsh and ksh. A path that is not valid UTF-8 gives its bytes back.
    escaped = "".join(
        "\\" + ch if ch in "\\'" else ch if plain(ch) else "".join(f"\\x{b:02x}" for b in os.fsencode(ch))
        for ch in text
    )
    return f"$'{escaped}'"


def shell_quote(text: str) -> str:
    """`shlex.quote`, also for a path that is not valid UTF-8."""
    return shlex.quote(text) if displayable(text) == text else _shell_word(text)


def shown_path(path: str) -> str:
    """A repository path or name for text output.

    One that is not valid UTF-8 is shown as a shell word, `$'caf\\xe9'`, so it differs from a
    directory whose name holds the text of an escape.
    """
    return shell_quote(path) if path.startswith("$'") or displayable(path) != path else path


def approve_command(
    directory: Path, selected: Path | None, project: Path | None, *, user_config=True, store_only=False, check=False,
    state_dir: Path | None = None,
) -> str:
    """The shell command that approves the file as this run selected it, or with `check` only shows it.

    `selected` is the `--config` path before symbolic links are resolved, and `directory` is where
    a project file was looked up. With both a file and a project, only the Python API can name them.
    `user_config=False` names a run without the user configuration, whose `state_dir` can select
    another state directory than the one that waits. `state_dir` keeps the command from approving the
    default state directory, which this run does not use and the message does not name. Variables that name a Git repository are part of
    the selection too, and the shell where the command is pasted may not have them. The command selects the
    same directory as this run, so their relative paths mean the same place.
    """
    places = [f"{name}={_shell_word(value)}" for name, value in named_git_places().items()]
    if selected is None or project is None:
        flags = (("--check", check), ("--store-only", store_only), ("--no-user-config", not user_config))
        command = " ".join([*places, "agr config trust", *(flag for flag, wanted in flags if wanted)])
        if state_dir is not None:
            command += f" --state-dir {_shell_word(state_dir)}"
        if selected is None:
            return f"cd {_shell_word(directory)} && {command}"
        return f"{command} --config {_shell_word(selected)}"
    # -P: import nothing from the directory the command is pasted in, which may be the project.
    router = "" if user_config else ", include_user_config=False"
    router += "" if state_dir is None else ", state_directory=sys.argv[3]"
    options = ", ".join(f"{name}=True" for name, wanted in (("check", check), ("store_only", store_only)) if wanted)
    code = (
        "import sys; from agroute import Router; "
        f"print(Router(sys.argv[1], project=sys.argv[2]{router}).config_trust({options}))"
    )
    # A path that is not ASCII needs UTF-8 mode in a locale without UTF-8, and this process may have it.
    utf8 = ("-X", "utf8") if sys.flags.utf8_mode else ()
    words = (sys.executable, "-P", *utf8, "-c", code, selected, project, *([state_dir] if state_dir is not None else []))
    return " ".join([*places, *(_shell_word(word) for word in words)])


def _repository(capture_root: Path) -> tuple[dict, Path, Path | None]:
    """Return `(identity, base, git_common_dir)` for the checkout that holds `capture_root`.

    Linked worktrees share the identity of their repository. Git metadata that the checkout could
    have written itself is not believed: a `.git` symlink, a `.git` file, or a `commondir` that
    points at another repository gives the directory its own identity instead.
    """
    top = git_path(capture_root, "--show-toplevel")
    common = git_path(capture_root, "--git-common-dir")
    git_dir = git_path(capture_root, "--absolute-git-dir")
    if top and common and git_dir:
        dot_git = top / ".git"
        if not dot_git.is_symlink():
            if dot_git.is_dir() and paths_equal(git_dir, common) and paths_equal(common, dot_git):
                return {"kind": "git", "path": str(common)}, top, common
            if dot_git.is_file() and paths_equal(git_dir.parent, common / "worktrees"):
                # The repository records where each linked worktree is. A checkout cannot write that.
                try:
                    raw_gitdir = (git_dir / "gitdir").read_bytes()
                    if is_windows():
                        raw_gitdir = raw_gitdir.removesuffix(b"\r\n").removesuffix(b"\n")
                    else:
                        raw_gitdir = raw_gitdir.removesuffix(b"\n")
                    listed = os.fsdecode(raw_gitdir)
                    back = (git_dir / listed).resolve()
                except (OSError, ValueError):
                    back = None
                if back is not None and paths_equal(back, dot_git):
                    return {"kind": "git", "path": str(common)}, top, common
    return {"kind": "directory", "path": str(capture_root)}, capture_root, common


def _place(path: Path, base: Path) -> str:
    """`path` relative to the checkout when it is inside, so every linked worktree names it alike."""
    return relative_posix_or_str(path, base)


def _check_store_file(path: Path) -> None:
    fd = open_regular_file(path, follow_symlinks=False)
    try:
        verify_private_file_fd(fd, path)
    finally:
        os.close(fd)


def _read_store(path: Path) -> list[dict]:
    """Approvals in `path`. A file that cannot be read as one gives an error, never an approval."""
    try:
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return []
        try:
            fd = open_regular_file(path, follow_symlinks=False)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EINVAL, errno.EISDIR):
                raise AgRouteError("it is not a regular file") from exc
            raise
        with os.fdopen(fd, "rb") as handle:
            verify_private_file_fd(handle.fileno(), path)
            data = json.loads(handle.read().decode("utf-8"))
    except AgRouteError:
        raise
    except OSError as exc:
        raise AgRouteError(f"it cannot be read ({exc})") from exc
    except ValueError as exc:
        raise AgRouteError(f"it is damaged ({exc}); repair it or move it away") from exc
    if not isinstance(data, dict) or data.get("format") != STORE_FORMAT:
        raise AgRouteError("it is not an agroute approval file; repair it or move it away")
    entries = data.get("approvals")
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("digest"), str) for entry in entries
    ):
        raise AgRouteError("it is not an agroute approval file; repair it or move it away")
    return entries


@contextmanager
def _store_locked(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    with lock.open("a+b") as handle, locked(handle, lock, _LOCK_SECONDS):
        yield


def _cannot_write(exc: OSError, path: Path) -> str:
    return f"the approval file {path} cannot be written ({exc}); make it and its directory writable"


def _open_store(path: Path | None, guarded=()) -> tuple[Path, list[dict]]:
    """The approval file and its entries. `path` is where it was found before, or None to look it up.

    For settings it is not believed inside one of the `guarded` directories, their project. A record of
    a store needs no such rule: files that come with a project cannot name the time in the record.
    """
    path = path or approvals_path()
    inside = next((root for root in guarded if path_is_relative_to(path, root)), None)
    if inside is not None:
        env_var = "APPDATA" if is_windows() else "XDG_CONFIG_HOME"
        raise AgRouteError(
            f"the approval file {path} cannot be used: it is inside the project ({inside}). "
            "Keep it outside: if the project is a plain directory of a larger Git checkout, run "
            "`git init` in the project directory to make it its own repository, "
            f"or set {env_var} to a directory outside the project"
        )
    try:
        return path, _read_store(path)
    except AgRouteError as exc:
        raise AgRouteError(f"the approval file {path} cannot be used: {exc}") from exc


def _write_store(path: Path, entries: list[dict]) -> None:
    payload = json.dumps({"format": STORE_FORMAT, "approvals": entries}, indent=2) + "\n"
    if active_win32_file_api() is not None:
        atomic_write(path, payload, private=True)
    else:
        atomic_write(path, payload)


def _digest(subject: dict) -> str:
    canonical = json.dumps(subject, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entry(subject: dict, **more) -> dict:
    approved_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {**subject, "digest": _digest(subject), "approved_at": approved_at, **more}


class DefaultStore:
    """The default state directory in a place where files can come with a repository or an archive.

    agroute records a store when it creates it, and the user's approval of any other one, in the
    approval file.
    """

    def __init__(self, path: Path):
        self.path = path
        # Looked up once, so a later change of the working directory keeps the same file. A setting
        # that names no directory gives its error when the file is needed.
        try:
            self.approvals = approvals_path()
        except AgRouteError:
            self.approvals = None
        self._usable = False

    def _holds_state(self) -> bool:
        """Whether anything is there that agroute does not put there before it records the store."""
        try:
            entries = list(self.path.iterdir())
        except FileNotFoundError:
            return False
        for entry in entries:
            try:
                st = entry.lstat()
                regular = not is_reparse_point(st) and stat.S_ISREG(st.st_mode)
            except FileNotFoundError:
                continue  # a temporary file that was just renamed
            if not regular or not (entry.name in _NO_STATE or TEMPORARY_NAME.fullmatch(entry.name)):
                return True
        return False

    def _mark(self) -> dict | None:
        """What identifies this very store, or None without a `store.json`.

        agroute writes that file once, with a random identity. `changed_ns` is when the system put it,
        or the link that stands for it, in place. No archive, checkout or copy can choose that time, so
        a store that was unpacked again or replaced is another store. But two files can have the same
        content and time, as two names of one file or when unpacked together. The path tells these
        apart, so a store in a renamed directory needs the user's approval again. The inode number does
        it when one directory was moved to the place of another. The device number is left out: it can
        change with every start of the system. A move across devices is a copy with a new time, but a
        mount can put another store with the same path, inode number, content and time in this place.
        """
        marker = self.path / "store.json"
        try:
            inode, info = self.path.stat().st_ino, marker.lstat()
            digest = hashlib.sha256(read_regular(marker)).hexdigest()
        except FileNotFoundError:
            return None
        return {
            "format": APPROVAL_FORMAT, "state_directory": str(self.path), "inode": inode,
            "store_sha256": digest, "changed_ns": info.st_ctime_ns,
        }

    def _known(self) -> dict | None:
        mark = self._mark()
        digest = _digest(mark) if mark is not None else None
        return next((entry for entry in _open_store(self.approvals)[1] if entry["digest"] == digest), None)

    def report(self) -> dict:
        """`status` is `absent`, `created` (by agroute), `approved` (by the user) or `pending`."""
        report = {"path": str(self.path)}
        try:
            # In this order: a store is recorded before anything else is written there.
            if not self._holds_state():
                return {**report, "status": "absent"}
            if self._mark() is None:
                return {**report, "status": "pending", "approvals_error": self._incomplete()}
            known = self._known()
        except (OSError, AgRouteError) as exc:
            return {**report, "status": "pending", "approvals_error": str(exc)}
        return {**report, "status": "pending" if known is None else "created" if known.get("created") else "approved"}

    def _incomplete(self) -> str:
        marker = self.path / "store.json"
        what = f"{marker} is a link to a missing file" if marker.is_symlink() else f"{self.path} has no store.json"
        return (
            f"{what}, so it is not a complete state directory and cannot be approved; "
            "move it away, or select another state directory with --state-dir PATH"
        )

    def usable(self) -> bool:
        if not self._usable:
            status = self.report()["status"]
            self._usable = status in ("created", "approved")
            return self._usable or status == "absent"
        return True

    def commands(self) -> dict:
        """Every command stored there, for a review, or why they cannot all be shown. Changes nothing."""
        from .routes import review_stored_commands

        found = []
        try:
            found.extend(review_stored_commands(self.path))
        except (OSError, AgRouteError) as exc:
            return {"commands": found, "commands_error": str(exc)}
        return {"commands": found}

    def with_approval(self, entries: list[dict]) -> list[dict]:
        """`entries` with the user's approval of the store that is there now."""
        try:
            mark = self._mark()
        except OSError as exc:
            raise AgRouteError(f"state: {self.path} cannot be approved: {exc}") from exc
        if mark is None:
            raise AgRouteError(f"state: {self._incomplete()}")
        return [*(entry for entry in entries if entry["digest"] != _digest(mark)), _entry(mark)]

    def without_approval(self, entries: list[dict]) -> list[dict]:
        """`entries` without the user's approvals of a store in this place, also of an earlier one.
        The record of a created one stays."""
        return [
            entry for entry in entries
            if entry.get("created") or not paths_equal(entry.get("state_directory"), self.path)
        ]

    def creation_was_cut_short(self, config) -> bool:
        """Whether `store.json` is there alone, without a record, as when a process was killed.

        Nothing there can hold a command, also when an archive brought it, so the store is made anew.
        """
        if config.state_root != self.path or self._holds_state():
            return False
        try:
            return self._known() is None
        except (OSError, AgRouteError):
            return True

    @contextmanager
    def recorded_creation(self, config):
        """Record the store whose `store.json` the body writes, if the place holds no state before.

        A store that later runs could not use for want of a record is not created.
        """
        if config.state_root != self.path or self._holds_state():
            yield
            return
        needed = config.approval.store is self
        with ExitStack() as stack:
            failure = None
            try:
                path, _ = _open_store(self.approvals)  # before the lock, which would create the directory
                stack.enter_context(_store_locked(path))
                _, entries = _open_store(path)
                if not can_write_dir(path.parent):
                    raise PermissionError(f"{path.parent} is not writable")
            except (OSError, AgRouteError) as exc:
                failure = exc
            if failure is not None and needed:
                raise self._not_recorded(failure) from failure
            self._require_no_state()  # the wait for the lock can be long
            self._usable = True  # this run makes it
            try:
                yield
                if failure is None:
                    self._require_no_state()
                    try:
                        _write_store(path, [*entries, _entry(self._mark(), created=True)])
                    except OSError as exc:
                        if needed:
                            raise self._not_recorded(exc) from exc
            except BaseException:
                self._usable = False
                if needed:
                    unlink_file(self.path / "store.json", missing_ok=True)
                raise

    def _require_no_state(self) -> None:
        if self._holds_state():
            raise AgRouteError(_printable(
                f"state: other files arrived in {self.path} while agr created a state directory there, so agr did "
                "not record it as its own; move away what you do not know there and run the command again"
            ))

    def _not_recorded(self, exc) -> StoreWriteError:
        cause = str(exc) if isinstance(exc, AgRouteError) else _cannot_write(exc, self.approvals or approvals_path())
        return StoreWriteError(_printable(
            f"state: cannot create a store in {self.path}, because agr has to record that it made it: {cause}. "
            "Or select a store with --state-dir PATH (or AGROUTE_STATE_DIR), which needs no record"
        ))


def registered_store_usable(capture_root, state_root) -> bool:
    """Whether a default store in the list of repositories can be used without the user's approval.

    The list also names stores that were only looked at, so it is no evidence of who made them.
    """
    path = Path(state_root)
    try:
        if b"\0" in os.fsencode(f"{capture_root}{state_root}"):
            return False
    except UnicodeEncodeError:  # no file can have this name either
        return False
    if path.name == "agroute" and path.parent.name == ".git":
        return True
    if DefaultStore(path).usable():
        return True
    if path.name == ".agroute":
        return False
    project = Path(os.path.realpath(capture_root))
    place, _, guarded = default_state_directory(project, git_path(project, "--git-common-dir", environment=False))
    return paths_equal(place, path) and not guarded


def _is_closed(path) -> bool:
    """Whether a permission is missing to read the file or to enter the directory `path`."""
    try:
        st = os.stat(path)
        if stat.S_ISDIR(st.st_mode):
            return not can_traverse_dir(path)
        return not can_read_file(path)
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def _closed_git_place(checkout: Path, common: Path) -> Path | None:
    """The first place that Git has to read for `checkout` and cannot for want of a permission."""
    git_dir = common
    for place in (checkout, *checkout.parents):  # as Git does, which looks no further than a Git directory
        if os.path.lexists(place / ".git"):
            git_dir = place / ".git"
            break
        if place == common:
            break
    if _is_closed(git_dir):
        return git_dir
    if git_dir.is_file():
        named = os.fsdecode(read_regular(git_dir)).removeprefix("gitdir:").strip()
        git_dir = git_dir.parent / named
    places = (git_dir / "HEAD", git_dir / "commondir", common / "config", common / "objects", common / "refs")
    return next((place for place in places if _is_closed(place)), None)


def store_fault(capture_root, state_root) -> str | None:
    """Why `agr` cannot read a registered store or its checkout: a missing permission, a link to itself or
    a plain file in its place, or a `store.json` that is no regular file or is a broken link. `None` when
    it can, or when nothing is there."""
    checkout, path = Path(capture_root), Path(state_root)
    try:
        if not stat.S_ISDIR(os.stat(path).st_mode):
            return f"{path} is not a directory"
    except (FileNotFoundError, ValueError):
        return None
    except OSError as exc:
        return f"{path}: {exc.strerror}"
    if not can_read_dir(path):  # the next line sees when it cannot be entered
        return f"{path}: Permission denied"
    closed = next((place for place in (path / "store.json", path / "routes.sqlite3", checkout) if _is_closed(place)), None)
    if closed is None and path.name == "agroute":
        closed = _closed_git_place(checkout, path.parent)
    if closed is not None:
        return f"{path}: Permission denied for {closed}"
    marker = path / "store.json"
    try:
        info = os.stat(marker)
    except FileNotFoundError:
        return f"{marker} is a link to a missing file" if marker.is_symlink() else None
    except OSError as exc:
        return f"{marker}: {exc.strerror}"
    return f"{marker} is not a regular file" if not stat.S_ISREG(info.st_mode) else None


def _is_git_dir(path: Path) -> bool:
    """Whether `path` looks like a Git directory, also when it has lost one of its parts."""
    return sum(((path / "HEAD").is_file(), (path / "objects").is_dir(), (path / "refs").is_dir())) >= 2


def git_fault(state_root) -> str | None:
    """Why Git cannot tell whose state directory this is, when Git cannot use its Git directory."""
    path = Path(state_root)
    common = path.parent
    if path.name != "agroute" or not _is_git_dir(common):
        return None
    if paths_equal(git_path(common, "--git-common-dir", environment=False), Path(os.path.realpath(common))):
        return None
    return f"{state_root}: Git cannot use the repository {common} (run `git -C {_shell_word(common)} status` to see why)"


def waiting_stores_note(paths, what="not shown") -> str:
    """One line that names the stores a list leaves out, and how to approve them."""
    names = ", ".join(json.dumps(str(path)) for path in paths)
    many = len(paths) != 1
    # The path selects the store in every directory and with every configuration, and nothing else is approved.
    commands = ", ".join(f"`agr config trust --store-only --state-dir {_shell_word(path)}`" for path in paths)
    return (
        f"agroute: {len(paths)} state director{'ies' if many else 'y'} {what}, because agr has no record that it "
        f"created {'them' if many else 'it'}: {names}. To approve one, run its command: {commands}. "
        "Add --check to see the stored commands first. Delete a state directory that you do not need."
    )


def unreadable_stores_note(stores: dict[str, str], what="not shown") -> str:
    """One line that names the stores a list leaves out because they cannot be read. `{path: error}`."""
    return _printable(
        f"agroute: {len(stores)} state director{'ies' if len(stores) != 1 else 'y'} {what}, because agr cannot "
        f"read {'them' if len(stores) != 1 else 'it'}: {'; '.join(stores[path] for path in sorted(stores))}"
    )


class ConfigApproval:
    """What one run needs approval for: the covered settings of its configuration file, as read once
    with the configuration, and its default state directory.

    The values checked, shown, recorded and run are these in-memory values. The file is not read again.
    """

    def __init__(self, config_path: Path | None, capture_root: Path, settings: dict, *, selection: tuple,
                 store: DefaultStore | None = None, named_store: DefaultStore | None = None,
                 unused: tuple[DefaultStore, Path] | None = None, user_config: bool = True):
        self.config_path = config_path
        self.capture_root = capture_root
        self.settings = settings
        self.selection = selection  # the arguments of `approve_command`, used only for an error
        self.store = store  # only a default store that this run uses and that needs a record
        self.named_store = named_store  # the one of `--state-dir`, which only `--store-only` approves
        self.unused = unused  # a default store that may need a record, and the store used instead of it
        self.user_config = user_config
        # Looked up once, so a later change of the working directory keeps the same file.
        self.path = approvals_path() if settings else store.approvals if store is not None else None
        self._subject = None
        self._guarded = ()
        self._approved = False

    def subject(self) -> dict:
        if self._subject is None:
            identity, base, common = _repository(self.capture_root)
            self._guarded = tuple(path for path in (base, self.capture_root, common) if path is not None)
            self._subject = {
                "format": APPROVAL_FORMAT,
                "repository": identity,
                "config_file": _place(self.config_path, base),
                "run_directory": _place(self.capture_root, base),
                "settings": self.settings,
            }
        return self._subject

    def digest(self) -> str:
        return _digest(self.subject())

    def _store(self) -> tuple[Path, list[dict]]:
        self.subject()
        return _open_store(self.path, self._guarded)

    def _selected_store(self, store_only: bool) -> DefaultStore | None:
        return self.named_store if store_only and self.named_store is not None else self.store

    def report(self, *, commands: bool = False, store_only: bool = False) -> dict:
        """What is approved or waiting, for display. Never raises for an unusable approval file.

        `commands` adds the commands stored in a default state directory that waits.
        """
        report = self._settings_report()
        selected = self._selected_store(store_only)
        store = selected.report() if selected is not None else None
        waiting = {report["status"], store["status"] if store else None}
        status = next((status for status in ("pending", "approved") if status in waiting), "not_needed")
        if commands and store and store["status"] == "pending":
            store.update(selected.commands())
        return {**report, "status": status, "state_directory": store}

    def _shown_path(self) -> str | None:
        try:
            return str(self.path or approvals_path())
        except AgRouteError:
            return None  # its error is in `approvals_error` when the file is needed

    def _settings_report(self) -> dict:
        if self.config_path is None:
            return {"format": APPROVAL_FORMAT, "status": "not_needed", "config_path": None, "settings": {},
                    "approvals_path": self._shown_path()}
        report = {
            **self.subject(),
            "config_path": str(self.config_path),
            "digest": self.digest(),
            "approvals_path": self._shown_path(),
        }
        if not self.settings:
            return {**report, "status": "not_needed"}
        try:
            _, entries = self._store()
        except AgRouteError as exc:
            return {**report, "status": "pending", "approvals_error": str(exc)}
        approved = any(entry["digest"] == report["digest"] for entry in entries)
        return {**report, "status": "approved" if approved else "pending"}

    def require(self, name: str) -> None:
        """Stop unless `name` is not set by this file or the user approved the file's covered settings."""
        if name not in self.settings or self._approved:
            return
        settings = self._settings_report()
        if settings["status"] == "approved":
            self._approved = True
            return
        self._stop(
            f"config: {self.config_path} sets {name}, which needs your approval before agr uses it "
            f"in {settings['repository']['path']}."
        )

    def require_store(self) -> None:
        """Stop when the default state directory holds a store that agroute did not create and the user did not approve."""
        if not self.store.usable():
            self._stop(
                f"state: agr has no record that it created the state directory {self.store.path}. It may have "
                "come with the files, and agr runs commands stored there, so it needs your approval before "
                "agr uses it.",
                for_store=True,
            )

    def _stop(self, reason: str, *, for_store: bool = False) -> None:
        report = self.report()
        settings, store = self._settings_report(), report["state_directory"] or {"status": None}
        # `agr config trust` approves all that waits at once, so name it all. When the approval file
        # cannot hold the settings of this project, the store alone can still be approved.
        store_only = for_store and "approvals_error" in settings and "approvals_error" not in store
        parts = [store] if store_only else [settings, store]
        waiting = [f"{key} = {json.dumps(value)}" for key, value in self.settings.items()
                   if settings["status"] == "pending" and not store_only]
        if store["status"] == "pending":
            waiting.append(f"default state directory = {json.dumps(store['path'])}")
        errors = dict.fromkeys(part["approvals_error"] for part in parts if "approvals_error" in part)
        notes = "".join(f" Note: {error}." for error in errors)
        user_config = self.user_config or store["status"] != "pending"
        look = (
            "\nTo see the commands stored there without running them, run:\n"
            + approve_command(*self.selection, user_config=user_config, check=True)
            if store["status"] == "pending" else ""
        )
        # Paths and values come from the repository: print none of their control characters, so a
        # value cannot start a line of its own. The command, quoted for a shell, is the last line.
        raise ConfigApprovalError(
            _printable(f"{reason} Settings waiting for approval: {'; '.join(waiting)}.{notes}")
            + look
            + "\nReview them. To approve, run the command on the next line:\n"
            + approve_command(
                *self.selection, user_config=user_config, store_only=store_only,
                state_dir=self.unused[1] if self.unused is not None and not self.unused[0].usable() else None,
            ),
            report,
        )

    @contextmanager
    def _entries_locked(self, action: str, *, for_settings: bool):
        """The approval file and its entries under its lock, with every failure as a clear error."""
        read = self._store if for_settings else lambda: _open_store(self.path)
        try:
            try:
                path, _ = read()  # before the lock, which would create the directory
            except AgRouteError as exc:
                if not for_settings or self.store is None:
                    raise
                _open_store(self.path)  # fails for a file that also a state directory cannot use
                raise AgRouteError(f"{exc}. To {action} only the state directory, add --store-only") from exc
            with _store_locked(path):
                yield read()
        except AgRouteError as exc:
            raise AgRouteError(_printable(f"config {action}: {exc}")) from exc
        except OSError as exc:
            raise AgRouteError(_printable(f"config {action}: {_cannot_write(exc, self.path or approvals_path())}")) from exc

    def approve(self, *, store_only: bool = False, without_review: bool = False) -> dict:
        """Record the approval of exactly the settings this object holds, and of its default store.

        A store whose commands `report` cannot all show is approved only `without_review`. The result
        then has the reason in `commands_error`.
        """
        store = self._selected_store(store_only)
        store_waits = store is not None and store.report()["status"] == "pending"
        settings = bool(self.settings) and not store_only
        if not settings and not store_waits:
            return self.report(store_only=store_only)
        if store_waits:
            store.with_approval([])  # one that nothing can approve gives that reason first
        hidden = store.commands().get("commands_error") if store_waits else None
        if hidden is not None and not without_review:
            raise AgRouteError(_printable(
                f"config trust: agr cannot show every command stored in {store.path}: {hidden}. Nothing was approved. "
                "If you know who made this state directory, add --without-review to approve it all the same. "
                "Otherwise delete it, or select another one with --state-dir PATH"
            ))
        with self._entries_locked("trust", for_settings=settings) as (path, entries):
            kept = list(entries)
            if settings and not any(entry["digest"] == self.digest() for entry in entries):
                kept.append(_entry(self.subject()))
            if store_waits:
                kept = store.with_approval(kept)
            if kept != entries:
                _write_store(path, kept)
        self._approved = self._approved or settings
        report = self.report(store_only=store_only)
        if hidden is not None:
            report["state_directory"]["commands_error"] = hidden
        return report

    def withdraw(self, *, store_only: bool = False) -> dict:
        """Remove every approval recorded for this file in this repository, and that of its default
        store. A store that agroute created stays usable."""
        settings = self.config_path is not None and not store_only
        store = self._selected_store(store_only)
        path = self.path or approvals_path()
        removed = 0
        if (settings or store is not None) and (path.exists() or path.is_symlink()):
            with self._entries_locked("untrust", for_settings=settings) as (path, entries):
                kept = list(entries)
                if settings:
                    place = (self.subject()["repository"], self.subject()["config_file"])
                    kept = [entry for entry in kept if (entry.get("repository"), entry.get("config_file")) != place]
                if store is not None:
                    kept = store.without_approval(kept)
                removed = len(entries) - len(kept)
                if removed:
                    _write_store(path, kept)
        if not store_only:
            self._approved = False
        if store is not None:
            store._usable = False
        return {**self.report(store_only=store_only), "removed": removed}


def require_approval(config, name: str) -> None:
    """Stop when the project file of `config` sets `name` without the user's approval."""
    approval = getattr(config, "approval", None)
    if approval is not None:
        approval.require(name)
