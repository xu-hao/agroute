"""Behavioral tests for the one state of every agent (#353)."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
import io
import json
import sqlite3
import subprocess
import sys
import time

import pytest

from agroute import Router, adapters
from agroute.cli import main
from agroute.liveness import capture_process_identity
from agroute.route_store import (
    ROUTE_CLOSE_FORMAT, ROUTE_ENDED_FORMAT, ROUTE_STALE_FORMAT, append_route_records,
)
from agroute.routes import ROUTE_ATTACH_FORMAT, load_hook_routes, load_repository_routes
from tui_helpers import settle

textual = pytest.importorskip("textual", reason="the TUI dependency is not installed")
from textual.geometry import Region  # noqa: E402
from textual.widgets import DataTable, Input, OptionList, Static  # noqa: E402

from agroute.tui import build_app  # noqa: E402

STATES = (
    "planned", "working", "waiting", "unknown", "finished", "exited", "failed", "killed", "clean", "loud",
    "silent", "interrupted", "ungraded", "switched", "abandoned", "called_off", "cancelled", "replaced", "expired",
)
GRADES = ("clean", "loud", "silent", "interrupted")

PLAN_AT = "2026-12-01T10:{:02d}:{:02d}Z"
RUN_AT = "2026-12-01T11:00:00Z"
END_AT = "2026-12-01T11:05:00Z"
CLOSE_AT = "2026-12-01T12:00:00Z"
GRADE_AT = "2026-12-01T12:00:00+00:00"
AFTER_GRADE = "2026-12-01T13:00:00Z"


def name_of(state: str) -> str:
    return state.replace("_", " ")


class World:
    """One repository with agr routes, plus what the hooks recorded and what the runtime scan sees."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.monkeypatch, self.capsys = monkeypatch, capsys
        self.repo = tmp_path / "repo"
        (self.repo / ".git" / "howhard").mkdir(parents=True)
        self.cfg = self.repo / "agroute.toml"
        self.cfg.write_text(
            '[agents.claude]\nplan = "max_20x"\n'
            '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
            '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n',
            encoding="utf-8",
        )
        self.router = Router(self.cfg, project=self.repo, include_user_config=False)
        self.router.usage_set(
            "claude", session_used_pct=10.0, session_reset_at="2026-12-01T15:00:00Z",
            weekly_used_pct=10.0, weekly_reset_at="2026-12-07T00:00:00Z", now="2026-12-01T10:00:00Z",
        )
        self.root = self.router.config.state_root
        self.decisions: dict[str, str] = {}
        self.runtime: list[dict] = []
        self.processes: list[subprocess.Popen] = []
        self.planned = 0
        # The process that a hook finds as its owner: never a real agent that runs these tests.
        self.hook_process: dict | None = None
        monkeypatch.setattr("agroute.hooks.discover_owner_process", lambda *a, **k: self.hook_process, raising=False)
        world = self

        class Tracker:
            def scan(self, owner_sessions):  # a runtime scan shows only the sessions it was asked about
                asked = {session["session_id"] for session in owner_sessions}
                return [dict(event) for event in world.runtime if event.get("owner_session_id") in asked]

        monkeypatch.setattr(
            type(adapters.get_adapter("claude")), "native_agent_tracker", lambda self: Tracker(), raising=False
        )

    def stop(self) -> None:
        for process in self.processes:
            process.kill()
            process.wait()

    # -- records ----------------------------------------------------------

    def plan(self, *, session: str | None = None, pid: int | None = None, replaces: str | None = None,
             host: str = "claude") -> str:
        self.planned += 1
        decision = f"{self.planned:064x}"
        route_id = self.router.plan(
            host,
            {"decision_id": decision, "chosen": {
                "model": {"claude": "claude/claude-opus-5-5", "agy": "agy/gemini-4-carbon-high"}[host], "effort": "high",
            }},
            prompt=f"task {self.planned}", session_id=session, pid=pid, replaces=replaces,
            now=PLAN_AT.format(*divmod(60 + self.planned, 60)),
        )["route_id"]
        self.decisions[route_id] = decision
        return route_id

    def event(self, route_id, agent, event, *, reason=None, at=None, source="hook:SubagentStart",
              session="s1", resumable=False, host="claude") -> dict:
        record = {
            "format": "agroute-agent-event-v1", "host": host, "agent_id": agent, "owner_session_id": session,
            "event": event, "reason": reason, "source": source,
            "at": at or (RUN_AT if event == "started" else END_AT), "route_id": route_id, "model": None,
        }
        if resumable:
            record["resumable"] = True
        return record

    def record(self, *records) -> None:
        append_route_records(self.root, list(records))

    def see(self, *events) -> None:
        self.runtime.extend(events)

    def attach(self, route_id, **fields) -> None:
        self.record({"format": ROUTE_ATTACH_FORMAT, "route_id": route_id, "attached_at": RUN_AT, **fields})

    def ended(self, route_id, reason, **fields) -> None:
        self.record({"format": ROUTE_ENDED_FORMAT, "route_id": route_id, "ended_at": END_AT, "reason": reason, **fields})

    def _observe(self, row: dict) -> None:
        with (self.repo / ".git" / "howhard" / "outcomes.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    def grade(self, route_id, outcome) -> None:
        self._observe({
            "id": f"obs-{route_id}", "decision_id": self.decisions[route_id], "model": "claude/claude-opus-5-5",
            "effort": "high", "outcome": outcome, "observed_at": GRADE_AT,
        })

    def amend(self, route_id, at: str, **fields) -> None:
        """A later howhard row that amends the grade, as `observe --amends` or attached usage writes it."""
        self._observe({"id": f"amend-{route_id}", "amends": f"obs-{route_id}", "observed_at": at, **fields})

    def close(self, route_id, status) -> None:
        self.router.close_route(route_id, status=status, now=CLOSE_AT)

    def hook(self, event: str, payload: dict) -> None:
        self.monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": str(self.repo), **payload})))
        assert main(["hook", event, "--host", "claude", "--config", str(self.cfg), "--no-user-config"]) == 0
        self.capsys.readouterr()

    def session_end(self, session: str) -> None:
        self.hook("session-end", {"session_id": session, "reason": "exit"})

    def launch(self, route_id, agent: str, session: str = "s1") -> None:
        """A background launch by the Agent tool, whose stop hook never comes."""
        self.hook("post-tool", {
            "session_id": session, "tool_name": "Agent",
            "tool_input": {"prompt": f"work\nagroute-route: {route_id}\n", "run_in_background": True},
            "tool_response": {"status": "async_launched", "agentId": agent, "resolvedModel": "claude-opus-5-5"},
        })

    def start(self, agent: str, session: str = "s1") -> None:
        self.hook("subagent-start", {"session_id": session, "agent_id": agent, "agent_type": "general-purpose"})

    def kill(self, pid: int) -> None:
        process = next(p for p in self.processes if p.pid == pid)
        process.kill()
        process.wait()

    def state_of(self, route_id: str) -> str:
        return next(row for row in self.snapshot()["routes"] if row["route_id"] == route_id)["state"]

    def outside_agents(self) -> tuple[int, int]:
        """`(working, waiting)` of the agents started outside agr, as the states count them."""
        counts = self.snapshot(limit=0)["state_counts"]["outside_agr"]
        return counts["working"], counts["waiting"]

    def process(self) -> dict:
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.processes.append(process)
        return capture_process_identity(process.pid)

    def dead_process(self) -> dict:
        identity = self.process()
        self.processes[-1].kill()
        self.processes[-1].wait()
        return identity

    # -- reads ------------------------------------------------------------

    def snapshot(self, limit=None) -> dict:
        return self.router.snapshot(all_repos=False, limit=limit)

    def cli(self, *args) -> str:
        assert main([*args, "--current-repo", "--config", str(self.cfg), "--no-user-config"]) == 0
        return self.capsys.readouterr().out


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    made = World(tmp_path, monkeypatch, capsys)
    yield made
    made.stop()


# -- the table of cases ------------------------------------------------------


def _started_and_ended(w, route_id, agent, reason="completed", **fields):
    w.record(w.event(route_id, agent, "started", **fields), w.event(route_id, agent, "ended", reason=reason, **fields))


def planned(w):
    return w.plan()


def working_seen_by_the_runtime(w):
    route = w.plan(session="s1")  # the runtime scan reads the sessions that routes name
    w.see(w.event(route, "run-1", "started", source="state:subagent-meta"))
    return route


def working_by_a_start_record(w):
    route = w.plan()
    w.record(w.event(route, "run-2", "started"))
    return route


def working_wrapped_worker(w):
    route = w.plan()
    w.attach(route, worker_process=w.process())
    return route


def graded_then_works_again(w):
    route = w.plan()
    _started_and_ended(w, route, "again-1")
    w.grade(route, "clean")
    w.see(w.event(route, "again-1", "started", at=AFTER_GRADE, source="state:subagent-meta"))
    return route


def graded_while_the_runtime_still_sees_it_work(w):
    route = w.plan(session="s1")
    w.grade(route, "silent")
    w.see(w.event(route, "still-1", "started", source="state:subagent-meta"))
    return route


def graded_then_restarted_by_a_hook(w):
    route = w.plan()
    _started_and_ended(w, route, "again-2")
    w.grade(route, "loud")
    w.record(w.event(route, "again-2", "started", at=AFTER_GRADE))
    return route


def closed_while_still_running(w):
    route = w.plan()
    w.record(w.event(route, "run-3", "started"))
    w.close(route, "done")
    return route


def one_of_two_agents_still_works(w):
    """A second, foreground launch finished, so its hook wrote an ended record for the route."""
    route = w.plan()
    source = "hook:PostToolUse:Agent"
    w.record(
        w.event(route, "first", "started"),
        w.event(route, "second", "started", at=END_AT, source=source),
        w.event(route, "second", "ended", at=END_AT, reason="completed", source=source),
    )
    w.ended(route, "completed")
    return route


def waiting(w):
    route = w.plan(session="s1")
    w.see(w.event(route, "wait-1", "ended", reason="completed", source="state:conversation", resumable=True))
    return route


def unknown(w):
    route = w.plan()
    w.attach(route, subagent_id="reported-only")
    return route


def finished(w):
    route = w.plan()
    _started_and_ended(w, route, "done-1")
    return route


def finished_in_the_foreground(w):
    route = w.plan()
    _started_and_ended(w, route, "done-2", source="hook:PostToolUse:Agent", at=END_AT)
    w.ended(route, "completed")
    return route


def exited_with_status_zero(w):
    route = w.plan()
    w.attach(route, worker_process=w.dead_process())
    w.ended(route, "cli_exit", exit_code=0)
    return route


def exited_without_an_end_record(w):
    route = w.plan()
    w.attach(route, worker_process=w.dead_process())
    return route


def exited_closed_by_its_parent(w):
    route = w.plan()
    w.attach(route, subagent_id="closed-child")
    w.ended(route, "agent_close")
    return route


def failed_with_an_error_status(w):
    route = w.plan()
    w.attach(route, worker_process=w.dead_process())
    w.ended(route, "cli_exit", exit_code=1)
    return route


def failed_agent(w):
    route = w.plan()
    _started_and_ended(w, route, "fail-1", "failed")
    return route


def killed_agent(w):
    route = w.plan()
    _started_and_ended(w, route, "kill-1", "killed")
    return route


def killed_by_a_signal(w):
    route = w.plan()
    w.attach(route, worker_process=w.dead_process())
    w.ended(route, "cli_exit", exit_code=-15)
    return route


def graded(outcome):
    def arrange(w):
        route = w.plan()
        _started_and_ended(w, route, f"graded-{outcome}")
        w.grade(route, outcome)
        return route

    return arrange


def graded_without_a_recorded_end(w):
    route = w.plan()
    w.record(w.event(route, "lost-end", "started"))
    w.grade(route, "clean")
    return route


def graded_without_any_record(w):
    route = w.plan()
    w.grade(route, "silent")
    return route


def cancelled_but_interrupted(w):
    route = w.plan()
    w.attach(route, subagent_id="stopped-early")
    w.close(route, "cancelled")
    w.grade(route, "interrupted")
    return route


def ungraded(w):
    route = w.plan()
    _started_and_ended(w, route, "no-grade")
    w.close(route, "done")
    return route


def switched(w):
    route = w.plan()
    _started_and_ended(w, route, "switch-1")
    w.close(route, "switched")
    return route


def abandoned_after_session_end(w):
    """The stored start record stays, the session ended, and the runtime scan cannot see it."""
    route = w.plan(session="session-end-1")
    w.record(w.event(route, "left-1", "started", session="session-end-1"))
    w.session_end("session-end-1")
    return route


def abandoned_after_the_agent_finished(w):
    route = w.plan(session="session-end-2")
    _started_and_ended(w, route, "left-2", session="session-end-2")
    w.session_end("session-end-2")
    return route


def abandoned_planning_process_gone(w):
    route = w.plan()
    w.attach(route, subagent_id="orphan")
    w.attach(route, owner_process=w.dead_process())
    return route


def abandoned_runtime_says_owner_gone(w):
    route = w.plan(session="s1")
    w.see(
        w.event(route, "left-3", "started", source="state:subagent-meta"),
        w.event(route, "left-3", "ended", reason="owner_gone", source="state:process"),
    )
    return route


def called_off(w):
    route = w.plan()
    w.attach(route, subagent_id="started-then-cancelled")
    w.close(route, "cancelled")
    return route


def cancelled(w):
    route = w.plan()
    w.close(route, "cancelled")
    return route


def replaced(w):
    route = w.plan()
    w.close(route, "switched")
    return route


def expired_session_ended(w):
    route = w.plan(session="session-end-3")
    w.session_end("session-end-3")
    return route


def expired_planning_process_gone(w):
    route = w.plan()
    w.attach(route, owner_process=w.dead_process())
    return route


def cancelled_and_graded(w):
    route = w.plan()
    w.close(route, "cancelled")
    w.grade(route, "clean")
    return route


# (arrange, state or None for a contradiction, whether the end is missing from the records)
CASES = [
    (planned, "planned", False),
    (working_seen_by_the_runtime, "working", False),
    (working_by_a_start_record, "working", False),
    (working_wrapped_worker, "working", False),
    (graded_then_works_again, "working", False),
    (graded_then_restarted_by_a_hook, "working", False),
    (graded_while_the_runtime_still_sees_it_work, "working", False),
    (closed_while_still_running, "working", False),
    (one_of_two_agents_still_works, "working", False),
    (waiting, "waiting", False),
    (unknown, "unknown", False),
    (finished, "finished", False),
    (finished_in_the_foreground, "finished", False),
    (exited_with_status_zero, "exited", False),
    (exited_without_an_end_record, "exited", False),
    (exited_closed_by_its_parent, "exited", False),
    (failed_with_an_error_status, "failed", False),
    (failed_agent, "failed", False),
    (killed_agent, "killed", False),
    (killed_by_a_signal, "killed", False),
    (graded("clean"), "clean", False),
    (graded("loud"), "loud", False),
    (graded("silent"), "silent", False),
    (graded("interrupted"), "interrupted", False),
    (graded_without_a_recorded_end, "clean", True),
    (graded_without_any_record, "silent", True),
    (cancelled_but_interrupted, "interrupted", True),
    (ungraded, "ungraded", False),
    (switched, "switched", False),
    (abandoned_after_session_end, "abandoned", False),
    (abandoned_after_the_agent_finished, "abandoned", False),
    (abandoned_planning_process_gone, "abandoned", False),
    (abandoned_runtime_says_owner_gone, "abandoned", False),
    (called_off, "called_off", False),
    (cancelled, "cancelled", False),
    (replaced, "replaced", False),
    (expired_session_ended, "expired", False),
    (expired_planning_process_gone, "expired", False),
    (cancelled_and_graded, None, False),
]
CASE_IDS = [getattr(a, "__name__", "") if getattr(a, "__name__", "") != "arrange" else f"graded_{s}"
            for a, s, _ in CASES]


def _expected_counts(cases) -> dict:
    states = dict.fromkeys(STATES, 0)
    missing = dict.fromkeys(GRADES, 0)
    contradictions = Counter()
    for _, state, no_end in cases:
        if state is None:
            contradictions["cancelled_and_graded"] += 1
        elif no_end:
            missing[state] += 1
        else:
            states[state] += 1
    return {
        "states": states, "end_not_recorded": missing,
        "contradictions": {"cancelled_and_graded": contradictions["cancelled_and_graded"]},
        "outside_agr": {"working": 0, "waiting": 0},
    }


@pytest.mark.parametrize("arrange, state, no_end", CASES, ids=CASE_IDS)
def test_every_state_follows_from_the_records(world, arrange, state, no_end):
    route = arrange(world)
    snap = world.snapshot()
    row = next(r for r in snap["routes"] if r["route_id"] == route)
    assert (row["state"], row["end_not_recorded"]) == (state, no_end)
    if state is None:
        assert row["contradictions"] == ["cancelled_and_graded"]
    assert world.router.show_route(route, all_repos=False)["state"] == state
    assert snap["state_counts"] == _expected_counts([(arrange, state, no_end)])
    # A read that loads no finished route counts the same from its indexes.
    assert world.snapshot(limit=0)["state_counts"] == snap["state_counts"]


def test_every_planned_route_is_counted_exactly_once(world):
    routes = {arrange(world): state for arrange, state, _ in CASES}
    assert len(routes) == len(CASES)
    for limit in (None, 0, 3):
        counts = world.snapshot(limit=limit)["state_counts"]
        assert counts == _expected_counts(CASES), limit
        total = sum(sum(part.values()) for part in counts.values())
        assert total == len(CASES)
    rows = world.snapshot()["routes"]
    assert {r["route_id"]: r["state"] for r in rows if r["route_id"] in routes} == routes


@pytest.mark.parametrize("arrange", [arrange for arrange, _, _ in CASES], ids=CASE_IDS)
def test_a_hook_reads_a_route_as_agr_list_does(world, arrange):
    route = arrange(world)
    config = world.router.config
    read = (config.capture_root, config.state_root, config.project_identity or config.capture_root.name)

    def decides(routes) -> tuple:
        row = next(row for row in routes if row["route_id"] == route)
        return tuple(row.get(key) for key in ("route_status", "run_state", "state", "outcome", "running_verified"))

    listed = decides(load_repository_routes(*read))
    # A hook reads a session's routes from the index, or the routes that a launch names.
    for wanted in ({}, {"route_ids": [route]}):
        assert decides(load_hook_routes(*read, open_only=False, **wanted)) == listed


def test_a_hook_sees_the_processes_of_a_session_that_it_does_not_load(world):
    old = world.process()["pid"]
    route = world.plan(session="s1", pid=old)
    world.launch(route, "resumed-1")  # its start record names no process: the plan's one lives
    world.plan(session="s1", pid=world.process()["pid"])  # the session goes on in a new process
    world.kill(old)
    config = world.router.config
    read = (config.capture_root, config.state_root, config.project_identity or config.capture_root.name)
    listed = next(row for row in load_repository_routes(*read) if row["route_id"] == route)["state"]
    hook = load_hook_routes(*read, open_only=False, route_ids=[route])
    assert (listed, hook[0]["state"]) == ("working", "working")


def test_an_end_that_only_the_end_of_a_session_shows_is_not_a_recorded_end(world):
    route = world.plan(session="s1")
    world.record(world.event(route, "a1", "started"))
    world.session_end("s1")
    world.grade(route, "clean")
    for limit in (None, 0):
        assert world.snapshot(limit=limit)["state_counts"]["end_not_recorded"]["clean"] == 1, limit


def test_a_bounded_read_reads_an_antigravity_start_that_names_no_route(world):
    """Only the start's source says that it is a late launch answer, which is no new run (#379)."""
    route = world.plan(host="agy", session="s1")
    world.attach(route, subagent_id="c1")
    same = {"route_id": None, "agent": "c1", "session": "s1", "host": "agy"}
    world.record(
        world.event(**same, event="ended", reason="killed", at="2026-12-01T11:00:01Z",
                    source="hook:PostToolUse:manage_subagents"),
        world.event(**same, event="started", at="2026-12-01T11:00:03Z", source="hook:PostToolUse:invoke_subagent"),
    )
    world.grade(route, "clean")
    for limit in (None, 0):
        assert world.snapshot(limit=limit)["state_counts"]["states"]["clean"] == 1, limit


def test_a_hook_decides_by_every_process_of_a_session(world):
    """The latest plan of a session can name no process; the older ones still say whether the session lives."""
    old = world.process()["pid"]
    world.plan(session="s1", pid=old)
    world.monkeypatch.setattr("agroute.router.discover_owner_process", lambda *a, **k: None)
    route = world.plan(session="s1")
    world.record(world.event(route, "done-1", "started"), world.event(route, "done-1", "ended", reason="completed"),
                 world.event(route, "open-1", "started"))
    world.ended(route, "completed")  # the end of one agent: the other one can still work
    world.kill(old)
    config = world.router.config
    read = (config.capture_root, config.state_root, config.project_identity or config.capture_root.name)
    listed = next(row for row in load_repository_routes(*read) if row["route_id"] == route)
    hook = load_hook_routes(*read, open_only=False, route_ids=[route])[0]
    assert [(row["state"], row["route_status"]) for row in (listed, hook)] == [("finished", "done")] * 2


def test_a_hook_follows_an_attach_to_the_ends_of_an_agent(world):
    route = world.plan(session="s1")
    world.attach(route, subagent_id="attached-1")  # no event of the agent names the route
    world.record(world.event(None, "attached-1", "started"),
                 world.event(None, "attached-1", "ended", reason="killed", at="2026-12-01T11:10:00Z"))
    world.ended(route, "completed")
    config = world.router.config
    read = (config.capture_root, config.state_root, config.project_identity or config.capture_root.name)
    assert world.state_of(route) == "killed"
    assert world.snapshot(limit=0)["state_counts"]["states"]["killed"] == 1
    for wanted in ({}, {"route_ids": [route]}):
        assert [row["state"] for row in load_hook_routes(*read, open_only=False, **wanted)] == ["killed"], wanted


def test_the_route_index_keeps_the_released_format(world):
    """A change of the index version or of its columns makes every released program and every hook rebuild it,
    and on a large store a rebuild takes longer than a host lets a hook run (#353)."""
    route_id = world.plan(session="s1")
    world.event(route_id, "a1", "started")
    world.close(route_id, "done")
    world.snapshot(limit=0)
    with closing(sqlite3.connect(world.root / "routes.sqlite3")) as db:
        assert db.execute("SELECT version FROM route_index_meta").fetchone() == (2,)
        assert [column[1] for column in db.execute("PRAGMA table_info(route_index)")] == [
            "sequence", "kind", "route_id", "at", "decision_id", "host", "target_agent", "model", "session",
            "agent", "extra",
        ]


def test_a_graded_agent_that_works_again_returns_to_its_grade(world):
    route = graded_then_restarted_by_a_hook(world)

    def row():
        return next(r for r in world.snapshot()["routes"] if r["route_id"] == route)

    assert row()["state"] == "working"
    world.record(world.event(route, "again-2", "ended", reason="completed", at="2026-12-01T14:00:00Z"))
    assert (row()["state"], row()["end_not_recorded"]) == ("loud", False)


def test_the_end_of_a_session_ends_its_agents_of_every_host(world):
    world.plan(session="other")
    world.record({**world.event(None, "codex-1", "started", session="t1"), "host": "codex"})
    assert world.outside_agents() == (1, 0)
    world.session_end("t1")  # the plugin's hooks name one host for the sessions of Claude Code and Codex
    assert world.outside_agents() == (0, 0)


@pytest.mark.parametrize("amendment", [
    {"outcome": "loud"},
    {"outcome": "clean", "tokens": 100, "measurement_corrections": {"execution_usage": {"execution_id": "x"}}},
], ids=["an amended grade", "attached usage"])
def test_an_amended_grade_does_not_hide_an_agent_that_works_again(world, amendment):
    route = world.plan()
    _started_and_ended(world, route, "again-3")
    world.grade(route, "clean")
    world.close(route, "done")
    world.record(world.event(route, "again-3", "started", at=AFTER_GRADE))
    assert world.state_of(route) == "working"
    world.amend(route, "2026-12-01T14:00:00+00:00", **amendment)
    assert world.state_of(route) == "working"
    world.record(world.event(route, "again-3", "ended", reason="completed", at="2026-12-01T15:00:00Z"))
    assert world.state_of(route) == amendment["outcome"]


@pytest.mark.parametrize("status, after", [
    ("switched", "switched"), ("cancelled", "called_off"), ("done", "ungraded"), ("stale", "abandoned"),
])
def test_a_close_does_not_hide_a_wrapped_worker_that_still_runs(world, status, after):
    route = world.plan()
    worker = world.process()
    world.attach(route, worker_process=worker)
    if status == "stale":  # nor does the end of the session that planned it
        world.record({"format": ROUTE_STALE_FORMAT, "route_id": route, "stale_at": CLOSE_AT, "reason": "exit"})
    else:
        world.close(route, status)
    # A bounded read loads the closed route of a live worker too.
    for doc in (json.loads(world.cli("list", "--json")), world.snapshot(limit=0)):
        assert (doc["state_counts"]["states"]["working"], doc["running_verified_count"]) == (1, 1)
        assert [(row["state"], row["run_state"], row["running_verified"]) for row in doc["routes"]
                if row["route_id"] == route] == [("working", "running", True)]
    world.kill(worker["pid"])
    assert world.state_of(route) == after
    assert world.snapshot()["running_verified_count"] == 0


def test_a_worker_whose_process_runs_is_working_though_its_end_is_recorded(world):
    route = world.plan()
    worker = world.process()
    world.attach(route, worker_process=worker)
    world.ended(route, "cli_exit")  # as the hook of a plain `claude -p` command of the session once wrote

    def told() -> list[tuple]:
        docs = [json.loads(world.cli("list", "--json")), world.snapshot(limit=0)]  # and a bounded read
        return [(doc["state_counts"]["states"]["working"], doc["running_verified_count"]) for doc in docs]

    assert told() == [(1, 1), (1, 1)]
    [row] = json.loads(world.cli("list", "--json", "--all"))["routes"]
    assert (row["state"], row["run_state"], row["running_verified"]) == ("working", "running", True)
    assert (row["route_status"], row["status"]) == ("done", "done")  # as the record left them
    world.kill(worker["pid"])
    assert (world.state_of(route), told()) == ("exited", [(0, 0), (0, 0)])


def test_an_end_counts_against_a_worker_record_that_cannot_tell_its_process_apart(world):
    route = world.plan()
    # `agr exec` records no start token when the worker had already exited: its pid can be another process now.
    world.attach(route, worker_process={"pid": world.process()["pid"], "start_token": None, "boot_id": None})
    world.ended(route, "cli_exit", exit_code=1)
    assert (world.state_of(route), world.snapshot()["running_verified_count"]) == ("failed", 0)


@pytest.mark.parametrize("host, reason", [("claude", "completed"), ("agy", "subagent_kill")])
def test_an_agent_that_started_before_its_route_ended_counts_in_no_running_number(world, host, reason):
    """Some hooks record the end of a route and no end of its agent."""
    route = world.plan(host=host, session="s1", pid=world.process()["pid"])
    world.record({**world.event(route, "a1", "started", host=host), "owner_process": world.process()})
    world.ended(route, reason)

    def told() -> list[tuple]:
        docs = [json.loads(world.cli("list", "--json")), world.snapshot(limit=0)]  # and a bounded read
        return [(doc["state_counts"]["states"]["working"], doc["running_verified_count"]) for doc in docs]

    assert told() == [(0, 0), (0, 0)]
    [row] = json.loads(world.cli("list", "--json", "--all"))["routes"]
    assert (row["route_status"], row["run_state"], row["running_verified"]) == ("done", "ended", False)
    # A start that is newer than the end is a new sign of work: both numbers count the agent again.
    world.record(world.event(route, "a1", "started", at=AFTER_GRADE, host=host))
    assert told() == [(1, 1), (1, 1)]


def test_a_copy_of_an_agent_in_another_repository_ends_with_its_route(world, tmp_path):
    """The hooks copy an agent's events to each repository of its session: one of them holds the route."""
    route = world.plan(session="s1", pid=world.process()["pid"])
    start = {**world.event(route, "a1", "started"), "owner_process": world.process()}
    other = tmp_path / "other"
    (other / ".git" / "howhard").mkdir(parents=True)
    (other / "agroute.toml").write_text(world.cfg.read_text(encoding="utf-8"), encoding="utf-8")
    router = Router(other / "agroute.toml", project=other, include_user_config=False)
    router.plan("claude", {"decision_id": "e" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
                prompt="another task", session_id="s1", now="2026-12-01T10:30:00Z")
    world.record(start)
    append_route_records(router.config.state_root, [start])
    world.ended(route, "completed")
    for limit in (None, 0):
        doc = world.router.snapshot(all_repos=True, limit=limit)
        assert (doc["state_counts"]["states"]["working"], doc["running_verified_count"]) == (0, 0), limit


# "scan link": the agent's stored events name no route, so only the runtime scan (or an attach) links them.
EVIDENCE = ("none", "hook", "hook, still running", "scan", "attach", "end record", "scan link", "scan link, two hosts",
            "scan link after end", "scan link, still running", "scan link, waiting", "attach link")
# "old ...": only the record that settles the route, as stored before agr kept the links that the scan shows.
SETTLEMENTS = ("open", "done", "switched", "cancelled", "session end", "owner gone", "graded", "graded then cancelled",
               "replaced", "old done", "old switched", "old cancelled", "old stale")


def _generate(world) -> dict[tuple[str, str], str]:
    """One route for every kind of launch evidence and every way a route is settled."""
    owner = world.process()["pid"]
    gone = world.process()["pid"]
    routes = {}
    for n, (evidence, settlement) in enumerate((e, s) for e in EVIDENCE for s in SETTLEMENTS):
        session, agent = f"session-{n}", f"agent-{n}"
        route = world.plan(session=session, pid=gone if settlement == "owner gone" else owner)
        routes[evidence, settlement] = route
        launch = [world.event(route, agent, "started", session=session),
                  world.event(route, agent, "ended", reason="completed", session=session)]
        if evidence == "hook":
            world.record(*launch)
        elif evidence == "hook, still running":
            world.record(launch[0])
            world.see({**launch[0], "source": "state:tasks"})
        elif evidence == "scan":
            world.see(*[{**event, "source": "state:tasks"} for event in launch])
        elif evidence == "attach":
            world.attach(route, subagent_id=agent)
        elif evidence == "end record":
            world.ended(route, "completed")
        elif evidence.endswith("link") or evidence.startswith("scan link"):
            stored = [{**event, "route_id": None} for event in launch]
            scanned = [{**event, "source": "state:tasks", "route_source": "first_message"} for event in launch]
            if evidence == "scan link, two hosts":
                stored[0]["host"] = "agy"  # an old mistake of a hook: the start names another host than the end
            elif evidence == "scan link after end":  # the agent ran again after the route's end, and was lost
                world.ended(route, "completed")
                stored = [world.event(None, agent, "started", session=session, at="2026-12-01T11:10:00Z"),
                          world.event(None, agent, "ended", reason="owner_gone", session=session,
                                      at="2026-12-01T11:15:00Z", source="hook:SessionEnd")]
            elif evidence == "scan link, still running":
                stored, scanned = stored[:1], scanned[:1]
            elif evidence == "scan link, waiting":  # an Antigravity worker that a message can wake
                stored = [{**event, "host": "agy"} for event in stored]
                scanned = [{**event, "host": "agy", "source": "state:conversation"} for event in launch]
                scanned[1]["resumable"] = True
            world.record(*stored)
            if evidence == "attach link":
                world.attach(route, subagent_id=agent)
            else:
                world.see(*scanned)
        if settlement in ("done", "switched", "cancelled"):
            world.close(route, settlement)
        elif settlement == "old stale":
            world.record({"format": ROUTE_STALE_FORMAT, "route_id": route, "stale_at": CLOSE_AT, "reason": "exit"})
        elif settlement.startswith("old "):
            world.record({"format": ROUTE_CLOSE_FORMAT, "route_id": route, "closed_at": CLOSE_AT,
                          "close_status": settlement.removeprefix("old ")})
        elif settlement == "session end":
            world.session_end(session)
        elif settlement.startswith("graded"):
            world.grade(route, "clean")
            if settlement == "graded then cancelled":
                world.close(route, "cancelled")
        elif settlement == "replaced":
            world.plan(session=f"other-{n}", pid=owner, replaces=route)
    world.kill(gone)
    return routes


def test_the_state_counts_do_not_depend_on_the_limit(world):
    routes = _generate(world)
    everything = world.snapshot(limit=None)
    for limit in (0, 1, 200):
        assert world.snapshot(limit=limit)["state_counts"] == everything["state_counts"], limit
    assert world.router.snapshot(all_repos=False)["state_counts"] == everything["state_counts"]
    for args in ((), ("--all",), ("--limit", "1")):  # the default of agr list is 50
        assert json.loads(world.cli("list", "--json", *args))["state_counts"] == everything["state_counts"], args
    rows = {row["route_id"]: row for row in everything["routes"]}
    for settlement, state in (("switched", "switched"), ("cancelled", "called_off"), ("session end", "abandoned"),
                              ("replaced", "switched"), ("done", "ungraded")):
        assert rows[routes["scan", settlement]]["state"] == state, settlement
    # An end counts as recorded only for an agent that a record links to the route, not one only the scan links.
    for evidence, missing in (("scan link", True), ("scan link, two hosts", True), ("scan link after end", False),
                              ("attach link", False)):
        row = rows[routes[evidence, "graded"]]
        assert (row["state"], row["end_not_recorded"]) == ("clean", missing), evidence
    # Work that the runtime scan shows wins at every limit: the route of a running agent is always read.
    for evidence in ("hook, still running", "scan link, still running"):
        for settlement in ("graded", "session end", "old done", "old cancelled", "old stale"):
            assert rows[routes[evidence, settlement]]["state"] == "working", (evidence, settlement)
    assert rows[routes["scan link, waiting", "open"]]["state"] == "waiting"
    for settlement, state in (("old done", "ungraded"), ("old switched", "replaced"), ("old cancelled", "cancelled"),
                              ("old stale", "expired")):
        assert rows[routes["scan link", settlement]]["state"] == state, settlement


@pytest.mark.parametrize("first", ["completed", "killed"])
def test_an_agent_that_starts_again_and_is_lost_keeps_no_end_of_its_first_run(world, first):
    route = world.plan()
    world.record(world.event(route, "again-4", "started"), world.event(route, "again-4", "ended", reason=first))
    world.ended(route, "completed" if first == "completed" else "subagent_kill")
    world.record(
        world.event(route, "again-4", "started", at="2026-12-01T11:10:00Z"),
        world.event(route, "again-4", "ended", reason="owner_gone", at="2026-12-01T11:15:00Z", source="state:process"),
    )
    for limit in (None, 0):
        assert world.snapshot(limit=limit)["state_counts"]["states"]["abandoned"] == 1, limit


def test_an_abandoned_agent_is_not_counted_as_running(world):
    route = abandoned_after_session_end(world)
    snap = world.snapshot()
    row = next(r for r in snap["routes"] if r["route_id"] == route)
    assert (row["route_status"], row["run_state"]) == ("stale", "ended")
    assert snap["running_verified_count"] == 0
    assert row["state"] == "abandoned"


def test_a_finished_second_launch_does_not_end_a_route_while_the_first_agent_works(world):
    route = one_of_two_agents_still_works(world)
    snap = world.snapshot()
    row = next(r for r in snap["routes"] if r["route_id"] == route)
    assert (row["route_status"], row["run_state"]) == ("routed", "running")
    assert snap["running_verified_count"] == 1
    assert row["state"] == "working"


def test_agents_started_outside_agr_are_counted_apart(world):
    world.plan()
    world.record(world.event(None, "outside-1", "started"))
    world.see(world.event(None, "outside-2", "ended", reason="completed", resumable=True,
                          source="state:conversation"))
    for limit in (None, 0):
        snap = world.snapshot(limit=limit)
        assert snap["state_counts"]["outside_agr"] == {"working": 1, "waiting": 1}
        assert snap["state_counts"]["states"]["working"] == 0
        assert snap["state_counts"]["states"]["planned"] == 1
    assert [(a["agent_id"], a["state"]) for a in snap["unrouted_agents"]] == [("outside-1", "working")]
    assert [(a["agent_id"], a["state"]) for a in snap["waiting_unrouted_agents"]] == [("outside-2", "waiting")]
    text = world.cli("list")
    assert "outside agr: 1 working · 1 waiting (agr list --json names them)" in text
    assert "unrouted agent:" not in text
    assert "outside-1" not in text and "outside-2" not in text
    world.record(world.event(None, "outside-1", "ended"))
    assert world.snapshot()["state_counts"]["outside_agr"] == {"working": 0, "waiting": 1}


# -- a start record counts only while its session can be alive -----------------

ENDS = ("the session ends", "its process ends")


def _end(world, end: str, pid: int) -> None:
    if end == "the session ends":
        world.session_end("s1")
    else:
        world.kill(pid)


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("closed, state", [(None, "abandoned"), ("done", "ungraded"), ("cancelled", "called_off")])
def test_a_start_record_counts_only_while_its_session_can_be_alive(world, closed, state, end):
    owner = world.process()["pid"]
    route = world.plan(session="s1", pid=owner)
    world.launch(route, "a1")
    if closed:
        world.close(route, closed)
    assert world.state_of(route) == "working"
    _end(world, end, owner)
    for limit in (None, 0):
        snap = world.snapshot(limit=limit)
        counts = snap["state_counts"]["states"]
        assert (counts["working"], counts[state], snap["running_verified_count"]) == (0, 1, 0)
    assert world.state_of(route) == state


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("planned", [True, False], ids=["a session that planned", "a session that never planned"])
def test_an_outside_agent_counts_only_while_its_session_can_be_alive(world, planned, end):
    owner = world.process()
    if planned:
        world.plan(session="s1", pid=owner["pid"])
    else:
        world.plan(session="other")  # the repository has routes, this session never planned one
        world.hook_process = owner
    world.start("out-1")
    assert world.outside_agents() == (1, 0)
    _end(world, end, owner["pid"])
    assert world.outside_agents() == (0, 0)
    assert world.snapshot()["unrouted_agents"] == []


@pytest.mark.parametrize("end", ENDS)
def test_an_outside_agent_waits_only_while_its_session_can_be_alive(world, end):
    owner = world.process()["pid"]
    world.plan(session="s1", pid=owner)
    world.record(world.event(None, "parked-1", "ended", reason="completed", resumable=True))
    assert world.outside_agents() == (0, 1)
    _end(world, end, owner)
    assert world.outside_agents() == (0, 0)
    assert world.snapshot()["waiting_unrouted_agents"] == []


def test_an_agent_that_runs_after_its_session_ended_counts_again(world):
    world.plan(session="s1")
    world.start("out-1")
    world.session_end("s1")
    time.sleep(1.1)  # records keep whole seconds
    world.start("out-1")  # the session was resumed
    assert world.outside_agents() == (1, 0)
    world.session_end("s1")
    assert world.outside_agents() == (0, 0)
    world.see(world.event(None, "out-1", "started", source="state:subagent-meta"))  # yet the runtime sees it run
    assert world.outside_agents() == (1, 0)


@pytest.mark.parametrize("link", ["hook", "scan"])
def test_the_route_of_an_agent_seen_after_its_session_ended_is_read_at_every_limit(world, link):
    route = world.plan(session="s1")
    started = world.event(route if link == "hook" else None, "seen-1", "started")
    world.record(started)
    world.session_end("s1")
    world.see({**started, "route_id": route, "source": "state:tasks"})  # yet the runtime sees it run
    for limit in (None, 0):
        counts = world.snapshot(limit=limit)["state_counts"]
        assert (counts["states"]["working"], counts["outside_agr"]["working"]) == (1, 0), limit


def test_a_late_launch_answer_of_antigravity_does_not_start_a_new_run(world):
    """The answer of invoke_subagent or swarm add can come after its agent ended (#379, #399)."""
    dead, live = world.dead_process(), world.process()
    cases = {  # settlement: (state, end not recorded, the starts after the recorded end as (second, source, process))
        "open": ("killed", False, [(3, "hook:PostToolUse:invoke_subagent", None)]),
        "open, swarm": ("killed", False, [(3, "hook:PostToolUse:swarm", None)]),
        "ended record": ("killed", False, [(3, "hook:PostToolUse:invoke_subagent", None)]),
        "done": ("ungraded", False, [(3, "hook:PostToolUse:invoke_subagent", None)]),
        "graded": ("clean", False, [(3, "hook:PostToolUse:invoke_subagent", None)]),
        "graded, swarm": ("clean", False, [(3, "hook:PostToolUse:swarm", dead)]),
        "graded, resumed": ("clean", True, [(3, "state:conversation_summaries", None)]),
        "open, resumed before the answer": (
            "working",
            False,
            [(2, "hook:SubagentStart", live), (3, "hook:PostToolUse:swarm", dead)],
        ),
    }
    routes = {}
    for number, (settlement, (_, _, starts)) in enumerate(cases.items()):
        route = routes[settlement] = world.plan(
            host="agy", session=f"s{number}", pid=live["pid"] if "resumed" in settlement else None
        )
        same = {"route_id": route, "agent": f"c{number}", "session": f"s{number}", "host": "agy"}
        world.record(world.event(
            **same, event="ended", reason="killed", at="2026-12-01T11:00:01Z",
            source="hook:PostToolUse:manage_subagents",
        ))
        for second, source, process in starts:
            started = world.event(
                **same, event="started", at=f"2026-12-01T11:00:0{second}Z", source=source
            )
            world.record({**started, "owner_process": process} if process else started)
        if settlement == "ended record":
            world.ended(route, "killed", ended_at="2026-12-01T11:00:01Z")
        elif settlement == "done":
            world.close(route, "done")
        elif settlement.startswith("graded"):
            world.grade(route, "clean")
    everything = world.snapshot(limit=None)
    assert world.snapshot(limit=0)["state_counts"] == everything["state_counts"]  # a bounded read loads fewer
    rows = {row["route_id"]: row for row in everything["routes"]}
    for settlement, (state, missing, _) in cases.items():
        row = rows[routes[settlement]]
        assert (row["state"], row["end_not_recorded"]) == (state, missing), settlement


def test_a_resumed_session_counts_as_long_as_its_new_process_lives(world):
    first = world.process()["pid"]
    route = world.plan(session="s1", pid=first)
    world.kill(first)
    world.hook_process = world.process()  # the same session, resumed
    world.launch(route, "a1")
    assert world.state_of(route) == "working"
    world.kill(world.hook_process["pid"])
    assert world.state_of(route) == "abandoned"


def test_a_wrapped_worker_goes_on_working_when_its_owner_ends(world):
    owner = world.process()["pid"]
    route = world.plan(session="s1", pid=owner)
    world.attach(route, worker_process=world.process())
    world.session_end("s1")
    world.kill(owner)
    assert world.state_of(route) == "working"


# -- list, show and --state --------------------------------------------------


def test_list_and_show_name_the_state(world):
    routes = {
        "working": working_by_a_start_record(world), "called_off": called_off(world),
        "interrupted": graded("interrupted")(world), "abandoned": abandoned_planning_process_gone(world),
        "switched": switched(world), "replaced": replaced(world), None: cancelled_and_graded(world),
    }
    lines = world.cli("list").splitlines()
    assert lines[0].split()[:2] == ["STATE", "OUTCOME"]
    for state, route in routes.items():
        line = next(line for line in lines if route in line)
        assert line.startswith((name_of(state) if state else "conflict") + " "), line
    doc = json.loads(world.cli("list", "--json"))
    assert {r["route_id"]: r["state"] for r in doc["routes"]} == {route: state for state, route in routes.items()}
    assert doc["state_counts"]["states"]["called_off"] == 1
    for word, state in (("called_off", "called_off"), ("called off", "called_off"), ("switched", "switched"),
                        ("replaced", "replaced"), ("abandoned", "abandoned"), ("working", "working")):
        found = json.loads(world.cli("list", "--json", "--state", word))["routes"]
        assert [r["route_id"] for r in found] == [routes[state]], word
    assert [r["route_id"] for r in json.loads(world.cli("list", "--json", "--state", "stale"))["routes"]] == [
        routes["abandoned"]
    ]
    assert "State: called off" in world.cli("show", routes["called_off"])


# -- the TUI -----------------------------------------------------------------


def drawn(widget) -> str:
    """The text a widget draws."""
    strips = widget.render_lines(Region(0, 0, widget.outer_size.width, widget.outer_size.height))
    return "\n".join("".join(segment.text for segment in strip) for strip in strips)


def words(widget) -> str:
    return " ".join(drawn(widget).split())


def _app(world, **kwargs):
    kwargs.setdefault("history_factory", lambda: world.snapshot())
    return build_app(lambda: world.snapshot(limit=0), refresh_interval=3600, probe_factory=None, **kwargs)


def _drive(app, size, body):
    async def run():
        async with app.run_test(size=size) as pilot:
            await settle(app, pilot)
            await body(pilot)

    asyncio.run(run())


@pytest.mark.parametrize("width", [80, 200])
def test_top_line_shows_the_main_numbers(world, width):
    working_by_a_start_record(world)
    waiting(world)
    finished(world)
    exited_with_status_zero(world)
    world.record(world.event(None, "outside-1", "started"))
    app = _app(world)

    async def quiet(pilot):
        line = words(app.query_one("#route-subject", Static))
        assert ("[ROUTES] · quotas (u) │ 1 working · 1 waiting · 1 finished · 1 exited · "
                "outside agr: 1 working · 0 waiting · all repos") in line
        for gone in ("routed", "reported", "need outcome", "observed", "failed", "killed", "unknown", "check"):
            assert gone not in line
        assert "history shown · h hide" in line

    _drive(app, (width, 30), quiet)
    failed_agent(world)
    killed_agent(world)
    unknown(world)
    cancelled_and_graded(world)
    app = _app(world)

    async def loud(pilot):
        line = words(app.query_one("#route-subject", Static))
        assert ("1 working · 1 waiting · 1 finished · 1 exited · 1 failed · 1 killed · 1 unknown · "
                "outside agr: 1 working · 0 waiting · ! check records (S) · all repos") in line

    _drive(app, (width, 30), loud)


@pytest.mark.parametrize("width", [80, 200])
def test_states_screen_adds_up_and_shows_the_agents_of_a_state(world, width):
    for arrange, _, _ in CASES:
        arrange(world)
    world.record(world.event(None, "outside-1", "started"))
    abandoned = {r["route_id"] for r in world.snapshot()["routes"] if r["state"] == "abandoned"}
    counts = _expected_counts(CASES)
    app = _app(world)

    async def body(pilot):
        await pilot.press("S")
        await settle(app, pilot)
        options = app.screen.query_one(OptionList)
        lines = [" ".join(line.split()) for line in drawn(options).splitlines()]
        text = "\n".join(lines)
        for state in STATES:
            shown = name_of(state).capitalize()
            assert any(line.startswith(f"{shown} {counts['states'][state]} ") for line in lines), (shown, text)
        for grade in GRADES:
            assert f"{grade.capitalize()}, end not recorded {counts['end_not_recorded'][grade]}" in text
        assert "Cancelled and graded 1" in text
        assert "Started outside agr" in text and "Working, outside agr 1" in text
        assert "Waiting, outside agr 0" in text
        title = words(app.screen.query_one("#states-title"))
        assert f"{len(CASES)} routes planned by agr" in title
        options.highlighted = options.get_option_index("planned:abandoned")
        await pilot.press("enter")
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        assert {str(row.key.value) for row in table.ordered_rows} == abandoned
        assert "Abandoned" in words(app.query_one("#route-subject", Static))

    _drive(app, (width, 200), body)


def test_state_filter_offers_the_names_of_the_states_screen(world):
    working_by_a_start_record(world)
    world.record(world.event(None, "outside-1", "started"))
    cancelled_and_graded(world)
    expired = expired_planning_process_gone(world)
    app = _app(world)

    async def body(pilot):
        table = app.query_one("#routes", DataTable)
        await pilot.press("s")
        await settle(app, pilot)
        options = app.screen.query_one("#filter-options", OptionList)
        offered = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
        assert offered == [
            "All states", *(name_of(s).capitalize() for s in STATES), "Cancelled and graded", "Started outside agr",
        ]
        app.screen.query_one("#filter-query", Input).value = "Expired"
        await pilot.pause()
        await pilot.press("enter")
        await settle(app, pilot)
        assert [str(row.key.value) for row in table.ordered_rows] == [expired]
        await pilot.press("s")
        await settle(app, pilot)
        app.screen.query_one("#filter-query", Input).value = "Working"
        await pilot.pause()
        await pilot.press("enter")
        await settle(app, pilot)
        assert table.row_count == 1  # only the route planned by agr
        await pilot.press("question_mark")
        await pilot.pause()
        keys = str(app.screen.query_one("#show-body", Static).render())
        assert "states screen" in keys and "outside agr" in keys

    _drive(app, (110, 40), body)


@pytest.mark.parametrize("width", [80, 160])
def test_outside_agents_stay_apart_on_the_main_screen(world, width):
    r_working = working_by_a_start_record(world)
    r_waiting = waiting(world)
    r_finished = finished(world)
    r_exited = exited_with_status_zero(world)
    planned_all = {r_working, r_waiting, r_finished, r_exited}
    # finished() keeps route_status="routed" (no close or route-ended record), so h hides only r_exited.
    planned_when_hidden = {r_working, r_waiting, r_finished}
    working_outside = ("out-w1", "out-w2")
    waiting_outside = ("out-idle-1", "out-idle-2", "out-idle-3")
    for agent_id in working_outside:
        world.record({**world.event(None, agent_id, "started"), "model": "outside-model-w"})
    for agent_id in waiting_outside:
        world.see({
            **world.event(None, agent_id, "ended", reason="completed", resumable=True, source="state:conversation"),
            "model": "outside-model-i",
        })

    text = world.cli("list")
    assert "outside agr: 2 working · 3 waiting (agr list --json names them)" in text
    assert "unrouted agent:" not in text
    for agent_id in (*working_outside, *waiting_outside):
        assert agent_id not in text
    doc = json.loads(world.cli("list", "--json"))
    assert doc["state_counts"]["outside_agr"] == {"working": 2, "waiting": 3}
    assert {a["agent_id"] for a in doc["unrouted_agents"]} == set(working_outside)
    assert {a["agent_id"] for a in doc["waiting_unrouted_agents"]} == set(waiting_outside)

    app = build_app(lambda: world.snapshot(), refresh_interval=3600, probe_factory=None)

    async def body(pilot):
        table = app.query_one("#routes", DataTable)

        def row_keys() -> set[str]:
            return {str(row.key.value) for row in table.ordered_rows}

        def outside_ids(ids: tuple[str, ...]) -> set[str]:
            return {k for k in row_keys() if any(f":{aid}:" in k for aid in ids)}

        async def pick_state(query: str) -> None:
            await pilot.press("s")
            await settle(app, pilot)
            app.screen.query_one("#filter-query", Input).value = query
            await pilot.pause()
            await pilot.press("enter")
            await settle(app, pilot)

        async def offered_models() -> list[str]:
            await pilot.press("m")
            await settle(app, pilot)
            options = app.screen.query_one("#filter-options", OptionList)
            models = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
            await pilot.press("escape")
            await pilot.pause()
            return models

        # Default (no filter), history shown then hidden.
        line = words(app.query_one("#route-subject", Static))
        assert "1 working · 1 waiting · 1 finished · 1 exited · outside agr: 2 working · 3 waiting · all repos" in line
        assert row_keys() == planned_all
        assert "showing 4/4 routes" in words(app.query_one("#route-status", Static))
        models = await offered_models()
        assert "claude-opus-5-5" in models
        assert "outside-model-w" not in models and "outside-model-i" not in models

        await pilot.press("h")
        await settle(app, pilot)
        assert "outside agr: 2 working · 3 waiting" in words(app.query_one("#route-subject", Static))
        assert row_keys() == planned_when_hidden
        assert "showing 3/4 routes" in words(app.query_one("#route-status", Static))

        # State filters Working and Waiting select only planned routes (history hidden and shown).
        await pick_state("Working")
        assert row_keys() == {r_working}
        assert "showing 1/4 routes" in words(app.query_one("#route-status", Static))
        await pilot.press("h")
        await settle(app, pilot)
        assert row_keys() == {r_working}
        assert "showing 1/4 routes" in words(app.query_one("#route-status", Static))

        await pick_state("Waiting")
        assert row_keys() == {r_waiting}
        assert "showing 1/4 routes" in words(app.query_one("#route-status", Static))
        await pilot.press("h")
        await settle(app, pilot)
        assert row_keys() == {r_waiting}
        assert "showing 1/4 routes" in words(app.query_one("#route-status", Static))

        # Started outside agr via s (history hidden and shown), and model picker offers only outside models.
        await pick_state("Started outside agr")
        assert table.row_count == 5
        assert outside_ids((*working_outside, *waiting_outside)) == row_keys()
        assert "showing 5/5 routes" in words(app.query_one("#route-status", Static))
        models = await offered_models()
        assert {"outside-model-w", "outside-model-i"} <= set(models)
        assert "claude-opus-5-5" not in models
        await pilot.press("h")
        await settle(app, pilot)
        assert table.row_count == 5
        assert outside_ids((*working_outside, *waiting_outside)) == row_keys()
        assert "showing 5/5 routes" in words(app.query_one("#route-status", Static))

        # Each outside line on the states screen (S), history shown and hidden.
        for option_id, expected in (("outside:working", working_outside), ("outside:waiting", waiting_outside)):
            await pilot.press("S")
            await settle(app, pilot)
            options = app.screen.query_one(OptionList)
            options.highlighted = options.get_option_index(option_id)
            await pilot.press("enter")
            await settle(app, pilot)
            assert table.row_count == len(expected)
            assert outside_ids(expected) == row_keys()
            assert f"showing {len(expected)}/5 routes" in words(app.query_one("#route-status", Static))
            await pilot.press("h")
            await settle(app, pilot)
            assert table.row_count == len(expected)
            assert outside_ids(expected) == row_keys()
            assert f"showing {len(expected)}/5 routes" in words(app.query_one("#route-status", Static))

    _drive(app, (width, 40), body)


@pytest.mark.parametrize("width", [80, 160])
def test_no_outside_agents_shows_no_outside_part(world, width):
    working_by_a_start_record(world)
    assert "outside agr" not in world.cli("list")
    doc = json.loads(world.cli("list", "--json"))
    assert doc["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}
    assert doc["unrouted_agents"] == [] and doc["waiting_unrouted_agents"] == []
    app = _app(world)

    async def body(pilot):
        line = words(app.query_one("#route-subject", Static))
        assert "1 working · 0 waiting · 0 finished · 0 exited · all repos" in line
        assert "outside agr" not in line
        assert "showing 1/1 routes" in words(app.query_one("#route-status", Static))
        await pilot.press("s")
        await settle(app, pilot)
        app.screen.query_one("#filter-query", Input).value = "Started outside agr"
        await pilot.pause()
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.query_one("#routes", DataTable).row_count == 0
        assert "showing 0/0 routes" in words(app.query_one("#route-status", Static))
        assert "no matching routes" in words(app.query_one("#route-detail", Static))

    _drive(app, (width, 30), body)


def _finish(world, count: int) -> None:
    for _ in range(count):
        route = world.plan()
        _started_and_ended(world, route, f"done-{world.planned}")


def test_the_states_screen_follows_the_data_and_keeps_the_marked_state(world):
    _finish(world, 1)
    app = _app(world)

    async def body(pilot):
        await pilot.press("S")
        await settle(app, pilot)
        options = app.screen.query_one(OptionList)
        options.highlighted = options.get_option_index("planned:finished")
        _finish(world, 2)
        world.plan()
        app.action_refresh()
        await settle(app, pilot)
        lines = [" ".join(line.split()) for line in drawn(options).splitlines()]
        assert any(line.startswith("Finished 3 ") for line in lines), lines
        assert any(line.startswith("Planned 1 ") for line in lines), lines
        assert "4 routes planned by agr" in words(app.screen.query_one("#states-title"))
        assert options.get_option_at_index(options.highlighted).id == "planned:finished"

    _drive(app, (110, 60), body)


def test_the_filter_picker_names_each_state_once_after_the_states_screen(world):
    finished(world)
    app = _app(world)

    async def body(pilot):
        await pilot.press("S")
        await settle(app, pilot)
        states = app.screen.query_one(OptionList)
        states.highlighted = states.get_option_index("planned:clean")
        await pilot.press("enter")
        await settle(app, pilot)
        await pilot.press("s")
        await settle(app, pilot)
        options = app.screen.query_one("#filter-options", OptionList)
        offered = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
        assert len(offered) == len(set(offered)), offered
        assert str(options.get_option_at_index(options.highlighted).prompt) == "Clean"

    _drive(app, (110, 40), body)


def test_a_state_list_says_how_many_of_its_agents_are_not_shown(world):
    for number in range(5):  # settled routes, which the list bounds, unlike open ones
        route = world.plan()
        _started_and_ended(world, route, f"done-{number}")
        world.ended(route, "completed")
    app = _app(world, limit=2)

    async def body(pilot):
        await pilot.press("S")
        await settle(app, pilot)
        options = app.screen.query_one(OptionList)
        options.highlighted = options.get_option_index("planned:finished")
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.query_one("#routes", DataTable).row_count == 2
        assert words(app.query_one("#route-status", Static)).startswith("3 older routes not shown · ")

    _drive(app, (80, 30), body)


def test_the_states_list_is_drawn_on_plain_white(world):
    finished(world)
    app = _app(world)

    async def body(pilot):
        await pilot.press("S")
        await settle(app, pilot)
        region = app.screen.query_one(OptionList).region
        backgrounds = {
            app.screen.get_style_at(x, y).bgcolor.triplet.hex
            for x in range(region.x, region.right) for y in range(region.y, region.bottom)
        }
        assert backgrounds <= {"#ffffff", "#111111"}, backgrounds  # the marked row is black

    _drive(app, (110, 40), body)


def every_state_and_marked_outcome(world) -> list[dict]:
    """Synthetic rows with every state and every outcome with every mark."""
    planned(world)
    template = world.snapshot()["routes"][0]
    rows = []

    def row(**fields):
        rows.append({**template, "route_id": f"route-{len(rows):012d}", "needs_review": False, **fields})

    for state in STATES:
        row(state=state, outcome=None)
        row(state=state, outcome=None, needs_review=True)
    for outcome in (*GRADES, "unscored"):
        for source in ("matched_receipt", "mismatched_receipt"):
            for contradictions in ([], ["cancelled_and_graded"]):
                state = None if contradictions else (outcome if outcome in GRADES else "ungraded")
                row(state=state, outcome=outcome, outcome_source=source, contradictions=contradictions)
    row(state=None, outcome=None, route_status=None, status="unrouted", unrouted_agent=False)
    return rows


def cells_of(entry: dict) -> tuple[str, str]:
    """The expected STATE and OUTCOME words of a row."""
    state = entry["state"]
    if state:
        state_cell = name_of(state) + ("*" if entry["needs_review"] else "")
    else:
        state_cell = "conflict" if entry.get("contradictions") else "—"
    mark = ("!" if entry.get("outcome_source") == "mismatched_receipt" else "") + (
        "?" if entry.get("contradictions") else "")
    return state_cell, (entry["outcome"] + mark if entry["outcome"] else "—")


def test_list_prints_every_state_and_marked_outcome_whole(world, monkeypatch):
    rows = every_state_and_marked_outcome(world)
    snap = {**world.snapshot(), "routes": rows}
    monkeypatch.setattr(Router, "snapshot", lambda self, **kwargs: snap)
    lines = world.cli("list", "--all").splitlines()
    for entry in rows:
        line = next(line for line in lines if entry["route_id"] in line)
        state_cell, outcome_cell = cells_of(entry)
        assert line.startswith(f"{state_cell:<12} {outcome_cell} "), line


@pytest.mark.parametrize("width", [80, 200])
def test_every_state_and_marked_outcome_is_drawn_whole(world, width):
    rows = every_state_and_marked_outcome(world)
    snap = {**world.snapshot(), "routes": rows}
    app = build_app(lambda: snap, refresh_interval=3600, probe_factory=None, limit=None)

    async def body(pilot):
        table = app.query_one("#routes", DataTable)
        assert table.virtual_size.width <= table.size.width
        lines = drawn(table).splitlines()
        assert lines[0].split()[:2] == ["STATE", "OUTCOME"]
        for index, entry in enumerate(rows):
            state_cell, outcome_cell = (cell.plain for cell in table.get_row(entry["route_id"])[:2])
            assert (state_cell, outcome_cell) == cells_of(entry)
            line = lines[index + 1]
            assert line[1:].startswith(state_cell + " ")
            assert outcome_cell in line and "…" not in line[: line.index(outcome_cell) + len(outcome_cell)]

    _drive(app, (width, len(rows) + 30), body)
