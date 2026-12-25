"""Behavioral tests for counting an agent on its route via its launch attach link (#396)."""

from __future__ import annotations

import asyncio
from contextlib import closing
import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from agroute import Router, adapters, route_store, routes
from agroute.cli import main
from agroute.route_store import (
    AGENT_EVENT_FORMAT,
    ROUTE_ATTACH_FORMAT,
    ROUTE_CLOSE_FORMAT,
    ROUTE_ENDED_FORMAT,
    append_route_records,
)
from agroute.routes import load_hook_routes, load_repository_routes
from tui_helpers import settle

NOW = "2026-12-01T10:00:00Z"
T_START = "2026-12-01T10:01:00Z"
T_END = "2026-12-01T10:05:00Z"
T_NEW_ATTACH = "2026-12-01T10:09:00Z"
T_NEW_START = "2026-12-01T10:10:00Z"
T_NEW_END = "2026-12-01T10:15:00Z"

STATE_SCHEMA = """
CREATE TABLE threads (
    id TEXT PRIMARY KEY,
    rollout_path TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    model TEXT,
    reasoning_effort TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    cwd TEXT NOT NULL DEFAULT '',
    agent_path TEXT,
    agent_nickname TEXT,
    agent_role TEXT
);
"""

HISTORY_SCHEMA = """
CREATE TABLE thread_turns (
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    rollout_ordinal INTEGER NOT NULL,
    status TEXT NOT NULL,
    started_at INTEGER,
    completed_at INTEGER,
    duration_ms INTEGER
);
"""


