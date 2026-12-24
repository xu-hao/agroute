"""agroute uses no default route store that may have come with the files before the user approves it (#317)."""

from contextlib import closing, contextmanager
import fcntl
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from agroute import ConfigApprovalError, Router, trust
from agroute.adapters import get_adapter
from agroute.calibration import _collect_telemetry_sources, read_calibration_store
from agroute.cli import main
from agroute.usage import _probe_codex_app_server

NOW = "2026-12-15T12:00:00Z"
RECEIPT = {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
           "selection": {"cap_met": True, "needs_review": False}}
USAGE_SET = ["usage", "set", "--agent", "codex", "--session-used-pct", "5"]
MIGRATE_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate-routes.py"


def git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "protocol.file.allow=always", *args],
        check=True, capture_output=True,
    )


def run(capsys, *argv):
    code = main([*argv, "--no-user-config"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def approvals_file():
    return Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "approvals.json"


def recorded_stores():
    if not approvals_file().exists():
        return set()
    entries = json.loads(approvals_file().read_text())["approvals"]
    return {entry["state_directory"] for entry in entries if "state_directory" in entry}


@pytest.fixture
def marker(tmp_path, monkeypatch):
    """The file that the stored worker command, a harmless stand-in for `codex`, creates when it runs."""
    path = tmp_path / "worker-ran"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text(f"#!/bin/sh\necho ran > {shlex.quote(str(path))}\n")
    (bin_dir / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return path


def plan_route(project):
    router = Router(project=project, include_user_config=False)
    return router.plan("agy", RECEIPT, include_agents=["codex"], pid=os.getpid(), now=NOW)["route_id"]


def ship(tmp_path, layout):
    """Unpack or clone a repository that carries a store with one route. Returns `(project, store, route)`."""
    if layout == "archive":
        origin = tmp_path / "origin"
        origin.mkdir()
        route = plan_route(origin)
        project = tmp_path / "unpacked"
        shutil.copytree(origin, project)
        forget_repositories()
        return project, project / ".agroute", route
    origin, route = committed_bare(tmp_path, layout=layout)
    git(tmp_path, "clone", str(origin), str(tmp_path / "clone"))
    project = tmp_path / "clone" / "embedded.git"
    return (project / "refs" if layout == "bare-subdirectory" else project), project / "agroute", route


def committed_bare(tmp_path, name="embedded.git", layout="bare"):
    """A repository with a committed directory `name`, laid out as a bare repository, with a store."""
    origin = tmp_path / "origin"
    git(tmp_path, "init", "-b", "main", str(origin))
    embedded = origin / name
    git(tmp_path, "init", "--bare", str(embedded))
    route = plan_route(embedded)
    for part in ("refs/heads", "objects/info", "objects/pack"):
        (embedded / part / "keep").write_text("")
    (embedded / "agroute.toml").write_text("")
    if layout == "bare-that-names-a-worktree":
        (origin / "work").mkdir()
        (origin / "work" / "keep").write_text("")
        git(origin, "config", "-f", str(embedded / "config"), "core.bare", "false")
        git(origin, "config", "-f", str(embedded / "config"), "core.worktree", "../work")
        git(origin, "add", "work")
    git(origin, "add", "-f", name)
    git(origin, "commit", "-m", "init")
    forget_repositories()
    return origin, route


def forget_repositories():
    """The user who gets the files never used the original, so the user's list does not name it."""
    (Path(os.environ["AGROUTE_SPOOL_DIR"]) / "repositories.json").unlink(missing_ok=True)


def paste(tmp_path, command):
    """Run a printed command in a shell, from another directory, as a user pastes it."""
    bin_dir = tmp_path / "paste-bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "agr").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -P -m agroute "$@"\n')
    (bin_dir / "agr").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(["bash", "-c", command], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


def commands_in(err):
    return [line for line in err.splitlines() if "config trust" in line and line.startswith(("cd ", "agr "))]


def register(project, store):
    """Name a store in the list of repositories, as an earlier version did after only looking at it."""
    path = Path(os.environ["AGROUTE_SPOOL_DIR"]) / "repositories.json"
    listed = json.loads(path.read_text())["repositories"] if path.exists() else []
    listed.append({"capture_root": str(project), "state_root": str(store), "repository_id": "viewed"})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": "agroute-repositories-v1", "repositories": listed}))


def elsewhere(tmp_path, monkeypatch):
    """Continue in the checkout of another project."""
    other = tmp_path / "elsewhere"
    git(tmp_path, "init", str(other))
    monkeypatch.chdir(other)
    return other


@contextmanager
def approvals_lock_held(limit):
    """Another process holds the lock. Fails, instead of hanging, when the body waits `limit` seconds."""
    lock = approvals_file().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)

    def stop(*_):
        raise TimeoutError("still waiting for approvals.lock")

    before = signal.signal(signal.SIGALRM, stop)
    started = time.monotonic()
    with lock.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        signal.alarm(limit)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, before)
    assert time.monotonic() - started < limit - 1


@pytest.mark.parametrize("layout", ["archive", "bare", "bare-subdirectory", "bare-config-file",
                                    "bare-that-names-a-worktree"])
def test_a_shipped_route_runs_only_after_the_user_approves_its_store(tmp_path, capsys, monkeypatch, marker, layout):
    project, store, route = ship(tmp_path, layout)
    before = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    flags = ["--config", str(project / "agroute.toml")] if layout == "bare-config-file" else []
    monkeypatch.chdir(tmp_path if flags else project)
    monkeypatch.setattr(sys, "stdin", io.StringIO("hello"))

    for argv in (["exec", route, "--no-channel"], ["exec", route, "--resume"], ["send", route, "hello"],
                 ["interrupt", route], ["list"], ["list", "--current-repo"], ["show", route],
                 ["close", route, "--status", "cancelled"], ["attach", route, "--pid", str(os.getpid())],
                 ["usage", "show"], ["usage", "set", "--agent", "codex", "--session-used-pct", "5"],
                 ["candidates", "--host", "agy", "--include-agents", "codex"], ["tui", "--no-probe"]):
        code, _, err = run(capsys, *argv, *flags)
        assert code == 1, argv
        assert str(store) in err and "needs your approval" in err and "agr config trust" in err, argv
        assert not marker.exists(), argv
    with pytest.raises(ConfigApprovalError, match="needs your approval"):
        Router(flags[1] if flags else None, include_user_config=False).list_routes()
    assert {path: path.read_bytes() for path in store.rglob("*") if path.is_file()} == before

    # Commands that do not need the store keep working, and none of them approves it.
    code, out, _ = run(capsys, "paths", *flags)
    assert code == 0 and json.loads(out)["state_root"] == str(store) and json.loads(out)["config_approval"] == "pending"
    code, out, _ = run(capsys, "config", "trust", "--check", *flags)
    assert code == 0 and json.loads(out)["status"] == "pending"
    shown = json.loads(out)["state_directory"]
    assert (shown["path"], shown["status"]) == (str(store), "pending")
    assert [entry["route_id"] for entry in shown["commands"]] == [route]
    assert "codex" in shown["commands"][0]["command"][0]

    code, out, _ = run(capsys, "config", "trust", *flags)
    assert code == 0 and json.loads(out)["status"] == "approved"
    assert json.loads(out)["state_directory"] == {"path": str(store), "status": "approved"}
    run(capsys, "exec", route, "--no-channel", *flags)
    assert marker.exists()

    code, out, _ = run(capsys, "config", "untrust", *flags)
    assert code == 0 and json.loads(out)["removed"] == 1 and json.loads(out)["status"] == "pending"
    marker.unlink()
    assert run(capsys, "exec", route, "--no-channel", *flags)[0] == 1 and not marker.exists()


def test_the_printed_command_approves_the_store(tmp_path, capsys, monkeypatch, marker):
    project, store, route = ship(tmp_path, "archive")
    monkeypatch.chdir(project)
    # A state directory in the user's own configuration would hide the store from the printed command.
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True, exist_ok=True)
    user_config.write_text(f'state_dir = "{tmp_path / "mine"}"\n')
    code, _, err = run(capsys, "exec", route, "--no-channel")
    command = err.strip().splitlines()[-1]
    assert code == 1 and command == f"cd {project} && agr config trust --no-user-config"
    assert main(shlex.split(command)[4:]) == 0
    capsys.readouterr()
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()


def test_settings_and_store_are_shown_and_approved_together(tmp_path, capsys, monkeypatch, marker):
    project, store, route = ship(tmp_path, "archive")
    (project / "agroute.toml").write_text('[agents.codex]\nusage_probe_cmd = ["true"]\n')
    monkeypatch.chdir(project)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and str(store) in err and "agents.codex.usage_probe_cmd" in err
    code, out, _ = run(capsys, "config", "trust")
    shown = json.loads(out)
    assert code == 0 and shown["settings"] == {"agents.codex.usage_probe_cmd": ["true"]}
    assert shown["state_directory"] == {"path": str(store), "status": "approved"}
    code, out, _ = run(capsys, "config", "untrust")
    assert code == 0 and json.loads(out)["removed"] == 2


@pytest.mark.parametrize("kind", ["directory", "bare", "bare-clone", "worktree-first"])
def test_a_store_that_agroute_creates_needs_no_step(tmp_path, capsys, monkeypatch, marker, kind):
    project = tmp_path / "project"
    if kind == "directory":
        project.mkdir()
    elif kind == "bare":
        git(tmp_path, "init", "--bare", str(project))
    else:
        source = tmp_path / "source"
        git(tmp_path, "init", "-b", "main", str(source))
        git(source, "commit", "--allow-empty", "-m", "init")
        git(tmp_path, "clone", "--bare", str(source), str(project))
    first = project
    if kind == "worktree-first":
        first = tmp_path / "linked"
        git(project, "worktree", "add", "-b", "other", str(first), "main")
    monkeypatch.chdir(first)
    assert run(capsys, "list")[0] == 0
    route = plan_route(first)
    monkeypatch.chdir(project)
    marker.unlink(missing_ok=True)
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()
    code, out, _ = run(capsys, "list", "--json")
    assert code == 0 and route in out
    code, out, _ = run(capsys, "paths")
    assert json.loads(out)["config_approval"] == "not_needed"
    # Withdrawing approvals does not take away a store that agroute created.
    assert run(capsys, "config", "untrust")[0] == 0
    assert run(capsys, "list")[0] == 0


@pytest.mark.parametrize("kind", ["checkout", "worktree", "bare-worktree", "submodule", "separate-git-dir",
                                  "bare-beside-worktrees"])
def test_git_checkouts_need_no_step_after_an_upgrade(tmp_path, capsys, monkeypatch, marker, kind):
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    git(source, "commit", "--allow-empty", "-m", "init")
    project = source
    if kind == "worktree":
        project = tmp_path / "linked"
        git(source, "worktree", "add", "-b", "other", str(project), "main")
    elif kind == "bare-worktree":
        git(tmp_path, "clone", "--bare", str(source), str(tmp_path / "bare.git"))
        project = tmp_path / "linked"
        git(tmp_path / "bare.git", "worktree", "add", str(project), "main")
    elif kind == "submodule":
        outer = tmp_path / "outer"
        git(tmp_path, "init", "-b", "main", str(outer))
        git(outer, "submodule", "add", str(source), "inner")
        project = outer / "inner"
    elif kind == "separate-git-dir":
        project = tmp_path / "separate"
        git(tmp_path, "clone", "--separate-git-dir", str(tmp_path / "elsewhere"), str(source), str(project))
    elif kind == "bare-beside-worktrees":
        project = tmp_path / "layout"
        project.mkdir()
        git(tmp_path, "clone", "--bare", str(source), str(project / ".bare"))
        (project / ".git").write_text("gitdir: ./.bare\n")
    route = plan_route(project)
    approvals_file().unlink(missing_ok=True)  # a store of an earlier version: agroute has no record of it
    monkeypatch.chdir(project)
    marker.unlink(missing_ok=True)
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()
    code, out, _ = run(capsys, "list", "--json")
    assert code == 0 and route in out
    assert json.loads(run(capsys, "paths")[1])["config_approval"] == "not_needed"
    for command in ("trust", "untrust"):
        code, out, _ = run(capsys, "config", command)
        assert code == 0 and json.loads(out)["status"] == "not_needed" and json.loads(out)["state_directory"] is None
    # The list of repositories names it too, so another project still shows its routes.
    other = tmp_path / "other"
    git(tmp_path, "init", str(other))
    monkeypatch.chdir(other)
    assert route in run(capsys, "list", "--json")[1]


def test_a_store_without_a_record_is_not_accepted_because_it_was_viewed(tmp_path, capsys, monkeypatch, marker):
    project, store, route = ship(tmp_path, "archive")
    # What an earlier version left behind after `agr list` in that directory.
    spool = Path(os.environ["AGROUTE_SPOOL_DIR"])
    entry = {"capture_root": str(project), "state_root": str(store), "repository_id": "viewed"}
    (spool / "repositories.json").write_text(
        json.dumps({"format": "agroute-repositories-v1", "repositories": [entry]})
    )
    monkeypatch.chdir(project)
    assert run(capsys, "exec", route, "--no-channel")[0] == 1 and not marker.exists()

    # Another project does not read it through the list of repositories either.
    home = tmp_path / "home"
    git(tmp_path, "init", str(home))
    monkeypatch.chdir(home)
    code, out, _ = run(capsys, "list", "--json")
    assert code == 0 and route not in out
    assert run(capsys, "show", route)[0] == 1
    payload = {"session_id": "s-1", "cwd": str(project), "workspacePaths": [str(project)]}
    before = (store / "routes.sqlite3").read_bytes()
    for event in ("session-start", "post-tool", "stop", "session-end"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        code, out, _ = run(capsys, "hook", event, "--host", "claude")
        assert code == 0 and isinstance(json.loads(out), dict)
        assert route not in out
    assert (store / "routes.sqlite3").read_bytes() == before

    monkeypatch.chdir(project)
    assert run(capsys, "config", "trust")[0] == 0
    monkeypatch.chdir(home)
    assert route in run(capsys, "list", "--json")[1]


def test_a_hook_in_a_directory_that_waits_does_not_fail_the_host(tmp_path, capsys, monkeypatch):
    project, store, _ = ship(tmp_path, "archive")
    monkeypatch.chdir(project)
    before = sorted(store.iterdir())
    for event in ("session-start", "post-tool", "subagent-start", "stop", "session-end"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s-1", "cwd": str(project)})))
        code, out, _ = run(capsys, "hook", event, "--host", "claude")
        assert code == 0 and json.loads(out) == {}
    assert sorted(store.iterdir()) == before


@pytest.mark.parametrize("how", ["project", "state-directory"])
def test_a_store_in_a_renamed_directory_needs_an_approval(tmp_path, capsys, monkeypatch, marker, how):
    project, target = tmp_path / "project", tmp_path / "renamed"
    project.mkdir()
    route = plan_route(project)
    if how == "project":
        project.rename(target)
    else:
        target.mkdir()
        (project / ".agroute").rename(target / ".agroute")
    monkeypatch.chdir(target)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and "needs your approval" in err and not marker.exists()
    assert run(capsys, "config", "trust")[0] == 0
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()


@pytest.fixture
def same_change_time(monkeypatch):
    """Give every `store.json` one change time, as files of one download can have. No test can set that time."""
    real = Path.lstat

    class Same:
        st_ctime_ns = 1

        def __init__(self, info):
            self._info = info

        def __getattr__(self, name):
            return getattr(self._info, name)

    monkeypatch.setattr(Path, "lstat", lambda self: Same(real(self)) if self.name == "store.json" else real(self))


@pytest.mark.parametrize("kind", ["hard-link", "created-beside-a-hard-link", "equal-files", "bare-directories"])
def test_a_record_covers_one_place(tmp_path, capsys, monkeypatch, marker, request, kind):
    if kind != "hard-link":
        request.getfixturevalue("same_change_time")
    if kind == "bare-directories":
        origin, route = committed_bare(tmp_path)
        shutil.copytree(origin / "embedded.git", origin / "second.git")
        git(origin, "add", "-f", "second.git")
        git(origin, "commit", "-m", "second")
        git(tmp_path, "clone", str(origin), str(tmp_path / "clone"))
        docs, tools = tmp_path / "clone" / "embedded.git", tmp_path / "clone" / "second.git"
        first, second = docs / "agroute", tools / "agroute"
    else:
        tools, second, route = ship(tmp_path, "archive")
        docs = tmp_path / "docs"
        first = docs / ".agroute"
        shutil.copytree(tools, docs)
        if kind != "equal-files":
            (first / "store.json").unlink()
            os.link(second / "store.json", first / "store.json")
        if kind == "created-beside-a-hard-link":
            for entry in first.iterdir():
                if entry.name not in ("store.json", "project.json"):
                    shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    assert (first / "store.json").read_bytes() == (second / "store.json").read_bytes()
    monkeypatch.chdir(docs)
    if kind == "created-beside-a-hard-link":
        assert run(capsys, *USAGE_SET)[0] == 0
    else:
        assert run(capsys, "config", "trust")[0] == 0
    assert recorded_stores() >= {str(first)}
    monkeypatch.chdir(tools)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and "needs your approval" in err and not marker.exists()


@pytest.mark.parametrize("how", ["copy", "copy-back", "replace-in-place"])
def test_a_record_does_not_travel_with_the_store(tmp_path, capsys, monkeypatch, marker, how):
    project = tmp_path / "project"
    project.mkdir()
    route = plan_route(project)
    target = tmp_path / "target"
    if how == "copy":
        shutil.copytree(project, target)
    elif how == "copy-back":
        # The same place, names and identity, but other files: a returned archive, for example.
        shutil.copytree(project, tmp_path / "archive")
        shutil.rmtree(project)
        target = project
        shutil.copytree(tmp_path / "archive", target)
    else:
        shutil.copytree(project, tmp_path / "archive")
        target = project
        shutil.copytree(tmp_path / "archive", target, dirs_exist_ok=True)
    monkeypatch.chdir(target)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and "needs your approval" in err and not marker.exists()


def test_a_state_directory_the_user_selects_needs_no_approval_and_gives_none(tmp_path, capsys, monkeypatch, marker):
    project, store, route = ship(tmp_path, "archive")
    monkeypatch.chdir(project)
    known = recorded_stores()
    run(capsys, "exec", route, "--no-channel", "--state-dir", str(store))
    assert marker.exists()
    monkeypatch.setenv("AGROUTE_STATE_DIR", str(store))
    assert route in run(capsys, "list", "--json")[1]
    monkeypatch.delenv("AGROUTE_STATE_DIR")
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True, exist_ok=True)
    user_config.write_text(f'state_dir = "{store}"\n')
    assert main(["list", "--json"]) == 0 and route in capsys.readouterr().out
    assert recorded_stores() == known and str(store) not in known
    assert run(capsys, "list")[0] == 1


def test_an_identity_that_agroute_left_for_another_state_directory_is_no_store(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    usage = ["usage", "set", "--agent", "codex", "--session-used-pct", "5"]
    assert run(capsys, *usage, "--state-dir", str(tmp_path / "mine"))[0] == 0
    assert (project / ".agroute" / "project.json").exists()
    approvals_file().unlink(missing_ok=True)
    assert run(capsys, *usage)[0] == 0
    assert run(capsys, "usage", "show")[0] == 0


@pytest.mark.parametrize("name", ["exec", "routes.sqlite3-journal", "usage.lock", "tmpabcd1234"])
def test_a_shipped_part_of_a_store_is_not_completed_and_recorded(tmp_path, capsys, monkeypatch, name):
    project = tmp_path / "project"
    (project / ".agroute").mkdir(parents=True)
    (project / ".agroute" / "project.json").write_text(json.dumps({"format": "agroute-project-v1", "id": "a" * 32}))
    if name == "exec":
        (project / ".agroute" / "exec").mkdir()
    elif name in ("usage.lock", "tmpabcd1234"):
        (project / ".agroute" / name).symlink_to(tmp_path / "victim")
    else:
        (project / ".agroute" / name).write_text("x")
    monkeypatch.chdir(project)
    for argv in (["usage", "set", "--agent", "codex", "--session-used-pct", "5"], ["config", "trust"]):
        code, _, err = run(capsys, *argv)
        assert code == 1 and str(project / ".agroute") in err
    assert not (project / ".agroute" / "store.json").exists() and not (tmp_path / "victim").exists()
    assert not recorded_stores()


def test_a_store_is_not_created_where_it_could_not_be_used_again(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    checkout = tmp_path / "checkout"
    git(tmp_path, "init", str(checkout))
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(blocked))
    monkeypatch.chdir(project)
    usage = ["usage", "set", "--agent", "codex", "--session-used-pct", "5"]
    code, _, err = run(capsys, *usage)
    assert code == 1 and "approvals.json" in err and "--state-dir" in err
    assert not (project / ".agroute" / "store.json").exists()
    assert run(capsys, "list")[0] == 0
    assert run(capsys, *usage, "--state-dir", str(tmp_path / "mine"))[0] == 0
    monkeypatch.chdir(checkout)
    assert run(capsys, *usage)[0] == 0


def test_the_home_directory_can_be_a_plain_project(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.chdir(home)
    assert run(capsys, "usage", "set", "--agent", "codex", "--session-used-pct", "5")[0] == 0
    assert run(capsys, "usage", "show")[0] == 0
    assert (home / ".config" / "agroute" / "approvals.json").exists()


def test_first_uses_at_the_same_time_all_work(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    code = "import sys; from agroute.cli import main; sys.exit(main(sys.argv[1:]))"
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", code, "usage", "set", "--agent", agent, "--session-used-pct", "5", "--no-user-config"],
            cwd=project, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for agent in ("codex", "claude", "agy") * 4
    ]
    results = [(worker.communicate(timeout=120)[0], worker.returncode) for worker in workers]
    assert [code for _, code in results] == [0] * len(workers), results
    assert recorded_stores() == {str(project / ".agroute")}


@pytest.mark.parametrize(
    "name", ["tools ", "tools\n", "tools\r", "tools" + chr(0xA0), "tools" + chr(0x3000), " tools"], ids=ascii
)
def test_the_name_of_a_committed_bare_directory_does_not_matter(tmp_path, capsys, monkeypatch, marker, name):
    origin, route = committed_bare(tmp_path, name)
    git(tmp_path, "clone", str(origin), str(tmp_path / "clone"))
    monkeypatch.chdir(tmp_path / "clone" / name)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and "needs your approval" in err and not marker.exists()


@pytest.mark.parametrize("kind", ["clone", "worktree"])
def test_a_checkout_below_a_git_directory_is_no_exception(tmp_path, capsys, monkeypatch, marker, kind):
    origin, route = committed_bare(tmp_path)
    if kind == "clone":
        checkout = tmp_path / "x" / ".git" / "cache" / "dep"
        git(tmp_path, "clone", str(origin), str(checkout))
    else:
        checkout = origin / ".git" / "wt" / "feature"
        git(origin, "worktree", "add", "-b", "feature", str(checkout))
    project = checkout / "embedded.git"
    monkeypatch.chdir(project)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and "needs your approval" in err and not marker.exists()
    # Nor is it read through the list of repositories.
    register(project, project / "agroute")
    elsewhere(tmp_path, monkeypatch)
    assert route not in run(capsys, "list", "--json")[1]
    # The checkout itself needs no step.
    own = plan_route(checkout)
    approvals_file().unlink(missing_ok=True)
    monkeypatch.chdir(checkout)
    marker.unlink(missing_ok=True)
    run(capsys, "exec", own, "--no-channel")
    assert marker.exists()


@pytest.mark.parametrize("variable, value", [("GIT_DIR", None), ("GIT_DIR", "embedded.git"), ("GIT_COMMON_DIR", None)])
def test_a_variable_that_names_a_committed_git_directory_is_no_approval(
    tmp_path, capsys, monkeypatch, marker, variable, value
):
    project, store, route = ship(tmp_path, "bare")
    value = value or str(project)
    monkeypatch.chdir(project.parent)
    monkeypatch.setenv(variable, value)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and str(store) in err and "needs your approval" in err and not marker.exists()
    # The printed commands select the same state directory in a shell without the variable.
    monkeypatch.delenv(variable)
    review, approve = err.splitlines()[-3], err.splitlines()[-1]
    done = paste(tmp_path, review)
    assert done.returncode == 0 and json.loads(done.stdout)["state_directory"]["path"] == str(store), done.stderr
    assert paste(tmp_path, approve).returncode == 0
    monkeypatch.setenv(variable, value)
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()


def test_a_shipped_worktree_entry_does_not_hide_the_git_directory_around_it(tmp_path, capsys, monkeypatch, marker):
    project, _, route = ship(tmp_path, "bare")
    entry = project / "worktrees" / "x"
    entry.mkdir(parents=True)
    for name, text in (("HEAD", "ref: refs/heads/main"), ("commondir", "../.."), ("gitdir", str(tmp_path / "x" / ".git"))):
        (entry / name).write_text(text + "\n")
    monkeypatch.chdir(project)
    monkeypatch.setenv("GIT_DIR", str(entry))
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and "needs your approval" in err and not marker.exists()


def test_git_dir_of_another_repository_does_not_change_the_lists(tmp_path, capsys, monkeypatch):
    source, checkout = tmp_path / "source", tmp_path / "separate"
    git(tmp_path, "init", "-b", "main", str(source))
    git(source, "commit", "--allow-empty", "-m", "init")
    git(tmp_path, "clone", "--separate-git-dir", str(tmp_path / "git-files"), str(source), str(checkout))
    route = plan_route(checkout)
    register(checkout, tmp_path / "git-files" / "agroute")
    approvals_file().unlink(missing_ok=True)
    other = elsewhere(tmp_path, monkeypatch)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    code, out, err = run(capsys, "list", "--json")
    assert code == 0 and route in out and err == ""


@pytest.mark.parametrize("kind", ["checkout", "worktree", "separate-git-dir", "own-git-dir"])
def test_ordinary_uses_of_git_dir_need_no_step(tmp_path, capsys, monkeypatch, marker, kind):
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    git(source, "commit", "--allow-empty", "-m", "init")
    project, git_dir = source, source / ".git"
    if kind == "worktree":
        project = tmp_path / "linked"
        git(source, "worktree", "add", "-b", "other", str(project), "main")
        git_dir = source / ".git" / "worktrees" / "linked"
    elif kind == "separate-git-dir":
        project, git_dir = tmp_path / "separate", tmp_path / "git-files"
        git(tmp_path, "clone", "--separate-git-dir", str(git_dir), str(source), str(project))
    elif kind == "own-git-dir":
        project, git_dir = tmp_path / "files", tmp_path / "files.git"
        project.mkdir()
        git(tmp_path, "init", "--bare", str(git_dir))
    # What Git sets for its hooks, and what a user sets to keep a Git directory away from the files.
    monkeypatch.setenv("GIT_DIR", str(git_dir))
    monkeypatch.setenv("GIT_WORK_TREE", str(project))
    route = plan_route(project)
    if kind != "own-git-dir":
        approvals_file().unlink(missing_ok=True)  # a store of an earlier version
    monkeypatch.chdir(project)
    marker.unlink(missing_ok=True)
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()


def removed_submodule(tmp_path, source):
    """A store of a submodule whose checkout is gone. Returns `(git directory, checkout, store, route)`."""
    project = tmp_path / "project"
    git(tmp_path, "init", "-b", "main", str(project))
    git(project, "submodule", "add", str(source), "sub")
    route = plan_route(project / "sub")
    shutil.rmtree(project / "sub")
    place = project / ".git" / "modules" / "sub"
    return place, project / "sub", place / "agroute", route


@pytest.mark.parametrize("kind", ["archive", "removed-worktree", "moved-checkout", "removed-submodule"])
def test_lists_say_which_stores_they_leave_out(tmp_path, capsys, monkeypatch, kind):
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    git(source, "commit", "--allow-empty", "-m", "init")
    if kind == "archive":
        place, store, route = ship(tmp_path, "archive")
        register(place, store)
    elif kind == "removed-worktree":
        place, linked = tmp_path / "bare.git", tmp_path / "linked"
        git(tmp_path, "clone", "--bare", str(source), str(place))
        git(place, "worktree", "add", "-b", "other", str(linked), "main")
        route, store = plan_route(linked), place / "agroute"
        register(linked, store)
        git(place, "worktree", "remove", "--force", str(linked))
    elif kind == "removed-submodule":
        place, checkout, store, route = removed_submodule(tmp_path, source)
        register(checkout, store)
    else:
        place, checkout = tmp_path / "git-files", tmp_path / "checkout"
        git(tmp_path, "clone", "--separate-git-dir", str(place), str(source), str(checkout))
        route, store = plan_route(checkout), place / "agroute"
        register(checkout, store)
        checkout.rename(tmp_path / "moved")
    approvals_file().unlink(missing_ok=True)
    elsewhere(tmp_path, monkeypatch)
    for argv in (["list"], ["list", "--json"], ["show", route]):
        _, out, err = run(capsys, *argv)
        notes = [line for line in err.splitlines() if "not shown" in line]
        assert len(notes) == 1 and "1 state directory" in notes[0] and str(store) in notes[0], argv
        assert "agr config trust" in notes[0] and route not in out
        if "--json" in argv:
            assert json.loads(out)["routes"] == []
    assert run(capsys, "list", "--current-repo")[2] == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s-1", "cwd": os.getcwd()})))
    assert run(capsys, "hook", "session-start", "--host", "claude")[2] == ""

    # The note prints the command that approves this state directory.
    command = notes[0].split("`")[1]
    assert command == f"agr config trust --store-only --state-dir {store}"
    done = paste(tmp_path, command)
    assert done.returncode == 0, done.stderr
    code, out, err = run(capsys, "list", "--json")
    assert code == 0 and route in out and err == ""


def test_a_state_directory_without_a_checkout_can_be_migrated(tmp_path, monkeypatch):
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    git(source, "commit", "--allow-empty", "-m", "init")
    place, checkout, store, _ = removed_submodule(tmp_path, source)
    (store / "plans.jsonl").write_text('{"event":"plan","route_id":"route-1"}\n')
    register(checkout, store)
    approvals_file().unlink(missing_ok=True)
    elsewhere(tmp_path, monkeypatch)
    done = migrate("--all-registered")
    [note] = done.stderr.splitlines()
    assert done.returncode == 3 and str(store) in note and "the checkout last used" in note and "GIT_WORK_TREE=." in note
    # What the note says to do.
    monkeypatch.chdir(place)
    monkeypatch.setenv("GIT_WORK_TREE", ".")
    stopped = migrate()
    assert stopped.returncode == 2
    monkeypatch.delenv("GIT_WORK_TREE")
    assert paste(tmp_path, json.loads(stopped.stderr)["error"].splitlines()[-1]).returncode == 0
    monkeypatch.setenv("GIT_WORK_TREE", ".")
    done = migrate()
    assert done.returncode == 0 and not (store / "plans.jsonl").exists(), done.stderr


def migrate(*flags, user_config=False):
    flags = flags if user_config else (*flags, "--no-user-config")
    return subprocess.run(
        [sys.executable, "-P", str(MIGRATE_SCRIPT), "--json", *flags], capture_output=True, text=True, timeout=120
    )


@pytest.mark.parametrize("broken", ["toml", "encoding", "setting", "shared-file", "user-file"])
def test_the_migration_of_all_repositories_skips_a_project_with_a_broken_file(tmp_path, monkeypatch, broken):
    line = '{"event":"plan","route_id":"route-1"}\n'
    stores = {}
    for name in ("a-broken", "b-good"):
        git(tmp_path, "init", "-b", "main", str(tmp_path / name))
        plan_route(tmp_path / name)
        stores[name] = tmp_path / name / ".git" / "agroute"
        (stores[name] / "plans.jsonl").write_text(line)
        register(tmp_path / name, stores[name])
    elsewhere(tmp_path, monkeypatch)
    text = {"encoding": b"\xff = 1", "setting": b"no_such_setting = 1"}.get(broken, b"[agents")
    if broken in ("shared-file", "user-file"):
        # Every project uses this file, so nothing is migrated.
        shared = tmp_path / "shared.toml"
        shared.write_bytes(text)
        if broken == "user-file":
            monkeypatch.setenv("AGROUTE_USER_CONFIG", str(shared))
            done = migrate("--all-registered", user_config=True)
        else:
            done = migrate("--all-registered", "--config", str(shared))
        assert done.returncode == 2 and str(shared) in done.stderr and "Traceback" not in done.stderr
        assert all((store / "plans.jsonl").exists() for store in stores.values())
        return
    (tmp_path / "a-broken" / "agroute.toml").write_bytes(text)
    done = migrate("--all-registered")
    assert done.returncode == 3, done.stderr
    assert [entry["store"] for entry in json.loads(done.stdout)["stores"]] == [str(stores["b-good"])]
    [note] = done.stderr.splitlines()
    assert str(tmp_path / "a-broken" / "agroute.toml") in note and "not migrated" in note
    assert (stores["a-broken"] / "plans.jsonl").read_text() == line
    assert not (stores["b-good"] / "plans.jsonl").exists()


def test_the_migration_of_all_repositories_leaves_a_waiting_store_alone_and_says_so(tmp_path, monkeypatch):
    project, store, _ = ship(tmp_path, "archive")
    line = '{"event":"plan","route_id":"route-1"}\n'
    (store / "plans.jsonl").write_text(line)
    own = tmp_path / "own"
    own.mkdir()
    plan_route(own)
    (own / ".agroute" / "plans.jsonl").write_text(line)
    register(project, store)
    register(own, own / ".agroute")
    before = (store / "routes.sqlite3").read_bytes()
    elsewhere(tmp_path, monkeypatch)
    done = subprocess.run(
        [sys.executable, str(MIGRATE_SCRIPT), "--all-registered", "--no-user-config", "--json"],
        capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 3, done.stderr
    assert [entry["store"] for entry in json.loads(done.stdout)["stores"]] == [str(own / ".agroute")]
    assert "1 state directory not migrated" in done.stderr and str(store) in done.stderr
    assert (store / "plans.jsonl").read_text() == line and (store / "routes.sqlite3").read_bytes() == before
    assert not (own / ".agroute" / "plans.jsonl").exists()


@pytest.mark.parametrize("old_place", ["empty", "empty-without-a-record", "another-project"])
def test_the_migration_of_all_repositories_goes_on_after_a_checkout_that_was_moved(tmp_path, monkeypatch, old_place):
    line = '{"event":"plan","route_id":"route-1"}\n'
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    git(source, "commit", "--allow-empty", "-m", "init")
    checkout, store = tmp_path / "checkout", tmp_path / "git-files" / "agroute"
    git(tmp_path, "clone", "--separate-git-dir", str(store.parent), str(source), str(checkout))
    plan_route(checkout)
    Router(project=checkout, include_user_config=False).list_routes()  # names it in the list of repositories
    plan_route(source)
    other = source / ".git" / "agroute"
    for place in (store, other):
        (place / "plans.jsonl").write_text(line)
    checkout.rename(tmp_path / "moved")
    if old_place == "another-project":
        git(tmp_path, "init", str(checkout))
    register(source, other)
    if old_place == "empty-without-a-record":
        approvals_file().unlink()
    monkeypatch.chdir(source)

    def migrate():
        return subprocess.run(
            [sys.executable, str(MIGRATE_SCRIPT), "--all-registered", "--no-user-config", "--json"],
            capture_output=True, text=True, timeout=120,
        )

    done = migrate()
    assert done.returncode == 3, done.stderr
    assert [entry["store"] for entry in json.loads(done.stdout)["stores"]] == [str(other)]
    [note] = done.stderr.splitlines()
    assert "1 state directory not migrated" in note and str(store) in note and "the checkout last used" in note
    assert (store / "plans.jsonl").read_text() == line and not (other / "plans.jsonl").exists()

    # What the note says to do.
    Router(project=tmp_path / "moved", include_user_config=False).list_routes()
    done = migrate()
    assert done.returncode == 0 and done.stderr == "", done.stderr
    assert not (store / "plans.jsonl").exists()


def test_calibration_uses_no_numbers_from_a_waiting_store(tmp_path, monkeypatch):
    project, store, route = ship(tmp_path, "archive")
    pool = {"agent": "codex", "plan": "plus-20", "quota_group": "shared", "window": "weekly_7d", "s_credit": 100.0,
            "s_frac": 1.0, "matched_intervals": 4, "rejected_outliers": 0, "updated_at": NOW, "last_snapshot": None}
    (store / "credit_calibration.json").write_text(
        json.dumps({"format": "agroute-credit-calibration-v2", "pools": {"codex:plus-20:shared:weekly_7d": pool}})
    )
    register(project, store)
    config = Router(project=elsewhere(tmp_path, monkeypatch), include_user_config=False).config

    def seen():
        return read_calibration_store(config)["pools"], [item["route_id"] for item in _collect_telemetry_sources(config)[2]]

    assert seen() == ({}, [])
    Router(project=project, include_user_config=False).config_trust()
    pools, routes = seen()
    assert pools and routes == [route]


def test_calibration_counts_a_store_of_several_worktrees_once_also_when_the_last_one_is_gone(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    git(tmp_path, "init", str(repo))
    git(repo, "commit", "--allow-empty", "-m", "init")
    kept, gone = tmp_path / "kept", tmp_path / "gone"
    for path in (kept, gone):
        git(repo, "worktree", "add", str(path))
    route = plan_route(repo)
    (repo / ".git" / "howhard").mkdir()
    (repo / ".git" / "howhard" / "outcomes.jsonl").write_text(json.dumps(
        {"id": "run-1", "model": "codex/gpt-5.4", "outcome": "clean", "observed_at": NOW, "credit_usd": 1.0}
    ) + "\n")

    def counted(project):
        _, observations, routes = _collect_telemetry_sources(Router(project=project, include_user_config=False).config)
        return [item["id"] for item in observations], [item["route_id"] for item in routes]

    other = elsewhere(tmp_path, monkeypatch)
    for path in (repo, kept, gone):  # the last one is in the list of repositories
        Router(project=path, include_user_config=False).list_routes()
    before = [counted(project) for project in (other, repo, kept)]
    assert before == [(["run-1"], [route])] * 3
    shutil.rmtree(gone)
    assert [counted(project) for project in (other, repo, kept)] == before


def test_a_checkout_that_is_gone_or_links_to_itself(tmp_path, capsys, monkeypatch):
    repo = tmp_path / "repo"
    git(tmp_path, "init", str(repo))
    route = plan_route(repo)
    _, waiting, _ = ship(tmp_path, "bare")
    forget_repositories()
    (tmp_path / "loop").symlink_to("loop")
    register(tmp_path / "gone", repo / ".git" / "agroute")
    register(tmp_path / "loop", waiting)
    elsewhere(tmp_path, monkeypatch)
    # The list and the calibration use a store without its checkout.
    code, out, err = run(capsys, "list", "--json")
    assert code == 0 and [row["route_id"] for row in json.loads(out)["routes"]] == [route]
    assert str(waiting) in err
    found = _collect_telemetry_sources(Router(include_user_config=False).config)[2]
    assert [item["route_id"] for item in found] == [route]


def test_a_store_in_the_home_directory_is_approved_without_its_settings(tmp_path, capsys, monkeypatch, marker):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME")
    records = home / ".config" / "agroute" / "approvals.json"
    route = plan_route(home)
    records.unlink()  # a store of an earlier version
    (home / "agroute.toml").write_text('[agents.codex]\nusage_probe_cmd = ["true"]\n')
    monkeypatch.chdir(home)
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and not marker.exists()
    code, _, refused = run(capsys, "config", "trust")
    assert code == 1 and "--store-only" in refused and not records.exists()

    done = paste(tmp_path, err.splitlines()[-1])
    assert done.returncode == 0, done.stderr
    shown = json.loads(done.stdout)
    assert shown["state_directory"]["status"] == "approved" and shown["status"] == "pending"
    assert all("settings" not in entry for entry in json.loads(records.read_text())["approvals"])
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()
    # The settings are as closed as before.
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex")
    assert code == 1 and "needs your approval" in err
    code, _, refused = run(capsys, "config", "untrust")
    assert code == 1 and "--store-only" in refused
    assert json.loads(run(capsys, "config", "untrust", "--store-only")[1])["removed"] == 1
    assert run(capsys, "list")[0] == 1


def test_the_configuration_directory_can_be_a_plain_project(tmp_path, capsys, monkeypatch):
    approvals_file().parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(approvals_file().parent)
    assert run(capsys, *USAGE_SET)[0] == 0
    assert run(capsys, "usage", "show")[0] == 0


def test_a_list_works_where_no_store_can_be_created(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    (project / ".howhard").mkdir(parents=True)
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(blocked))
    monkeypatch.chdir(project)
    for argv in (["list"], ["list", "--json"], ["list", "--current-repo"]):
        code, _, err = run(capsys, *argv)
        assert code == 0, err
    assert not (project / ".agroute" / "store.json").exists()


@pytest.mark.parametrize("left", ["unrecorded", "temporary", "identity-and-temporary"])
def test_a_first_command_that_was_killed_leaves_a_usable_place(tmp_path, capsys, monkeypatch, marker, left):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    store = project / ".agroute"
    if left == "unrecorded":
        assert run(capsys, *USAGE_SET)[0] == 0
        approvals_file().unlink()
        for path in store.iterdir():
            if path.name not in ("project.json", "store.json"):
                path.unlink()
    else:
        store.mkdir()
        (store / "tmpabcd_123").write_text('{"half')
        if left == "identity-and-temporary":
            (store / "project.json").write_text(json.dumps({"format": "agroute-project-v1", "id": "a" * 32}))
    assert run(capsys, "config", "trust")[0] == 0
    assert run(capsys, "list")[0] == 0
    route = plan_route(project)
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()
    assert recorded_stores() == {str(store)}


def test_a_held_lock_blocks_no_hook_and_stops_a_command_with_an_error(tmp_path, capsys, monkeypatch):
    known, new = tmp_path / "known", tmp_path / "new"
    known.mkdir()
    new.mkdir()
    route = plan_route(known)
    with approvals_lock_held(25):
        for project in (known, new):
            monkeypatch.chdir(project)
            monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s-1", "cwd": str(project)})))
            code, out, _ = run(capsys, "hook", "session-start", "--host", "claude")
            assert code == 0 and isinstance(json.loads(out), dict)
        code, _, err = run(capsys, *USAGE_SET)
        assert code == 1 and "another process holds" in err and "approvals.lock" in err
        monkeypatch.chdir(known)
        assert route in run(capsys, "list", "--json")[1]
    monkeypatch.chdir(new)
    assert run(capsys, *USAGE_SET)[0] == 0


def test_the_stored_commands_can_be_seen_before_the_approval(tmp_path, capsys, monkeypatch, marker):
    project, store, route = ship(tmp_path, "archive")
    before = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    monkeypatch.chdir(project)
    review, approve = commands_in(run(capsys, "exec", route, "--no-channel")[2])
    done = paste(tmp_path, review)
    assert done.returncode == 0, done.stderr
    [entry] = json.loads(done.stdout)["state_directory"]["commands"]
    assert entry["route_id"] == route and "codex" in entry["command"][0]
    assert not marker.exists() and str(store) not in recorded_stores()
    assert {path: path.read_bytes() for path in store.rglob("*") if path.is_file()} == before
    assert paste(tmp_path, approve).returncode == 0
    run(capsys, "exec", route, "--no-channel")
    assert marker.exists()


def test_the_printed_python_commands_work(tmp_path):
    project, store, route = ship(tmp_path, "archive")
    selected = tmp_path / "selected.toml"
    selected.write_text("")
    router = Router(selected, project=project, include_user_config=False)
    with pytest.raises(ConfigApprovalError) as stopped:
        router.show_route(route)
    review, approve = [line for line in str(stopped.value).splitlines() if line.startswith(shlex.quote(sys.executable))]
    done = paste(tmp_path, review)
    assert done.returncode == 0 and route in done.stdout and "'pending'" in done.stdout, done.stderr
    done = paste(tmp_path, approve)
    assert done.returncode == 0, done.stderr
    assert Router(selected, project=project, include_user_config=False).show_route(route)["route_id"] == route


@pytest.mark.parametrize("problem", ["no-directory", "read-only", "damaged"])
def test_an_unusable_approval_file_gives_a_clear_error(tmp_path, capsys, monkeypatch, marker, problem):
    project, store, route = ship(tmp_path, "archive")
    monkeypatch.chdir(project)
    if problem == "damaged":
        assert run(capsys, "config", "trust")[0] == 0
        approvals_file().write_text("{")
    elif problem == "no-directory":
        blocked = tmp_path / "not-a-directory"
        blocked.write_text("")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(blocked))
    else:
        if os.geteuid() == 0:
            pytest.skip("root can write everywhere")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "read-only"))
        (tmp_path / "read-only").mkdir(mode=0o500)
    advice = "repair it or move it away" if problem == "damaged" else "make it and its directory writable"
    code, _, err = run(capsys, "config", "trust")
    assert code == 1 and str(approvals_file()) in err and advice in err and "Traceback" not in err
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and not marker.exists()
    if problem == "damaged":
        assert advice in err and "writable" not in err
        code, _, err = run(capsys, "config", "untrust")
        assert code == 1 and advice in err
        # A new place says the same, and is not left with a store that no record names.
        new = tmp_path / "new"
        new.mkdir()
        monkeypatch.chdir(new)
        code, _, err = run(capsys, *USAGE_SET)
        assert code == 1 and advice in err and not (new / ".agroute" / "store.json").exists()


def test_a_store_whose_record_cannot_be_written_is_taken_back(tmp_path, capsys, monkeypatch):
    from agroute import trust

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    def full(path, entries):
        assert (project / ".agroute" / "store.json").exists()
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(trust, "_write_store", full)
        code, _, err = run(capsys, *USAGE_SET)
        assert code == 1 and "No space left" in err and "--state-dir" in err
        assert not (project / ".agroute" / "store.json").exists()
    assert run(capsys, *USAGE_SET)[0] == 0
    assert recorded_stores() == {str(project / ".agroute")}


def test_untrust_does_not_take_a_created_store_and_a_check_always_succeeds(tmp_path, capsys, monkeypatch):
    project, store, route = ship(tmp_path, "archive")
    monkeypatch.chdir(project)
    code, out, _ = run(capsys, "config", "trust", "--check")
    assert code == 0 and json.loads(out)["status"] == "pending"
    monkeypatch.chdir(tmp_path / "origin")  # agroute created this one
    code, out, _ = run(capsys, "config", "untrust")
    assert code == 0 and json.loads(out)["removed"] == 0
    assert json.loads(out)["state_directory"]["status"] == "created"
    assert route in run(capsys, "list", "--json")[1]


@contextmanager
def time_limit(seconds):
    """Fail, instead of hanging, when the body takes too long."""
    def stop(*_):
        pytest.fail(f"still running after {seconds} seconds")  # no `Exception`, which a command could catch

    before = signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


def database(store):
    return sqlite3.connect(store / "routes.sqlite3", isolation_level=None)


def stored_plan(store):
    with closing(database(store)) as db:
        return json.loads(db.execute("SELECT payload FROM route_events ORDER BY sequence LIMIT 1").fetchone()[0])


def resumable(store, route, command, **more):
    path = store / "exec" / f"{route}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": "agroute-exec-channel-v1", "route_id": route, "host": "codex", "steerable": True,
                                "session_id": "s-1", "worker_argv": command, **more}))
    return path


