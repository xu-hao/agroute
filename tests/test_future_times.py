"""Stored, shared and session data with a time later than now never wins against a direct probe (#333)."""

from datetime import datetime
import json
import os
import sys

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router, usage
from test_free_plan import (  # noqa: F401
    DECISION, at, claude, codex, counted, offered, second_router, session_line, shown, store_file,
)

JUST_BEFORE = "2026-12-01T11:59:58Z"  # two seconds before `at(0)`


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
    with pytest.raises(AgRouteError):
        router.usage_probe("codex", now=at(0))
    probe = shown(router, at(0))["probe"]
    assert probe["failed_at"] == at(0) and probe["succeeded_at"] < at(0)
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


def claude_line(status, when):
    return json.dumps({"timestamp": when, "type": "rate_limit_event", "rate_limit_info": {
        "status": status, "rateLimitType": "five_hour", "utilization": 0.3, "resetsAt": 1796162400}}) + "\n"


def login_failure(when):
    return json.dumps({"timestamp": when, "type": "assistant", "error": "authentication_failed", "isApiErrorMessage": True,
                       "message": {"model": "<synthetic>", "content": [
                           {"type": "text", "text": "Failed to authenticate. API Error: 401"}]}}) + "\n"


@pytest.fixture
def transcripts(tmp_path):
    folder = tmp_path / "claude-home" / "projects" / "p"
    folder.mkdir(parents=True)

    def write(name, text, minute=None):
        (folder / f"{name}.jsonl").write_text(text)
        if minute is not None:
            seconds = datetime.fromisoformat(at(minute).replace("Z", "+00:00")).timestamp()
            os.utime(folder / f"{name}.jsonl", (seconds, seconds))

    return write


@pytest.mark.parametrize("current", [claude_line("rejected", at(1)), login_failure(at(1))], ids=["rejection", "login"])
def test_a_future_line_does_not_hide_the_current_state_of_claude(claude, transcripts, current):
    claude(at(0), subscriptionType="pro")
    transcripts("s", claude_line("allowed", at(60)) + current)
    assert shown(claude.router, at(2), "claude")["eligible_as_target"] is False
    assert shown(claude.router, at(3), "claude")["eligible_as_target"] is False
    # The same unchanged file counts in full when the time of its last line has come.
    assert shown(claude.router, at(60), "claude")["eligible_as_target"] is True


def test_files_from_the_future_do_not_crowd_out_the_current_transcript(claude, transcripts):
    claude(at(0), subscriptionType="pro")
    for number in range(8):
        transcripts(f"late-{number}", claude_line("allowed", at(60)), 60)
    transcripts("current", claude_line("rejected", at(1)), 1)
    assert shown(claude.router, at(2), "claude")["eligible_as_target"] is False


@pytest.mark.parametrize("earlier", ["", session_line("plus", JUST_BEFORE)], ids=["future only", "with an older line"])
def test_future_files_do_not_hide_the_current_codex_session(codex, tmp_path, earlier):
    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=JUST_BEFORE)
    for day, name, text, minute in [
        *(("02", f"late-{number}", earlier + session_line("plus", at(60)), 60) for number in range(4)),
        ("01", "current", session_line("free", at(1)), 1),
    ]:
        path = tmp_path / "codex-home" / "sessions" / "2026" / "12" / day / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        seconds = datetime.fromisoformat(at(minute).replace("Z", "+00:00")).timestamp()
        os.utime(path, (seconds, seconds))
    assert shown(router, at(2))["detected_plan"] == "free"


def test_a_probe_with_its_own_time_replaces_data_from_the_future(codex, tmp_path):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=at(60))
    (tmp_path / "report.json").write_text(session_line("plus", JUST_BEFORE))
    router.usage_probe("codex", now=at(0))
    info = shown(router, at(0))
    assert (info["detected_plan"], info["session_5h"]["used_pct"]) == ("plus-20", 40)


def test_a_failed_probe_does_not_make_future_data_look_fresh(codex, tmp_path, monkeypatch):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=at(60))
    (tmp_path / "report.json").write_text("nothing")
    assert "codex" not in offered(router, at(0))[0]
    assert shown(router, at(0))["session_5h"]["used_pct"] is None
    codex.report("plus")
    calls = counted(monkeypatch)
    assert "codex" in offered(router, at(1))[0] and len(calls) == 1


