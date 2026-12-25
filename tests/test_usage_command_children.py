"""Usage commands end what they started when they run past their limit, fail or are interrupted (#359).

Each test puts a fake claude, codex, agy and a custom probe first on PATH (no real program is on it)
and makes the fake start children of the kind the test names. A command is checked for what is left
after it has ended, and a command that answered or ended in time is checked for what it leaves alone.
"""

from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import sys
import threading
import time
from types import MethodType

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router, adapters, discovery, usage, usage_process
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
import threading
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


def forking_threads():
    for _ in range(4):
        threading.Thread(target=forking, daemon=True).start()
    forking()


def hang():
    if KIND == "forks":
        forking()
    if KIND == "forks_threads":
        forking_threads()
    start_child(KIND)
    time.sleep(300)


def rate_events():
    return "\\n".join(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": kind, "utilization": used, "resetsAt": 1796162400}})
        for kind, used in (("five_hour", 0.1), ("seven_day", 0.2)))


def main():
    with open(os.path.join(WORK, "pids"), "a") as handle:  # the fake itself, which a finalizer can reach even as a zombie
        handle.write("%d\\n" % os.getpid())
    if ARGS[:1] == ["--child"]:
        return child_main(ARGS[1], ARGS[2])
    if os.environ.get("AGR359_IGNORE_INT"):  # the command does not end from the same Ctrl-C that agr gets
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    if ARGS[:1] == ["--bystander"]:
        time.sleep(300)
        return
    if ARGS[:1] == ["models"]:
        mode = os.environ.get("AGR359_AGY_MODELS")
        if mode == "answer":
            start_child(KIND)
            print("gemini-4-carbon-high Gemini 4 Carbon (High)", flush=True)
            return
        if mode == "nonzero":
            start_child(KIND)
            sys.exit(1)
        if mode == "hang":
            hang()
        return  # agy's model listing is not exercised unless asked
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
    """Whether any thread of pid runs: a process whose main thread ended shows Z itself."""
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return False
    for tid in tids:
        try:
            with open(f"/proc/{pid}/task/{tid}/stat", encoding="utf-8") as stat:
                if stat.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X", "x"):
                    return True
        except OSError:
            continue
    return False


def _leftovers(work):
    """Live processes that inherited this test's work directory: descendants of the fakes, found by environment."""
    entry_wanted = f"AGR359_WORK={work}".encode()
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            with open(f"/proc/{entry}/environ", "rb") as handle:
                names = handle.read().split(b"\0")
        except OSError:
            continue
        if entry_wanted in names and _alive(int(entry)):
            found.append(int(entry))
    return found


def _assert_no_leftovers(work):
    deadline = time.monotonic() + 5
    while _leftovers(work) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _leftovers(work) == []


def _recorded_pids(work):
    path = work / "pids"
    return [int(text) for text in path.read_text().split()] if path.exists() else []


def _reap(work):
    """Finalizer: end the fakes, which are recorded even when their main thread has ended, and their children,
    until a scan finds none alive, so that children forked while it runs are caught too."""
    quiet = 0
    for _ in range(400):
        found = [pid for pid in set(_children(work) + _recorded_pids(work) + _leftovers(work)) if _alive(pid)]
        if found:
            quiet = 0
            for pid in found:
                with suppress_os():
                    os.kill(pid, signal.SIGKILL)
        else:
            quiet += 1
            if quiet == 3:
                return
        time.sleep(0.02)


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
                for sig in (signal.SIGHUP, signal.SIGINT):  # a caller such as nohup can hand them down ignored
                    signal.signal(sig, signal.SIG_DFL)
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
    _, work = _install(request, tmp_path, monkeypatch, "ignores" if signum == signal.SIGINT else "exits",
                      **({"AGR359_IGNORE_INT": "1"} if signum == signal.SIGINT else {}))
    term = _Terminal(_agr("usage", "probe", "--agent", "codex"), _env(tmp_path), tmp_path)
    request.addfinalizer(term.reap)
    _wait_children(work)
    term.send(b"\x03" if signum == signal.SIGINT else b"\x1c")
    assert term.exited(), term.output[-400:]
    _assert_ended(work)


def test_second_ctrl_c_still_ends_the_command(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "ignores", AGR359_IGNORE_INT="1")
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


@contextmanager
def _sigint(handler):
    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _quiet_command(argv, **extra):
    return usage_process.Command(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, **extra)


