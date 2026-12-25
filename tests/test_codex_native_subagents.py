"""Behavioral tests for Codex native subagent classification and hook safety (#198)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import shutil
import sqlite3

import pytest

from agroute import Router, get_adapter
from agroute.adapters import CodexAdapter
from agroute.cli import main
from agroute.route_store import append_route_records, read_route_records
from agroute.routes import ROUTE_ATTACH_FORMAT


@pytest.fixture(autouse=True)
def _cleanup_created_test_trees(tmp_path):
    baseline = set(tmp_path.iterdir())
    yield
    for entry in list(tmp_path.iterdir()):
        if entry not in baseline:
            if entry.is_symlink() or entry.is_file():
                entry.unlink(missing_ok=True)
            elif entry.exists():
                shutil.rmtree(entry, ignore_errors=True)


def _isolate_homes(monkeypatch, tmp_path: Path) -> Path:
    fake_home = tmp_path / "home"
    codex_home = fake_home / ".codex"
    codex_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(fake_home / ".local" / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(fake_home / ".cache"))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    for var in (
        "AGROUTE_CODEX_STATE_DIR",
        "AGROUTE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_SESSION_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    return codex_home


def _seed_repo(root: Path, name: str = "repo") -> tuple[Path, Path, Path]:
    repo = root / name
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)
    state_dir = repo / ".git" / "agroute"
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.codex]\nplan = "plus-20"\n'
        "[agents.codex.credit]\nsession_5h_credit_usd = 10.0\nweekly_7d_credit_usd = 50.0\n"
        '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n',
        encoding="utf-8",
    )
    return repo, hh_dir, state_dir


def _seed_usage(router: Router, now: str = "2026-12-01T00:00:00Z") -> None:
    router.usage_set(
        "codex",
        session_used_pct=15.0,
        session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=20.0,
        weekly_reset_at="2026-12-07T00:00:00Z",
        now=now,
    )


def _seed_codex_fixture(codex_home: Path) -> None:
    """Populate synthetic Codex state_*.sqlite, rollouts, and writer locks under tmp_path."""
    rollouts = codex_home / "sessions" / "2026" / "12" / "01"
    rollouts.mkdir(parents=True)
    locks = codex_home / "thread-writer-locks"
    locks.mkdir(parents=True)

    parent_rp = rollouts / "rollout-parent-1.jsonl"
    parent_rp.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "parent-1"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}})
        + "\n",
        encoding="utf-8",
    )
    child_done_rp = rollouts / "rollout-child-done.jsonl"
    child_done_rp.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "child-done"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "c1"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "c1"}})
        + "\n",
        encoding="utf-8",
    )
    child_killed_rp = rollouts / "rollout-child-killed.jsonl"
    child_killed_rp.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "child-killed"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "c2"}})
        + "\n"
        + json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "turn_aborted", "turn_id": "c2", "reason": "interrupted"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    child_orphan_rp = rollouts / "rollout-child-orphan.jsonl"
    child_orphan_rp.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "child-orphan"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "c3"}})
        + "\n",
        encoding="utf-8",
    )

    for tid in ("parent-1", "child-done", "child-killed", "child-orphan"):
        (locks / f"{tid}.lock").write_text("", encoding="utf-8")

    con = sqlite3.connect(codex_home / "state_5.sqlite")
    con.executescript(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            rollout_path TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            source TEXT NOT NULL,
            model TEXT,
            reasoning_effort TEXT,
            archived INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE thread_spawn_edges (
            parent_thread_id TEXT NOT NULL,
            child_thread_id TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY (parent_thread_id, child_thread_id)
        );
        """
    )
    src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": "parent-1", "depth": 1}}})
    con.executemany(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("parent-1", str(parent_rp), 100, 200, "cli", "gpt-6.2-sol", "high", 0),
            ("child-done", str(child_done_rp), 101, 110, src, "gpt-6.2-sol", "high", 0),
            ("child-killed", str(child_killed_rp), 102, 112, src, "gpt-6.2-sol", "high", 0),
            ("child-orphan", str(child_orphan_rp), 103, 113, src, "gpt-6.2-sol", "high", 0),
        ],
    )
    con.executemany(
        "INSERT INTO thread_spawn_edges VALUES (?, ?, ?)",
        [
            ("parent-1", "child-done", "open"),
            ("parent-1", "child-killed", "open"),
            ("parent-1", "child-orphan", "open"),
        ],
    )
    con.commit()
    con.close()


def _run_hook(monkeypatch, capsys, argv: list[str], payload: object) -> tuple[int, dict]:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    rc = main(["hook", *argv])
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out) if out else {}


def test_codex_adapter_exposes_deterministic_native_tracker(tmp_path, monkeypatch, scoped_self_proc):
    codex_home = _isolate_homes(monkeypatch, tmp_path)
    _seed_codex_fixture(codex_home)
    repo, _, _ = _seed_repo(tmp_path)
    router = Router(repo / "agroute.toml", project=repo, include_user_config=False)
    _seed_usage(router)
    router.plan(
        "codex",
        {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="check",
        session_id="parent-1",
        now="2026-12-01T00:05:00Z",
    )

    adapter = get_adapter("codex")
    assert isinstance(adapter, CodexAdapter)
    tracker = adapter.native_agent_tracker(proc_root=scoped_self_proc)
    assert tracker is not None
    events = {ev["agent_id"]: ev for ev in tracker.scan(["parent-1"])}
    assert (events["child-done"]["event"], events["child-done"]["reason"]) == ("ended", "completed")
    assert (events["child-killed"]["event"], events["child-killed"]["reason"]) == ("ended", "killed")
    assert (events["child-orphan"]["event"], events["child-orphan"]["reason"]) == ("ended", "owner_gone")
    assert not any(
        rec.get("format") == "agroute-agent-event-v1" for rec in read_route_records(router.config.state_root)
    )


def test_codex_close_agent_ends_only_linked_route_ignoring_newest(tmp_path, monkeypatch, capsys):
    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    def plan(decision: str, when: str) -> str:
        return router.plan(
            "codex",
            {"decision_id": decision * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
            prompt="codex worker",
            session_id="thread-parent-1",
            now=when,
        )["route_id"]

    r1 = plan("1", "2026-12-01T00:01:00Z")
    r2 = plan("2", "2026-12-01T00:02:00Z")
    r3 = plan("3", "2026-12-01T00:03:00Z")

    # Shared hooks/hooks.json invokes `--host claude`; spawn_agent may put token in `prompt` or `message`.
    hook_args = ["post-tool", "--host", "claude", "--config", str(cfg), "--no-user-config"]
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-parent-1",
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"prompt": f"Inspect module\n\nagroute-route: {r1}", "model": "gpt-6.2-sol"},
            "tool_response": {"agent_id": "agent-uuid-1", "nickname": "hawk"},
        },
    ) == (0, {})
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "thread_id": "thread-parent-1",
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"message": f"Audit diffs\n\nagroute-route: {r2}", "model": "gpt-6.2-sol"},
            "tool_response": json.dumps({"agent_id": "agent-uuid-2", "nickname": "owl"}),
        },
    ) == (0, {})

    assert router.show_route(r1, all_repos=False)["subagent_id"] == "agent-uuid-1"
    assert router.show_route(r2, all_repos=False)["subagent_id"] == "agent-uuid-2"
    assert router.show_route(r3, all_repos=False)["subagent_id"] is None
    assert not any(
        rec.get("format") == "agroute-agent-event-v1" for rec in read_route_records(router.config.state_root)
    )

    # Closing agent-uuid-1 must end ONLY r1 (even though r2 and r3 are newer).
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-parent-1",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": "agent-uuid-1"},
            "tool_response": {"status": "completed"},
        },
    ) == (0, {})

    assert router.show_route(r1, all_repos=False)["route_status"] == "done"
    assert router.show_route(r2, all_repos=False)["route_status"] == "routed"
    assert router.show_route(r3, all_repos=False)["route_status"] == "routed"

    # Closing an unknown ID when only r2 (linked to agent-uuid-2) would otherwise exist vs unlinked r3:
    # first close r3 directly via single-unlinked-candidate fallback, then verify unknown id NEVER ends r2.
    assert _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
        {
            "thread_id": "thread-parent-1",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": "agent-unlinked-only"},
        },
    ) == (0, {})
    assert router.show_route(r3, all_repos=False)["route_status"] == "done"
    assert router.show_route(r2, all_repos=False)["route_status"] == "routed"

    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-parent-1",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": "agent-wrong-id"},
        },
    ) == (0, {})
    assert router.show_route(r2, all_repos=False)["route_status"] == "routed"


