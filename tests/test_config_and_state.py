"""Tests for configuration validation and worktree-aware state ownership (#2)."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import pytest

from agroute import AgRouteError, Router, load_config
from agroute.cli import main


def test_default_config_loads_in_plain_directory(tmp_path):
    cfg = load_config(project=tmp_path)
    assert cfg.default_host == "agy"
    assert cfg.host_affinity_epsilon == 0.0
    assert cfg.namespace_separator == "/"
    assert cfg.capture_root == tmp_path.resolve()
    assert cfg.state_root == (tmp_path / ".agroute").resolve()
    assert set(cfg.agents) == {"codex", "claude", "agy"}
    for agent in ("codex", "claude", "agy"):
        assert cfg.agents[agent]["plan"] == "auto"


def test_layered_user_and_project_config_override(tmp_path, monkeypatch):
    user_cfg = tmp_path / "user-config.toml"
    user_cfg.write_text(
        """
[routing]
default_host = "codex"
host_affinity_epsilon = 0.25

[agents.claude]
max_session_used_pct = 80.0
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user_cfg))

    proj_dir = tmp_path / "project"
    proj_dir.mkdir()
    proj_cfg = proj_dir / "agroute.toml"
    proj_cfg.write_text(
        """
[routing]
default_host = "claude"
namespace_separator = ":"
""",
        encoding="utf-8",
    )

    cfg = load_config(project=proj_dir)
    assert cfg.default_host == "claude"
    assert cfg.host_affinity_epsilon == 0.25
    assert cfg.namespace_separator == ":"
    assert cfg.agents["claude"]["max_session_used_pct"] == 80.0


@pytest.mark.parametrize(
    "bad_toml,match",
    [
        ("unknown_root = 1\n", "unknown top-level keys"),
        ("[routing]\nunknown_key = 1\n", "routing: unknown keys"),
        ('[routing]\ndefault_host = "aider"\n', "unsupported agent"),
        ("[routing]\nhost_affinity_epsilon = -0.1\n", "non-negative"),
        ('[routing]\nnamespace_separator = "."\n', "expected '/' or ':'"),
        ("[agents.codex]\nmax_session_used_pct = 105.0\n", "<= 100.0"),
        ("[agents.codex]\nhost_reserve_pct = 95.0\n", "cannot exceed"),
        (
            '[[agents.codex.cli_candidates]]\nmodel = "gpt-5.4"\neffort = "model_default"\n',
            "not an enforceable native effort",
        ),
        (
            '[[agents.codex.cli_candidates]]\nmodel = "codex/gpt-5.4"\neffort = "high"\n',
            "without agent prefix",
        ),
        (
            '[[agents.agy.native_candidates]]\nmodel = "Gemini 2.5 Pro"\neffort = "standard"\n',
            "Antigravity native model must be a concrete",
        ),
        (
            '[[agents.codex.cli_candidates]]\nmodel = "gpt-5.4"\neffort = "high"\n'
            '[[agents.codex.cli_candidates]]\nmodel = "gpt-5.4"\neffort = "high"\n',
            "duplicate candidate cell",
        ),
    ],
)
def test_invalid_config_is_refused(tmp_path, bad_toml, match):
    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text(bad_toml, encoding="utf-8")
    with pytest.raises(AgRouteError, match=match):
        load_config(cfg_file)


def test_git_worktree_shares_common_state_and_identity(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)

    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "issue-1", str(wt), "main"],
        check=True,
    )

    r_main = Router(project=repo)
    r_main.usage_set("codex", session_used_pct=55.0, now="2026-11-08T12:00:00Z")
    paths_main = r_main.paths()

    r_wt = Router(project=wt)
    paths_wt = r_wt.paths()
    assert paths_main["state_root"] == paths_wt["state_root"]
    assert paths_main["project_identity"] == paths_wt["project_identity"]
    assert paths_main["capture_root"] != paths_wt["capture_root"]

    snap = r_wt.usage_show("codex", now="2026-11-08T12:05:00Z")
    assert snap["agents"]["codex"]["session_5h"]["used_pct"] == 55.0


def test_cross_project_store_and_unrelated_directory_refused(tmp_path):
    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    shared_store = tmp_path / "store"
    p1.mkdir()
    p2.mkdir()

    r1 = Router(project=p1, state_directory=shared_store)
    r1.usage_set("codex", session_used_pct=20.0)

    r2 = Router(project=p2, state_directory=shared_store)
    with pytest.raises(AgRouteError, match="belongs to another project"):
        r2.usage_show()

    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "random.txt").write_text("not a store\n", encoding="utf-8")
    with pytest.raises(AgRouteError, match="refusing unrelated existing directory"):
        Router(project=p1, state_directory=unrelated)

    with pytest.raises(AgRouteError, match="must not equal or contain"):
        Router(project=p1, state_directory=p1)


