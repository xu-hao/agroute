import json
from pathlib import Path

import pytest

from agroute import adapters
from agroute.config import AgRouteError
from agroute.router import Router
from agroute.usage import AgRouteProbeTimeoutError


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "AGROUTE_SPOOL_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        path = tmp_path / name.lower()
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    return tmp_path


@pytest.mark.parametrize("failure_kind", ["timeout", "bad_exit"])
def test_stale_billing_refusal_with_failed_refresh_names_both_and_clears(isolated_env, monkeypatch, failure_kind):
    router = Router(project=isolated_env, include_user_config=False)
    refusal = {
        "type": "result",
        "is_error": True,
        "result": "Claude Code cannot use your Claude subscription, usually because a payment is past due · Pay or renew at https://claude.ai/settings/billing",
    }
    t_refusal = "2026-11-09T12:00:00Z"
    t_stale = "2026-11-09T13:00:00Z"
    router.usage_ingest("claude", json.dumps(refusal), now=t_refusal)

    def failing_probe(*args, **kwargs):
        if failure_kind == "timeout":
            raise AgRouteProbeTimeoutError("usage probe timed out")
        raise AgRouteError("usage probe exited with status 1")

    monkeypatch.setattr(adapters.ClaudeAdapter, "probe_usage", failing_probe)

    with pytest.raises(AgRouteError) as exc_info:
        router.candidates("claude", include_agents=["claude"], now=t_stale)
    excl = [e for e in exc_info.value.details["excluded"] if e["agent"] == "claude"]
    assert excl
    reason = excl[0]["reason"]
    assert reason.startswith("claude subscription refused 1 hour ago:")
    assert "claude.ai/settings/billing" in reason
    assert "quota refresh infrastructure incident" in reason

    show = router.usage_show("claude", now=t_stale)["agents"]["claude"]
    assert not show["eligible_as_target"]
    show_reason = show["target_exclusion_reason"]
    assert show_reason.startswith("claude subscription refused 1 hour ago:")
    assert "claude.ai/settings/billing" in show_reason
    assert "quota refresh infrastructure incident" in show_reason

    # A later successful check clears the refusal so a subsequent failure does not name it.
    monkeypatch.setattr(
        adapters.ClaudeAdapter,
        "probe_usage",
        lambda *a, **kw: {
            "session_5h": {"used_pct": 10.0, "reset_at": "2026-11-09T18:00:00Z", "status": "allowed"},
            "weekly_7d": {"used_pct": 20.0, "reset_at": "2026-11-16T12:00:00Z", "status": "allowed"},
            "availability": {"used_pct": None, "reset_at": None, "status": "allowed"},
        },
    )
    router.usage_probe("claude", now=t_stale)
    monkeypatch.setattr(adapters.ClaudeAdapter, "probe_usage", failing_probe)
    with pytest.raises(AgRouteError) as exc_ok:
        router.candidates("claude", include_agents=["claude"], now="2026-11-09T14:00:00Z")
    excl_after_ok = [e for e in exc_ok.value.details["excluded"] if e["agent"] == "claude"]
    assert excl_after_ok
    assert "subscription refused" not in excl_after_ok[0]["reason"]

    # agr usage clear removes the refusal so a subsequent failure does not name it.
    router.usage_ingest("claude", json.dumps(refusal), now=t_refusal)
    router.usage_clear("claude")
    with pytest.raises(AgRouteError) as exc_clear:
        router.candidates("claude", include_agents=["claude"], now=t_stale)
    excl_after_clear = [e for e in exc_clear.value.details["excluded"] if e["agent"] == "claude"]
    assert excl_after_clear
    assert "subscription refused" not in excl_after_clear[0]["reason"]

    # A usage limit with a reset time in the past is not a subscription refusal.
    past_limit = {
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "rejected", "resetsAt": 1762689600, "rateLimitType": "five_hour"},
    }
    router.usage_ingest("claude", json.dumps(past_limit), now=t_refusal)
    with pytest.raises(AgRouteError) as exc_limit:
        router.candidates("claude", include_agents=["claude"], now=t_stale)
    excl_limit = [e for e in exc_limit.value.details["excluded"] if e["agent"] == "claude"]
    assert excl_limit
    assert "subscription refused" not in excl_limit[0]["reason"]
