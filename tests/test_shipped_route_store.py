"""agroute uses no default route store that may have come with the files before the user approves it (#317)."""

import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from agroute import ConfigApprovalError, Router
from agroute.cli import main

NOW = "2026-12-15T12:00:00Z"
RECEIPT = {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
           "selection": {"cap_met": True, "needs_review": False}}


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
    origin = tmp_path / "origin"
    if layout == "archive":
        origin.mkdir()
        route = plan_route(origin)
        project = tmp_path / "unpacked"
        shutil.copytree(origin, project)
        return project, project / ".agroute", route
    git(tmp_path, "init", "-b", "main", str(origin))
    embedded = origin / "embedded.git"
    git(tmp_path, "init", "--bare", str(embedded))
    route = plan_route(embedded)
    for name in ("refs/heads", "objects/info", "objects/pack"):
        (embedded / name / "keep").write_text("")
    (embedded / "agroute.toml").write_text("")
    if layout == "bare-that-names-a-worktree":
        (origin / "work").mkdir()
        (origin / "work" / "keep").write_text("")
        git(origin, "config", "-f", str(embedded / "config"), "core.bare", "false")
        git(origin, "config", "-f", str(embedded / "config"), "core.worktree", "../work")
        git(origin, "add", "work")
    git(origin, "add", "-f", "embedded.git")
    git(origin, "commit", "-m", "init")
    git(tmp_path, "clone", str(origin), str(tmp_path / "clone"))
    project = tmp_path / "clone" / "embedded.git"
    return (project / "refs" if layout == "bare-subdirectory" else project), project / "agroute", route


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
    assert json.loads(out)["state_directory"] == {"path": str(store), "status": "pending"}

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


@pytest.mark.parametrize("how", ["copy", "move", "copy-back", "replace-in-place"])
def test_a_record_does_not_travel_with_the_store(tmp_path, capsys, monkeypatch, marker, how):
    project = tmp_path / "project"
    project.mkdir()
    route = plan_route(project)
    target = tmp_path / "target"
    if how == "copy":
        shutil.copytree(project, target)
    elif how == "move":
        project.rename(target)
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


@pytest.mark.parametrize("name", ["exec", "routes.sqlite3-journal", "usage.lock"])
def test_a_shipped_part_of_a_store_is_not_completed_and_recorded(tmp_path, capsys, monkeypatch, name):
    project = tmp_path / "project"
    (project / ".agroute").mkdir(parents=True)
    (project / ".agroute" / "project.json").write_text(json.dumps({"format": "agroute-project-v1", "id": "a" * 32}))
    if name == "exec":
        (project / ".agroute" / "exec").mkdir()
    elif name == "usage.lock":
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
