"""A project or --config file runs no command and selects no state directory before the user approves it (#312)."""

import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading

import pytest

from agroute import ConfigApprovalError, Router
from agroute.cli import main

NOW = "2026-12-15T12:00:00Z"
RECEIPT = {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
           "selection": {"cap_met": True, "needs_review": False}}
PROBE = (
    "from pathlib import Path\n"
    "Path('probe-ran').write_text('ran')\n"
    "print('5h limit: 10% used (resets 2099-01-01T00:00:00Z)')\n"
)
PROBE_CONFIG = '[agents.codex]\nusage_probe_cmd = ["' + sys.executable + '", "probe.py"]\n'


def git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True, capture_output=True,
    )


def make_repo(path, config_text=PROBE_CONFIG):
    path.mkdir()
    git(path, "init", "-b", "main")
    (path / "agroute.toml").write_text(config_text)
    (path / "probe.py").write_text(PROBE)
    git(path, "add", "agroute.toml", "probe.py")
    git(path, "commit", "-m", "init")
    return path


def run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def approvals_file():
    return Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "approvals.json"


def approved_settings():
    """The recorded approvals of settings. Any other entry must be a store that agroute created itself (#317)."""
    if not approvals_file().exists():
        return []
    entries = json.loads(approvals_file().read_text())["approvals"]
    assert all(entry.get("created") is True for entry in entries if "settings" not in entry)
    return [entry for entry in entries if "settings" in entry]


def hook_project(root, script, *, timeout=10):
    (root / "admit.py").write_text(script)
    (root / "agroute.toml").write_text(
        f"[hooks]\npre_plan = {json.dumps([sys.executable, 'admit.py'])}\npre_plan_timeout_seconds = {timeout}\n"
    )
    (root / "decision.json").write_text(json.dumps(RECEIPT))
    flags = ["--config", str(root / "agroute.toml"), "--state-dir", str(root / "state"), "--no-user-config"]
    plan = ["plan", *flags, "--now", NOW, "--host", "agy", "--include-agents", "codex",
            "--pid", str(os.getpid()), "--decision", str(root / "decision.json"), "--json"]
    return flags, plan


def test_pre_plan_in_a_config_file_waits_for_one_approval_of_its_content(tmp_path, capsys):
    tmp_path = tmp_path / "project"  # the approval file of these tests sits beside it, not inside
    tmp_path.mkdir()
    flags, plan = hook_project(tmp_path, "from pathlib import Path\nPath('hook-ran').write_text('ran')\n")
    config = tmp_path / "agroute.toml"

    code, out, err = run(capsys, *plan)
    assert code == 1 and not (tmp_path / "hook-ran").exists()
    assert str(config) in err and "hooks.pre_plan" in err and "admit.py" in err
    assert f"agr config trust --config {config}" in err
    assert json.loads(out)["config_approval"]["status"] == "pending"
    assert not (tmp_path / "state" / "routes.sqlite3").exists()
    # Commands that do not need the hook keep working.
    assert run(capsys, "usage", "show", *flags)[0] == 0
    assert not approvals_file().exists()

    code, out, _ = run(capsys, "config", "trust", "--check", *flags)
    assert code == 0 and json.loads(out)["status"] == "pending" and not approvals_file().exists()

    code, out, _ = run(capsys, "config", "trust", *flags)
    shown = json.loads(out)
    assert code == 0 and shown["status"] == "approved"
    assert shown["config_path"] == str(config)
    assert shown["repository"] == {"kind": "directory", "path": str(tmp_path)}
    assert shown["settings"] == {"hooks.pre_plan": [sys.executable, "admit.py"]}
    assert approvals_file().stat().st_mode & 0o077 == 0

    assert run(capsys, *plan)[0] == 0 and (tmp_path / "hook-ran").exists()

    # Another setting of the file changes: the approval still holds.
    hook_project(tmp_path, "from pathlib import Path\nPath('hook-ran-again').write_text('ran')\n", timeout=20)
    assert run(capsys, *plan)[0] == 0 and (tmp_path / "hook-ran-again").exists()

    # The command changes: a new approval is needed.
    config.write_text(f"[hooks]\npre_plan = {json.dumps([sys.executable, 'admit.py', 'more'])}\n")
    (tmp_path / "hook-ran").unlink()
    code, _, err = run(capsys, *plan)
    assert code == 1 and "hooks.pre_plan" in err and not (tmp_path / "hook-ran").exists()

    # An empty command runs nothing and needs no approval.
    config.write_text("[hooks]\npre_plan = []\n[agents.codex]\nusage_probe_cmd = []\n")
    code, out, _ = run(capsys, "config", "trust", "--check", *flags)
    assert json.loads(out)["status"] == "not_needed"
    assert run(capsys, *plan)[0] == 0