def test_codex_close_agent_without_link_never_picks_newest_on_ambiguity(tmp_path, monkeypatch, capsys):
    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r_old = router.plan(
        "codex",
        {"decision_id": "4" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="first",
        session_id="thread-ambig",
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r_new = router.plan(
        "codex",
        {"decision_id": "5" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="second",
        session_id="thread-ambig",
        now="2026-12-01T00:02:00Z",
    )["route_id"]

    hook_args = ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"]
    for tool_input in ({"id": "agent-missing-link"}, {}):
        assert _run_hook(
            monkeypatch,
            capsys,
            hook_args,
            {
                "thread_id": "thread-ambig",
                "cwd": str(repo),
                "tool_name": "close_agent",
                "tool_input": tool_input,
            },
        ) == (0, {})

    assert router.show_route(r_old, all_repos=False)["route_status"] == "routed"
    assert router.show_route(r_new, all_repos=False)["route_status"] == "routed"
    assert not any(
        rec.get("reason") == "agent_close" for rec in read_route_records(router.config.state_root)
    )

    # Link the older route explicitly via agent attachment; closing its agent ID ends ONLY r_old,
    # then a single unlinked route r_new remains and can be ended without a link.
    append_route_records(
        router.config.state_root,
        [
            {
                "format": ROUTE_ATTACH_FORMAT,
                "route_id": r_old,
                "attached_at": "2026-12-01T00:02:30Z",
                "subagent_id": "agent-old-linked",
            }
        ],
    )
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "thread_id": "thread-ambig",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": "agent-old-linked"},
        },
    ) == (0, {})
    assert router.show_route(r_old, all_repos=False)["route_status"] == "done"
    assert router.show_route(r_new, all_repos=False)["route_status"] == "routed"

    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "thread_id": "thread-ambig",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {},
        },
    ) == (0, {})
    assert router.show_route(r_new, all_repos=False)["route_status"] == "done"


def test_codex_spawn_agent_rejects_ambiguous_or_bad_tokens_and_supports_v2_task_name(
    tmp_path, monkeypatch, capsys
):
    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r1 = router.plan(
        "codex",
        {"decision_id": "6" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="worker 1",
        session_id="thread-tok",
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r2 = router.plan(
        "codex",
        {"decision_id": "7" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="worker 2",
        session_id="thread-tok",
        now="2026-12-01T00:02:00Z",
    )["route_id"]
    hook_args = ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"]

    # Contradictory tokens and unknown tokens link nothing; ambiguous unlinked call links nothing.
    for msg in (
        f"do task\n\nagroute-route: {r1}\nagroute-route: {r2}",
        "do task\n\nagroute-route: route-deadbeefcafe",
        "do task without token",
    ):
        assert _run_hook(
            monkeypatch,
            capsys,
            hook_args,
            {
                "thread_id": "thread-tok",
                "cwd": str(repo),
                "tool_name": "spawn_agent",
                "tool_input": {"message": msg, "model": "gpt-6.2-sol"},
                "tool_response": {"agent_id": "ignored-id"},
            },
        ) == (0, {})

    assert router.show_route(r1, all_repos=False)["subagent_id"] is None
    assert router.show_route(r2, all_repos=False)["subagent_id"] is None

    # Tool errors must also be ignored.
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "thread_id": "thread-tok",
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "isError": True,
            "tool_input": {"prompt": f"agroute-route: {r1}"},
            "tool_response": {"agent_id": "should-not-attach"},
        },
    ) == (0, {})
    assert router.show_route(r1, all_repos=False)["subagent_id"] is None

    # Close r2 cleanly so only r1 remains open; then v2 task_name output links uniquely and close_agent(target=...) ends it.
    router.close_route(r2, status="cancelled", now="2026-12-01T00:02:30Z")
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-tok",
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"message": "run test suite", "task_name": "runner"},
            "tool_response": {"task_name": "/root/runner"},
        },
    ) == (0, {})
    assert router.show_route(r1, all_repos=False)["subagent_id"] == "/root/runner"

    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-tok",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"target": "/root/runner"},
        },
    ) == (0, {})
    assert router.show_route(r1, all_repos=False)["route_status"] == "done"


def test_codex_close_agent_does_not_fallback_when_closed_id_linked_to_ended_route(
    tmp_path, monkeypatch, capsys
):
    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    def plan(decision: str, when: str) -> str:
        return router.plan(
            "codex",
            {"decision_id": decision * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
            prompt="codex worker",
            session_id="thread-ended-guard",
            now=when,
        )["route_id"]

    hook_args = ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"]

    # 1. r_done is linked via spawn_agent to agent-ended-1 and ended once via close_agent.
    r_done = plan("a", "2026-12-01T00:01:00Z")
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-ended-guard",
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"message": f"task 1\n\nagroute-route: {r_done}"},
            "tool_response": {"agent_id": "agent-ended-1"},
        },
    ) == (0, {})
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-ended-guard",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": "agent-ended-1"},
        },
    ) == (0, {})
    assert router.show_route(r_done, all_repos=False)["route_status"] == "done"

    # 2. r_cancelled is linked to agent-cancelled-3 and explicitly closed as cancelled.
    r_cancelled = plan("b", "2026-12-01T00:02:00Z")
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-ended-guard",
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"message": f"task 2\n\nagroute-route: {r_cancelled}"},
            "tool_response": {"agent_id": "agent-cancelled-3"},
        },
    ) == (0, {})
    router.close_route(r_cancelled, status="cancelled", now="2026-12-01T00:02:30Z")
    assert router.show_route(r_cancelled, all_repos=False)["route_status"] == "cancelled"

    # 3. r_unrelated is planned and open with no linked subagent_id.
    r_unrelated = plan("c", "2026-12-01T00:03:00Z")
    assert router.show_route(r_unrelated, all_repos=False)["subagent_id"] is None
    before_count = len(read_route_records(router.config.state_root))

    # Closing agent-ended-1 (done) or agent-cancelled-3 (cancelled) must NOT fall back to r_unrelated.
    for stale_id in ("agent-ended-1", "agent-cancelled-3"):
        assert _run_hook(
            monkeypatch,
            capsys,
            hook_args,
            {
                "session_id": "thread-ended-guard",
                "cwd": str(repo),
                "tool_name": "close_agent",
                "tool_input": {"id": stale_id},
            },
        ) == (0, {})

    assert router.show_route(r_unrelated, all_repos=False)["route_status"] == "routed"
    assert router.show_route(r_cancelled, all_repos=False)["route_status"] == "cancelled"
    assert len(read_route_records(router.config.state_root)) == before_count

    # Closing an unlinked agent id still falls back cleanly to the single unlinked open candidate.
    assert _run_hook(
        monkeypatch,
        capsys,
        hook_args,
        {
            "session_id": "thread-ended-guard",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": "agent-unlinked-fresh"},
        },
    ) == (0, {})
    assert router.show_route(r_unrelated, all_repos=False)["route_status"] == "done"