def test_a_rejection_from_the_future_keeps_its_effect_until_its_reset(codex, tmp_path):
    router = codex()
    router.usage_ingest("codex", json.dumps({"rate_limits": {
        "rate_limited": True, "cooldown_until": at(300), "primary": {"used_percent": 5, "window_minutes": 300}}}), now=at(60))
    (tmp_path / "report.json").write_text("nothing")
    with pytest.raises(AgRouteError):
        router.usage_probe("codex", now=at(0))
    info = shown(router, at(1))
    assert info["eligible_as_target"] is False and at(300) in info["target_exclusion_reason"]


def test_a_login_failure_from_the_future_ends_with_new_quota_data(claude, monkeypatch):
    router = claude.router
    router.usage_ingest("claude", login_failure(at(60)), now=at(60))
    with pytest.raises(AgRouteError):
        monkeypatch.setitem(claude.auth, "loggedIn", True)
        monkeypatch.setattr(usage, "_builtin_probe_patch", lambda *args, **kwargs: None)
        router.usage_probe("claude", now=at(0))
    router.usage_ingest("claude", claude_line("allowed", at(1)), now=at(1))
    assert "status" not in shown(router, at(1), "claude")["auth"]


def test_a_probe_before_a_pre_plan_hook_wins_over_data_from_the_future(codex, tmp_path):
    codex()
    config = tmp_path / "agroute.toml"
    config.write_text(config.read_text() + f"[hooks]\npre_plan = {json.dumps([sys.executable, '-c', 'pass'])}\n")
    router = trusted_router(config, project=tmp_path, include_user_config=False)
    codex.report("free")
    router.usage_probe("codex", now=at(60))
    codex.report("plus")
    assert router.plan("claude", DECISION, prompt="t", now=at(0))["route_id"]
    assert shown(router, at(0))["detected_plan"] == "plus-20"


def test_a_new_repository_ignores_a_shared_claude_state_from_the_future(claude, tmp_path):
    claude(at(60), subscriptionType="pro")
    (tmp_path / "new").mkdir()
    other = Router(project=tmp_path / "new")
    info = shown(other, at(1), "claude")
    assert (info["session_5h"]["used_pct"], info["updated_at"], info["detected_plan"]) == (None, None, None)
    assert "succeeded_at" not in info["probe"]
    usage._write_shared_probe_cache("claude", {**usage._empty_agent_state(), "auth": {
        "status": "expired", "observed_at": at(60), "error": "expired"}})
    assert "status" not in shown(other, at(1), "claude")["auth"]
    assert shown(other, at(60), "claude")["auth"]["status"] == "expired"


def test_shared_plan_limits_and_scopes_from_the_future_do_not_count(codex, tmp_path):
    router = codex()
    late = {"used_pct": 100, "reset_at": at(300), "status": "rejected", "observed_at": at(60)}
    state = {**usage._empty_agent_state(), "session_5h": {"used_pct": 1, "reset_at": None, "observed_at": at(0)}}
    usage._write_shared_probe_cache("codex", {
        **state, "tiers": {"spark": late}, "scope_availability": {"spark": late},
        "detected_plan": "free", "plan_reported_at": at(60),
        "rate_limited": True, "cooldown_until": at(300), "updated_at": at(60)})
    info = shown(router, at(1))
    assert (info["tiers"], info["scope_availability"], info["detected_plan"]) == ({}, {}, None)
    assert info["session_5h"]["used_pct"] == 1 and info["eligible_as_target"] is True
    info = shown(router, at(60))
    assert (set(info["tiers"]), info["detected_plan"], info["eligible_as_target"]) == ({"spark"}, "free", False)


@pytest.mark.parametrize("bad", ["garbage", "2026-12-01T12:00:00", [1], 1e30])
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_shared_entry_with_an_invalid_time_is_ignored(claude, codex, agent, bad):
    router = codex()
    window = {"used_pct": 100, "reset_at": None, "observed_at": at(0)}
    for broken in (
        {"session_5h": {**window, "observed_at": bad}}, {"session_5h": window, "updated_at": bad},
        {"session_5h": window, "cooldown_until": bad}, {"session_5h": window, "probe": {"attempted_at": bad}},
        {"session_5h": window, "tiers": [1]},
    ):
        usage._write_shared_probe_cache(agent, broken)
        assert shown(router, at(1), agent)["session_5h"]["used_pct"] is None
