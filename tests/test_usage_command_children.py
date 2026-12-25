"""Usage commands end what they started when they run past their limit, fail or are interrupted (#359).

Each test puts a fake claude, codex, agy and a custom probe first on PATH (no real program is on it)
and makes the fake start children of the kind the test names. A command is checked for what is left
after it has ended, and a command that answered or ended in time is checked for what it leaves alone.
"""

import json
import os
import pty
import select
import signal
import subprocess
import sys
import time
from types import MethodType

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router, adapters, usage
from agroute.adapters import get_adapter
from agroute.cli import main as cli_main

T0 = "2026-11-09T12:00:00Z"
LIMIT = 3
KINDS = ("exits", "ignores", "holds_pipe", "session", "forks")
AGENTS = ("codex", "agy", "claude")
MODELS = {"codex": "gpt-5.4", "agy": "gemini-3-pro", "claude": "claude-opus-5-5"}
QUOTA = "5h limit: 33% used (resets 2026-11-08T22:00:00Z)"

FAKE = '''\
import json
import os
import signal
import subprocess
import sys
import time

WORK = os.environ.get("AGR359_WORK", "")
KIND = os.environ.get("AGR359_KIND", "exits")
ARGS = sys.argv[1:]
NAME = os.path.basename(sys.argv[0])


def record(pid):
    with open(os.path.join(WORK, "children"), "a") as handle:
        handle.write("%d\\n" % pid)


def start_child(kind):
    ready = os.path.join(WORK, "ready-%d" % os.getpid())
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if kind == "holds_pipe":
        options["stdout"] = None
    if kind == "session_stderr":
        options["stderr"] = None
    if kind in ("session", "session_stderr"):
        options["start_new_session"] = True
    child = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--child", kind, ready], **options)
    deadline = time.monotonic() + 20
    while not os.path.exists(ready) and time.monotonic() < deadline:
        time.sleep(0.02)
    record(child.pid)


def child_main(kind, ready):
    if kind == "ignores":
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
    with open(ready, "w"):
        pass
    time.sleep(300)


def forking():
    while True:
        child = subprocess.Popen(["sleep", "300"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        record(child.pid)
        time.sleep(0.05)


def hang():
    if KIND == "forks":
        forking()
    start_child(KIND)
    time.sleep(300)


def rate_events():
    return "\\n".join(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": kind, "utilization": used, "resetsAt": 1796162400}})
        for kind, used in (("five_hour", 0.1), ("seven_day", 0.2)))


def main():
    if ARGS[:1] == ["--child"]:
        return child_main(ARGS[1], ARGS[2])
    if ARGS[:1] == ["--bystander"]:
        time.sleep(300)
        return
    if ARGS[:1] == ["models"]:
        return  # agy's model listing is not a usage command
    if NAME == "codex" and ARGS[:1] == ["app-server"]:
        if not os.environ.get("AGR359_CODEX_ANSWER"):
            hang()
        start_child(KIND)
        for line in sys.stdin:
            if json.loads(line).get("id") == 2:
                print(json.dumps({"id": 2, "result": {"rateLimits": {
                    "primary": {"usedPercent": 10, "windowDurationMins": 300},
                    "secondary": {"usedPercent": 20, "windowDurationMins": 10080},
                    "planType": "plus"}}}), flush=True)
        return
    if NAME == "agy" and "--settings" in ARGS:
        if not os.environ.get("AGR359_AGY_PLAN"):
            hang()
        start_child(KIND)
        print(json.dumps({"plan_tier": "Google AI Pro"}), flush=True)
        time.sleep(300)
        return
    if NAME == "claude" and ARGS[:2] == ["auth", "status"]:
        if not os.environ.get("AGR359_AUTH"):
            hang()
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}), flush=True)
        return
    if NAME == "claude" and "-p" in ARGS and "/usage" not in ARGS:
        with open(os.path.join(WORK, "oneturn"), "a") as handle:
            handle.write("x")
        hang()
    if NAME == "claude" and os.environ.get("AGR359_USAGE") == "partial":
        print(rate_events(), flush=True)
        start_child("session_stderr")
        time.sleep(300)
        return
    if os.environ.get("AGR359_QUOTA"):
        start_child(KIND)
        print(os.environ["AGR359_QUOTA"], flush=True)
        return
    hang()


main()
'''

