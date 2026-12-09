"""Behavioral tests for Claude Code native subagent tracking (#197): hooks, runtime state and scan."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from agroute import Router
from agroute.adapters import get_adapter
from agroute.cli import main
from agroute.route_store import read_route_records

SESSION = "11111111-aaaa-bbbb-cccc-222222222222"
OTHER_SESSION = "99999999-aaaa-bbbb-cccc-222222222222"
PROJECT = "-work-project"
TOKEN = "route-0123456789ab"


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "isolated-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    for var in ("AGROUTE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git" / "howhard").mkdir(parents=True)
    cfg = root / "agroute.toml"
    cfg.write_text(
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    router = Router(cfg, project=root, include_user_config=False)
    router.usage_set(
        "claude",
        session_used_pct=10.0,
        session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    # Creates routes.sqlite3 so hooks treat the repository as a candidate store.
    plan = router.plan(
        "claude",
        {"decision_id": "a" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        prompt="native worker",
        session_id=SESSION,
        now="2026-12-01T00:01:00Z",
    )
    return root, cfg, router, plan["route_id"]


def _hook(monkeypatch, capsys, repo, event: str, payload: dict) -> dict:
    root, cfg = repo[0], repo[1]
    payload = {"session_id": SESSION, "cwd": str(root), **payload}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = main(["hook", event, "--host", "claude", "--config", str(cfg), "--no-user-config"])
    out = capsys.readouterr().out.strip()
    assert rc == 0
    return json.loads(out) if out else {}


def _events(repo) -> list[dict]:
    return [
        r
        for r in read_route_records(repo[2].config.state_root)
        if r.get("format") == "agroute-agent-event-v1"
    ]


def _summary(repo) -> list[tuple]:
    return [(e["agent_id"], e["event"], e["reason"], e["source"]) for e in _events(repo)]


def _agent_post(status: str, agent_id: str = "a1", **extra) -> dict:
    return {
        "tool_name": "Agent",
        "tool_input": {
            "model": "opus",
            "prompt": f"do the work\nagroute-route: {TOKEN}\n",
            "run_in_background": status == "async_launched",
        },
        "tool_response": {
            "status": status,
            "agentId": agent_id,
            "resolvedModel": "claude-opus-5-5",
            "description": "worker",
            **extra,
        },
    }


def test_async_launch_then_subagent_stop(repo, monkeypatch, capsys):
    _hook(monkeypatch, capsys, repo, "post-tool", _agent_post("async_launched"))
    started = _events(repo)
    assert [(e["event"], e["agent_id"], e["owner_session_id"], e["host"]) for e in started] == [
        ("started", "a1", SESSION, "claude")
    ]
    assert started[0]["route_id"] == TOKEN
    assert started[0]["model"] == "claude-opus-5-5"
    assert started[0]["source"] == "hook:PostToolUse:Agent"

    out = _hook(monkeypatch, capsys, repo, "subagent-stop", {"agent_id": "a1", "agent_type": "general-purpose"})
    assert out == {}
    assert _summary(repo)[-1] == ("a1", "ended", "completed", "hook:SubagentStop")


def test_synchronous_completion_emits_started_and_ended(repo, monkeypatch, capsys):
    _hook(monkeypatch, capsys, repo, "post-tool", _agent_post("completed", "sync1"))
    assert [(e["event"], e["reason"]) for e in _events(repo)] == [("started", None), ("ended", "completed")]
    assert {e["route_id"] for e in _events(repo)} == {TOKEN}


def test_task_stop_kills_known_agent_only(repo, monkeypatch, capsys):
    _hook(monkeypatch, capsys, repo, "post-tool", _agent_post("async_launched", "k1"))
    _hook(monkeypatch, capsys, repo, "post-tool", {"tool_name": "TaskStop", "tool_input": {"task_id": "bash-task"}})
    assert [e["event"] for e in _events(repo)] == ["started"]
    _hook(monkeypatch, capsys, repo, "post-tool", {"tool_name": "TaskStop", "tool_input": {"task_id": "k1"}})
    assert _summary(repo)[-1] == ("k1", "ended", "killed", "hook:PostToolUse:TaskStop")


def test_side_agent_and_unknown_ids_are_ignored(repo, monkeypatch, capsys):
    _hook(monkeypatch, capsys, repo, "post-tool", _agent_post("async_launched", "a1"))
    _hook(monkeypatch, capsys, repo, "subagent-stop", {"agent_id": "a1", "agent_type": ""})
    _hook(monkeypatch, capsys, repo, "subagent-stop", {"agent_id": "never-launched", "agent_type": "Explore"})
    assert [e["event"] for e in _events(repo)] == ["started"]


def test_agent_completion_no_longer_closes_the_newest_route_by_model(repo, monkeypatch, capsys):
    _hook(monkeypatch, capsys, repo, "post-tool", _agent_post("completed", "m1", resolvedModel="claude-opus-5-5"))
    assert repo[2].show_route(repo[3], all_repos=False)["route_status"] == "routed"
    assert not any(r.get("reason") == "agent_complete" for r in read_route_records(repo[2].config.state_root))


def test_subagent_start_records_started_but_not_side_agents(repo, monkeypatch, capsys):
    _hook(monkeypatch, capsys, repo, "subagent-start", {"agent_id": "s1", "agent_type": "Explore"})
    _hook(monkeypatch, capsys, repo, "subagent-start", {"agent_id": "side", "agent_type": ""})
    assert _summary(repo) == [("s1", "started", None, "hook:SubagentStart")]


def test_failed_or_errored_tool_response_emits_nothing(repo, monkeypatch, capsys):
    bad = _agent_post("async_launched", "e1")
    bad["tool_response"]["is_error"] = True
    _hook(monkeypatch, capsys, repo, "post-tool", bad)
    _hook(monkeypatch, capsys, repo, "post-tool", _agent_post("weird-status", "e2"))
    assert _events(repo) == []


def test_hooks_json_registers_agent_lifecycle_events():
    data = json.loads((Path(__file__).resolve().parents[1] / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    hooks = data["hooks"]
    matcher = hooks["PostToolUse"][0]["matcher"]
    import re

    assert re.fullmatch(matcher, "Agent") and re.fullmatch(matcher, "TaskStop")
    assert hooks["SubagentStop"][0]["hooks"][0]["command"] == "agr hook subagent-stop --host claude"
    assert hooks["SubagentStart"][0]["hooks"][0]["command"] == "agr hook subagent-start --host claude"


# -- tracker over fixture runtime state -------------------------------------------------------


class _Runtime:
    def __init__(self, tmp_path: Path) -> None:
        self.projects = tmp_path / "rt" / "projects"
        self.tasks = tmp_path / "rt" / "tmp" / "claude-1000"
        self.proc = tmp_path / "rt" / "proc"
        (self.proc / "sys" / "kernel" / "random").mkdir(parents=True)
        (self.proc / "sys" / "kernel" / "random" / "boot_id").write_text("boot-1\n", encoding="utf-8")
        self.state = tmp_path / "rt" / "state"

    def meta(self, agent_id: str, session: str = SESSION, **fields) -> Path:
        sub = self.projects / PROJECT / session / "subagents"
        sub.mkdir(parents=True, exist_ok=True)
        body = {"toolUseId": f"toolu_{agent_id}", "description": "w", "model": "opus", "requestShape": "background"}
        body.update(fields)
        path = sub / f"agent-{agent_id}.meta.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def transcript(self, session: str = SESSION) -> Path:
        path = self.projects / PROJECT / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def notify(self, ident: str, status: str, session: str = SESSION, newline: bool = True) -> None:
        text = (
            f"<task-notification>\n<task-id>{ident}</task-id>\n<tool-use-id>toolu_{ident}</tool-use-id>\n"
            f"<status>{status}</status>\n</task-notification>"
        )
        line = json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": text}]}})
        with self.transcript(session).open("a", encoding="utf-8") as handle:
            handle.write(line + ("\n" if newline else ""))

    def claude_process(self, pid: int, session: str | None) -> None:
        pdir = self.proc / str(pid)
        (pdir / "fd").mkdir(parents=True)
        (pdir / "stat").write_text(f"{pid} (claude) S 1 " + "0 " * 17 + "4242 0 0\n", encoding="utf-8")
        (pdir / "comm").write_text("claude\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"claude\x00")
        if session is not None:
            target = self.tasks / PROJECT / session / "tasks"
            os.symlink(str(target), pdir / "fd" / "30")

    def tracker(self):
        return get_adapter("claude").native_agent_tracker(
            projects_dir=self.projects, tasks_root=self.tasks, proc_root=self.proc, state_root=self.state
        )


@pytest.fixture
def runtime(tmp_path):
    return _Runtime(tmp_path)


def _by_agent(events: list[dict]) -> dict[str, list[tuple]]:
    out: dict[str, list[tuple]] = {}
    for e in events:
        assert e["format"] == "agroute-agent-event-v1" and e["host"] == "claude"
        out.setdefault(e["agent_id"], []).append((e["event"], e["reason"], e["source"]))
    return out


def test_scan_backstops_missed_hooks_from_runtime_state(runtime):
    runtime.meta("done", finished=True)
    runtime.meta("noted")
    runtime.meta("killed")
    runtime.meta("running")
    runtime.notify("noted", "completed")
    runtime.notify("killed", "killed")
    runtime.claude_process(100, SESSION)
    events = _by_agent(runtime.tracker().scan([SESSION]))
    assert events["done"][-1] == ("ended", "completed", "state:subagent-meta")
    assert events["noted"][-1] == ("ended", "completed", "state:task-notification")
    assert events["killed"][-1] == ("ended", "killed", "state:task-notification")
    assert events["running"] == [("started", None, "state:subagent-meta")]


def test_scan_matches_notification_by_tool_use_id(runtime):
    runtime.meta("agentx")
    runtime.transcript().write_text(
        "<task-notification><task-id>zzz</task-id><tool-use-id>toolu_agentx</tool-use-id>"
        "<status>failed</status></task-notification>\n",
        encoding="utf-8",
    )
    runtime.claude_process(100, SESSION)
    assert _by_agent(runtime.tracker().scan([SESSION]))["agentx"][-1][:2] == ("ended", "failed")


def test_scan_reports_owner_gone_when_no_live_claude_holds_the_session(runtime):
    runtime.meta("orphan")
    runtime.claude_process(100, OTHER_SESSION)  # a different session's live claude
    events = _by_agent(runtime.tracker().scan([SESSION]))
    assert events["orphan"][-1] == ("ended", "owner_gone", "process")
    runtime.claude_process(101, SESSION)
    events = _by_agent(runtime.tracker().scan([SESSION]))
    assert events["orphan"] == [("started", None, "state:subagent-meta")]


def test_scan_does_not_guess_owner_gone_when_proc_is_unreadable(runtime, tmp_path):
    runtime.meta("unknown")
    events = _by_agent(
        get_adapter("claude")
        .native_agent_tracker(
            projects_dir=runtime.projects, tasks_root=runtime.tasks, proc_root=tmp_path / "no-proc"
        )
        .scan([SESSION])
    )
    assert events["unknown"] == [("started", None, "state:subagent-meta")]


def test_scan_ignores_unrecognized_formats(runtime):
    sub = runtime.projects / PROJECT / SESSION / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-garbage.meta.json").write_text("not json", encoding="utf-8")
    (sub / "agent-nolink.meta.json").write_text(json.dumps({"description": "x"}), encoding="utf-8")
    (sub / "agent-badfin.meta.json").write_text(
        json.dumps({"toolUseId": "t", "finished": "yes"}), encoding="utf-8"
    )
    (sub / "agent-list.meta.json").write_text("[]", encoding="utf-8")
    runtime.transcript().write_text(
        "<task-notification><task-id>nolink</task-id><status>exploded</status></task-notification>\n",
        encoding="utf-8",
    )
    assert runtime.tracker().scan([SESSION]) == []


def test_scan_only_covers_requested_sessions(runtime):
    runtime.meta("mine")
    runtime.meta("theirs", session=OTHER_SESSION)
    runtime.claude_process(100, SESSION)
    runtime.claude_process(101, OTHER_SESSION)
    assert set(_by_agent(runtime.tracker().scan([{"host": "claude", "session_id": SESSION}]))) == {"mine"}
    assert runtime.tracker().scan([{"host": "codex", "session_id": SESSION}]) == []
    assert runtime.tracker().scan(["../escape"]) == []


def test_transcripts_are_read_incrementally_from_a_stored_offset(runtime):
    runtime.meta("inc")
    runtime.claude_process(100, SESSION)
    runtime.notify("other", "completed")
    first = runtime.tracker()
    assert _by_agent(first.scan([SESSION]))["inc"] == [("started", None, "state:subagent-meta")]
    stored = json.loads((runtime.state / "claude-native-tracker.json").read_text(encoding="utf-8"))
    transcript = str(runtime.transcript())
    assert stored["transcripts"][transcript]["offset"] == runtime.transcript().stat().st_size

    # The earlier bytes are never re-read: corrupt them in place (same size) and a new tracker
    # still resumes from the stored offset and sees only the appended notification.
    data = runtime.transcript().read_bytes()
    runtime.transcript().write_bytes(b"x" * (len(data) - 1) + b"\n")
    runtime.notify("inc", "killed")
    second = runtime.tracker()
    assert _by_agent(second.scan([SESSION]))["inc"][-1][:2] == ("ended", "killed")

    # A partial trailing line is not consumed until its newline arrives.
    runtime.meta("late")
    runtime.notify("late", "completed", newline=False)
    third = runtime.tracker()
    assert _by_agent(third.scan([SESSION]))["late"] == [("started", None, "state:subagent-meta")]
    with runtime.transcript().open("a", encoding="utf-8") as handle:
        handle.write("\n")
    assert _by_agent(runtime.tracker().scan([SESSION]))["late"][-1][:2] == ("ended", "completed")


def test_truncated_transcript_resets_the_offset(runtime):
    runtime.meta("t1")
    runtime.claude_process(100, SESSION)
    runtime.notify("pad" * 50, "completed")
    runtime.tracker().scan([SESSION])
    runtime.transcript().write_text("", encoding="utf-8")
    runtime.notify("t1", "failed")
    assert _by_agent(runtime.tracker().scan([SESSION]))["t1"][-1][:2] == ("ended", "failed")


def test_claude_adapter_exposes_a_tracker():
    assert get_adapter("claude").native_agent_tracker() is not None
