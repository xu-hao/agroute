"""Behavioral tests for separate verified and model-reported running counts (#196)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from agroute import Router
from agroute.cli import main
from agroute.route_store import append_route_records
from agroute.routes import ROUTE_ATTACH_FORMAT
from tui_helpers import settle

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


def _event(agent_id, event, *, route_id=None, source="hook:SubagentStart", host="claude", at="2026-11-30T10:02:00Z"):
    return {
        "format": "agroute-agent-event-v1", "host": host, "agent_id": agent_id,
        "owner_session_id": "s1", "event": event,
        "reason": "completed" if event == "ended" else None,
        "source": source, "at": at, "route_id": route_id, "model": "opus",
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


async def _wait_for_tui_snapshot(app, pilot):
    from textual.widgets import Static

    for _ in range(100):
        if "loading" not in str(app.query_one("#route-subject", Static).render()):
            return
        await pilot.pause(0.1)
    pytest.fail("TUI snapshot did not finish loading")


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
            await _wait_for_tui_snapshot(app, pilot)
            return str(app.query_one("#route-subject", Static).render())

    text = asyncio.run(run())
    # A launch that only the model reported is not counted as working.
    assert "1 working · 0 waiting · 0 finished · 0 exited · 1 unknown" in text


def test_list_text_names_unrouted_agents_without_routes(setup, capsys):
    router, cfg, _ = setup
    append_route_records(router.config.state_root, [_event("lone-1", "started")])
    assert main(["list", "--config", str(cfg), "--no-user-config", "--current-repo",
                 "--state-dir", str(router.config.state_root)]) == 0
    out = capsys.readouterr().out
    assert "outside agr: 1 working · 0 waiting (agr list --json names them)" in out
    assert "unrouted agent:" not in out
    assert "lone-1" not in out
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


def _state_after(router, plan, events):
    rid = plan("ordering")
    append_route_records(router.config.state_root, [dict(e, route_id=rid) for e in events])
    snap = router.snapshot(all_repos=False)
    return snap, _route(snap, rid)


def test_later_started_after_ended_means_the_agent_resumed(setup):
    router, _, plan = setup
    snap, r = _state_after(router, plan, [
        _event("ag-1", "started", at="2026-11-30T10:02:00Z"),
        _event("ag-1", "ended", at="2026-11-30T10:03:00Z"),
        _event("ag-1", "started", at="2026-11-30T10:04:00Z", source="state:swarm"),
    ])
    assert (r["run_state"], r["run_source"]) == ("running", "state:swarm")
    assert snap["running_verified_count"] == 1


def test_older_or_duplicate_started_does_not_revive_an_ended_agent(setup):
    router, _, plan = setup
    snap, r = _state_after(router, plan, [
        _event("ag-1", "ended", at="2026-11-30T10:03:00Z"),
        _event("ag-1", "started", at="2026-11-30T10:02:00Z"),
        _event("ag-1", "started", at="2026-11-30T10:02:00Z"),
    ])
    assert r["run_state"] == "ended"
    assert snap["running_verified_count"] == 0


def test_equal_at_tie_resolves_to_ended_in_either_order(setup):
    router, _, plan = setup
    for n, order in enumerate((("started", "ended"), ("ended", "started"))):
        snap, r = _state_after(router, plan, [_event(f"tie-{n}", e) for e in order])
        assert r["run_state"] == "ended", order
        assert snap["running_verified_count"] == 0


def test_wrapped_worker_with_ended_record_runs_until_its_process_is_gone(setup, capsys):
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
        assert _route(snap, rid)["run_state"] == "running"  # a process that runs, whatever was recorded (#353)
        assert snap["running_verified_count"] == 1
        worker.kill()
        worker.wait()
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
    assert "run state: running · verified · via hook:SubagentStart" in _detail_text(_route(snap, rid))
    assert "run state: running · model-reported · via agr attach" in _detail_text(_route(snap, rid2))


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
    assert {r["repository_id"] for r in snap["unrouted_agents"][0]["repositories"]} == {
        router1.config.project_identity, router2.config.project_identity,
    }

    pytest.importorskip("textual")
    import asyncio
    from agroute.tui import build_app
    from textual.widgets import DataTable, Input

    async def check_scope():
        app = build_app(lambda: snap, refresh_interval=3600)
        async with app.run_test(size=(110, 28)) as pilot:
            await settle(app, pilot)
            table = app.query_one("#routes", DataTable)
            await pilot.press("s")
            await pilot.pause()
            app.screen.query_one("#filter-query", Input).value = "Started outside agr"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert table.row_count == 1
            for label in ("other ·", "repo ·"):
                await pilot.press("p")
                await pilot.pause()
                app.screen.query_one("#filter-query", Input).value = label
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                assert table.row_count == 1

    asyncio.run(check_scope())


def test_mounted_tui_route_detail_shows_running_line_unclipped(setup):
    pytest.importorskip("textual")
    import asyncio
    from agroute.tui import build_app
    from textual.widgets import Static

    router, _, plan = setup
    rid = plan("visible")
    append_route_records(router.config.state_root, [
        _event("ag-1", "started", route_id=rid, source="hook:SubagentStart"),
    ])

    async def run():
        app = build_app(lambda: router.snapshot(all_repos=False), refresh_interval=3600, probe_factory=None)
        async with app.run_test(size=(220, 60)) as pilot:
            await _wait_for_tui_snapshot(app, pilot)
            detail = app.query_one("#route-detail", Static)
            content = str(detail.render())
            return content, detail.region.height

    content, height = asyncio.run(run())
    assert "run state: running · verified · via hook:SubagentStart" in content
    assert height >= len(content.splitlines())


def test_modal_detail_includes_run_fields(setup):
    from agroute.tui import _modal_detail
    router, _, plan = setup
    rid = plan("modal")
    append_route_records(router.config.state_root, [_event("ag-1", "started", route_id=rid)])
    text = _modal_detail(_route(router.snapshot(all_repos=False), rid))
    assert "Run state: running" in text
    assert "Run evidence: deterministic" in text
    assert "Run source: hook:SubagentStart" in text


def test_direct_howhard_receipt_rows_carry_unknown_run_defaults(setup):
    from conftest import write_howhard_payload_decision
    router, _, _ = setup
    hh_dir = router.config.capture_root / ".git" / "howhard"
    write_howhard_payload_decision(
        hh_dir, "7" * 64,
        {"decision_id": "7" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"},
         "context": {"task_text": "direct receipt"}},
        created_at="2026-11-30T10:01:00+00:00",
    )
    rows = [r for r in router.snapshot(all_repos=False)["routes"] if r["route_id"].startswith("hh-")]
    assert rows
    for r in rows:
        assert (r["run_state"], r["run_evidence"], r["run_source"]) == ("unknown", None, None)


@pytest.mark.parametrize("size", [(80, 24), (100, 24), (120, 30), (140, 30)])
def test_mounted_tui_painted_detail_shows_running_line_in_short_terminals(setup, size):
    pytest.importorskip("textual")
    import asyncio
    from agroute.tui import build_app
    from textual.widgets import Static

    router, _, plan = setup
    rid = plan("long " * 40 + "end")
    append_route_records(router.config.state_root, [
        _event("ag-1", "started", route_id=rid, source="hook:SubagentStart"),
    ])

    async def run():
        app = build_app(lambda: router.snapshot(all_repos=False), refresh_interval=3600, probe_factory=None)
        async with app.run_test(size=size) as pilot:
            await _wait_for_tui_snapshot(app, pilot)
            detail = app.query_one("#route-detail", Static)
            painted = [
                "".join(seg.text for seg in detail.render_line(y))
                for y in range(detail.region.height)
            ]
            return painted

    painted = asyncio.run(run())
    assert any("run state: running · verified" in line for line in painted), painted


def test_missing_or_unparseable_at_sorts_oldest(setup):
    router, _, plan = setup
    # [started@newer, ended@older] stays running; an undated ended never beats a dated started.
    snap, r = _state_after(router, plan, [
        _event("ooo-1", "started", at="2026-11-30T10:04:00Z"),
        _event("ooo-1", "ended", at="2026-11-30T10:03:00Z"),
    ])
    assert r["run_state"] == "running"
    snap, r = _state_after(router, plan, [
        _event("bad-1", "started", at="2026-11-30T10:04:00Z"),
        _event("bad-1", "ended", at="not-a-time"),
        _event("bad-1", "ended", at=None),
    ])
    assert r["run_state"] == "running"
    snap, r = _state_after(router, plan, [
        _event("bad-2", "ended", at="2026-11-30T10:03:00Z"),
        _event("bad-2", "started", at=None),
    ])
    assert r["run_state"] == "ended"



def test_stored_agy_subagent_hook_records_are_read_as_claude(setup, monkeypatch):
    """#264: earlier releases stored Claude `SubagentStart`/`SubagentStop` records with host agy."""
    router, _, plan = setup
    rid = plan("tokened")
    scanned: dict[str, list] = {"claude": [], "agy": []}

    def tracker(host, events):
        class Tracker:
            def scan(self, owner_sessions):
                scanned[host].extend(owner_sessions)
                return events

        return lambda self: Tracker()

    from agroute import adapters
    monkeypatch.setattr(type(adapters.get_adapter("claude")), "native_agent_tracker",
                        tracker("claude", [_event("gone-1", "ended", source="state:subagent-log",
                                                  at="2026-11-30T10:05:00Z")]), raising=False)
    monkeypatch.setattr(type(adapters.get_adapter("agy")), "native_agent_tracker",
                        tracker("agy", []), raising=False)
    root = router.config.state_root
    append_route_records(root, [
        _event("w1", "started", host="agy"),  # old SubagentStart for a tokened launch
        _event("w1", "started", route_id=rid, source="hook:PostToolUse:Agent"),
        _event("done-1", "started", host="agy"),
        _event("done-1", "ended", host="agy", source="hook:SubagentStop"),
        _event("gone-1", "started", host="agy"),  # its end comes from the Claude tracker scan
        _event("agy-1", "started", host="agy", source="state:conversation"),  # genuine Antigravity
    ])
    snap = router.snapshot(all_repos=False)
    assert _route(snap, rid)["run_state"] == "running"
    assert snap["running_verified_count"] == 2  # w1 once, plus the genuine agy-1
    assert [(a["host"], a["agent_id"]) for a in snap["unrouted_agents"]] == [("agy", "agy-1")]
    assert {"host": "claude", "session_id": "s1"} in scanned["claude"]