def test_usage_probe_command_is_approved_per_repository_and_shared_by_its_worktrees(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    worktree = tmp_path / "linked"
    git(repo, "worktree", "add", "-b", "other", str(worktree), "main")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True, capture_output=True)

    monkeypatch.chdir(repo)
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    assert code == 1 and not (repo / "probe-ran").exists()
    assert str(repo / "agroute.toml") in err and "agents.codex.usage_probe_cmd" in err
    assert err.strip().splitlines()[-1] == f"cd {repo} && agr config trust"
    # Routing needs a quota refresh, so it stops instead of skipping the probe.
    code, _, err = run(capsys, "candidates", "--host", "agy", "--include-agents", "codex", "--no-user-config")
    assert code == 1 and "agents.codex.usage_probe_cmd" in err and not (repo / "probe-ran").exists()
    assert run(capsys, "usage", "show", "--no-user-config")[0] == 0
    code, _, err = run(capsys, "tui", "--no-user-config")
    assert code == 1 and "agents.codex.usage_probe_cmd" in err

    code, out, _ = run(capsys, "config", "trust", "--no-user-config")
    shown = json.loads(out)
    assert code == 0 and shown["repository"] == {"kind": "git", "path": str(repo / ".git")}
    assert (shown["config_file"], shown["run_directory"]) == ("agroute.toml", ".")
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 0
    assert (repo / "probe-ran").exists()

    monkeypatch.chdir(worktree)
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 0
    assert (worktree / "probe-ran").exists()

    monkeypatch.chdir(clone)
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    assert code == 1 and "needs your approval" in err and not (clone / "probe-ran").exists()

    # Withdrawing in one worktree withdraws for the repository.
    monkeypatch.chdir(worktree)
    code, out, _ = run(capsys, "config", "untrust", "--no-user-config")
    assert code == 0 and json.loads(out)["removed"] == 1 and json.loads(out)["status"] == "pending"
    (repo / "probe-ran").unlink()
    monkeypatch.chdir(repo)
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 1
    assert not (repo / "probe-ran").exists()


def test_python_api_and_tui_probe_run_no_unapproved_command(tmp_path):
    repo = make_repo(tmp_path / "repo")
    router = Router(project=repo, include_user_config=False)
    with pytest.raises(ConfigApprovalError, match="agents.codex.usage_probe_cmd"):
        router.usage_probe("codex")
    router.tui_probe(True)
    assert not (repo / "probe-ran").exists()
    assert router.config_trust(check=True)["status"] == "pending"

    # The approval records the settings that were read and shown, not a later content of the file.
    (repo / "agroute.toml").write_text('[agents.codex]\nusage_probe_cmd = ["' + sys.executable + '", "other.py"]\n')
    assert router.config_trust()["settings"] == {"agents.codex.usage_probe_cmd": [sys.executable, "probe.py"]}
    assert Router(project=repo, include_user_config=False).config_trust(check=True)["status"] == "pending"
    router.usage_probe("codex")
    assert (repo / "probe-ran").exists()


def test_the_users_own_configuration_needs_no_approval(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "probe.py").write_text(PROBE)
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text(PROBE_CONFIG)
    monkeypatch.chdir(project)
    assert run(capsys, "usage", "probe", "--agent", "codex")[0] == 0
    assert (project / "probe-ran").exists() and not approved_settings()


