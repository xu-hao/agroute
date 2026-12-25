"""Stored, shared and session data with a time later than now never wins against a direct probe (#333)."""

from datetime import datetime
import json
import os
import sys

import pytest

from conftest import trusted_router

from agroute import usage_process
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
    assert probe["failed_at"] == at(0) and probe["succeeded_at"] is None
    codex.report("plus")
    assert "codex" in offered(router, at(0))[0]


def test_a_session_dated_in_the_future_does_not_win_against_a_probe(codex, session, monkeypatch):
    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=at(0))
    session("pro", 600)
    calls = counted(monkeypatch)
    assert shown(router, at(1))["detected_plan"] == "plus-20"
    assert "codex" in offered(router, at(1))[0] and calls == []
    assert shown(router, at(600))["detected_plan"] == "pro-200"  # the time has come


def test_shared_data_dated_in_the_future_does_not_win_against_a_probe(codex, tmp_path):
    router = codex()
    other = second_router(tmp_path)
    codex.report("plus")
    router.usage_probe("codex", now=at(0))
    codex.report("pro")
    other.usage_probe("codex", now=at(60))
    info = shown(router, at(1))
    assert (info["detected_plan"], info["updated_at"]) == ("plus-20", at(0))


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


def test_shared_tiers_and_scopes_from_the_future_do_not_count(codex):
    router = codex()
    late = {"used_pct": 1, "reset_at": at(300), "status": "reported", "observed_at": at(60)}
    usage._write_shared_probe_cache("codex", {
        **usage._empty_agent_state(), "session_5h": {"used_pct": 1, "reset_at": None, "observed_at": at(0)},
        "tiers": {"spark": late}, "scope_availability": {"spark": late},
        "detected_plan": "plus-20", "plan_reported_at": at(60), "updated_at": at(60)})
    info = shown(router, at(1))
    assert (info["tiers"], info["scope_availability"], info["detected_plan"]) == ({}, {}, None)
    assert info["session_5h"]["used_pct"] == 1 and info["eligible_as_target"] is True
    info = shown(router, at(60))
    assert (set(info["tiers"]), info["detected_plan"]) == ({"spark"}, "plus-20")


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


# After a clock change an agent whose last known state is at its limit is never offered. One probe that reports
# the limited window settles it.


def codex_line(when, session_pct, weekly_pct=None, plan="plus"):
    limits = {"plan_type": plan, "primary": {"used_percent": session_pct, "window_minutes": 300}}
    if weekly_pct is not None:
        limits["secondary"] = {"used_percent": weekly_pct, "window_minutes": 10080}
    return json.dumps({"timestamp": when, "type": "event_msg", "payload": {
        "type": "token_count", "rate_limits": limits}}) + "\n"


EARLY = "2026-12-01T11:50:00Z"
ONLY_SESSION = json.dumps({"rate_limits": {"plan_type": "plus", "primary": {"used_percent": 1, "window_minutes": 300}}})


@pytest.fixture
def rollout(tmp_path):
    folder = tmp_path / "codex-home" / "sessions" / "2026" / "12" / "01"
    folder.mkdir(parents=True)

    def write(name, text, minute):
        path = folder / f"{name}.jsonl"
        path.write_text(text)
        seconds = datetime.fromisoformat("2026-12-01T12:00:00+00:00").timestamp() + minute * 60
        os.utime(path, (seconds, seconds))

    return write


def claude_offered(router, now):
    result = router.candidates("claude", include_agents=["claude", "codex"], now=now)
    return "claude" in {c["agent"] for c in result["candidates"]}


def test_a_file_from_the_future_with_an_old_line_does_not_end_the_search(codex, rollout):
    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=at(0))
    rollout("old", codex_line(EARLY, 4) + json.dumps({"timestamp": at(50), "type": "event_msg"}) + "\n", 50)
    rollout("new", codex_line(at(1), 100), 1)
    assert "codex" not in offered(router, at(2))[0]


@pytest.mark.parametrize("source", ["session", "ingest"])
def test_an_older_codex_line_does_not_replace_a_limit_that_the_probe_does_not_report(codex, tmp_path, rollout, source):
    router = codex()
    (tmp_path / "report.json").write_text(codex_line(at(60), 10, 100))
    router.usage_probe("codex", now=at(60))
    (tmp_path / "report.json").write_text(ONLY_SESSION)
    if source == "session":
        rollout("old", codex_line(EARLY, 4, 20), -10)
    for minute in (0, 1):
        assert "codex" not in offered(router, at(minute))[0]
        if source == "ingest":
            router.usage_ingest("codex", codex_line(EARLY, 4, 20), now=at(minute))
    assert shown(router, at(1))["weekly_7d"]["used_pct"] == 100
    rollout("new", codex_line(at(2), 4, 20), 2)  # later than the probe
    assert "codex" in offered(router, at(2))[0]


