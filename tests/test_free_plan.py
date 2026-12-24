"""An agent whose provider reports a free plan has no subscription, so it is never offered (#329)."""

import json

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router
from agroute.adapters import get_adapter

T0 = "2026-12-01T12:00:00Z"
T1 = "2026-12-01T12:10:00Z"
T2 = "2026-12-01T12:20:00Z"
LATER = "2026-12-01T13:30:00Z"
DECISION = {
    "decision_id": "a" * 64,
    "chosen": {"model": "codex/gpt-6.1-sol", "effort": "high"},
    "selection": {"cap_met": True, "needs_review": False},
}


def codex_report(plan, windows=True):
    limits = {"primary": None, "secondary": None}
    if windows:
        limits = {
            "primary": {"usedPercent": 10, "windowDurationMins": 300},
            "secondary": {"usedPercent": 20, "windowDurationMins": 10080},
        }
    if plan is not None:
        limits["planType"] = plan
    return json.dumps({"id": 2, "result": {"rateLimits": limits}})


@pytest.fixture
def codex(tmp_path):
    """A router whose Codex probe prints a file, and a function that sets the reported plan."""
    config = tmp_path / "agroute.toml"
    report = tmp_path / "report.json"

    def make(plan=None):
        line = f'plan = "{plan}"\n' if plan is not None else ""
        config.write_text(
            f'[agents.codex]\n{line}usage_probe_cmd = ["cat", "{report}"]\n'
            'cli_candidates = [{model = "gpt-6.1-sol", effort = "high"}]\n', encoding="utf-8",
        )
        return trusted_router(config, project=tmp_path, include_user_config=False)

    make.report = lambda *args: report.write_text(codex_report(*args), encoding="utf-8")
    return make


def shown(router, now, agent="codex"):
    return router.usage_show(agent, now=now)["agents"][agent]


def offered(router, now):
    result = router.candidates("claude", include_agents=["codex", "claude"], now=now)
    return {c["agent"] for c in result["candidates"]}, {e["agent"]: e["reason"] for e in result["excluded"]}


@pytest.mark.parametrize("free", ["free", "Free", "free_workspace"])
@pytest.mark.parametrize("windows", [True, False], ids=["with windows", "without windows"])
def test_a_free_plan_replaces_the_paid_one_and_is_not_offered(codex, free, windows):
    router = codex()
    codex.report("prolite")
    router.usage_probe("codex", now=T0)
    assert shown(router, T0)["effective_plan"] == "pro-100"
    assert "codex" in offered(router, T0)[0]

    codex.report(free, windows)
    router.usage_probe("codex", now=T1)
    info = shown(router, T1)
    assert (info["detected_plan"], info["effective_plan"], info["monthly_cost_usd"]) == ("free", "", None)
    assert info["eligible_as_target"] is info["eligible_as_host_native"] is False
    assert "free plan, no subscription" in info["target_exclusion_reason"]
    assert "free plan, no subscription" in info["host_native_exclusion_reason"]
    assert info["models"] and not any(m["eligible"] or m.get("native_eligible") for m in info["models"].values())
    agents, excluded = offered(router, T1)
    assert agents == {"claude"} and "free plan, no subscription" in excluded["codex"]
    with pytest.raises(AgRouteError, match="free plan, no subscription"):
        router.plan("claude", DECISION, prompt="task", now=T1)


def test_a_paid_plan_makes_the_agent_available_again_without_a_manual_step(codex):
    router = codex()
    codex.report("free", False)
    assert "codex" not in offered(router, T0)[0]
    codex.report("plus")
    agents, _ = offered(router, LATER)  # the free report is stale, so routing asks again
    assert "codex" in agents and shown(router, LATER)["effective_plan"] == "plus-20"


@pytest.mark.parametrize("other", [None, "", "some-new-plan"])
def test_a_report_without_a_known_plan_changes_nothing(codex, other):
    router = codex()
    codex.report(other)
    router.usage_probe("codex", now=T0)
    assert shown(router, T0)["detected_plan"] is None and "codex" in offered(router, T0)[0]
    codex.report("prolite")
    router.usage_probe("codex", now=T1)
    codex.report(other)
    router.usage_probe("codex", now=T2)
    assert shown(router, T2)["detected_plan"] == "pro-100" and "codex" in offered(router, T2)[0]


@pytest.mark.parametrize("configured", ["pro-100", "none"])
def test_the_report_decides_whatever_plan_is_configured(codex, configured):
    router = codex(configured)
    codex.report("free")
    router.usage_probe("codex", now=T0)
    assert shown(router, T0)["eligible_as_target"] is False and "codex" not in offered(router, T0)[0]


def test_an_older_session_does_not_bring_the_paid_plan_back(codex, tmp_path):
    session = tmp_path / "codex-home" / "sessions" / "2026" / "12" / "01" / "rollout-old.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(json.dumps({"timestamp": T0, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "plan_type": "prolite", "primary": {"used_percent": 40, "window_minutes": 300}}}}) + "\n", encoding="utf-8")
    router = codex()
    assert shown(router, T0)["detected_plan"] == "pro-100"  # the session is read
    codex.report("free", False)
    router.usage_probe("codex", now=T1)
    assert shown(router, T1)["detected_plan"] == "free"


def test_the_free_plans_of_the_other_agents(tmp_path, monkeypatch):
    router = Router(project=tmp_path)
    router.usage_ingest("agy", json.dumps({
        "plan_tier": "Free", "quota": {"gemini-5h": {"remaining_fraction": 0.75, "reset_time": "2026-12-01T16:00:00Z"}},
    }), now=T0)
    assert "free plan, no subscription" in shown(router, T0, "agy")["target_exclusion_reason"]

    adapter = get_adapter("claude")
    monkeypatch.undo()  # the real probe of the adapter, with a stand-in for the program
    monkeypatch.setattr("agroute.adapters.shutil.which", lambda name: name)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        out = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "free"})
        return type("Done", (), {"stdout": out, "stderr": "", "returncode": 0})()

    monkeypatch.setattr("agroute.adapters.subprocess.run", run)
    assert adapter.probe_usage(tmp_path) == {"detected_plan": "free"}
    assert calls == [["claude", "auth", "status"]]  # no paid turn for an account without a subscription


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [None, "pro-100"])
async def test_the_terminal_view_shows_free_and_not_ok(codex, configured):
    from textual.widgets import DataTable, Static

    from agroute.tui import build_app

    router = codex(configured)
    codex.report("prolite")
    router.usage_probe("codex", now=T0)
    codex.report("free")
    router.usage_probe("codex", now=T1)
    app = build_app(lambda: router.snapshot(all_repos=False, now=T1), refresh_interval=60.0)
    async with app.run_test(size=(160, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.press("u")
        quotas = app.query_one("#quotas", DataTable)
        for role in ("target", "host"):
            row = [getattr(cell, "plain", cell) for cell in quotas.get_row(f"codex:shared:5h:{role}")]
            assert row[1] == "free" and row[3] == "FREE"
        assert "codex FREE" in str(app.query_one("#route-status", Static).render())
