"""An agent whose provider reports a free plan has no subscription, so it is never offered (#329)."""

import json
import subprocess

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router, usage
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
def test_a_report_without_a_known_plan_keeps_the_paid_one(codex, other):
    router = codex()
    codex.report(other)
    router.usage_probe("codex", now=T0)
    assert shown(router, T0)["detected_plan"] is None and "codex" in offered(router, T0)[0]
    codex.report("prolite")
    router.usage_probe("codex", now=T1)
    codex.report(other)
    router.usage_probe("codex", now=T2)
    assert shown(router, T2)["detected_plan"] == "pro-100" and "codex" in offered(router, T2)[0]


@pytest.mark.parametrize("name", ["team", "business", "edu", "some-new-plan"])
def test_a_plan_with_an_unknown_name_ends_the_free_plan(codex, name):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=T0)
    codex.report(name)
    router.usage_probe("codex", now=T1)
    info = shown(router, T1)
    assert (info["detected_plan"], info["eligible_as_target"]) == (None, True) and "codex" in offered(router, T1)[0]


def test_a_named_plan_without_windows_ends_the_free_plan_too(codex):
    router = codex()
    codex.report("free", False)
    router.usage_probe("codex", now=T0)
    codex.report("business", False)
    with pytest.raises(AgRouteError):
        router.usage_probe("codex", now=T1)
    assert shown(router, T1)["detected_plan"] is None


def test_a_report_without_any_plan_keeps_the_free_plan(codex):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=T0)
    codex.report(None)
    router.usage_probe("codex", now=T1)
    assert shown(router, T1)["detected_plan"] == "free"


