"""The automatic usage check of `agr tui` waits after a failed check, at public boundaries (#362)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_shared_usage_probe_lock import _agr_bin, _init_project, _isolated_env
from tui_helpers import settle

T0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
# The keys that _validate_probe reads from the usage store at v0.17.0 (git show v0.17.0:src/agroute/usage.py).
V017_PROBE_KEYS = {"attempted_at", "succeeded_at", "failed_at", "error", "warnings"}


def _iso(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _project(tmp_path: Path, monkeypatch, *, output: str = "simulated usage failure", flag: Path | None = None,
             candidates: bool = False):
    """A project whose claude usage check is a fake program: it counts its starts and fails, or succeeds once `flag` exists."""
    from agroute.router import Router

    count = tmp_path / "usage_starts"
    ok_text = "\n".join(
        json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": kind, "utilization": used, "resetsAt": reset,
        }})
        for kind, used, reset in (("five_hour", 0.11, "2099-01-01T00:00:00Z"), ("seven_day", 0.22, "2099-01-02T00:00:00Z"))
    )
    lines = ["import os, sys", f"open({str(count)!r}, 'a').write('start' + chr(10))"]
    if flag is not None:
        lines += [f"if os.path.exists({str(flag)!r}):", f"    sys.stdout.write({ok_text!r})", "    sys.exit(0)"]
    lines += [f"sys.stdout.write({output!r})", "sys.exit(1)"]
    script = tmp_path / "fake_usage_probe.py"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    candidate_lines = (
        'native_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
        'cli_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
    ) if candidates else ""
    proj = tmp_path / "proj"
    _init_project(
        proj, claude_candidates=False,
        extra_toml=f"[agents.claude]\n{candidate_lines}usage_probe_cmd = [{sys.executable!r}, {str(script)!r}]\n",
    )
    for key, value in _isolated_env(tmp_path, tmp_path / "bin").items():
        monkeypatch.setenv(key, value)
    Router(project=proj).config_trust()
    return proj, count


def _agr_env() -> dict:
    """The environment of an agr subprocess, which runs the agroute source under test (not the venv's install)."""
    import agroute

    return {**os.environ, "PYTHONPATH": str(Path(agroute.__file__).resolve().parents[1])}


def _starts(count: Path) -> int:
    return len(count.read_text().splitlines()) if count.exists() else 0


def _tick(proj: Path, seconds: int | None = None) -> None:
    """One automatic check of a screen at `seconds` after T0 (the real clock if None); each call is a new screen."""
    from agroute.router import Router

    Router(project=proj).tui_probe(manual=False, now=None if seconds is None else _iso(seconds))


def _explicit(proj: Path, seconds: int) -> None:
    """An explicit `agr usage probe` at `seconds`, which fails as the fake program does."""
    from agroute.router import Router
    from agroute.validation import AgRouteError

    with pytest.raises(AgRouteError):
        Router(project=proj).usage_probe(agent="claude", now=_iso(seconds))


def _lock_file(proj: Path) -> Path:
    from agroute.config import load_config
    from agroute.usage import _usage_probe_lock_path

    return _usage_probe_lock_path(load_config(project=proj), "claude")


def _store_file(proj: Path) -> Path:
    from agroute.config import load_config
    from agroute.usage import _agent_usage_paths

    path, _ = _agent_usage_paths(load_config(project=proj), "claude")
    assert path is not None
    return path


def test_failed_automatic_checks_wait_longer_each_time_up_to_thirty_minutes(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch)
    starts = []
    for second in range(0, 3781, 60):
        before = _starts(count)
        _tick(proj, second)
        _tick(proj, second)  # a second open screen at the same moment waits as well
        if _starts(count) > before:
            starts.append(second)
    # Waits of 60, 120, 240, 480 and 960 seconds, then 1800 (the 30-minute limit, not 1920).
    assert starts == [0, 60, 180, 420, 900, 1860, 3660]


def test_a_changed_login_starts_the_automatic_check_at_once(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch)
    _tick(proj, 0)
    _tick(proj, 10)
    assert _starts(count) == 1
    other = tmp_path / "other_claude"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))  # another login has another lock file
    _tick(proj, 10)
    assert _starts(count) == 2


