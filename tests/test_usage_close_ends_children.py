"""Closing the screen of agr tui, and SIGTERM or SIGHUP to agr, end the usage checks that run, with their children (#375).

The fake programs and helpers are those of test_usage_command_children.py. Each test starts a check that hangs,
closes or signals agr, and then looks for what is left. Every wait polls for a state with a limit of 30 seconds.
"""

import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

import pytest

from agroute import AgRouteError, adapters, tui, usage, usage_process
from agroute.usage import read_store
from test_usage_command_children import (
    MODELS,
    QUOTA,
    T0,
    _Terminal,
    _agr,
    _alive,
    _assert_ended,
    _children,
    _install,
    _recorded_pids,
    _restore_builtin,
    _router,
    _wait_children,
    _wait_dead,
)
from conftest import trusted_router

WAIT = 30


def _wait_for(predicate, what, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert predicate(), what


def _tui_in_shell(request, tmp_path, cfg):
    """agr tui typed into a shell in a terminal: agr is not the session leader, as in a user's terminal, so
    the kernel's hang-up of a leader does not reach the check."""
    term = _Terminal(["/bin/bash", "--norc", "--noprofile", "-i"], {**_isolated_env(tmp_path), "PS1": "$ "}, tmp_path)
    request.addfinalizer(term.reap)
    term.wait_for(b"$ ", WAIT)
    term.send(f"{shlex.join(_agr('tui', '--config', str(cfg)))}; echo AGR-EXIT $?\n".encode())
    return term


def _agr_status(term, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        term.read(0.05)
        found = re.search(rb"AGR-EXIT (\d+)", term.output)
        if found:
            return int(found.group(1))
    raise AssertionError(term.output[-400:])


def _agr_pid(shell):
    """The agr that the shell started: its only child."""
    with open(f"/proc/{shell}/task/{shell}/children") as handle:
        return int(handle.read().split()[0])


def _screen_waits(term):
    """Whether the agr of the shell has the lock file of the shared check open, as it does while it waits for it."""
    try:
        fds = f"/proc/{_agr_pid(term.pid)}/fd"
        return any("usage_probe_codex" in os.readlink(f"{fds}/{fd}") for fd in os.listdir(fds))
    except (OSError, IndexError):  # agr not started yet, or a descriptor closed meanwhile: the caller asks again
        return False


def _wait_children_reading(term, work, timeout=WAIT):
    """Wait for the check's child while the terminal is read, so that the screen never blocks on a full pty."""
    deadline = time.monotonic() + timeout
    while not _children(work) and time.monotonic() < deadline:
        term.read(0.05)
    assert _children(work), "the check did not start its child"


def _isolated_env(tmp_path):
    """Environment of agr in a test: every state and config directory is under tmp_path."""
    home = tmp_path / "home"
    dirs = {
        "HOME": home,
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_DATA_HOME": home / ".local" / "share",
        "AGROUTE_SPOOL_DIR": home / "spool",
        "CODEX_HOME": home / "codex",
        "CLAUDE_CONFIG_DIR": home / "claude",
    }
    return {**os.environ, **{key: str(value) for key, value in dirs.items()}}


def _repository(tmp_path):
    """agr keeps its state in the git repository of its directory, so every run starts in one."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=60)


def _config(tmp_path, agents):
    lines = []
    for name in ("codex", "claude", "agy"):
        if name in agents:
            lines.append(f'[agents.{name}]\nnative_candidates = '
                         f'[{{ model = "{MODELS[name]}", effort = "high", usd_per_mtok = 10.0 }}]\n')
        else:
            lines.append(f"[agents.{name}]\nenabled = false\n")
    cfg = tmp_path / "agroute.toml"
    cfg.write_text("".join(lines), encoding="utf-8")
    return cfg


def _enter(screen, argv):
    """A usage command started on the screen, as a check of its thread does."""
    return screen.run(lambda: usage_process.Command(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).__enter__())


def _stub_tui(monkeypatch, body):
    """tui.run with a loop that does nothing but call body with its screen and return: the close is tui.run's own."""

    class Loop:
        def __init__(self):
            self.usage_screen = usage_process.Screen()

        def run(self):
            body(self.usage_screen)

    monkeypatch.setattr(tui, "build_app", lambda *args, **kwargs: Loop())


@pytest.fixture
def in_process(tmp_path, monkeypatch):
    for key, value in _isolated_env(tmp_path).items():
        # not XDG_CONFIG_HOME: conftest keeps it outside the project, where an approval file may live (#312)
        if key in ("HOME", "XDG_DATA_HOME", "AGROUTE_SPOOL_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            monkeypatch.setenv(key, value)
    repo = tmp_path / "repo"  # the approvals of the configs stay outside the repository that agr runs in
    repo.mkdir()
    _repository(repo)
    monkeypatch.chdir(repo)
    # a check must not reach its own limit before the close: that would end it, or record its failure, by itself
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", 120)
    monkeypatch.setattr(adapters, "CLAUDE_PROBE_TIMEOUT_SECONDS", 120)


@pytest.mark.parametrize("key", [b"q", b"\x11"], ids=["q", "ctrl-q"])
def test_closing_the_screen_ends_the_check_and_its_children(request, tmp_path, monkeypatch, key):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _repository(tmp_path)
    term = _tui_in_shell(request, tmp_path, _config(tmp_path, ("codex",)))
    _wait_children_reading(term, work)
    term.send(key)
    assert _agr_status(term) == 0
    _assert_ended(work, timeout=WAIT)


def test_closing_the_screen_does_not_wait_for_the_check_of_another_command(request, tmp_path, monkeypatch):
    """Commands of one login share a check (#361): the screen closes at once while its own check waits for it."""
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _repository(tmp_path)
    cfg = _config(tmp_path, ("codex",))
    other = subprocess.Popen(_agr("usage", "probe", "--agent", "codex", "--config", str(cfg)), cwd=tmp_path,
                             env=_isolated_env(tmp_path), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    request.addfinalizer(lambda: other.poll() is None and other.kill())
    _wait_children(work)
    running = _recorded_pids(work)
    term = _tui_in_shell(request, tmp_path, cfg)
    deadline = time.monotonic() + WAIT
    while not _screen_waits(term) and time.monotonic() < deadline:
        term.read(0.05)
    assert _screen_waits(term), "the check of the screen does not wait"
    started = time.monotonic()
    term.send(b"q")
    assert _agr_status(term) == 0
    assert time.monotonic() - started < 10
    assert other.poll() is None and all(_alive(pid) for pid in running), "the check of the other command goes on"
    os.kill(other.pid, signal.SIGTERM)
    _assert_ended(work, timeout=WAIT)


def test_interrupt_to_the_screen_alone_ends_the_check(request, tmp_path, monkeypatch):
    """Ctrl-C in the terminal is a key for the screen, which does not close on it; SIGINT to agr is the interrupt."""
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _repository(tmp_path)
    term = _tui_in_shell(request, tmp_path, _config(tmp_path, ("codex",)))
    _wait_children_reading(term, work)
    os.kill(_agr_pid(term.pid), signal.SIGINT)  # agr alone
    _agr_status(term)
    _assert_ended(work, timeout=WAIT)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP], ids=["sigterm", "sighup"])
def test_signal_to_the_screen_alone_ends_the_check_and_exits_by_it(request, tmp_path, monkeypatch, signum):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _repository(tmp_path)
    term = _tui_in_shell(request, tmp_path, _config(tmp_path, ("codex",)))
    _wait_children_reading(term, work)
    os.kill(_agr_pid(term.pid), signum)  # agr alone
    assert _agr_status(term) == 128 + signum
    _assert_ended(work, timeout=WAIT)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP], ids=["sigterm", "sighup"])