def test_ctrl_c_while_a_timed_out_command_is_ended_is_raised_after_the_cleanup(request, tmp_path, monkeypatch):
    request.addfinalizer(_kill_stray_sleeps)
    pids = []
    real_end = usage_process.end_tree

    def press_during_the_end(proc):
        pids.append(proc.pid)
        os.kill(os.getpid(), signal.SIGINT)
        real_end(proc)

    monkeypatch.setattr(usage_process, "end_tree", press_during_the_end)
    with _sigint(signal.default_int_handler):
        with pytest.raises(KeyboardInterrupt):
            usage_process.run(["sleep", "300"], cwd=tmp_path, timeout=0.2, stdin=subprocess.DEVNULL)
    assert pids and not _alive(pids[0])


def test_ctrl_c_during_stop_of_an_answered_command_is_raised_after_the_cleanup(tmp_path, monkeypatch):
    pids = []
    real_stop = usage_process.stop_leader

    def press_during_the_stop(proc, wait=2.0):
        os.kill(os.getpid(), signal.SIGINT)
        real_stop(proc, wait)

    monkeypatch.setattr(usage_process, "stop_leader", press_during_the_stop)
    with _sigint(signal.default_int_handler):
        with pytest.raises(KeyboardInterrupt):
            with _quiet_command(["sleep", "300"]) as cmd:
                pids.append(cmd.proc.pid)
                cmd.settle()
    assert pids and not _alive(pids[0])


def test_a_second_ctrl_c_during_the_cleanup_is_not_raised_a_second_time(tmp_path, monkeypatch):
    calls = []
    real_end = usage_process.end_tree

    def two_presses_during_the_end(proc):
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGINT)
        real_end(proc)

    monkeypatch.setattr(usage_process, "end_tree", two_presses_during_the_end)
    with _sigint(lambda signum, frame: calls.append(signum)):
        with _quiet_command(["sleep", "300"]) as cmd:
            cmd.end()
    assert calls == [signal.SIGINT]


def test_sigint_ignored_by_the_caller_stays_ignored_for_the_command(tmp_path):
    with _sigint(signal.SIG_IGN):
        with usage_process.Command(["sh", "-c", "grep ^SigIgn /proc/$$/status; exec sleep 300"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True) as cmd:
            line = cmd.proc.stdout.readline()
            assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
            os.kill(os.getpid(), signal.SIGINT)  # ignored, as before: no exception
            cmd.settle()
    assert int(line.split()[1], 16) & (1 << (signal.SIGINT - 1)), line


def test_a_former_handler_is_called_after_the_cleanup_and_decides(request, tmp_path):
    request.addfinalizer(_kill_stray_sleeps)
    pids, seen = [], []

    def former(signum, frame):
        seen.append((signum, bool(pids) and not _alive(pids[0])))

    with _sigint(former):
        with pytest.raises(KeyboardInterrupt):
            with _quiet_command(["sleep", "300"]) as cmd:
                pids.append(cmd.proc.pid)
                os.kill(os.getpid(), signal.SIGINT)
                cmd.settle()
    assert seen == [(signal.SIGINT, True)]


def test_a_handler_not_set_from_python_is_left_alone(tmp_path, monkeypatch):
    real_get = signal.getsignal
    calls = []
    monkeypatch.setattr(signal, "getsignal", lambda signum: None)
    with _sigint(lambda signum, frame: calls.append(signum)):
        sentinel = real_get(signal.SIGINT)
        with _quiet_command(["sleep", "300"]) as cmd:
            os.kill(os.getpid(), signal.SIGINT)
            cmd.settle()
        assert real_get(signal.SIGINT) is sentinel
    assert calls == [signal.SIGINT]


def test_default_sigint_action_ends_the_process_after_the_cleanup(request, tmp_path):
    pidfile = tmp_path / "pid"
    request.addfinalizer(lambda: _kill_pid_in(pidfile))
    script = (
        "import os, signal, subprocess, sys\n"
        "from agroute import usage_process\n"
        "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
        "try:\n"
        "    with usage_process.Command(['sleep', '300'], stdin=subprocess.DEVNULL,\n"
        "                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as cmd:\n"
        "        open(sys.argv[1], 'w').write(str(cmd.proc.pid))\n"
        "        print(cmd.proc.pid, flush=True)\n"
        "        os.kill(os.getpid(), signal.SIGINT)\n"
        "except KeyboardInterrupt:\n"
        "    print('caught', flush=True)\n"
        "print('survived', flush=True)\n"
    )
    proc = subprocess.run([sys.executable, "-c", script, str(pidfile)], cwd=tmp_path, env=_env(tmp_path),
                          capture_output=True, text=True, timeout=60)
    pid = int(proc.stdout.split()[0])
    assert proc.returncode == -signal.SIGINT, (proc.returncode, proc.stdout, proc.stderr)
    assert "caught" not in proc.stdout and "survived" not in proc.stdout
    assert not _alive(pid)


def test_timeout_in_a_thread_other_than_the_main_one_ends_the_tree(request, tmp_path, monkeypatch):
    bindir, work = _install(request, tmp_path, monkeypatch, "forks_threads")
    outcome = []

    def worker():
        try:
            usage_process.run([str(bindir / "probe")], cwd=tmp_path, timeout=LIMIT, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            outcome.append(exc)

    before = signal.getsignal(signal.SIGINT)
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(120)
    assert not thread.is_alive()
    assert len(outcome) == 1
    assert signal.getsignal(signal.SIGINT) is before
    _assert_ended(work)
    _assert_no_leftovers(work)


def test_forking_threads_inside_a_timed_out_probe_leave_nothing_behind(request, tmp_path, monkeypatch):
    bindir, work = _install(request, tmp_path, monkeypatch, "forks_threads")
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT)
    with pytest.raises(AgRouteError):
        _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")]).usage_probe("codex", now=T0)
    _assert_ended(work)
    _assert_no_leftovers(work)
    assert len(_children(work)) >= 2


def _kill_stray_sleeps():
    """Finalizer: SIGKILL the sleep processes that are children of this test process (no test keeps one)."""
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            continue
        name = text[text.index("(") + 1:text.rindex(")")]
        if name == "sleep" and int(text.rsplit(")", 1)[1].split()[1]) == os.getpid():
            with suppress_os():
                os.kill(int(entry), signal.SIGKILL)


@contextmanager
def suppress_os():
    try:
        yield
    except OSError:
        pass


@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOSYS], ids=["EPERM", "ENOSYS"])
def test_refused_pidfd_still_ends_the_command_and_its_children(request, tmp_path, monkeypatch, code):
    listed = tmp_path / "listed"
    request.addfinalizer(lambda: _kill_listed(listed))

    def refuse(pid, flags=0):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "pidfd_open", refuse, raising=False)
    script = f'echo $$ > {listed}; sleep 300 & echo $! >> {listed}; wait'
    with pytest.raises(subprocess.TimeoutExpired):
        usage_process.run(["sh", "-c", script], cwd=tmp_path, timeout=LIMIT, stdin=subprocess.DEVNULL)
    leader, child = (int(text) for text in listed.read_text().split()[:2])
    assert _wait_dead([leader, child]), (leader, child)