def test_an_explicit_failure_waits_sixty_seconds_for_the_next_automatic_check(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch)
    for second in (0, 60, 180):  # three failed automatic checks: the next one waits 240 seconds
        _tick(proj, second)
    assert _starts(count) == 3
    _tick(proj, 200)
    assert _starts(count) == 3
    _explicit(proj, 200)  # an explicit check always runs, and its failure counts from one
    assert _starts(count) == 4
    _tick(proj, 210)
    assert _starts(count) == 4
    _tick(proj, 260)  # 60 seconds after the explicit failure
    assert _starts(count) == 5


def test_a_successful_check_clears_the_wait(tmp_path, monkeypatch):
    from agroute.router import Router

    flag = tmp_path / "usage_ok"
    proj, _ = _project(tmp_path, monkeypatch, flag=flag)
    _tick(proj, 0)
    _tick(proj, 60)  # two failures: the next automatic check waits until 180 seconds
    waiting = Router(project=proj).usage_show("claude", now=_iso(100))["agents"]["claude"]
    assert waiting["automatic_check_due"] == _iso(180)
    flag.write_text("ok\n", encoding="utf-8")
    Router(project=proj).tui_probe(manual=True, now=_iso(100))
    shown = Router(project=proj).usage_show("claude", now=_iso(110))["agents"]["claude"]
    assert "automatic_check_due" not in shown
    assert "failed_at" not in shown["probe"]


def test_an_auth_failure_is_checked_at_every_tick(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch, output="Please run /login to sign in again")
    for second in (0, 60, 120, 180):
        before = _starts(count)
        _tick(proj, second)
        assert _starts(count) > before, f"no check at {second} seconds"


def test_the_usage_store_keeps_only_probe_keys_that_v0_17_0_reads(tmp_path, monkeypatch):
    proj, _ = _project(tmp_path, monkeypatch)
    _tick(proj, 0)
    _tick(proj, 60)
    _explicit(proj, 200)
    probe = json.loads(_store_file(proj).read_text(encoding="utf-8"))["agents"]["claude"]["probe"]
    assert "failed_at" in probe
    assert set(probe) <= V017_PROBE_KEYS


@pytest.mark.parametrize("content", [
    "", "{", "[1]",
    '{"failed_at": "2026-12-25T10:00:00Z", "failures": "2"}',
    '{"failed_at": 5, "failures": 1}',
    '{"failed_at": "not a time", "failures": 1}',
    '{"failed_at": "2026-12-25T10:00:00", "failures": 1}',
    '{"failed_at": "2026-12-25T10:00:00Z", "failures": 0}',
    '{"failed_at": "99999999999999999999", "failures": 1}',
    '{"failed_at": "253402300800", "failures": 1}',
    '{"failed_at": "9999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999999", "failures": 1}',
    '{"failed_at": "9999-12-31T23:59:59-23:59", "failures": 1}',
    '{"failed_at": "0001-01-01T00:00:00+23:59", "failures": 1}',
])
def test_a_damaged_lock_record_means_no_wait(tmp_path, monkeypatch, content):
    proj, count = _project(tmp_path, monkeypatch)
    _tick(proj, 0)
    _lock_file(proj).write_text(content, encoding="utf-8")
    before = _starts(count)
    _tick(proj, 10)  # must neither raise nor wait
    assert _starts(count) == before + 1


def test_a_record_from_the_future_is_no_wait(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch)
    _tick(proj, 0)
    future = {"failed_at": _iso(5 * 3600), "failures": 40, "failure": "x", "final": False}
    _lock_file(proj).write_text(json.dumps(future), encoding="utf-8")
    _tick(proj, 0)  # a clock that was set back must not stop the check
    assert _starts(count) == 2
    _tick(proj, 59)  # the failure at 0 seconds waits 60 seconds
    assert _starts(count) == 2
    _tick(proj, 60)
    assert _starts(count) == 3
    _tick(proj, 119)  # the check at 60 seconds failed as the second in a row: it waits 120 seconds
    assert _starts(count) == 3
    _tick(proj, 180)
    assert _starts(count) == 4


