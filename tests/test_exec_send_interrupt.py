"""`agr send` / `agr interrupt` reach running `agr exec` workers through their input channel (#195).

The workers are fake executables named `claude`, `codex` and `agy` that speak each host's input
protocol (tests/fixtures/fake_host_worker.py); no real CLI, network or user directory is touched.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

import pytest

from agroute import AgRouteError, Router, exec_channel, liveness, routes
from agroute.cli import main
from agroute.exec_channel import EXEC_CHANNEL_FORMAT, channel_paths, load_channel_meta, write_channel_meta
from agroute.liveness import capture_process_identity, is_process_alive
from agroute.route_store import ROUTE_ATTACH_FORMAT, append_route_records, read_route_records
from agroute.trust import _shell_word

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
        self.resumed_pgids: list[int] = []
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
            start_new_session=True,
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
        if argv[:1] == ("send",) and isinstance(payload, dict) and payload.get("mode") == "resumed":
            exec_pid = payload.get("exec_pid")
            if isinstance(exec_pid, int) and exec_pid > 0:
                self.resumed_pgids.append(exec_pid)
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

    @staticmethod
    def _signal_pgid(pgid: int, sig: int) -> None:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def stop(self):
        pgids = [proc.pid for proc in self.procs] + list(self.resumed_pgids)
        resumed = set(self.resumed_pgids)
        for pgid in pgids:
            self._signal_pgid(pgid, signal.SIGTERM)
        deadline = time.monotonic() + 2.0
        for proc in self.procs:
            if proc.poll() is None:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    pass
        for pgid in pgids:
            self._signal_pgid(pgid, signal.SIGKILL)
        for proc in self.procs:
            proc.communicate(timeout=10)
        for pgid in pgids:
            end = time.monotonic() + 2.0
            while time.monotonic() < end:
                if pgid in resumed:
                    try:
                        os.waitpid(pgid, os.WNOHANG)
                    except ChildProcessError:
                        pass
                try:
                    os.killpg(pgid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                time.sleep(0.02)
        self.procs.clear()
        self.resumed_pgids.clear()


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


def test_claude_worker_keeps_its_launch_permissions_through_interrupt_resume_and_send(harness, monkeypatch):
    user = harness.tmp / "user.toml"
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user))
    harness.flags = ["--config", str(harness.cfg)]

    def configure(settings: str) -> None:
        user.write_text(f"[agents.claude]\n{settings}\n", encoding="utf-8")
        harness.router = Router(harness.cfg, project=harness.repo)

    configure('cli_permission_mode = "acceptEdits"\ncli_allowed_tools = ["Bash(git *)", "Edit"]')
    monkeypatch.setenv("FAKE_STEPS", "60")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    proc = harness.exec(rid, "--output-file", str(harness.tmp / "claude.out"))
    _wait(lambda: harness.entries("turn_started") == ["first task"], what="first turn")
    launched = harness.entries("argv")[0]
    permissions = ["--permission-mode", "acceptEdits", "--allowedTools", "Bash(git *),Edit", "--model"]
    assert launched[4:9] == permissions
    assert "first task" not in launched

    rc, stopped, err = harness.cli("interrupt", rid)
    assert rc == 0 and stopped["mode"] == "live", err
    assert proc.wait(timeout=20) == 1

    # The resumed turn reruns the launch argv, not what the configuration says by then.
    configure('cli_permission_mode = "auto"\ncli_allowed_tools = ["Bash"]')
    rc, resumed, err = harness.cli("send", rid, "follow-up question")
    assert rc == 0 and resumed["mode"] == "resumed", err
    _wait(lambda: harness.entries("turn_started") == ["first task", "follow-up question"], what="resumed turn")
    rc, sent, err = harness.cli("send", rid, "change of plan")
    assert rc == 0 and sent["mode"] == "live", err
    harness.wait_resumed(rid, resumed, 2)
    resume_argv = harness.entries("argv")[-1]
    assert resume_argv[resume_argv.index("--resume") + 1] == resumed["session_id"]
    assert resume_argv[4:9] == permissions
    assert resume_argv.count("--permission-mode") == resume_argv.count("--allowedTools") == 1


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


@pytest.mark.parametrize("order", ["", "last_only"])
def test_codex_exec_runs_on_app_server_and_takes_steer_and_interrupt(harness, monkeypatch, order):
    monkeypatch.setenv("FAKE_ORDER", order)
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


def test_a_shell_with_another_runtime_directory_is_told_which_one_to_set(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "60")
    store = harness.tmp / ("long" * 25)
    harness.router = Router(harness.cfg, project=harness.repo, state_directory=store, include_user_config=False)
    harness.flags += ["--state-dir", str(store)]
    short = os.environ["XDG_RUNTIME_DIR"]
    runtime = Path(short) / "a \x1b"
    runtime.mkdir()
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    monkeypatch.chdir(runtime)
    monkeypatch.setenv("XDG_RUNTIME_DIR", ".")  # a relative path is stored as an absolute one
    proc = subprocess.Popen(
        [sys.executable, "-m", "agroute", "exec", rid, *harness.flags, "--output-file", str(harness.tmp / "out")],
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    harness.procs.append(proc)
    _wait(lambda: harness.entries("turn_started") == ["first task"], what="claude turn")
    assert len(os.fsencode(store / "exec" / f"{rid}.sock")) > 100
    for other in (None, short):
        monkeypatch.delenv("XDG_RUNTIME_DIR") if other is None else monkeypatch.setenv("XDG_RUNTIME_DIR", other)
        for argv in (["interrupt", rid], ["send", rid, "again"]):
            started = time.monotonic()
            rc, _, err = harness.cli(*argv)
            assert rc == 1 and f"set XDG_RUNTIME_DIR={_shell_word(runtime)} and try again" in err
            assert "\x1b" not in err and time.monotonic() - started < 10
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    rc, sent, err = harness.cli("interrupt", rid)
    assert rc == 0 and sent["mode"] == "live", err
    assert proc.wait(timeout=20) == 1
    # Nobody has to set anything when the process has ended, or when another directory would not help.
    place = channel_paths(store, rid)[1]
    monkeypatch.setenv("XDG_RUNTIME_DIR", short)
    rc, _, err = harness.cli("interrupt", rid)
    assert rc == 1 and "has no live agr exec worker" in err
    meta = {**load_channel_meta(store, rid), "exec_process": capture_process_identity(os.getpid())}
    unowned = str(channel_paths(store, rid, runtime="/")[1])
    cases = [{"socket": stored} for stored in (
        str(channel_paths(store, rid)[1]), str(place.relative_to(runtime)), "/x.sock", None, 5,
        f"/a{chr(0xD800)}/agroute/d/{rid}.sock", *([unowned] if os.geteuid() else []),
        str(channel_paths(store, rid, runtime=f"{short}/missing")[1]),
    )]
    # A process that is known only by its number can be any process.
    cases += [{"socket": str(place), "exec_process": process} for process in (
        {"pid": os.getpid()}, {**meta["exec_process"], "start_token": None}, {**meta["exec_process"], "start_token": 5}, None, [], "x",
    )]
    record = channel_paths(store, rid)[0]
    for change in cases:
        record.write_text(json.dumps({**meta, **change}))
        rc, _, err = harness.cli("interrupt", rid)
        assert rc == 1 and "has no live agr exec worker" in err, change
    record.write_text(json.dumps({**meta, "socket": str(place)}))
    assert "set XDG_RUNTIME_DIR=" in harness.cli("interrupt", rid)[2]
    # On a system that does not tell when a process started, its number says nothing either.
    unknown = {"pid": os.getpid(), "start_token": None, "boot_id": None}
    monkeypatch.setattr(exec_channel, "capture_process_identity", lambda pid: dict(unknown))
    record.write_text(json.dumps({**meta, "socket": str(place), "exec_process": unknown}))
    assert "has no live agr exec worker" in harness.cli("interrupt", rid)[2]


def test_a_number_too_large_for_a_process_is_no_process():
    assert liveness._parse_ps_entry(10**30) is None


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


def _assert_codex_turn_usage(out):
    assert [e["usage"] for e in _events(out) if e["type"] == "turn.completed"] == [
        {"input_tokens": 11, "cached_input_tokens": 2, "output_tokens": 5, "reasoning_output_tokens": 1},
        {"input_tokens": 16, "cached_input_tokens": 8, "output_tokens": 12, "reasoning_output_tokens": 4},
    ]


def test_codex_turn_usage_ignores_decrease_until_previous_high_is_exceeded(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_ORDER", "counter_recovery")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out = harness.tmp / "codex.out"
    assert harness.exec(rid, "--output-file", str(out)).wait(timeout=20) == 0
    assert [e["usage"] for e in _events(out) if e["type"] == "turn.completed"] == [
        {"input_tokens": 11, "cached_input_tokens": 2, "output_tokens": 5, "reasoning_output_tokens": 1},
    ]


def test_codex_turn_usage_after_steer_arrives_too_late(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "40")
    monkeypatch.setenv("FAKE_ORDER", "steer_too_late")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out = harness.tmp / "codex.out"
    proc = harness.exec(rid, "--output-file", str(out))
    _wait(lambda: harness.entries("turn_started"), what="codex turn")
    rc, sent, err = harness.cli("send", rid, "follow-up question")
    assert rc == 0, err
    assert sent["delivery"] == "turn/start"
    assert proc.wait(timeout=20) == 0
    _assert_codex_turn_usage(out)


def test_codex_turn_usage_matches_paired_session_increases(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_ORDER", "paired_counters")
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out = harness.tmp / "codex.out"
    assert harness.exec(rid, "--output-file", str(out)).wait(timeout=20) == 0
    rc, resumed, err = harness.cli("send", rid, "follow-up question")
    assert rc == 0, err
    assert resumed["mode"] == "resumed" and resumed["session_id"] == _events(out)[0]["thread_id"]
    harness.wait_resumed(rid, resumed, 2)
    # Native exec reports cumulative session totals even in the second process.
    usage = [e["usage"] for e in _events(out) if e["type"] == "turn.completed"]
    keys = ("input_tokens", "cached_input_tokens", "output_tokens")
    turns = [tuple(row[key] for key in keys) for row in usage]
    assert turns == [(23555, 21083, 51), (25107, 24325, 51)]
    assert tuple(map(sum, zip(*turns))) == (48662, 45408, 102)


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
    _assert_codex_turn_usage(out)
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


def test_resume_log_without_output_files_keeps_worker_stderr_out_of_the_stream(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    agy = harness.bin / "agy"
    agy.write_text(
        agy.read_text(encoding="utf-8").replace(
            "import fake_host_worker\n",
            "import fake_host_worker\nprint('error: quota reached', file=sys.stderr, flush=True)\n",
        ),
        encoding="utf-8",
    )
    rid = harness.plan("agy", "gemini-4-carbon-medium", "medium", host="claude")
    assert harness.exec(rid).wait(timeout=20) == 0
    rc, resumed, err = harness.cli("send", rid, "follow-up question")
    assert rc == 0, err
    harness.wait_resumed(rid, resumed, 2)
    exec_dir = Path(harness.router.config.state_root) / "exec"
    stream = _events(exec_dir / f"{rid}.resume.log")
    assert [e["result"]["response"] for e in stream if e.get("event") == "result"] == ["follow-up question"]
    assert "error: quota reached" in (exec_dir / f"{rid}.resume.stderr.log").read_text(encoding="utf-8")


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


def _live_exec_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("agr-exec-") and t.is_alive()]


class _FinishedExecProc:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()

    def wait(self):
        return self.returncode


def test_exec_supervisor_shutdown_twice_is_idempotent(tmp_path):
    from agroute.exec_channel import ExecSupervisor, WorkerChannel

    class NoPromptChannel(WorkerChannel):
        def start(self):
            pass

    socket_path = tmp_path / "control.sock"
    supervisor = ExecSupervisor(NoPromptChannel([], ""), _FinishedExecProc(), None, socket_path)
    supervisor.bind_socket()
    supervisor.start()
    assert supervisor.wait() == 0
    supervisor.shutdown()
    supervisor.shutdown()
    assert not socket_path.exists()
    assert _live_exec_threads() == []


def test_exec_supervisor_wait_after_failed_start_skips_unstarted_reader():
    from agroute.exec_channel import ExecSupervisor, WorkerChannel
    from agroute.validation import AgRouteError

    class FailingChannel(WorkerChannel):
        def start(self):
            raise AgRouteError("startup failed")

    supervisor = ExecSupervisor(FailingChannel([], ""), _FinishedExecProc(7), None, None)
    with pytest.raises(AgRouteError, match="startup failed"):
        supervisor.start()
    assert len(supervisor._threads) == 1 and supervisor._threads[0].ident is None
    assert supervisor.wait() == 7
    supervisor.shutdown()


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
    assert _live_exec_threads() == []
    meta = load_channel_meta(harness.router.config.state_root, rid)
    assert meta is not None and meta.get("socket") and not Path(meta["socket"]).exists()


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
    assert _live_exec_threads() == []
    meta = load_channel_meta(harness.router.config.state_root, rid)
    assert meta is not None and meta.get("socket") and not Path(meta["socket"]).exists()


def test_drain_timeout_joins_reader_thread_and_flushes_output_before_closing(harness, monkeypatch, tmp_path):
    # When the first-prompt drain times out, shutdown() must join agr-exec-reader before
    # ExitStack closes the output file so no reader thread leaks and buffered output is preserved.
    from agroute.exec_channel import ClaudeChannel

    quick = tmp_path / "quick-bin"
    quick.mkdir()
    stub = quick / "claude"
    ready = tmp_path / "child-ready"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys, time\n"
        "os.close(0)\n"
        "sys.stdout.write('startup-line\\n')\n"
        "sys.stdout.flush()\n"
        "def on_term(signum, frame):\n"
        "    sys.stdout.write('on-term-line\\n')\n"
        "    sys.stdout.flush()\n"
        "    raise SystemExit(143)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        f"open({str(ready)!r}, 'w').close()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    orig_handle_line = ClaudeChannel.handle_line
    orig_start = ClaudeChannel.start

    def start_after_child_ready(self):
        _wait(ready.exists, what="child to close stdin and install its SIGTERM handler")
        return orig_start(self)

    def slow_term_line(self, raw):
        if b"on-term-line" in raw:
            time.sleep(0.6)
        return orig_handle_line(self, raw)

    monkeypatch.setattr(ClaudeChannel, "start", start_after_child_ready)
    monkeypatch.setattr(ClaudeChannel, "handle_line", slow_term_line)
    monkeypatch.setenv("PATH", f"{quick}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AGROUTE_EXEC_DRAIN_GRACE_S", "0.2")

    rid = harness.plan("claude", "claude-opus-5-5", "high")
    out = harness.tmp / "drain-timeout.out"
    rc, captured = _exec_in_process(harness, rid, "--output-file", str(out))
    assert rc == 1 and "Broken pipe" in captured.err
    assert _live_exec_threads() == []
    assert out.read_text(encoding="utf-8").splitlines() == ["startup-line", "on-term-line"]
    ended = harness.ended(rid)
    assert len(ended) == 1 and ended[0] != 0
    worker = next(r["worker_process"] for r in read_route_records(harness.router.config.state_root)
                  if r.get("route_id") == rid and r.get("worker_process"))
    assert not is_process_alive(worker)
    meta = load_channel_meta(harness.router.config.state_root, rid)
    assert meta is not None and meta.get("socket") and not Path(meta["socket"]).exists()


def test_exec_normal_and_exit_within_grace_leave_no_live_exec_threads(harness, monkeypatch, tmp_path):
    # Normal completion and exit-within-grace paths must also leave zero live agr-exec-* threads.
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid_ok = harness.plan("claude", "claude-opus-5-5", "high")
    out_ok = harness.tmp / "normal.out"
    rc, captured = _exec_in_process(harness, rid_ok, "--output-file", str(out_ok))
    assert rc == 0, captured.err
    assert _live_exec_threads() == []
    meta_ok = load_channel_meta(harness.router.config.state_root, rid_ok)
    assert meta_ok is not None and meta_ok.get("socket") and not Path(meta_ok["socket"]).exists()

    quick = tmp_path / "quick-grace-bin"
    quick.mkdir()
    stub = quick / "claude"
    stub.write_text("#!/bin/sh\nexec 0<&-\necho 'exited-in-grace'\nexit 3\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{quick}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AGROUTE_EXEC_DRAIN_GRACE_S", "2")
    rid_grace = harness.plan("claude", "claude-opus-5-5", "high")
    out_grace = harness.tmp / "grace.out"
    rc, captured = _exec_in_process(harness, rid_grace, "--output-file", str(out_grace))
    assert rc == 3, captured.err
    assert _live_exec_threads() == []
    assert out_grace.read_text(encoding="utf-8").strip() == "exited-in-grace"
    meta_grace = load_channel_meta(harness.router.config.state_root, rid_grace)
    assert meta_grace is not None and meta_grace.get("socket") and not Path(meta_grace["socket"]).exists()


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


@pytest.mark.parametrize("remove_log_dir", [False, True])
def test_fake_codex_app_server_exits_promptly_when_stdin_closes_mid_turn(harness, tmp_path, remove_log_dir):
    # Closing stdin mid-turn must let fake codex app-server exit promptly even if FAKE_LOG's dir is gone.
    log_dir = tmp_path / "ephemeral-log"
    log_dir.mkdir()
    log_path = log_dir / "worker.jsonl"
    env = {
        **os.environ,
        "FAKE_LOG": str(log_path),
        "FAKE_STEPS": "200",
        "FAKE_STEP_S": "0.05",
    }
    proc = subprocess.Popen(
        [str(harness.bin / "codex"), "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        assert proc.stdin is not None
        for msg in (
            {"id": 1, "method": "initialize", "params": {}},
            {"id": 2, "method": "thread/start", "params": {"model": "gpt-6.2-sol"}},
            {"id": 3, "method": "turn/start", "params": {"input": [{"type": "text", "text": "first task"}]}},
        ):
            proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        proc.stdin.flush()
        _wait(
            lambda: log_path.exists() and any(
                json.loads(line).get("kind") == "turn_started"
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ),
            what="fake codex turn to start",
        )
        if remove_log_dir:
            shutil.rmtree(log_dir)
        proc.stdin.close()
        assert proc.wait(timeout=3) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def test_harness_stop_leaves_no_live_worker_mid_turn(harness, monkeypatch):
    # Stopping a mid-turn agr exec (direct or resumed) must terminate the whole worker process group.
    def _latest_worker(route_id: str) -> dict:
        workers = [
            r["worker_process"]
            for r in read_route_records(harness.router.config.state_root)
            if r.get("route_id") == route_id and r.get("worker_process")
        ]
        return workers[-1]

    cleanup_pids: list[int] = []
    cleanup_pgids: list[int] = []
    try:
        monkeypatch.setenv("FAKE_STEPS", "10")
        monkeypatch.setenv("FAKE_STEP_S", "30")
        rid = harness.plan("codex", "gpt-6.2-sol", "high")
        harness.exec(rid, "--output-file", str(harness.tmp / "codex.out"))
        _wait(lambda: harness.entries("turn_started") == ["first task"], what="codex turn")
        worker = _latest_worker(rid)
        cleanup_pids.append(worker["pid"])
        assert is_process_alive(worker)

        harness.stop()
        assert not is_process_alive(worker)

        # Even if agr exec itself was killed first (poll() is not None), stop() still cleans up its worker.
        rid_orphan = harness.plan("codex", "gpt-6.2-sol", "high")
        proc_orphan = harness.exec(rid_orphan, "--output-file", str(harness.tmp / "orphan.out"))
        _wait(lambda: len(harness.entries("turn_started")) == 2, what="orphan codex turn")
        orphan_worker = _latest_worker(rid_orphan)
        cleanup_pids.append(orphan_worker["pid"])
        proc_orphan.kill()
        proc_orphan.wait(timeout=5)
        assert is_process_alive(orphan_worker)

        harness.stop()
        assert not is_process_alive(orphan_worker)

        # Also verify a resumed agr exec turn stopped mid-turn leaves neither agr exec nor worker alive.
        monkeypatch.setenv("FAKE_STEPS", "1")
        monkeypatch.setenv("FAKE_STEP_S", "0.05")
        rid2 = harness.plan("codex", "gpt-6.2-sol", "high")
        out2 = harness.tmp / "codex2.out"
        assert harness.exec(rid2, "--output-file", str(out2)).wait(timeout=20) == 0

        monkeypatch.setenv("FAKE_STEPS", "10")
        monkeypatch.setenv("FAKE_STEP_S", "30")
        rc, resumed, err = harness.cli("send", rid2, "follow-up")
        assert rc == 0, err
        assert resumed["mode"] == "resumed"
        cleanup_pgids.append(resumed["exec_pid"])
        _wait(lambda: harness.entries("turn_started")[-1:] == ["follow-up"], what="resumed codex turn")
        resumed_worker = _latest_worker(rid2)
        cleanup_pids.append(resumed_worker["pid"])
        assert is_process_alive(resumed_worker)

        harness.stop()
        assert not is_process_alive({"pid": resumed["exec_pid"]})
        assert not is_process_alive(resumed_worker)
    finally:
        for pgid in cleanup_pgids:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for pid in cleanup_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)


def _install_fake_hosts(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for host in ("claude", "codex", "agy"):
        exe = bin_dir / host
        exe.write_text(
            f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(FIXTURES)!r})\n"
            f"import fake_host_worker\nraise SystemExit(fake_host_worker.main({host!r}))\n",
            encoding="utf-8",
        )
        exe.chmod(0o755)


def _worker_entries(log_path: Path, kind: str) -> list:
    if not log_path.exists():
        return []
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row["value"] for row in rows if row["kind"] == kind]


def _ended_codes(state_root: Path, route_id: str) -> list:
    return [
        r.get("exit_code")
        for r in read_route_records(state_root)
        if r.get("route_id") == route_id and r.get("reason") == "cli_exit"
    ]


def _kill_pgids(pgids: list[int]) -> None:
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + 2.0
    for pgid in pgids:
        while time.monotonic() < deadline:
            try:
                os.waitpid(pgid, os.WNOHANG)
            except ChildProcessError:
                pass
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                break
            time.sleep(0.02)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


@pytest.mark.parametrize("external_kind", ["scratch", "other_git_repo"])
@pytest.mark.parametrize("explicit_state_dir", [False, True])
def test_send_resumes_worker_with_external_cwd_outside_project(
    tmp_path, monkeypatch, external_kind, explicit_state_dir
):
    project = tmp_path / "project"
    _init_git_repo(project)

    external_cwd = tmp_path / f"external-{external_kind}"
    if external_kind == "other_git_repo":
        _init_git_repo(external_cwd)
        other_router = Router(project=external_cwd, include_user_config=False)
        other_router.usage_set(
            "codex", session_used_pct=5.0, session_reset_at="2026-12-01T05:00:00Z",
            weekly_used_pct=5.0, weekly_reset_at="2026-12-07T00:00:00Z",
            now="2026-12-01T00:00:00Z",
        )
        # Put an unrelated agroute.toml inside the external repo to ensure resumed agr exec never reads it.
        (external_cwd / "agroute.toml").write_text("not_valid_key = 1\n", encoding="utf-8")
    else:
        external_cwd.mkdir()

    user_cfg = tmp_path / "user-config.toml"
    user_cfg.write_text(
        '[agents.codex]\nplan = "plus-20"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n',
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    _install_fake_hosts(bin_dir)
    worker_log = tmp_path / "worker.jsonl"
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user_cfg))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_LOG", str(worker_log))
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_STEP_S", "0.05")

    router = Router(project=project)
    state_root = router.config.state_root
    assert state_root == (project / ".git" / "agroute").resolve()
    router.usage_set(
        "codex", session_used_pct=10.0, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10.0, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    plan = router.plan(
        "agy",
        {"decision_id": "1" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="initial task",
        now="2026-12-01T00:01:00Z",
    )
    rid = plan["route_id"]
    out = tmp_path / "codex.out"
    resumed_pgids: list[int] = []
    try:
        # Initial run executes from the owning project with --cwd outside it and no --config flag.
        first = subprocess.run(
            [
                sys.executable, "-m", "agroute", "exec",
                "--cwd", str(external_cwd), "--output-file", str(out), rid,
            ],
            cwd=project, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        assert first.returncode == 0, first.stderr
        assert _ended_codes(state_root, rid) == [0]
        assert _worker_entries(worker_log, "cwd") == [str(external_cwd.resolve())]
        thread_id = _events(out)[0]["thread_id"]
        assert load_channel_meta(state_root, rid)["cwd"] == str(external_cwd.resolve())

        send_cmd = [sys.executable, "-m", "agroute", "send"]
        if explicit_state_dir:
            send_cmd.extend(["--state-dir", str(state_root)])
        send_cmd.extend([rid, "follow-up from project"])
        sent = subprocess.run(
            send_cmd, cwd=project, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        )
        assert sent.returncode == 0, sent.stderr
        resumed = json.loads(sent.stdout)
        assert resumed["mode"] == "resumed"
        assert resumed["session_id"] == thread_id
        resumed_pgids.append(resumed["exec_pid"])

        _wait(lambda: len(_ended_codes(state_root, rid)) == 2, timeout=20, what="resumed turn to end")
        _wait(lambda: not is_process_alive({"pid": resumed["exec_pid"]}), what="resumed agr exec to exit")

        assert _ended_codes(state_root, rid) == [0, 0]
        assert _worker_entries(worker_log, "cwd") == [str(external_cwd.resolve()), str(external_cwd.resolve())]
        opened = [
            e for e in _worker_entries(worker_log, "stdin")
            if e.get("method") in ("thread/start", "thread/resume")
        ]
        assert [e["method"] for e in opened] == ["thread/start", "thread/resume"]
        assert opened[1]["params"]["threadId"] == thread_id
        texts = [e["item"]["text"] for e in _events(out) if e.get("type") == "item.completed"]
        assert texts == ["initial task", "follow-up from project"]
        assert load_channel_meta(state_root, rid)["cwd"] == str(external_cwd.resolve())
        if external_kind == "other_git_repo":
            assert read_route_records(external_cwd / ".git" / "agroute") == []
    finally:
        _kill_pgids(resumed_pgids)


def test_send_resumes_external_cwd_with_custom_state_dir_relative_config_and_python_api(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    _init_git_repo(project)
    conf_dir = project / "conf"
    conf_dir.mkdir()
    rel_cfg = conf_dir / "custom.toml"
    rel_cfg.write_text(
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    custom_store = tmp_path / "custom-store"
    external_cwd = tmp_path / "scratch-dir"
    external_cwd.mkdir()

    # Put a deliberately invalid user config in AGROUTE_USER_CONFIG to verify --no-user-config propagates.
    bad_user_cfg = tmp_path / "bad-user.toml"
    bad_user_cfg.write_text("bad_top_level = 1\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    _install_fake_hosts(bin_dir)
    worker_log = tmp_path / "worker.jsonl"
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(bad_user_cfg))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_LOG", str(worker_log))
    monkeypatch.setenv("FAKE_STEPS", "1")
    monkeypatch.setenv("FAKE_STEP_S", "0.05")

    router = Router(rel_cfg, project=project, state_directory=custom_store, include_user_config=False)
    router.usage_set(
        "claude", session_used_pct=10.0, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10.0, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    plan = router.plan(
        "agy",
        {"decision_id": "2" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        prompt="first turn",
        now="2026-12-01T00:01:00Z",
    )
    rid = plan["route_id"]
    out = tmp_path / "claude.out"
    resumed_pgids: list[int] = []
    try:
        first = subprocess.run(
            [
                sys.executable, "-m", "agroute", "exec",
                "--config", "conf/custom.toml",
                "--state-dir", str(custom_store),
                "--no-user-config",
                "--cwd", str(external_cwd),
                "--output-file", str(out),
                rid,
            ],
            cwd=project, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        assert first.returncode == 0, first.stderr
        assert _ended_codes(custom_store, rid) == [0]

        # 1. CLI `agr send` with a relative --config path and explicit custom --state-dir.
        sent = subprocess.run(
            [
                sys.executable, "-m", "agroute", "send",
                "--config", "conf/custom.toml",
                "--state-dir", str(custom_store),
                "--no-user-config",
                rid, "second turn via relative config",
            ],
            cwd=project, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        )
        assert sent.returncode == 0, sent.stderr
        resumed1 = json.loads(sent.stdout)
        assert resumed1["mode"] == "resumed"
        resumed_pgids.append(resumed1["exec_pid"])
        _wait(lambda: len(_ended_codes(custom_store, rid)) == 2, timeout=20, what="second turn to end")
        _wait(lambda: not is_process_alive({"pid": resumed1["exec_pid"]}), what="first resumed exec to exit")

        # 2. Python `Router.send_route` invoked while process cwd is outside the project.
        monkeypatch.chdir(external_cwd)
        resumed2 = router.send_route(rid, "third turn via python api")
        assert resumed2["mode"] == "resumed"
        resumed_pgids.append(resumed2["exec_pid"])
        _wait(lambda: len(_ended_codes(custom_store, rid)) == 3, timeout=20, what="third turn to end")
        _wait(lambda: not is_process_alive({"pid": resumed2["exec_pid"]}), what="second resumed exec to exit")

        assert _ended_codes(custom_store, rid) == [0, 0, 0]
        assert _worker_entries(worker_log, "cwd") == [str(external_cwd.resolve())] * 3
        results = [e["result"] for e in _events(out) if e.get("type") == "result"]
        assert results == ["first turn", "second turn via relative config", "third turn via python api"]
    finally:
        _kill_pgids(resumed_pgids)


def test_exec_send_interrupt_refuse_foreign_state_dir_before_side_effects(tmp_path, monkeypatch):
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    _init_git_repo(project_a)
    _init_git_repo(project_b)

    user_cfg = tmp_path / "user-config.toml"
    user_cfg.write_text(
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    _install_fake_hosts(bin_dir)
    worker_log = tmp_path / "worker.jsonl"
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user_cfg))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_LOG", str(worker_log))
    monkeypatch.setenv("FAKE_STEPS", "40")
    monkeypatch.setenv("FAKE_STEP_S", "0.2")

    router_a = Router(project=project_a)
    store_a = router_a.config.state_root
    router_a.usage_set(
        "claude", session_used_pct=10.0, session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10.0, weekly_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    rid = router_a.plan(
        "agy",
        {"decision_id": "3" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        prompt="project a task",
        now="2026-12-01T00:01:00Z",
    )["route_id"]
    out = tmp_path / "project-a.out"
    live_proc = subprocess.Popen(
        [sys.executable, "-m", "agroute", "exec", "--output-file", str(out), rid],
        cwd=project_a, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _wait(lambda: _worker_entries(worker_log, "turn_started") == ["project a task"], what="live turn")

        # Another project pointing --state-dir at project A's store must be refused for live send/interrupt.
        bad_live_send = subprocess.run(
            [sys.executable, "-m", "agroute", "send", "--state-dir", str(store_a), rid, "hijack"],
            cwd=project_b, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        assert bad_live_send.returncode == 1
        assert "belongs to another project" in bad_live_send.stderr

        bad_live_interrupt = subprocess.run(
            [sys.executable, "-m", "agroute", "interrupt", "--state-dir", str(store_a), rid],
            cwd=project_b, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        assert bad_live_interrupt.returncode == 1
        assert "belongs to another project" in bad_live_interrupt.stderr

        # Wait for project A's turn to finish cleanly without hijack or interrupt.
        assert live_proc.wait(timeout=20) == 0
        assert [e["result"] for e in _events(out) if e.get("type") == "result"] == ["project a task"]
        meta_before = load_channel_meta(store_a, rid)
        worker_runs_before = len(_worker_entries(worker_log, "argv"))

        # Another project must also be refused for finished send and direct exec without launching a worker
        # or overwriting channel metadata.
        bad_resume_send = subprocess.run(
            [sys.executable, "-m", "agroute", "send", "--state-dir", str(store_a), rid, "hijack resume"],
            cwd=project_b, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        assert bad_resume_send.returncode == 1
        assert "belongs to another project" in bad_resume_send.stderr

        bad_exec = subprocess.run(
            [sys.executable, "-m", "agroute", "exec", "--state-dir", str(store_a), rid],
            cwd=project_b, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        assert bad_exec.returncode == 1
        assert "belongs to another project" in bad_exec.stderr

        assert len(_worker_entries(worker_log, "argv")) == worker_runs_before
        assert load_channel_meta(store_a, rid) == meta_before
        assert _ended_codes(store_a, rid) == [0]
    finally:
        if live_proc.poll() is None:
            _kill_pgids([live_proc.pid])
        live_proc.communicate(timeout=10)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write every directory")
def test_exec_starts_no_worker_that_it_cannot_record(harness, tmp_path):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    folder = harness.router.config.state_root
    assert not channel_paths(folder, rid)[0].parent.exists()
    folder.chmod(0o500)
    try:
        proc = harness.exec(rid, "--", "sh", "-c", f"echo > '{tmp_path}/started'")
        assert b"Permission denied" in proc.communicate(timeout=30)[1] and proc.returncode == 1
        assert not (tmp_path / "started").exists()
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("earlier", [None, {"format": EXEC_CHANNEL_FORMAT, "session_id": "earlier"}])
def test_the_channel_record_changes_only_when_the_worker_runs(harness, monkeypatch, earlier):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    record = channel_paths(harness.router.config.state_root, rid)[0]
    if earlier is not None:
        write_channel_meta(harness.router.config.state_root, rid, earlier)
    seen = []

    def cannot_start(*args, **kwargs):
        seen.append(load_channel_meta(harness.router.config.state_root, rid))
        raise FileNotFoundError("missing")

    monkeypatch.setattr(routes.subprocess, "Popen", cannot_start)
    with pytest.raises(AgRouteError, match="failed to launch"):
        routes.exec_plan_route(harness.router.config, rid, ["codex", "exec", "--json", "task"])
    assert seen == [earlier] and load_channel_meta(harness.router.config.state_root, rid) == earlier
    assert [path.name for path in record.parent.iterdir()] == ([record.name] if earlier else [])


def test_a_worker_whose_record_cannot_be_put_in_place_goes_on(harness):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    record = channel_paths(harness.router.config.state_root, rid)[0]
    record.mkdir(parents=True)
    proc = harness.exec(rid, "--", "sh", "-c", "exit 7")
    assert b"goes on, but its state was not stored" in proc.communicate(timeout=20)[1] and proc.returncode == 7
    assert [path.name for path in record.parent.iterdir()] == [record.name]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write every directory")
def test_exec_returns_the_exit_code_of_a_worker_whose_end_it_cannot_record(harness):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    folder = harness.router.config.state_root
    ready = folder.parent / "ready"
    try:
        proc = harness.exec(rid, "--", "sh", "-c", f"while [ ! -e '{ready}' ]; do sleep 0.05; done; exit 7")
        _wait(lambda: any(row["format"] == ROUTE_ATTACH_FORMAT for row in read_route_records(folder)), what="attach")
        folder.chmod(0)
        ready.touch()
        assert b"but that was not stored" in proc.communicate(timeout=30)[1] and proc.returncode == 7
    finally:
        folder.chmod(0o700)


def test_resume_with_text_that_is_not_utf8_gives_a_clear_error(harness):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    write_channel_meta(harness.router.config.state_root, rid, {
        "format": EXEC_CHANNEL_FORMAT, "session_id": "s", "steerable": True, "worker_argv": ["codex", "exec", "x"]})
    done = subprocess.run(
        [sys.executable, "-m", "agroute", "exec", rid, *harness.flags, "--resume"], cwd=harness.repo,
        input=b"caf\xe9", capture_output=True, env={**os.environ, "PYTHONUTF8": "1"}, timeout=30,
    )
    assert done.returncode == 1 and b"unable to read the standard input" in done.stderr
    assert b"Traceback" not in done.stderr


def _workers(harness, rid) -> list[dict]:
    return [row["worker_process"] for row in read_route_records(harness.router.config.state_root)
            if row["route_id"] == rid and "worker_process" in row]


def _waiting_worker(harness, tmp_path) -> list[str]:
    """A worker without a message channel that runs until `tmp_path/ready` exists."""
    return ["--", "sh", "-c", f"echo $$ >> '{tmp_path}/started'; echo output; "
            f"while [ ! -e '{tmp_path}/ready' ]; do sleep 0.05; done"]


@pytest.mark.parametrize("with_channel", [True, False])
def test_one_of_several_execs_started_at_once_runs_the_worker(harness, monkeypatch, tmp_path, with_channel):
    monkeypatch.setenv("FAKE_STEPS", "20")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    outputs = [tmp_path / f"{number}.out" for number in range(3)]
    for path in outputs[:2]:  # the third does not exist yet
        path.write_text("earlier\n", encoding="utf-8")
    command = [] if with_channel else _waiting_worker(harness, tmp_path)
    procs = [harness.exec(rid, "--output-file", str(path), *command) for path in outputs]
    _wait(lambda: sum(proc.poll() is not None for proc in procs) == 2, timeout=30, what="two refusals")
    [winner] = [number for number, proc in enumerate(procs) if proc.poll() is None]
    [worker] = _workers(harness, rid)
    for number, proc in enumerate(procs):
        if number != winner:
            assert proc.returncode == 1
            assert f"already has a running worker (process {worker['pid']})" in proc.stderr.read().decode()
            assert (outputs[number].read_text(encoding="utf-8") == "earlier\n") if number < 2 else (
                not outputs[number].exists())
    assert load_channel_meta(harness.router.config.state_root, rid)["exec_process"]["pid"] == procs[winner].pid
    (tmp_path / "ready").touch()
    assert procs[winner].wait(timeout=30) == 0
    assert "earlier" not in outputs[winner].read_text(encoding="utf-8")
    started = harness.entries("argv") if with_channel else (tmp_path / "started").read_text().split()
    assert len(started) == 1 and harness.ended(rid) == [0]


def test_a_refused_exec_changes_nothing_and_a_killed_exec_leaves_its_worker_protected(harness, tmp_path):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    out, pipe = tmp_path / "worker.out", tmp_path / "pipe"
    os.mkfifo(pipe)
    first = harness.exec(rid, "--output-file", str(out), *_waiting_worker(harness, tmp_path))
    _wait(lambda: out.exists() and out.read_text() == "output\n" and _workers(harness, rid), what="worker")
    [worker] = _workers(harness, rid)
    folder = harness.router.config.state_root

    def state():
        return read_route_records(folder), {path.name: path.read_bytes() for path in (folder / "exec").iterdir()}

    before = state()
    for killed in (False, True):
        if killed:
            first.kill()
            first.wait(timeout=10)
        # The worker is a known host CLI here, so this command would also make a socket.
        for target in (out, tmp_path / "new" / "file", pipe):  # nobody reads the pipe
            second = harness.exec(rid, "--output-file", str(target), "--", "codex", "exec", "--json", "task")
            assert second.wait(timeout=20) == 1
            assert f"already has a running worker (process {worker['pid']})" in second.stderr.read().decode()
        assert state() == before and out.read_text() == "output\n" and not (tmp_path / "new").exists()
    (tmp_path / "ready").touch()
    _wait(lambda: not is_process_alive(worker), what="worker to end")
    again = harness.exec(rid, "--output-file", str(out), "--", "sh", "-c", "echo again")
    assert again.wait(timeout=20) == 0 and out.read_text() == "again\n"


def test_only_a_live_worker_of_another_command_blocks_exec(harness):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    other = subprocess.Popen(["sleep", "60"])
    try:
        live, ancestor = (capture_process_identity(pid) for pid in (other.pid, os.getpid()))

        def run(identity, **mark) -> int:
            append_route_records(harness.router.config.state_root, [{
                "format": ROUTE_ATTACH_FORMAT, "route_id": rid, "attached_at": "2026-12-01T00:00:00Z",
                "worker_process": identity, **mark}])
            return harness.exec(rid, "--", "true").wait(timeout=20)

        assert run({**live, "start_token": "1"}, recorded_by="exec") == 0  # the process number was used again
        assert run({**live, "start_token": None}, recorded_by="exec") == 0
        assert run({**live, "boot_id": "an earlier start"}, recorded_by="exec") == 0
        assert run(live) == 0  # of the hook, which guesses, or of an earlier version
        # The shell that runs `agr exec` can be recorded as the worker.
        assert harness.cli("attach", rid, "--worker-pid", str(os.getpid()))[0] == 0
        assert harness.exec(rid, "--", "true").wait(timeout=20) == 0
        assert harness.cli("attach", rid, "--worker-pid", str(other.pid))[0] == 0
        assert harness.exec(rid, "--", "true").wait(timeout=20) == 1
        assert run(ancestor) == 1  # a later record does not hide the worker
    finally:
        other.kill()
        other.wait()
    assert harness.exec(rid, "--", "true").wait(timeout=20) == 0


def test_a_worker_cannot_start_a_second_worker_on_its_own_route(harness, tmp_path):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    # The shortened route ID passes the check of the command for recursion.
    command = [sys.executable, "-m", "agroute", "exec", rid[:-1], *harness.flags, "--", "touch", str(tmp_path / "inner")]
    script = tmp_path / "worker.sh"
    script.write_text(shlex.join(command) + "\necho code $?\n", encoding="utf-8")
    out, err = harness.exec(rid, "--", "sh", str(script)).communicate(timeout=30)
    assert out == b"code 1\n" and b"already has a running worker" in err and b"wait until it ends or stop it" in err
    assert not (tmp_path / "inner").exists() and len(_workers(harness, rid)) == 1


def test_a_worker_that_the_hook_guessed_does_not_block_exec(harness, monkeypatch):
    for name in ("AGROUTE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conversation")
    codex = harness.bin / "codex"
    codex.write_text(f"#!{sys.executable}\nprint('up', flush=True)\nimport time\ntime.sleep(60)\n", encoding="utf-8")
    first, second = (harness.router.plan("agy", {
        "decision_id": digit * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
    }, prompt="x", pid=os.getpid(), session_id="conversation", now=f"2026-12-01T00:0{digit}:00Z")["route_id"]
        for digit in "12")
    out = harness.tmp / "first.out"
    harness.exec(first, "--output-file", str(out), "--", "timeout", "60", "codex", "exec", "--model", "gpt-6.2-sol", "x")
    _wait(lambda: out.exists() and out.read_text() == "up\n", what="wrapped worker")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "conversationId": "conversation", "workspacePaths": [str(harness.repo)], "cwd": str(harness.repo),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "codex exec --model gpt-6.2-sol question"}}})))
    assert harness.cli("hook", "post-tool", "--host", "agy")[0] == 0
    [guess] = _workers(harness, second)
    assert is_process_alive(guess)
    assert harness.exec(second, "--", "sh", "-c", "exit 7").wait(timeout=20) == 7


def test_exec_waits_for_the_reader_of_a_pipe_without_the_lock(harness, monkeypatch, tmp_path):
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    pipe, connected, seen, real = tmp_path / "pipe", threading.Event(), [], routes._usage_locked
    os.mkfifo(pipe)

    def read():
        with pipe.open("rb") as handle:
            connected.set()
            seen.append(handle.read())

    @contextlib.contextmanager
    def locked_store(config):
        seen.append(connected.wait(3))
        with real(config):
            yield

    monkeypatch.setattr(routes, "_usage_locked", locked_store)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    assert routes.exec_plan_route(harness.router.config, rid, ["echo", "text"], output_file=pipe,
                                  stdin=subprocess.DEVNULL) == 0
    reader.join(timeout=10)
    assert seen[0] is True and b"text\n" in seen


def test_send_shows_why_the_resumed_command_was_refused(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    assert harness.exec(rid, "--output-file", str(harness.tmp / "out")).wait(timeout=30) == 0
    other = subprocess.Popen(["sleep", "60"])
    monkeypatch.setattr(exec_channel, "_ENDING_WAIT_S", 0.3, raising=False)
    try:
        assert harness.cli("attach", rid, "--worker-pid", str(other.pid))[0] == 0
        rc, _, err = harness.cli("send", rid, "hello")
        assert rc == 1 and f"send: route '{rid}' already has a running worker (process {other.pid})" in err
        assert not list((harness.router.config.state_root / "exec").glob("*.resume.*"))  # nothing was started
    finally:
        other.kill()
        other.wait()


def test_send_does_not_repeat_the_text_of_a_worker_as_a_reason(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    assert harness.exec(rid).wait(timeout=30) == 0
    log_file = channel_paths(harness.router.config.state_root, rid)[0].with_suffix(".resume.stderr.log")
    log_file.write_text("agroute: error: earlier\n", encoding="utf-8")
    (harness.bin / "claude").write_text("#!/bin/sh\nprintf 'agroute: error: \\033[31mfake\\n' >&2\nexit 3\n")
    monkeypatch.setattr(exec_channel, "control_request", lambda *args, **kwargs: None)  # sees only the end
    rc, _, err = harness.cli("send", rid, "hello")
    assert "\x1b[31mfake" in log_file.read_text(encoding="utf-8")
    assert rc == 1 and err == f"agroute: error: send: resumed agr exec exited with code 3; see {log_file}\n"


@pytest.mark.parametrize("with_channel", [True, False])
def test_both_outputs_can_share_one_file(harness, monkeypatch, tmp_path, with_channel):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    both, link = tmp_path / "both", tmp_path / "link"
    link.symlink_to(both)
    if with_channel:
        claude = harness.bin / "claude"
        claude.write_text(claude.read_text().replace("import sys\n", "import sys\nprint('error text', file=sys.stderr)\n", 1))
        command = []
    else:
        command = ["--", "sh", "-c", "echo error text >&2; echo result; echo more >&2"]
    proc = harness.exec(rid, "--output-file", str(both), "--stderr-file", str(link), *command)
    assert proc.wait(timeout=30) == 0
    lines = both.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "error text"
    assert [json.loads(line) for line in lines[1:]] if with_channel else lines[1:] == ["result", "more"]


def test_the_start_time_of_ps_does_not_depend_on_the_time_zone(monkeypatch, tmp_path):
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\necho \"1 S $(date -d @1764540000 '+%a %b %e %T %Y') program\"\n", encoding="utf-8")
    ps.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(liveness, "_inspect_pid", lambda pid, **_: liveness._parse_ps_entry(pid))  # as without /proc
    monkeypatch.setenv("TZ", "UTC0")
    identity = capture_process_identity(os.getpid())
    monkeypatch.setenv("TZ", "JST-9")
    assert capture_process_identity(os.getpid()) == identity and is_process_alive(identity)
    assert not is_process_alive({**identity, "start_token": "Sun Nov 30 10:00:00 2025 UTC"})
    # An earlier version stored local time without its zone. No zone is more than 14 hours from UTC.
    for stored, alive in (("Sun Nov 30 08:00:00 2025", True), ("Mon Dec  1 12:00:00 2025", True),
                          ("Sun Nov 30 07:59:59 2025", False), ("Mon Dec  1 12:00:01 2025", False),
                          ("Sun Aug 30 22:00:00 2025", False), ("1764540000", False),  # the last is from /proc
                          ("Mar 2 Dic 12:00:00 2025", True), ("Tue Dec 99 99:99:99 2025", True),
                          ("30. Nov. 22:00:00 2025", True), ("Sun Nov 30 22:00:00 99999", True)):
        assert is_process_alive({**identity, "start_token": " ".join(stored.split())}) is alive, stored


@pytest.mark.parametrize(("host", "model"), [("claude", "claude-opus-5-5"), ("codex", "gpt-6.2-sol")])
def test_interrupt_escapes_and_shortens_the_error_of_a_worker(harness, monkeypatch, host, model):
    monkeypatch.setenv("FAKE_STEPS", "60")
    worker = harness.bin / host
    worker.write_text(worker.read_text().replace("import fake_host_worker\n", """import fake_host_worker