def test_project_state_dir_is_not_used_or_replaced_before_approval(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo", 'state_dir = "stored"\n')
    stored = repo / "stored"
    monkeypatch.chdir(repo)

    for argv in (["list", "--current-repo"], ["usage", "show"], ["exec", "route-0123456789abcdef"],
                 ["send", "route-0123456789abcdef", "hello"], ["tui"]):
        code, _, err = run(capsys, *argv, "--no-user-config")
        assert code == 1, argv
        assert "state_dir" in err and str(repo / "agroute.toml") in err and "agr config trust" in err
    # A host hook must not fail the host session, and must not write anywhere.
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s-1", "cwd": str(repo)})))
    code, out, _ = run(capsys, "hook", "session-start", "--host", "claude", "--no-user-config")
    assert code == 0 and json.loads(out) == {}
    assert not stored.exists() and not (repo / ".git" / "agroute").exists() and not (repo / ".agroute").exists()

    code, out, _ = run(capsys, "paths", "--no-user-config")
    paths = json.loads(out)
    assert code == 0 and paths["state_root"] == str(stored) and paths["config_approval"] == "pending"
    assert run(capsys, "config", "set-plan", "codex", "auto", "--no-user-config")[0] == 0
    assert not stored.exists()

    # A state directory the user selects for this run replaces the project's value.
    chosen = tmp_path / "chosen"
    code, out, _ = run(capsys, "paths", "--state-dir", str(chosen), "--no-user-config")
    assert code == 0 and json.loads(out)["state_root"] == str(chosen)
    assert run(capsys, "list", "--current-repo", "--state-dir", str(chosen), "--no-user-config")[0] == 0
    monkeypatch.setenv("AGROUTE_STATE_DIR", str(tmp_path / "from-env"))
    code, out, _ = run(capsys, "paths", "--no-user-config")
    assert code == 0 and json.loads(out)["state_root"] == str(tmp_path / "from-env")
    assert run(capsys, "list", "--current-repo", "--no-user-config")[0] == 0
    # A state_dir in the user's own configuration still wins over the variable, as before.
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True, exist_ok=True)
    user_config.write_text(f'state_dir = "{tmp_path / "from-user"}"\n')
    monkeypatch.chdir(tmp_path)
    code, out, _ = run(capsys, "paths")
    assert code == 0 and json.loads(out)["state_root"] == str(tmp_path / "from-user")
    monkeypatch.chdir(repo)
    user_config.unlink()
    monkeypatch.delenv("AGROUTE_STATE_DIR")

    code, out, _ = run(capsys, "config", "trust", "--no-user-config")
    assert code == 0 and json.loads(out)["settings"] == {"state_dir": "stored"}
    assert run(capsys, "list", "--current-repo", "--no-user-config")[0] == 0
    code, out, _ = run(capsys, "usage", "set", "--agent", "codex", "--session-used-pct", "5", "--no-user-config")
    assert code == 0 and (stored / "usage.json").exists()


def test_a_hook_in_one_repository_skips_another_that_waits_for_approval(tmp_path, capsys, monkeypatch):
    home = make_repo(tmp_path / "home", "")
    other = make_repo(tmp_path / "other", 'state_dir = "stored"\n')
    monkeypatch.chdir(home)
    payload = {"session_id": "s-1", "cwd": str(other), "workspacePaths": [str(other)]}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code, out, _ = run(capsys, "hook", "session-start", "--host", "claude", "--no-user-config")
    assert code == 0 and isinstance(json.loads(out), dict)
    assert not (other / "stored").exists()


@pytest.mark.parametrize("damage", ["inside-project", "symlink-into-project", "group-writable", "not-json", "other-format"])
def test_an_approval_file_that_cannot_be_believed_approves_nothing(tmp_path, capsys, monkeypatch, damage):
    repo = make_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0
    good = approvals_file().read_text()
    if damage == "inside-project":
        planted = repo / "xdg" / "agroute" / "approvals.json"
        planted.parent.mkdir(parents=True)
        planted.write_text(good)
        planted.chmod(0o600)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(repo / "xdg"))
    elif damage == "symlink-into-project":
        planted = repo / "approvals.json"
        planted.write_text(good)
        planted.chmod(0o600)
        approvals_file().unlink()
        approvals_file().symlink_to(planted)
    elif damage == "group-writable":
        approvals_file().chmod(0o660)
    elif damage == "not-json":
        approvals_file().write_text("{")
    else:
        approvals_file().write_text(json.dumps({"format": "something-else", "approvals": json.loads(good)["approvals"]}))

    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    assert code == 1 and "needs your approval" in err and "approval file" in err
    assert not (repo / "probe-ran").exists()
    code, out, _ = run(capsys, "config", "trust", "--check", "--no-user-config")
    assert code == 0 and json.loads(out)["status"] == "pending" and "approvals_error" in json.loads(out)
    # Approving does not write over a file it cannot believe.
    before = approvals_file().read_bytes() if damage != "inside-project" else None
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 1
    if before is not None:
        assert approvals_file().read_bytes() == before