TTY_PROBE = (
    "import os\n"
    "fd = os.open('/dev/tty', os.O_RDWR)\n"
    "os.write(fd, b'passphrase? ')\n"
    "answer = b''\n"
    "while not answer.endswith(b'\\n'):\n"
    "    chunk = os.read(fd, 1)\n"
    "    if not chunk:\n"
    "        break\n"
    "    answer += chunk\n"
    "print(%r if answer.strip() == b'yes' else 'no quota')\n" % QUOTA
)


def _install(request, tmp_path, monkeypatch, kind, **env):
    """A bin directory with fake claude, codex, agy and probe as the only agent programs on PATH."""
    bindir, work = tmp_path / "bin", tmp_path / "work"
    bindir.mkdir()
    work.mkdir()
    for name in ("claude", "codex", "agy", "probe"):
        path = bindir / name
        path.write_text(f"#!{sys.executable}\n{FAKE}", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("AGR359_WORK", str(work))
    monkeypatch.setenv("AGR359_KIND", kind)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    request.addfinalizer(lambda: _reap(work))
    return bindir, work


def _children(work):
    path = work / "children"
    return [int(text) for text in path.read_text().split()] if path.exists() else []


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
            state = stat.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def _reap(work):
    for pid in _children(work):
        if _alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _wait_children(work, timeout=30):
    deadline = time.monotonic() + timeout
    while not _children(work) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _children(work), "the command did not start its child"


def _assert_ended(work, timeout=5):
    pids = _children(work)
    assert pids, "the command did not start its child"
    deadline = time.monotonic() + timeout
    while any(_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [pid for pid in pids if _alive(pid)] == []


def _assert_alive(work):
    pids = _children(work)
    assert pids, "the command did not start its child"
    assert all(_alive(pid) for pid in pids)


def _restore_builtin(monkeypatch, name):
    """Undo the conftest doubles so that the real built-in probe of `name` runs."""
    adapter = get_adapter(name)
    for attr in ("probe_usage", "probe_plan_tier"):
        monkeypatch.setattr(adapter, attr, MethodType(getattr(type(adapter), attr), adapter))


def _router(tmp_path, agent, probe=None):
    cfg = tmp_path / "agroute.toml"
    probe_line = f"usage_probe_cmd = {json.dumps(probe)}\n" if probe else ""
    cfg.write_text(
        f'[agents.{agent}]\n{probe_line}native_candidates = '
        f'[{{ model = "{MODELS[agent]}", effort = "high", usd_per_mtok = 10.0 }}]\n',
        encoding="utf-8",
    )
    return trusted_router(cfg, project=tmp_path)


def _env(tmp_path, **extra):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return {**os.environ, "HOME": str(home), **extra}


def _agr(*args):
    return [sys.executable, "-m", "agroute", *args]


def _trust(cfg, tmp_path):
    """Approve the custom probe of a config the way its owner does, with `agr config trust`."""
    proc = subprocess.run(_agr("config", "trust", "--config", str(cfg)), cwd=tmp_path, env=_env(tmp_path),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr


class _Terminal:
    """A pseudo terminal whose child is the command: the child is the session leader, the pty its terminal."""

    def __init__(self, argv, env, cwd):
        self.output = b""
        self.status = None
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(cwd)
                os.execve(argv[0], argv, env)
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd

    def read(self, timeout=0.1):
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return
        try:
            self.output += os.read(self.fd, 4096)
        except OSError:
            pass

    def wait_for(self, text, timeout=60):
        deadline = time.monotonic() + timeout
        while text not in self.output and time.monotonic() < deadline:
            self.read()
        assert text in self.output, self.output[-400:]

    def send(self, data):
        os.write(self.fd, data)

    def exited(self, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.read()
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                self.status = os.waitstatus_to_exitcode(status)
                return True
        return False

    def close(self):
        os.close(self.fd)

    def reap(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except OSError:
            pass


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("agent", AGENTS)
def test_builtin_probe_past_its_limit_ends_what_it_started(request, tmp_path, monkeypatch, agent, kind):
    _, work = _install(request, tmp_path, monkeypatch, kind)
    _restore_builtin(monkeypatch, agent)
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT)
    monkeypatch.setattr(adapters, "CLAUDE_PROBE_TIMEOUT_SECONDS", LIMIT)
    router = _router(tmp_path, agent)
    started = time.monotonic()
    with pytest.raises(AgRouteError):
        router.usage_probe(agent, now=T0)
    elapsed = time.monotonic() - started
    # the wait does not grow: the limit, the start-up of the fakes, and claude's own 5-second login check
    assert elapsed < LIMIT + 2.5 + (5 if agent == "claude" else 0), elapsed
    _assert_ended(work)


@pytest.mark.parametrize("kind", KINDS)
def test_custom_probe_past_its_limit_ends_what_it_started(request, tmp_path, monkeypatch, kind):
    bindir, work = _install(request, tmp_path, monkeypatch, kind)
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT)
    router = _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")])
    with pytest.raises(AgRouteError):
        router.usage_probe("codex", now=T0)
    _assert_ended(work)


def test_candidates_past_the_limit_ends_what_it_started(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "forks")
    _restore_builtin(monkeypatch, "codex")
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT)
    router = _router(tmp_path, "codex")
    with pytest.raises(AgRouteError):
        router.candidates("codex", include_agents=["codex"], now=T0)
    _assert_ended(work)


@pytest.mark.parametrize("kind", ["session", "forks"])
def test_child_with_its_own_session_or_forking_children_is_ended(request, tmp_path, monkeypatch, kind):
    _, work = _install(request, tmp_path, monkeypatch, kind)
    _restore_builtin(monkeypatch, "codex")
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT)
    with pytest.raises(AgRouteError):
        _router(tmp_path, "codex").usage_probe("codex", now=T0)
    _assert_ended(work)
    if kind == "forks":
        assert len(_children(work)) >= 2


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGQUIT])
def test_ctrl_c_and_ctrl_backslash_in_a_terminal_end_the_command(request, tmp_path, monkeypatch, signum):
    _, work = _install(request, tmp_path, monkeypatch, "ignores" if signum == signal.SIGINT else "exits")
    term = _Terminal(_agr("usage", "probe", "--agent", "codex"), _env(tmp_path), tmp_path)
    request.addfinalizer(term.reap)
    _wait_children(work)
    term.send(b"\x03" if signum == signal.SIGINT else b"\x1c")
    assert term.exited(), term.output[-400:]
    _assert_ended(work)


