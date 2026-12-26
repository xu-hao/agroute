"""Public dashboard interaction and exact worker message sources (#219)."""

from __future__ import annotations

from copy import deepcopy
import json

import pytest

textual = pytest.importorskip("textual")

from agroute.exec_channel import new_channel_meta, write_channel_meta
from agroute.message_log import MISSING, read_agent_messages
from agroute.tui import build_app
from test_tui import _make_snapshot
from textual.widgets import DataTable, Input, OptionList, Static
from tui_helpers import settle


@pytest.mark.asyncio
async def test_active_agent_picker_scope_and_bound_live_log():
    snapshot = _make_snapshot()
    running = snapshot["routes"][0]
    running.update(run_state="running", run_evidence="deterministic", agent_id="worker-1", running_verified=True,
                   state="working")
    snapshot["routes"][1].update(run_state="planned")
    snapshot["unrouted_agents"] = [
        {"host": "agy", "agent_id": "child-1", "repository": "example-project",
         "repository_id": "repo-example", "state_root": "/tmp/fixture", "model": "gemini-4"},
        {"host": "claude", "agent_id": "child-2", "repository": "other-project",
         "repository_id": "repo-other", "model": "opus"},
    ]
    content = {"worker-1": "ASSISTANT\nfirst", "child-1": "USER\nhello"}
    seen = []

    def load(row):
        identity = row.get("agent_id")
        seen.append(identity)
        return content.get(identity, MISSING)

    app = build_app(lambda: deepcopy(snapshot), message_loader=load, refresh_interval=60)
    async with app.run_test(size=(110, 28)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        await pilot.press("s")
        await pilot.pause()
        query = app.screen.query_one("#filter-query", Input)
        query.value = "Working"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 1
        assert "· Working ·" in str(app.query_one("#route-subject", Static).render())
        assert [str(r.key.value) for r in table.ordered_rows] == [running["route_id"]]
        await pilot.press("p")
        await pilot.pause()
        offered_repos = [str(opt.prompt) for opt in app.screen.query_one("#filter-options", OptionList).options]
        assert not any("other-project" in label for label in offered_repos)
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("g")
        await settle(app, pilot)
        assert "ASSISTANT\nfirst" in str(app.screen.query_one("#show-body", Static).render())
        content["worker-1"] = "ASSISTANT\nsecond"
        running.update(run_state="ended", running_verified=False, state="finished")
        app.action_refresh()
        await settle(app, pilot)
        await pilot.press("r")
        await settle(app, pilot)
        assert "ASSISTANT\nsecond" in str(app.screen.query_one("#show-body", Static).render())
        assert seen == ["worker-1", "worker-1"]
        await pilot.press("escape")
        await pilot.pause()
        assert table.row_count == 0
        await pilot.press("s")
        await pilot.pause()
        app.screen.query_one("#filter-query", Input).value = "Started outside agr"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 2
        await pilot.press("p")
        await pilot.pause()
        app.screen.query_one("#filter-query", Input).value = "example-project"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 1
        await pilot.press("m")
        await pilot.pause()
        app.screen.query_one("#filter-query", Input).value = "gemini-4"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 1
        await pilot.press("g")
        await settle(app, pilot)
        assert "USER\nhello" in str(app.screen.query_one("#show-body", Static).render())
        await pilot.press("escape", "u")
        await pilot.pause()
        assert app.query_one("#quotas", DataTable).display
        await pilot.press("tab")
        await pilot.pause()
        assert table.display


def test_exact_worker_sources_and_missing_state(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    out = tmp_path / "captured.jsonl"
    out.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "worker answer"}}) + "\n")
    route = "route-aaaaaaaaaaaa"
    meta = new_channel_meta(route, "codex", ["codex", "exec"], cwd=None,
                            output_file=str(out), stderr_file=None, socket_path=None,
                            steerable=False, reason=None, session_id=None)
    write_channel_meta(state, route, meta)
    row = {"route_id": route, "state_root": str(state), "execution_mode": "cli",
           "target_agent": "codex", "owner_session": {"session_id": "coordinator"}}
    assert "ASSISTANT\nworker answer" in read_agent_messages(row)
    assert "coordinator" not in read_agent_messages(row)
    codex_home = tmp_path / "codex-home"
    session_file = codex_home / "sessions" / "2026" / "12" / "11" / "rollout-2026-12-11-worker-session.jsonl"
    session_file.parent.mkdir(parents=True)
    session_file.write_text(json.dumps({"type": "response_item", "timestamp": "2026-12-11T12:10:00Z",
                                        "payload": {"type": "message", "role": "user",
                                                    "content": [{"type": "input_text", "text": "worker prompt"}]}}) + "\n")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    meta["session_id"] = "worker-session"
    write_channel_meta(state, route, meta)
    transcript_body = read_agent_messages(row)
    assert "USER\nworker prompt" in transcript_body
    assert "worker answer" not in transcript_body
    session_file.unlink()
    assert "ASSISTANT\nworker answer" in read_agent_messages(row)
    out.unlink()
    assert read_agent_messages(row) == MISSING

    projects = tmp_path / "claude" / "projects"
    worker = projects / "project" / "session" / "subagents" / "agent-child.jsonl"
    worker.parent.mkdir(parents=True)
    worker.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-11T12:00:00Z",
                                  "message": {"content": [{"type": "text", "text": "child reply"}]}}) + "\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    native = {"target_agent": "claude", "agent_id": "child", "owner_session_id": "session"}
    assert "[2026-12-11T12:00:00Z] ASSISTANT\nchild reply" in read_agent_messages(native)
    native["agent_id"] = "another-child"
    assert read_agent_messages(native) == MISSING

    agy = tmp_path / "agy"
    monkeypatch.setenv("AGROUTE_AGY_STATE_DIR", str(agy))
    transcript = agy / "brain" / "child" / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "agy reply"}) + "\n")
    agy_row = {"route_id": "agent:agy:child:repo", "execution_mode": "native",
               "unrouted_agent": True, "target_agent": "agy", "agent_id": "child",
               "repository_id": "repo", "repository": "fixture"}
    assert "ASSISTANT\nagy reply" in read_agent_messages(agy_row)


@pytest.mark.asyncio
async def test_message_modal_refreshes_on_schedule_without_reselecting_worker():
    snapshot = _make_snapshot()
    snapshot["routes"][0]["agent_id"] = "scheduled-worker"
    response = ["first response"]
    app = build_app(lambda: deepcopy(snapshot), message_loader=lambda _row: response[0],
                    refresh_interval=0.05)
    async with app.run_test(size=(100, 26)) as pilot:
        await settle(app, pilot)
        await pilot.press("g")
        await settle(app, pilot)
        assert "first response" in str(app.screen.query_one("#show-body", Static).render())
        response[0] = "later response"
        for _ in range(200):
            if "later response" in str(app.screen.query_one("#show-body", Static).render()):
                break
            await pilot.pause(0.05)
        assert "later response" in str(app.screen.query_one("#show-body", Static).render())