@pytest.mark.parametrize("command", [
    ["usage", "probe", "--agent", "codex"],
    ["candidates", "--include-agents", "codex"],
], ids=["usage-probe", "candidates"])
def test_signal_to_agr_alone_ends_the_check_and_exits_by_it(request, tmp_path, monkeypatch, signum, command):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _repository(tmp_path)
    agr = subprocess.Popen(_agr(*command), cwd=tmp_path, env=_isolated_env(tmp_path),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    request.addfinalizer(lambda: agr.poll() is None and agr.kill())
    _wait_children(work)
    os.kill(agr.pid, signum)  # agr alone: the check is not in a group that the signal reaches
    agr.communicate(timeout=WAIT)
    assert agr.returncode == -signum, agr.returncode
    _assert_ended(work, timeout=WAIT)


def test_two_checks_in_threads_end_together_and_fast(request, tmp_path, monkeypatch, in_process):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _restore_builtin(monkeypatch, "codex")
    _restore_builtin(monkeypatch, "agy")
    router = trusted_router(_config(tmp_path, ("codex", "agy")), project=tmp_path)
    screen = usage_process.Screen()
    failures = {}

    def check(agent):
        try:
            screen.run(lambda: router.usage_probe(agent, now=T0))
        except BaseException as exc:  # the thread ends; the screen does not read its result
            failures[agent] = exc

    threads = [threading.Thread(target=check, args=(agent,), daemon=True) for agent in ("codex", "agy")]
    for thread in threads:
        thread.start()
    _wait_for(lambda: len(_children(work)) >= 2, "both checks did not start their child")
    started = time.monotonic()
    screen.close()
    elapsed = time.monotonic() - started
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive()
    assert elapsed < 0.5, elapsed
    assert set(failures) == {"codex", "agy"}, failures
    _assert_ended(work, timeout=WAIT)


def _quietly(call):
    try:
        call()
    except Exception:
        pass


def test_no_failure_is_stored_once_the_screen_is_closed(request, tmp_path, monkeypatch, in_process):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _restore_builtin(monkeypatch, "codex")
    router = trusted_router(_config(tmp_path, ("codex",)), project=tmp_path)
    screen = usage_process.Screen()
    thread = threading.Thread(target=lambda: _quietly(lambda: screen.run(lambda: router.usage_probe("codex"))),
                              daemon=True)
    thread.start()
    _wait_children(work)
    screen.close()
    thread.join(WAIT)
    assert not thread.is_alive()
    probe = read_store(router.config)["agents"]["codex"].get("probe", {})
    assert "failed_at" not in probe and "error" not in probe, probe
    _assert_ended(work, timeout=WAIT)


def test_the_check_in_progress_starts_no_other_command_after_the_close(request, tmp_path, monkeypatch, in_process):
    _, work = _install(request, tmp_path, monkeypatch, "exits")
    _restore_builtin(monkeypatch, "codex")
    _restore_builtin(monkeypatch, "agy")
    router = trusted_router(_config(tmp_path, ("codex", "agy")), project=tmp_path)
    screen = usage_process.Screen()
    thread = threading.Thread(target=lambda: _quietly(lambda: screen.run(router.usage_probe)), daemon=True)
    thread.start()
    _wait_children(work)  # the fake records its pid and its child's, so count after the child has started
    started = len(_recorded_pids(work))
    screen.close()
    thread.join(WAIT)
    assert not thread.is_alive()
    assert len(_recorded_pids(work)) == started
    with pytest.raises(AgRouteError, match="agr tui was closed"):
        screen.run(lambda: router.usage_probe("agy", now=T0))
    assert len(_recorded_pids(work)) == started


def test_a_check_that_has_answered_is_not_ended_by_the_close(request, in_process):
    """The answer came and the check is still in its block (its thread stops the leader): the close leaves it alone."""
    ended = []
    real_end = usage_process.end_tree
    usage_process.end_tree = lambda proc: (ended.append(proc.pid), real_end(proc))
    request.addfinalizer(lambda: setattr(usage_process, "end_tree", real_end))
    screen = usage_process.Screen()
    cmd = _enter(screen, ["sh", "-c", "sleep 300 & echo $!; wait"])
    request.addfinalizer(lambda: cmd.proc.poll() is None and cmd.proc.kill())
    child = int(cmd.proc.stdout.readline())
    request.addfinalizer(lambda: _kill_quietly(child))
    cmd.settle()
    screen.close()
    assert cmd.proc.pid not in ended
    assert _alive(child)
    cmd.__exit__(None, None, None)


def test_a_command_outside_every_screen_is_not_ended_by_a_close(request, in_process):
    """A command that runs on no screen (not started by a check of one) is live when the close comes, and stays."""
    screen = usage_process.Screen()
    with usage_process.Command(["sh", "-c", "sleep 300 & echo $!; wait"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as cmd:
        child = int(cmd.proc.stdout.readline())
        request.addfinalizer(lambda: _kill_quietly(child))
        assert cmd in usage_process._LIVE
        screen.close()
        assert cmd.proc.poll() is None
        assert _alive(child)


def test_a_command_of_another_open_screen_is_not_ended_by_this_close(request, in_process):
    """The close of one screen ends its own commands only: a command of another screen that is still open lives on."""
    closed = usage_process.Screen()
    other = usage_process.Screen()
    cmd = _enter(other, ["sh", "-c", "sleep 300 & echo $!; wait"])
    request.addfinalizer(lambda: cmd.proc.poll() is None and cmd.proc.kill())
    child = int(cmd.proc.stdout.readline())
    request.addfinalizer(lambda: _kill_quietly(child))
    assert cmd in usage_process._LIVE
    closed.close()
    assert cmd.proc.poll() is None
    assert _alive(child)
    other.close()  # the close of the other screen does end its command
    assert _wait_dead([child, cmd.proc.pid])
    cmd.__exit__(None, None, None)


def _kill_quietly(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def test_closing_the_screen_during_a_hung_command_is_not_waited_for(request, in_process):
    screen = usage_process.Screen()
    cmd = _enter(screen, ["sh", "-c", "sleep 300 & echo $!; wait"])
    request.addfinalizer(lambda: cmd.proc.poll() is None and cmd.proc.kill())
    child = int(cmd.proc.stdout.readline())
    started = time.monotonic()
    screen.close()
    elapsed = time.monotonic() - started
    assert elapsed < 0.5, elapsed
    _wait_for(lambda: not _alive(child), "the child of the hung command is still running")
    cmd.__exit__(None, None, None)


def test_a_check_after_the_screen_returned_stores_its_result_and_its_failure(request, tmp_path, monkeypatch, in_process):
    """tui.run closes its screen while a check hangs; the same process then checks as usual."""
    bindir, work = _install(request, tmp_path, monkeypatch, "exits", AGR359_QUOTA=QUOTA)
    _restore_builtin(monkeypatch, "codex")
    hung = []

    def hang_on_the_screen(screen):
        router = trusted_router(_config(tmp_path, ("codex",)), project=tmp_path)
        thread = threading.Thread(target=lambda: _quietly(lambda: screen.run(lambda: router.usage_probe("codex"))),
                                  daemon=True)
        thread.start()
        hung.append(thread)
        _wait_children(work)

    _stub_tui(monkeypatch, hang_on_the_screen)
    assert tui.run(lambda: {}) == 0
    hung[0].join(WAIT)
    assert not hung[0].is_alive()
    _assert_ended(work, timeout=WAIT)

    probed = _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")]).usage_probe(
        "codex", now="2026-11-08T17:00:00Z")
    assert probed["probed"]["codex"]["session_5h"]["used_pct"] == 33.0
    failing = _router(tmp_path, "codex", probe=[sys.executable, "-c", "import sys; sys.exit(3)"])
    with pytest.raises(AgRouteError):
        failing.usage_probe("codex", now="2026-11-08T17:00:00Z")
    probe = read_store(failing.config, usage._now_utc("2026-11-08T17:00:00Z"))["agents"]["codex"]["probe"]
    assert "failed_at" in probe and "error" in probe


def test_a_second_screen_in_the_same_process_checks_normally(request, tmp_path, monkeypatch, in_process):
    bindir, _ = _install(request, tmp_path, monkeypatch, "exits", AGR359_QUOTA=QUOTA)
    answered, failed = [], []
    good = _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")])
    bad = _router(tmp_path, "codex", probe=[sys.executable, "-c", "import sys; sys.exit(3)"])

    _stub_tui(monkeypatch, lambda screen: answered.append(
        screen.run(lambda: good.usage_probe("codex", now="2026-11-08T17:00:00Z"))))
    assert tui.run(lambda: {}) == 0
    assert answered[0]["probed"]["codex"]["session_5h"]["used_pct"] == 33.0

    def failing_check(screen):
        with pytest.raises(AgRouteError):
            screen.run(lambda: bad.usage_probe("codex", now="2026-11-08T17:00:00Z"))
        failed.append(True)

    _stub_tui(monkeypatch, failing_check)
    assert tui.run(lambda: {}) == 0
    assert failed == [True]
    probe = read_store(bad.config, usage._now_utc("2026-11-08T17:00:00Z"))["agents"]["codex"]["probe"]
    assert "failed_at" in probe


# The signal inside the start of a command (#375 review): the handler runs in a child interpreter, because a
# signal that exits by SIGTERM or SIGINT would end the test process itself. The signals arrive inside Popen (before
# the program is spawned) or right after it (once the program has its child). A Ctrl-C is raised as
# KeyboardInterrupt after the start, and a command that is missing raises the same Ctrl-C instead of OSError.
START_WINDOW = r"""
import os, signal, subprocess, sys, time
from agroute import usage_process
signal.signal(signal.SIGINT, signal.default_int_handler)  # the caller of the tests can hand it down ignored
mode, pidfile, names = sys.argv[1], sys.argv[2], sys.argv[3].split(",")
signums = [getattr(signal, name) for name in names if name]
real = subprocess.Popen
program = "sleep 31337 & echo $! > " + pidfile + ".tmp; mv " + pidfile + ".tmp " + pidfile + ".child; wait"
argv = ["/nonexistent/agroute-program"] if mode == "missing" else ["sh", "-c", program]
class Patched(real):
    def __init__(self, *args, **kwargs):
        if mode in ("inside", "missing"):
            for signum in signums:
                os.kill(os.getpid(), signum)
        super().__init__(*args, **kwargs)
        with open(pidfile, "w") as fh:
            fh.write(str(self.pid))
        if mode == "after":
            deadline = time.monotonic() + 20
            while not os.path.exists(pidfile + ".child") and time.monotonic() < deadline:
                time.sleep(0.01)
            for signum in signums:
                os.kill(os.getpid(), signum)
subprocess.Popen = Patched
try:
    with usage_process.Command(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
        time.sleep(30)
        print("the command was not ended", flush=True)
except KeyboardInterrupt:
    print("keyboard interrupt raised", flush=True)
    sys.exit(3)
"""


@pytest.mark.parametrize("mode", ["inside", "after"], ids=["inside-popen", "right-after-popen"])
@pytest.mark.parametrize("signals, expected", [
    (["SIGTERM"], -signal.SIGTERM),
    (["SIGHUP"], -signal.SIGHUP),
    (["SIGINT"], 3),
    (["SIGINT", "SIGTERM"], -signal.SIGTERM),
    (["SIGTERM", "SIGINT"], -signal.SIGTERM),
], ids=["sigterm", "sighup", "sigint", "sigint-then-sigterm", "sigterm-then-sigint"])
def test_signal_during_the_start_ends_the_command_and_its_child(request, tmp_path, mode, signals, expected):
    pidfile = tmp_path / "program.pid"
    child_file = pidfile.with_name(pidfile.name + ".child")
    request.addfinalizer(lambda: [_kill_quietly(int(f.read_text())) for f in (pidfile, child_file) if f.exists()])
    result = subprocess.run([sys.executable, "-c", START_WINDOW, mode, str(pidfile), ",".join(signals)],
                            env=_isolated_env(tmp_path), cwd=tmp_path, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == expected, (result.returncode, result.stdout, result.stderr)
    assert "not ended" not in result.stdout
    assert pidfile.exists(), "the program was not started"
    pids = [int(f.read_text()) for f in (pidfile, child_file) if f.exists()]
    assert _wait_dead(pids), f"left running: {[pid for pid in pids if _alive(pid)]}"


def test_ctrl_c_during_a_failed_start_is_raised_as_keyboard_interrupt(tmp_path):
    """The program is missing and a Ctrl-C came first: the Ctrl-C is raised, not the OSError of the start."""
    result = subprocess.run([sys.executable, "-c", START_WINDOW, "missing", str(tmp_path / "program.pid"), "SIGINT"],
                            env=_isolated_env(tmp_path), cwd=tmp_path, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 3, (result.returncode, result.stdout, result.stderr)
    assert "keyboard interrupt raised" in result.stdout