def test_agr_candidates_runs_its_check_during_a_wait(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch, candidates=True)
    _tick(proj)  # the real clock: one failed automatic check, so the next one waits
    _tick(proj)
    assert _starts(count) == 1
    before = _starts(count)
    subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=_agr_env(), capture_output=True, text=True, timeout=120,
    )
    assert _starts(count) > before


@pytest.mark.asyncio
async def test_quotas_view_names_the_next_automatic_check(tmp_path, monkeypatch):
    from textual.widgets import Static

    from agroute.router import Router
    from agroute.tui import build_app

    proj, _ = _project(tmp_path, monkeypatch)
    router = Router(project=proj)
    router.tui_probe(manual=False, now=_iso(0))
    app = build_app(
        lambda: router.snapshot(all_repos=False, now=_iso(10)),
        probe_factory=lambda manual: router.tui_probe(manual, now=_iso(10)),
        refresh_interval=3600,
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await settle(app, pilot)
        text = str(app.query_one("#route-status", Static).render())
        assert text.startswith("next automatic check: claude 10:01 UTC (P: now) · ")  # the wait comes first
        assert "showing" in text  # and the usual status line stays after it


@pytest.mark.asyncio
async def test_p_checks_at_once_during_a_wait(tmp_path, monkeypatch):
    from agroute.router import Router
    from agroute.tui import build_app

    proj, count = _project(tmp_path, monkeypatch)
    router = Router(project=proj)
    router.tui_probe(manual=False, now=_iso(0))
    clock = {"now": 10}
    app = build_app(
        lambda: router.snapshot(all_repos=False, now=_iso(clock["now"])),
        probe_factory=lambda manual: router.tui_probe(manual, now=_iso(clock["now"])),
        refresh_interval=3600,
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        assert _starts(count) == 1  # the screen's own automatic check still waits
        await pilot.press("P")
        await settle(app, pilot)
        assert _starts(count) == 2


def _usage_text(reset: int) -> str:
    """Claude output that reports a five-hour window which resets `reset` seconds after T0."""
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.11, "resetsAt": _iso(reset),
    }}) + "\n"


def test_a_success_by_ingest_ends_the_wait_and_a_later_failure_waits_sixty_seconds(tmp_path, monkeypatch):
    from agroute.router import Router

    proj, count = _project(tmp_path, monkeypatch)
    router = Router(project=proj)
    for second in (0, 60, 180):  # three failures in a row: the next automatic check waits until 420 seconds
        _tick(proj, second)
    assert _starts(count) == 3
    assert router.usage_show("claude", now=_iso(200))["agents"]["claude"]["automatic_check_due"] == _iso(420)
    # A success by ingest; its five-hour window resets at 300 seconds, so the stored data goes stale then.
    router.usage_ingest("claude", _usage_text(300), now=_iso(200))
    assert "automatic_check_due" not in router.usage_show("claude", now=_iso(200))["agents"]["claude"]
    _tick(proj, 300)  # the stale data is checked at once, not after the old wait
    assert _starts(count) == 4
    assert router.usage_show("claude", now=_iso(310))["agents"]["claude"]["automatic_check_due"] == _iso(360)
    _tick(proj, 359)
    assert _starts(count) == 4
    _tick(proj, 360)  # a failure after the success waits 60 seconds again
    assert _starts(count) == 5


def test_the_wait_is_dated_when_the_failed_check_ends(tmp_path, monkeypatch):
    import agroute.usage as usage
    from agroute.router import Router

    # The clock moves while the check runs: the check takes 61 seconds, and the screen reads the clock.
    clock = {"now": T0}
    real_now = usage._now_utc
    monkeypatch.setattr(usage, "_now_utc", lambda now=None: clock["now"] if now is None else real_now(now))
    real_probe = usage._probe_one_agent

    def slow_probe(*args, **kwargs):
        try:
            return real_probe(*args, **kwargs)  # the fake check fails
        finally:
            clock["now"] += timedelta(seconds=61)

    monkeypatch.setattr(usage, "_probe_one_agent", slow_probe)
    proj, count = _project(tmp_path, monkeypatch)
    Router(project=proj).tui_probe(manual=False)  # starts at 0 seconds, fails at 61
    assert _starts(count) == 1
    Router(project=proj).tui_probe(manual=False)  # at 61 seconds: a wait from the start would be over at 60
    assert _starts(count) == 1
    clock["now"] = T0 + timedelta(seconds=120)
    Router(project=proj).tui_probe(manual=False)
    assert _starts(count) == 1
    clock["now"] = T0 + timedelta(seconds=121)  # 60 seconds after the end of the failed check
    Router(project=proj).tui_probe(manual=False)
    assert _starts(count) == 2


