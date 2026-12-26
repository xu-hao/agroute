"""Public route tracking flows across host state, CLI, snapshots, and Textual."""

from __future__ import annotations

from contextlib import closing
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import zstandard as zstd

import pytest

from agroute import Router, get_adapter
from agroute.cli import main
from agroute.route_store import append_route_records
from agroute.tui import build_app
from textual.widgets import DataTable, Input, Static
from tui_helpers import settle


pytestmark = pytest.mark.skipif(not Path("/proc/locks").is_file(), reason="requires Linux flocks")
ROOT = "01a261aa-ec4a-7082-a793-000000000001"
AGY_ROOT = "11111111-0000-4000-8000-000000000001"
RUN = "CASCADE_RUN_STATUS_RUNNING"
IDLE = "CASCADE_RUN_STATUS_IDLE"


class World:
    def __init__(self, root: Path, monkeypatch, capsys):
        self.root, self.capsys = root, capsys
        self.baseline = set(root.iterdir())
        self.original_cwd = Path.cwd()
        self.repo = root / "repo"
        (self.repo / ".git" / "howhard").mkdir(parents=True)
        self.cfg = self.repo / "agroute.toml"
        self.cfg.write_text(
            '[agents.codex]\nplan = "plus-20"\n'
            '[[agents.codex.native_candidates]]\nmodel = "gpt-5.4"\neffort = "high"\n'
            '[[agents.codex.cli_candidates]]\nmodel = "gpt-5.4"\neffort = "high"\n'
            '[agents.agy]\nplan = "ultra-200"\n'
            '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n'
            '[[agents.agy.cli_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n'
            '[agents.claude]\nplan = "max_20x"\n'
            '[[agents.claude.native_candidates]]\nmodel = "claude-opus-4-6"\neffort = "high"\n', encoding="utf-8")
        self.home = root / "home"
        self.home.mkdir()
        self.codex = root / "codex"
        self.agy = root / "agy"
        self.claude = root / "claude"
        self.spool = root / "spool"
        self.tmp = root / "tmp"
        self.tmp.mkdir()
        for key, value in {
            "HOME": self.home, "XDG_CONFIG_HOME": root / "config", "XDG_DATA_HOME": root / "data",
            "XDG_STATE_HOME": root / "state", "XDG_CACHE_HOME": root / "cache",
            "CODEX_HOME": self.codex, "AGROUTE_CODEX_STATE_DIR": self.codex,
            "AGROUTE_AGY_STATE_DIR": self.agy, "CLAUDE_CONFIG_DIR": self.claude,
            "AGROUTE_SPOOL_DIR": self.spool, "TMPDIR": self.tmp,
            # Relative socket paths resolve beneath the test repo and fit AF_UNIX's limit.
            "XDG_RUNTIME_DIR": ".",
        }.items():
            monkeypatch.setenv(key, str(value))
        monkeypatch.chdir(self.repo)
        self.router = Router(self.cfg, project=self.repo, include_user_config=False)
        self.flags = ["--config", str(self.cfg), "--no-user-config"]
        for host in ("codex", "agy", "claude"):
            self.router.usage_set(host, session_used_pct=10.0,
                session_reset_at="2026-12-13T23:00:00Z", weekly_used_pct=10.0,
                weekly_reset_at="2026-12-19T00:00:00Z", now="2026-12-13T09:00:00Z")
        self.procs: list[subprocess.Popen] = []
        self.fds: list[int] = []
        self.seq = 0
        self._codex_db()
        self._agy_db()
        # An indexed proc tree exposes only the test process and its real kernel locks.
        # This avoids unrelated inaccessible host PIDs during fdinfo fallback.
        proc = root / "proc"
        proc.mkdir()
        (proc / "locks").symlink_to("/proc/locks")
        (proc / "self").symlink_to("/proc/self", target_is_directory=True)
        (proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}", target_is_directory=True)
        from agroute.native_agy import AgyNativeTracker
        from agroute.native_claude import ClaudeNativeTracker
        from agroute.native_codex import CodexNativeTracker
        for cls in (CodexNativeTracker, AgyNativeTracker):
            original = cls.__init__
            def scoped_init(tracker, state_dir=None, *, proc_root=None, _orig=original):
                _orig(tracker, state_dir, proc_root=proc_root or proc)
            monkeypatch.setattr(cls, "__init__", scoped_init)
        orig_claude = ClaudeNativeTracker.__init__
        def scoped_claude(tracker, *, proc_root=None, **kwargs):
            orig_claude(tracker, proc_root=proc_root or proc, **kwargs)
        monkeypatch.setattr(ClaudeNativeTracker, "__init__", scoped_claude)

    def _codex_db(self):
        self.codex.mkdir()
        (self.codex / "thread-writer-locks").mkdir()
        (self.codex / "sessions" / "2026" / "12" / "13").mkdir(parents=True)
        self.state_db = self.codex / "state_5.sqlite"
        self.history_db = self.codex / "thread_history_1.sqlite"
        with closing(sqlite3.connect(self.state_db)) as db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, source TEXT NOT NULL, model TEXT, reasoning_effort TEXT, archived INTEGER NOT NULL DEFAULT 0, cwd TEXT NOT NULL DEFAULT '', agent_path TEXT, agent_nickname TEXT, agent_role TEXT)")
            db.commit()
        with closing(sqlite3.connect(self.history_db)) as db:
            db.execute("CREATE TABLE thread_turns (thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, rollout_ordinal INTEGER NOT NULL, status TEXT NOT NULL, started_at INTEGER, completed_at INTEGER, duration_ms INTEGER)")
            db.commit()

    def _agy_db(self):
        self.agy.mkdir()
        (self.agy / "presence").mkdir()
        self.agy_db = self.agy / "conversation_summaries.db"
        with closing(sqlite3.connect(self.agy_db)) as db:
            db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT "", step_count INTEGER NOT NULL DEFAULT 0, last_modified_time TEXT NOT NULL, status TEXT NOT NULL DEFAULT "", agent_name TEXT NOT NULL DEFAULT "", parent_conversation_id TEXT NOT NULL DEFAULT "", nesting_depth INTEGER NOT NULL DEFAULT 0, not_fully_idle INTEGER NOT NULL DEFAULT 0, killed INTEGER NOT NULL DEFAULT 0)')
            db.commit()

    def cli(self, *args, payload=None):
        old = sys.stdin
        if payload is not None:
            sys.stdin = io.StringIO(json.dumps(payload) if isinstance(payload, dict) else payload)
        try:
            code = main([*args, *self.flags])
        finally:
            sys.stdin = old
        captured = self.capsys.readouterr()
        assert code == 0, captured.err
        try:
            return json.loads(captured.out)
        except ValueError:
            return captured.out

    def call_config(self, config, *args, payload=None):
        old = sys.stdin
        if payload is not None:
            sys.stdin = io.StringIO(json.dumps(payload))
        try:
            code = main([*args, "--config", str(config), "--no-user-config"])
        finally:
            sys.stdin = old
        captured = self.capsys.readouterr()
        assert code == 0, captured.err
        try:
            return json.loads(captured.out)
        except ValueError:
            return captured.out

    def plan(self, host, target=None, *, session=None, prompt="Do the task", role="Worker", repo=None, review=False):
        self.seq += 1
        target = target or host
        model = {"codex": "gpt-5.4", "agy": "gemini-4-carbon-high", "claude": "claude-opus-4-6"}[target]
        decision = self.root / f"decision-{self.seq}.json"
        decision.write_text(json.dumps({"decision_id": f"{self.seq:064x}", "needs_review": review,
                                        "chosen": {"model": f"{target}/{model}", "effort": "high"}}))
        args = ["plan", "--host", host, "--decision", str(decision), "--prompt", prompt,
                "--role", role, "--session-id", session or (AGY_ROOT if host == "agy" else ROOT),
                "--now", "2026-12-13T09:01:00Z", "--json"]
        if repo is None:
            return self.cli(*args)
        old = Path.cwd()
        os.chdir(repo)
        try:
            return self.cli(*args)
        finally:
            os.chdir(old)

    def snapshot(self, *, all_repos=False):
        return self.router.snapshot(all_repos=all_repos, now="2026-12-13T09:01:00Z")

    def row(self, rid):
        return self.cli("show", rid, "--json")

    def codex_child(self, child, *, route=None, status="inProgress", held=True, parent=ROOT,
                    agent_path=None, encrypted=False, log="CODEX_E2E_LOG", cwd=None):
        path = agent_path or (f"/root/worker_{route[-12:]}" if route else "/root/unlinked_helper")
        source = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1, "agent_path": path}}})
        rollout = self.codex / "sessions" / "2026" / "12" / "13" / f"rollout-2026-12-13T00-00-00-{child}.jsonl"
        records = [{"type": "session_meta", "payload": {"id": child, "agent_path": path}},
                   {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1797120060}},
                   {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": log}]}}]
        if encrypted:
            records.insert(2, {"type": "response_item", "payload": {"type": "agent_message", "author": "/root", "recipient": path, "content": [{"type": "encrypted_content", "encrypted_content": "gAAAAABencrypted"}]}})
        rollout.write_text("".join(json.dumps(x) + "\n" for x in records))
        with closing(sqlite3.connect(self.state_db)) as db:
            db.execute("INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, cwd, agent_path) VALUES (?,?,?,?,?,?,?,?,?)",
                       (child, str(rollout), 1797120005, 1797120060, source, "gpt-5.4", "high", str(cwd or self.repo), path))
            db.commit()
        self.turn(child, status=status, ordinal=1)
        if held:
            self.hold(self.codex / "thread-writer-locks" / f"{child}.lock")
        else:
            (self.codex / "thread-writer-locks" / f"{child}.lock").touch()
        return rollout

    def turn(self, child, *, status, ordinal, started=1797120060, completed=None):
        with closing(sqlite3.connect(self.history_db)) as db:
            db.execute("INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) VALUES (?,?,?,?,?,?)",
                       (child, f"t{ordinal}", ordinal, status, started, completed))
            db.commit()

    def agy_conversation(self, cid, *, parent="", status=RUN, killed=0, modified="2026-12-13 00:10:00+00:00"):
        with closing(sqlite3.connect(self.agy_db)) as db:
            db.execute("INSERT OR REPLACE INTO conversation_summaries (conversation_id,last_modified_time,status,parent_conversation_id,nesting_depth,not_fully_idle,killed) VALUES (?,?,?,?,?,?,?)",
                       (cid, modified, status, parent, int(bool(parent)), 0, killed))
            db.commit()

    def hold(self, path):
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.fds.append(fd)
        return fd

    def release(self, fd):
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        self.fds.remove(fd)

    def agy_worker(self, child, *, route, swarm=True, status=IDLE, parent_session=AGY_ROOT):
        self.agy_conversation(parent_session)
        presence = self.agy / "presence" / f"{parent_session}.lock"
        if not any(presence == Path(os.readlink(f"/proc/self/fd/{fd}")) for fd in self.fds):
            self.hold(presence)
        self.agy_conversation(child, parent=parent_session, status=status)
        system = self.agy / "brain" / parent_session / ".system_generated"
        if swarm:
            d = system / "swarm"
            d.mkdir(parents=True, exist_ok=True)
            (d / "members.json").write_text(json.dumps({"title": "", "members": {
                "coordinator": {"conversation_id": parent_session, "role": "coordinator", "phase": "RUNNING", "killed": False},
                f"worker-{route}": {"conversation_id": child, "role": "worker", "phase": "RUNNING", "killed": False, "applied_model": "gemini-4-carbon-high"}}}))
        else:
            d = system / "subagents"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{child}.json").write_text(json.dumps({"conversationId": child, "subagentDescriptor": {"typeName": "self", "role": "Worker"}, "state": "SUBAGENT_STATE_ALIVE", "spawnStepIndex": 2}))
        logdir = self.agy / "brain" / child / ".system_generated" / "logs"
        logdir.mkdir(parents=True, exist_ok=True)
        log = logdir / "transcript.jsonl"
        log.write_text("".join(json.dumps(x) + "\n" for x in [
            {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": f"<SYSTEM_MESSAGE>\n[Message] content=Work\nagroute-route: {route}\n</SYSTEM_MESSAGE>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-high", "content": "AGY_E2E_LOG"},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "RUNNING", "content": f"Tool is running as a background task with task id: {child}/task-7\nTask Description: Command: check"},
        ]))
        return log

    def notice(self, child, message, *, source="SYSTEM", sender=None):
        path = self.agy / "brain" / child / ".system_generated" / "logs" / "transcript.jsonl"
        with path.open("a") as stream:
            stream.write(json.dumps({"source": source, "type": "SYSTEM_MESSAGE" if source == "SYSTEM" else "PLANNER_RESPONSE",
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-13T00:11:00Z sender={sender or child + '/task-7'} priority=MESSAGE_PRIORITY_HIGH content={message}\n</SYSTEM_MESSAGE>"}) + "\n")

    def stop(self):
        for proc in self.procs:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for proc in self.procs:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for proc in self.procs:
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate(timeout=5)
        for fd in list(self.fds):
            self.release(fd)
        os.chdir(self.original_cwd)
        # pytest keeps this directory between tests; remove every artifact we created.
        for path in set(self.root.iterdir()) - self.baseline:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()

    def direct_decision(self):
        decision_id = "c" * 64
        doc = {"format": "howhard-decision-v9", "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
               "context": {"task_text": "Direct decision"}, "selection": {"cap_met": True, "needs_review": False}}
        raw = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode()
        dbpath = self.repo / ".git" / "howhard" / "payloads.sqlite3"
        with closing(sqlite3.connect(dbpath)) as db:
            db.execute("CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, payload BLOB NOT NULL, created_at TEXT NOT NULL, chosen TEXT, context_summary TEXT, selection TEXT, task_type TEXT, risk_class TEXT, cap_met INTEGER, needs_review INTEGER)")
            db.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?)", (decision_id,
                zstd.ZstdCompressor().compress(raw), "2026-12-13T09:10:00Z",
                json.dumps(doc["chosen"]), json.dumps({"task_text": "Direct decision"}), "{}", "task",
                "standard", 1, 0))
            db.commit()
        return "hh-" + decision_id[:12]


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    item = World(tmp_path, monkeypatch, capsys)
    try:
        yield item
    finally:
        item.stop()


def _route(snapshot, route_id):
    return next(row for row in snapshot["routes"] if row["route_id"] == route_id)


def _gated_codex_binary(world):
    binary = world.root / "bin"
    binary.mkdir(exist_ok=True)
    fake = binary / "codex"
    fixture_dir = Path(__file__).parent / "fixtures"
    fake.write_text(f"#!{sys.executable}\nimport os, sys, time\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(fixture_dir)!r})\n"
        "import fake_host_worker\n"
        "from types import SimpleNamespace\n"
        "real_sleep = time.sleep\n"
        "def gated_sleep(_seconds):\n"
        "    gate = Path(os.environ['FAKE_GATE_DIR'])\n"
        "    turn = os.environ['FAKE_TURN']\n"
        "    (gate / f'turn-{turn}-started').touch()\n"
        "    deadline = time.monotonic() + 120\n"
        "    while not (gate / f'release-turn-{turn}').exists():\n"
        "        if time.monotonic() > deadline:\n"
        "            raise TimeoutError(f'turn {turn} was never released')\n"
        "        real_sleep(0.01)\n"
        "fake_host_worker.STEPS = 1\n"
        "fake_host_worker.time = SimpleNamespace(sleep=gated_sleep)\n"
        "raise SystemExit(fake_host_worker.main('codex'))\n")
    fake.chmod(0o755)
    gate = world.root / "worker-gate"
    gate.mkdir(exist_ok=True)
    return binary, gate


async def _tui(world, *, routed, running, waiting=None, active_ids=(), log_text=(), observed=False,
               initial_routes=None, hidden_routes=None, active_routes=None, exact_active_agents=None,
               outside=None, outside_ids=(), outside_log_text=()):
    app = build_app(lambda: world.snapshot(), refresh_interval=60, probe_factory=None)
    async with app.run_test(size=(150, 32)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        subject = str(app.query_one("#route-subject", Static).render())
        assert app._snapshot["routed_count"] == routed
        assert f"{running} working" in subject
        if waiting is not None:
            assert f"{waiting} waiting" in subject
        if outside is not None:
            assert f"outside agr: {outside[0]} working · {outside[1]} waiting" in subject
        table = app.query_one("#routes", DataTable)
        initial = table.row_count
        if initial_routes is not None:
            assert {str(row.key.value) for row in table.ordered_rows} == set(initial_routes)
            assert initial == len(initial_routes)
        await pilot.press("h")
        await pilot.pause()
        if hidden_routes is not None:
            assert {str(row.key.value) for row in table.ordered_rows} == set(hidden_routes)
            assert table.row_count == len(hidden_routes)
        assert table.row_count < initial if observed else table.row_count <= initial
        await pilot.press("s")
        await pilot.pause()
        app.screen.query_one("#filter-query", Input).value = "Working"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert "· Working ·" in str(app.query_one("#route-subject", Static).render())
        keys = [str(row.key.value) for row in table.ordered_rows]
        if active_routes is not None:
            assert set(keys) == set(active_routes)
            assert table.row_count == len(active_routes)
        if exact_active_agents is not None:
            assert {key: app._rows[key].get("agent_id") for key in keys} == exact_active_agents
        for agent in active_ids:
            assert any(str(app._rows[key].get("agent_id") or "").endswith(agent) for key in keys), (agent, keys)
        modals = []
        for i in range(table.row_count):
            table.move_cursor(row=i)
            await pilot.pause()
            await pilot.press("g")
            await settle(app, pilot)
            modals.append(str(app.screen.query_one("#show-body", Static).render()))
            await pilot.press("escape")
            await pilot.pause()
        for phrase in log_text:
            assert phrase in "\n".join(modals)
        if outside_ids or outside_log_text:
            await pilot.press("s")
            await pilot.pause()
            app.screen.query_one("#filter-query", Input).value = "Started outside agr"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            outside_keys = [str(row.key.value) for row in table.ordered_rows]
            for agent in outside_ids:
                assert any(str(app._rows[key].get("agent_id") or "").endswith(agent) for key in outside_keys), (agent, outside_keys)
            outside_modals = []
            for i in range(table.row_count):
                table.move_cursor(row=i)
                await pilot.pause()
                await pilot.press("g")
                await settle(app, pilot)
                outside_modals.append(str(app.screen.query_one("#show-body", Static).render()))
                await pilot.press("escape")
                await pilot.pause()
            for phrase in outside_log_text:
                assert phrase in "\n".join(outside_modals)
        return keys


@pytest.mark.asyncio
async def test_tui_waits_for_slow_snapshot(world, monkeypatch):
    world.codex_child("01a26cec-077c-7051-a082-000000000052")
    snapshot = world.snapshot()

    def slow_snapshot():
        time.sleep(0.15)
        return snapshot

    monkeypatch.setattr(world, "snapshot", slow_snapshot)
    await _tui(world, routed=0, running=0, outside=(1, 0))


@pytest.mark.asyncio
async def test_multisession_matrix_public_cli_snapshot_and_tui(world):
    # Independent coordinator sessions: swarm, invoke_subagent, CLI, Codex, Claude,
    # an idle coordinator, and a direct howhard decision with no route.
    swarm = world.plan("agy", session=AGY_ROOT, role="Swarm")
    invoke_root = "11111111-0000-4000-8000-000000000010"
    invoke = world.plan("agy", session=invoke_root, role="Invoke")
    cli_plan = world.plan("agy", "codex", session="11111111-0000-4000-8000-000000000020")
    codex = world.plan("codex", session=ROOT)
    claude = world.plan("claude", session="claude-root")
    assert world.row(claude["route_id"])["route_status"] == "routed"
    idle_parent = "01a261aa-ec4a-7082-a793-000000000002"
    idle = world.plan("codex", session=idle_parent)
    world.codex_child("01a26cec-077c-7051-a082-000000000012", route=idle["route_id"],
                      status="completed", parent=idle_parent)
    assert world.row(idle["route_id"])["run_state"] == "ended"
    world.cli("close", idle["route_id"], "--status", "done", "--json")
    (world.repo / ".git" / "howhard" / "outcomes.jsonl").write_text(json.dumps({
        "id": "idle-clean", "decision_id": idle["decision_id"], "model": "codex/gpt-5.4",
        "effort": "high", "outcome": "clean", "observed_at": "2026-12-13T09:20:00Z",
    }) + "\n")
    direct = world.direct_decision()
    world.cli("attach", codex["route_id"], "--session-id", ROOT, "--host", "codex", "--json")

    world.agy_worker("22222222-0000-4000-8000-000000000001", route=swarm["route_id"])
    world.agy_worker("22222222-0000-4000-8000-000000000002", route=invoke["route_id"],
                     swarm=False, status=RUN, parent_session=invoke_root)
    assert (world.agy / "presence" / f"{AGY_ROOT}.lock").exists()
    assert (world.agy / "presence" / f"{invoke_root}.lock").exists()
    assert (world.agy / "brain" / invoke_root / ".system_generated" / "subagents" /
            "22222222-0000-4000-8000-000000000002.json").exists()
    world.codex_child("01a26cec-077c-7051-a082-000000000011", route=codex["route_id"], encrypted=True)
    binary, gate = _gated_codex_binary(world)
    env = {**os.environ, "PATH": f"{binary}:{os.environ['PATH']}",
           "FAKE_GATE_DIR": str(gate), "FAKE_TURN": "matrix",
           "FAKE_LOG": str(world.root / "matrix-worker.jsonl")}
    proc = subprocess.Popen([sys.executable, "-m", "agroute", "exec", cli_plan["route_id"],
        "--output-file", str(world.root / "matrix-worker-output.jsonl"), *world.flags],
        cwd=world.repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, text=True)
    world.procs.append(proc)
    _wait_until(lambda: (gate / "turn-matrix-started").exists())
    _wait_until(lambda: world.row(cli_plan["route_id"])["run_state"] == "running")
    # Claude's runtime hook supplies a deterministic live Agent event.
    world.cli("hook", "post-tool", "--host", "claude", payload={
        "session_id": "claude-root", "cwd": str(world.repo), "tool_name": "Agent",
        "tool_input": {**claude["invocation"]["parameters"], "run_in_background": True},
        "tool_response": {"status": "async_launched", "agentId": "claude-worker", "resolvedModel": "claude-opus-4-6"},
    })
    claude_row = world.row(claude["route_id"])
    assert claude_row["route_status"] == "routed", {k: claude_row.get(k) for k in
        ("route_status", "run_state", "run_source", "outcome", "owner_alive", "worker_alive", "agent_id")}
    shown = world.row(codex["route_id"])
    assert shown["route_status"] == "routed" and shown["agent_id"].endswith("11")
    snap = world.snapshot()
    statuses = {name: _route(snap, plan["route_id"])["route_status"] for name, plan in
                (("swarm", swarm), ("invoke", invoke), ("cli", cli_plan), ("codex", codex),
                 ("claude", claude), ("idle", idle))}
    assert snap["routed_count"] == 5, json.dumps(statuses, sort_keys=True)
    assert snap["running_verified_count"] == 5
    assert snap["running_reported_count"] == 0
    assert snap["unrouted_agents"] == []
    assert _route(snap, swarm["route_id"])["run_state"] == "running"
    assert _route(snap, invoke["route_id"])["run_state"] == "running"
    assert _route(snap, swarm["route_id"])["owner_session"]["session_id"] == AGY_ROOT
    assert _route(snap, invoke["route_id"])["owner_session"]["session_id"] == invoke_root
    assert _route(snap, codex["route_id"])["run_state"] == "running"
    assert _route(snap, cli_plan["route_id"])["run_state"] == "running"
    assert _route(snap, claude["route_id"])["run_state"] == "running"
    assert _route(snap, idle["route_id"])["route_status"] == "done"
    assert _route(snap, idle["route_id"])["outcome"] == "clean"
    assert _route(snap, direct)["route_status"] is None
    assert snap["observed_count"] == 2
    listing = world.cli("list", "--json")
    assert listing["routed_count"] == snap["routed_count"]
    assert listing["running_verified_count"] == snap["running_verified_count"]
    assert listing["running_reported_count"] == snap["running_reported_count"]
    text = world.cli("list")
    assert f"running: {snap['running_verified_count']} verified" in text
    for plan in (swarm, invoke, cli_plan, codex, claude):
        assert plan["route_id"] in text
    assert direct in text
    live_routes = {p["route_id"] for p in (swarm, invoke, cli_plan, codex, claude)}
    live_agents = {
        swarm["route_id"]: "22222222-0000-4000-8000-000000000001",
        invoke["route_id"]: "22222222-0000-4000-8000-000000000002",
        cli_plan["route_id"]: None,
        codex["route_id"]: "01a26cec-077c-7051-a082-000000000011",
        claude["route_id"]: "claude-worker",
    }
    assert {rid: _route(snap, rid)["agent_id"] for rid in live_routes} == live_agents
    assert _route(snap, cli_plan["route_id"])["execution_mode"] == "cli"
    assert _route(snap, cli_plan["route_id"])["worker_alive"] is True
    assert {idle["route_id"], direct}.isdisjoint(live_routes)
    await _tui(world, routed=snap["routed_count"], running=snap["running_verified_count"],
               active_ids=tuple(agent for agent in live_agents.values() if agent is not None),
               initial_routes=live_routes | {idle["route_id"], direct},
               hidden_routes=live_routes, active_routes=live_routes,
               exact_active_agents=live_agents,
               log_text=("CODEX_E2E_LOG", "AGY_E2E_LOG"), observed=True)
    assert proc.poll() is None
    (gate / "release-turn-matrix").touch()
    assert proc.wait(timeout=20) == 0, proc.stderr.read()


@pytest.mark.asyncio
async def test_codex_restart_orphan_resume_guardian_and_zero_write(world):
    live = world.plan("codex")
    orphan_route = world.plan("codex")
    done_route = world.plan("codex")
    dead_owner = {"pid": os.getpid(), "start_token": "expired", "boot_id": None}
    append_route_records(world.router.config.state_root, [{"format": "agroute-route-attach-v1",
        "route_id": live["route_id"], "owner_process": dead_owner}])
    live_id = "01a26cec-077c-7051-a082-000000000021"
    orphan_id = "01a26cec-077c-7051-a082-000000000022"
    done_id = "01a26cec-077c-7051-a082-000000000023"
    unlinked_id = "01a26cec-077c-7051-a082-000000000024"
    guardian_id = "01a26cec-077c-7051-a082-000000000025"
    world.codex_child(live_id, route=live["route_id"], encrypted=True)
    world.codex_child(orphan_id, route=orphan_route["route_id"], held=False)
    world.codex_child(done_id, route=done_route["route_id"], status="completed")
    world.codex_child(unlinked_id, log="UNLINKED_E2E_LOG")
    # Guardian has no thread_spawn source and must be invisible.
    world.codex_child(guardian_id)
    with closing(sqlite3.connect(world.state_db)) as db:
        db.execute("UPDATE threads SET source=? WHERE id=?", (json.dumps({"subagent": {"other": "guardian"}}), guardian_id))
        db.commit()
    snap = world.snapshot()
    events = {e["agent_id"]: e for e in get_adapter("codex").native_agent_tracker().scan([ROOT])}
    assert _route(snap, live["route_id"])["route_status"] == "routed"
    assert _route(snap, live["route_id"])["run_state"] == "running"
    assert _route(snap, orphan_route["route_id"])["run_state"] == "ended"
    assert events[orphan_id]["reason"] == "owner_gone"
    assert _route(snap, done_route["route_id"])["run_state"] == "ended"
    assert events[done_id]["reason"] == "completed"
    assert {a["agent_id"] for a in snap["unrouted_agents"]} == {unlinked_id}
    assert snap["running_verified_count"] == 2
    assert orphan_id not in str(snap["unrouted_agents"])
    assert done_id not in str(snap["unrouted_agents"])
    assert guardian_id not in str(snap)
    assert world.row(live["route_id"])["run_state"] == "running"
    list_text = world.cli("list")
    assert "outside agr: 1 working · 0 waiting (agr list --json names them)" in list_text
    assert "unrouted agent:" not in list_text
    await _tui(world, routed=3, running=1, active_ids=(live_id,),
               log_text=("CODEX_E2E_LOG",), outside=(1, 0),
               outside_ids=(unlinked_id,), outside_log_text=("UNLINKED_E2E_LOG",))

    # Terminal turn wins over an idle daemon's still-held lock, then a same-second
    # second turn reopens the child even after a persisted terminal event.
    world.turn(live_id, status="completed", ordinal=2, completed=1797120060)
    assert world.row(live["route_id"])["run_state"] == "ended"
    world.turn(live_id, status="inProgress", ordinal=3, started=1797120060)
    assert world.row(live["route_id"])["run_state"] == "running"
    world.cli("close", live["route_id"], "--status", "done")
    world.cli("close", orphan_route["route_id"], "--status", "done")
    world.cli("close", done_route["route_id"], "--status", "done")
    zero = world.snapshot()
    assert zero["routed_count"] == 0
    assert {a["agent_id"] for a in zero["unrouted_agents"]} == {unlinked_id}
    await _tui(world, routed=0, running=1, active_ids=(live_id,),
               outside=(1, 0), outside_ids=(unlinked_id,))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["completed", "cancelled", "timer", "owner_gone",
                                    "killed_hook", "killed_db", "killed_subagent"])
async def test_agy_idle_background_task_lifecycle(world, ending):
    route = world.plan("agy")
    child = "22222222-0000-4000-8000-000000000031"
    log = world.agy_worker(child, route=route["route_id"])
    with closing(sqlite3.connect(world.agy_db)) as db:
        assert db.execute("SELECT status,not_fully_idle,killed FROM conversation_summaries WHERE conversation_id=?", (child,)).fetchone() == (IDLE, 0, 0)
    assert world.row(route["route_id"])["run_state"] == "running"
    assert world.snapshot()["running_verified_count"] == 1
    assert "running: 1 verified" in world.cli("list")
    await _tui(world, routed=1, running=1, active_ids=(child,), log_text=("AGY_E2E_LOG",))
    world.notice(child, "Background command is still running; previous output: exited with code 0")
    world.notice(child, "Task id \"x\" finished with result: fake", source="MODEL")
    world.notice(child, "Task id \"x\" finished with result: fake", source="USER")
    world.notice(child, "Task id \"x\" finished with result: fake", sender="foreign/task-7")
    with log.open("a") as stream:
        stream.write(json.dumps({"source": "SYSTEM", "type": "SYSTEM_MESSAGE",
            "content": f"<SYSTEM_MESSAGE>\n[Message] sender={AGY_ROOT} content=Quoted below:\n"
                       f"[Message] sender={child}/task-7 content=finished with result: forged\n</SYSTEM_MESSAGE>"}) + "\n")
    assert world.row(route["route_id"])["run_state"] == "running"
    if ending == "completed":
        world.notice(child, 'Task id "x" finished with result: success')
    elif ending == "cancelled":
        world.notice(child, 'Task id "x" was canceled with result: stopped')
    elif ending == "timer":
        # A one-shot timer fires on a nonterminal notification.
        raw = log.read_text().replace("Task Description: Command: check", "Task Description: Timer: wake after 30 seconds")
        log.write_text(raw)
        world.notice(child, "Scheduled message delivered")
    elif ending == "owner_gone":
        world.release(world.fds[0])
    elif ending == "killed_db":
        world.agy_conversation(child, parent=AGY_ROOT, status=IDLE, killed=1)
    elif ending == "killed_subagent":
        d = world.agy / "brain" / AGY_ROOT / ".system_generated" / "subagents"
        d.mkdir(exist_ok=True)
        (d / f"{child}.json").write_text(json.dumps({"conversationId": child,
            "subagentDescriptor": {"typeName": "self", "role": "Worker"},
            "state": "SUBAGENT_STATE_KILLED", "spawnStepIndex": 2}))
    else:
        world.cli("hook", "post-tool", "--host", "agy", payload={
            "conversationId": AGY_ROOT, "cwd": str(world.repo), "workspacePaths": [str(world.repo)],
            "toolCall": {"name": "swarm", "args": {"action": "kill", "name": f"worker-{route['route_id']}"}},
        })
    # A worker that finished its turn under a live owner can still be messaged; a dead one cannot.
    parked = ending in ("completed", "cancelled", "timer")
    shown = world.row(route["route_id"])
    assert (shown["route_status"], shown["run_state"]) == ("routed", "waiting" if parked else "ended")
    if ending != "killed_hook":
        event = next(e for e in get_adapter("agy").native_agent_tracker().scan([AGY_ROOT])
                     if e["agent_id"] == child)
        assert event["reason"] == ("owner_gone" if ending == "owner_gone" else
                                   "killed" if ending.startswith("killed") else "completed")
    assert world.snapshot()["running_verified_count"] == 0
    assert "running: 0 verified" in world.cli("list")
    await _tui(world, routed=1, running=0, waiting=int(parked))


PARKED_WORKER = "22222222-0000-4000-8000-000000000032"


def _hook_agy(world, event, *, now=None, **fields):
    return world.cli("hook", event, "--host", "agy", *(("--now", now) if now else ()), payload={
        "conversationId": AGY_ROOT, "cwd": str(world.repo), "workspacePaths": [str(world.repo)], **fields})


def _swarm(world, action, worker, *, now=None, **result):
    _hook_agy(world, "post-tool", now=now, toolCall={"name": "swarm", "args": {"action": action, "name": worker}},
              **({"toolResult": json.dumps(result)} if result else {}))


def _park(world, child=PARKED_WORKER, *, minute=11, parent=AGY_ROOT):
    """The worker ends its turn with no background task open."""
    world.notice(child, 'Task id "x" finished with result: success')
    world.agy_conversation(child, parent=parent, status=IDLE, modified=f"2026-12-13 00:{minute}:00+00:00")


def _parked_route(world, **plan):
    rid = world.plan("agy", **plan)["route_id"]
    world.agy_worker(PARKED_WORKER, route=rid)
    _park(world)
    return rid


def _end_route(world, rid, at):
    append_route_records(world.router.config.state_root, [{"format": "agroute-route-ended-v1",
        "route_id": rid, "ended_at": at, "reason": "swarm_kill"}])


ZERO_TIME = "0001-01-01 00:00:00+00:00"


def _state(world, rid):
    """The route's status and run state, which every read path must agree on."""
    from agroute.routes import load_repository_routes

    config = world.router.config
    full = next(r for r in load_repository_routes(config.capture_root, config.state_root, "repo")
                if r["route_id"] == rid)
    keys = ("route_status", "run_state", "run_evidence", "run_source")
    reads = [tuple(row[key] for key in keys) for row in (full, world.row(rid), _route(world.snapshot(), rid))]
    assert len(set(reads)) == 1, reads
    return reads[0][:2]


@pytest.mark.asyncio
async def test_parked_agy_worker_waits_through_coordinator_stops_and_resumes(world):
    rid = world.plan("agy")["route_id"]
    world.agy_worker(PARKED_WORKER, route=rid, status=RUN)
    _swarm(world, "add", rid, now="2026-12-13T00:09:00Z", status="added", conversation_id=PARKED_WORKER, name=rid)
    assert _state(world, rid) == ("routed", "running")

    _park(world)
    idle = {"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}
    reminder = _hook_agy(world, "stop", **idle)
    assert reminder["decision"] == "continue" and rid in reminder["reason"]
    assert _hook_agy(world, "stop", **idle, executionNum=1) == {}

    assert _state(world, rid) == ("routed", "waiting")
    snap = world.snapshot()
    assert (snap["routed_count"], snap["running_verified_count"], snap["waiting_count"]) == (1, 0, 1)
    assert snap["unrouted_agents"] == []
    listing = world.cli("list")
    row = next(line for line in listing.splitlines() if rid in line)
    assert row.split()[0] == "waiting" and " waiting " in row
    assert "running: 0 verified" in listing and "waiting: 1" in listing
    assert [r["route_id"] for r in world.cli("list", "--state", "waiting", "--json")["routes"]] == [rid]
    assert world.cli("list", "--state", "ended", "--json")["routes"] == []
    assert "Run state: waiting" in world.cli("show", rid)
    await _tui(world, routed=1, running=0, waiting=1, active_routes=())

    # A message wakes the worker.
    world.agy_conversation(PARKED_WORKER, parent=AGY_ROOT, status=RUN, modified="2026-12-13 00:12:00+00:00")
    assert _state(world, rid) == ("routed", "running")
    snap = world.snapshot()
    assert (snap["routed_count"], snap["running_verified_count"], snap["waiting_count"]) == (1, 1, 0)
    await _tui(world, routed=1, running=1, waiting=0, active_ids=(PARKED_WORKER,))


@pytest.mark.parametrize("reason", ["USER_CANCELED", "ERROR", "MAX_INVOCATIONS"])
def test_interrupted_agy_turn_leaves_its_routes_open(world, reason):
    rid = _parked_route(world)
    assert _hook_agy(world, "stop", fullyIdle=True, terminationReason=reason) == {}
    assert _state(world, rid) == ("routed", "waiting")


@pytest.mark.parametrize("ending", ["session_end", "owner_process", "presence_lock", "kill_hook", "kill_all_file",
                                    "roster_kill", "closed", "cancelled"])
def test_parked_agy_worker_that_cannot_continue_is_ended(world, ending):
    rid = _parked_route(world)
    assert _state(world, rid) == ("routed", "waiting")
    status = "routed"
    system = world.agy / "brain" / AGY_ROOT / ".system_generated"
    if ending == "session_end":
        _hook_agy(world, "session-end")
        status = "stale"
    elif ending == "owner_process":
        append_route_records(world.router.config.state_root, [{"format": "agroute-route-attach-v1",
            "route_id": rid, "owner_process": {"pid": os.getpid(), "start_token": "expired", "boot_id": None}}])
        status = "stale"
    elif ending == "presence_lock":
        world.release(world.fds[0])
    elif ending == "kill_hook":
        _swarm(world, "kill", f"worker-{rid}")
    elif ending == "kill_all_file":
        # `kill_all` marks the subagent file of an already parked child and leaves its row unkilled.
        (system / "subagents").mkdir()
        (system / "subagents" / f"{PARKED_WORKER}.json").write_text(json.dumps({
            "conversationId": PARKED_WORKER, "state": "SUBAGENT_STATE_KILLED"}))
    elif ending == "roster_kill":
        roster = system / "swarm" / "members.json"
        roster.write_text(roster.read_text().replace('"killed": false, "applied_model"', '"killed": true, "applied_model"'))
    else:
        status = {"closed": "done"}.get(ending, ending)
        world.cli("close", rid, "--status", status)
    assert _state(world, rid) == (status, "ended")
    snap = world.snapshot()
    assert (snap["waiting_count"], snap["running_verified_count"]) == (0, 0)


def test_relaunched_worker_that_parks_reopens_a_killed_route_in_a_bounded_read(world):
    rid = world.plan("agy")["route_id"]
    _end_route(world, rid, "2026-12-13T00:05:00Z")
    assert _state(world, rid) == ("done", "ended")
    world.agy_worker(PARKED_WORKER, route=rid)
    _park(world)
    assert _state(world, rid) == ("routed", "waiting")
    bounded = world.router.snapshot(all_repos=False, limit=0)
    assert [r["route_id"] for r in bounded["routes"]] == [rid]
    assert (bounded["routed_count"], bounded["waiting_count"]) == (1, 1)

    # An end recorded after the worker parked wins.
    _end_route(world, rid, "2026-12-13T00:30:00Z")
    assert _state(world, rid) == ("done", "ended")

    # A settled route stays out of a bounded read although its worker could still be messaged.
    world.cli("close", rid, "--status", "done")
    bounded = world.router.snapshot(all_repos=False, limit=0)
    assert (bounded["routes"], bounded["routed_count"], bounded["waiting_count"]) == ([], 0, 0)


def test_scan_time_of_a_parked_agy_worker_does_not_reopen_an_ended_route(world):
    rid = _parked_route(world)
    # Without a runtime timestamp the worker is still waiting while nothing recorded its end.
    world.agy_conversation(PARKED_WORKER, parent=AGY_ROOT, status=IDLE, modified=ZERO_TIME)
    assert _state(world, rid) == ("routed", "waiting")
    # The scan time is later than this end, but does not show that the worker ran again.
    _end_route(world, rid, "2026-12-13T00:30:00Z")
    assert _state(world, rid) == ("done", "ended")
    bounded = world.router.snapshot(all_repos=False, limit=0)
    assert (bounded["routes"], bounded["routed_count"], bounded["waiting_count"]) == ([], 0, 0)
    # A worker that is running did run again.
    world.agy_conversation(PARKED_WORKER, parent=AGY_ROOT, status=RUN, modified=ZERO_TIME)
    assert _state(world, rid) == ("routed", "running")


def test_scan_time_of_a_parked_agy_worker_does_not_undo_a_recorded_kill(world):
    rid = _parked_route(world)
    world.agy_conversation(PARKED_WORKER, parent=AGY_ROOT, status=IDLE, modified=ZERO_TIME)
    # The hook saw the kill; the roster, the row and the subagent file do not show it.
    _swarm(world, "kill", f"worker-{rid}", now="2026-12-13T00:30:00Z")
    assert _state(world, rid) == ("routed", "ended")


def test_parked_agy_worker_on_a_review_route_waits(world):
    rid = _parked_route(world, review=True)
    assert _state(world, rid) == ("review", "waiting")
    snap = world.snapshot()
    assert (snap["routed_count"], snap["waiting_count"]) == (1, 1)


def test_observed_route_with_a_parked_agy_worker_is_ended(world):
    plan = world.plan("agy")
    rid = plan["route_id"]
    world.agy_worker(PARKED_WORKER, route=rid)
    _park(world)
    assert _state(world, rid) == ("routed", "waiting")
    (world.repo / ".git" / "howhard" / "outcomes.jsonl").write_text(json.dumps({
        "id": "parked-clean", "decision_id": plan["decision_id"], "model": "agy/gemini-4-carbon-high",
        "effort": "high", "outcome": "clean", "observed_at": "2026-12-13T09:20:00Z"}) + "\n")
    assert _state(world, rid) == ("done", "ended")
    assert world.row(rid)["outcome"] == "clean"
    bounded = world.router.snapshot(all_repos=False, limit=0)
    assert (bounded["routes"], bounded["waiting_count"]) == ([], 0)


def test_parked_agy_worker_with_an_unverifiable_owner_is_ended(world, monkeypatch):
    from agroute.native_agy import AgyNativeTracker

    rid = _parked_route(world)
    assert _state(world, rid) == ("routed", "waiting")
    unreadable = world.root / "unreadable-proc"
    unreadable.mkdir()
    original = AgyNativeTracker.__init__
    monkeypatch.setattr(AgyNativeTracker, "__init__",
                        lambda self, state_dir=None, *, proc_root=None: original(self, state_dir, proc_root=unreadable))
    assert _state(world, rid) == ("routed", "ended")


def test_exited_wrapped_worker_is_not_kept_open_by_a_parked_agy_child(world):
    rid = _parked_route(world)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    world.procs.append(proc)
    world.cli("attach", rid, "--worker-pid", str(proc.pid), "--json")
    assert _state(world, rid) == ("routed", "running")
    proc.kill()
    proc.wait(timeout=10)
    # The exit has no recorded time, so nothing shows that the parked child outlasted it.
    assert _state(world, rid) == ("done", "ended")
    # With a recorded end, a child that ran after it is what the route waits for.
    _end_route(world, rid, "2026-12-13T00:05:00Z")
    assert _state(world, rid) == ("routed", "waiting")


def test_parked_agy_worker_without_a_route_is_not_listed(world):
    world.plan("agy")
    world.agy_worker(PARKED_WORKER, route="none")
    _park(world)
    snap = world.snapshot()
    assert (snap["unrouted_agents"], snap["running_verified_count"], snap["waiting_count"]) == ([], 0, 0)


@pytest.mark.asyncio
async def test_tui_filters_and_explains_waiting_routes(world):
    rid = _parked_route(world)
    other = world.plan("agy")["route_id"]
    review = world.plan("agy", session=ROOT, review=True)["route_id"]
    world.agy_worker("22222222-0000-4000-8000-000000000033", route=review, parent_session=ROOT)
    _park(world, "22222222-0000-4000-8000-000000000033", parent=ROOT)
    plain_review = world.plan("agy", review=True)["route_id"]
    app = build_app(lambda: world.snapshot(), refresh_interval=60, probe_factory=None)
    async with app.run_test(size=(180, 60)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "0 working · 2 waiting · 0 finished · 0 exited" in str(
            app.query_one("#route-subject", Static).render())
        table = app.query_one("#routes", DataTable)

        def route_cells():
            return {str(row.key.value): table.get_row(row.key)[0].plain for row in table.ordered_rows}

        # Each row says in text whether it waits, and a route to review keeps its mark.
        assert route_cells() == {rid: "waiting", other: "planned", review: "waiting*", plain_review: "planned*"}
        assert max(map(len, route_cells().values())) <= table.ordered_columns[0].width

        async def choose(state):
            await pilot.press("s")
            await pilot.pause()
            app.screen.query_one("#filter-query", Input).value = state
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            return set(route_cells())

        assert await choose("Planned") == {other, plain_review}
        assert await choose("Waiting") == {rid, review}
        table.move_cursor(row=table.get_row_index(rid))
        await pilot.pause()
        assert "run state: waiting · verified" in str(app.query_one("#route-detail", Static).render())
        await pilot.press("question_mark")
        await pilot.pause()
        help_text = str(app.screen.query_one("#show-body", Static).render())
        assert "waiting      stopped, continues when it gets a message" in help_text and "needs review" in help_text
    listed = {r["route_id"]: r["route_status"] for r in world.cli("list", "--json")["routes"]}
    assert listed == {rid: "routed", other: "routed", review: "review", plain_review: "review"}


def _fake_proc(proc, pid, parent, argv, *, nspid=None):
    d = proc / str(pid)
    d.mkdir(parents=True)
    name = Path(argv[0]).name
    (d / "stat").write_text(f"{pid} ({name}) S {parent} " + "0 " * 17 + f"{pid * 10} 0\n")
    (d / "comm").write_text(name)
    (d / "cmdline").write_bytes(b"\0".join(x.encode() for x in argv) + b"\0")
    if nspid is not None:
        (d / "status").write_text(f"Name:\t{name}\nNSpid:\t{nspid}\n")


def test_real_bash_lc_plan_keeps_daemon_owner_and_codex_hook(world):
    # The parent remains alive after a real bash -lc command exits.
    decision = world.root / "daemon-decision.json"
    decision.write_text(json.dumps({"decision_id": "a" * 64,
        "chosen": {"model": "codex/gpt-5.4", "effort": "high"}}))
    daemon = world.root / "managed-daemon.py"
    daemon.write_text("import json, os, subprocess, sys\n"
        "p = subprocess.Popen(['/bin/bash', '-lc', os.environ['AGR_PLAN_CMD']], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)\n"
        "print(json.dumps({'pid': os.getpid(), 'shell_pid': p.pid}), flush=True)\n"
        "out, err = p.communicate(timeout=20)\n"
        "print(json.dumps({'code': p.returncode, 'out': out, 'err': err}), flush=True)\n"
        "sys.stdin.read()\n")
    agr = Path(sys.executable).parent / "agr"
    command = (f"var=1; {shlex.quote(str(agr))} plan --host codex --decision {shlex.quote(str(decision))} "
               f"--prompt work --session-id {ROOT} --now 2026-12-13T09:01:00Z --json --config {shlex.quote(str(world.cfg))} "
               "--no-user-config && true")
    env = {**os.environ, "AGR_PLAN_CMD": command}
    # A supervisor-named parent of the daemon ends the owner search at the daemon, so no real agent
    # above pytest (agy, claude or codex) is reached whatever started the suite (#366).
    shim = "import subprocess, sys\nsys.exit(subprocess.call(sys.argv[1:]))\n"
    proc = subprocess.Popen(["systemd", "-c", shim, sys.executable, str(daemon), "app-server", "--managed-daemon"],
        executable=sys.executable, cwd=world.repo, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True)
    world.procs.append(proc)
    started = json.loads(proc.stdout.readline())
    shell = started["shell_pid"]
    result = json.loads(proc.stdout.readline())
    assert result["code"] == 0, result["err"]
    plan = json.loads(result["out"])
    assert plan["owner_process"]["pid"] == started["pid"]
    assert plan["owner_process"]["pid"] != shell
    assert world.row(plan["route_id"])["route_status"] == "routed"
    world.cli("hook", "post-tool", "--host", "codex", payload={
        "session_id": ROOT, "cwd": str(world.repo), "tool_name": "spawn_agent",
        "tool_input": plan["invocation"]["parameters"], "tool_response": {"agent_id": "child-shell"},
    })
    assert world.row(plan["route_id"])["subagent_id"] == "child-shell"


def test_transient_or_namespaced_cli_plan_has_no_ephemeral_owner(world, monkeypatch):
    from agroute import router as router_module
    from agroute.liveness import discover_owner_process

    def fixture(name, *, init, persistent):
        proc = world.root / name
        proc.mkdir()
        (proc / "self").mkdir()
        (proc / "self" / "status").write_text("Name:\tagr\nNSpid:\t12\n")
        _fake_proc(proc, 1, 0, [init])
        parent = 10 if persistent else 1
        if persistent:
            _fake_proc(proc, 10, 1, ["bash", "-i"])
        _fake_proc(proc, 11, parent, ["bash", "-lc", "agr plan"])
        _fake_proc(proc, 12, 11, ["agr", "plan"])
        return proc

    transient = fixture("transient-proc", init="systemd", persistent=False)
    host = fixture("host-proc", init="systemd", persistent=True)
    namespace = fixture("namespace-proc", init="sandbox-init", persistent=True)
    assert discover_owner_process(12, proc_root=transient) is None
    host_owner = discover_owner_process(12, proc_root=host)
    assert host_owner is not None and host_owner["pid"] == 10
    assert discover_owner_process(12, proc_root=namespace) is None
    for proc, expected, suffix in ((transient, None, "41"), (host, 10, "42"),
                                   (namespace, None, "43")):
        monkeypatch.setattr(router_module, "discover_owner_process",
                            lambda pid, proc=proc: discover_owner_process(12, proc_root=proc))
        plan = world.plan("codex")
        owner = plan.get("owner_process")
        assert (owner or {}).get("pid") == expected
        if expected is None:
            assert world.row(plan["route_id"])["route_status"] == "routed"
        world.cli("hook", "post-tool", "--host", "codex", payload={
            "session_id": ROOT, "cwd": str(world.repo), "tool_name": "spawn_agent",
            "tool_input": plan["invocation"]["parameters"],
            "tool_response": {"agent_id": f"child-fallback-{suffix}"},
        })
        child = f"01a26cec-077c-7051-a082-0000000000{suffix}"
        world.codex_child(child, route=plan["route_id"])
        assert world.row(plan["route_id"])["run_state"] == "running"
        world.turn(child, status="completed", ordinal=2, completed=1797120120)
        assert world.row(plan["route_id"])["run_state"] == "ended"


@pytest.mark.asyncio
async def test_cross_repository_worktree_route_counted_once(world):
    repo_b = world.root / "repo-b"
    repo_b.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo_b)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo_b), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_b), "config", "user.name", "Test"], check=True)
    (repo_b / "agroute.toml").write_text(world.cfg.read_text())
    subprocess.run(["git", "-C", str(repo_b), "add", "agroute.toml"], check=True)
    subprocess.run(["git", "-C", str(repo_b), "commit", "-m", "fixture"], check=True, capture_output=True)
    worktree = world.root / "repo-b-worktree"
    subprocess.run(["git", "-C", str(repo_b), "worktree", "add", "-b", "test", str(worktree), "main"], check=True, capture_output=True)
    try:
        main_router = Router(repo_b / "agroute.toml", project=repo_b, include_user_config=False)
        main_router.usage_set(
            "codex", session_used_pct=10.0, session_reset_at="2026-12-13T23:00:00Z",
            weekly_used_pct=10.0, weekly_reset_at="2026-12-19T00:00:00Z",
            now="2026-12-13T09:00:00Z")
        main_router.snapshot(all_repos=True)
        Router(worktree / "agroute.toml", project=worktree, include_user_config=False).usage_set(
            "codex", session_used_pct=10.0, session_reset_at="2026-12-13T23:00:00Z",
            weekly_used_pct=10.0, weekly_reset_at="2026-12-19T00:00:00Z",
            now="2026-12-13T09:00:00Z")
        decision = world.root / "cross-decision.json"
        decision.write_text(json.dumps({"decision_id": "b" * 64,
            "chosen": {"model": "codex/gpt-5.4", "effort": "high"}}))
        assert Path.cwd() == world.repo
        plan = world.call_config(worktree / "agroute.toml", "plan", "--host", "codex", "--decision",
            str(decision), "--prompt", "cross repo", "--session-id", ROOT,
            "--now", "2026-12-13T09:01:00Z", "--json")
        child = "01a26cec-077c-7051-a082-000000000061"
        world.codex_child(child, route=plan["route_id"], cwd=worktree)
        snap = world.snapshot(all_repos=True)
        assert snap["routed_count"] == 1
        assert snap["running_verified_count"] == 1
        assert [r["route_id"] for r in snap["routes"]].count(plan["route_id"]) == 1
        assert _route(snap, plan["route_id"])["agent_id"] == child
        listing = world.cli("list", "--json")
        assert listing["routed_count"] == 1
        assert listing["running_verified_count"] == 1
        assert listing["routes"][0]["route_id"] == plan["route_id"]
        app = build_app(lambda: world.snapshot(all_repos=True), refresh_interval=60, probe_factory=None)
        async with app.run_test(size=(150, 30)) as pilot:
            await settle(app, pilot)
            assert "1 working" in str(app.query_one("#route-subject", Static).render())
            assert app.query_one("#routes", DataTable).row_count == 1
    finally:
        subprocess.run(["git", "-C", str(repo_b), "worktree", "remove", "--force", str(worktree)], check=True, capture_output=True)