def test_an_older_line_that_shows_a_limit_still_counts(codex, tmp_path, rollout):
    router = codex()
    (tmp_path / "report.json").write_text(codex_line(at(60), 10, 20))
    router.usage_probe("codex", now=at(60))
    rollout("current", codex_line(at(1), 4, 100, "free"), 1)
    (tmp_path / "report.json").write_text(json.dumps({"rate_limits": {"primary": {"used_percent": 1, "window_minutes": 300}}}))
    router.usage_probe("codex", now=at(2))
    info = shown(router, at(2))
    assert (info["weekly_7d"]["used_pct"], info["detected_plan"]) == (100, "free")


def test_an_older_plan_does_not_replace_a_free_plan_from_the_future(codex, tmp_path, rollout):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=at(60))
    rollout("old", codex_line(EARLY, 4, 20), -10)
    codex.report(None)
    router.usage_probe("codex", now=at(0))
    router.usage_ingest("codex", codex_line(EARLY, 4, 20), now=at(1))
    assert shown(router, at(1))["detected_plan"] == "free" and "codex" not in offered(router, at(1))[0]


def test_older_claude_evidence_does_not_end_a_refusal_from_the_future(claude, transcripts):
    router = claude.router
    router.usage_ingest("claude", json.dumps({
        "timestamp": at(60), "type": "result", "is_error": True, "api_error_status": 402,
        "result": "Your organization has disabled Claude subscription access"}), now=at(60))
    refused = shown(router, at(60), "claude")
    assert refused["availability"]["status"] == "rejected" and refused["eligible_as_target"] is False
    transcripts("old", claude_line("allowed", EARLY), 0)
    with pytest.raises(AgRouteError), pytest.MonkeyPatch.context() as patch:
        patch.setattr(usage, "_builtin_probe_patch", lambda *args, **kwargs: None)
        router.usage_probe("claude", now=at(1))
    assert shown(router, at(1), "claude")["availability"]["status"] == "rejected"
    claude(at(2), subscriptionType="pro")
    assert shown(router, at(2), "claude")["eligible_as_target"] is True


@pytest.mark.parametrize("source", ["session", "cache"])
@pytest.mark.parametrize("weekly", [100, None], ids=["weekly limit", "free plan"])
def test_a_limit_from_the_future_holds_until_one_probe(codex, tmp_path, monkeypatch, rollout, source, weekly):
    router = codex()
    other = second_router(tmp_path)
    (tmp_path / "report.json").write_text(codex_line(EARLY, 1, 20))
    router.usage_probe("codex", now=EARLY)
    line = codex_line(at(60), 1, weekly or 20, "plus" if weekly else "free")
    if source == "session":
        rollout("late", line, 60)
    else:
        (tmp_path / "report.json").write_text(line)
        other.usage_probe("codex", now=at(60))
    assert shown(router, at(0))["eligible_as_target"] is False
    if weekly:  # a probe that does not report the window does not settle it
        (tmp_path / "report.json").write_text(ONLY_SESSION)
        assert "codex" not in offered(router, at(0))[0] and "codex" not in offered(router, at(1))[0]
    (tmp_path / "report.json").write_text(codex_line(at(2), 1, 20))
    calls = counted(monkeypatch)
    assert "codex" in offered(router, at(2))[0] and "codex" in offered(router, at(3))[0]
    assert len(calls) == 1


@pytest.mark.parametrize("line", [claude_line("rejected", at(60)), login_failure(at(60))], ids=["rejection", "login"])
def test_a_claude_line_from_the_future_holds_until_one_probe(claude, transcripts, line):
    claude(EARLY, subscriptionType="pro")
    transcripts("late", line, 60)
    assert shown(claude.router, at(0), "claude")["eligible_as_target"] is False
    info = claude(at(1), subscriptionType="pro")
    assert info["eligible_as_target"] is True and "status" not in info["auth"]


def test_a_line_that_is_a_few_seconds_ahead_changes_nothing(claude, transcripts):
    claude(at(0), subscriptionType="pro")
    transcripts("s", claude_line("rejected", "2026-12-01T12:01:03Z"), 1)
    assert shown(claude.router, at(1), "claude")["eligible_as_target"] is True
    assert shown(claude.router, "2026-12-01T12:01:03Z", "claude")["eligible_as_target"] is False


