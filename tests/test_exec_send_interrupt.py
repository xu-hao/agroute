"""`agr send` / `agr interrupt` reach running `agr exec` workers through their input channel (#195).

The workers are fake executables named `claude`, `codex` and `agy` that speak each host's input
protocol (tests/fixtures/fake_host_worker.py); no real CLI, network or user directory is touched.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

from agroute import Router
from agroute.cli import main
from agroute.exec_channel import load_channel_meta
from agroute.liveness import is_process_alive
from agroute.route_store import read_route_records

FIXTURES = Path(__file__).parent / "fixtures"


def _wait(predicate, timeout=15.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch, capsys):
        self.tmp = tmp_path
        self.capsys = capsys
        self.repo = tmp_path / "repo"
        (self.repo / ".git" / "howhard").mkdir(parents=True)
        self.cfg = self.repo / "agroute.toml"
        self.cfg.write_text(
            '[agents.agy]\nplan = "ultra-200"\n'
            '[[agents.agy.cli_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n\n'
            '[agents.codex]\nplan = "plus-20"\n'
            '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n\n'
            '[agents.claude]\nplan = "max_20x"\n'
            '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
        self.router = Router(self.cfg, project=self.repo, include_user_config=False)
        for agent in ("agy", "codex", "claude"):
            self.router.usage_set(agent, session_used_pct=10.0, session_reset_at="2026-12-01T05:00:00Z",
                                  weekly_used_pct=10.0, weekly_reset_at="2026-12-07T00:00:00Z",
                                  now="2026-12-01T00:00:00Z")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for host in ("claude", "codex", "agy"):
            exe = self.bin / host
            exe.write_text(
                f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(FIXTURES)!r})\n"
                f"import fake_host_worker\nraise SystemExit(fake_host_worker.main({host!r}))\n",
                encoding="utf-8",
            )
            exe.chmod(0o755)
        self.log = tmp_path / "worker.jsonl"
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}")
        monkeypatch.setenv("FAKE_LOG", str(self.log))
        self.flags = ["--config", str(self.cfg), "--no-user-config"]
        self.procs: list[subprocess.Popen] = []
        self._decision = 0

    def plan(self, target: str, model: str, effort: str, host: str = "agy") -> str:
        self._decision += 1
        return self.router.plan(host, {
            "decision_id": f"{self._decision:x}" * 64 if self._decision < 16 else "f" * 64,
            "chosen": {"model": f"{target}/{model}", "effort": effort},
        }, prompt="first task", now=f"2026-12-01T00:0{self._decision}:00Z")["route_id"]

    def exec(self, route_id: str, *extra: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-m", "agroute", "exec", route_id, *self.flags, *extra],
            cwd=self.repo, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.procs.append(proc)
        return proc

    def entries(self, kind: str) -> list:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row["value"] for row in rows if row["kind"] == kind]

    def cli(self, *argv: str) -> tuple[int, dict | None, str]:
        rc = main([*argv, *self.flags])
        captured = self.capsys.readouterr()
        try:
            payload = json.loads(captured.out) if captured.out.strip() else None
        except ValueError:
            payload = None
        return rc, payload, captured.err

    def kinds(self) -> list:
        if not self.log.exists():
            return []
        return [json.loads(line)["kind"] for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def wait_resumed(self, route_id: str, resumed: dict, turns: int) -> None:
        identity = {"pid": resumed["exec_pid"]}
        _wait(lambda: len(self.ended(route_id)) == turns, timeout=20, what="resumed turn to end")
        _wait(lambda: not is_process_alive(identity), what="resumed agr exec to exit")

    def ended(self, route_id: str) -> list:
        return [r.get("exit_code") for r in read_route_records(self.router.config.state_root)
                if r.get("route_id") == route_id and r.get("reason") == "cli_exit"]

    def stop(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)


@pytest.fixture
def harness(tmp_path, monkeypatch, capsys):
    h = Harness(tmp_path, monkeypatch, capsys)
    try:
        yield h
    finally:
        h.stop()


def _events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_claude_send_lands_mid_turn_then_worker_closes_and_send_resumes(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "40")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    out = harness.tmp / "claude.out"
    proc = harness.exec(rid, "--output-file", str(out))
    _wait(lambda: harness.entries("turn_started") == ["first task"], what="first turn")

    # The prompt travels over stream-json stdin; the argv keeps the worker flags and output format.
    argv = harness.entries("argv")[0]
    assert argv[:7] == ["-p", "--verbose", "--output-format", "stream-json", "--model", "claude-opus-5-5", "--effort"]
    assert "first task" not in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json" and "--replay-user-messages" in argv

    # The control socket is owner-only.
    meta = load_channel_meta(harness.router.config.state_root, rid)
    sock = Path(meta["socket"])
    assert stat.S_IMODE(sock.stat().st_mode) == 0o600
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700

    rc, sent, _ = harness.cli("send", rid, "change of plan")
    assert rc == 0, sent
    assert sent["mode"] == "live" and sent["host"] == "claude" and sent["delivery"] == "stdin"

    # One turn absorbs the message; agr exec then closes stdin and the worker exits on its own.
    assert proc.wait(timeout=20) == 0
    events = _events(out)
    results = [e for e in events if e.get("type") == "result"]
    assert [r["result"] for r in results] == ["first task | change of plan"]
    assert harness.entries("stdin_eof")
    assert harness.router.show_route(rid, all_repos=False)["route_status"] == "done"
    assert harness.ended(rid) == [0]
    session = results[0]["session_id"]
    assert load_channel_meta(harness.router.config.state_root, rid)["session_id"] == session

    # A finished, unclosed route resumes its session as a new supervised exec turn.
    monkeypatch.setenv("FAKE_STEPS", "1")
    rc, resumed, _ = harness.cli("send", rid, "follow-up question")
    assert rc == 0, resumed
    assert resumed["mode"] == "resumed" and resumed["session_id"] == session
    identity = {"pid": resumed["exec_pid"]}
    _wait(lambda: len(harness.ended(rid)) == 2, timeout=20, what="resumed turn to end")
    _wait(lambda: not is_process_alive(identity), what="resumed agr exec to exit")
    resume_argv = harness.entries("argv")[-1]
    assert resume_argv[resume_argv.index("--resume") + 1] == session
    results = [e for e in _events(out) if e.get("type") == "result"]
    assert [r["result"] for r in results] == ["first task | change of plan", "follow-up question"]
    assert harness.ended(rid) == [0, 0]

    # Closed routes refuse both commands.
    assert harness.cli("close", rid)[0] == 0
    rc, _, err = harness.cli("send", rid, "too late")
    assert rc == 1 and "already closed" in err
    rc, _, err = harness.cli("interrupt", rid)
    assert rc == 1 and "already closed" in err


def test_claude_interrupt_stops_the_running_turn(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "60")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    out = harness.tmp / "claude.out"
    proc = harness.exec(rid, "--output-file", str(out))
    _wait(lambda: harness.entries("turn_started"), what="first turn")
    rc, payload, err = harness.cli("interrupt", rid)
    assert rc == 0, err
    assert payload["mode"] == "live" and payload["delivery"] == "control_request"
    assert proc.wait(timeout=20) == 1
    requests = [e for e in harness.entries("stdin") if e.get("type") == "control_request"]
    assert [r["request"] for r in requests] == [{"subtype": "interrupt"}]
    results = [e for e in _events(out) if e.get("type") == "result"]
    assert [r["subtype"] for r in results] == ["error_during_execution"]
    assert harness.ended(rid) == [1]

    # Nothing is running now: interrupt is refused.
    rc, _, err = harness.cli("interrupt", rid)
    assert rc == 1 and "no live agr exec" in err


def test_claude_input_stays_open_while_background_tasks_run(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_BG_S", "1.0")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    out = harness.tmp / "claude.out"
    proc = harness.exec(rid, "--output-file", str(out))
    assert proc.wait(timeout=20) == 0
    results = [e.get("result") for e in _events(out) if e.get("type") == "result"]
    assert results == ["first task", "background done"]
    # stdin stays open through the task's end and the follow-up turn, and closes only after it.
    kinds = harness.kinds()
    assert "bg_followup" in kinds and kinds.index("bg_followup") < kinds.index("stdin_eof")


def test_codex_exec_runs_on_app_server_and_takes_steer_and_interrupt(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "40")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out = harness.tmp / "codex.out"
    last = harness.tmp / "last.txt"
    proc = harness.exec(rid, "--output-file", str(out), "--", "codex", "exec", "--json", "--model", "gpt-6.2-sol",
                        "-c", "model_reasoning_effort=high", "-o", str(last), "--", "first task")
    _wait(lambda: harness.entries("turn_started") == ["first task"], what="codex turn")
    assert harness.entries("argv")[0] == ["app-server", "-c", "model_reasoning_effort=high"]
    thread_start = next(e for e in harness.entries("stdin") if e.get("method") == "thread/start")
    assert thread_start["params"]["model"] == "gpt-6.2-sol"

    rc, sent, err = harness.cli("send", rid, "steer here")
    assert rc == 0, err
    assert sent["delivery"] == "turn/steer"
    assert proc.wait(timeout=20) == 0
    events = _events(out)
    assert [e["type"] for e in events] == [
        "thread.started", "turn.started", "item.started", "item.completed", "turn.completed",
    ]
    assert events[3]["item"] == {"id": "item-1", "type": "agent_message", "text": "first task | steer here"}
    assert events[4]["usage"] == {"input_tokens": 11, "cached_input_tokens": 2, "output_tokens": 5,
                                  "reasoning_output_tokens": 1}
    assert last.read_text(encoding="utf-8") == "first task | steer here"
    assert harness.router.show_route(rid, all_repos=False)["route_status"] == "done"
    assert harness.ended(rid) == [0]

    proc = harness.exec(rid, "--output-file", str(out), "--", "codex", "exec", "--json", "--", "second task")
    _wait(lambda: harness.entries("turn_started")[-1:] == ["second task"], what="second codex turn")
    rc, payload, err = harness.cli("interrupt", rid)
    assert rc == 0, err
    assert payload["delivery"] == "turn/interrupt"
    assert proc.wait(timeout=20) == 1
    assert _events(out)[-1] == {"type": "turn.failed", "error": {"message": "interrupted by agr"}}
    assert harness.ended(rid) == [0, 1]


def test_agy_send_queues_next_turn_and_interrupt_is_refused(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "15")
    rid = harness.plan("agy", "gemini-4-carbon-medium", "medium", host="claude")
    out = harness.tmp / "agy.out"
    proc = harness.exec(rid, "--output-file", str(out))
    _wait(lambda: harness.entries("turn_started") == ["first task"], what="agy turn")
    argv = harness.entries("argv")[0]
    assert "-p" not in argv and "first task" not in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"

    rc, _, err = harness.cli("interrupt", rid)
    assert rc == 1 and "no interrupt" in err
    rc, sent, err = harness.cli("send", rid, "next step")
    assert rc == 0, err
    assert sent["delivery"] == "stdin" and sent["host"] == "agy"
    assert proc.wait(timeout=30) == 0
    responses = [e["result"]["response"] for e in _events(out) if e.get("event") == "result"]
    assert responses == ["first task", "next step"]


def test_send_and_interrupt_refuse_routes_without_a_live_channel(harness, monkeypatch):
    rc, _, err = harness.cli("send", "route-000000000000", "hello")
    assert rc == 1 and "unknown planned route" in err
    rc, _, err = harness.cli("interrupt", "route-000000000000")
    assert rc == 1 and "unknown planned route" in err

    rid = harness.plan("claude", "claude-opus-5-5", "high")
    rc, _, err = harness.cli("send", rid, "hello")
    assert rc == 1 and "has no agr exec worker" in err
    rc, _, err = harness.cli("interrupt", rid)
    assert rc == 1 and "has no agr exec worker" in err

    # --no-channel keeps the old pass-through behaviour: argv unchanged, no messages.
    monkeypatch.setenv("FAKE_STEPS", "1")
    proc = harness.exec(rid, "--no-channel", "--", sys.executable, "-c", "print('plain worker')")
    stdout, _ = proc.communicate(timeout=20)
    assert proc.returncode == 0 and stdout.decode().strip() == "plain worker"
    rc, _, err = harness.cli("send", rid, "hello")
    assert rc == 1 and "without an input channel" in err


def test_send_reads_message_from_stdin(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "40")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    out = harness.tmp / "claude.out"
    proc = harness.exec(rid, "--output-file", str(out))
    _wait(lambda: harness.entries("turn_started"), what="first turn")
    monkeypatch.setattr("sys.stdin", io.StringIO("piped message"))
    rc, sent, err = harness.cli("send", rid, "-")
    assert rc == 0, err
    assert proc.wait(timeout=20) == 0
    assert [e["result"] for e in _events(out) if e.get("type") == "result"] == ["first task | piped message"]


def test_codex_steer_answered_after_turn_completes_still_closes(harness, monkeypatch):
    # The steer reply arrives after `turn/completed`: the input must close once the reply lands.
    monkeypatch.setenv("FAKE_STEPS", "40")
    monkeypatch.setenv("FAKE_ORDER", "completed_first")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out = harness.tmp / "codex.out"
    proc = harness.exec(rid, "--output-file", str(out))
    _wait(lambda: harness.entries("turn_started"), what="codex turn")
    rc, sent, err = harness.cli("send", rid, "steer here")
    assert rc == 0, err
    assert sent["delivery"] == "turn/steer"
    assert proc.wait(timeout=20) == 0
    assert harness.entries("stdin_eof")


def test_claude_interrupt_ack_after_result_is_awaited(harness, monkeypatch):
    # The worker reports the interrupted result before acknowledging: keep input open for the ack.
    monkeypatch.setenv("FAKE_STEPS", "60")
    monkeypatch.setenv("FAKE_ORDER", "result_first")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    proc = harness.exec(rid, "--output-file", str(harness.tmp / "claude.out"))
    _wait(lambda: harness.entries("turn_started"), what="first turn")
    rc, payload, err = harness.cli("interrupt", rid)
    assert rc == 0, err
    assert payload["delivery"] == "control_request"
    assert proc.wait(timeout=20) == 1


def test_codex_send_resumes_finished_thread(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out = harness.tmp / "codex.out"
    assert harness.exec(rid, "--output-file", str(out)).wait(timeout=20) == 0
    thread_id = _events(out)[0]["thread_id"]
    rc, resumed, err = harness.cli("send", rid, "follow-up question")
    assert rc == 0, err
    assert resumed["mode"] == "resumed" and resumed["session_id"] == thread_id
    harness.wait_resumed(rid, resumed, 2)
    opened = [e for e in harness.entries("stdin") if e.get("method") in ("thread/start", "thread/resume")]
    assert [e["method"] for e in opened] == ["thread/start", "thread/resume"]
    assert opened[1]["params"]["threadId"] == thread_id
    texts = [e["item"]["text"] for e in _events(out) if e.get("type") == "item.completed"]
    assert texts == ["first task", "follow-up question"]
    assert harness.ended(rid) == [0, 0]


def test_agy_send_resumes_finished_conversation(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("agy", "gemini-4-carbon-medium", "medium", host="claude")
    out = harness.tmp / "agy.out"
    assert harness.exec(rid, "--output-file", str(out)).wait(timeout=20) == 0
    conversation = _events(out)[0]["conversation_id"]
    rc, resumed, err = harness.cli("send", rid, "follow-up question")
    assert rc == 0, err
    assert resumed["mode"] == "resumed" and resumed["session_id"] == conversation
    harness.wait_resumed(rid, resumed, 2)
    argv = harness.entries("argv")[-1]
    assert argv[argv.index("--conversation") + 1] == conversation
    assert "-p" not in argv
    responses = [e["result"]["response"] for e in _events(out) if e.get("event") == "result"]
    assert responses == ["first task", "follow-up question"]


def test_codex_turn_start_error_fails_the_exec(harness, monkeypatch):
    monkeypatch.setenv("FAKE_TURN_START_ERROR", "1")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out = harness.tmp / "codex.out"
    assert harness.exec(rid, "--output-file", str(out)).wait(timeout=20) == 1
    assert any(e.get("type") == "error" and "turn rejected" in e.get("message", "") for e in _events(out))
    assert harness.ended(rid) == [1]


def test_codex_output_schema_is_sent_and_unreadable_schema_fails(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    schema = harness.repo / "schema.json"
    schema.write_text('{"type": "object"}', encoding="utf-8")
    out = harness.tmp / "codex.out"
    proc = harness.exec(rid, "--output-file", str(out), "--", "codex", "exec", "--json",
                        "--output-schema", "schema.json", "--", "task")
    assert proc.wait(timeout=20) == 0
    assert harness.entries("turn_params")[-1]["outputSchema"] == {"type": "object"}

    bad = harness.tmp / "bad.out"
    proc = harness.exec(rid, "--output-file", str(bad), "--", "codex", "exec", "--json",
                        "--output-schema", "missing.json", "--", "task")
    assert proc.wait(timeout=20) == 1
    errors = [e["message"] for e in _events(bad) if e.get("type") == "error"]
    assert errors and "--output-schema" in errors[0] and "missing.json" in errors[0]
    assert len(harness.entries("turn_params")) == 1


def test_claude_input_closes_when_no_followup_turn_starts(harness, monkeypatch):
    # A background task ends but Claude starts no follow-up turn: the input closes after the grace period.
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_BG_S", "0.5")
    monkeypatch.setenv("FAKE_BG_FOLLOWUP", "0")
    monkeypatch.setenv("AGROUTE_EXEC_FOLLOWUP_GRACE_S", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    out = harness.tmp / "claude.out"
    proc = harness.exec(rid, "--output-file", str(out))
    assert proc.wait(timeout=20) == 0
    assert harness.entries("stdin_eof")
    assert [e.get("result") for e in _events(out) if e.get("type") == "result"] == ["first task"]
    assert harness.router.show_route(rid, all_repos=False)["route_status"] == "done"
    assert harness.ended(rid) == [0]


def test_codex_interrupt_ack_after_turn_completes_is_awaited(harness, monkeypatch):
    # Codex reports the interrupted turn before answering `turn/interrupt`: keep input open for the reply.
    monkeypatch.setenv("FAKE_STEPS", "60")
    monkeypatch.setenv("FAKE_ORDER", "interrupt_completed_first")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    proc = harness.exec(rid, "--output-file", str(harness.tmp / "codex.out"))
    _wait(lambda: harness.entries("turn_started"), what="codex turn")
    rc, payload, err = harness.cli("interrupt", rid)
    assert rc == 0, err
    assert payload["delivery"] == "turn/interrupt"
    assert proc.wait(timeout=20) == 1


@pytest.mark.parametrize("raw", ["inf", "infinity", "-inf", "nan", "-1", "soon"])
def test_followup_grace_rejects_unbounded_or_invalid_overrides(monkeypatch, raw):
    from agroute.exec_channel import CLAUDE_FOLLOWUP_GRACE_S, _followup_grace_s

    monkeypatch.setenv("AGROUTE_EXEC_FOLLOWUP_GRACE_S", raw)
    assert _followup_grace_s() == CLAUDE_FOLLOWUP_GRACE_S
    monkeypatch.setenv("AGROUTE_EXEC_FOLLOWUP_GRACE_S", "2.5")
    assert _followup_grace_s() == 2.5


def test_close_timer_never_closes_input_before_the_first_prompt(harness, monkeypatch, tmp_path):
    # A channel whose start runs past one close-timer tick must still deliver its first prompt.
    from agroute.exec_channel import AgyChannel, ExecSupervisor, build_channel

    class SlowStartAgy(AgyChannel):
        def start(self):
            time.sleep(0.6)
            super().start()

    monkeypatch.setenv("FAKE_STEPS", "1")
    channel, reason = build_channel(SlowStartAgy, ["agy", "--output-format", "stream-json", "-p", "first task"],
                                    prompt=None)
    assert reason is None
    proc = subprocess.Popen(channel.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    out_path = tmp_path / "slow.out"
    with out_path.open("wb") as out:
        supervisor = ExecSupervisor(channel, proc, out, None)
        try:
            supervisor.start()
            assert supervisor.wait() == 0
        finally:
            supervisor.shutdown()
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            proc.stdout.close()
    assert harness.entries("turn_started") == ["first task"]
    assert [e["result"]["response"] for e in _events(out_path) if e.get("event") == "result"] == ["first task"]


def test_worker_that_exits_without_reading_its_prompt_keeps_its_exit_and_output(harness, monkeypatch, tmp_path):
    # A worker may exit before reading stdin (a stub or a startup failure): agr exec reports the
    # worker's own exit code and output instead of failing on the broken input pipe.
    quick = tmp_path / "quick-bin"
    quick.mkdir()
    stub = quick / "claude"
    stub.write_text("#!/bin/sh\nexec 0<&-\necho 'stub worker'\nexit 3\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{quick}{os.pathsep}{os.environ['PATH']}")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    proc = harness.exec(rid)
    stdout, stderr = proc.communicate(timeout=20)
    assert proc.returncode == 3, stderr.decode()
    assert stdout.decode().strip() == "stub worker"
    assert harness.ended(rid) == [3]


def _exec_in_process(harness, rid, *extra):
    rc = main(["exec", rid, *harness.flags, *extra])
    return rc, harness.capsys.readouterr()


def test_non_epipe_error_on_first_prompt_write_fails_the_exec(harness, monkeypatch):
    # Only a broken pipe means "the worker left"; EIO and the like must fail `agr exec`.
    import errno

    import agroute.routes as routes_mod

    real_popen = subprocess.Popen

    class FailingStdin:
        def __init__(self, inner):
            self.inner = inner

        def write(self, data):
            raise OSError(errno.EIO, "Input/output error")

        def flush(self):
            pass

        def close(self):
            self.inner.close()

    def popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        if kwargs.get("stdin") == subprocess.PIPE:
            proc.stdin = FailingStdin(proc.stdin)
        return proc

    monkeypatch.setattr(routes_mod.subprocess, "Popen", popen)
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    rc, captured = _exec_in_process(harness, rid, "--output-file", str(harness.tmp / "eio.out"))
    assert rc == 1, captured.err
    assert "Input/output error" in captured.err
    assert harness.entries("turn_started") == []
    ended = harness.ended(rid)
    assert len(ended) == 1 and ended[0] != 0


def test_unrelated_channel_start_error_propagates(harness, monkeypatch):
    from agroute.exec_channel import ClaudeChannel
    from agroute.validation import AgRouteError

    def boom(self):
        raise AgRouteError("channel start exploded")

    monkeypatch.setattr(ClaudeChannel, "start", boom)
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    rc, captured = _exec_in_process(harness, rid, "--output-file", str(harness.tmp / "boom.out"))
    assert rc == 1 and "channel start exploded" in captured.err
    ended = harness.ended(rid)
    assert len(ended) == 1 and ended[0] != 0


def test_live_worker_that_closes_stdin_is_terminated_after_the_drain_grace(harness, monkeypatch, tmp_path):
    # The prompt never reached the worker and it does not exit: fail within the bound, not hang.
    quick = tmp_path / "quick-bin"
    quick.mkdir()
    stub = quick / "claude"
    stub.write_text("#!/bin/sh\nexec 0<&-\nexec sleep 60\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{quick}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AGROUTE_EXEC_DRAIN_GRACE_S", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    started = time.monotonic()
    proc = harness.exec(rid)
    _, stderr = proc.communicate(timeout=20)
    assert time.monotonic() - started < 15
    assert proc.returncode != 0 and "Broken pipe" in stderr.decode()
    ended = harness.ended(rid)
    assert len(ended) == 1 and ended[0] != 0
    worker = next(r["worker_process"] for r in read_route_records(harness.router.config.state_root)
                  if r.get("route_id") == rid and r.get("worker_process"))
    assert not is_process_alive(worker)


def test_worker_that_closes_stdin_and_writes_200kb_drains_fully(harness, monkeypatch, tmp_path):
    quick = tmp_path / "quick-bin"
    quick.mkdir()
    stub = quick / "claude"
    stub.write_text("#!/bin/sh\nexec 0<&-\nhead -c 200000 /dev/zero | tr '\\0' x\necho\nexit 3\n",
                    encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{quick}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AGROUTE_EXEC_DRAIN_GRACE_S", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    proc = harness.exec(rid)
    stdout, stderr = proc.communicate(timeout=20)
    assert proc.returncode == 3, stderr.decode()
    assert len(stdout) == 200001
    assert harness.ended(rid) == [3]


@pytest.mark.parametrize("raw", ["inf", "nan", "-2", "later"])
def test_drain_grace_rejects_unbounded_or_invalid_overrides(monkeypatch, raw):
    from agroute import exec_channel

    monkeypatch.setenv("AGROUTE_EXEC_DRAIN_GRACE_S", raw)
    assert exec_channel._drain_grace_s() == exec_channel.INPUT_DRAIN_GRACE_S
    monkeypatch.setenv("AGROUTE_EXEC_DRAIN_GRACE_S", "0.5")
    assert exec_channel._drain_grace_s() == 0.5