@pytest.fixture(autouse=True)
def _clean_caches(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:/usr/bin:/bin")
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    routes._JSON_CACHE.clear()
    yield
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    routes._JSON_CACHE.clear()


def _init_repo(path: Path, config_text: str | None = None) -> tuple[Path, Path, Router]:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    (path / ".git" / "howhard").mkdir(parents=True, exist_ok=True)
    cfg = path / "agroute.toml"
    cfg.write_text(
        config_text
        or (
            '[agents.codex]\nplan = "pro"\n'
            '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
            '[agents.claude]\nplan = "max_20x"\n'
            '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
            '[agents.agy]\nplan = "ultra-200"\n'
            '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n'
            '[[agents.agy.native_candidates]]\nmodel = "flash"\neffort = "standard"\n'
        ),
        encoding="utf-8",
    )
    router = Router(cfg, project=path, include_user_config=False)
    for agent in ("codex", "claude", "agy"):
        router.usage_set(
            agent,
            session_used_pct=10.0,
            session_reset_at="2026-12-01T15:00:00Z",
            weekly_used_pct=10.0,
            weekly_reset_at="2026-12-07T00:00:00Z",
            now="2026-12-01T09:59:00Z",
        )
    return path, cfg, router


def _plan(router: Router, host: str, n: int, *, session_id: str | None = "sess-1", pid: int | None = None) -> str:
    chosen = {
        "codex": {"model": "codex/gpt-6.2-sol", "effort": "high"},
        "claude": {"model": "claude/claude-opus-5-5", "effort": "high"},
        "agy": {"model": "agy/flash", "effort": "standard"},
    }[host]
    return router.plan(
        host,
        {"decision_id": f"{n:064x}", "chosen": chosen},
        prompt=f"task {n}",
        session_id=session_id,
        pid=pid,
        now=f"2026-12-01T10:00:{n % 60:02d}Z",
    )["route_id"]


def _attach(route_id: str, subagent_id: str, *, at: str | None = NOW) -> dict:
    rec: dict = {"format": ROUTE_ATTACH_FORMAT, "route_id": route_id, "subagent_id": subagent_id}
    if at is not None:
        rec["attached_at"] = at
    return rec


def _agent_ev(
    host: str,
    agent_id: str,
    event: str = "started",
    *,
    route_id: str | None = None,
    at: str = T_START,
    reason: str | None = None,
    source: str = "hook:SubagentStart",
    session_id: str = "sess-1",
    resumable: bool = False,
    route_refused: list[str] | None = None,
    model: str | None = None,
    turn_seq: int | None = None,
) -> dict:
    rec: dict = {
        "format": AGENT_EVENT_FORMAT,
        "host": host,
        "agent_id": agent_id,
        "owner_session_id": session_id,
        "event": event,
        "reason": reason if event == "ended" else None,
        "source": source,
        "at": at,
        "route_id": route_id,
        "model": model,
    }
    if resumable:
        rec["resumable"] = True
    if route_refused is not None:
        rec["route_refused"] = route_refused
    if turn_seq is not None:
        rec["turn_seq"] = turn_seq
    return rec


def _cli_json(repo: Path, cfg: Path, *args: str) -> dict:
    old_cwd = Path.cwd()
    os.chdir(repo)
    try:
        # Capture via subprocess? Using main directly avoids slow python startup while using isolated cwd & env.
        raise AssertionError("use _run_cli_json")
    finally:
        os.chdir(old_cwd)


def _run_cli_json(monkeypatch, capsys, repo: Path, cfg: Path, *args: str) -> dict:
    monkeypatch.chdir(repo)
    capsys.readouterr()
    assert main([*args, "--config", str(cfg), "--no-user-config", "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def _run_cli_text(monkeypatch, capsys, repo: Path, cfg: Path, *args: str) -> str:
    monkeypatch.chdir(repo)
    capsys.readouterr()
    assert main([*args, "--config", str(cfg), "--no-user-config"]) == 0
    return capsys.readouterr().out


def _route_row(doc: dict, rid: str) -> dict:
    return next(r for r in doc["routes"] if r["route_id"] == rid)


def _check_all_limits(monkeypatch, capsys, repo: Path, cfg: Path, router: Router) -> list[tuple[str, dict]]:
    results = []
    for extra in (("--all",), ("--limit", "1"), ("--limit", "50")):
        results.append((" ".join(extra), _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo", *extra)))
    results.append(("snapshot limit=0", router.snapshot(all_repos=False, limit=0)))
    return results


# ---------------------------------------------------------------------------
# 1. Requirement 1 & 2: single attach launch link across hosts, states, views
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["codex", "claude", "agy"])
@pytest.mark.parametrize("order", ["attach_first", "event_first"])
def test_single_attach_moves_working_agent_across_all_views_and_limits(
    tmp_path, monkeypatch, capsys, host, order
):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    routes.register_repository(router.config)
    sr = router.config.state_root

    # Add two older closed routes so --limit 1 returns rid (newest) and snapshot(limit=0) omits older routes.
    for idx in (1, 2):
        older = _plan(router, host, idx)
        router.close_route(older, status="done", now="2026-12-01T10:00:30Z")
    rid = _plan(router, host, 3)

    agent_id = "agent-launch-link-1"
    attach_rec = _attach(rid, agent_id)
    start_rec = _agent_ev(host, agent_id, "started", route_id=None, source="state:test")
    batch = [attach_rec, start_rec] if order == "attach_first" else [start_rec, attach_rec]
    append_route_records(sr, batch)

    # Check agr list --json with --current-repo, --all, and every --limit (plus snapshot limit=0)
    checks = [
        ("--current-repo", _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")),
        ("--all", _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--all")),
        *_check_all_limits(monkeypatch, capsys, repo, cfg, router),
    ]
    for label, doc in checks:
        row = _route_row(doc, rid)
        assert (row["state"], row["run_state"], row["run_evidence"]) == ("working", "running", "deterministic"), label
        assert row["running_verified"] is True, label
        assert (row["agent_id"], row["subagent_id"]) == (agent_id, agent_id), label
        assert doc["running_verified_count"] == 1, label
        assert doc["running_reported_count"] == 0, label
        assert doc["unrouted_agents"] == [], label
        assert doc["waiting_unrouted_agents"] == [], label
        assert doc["state_counts"]["states"]["working"] == 1, label
        assert doc["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}, label

    # Check plain text agr list
    text_out = _run_cli_text(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert "unrouted agent:" not in text_out
    assert "running: 1 verified, 0 model-reported" in text_out

    # Check agr show --json
    shown = _run_cli_json(monkeypatch, capsys, repo, cfg, "show", rid, "--current-repo")
    assert (shown["state"], shown["run_state"], shown["run_evidence"]) == ("working", "running", "deterministic")
    assert (shown["agent_id"], shown["subagent_id"], shown["running_verified"]) == (agent_id, agent_id, True)

    # Check load_repository_routes and load_hook_routes
    full_agents: list[dict] = []
    full = {r["route_id"]: r for r in load_repository_routes(repo, sr, router.config.project_identity, agents_out=full_agents)}
    assert (full[rid]["state"], full[rid]["run_state"], full[rid]["run_evidence"], full[rid]["agent_id"]) == (
        "working", "running", "deterministic", agent_id
    )
    assert [a for a in full_agents if not a.get("route_id")] == []
    by_kw = {r["route_id"]: r for r in load_hook_routes(repo, sr, router.config.project_identity, open_only=False)}
    assert (by_kw[rid]["state"], by_kw[rid]["run_state"], by_kw[rid]["run_evidence"]) == (
        "working", "running", "deterministic"
    )
    [hk] = load_hook_routes(repo, sr, router.config.project_identity, open_only=False, route_ids=[rid])
    assert (hk["state"], hk["run_state"], hk["run_evidence"]) == ("working", "running", "deterministic")

    # Check TUI top line, states screen, and row count
    pytest.importorskip("textual")
    from textual.geometry import Region
    from textual.widgets import DataTable, OptionList, Static
    from agroute.tui import build_app

    def _drawn(widget) -> str:
        strips = widget.render_lines(Region(0, 0, widget.outer_size.width, widget.outer_size.height))
        return "\n".join("".join(segment.text for segment in strip) for strip in strips)

    async def check_tui():
        app = build_app(
            lambda: router.snapshot(all_repos=False, limit=0),
            history_factory=lambda: router.snapshot(all_repos=False, limit=None),
            refresh_interval=3600,
            probe_factory=None,
        )
        async with app.run_test(size=(160, 40)) as pilot:
            await settle(app, pilot)
            top_line = " ".join(str(app.query_one("#route-subject", Static).render()).split())
            assert "1 working · 0 waiting · 0 finished · 0 exited" in top_line
            table = app.query_one("#routes", DataTable)
            assert [str(r.key.value) for r in table.ordered_rows] == [rid]
            await pilot.press("S")
            await settle(app, pilot)
            options = app.screen.query_one(OptionList)
            assert options.get_option_at_index(options.get_option_index("planned:working")).prompt
            lines = [" ".join(line.split()) for line in _drawn(options).splitlines()]
            assert any(line.startswith("Working 1 ") for line in lines), lines
            assert not any(line.startswith("Unknown 1 ") for line in lines), lines
            return router.snapshot(all_repos=False, limit=0)["state_counts"]

    counts = asyncio.run(check_tui())
    assert counts["states"]["working"] == 1
    assert counts["outside_agr"] == {"working": 0, "waiting": 0}


@pytest.mark.parametrize("state_case,ended_reason,resumable,expected_state,expected_run_state", [
    ("waiting", "completed", True, "waiting", "waiting"),
    ("finished", "completed", False, "finished", "ended"),
    ("killed", "killed", False, "killed", "ended"),
    ("failed", "failed", False, "failed", "ended"),
])
def test_single_attach_follows_waiting_finished_killed_failed_at_all_limits(
    tmp_path, monkeypatch, capsys, state_case, ended_reason, resumable, expected_state, expected_run_state
):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    rid = _plan(router, "agy" if state_case == "waiting" else "claude", 1)
    host = "agy" if state_case == "waiting" else "claude"
    agent_id = f"agent-{state_case}"

    runtime_events: list[dict] = []

    class Tracker:
        def scan(self, owner_sessions):
            return [dict(e) for e in runtime_events]

    monkeypatch.setattr(type(adapters.get_adapter(host)), "native_agent_tracker", lambda self: Tracker(), raising=False)

    append_route_records(sr, [_attach(rid, agent_id)])
    if resumable:
        # Waiting comes from the runtime scan; also ensure a reopenable route-ended route reopens at limit=0.
        append_route_records(sr, [{"format": ROUTE_ENDED_FORMAT, "route_id": rid, "ended_at": T_START, "reason": "cli_exit"}])
        runtime_events.append(
            _agent_ev(host, agent_id, "ended", at=T_END, reason=ended_reason, source="state:conversation_summaries", resumable=True)
        )
    else:
        append_route_records(sr, [
            _agent_ev(host, agent_id, "started", at=T_START, source="hook:SubagentStart"),
            _agent_ev(host, agent_id, "ended", at=T_END, reason=ended_reason, source="hook:SubagentStop"),
        ])

    for label, doc in _check_all_limits(monkeypatch, capsys, repo, cfg, router):
        assert doc["running_verified_count"] == 0, label
        assert doc["running_reported_count"] == 0, label
        assert doc["unrouted_agents"] == [], label
        assert doc["waiting_unrouted_agents"] == [], label
        assert doc["state_counts"]["states"][expected_state] == 1, label
        assert doc["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}, label
        if label == "--all":
            row = _route_row(doc, rid)
            assert (row["state"], row["run_state"], row["run_evidence"]) == (expected_state, expected_run_state, "deterministic")
        if resumable:
            assert doc["waiting_count"] == 1, label
            row = _route_row(doc, rid)
            assert (row["state"], row["run_state"]) == ("waiting", "waiting"), label

    shown = _run_cli_json(monkeypatch, capsys, repo, cfg, "show", rid, "--current-repo")
    assert (shown["state"], shown["run_state"], shown["run_evidence"]) == (expected_state, expected_run_state, "deterministic")


def test_real_codex_spawn_agent_attach_and_tracker_without_token_in_rollout(tmp_path, monkeypatch, capsys):
    """Issue #396 exact reproduction: spawn_agent hook attaches subagent_id, CodexNativeTracker sees no token."""
    repo, cfg, router = _init_repo(tmp_path / "repo")
    codex_dir = tmp_path / "codex-state"
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex_dir))

    parent_id = "01a261aa-ec4a-7082-a793-000000000001"
    child_id = "01a26cec-077c-7051-a082-000000000099"
    rid = _plan(router, "codex", 1, session_id=parent_id)

    # spawn_agent hook runs and writes ONLY attach(subagent_id=child_id) (no agroute-agent-event-v1).
    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "thread_id": parent_id,
        "cwd": str(repo),
        "tool_name": "spawn_agent",
        "tool_input": {"message": f"work\n\nagroute-route: {rid}", "model": "gpt-6.2-sol"},
        "tool_response": {"agent_id": child_id},
    })))
    assert main(["hook", "post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"]) == 0
    capsys.readouterr()

    # Create real Codex SQLite state + history + rollout WITHOUT any route token + live held lock.
    sessions_dir = codex_dir / "sessions" / "2026" / "12" / "01"
    locks_dir = codex_dir / "thread-writer-locks"
    sessions_dir.mkdir(parents=True)
    locks_dir.mkdir(parents=True)
    rollout = sessions_dir / f"rollout-{child_id}.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": child_id}}) + "\n"
        + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "no token here"}}) + "\n",
        encoding="utf-8",
    )
    with closing(sqlite3.connect(codex_dir / "state_5.sqlite")) as db:
        db.executescript(STATE_SCHEMA)
        db.execute(
            "INSERT INTO threads VALUES (?, ?, 1796119200, 1796119200, ?, 'gpt-6.2-sol', 'high', 0, ?, NULL, NULL, NULL)",
            (child_id, str(rollout), json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent_id, "depth": 1}}}), str(repo)),
        )
        db.commit()
    with closing(sqlite3.connect(codex_dir / "thread_history_1.sqlite")) as db:
        db.executescript(HISTORY_SCHEMA)
        db.execute("INSERT INTO thread_turns VALUES (?, 'turn-1', 1, 'inProgress', 1796119201, NULL, NULL)", (child_id,))
        db.commit()

    lock_file = locks_dir / f"{child_id}.lock"
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        doc = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
        row = _route_row(doc, rid)
        assert (row["state"], row["run_state"], row["run_evidence"]) == ("working", "running", "deterministic")
        assert row["running_verified"] is True
        assert (row["agent_id"], row["subagent_id"]) == (child_id, child_id)
        assert doc["running_verified_count"] == 1
        assert doc["running_reported_count"] == 0
        assert doc["unrouted_agents"] == []
        assert doc["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---------------------------------------------------------------------------
# 2. Requirement 2: incremental reads & multi-repo deduplication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("append_last", ["attach", "started", "second_attach", "refused"])
def test_incremental_read_updates_consistently_in_any_append_order(tmp_path, monkeypatch, capsys, append_last):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    host = "agy" if append_last == "refused" else "claude"
    r1 = _plan(router, host, 1)
    r2 = _plan(router, host, 2)
    agent_id = "inc-agent-1"

    # Warm _Store first
    if append_last == "attach":
        append_route_records(sr, [_agent_ev(host, agent_id, "started", route_id=None)])
        warm = router.snapshot(all_repos=False, limit=0)
        assert len(warm["unrouted_agents"]) == 1
        assert _route_row(warm, r1)["state"] == "planned"
        append_route_records(sr, [_attach(r1, agent_id)])
        inc = router.snapshot(all_repos=False, limit=0)
        assert inc["unrouted_agents"] == []
        assert _route_row(inc, r1)["state"] == "working"
    elif append_last == "started":
        append_route_records(sr, [_attach(r1, agent_id)])
        warm = router.snapshot(all_repos=False, limit=0)
        assert _route_row(warm, r1)["state"] == "unknown"
        assert warm["running_reported_count"] == 1
        append_route_records(sr, [_agent_ev(host, agent_id, "started", route_id=None)])
        inc = router.snapshot(all_repos=False, limit=0)
        assert inc["unrouted_agents"] == []
        assert inc["running_reported_count"] == 0
        assert inc["running_verified_count"] == 1
        assert _route_row(inc, r1)["state"] == "working"
    elif append_last == "second_attach":
        append_route_records(sr, [_attach(r1, agent_id), _agent_ev(host, agent_id, "started", route_id=None)])
        warm = router.snapshot(all_repos=False, limit=0)
        assert _route_row(warm, r1)["state"] == "working"
        assert warm["unrouted_agents"] == []
        append_route_records(sr, [_attach(r2, agent_id)])
        inc = router.snapshot(all_repos=False, limit=0)
        assert _route_row(inc, r1)["state"] == "unknown"
        assert _route_row(inc, r2)["state"] == "unknown"
        assert [a["agent_id"] for a in inc["unrouted_agents"]] == [agent_id]
        assert inc["running_verified_count"] == 1
        assert inc["running_reported_count"] == 2
    else:  # refused
        # Use an Antigravity source rather than Claude's hook:SubagentStart (#264 migration coerces host to claude).
        append_route_records(sr, [
            _attach(r1, agent_id),
            _agent_ev(host, agent_id, "started", route_id=None, source="state:conversation_summaries"),
        ])
        warm = router.snapshot(all_repos=False, limit=0)
        assert _route_row(warm, r1)["state"] == "working"
        append_route_records(sr, [
            _agent_ev(
                host, agent_id, "started", route_id=None, at=T_NEW_START,
                source="hook:PostToolUse:invoke_subagent", route_refused=[r1],
            )
        ])
        inc = router.snapshot(all_repos=False, limit=0)
        assert _route_row(inc, r1)["state"] == "unknown"
        assert [a["agent_id"] for a in inc["unrouted_agents"]] == [agent_id]

    # Compare incremental snapshot against a cold fresh read.
    routes._STORES.clear()
    fresh = router.snapshot(all_repos=False, limit=0)
    assert inc["state_counts"] == fresh["state_counts"]
    assert inc["running_verified_count"] == fresh["running_verified_count"]
    assert inc["running_reported_count"] == fresh["running_reported_count"]
    assert [a["agent_id"] for a in inc["unrouted_agents"]] == [a["agent_id"] for a in fresh["unrouted_agents"]]


def test_agent_copied_to_second_repo_counts_once_in_list_all(tmp_path, monkeypatch, capsys):
    repo_a, cfg_a, router_a = _init_repo(tmp_path / "repo-a")
    repo_b, cfg_b, router_b = _init_repo(tmp_path / "repo-b")
    routes.register_repository(router_a.config)
    routes.register_repository(router_b.config)

    r_a = _plan(router_a, "claude", 1)
    _plan(router_b, "claude", 2)
    agent_id = "shared-across-repos"
    ev = _agent_ev("claude", agent_id, "started", route_id=None)
    append_route_records(router_a.config.state_root, [_attach(r_a, agent_id), ev])
    append_route_records(router_b.config.state_root, [ev])

    doc = _run_cli_json(monkeypatch, capsys, repo_a, cfg_a, "list", "--all")
    assert _route_row(doc, r_a)["state"] == "working"
    assert doc["running_verified_count"] == 1
    assert doc["unrouted_agents"] == []
    assert doc["state_counts"]["states"]["working"] == 1
    assert doc["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}


# ---------------------------------------------------------------------------
# 3. Requirement 3: four exclusions + same-route duplicate attach
# ---------------------------------------------------------------------------


def test_two_routes_linking_same_agent_do_not_move_agent(tmp_path, monkeypatch, capsys):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    r1 = _plan(router, "codex", 1)
    r2 = _plan(router, "codex", 2)
    agent_id = "dup-agent"

    # Both working and ended cases must leave the agent unmoved.
    append_route_records(sr, [
        _attach(r1, agent_id),
        _attach(r2, agent_id),
        _agent_ev("codex", agent_id, "started", route_id=None),
    ])

    for label, doc in _check_all_limits(monkeypatch, capsys, repo, cfg, router):
        if label != "--limit 1":
            assert _route_row(doc, r1)["state"] == "unknown", label
        assert _route_row(doc, r2)["state"] == "unknown", label
        assert doc["running_verified_count"] == 1, label
        assert doc["running_reported_count"] == 2, label
        assert [a["agent_id"] for a in doc["unrouted_agents"]] == [agent_id], label
        assert doc["state_counts"]["states"]["unknown"] == 2, label
        assert doc["state_counts"]["outside_agr"] == {"working": 1, "waiting": 0}, label

    assert _run_cli_json(monkeypatch, capsys, repo, cfg, "show", r1, "--current-repo")["state"] == "unknown"
    assert [r["state"] for r in load_hook_routes(repo, sr, router.config.project_identity, route_ids=[r1], open_only=False)] == ["unknown"]

    # If the agent ends (killed) while linked by two routes, neither route becomes killed.
    append_route_records(sr, [_agent_ev("codex", agent_id, "ended", at=T_END, reason="killed", route_id=None)])
    router.close_route(r1, status="done", now="2026-12-01T10:06:00Z")
    # Grade r1 clean: end_not_recorded must be True because two routes linked it.
    (repo / ".git" / "howhard" / "outcomes.jsonl").write_text(
        json.dumps({"id": "obs-1", "decision_id": f"{1:064x}", "outcome": "clean", "observed_at": "2026-12-01T10:06:00Z"}) + "\n",
        encoding="utf-8",
    )
    for label, doc in _check_all_limits(monkeypatch, capsys, repo, cfg, router):
        assert doc["state_counts"]["end_not_recorded"]["clean"] == 1, label
        assert doc["state_counts"]["states"]["killed"] == 0, label


def test_duplicate_attach_on_same_route_still_counts_as_one_route(tmp_path, monkeypatch, capsys):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    r1 = _plan(router, "codex", 1)
    agent_id = "same-route-twice"
    append_route_records(sr, [
        _attach(r1, agent_id, at=NOW),
        _attach(r1, agent_id, at=T_START),
        _agent_ev("codex", agent_id, "started", route_id=None),
    ])
    doc = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc, r1)["state"] == "working"
    assert doc["unrouted_agents"] == []


@pytest.mark.parametrize("with_second_route", [False, True])
def test_link_before_end_of_earlier_run_does_not_move_new_run(tmp_path, monkeypatch, capsys, with_second_route):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    r1 = _plan(router, "claude", 1)
    r2 = _plan(router, "claude", 2) if with_second_route else None
    agent_id = "restarted-agent"

    records = [
        _attach(r1, agent_id, at=NOW),
        _agent_ev("claude", agent_id, "started", at=T_START, route_id=None),
        _agent_ev("claude", agent_id, "ended", at=T_END, reason="completed", route_id=None),
        _agent_ev("claude", agent_id, "started", at=T_NEW_START, route_id=None),
    ]
    if r2 is not None:
        records.append(_attach(r2, agent_id, at=T_NEW_ATTACH))

    # Test both record orders
    for order in (records, list(reversed(records))):
        routes._STORES.clear()
        store_dir = tmp_path / ("store_fwd" if order is records else "store_rev")
        sub_repo, sub_cfg, sub_router = _init_repo(store_dir)
        sub_r1 = _plan(sub_router, "claude", 1)
        sub_r2 = _plan(sub_router, "claude", 2) if with_second_route else None
        remapped = []
        for rec in order:
            c = dict(rec)
            if c.get("route_id") == r1:
                c["route_id"] = sub_r1
            elif r2 is not None and c.get("route_id") == r2:
                c["route_id"] = sub_r2
            remapped.append(c)
        append_route_records(sub_router.config.state_root, remapped)

        for label, doc in _check_all_limits(monkeypatch, capsys, sub_repo, sub_cfg, sub_router):
            if with_second_route:
                if label != "--limit 1":
                    assert _route_row(doc, sub_r1)["state"] == "unknown", label
                assert _route_row(doc, sub_r2)["state"] == "working", label
                assert doc["unrouted_agents"] == [], label
                assert doc["state_counts"]["states"]["unknown"] == 1, label
                assert doc["state_counts"]["states"]["working"] == 1, label
                assert doc["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}, label
            else:
                assert _route_row(doc, sub_r1)["state"] == "unknown", label
                assert [a["agent_id"] for a in doc["unrouted_agents"]] == [agent_id], label
                assert doc["state_counts"]["outside_agr"] == {"working": 1, "waiting": 0}, label

        if not with_second_route:
            # Ending the new run as killed must not move sub_r1's end or satisfy end_not_recorded.
            append_route_records(sub_router.config.state_root, [
                _agent_ev("claude", agent_id, "ended", at=T_NEW_END, reason="killed", route_id=None),
            ])
            sub_router.close_route(sub_r1, status="done", now="2026-12-01T10:06:00Z")
            (sub_repo / ".git" / "howhard" / "outcomes.jsonl").write_text(
                json.dumps({"id": "obs-early", "decision_id": f"{1:064x}", "outcome": "clean", "observed_at": "2026-12-01T10:06:00Z"}) + "\n",
                encoding="utf-8",
            )
            routes._STORES.clear()
            for label, doc in _check_all_limits(monkeypatch, capsys, sub_repo, sub_cfg, sub_router):
                if label != "snapshot limit=0":
                    assert _route_row(doc, sub_r1)["state"] == "clean", label
                    assert _route_row(doc, sub_r1)["end_not_recorded"] is True, label
                assert doc["state_counts"]["end_not_recorded"]["clean"] == 1, label
                assert doc["state_counts"]["states"]["killed"] == 0, label


def test_link_of_another_host_with_same_id_does_not_move_agent(tmp_path, monkeypatch, capsys):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    r_codex = _plan(router, "codex", 1)
    same_id = "shared-id-across-hosts"

    append_route_records(sr, [
        _attach(r_codex, same_id),
        _agent_ev("claude", same_id, "started", route_id=None),
        _agent_ev("claude", same_id, "ended", at=T_END, reason="killed", route_id=None),
    ])
    # First check killed does not cross hosts; then add a live claude agent with same id.
    for label, doc in _check_all_limits(monkeypatch, capsys, repo, cfg, router):
        assert _route_row(doc, r_codex)["state"] == "unknown", label
        assert doc["state_counts"]["states"]["killed"] == 0, label

    append_route_records(sr, [_agent_ev("claude", same_id, "started", at=T_NEW_START, route_id=None)])
    doc = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc, r_codex)["state"] == "unknown"
    assert [a["agent_id"] for a in doc["unrouted_agents"]] == [same_id]
    assert doc["unrouted_agents"][0]["host"] == "claude"

    # A second route on claude uniquely links ("claude", same_id) without conflict from codex.
    r_claude = _plan(router, "claude", 2)
    append_route_records(sr, [_attach(r_claude, same_id, at=T_NEW_ATTACH)])
    doc2 = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc2, r_codex)["state"] == "unknown"
    assert _route_row(doc2, r_claude)["state"] == "working"
    assert doc2["unrouted_agents"] == []