plain = fake_host_worker.out
def out(message):
    if message.get("type") == "control_response":
        message["response"].update(subtype="error", error=text)
    elif message.get("id") and message.get("result") == {}:
        message = {"id": message["id"], "error": text}
    plain(message)
text = "\\x1b[31mred\\x07\\nagroute: error: false\\x9b" + "x" * 100000
fake_host_worker.out = out
"""))
    rid = harness.plan(host, model, "high")
    harness.exec(rid)
    _wait(lambda: harness.entries("turn_started"), what="first turn")
    rc, _, err = harness.cli("interrupt", rid)
    assert rc == 1 and f"{host} refused" in err and "\\x1b[31mred\\x07\\nagroute: error: false\\x9bxxx" in err
    assert err.endswith("...\n") and err[:-1].isprintable() and len(err) < 700


def test_send_waits_for_a_worker_that_is_ending(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    assert harness.exec(rid).wait(timeout=30) == 0
    claude = harness.bin / "claude"
    claude.write_text(claude.read_text().replace(
        "raise SystemExit(fake_host_worker.main('claude'))",
        "code = fake_host_worker.main('claude')\nimport time\ntime.sleep(1)\nraise SystemExit(code)"))
    real, started = exec_channel._route_lock, []

    @contextlib.contextmanager
    def lock(*args):  # another command resumes the route first, and its worker is ending when this one goes on
        if not started:
            ends = len(harness.entries("stdin_eof"))
            started.append(harness.exec(rid))
            _wait(lambda: len(harness.entries("stdin_eof")) > ends, what="worker to end")
        with real(*args):
            yield

    monkeypatch.setattr(exec_channel, "_route_lock", lock)
    rc, resumed, err = harness.cli("send", rid, "hello")
    assert rc == 0 and resumed["mode"] == "resumed", err
    assert started[0].wait(timeout=20) == 0
    harness.wait_resumed(rid, resumed, 3)
    assert harness.entries("turn_started") == ["first task", "first task", "hello"]


def test_send_waits_for_a_worker_whose_exec_is_gone(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    assert harness.exec(rid).wait(timeout=30) == 0
    other = subprocess.Popen(["sleep", "1.5"])
    try:
        assert harness.cli("attach", rid, "--worker-pid", str(other.pid))[0] == 0
        rc, resumed, err = harness.cli("send", rid, "hello")
        assert rc == 0 and resumed["mode"] == "resumed", err
        harness.wait_resumed(rid, resumed, 2)
    finally:
        other.kill()
        other.wait()


def test_send_reports_the_error_of_a_live_worker_and_does_not_send_twice(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    assert harness.exec(rid).wait(timeout=30) == 0
    replies = [None, {"ok": False, "error": "no answer\x1b[31m"}]
    monkeypatch.setattr(exec_channel, "control_request", lambda *args, **kwargs: replies.pop(0))
    rc, _, err = harness.cli("send", rid, "hello")
    assert rc == 1 and err == "agroute: error: send: no answer\\x1b[31m\n"
    assert harness.entries("turn_started") == ["first task"]


def _finished_route(harness, monkeypatch) -> str:
    monkeypatch.setenv("FAKE_STEPS", "1")
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    assert harness.exec(rid).wait(timeout=30) == 0
    return rid


def _at_each_lock(monkeypatch, action) -> list:
    """Call `action(number)` before each time that `agr send` takes the lock of the route."""
    real, taken = exec_channel._route_lock, []

    @contextlib.contextmanager
    def lock(*args):
        taken.append(args)
        action(len(taken))
        with real(*args):
            yield

    monkeypatch.setattr(exec_channel, "_route_lock", lock)
    return taken


def test_sends_that_wait_for_the_same_worker_do_not_wait_for_each_other(harness, monkeypatch):
    rid = _finished_route(harness, monkeypatch)
    monkeypatch.setattr(exec_channel, "_ENDING_WAIT_S", 1.0)
    other, refused = subprocess.Popen(["sleep", "60"]), []

    def send():
        with pytest.raises(AgRouteError, match="already has a running worker"):
            harness.router.send_route(rid, "hello")
        refused.append(time.monotonic() - start)

    try:
        assert harness.cli("attach", rid, "--worker-pid", str(other.pid))[0] == 0
        threads = [threading.Thread(target=send) for _ in range(5)]
        start = time.monotonic()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert len(refused) == 5 and min(refused) >= 1 and max(refused) < 3
    finally:
        other.kill()
        other.wait()


def test_send_reaches_a_worker_that_starts_while_it_waits(harness, monkeypatch):
    rid = _finished_route(harness, monkeypatch)
    monkeypatch.setenv("FAKE_STEPS", "40")
    other = subprocess.Popen(["sleep", "60"])

    def start_worker(number):
        if number == 2:
            other.kill()
            other.wait()
            harness.exec(rid)
            _wait(lambda: len(harness.entries("turn_started")) == 2, what="new worker")

    try:
        assert harness.cli("attach", rid, "--worker-pid", str(other.pid))[0] == 0
        _at_each_lock(monkeypatch, start_worker)
        rc, sent, err = harness.cli("send", rid, "hello")
        assert rc == 0 and sent["mode"] == "live", err
    finally:
        other.kill()
        other.wait()


def test_send_waits_for_an_exec_whose_worker_has_ended(harness, monkeypatch):
    rid = _finished_route(harness, monkeypatch)
    folder = harness.router.config.state_root
    other = subprocess.Popen(["sleep", "60"])

    def change(number):
        if number == 1:
            write_channel_meta(folder, rid, {**load_channel_meta(folder, rid),
                                             "exec_process": capture_process_identity(other.pid)})
        elif number == 3:
            other.kill()
            other.wait()

    try:
        taken = _at_each_lock(monkeypatch, change)
        rc, resumed, err = harness.cli("send", rid, "hello")
        assert rc == 0 and resumed["mode"] == "resumed" and len(taken) == 3, err
        harness.wait_resumed(rid, resumed, 2)
    finally:
        other.kill()
        other.wait()


def test_send_escapes_the_stored_reason(harness):
    rid = harness.plan("claude", "claude-opus-5-5", "high")
    write_channel_meta(harness.router.config.state_root, rid, {
        "format": EXEC_CHANNEL_FORMAT, "steerable": False, "reason": "\x1b[31mred" + "x" * 1000})
    rc, _, err = harness.cli("send", rid, "hello")
    assert rc == 1 and "without an input channel (\\x1b[31mredxxx" in err
    assert err.endswith("...)\n") and err[:-1].isprintable() and len(err) < 700


def test_send_reports_that_codex_refused_the_message(harness, monkeypatch):
    monkeypatch.setenv("FAKE_STEPS", "20")
    codex = harness.bin / "codex"
    codex.write_text(codex.read_text().replace("import fake_host_worker\n", """import fake_host_worker