# -- #275: the Working filter lists exactly what the header counts ----------------------------


@pytest.fixture
def counted_world(setup, capsys):
    """Routes in every state the header count and the Working filter must agree on."""
    router, cfg, _ = setup
    root = router.config.state_root
    ids: dict[str, str] = {}

    def route(name: str, n: int) -> str:
        ids[name] = router.plan(
            "claude",
            {"decision_id": f"{n:02x}" * 32, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
            prompt=name, now=f"2026-11-30T10:01:{n:02d}Z",
        )["route_id"]
        return ids[name]

    workers: list[subprocess.Popen] = []

    def attach_worker(rid: str) -> None:
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        workers.append(worker)
        assert main(["attach", rid, "--worker-pid", str(worker.pid), "--json", "--config", str(cfg),
                     "--no-user-config", "--state-dir", str(root)]) == 0
        capsys.readouterr()

    try:
        events = [_event("a-open", "started", route_id=route("open", 20))]
        for n, (name, status) in enumerate((("switched", "switched"), ("finished", "done"),
                                           ("cancelled", "cancelled")), start=21):
            events.append(_event(f"a-{name}", "started", route_id=route(name, n)))
        events += [
            _event("a-ended", "started", route_id=route("ended", 24)),
            _event("a-ended", "ended", route_id=ids["ended"], source="hook:SubagentStop"),
            _event("a-lone", "started"),
        ]
        reported = route("reported", 25)  # a launch only the model reported
        append_route_records(root, events + [
            {"format": ROUTE_ATTACH_FORMAT, "route_id": reported, "attached_at": NOW, "subagent_id": "m1"},
        ])
        for name, status in (("switched", "switched"), ("finished", "done"), ("cancelled", "cancelled")):
            router.close_route(ids[name], status=status, now="2026-11-30T10:05:00Z")
        attach_worker(route("wrapped", 26))
        attach_worker(route("outcome", 27))  # its howhard outcome finished the route; the worker lives on
        (router.config.capture_root / ".git" / "howhard" / "outcomes.jsonl").write_text(json.dumps({
            "id": "obs-outcome", "decision_id": f"{27:02x}" * 32, "model": "claude/claude-opus-5-5",
            "effort": "high", "outcome": "clean", "observed_at": "2026-11-30T10:06:00Z",
        }) + "\n", encoding="utf-8")
        yield router, ids
    finally:
        for worker in workers:
            worker.kill()
            worker.wait()


COUNTED = {"open", "switched", "finished", "cancelled", "wrapped", "outcome"}  # plus the unrouted agent a-lone


def test_the_header_counts_a_running_agent_whose_route_is_closed(counted_world):
    router, ids = counted_world
    snap = router.snapshot(all_repos=False)
    by_name = {name: _route(snap, rid) for name, rid in ids.items()}
    assert by_name["switched"]["route_status"] == "switched" and by_name["switched"]["run_state"] == "running"
    outcome = by_name["outcome"]  # a worker process that still runs counts, though its route is finished
    assert (outcome["route_status"], outcome["run_state"], outcome["run_source"]) == ("done", "running", "process")
    assert snap["running_verified_count"] == len(COUNTED) + 1


def test_snapshot_marks_the_routes_the_header_counts(counted_world):
    router, ids = counted_world
    snap = router.snapshot(all_repos=False)
    marked = {name for name, rid in ids.items() if _route(snap, rid)["running_verified"]}
    assert marked == COUNTED
    assert len(marked) + len(snap["unrouted_agents"]) == snap["running_verified_count"]
    assert all(row["running_verified"] is False for row in snap["routes"] if row["route_id"] not in ids.values())


@pytest.mark.parametrize("history", ["shown", "hidden"])
def test_working_lists_exactly_the_agents_the_header_counts(counted_world, history):
    pytest.importorskip("textual")
    import asyncio
    from agroute.tui import build_app
    from textual.widgets import DataTable, Input, Static

    router, ids = counted_world

    async def run():
        app = build_app(lambda: router.snapshot(all_repos=False), refresh_interval=3600, probe_factory=None)
        async with app.run_test(size=(220, 60)) as pilot:
            await _wait_for_tui_snapshot(app, pilot)
            if history == "hidden":
                await pilot.press("h")
                await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            app.screen.query_one("#filter-query", Input).value = "Working"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            table = app.query_one("#routes", DataTable)
            header = str(app.query_one("#route-subject", Static).render())
            keys = [str(row.key.value) for row in table.ordered_rows]
            row_count = table.row_count
            await pilot.press("s")
            await pilot.pause()
            app.screen.query_one("#filter-query", Input).value = "Started outside agr"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            outside_keys = [str(row.key.value) for row in table.ordered_rows]
            return header, keys, row_count, outside_keys

    header, keys, row_count, outside_keys = asyncio.run(run())
    counted = int(re.search(r"(\d+) working", header).group(1))
    assert counted == len(COUNTED)
    assert "outside agr: 1 working · 0 waiting" in header
    assert row_count == counted and len(keys) == counted
    assert {ids[name] for name in COUNTED} <= set(keys)
    assert [key for key in keys if key.startswith("agent:")] == []
    assert outside_keys == [f"agent:claude:a-lone:{router.config.project_identity}"]