def test_the_command_itself_is_ended_even_when_no_tree_is_found(request, tmp_path, monkeypatch):
    request.addfinalizer(_kill_stray_sleeps)
    monkeypatch.setattr(usage_process, "_freeze_tree", lambda *args, **kwargs: {})
    with _quiet_command(["sleep", "300"]) as cmd:
        pid = cmd.proc.pid
        cmd.end()
    assert not _alive(pid)


def test_a_command_whose_main_thread_ended_while_a_thread_runs_is_ended(request, tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("AGR359_WORK", str(tmp_path))  # its children inherit the tag, so _reap finds them
    request.addfinalizer(lambda: (_kill_listed(out), _reap(tmp_path)))
    script = (
        "import ctypes, os, subprocess, sys, threading, time\n"
        "out = sys.argv[1]\n"
        "def forker():\n"
        "    for _ in range(3):\n"
        "        child = subprocess.Popen(['sleep', '300'], stdin=subprocess.DEVNULL,\n"
        "                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "        with open(out, 'a') as handle:\n"
        "            handle.write('%d\\n' % child.pid)\n"
        "    time.sleep(300)\n"
        "with open(out, 'w') as handle:\n"
        "    handle.write('%d\\n' % os.getpid())\n"
        "threading.Thread(target=forker, daemon=True).start()\n"
        "time.sleep(0.2)\n"
        "ctypes.CDLL(None).pthread_exit(None)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        usage_process.run([sys.executable, "-c", script, str(out)], cwd=tmp_path, timeout=LIMIT,
                          stdin=subprocess.DEVNULL)
    pids = [int(text) for text in out.read_text().split()]
    assert len(pids) >= 2
    assert _wait_dead(pids), [pid for pid in pids if _alive(pid)][:5]


def test_a_signal_between_the_stop_and_the_kill_still_ends_the_stopped_processes(request, tmp_path, monkeypatch):
    request.addfinalizer(_kill_stray_sleeps)
    pids, raised = [], []
    real_wait = usage_process._wait_stopped

    def interrupt_after_the_first_stop(pid):
        real_wait(pid)
        raised.append(pid)
        raise KeyboardInterrupt  # another handler runs while the tree is stopped, at every stop

    monkeypatch.setattr(usage_process, "_wait_stopped", interrupt_after_the_first_stop)
    with pytest.raises(KeyboardInterrupt):
        with _quiet_command(["sleep", "300"]) as cmd:
            pids.append(cmd.proc.pid)
            cmd.end()
    assert pids and _wait_dead(pids)


def _kill_listed(path):
    """Finalizer: SIGKILL every pid written, one per line, to `path` by a test, if it still lives."""
    if path.exists():
        for text in path.read_text().split():
            if text.isdigit() and _alive(int(text)):
                with suppress_os():
                    os.kill(int(text), signal.SIGKILL)


def _kill_pid_in(pidfile):
    """Finalizer: SIGKILL the process whose pid a test wrote to `pidfile`, if it still lives."""
    if pidfile.exists() and pidfile.read_text().strip():
        with suppress_os():
            os.kill(int(pidfile.read_text()), signal.SIGKILL)


def _wait_dead(pids, timeout=5):
    deadline = time.monotonic() + timeout
    while any(_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not any(_alive(pid) for pid in pids)


def _clear_agy_models_cache():
    discovery._MEM_CACHE.clear()
    spool_dir = os.environ.get("AGROUTE_SPOOL_DIR")
    if spool_dir:
        (Path(spool_dir) / "agy_models_cache.json").unlink(missing_ok=True)


@pytest.mark.parametrize("kind", KINDS)
def test_agy_models_past_its_limit_ends_what_it_started(request, tmp_path, monkeypatch, kind):
    _, work = _install(request, tmp_path, monkeypatch, kind, AGR359_AGY_MODELS="hang")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(discovery, "AGY_MODELS_TIMEOUT_SECONDS", LIMIT)
    _clear_agy_models_cache()
    with pytest.raises(AgRouteError):
        Router(project=tmp_path).candidates("agy", include_agents=["agy"], now=T0)
    _assert_ended(work, timeout=30)
    _assert_no_leftovers(work)


def test_forking_threads_inside_a_timed_out_agy_models_leave_nothing_behind(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "forks_threads", AGR359_AGY_MODELS="hang")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(discovery, "AGY_MODELS_TIMEOUT_SECONDS", LIMIT)
    _clear_agy_models_cache()
    result = Router(project=tmp_path).models(refresh=True, now=T0)
    assert result["agents"]["agy"]["native_candidates"] == []
    _assert_ended(work, timeout=30)
    _assert_no_leftovers(work)
    assert len(_children(work)) >= 2


def test_ctrl_c_in_a_terminal_ends_agy_models(request, tmp_path, monkeypatch):
    _, work = _install(request, tmp_path, monkeypatch, "ignores", AGR359_AGY_MODELS="hang", AGR359_IGNORE_INT="1")
    term = _Terminal(_agr("models", "--refresh"), _env(tmp_path), tmp_path)
    request.addfinalizer(term.reap)
    _wait_children(work)
    term.send(b"\x03")
    assert term.exited(), term.output[-400:]
    _assert_ended(work, timeout=30)


@pytest.mark.parametrize("mode", ["answer", "nonzero"])
def test_agy_models_that_ends_in_time_keeps_its_child(request, tmp_path, monkeypatch, mode):
    _, work = _install(request, tmp_path, monkeypatch, "exits", AGR359_AGY_MODELS=mode)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _clear_agy_models_cache()
    result = Router(project=tmp_path).models(refresh=True, now=T0)
    models = [c["model"] for c in result["agents"]["agy"]["native_candidates"]]
    assert models == (["gemini-4-carbon-high"] if mode == "answer" else [])
    _assert_alive(work)


def test_agy_bystander_lives_on_when_agy_models_times_out(request, tmp_path, monkeypatch):
    bindir, work = _install(request, tmp_path, monkeypatch, "exits", AGR359_AGY_MODELS="hang")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(discovery, "AGY_MODELS_TIMEOUT_SECONDS", LIMIT)
    bystander = subprocess.Popen([str(bindir / "agy"), "--bystander"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop_bystander():
        bystander.kill()
        bystander.wait()

    request.addfinalizer(stop_bystander)
    _clear_agy_models_cache()
    with pytest.raises(AgRouteError):
        Router(project=tmp_path).candidates("agy", include_agents=["agy"], now=T0)
    _assert_ended(work, timeout=30)
    assert bystander.poll() is None