plain = fake_host_worker.out
def out(message):
    result = message.get("result") or {}
    if "turnId" in result or (result.get("turn") or {}).get("id") == "turn-2":
        message = {"id": message["id"], "error": {"message": "x"} if "turnId" in result else "no\\x1b[31m"}
    plain(message)
fake_host_worker.out = out
"""))
    rid = harness.plan("codex", "gpt-6.2-sol", "high")
    harness.exec(rid)
    _wait(lambda: harness.entries("turn_started"), what="first turn")
    rc, _, err = harness.cli("send", rid, "hello")
    assert rc == 1 and err == "agroute: error: send: codex refused turn/start: no\\x1b[31m\n"
    assert [entry["method"] for entry in harness.entries("stdin")][-2:] == ["turn/steer", "turn/start"]


def test_codex_send_without_an_answer_claims_nothing_and_sends_once(monkeypatch):
    monkeypatch.setattr(exec_channel, "_RESPONSE_TIMEOUT_S", 0.2)
    channel, written = exec_channel.CodexChannel([], "first"), []
    channel.bind(written.append)
    channel.ready, channel.thread_id = True, "thread"
    with pytest.raises(AgRouteError, match="did not answer turn/start") as error:
        channel.send("hello")
    assert "refused" not in str(error.value) and len(written) == 1


def test_a_control_request_without_an_answer_gives_a_clear_error(tmp_path):
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(tmp_path / "s"))
        server.listen(1)
        with pytest.raises(AgRouteError, match="agr exec did not answer"):
            exec_channel.control_request(tmp_path / "s", {"op": "ping"}, timeout=0.1)


@pytest.mark.parametrize("unanswered", ["the start of the thread", "turn/steer", "turn/start"])
def test_one_limit_holds_for_all_answers_that_a_message_needs(monkeypatch, unanswered):
    monkeypatch.setattr(exec_channel, "_SEND_TIMEOUT_S", 0.3)  # the limit of one answer stays 15 seconds
    channel = exec_channel.CodexChannel([], "first")
    channel.ready, channel.thread_id, channel.active_turn = unanswered != "the start of the thread", "thread", "turn-1"

    def write(data):
        request = json.loads(data)
        if request["method"] != unanswered:
            channel.handle_line(json.dumps({"id": request["id"], "error": "no active turn"}).encode() + b"\n")

    channel.bind(write)
    start = time.monotonic()
    with pytest.raises(AgRouteError, match="did not answer"):
        channel.send("hello")
    assert time.monotonic() - start < 5


def test_send_does_not_ask_a_closing_exec_again(harness, monkeypatch):
    rid = _finished_route(harness, monkeypatch)
    other, asked, real = subprocess.Popen(["sleep", "60"]), [], exec_channel.control_request

    def request(path, message, **kwargs):
        if message["op"] != "send":
            return real(path, message, **kwargs)
        asked.append(message)
        return {"ok": False, "closing": True}

    def end_worker(number):
        if number == 4:
            other.kill()
            other.wait()

    try:
        assert harness.cli("attach", rid, "--worker-pid", str(other.pid))[0] == 0
        monkeypatch.setattr(exec_channel, "control_request", request)
        taken = _at_each_lock(monkeypatch, end_worker)
        rc, resumed, err = harness.cli("send", rid, "hello")
        assert rc == 0 and resumed["mode"] == "resumed", err
        assert len(taken) == 4 and len(asked) == 2  # once before the lock and once under it
        harness.wait_resumed(rid, resumed, 2)
    finally:
        other.kill()
        other.wait()