def _tree_fingerprint(root):
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns,
        hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.rglob("*") if p.is_file()}


def _tree_entries(root):
    return {str(p.relative_to(root)) for p in root.rglob("*")}


@pytest.mark.asyncio
async def test_wal_mode_codex_list_and_tui_are_strictly_read_only(world):
    plan = world.plan("codex")
    child = "01a26cec-077c-7051-a082-000000000051"
    world.codex_child(child, route=plan["route_id"])
    # Closed WAL databases have no sidecars. A read-only source directory makes
    # even temporary -wal/-shm creation fail, including creation then deletion.
    for path in (world.state_db, world.history_db):
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert not any(Path(str(path) + suffix).exists() for path in (world.state_db, world.history_db)
                   for suffix in ("-wal", "-shm"))
    before = (_tree_entries(world.codex), _tree_fingerprint(world.codex))
    world.codex.chmod(0o555)
    try:
        assert world.cli("list", "--json")["running_verified_count"] == 1
        await _tui(world, routed=1, running=1, active_ids=(child,))
        assert (_tree_entries(world.codex), _tree_fingerprint(world.codex)) == before
    finally:
        world.codex.chmod(0o755)

    # Keep both writers open while committing a second child. Immutable reads of
    # the main DB cannot see it; normal reads and the public scanner must use WAL.
    wal_child = "01a26cec-077c-7051-a082-000000000053"
    rollout = world.codex / "sessions" / "2026" / "12" / "13" / f"rollout-2026-12-13T00-00-00-{wal_child}.jsonl"
    agent_path = "/root/wal_helper"
    rollout.write_text("".join(json.dumps(record) + "\n" for record in (
        {"type": "session_meta", "payload": {"id": wal_child, "agent_path": agent_path}},
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1797120060}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "WAL_ONLY_E2E_LOG"}]}},
    )))
    world.hold(world.codex / "thread-writer-locks" / f"{wal_child}.lock")
    with closing(sqlite3.connect(world.state_db)) as state, closing(sqlite3.connect(world.history_db)) as history:
        for db in (state, history):
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            db.execute("PRAGMA wal_autocheckpoint=0")
        source = json.dumps({"subagent": {"thread_spawn": {
            "parent_thread_id": ROOT, "depth": 1, "agent_path": agent_path}}})
        state.execute("INSERT INTO threads (id,rollout_path,created_at,updated_at,source,model,reasoning_effort,cwd,agent_path) VALUES (?,?,?,?,?,?,?,?,?)",
                      (wal_child, str(rollout), 1797120005, 1797120060, source,
                       "gpt-5.4", "high", str(world.repo), agent_path))
        state.commit()
        history.execute("INSERT INTO thread_turns (thread_id,turn_id,rollout_ordinal,status,started_at) VALUES (?,?,?,?,?)",
                        (wal_child, "t1", 1, "inProgress", 1797120060))
        history.commit()
        for path, table, key in ((world.state_db, "threads", "id"),
                                 (world.history_db, "thread_turns", "thread_id")):
            wal = Path(str(path) + "-wal")
            assert wal.exists() and wal.stat().st_size > 32
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as main_only:
                assert main_only.execute(f"SELECT count(*) FROM {table} WHERE {key}=?", (wal_child,)).fetchone()[0] == 0
        before_entries = _tree_entries(world.codex)
        before_fp = _tree_fingerprint(world.codex)
        listing = world.cli("list", "--json")
        assert listing["running_verified_count"] == 2
        assert {a["agent_id"] for a in listing["unrouted_agents"]} == {wal_child}
        await _tui(world, routed=1, running=1, active_ids=(child,),
                   outside=(1, 0), outside_ids=(wal_child,), outside_log_text=("WAL_ONLY_E2E_LOG",))
        after_entries = _tree_entries(world.codex)
        after_fp = _tree_fingerprint(world.codex)
        assert after_entries == before_entries
        assert {k: v for k, v in after_fp.items() if not k.endswith("-shm")} == {
            k: v for k, v in before_fp.items() if not k.endswith("-shm")
        }
        for k, v in after_fp.items():
            if k.endswith("-shm"):
                assert v[0] == before_fp[k][0]

        # Under 0o444 files + 0o555 directory, even -shm is 100% byte-for-byte identical while
        # uncheckpointed WAL rows remain visible in `agr list` and `agr tui`.
        for p in sorted(world.codex.rglob("*"), reverse=True):
            if not p.is_symlink():
                p.chmod(0o555 if p.is_dir() else 0o444)
        world.codex.chmod(0o555)
        try:
            before_ro_live = (_tree_entries(world.codex), _tree_fingerprint(world.codex))
            ro_listing = world.cli("list", "--json")
            assert ro_listing["running_verified_count"] == 2
            assert {a["agent_id"] for a in ro_listing["unrouted_agents"]} == {wal_child}
            await _tui(world, routed=1, running=1, active_ids=(child,),
                       outside=(1, 0), outside_ids=(wal_child,), outside_log_text=("WAL_ONLY_E2E_LOG",))
            assert (_tree_entries(world.codex), _tree_fingerprint(world.codex)) == before_ro_live
        finally:
            world.codex.chmod(0o755)
            for p in sorted(world.codex.rglob("*")):
                if not p.is_symlink():
                    p.chmod(0o755 if p.is_dir() else 0o644)


