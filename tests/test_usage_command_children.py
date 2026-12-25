"""Usage commands end the programs they started when they run past their time limit (#359).

The built-in probes of codex, agy and claude (login and quota), a custom usage_probe_cmd, and an
agr process interrupted with Ctrl-C each run a fake agent binary that starts one child: a child
that ends at the first signal, one that ignores it, or one that keeps the output pipe open. The
tests drive the public router and CLI boundaries with that fake on PATH.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from types import MethodType

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router
from agroute import adapters, usage
from agroute.adapters import get_adapter

T0 = "2026-11-09T12:00:00Z"
LIMIT_SECONDS = 3
KINDS = ("exits", "ignores", "holds_pipe")
AGENTS = ("codex", "agy", "claude")
MODELS = {"codex": "gpt-5.4", "agy": "gemini-3-pro", "claude": "claude-opus-5-5"}

FAKE = '''\
import os
import signal
import subprocess
import sys
import time

WORK = os.environ.get("AGR359_WORK", "")
KIND = os.environ.get("AGR359_KIND", "")


def start_child():
    ready = os.path.join(WORK, "ready-%d" % os.getpid())
    child = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--child", ready],
        stdin=subprocess.DEVNULL,
        stdout=None if KIND == "holds_pipe" else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while not os.path.exists(ready) and time.monotonic() < deadline:
        time.sleep(0.02)
    with open(os.path.join(WORK, "children"), "a") as record:
        record.write("%d\\n" % child.pid)


if sys.argv[1:2] == ["--child"]:
    if KIND == "ignores":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(sys.argv[2], "w").close()
    time.sleep(300)
elif sys.argv[1:2] == ["--bystander"]:
    time.sleep(300)
elif sys.argv[1:2] == ["models"]:
    pass  # agy's model listing is not a usage command
elif os.environ.get("AGR359_QUOTA"):
    start_child()
    print(os.environ["AGR359_QUOTA"], flush=True)
else:
    start_child()
    time.sleep(300)
'''


def _install(request, tmp_path, monkeypatch, kind):
    """Fake claude, codex, agy and a custom probe in a bin directory that is the only agent PATH."""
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
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def _assert_ended(work):
    pids = _children(work)
    assert pids, "the command under test did not start its child"
    deadline = time.monotonic() + 5
    while any(_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [pid for pid in pids if _alive(pid)] == []


def _restore_builtin(monkeypatch, name):
    """Undo the conftest doubles so the real built-in probe of `name` runs."""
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


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("agent", AGENTS)
def test_builtin_probe_past_its_limit_ends_what_it_started(request, tmp_path, monkeypatch, agent, kind):
    _, work = _install(request, tmp_path, monkeypatch, kind)
    _restore_builtin(monkeypatch, agent)
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT_SECONDS)
    monkeypatch.setattr(adapters, "CLAUDE_PROBE_TIMEOUT_SECONDS", LIMIT_SECONDS)
    router = _router(tmp_path, agent)
    with pytest.raises(AgRouteError):
        router.candidates(agent, include_agents=[agent], now=T0)
    _assert_ended(work)


@pytest.mark.parametrize("kind", KINDS)
def test_custom_probe_past_its_limit_ends_what_it_started(request, tmp_path, monkeypatch, kind):
    bindir, work = _install(request, tmp_path, monkeypatch, kind)
    monkeypatch.setattr(usage, "PROBE_TIMEOUT_SECONDS", LIMIT_SECONDS)
    router = _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")])
    with pytest.raises(AgRouteError):
        router.candidates("codex", include_agents=["codex"], now=T0)
    _assert_ended(work)


@pytest.mark.parametrize("kind", KINDS)
def test_ctrl_c_on_agr_ends_the_probe_children(request, tmp_path, monkeypatch, kind):
    _, work = _install(request, tmp_path, monkeypatch, kind)
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home)}
    agr = subprocess.Popen(
        [sys.executable, "-m", "agroute", "usage", "probe", "--agent", "codex"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 60
    while not _children(work) and agr.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _children(work), "agr did not start the probe child"
    agr.send_signal(signal.SIGINT)  # Ctrl-C reaches agr only, as in a terminal that signals the foreground group
    agr.communicate(timeout=60)
    _assert_ended(work)


def test_probe_timeout_leaves_another_claude_process_alone(request, tmp_path, monkeypatch):
    bindir, work = _install(request, tmp_path, monkeypatch, "exits")
    bystander = subprocess.Popen(
        [str(bindir / "claude"), "--bystander"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    def stop_bystander():
        bystander.kill()
        bystander.wait()

    request.addfinalizer(stop_bystander)
    _restore_builtin(monkeypatch, "claude")
    monkeypatch.setattr(adapters, "CLAUDE_PROBE_TIMEOUT_SECONDS", LIMIT_SECONDS)
    router = _router(tmp_path, "claude")
    with pytest.raises(AgRouteError):
        router.candidates("claude", include_agents=["claude"], now=T0)
    _assert_ended(work)
    assert bystander.poll() is None


def test_command_that_ends_in_time_keeps_its_child(request, tmp_path, monkeypatch):
    """Decision for #359: only the time limit ends a command's group; a normal end is unchanged."""
    bindir, work = _install(request, tmp_path, monkeypatch, "exits")
    monkeypatch.setenv("AGR359_QUOTA", "5h limit: 33% used (resets 2026-11-08T22:00:00Z)")
    router = _router(tmp_path, "codex", probe=[sys.executable, str(bindir / "probe")])
    probed = router.usage_probe("codex", now="2026-11-08T17:00:00Z")
    assert probed["probed"]["codex"]["session_5h"]["used_pct"] == 33.0
    children = _children(work)
    assert children and all(_alive(pid) for pid in children)