def test_the_year_1970_is_never_shown(codex, tmp_path):
    from agroute.tui import _usage_modal_body

    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=at(60))
    store = json.loads(store_file(router).read_text())
    store["agents"]["codex"]["tiers"] = {"spark": {"used_pct": 1, "reset_at": at(300), "observed_at": at(60)}}
    store_file(router).write_text(json.dumps(store))
    (tmp_path / "report.json").write_text("nothing")
    with pytest.raises(AgRouteError):
        router.usage_probe("codex", now=at(0))
    failed = router.usage_show("codex", now=at(0))
    assert any("usage snapshot stale since unknown" in warning for warning in failed["warnings"])
    (tmp_path / "report.json").write_text(ONLY_SESSION)
    result = router.usage_probe("codex", now=at(0))
    show = router.usage_show("codex", now=at(0))
    window = show["agents"]["codex"]["weekly_7d"]
    assert (window["used_pct"], window["observed_at"], window["measured_at"]) == (20, None, None)
    excluded = offered(router, at(0))[1]["codex"]
    assert "stale since unknown" in excluded
    (tmp_path / "report.json").write_text("nothing")
    texts = [json.dumps(result), json.dumps(show), excluded, json.dumps(router.models(now=at(0))), offered(router, at(1))[1]["codex"]]
    show = router.usage_show("codex", now=at(1))
    snapshot = router.snapshot(all_repos=False, now=at(1))
    body = _usage_modal_body(snapshot)
    assert '"observed_at": "unknown"' in body
    texts += [body, json.dumps(failed), json.dumps(show), json.dumps(snapshot, default=str)]
    assert all("1970" not in text and "seen_until" not in text for text in texts)
    assert "1970" in store_file(router).read_text()  # only stored, where it orders the data


@pytest.mark.parametrize("bad", ["x", [1], {"a": 1}, True, -5, 1e30, "2026-12-01T12:00:00"])
def test_a_session_line_with_an_invalid_time_is_ignored(claude, codex, transcripts, rollout, bad):
    router = codex()
    codex.report("plus")
    router.usage_probe("codex", now=at(0))
    rollout("s", codex_line(at(1), 100) + codex_line(bad, 4), 1)
    assert shown(router, at(2))["session_5h"]["used_pct"] == 100
    claude(at(0), subscriptionType="pro")
    transcripts("s", claude_line("rejected", at(1)) + claude_line("allowed", bad), 1)
    assert shown(claude.router, at(2), "claude")["eligible_as_target"] is False


@pytest.mark.parametrize("line", [claude_line("rejected", at(60)), login_failure(at(60))], ids=["rejection", "login"])
def test_a_settled_line_from_the_future_does_not_count_again(claude, transcripts, line):
    router = claude.router
    claude(EARLY, subscriptionType="pro")
    for minute, text in ((60, line), (90, line + line.replace(at(60), at(90)))):
        transcripts("late", text, minute)
        assert shown(router, at(0), "claude")["eligible_as_target"] is False
        assert claude(at(1), subscriptionType="pro")["eligible_as_target"] is True
    transcripts("late", line, 120)
    assert shown(router, at(2), "claude")["eligible_as_target"] is True