def test_codex_close_one_agent_keeps_second_agent_working(tmp_path, monkeypatch, capsys):
    """Closing one Codex agent of a route records that agent's end and leaves siblings working (#374)."""
    from agroute.hooks import run_hook
    from agroute.liveness import discover_owner_process
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r1 = router.plan(
        "codex",
        {"decision_id": "d" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="two codex agents",
        session_id="thread-two",
        now="2026-12-01T00:01:00Z",
    )["route_id"]

    u1 = "00000000-0000-4000-8000-000000000001"
    u2 = "00000000-0000-4000-8000-000000000002"
    hook_args = ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"]
    for aid in (u1, u2):
        assert _run_hook(
            monkeypatch,
            capsys,
            hook_args,
            {
                "thread_id": "thread-two",
                "cwd": str(repo),
                "tool_name": "spawn_agent",
                "tool_input": {"message": f"work {aid}\n\nagroute-route: {r1}", "model": "gpt-6.2-sol"},
                "tool_response": {"agent_id": aid},
            },
        ) == (0, {})

    owner_proc = discover_owner_process()
    append_route_records(
        router.config.state_root,
        [
            {
                **agent_event(
                    agent_id=aid,
                    owner_session_id="thread-two",
                    event="started",
                    source="hook:PostToolUse:spawn_agent",
                    at=at,
                    route_id=r1,
                ),
                **({"owner_process": owner_proc} if owner_proc else {}),
            }
            for aid, at in ((u1, "2026-12-01T00:01:10Z"), (u2, "2026-12-01T00:01:11Z"))
        ],
    )

    def snapshot(extra: list[str] | None = None) -> tuple[dict, dict]:
        assert main(["list", "--json", *(extra or []), "--config", str(cfg), "--no-user-config"]) == 0
        snap = json.loads(capsys.readouterr().out)
        row = next(r for r in snap["routes"] if r["route_id"] == r1)
        return snap, row

    def close_at(aid: str, when: str) -> None:
        assert run_hook(
            router.config,
            "post-tool",
            json.dumps({
                "thread_id": "thread-two",
                "cwd": str(repo),
                "tool_name": "close_agent",
                "tool_input": {"id": aid},
            }),
            host="codex",
            now=when,
        ) == {}

    # Close the latest attached agent (u2); u1 must keep working.
    close_at(u2, "2026-12-01T00:02:00Z")
    for extra in ([], ["--all"], ["--limit", "1"]):
        snap, row = snapshot(extra)
        assert row["route_status"] == "routed"
        assert row["state"] == "working"
        assert row["run_state"] == "running"
        assert row["running_verified"] is True
        assert snap["running_verified_count"] == 1
        assert snap["unrouted_agents"] == []
        assert snap["state_counts"]["states"]["working"] == 1
        assert snap["state_counts"]["states"]["exited"] == 0

    # Close the remaining agent (u1); the route must now end.
    close_at(u1, "2026-12-01T00:03:00Z")
    for extra in ([], ["--all"], ["--limit", "1"]):
        snap, row = snapshot(extra)
        assert row["route_status"] == "done"
        assert row["state"] == "exited"
        assert row["run_state"] == "ended"
        assert row["running_verified"] is False
        assert snap["running_verified_count"] == 0
        assert snap["unrouted_agents"] == []
        assert snap["state_counts"]["states"]["working"] == 0
        assert snap["state_counts"]["states"]["exited"] == 1

    # Resuming u1 after close makes the route work again, and closing it ends it again.
    append_route_records(
        router.config.state_root,
        [
            {
                **agent_event(
                    agent_id=u1,
                    owner_session_id="thread-two",
                    event="started",
                    source="hook:PostToolUse:send_input",
                    at="2026-12-01T00:04:00Z",
                    route_id=r1,
                ),
                **({"owner_process": owner_proc} if owner_proc else {}),
            }
        ],
    )
    snap, row = snapshot()
    assert row["route_status"] == "routed"
    assert row["state"] == "working"
    assert row["run_state"] == "running"
    assert snap["running_verified_count"] == 1

    close_at(u1, "2026-12-01T00:05:00Z")
    snap, row = snapshot()
    assert row["route_status"] == "done"
    assert row["state"] == "exited"
    assert row["run_state"] == "ended"
    assert snap["running_verified_count"] == 0


@pytest.mark.parametrize("kind", ["path", "task_name"])
def test_codex_close_agent_by_path_or_task_name_ends_route_with_thread_id(
    tmp_path, monkeypatch, capsys, kind
):
    """Closing by agent path or task name must not strand a route whose started event uses its thread id."""
    from agroute.hooks import run_hook
    from agroute.liveness import discover_owner_process
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r1 = router.plan(
        "codex",
        {"decision_id": ("e" if kind == "path" else "f") * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="single codex agent",
        session_id="thread-alias",
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    hex12 = r1.removeprefix("route-")
    target = f"/root/worker_{hex12}" if kind == "path" else "/root/runner"

    if kind == "task_name":
        assert _run_hook(
            monkeypatch,
            capsys,
            ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
            {
                "thread_id": "thread-alias",
                "cwd": str(repo),
                "tool_name": "spawn_agent",
                "tool_input": {"message": f"run\n\nagroute-route: {r1}", "task_name": "runner"},
                "tool_response": {"task_name": target},
            },
        ) == (0, {})

    owner_proc = discover_owner_process()
    append_route_records(
        router.config.state_root,
        [
            {
                **agent_event(
                    agent_id="00000000-0000-4000-8000-000000000010",
                    owner_session_id="thread-alias",
                    event="started",
                    source="hook:PostToolUse:spawn_agent",
                    at="2026-12-01T00:01:10Z",
                    route_id=r1,
                ),
                **({"owner_process": owner_proc} if owner_proc else {}),
            }
        ],
    )

    assert run_hook(
        router.config,
        "post-tool",
        json.dumps({
            "thread_id": "thread-alias",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"target": target},
        }),
        host="codex",
        now="2026-12-01T00:02:00Z",
    ) == {}

    for extra in ([], ["--all"], ["--limit", "1"]):
        assert main(["list", "--json", *extra, "--config", str(cfg), "--no-user-config"]) == 0
        snap = json.loads(capsys.readouterr().out)
        row = next(r for r in snap["routes"] if r["route_id"] == r1)
        assert row["route_status"] == "done"
        assert row["state"] == "exited"
        assert row["run_state"] == "ended"
        assert row["running_verified"] is False
        assert snap["running_verified_count"] == 0
        assert snap["state_counts"]["states"]["working"] == 0
        assert snap["state_counts"]["states"]["exited"] == 1

    assert not any(
        rec.get("format") == "agroute-agent-event-v1"
        and rec.get("event") == "ended"
        and rec.get("agent_id") == target
        for rec in read_route_records(router.config.state_root)
    )


def test_codex_close_agent_queries_store_once_for_many_routes(tmp_path, monkeypatch):
    """Closing a Codex agent opens the route store a constant number of times even with 300 routes."""
    import agroute.hooks as hooks_mod
    import agroute.route_store as route_store_mod
    from agroute.native_codex import agent_event
    from agroute.routes import ROUTE_CLOSE_FORMAT

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    target_uuid = "00000000-0000-4000-8000-000000000300"
    # Seed 299 closed routes and 1 open route linked to target_uuid.
    bulk: list[dict] = []
    for idx in range(300):
        rid = f"route-{idx:012x}"
        bulk.append({
            "format": "agroute-route-v1",
            "route_id": rid,
            "created_at": "2026-12-01T00:01:00Z",
            "host_agent": "codex",
            "target_agent": "codex",
            "execution_mode": "native",
            "model": "gpt-6.2-sol",
            "qualified_model": "codex/gpt-6.2-sol",
            "effort": "high",
            "invocation": {"tool_name": "spawn_agent", "parameters": {}},
            "owner_session": {"host": "codex", "session_id": "thread-many"},
            "repository": str(repo),
            "repository_id": router.config.project_identity or repo.name,
        })
        if idx < 299:
            bulk.append({
                "format": ROUTE_CLOSE_FORMAT,
                "route_id": rid,
                "closed_at": "2026-12-01T00:02:00Z",
                "close_status": "done",
            })
        else:
            bulk.append(agent_event(
                agent_id=target_uuid,
                owner_session_id="thread-many",
                event="started",
                source="hook:PostToolUse:spawn_agent",
                at="2026-12-01T00:01:10Z",
                route_id=rid,
            ))
    append_route_records(router.config.state_root, bulk)

    real_connect = route_store_mod._connect
    calls = 0

    def counting_connect(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(route_store_mod, "_connect", counting_connect)
    assert hooks_mod.run_hook(
        router.config,
        "post-tool",
        json.dumps({
            "thread_id": "thread-many",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": target_uuid},
        }),
        host="codex",
        now="2026-12-01T00:03:00Z",
    ) == {}
    assert calls < 10, f"expected constant store connections, got {calls} for 300 routes"
    assert router.show_route("route-00000000012b", all_repos=False)["route_status"] == "done"


def test_codex_close_attach_only_agent_keeps_working_sibling_and_protects_other_route(
    tmp_path, monkeypatch, capsys
):
    """Covers review cases 1.10a, 1.10d, and 1.11 with UUIDs."""
    from agroute.hooks import run_hook
    from agroute.liveness import discover_owner_process
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r1 = router.plan(
        "codex",
        {"decision_id": "1" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="primary route",
        session_id="thread-attach",
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r2 = router.plan(
        "codex",
        {"decision_id": "2" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="unrelated unlinked route",
        session_id="thread-attach",
        now="2026-12-01T00:01:05Z",
    )["route_id"]

    u_work = "00000000-0000-4000-8000-000000000101"
    u_att1 = "00000000-0000-4000-8000-000000000102"
    u_att2 = "00000000-0000-4000-8000-000000000103"
    owner_proc = discover_owner_process()
    append_route_records(
        router.config.state_root,
        [
            {
                **agent_event(
                    agent_id=u_work,
                    owner_session_id="thread-attach",
                    event="started",
                    source="hook:PostToolUse:spawn_agent",
                    at="2026-12-01T00:01:10Z",
                    route_id=r1,
                ),
                **({"owner_process": owner_proc} if owner_proc else {}),
            }
        ],
    )
    hook_args = ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"]
    for aid in (u_att1, u_att2):
        assert _run_hook(
            monkeypatch,
            capsys,
            hook_args,
            {
                "thread_id": "thread-attach",
                "cwd": str(repo),
                "tool_name": "spawn_agent",
                "tool_input": {"message": f"work\n\nagroute-route: {r1}"},
                "tool_response": {"agent_id": aid},
            },
        ) == (0, {})

    # 1.10d / 1.11: closing the FIRST attach link (u_att1, overwritten in subagent_by_route by u_att2)
    # must match r1 (never r2) and keep u_work working (1.10a).
    assert run_hook(
        router.config,
        "post-tool",
        json.dumps({
            "thread_id": "thread-attach",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": u_att1},
        }),
        host="codex",
        now="2026-12-01T00:02:00Z",
    ) == {}
    for extra in ([], ["--all"], ["--limit", "1"]):
        assert main(["list", "--json", *extra, "--config", str(cfg), "--no-user-config"]) == 0
        snap = json.loads(capsys.readouterr().out)
        by_id = {r["route_id"]: r for r in snap["routes"]}
        if r1 in by_id:
            assert by_id[r1]["route_status"] == "routed"
            assert by_id[r1]["state"] == "working"
            assert by_id[r1]["run_state"] == "running"
        if r2 in by_id:
            assert by_id[r2]["route_status"] == "routed"
            assert by_id[r2]["state"] == "planned"
        assert snap["state_counts"]["states"]["working"] == 1
        assert snap["state_counts"]["states"]["planned"] == 1
        assert snap["running_verified_count"] == 1


def test_codex_close_agent_by_agent_event_without_attach(tmp_path, monkeypatch, capsys):
    """Closing a UUID known only from a stored agent event matches its route and leaves unrelated routes open."""
    from agroute.hooks import run_hook
    from agroute.liveness import discover_owner_process
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r1 = router.plan(
        "codex",
        {"decision_id": "3" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="event only route",
        session_id="thread-ev",
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r2 = router.plan(
        "codex",
        {"decision_id": "4" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="unrelated unlinked route",
        session_id="thread-ev",
        now="2026-12-01T00:01:05Z",
    )["route_id"]
    u1 = "00000000-0000-4000-8000-000000000201"
    owner_proc = discover_owner_process()
    append_route_records(
        router.config.state_root,
        [
            {
                **agent_event(
                    agent_id=u1,
                    owner_session_id="thread-ev",
                    event="started",
                    source="hook:PostToolUse:spawn_agent",
                    at="2026-12-01T00:01:10Z",
                    route_id=r1,
                ),
                **({"owner_process": owner_proc} if owner_proc else {}),
            }
        ],
    )
    assert run_hook(
        router.config,
        "post-tool",
        json.dumps({
            "thread_id": "thread-ev",
            "cwd": str(repo),
            "tool_name": "close_agent",
            "tool_input": {"id": u1},
        }),
        host="codex",
        now="2026-12-01T00:02:00Z",
    ) == {}
    assert router.show_route(r1, all_repos=False)["route_status"] == "done"
    assert router.show_route(r2, all_repos=False)["route_status"] == "routed"


def test_codex_close_task_name_launch_by_uuid_ends_single_agent_route(tmp_path, monkeypatch, capsys):
    """A single-agent task_name launch whose rollout links the UUID ends when close_agent names the UUID (no token)."""
    import fcntl
    from agroute.hooks import run_hook

    codex_home = _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    parent_id = "00000000-0000-4000-8000-000000000300"
    u1 = "00000000-0000-4000-8000-000000000301"
    r1 = router.plan(
        "codex",
        {"decision_id": "5" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="task_name route",
        session_id=parent_id,
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    assert _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
        {
            "thread_id": parent_id,
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"message": f"run\n\nagroute-route: {r1}", "task_name": "runner_2"},
            "tool_response": {"task_name": "/root/runner_2"},
        },
    ) == (0, {})

    rollouts = codex_home / "sessions" / "2026" / "12" / "01"
    rollouts.mkdir(parents=True)
    locks = codex_home / "thread-writer-locks"
    locks.mkdir(parents=True)
    prp = rollouts / f"rollout-{parent_id}.jsonl"
    prp.write_text(json.dumps({"type": "session_meta", "payload": {"id": parent_id}}) + "\n", encoding="utf-8")
    crp = rollouts / f"rollout-{u1}.jsonl"
    crp.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": u1}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "timestamp": "2026-12-01T00:01:10Z"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": f"agroute-route: {r1}"}}) + "\n",
        encoding="utf-8",
    )
    con = sqlite3.connect(codex_home / "state_5.sqlite")
    con.executescript(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, source TEXT NOT NULL, model TEXT, reasoning_effort TEXT, archived INTEGER NOT NULL DEFAULT 0);"
        "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY (parent_thread_id, child_thread_id));"
    )
    src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent_id, "depth": 1}}})
    con.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        (parent_id, str(prp), 1796083270, 1796083270, "cli", "gpt-6.2-sol", "high", 0),
        (u1, str(crp), 1796083271, 1796083271, src, "gpt-6.2-sol", "high", 0),
    ])
    con.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, ?)", (parent_id, u1, "open"))
    con.commit()
    con.close()

    held_locks = []
    try:
        for tid in (parent_id, u1):
            fh = open(locks / f"{tid}.lock", "w", encoding="utf-8")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            held_locks.append(fh)

        assert run_hook(
            router.config,
            "post-tool",
            json.dumps({
                "thread_id": parent_id,
                "cwd": str(repo),
                "tool_name": "close_agent",
                "tool_input": {"id": u1},
            }),
            host="codex",
            now="2026-12-01T00:02:00Z",
        ) == {}
        for extra in ([], ["--all"], ["--limit", "1"]):
            assert main(["list", "--json", *extra, "--config", str(cfg), "--no-user-config"]) == 0
            snap = json.loads(capsys.readouterr().out)
            row = next(r for r in snap["routes"] if r["route_id"] == r1)
            assert (row["route_status"], row["state"], row["run_state"], row["running_verified"]) == (
                "done", "exited", "ended", False,
            )
            assert "agent_ids" not in row
            assert snap["running_verified_count"] == 0
        assert "agent_ids" not in router.show_route(r1, all_repos=False)
    finally:
        for fh in held_locks:
            fh.close()


