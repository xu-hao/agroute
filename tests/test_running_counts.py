"""Behavioral tests for separate verified and model-reported running counts (#196)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from agroute import Router
from agroute.cli import main
from agroute.route_store import append_route_records
from agroute.routes import ROUTE_ATTACH_FORMAT

NOW = "2026-11-30T10:01:00Z"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    for var in ("AGROUTE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    (repo / ".git" / "howhard").mkdir(parents=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    router = Router(cfg, project=repo, state_directory=repo / ".git" / "agroute", include_user_config=False)
    router.usage_set(
        "claude", session_used_pct=10.0, session_reset_at="2026-11-30T15:00:00Z",
        weekly_used_pct=10.0, weekly_reset_at="2026-12-06T00:00:00Z", now="2026-11-30T10:00:00Z",
    )
    counter = iter(range(1, 100))

    def plan(label):
        n = next(counter)
        return router.plan(
            "claude",
            {"decision_id": f"{n:x}" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
            prompt=label, now=f"2026-11-30T10:01:{n:02d}Z",
        )["route_id"]

    return router, cfg, plan


def _event(agent_id, event, *, route_id=None, source="hook:SubagentStart", host="claude"):
    return {
        "format": "agroute-agent-event-v1", "host": host, "agent_id": agent_id,
        "owner_session_id": "s1", "event": event,
        "reason": "completed" if event == "ended" else None,
        "source": source, "at": "2026-11-30T10:02:00Z", "route_id": route_id, "model": "opus",
    }


def _route(snapshot, rid):
    return next(r for r in snapshot["routes"] if r["route_id"] == rid)


def test_counts_separate_verified_agents_from_model_reported_routes(setup):
    router, _, plan = setup
    planned, linked_model, linked_hook, ended_hook = plan("a"), plan("b"), plan("c"), plan("d")
    root = router.config.state_root
    append_route_records(root, [
        {"format": ROUTE_ATTACH_FORMAT, "route_id": linked_model, "attached_at": NOW, "subagent_id": "model-1"},
        _event("ag-1", "started", route_id=linked_hook),
        _event("ag-2", "started"),  # not linked to any route
        _event("ag-3", "started", route_id=ended_hook),
        _event("ag-3", "ended", route_id=ended_hook),
        _event("ag-1", "started", route_id=linked_hook),  # idempotent repeat
    ])
    snap = router.snapshot(all_repos=False)
    assert snap["running_verified_count"] == 2  # ag-1 and unlinked ag-2
    assert [a["agent_id"] for a in snap["unrouted_agents"]] == ["ag-2"]
    running_rows = router.list_routes(all_repos=False, state="running")["routes"]
    assert {r["route_id"] for r in running_rows} == {linked_hook, linked_model}
    assert snap["running_reported_count"] == 1  # only the model-linked route
    assert snap["routed_count"] == 4  # existing meaning unchanged; events are not routes
    assert _route(snap, planned)["run_state"] == "planned"
    r = _route(snap, linked_model)
    assert (r["run_state"], r["run_evidence"]) == ("running", "model")
    r = _route(snap, linked_hook)
    assert (r["run_state"], r["run_evidence"], r["run_source"]) == ("running", "deterministic", "hook:SubagentStart")
    r = _route(snap, ended_hook)
    assert (r["run_state"], r["run_evidence"]) == ("ended", "deterministic")


def test_live_wrapped_worker_is_verified_and_exit_ends_it(setup, capsys):
    router, cfg, plan = setup
    rid = plan("wrapped")
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert main(["attach", rid, "--worker-pid", str(worker.pid), "--json",
                     "--config", str(cfg), "--no-user-config", "--state-dir", str(router.config.state_root)]) == 0
        capsys.readouterr()
        snap = router.snapshot(all_repos=False)
        assert snap["running_verified_count"] == 1
        assert snap["running_reported_count"] == 0
        r = _route(snap, rid)
        assert (r["run_state"], r["run_evidence"], r["run_source"]) == ("running", "deterministic", "process")
    finally:
        worker.kill()
        worker.wait()
    snap = router.snapshot(all_repos=False)
    assert snap["running_verified_count"] == 0
    assert _route(snap, rid)["run_state"] == "ended"


def test_list_text_and_json_show_counts_separately(setup, capsys):
    router, cfg, plan = setup
    linked_model, linked_hook = plan("model"), plan("hook")
    append_route_records(router.config.state_root, [
        {"format": ROUTE_ATTACH_FORMAT, "route_id": linked_model, "attached_at": NOW, "subagent_id": "m1"},
        _event("ag-1", "started", route_id=linked_hook),
    ])
    base = ["--config", str(cfg), "--no-user-config", "--current-repo", "--state-dir", str(router.config.state_root)]
    assert main(["list", "--json", *base]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert (doc["running_verified_count"], doc["running_reported_count"]) == (1, 1)
    assert main(["list", *base]) == 0
    out = capsys.readouterr().out
    assert "running: 1 verified, 1 model-reported" in out
    assert "unrouted agent" not in out
    hook_line = next(l for l in out.splitlines() if linked_hook in l)
    model_line = next(l for l in out.splitlines() if linked_model in l)
    assert " running " in hook_line and "running?" not in hook_line
    assert "running?" in model_line


def test_tracker_scan_events_count_without_hooks(setup, monkeypatch):
    router, _, plan = setup
    rid = plan("tracked")
    sessions = []

    class Tracker:
        def scan(self, owner_sessions):
            sessions.extend(owner_sessions)
            return [_event("scan-1", "started", route_id=rid, source="state:subagent-log")]

    from agroute import adapters
    monkeypatch.setattr(
        type(adapters.get_adapter("claude")), "native_agent_tracker", lambda self: Tracker(), raising=False
    )
    snap = router.snapshot(all_repos=False)
    assert snap["running_verified_count"] == 1
    assert _route(snap, rid)["run_source"] == "state:subagent-log"


def test_tui_status_line_separates_counts(setup):
    textual = pytest.importorskip("textual")
    import asyncio
    from agroute.tui import build_app
    from textual.widgets import Static

    router, _, plan = setup
    rid, rid2 = plan("x"), plan("y")
    append_route_records(router.config.state_root, [
        {"format": ROUTE_ATTACH_FORMAT, "route_id": rid, "attached_at": NOW, "subagent_id": "m1"},
        _event("ag-1", "started", route_id=rid2),
    ])

    async def run():
        app = build_app(lambda: router.snapshot(all_repos=False), refresh_interval=3600, probe_factory=None)
        async with app.run_test(size=(220, 40)) as pilot:
            await pilot.pause(0.3)
            return str(app.query_one("#route-subject", Static).render())

    text = asyncio.run(run())
    assert "2 routed · 1 running · 1 reported · 0 need outcome" in text


def test_list_text_names_unrouted_agents_without_routes(setup, capsys):
    router, cfg, _ = setup
    append_route_records(router.config.state_root, [_event("lone-1", "started")])
    assert main(["list", "--config", str(cfg), "--no-user-config", "--current-repo",
                 "--state-dir", str(router.config.state_root)]) == 0
    out = capsys.readouterr().out
    assert "unrouted agent: claude lone-1 running (verified via hook:SubagentStart)" in out
    assert "running: 1 verified, 0 model-reported" in out


def test_closed_route_with_linked_events_stays_deterministic(setup):
    router, _, plan = setup
    rid = plan("closed")
    append_route_records(router.config.state_root, [
        _event("ag-1", "started", route_id=rid),
        _event("ag-1", "ended", route_id=rid, source="hook:SubagentStop"),
    ])
    router.close_route(rid, status="done", now="2026-11-30T10:05:00Z")
    r = _route(router.snapshot(all_repos=False), rid)
    assert (r["run_state"], r["run_evidence"], r["run_source"]) == ("ended", "deterministic", "hook:SubagentStop")


def test_closed_route_with_still_running_agent_reports_running(setup):
    router, _, plan = setup
    rid = plan("closed-running")
    append_route_records(router.config.state_root, [_event("ag-1", "started", route_id=rid)])
    router.close_route(rid, status="done", now="2026-11-30T10:05:00Z")
    snap = router.snapshot(all_repos=False)
    assert snap["running_verified_count"] == 1
    assert _route(snap, rid)["run_state"] == "running"


def test_planned_route_reports_model_evidence(setup):
    router, _, plan = setup
    rid = plan("p")
    r = _route(router.snapshot(all_repos=False), rid)
    assert (r["run_state"], r["run_evidence"]) == ("planned", "model")


def test_ended_event_is_final_even_if_started_repeats_later(setup):
    router, _, plan = setup
    rid = plan("final")
    append_route_records(router.config.state_root, [
        _event("ag-1", "started", route_id=rid),
        _event("ag-1", "ended", route_id=rid),
        _event("ag-1", "started", route_id=rid),
    ])
    snap = router.snapshot(all_repos=False)
    assert snap["running_verified_count"] == 0
    assert _route(snap, rid)["run_state"] == "ended"


def test_wrapped_worker_with_ended_record_is_ended_even_if_process_alive(setup, capsys):
    from agroute.routes import ROUTE_ENDED_FORMAT
    router, cfg, plan = setup
    rid = plan("wrapped-ended")
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert main(["attach", rid, "--worker-pid", str(worker.pid), "--json", "--config", str(cfg),
                     "--no-user-config", "--state-dir", str(router.config.state_root)]) == 0
        capsys.readouterr()
        append_route_records(router.config.state_root, [{"format": ROUTE_ENDED_FORMAT, "route_id": rid}])
        snap = router.snapshot(all_repos=False)
        assert _route(snap, rid)["run_state"] == "ended"
        assert snap["running_verified_count"] == 0
    finally:
        worker.kill()
        worker.wait()


def test_route_detail_shows_run_state_evidence_and_source(setup):
    from agroute.tui import _detail_text
    router, _, plan = setup
    rid, rid2 = plan("a"), plan("b")
    append_route_records(router.config.state_root, [
        _event("ag-1", "started", route_id=rid, source="hook:SubagentStart"),
        {"format": ROUTE_ATTACH_FORMAT, "route_id": rid2, "attached_at": NOW, "subagent_id": "m1"},
    ])
    snap = router.snapshot(all_repos=False)
    assert "running: running · verified · via hook:SubagentStart" in _detail_text(_route(snap, rid))
    assert "running: running · model-reported · via agr attach" in _detail_text(_route(snap, rid2))


def test_unrouted_agents_are_deduplicated_across_repositories(setup, tmp_path):
    router, _, _ = setup
    other = tmp_path / "other"
    (other / ".git" / "howhard").mkdir(parents=True)
    cfg2 = other / "agroute.toml"
    cfg2.write_text((tmp_path / "repo" / "agroute.toml").read_text(), encoding="utf-8")
    router1 = Router(tmp_path / "repo" / "agroute.toml", project=tmp_path / "repo", include_user_config=False)
    router2 = Router(cfg2, project=other, include_user_config=False)
    router2.usage_set(
        "claude", session_used_pct=10.0, session_reset_at="2026-11-30T15:00:00Z",
        weekly_used_pct=10.0, weekly_reset_at="2026-12-06T00:00:00Z", now="2026-11-30T10:00:00Z",
    )
    for n, r in enumerate((router1, router2)):
        r.plan("claude", {"decision_id": f"{n + 14:x}" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
               prompt="x", now="2026-11-30T10:09:00Z")
        append_route_records(r.config.state_root, [_event("shared-1", "started")])
    snap = router1.snapshot(all_repos=True)
    assert len(snap["routes"]) == 2
    assert snap["running_verified_count"] == 1
    assert [a["agent_id"] for a in snap["unrouted_agents"]] == ["shared-1"]