@pytest.fixture
def readonly_git_project(tmp_path, monkeypatch):
    """A real worktree pair with a mounted-read-only-like common Git directory."""
    repo = tmp_path / "repo"
    repo.mkdir()
    config = repo / "agroute.toml"
    config.write_text(
        '[agents.codex]\nplan = "plus-20"\n'
        '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "agroute.toml"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "issue-test", str(worktree), "main"],
        check=True, capture_output=True,
    )
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    common = repo / ".git"
    router = Router(project=repo, include_user_config=False)
    router.usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    decision = {
        "decision_id": "a" * 64,
        "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
    }
    plan = router.plan("codex", decision, include_agents=["codex"], now="2026-12-01T00:01:00Z")
    before = {path: path.stat().st_mode for path in [common, *common.rglob("*")] if not path.is_symlink()}
    original_access = os.access
    original_open = Path.open
    original_gettempdir = tempfile.gettempdir

    def readonly_access(path, mode, *args, **kwargs):
        if Path(path).is_relative_to(common) and mode & os.W_OK:
            return False
        return original_access(path, mode, *args, **kwargs)

    def readonly_open(path, mode="r", *args, **kwargs):
        if path.is_relative_to(common) and any(flag in mode for flag in "wax+"):
            raise PermissionError("read-only Git metadata")
        return original_open(path, mode, *args, **kwargs)

    # Keep the old permission-conditioned fallback within this test's temporary directory.
    monkeypatch.setattr(os, "access", readonly_access)
    monkeypatch.setattr(Path, "open", readonly_open)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    try:
        for path in before:
            path.chmod(0o555 if path.is_dir() else 0o444)
        yield repo, worktree, common, plan, decision
    finally:
        monkeypatch.setattr(os, "access", original_access)
        monkeypatch.setattr(Path, "open", original_open)
        monkeypatch.setattr(tempfile, "gettempdir", original_gettempdir)
        for path, mode in before.items():
            path.chmod(mode)
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)], check=True)


def test_readonly_git_worktrees_keep_canonical_store_and_monitoring(readonly_git_project):
    repo, worktree, common, plan, _ = readonly_git_project
    assert plan["state_root"] == str(common / "agroute")
    for project in (repo, worktree):
        router = Router(project=project, include_user_config=False)
        paths = router.paths()
        assert paths["state_root"] == str(common / "agroute")
        assert paths["identity_path"] == str(common / "agroute-project.json")
        assert paths["project_identity"] == json.loads((common / "agroute-project.json").read_text())["id"]
        assert router.show_route(plan["route_id"], all_repos=True)["route_id"] == plan["route_id"]


def test_readonly_canonical_store_refuses_plan_without_fallback(readonly_git_project, tmp_path, monkeypatch, capsys):
    _, worktree, common, _, decision = readonly_git_project
    route_db = common / "agroute" / "routes.sqlite3"
    before_routes = route_db.read_bytes()
    decision_file = tmp_path / "decision.json"
    decision_file.write_text(json.dumps({**decision, "decision_id": "b" * 64}), encoding="utf-8")
    plan_file = tmp_path / "plan.json"
    monkeypatch.chdir(worktree)
    assert main([
        "plan", "--host", "codex", "--include-agents", "codex", "--decision", str(decision_file),
        "--output", str(plan_file), "--no-user-config", "--now", "2026-12-01T00:02:00Z", "--json",
    ]) == 1
    captured = capsys.readouterr()
    assert "cannot write" in captured.err
    assert str(common / "agroute") in captured.err
    assert "--state-dir" in captured.err
    assert captured.out == ""
    assert not plan_file.exists()
    assert route_db.read_bytes() == before_routes
    assert not (tmp_path / f"agroute-sandbox-{os.getuid()}").exists()


def test_explicit_store_can_plan_with_readonly_git_identity(readonly_git_project, tmp_path):
    _, worktree, common, _, decision = readonly_git_project
    selected = tmp_path / "selected-state"
    router = Router(project=worktree, state_directory=selected, include_user_config=False)
    assert router.paths()["state_root"] == str(selected)
    assert router.paths()["identity_path"] == str(common / "agroute-project.json")
    router.usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    plan = router.plan("codex", {**decision, "decision_id": "c" * 64},
                       include_agents=["codex"], now="2026-12-01T00:03:00Z")
    assert plan["state_root"] == str(selected)
    assert (selected / "routes.sqlite3").is_file()

    foreign = tmp_path / "foreign-store"
    foreign.mkdir()
    (foreign / "store.json").write_text(
        json.dumps({"format": "agroute-store-v1", "project": "f" * 32}), encoding="utf-8"
    )
    with pytest.raises(AgRouteError, match="belongs to another project"):
        Router(project=worktree, state_directory=foreign, include_user_config=False).usage_show()