@pytest.mark.parametrize("case", ["1.9_two_runtime_only", "1.10c_attach_with_runtime"])
def test_codex_close_runtime_only_siblings_and_attach_with_runtime_sibling(
    tmp_path, monkeypatch, capsys, case
):
    """Closing one Codex UUID keeps a live runtime-scanned sibling working (review cases 1.9 and 1.10c)."""
    import fcntl
    from agroute.hooks import run_hook

    codex_home = _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    parent_id = "00000000-0000-4000-8000-000000000900"
    u1 = "00000000-0000-4000-8000-000000000901"
    u2 = "00000000-0000-4000-8000-000000000902"
    r1 = router.plan(
        "codex",
        {"decision_id": ("6" if case.startswith("1.9") else "7") * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="runtime siblings",
        session_id=parent_id,
        now="2026-12-01T00:01:00Z",
    )["route_id"]

    rollouts = codex_home / "sessions" / "2026" / "12" / "01"
    rollouts.mkdir(parents=True)
    locks = codex_home / "thread-writer-locks"
    locks.mkdir(parents=True)

    def write_rollout(tid: str, *, route_token: str | None = None) -> Path:
        rp = rollouts / f"rollout-{tid}.jsonl"
        lines = [
            json.dumps({"type": "session_meta", "payload": {"id": tid}}),
            json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "timestamp": "2026-12-01T00:01:10Z"}}),
        ]
        if route_token:
            lines.append(
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": f"agroute-route: {route_token}"}})
            )
        rp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return rp

    parent_rp = write_rollout(parent_id)
    u1_rp = write_rollout(u1, route_token=r1)
    u2_rp = write_rollout(u2, route_token=r1)

    con = sqlite3.connect(codex_home / "state_5.sqlite")
    con.executescript(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            rollout_path TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            source TEXT NOT NULL,
            model TEXT,
            reasoning_effort TEXT,
            archived INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE thread_spawn_edges (
            parent_thread_id TEXT NOT NULL,
            child_thread_id TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY (parent_thread_id, child_thread_id)
        );
        """
    )
    src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent_id, "depth": 1}}})
    con.executemany(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (parent_id, str(parent_rp), 1796083270, 1796083270, "cli", "gpt-6.2-sol", "high", 0),
            (u1, str(u1_rp), 1796083271, 1796083271, src, "gpt-6.2-sol", "high", 0),
            (u2, str(u2_rp), 1796083272, 1796083272, src, "gpt-6.2-sol", "high", 0),
        ],
    )
    con.executemany(
        "INSERT INTO thread_spawn_edges VALUES (?, ?, ?)",
        [(parent_id, u1, "open"), (parent_id, u2, "open")],
    )
    con.commit()
    con.close()

    held_locks = []
    try:
        for tid in (parent_id, u1, u2):
            fh = open(locks / f"{tid}.lock", "w", encoding="utf-8")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            held_locks.append(fh)

        if case == "1.10c_attach_with_runtime":
            assert _run_hook(
                monkeypatch,
                capsys,
                ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
                {
                    "thread_id": parent_id,
                    "cwd": str(repo),
                    "tool_name": "spawn_agent",
                    "tool_input": {"message": f"work\n\nagroute-route: {r1}"},
                    "tool_response": {"agent_id": u1},
                },
            ) == (0, {})

        assert run_hook(
            router.config,
            "post-tool",
            json.dumps({
                "thread_id": parent_id,
                "cwd": str(repo),
                "tool_name": "close_agent",
                "tool_input": {"id": u1},
            }),
            host="codex",
            now="2026-12-01T00:05:00Z",
        ) == {}

        for extra in ([], ["--all"], ["--limit", "1"]):
            assert main(["list", "--json", *extra, "--config", str(cfg), "--no-user-config"]) == 0
            snap = json.loads(capsys.readouterr().out)
            row = next(r for r in snap["routes"] if r["route_id"] == r1)
            assert row["route_status"] == "routed"
            assert row["state"] == "working"
            assert row["run_state"] == "running"
            assert row["running_verified"] is True
            assert snap["state_counts"]["states"]["working"] == 1
    finally:
        for fh in held_locks:
            fh.close()


def test_codex_close_rollout_linked_agent_never_ends_unlinked_route(
    tmp_path, monkeypatch, capsys
):
    """Closing a rollout-linked agent (with r_un open) in either order never ends r_un."""
    import fcntl
    from agroute.hooks import run_hook

    codex_home = _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    parent_id = "00000000-0000-4000-8000-000000000800"
    u1 = "00000000-0000-4000-8000-000000000801"
    u2 = "00000000-0000-4000-8000-000000000802"
    r1 = router.plan(
        "codex",
        {"decision_id": "8" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="multi rollout route",
        session_id=parent_id,
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r_un = router.plan(
        "codex",
        {"decision_id": "9" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="unlinked open route",
        session_id=parent_id,
        now="2026-12-01T00:01:05Z",
    )["route_id"]

    # Attach u1 only (u2 is linked ONLY by its rollout).
    assert _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
        {
            "thread_id": parent_id,
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"message": f"work\n\nagroute-route: {r1}"},
            "tool_response": {"agent_id": u1},
        },
    ) == (0, {})

    rollouts = codex_home / "sessions" / "2026" / "12" / "01"
    rollouts.mkdir(parents=True)
    locks = codex_home / "thread-writer-locks"
    locks.mkdir(parents=True)
    prp = rollouts / f"rollout-{parent_id}.jsonl"
    prp.write_text(json.dumps({"type": "session_meta", "payload": {"id": parent_id}}) + "\n", encoding="utf-8")
    rps = {}
    for tid in (u1, u2):
        rp = rollouts / f"rollout-{tid}.jsonl"
        rp.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": tid}}) + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "timestamp": "2026-12-01T00:01:10Z"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": f"agroute-route: {r1}"}}) + "\n",
            encoding="utf-8",
        )
        rps[tid] = rp
    con = sqlite3.connect(codex_home / "state_5.sqlite")
    con.executescript(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, source TEXT NOT NULL, model TEXT, reasoning_effort TEXT, archived INTEGER NOT NULL DEFAULT 0);"
        "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY (parent_thread_id, child_thread_id));"
    )
    src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent_id, "depth": 1}}})
    con.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        (parent_id, str(prp), 1796083270, 1796083270, "cli", "gpt-6.2-sol", "high", 0),
        (u1, str(rps[u1]), 1796083271, 1796083271, src, "gpt-6.2-sol", "high", 0),
        (u2, str(rps[u2]), 1796083272, 1796083272, src, "gpt-6.2-sol", "high", 0),
    ])
    con.executemany("INSERT INTO thread_spawn_edges VALUES (?, ?, ?)", [(parent_id, u1, "open"), (parent_id, u2, "open")])
    con.commit()
    con.close()

    held = []
    try:
        for tid in (parent_id, u1, u2):
            fh = open(locks / f"{tid}.lock", "w", encoding="utf-8")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(fh)

        # Close rollout-only u2 first: must hit r1, keep u1 working, and leave r_un untouched.
        assert run_hook(
            router.config, "post-tool",
            json.dumps({"thread_id": parent_id, "cwd": str(repo), "tool_name": "close_agent", "tool_input": {"id": u2}}),
            host="codex", now="2026-12-01T00:05:00Z",
        ) == {}
        assert router.show_route(r_un, all_repos=False)["route_status"] == "routed"
        assert router.show_route(r1, all_repos=False)["state"] == "working"

        # Close u1 next: r1 ends, r_un is still untouched.
        assert run_hook(
            router.config, "post-tool",
            json.dumps({"thread_id": parent_id, "cwd": str(repo), "tool_name": "close_agent", "tool_input": {"id": u1}}),
            host="codex", now="2026-12-01T00:06:00Z",
        ) == {}
        assert router.show_route(r_un, all_repos=False)["route_status"] == "routed"
        assert router.show_route(r1, all_repos=False)["route_status"] == "done"
    finally:
        for fh in held:
            fh.close()


def test_codex_close_two_rollout_only_agents_with_r_un_and_token_event(tmp_path, monkeypatch, capsys):
    """Two rollout-only agents with r_un open, plus token-matched close_agent records the UUID event."""
    import fcntl
    from agroute.hooks import run_hook

    codex_home = _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    parent_id = "00000000-0000-4000-8000-000000000700"
    u1 = "00000000-0000-4000-8000-000000000701"
    u2 = "00000000-0000-4000-8000-000000000702"
    r1 = router.plan(
        "codex",
        {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="two rollout only",
        session_id=parent_id,
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r_un = router.plan(
        "codex",
        {"decision_id": "b" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="unlinked open",
        session_id=parent_id,
        now="2026-12-01T00:01:05Z",
    )["route_id"]

    rollouts = codex_home / "sessions" / "2026" / "12" / "01"
    rollouts.mkdir(parents=True)
    locks = codex_home / "thread-writer-locks"
    locks.mkdir(parents=True)
    prp = rollouts / f"rollout-{parent_id}.jsonl"
    prp.write_text(json.dumps({"type": "session_meta", "payload": {"id": parent_id}}) + "\n", encoding="utf-8")
    rps = {}
    for tid in (u1, u2):
        rp = rollouts / f"rollout-{tid}.jsonl"
        rp.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": tid}}) + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "timestamp": "2026-12-01T00:01:10Z"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": f"agroute-route: {r1}"}}) + "\n",
            encoding="utf-8",
        )
        rps[tid] = rp
    con = sqlite3.connect(codex_home / "state_5.sqlite")
    con.executescript(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, source TEXT NOT NULL, model TEXT, reasoning_effort TEXT, archived INTEGER NOT NULL DEFAULT 0);"
        "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY (parent_thread_id, child_thread_id));"
    )
    src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent_id, "depth": 1}}})
    con.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        (parent_id, str(prp), 1796083270, 1796083270, "cli", "gpt-6.2-sol", "high", 0),
        (u1, str(rps[u1]), 1796083271, 1796083271, src, "gpt-6.2-sol", "high", 0),
        (u2, str(rps[u2]), 1796083272, 1796083272, src, "gpt-6.2-sol", "high", 0),
    ])
    con.executemany("INSERT INTO thread_spawn_edges VALUES (?, ?, ?)", [(parent_id, u1, "open"), (parent_id, u2, "open")])
    con.commit()
    con.close()

    held = []
    try:
        for tid in (parent_id, u1, u2):
            fh = open(locks / f"{tid}.lock", "w", encoding="utf-8")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(fh)

        # Close u1 while r_un is open: must hit r1, keep u2 working, leave r_un open.
        assert run_hook(
            router.config, "post-tool",
            json.dumps({"thread_id": parent_id, "cwd": str(repo), "tool_name": "close_agent", "tool_input": {"id": u1}}),
            host="codex", now="2026-12-01T00:05:00Z",
        ) == {}
        assert router.show_route(r_un, all_repos=False)["route_status"] == "routed"
        assert router.show_route(r1, all_repos=False)["state"] == "working"

        # Close u2 with an explicit route token: must record the ended event for u2 on r1.
        assert run_hook(
            router.config, "post-tool",
            json.dumps({"thread_id": parent_id, "cwd": str(repo), "tool_name": "close_agent",
                        "tool_input": {"id": u2, "message": f"agroute-route: {r1}"}}),
            host="codex", now="2026-12-01T00:06:00Z",
        ) == {}
        assert router.show_route(r1, all_repos=False)["route_status"] == "done"
        assert router.show_route(r_un, all_repos=False)["route_status"] == "routed"
        assert any(
            rec.get("format") == "agroute-agent-event-v1"
            and rec.get("event") == "ended"
            and rec.get("agent_id") == u2
            and rec.get("route_id") == r1
            for rec in read_route_records(router.config.state_root)
        )
    finally:
        for fh in held:
            fh.close()


def test_codex_close_earlier_of_two_stored_events_and_closed_route_protects_r_un(tmp_path, monkeypatch):
    """Earlier of two stored agent events matches its route; ended agent of closed route leaves r_un open."""
    from agroute.hooks import run_hook
    from agroute.liveness import discover_owner_process
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r1 = router.plan(
        "codex",
        {"decision_id": "c" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="two stored events",
        session_id="thread-store",
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r_closed = router.plan(
        "codex",
        {"decision_id": "d" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="closed route",
        session_id="thread-store",
        now="2026-12-01T00:01:02Z",
    )["route_id"]
    r_un = router.plan(
        "codex",
        {"decision_id": "e" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="unlinked open",
        session_id="thread-store",
        now="2026-12-01T00:01:05Z",
    )["route_id"]

    u1 = "00000000-0000-4000-8000-000000000501"
    u2 = "00000000-0000-4000-8000-000000000502"
    u_closed = "00000000-0000-4000-8000-000000000503"
    owner_proc = discover_owner_process()
    append_route_records(
        router.config.state_root,
        [
            {**agent_event(agent_id=aid, owner_session_id="thread-store", event="started",
                            source="hook:PostToolUse:spawn_agent", at=at, route_id=rid),
             **({"owner_process": owner_proc} if owner_proc else {})}
            for aid, at, rid in (
                (u1, "2026-12-01T00:01:10Z", r1),
                (u2, "2026-12-01T00:01:11Z", r1),
                (u_closed, "2026-12-01T00:01:12Z", r_closed),
            )
        ],
    )
    router.close_route(r_closed, status="done", now="2026-12-01T00:01:30Z")

    # Closing u_closed (already closed route) must leave r_un open.
    assert run_hook(
        router.config, "post-tool",
        json.dumps({"thread_id": "thread-store", "cwd": str(repo), "tool_name": "close_agent", "tool_input": {"id": u_closed}}),
        host="codex", now="2026-12-01T00:02:00Z",
    ) == {}
    assert router.show_route(r_un, all_repos=False)["route_status"] == "routed"

    # Closing u1 (earlier of two stored agent events, no attach records) must keep u2 working and r_un open.
    assert run_hook(
        router.config, "post-tool",
        json.dumps({"thread_id": "thread-store", "cwd": str(repo), "tool_name": "close_agent", "tool_input": {"id": u1}}),
        host="codex", now="2026-12-01T00:03:00Z",
    ) == {}
    assert router.show_route(r1, all_repos=False)["state"] == "working"
    assert router.show_route(r_un, all_repos=False)["route_status"] == "routed"


@pytest.mark.parametrize("link_kind", ["attach", "rollout"])
def test_codex_close_agent_of_other_session_leaves_both_routes_unchanged(
    tmp_path, monkeypatch, capsys, link_kind
):
    """Session s1 closing an agent belonging to s2's route changes nothing and keeps running_verified_count."""
    import fcntl
    from agroute.hooks import run_hook
    from agroute.liveness import discover_owner_process
    from agroute.native_codex import agent_event
    from agroute.routes import load_route_detail

    codex_home = _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    s1 = "00000000-0000-4000-8000-000000001001"
    s2 = "00000000-0000-4000-8000-000000001002"
    u_s2 = "00000000-0000-4000-8000-000000001003"
    r_s2 = router.plan(
        "codex",
        {"decision_id": ("1" if link_kind == "attach" else "2") * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="s2 route",
        session_id=s2,
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    r_s1 = router.plan(
        "codex",
        {"decision_id": ("3" if link_kind == "attach" else "4") * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="s1 unlinked open route",
        session_id=s1,
        now="2026-12-01T00:01:05Z",
    )["route_id"]

    held = []
    try:
        if link_kind == "attach":
            assert _run_hook(
                monkeypatch,
                capsys,
                ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
                {
                    "thread_id": s2,
                    "cwd": str(repo),
                    "tool_name": "spawn_agent",
                    "tool_input": {"message": f"work\n\nagroute-route: {r_s2}"},
                    "tool_response": {"agent_id": u_s2},
                },
            ) == (0, {})
            owner_proc = discover_owner_process()
            append_route_records(
                router.config.state_root,
                [
                    {
                        **agent_event(
                            agent_id=u_s2,
                            owner_session_id=s2,
                            event="started",
                            source="hook:PostToolUse:spawn_agent",
                            at="2026-12-01T00:01:10Z",
                            route_id=r_s2,
                        ),
                        **({"owner_process": owner_proc} if owner_proc else {}),
                    }
                ],
            )
        else:
            rollouts = codex_home / "sessions" / "2026" / "12" / "01"
            rollouts.mkdir(parents=True)
            locks = codex_home / "thread-writer-locks"
            locks.mkdir(parents=True)
            prp = rollouts / f"rollout-{s2}.jsonl"
            prp.write_text(json.dumps({"type": "session_meta", "payload": {"id": s2}}) + "\n", encoding="utf-8")
            crp = rollouts / f"rollout-{u_s2}.jsonl"
            crp.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": u_s2}}) + "\n"
                + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "timestamp": "2026-12-01T00:01:10Z"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": f"agroute-route: {r_s2}"}}) + "\n",
                encoding="utf-8",
            )
            con = sqlite3.connect(codex_home / "state_5.sqlite")
            con.executescript(
                "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, source TEXT NOT NULL, model TEXT, reasoning_effort TEXT, archived INTEGER NOT NULL DEFAULT 0);"
                "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY (parent_thread_id, child_thread_id));"
            )
            src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": s2, "depth": 1}}})
            con.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
                (s2, str(prp), 1796083270, 1796083270, "cli", "gpt-6.2-sol", "high", 0),
                (u_s2, str(crp), 1796083271, 1796083271, src, "gpt-6.2-sol", "high", 0),
            ])
            con.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, ?)", (s2, u_s2, "open"))
            con.commit()
            con.close()
            for tid in (s2, u_s2):
                fh = open(locks / f"{tid}.lock", "w", encoding="utf-8")
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(fh)

        before = len(read_route_records(router.config.state_root))
        assert run_hook(
            router.config,
            "post-tool",
            json.dumps({
                "thread_id": s1,
                "cwd": str(repo),
                "tool_name": "close_agent",
                "tool_input": {"id": u_s2},
            }),
            host="codex",
            now="2026-12-01T00:05:00Z",
        ) == {}
        assert len(read_route_records(router.config.state_root)) == before
        assert main(["list", "--json", "--all", "--config", str(cfg), "--no-user-config"]) == 0
        snap = json.loads(capsys.readouterr().out)
        by_id = {r["route_id"]: r for r in snap["routes"]}
        assert (by_id[r_s2]["route_status"], by_id[r_s2]["state"], by_id[r_s2]["run_state"]) == (
            "routed", "working", "running",
        )
        assert (by_id[r_s1]["route_status"], by_id[r_s1]["state"]) == ("routed", "planned")
        assert snap["running_verified_count"] == 1
        assert "agent_ids" not in load_route_detail(by_id[r_s2])
    finally:
        for fh in held:
            fh.close()


