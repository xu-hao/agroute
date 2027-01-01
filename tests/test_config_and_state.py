"""Tests for configuration validation and worktree-aware state ownership (#2)."""

import json
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import pytest

from agroute import AgRouteError, Router, load_config
from agroute.cli import main
from agroute.route_store import append_route_records
from agroute.usage import read_reservations
from conftest import write_howhard_payload_decision


def test_default_config_loads_in_plain_directory(tmp_path):
    cfg = load_config(project=tmp_path)
    assert cfg.default_host == "agy"
    assert cfg.host_affinity_epsilon == 0.0
    assert cfg.namespace_separator == "/"
    assert cfg.capture_root == tmp_path.resolve()
    assert cfg.state_root == (tmp_path / ".agroute").resolve()
    assert set(cfg.agents) == {"codex", "claude", "agy", "openhands"}
    assert not cfg.agents["openhands"]["enabled"]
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
    early_selected = tmp_path / "early-selected-state"
    early_router = Router(project=worktree, state_directory=early_selected, include_user_config=False)
    assert early_router.config.project_identity == ""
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
    write_howhard_payload_decision(
        common / "howhard", decision["decision_id"],
        {"chosen": decision["chosen"], "context": {"task_text": "Canonical planned worker"}},
        created_at="2026-12-01T00:00:30+00:00",
    )
    plan = Router(project=worktree, include_user_config=False).plan(
        "codex", decision, include_agents=["codex"], now="2026-12-01T00:01:00Z"
    )
    selected_router = Router(project=worktree, state_directory=early_selected, include_user_config=False)
    selected_router.usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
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
        yield repo, worktree, common, plan, decision, early_router
    finally:
        monkeypatch.setattr(os, "access", original_access)
        monkeypatch.setattr(Path, "open", original_open)
        monkeypatch.setattr(tempfile, "gettempdir", original_gettempdir)
        for path, mode in before.items():
            path.chmod(mode)
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)], check=True)


def test_readonly_git_worktrees_keep_canonical_store_and_monitoring(readonly_git_project):
    repo, worktree, common, plan, _, _ = readonly_git_project
    assert plan["state_root"] == str(common / "agroute")
    for project in (repo, worktree):
        router = Router(project=project, include_user_config=False)
        paths = router.paths()
        assert paths["state_root"] == str(common / "agroute")
        assert paths["identity_path"] == str(common / "agroute-project.json")
        assert paths["project_identity"] == json.loads((common / "agroute-project.json").read_text())["id"]
        assert router.show_route(plan["route_id"], all_repos=True)["route_id"] == plan["route_id"]


def test_readonly_canonical_store_refuses_plan_without_fallback(readonly_git_project, tmp_path, monkeypatch, capsys):
    _, worktree, common, _, decision, _ = readonly_git_project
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
    _, worktree, common, _, decision, _ = readonly_git_project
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