def test_second_ctrl_c_still_ends_the_command(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "ignores")
    term = _Terminal(_agr("usage", "probe", "--agent", "codex"), _env(tmp_path), tmp_path)
    request.addfinalizer(term.reap)
    _wait_children(work)
    term.send(b"\x03")
    term.read(0.05)
    term.send(b"\x03")
    assert term.exited(), term.output[-400:]
    _assert_ended(work)


def test_closing_the_terminal_ends_the_command(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    env = _env(tmp_path, PS1="$ ")
    term = _Terminal(["/bin/bash", "--norc", "--noprofile", "-i"], env, tmp_path)
    request.addfinalizer(term.reap)
    term.wait_for(b"$ ", 30)
    term.send(f"{sys.executable} -m agroute usage probe --agent codex\n".encode())
    _wait_children(work)
    term.close()  # the window is closed: the kernel hangs up the terminal
    _assert_ended(work)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGKILL])
def test_signal_to_the_group_of_agr_ends_the_command(request, tmp_path, monkeypatch, signum):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    agr = subprocess.Popen(_agr("usage", "probe", "--agent", "codex"), cwd=tmp_path, env=_env(tmp_path),
                           start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    request.addfinalizer(lambda: agr.poll() is None and agr.kill())
    _wait_children(work)
    os.killpg(agr.pid, signum)
    agr.communicate(timeout=30)
    _assert_ended(work)


def test_answered_codex_probe_leaves_its_child_alone(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "exits", AGR359_CODEX_ANSWER="1")
    _restore_builtin(monkeypatch, "codex")
    probed = _router(tmp_path, "codex").usage_probe("codex", now=T0)
    assert probed["probed"]["codex"]["session_5h"]["used_pct"] == 10.0
    _assert_alive(work)


def test_answered_agy_plan_probe_leaves_its_child_alone(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "exits", AGR359_AGY_PLAN="1")
    _restore_builtin(monkeypatch, "agy")
    assert get_adapter("agy").probe_plan_tier(tmp_path) == "pro-20"
    _assert_alive(work)


def test_command_that_ends_in_time_keeps_its_child(request, tmp_path, monkeypatch):
    """Decision for #359: a command that ends in time is not touched, and what it left behind lives on."""
    bindir, work = _install(request, tmp_path, monkeypatch, "exits", AGR359_QUOTA=QUOTA)
    router = _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")])
    probed = router.usage_probe("codex", now="2026-11-08T17:00:00Z")
    assert probed["probed"]["codex"]["session_5h"]["used_pct"] == 33.0
    _assert_alive(work)


def test_child_holding_the_output_of_a_finished_command_waits_out_the_limit(request, tmp_path, monkeypatch):
    """Decision for #359: a child that holds the pipe after its command ended is not a descendant of
    a finished process any more, so it is not ended; the check waits for the limit as before."""
    bindir, work = _install(request, tmp_path, monkeypatch, "holds_pipe", AGR359_QUOTA=QUOTA)
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT)
    router = _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")])
    started = time.monotonic()
    with pytest.raises(AgRouteError, match="timed out"):
        router.candidates("codex", include_agents=["codex"], now="2026-11-08T17:00:00Z")
    elapsed = time.monotonic() - started
    assert LIMIT - 0.3 <= elapsed < LIMIT * 2 + 3, elapsed
    _assert_alive(work)