def test_a_future_claude_rejection_without_limit_type_clears_after_full_probe(tmp_path, monkeypatch, transcripts):
    from agroute.adapters import ClaudeAdapter, get_adapter

    monkeypatch.setattr(get_adapter("claude"), "probe_usage", ClaudeAdapter.probe_usage.__get__(get_adapter("claude")))
    monkeypatch.setattr("agroute.adapters.shutil.which", lambda name: name)
    real_run = usage_process.run
    quota = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "rateLimitType": "five_hour",
            "unifiedWindows": {
                "five_hour": {"utilization": 0.1, "resetsAt": 1796162400, "status": "allowed"},
                "seven_day": {"utilization": 0.2, "resetsAt": 1796767200, "status": "allowed"},
            },
        },
    }

    def run(argv, *args, **kwargs):
        if argv[0] != "claude":
            return real_run(argv, *args, **kwargs)
        out = {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"} if argv[1:3] == ["auth", "status"] else quota
        return usage.subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

    monkeypatch.setattr("agroute.usage_process.run", run)
    router = Router(project=tmp_path)
    transcripts("late", json.dumps({
        "timestamp": at(60), "type": "rate_limit_event",
        "rate_limit_info": {"status": "rejected", "resetsAt": 4070912400},
    }) + "\n", 60)
    assert shown(router, at(0), "claude")["eligible_as_target"] is False
    result = router.candidates("claude", include_agents=["claude"], now=at(1))
    assert {c["agent"] for c in result["candidates"]} == {"claude"}
    assert shown(router, at(1), "claude")["availability"].get("status") != "rejected"


def test_a_non_limit_future_window_does_not_cause_an_extra_probe_on_a_free_plan(codex, claude, rollout, transcripts, monkeypatch):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=at(0))
    rollout("late", codex_line(at(60), 10, 10, plan="plus"), 60)
    calls = counted(monkeypatch)
    assert "codex" not in offered(router, at(1))[0] and calls == []

    claude(at(0), subscriptionType="free")
    transcripts("late", json.dumps({
        "type": "assistant",
        "timestamp": at(60),
        "usage_report": {"rate_limits": {"limits": [{"kind": "session", "percent": 10, "resets_at": at(300)}]}},
    }) + "\n", 60)
    calls = counted(monkeypatch)
    with pytest.raises(AgRouteError, match="free plan"):
        claude.router.candidates("claude", include_agents=["claude"], now=at(1))
    assert calls == []


def test_seen_until_and_late_until_stay_in_the_store_and_out_of_cache_and_clear(codex, tmp_path, rollout, capsys):
    from agroute.cli import main

    router = codex()
    codex.report("plus")
    rollout("late", codex_line(at(60), 100), 60)
    router.usage_ingest("codex", codex_line(at(0), 5), now=at(0))
    cache_file = usage._live_usage_cache_file()
    assert cache_file is not None and cache_file.is_file()
    cached = json.loads(cache_file.read_text())["agents"]["codex"]
    assert "seen_until" not in cached and "late_until" not in cached

    router.usage_probe("codex", now=at(1))
    stored = json.loads(store_file(router).read_text())["agents"]["codex"]
    assert stored["scope_availability"][usage.SEEN_UNTIL]["event_id"] == at(60)
    cached = json.loads(cache_file.read_text())["agents"]["codex"]
    assert "seen_until" not in cached and "late_until" not in cached

    assert main(["usage", "clear", "--agent", "codex", "--config", str(tmp_path / "agroute.toml")]) == 0
    cli_cleared = capsys.readouterr().out
    assert "seen_until" not in cli_cleared and "late_until" not in cli_cleared
    cleared_all = router.usage_clear()["cleared"]
    assert all("seen_until" not in entry and "late_until" not in entry for entry in cleared_all.values())


def test_a_refusal_of_unknown_time_requires_valid_probe_evidence_and_recovers_on_retry(tmp_path, monkeypatch):
    from agroute.adapters import get_adapter

    # Part 1: A probe returning only a rejected tier must not let pre-probe windows clear an aged refusal.
    router = Router(project=tmp_path)
    full_quota = json.dumps({
        "type": "assistant",
        "usage_report": {"rate_limits": {"limits": [
            {"kind": "session", "percent": 10, "resets_at": at(300)},
            {"kind": "weekly_all", "percent": 10, "resets_at": at(600)},
        ]}},
    })
    refusal = json.dumps({
        "timestamp": at(60), "type": "result", "is_error": True, "api_error_status": 402,
        "result": "Your organization has disabled Claude subscription access",
    })
    router.usage_ingest("claude", full_quota, now=EARLY)
    router.usage_ingest("claude", refusal, now=at(60))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(get_adapter("claude"), "probe_usage", lambda cwd, now=None: {
            "tiers": {"opus": {"used_pct": None, "reset_at": at(300), "status": "rejected"}},
        })
        router.usage_probe("claude", now=at(1))
    assert shown(router, at(1), "claude")["availability"]["status"] == "rejected"

    # Part 2: Without a later probe, an aged refusal whose order time is at(1) keeps blocking older quota at EARLY.
    router2 = Router(project=tmp_path / "r2")
    (tmp_path / "r2").mkdir()
    router2.usage_ingest("claude", refusal, now=at(60))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(get_adapter("claude"), "probe_usage", lambda cwd, now=None: {
            "tiers": {"opus": {"used_pct": None, "reset_at": at(300), "status": "rejected"}},
        })
        router2.usage_probe("claude", now=at(1))
    ingested = router2.usage_ingest("claude", json.dumps({
        "type": "assistant",
        "timestamp": EARLY,
        "usage_report": {"rate_limits": {"limits": [
            {"kind": "session", "percent": 10, "resets_at": at(300)},
            {"kind": "weekly_all", "percent": 10, "resets_at": at(600)},
        ]}},
    }), now=at(1))["usage"]
    assert ingested["availability"]["status"] == "rejected"
    assert shown(router2, at(1), "claude")["availability"]["status"] == "rejected"

    # Part 3: A failed attempt 1 at at(1) followed by a successful attempt 2 at the same at(1) clears the refusal.
    attempts = 0

    def flaky_probe(cwd, now=None):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise AgRouteError("transient failure")
        return {
            "session_5h": {"used_pct": 10.0, "reset_at": at(300), "status": "reported"},
            "weekly_7d": {"used_pct": 10.0, "reset_at": at(600), "status": "reported"},
        }

    monkeypatch.setattr(get_adapter("claude"), "probe_usage", flaky_probe)
    result = router.candidates("claude", include_agents=["claude"], now=at(1))
    assert attempts == 2 and {c["agent"] for c in result["candidates"]} == {"claude"}
    assert shown(router, at(1), "claude")["availability"].get("status") != "rejected"


