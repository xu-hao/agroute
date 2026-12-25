"""The automatic usage check of `agr tui` waits after a failed check, at public boundaries (#362)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_shared_usage_probe_lock import _init_project, _isolated_env
from tui_helpers import settle

T0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)


def _iso(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _project(tmp_path: Path, monkeypatch, *, output: str = "simulated usage failure", flag: Path | None = None):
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
    proj = tmp_path / "proj"
    _init_project(
        proj, claude_candidates=False,
        extra_toml=f"[agents.claude]\nusage_probe_cmd = [{sys.executable!r}, {str(script)!r}]\n",
    )
    for key, value in _isolated_env(tmp_path, tmp_path / "bin").items():
        monkeypatch.setenv(key, value)
    Router(project=proj).config_trust()
    return proj, count


def _starts(count: Path) -> int:
    return len(count.read_text().splitlines()) if count.exists() else 0


def _tick(proj: Path, seconds: int) -> None:
    """One automatic check of a screen at `seconds` after T0; each call is a new screen."""
    from agroute.router import Router

    Router(project=proj).tui_probe(manual=False, now=_iso(seconds))


def test_failed_automatic_checks_wait_longer_each_time_up_to_thirty_minutes(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch)
    starts = []
    for second in range(0, 3601, 60):
        before = _starts(count)
        _tick(proj, second)
        _tick(proj, second)  # a second open screen at the same moment waits as well
        if _starts(count) > before:
            starts.append(second)
    # Waits of 60, 120, 240, 480 and 960 seconds, then 1800 (the 30-minute limit).
    assert starts == [0, 60, 180, 420, 900, 1860]


def test_a_changed_login_starts_the_automatic_check_at_once(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch)
    _tick(proj, 0)
    _tick(proj, 10)
    assert _starts(count) == 1
    other = tmp_path / "other_claude"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    _tick(proj, 10)
    assert _starts(count) == 2


def test_an_explicit_probe_is_never_blocked_and_resets_the_wait(tmp_path, monkeypatch):
    from agroute.router import Router
    from agroute.validation import AgRouteError

    proj, count = _project(tmp_path, monkeypatch)
    for second in (0, 60, 180):  # three failed automatic checks: the next one waits 240 seconds
        _tick(proj, second)
    assert _starts(count) == 3
    _tick(proj, 200)
    assert _starts(count) == 3
    with pytest.raises(AgRouteError):  # the explicit probe fails, as the fake program does
        Router(project=proj).usage_probe(agent="claude", now=_iso(200))
    assert _starts(count) == 4
    _tick(proj, 210)  # the explicit failure starts the automatic check again at once
    assert _starts(count) == 5


def test_a_successful_check_clears_the_wait(tmp_path, monkeypatch):
    from agroute.router import Router

    flag = tmp_path / "usage_ok"
    proj, count = _project(tmp_path, monkeypatch, flag=flag)
    _tick(proj, 0)
    _tick(proj, 60)  # two failures: the next automatic check waits until 180 seconds
    waiting = Router(project=proj).usage_show("claude", now=_iso(100))["agents"]["claude"]
    assert waiting["automatic_check_due"] == _iso(180)
    flag.write_text("ok\n", encoding="utf-8")
    Router(project=proj).tui_probe(manual=True, now=_iso(100))
    shown = Router(project=proj).usage_show("claude", now=_iso(110))["agents"]["claude"]
    assert "automatic_check_due" not in shown
    assert "failed_at" not in shown["probe"] and "failures" not in shown["probe"]


def test_an_auth_failure_is_checked_at_every_tick(tmp_path, monkeypatch):
    proj, count = _project(tmp_path, monkeypatch, output="Please run /login to sign in again")
    for second in (0, 60, 120, 180):
        before = _starts(count)
        _tick(proj, second)
        assert _starts(count) > before, f"no check at {second} seconds"


@pytest.mark.asyncio
async def test_quotas_view_names_the_next_automatic_check(tmp_path, monkeypatch):
    from textual.widgets import Static

    from agroute.router import Router
    from agroute.tui import build_app

    proj, _ = _project(tmp_path, monkeypatch)
    router = Router(project=proj)
    router.tui_probe(manual=False, now=_iso(0))
    app = build_app(lambda: router.snapshot(all_repos=False, now=_iso(10)), refresh_interval=3600)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await settle(app, pilot)
        text = str(app.query_one("#route-status", Static).render())
        assert "next automatic check: claude 10:01 UTC" in text
        assert len(text) <= 80


@pytest.mark.asyncio
async def test_refresh_key_is_an_explicit_check_during_the_wait(tmp_path, monkeypatch):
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
        await pilot.press("r")
        await settle(app, pilot)
        assert _starts(count) == 2
