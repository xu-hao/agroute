"""OpenHands offline CLI fixtures. The shim never talks to Fireworks."""

import os
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from agroute import AgRouteError, Router
from agroute.credit_graph import GraphView, render, timeline
from agroute.usage_history import read_usage_history


SETTINGS = """
[agents.openhands]
enabled = true

[agents.openhands.meter]
cap_usd = 1
reserve_usd = 1
window_seconds = 3600
input = 1
cache_read = 0.5
output = 2
"""


@pytest.fixture
def router(tmp_path, monkeypatch):
    user = tmp_path / "worker.toml"
    user.write_text(SETTINGS)
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user))
    monkeypatch.setenv("FIREWORKS_API_KEY", "fake")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    worker = tmp_path / "openhands"
    worker.write_text('''#!/usr/bin/env python3
import os, pathlib, sys, json
assert sys.argv[1:] == ["--headless", "--override-with-envs", "--json", "-t", "do task"]
assert os.environ["LLM_API_KEY"] == "fake"
assert os.environ["LLM_MODEL"] == "openai/accounts/fireworks/models/deepseek-v4p1-flash"
assert os.environ["LLM_BASE_URL"] == "https://api.fireworks.ai/inference/v1"
root = pathlib.Path.home()/".openhands"/"conversations"/"id"
root.mkdir(parents=True)
if not os.environ.get("NO_METER"):
    counts = dict(prompt_tokens=420, completion_tokens=30, cache_read_tokens=100)
    stats = dict(usage_to_metrics={"default":dict(accumulated_token_usage=counts)})
    (root/"base_state.json").write_text(json.dumps(dict(stats=stats, execution_status="finished")))
print("OpenHands CLI")
print(json.dumps(dict(kind="ActionEvent", action=dict(kind="FinishAction", message="done"))))
print("Goodbye!")
if os.environ.get("FAIL"):
    print(json.dumps(dict(kind="ConversationErrorEvent")))
''')
    worker.chmod(0o755)
    return Router(project=tmp_path, state_directory=tmp_path / "state")


def plan(router, index=1, **kwargs):
    decision = dict(decision_id=f"{index:064x}", chosen=dict(model="openhands/deepseek-v4p1-flash", effort=None))
    return router.plan("codex", decision, include_agents=["openhands"], prompt="do task", **kwargs)


def test_admission_and_exec(router, tmp_path):
    assert router.models()["agents"]["openhands"]["enabled"]
    assert "openhands" in router.usage_show()["agents"]
    cells = router.candidates("codex", include_agents=["openhands"])["candidates"]
    assert cells[0]["credit_budget"]["available_credit_usd"] == 1
    route = plan(router)
    assert router.usage_show("openhands")["agents"]["openhands"]["meter"]["reserved_usd"] == 1
    with pytest.raises(AgRouteError, match="spending limit"):
        plan(router, 2)
    result = tmp_path / "answer"
    assert router.exec_route(route["route_id"], output_file=result) == 0
    assert result.read_text().strip() == "done"
    with pytest.raises(AgRouteError, match="new reservation"):
        router.exec_route(route["route_id"])
    report = read_usage_history(router.config, agent="openhands", graph=True)
    current = report["periods"][0]
    assert current["meter"]["spent_usd"] == pytest.approx(0.00043)
    assert current["meter"]["reserved_usd"] == 0
    points, daily = timeline([current], current)
    view = GraphView(points, daily, len(points)-1)
    assert render(view, len(points)-1, 100, 20)
    assert points[-1]["left"] == pytest.approx(99.957)
    later = datetime.fromisoformat(current["end"]) + timedelta(hours=1)
    assert router.usage_show("openhands", now=later)["agents"]["openhands"]["meter"]["spent_usd"] == 0


@pytest.mark.parametrize("flag", ["NO_METER", "FAIL"])
def test_failure(router, monkeypatch, flag):
    monkeypatch.setenv(flag, "1")
    assert router.exec_route(plan(router)["route_id"]) != 0
    totals = router.usage_show("openhands")["agents"]["openhands"]["meter"]
    assert totals["reserved_usd"] == int(flag == "NO_METER")