@pytest.mark.asyncio
async def test_unlinked_codex_worker_is_visible_with_zero_plans(world):
    child = "01a26cec-077c-7051-a082-000000000052"
    world.codex_child(child, log="ZERO_PLAN_E2E_LOG")
    snap = world.snapshot()
    assert snap["routed_count"] == 0
    assert snap["running_verified_count"] == 1
    assert [a["agent_id"] for a in snap["unrouted_agents"]] == [child]
    assert world.cli("list", "--json")["unrouted_agents"][0]["agent_id"] == child
    list_text = world.cli("list")
    assert "outside agr: 1 working · 0 waiting (agr list --json names them)" in list_text
    assert child not in list_text
    await _tui(world, routed=0, running=0, outside=(1, 0),
               outside_ids=(child,), outside_log_text=("ZERO_PLAN_E2E_LOG",))


def _wait_until(predicate, *, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.025)
    raise AssertionError("timed out waiting for route transition")


@pytest.mark.asyncio
async def test_real_agr_exec_resume_transitions_and_logs(world, monkeypatch):
    plan = world.plan("agy", "codex")
    rid = plan["route_id"]
    unlinked = "01a26cec-077c-7051-a082-000000000071"
    world.codex_child(unlinked, log="RESUME_BASELINE_LOG")
    assert world.snapshot()["running_verified_count"] == 1
    binary, gate = _gated_codex_binary(world)
    monkeypatch.setenv("PATH", f"{binary}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GATE_DIR", str(gate))
    worker_log = world.root / "worker.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(worker_log))
    output = world.root / "exec-output.jsonl"

    def start(turn, *extra, input_text=None):
        monkeypatch.setenv("FAKE_TURN", str(turn))
        proc = subprocess.Popen([sys.executable, "-m", "agroute", "exec", rid,
            "--output-file", str(output), *extra, *world.flags], cwd=world.repo,
            env=os.environ.copy(), stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, text=True)
        world.procs.append(proc)
        if input_text is not None:
            proc.stdin.write(input_text)
            proc.stdin.close()
            proc.stdin = None
        return proc

    first = start(1)
    _wait_until(lambda: (gate / "turn-1-started").exists())
    _wait_until(lambda: world.row(rid)["run_state"] == "running")
    assert world.row(rid)["run_state"] == "running"
    assert world.snapshot()["running_verified_count"] == 2
    assert world.cli("list", "--json")["running_verified_count"] == 2
    assert "running: 2 verified" in world.cli("list")
    await _tui(world, routed=1, running=1, outside=(1, 0), outside_ids=(unlinked,))
    assert first.poll() is None
    (gate / "release-turn-1").touch()
    assert first.wait(timeout=20) == 0, first.stderr.read()
    assert world.row(rid)["run_state"] == "ended"
    assert world.snapshot()["running_verified_count"] == 1
    assert world.cli("list", "--json")["running_verified_count"] == 1
    assert "Do the task" in output.read_text()
    await _tui(world, routed=0, running=0, outside=(1, 0), outside_ids=(unlinked,), observed=True)
    second = start(2, "--resume", input_text="Follow up")
    _wait_until(lambda: (gate / "turn-2-started").exists())
    def resumed_running():
        if second.poll() is not None:
            raise AssertionError(f"resumed agr exec exited {second.returncode}: {second.stderr.read()}")
        return world.row(rid)["run_state"] == "running"
    _wait_until(resumed_running)
    assert world.row(rid)["run_state"] == "running"
    assert world.snapshot()["running_verified_count"] == 2
    assert world.cli("list", "--json")["running_verified_count"] == 2
    assert "running: 2 verified" in world.cli("list")
    await _tui(world, routed=1, running=1, outside=(1, 0), outside_ids=(unlinked,))
    assert second.poll() is None
    (gate / "release-turn-2").touch()
    assert second.wait(timeout=20) == 0, second.stderr.read()
    assert world.row(rid)["run_state"] == "ended"
    assert world.snapshot()["running_verified_count"] == 1
    assert world.cli("list", "--json")["running_verified_count"] == 1
    log = [json.loads(line) for line in worker_log.read_text().splitlines()]
    assert [e["value"]["method"] for e in log if e["kind"] == "stdin" and e["value"].get("method") in
            ("thread/start", "thread/resume")] == ["thread/start", "thread/resume"]
    assert "Follow up" in output.read_text()
    await _tui(world, routed=0, running=0, outside=(1, 0), outside_ids=(unlinked,),
               outside_log_text=("RESUME_BASELINE_LOG",), observed=True)