def test_readonly_local_monitoring_ignores_unregistered_temp_store(
    readonly_git_project, tmp_path, monkeypatch, capsys,
):
    _, worktree, common, plan, _, _ = readonly_git_project
    project_id = json.loads((common / "agroute-project.json").read_text())["id"]
    digest = hashlib.sha256(str(common).encode("utf-8")).hexdigest()[:16]
    old_base = tmp_path / f"agroute-sandbox-{os.getuid()}" / digest
    old_store = old_base / "agroute"
    old_store.mkdir(parents=True)
    (old_base / "agroute-project.json").write_text(
        json.dumps({"format": "agroute-project-v1", "id": project_id}), encoding="utf-8"
    )
    (old_store / "store.json").write_text(
        json.dumps({"format": "agroute-store-v1", "project": project_id}), encoding="utf-8"
    )
    append_route_records(old_store, [{
        "format": "agroute-route-v1", "route_id": "route-ffffffffffff",
        "created_at": "2026-12-01T00:00:00Z", "decision_id": "d" * 64,
        "repository": str(worktree), "repository_id": project_id,
        "host_agent": "codex", "target_agent": "codex", "execution_mode": "native",
        "resolved_target": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        "howhard_cell": {"model": "codex/gpt-6.2-sol", "effort": "high"},
    }])

    monkeypatch.setenv("AGROUTE_DISABLE_SPOOL", "1")
    monkeypatch.chdir(worktree)
    assert main([
        "list", "--current-repo", "--no-user-config", "--now", "2026-12-01T00:04:00Z", "--json",
    ]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["routed_count"] == 1
    assert listed["observed_count"] == 0
    assert len(listed["routes"]) == 1
    row = listed["routes"][0]
    assert row["route_id"] == plan["route_id"]
    assert row["route_status"] == "routed"
    assert row["decision_id"] == plan["decision_id"]
    assert row["state_root"] == str(common / "agroute")


def test_cached_router_recovers_new_identity_before_explicit_plan(readonly_git_project):
    _, _, common, _, decision, early_router = readonly_git_project
    assert early_router.config.project_identity == ""
    plan = early_router.plan(
        "codex", {**decision, "decision_id": "e" * 64},
        include_agents=["codex"], now="2026-12-01T00:05:00Z",
    )
    assert plan["state_root"] == str(early_router.config.state_root)
    assert early_router.paths()["project_identity"] == json.loads(
        (common / "agroute-project.json").read_text()
    )["id"]


def test_config_file_without_state_selection_uses_canonical_git_store(
    readonly_git_project, tmp_path, monkeypatch, capsys,
):
    _, worktree, common, _, decision, _ = readonly_git_project
    config = worktree / "agroute.toml"
    old_local_store = worktree / ".agroute"
    Router(project=worktree, state_directory=old_local_store, include_user_config=False).usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    decision_file = tmp_path / "config-decision.json"
    decision_file.write_text(json.dumps({**decision, "decision_id": "f" * 64}), encoding="utf-8")
    monkeypatch.chdir(worktree)
    status = main([
        "plan", "--config", str(config), "--host", "codex", "--include-agents", "codex",
        "--decision", str(decision_file), "--no-user-config", "--now", "2026-12-01T00:06:00Z", "--json",
    ])
    stdout, stderr = capsys.readouterr()
    assert status == 1 and stdout == ""
    assert str(common / "agroute") in stderr and "--state-dir" in stderr
    assert Router(config, include_user_config=False).paths()["capture_root"] == str(worktree)


def _selected_plan_probe(readonly_git_project, tmp_path, monkeypatch):
    _, worktree, _, _, decision, _ = readonly_git_project
    selected = tmp_path / "selected-store"
    router = Router(project=worktree, state_directory=selected, include_user_config=False)
    router.usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    decision_file = tmp_path / "selected-decision.json"
    output_file = tmp_path / "selected-plan.json"
    monkeypatch.chdir(worktree)
    args = [
        "plan", "--host", "codex", "--include-agents", "codex",
        "--decision", str(decision_file), "--output", str(output_file),
        "--state-dir", str(selected), "--no-user-config", "--now", "2026-12-01T00:06:00Z", "--json",
    ]
    return selected, router, decision, decision_file, output_file, args


def test_plan_explains_unwritable_sqlite_journal(readonly_git_project, tmp_path, monkeypatch, capsys):
    selected, router, decision, decision_file, output_file, args = _selected_plan_probe(
        readonly_git_project, tmp_path, monkeypatch,
    )
    router.plan("codex", decision, include_agents=["codex"], now="2026-12-01T00:02:00Z")
    journal = selected / "routes.sqlite3-journal"
    journal.touch()
    journal.chmod(0o444)
    try:
        assert not os.access(journal, os.W_OK)
        decision_file.write_text(json.dumps({**decision, "decision_id": "1" * 64}), encoding="utf-8")
        assert main(args) == 1
        stdout, stderr = capsys.readouterr()
        assert stdout == "" and not output_file.exists()
        assert str(selected) in stderr and "--state-dir" in stderr
        assert not any(
            row["decision_id"] == "1" * 64
            for row in router.list_routes(all_repos=False)["routes"]
        )
    finally:
        if journal.exists():
            journal.chmod(0o644)


@pytest.mark.parametrize("replaces", [False, True], ids=["new", "replaces"])
def test_failed_reservation_snapshot_write_keeps_routes_and_credit(
    readonly_git_project, tmp_path, monkeypatch, capsys, replaces,
):
    selected, router, decision, decision_file, output_file, args = _selected_plan_probe(
        readonly_git_project, tmp_path, monkeypatch,
    )
    old_route_id = None
    if replaces:
        old = router.plan(
            "codex", {**decision, "chosen": {**decision["chosen"], "needed_credit_usd": 1.0}},
            include_agents=["codex"], now="2026-12-01T00:02:00Z",
        )
        old_route_id = old["route_id"]
        args.extend(["--replaces", old_route_id])
    before_budget = router.candidates("codex", include_agents=["codex"], now="2026-12-01T00:06:00Z")[
        "candidates"
    ][0]["credit_budget"]
    decision_id = "2" * 64
    decision_file.write_text(json.dumps({
        "decision_id": decision_id,
        "chosen": {**decision["chosen"], "needed_credit_usd": 1.0},
    }), encoding="utf-8")
    original_connect = sqlite3.connect

    class DenySnapshot(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.strip().startswith("INSERT INTO reservation_state"):
                raise sqlite3.OperationalError("attempt to write a readonly database")
            return super().execute(sql, parameters)

    def deny_snapshot(database, *args, **kwargs):
        if str(database) == str(selected / "routes.sqlite3") and not kwargs.get("uri"):
            kwargs["factory"] = DenySnapshot
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", deny_snapshot)
    status = main(args)
    stdout, stderr = capsys.readouterr()
    rows = router.list_routes(all_repos=False, now="2026-12-01T00:06:00Z")["routes"]
    assert status == 1 and stdout == "" and not output_file.exists()
    assert str(selected) in stderr and "--state-dir" in stderr
    assert not any(row["decision_id"] == decision_id for row in rows)
    if old_route_id is not None:
        assert next(row for row in rows if row["route_id"] == old_route_id)["route_status"] == "routed"
    assert router.candidates("codex", include_agents=["codex"], now="2026-12-01T00:06:00Z")[
        "candidates"
    ][0]["credit_budget"] == before_budget


@pytest.mark.parametrize("replaces", [False, True], ids=["new", "replaces"])
def test_failed_route_commit_keeps_prior_reservations(
    readonly_git_project, tmp_path, monkeypatch, capsys, replaces,
):
    selected, router, decision, decision_file, output_file, args = _selected_plan_probe(
        readonly_git_project, tmp_path, monkeypatch,
    )
    old_route_id = None
    if replaces:
        old = router.plan(
            "codex", {**decision, "chosen": {**decision["chosen"], "needed_credit_usd": 1.0}},
            include_agents=["codex"], now="2026-12-01T00:02:00Z",
        )
        old_route_id = old["route_id"]
        args.extend(["--replaces", old_route_id])
    before_budget = router.candidates("codex", include_agents=["codex"], now="2026-12-01T00:06:00Z")[
        "candidates"
    ][0]["credit_budget"]
    decision_id = "3" * 64
    decision_file.write_text(json.dumps({
        "decision_id": decision_id,
        "chosen": {**decision["chosen"], "needed_credit_usd": 1.0},
    }), encoding="utf-8")

    original_connect = sqlite3.connect

    class FailedCommit(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if isinstance(sql, str) and "INSERT INTO route_events" in sql:
                self.saw_route_insert = True
            return super().execute(sql, parameters)

        def commit(self):
            if getattr(self, "saw_route_insert", False):
                raise sqlite3.OperationalError("injected route commit failure")
            return super().commit()

    def fail_route_commit(database, *args, **kwargs):
        if str(database) == str(selected / "routes.sqlite3") and not kwargs.get("uri"):
            kwargs["factory"] = FailedCommit
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", fail_route_commit)
    assert main(args) == 1
    stdout, stderr = capsys.readouterr()
    assert stdout == "" and not output_file.exists()
    assert str(selected) in stderr and "--state-dir" in stderr
    rows = router.list_routes(all_repos=False, now="2026-12-01T00:06:00Z")["routes"]
    assert not any(row["decision_id"] == decision_id for row in rows)
    if old_route_id is not None:
        assert next(row for row in rows if row["route_id"] == old_route_id)["route_status"] == "routed"
    assert router.candidates("codex", include_agents=["codex"], now="2026-12-01T00:06:00Z")[
        "candidates"
    ][0]["credit_budget"] == before_budget


def test_readonly_transition_during_commit_preserves_effective_credit(
    readonly_git_project, tmp_path, monkeypatch,
):
    _, worktree, _, _, decision, _ = readonly_git_project
    selected = tmp_path / "commit-readonly-store"
    router = Router(project=worktree, state_directory=selected, include_user_config=False)
    router.usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    old = router.plan(
        "codex", {**decision, "chosen": {**decision["chosen"], "needed_credit_usd": 1.0}},
        include_agents=["codex"], now="2026-12-01T00:02:00Z",
    )

    def credit_budget():
        cells = router.candidates("codex", include_agents=["codex"], now="2026-12-01T00:03:00Z")["candidates"]
        return next(cell["credit_budget"] for cell in cells if cell["model"] == decision["chosen"]["model"])

    before_budget = credit_budget()
    original_connect = sqlite3.connect

    class ReadonlyCommit(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if isinstance(sql, str) and "INSERT INTO route_events" in sql:
                self.saw_route_insert = True
            return super().execute(sql, parameters)

        def commit(self):
            if getattr(self, "saw_route_insert", False):
                selected.chmod(0o555)
                raise sqlite3.OperationalError("attempt to write a readonly database")
            return super().commit()

    def readonly_commit(database, *args, **kwargs):
        if str(database) == str(selected / "routes.sqlite3") and not kwargs.get("uri"):
            kwargs["factory"] = ReadonlyCommit
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", readonly_commit)
    try:
        with pytest.raises(AgRouteError, match="--state-dir"):
            router.plan(
                "codex", {**decision, "decision_id": "e" * 64,
                          "chosen": {**decision["chosen"], "needed_credit_usd": 0.1}},
                replaces=old["route_id"], include_agents=["codex"], now="2026-12-01T00:03:00Z",
            )
    finally:
        selected.chmod(0o755)
    assert router.show_route(old["route_id"], all_repos=False)["route_status"] == "routed"
    assert credit_budget() == before_budget
    assert not any(
        row["decision_id"] == "e" * 64
        for row in router.list_routes(all_repos=False)["routes"]
    )


def test_legacy_reservations_seed_committed_snapshot_and_empty_clear(
    readonly_git_project, tmp_path,
):
    _, worktree, _, _, decision, _ = readonly_git_project
    selected = tmp_path / "legacy-reservation-store"
    router = Router(project=worktree, state_directory=selected, include_user_config=False)
    router.usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )

    def credit_budget():
        return router.candidates("codex", include_agents=["codex"], now="2026-12-01T00:02:00Z")[
            "candidates"
        ][0]["credit_budget"]

    no_reservation_budget = credit_budget()
    legacy = {
        "route_id": "route-legacy",
        "decision_id": "d" * 64,
        "agent": "codex",
        "model": "gpt-6.2-sol",
        "reserved_credit_usd": 1.0,
        "created_at": "2026-12-01T00:01:00Z",
        "pools": [{"pool_group": "shared", "window": "session_5h", "reset_at": "2026-12-01T05:00:00Z"}],
    }
    legacy_path = selected / "reservations.json"
    legacy_path.write_text(json.dumps({"format": "agroute-reservations-v1", "reservations": [legacy]}))
    legacy_bytes = legacy_path.read_bytes()
    assert [entry["route_id"] for entry in read_reservations(router.config)] == ["route-legacy"]
    legacy_budget = credit_budget()
    assert legacy_budget["available_credit_usd"] == no_reservation_budget["available_credit_usd"] - 1.0
    plan = router.plan(
        "codex", {**decision, "chosen": {**decision["chosen"], "needed_credit_usd": 0.1}},
        include_agents=["codex"], now="2026-12-01T00:02:00Z",
    )
    assert {entry["route_id"] for entry in read_reservations(router.config)} == {
        "route-legacy", plan["route_id"],
    }
    assert credit_budget()["available_credit_usd"] < legacy_budget["available_credit_usd"]
    assert legacy_path.read_bytes() == legacy_bytes
    router.usage_clear("codex")
    assert read_reservations(router.config) == []
    assert legacy_path.read_bytes() == legacy_bytes
    router.usage_set(
        "codex", session_used_pct=10, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    assert credit_budget() == no_reservation_budget
