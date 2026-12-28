"""Codex app-server login recovery at the public quota and routing boundaries."""

import json
import os
import sys

import pytest

from agroute import AgRouteAuthError, AgRouteError, Router, usage
from agroute.adapters import CodexAdapter, get_adapter
from agroute.cli import main as cli_main
from agroute.quota_history import read_quota_history


BEFORE = "2026-12-01T12:00:00Z"
NOW = "2026-12-01T13:00:00Z"
AFTER = "2026-12-01T13:00:01Z"


@pytest.fixture
def server(tmp_path, monkeypatch):
    """One executable per test, with a fresh request count on every launch."""
    exe = tmp_path / "codex"
    exe.write_text(f"#!{sys.executable}\n" + r'''
import json, os, select, sys
from pathlib import Path

assert sys.argv[1:] == ["app-server"]
mode = os.environ["FAKE_RESPONSE"]
calls = Path(__file__).with_name("calls")
def log(value):
    with calls.open("a") as f:
        print(value, file=f)

def send(**obj):
    print(json.dumps(obj), flush=True)

log("start")
reads = 0
for line in sys.stdin:
    msg = json.loads(line)
    if msg["method"] != "account/rateLimits/read":
        continue
    reads += 1
    i = msg["id"]
    log(i)
    if mode == "quiet":
        if reads == 1:
            send(id=i, error={"code": -32603, "message": "failed", "data": {"code": "token_expired"}})
        else:
            # Delayed replies for the original request cannot confirm renewal.
            send(id=2, result={"rateLimits": {"primary": {"usedPercent": 10}}})
    elif mode == "ended":
        send(id=i, error={"code": -32603, "message": "token_expired"})
        send(method="account/updated", params={"planType": "prolite"})
        break
    elif mode == "current":
        send(method="account/updated", params={"planType": "free"})
        send(id=i, result={"rateLimits": {"planType": "plus", "primary": {"usedPercent": 15}}})
    elif mode == "offline":
        send(method="account/updated", params={"planType": "plus"})
        send(id=i, error={"code": -32603, "message": "Backend unavailable (private-token)"})
    elif mode == "unavailable":
        send(id=i, error={"code": -32000, "message": "HTTP 503 Service Unavailable: Bearer private-token",
                          "data": {"request": "private-request"}})
    elif mode == "healthy" or (mode == "renew" and reads == 2):
        send(id=i, result={"ordinaryUsageAllowed": True, "rateLimits": {
            "primary": {"usedPercent": 2, "windowDurationMins": 10080}, "secondary": None}})
    else:
        send(id=i, error={"code": -32603, "message":
            '401 Unauthorized: {"error":{"code":"token_expired","message":"private-token"}}'})
        if reads == 1:
            # An immediate retry would beat the server's own background refresh.
            if select.select([sys.stdin], [], [], 0.05)[0]:
                log("too soon")
            send(method="account/updated", params={"authMode": "chatgpt", "planType": "plus"})
''')
    exe.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    adapter = get_adapter("codex")
    monkeypatch.setattr(adapter, "probe_usage", CodexAdapter.probe_usage.__get__(adapter))
    config = tmp_path / "agroute.toml"
    config.write_text('[agents.codex]\ncli_candidates = [{model = "gpt-6.1-sol", effort = "high"}]\n')
    return Router(config, project=tmp_path), lambda: (tmp_path / "calls").read_text().splitlines()


def test_codex_renews_and_reports_new_plan_in_same_server(server, monkeypatch):
    router, calls = server
    monkeypatch.setenv("FAKE_RESPONSE", "renew")
    router.usage_set("codex", session_used_pct=57, now=BEFORE)
    router.usage_probe("codex", now=NOW)
    assert calls() == ["start", "2", "3"]
    state = router.usage_show("codex", now=NOW)["agents"]["codex"]
    assert state["detected_plan"] == "plus-20"
    assert state["eligible_as_target"]
    assert state["weekly_7d"]["used_pct"] == 2
    assert state["session_5h"]["used_pct"] is None
    weekly, = read_quota_history(router.config, agent="codex", window="weekly_7d")
    assert (weekly["plan_reported"], weekly["plan_used"]) == ("plus", "plus-20")


