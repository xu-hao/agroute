"""A project or --config file runs no command and selects no state directory before the user approves it (#312)."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys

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
    assert f"agr config trust` in {repo}" in err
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
    assert (project / "probe-ran").exists() and not approvals_file().exists()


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


@pytest.mark.parametrize("link", ["gitfile", "symlink", "commondir"])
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
    elif link == "symlink":
        (planted / ".git").symlink_to(repo / ".git")
    else:
        git(planted, "init", "-b", "main")
        (planted / ".git" / "commondir").write_text(str(repo / ".git") + "\n")
    monkeypatch.chdir(planted)
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--no-user-config")
    assert code == 1 and "needs your approval" in err
    assert not (planted / "planted-ran").exists()
