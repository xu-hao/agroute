"""Stored, shared and session data with a time later than now never wins against a direct probe (#333)."""

import json

import pytest

from agroute import usage
from test_free_plan import (  # noqa: F401
    at, claude, codex, counted, offered, second_router, session_line, shown, store_file,
)


@pytest.fixture
def session(tmp_path):
    path = tmp_path / "codex-home" / "sessions" / "2026" / "12" / "01" / "rollout-x.jsonl"
    path.parent.mkdir(parents=True)
    return lambda plan, minute: path.write_text(session_line(plan, at(minute)), encoding="utf-8")


@pytest.mark.parametrize("before, after, plan", [
    ("plus", "plus", "plus-20"), ("free", "plus", "plus-20"), ("free", "business", None), ("plus", "free", "free"),
])
@pytest.mark.parametrize("ahead", [1, 60, 660])
def test_one_probe_is_enough_after_the_clock_went_back(codex, tmp_path, monkeypatch, before, after, plan, ahead):
    router = codex()
    other = second_router(tmp_path)
    codex.report(before)
    router.usage_probe("codex", now=at(ahead))
    codex.report(after)
    calls = counted(monkeypatch)
    for minute in (0, 0, 0):
        assert ("codex" in offered(router, at(minute))[0]) is (after != "free")
    assert len(calls) == 1
    info = shown(router, at(0))
    assert (info["detected_plan"], info["updated_at"], info["session_5h"]["used_pct"]) == (plan, at(0), 10)
    assert shown(other, at(0))["detected_plan"] == plan


def test_a_failed_probe_counts_after_the_clock_went_back(codex, tmp_path):
    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=at(60))
    (tmp_path / "report.json").write_text("nothing")
    with pytest.raises(usage.AgRouteError):
        router.usage_probe("codex", now=at(0))
    probe = shown(router, at(0))["probe"]
    assert (probe["succeeded_at"], probe["failed_at"]) == (at(0), at(0))
    codex.report("plus")
    assert "codex" in offered(router, at(0))[0]


def test_a_session_dated_in_the_future_does_not_win_against_a_probe(codex, session, monkeypatch):
    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=at(0))
    session("free", 600)
    calls = counted(monkeypatch)
    assert shown(router, at(1))["detected_plan"] == "plus-20"
    assert "codex" in offered(router, at(1))[0] and calls == []
    assert shown(router, at(600))["detected_plan"] == "free"  # the time has come


def test_shared_data_dated_in_the_future_does_not_win_against_a_probe(codex, tmp_path):
    router = codex()
    other = second_router(tmp_path)
    codex.report("plus")
    router.usage_probe("codex", now=at(0))
    codex.report("free")
    other.usage_probe("codex", now=at(60))
    info = shown(router, at(1))
    assert (info["detected_plan"], info["updated_at"]) == ("plus-20", at(0))


def test_a_claude_session_dated_in_the_future_does_not_win_against_a_probe(claude, tmp_path):
    transcript = tmp_path / "claude-home" / "projects" / "p" / "s.jsonl"
    transcript.parent.mkdir(parents=True)
    claude(at(0), subscriptionType="pro")
    transcript.write_text(json.dumps({"timestamp": at(60), "type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "rateLimitType": "five_hour", "utilization": 1, "resetsAt": 1796162400}}) + "\n")
    info = shown(claude.router, at(1), "claude")
    assert info["eligible_as_target"] is True and info["session_5h"]["used_pct"] == 20


def test_an_ingested_time_is_never_later_than_now(codex):
    router = codex()
    router.usage_ingest("codex", session_line("free", at(500)), now=at(1))
    assert shown(router, at(1))["plan_reported_at"] == at(1)
    codex.report("plus")
    router.usage_probe("codex", now=at(2))
    info = shown(router, at(2))
    assert (info["detected_plan"], info["updated_at"], info["session_5h"]["used_pct"]) == ("plus-20", at(2), 10)


def test_a_passive_report_with_an_equal_time_does_not_win(codex, session):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=at(5))
    session("plus", 5)
    assert shown(router, at(6))["detected_plan"] == "free"


def test_a_store_without_a_report_time_uses_the_time_of_the_last_probe(codex, session):
    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=at(10))
    store = json.loads(store_file(router).read_text())
    del store["agents"]["codex"]["scope_availability"][usage.PLAN_REPORT]
    store_file(router).write_text(json.dumps(store))
    usage._clear_shared_probe_cache(["codex"])
    session("free", 5)
    assert shown(router, at(20))["detected_plan"] == "plus-20"
    session("free", 15)
    assert shown(router, at(20))["detected_plan"] == "free"


def test_the_plan_entry_of_an_older_release_in_the_shared_cache_is_not_shown(codex, tmp_path):
    router = codex()
    other = second_router(tmp_path)
    codex.report("free")
    router.usage_probe("codex", now=at(0))
    # An older release copies the entry from the store to the cache.
    old = json.loads(store_file(router).read_text())["agents"]["codex"]
    usage._write_shared_probe_cache("codex", old)
    assert usage.PLAN_REPORT in old["scope_availability"]
    assert shown(other, at(1))["scope_availability"] == {}