def _claude_quota(minute, session_pct):
    return json.dumps({
        "type": "assistant",
        "timestamp": at(minute),
        "usage_report": {"rate_limits": {"limits": [
            {"kind": "session", "percent": session_pct, "resets_at": at(300)},
            {"kind": "weekly_all", "percent": 20, "resets_at": at(600)},
        ]}},
    })


@pytest.mark.parametrize("minute", [0, 5], ids=["older", "current"])
@pytest.mark.parametrize("case", [
    "claude-limit", "claude-login", "claude-refusal", "codex-limit", "codex-free",
])
def test_an_aged_limit_stays_without_a_probe(
    codex, tmp_path, monkeypatch, transcripts, rollout, case, minute
):
    from agroute.adapters import get_adapter

    agent = "claude" if case.startswith("claude") else "codex"
    if agent == "claude":
        router = Router(project=tmp_path)
        router.usage_ingest("claude", _claude_quota(0, 10), now=at(0))
        late = {
            "claude-limit": claude_line("rejected", at(60)),
            "claude-login": login_failure(at(60)),
            "claude-refusal": json.dumps({
                "timestamp": at(60), "type": "result", "is_error": True, "api_error_status": 402,
                "result": "Your organization has disabled Claude subscription access",
            }) + "\n",
        }[case]
        transcripts("late", late, 60)
    else:
        router = codex()
        router.usage_ingest("codex", codex_line(at(0), 10, 20), now=at(0))
        late = codex_line(at(60), 100, 20) if case == "codex-limit" else codex_line(at(60), 10, 20, plan="free")
        rollout("late", late, 60)

    assert shown(router, at(5), agent)["eligible_as_target"] is False

    if agent == "claude":
        router.usage_ingest("claude", _claude_quota(minute, 15), now=at(5))
    else:
        router.usage_ingest("codex", codex_line(at(minute), 15, 20, plan="plus"), now=at(5))
        (tmp_path / "codex-home" / "sessions" / "2026" / "12" / "01" / "late.jsonl").unlink()

    assert shown(router, at(5), agent)["eligible_as_target"] is False

    calls = 0
    if agent == "claude":
        def full_probe(cwd, now=None):
            nonlocal calls
            calls += 1
            return {
                "session_5h": {"used_pct": 10.0, "reset_at": at(300), "status": "reported"},
                "weekly_7d": {"used_pct": 20.0, "reset_at": at(600), "status": "reported"},
            }

        monkeypatch.setattr(get_adapter("claude"), "probe_usage", full_probe)
    else:
        codex.report("plus")
        codex_calls = counted(monkeypatch)

    result = router.candidates("claude", include_agents=[agent], now=at(5))
    assert (calls if agent == "claude" else len(codex_calls)) == 1
    assert {c["agent"] for c in result["candidates"]} == {agent}
    assert shown(router, at(5), agent)["eligible_as_target"] is True


def test_a_free_plan_upgrade_probe_still_retires_a_future_free_report(codex, rollout):
    router = codex()
    codex.report("free")
    router.usage_probe("codex", now=at(60))
    rollout("late", codex_line(at(60), 10, 10, plan="free"), 60)
    codex.report("plus")
    probed = router.usage_probe("codex", now=at(1))["probed"]["codex"]
    assert probed["detected_plan"] == "plus-20"
    after = shown(router, at(2))
    assert after["detected_plan"] == "plus-20" and after["eligible_as_target"] is True