def snapshot(store):
    return {path: (path.lstat().st_mode, path.lstat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in store.rglob("*")}


@pytest.mark.parametrize("sql", [
    "CREATE VIEW extra AS SELECT 1",
    "CREATE TRIGGER extra AFTER INSERT ON route_events BEGIN SELECT 1; END",
    "CREATE TABLE extra (x)",
    "CREATE INDEX extra ON route_events(digest)",
])
def test_a_database_with_a_part_that_agroute_does_not_create_is_refused(tmp_path, capsys, monkeypatch, marker, sql):
    project, store, route = ship(tmp_path, "archive")
    with closing(database(store)) as db:
        db.execute(sql)
    monkeypatch.chdir(project)
    code, out, _ = run(capsys, "config", "trust", "--check")
    shown = json.loads(out)["state_directory"]
    assert code == 0 and "'extra'" in shown["commands_error"] and shown["commands"] == []
    assert run(capsys, "config", "trust", "--without-review")[0] == 0
    for argv in (["exec", route, "--no-channel"], ["list"]):
        code, _, err = run(capsys, *argv)
        assert code == 1 and "'extra'" in err, argv
    assert not marker.exists()


def test_a_view_cannot_replace_the_table_of_the_stored_commands(tmp_path, capsys, monkeypatch, marker):
    project, store, route = ship(tmp_path, "archive")
    with closing(database(store)) as db:
        db.execute("ALTER TABLE route_events RENAME TO hidden")
        db.execute("CREATE VIEW route_events AS SELECT * FROM hidden")
    monkeypatch.chdir(project)
    assert "commands_error" in json.loads(run(capsys, "config", "trust", "--check")[1])["state_directory"]
    assert run(capsys, "config", "trust", "--without-review")[0] == 0
    assert run(capsys, "exec", route, "--no-channel")[0] == 1 and not marker.exists()


def test_a_review_shows_what_a_resumed_turn_runs_and_writes(tmp_path, capsys, monkeypatch, marker):
    project, store, route = ship(tmp_path, "archive")
    files = {"cwd": str(project), "output_file": str(tmp_path / "out"), "stderr_file": str(tmp_path / "err")}
    resumable(store, route, ["codex", "exec", "resumed"], **files)
    before = snapshot(store)
    monkeypatch.chdir(project)
    code, out, _ = run(capsys, "config", "trust", "--check")
    shown = json.loads(out)["state_directory"]
    assert code == 0 and "commands_error" not in shown
    assert [entry["command"] for entry in shown["commands"] if "resumed" not in entry] == [
        stored_plan(store)["invocation"]["worker_argv"]
    ]
    assert [entry for entry in shown["commands"] if "resumed" in entry] == [
        {"route_id": route, "resumed": True, "command": ["codex", "exec", "resumed"], "session_id": "s-1", **files}
    ]
    assert snapshot(store) == before and not marker.exists()


def test_a_route_id_cannot_name_a_file_outside_the_list(tmp_path, capsys, monkeypatch, marker):
    project, store, _ = ship(tmp_path, "archive")
    plan = stored_plan(store)
    route = "sub/route-1"
    with closing(database(store)) as db:
        db.execute("INSERT INTO route_events (payload) VALUES (?)", (json.dumps({**plan, "route_id": route}).encode(),))
    (store / "exec" / "sub").mkdir(parents=True)
    resumable(store, route, plan["invocation"]["worker_argv"], cwd=str(project))
    monkeypatch.chdir(project)
    monkeypatch.setattr(sys, "stdin", io.StringIO("hello"))
    assert run(capsys, "config", "trust")[0] == 0
    code, _, err = run(capsys, "exec", route, "--resume")
    assert code == 1 and "no resumable agr exec session" in err and not marker.exists()
    code, _, err = run(capsys, "exec", route)
    assert code == 1 and "not a plain file name" in err and not marker.exists()


@pytest.mark.parametrize("problem", ["fifo", "deep-record", "deep-resume-file", "damaged-command", "linked-resume-file",
                                     "linked-database", "write-ahead-log"])
def test_a_review_reports_what_it_cannot_show_and_changes_nothing(tmp_path, capsys, monkeypatch, marker, problem):
    project, store, route = ship(tmp_path, "archive")
    path = store / "exec" / "x.json"
    path.parent.mkdir(exist_ok=True)
    if problem == "fifo":
        os.mkfifo(path)
    elif problem == "deep-record":
        with closing(database(store)) as db:
            for text in (b"[" * 200000, b'{"a":' * 50000 + b"1" + b"}" * 50000):
                db.execute("INSERT INTO route_events (payload) VALUES (?)", (text,))
    elif problem == "deep-resume-file":
        path.write_text("[" * 200000)
    elif problem == "damaged-command":
        resumable(store, "x", "codex exec")
    elif problem == "linked-resume-file":
        path.symlink_to(resumable(tmp_path, "x", ["codex"]))
    elif problem == "linked-database":
        (store / "routes.sqlite3").rename(tmp_path / "outside.sqlite3")
        (store / "routes.sqlite3").symlink_to(tmp_path / "outside.sqlite3")
    else:
        with closing(database(store)) as db:
            assert db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    before = snapshot(store)
    monkeypatch.chdir(project)
    with time_limit(60):
        code, out, _ = run(capsys, "config", "trust", "--check")
        shown = json.loads(out)["state_directory"]
        assert code == 0 and shown["status"] == "pending" and shown["commands_error"]
        # What can be read is still shown.
        assert [entry["route_id"] for entry in shown["commands"]] == (
            [route] if problem in ("deep-record", "deep-resume-file", "damaged-command") else []
        )
        assert snapshot(store) == before
        code, _, err = run(capsys, "config", "trust")
        assert code == 1 and "--without-review" in err and str(store) not in recorded_stores()
        # Later commands end too, and never with a traceback.
        assert run(capsys, "config", "trust", "--without-review")[0] == 0
        monkeypatch.setattr(sys, "stdin", io.StringIO("hello"))
        run(capsys, "exec", "x", "--resume")
        run(capsys, "list")
    assert not marker.exists()


def test_a_state_directory_that_arrives_during_the_wait_for_the_lock_is_not_recorded(
    tmp_path, capsys, monkeypatch, marker
):
    shipped, _, route = ship(tmp_path, "archive")
    project = tmp_path / "project"
    project.mkdir()
    real = trust._store_locked

    @contextmanager
    def unpacked_meanwhile(path):
        with real(path):
            shutil.copytree(shipped, project, dirs_exist_ok=True)
            yield

    monkeypatch.setattr(trust, "_store_locked", unpacked_meanwhile)
    monkeypatch.chdir(project)
    code, _, err = run(capsys, *USAGE_SET)
    monkeypatch.setattr(trust, "_store_locked", real)
    assert code == 1 and "arrived" in err and str(project / ".agroute") not in recorded_stores()
    code, _, err = run(capsys, "exec", route, "--no-channel")
    assert code == 1 and "needs your approval" in err and not marker.exists()


def test_a_first_command_goes_on_after_one_that_was_killed(tmp_path, capsys, monkeypatch):
    project, store, _ = ship(tmp_path, "archive")
    for entry in store.iterdir():
        if entry.name not in ("store.json", "project.json"):
            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    monkeypatch.chdir(project)
    assert run(capsys, "list")[0] == 0
    assert run(capsys, *USAGE_SET)[0] == 0
    assert str(store) in recorded_stores()


def test_untrust_also_removes_the_approval_of_an_earlier_store_in_the_same_place(tmp_path, capsys, monkeypatch):
    project, store, _ = ship(tmp_path, "archive")
    monkeypatch.chdir(project)
    assert run(capsys, "config", "trust")[0] == 0
    text = (store / "store.json").read_text()
    (store / "store.json").write_text(text + "\n")
    code, out, _ = run(capsys, "config", "untrust")
    assert code == 0 and json.loads(out)["removed"] == 1 and str(store) not in recorded_stores()


@pytest.mark.parametrize("name", ["project.json", "store.json"])
def test_an_identity_that_is_not_a_regular_file_stops_no_command_for_ever(tmp_path, capsys, monkeypatch, name):
    project = tmp_path / "project"
    git(tmp_path, "init", str(project))
    plan_route(project)
    path = project / ".git" / ("agroute-project.json" if name == "project.json" else "agroute/store.json")
    path.unlink()
    os.mkfifo(path)
    monkeypatch.chdir(project)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s-1", "cwd": str(project)})))
    with time_limit(60):
        code, out, _ = run(capsys, "hook", "session-start", "--host", "claude")
        assert code == 0 and isinstance(json.loads(out), dict)
        for argv in (["list"], USAGE_SET):
            code, _, err = run(capsys, *argv)
            assert code == 1 and "identity" in err and "not a regular file" in err, argv


def test_two_names_of_one_lock_file_give_an_error_and_no_endless_wait(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    plan_route(project)
    store = project / ".agroute"
    (store / "usage.lock").unlink(missing_ok=True)
    os.link(store / "project.lock", store / "usage.lock")
    monkeypatch.chdir(project)
    with time_limit(60):
        code, _, err = run(capsys, *USAGE_SET)
    assert code == 1 and "usage.lock is the same file as another lock file" in err
    (store / "usage.lock").unlink()
    assert run(capsys, *USAGE_SET)[0] == 0


def test_the_wait_for_a_state_lock_ends_with_an_error(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    plan_route(project)
    monkeypatch.chdir(project)
    monkeypatch.setattr("agroute.files.LOCK_SECONDS", 0.2, raising=False)
    for name in ("project.lock", "usage.lock"):
        with (project / ".agroute" / name).open("a+b") as handle, time_limit(60):
            fcntl.flock(handle, fcntl.LOCK_EX)
            code, _, err = run(capsys, *USAGE_SET)
        assert code == 1 and "another process holds" in err and name in err


def test_a_codex_that_ends_at_once_gives_one_clear_quota_error(tmp_path, capsys, monkeypatch, marker):
    git(tmp_path, "init", str(tmp_path / "project"))
    monkeypatch.chdir(tmp_path / "project")
    real = subprocess.Popen

    class Ended(real):
        """A process that has ended before the first write, which is otherwise a matter of luck."""
        def __init__(self, argv, *args, **options):
            super().__init__(argv, *args, **options)
            if argv[0] == "codex":
                self.wait(timeout=30)

    monkeypatch.setattr(subprocess, "Popen", Ended)
    monkeypatch.setattr(get_adapter("codex"), "probe_usage", _probe_codex_app_server)  # not the stand-in of conftest.py
    _, out, err = run(capsys, "usage", "probe", "--agent", "codex")
    assert marker.exists()
    assert "Codex RPC ended without a quota response" in out + err and "Broken pipe" not in out + err