def counted(monkeypatch):
    """The programs that a probe starts from now on."""
    calls, real = [], usage.subprocess.run

    def run(argv, *args, **kwargs):
        if argv[0] == "cat":
            calls.append(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(usage.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("windows", [True, False], ids=["with windows", "without windows"])
def test_a_free_report_is_probed_once_for_each_freshness_interval(codex, monkeypatch, windows):
    router = codex()
    codex.report("prolite")
    router.usage_probe("codex", now=T0)
    codex.report("free", windows)
    calls = counted(monkeypatch)
    for now, probes in (
        ("2026-12-01T12:40:00Z", 1), ("2026-12-01T12:41:00Z", 1), ("2026-12-04T12:00:00Z", 2), ("2026-12-04T12:01:00Z", 2),
    ):
        agents, excluded = offered(router, now)
        assert "codex" not in agents and "free plan, no subscription" in excluded["codex"], now
        assert len(calls) == probes, now
        assert "failed_at" not in shown(router, now)["probe"]


def test_the_terminal_view_does_not_probe_a_fresh_free_plan_again(codex, monkeypatch):
    router = codex()
    codex.report("free", False)
    router.usage_probe("codex", now=T0)
    calls = counted(monkeypatch)
    router.tui_probe(now=T1)
    assert calls == []
    router.tui_probe(now=LATER)
    assert len(calls) == 1


@pytest.mark.parametrize("windows", [True, False], ids=["with windows", "without windows"])
def test_another_repository_sees_the_free_plan(codex, tmp_path, windows):
    router = codex()
    (tmp_path / "other").mkdir()
    other = trusted_router(tmp_path / "agroute.toml", project=tmp_path / "other", include_user_config=False)
    codex.report("prolite")
    router.usage_probe("codex", now=T0)
    other.usage_probe("codex", now=T0)
    codex.report("free", windows)
    router.usage_probe("codex", now=T1)
    assert shown(other, T1)["detected_plan"] == "free" and "codex" not in offered(other, T1)[0]
    codex.report("plus")
    other.usage_probe("codex", now=T2)
    assert shown(other, T2)["detected_plan"] == "plus-20"


@pytest.mark.parametrize("configured", ["pro-100", "none"])
def test_the_report_decides_whatever_plan_is_configured(codex, configured):
    router = codex(configured)
    codex.report("free")
    router.usage_probe("codex", now=T0)
    assert shown(router, T0)["eligible_as_target"] is False and "codex" not in offered(router, T0)[0]


def test_an_older_session_does_not_bring_the_paid_plan_back(codex, tmp_path):
    router = codex()
    codex.report("free", False)
    router.usage_probe("codex", now=T1)
    session = tmp_path / "codex-home" / "sessions" / "2026" / "12" / "01" / "rollout-old.jsonl"
    session.parent.mkdir(parents=True)

    def record(at):
        session.write_text(json.dumps({"timestamp": at, "type": "event_msg", "payload": {
            "type": "token_count", "rate_limits": {
                "plan_type": "prolite", "primary": {"used_percent": 40, "window_minutes": 300}}}}) + "\n", encoding="utf-8")

    record(T0)
    assert shown(router, T2)["detected_plan"] == "free"
    record(T2)
    assert shown(router, T2)["detected_plan"] == "pro-100"


def test_the_free_plan_of_antigravity(tmp_path):
    router = Router(project=tmp_path)

    def report(plan, now):
        router.usage_ingest("agy", json.dumps({"plan_tier": plan, "quota": {
            "gemini-5h": {"remaining_fraction": 0.75, "reset_time": "2026-12-01T16:00:00Z"}}}), now=now)
        return shown(router, now, "agy")

    for free in ("Free", "free-tier"):
        assert "free plan, no subscription" in report(free, T0)["target_exclusion_reason"]
        for paid, plan in (("Google AI Pro", "pro-20"), ("Business", None), ("standard-tier", None), ("g1-new-tier", None)):
            report(free, T0)
            info = report(paid, T1)
            assert (info["detected_plan"], info["eligible_as_target"]) == (plan, True), paid


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A router whose `claude` program is a stand-in, a function that sets the login, and its calls."""
    monkeypatch.setattr(get_adapter("claude"), "probe_usage", type(get_adapter("claude")).probe_usage.__get__(get_adapter("claude")))
    monkeypatch.setattr("agroute.adapters.shutil.which", lambda name: name)
    router, auth, calls, real = Router(project=tmp_path), {}, [], subprocess.run
    quota = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.2, "resetsAt": 1796162400}}

    def run(argv, *args, **kwargs):
        if argv[0] != "claude":
            return real(argv, *args, **kwargs)
        calls.append(argv)
        out = auth if argv[1:3] == ["auth", "status"] else quota
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

    monkeypatch.setattr("agroute.adapters.subprocess.run", run)

    def login(now, **fields):
        auth.clear()
        auth.update({"loggedIn": True, "authMethod": "claude.ai", **fields})
        calls.clear()
        router.usage_probe("claude", now=now)
        return shown(router, now, "claude")

    login.calls, login.router = calls, router
    return login


@pytest.mark.parametrize("fields", [{"subscriptionType": "free"}, {"planTier": "free"}, {"planTier": "free", "subscriptionType": "free"}])
def test_the_free_plan_of_claude(claude, fields):
    info = claude(T0, **fields)
    assert info["detected_plan"] == "free" and "free plan, no subscription" in info["target_exclusion_reason"]
    assert claude.calls == [["claude", "auth", "status"]]  # no model call for an account without a subscription


@pytest.mark.parametrize("fields, plan", [
    ({"subscriptionType": "pro"}, "pro-20"),
    ({"subscriptionType": "team"}, None),
    ({"subscriptionType": "enterprise"}, None),
    ({"authMethod": "api_key", "subscriptionType": None}, None),
    ({"authMethod": "api_key", "subscriptionType": "free"}, None),
    ({"planTier": "free", "subscriptionType": "max"}, None),
    ({"planTier": "max_20x", "subscriptionType": "free"}, "max-20x"),
    ({"planTier": "new-paid", "subscriptionType": "free"}, None),
])
def test_any_other_claude_login_ends_the_free_plan(claude, fields, plan):
    claude(T0, subscriptionType="free")
    info = claude(T1, **fields)
    assert (info["detected_plan"], info["eligible_as_target"]) == (plan, True)


def test_a_claude_login_by_api_key_ends_the_free_plan_when_its_quota_cannot_be_read(claude, monkeypatch):
    claude(T0, subscriptionType="free")

    def refuse(*args, **kwargs):
        raise AgRouteError("no windows")

    monkeypatch.setattr(get_adapter("claude"), "_run_quota_command", refuse)
    with pytest.raises(AgRouteError):
        claude(T1, authMethod="api_key", subscriptionType=None)
    assert shown(claude.router, T1, "claude")["detected_plan"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [None, "pro-100"])
async def test_the_terminal_view_shows_free_and_not_ok(codex, configured):
    from textual.widgets import DataTable, Static

    from agroute.tui import _agent_quota_badge, build_app

    router = codex(configured)
    codex.report("prolite")
    router.usage_probe("codex", now=T0)
    codex.report("free")
    router.usage_probe("codex", now=T1)
    assert _agent_quota_badge("codex", shown(router, T1)) == "codex free"
    app = build_app(lambda: router.snapshot(all_repos=False, now=T1), refresh_interval=60.0)
    async with app.run_test(size=(160, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.press("u")
        quotas = app.query_one("#quotas", DataTable)
        for role in ("target", "host"):
            row = [getattr(cell, "plain", cell) for cell in quotas.get_row(f"codex:shared:5h:{role}")]
            assert row[1] == "free" and row[3] == "FREE"
        assert "codex FREE" in str(app.query_one("#route-status", Static).render())