def test_custom_probe_reads_the_stdin_of_agr(tmp_path, request, monkeypatch):
    _install(request, tmp_path, monkeypatch, "exits")
    cfg = tmp_path / "agroute.toml"
    probe = [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"]
    cfg.write_text(f"[agents.codex]\nusage_probe_cmd = {json.dumps(probe)}\n", encoding="utf-8")
    _trust(cfg, tmp_path)
    proc = subprocess.run(
        _agr("usage", "probe", "--agent", "codex", "--config", str(cfg), "--now", "2026-11-08T17:00:00Z", "--json"),
        cwd=tmp_path, env=_env(tmp_path), input=QUOTA + "\n", capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["probed"]["codex"]["session_5h"]["used_pct"] == 33.0


def test_custom_probe_opens_the_terminal_of_agr(request, tmp_path, monkeypatch):
    _install(request, tmp_path, monkeypatch, "exits")
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(f"[agents.codex]\nusage_probe_cmd = {json.dumps([sys.executable, '-c', TTY_PROBE])}\n",
                   encoding="utf-8")
    _trust(cfg, tmp_path)
    term = _Terminal(_agr("usage", "probe", "--agent", "codex", "--config", str(cfg),
                          "--now", "2026-11-08T17:00:00Z", "--json"), _env(tmp_path), tmp_path)
    request.addfinalizer(term.reap)
    term.wait_for(b"passphrase?")
    term.send(b"yes\n")
    assert term.exited(), term.output[-400:]
    assert term.status == 0 and b"33.0" in term.output, term.output[-400:]


def test_partial_output_of_a_timed_out_claude_probe_is_read(request, tmp_path, monkeypatch, capsys):
    _, work = _install(request, tmp_path, monkeypatch, "exits", AGR359_AUTH="1", AGR359_USAGE="partial")
    _restore_builtin(monkeypatch, "claude")
    monkeypatch.setattr(adapters, "CLAUDE_PROBE_TIMEOUT_SECONDS", LIMIT)
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        '[agents.claude]\nnative_candidates = [{ model = "claude-opus-5-5", effort = "high", usd_per_mtok = 10.0 }]\n',
        encoding="utf-8",
    )
    rc = cli_main(["usage", "probe", "--agent", "claude", "--config", str(cfg), "--now", T0, "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["probed"]["claude"]["session_5h"]["used_pct"] == 10.0
    assert out["probed"]["claude"]["weekly_7d"]["used_pct"] == 20.0
    assert not (work / "oneturn").exists()
    _assert_ended(work)


def test_process_with_the_same_name_that_is_not_a_descendant_lives_on(request, tmp_path, monkeypatch):
    bindir, work = _install(request, tmp_path, monkeypatch, "exits")
    bystander = subprocess.Popen([str(bindir / "claude"), "--bystander"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop_bystander():
        bystander.kill()
        bystander.wait()

    request.addfinalizer(stop_bystander)
    _restore_builtin(monkeypatch, "claude")
    monkeypatch.setattr(adapters, "CLAUDE_PROBE_TIMEOUT_SECONDS", LIMIT)
    with pytest.raises(AgRouteError):
        _router(tmp_path, "claude").usage_probe("claude", now=T0)
    _assert_ended(work)
    assert bystander.poll() is None