def test_refused_route_attach_does_not_move_agent(tmp_path, monkeypatch, capsys):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    r_bad = _plan(router, "agy", 1)
    agent_id = "22222222-0000-4000-8000-000000000011"

    records = [
        _attach(r_bad, agent_id),
        _agent_ev("agy", agent_id, "started", route_id=None, source="hook:PostToolUse:invoke_subagent", route_refused=[r_bad]),
    ]
    append_route_records(sr, records)
    for label, doc in _check_all_limits(monkeypatch, capsys, repo, cfg, router):
        assert _route_row(doc, r_bad)["state"] == "unknown", label
        assert [a["agent_id"] for a in doc["unrouted_agents"]] == [agent_id], label
        assert doc["state_counts"]["outside_agr"] == {"working": 1, "waiting": 0}, label

    # An unrefused second route uniquely links the agent.
    r_good = _plan(router, "agy", 2)
    append_route_records(sr, [_attach(r_good, agent_id)])
    doc2 = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc2, r_bad)["state"] == "unknown"
    assert _route_row(doc2, r_good)["state"] == "working"
    assert doc2["unrouted_agents"] == []


# ---------------------------------------------------------------------------
# 4. Requirement 4: model-reported link without agent events stays reported/unknown
# ---------------------------------------------------------------------------