def test_unlaunched_cancellation(router):
    route = plan(router)
    router.close_route(route["route_id"], status="cancelled")
    assert router.usage_show("openhands")["agents"]["openhands"]["meter"]["reserved_usd"] == 0


def test_concurrent_admission(router, monkeypatch):
    """An earlier eligibility check must observe a later plan that publishes first."""
    from agroute import router as routing

    # Establish identity before competing to publish plans.
    router.close_route(plan(router, 3)["route_id"], status="cancelled")
    ready, resume = Event(), Event()
    clock = [datetime.now(timezone.utc) + timedelta(seconds=1)]
    original = routing.pre_plan_locked

    @contextmanager
    def defer_first(config):
        if not ready.is_set():
            ready.set()
            assert resume.wait(10)
        with original(config):
            yield

    monkeypatch.setattr(routing, "_now_utc", lambda now=None: now or clock[0])
    monkeypatch.setattr(routing, "pre_plan_locked", defer_first)
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(plan, router, 1)
        try:
            assert ready.wait(10)
            clock[0] += timedelta(seconds=1)
            plan(router, 2)
        finally:
            resume.set()
        with pytest.raises(AgRouteError, match="spending limit"):
            delayed.result()
    assert router.usage_show("openhands", now=clock[0])["agents"]["openhands"]["meter"]["reserved_usd"] == 1


def test_replacement_before_launch(router, monkeypatch):
    """An exec already holding the old command must re-resolve the plan under the lock."""
    from agroute import routes

    old = plan(router)
    original = routes.refuse_second_worker
    replaced = []

    def replace_once(*args, **kwargs):
        if not replaced:
            replaced.append(plan(router, 2, replaces=old["route_id"]))
        return original(*args, **kwargs)

    monkeypatch.setattr(routes, "refuse_second_worker", replace_once)
    with pytest.raises(AgRouteError, match="closed|switched"):
        router.exec_route(old["route_id"])
    assert router.exec_route(replaced[0]["route_id"]) == 0


def test_only_user_may_enable(tmp_path):
    path = tmp_path / "agroute.toml"
    path.write_text(SETTINGS)
    with pytest.raises(AgRouteError, match="only in user config"):
        Router(project=tmp_path, include_user_config=False)


def test_staggered_expiry_and_exact_limit(router, monkeypatch):
    cfg = router.config.agents["openhands"]
    cfg["meter"]["reserve_usd"] = 0.5
    cfg["meter"].update(input=1000, cache_read=500, output=2000)
    start = datetime(2026, 12, 28, 10, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr("agroute.routes._now_utc", lambda now=None: now or clock[0])
    for i in range(2):
        decision = dict(decision_id=f"{i+1:064x}", chosen=dict(model="openhands/deepseek-v4p1-flash", effort=None))
        job = router.plan("codex", decision, include_agents=["openhands"], prompt="do task", now=clock[0])
        assert router.exec_route(job["route_id"], now=clock[0]) == 0
        clock[0] += timedelta(minutes=15)

    def snapshot(minutes):
        at = start + timedelta(minutes=minutes)
        return router.usage_show("openhands", now=at)["agents"]["openhands"]["meter"]

    assert snapshot(59)["spent_usd"] == pytest.approx(0.86)
    assert snapshot(59)["blocked"]
    assert snapshot(60)["spent_usd"] == pytest.approx(0.43)
    assert snapshot(60)["blocked"] is None
    assert snapshot(75)["available_usd"] == 1


def test_disabled_by_default(tmp_path):
    worker = Router(project=tmp_path, include_user_config=False)
    for report in (worker.models(), worker.usage_show(), worker.config_show()):
        assert "openhands" not in report["agents"]
    with pytest.raises(AgRouteError, match="disabled"):
        worker.candidates("codex", include_agents=["openhands"])