def test_a_wait_that_passes_the_last_representable_time_does_not_raise(tmp_path, monkeypatch):
    from agroute.router import Router

    proj, count = _project(tmp_path, monkeypatch)
    _tick(proj, 0)  # the store shows a failure
    _lock_file(proj).write_text(json.dumps({"failed_at": "9999-12-31T23:59:40Z", "failures": 1}), encoding="utf-8")
    end = "9999-12-31T23:59:50Z"
    Router(project=proj).tui_probe(manual=False, now=end)  # must not raise
    assert _starts(count) == 1  # the wait holds to the end of time
    assert Router(project=proj).usage_show("claude", now=end)["agents"]["claude"]  # must not raise


def test_a_failed_agr_candidates_check_waits_for_the_next_automatic_check(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch, candidates=True)
    subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=_agr_env(), capture_output=True, text=True, timeout=120,
    )
    failed = _starts(count)
    assert failed >= 1  # the check that agr candidates runs fails
    _tick(proj)  # the real clock: the failure of agr candidates makes the screen wait
    assert _starts(count) == failed


def test_a_timed_out_automatic_check_waits_like_a_failed_one(tmp_path, monkeypatch):
    import agroute.usage as usage
    from agroute.validation import AgRouteError, AgRouteProbeTimeoutError

    real_probe = usage._probe_one_agent

    def timed_out(*args, **kwargs):
        try:
            real_probe(*args, **kwargs)  # the fake check fails, and the store shows it
        except AgRouteError:
            pass
        raise AgRouteProbeTimeoutError("usage probe: claude timed out after 15 seconds")

    monkeypatch.setattr(usage, "_probe_one_agent", timed_out)
    proj, count = _project(tmp_path, monkeypatch)
    _tick(proj, 0)
    assert _starts(count) == 1
    _tick(proj, 30)  # a timeout is a failure: the next automatic check waits 60 seconds
    assert _starts(count) == 1
    _tick(proj, 60)
    assert _starts(count) == 2


@pytest.mark.asyncio
async def test_a_screen_without_probes_names_no_automatic_check(tmp_path, monkeypatch):
    from textual.widgets import Static

    from agroute.router import Router
    from agroute.tui import build_app

    proj, _ = _project(tmp_path, monkeypatch)
    router = Router(project=proj)
    router.tui_probe(manual=False, now=_iso(0))
    assert router.usage_show("claude", now=_iso(10))["agents"]["claude"]["automatic_check_due"] == _iso(60)
    app = build_app(lambda: router.snapshot(all_repos=False, now=_iso(10)), refresh_interval=3600)  # --no-probe
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await settle(app, pilot)
        assert "next automatic check" not in str(app.query_one("#route-status", Static).render())


def test_a_disabled_agent_has_no_automatic_check_due(tmp_path, monkeypatch):
    from agroute.router import Router

    proj, _ = _project(tmp_path, monkeypatch)
    _tick(proj, 0)
    _tick(proj, 60)  # two failures: a wait is recorded
    assert Router(project=proj).usage_show("claude", now=_iso(70))["agents"]["claude"]["automatic_check_due"] == _iso(180)
    config = proj / "agroute.toml"
    config.write_text(config.read_text(encoding="utf-8").replace("[agents.claude]\n", "[agents.claude]\nenabled = false\n", 1), encoding="utf-8")
    assert "automatic_check_due" not in Router(project=proj).usage_show("claude", now=_iso(70))["agents"]["claude"]