def test_model_only_attach_without_agent_events_stays_unknown_and_reported(tmp_path, monkeypatch, capsys):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    rid = _plan(router, "claude", 1)
    append_route_records(router.config.state_root, [_attach(rid, "model-only-1")])

    doc = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    row = _route_row(doc, rid)
    assert (row["state"], row["run_state"], row["run_evidence"], row["run_source"]) == (
        "unknown", "running", "model", "agr attach",
    )
    assert row["running_verified"] is False
    assert doc["running_verified_count"] == 0
    assert doc["running_reported_count"] == 1
    assert doc["unrouted_agents"] == []


def test_attach_without_timestamp_is_careful_after_earlier_run_end(tmp_path, monkeypatch, capsys):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    r1 = _plan(router, "claude", 1)
    r2 = _plan(router, "claude", 2)
    agent_id = "undated-attach-agent"

    # Without an earlier run end, an undated attach links.
    append_route_records(sr, [
        _attach(r1, agent_id, at=None),
        _agent_ev("claude", agent_id, "started", at=T_START, route_id=None),
    ])
    doc1 = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc1, r1)["state"] == "working"

    # Once a run ends and a later run starts, an undated attach is treated as older than that end.
    append_route_records(sr, [
        _agent_ev("claude", agent_id, "ended", at=T_END, reason="completed", route_id=None),
        _agent_ev("claude", agent_id, "started", at=T_NEW_START, route_id=None),
    ])
    doc2 = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc2, r1)["state"] == "unknown"
    assert [a["agent_id"] for a in doc2["unrouted_agents"]] == [agent_id]

    # A dated attach after T_END moves the new run to r2.
    append_route_records(sr, [_attach(r2, agent_id, at=T_NEW_ATTACH)])
    doc3 = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc3, r1)["state"] == "unknown"
    assert _route_row(doc3, r2)["state"] == "working"
    assert doc3["unrouted_agents"] == []