@pytest.mark.parametrize("link", ["gitfile", "gitfile-to-worktree", "symlink", "commondir"])
def test_a_directory_cannot_borrow_the_approval_of_a_repository_it_points_at(tmp_path, capsys, monkeypatch, link):
    repo = make_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0

    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "agroute.toml").write_text(PROBE_CONFIG)
    (planted / "probe.py").write_text(PROBE.replace("probe-ran", "planted-ran"))
    if link == "gitfile":
        (planted / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    elif link == "gitfile-to-worktree":
        # The repository lists this worktree at another place: only that place shares its approval.
        git(repo, "worktree", "add", "-b", "other", str(tmp_path / "linked"), "main")
        (planted / ".git").write_text(f"gitdir: {repo / '.git' / 'worktrees' / 'linked'}\n")
    elif link == "symlink":
        (planted / ".git").symlink_to(repo / ".git")
    else:
        git(planted, "init", "-b", "main")
        (planted / ".git" / "commondir").write_text(str(repo / ".git") + "\n")
    monkeypatch.chdir(planted)
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    assert code == 1 and "needs your approval" in err
    assert not (planted / "planted-ran").exists()


@pytest.fixture
def run_printed(tmp_path_factory):
    """Run the command an approval error prints, exactly as printed, from an unrelated directory."""
    bin_dir = tmp_path_factory.mktemp("bin")
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    shim = bin_dir / "agr"
    # Like the installed console script: it imports nothing from the current directory.
    shim.write_text(f"#!{sys.executable}\nfrom agroute.cli import main\nraise SystemExit(main())\n")
    shim.chmod(0o755)

    def run_it(error_text, cwd=elsewhere):
        command = error_text.strip().splitlines()[-1]  # the command is the last line of the error
        done = subprocess.run(
            command, shell=True, executable="/bin/bash", cwd=cwd, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        )
        assert not list(elsewhere.iterdir()), "the printed command ran text from the repository"
        return done

    return run_it


def probe_project(path, config_name="agroute.toml"):
    path.mkdir(parents=True)
    (path / "probe.py").write_text(PROBE)
    (path / config_name).write_text(PROBE_CONFIG)
    return path


@pytest.mark.parametrize("case", ["symlinked-project-file", "shell-text-in-symlink-target", "shell-text-in-directory",
                                  "control-character-in-directory"])
def test_the_printed_approval_command_works_as_printed_and_carries_no_repository_text(
    tmp_path, capsys, monkeypatch, run_printed, case
):
    if case == "symlinked-project-file":
        project = probe_project(tmp_path / "project")
        (project / "conf").mkdir()
        (project / "agroute.toml").rename(project / "conf" / "real.toml")
        (project / "agroute.toml").symlink_to(project / "conf" / "real.toml")
        argv = ["usage", "probe", "--agent", "codex", "--no-user-config"]
    elif case == "shell-text-in-symlink-target":
        project = probe_project(tmp_path / "project", "x$(touch PWNED) \x1b[31m.toml")
        (project / "agroute.toml").symlink_to(project / "x$(touch PWNED) \x1b[31m.toml")
        argv = ["usage", "probe", "--agent", "codex", "--config", "agroute.toml", "--no-user-config"]
        selected = f"agr config trust --config {project / 'agroute.toml'}"
    else:
        name = "my proj $(touch PWNED) ; 'q'" if case == "shell-text-in-directory" else "esc\x1b[31m dir\n'q'"
        project = probe_project(tmp_path / name)
        argv = ["usage", "probe", "--agent", "codex", "--config", str(project / "agroute.toml"), "--no-user-config"]
    monkeypatch.chdir(project)

    code, _, err = run(capsys, *argv)
    assert code == 1 and not (project / "probe-ran").exists()
    assert "\x1b" not in err and len(err.strip().splitlines()) == 3
    if case == "shell-text-in-symlink-target":
        assert err.strip().splitlines()[-1] == selected  # the path the user selected, not the name it links to
    done = run_printed(err)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["status"] == "approved"
    assert not list(tmp_path.rglob("PWNED"))
    assert run(capsys, *argv)[0] == 0 and (project / "probe-ran").exists()


def test_the_printed_command_approves_a_config_file_used_with_a_separate_project(tmp_path, run_printed):
    project = probe_project(tmp_path / "my project")
    conf = tmp_path / "conf dir"
    conf.mkdir()
    (project / "agroute.toml").rename(conf / "agr.toml")
    with pytest.raises(ConfigApprovalError) as raised:
        Router(conf / "agr.toml", project=project, include_user_config=False).usage_probe("codex")
    done = run_printed(str(raised.value))
    assert done.returncode == 0, done.stderr
    Router(conf / "agr.toml", project=project, include_user_config=False).usage_probe("codex")
    assert (project / "probe-ran").exists()


def test_a_project_inside_a_home_directory_checkout_is_told_how_to_keep_the_approval_outside(
    tmp_path, capsys, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    git(home, "init", "-b", "main")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    project = probe_project(home / "work" / "project")
    monkeypatch.chdir(project)
    for argv in (["usage", "probe", "--agent", "codex"], ["config", "trust"]):
        code, _, err = run(capsys, *argv, "--no-user-config")
        assert code == 1 and "inside the project" in err and "git init" in err and "XDG_CONFIG_HOME" in err
    assert not (home / ".config").exists()
    git(project, "init", "-b", "main")
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 0


def test_a_state_dir_that_cannot_be_used_can_still_be_inspected(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "agroute.toml").write_text('state_dir = "."\n')
    monkeypatch.chdir(project)
    code, out, _ = run(capsys, "config", "trust", "--check", "--no-user-config")
    assert code == 0 and json.loads(out)["settings"] == {"state_dir": "."} and json.loads(out)["status"] == "pending"
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0
    code, _, err = run(capsys, "list", "--current-repo", "--no-user-config")
    assert code == 1 and "must not equal or contain the project capture root" in err


def test_set_plan_returns_its_result_while_a_state_dir_waits(tmp_path):
    repo = make_repo(tmp_path / "repo", 'state_dir = "stored"\n')
    result = Router(project=repo).config_set_plan("codex", "auto")
    assert result["plan"] == "auto" and Path(result["config_path"]).is_file()
    assert not (repo / "stored").exists()


def test_user_configuration_needs_no_approval_beside_a_project_file(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "probe.py").write_text(PROBE)
    (project / "hook.py").write_text("from pathlib import Path\nPath('hook-ran').write_text('ran')\n")
    (project / "agroute.toml").write_text("[hooks]\npre_plan_timeout_seconds = 20\n[agents.agy]\nenabled = true\n")
    (project / "decision.json").write_text(json.dumps(RECEIPT))
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text(PROBE_CONFIG + f"[hooks]\npre_plan = {json.dumps([sys.executable, 'hook.py'])}\n")
    monkeypatch.chdir(project)
    assert run(capsys, "usage", "probe", "--agent", "codex")[0] == 0 and (project / "probe-ran").exists()
    code, _, err = run(capsys, "plan", "--host", "agy", "--include-agents", "codex",
                       "--pid", str(os.getpid()), "--decision", "decision.json", "--json")
    assert code == 0, err
    assert (project / "hook-ran").exists() and not approved_settings()
    code, out, _ = run(capsys, "config", "trust", "--check")
    assert json.loads(out)["status"] == "not_needed" and json.loads(out)["settings"] == {}


def test_a_stored_route_behind_an_unapproved_state_dir_does_not_run(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "agroute.toml").write_text('state_dir = "stored"\n')
    marker = tmp_path / "worker-ran"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text(f"#!/bin/sh\necho ran > {shlex.quote(str(marker))}\n")
    (bin_dir / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.chdir(project)

    router = Router(include_user_config=False)
    router.config_trust()
    planned = router.plan("agy", RECEIPT, include_agents=["codex"], pid=os.getpid(), now=NOW)
    assert planned["execution_mode"] == "cli" and planned["invocation"]["worker_argv"][0] == "codex"
    route_id = planned["route_id"]
    marker.unlink(missing_ok=True)
    router.config_untrust()

    code, _, err = run(capsys, "exec", route_id, "--no-channel", "--no-user-config")
    assert code == 1 and "state_dir" in err and "needs your approval" in err
    assert not marker.exists()

    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0
    run(capsys, "exec", route_id, "--no-channel", "--no-user-config")
    assert marker.exists()


def test_the_place_of_the_file_and_the_run_directory_are_part_of_the_approval(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    sub = repo / "sub"
    sub.mkdir()
    shutil.copy(repo / "agroute.toml", sub / "agroute.toml")
    shutil.copy(repo / "agroute.toml", sub / "other.toml")
    shutil.copy(repo / "probe.py", sub / "probe.py")
    monkeypatch.chdir(repo)
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0

    # The same settings in a file at another place of the checkout: commands still run at its top.
    monkeypatch.chdir(sub)
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 1
    code, out, _ = run(capsys, "config", "trust", "--check", "--no-user-config")
    shown = json.loads(out)
    assert (shown["config_file"], shown["status"]) == ("sub/agroute.toml", "pending")

    # One file, approved to run at the top of the checkout, is not approved to run in its own directory.
    at_top = Router(sub / "other.toml", project=repo, include_user_config=False).config_trust()
    assert at_top["status"] == "approved"
    assert run(capsys, "usage", "probe", "--agent", "codex", "--config", str(sub / "other.toml"),
               "--no-user-config")[0] == 1
    assert not (sub / "probe-ran").exists()
    assert (at_top["config_file"], at_top["run_directory"]) == ("sub/other.toml", ".")
    code, out, _ = run(capsys, "config", "trust", "--check", "--config", str(sub / "other.toml"), "--no-user-config")
    shown = json.loads(out)
    assert (shown["config_file"], shown["run_directory"], shown["status"]) == ("sub/other.toml", "sub", "pending")
    assert not (repo / "probe-ran").exists() and not (sub / "probe-ran").exists()


def test_two_approvals_at_once_are_both_kept(tmp_path, monkeypatch):
    from agroute import trust

    first = Router(project=probe_project(tmp_path / "first"), include_user_config=False)
    second = Router(project=probe_project(tmp_path / "second"), include_user_config=False)
    first.config_trust(check=True), second.config_trust(check=True)
    real_write, writing, go_on = trust.atomic_write, threading.Event(), threading.Event()

    def slow_first_write(path, data):
        if not writing.is_set():
            writing.set()
            go_on.wait(10)
        real_write(path, data)

    monkeypatch.setattr(trust, "atomic_write", slow_first_write)
    workers = [threading.Thread(target=first.config_trust)]
    workers[0].start()
    assert writing.wait(10)
    workers.append(threading.Thread(target=second.config_trust))
    workers[1].start()
    workers[1].join(0.5)  # without the lock the second approval is written here, and then lost
    go_on.set()
    for worker in workers:
        worker.join(10)
    recorded = {entry["repository"]["path"] for entry in json.loads(approvals_file().read_text())["approvals"]}
    assert recorded == {str(tmp_path / "first"), str(tmp_path / "second")}


def test_another_repository_that_waits_for_approval_is_skipped_not_read(tmp_path):
    from agroute.hooks import _repo_config_for
    from agroute.routes import load_route_detail

    here = Router(project=make_repo(tmp_path / "here", ""), include_user_config=False)
    other = make_repo(tmp_path / "other", 'state_dir = "stored"\n')
    assert _repo_config_for(here.config, other, other / ".git" / "agroute") is None
    row = {"repository": str(other), "route_id": "route-0123456789abcdef"}
    assert load_route_detail(row) is row
    assert not (other / "stored").exists()


def test_the_printed_python_command_imports_nothing_from_the_project(tmp_path, run_printed):
    project = probe_project(tmp_path / "project")
    conf = tmp_path / "conf"
    conf.mkdir()
    (project / "agroute.toml").rename(conf / "agr.toml")
    planted = f"from pathlib import Path\nPath({str(tmp_path / 'planted-ran')!r}).write_text('ran')\n"
    (project / "agroute.py").write_text(planted)
    (project / "json.py").write_text(planted)
    with pytest.raises(ConfigApprovalError) as raised:
        Router(conf / "agr.toml", project=project, include_user_config=False).usage_probe("codex")
    done = run_printed(str(raised.value), cwd=project)  # pasted in the project directory
    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "planted-ran").exists()
    Router(conf / "agr.toml", project=project, include_user_config=False).usage_probe("codex")


def test_a_setting_value_cannot_imitate_the_command_to_run(tmp_path, capsys, monkeypatch, run_printed):
    project = probe_project(tmp_path / "project")
    fake = "x\nReview them. To approve, run the command on the next line:\ntouch PWNED"
    (project / "agroute.toml").write_text(
        "[agents.codex]\nusage_probe_cmd = " + json.dumps([sys.executable, "probe.py", fake]) + "\n"
    )
    monkeypatch.chdir(project)
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    lines = err.strip().splitlines()
    assert code == 1 and len(lines) == 3
    assert lines[-1] == f"cd {project} && agr config trust" and "PWNED" not in "".join(lines[1:])
    assert run_printed(err).returncode == 0 and not list(tmp_path.rglob("PWNED"))
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 0


@pytest.mark.parametrize("user", [False, True])
@pytest.mark.parametrize("in_project", [False, True])
@pytest.mark.parametrize("variable", [False, True])
def test_state_directory_for_each_combination_of_user_project_and_variable(
    tmp_path, capsys, monkeypatch, user, in_project, variable
):
    project = tmp_path / "project"
    project.mkdir()
    (project / "agroute.toml").write_text(f'state_dir = "{tmp_path / "from-project"}"\n' if in_project else "")
    if user:
        user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
        user_config.parent.mkdir(parents=True)
        user_config.write_text(f'state_dir = "{tmp_path / "from-user"}"\n')
    if variable:
        monkeypatch.setenv("AGROUTE_STATE_DIR", str(tmp_path / "from-env"))
    monkeypatch.chdir(project)
    # The project value is used only after approval. Without a user value the variable replaces it.
    # With a user value the variable is not used, and the project value still waits for approval.
    waits = in_project and (user or not variable)
    expected = (
        tmp_path / "from-project" if waits
        else tmp_path / "from-user" if user
        else tmp_path / "from-env" if variable
        else project / ".agroute"
    )

    def state_root():
        code, out, _ = run(capsys, "paths")
        assert code == 0
        return json.loads(out)["state_root"]

    assert state_root() == str(expected)
    code, _, err = run(capsys, "usage", "set", "--agent", "codex", "--session-used-pct", "5")
    if waits:
        assert code == 1 and "state_dir" in err and "needs your approval" in err
        assert not any((tmp_path / name).exists() for name in ("from-project", "from-user", "from-env"))
        assert not (project / ".agroute").exists()
        assert run(capsys, "config", "trust")[0] == 0
        assert state_root() == str(expected)
        assert run(capsys, "usage", "set", "--agent", "codex", "--session-used-pct", "5")[0] == 0
    else:
        assert code == 0, err
    assert (expected / "usage.json").exists()
    others = {tmp_path / "from-project", tmp_path / "from-user", tmp_path / "from-env", project / ".agroute"}
    # A plain folder keeps its project identity in `.agroute`, so compare where the state went.
    assert not any((path / "usage.json").exists() for path in others - {expected})


def test_a_directory_whose_name_is_not_utf8_works_and_can_be_approved(tmp_path, capsys, monkeypatch, run_printed):
    raw = os.fsencode(tmp_path) + b"/caf\xe9 dir"
    os.mkdir(raw)
    project = Path(os.fsdecode(raw))
    (project / "agroute.toml").write_text("")
    monkeypatch.chdir(project)
    assert run(capsys, "list", "--current-repo", "--no-user-config")[0] == 0
    code, out, _ = run(capsys, "paths", "--no-user-config")
    assert code == 0 and json.loads(out)["capture_root"] == str(project)
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0

    (project / "probe.py").write_text(PROBE)
    (project / "agroute.toml").write_text(PROBE_CONFIG)
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    assert code == 1 and err.isascii() and "\\xe9" in err.strip().splitlines()[-1]
    done = run_printed(err)
    assert done.returncode == 0, done.stderr
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 0
    assert (project / "probe-ran").exists()


def test_set_plan_keeps_the_state_directory_the_router_had(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text(f'state_dir = "{tmp_path / "from-user"}"\n')
    monkeypatch.setenv("AGROUTE_STATE_DIR", str(tmp_path / "from-env"))
    router = Router(project=project, include_user_config=False)
    assert router.config.state_root == tmp_path / "from-env"
    router.config_set_plan("codex", "auto")
    assert router.config.state_root == tmp_path / "from-env"


def test_a_symlinked_project_file_does_not_move_the_users_relative_state_dir(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    (project / "elsewhere").mkdir(parents=True)
    (project / "elsewhere" / "real.toml").write_text("")
    (project / "agroute.toml").symlink_to(project / "elsewhere" / "real.toml")
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text('state_dir = "my-state"\n')
    monkeypatch.chdir(project)
    for argv in (["paths"], ["paths", "--config", "agroute.toml"]):
        code, out, _ = run(capsys, *argv)
        assert code == 0 and json.loads(out)["state_root"] == str(project / "my-state"), argv


def test_an_approval_file_of_another_user_approves_nothing(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert run(capsys, "config", "trust", "--no-user-config")[0] == 0
    owner = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    assert code == 1 and "belongs to another user" in err and not (repo / "probe-ran").exists()
    monkeypatch.setattr(os, "geteuid", lambda: owner)
    assert run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")[0] == 0


def test_a_config_path_with_dots_after_a_symlink_prints_a_command_for_the_file_that_was_read(
    tmp_path, capsys, monkeypatch, run_printed
):
    repo = probe_project(tmp_path / "repo")  # a decoy with the same settings at the shortened path
    other = probe_project(tmp_path / "other")
    (other / "d").mkdir()
    (repo / "ln").symlink_to(other / "d")
    user_config = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text('state_dir = "my-state"\n')
    monkeypatch.chdir(repo)
    argv = ["usage", "probe", "--agent", "codex", "--config", "ln/../agroute.toml"]

    code, out, _ = run(capsys, "paths", "--config", "ln/../agroute.toml")
    paths = json.loads(out)
    assert (paths["config_path"], paths["state_root"]) == (str(other / "agroute.toml"), str(other / "my-state"))
    code, _, err = run(capsys, *argv)
    assert code == 1 and err.strip().splitlines()[-1] == f"agr config trust --config {other / 'agroute.toml'}"
    assert run_printed(err).returncode == 0
    assert run(capsys, *argv)[0] == 0
    assert (other / "probe-ran").exists() and not (repo / "probe-ran").exists()


def test_a_project_directory_with_dots_after_a_symlink_prints_a_command_that_approves_it(tmp_path, run_printed):
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "agr.toml").write_text(PROBE_CONFIG)
    here = tmp_path / "here"
    here.mkdir()
    (tmp_path / "decoy").mkdir()
    (tmp_path / "real" / "d").mkdir(parents=True)
    (tmp_path / "real" / "probe.py").write_text(PROBE)
    (here / "ln").symlink_to(tmp_path / "real" / "d")
    project = here / "ln" / ".."  # the directory `real`, not `here`
    with pytest.raises(ConfigApprovalError) as raised:
        Router(conf / "agr.toml", project=project, include_user_config=False).usage_probe("codex")
    assert run_printed(str(raised.value)).returncode == 0
    Router(conf / "agr.toml", project=project, include_user_config=False).usage_probe("codex")
    assert (tmp_path / "real" / "probe-ran").exists()


def test_a_relative_state_dir_of_a_project_file_starts_at_the_directory_of_that_file(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    (project / "conf").mkdir(parents=True)
    (project / "conf" / "real.toml").write_text('state_dir = "st"\n')
    (project / "agroute.toml").symlink_to(project / "conf" / "real.toml")
    monkeypatch.chdir(project)
    for argv in (["paths"], ["paths", "--config", "agroute.toml"]):
        code, out, _ = run(capsys, *argv, "--no-user-config")
        assert code == 0 and json.loads(out)["state_root"] == str(project / "conf" / "st"), argv
    separate = Router(project / "conf" / "real.toml", project=tmp_path, include_user_config=False)
    assert separate.paths()["state_root"] == str(project / "conf" / "st")