def test_codex_close_stored_hit_skips_scan_and_scan_uses_present_status(tmp_path, monkeypatch, capsys):
    """A stored-link hit skips the scan pass; a scan pass uses the refreshed open_routes status."""
    import agroute.hooks as hooks_mod
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    sid = "00000000-0000-4000-8000-000000001100"
    u_stored = "00000000-0000-4000-8000-000000001101"
    u_scan = "00000000-0000-4000-8000-000000001102"
    r1 = router.plan(
        "codex",
        {"decision_id": "5" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="stored hit route",
        session_id=sid,
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    append_route_records(
        router.config.state_root,
        [agent_event(agent_id=u_stored, owner_session_id=sid, event="started",
                     source="hook:PostToolUse:spawn_agent", at="2026-12-01T00:01:10Z", route_id=r1)],
    )

    seen_skip: list[bool] = []
    real_open = hooks_mod._codex_open_spawn_routes

    def spy_open(config, payload, *, open_only=True, skip_trackers_unless_ended=True):
        seen_skip.append(skip_trackers_unless_ended)
        return real_open(config, payload, open_only=open_only, skip_trackers_unless_ended=skip_trackers_unless_ended)

    monkeypatch.setattr(hooks_mod, "_codex_open_spawn_routes", spy_open)
    assert hooks_mod.run_hook(
        router.config, "post-tool",
        json.dumps({"thread_id": sid, "cwd": str(repo), "tool_name": "close_agent", "tool_input": {"id": u_stored}}),
        host="codex", now="2026-12-01T00:02:00Z",
    ) == {}
    assert seen_skip == [True]

    # When a route is open on the first pass and closed by the scan pass, the scan pass must not end it.
    r2 = router.plan(
        "codex",
        {"decision_id": "6" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="scan status route",
        session_id=sid,
        now="2026-12-01T00:03:00Z",
    )["route_id"]
    seen_skip.clear()

    def flip_open(config, payload, *, open_only=True, skip_trackers_unless_ended=True):
        seen_skip.append(skip_trackers_unless_ended)
        items = real_open(config, payload, open_only=open_only, skip_trackers_unless_ended=skip_trackers_unless_ended)
        if not skip_trackers_unless_ended:
            return [(cr, sr, {**r, "route_status": "done"} if r["route_id"] == r2 else r) for cr, sr, r in items]
        return items

    monkeypatch.setattr(hooks_mod, "_codex_open_spawn_routes", flip_open)
    before = len(read_route_records(router.config.state_root))
    assert hooks_mod.run_hook(
        router.config, "post-tool",
        json.dumps({"thread_id": sid, "cwd": str(repo), "tool_name": "close_agent", "tool_input": {"id": u_scan}}),
        host="codex", now="2026-12-01T00:04:00Z",
    ) == {}
    assert seen_skip == [True, False]
    assert len(read_route_records(router.config.state_root)) == before


def test_codex_hooks_manifest_covers_spawn_and_close_agent():
    hooks_json = json.loads(
        (Path(__file__).resolve().parents[1] / "hooks" / "hooks.json").read_text(encoding="utf-8")
    )
    post_matchers = [entry["matcher"] for entry in hooks_json["hooks"]["PostToolUse"]]
    for tool in ("Bash", "Agent", "spawn_agent", "close_agent"):
        assert any(re.fullmatch(matcher, tool) for matcher in post_matchers), (
            f"hooks/hooks.json PostToolUse must match {tool}"
        )


def test_a_close_that_names_only_the_path_leaves_no_agent_counted_as_running(tmp_path, monkeypatch, capsys):
    """`close_agent` by agent path ends the route and names no agent. The agent's earlier start, with a live
    owner process, must not keep the ended route proven to run (#353).
    """
    import subprocess
    import sys

    from agroute.liveness import capture_process_identity
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)
    route = router.plan(
        "codex",
        {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="codex worker", session_id="thread-parent", now="2026-12-01T00:01:00Z",
    )["route_id"]
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        append_route_records(router.config.state_root, [{
            **agent_event(agent_id="thread-child", owner_session_id="thread-parent", event="started",
                          source="hook:PostToolUse:spawn_agent", at="2026-12-01T00:01:10Z", route_id=route),
            "owner_process": capture_process_identity(owner.pid),
        }])
        assert _run_hook(
            monkeypatch, capsys, ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
            {"session_id": "thread-parent", "cwd": str(repo), "tool_name": "close_agent",
             "tool_input": {"target": f"/root/worker_{route.removeprefix('route-')}"}},
        ) == (0, {})

        def listed(*args: str) -> dict:
            assert main(["list", "--json", *args, "--current-repo", "--config", str(cfg), "--no-user-config"]) == 0
            return json.loads(capsys.readouterr().out)

        for doc in (listed(), router.snapshot(all_repos=False, limit=0)):  # and a bounded read
            assert (doc["state_counts"]["states"]["working"], doc["running_verified_count"]) == (0, 0)
        [row] = listed("--all")["routes"]
        assert (row["route_status"], row["state"], row["run_state"], row["running_verified"]) == (
            "done", "exited", "ended", False,
        )
    finally:
        owner.kill()
        owner.wait()


def test_codex_close_agent_same_name_or_id_on_foreign_unowned_route_changes_nothing(
    tmp_path, monkeypatch, capsys
):
    from agroute.liveness import discover_owner_process
    from agroute.native_codex import agent_event

    _isolate_homes(monkeypatch, tmp_path)
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    r_foreign = router.plan(
        "codex",
        {"decision_id": "b" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="foreign unowned codex worker",
        session_id=None,
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    u_foreign = "00000000-0000-4000-8000-000000000099"
    shared_target = "/root/shared_runner"
    hook_args = ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"]
    assert _run_hook(
        monkeypatch, capsys, hook_args,
        {
            "thread_id": "thread-foreign",
            "cwd": str(repo),
            "tool_name": "spawn_agent",
            "tool_input": {"message": f"run\n\nagroute-route: {r_foreign}", "task_name": "shared_runner"},
            "tool_response": {"task_name": shared_target},
        },
    ) == (0, {})
    owner_proc = discover_owner_process()
    append_route_records(
        router.config.state_root,
        [{
            **agent_event(
                agent_id=u_foreign,
                owner_session_id="thread-foreign",
                event="started",
                source="hook:PostToolUse:spawn_agent",
                at="2026-12-01T00:01:10Z",
                route_id=r_foreign,
            ),
            **({"owner_process": owner_proc} if owner_proc else {}),
        }],
    )

    for close_input in ({"target": shared_target}, {"id": u_foreign}):
        assert _run_hook(
            monkeypatch, capsys, hook_args,
            {"thread_id": "thread-own", "cwd": str(repo), "tool_name": "close_agent", "tool_input": close_input},
        ) == (0, {})

    assert main(["list", "--json", "--config", str(cfg), "--no-user-config"]) == 0
    snap = json.loads(capsys.readouterr().out)
    [row] = snap["routes"]
    assert (row["route_id"], row["route_status"], row["state"], snap["running_verified_count"]) == (
        r_foreign, "routed", "working", 1,
    )