def test_subprocess_agr_list_and_show_with_attach_link(tmp_path):
    """Run real `agr` CLI subprocess in isolated git repo, temp HOME/XDG/SPOOL/CODEX/CLAUDE, clean PATH."""
    repo, cfg, router = _init_repo(tmp_path / "repo")
    rid = _plan(router, "codex", 1)
    append_route_records(router.config.state_root, [
        _attach(rid, "sub-proc-1"),
        _agent_ev("codex", "sub-proc-1", "started", route_id=None, source="state:codex-threads"),
    ])

    env = os.environ.copy()
    env["PATH"] = f"{Path(sys.executable).parent}:/usr/bin:/bin"
    env.pop("PYTHONPATH", None)
    agr_bin = Path(sys.executable).parent / "agr"
    proc_list = subprocess.run(
        [str(agr_bin), "list", "--current-repo", "--json", "--config", str(cfg), "--no-user-config"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_list.returncode == 0, proc_list.stderr
    doc = json.loads(proc_list.stdout)
    assert _route_row(doc, rid)["state"] == "working"
    assert doc["unrouted_agents"] == []
    assert doc["running_verified_count"] == 1

    proc_show = subprocess.run(
        [str(agr_bin), "show", rid, "--current-repo", "--json", "--config", str(cfg), "--no-user-config"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_show.returncode == 0, proc_show.stderr
    shown = json.loads(proc_show.stdout)
    assert (shown["state"], shown["run_state"], shown["running_verified"]) == ("working", "running", True)


def test_route_ended_stops_attach_linked_agent_before_end_and_codex_turn_seq(tmp_path, monkeypatch, capsys):
    repo, cfg, router = _init_repo(tmp_path / "repo")
    sr = router.config.state_root
    r1 = _plan(router, "codex", 1)
    r2 = _plan(router, "codex", 2)
    agent_id = "turn-seq-agent"

    # Case A: agent started before route-ended -> route ends and agent counts in no running number.
    append_route_records(sr, [
        _attach(r1, "stopped-agent", at=NOW),
        _agent_ev("codex", "stopped-agent", "started", at=T_START, route_id=None),
        {"format": ROUTE_ENDED_FORMAT, "route_id": r1, "ended_at": T_END, "reason": "agent_close"},
    ])
    doc_a = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    row_a = _route_row(doc_a, r1)
    assert (row_a["state"], row_a["run_state"], row_a["running_verified"]) == ("exited", "ended", False)
    assert doc_a["running_verified_count"] == 0
    assert doc_a["unrouted_agents"] == []

    # Case B: turn_seq=1 ended at T_END, turn_seq=2 started at T_END (same second) -> r2 attached at T_NEW_ATTACH links turn 2, r1's attach at NOW does not.
    r_old = _plan(router, "codex", 3)
    append_route_records(sr, [
        _attach(r_old, agent_id, at=NOW),
        _agent_ev("codex", agent_id, "ended", at=T_END, reason="completed", route_id=None, turn_seq=1),
        _agent_ev("codex", agent_id, "started", at=T_END, route_id=None, turn_seq=2),
        _attach(r2, agent_id, at=T_NEW_ATTACH),
    ])
    doc_b = _run_cli_json(monkeypatch, capsys, repo, cfg, "list", "--current-repo")
    assert _route_row(doc_b, r_old)["state"] == "unknown"
    assert _route_row(doc_b, r2)["state"] == "working"
    assert doc_b["unrouted_agents"] == []