def test_codex_expiry_blocks_routing_until_next_check_after_login(server, monkeypatch):
    router, calls = server
    monkeypatch.setenv("FAKE_RESPONSE", "expired")
    router.usage_ingest("codex", json.dumps({"result": {"rateLimits": {"planType": "free"}}}), now=BEFORE)
    result = router.candidates("claude", include_agents=["claude", "codex"], now=NOW)
    reason = next(e["reason"] for e in result["excluded"] if e["agent"] == "codex")
    assert "codex login" in reason and "token_expired" in reason
    assert calls() == ["start", "2", "3"]
    state = router.usage_show("codex", now=NOW)["agents"]["codex"]
    assert state["auth"]["status"] == "expired"
    assert state["detected_plan"] == "plus-20"
    assert state["updated_at"] == BEFORE
    assert not state["eligible_as_target"] and not state["rate_limited"]
    assert "private-token" not in json.dumps([state, result])

    monkeypatch.setenv("FAKE_RESPONSE", "healthy")
    result = router.candidates("claude", include_agents=["claude", "codex"], now=AFTER)
    assert calls() == ["start", "2", "3", "start", "2"]
    assert any(c["agent"] == "codex" for c in result["candidates"]), [e["reason"] for e in result["excluded"]]
    state = router.usage_show("codex", now=AFTER)["agents"]["codex"]
    assert not state["auth"].get("status") and not state["probe"].get("failed_at")


@pytest.mark.parametrize("mode, reason", [("unavailable", "503 Service Unavailable"), ("offline", "Backend unavailable")])
def test_codex_other_error_reports_reason_without_auth_or_secrets(server, monkeypatch, mode, reason):
    router, calls = server
    monkeypatch.setenv("FAKE_RESPONSE", mode)
    with pytest.raises(AgRouteError) as caught:
        router.usage_probe("codex", now=NOW)
    assert not isinstance(caught.value, AgRouteAuthError)
    assert reason in str(caught.value)
    assert calls() == ["start", "2"]
    state = router.usage_show("codex", now=NOW)["agents"]["codex"]
    assert not state["auth"].get("status")
    assert reason in state["probe"]["error"]
    assert "private-" not in str(caught.value) + json.dumps(state)
    if mode == "offline":
        assert state["detected_plan"] == "plus-20"


@pytest.mark.parametrize("mode, expected_reads", [("quiet", ["2", "3"]), ("ended", ["2"])])
def test_codex_expiry_survives_deadline_or_eof(server, monkeypatch, mode, expected_reads):
    router, calls = server
    monkeypatch.setenv("FAKE_RESPONSE", mode)
    monkeypatch.setattr("agroute.usage.PROBE_TIMEOUT_SECONDS", 1)
    with pytest.raises(AgRouteAuthError, match="codex login"):
        router.usage_probe("codex", now=NOW)
    assert calls() == ["start", *expected_reads]
    state = router.usage_show("codex", now=NOW)["agents"]["codex"]
    assert state["auth"]["status"] == "expired"
    assert state["updated_at"] is None
    if mode == "ended":
        assert state["detected_plan"] == "pro-100"


def test_codex_cli_reports_expiry_with_login_command(server, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_RESPONSE", "expired")
    rc = cli_main(["usage", "probe", "--agent", "codex", "--now", NOW, "--json"])
    assert rc == 1
    message = capsys.readouterr().err
    assert "token_expired" in message and "codex login" in message
    assert "private-token" not in message


def test_codex_limits_report_supersedes_earlier_plan_notification(server, monkeypatch):
    router, calls = server
    monkeypatch.setenv("FAKE_RESPONSE", "current")
    router.usage_probe("codex", now=NOW)
    assert calls() == ["start", "2"]
    state = router.usage_show("codex", now=NOW)["agents"]["codex"]
    assert state["detected_plan"] == "plus-20"
    assert state["session_5h"]["used_pct"] == 15


def test_codex_renewal_budget_examples():
    assert usage.PROBE_TIMEOUT_SECONDS == 15
    assert [usage._codex_renewal_delay(left) for left in (15, 2, 1, 0)] == [1, 1, 0.5, 0]
