"""One approval per user before a project configuration can run a command or choose the state directory.

The approval is a consent record for the settings a repository ships. It does not protect against
a process that already runs as the user.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys

from .files import atomic_write, expand_path, resolve_path
from .state import git_path
from .validation import AgRouteError, displayable

APPROVAL_FORMAT = "agroute-config-approval-v1"
STORE_FORMAT = "agroute-config-approvals-v1"


class ConfigApprovalError(AgRouteError):
    """A project or `--config` file sets a covered setting that the user has not approved."""

    def __init__(self, message, report):
        super().__init__(message)
        self.details = {"config_approval": report}


def config_home() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return expand_path(base, "XDG_CONFIG_HOME") if base else Path.home() / ".config"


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
    if text.isprintable():
        return shlex.quote(text)
    # The `$'...'` form of bash, zsh and ksh. A path that is not valid UTF-8 gives its bytes back.
    escaped = "".join(
        "\\" + ch if ch in "\\'" else ch if ch.isprintable() else "".join(f"\\x{b:02x}" for b in os.fsencode(ch))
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


def approve_command(directory: Path, selected: Path | None, project: Path | None) -> str:
    """The shell command that approves the file as this run selected it.

    `selected` is the `--config` path before symbolic links are resolved, and `directory` is where
    a project file was looked up. With both a file and a project, only the Python API can name them.
    """
    if selected is None:
        return f"cd {_shell_word(directory)} && agr config trust"
    if project is None:
        return f"agr config trust --config {_shell_word(selected)}"
    # -P: import nothing from the directory the command is pasted in, which may be the project.
    code = "import sys; from agroute import Router; print(Router(sys.argv[1], project=sys.argv[2]).config_trust())"
    return " ".join(_shell_word(word) for word in (sys.executable, "-P", "-c", code, selected, project))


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
            if dot_git.is_dir() and git_dir == common == dot_git:
                return {"kind": "git", "path": str(common)}, top, common
            if dot_git.is_file() and git_dir.parent == common / "worktrees":
                # The repository records where each linked worktree is. A checkout cannot write that.
                try:
                    listed = os.fsdecode((git_dir / "gitdir").read_bytes().removesuffix(b"\n"))
                    back = (git_dir / listed).resolve()
                except (OSError, ValueError):
                    back = None
                if back == dot_git:
                    return {"kind": "git", "path": str(common)}, top, common
    return {"kind": "directory", "path": str(capture_root)}, capture_root, common


def _place(path: Path, base: Path) -> str:
    """`path` relative to the checkout when it is inside, so every linked worktree names it alike."""
    return path.relative_to(base).as_posix() if path.is_relative_to(base) else str(path)


def _check_store_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise AgRouteError("it is not a regular file")
    if info.st_uid != os.geteuid():
        raise AgRouteError("it belongs to another user")
    if info.st_mode & 0o022:
        raise AgRouteError("its group or other users can write it (run chmod 600 on it)")


def _read_store(path: Path) -> list[dict]:
    """Approvals in `path`. A file that cannot be read as one gives an error, never an approval."""
    try:
        if not path.exists() and not path.is_symlink():
            return []
        _check_store_file(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise AgRouteError(f"it cannot be read ({exc})") from exc
    if not isinstance(data, dict) or data.get("format") != STORE_FORMAT:
        raise AgRouteError("it is not an agroute approval file")
    entries = data.get("approvals")
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("digest"), str) for entry in entries
    ):
        raise AgRouteError("it is not an agroute approval file")
    return entries


@contextmanager
def _store_locked(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class ConfigApproval:
    """The covered settings of one configuration file, as read once with the configuration.

    The values checked, shown, recorded and run are these in-memory values. The file is not read again.
    """

    def __init__(self, config_path: Path, capture_root: Path, settings: dict, *, selection: tuple):
        self.config_path = config_path
        self.capture_root = capture_root
        self.settings = settings
        self.selection = selection  # the arguments of `approve_command`, used only for an error
        # Looked up once, so a later change of the working directory keeps the same file.
        self.path = approvals_path() if settings else None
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
        canonical = json.dumps(self.subject(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _store(self) -> tuple[Path, list[dict]]:
        self.subject()
        path = self.path or approvals_path()
        inside = next((root for root in self._guarded if path.is_relative_to(root)), None)
        if inside is not None:
            raise AgRouteError(
                f"the approval file {path} cannot be used: it is inside the project ({inside}). "
                "Keep it outside: if the project is a plain directory of a larger Git checkout, run "
                "`git init` in the project directory to make it its own repository, "
                "or set XDG_CONFIG_HOME to a directory outside the project"
            )
        try:
            return path, _read_store(path)
        except AgRouteError as exc:
            raise AgRouteError(f"the approval file {path} cannot be used: {exc}") from exc

    def report(self) -> dict:
        """What is approved or waiting, for display. Never raises for an unusable approval file."""
        report = {
            **self.subject(),
            "config_path": str(self.config_path),
            "digest": self.digest(),
            "approvals_path": str(self.path or approvals_path()),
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
        report = self.report()
        if report["status"] == "approved":
            self._approved = True
            return
        waiting = "; ".join(f"{key} = {json.dumps(value)}" for key, value in self.settings.items())
        store_note = f" Note: {report['approvals_error']}." if "approvals_error" in report else ""
        # Paths and values come from the repository: print none of their control characters, so a
        # value cannot start a line of its own. The command, quoted for a shell, is the last line.
        raise ConfigApprovalError(
            _printable(
                f"config: {self.config_path} sets {name}, which needs your approval before agr uses it "
                f"in {report['repository']['path']}. Settings waiting for approval: {waiting}.{store_note}"
            )
            + "\nReview them. To approve, run the command on the next line:\n"
            + approve_command(*self.selection),
            report,
        )

    def approve(self) -> dict:
        """Record the approval of exactly the settings this object holds."""
        if not self.settings:
            return self.report()
        try:
            path, _ = self._store()  # before the lock, which would create the directory
        except AgRouteError as exc:
            raise AgRouteError(_printable(f"config trust: {exc}")) from exc
        try:
            with _store_locked(path):
                try:
                    _, entries = self._store()
                except AgRouteError as exc:
                    raise AgRouteError(_printable(f"config trust: {exc}")) from exc
                digest = self.digest()
                if not any(entry["digest"] == digest for entry in entries):
                    approved_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    entries.append({**self.subject(), "digest": digest, "approved_at": approved_at})
                    atomic_write(path, json.dumps({"format": STORE_FORMAT, "approvals": entries}, indent=2) + "\n")
        except OSError as exc:
            raise AgRouteError(_printable(f"config trust: unable to write {path}: {exc}")) from exc
        self._approved = True
        return self.report()

    def withdraw(self) -> dict:
        """Remove every approval recorded for this file in this repository."""
        subject = self.subject()
        path = self.path or approvals_path()
        removed = 0
        if path.exists() or path.is_symlink():
            with _store_locked(path):
                try:
                    _, entries = self._store()
                except AgRouteError as exc:
                    raise AgRouteError(_printable(f"config untrust: {exc}")) from exc
                kept = [
                    entry for entry in entries
                    if (entry.get("repository"), entry.get("config_file"))
                    != (subject["repository"], subject["config_file"])
                ]
                removed = len(entries) - len(kept)
                if removed:
                    atomic_write(path, json.dumps({"format": STORE_FORMAT, "approvals": kept}, indent=2) + "\n")
        self._approved = False
        return {**self.report(), "removed": removed}


def require_approval(config, name: str) -> None:
    """Stop when the project file of `config` sets `name` without the user's approval."""
    approval = getattr(config, "approval", None)
    if approval is not None:
        approval.require(name)
