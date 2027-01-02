"""Quota history through public usage and routing entry points."""

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from agroute import Router
from agroute.quota_history import quota_history_path, read_quota_history

START = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
WEEK = "weekly_7d"
SESSION = "session_5h"


def at(minutes=0, seconds=0):
    return (START + timedelta(minutes=minutes, seconds=seconds)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def router(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", project], check=True)
    monkeypatch.chdir(project)
    return Router()


def codex_report(pct=10, *, reset=at(290), duration=300, weekly=True, plan="plus"):
    return {
        "plan_type": plan,
        "primary": {"used_percent": pct, "window_minutes": duration, "reset_at": reset},
        "secondary": {"used_percent": 20} if weekly else None,
    }


def ingest(router, minutes, **kwargs):
    router.usage_ingest("codex", json.dumps({"rate_limits": codex_report(**kwargs)}), now=at(minutes))


def test_repeat_reset_boundary_length_plan_and_window_changes(router):
    earlier_reset = at(290, -61)
    ingest(router, 0)
    ingest(router, 1, reset=at(290, 60))
    ingest(router, 2, reset=earlier_reset)
    ingest(router, 3, reset=earlier_reset, duration=270, weekly=False)
    ingest(router, 4, reset=earlier_reset, duration=270, plan="pro")
    ingest(router, 5, reset=earlier_reset, duration=270, plan="pro", pct=9)
    session = read_quota_history(router.config, agent="codex", login=None, pool="shared", window=SESSION)
    assert [(r["first_measured_at"], r["last_measured_at"]) for r in session] == [
        (at(0), at(1)), (at(2), at(2)), (at(3), at(3)), (at(4), at(4)), (at(5), at(5)),
    ]
    assert [(r["window_minutes"], r["used_pct"], r["reset_at"], r["plan_reported"]) for r in session] == [
        (300, 10, at(290), "plus"), (300, 10, earlier_reset, "plus"),
        (270, 10, earlier_reset, "plus"), (270, 10, earlier_reset, "pro"),
        (270, 9, earlier_reset, "pro"),
    ]
    weekly = read_quota_history(router.config, window=WEEK)
    assert [(r["first_measured_at"], r["present"], r["used_pct"]) for r in weekly] == [
        (at(0), True, 20), (at(3), False, None), (at(4), True, 20),
    ]
    assert read_quota_history(router.config, window=SESSION, since=at(1)) == session
    assert read_quota_history(router.config, window=SESSION, since=at(1, 1)) == session[1:]
    assert read_quota_history(router.config, agent="claude") == []
    assert read_quota_history(router.config, pool="sonnet") == []


@pytest.mark.parametrize("direction", [-1, 1], ids=["earlier", "later"])
def test_reset_jitter_uses_inclusive_sixty_seconds_from_stored_reset(router, direction):
    ingest(router, 0)
    ingest(router, 1, reset=at(290, direction * 60))
    ingest(router, 2, reset=at(290, direction * 61))
    assert [(r["reset_at"], r["first_measured_at"], r["last_measured_at"])
            for r in read_quota_history(router.config, window=SESSION)] == [
        (at(290), at(0), at(1)),
        (at(290, direction * 61), at(2), at(2)),
    ]


@pytest.mark.parametrize("omit_first", [False, True], ids=["still-present", "returns"])
@pytest.mark.parametrize("status", ["rejected", "allowed"])
@pytest.mark.parametrize("source", ["ingest", "transcript"])
def test_status_only_provider_window_is_present(router, omit_first, status, source):
    transcript = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "session" / "session.jsonl"

    def report(minute, limits):
        encoded = json.dumps({"timestamp": at(minute), "usage_report": {"rate_limits": {"limits": limits}}})
        if source == "ingest":
            router.usage_ingest("claude", encoded, now=at(minute))
        else:
            transcript.parent.mkdir(parents=True, exist_ok=True)
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(encoded + "\n")
            router.usage_show("claude", now=at(minute))

    weekly = {"kind": "weekly_all", "percent": 20, "resets_at": at(400)}
    report(0, [{"kind": "five_hour", "percent": 10, "resets_at": at(290)}, weekly])
    if omit_first:
        report(1, [weekly])
    report(2, [{"kind": "five_hour", "status": status}, {**weekly, "percent": 21}])
    expected = [(at(0), True, 10, None)]
    if omit_first:
        expected.append((at(1), False, None, None))
    if omit_first or status == "rejected":
        expected.append((at(2), True, None, status == "rejected"))
    rows = read_quota_history(router.config, agent="claude", window=SESSION)
    assert [(r["first_measured_at"], r["present"], r["used_pct"], r["rate_limited"]) for r in rows] == expected
    if not omit_first and status == "allowed":
        assert rows[0]["last_measured_at"] == at(0)


@pytest.mark.parametrize("rejection_first", [False, True])
@pytest.mark.parametrize("tier", [None, "opus"])
@pytest.mark.parametrize("source", ["ingest", "transcript"])
@pytest.mark.parametrize("kind,event_kind,window", [
    ("session", "five_hour", SESSION),
    ("weekly_all", "seven_day", WEEK),
])
def test_repeated_full_percentage_and_rejection_do_not_grow(router, rejection_first, kind, event_kind, window, tier, source):
    transcript = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "session" / "session.jsonl"

    def send(minute, payload):
        payload["timestamp"] = at(minute)
        if source == "ingest":
            router.usage_ingest("claude", json.dumps(payload), now=at(minute))
        else:
            transcript.parent.mkdir(parents=True, exist_ok=True)
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(payload) + "\n")
            router.usage_show("claude", now=at(minute))

    def check(minute):
        send(minute, {
            "usage_report": {"rate_limits": {"limits": [
                {"kind": kind, "percent": 100, "resets_at": at(290), **({"scope": tier} if tier else {})},
            ]}},
        })

    def rejection(minute):
        send(minute, {
            "type": "rate_limit_event",
            "rate_limit_info": {"status": "rejected", "rateLimitType": event_kind, "resetsAt": at(290),
                                **({"scope": tier} if tier else {})},
        })

    actions = (rejection, check) if rejection_first else (check, rejection)
    for minute in range(6):
        actions[minute % 2](minute)
    rows = read_quota_history(router.config, agent="claude", pool=tier or "shared", window=window)
    assert len(rows) == 2
    assert sorted(((r["used_pct"], r["rate_limited"]) for r in rows), key=lambda x: x[0] is None) == [
        (100, None), (None, True),
    ]
    assert [r["last_measured_at"] for r in rows] == [at(4), at(5)]
    assert read_quota_history(router.config, agent="claude", pool=tier or "shared", window=window, since=at(1)) == rows


def claude_status(router, minute, status, *, now=None, reset=at(290)):
    return router.usage_ingest("claude", json.dumps({
        "type": "rate_limit_event", "timestamp": at(minute),
        "rate_limit_info": {"status": status, "rateLimitType": "five_hour", "resetsAt": reset},
    }), now=at(minute if now is None else now))


def claude_check(router, minute, pct=100, reset=at(290)):
    router.usage_ingest("claude", json.dumps({"usage_report": {"rate_limits": {"limits": [
        {"kind": "session", "percent": pct, "resets_at": reset},
    ]}}}), now=at(minute))


def test_fractional_utilization_repeats_the_same_percentage(router):
    report = {"usage_report": {"rate_limits": {"limits": [
        {"kind": "five_hour", "percent": 29, "resets_at": at(240)},
    ]}}}
    event = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.29, "resetsAt": at(240),
    }}
    for minute in range(10):
        obj = event if minute % 2 else report
        router.usage_ingest("claude", json.dumps({"timestamp": at(minute), **obj}), now=at(minute))
    claude_check(router, 10, 29.000000000001, at(240))
    rows = read_quota_history(router.config, agent="claude", window=SESSION)
    assert [(r["used_pct"], r["first_measured_at"], r["last_measured_at"]) for r in rows] == [
        (29, at(0), at(9)), (29.000000000001, at(10), at(10)),
    ]


def test_fractional_utilization_noise_does_not_release_a_rejection(router):
    claude_check(router, 0, 29)
    claude_status(router, 1, "rejected")
    # A newly reported duration starts a row. The counter itself hasn't fallen.
    router.usage_ingest("claude", json.dumps({"rate_limit_info": {
        "rateLimitType": "five_hour", "utilization": 0.29, "resetsAt": at(290), "window_minutes": 300,
    }}), now=at(2))
    claude_status(router, 3, "rejected")
    claude_check(router, 4, 28.999999999999)
    claude_status(router, 5, "rejected")
    rows = read_quota_history(router.config, agent="claude", window=SESSION)
    assert [(r["first_measured_at"], r["last_measured_at"]) for r in rows if r["rate_limited"]] == [
        (at(1), at(3)), (at(5), at(5)),
    ]


@pytest.mark.parametrize("status", ["allowed", "rejected"])
def test_only_explicit_status_repeats_extend_a_status_row(router, status):
    claude_status(router, 0, status)
    claude_check(router, 1, 90)
    claude_check(router, 2, 95)
    claude_status(router, 3, status)
    claude_check(router, 4, 95)
    rows = read_quota_history(router.config, agent="claude", window=SESSION)
    assert [(r["used_pct"], r["rate_limited"], r["last_measured_at"]) for r in rows] == [
        (None, status == "rejected", at(3)), (90, None, at(1)), (95, None, at(4)),
    ]


def test_manual_status_does_not_suppress_a_provider_rejection(router):
    router.usage_set("claude", tier="opus-5h", rate_limited=True, tier_reset_at=at(290), now=at(0))
    for minute, reading in enumerate(({"percent": 100}, {"status": "rejected"}), start=1):
        router.usage_ingest("claude", json.dumps({"usage_report": {"rate_limits": {"limits": [
            {"kind": "session", "scope": "opus", "resets_at": at(290), **reading},
        ]}}}), now=at(minute))
    rows = read_quota_history(router.config, agent="claude", pool="opus", window=SESSION)
    assert [(r["source"], r["rate_limited"], r["last_measured_at"]) for r in rows] == [
        ("set", True, at(0)), ("ingest", None, at(1)), ("ingest", True, at(2)),
    ]


def test_rejection_after_a_new_window_is_recorded_again(router):
    claude_status(router, 0, "rejected")
    claude_check(router, 1, 5, at(400))
    claude_check(router, 2, 100, at(400))
    claude_status(router, 3, "rejected", reset=at(400))
    rows = read_quota_history(router.config, agent="claude", pool="shared", window=SESSION)
    assert [(r["used_pct"], r["rate_limited"], r["reset_at"]) for r in rows] == [
        (None, True, at(290)), (5, None, at(400)), (100, None, at(400)), (None, True, at(400)),
    ]


@pytest.mark.parametrize("release", ["lower", "reset", "allowed", "disappeared"])
def test_rejection_can_end_and_be_recorded_again(router, release):
    def check(minute, limits):
        router.usage_ingest("claude", json.dumps({"usage_report": {"rate_limits": {"limits": limits}}}), now=at(minute))

    session = {"kind": "session", "percent": 100, "resets_at": at(290)}
    check(0, [session])
    claude_status(router, 1, "rejected")
    if release == "lower":
        check(2, [{**session, "percent": 5}])
    elif release == "reset":
        check(2, [{**session, "resets_at": at(400)}])
    elif release == "allowed":
        claude_status(router, 2, "allowed")
    else:
        check(2, [{"kind": "weekly_all", "percent": 10}])
        check(3, [session])
    claude_status(router, 4, "rejected", reset=at(400) if release == "reset" else at(290))
    rows = read_quota_history(router.config, agent="claude", pool="shared", window=SESSION)
    assert [r["first_measured_at"] for r in rows if r["rate_limited"] is True] == [at(1), at(4)]


def test_repeated_allowances_with_full_percentage_checks(router):
    for minute in range(0, 6, 2):
        claude_check(router, minute)
        claude_status(router, minute + 1, "allowed")
    (row,) = read_quota_history(router.config, agent="claude", pool="shared", window=SESSION)
    assert (row["used_pct"], row["first_measured_at"], row["last_measured_at"]) == (100, at(0), at(4))


def test_status_with_new_reset_does_not_extend_previous_percentage(router):
    claude_check(router, 0)
    claude_status(router, 1, "rejected", reset=at(400))
    claude_check(router, 2, reset=at(400))
    rows = read_quota_history(router.config, agent="claude", pool="shared", window=SESSION)
    assert [(r["used_pct"], r["reset_at"], r["last_measured_at"]) for r in rows] == [
        (100, at(290), at(0)), (None, at(400), at(1)), (100, at(400), at(2)),
    ]


def test_explicit_status_transitions_with_full_percentage_checks(router):
    for minute, status in enumerate(("rejected", "allowed", "rejected", "allowed")):
        claude_check(router, 2 * minute)
        claude_status(router, 2 * minute + 1, status)
    rows = read_quota_history(router.config, agent="claude", pool="shared", window=SESSION)
    assert [(r["used_pct"], r["rate_limited"], r["first_measured_at"], r["last_measured_at"])
            for r in rows] == [
        (100, None, at(0), at(6)),
        (None, True, at(1), at(1)),
        (None, False, at(3), at(3)),
        (None, True, at(5), at(5)),
        (None, False, at(7), at(7)),
    ]


@pytest.mark.parametrize("status", ["allowed", "rejected"])
def test_older_event_after_partial_repeat_is_ignored_across_projects(router, tmp_path, monkeypatch, status):
    claude_check(router, 0)
    if status == "rejected":
        claude_status(router, 1, status)
        claude_check(router, 3)
    else:
        claude_status(router, 3, status)
    rows = read_quota_history(router.config, agent="claude", window=SESSION)
    assert rows[0]["last_measured_at"] == at(3 if status == "rejected" else 0)
    # Simulate a cache miss so the new project's live state accepts the delayed event.
    monkeypatch.setattr("agroute.usage._read_shared_probe_cache", lambda agent: {})
    project = tmp_path / "second-project"
    subprocess.run(["git", "init", "-q", project], check=True)
    other = Router(project=project)
    result = claude_status(other, 2, "allowed" if status == "rejected" else "rejected", now=4)
    assert result["usage"][SESSION]["observed_at"] == at(2)
    assert read_quota_history(other.config, agent="claude", window=SESSION) == rows


@pytest.mark.parametrize("reset", [None, at(290)], ids=["status-only", "same-reset"])
def test_manual_tier_throttle_and_release_remain_distinct(router, reset):
    for minute, limited in enumerate((True, False)):
        router.usage_set("claude", tier="opus-5h", rate_limited=limited, tier_reset_at=reset, now=at(minute))
    assert [(r["source"], r["rate_limited"], r["reset_at"])
            for r in read_quota_history(router.config, agent="claude", pool="opus", window=SESSION)] == [
        ("set", True, reset), ("set", False, reset),
    ]


def test_identical_ingest_set_ingest_preserve_manual_provenance(router):
    report = "5h: 10% used"
    router.usage_ingest("codex", report, now=at(0))
    router.usage_set("codex", session_used_pct=10, now=at(1))
    router.usage_ingest("codex", report, now=at(2))
    rows = read_quota_history(router.config)
    assert [r["source"] for r in rows] == ["ingest", "set", "ingest"]
    assert [r["first_measured_at"] for r in rows] == [at(0), at(1), at(2)]


def test_partial_report_leaves_the_unreported_window_alone(router):
    ingest(router, 0)
    router.usage_ingest("codex", '{"session_5h":{"used_pct":25}}', now=at(1))
    (weekly,) = read_quota_history(router.config, window=WEEK)
    assert weekly["present"] and weekly["last_measured_at"] == at(0)


def test_unpreset_free_and_unpriced_readings_keep_reported_and_used_plan(router):
    # Credit and preset selection do not control which provider readings survive.
    router.usage_ingest("codex", json.dumps({
        "rate_limits": {
            "plan_type": "Business_Preview",
            "tiers": {"beta-5h": {"used_pct": 13, "window_minutes": 295}},
        },
        "text": "private transcript",
    }), now=at(0))
    router.usage_ingest("codex", json.dumps({
        "rate_limits": {"plan_type": "another-unknown", "tiers": {"beta-5h": {"used_pct": 13}}},
    }), now=at(1))
    router.usage_ingest("codex", '{"rate_limits":{"plan_type":"free"}}', now=at(2))
    config_file = Path("agroute.toml")
    config_file.write_text('[agents.codex]\nplan = "plus"\n')
    fixed = Router(config_file)
    ingest(fixed, 3, plan="pro")

    rows = read_quota_history(router.config, pool="beta")
    assert len(rows) == 2
    assert [row["used_pct"] for row in rows] == [13, 13]
    assert [row["plan_reported"] for row in rows] == ["Business_Preview", "another-unknown"]
    assert all(row["plan_used"] is None for row in rows)
    all_rows = read_quota_history(router.config)
    assert (all_rows[2]["plan_reported"], all_rows[2]["plan_used"], all_rows[2]["present"]) == ("free", "free", None)
    assert {(r["plan_reported"], r["plan_used"]) for r in all_rows[3:]} == {("pro", "plus-20")}
    for forbidden in ("private transcript", str(Path.cwd())):
        assert forbidden not in json.dumps(all_rows)


def test_claude_pool_and_reported_plan_preserve_only_valid_labels(router):
    router.usage_ingest("claude", json.dumps({
        "planTier": "Research_Preview",
        "usage_report": {"rate_limits": {"limits": [
            {"kind": "Burst_Preview", "group": "session", "scope": "fable", "used_pct": 10},
            {"kind": "five_hour", "scope": "Beta_Pool", "used_pct": 20},
            {"kind": "five_hour", "scope": "account@example.invalid", "used_pct": 30},
        ]}},
    }), now=at(0))
    router.usage_ingest("claude", json.dumps({
        "planTier": "/private/account-name",
        "usage_report": {"rate_limits": {"limits": [
            {"kind": "invalid/window-name", "group": "session", "scope": "fable", "used_pct": 40},
        ]}},
    }), now=at(1))
    fable = read_quota_history(router.config, pool="fable", window=SESSION)
    assert [(row["plan_reported"], row["used_pct"]) for row in fable] == [("Research_Preview", 10), (None, 40)]
    assert [row["window_reported"] for row in fable] == ["Burst_Preview", None]
    all_rows = read_quota_history(router.config, agent="claude")
    assert {row["pool"] for row in all_rows} == {"fable", "Beta_Pool"}
    assert all(row["used_pct"] != 30 for row in all_rows)
    with sqlite3.connect(quota_history_path(router.config)) as db:
        stored = "\n".join(db.iterdump())
    assert "account@example.invalid" not in stored
    assert "/private/account-name" not in stored
    assert "invalid/window-name" not in stored


def test_claude_probe_keeps_the_name_reported_by_auth_status(router, monkeypatch, tmp_path):
    fake_claude = tmp_path / "claude"
    auth = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "planTier": "Preview_Pro"})
    report = json.dumps({"usage_report": {"rate_limits": {"limits": [{"kind": "five_hour", "used_pct": 23}]}}})
    fake_claude.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"print({auth!r} if sys.argv[1:3] == ['auth', 'status'] else {report!r})\n"
    )
    fake_claude.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    subprocess.run(
        [sys.executable, "-m", "agroute", "usage", "probe", "--agent", "claude", "--now", at(0)],
        capture_output=True, text=True, check=True, timeout=10,
    )
    (row,) = read_quota_history(router.config, agent="claude")
    assert (row["plan_reported"], row["plan_used"], row["source"]) == ("Preview_Pro", None, "probe")


def test_cli_probe_set_clear_and_status_line_keep_provenance(router, monkeypatch, tmp_path):
    fake_codex = tmp_path / "codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if json.loads(line).get('id') == 2:\n"
        f"        print({json.dumps(json.dumps({'id': 2, 'result': {'rateLimits': codex_report()}}))}, flush=True)\n"
        "        break\n"
    )
    fake_codex.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])

    def run(*args):
        result = subprocess.run([sys.executable, "-m", "agroute", "usage", *args], capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    run("probe", "--agent", "codex", "--now", at(0))
    run("set", "--agent", "codex", "--session-used-pct", "10", "--session-reset-at", at(290), "--now", at(1))
    run("clear", "--agent", "codex")
    run("ingest", "--agent", "agy", "--now", at(0), "--text",
        '{"quota":{"gemini-5h":{"remaining_fraction":0.8,"window_minutes":300}}}')
    assert [r["source"] for r in read_quota_history(router.config, agent="codex", window=SESSION)] == [
        "probe", "set", "clear",
    ]
    assert [r["source"] for r in read_quota_history(router.config, agent="codex", window=WEEK)] == ["probe", "clear"]
    (agy,) = read_quota_history(router.config, agent="agy")
    assert (agy["source"], agy["pool"], agy["window"], agy["window_minutes"], agy["used_pct"]) == (
        "status_line", "gemini", SESSION, 300, 20,
    )


def test_transcript_filtering_uses_each_login_and_rejects_future_readings(router, monkeypatch, tmp_path):
    default = Path.home() / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(default))
    ingest(router, 0)
    second = tmp_path / "login-two"
    monkeypatch.setenv("CODEX_HOME", str(second))
    session = second / "sessions" / "rollout.jsonl"
    session.parent.mkdir(parents=True)

    def transcript(minutes, pct):
        return json.dumps({
            "timestamp": at(minutes), "type": "event_msg",
            "payload": {"type": "token_count", "rate_limits": codex_report(pct)},
        }) + "\n"

    session.write_text(transcript(1, 21) + transcript(60, 90))
    for _ in range(2):
        router.usage_show("codex", now=at(2))
    login = hashlib.sha256(os.fsencode(second.resolve())).hexdigest()[:12]
    assert [r["used_pct"] for r in read_quota_history(router.config, login=None, window=SESSION)] == [10]
    (row,) = read_quota_history(router.config, login=login, window=SESSION)
    assert (row["used_pct"], row["source"], row["first_measured_at"], row["last_measured_at"]) == (
        21, "transcript", at(1), at(1),
    )
    router.usage_ingest("codex", transcript(90, 93), now=at(2))
    assert read_quota_history(router.config, login=login, window=SESSION) == [row]


def test_clock_rollback_hides_previous_future_rows_without_deleting_them(router):
    ingest(router, 0)
    ingest(router, 60)
    ingest(router, 61, pct=11)
    assert [r["last_measured_at"] for r in read_quota_history(router.config, window=SESSION, now=at(2))] == [at(0)]
    assert read_quota_history(router.config, window=SESSION, since=at(1), now=at(2)) == []
    assert [r["last_measured_at"] for r in read_quota_history(router.config, window=SESSION, now=at(62))] == [at(60), at(61)]


def test_history_uses_calibration_location_and_has_a_schema_version(router, tmp_path, monkeypatch):
    ingest(router, 0)
    spooled = Path(os.environ["AGROUTE_SPOOL_DIR"]) / "quota_history.sqlite3"
    assert quota_history_path(router.config) == spooled
    with sqlite3.connect(spooled) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)

    other_project = tmp_path / "second-project"
    other_project.mkdir()
    subprocess.run(["git", "init", "-q", other_project], check=True)
    other = Router(project=other_project)
    assert read_quota_history(other.config) == read_quota_history(router.config)

    explicit = Router(state_directory=tmp_path / "explicit")
    ingest(explicit, 1, pct=12)
    assert quota_history_path(explicit.config) == explicit.config.state_root / "quota_history.sqlite3"
    assert [r["used_pct"] for r in read_quota_history(explicit.config, window=SESSION)] == [12]

    monkeypatch.setenv("AGROUTE_DISABLE_SPOOL", "1")
    ingest(router, 2, pct=14)
    assert quota_history_path(router.config) == router.config.state_root / "quota_history.sqlite3"
    assert [r["used_pct"] for r in read_quota_history(router.config, window=SESSION)] == [14]
    monkeypatch.delenv("AGROUTE_DISABLE_SPOOL")
    assert [r["used_pct"] for r in read_quota_history(router.config, window=SESSION)] == [10]


def test_unknown_schema_version_leaves_database_intact(router):
    ingest(router, 0)
    path = quota_history_path(router.config)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 99")
    router.usage_set("codex", session_used_pct=12, now=at(1))
    assert read_quota_history(router.config) == []
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (99,)
        db.execute("PRAGMA user_version = 1")
    assert [r["used_pct"] for r in read_quota_history(router.config, window=SESSION)] == [10]


def test_missing_history_column_does_not_break_commands(router):
    ingest(router, 0)
    with sqlite3.connect(quota_history_path(router.config)) as db:
        db.execute("ALTER TABLE quota_readings RENAME COLUMN window_reported TO unusable_field")
    assert read_quota_history(router.config) == []
    observed = router.usage_set("codex", session_used_pct=15, now=at(1))
    assert observed["usage"][SESSION]["used_pct"] == 15


@pytest.mark.parametrize(("column", "bad_value"), [
    ("id", -1), ("last_measured_at", "bad"), ("first_measured_at", -1e300), ("reset_at", "bad"),
    ("used_pct", 101), ("window_minutes", -1), ("present", 2), ("rate_limited", "bad"), ("latest", 2),
    ("agent", b"codex"), ("login", "account@example.invalid"), ("pool", "/private/path"), ("window", "unknown"),
    ("plan_reported", b"bad"), ("plan_used", "/private/path"), ("source", "unknown"), ("window_reported", "/not/a/label"),
    ("plan_reported", b"\xff"),
])
@pytest.mark.parametrize("operation", ["read", "write"])
def test_bad_history_values_are_ignored_and_later_readings_survive(router, column, bad_value, operation):
    ingest(router, 0)
    with sqlite3.connect(quota_history_path(router.config)) as db:
        value_sql = "CAST(? AS TEXT)" if bad_value == b"\xff" else "?"
        db.execute(f"UPDATE quota_readings SET {column} = {value_sql} WHERE window = ?", (bad_value, SESSION))
    if operation == "read":
        assert [r["window"] for r in read_quota_history(router.config)] == [WEEK]
    ingest(router, 1, pct=15)
    assert [(r["window"], r["used_pct"]) for r in read_quota_history(router.config)] == [
        (WEEK, 20), (SESSION, 15),
    ]


def test_history_without_write_permission_keeps_usage_working(router):
    ingest(router, 0)
    path = quota_history_path(router.config)
    original_mode = path.stat().st_mode
    path.chmod(0o444)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("the test process can write read-only files")
        observed = router.usage_set("codex", session_used_pct=15, now=at(1))
        assert observed["usage"][SESSION]["used_pct"] == 15
        assert [r["used_pct"] for r in read_quota_history(router.config, window=SESSION)] == [10]
    finally:
        path.chmod(original_mode)
    ingest(router, 2, pct=16)
    assert [r["used_pct"] for r in read_quota_history(router.config, window=SESSION)] == [10, 16]


def test_explicit_sweep_cannot_displace_concurrent_history(router, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event, Timer

    from agroute import token_ledger

    ingest(router, 0)
    entered, release = Event(), Event()
    original = token_ledger.history_writer

    @contextmanager
    def delayed_scan(config):
        with original(config) as db:
            # Pause the first sweep inside its real SQLite write transaction.
            entered.set()
            assert release.wait(5)
            yield db

    monkeypatch.setattr(token_ledger, "history_writer", delayed_scan)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(ingest, router, 1, pct=12)
        try:
            assert entered.wait(5)
            # Allow the second update to contend for longer than SQLite's 10 ms wait.
            timer = Timer(0.3, release.set)
            timer.start()
            try:
                ingest(router, 1, pct=13)
            finally:
                timer.cancel()
                timer.join()
        finally:
            release.set()
        first.result()
    rows = read_quota_history(router.config, since=at(1), window=SESSION)
    assert sorted(row["used_pct"] for row in rows) == [12, 13]


def test_concurrent_processes_keep_both_complete_history_writes(router):
    ingest(router, 0)
    code = (
        "from agroute import Router\n"
        "import json, sys\n"
        "router = Router()\n"
        "print('ready', flush=True)\n"
        "input()\n"
        "p = int(sys.argv[1])\n"
        "router.usage_ingest('codex', json.dumps({'session_5h': {'used_pct': p},\n"
        "    'weekly_7d': {'used_pct': p + 20}}), now=sys.argv[2])\n"
    )
    writers = []
    try:
        # Start both ingests together. The repository usage lock orders the
        # state changes, and both batches must survive in the shared history.
        for pct in (12, 13):
            writers.append(subprocess.Popen(
                [sys.executable, "-c", code, str(pct), at(1)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        for writer in writers:
            assert writer.stdout.readline().strip() == "ready"
        for writer in writers:
            writer.stdin.write("\n")
            writer.stdin.flush()
        for writer in writers:
            _, err = writer.communicate(timeout=10)
            assert writer.returncode == 0, err
    finally:
        for writer in writers:
            if writer.poll() is None:
                writer.kill()
            writer.communicate()
    rows = read_quota_history(router.config, since=at(1))
    assert sorted((r["window"], r["used_pct"]) for r in rows) == [
        (SESSION, 12), (SESSION, 13), (WEEK, 32), (WEEK, 33),
    ]


@pytest.mark.parametrize("fault", ["locked", "damaged-value", "damaged-file"])
@pytest.mark.parametrize("operation", ["probe", "plan"])
def test_history_faults_do_not_block_probe_or_plan(router, monkeypatch, fault, operation):
    from contextlib import contextmanager
    from statistics import median

    from agroute import quota_history, usage
    from test_pre_plan_hook_and_meta import plan, setup_router

    if operation == "plan":
        router = setup_router(Path.cwd(), "print('{}')")
    path = quota_history_path(router.config)
    router.usage_ingest("codex", '{"session_5h":{"used_pct":10}}', now=at(0))

    connect = quota_history.connect_db
    timeouts = []
    errors = []

    @contextmanager
    def observed_connect(*args, **kwargs):
        with connect(*args, **kwargs) as db:
            # Check the documented 10 ms limit on the real SQLite connection.
            timeouts.append(db.execute("PRAGMA busy_timeout").fetchone()[0])
            try:
                yield db
            except sqlite3.Error as exc:
                errors.append(exc.sqlite_errorcode)
                raise

    monkeypatch.setattr(quota_history, "connect_db", observed_connect)
    original_record = usage.record_quota_history
    batches = []
    elapsed_writes = []

    def timed_record(config, reports, now):
        if not reports:
            return original_record(config, reports, now)
        batches.append((config, tuple(reports), now))
        start = time.monotonic()
        original_record(config, reports, now)
        elapsed_writes.append(time.monotonic() - start)

    monkeypatch.setattr(usage, "record_quota_history", timed_record)
    locker = None
    if fault == "locked":
        locker = subprocess.Popen(
            [sys.executable, "-c",
             "import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); "
             "db.execute('BEGIN EXCLUSIVE'); print('locked', flush=True); input()", str(path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
    elif fault == "damaged-value":
        with sqlite3.connect(path) as db:
            db.execute("UPDATE quota_readings SET last_measured_at = 'bad'")
    else:
        path.write_bytes(b"unrecognized database")

    try:
        if locker is not None:
            assert locker.stdout.readline().strip() == "locked"
        if operation == "probe":
            result = router.usage_probe("codex", now=at(1))
            assert result["probed"]["codex"]["probe"]["succeeded_at"] == at(1)
        else:
            assert plan(router)["route_id"]

        assert timeouts == [10]
        if fault == "damaged-value":
            # Recovery commits to disk. Its fsync time has no SQLite lock budget.
            assert not errors
            assert any(r["source"] == "probe" for r in read_quota_history(router.config, agent="codex"))
        else:
            # Failed writes leave the store unchanged. Replay the same batch
            # under the same fault so a single scheduling pause cannot decide it.
            (batch,) = batches
            for _ in range(2):
                timed_record(*batch)
            assert timeouts == [10] * 3
            expected = sqlite3.SQLITE_BUSY if locker is not None else sqlite3.SQLITE_NOTADB
            assert errors == [expected] * 3
            assert median(elapsed_writes) < 0.030, elapsed_writes
    finally:
        if locker is not None:
            try:
                locker.communicate("\n", timeout=5)
            except subprocess.TimeoutExpired:
                locker.kill()
                locker.communicate()
                raise


@pytest.mark.parametrize("fault", ["damaged", "directory", "fifo"])
def test_bad_history_store_does_not_break_usage(router, fault):
    path = quota_history_path(router.config)
    if fault == "damaged":
        path.write_bytes(b"unrecognized database")
    elif fault == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    router.usage_set("codex", session_used_pct=44, now=at(0))
    assert router.usage_show("codex", now=at(1))["agents"]["codex"]["session_5h"]["used_pct"] == 44
    assert read_quota_history(router.config) == []


def test_locked_history_skips_record_and_resumes_after_release(router):
    ingest(router, 0)
    path = quota_history_path(router.config)
    locker = subprocess.Popen(
        [sys.executable, "-c",
         "import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); "
         "db.execute('BEGIN IMMEDIATE'); print('locked', flush=True); input()", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert locker.stdout.readline().strip() == "locked"
        result = router.usage_set("codex", session_used_pct=12, now=at(1))
        assert result["usage"]["session_5h"]["used_pct"] == 12
    finally:
        locker.communicate("\n", timeout=5)
    assert [r["used_pct"] for r in read_quota_history(router.config, window=SESSION)] == [10]
    ingest(router, 2, pct=15)
    assert [r["used_pct"] for r in read_quota_history(router.config, window=SESSION)] == [10, 15]


def test_read_while_writing_keeps_sqlite_lock(router):
    from agroute.source_reads import connect_db

    ingest(router, 0)
    path = quota_history_path(router.config)
    with connect_db(path, isolation_level=None) as db:
        db.execute("BEGIN IMMEDIATE")
        assert len(read_quota_history(router.config)) == 2
        competing_writer = subprocess.run(
            [sys.executable, "-c",
             "import sqlite3, sys; db = sqlite3.connect(sys.argv[1], timeout=0); db.execute('BEGIN IMMEDIATE')", str(path)],
            capture_output=True, text=True, timeout=5,
        )
        assert competing_writer.returncode == 1
        assert "database is locked" in competing_writer.stderr


def test_manual_cooldown_is_an_account_level_fact(router):
    router.usage_set("codex", rate_limited=True, cooldown_until=at(300), now=at(0))
    router.usage_set("codex", rate_limited=False, now=at(1))
    rows = read_quota_history(router.config)
    assert [(row["source"], row["window"], row["rate_limited"], row["reset_at"]) for row in rows] == [
        ("set", None, True, at(300)), ("set", None, False, None),
    ]


def test_pre_plan_admission_controls_when_probe_readings_are_written(router, monkeypatch):
    from agroute import AgRouteError
    from test_pre_plan_hook_and_meta import plan, setup_router

    # The real admission hook is a local program. It must see no history file
    # from the pending probes, including when the hook refuses the plan.
    root = Path.cwd()
    script = "from pathlib import Path\nassert not Path('state/quota_history.sqlite3').exists()\n"
    rejected = setup_router(root, script + "raise SystemExit(1)")
    with pytest.raises(AgRouteError, match="refused admission"):
        plan(rejected)
    assert read_quota_history(rejected.config) == []
    admitted = setup_router(root, script + "print('{}')")
    assert plan(admitted)["route_id"]
    assert {row["source"] for row in read_quota_history(admitted.config)} == {"probe"}


def test_full_claude_transcript_reports_a_window_disappearing(router, tmp_path):
    project = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "session"
    project.mkdir(parents=True)
    transcript = project / "session.jsonl"

    def line(minutes, limits):
        return json.dumps({"timestamp": at(minutes), "usage_report": {"rate_limits": {"limits": limits}}}) + "\n"

    weekly = {"kind": "weekly", "used_pct": 20}
    both = line(0, [{"kind": "five_hour", "used_pct": 10}, weekly])
    transcript.write_text(both)
    router.usage_show("claude", now=at(1))
    transcript.write_text(both + line(2, [weekly]))
    router.usage_show("claude", now=at(3))
    rows = read_quota_history(router.config, agent="claude", window=SESSION)
    assert [(row["first_measured_at"], row["present"], row["source"]) for row in rows] == [
        (at(0), True, "transcript"), (at(2), False, "transcript"),
    ]


def test_codex_all_sources_do_not_grow_for_unchanged_limits(router, monkeypatch, tmp_path):
    from types import MethodType
    from agroute.adapters import CodexAdapter, get_adapter

    fake_codex = tmp_path / "codex"
    codex_home = Path(os.environ["CODEX_HOME"])
    session = codex_home / "sessions" / "2026" / "12" / "01" / "rollout.jsonl"
    session.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    codex_adapter = get_adapter("codex")
    monkeypatch.setattr(codex_adapter, "probe_usage", MethodType(CodexAdapter.probe_usage, codex_adapter))

    def write_probe_script(minute):
        rpc = {
            "id": 2,
            "result": {
                "rateLimits": {
                    "plan_type": "plus",
                    "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": at(290)},
                    "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": at(1000)},
                },
                "rateLimitsByLimitId": {
                    "codex": {
                        "plan_type": "plus",
                        "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": at(290)},
                        "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": at(1000)},
                    },
                    "codex_bengalfox": {
                        "normalModelSlug": "GPT-5.3-Spark",
                        "primary": {"usedPercent": 5, "windowDurationMins": 300, "resetsAt": at(290)},
                    },
                    "other_pool": {
                        "normalModelSlug": "GPT-5-3-Spark",
                        "primary": {"usedPercent": 7, "windowDurationMins": 300, "resetsAt": at(290)},
                    },
                },
            },
        }
        fake_codex.write_text(
            f"#!{sys.executable}\nimport json, sys\n"
            "for line in sys.stdin:\n"
            "    if json.loads(line).get('id') == 2:\n"
            f"        print({json.dumps(json.dumps(rpc))}, flush=True)\n"
            "        break\n"
        )
        fake_codex.chmod(0o700)

    def run_round(i):
        t_probe = at(i * 10)
        t_transcript = at(i * 10 + 1)
        t_text = at(i * 10 + 2)
        write_probe_script(i)
        router.usage_probe("codex", now=t_probe)
        with session.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "timestamp": t_transcript,
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "rate_limits": {
                            "primary": {"used_percent": 10, "window_minutes": 300, "reset_at": at(290, 20)},
                            "secondary": {"used_percent": 20, "window_minutes": 10080, "reset_at": at(1000, -15)},
                        }
                    },
                },
            }) + "\n")
        router.usage_show("codex", now=t_transcript)
        router.usage_ingest("codex", "5h: 10% used\n7d: 20% used", now=t_text)

    run_round(0)
    first_round_rows = read_quota_history(router.config, agent="codex")
    assert len(first_round_rows) == 4
    for round_idx in range(1, 10):
        run_round(round_idx)
    after_ten = read_quota_history(router.config, agent="codex")
    assert len(after_ten) == len(first_round_rows)
    shared_session = [r for r in after_ten if r["pool"] == "shared" and r["window"] == SESSION]
    assert len(shared_session) == 1
    assert (shared_session[0]["first_measured_at"], shared_session[0]["last_measured_at"]) == (at(0), at(92))

    # Older and future reports cannot change either series behind the same routing key.
    for minute, pct, other in ((89, 99, 99), (94, 5, 7), (105, 99, 99)):
        by_id = {
            "codex_bengalfox": {"normalModelSlug": "GPT-5.3-Spark", "primary": {"usedPercent": pct}},
            "other_pool": {"normalModelSlug": "GPT-5-3-Spark", "primary": {"usedPercent": other}},
        }
        report = {"timestamp": at(minute), "result": {"rateLimitsByLimitId": by_id}}
        router.usage_ingest("codex", json.dumps(report), now=at(100))
    rows = read_quota_history(router.config, agent="codex", now=at(110))
    assert [(r["pool"], r["used_pct"], r["source"], r["last_measured_at"]) for r in rows if r["pool"] != "shared"] == [
        ("GPT-5.3-Spark", 5, "probe", at(94)), ("GPT-5-3-Spark", 7, "probe", at(94)),
    ]


def test_claude_all_sources_do_not_grow_and_allowed_never_moves_pct_time(router, monkeypatch, tmp_path):
    from types import MethodType
    from agroute.adapters import ClaudeAdapter, get_adapter

    fake_claude = tmp_path / "claude"
    transcript = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "session" / "session.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    claude_adapter = get_adapter("claude")
    monkeypatch.setattr(claude_adapter, "probe_plan_tier", MethodType(ClaudeAdapter.probe_plan_tier, claude_adapter))
    monkeypatch.setattr(claude_adapter, "probe_usage", MethodType(ClaudeAdapter.probe_usage, claude_adapter))

    auth = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "planTier": "max_20x", "subscriptionType": "max"})
    report = json.dumps({"usage_report": {"rate_limits": {"limits": [
        {"kind": "five_hour", "used_pct": 10, "resets_at": at(290)},
        {"kind": "weekly_all", "used_pct": 20, "resets_at": at(1000)},
    ]}}})
    fake_claude.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"print({auth!r} if sys.argv[1:3] == ['auth', 'status'] else {report!r})\n"
    )
    fake_claude.chmod(0o700)

    session_words = ("session", "five_hour", "5h", "session_5h")
    weekly_words = ("weekly", "seven_day", "weekly_all", "7d")

    def run_round(i):
        t_probe = at(i * 10)
        t_transcript = at(i * 10 + 1)
        t_ingest = at(i * 10 + 2)
        router.usage_probe("claude", now=t_probe)
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "timestamp": t_transcript,
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "allowed",
                    "rateLimitType": session_words[i % len(session_words)],
                    "resetsAt": at(290, 15),
                },
            }) + "\n")
        router.usage_show("claude", now=t_transcript)
        router.usage_ingest("claude", json.dumps({
            "timestamp": t_ingest,
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "rateLimitType": weekly_words[i % len(weekly_words)],
            },
        }), now=t_ingest)

    run_round(0)
    first_round_rows = read_quota_history(router.config, agent="claude")
    assert len(first_round_rows) == 2
    for round_idx in range(1, 10):
        run_round(round_idx)
    after_ten = read_quota_history(router.config, agent="claude")
    assert len(after_ten) == len(first_round_rows)
    (sess,) = [r for r in after_ten if r["window"] == SESSION]
    # Last probe with a percentage was at round 9 (at(90)); allowed events at t+1 never move it.
    assert (sess["first_measured_at"], sess["last_measured_at"], sess["used_pct"]) == (at(0), at(90), 10)


def test_agy_remaining_fraction_history_precedes_live_rounding(router):
    for minute in range(8):
        fraction = 0.812345 if minute < 6 else 0.81234499999999
        bucket = {"remaining_fraction": fraction, "reset_time": at(290)}
        if minute % 2:
            payload = {"quota": {"gemini-5h": bucket}}
        else:
            group = {"name": "Gemini Models", "buckets": [dict(bucket, id="gemini-5h", window="5h")]}
            payload = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [group]}}}
        live = router.usage_ingest("agy", json.dumps(payload), now=at(minute))["usage"]
        assert live["tiers"]["gemini-5h"]["used_pct"] == (18.7655 if minute % 2 else 18.77)

    rows = read_quota_history(router.config, agent="agy")
    assert [(r["used_pct"], r["first_measured_at"], r["last_measured_at"]) for r in rows] == [
        (18.7655, at(0), at(5)), (18.765500000001, at(6), at(7)),
    ]


def test_agy_small_counter_matches_equivalent_remaining_percentages(router):
    reports = [
        {"quota": {"gemini-5h": {field: value, "reset_time": at(290)}}}
        for field, value in (("used_pct", 0.0000009), ("remaining_fraction", 0.999999991),
                             ("remaining_pct", 99.9999991), ("remaining_percent", 99.9999991))
    ]
    for minute, report in enumerate(reports):
        router.usage_ingest("agy", json.dumps(report), now=at(minute))
    router.usage_ingest("agy", f"gemini 5h Limit Remaining 99.9999991% {at(290)}", now=at(4))
    router.usage_ingest("agy", f"gemini-5h: 99.9999991% remaining (resets at {at(290)})", now=at(5))
    rows = read_quota_history(router.config, agent="agy")
    assert [(r["used_pct"], r["last_measured_at"]) for r in rows] == [(0.0000009, at(5))]


def test_agy_all_sources_do_not_grow_for_unchanged_limits(router, monkeypatch, tmp_path):
    from types import MethodType
    from agroute.adapters import AgyAdapter, get_adapter

    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\nimport json, subprocess, sys\nargs = sys.argv[1:]\n"
        "if '-p' in args and '/usage' in args:\n"
        "    print(json.dumps({'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'groups': [{'name': 'Gemini Models', 'buckets': ["
        "{'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.8, 'reset_time': " + repr(at(290)) + "},"
        "{'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': 0.9, 'reset_time': " + repr(at(1000)) + "}"
        "]}]}}}))\n"
        "if '--settings' in args:\n"
        "    cmd = json.loads(args[args.index('--settings') + 1])['statusLine']['command']\n"
        "    subprocess.run(cmd, shell=True, input=json.dumps({'plan_tier': 'Google AI Ultra'}), text=True)\n"
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    agy_adapter = get_adapter("agy")
    monkeypatch.setattr(agy_adapter, "probe_plan_tier", MethodType(AgyAdapter.probe_plan_tier, agy_adapter))
    monkeypatch.setattr(agy_adapter, "probe_usage", MethodType(AgyAdapter.probe_usage, agy_adapter))

    def run_round(i):
        t_probe = at(i * 10)
        t_status = at(i * 10 + 1)
        router.usage_probe("agy", now=t_probe)
        status_payload = {
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.8, "reset_time": at(290)},
                "gemini-weekly": {"remaining_fraction": 0.9, "reset_time": at(1000)},
            }
        }
        if i % 2 == 1:
            status_payload["plan_tier"] = "ultra"
        router.usage_ingest("agy", json.dumps(status_payload), now=t_status)

    run_round(0)
    first_round_rows = read_quota_history(router.config, agent="agy")
    assert len(first_round_rows) == 2
    for round_idx in range(1, 10):
        run_round(round_idx)
    after_ten = read_quota_history(router.config, agent="agy")
    assert len(after_ten) == len(first_round_rows)
    assert all(r["plan_reported"] == "Google AI Ultra" and r["plan_used"] == "ultra-200" for r in after_ten)


def test_last_stated_comparison_plan_aliases_and_status_only_invariants(router):
    # Codex: probe states plan & window_minutes; pct changes in planless transcript; next probe with same plan coalesces.
    ingest(router, 0, plan="plus", pct=10, duration=300, reset=at(290), weekly=False)
    router.usage_ingest("codex", json.dumps({
        "rate_limits": {"primary": {"used_percent": 15, "reset_at": at(290)}}
    }), now=at(1))
    ingest(router, 2, plan="chatgpt-plus", pct=15, duration=300, reset=at(290), weekly=False)
    ingest(router, 3, plan="pro", pct=15, duration=300, reset=at(290), weekly=False)
    codex_rows = read_quota_history(router.config, agent="codex", window=SESSION)
    assert [(r["used_pct"], r["plan_reported"], r["first_measured_at"], r["last_measured_at"]) for r in codex_rows] == [
        (10, "plus", at(0), at(0)),
        (15, None, at(1), at(2)),
        (15, "pro", at(3), at(3)),
    ]

    # Claude: rejection kept once, never copies old pct, and reset shift without pct never claims old pct.
    router.usage_ingest("claude", json.dumps({
        "usage_report": {"rate_limits": {"limits": [{"kind": "five_hour", "used_pct": 10, "resets_at": at(290)}]}}
    }), now=at(0))
    router.usage_ingest("claude", json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "allowed", "rateLimitType": "session", "resetsAt": at(290)},
    }), now=at(1))
    router.usage_ingest("claude", json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour", "resetsAt": at(300)},
    }), now=at(2))
    router.usage_ingest("claude", json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": at(300)},
    }), now=at(3))
    router.usage_ingest("claude", json.dumps({
        "type": "rate_limit_event",
        "rate_limit_info": {"status": "rejected", "rateLimitType": "session", "resetsAt": at(300)},
    }), now=at(4))
    claude_rows = read_quota_history(router.config, agent="claude", window=SESSION)
    assert [(r["used_pct"], r["rate_limited"], r["reset_at"], r["first_measured_at"], r["last_measured_at"])
            for r in claude_rows] == [
        (10, None, at(290), at(0), at(0)),
        (None, False, at(300), at(2), at(2)),
        (None, True, at(300), at(3), at(4)),
    ]


def test_old_evidence_and_refused_old_plan_report_are_not_recorded(router, tmp_path):
    ingest(router, 10, plan="plus", pct=10, weekly=False)
    # Older windowless free report refused by live state must not create a history row.
    router.usage_ingest("codex", json.dumps({
        "timestamp": at(0),
        "rate_limits": {"plan_type": "free"},
    }), now=at(11))
    # Older report from another repo sharing the spool must not be recorded or move latest=1 backward.
    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    subprocess.run(["git", "init", "-q", other_repo], check=True)
    other = Router(project=other_repo)
    other.usage_ingest("codex", json.dumps({
        "timestamp": at(0),
        "rate_limits": {"plan_type": "free", "primary": {"used_percent": 99, "reset_at": at(290)}},
    }), now=at(12))
    other.usage_set("codex", session_used_pct=88, now=at(5))
    assert router.usage_show("codex", now=at(12))["agents"]["codex"]["detected_plan"] == "plus-20"
    rows = read_quota_history(router.config, agent="codex")
    assert [(r["window"], r["plan_reported"], r["used_pct"], r["first_measured_at"]) for r in rows] == [
        (SESSION, "plus", 10, at(10)),
    ]
    with sqlite3.connect(quota_history_path(router.config)) as db:
        latest_rows = db.execute("SELECT id, first_measured_at, latest FROM quota_readings").fetchall()
    assert len(latest_rows) == 1
    assert latest_rows[0][2] == 1


def test_labels_allow_provider_names_and_refused_name_keeps_others_complete(router):
    from agroute.quota_history import quota_history_label

    for valid in ("GPT-5.3-Spark", "Google AI Ultra", "Pro+", "a", "x" * 64):
        assert quota_history_label(valid) == valid
    for invalid in ("", "   ", " leading", "trailing ", ".", "..", "x" * 65, "user@example.com", "/tmp/path", "a\\b", "a\nb"):
        assert quota_history_label(invalid) is None

    # Codex rateLimitsByLimitId with dotted normalModelSlug stays valid across reloads.
    router.usage_ingest("codex", json.dumps({
        "id": 2,
        "result": {
            "rateLimits": {"plan_type": "plus", "primary": {"usedPercent": 10, "windowDurationMins": 300}},
            "rateLimitsByLimitId": {
                "codex": {"plan_type": "plus", "primary": {"usedPercent": 10, "windowDurationMins": 300}},
                "codex_bengalfox": {"normalModelSlug": "GPT-5.3-Spark", "primary": {"usedPercent": 15, "windowDurationMins": 300}},
            },
        },
    }), now=at(0))
    assert router.usage_show("codex", now=at(1))["agents"]["codex"]["tiers"]["gpt-5-3-spark-5h"]["used_pct"] == 15
    assert [r["used_pct"] for r in read_quota_history(router.config, agent="codex", pool="GPT-5.3-Spark")] == [15]

    # A refused pool name in a complete Claude report must not keep omitted windows from closing.
    router.usage_ingest("claude", json.dumps({
        "usage_report": {"rate_limits": {"limits": [
            {"kind": "five_hour", "used_pct": 10},
            {"kind": "weekly_all", "used_pct": 20},
            {"kind": "five_hour", "scope": "fable", "used_pct": 5},
        ]}},
    }), now=at(0))
    router.usage_ingest("claude", json.dumps({
        "usage_report": {"rate_limits": {"limits": [
            {"kind": "five_hour", "used_pct": 11},
            {"kind": "weekly_all", "used_pct": 21},
            {"kind": "five_hour", "scope": "account@example.invalid", "used_pct": 30},
        ]}},
    }), now=at(1))
    fable = read_quota_history(router.config, agent="claude", pool="fable", window=SESSION)
    assert [(r["first_measured_at"], r["present"], r["used_pct"]) for r in fable] == [
        (at(0), True, 5), (at(1), False, None),
    ]
    assert all(r["pool"] != "account@example.invalid" for r in read_quota_history(router.config, agent="claude"))


def test_pre_plan_hook_usage_read_and_locked_read_do_not_write_history(router, monkeypatch):
    from agroute import AgRouteError, usage
    from test_pre_plan_hook_and_meta import NOW, plan, setup_router

    codex_home = Path(os.environ["CODEX_HOME"])
    session = codex_home / "sessions" / "2026" / "12" / "15" / "rollout.jsonl"
    session.parent.mkdir(parents=True, exist_ok=True)
    session.write_text(json.dumps({
        "timestamp": NOW,
        "type": "event_msg",
        "payload": {"type": "token_count", "rate_limits": codex_report(33, reset="2026-12-15T17:00:00Z")},
    }) + "\n")

    root = Path.cwd()
    hook_code = (
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "p = json.load(sys.stdin)\n"
        "subprocess.run([sys.executable, '-m', 'agroute', 'usage', 'show', '--agent', 'codex', "
        "'--config', str(Path(p['capture_root'], 'agroute.toml')), '--state-dir', p['state_root'], "
        f"'--now', {NOW!r}, '--json'], check=True)\n"
        "assert not Path(p['state_root'], 'quota_history.sqlite3').exists()\n"
        "raise SystemExit(1)\n"
    )
    rejected = setup_router(root, hook_code)
    with pytest.raises(AgRouteError, match="refused admission"):
        plan(rejected)
    assert read_quota_history(rejected.config) == []

    # Also verify _read_store_locked directly with AGROUTE_IN_PRE_PLAN=1.
    monkeypatch.setenv("AGROUTE_IN_PRE_PLAN", "1")
    with usage._usage_locked(rejected.config):
        usage._read_store_locked(rejected.config, now_dt=datetime.fromisoformat(NOW.replace("Z", "+00:00")))
    assert read_quota_history(rejected.config) == []

    monkeypatch.delenv("AGROUTE_IN_PRE_PLAN")
    rejected.usage_show("codex", now=NOW)
    assert [r["used_pct"] for r in read_quota_history(rejected.config, agent="codex", window=SESSION)] == [33]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_bare_tier_without_duration_repeats_known_series_across_projects(router, tmp_path, monkeypatch, agent):
    def report(target, minute, pct, **extra):
        limits = {"tiers": {"beta": {"used_pct": pct, **extra}}}
        target.usage_ingest(agent, json.dumps({"rate_limits": limits}), now=at(minute))

    report(router, 0, 20, window_minutes=300)
    # The only evidence of the window length in this project is in shared history.
    monkeypatch.setattr("agroute.usage._read_shared_probe_cache", lambda agent: {})
    project = tmp_path / "other-project"
    subprocess.run(["git", "init", "-q", project], check=True)
    other = Router(project=project)
    report(other, 1, 20)
    report(other, 2, 21)
    report(router, 3, 21, window_minutes=300)
    rows = read_quota_history(router.config, agent=agent, pool="beta")
    assert [(r["window"], r["used_pct"], r["first_measured_at"], r["last_measured_at"]) for r in rows] == [
        (SESSION, 20, at(0), at(1)), (SESSION, 21, at(2), at(3)),
    ]


def test_native_codex_account_status_keeps_its_own_clock_and_no_percentage(router):
    for minute, limited in [(0, True), (2, True), (4, False), (6, False)]:
        status = {"timestamp": at(minute), "rate_limited": limited}
        if limited:
            status["cooldown_until"] = at(290)
        counter = {"timestamp": at(minute + 1), "session_5h": {"used_pct": 20}}
        result = router.usage_ingest("codex", json.dumps(status) + "\n" + json.dumps(counter), now=at(minute + 2))
        assert result["usage"]["availability"]["observed_at"] == at(minute)
    rows = read_quota_history(router.config, agent="codex")
    assert [(r["pool"], r["window"], r["rate_limited"], r["reset_at"], r["used_pct"],
             r["first_measured_at"], r["last_measured_at"], r["source"]) for r in rows] == [
        (None, None, True, at(290), None, at(0), at(2), "ingest"),
        ("shared", SESSION, None, None, 20, at(1), at(7), "ingest"),
        (None, None, False, None, None, at(4), at(6), "ingest"),
    ]


def test_complete_codex_rpc_records_pool_disappearance_and_return(router):
    shared = {"primary": {"usedPercent": 10, "windowDurationMins": 300}}
    spark = {"normalModelSlug": "GPT-5.3-Spark", "primary": {"usedPercent": 15, "windowDurationMins": 300}}
    both = {"codex": shared, "codex_bengalfox": spark}

    def report(minute, by_id):
        result = {"rateLimits": shared}
        if by_id is not None:
            result["rateLimitsByLimitId"] = by_id
        router.usage_ingest("codex", json.dumps({"id": 2, "result": result}), now=at(minute))

    report(0, both)
    report(1, None)
    report(2, {})
    report(3, {"codex": shared, "codex_bengalfox": "invalid"})
    report(4, {"codex": shared, "codex_bengalfox": {"primary": {}}})
    report(5, {"codex": shared})
    report(6, {"codex": shared})
    report(7, both)
    rows = read_quota_history(router.config, agent="codex", pool="GPT-5.3-Spark")
    assert [(r["window"], r["present"], r["used_pct"], r["first_measured_at"], r["last_measured_at"])
            for r in rows] == [
        (SESSION, True, 15, at(0), at(0)),
        (SESSION, False, None, at(5), at(5)),
        (SESSION, True, 15, at(7), at(7)),
    ]


def test_codex_account_status_ignores_sparse_stale_and_future_checks(router):
    def report(observed, allowed, now):
        result = {"rateLimits": {"primary": {"usedPercent": 16}}, "ordinaryUsageAllowed": allowed}
        router.usage_ingest("codex", json.dumps({"timestamp": at(observed), "result": result}), now=at(now))

    report(1, False, 2)
    report(3, None, 4)
    report(0, True, 4)
    report(5, True, 5)
    router.usage_ingest("codex", json.dumps({"timestamp": at(9), "rate_limited": True}), now=at(6))
    rows = read_quota_history(router.config, agent="codex", now=at(10))
    assert [(r["rate_limited"], r["first_measured_at"], r["last_measured_at"]) for r in rows if r["pool"] is None] == [
        (True, at(1), at(1)), (False, at(5), at(5)),
    ]
    assert [(r["used_pct"], r["last_measured_at"]) for r in rows if r["window"] == SESSION] == [(16, at(5))]


@pytest.mark.parametrize("by_id", [False, True])
def test_codex_weekly_primary_retires_only_the_session(router, by_id):
    ingest(router, 0)
    limits = {"primary": {"usedPercent": 2, "windowDurationMins": 10080}, "secondary": None}
    result = {"ordinaryUsageAllowed": True, "rateLimits": limits}
    if by_id:
        result["rateLimitsByLimitId"] = {"codex": limits}
    for minute in (1, 2):
        router.usage_ingest("codex", json.dumps({"timestamp": at(minute), "result": result}), now=at(minute))
    rows = read_quota_history(router.config, agent="codex", pool="shared")
    assert [(r["window"], r["present"], r["last_measured_at"]) for r in rows if r["first_measured_at"] != at(0)] == [
        (WEEK, True, at(2)), (SESSION, False, at(1)),
    ]
    assert router.usage_show("codex", now=at(2))["agents"]["codex"][SESSION]["used_pct"] is None


@pytest.mark.parametrize("extra", [
    {"used_percent": 4}, {"used_pct": None}, {"window_minutes": 1440},
])
def test_codex_mixed_weekly_primary_cannot_remove_a_session(router, extra):
    ingest(router, 0)
    limits = {"primary": {"usedPercent": 2, "windowDurationMins": 10080, **extra}, "secondary": None}
    result = {"ordinaryUsageAllowed": True, "rateLimits": limits, "rateLimitsByLimitId": {"codex": limits}}
    router.usage_ingest("codex", json.dumps({"result": result}), now=at(1))
    rows = read_quota_history(router.config, agent="codex", pool="shared", window=SESSION)
    assert [(r["present"], r["last_measured_at"]) for r in rows] == [(True, at(0))]


def test_stale_weekly_primary_cannot_remove_a_session_after_a_lost_write(router):
    from agroute.source_reads import connect_db

    ingest(router, 0)
    with connect_db(quota_history_path(router.config), isolation_level=None) as db:
        db.execute("BEGIN IMMEDIATE")
        router.usage_set("codex", session_used_pct=100, now=at(2))
    limits = {"primary": {"usedPercent": 2, "windowDurationMins": 10080}, "secondary": None}
    result = {"ordinaryUsageAllowed": True, "rateLimits": limits}
    router.usage_ingest("codex", json.dumps({"timestamp": at(1), "result": result}), now=at(2))
    assert router.usage_show("codex", now=at(2))["agents"]["codex"][SESSION]["used_pct"] == 100
    rows = read_quota_history(router.config, agent="codex", pool="shared", window=SESSION)
    assert [(r["present"], r["used_pct"]) for r in rows] == [(True, 10)]


def test_codex_explicit_null_shared_slots_still_remove_windows_on_free_plan(router):
    ingest(router, 0)
    limits = {"plan_type": "free", "primary": None, "secondary": None}
    router.usage_ingest("codex", json.dumps({"rate_limits": limits}), now=at(1))
    rows = read_quota_history(router.config, agent="codex", pool="shared")
    assert {(r["window"], r["present"], r["plan_reported"]) for r in rows if r["first_measured_at"] == at(1)} == {
        (SESSION, False, "free"), (WEEK, False, "free"),
    }


@pytest.mark.parametrize("slot,pct", [("primary", 10), ("secondary", 20)])
def test_partial_codex_slots_leave_unstated_window_alone(router, slot, pct):
    ingest(router, 0)
    partial = json.dumps({"rate_limits": {slot: {"used_percent": pct}}})
    for minute in (1, 3, 5):
        router.usage_ingest("codex", partial, now=at(minute))
        ingest(router, minute + 1)
    rows = read_quota_history(router.config, agent="codex")
    assert [(r["window"], r["used_pct"], r["last_measured_at"]) for r in rows] == [
        (SESSION, 10, at(6)), (WEEK, 20, at(6)),
    ]


def codex_pool_report(router, minute, pools):
    by_id = {"codex": {"primary": {"usedPercent": 10}}, **pools}
    rpc = {"result": {"rateLimitsByLimitId": by_id}}
    router.usage_ingest("codex", json.dumps(rpc), now=at(minute))
    return router.usage_show("codex", now=at(minute))["agents"]["codex"]["tiers"]


@pytest.mark.parametrize("identical", [False, True])
@pytest.mark.parametrize("use_id", [False, True])
def test_codex_pool_history_precedes_routing_normalization(router, identical, use_id):
    pools = {}
    expected = {("shared", SESSION): 10}
    for i, label in enumerate(("Model.A", "Model-A", "Model+A")):
        delta = 0 if identical else i
        pools[label if use_id else f"tier_{i}"] = {
            **({} if use_id else {"normalModelSlug": label}),
            "primary": {"usedPercent": 20 + delta},
            "secondary": {"usedPercent": 40 + delta},
        }
        expected[label, SESSION] = 20 + delta
        expected[label, WEEK] = 40 + delta

    codex_pool_report(router, 0, pools)
    tiers = codex_pool_report(router, 1, pools)
    assert {k: v["used_pct"] for k, v in tiers.items()} == {
        "model-a-5h": expected["Model+A", SESSION],
        "model-a-weekly": expected["Model+A", WEEK],
        "model-a": expected["Model+A", WEEK],
    }
    rows = read_quota_history(router.config, agent="codex")
    assert len(rows) == len(expected)
    assert {(r["pool"], r["window"]): r["used_pct"] for r in rows} == expected
    assert all(r["last_measured_at"] == at(1) for r in rows)


@pytest.mark.parametrize("length", [57, 58, 61, 62, 64])
def test_codex_pool_history_allows_full_label_before_routing_suffix(router, length):
    label = "X" * length
    tiers = codex_pool_report(router, 0, {
        "tier": {"normalModelSlug": label, "primary": {"usedPercent": 20}, "secondary": {"usedPercent": 40}},
    })
    assert set(tiers) == {label.lower() + s for s in ("", "-5h", "-weekly") if length + len(s) <= 64}
    rows = read_quota_history(router.config, agent="codex", pool=label)
    assert [(r["window"], r["used_pct"]) for r in rows] == [(SESSION, 20), (WEEK, 40)]


def test_codex_pool_history_discards_invalid_original_labels(router):
    codex_pool_report(router, 0, {
        f"tier_{i}": {"normalModelSlug": label, "primary": {"usedPercent": 50}}
        for i, label in enumerate(("x" * 65, "owner@example.invalid", "/private/path"))
    })
    rows = read_quota_history(router.config, agent="codex")
    assert [(r["pool"], r["used_pct"]) for r in rows] == [("shared", 10)]


@pytest.mark.parametrize("missing", ["primary", "secondary"])
def test_codex_rpc_coverage_distinguishes_pools_from_slots(router, missing):
    full = {"primary": {"usedPercent": 10}, "secondary": {"usedPercent": 20}}
    sparse = {slot: value for slot, value in full.items() if slot != missing}
    for minute in range(7):
        limits = sparse if minute % 2 else full
        codex_pool_report(router, minute, {"codex": limits, "Spark": limits})
    rows = read_quota_history(router.config, agent="codex")
    assert len(rows) == 4
    assert {(r["pool"], r["window"], r["used_pct"], r["last_measured_at"]) for r in rows} == {
        (pool, window, pct, at(6)) for pool in ("shared", "Spark") for window, pct in ((SESSION, 10), (WEEK, 20))
    }
    codex_pool_report(router, 7, {"codex": sparse, "Spark": {**sparse, missing: None}})
    codex_pool_report(router, 8, {"codex": sparse})
    rows = read_quota_history(router.config, agent="codex")
    removed = SESSION if missing == "primary" else WEEK
    assert [(r["pool"], r["window"], r["first_measured_at"]) for r in rows if not r["present"]] == [
        ("Spark", removed, at(7)), ("Spark", WEEK if removed == SESSION else SESSION, at(8)),
    ]


@pytest.mark.parametrize("source", ["report", "event", "groups", "table", "status", "text"])
def test_provider_history_precedes_routing_normalization(router, source):
    labels = ["Model.A", "Model-A", "Model+A", "X" * 64]
    if source in ("groups", "table"):
        labels = ["Alpha.A", "Alpha-A", "Alpha+A", "X" * 64]
    if source in ("status", "text"):
        labels.append(labels[1].lower())
    expected = {name: pct for pct, name in enumerate(labels, 10)}
    agent = "agy" if source in ("groups", "table", "status") else "claude"
    for minute in range(2):
        entries = list(expected.items())
        if minute:
            entries.reverse()
        if source == "report":
            payload = {"usage_report": {"rate_limits": {"limits": [
                {"kind": "five_hour", "scope": label, "used_pct": pct} for label, pct in entries
            ]}}}
        elif source == "event":
            payload = [{"rate_limit_info": {"rate_limit_type": "five_hour", "scope": label, "used_pct": pct}}
                       for label, pct in entries]
        elif source == "groups":
            payload = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
                {"name": label, "buckets": [{"window": "5h", "used_pct": pct}]} for label, pct in entries
            ]}}}
        elif source == "table":
            payload = {"status": "SUCCESS", "response": "\n".join(
                f"{label} 5h Limit Used {pct}% {at(290)}" for label, pct in entries
            )}
        elif source == "status":
            payload = {"quota": {f"{label}-5h": {"used_pct": pct} for label, pct in entries}}
        else:
            payload = "\n".join(f"Current week ({label}): {pct}% used" for label, pct in entries)
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        router.usage_ingest(agent, raw, now=at(minute))
    rows = read_quota_history(router.config, agent=agent)
    assert len(rows) == len(expected)
    assert {r["pool"]: r["used_pct"] for r in rows} == expected
    assert all(r["window"] == (WEEK if source == "text" else SESSION) and r["last_measured_at"] == at(1)
               for r in rows)
    tiers = router.usage_show(agent, now=at(2))["agents"][agent]["tiers"]
    assert all(len(key) <= 64 for key in tiers)


def test_scoped_claude_transcript_does_not_replay_after_probe(router, monkeypatch):
    from agroute.adapters import get_adapter
    from agroute.usage import parse_native_usage

    transcript = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "session" / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    event = {"rate_limit_info": {"rateLimitType": "five_hour", "scope": "Model.A", "status": "rejected"}}
    transcript.write_text(json.dumps(event) + "\n")
    os.utime(transcript, (START.timestamp(),) * 2)
    report = {"usage_report": {"rate_limits": {"limits": [
        {"kind": "five_hour", "scope": "Model.A", "used_pct": 10, "status": "allowed"},
        {"kind": "five_hour", "scope": "Model-A", "used_pct": 20, "status": "allowed"},
    ]}}}
    monkeypatch.setattr(get_adapter("claude"), "probe_usage",
                        lambda cwd: parse_native_usage("claude", json.dumps(report)))
    router.usage_probe("claude", now=at(1))
    before = read_quota_history(router.config, agent="claude")
    assert {r["pool"] for r in before if r["source"] == "probe"} == {"Model.A", "Model-A"}
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "assistant"}) + "\n")
    os.utime(transcript, (START.timestamp() + 120,) * 2)
    live = router.usage_show("claude", now=at(2))["agents"]["claude"]
    assert live["tiers"]["model-a-5h"]["status"] == "allowed"
    assert read_quota_history(router.config, agent="claude") == before


def test_codex_paired_nulls_only_cover_their_pool_in_partial_map(router):
    full = {"primary": {"usedPercent": 10}, "secondary": {"usedPercent": 20}}
    codex_pool_report(router, 0, {"codex": full, "Spark": full, "Other": full})
    codex_pool_report(router, 1, {"Spark": {"primary": None, "secondary": None}, "broken": {"primary": {}}})
    rows = read_quota_history(router.config, agent="codex")
    assert {(r["pool"], r["window"]) for r in rows if not r["present"]} == {("Spark", SESSION), ("Spark", WEEK)}


def test_colliding_claude_scopes_have_independent_clocks(router):
    for early, late in [(0, 4), (1, 5), (0, 6)]:
        payload = {"usage_report": {"rate_limits": {"limits": [
            {"kind": "five_hour", "scope": "Model.A", "observed_at": at(early), "used_pct": 10 + early},
            {"kind": "five_hour", "scope": "Model-A", "observed_at": at(late), "used_pct": 20},
        ]}}}
        router.usage_ingest("claude", json.dumps(payload), now=at(late))
    dotted = read_quota_history(router.config, agent="claude", pool="Model.A")
    assert [(r["used_pct"], r["last_measured_at"]) for r in dotted] == [(10, at(0)), (11, at(1))]
    dashed = read_quota_history(router.config, agent="claude", pool="Model-A")
    assert [(r["used_pct"], r["last_measured_at"]) for r in dashed] == [(20, at(6))]


def test_backfill_transcript_compresses_unchanged_runs_and_creates_order_index(router):
    import sqlite3
    from datetime import timedelta
    from agroute.quota_history import (
        QuotaReading, QuotaReport, backfill_transcript, history_writer, quota_history_path,
    )
    from agroute.token_ledger import _SCHEMA as LEDGER_SCHEMA

    config = router.config
    with history_writer(config) as db:
        for sql in LEDGER_SCHEMA:
            db.execute(sql)
        def push(offset_s, pct, reset_offset_s=7 * 86400, plan="pro"):
            measured = START + timedelta(seconds=offset_s)
            reset = (START + timedelta(seconds=reset_offset_s)).isoformat().replace("+00:00", "Z")
            reading = QuotaReading(
                pool="shared", window=WEEK, measured_at=measured, window_minutes=10080.0,
                used_pct=pct, reset_at=reset, present=True, source="transcript",
            )
            report = QuotaReport(
                agent="codex", login=None, plan_reported=plan, plan_used=plan,
                source="transcript", measured_at=measured, readings=(reading,),
            )
            backfill_transcript(db, report, (START + timedelta(days=2)).timestamp())

        # 30 unchanged readings with reset jitter inside 60s tolerance -> 1 row.
        for i in range(30):
            push(i * 30, 10.0, reset_offset_s=7 * 86400 + (30 if i % 2 else 0))
        # Interior replay timestamp should be ignored without splitting the run.
        push(45, 10.0)
        # Percentage change starts a second run.
        for i in range(20):
            push(1000 + i * 30, 12.0)
        # Reset jump beyond 60s tolerance starts a third run.
        push(2000, 12.0, reset_offset_s=7 * 86400 + 120)
        db.commit()

    rows = read_quota_history(config, agent="codex", pool="shared", window=WEEK)
    assert [(r["used_pct"], r["first_measured_at"], r["last_measured_at"]) for r in rows] == [
        (10.0, (START + timedelta(seconds=0)).isoformat().replace("+00:00", "Z"),
         (START + timedelta(seconds=29 * 30)).isoformat().replace("+00:00", "Z")),
        (12.0, (START + timedelta(seconds=1000)).isoformat().replace("+00:00", "Z"),
         (START + timedelta(seconds=1000 + 19 * 30)).isoformat().replace("+00:00", "Z")),
        (12.0, (START + timedelta(seconds=2000)).isoformat().replace("+00:00", "Z"),
         (START + timedelta(seconds=2000)).isoformat().replace("+00:00", "Z")),
    ]
    with sqlite3.connect(quota_history_path(config)) as db:
        indexes = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
    assert "quota_readings_order" in indexes


def test_backfill_does_not_merge_past_intervening_live_reading_and_live_reconcile_preserves_tail(router):
    from datetime import timedelta
    from agroute.quota_history import (
        QuotaReading, QuotaReport, backfill_transcript, history_writer,
    )
    from agroute.token_ledger import _SCHEMA as LEDGER_SCHEMA

    config = router.config
    reset = (START + timedelta(days=7)).isoformat().replace("+00:00", "Z")
    def report_at(offset_s, pct):
        measured = START + timedelta(seconds=offset_s)
        return QuotaReport(
            agent="codex", login=None, plan_reported="pro", plan_used="pro",
            source="transcript", measured_at=measured,
            readings=(QuotaReading(
                pool="shared", window=WEEK, measured_at=measured, window_minutes=10080.0,
                used_pct=pct, reset_at=reset, present=True, source="transcript",
            ),),
        )

    with history_writer(config) as db:
        for sql in LEDGER_SCHEMA:
            db.execute(sql)
        backfill_transcript(db, report_at(0, 10.0), (START + timedelta(days=1)).timestamp())
        backfill_transcript(db, report_at(60, 10.0), (START + timedelta(days=1)).timestamp())
        db.commit()

    # Live transcript reading arrives at t=0 (start of compressed backfill run [0, 60]):
    # must NOT discard t=60.
    from agroute.quota_history import record_quota_history
    record_quota_history(config, [report_at(0, 10.0)], START + timedelta(seconds=0))

    rows = read_quota_history(config, agent="codex", pool="shared", window=WEEK)
    assert any(r["first_measured_at"] == (START + timedelta(seconds=0)).isoformat().replace("+00:00", "Z")
               and r["used_pct"] == 10.0 for r in rows)
    assert any(r["last_measured_at"] == (START + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
               and r["used_pct"] == 10.0 for r in rows)

    # Intervening live reading at t=120 with a different pct (15.0) must prevent t=180 (10.0)
    # from merging backwards into the earlier 10.0 backfill row.
    record_quota_history(config, [report_at(120, 15.0)], START + timedelta(seconds=120))
    with history_writer(config) as db:
        backfill_transcript(db, report_at(180, 10.0), (START + timedelta(days=1)).timestamp())
        db.commit()
    rows = read_quota_history(config, agent="codex", pool="shared", window=WEEK)
    assert [r["used_pct"] for r in rows] == [10.0, 10.0, 15.0, 10.0]


def test_compact_quota_history_merges_legacy_uncompressed_transcript_runs(router):
    import sqlite3
    from datetime import timedelta
    from agroute.quota_history import (
        compact_quota_history, history_writer, quota_history_path,
    )
    from agroute.usage_history import read_usage_history

    config = router.config
    path = quota_history_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create a legacy v1 DB without quota_readings_order and with uncompressed transcript rows.
    with history_writer(config) as db:
        reset = (START + timedelta(days=7)).timestamp()
        for i in range(10):
            t = (START + timedelta(seconds=i * 30)).timestamp()
            db.execute(
                """INSERT INTO quota_readings (
                    agent, login, pool, window, plan_reported, plan_used, window_reported,
                    window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                    seen_at, source, present, latest
                ) VALUES ('codex', NULL, 'shared', ?, 'pro', 'pro', NULL, 10080.0, 20.0, ?, ?, ?, ?, 'transcript', 1, 0)""",
                (WEEK, reset, t, t, t),
            )
        # Intervening live row (latest=1) with different pct must stay untouched and break the run.
        t_live = (START + timedelta(seconds=330)).timestamp()
        db.execute(
            """INSERT INTO quota_readings (
                agent, login, pool, window, plan_reported, plan_used, window_reported,
                window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                seen_at, source, present, latest, rejection_active
            ) VALUES ('codex', NULL, 'shared', ?, 'pro', 'pro', NULL, 10080.0, 25.0, ?, ?, ?, ?, 'probe', 1, 1, 0)""",
            (WEEK, reset, t_live, t_live, t_live),
        )
        # Second uncompressed transcript run after the live row.
        for i in range(5):
            t = (START + timedelta(seconds=360 + i * 30)).timestamp()
            db.execute(
                """INSERT INTO quota_readings (
                    agent, login, pool, window, plan_reported, plan_used, window_reported,
                    window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                    seen_at, source, present, latest
                ) VALUES ('codex', NULL, 'shared', ?, 'pro', 'pro', NULL, 10080.0, 20.0, ?, ?, ?, ?, 'transcript', 1, 0)""",
                (WEEK, reset, t, t, t),
            )
        db.commit()

    # Simulate legacy DB lacking the new ordering index.
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX IF EXISTS quota_readings_order")
        db.commit()

    now = START + timedelta(hours=1)
    before = read_usage_history(config, agent="codex", now=now, graph=True)

    stats = compact_quota_history(config)
    assert stats == {"merged": 13, "updated": 2}
    # Second run is a no-op.
    assert compact_quota_history(config) == {"merged": 0, "updated": 0}

    with sqlite3.connect(path) as db:
        indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        total = db.execute("SELECT COUNT(*) FROM quota_readings").fetchone()[0]
    assert "quota_readings_order" in indexes
    assert total == 3

    after = read_usage_history(config, agent="codex", now=now, graph=True)
    assert len(after["periods"]) == len(before["periods"])
    assert len(after["events"]) == len(before["events"])
    assert [(p["start"], p["end"], p["used_points"], p["reset_at"]) for p in after["periods"]] == [
        (p["start"], p["end"], p["used_points"], p["reset_at"]) for p in before["periods"]
    ]


def test_compact_respects_overlapping_non_backfill_and_account_plan_barriers(router):
    from datetime import timedelta
    from agroute.quota_history import (
        QuotaReading, QuotaReport, backfill_transcript, compact_quota_history, history_writer,
    )
    from agroute.token_ledger import _SCHEMA as LEDGER_SCHEMA
    from agroute.usage_history import read_usage_history

    config = router.config
    reset = (START + timedelta(days=7)).timestamp()
    with history_writer(config) as db:
        for sql in LEDGER_SCHEMA:
            db.execute(sql)
        # Overlapping live compressed present=0 row [0, 100] with backfill rows at 50, 80, 120, 150.
        db.execute(
            """INSERT INTO quota_readings (
                agent, login, pool, window, plan_reported, plan_used, window_reported,
                window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                seen_at, source, present, latest, rejection_active
            ) VALUES ('codex', NULL, 'shared', ?, 'plus', 'plus-20', NULL, 10080.0, NULL, ?, ?, ?, ?, 'clear', 0, 1, 0)""",
            (WEEK, reset, (START + timedelta(seconds=0)).timestamp(),
             (START + timedelta(seconds=100)).timestamp(), (START + timedelta(seconds=100)).timestamp()),
        )
        for s in (50, 80, 120, 150):
            t = (START + timedelta(seconds=s)).timestamp()
            db.execute(
                """INSERT INTO quota_readings (
                    agent, login, pool, window, plan_reported, plan_used, window_reported,
                    window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                    seen_at, source, present, latest
                ) VALUES ('codex', NULL, 'shared', ?, 'plus', 'plus-20', NULL, 10080.0, 20.0, ?, ?, ?, ?, 'transcript', 1, 0)""",
                (WEEK, reset, t, t, t),
            )
        # Account-level (pool IS NULL) plan change at t=220 between plus backfill rows at 200, 210 and 230, 240.
        for s in (200, 210):
            t = (START + timedelta(seconds=s)).timestamp()
            db.execute(
                """INSERT INTO quota_readings (
                    agent, login, pool, window, plan_reported, plan_used, window_reported,
                    window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                    seen_at, source, present, latest
                ) VALUES ('codex', NULL, 'shared', ?, 'plus', 'plus-20', NULL, 10080.0, 20.0, ?, ?, ?, ?, 'transcript', 1, 0)""",
                (WEEK, reset, t, t, t),
            )
        t_plan = (START + timedelta(seconds=220)).timestamp()
        db.execute(
            """INSERT INTO quota_readings (
                agent, login, pool, window, plan_reported, plan_used, window_reported,
                window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                seen_at, source, present, latest, rejection_active
            ) VALUES ('codex', NULL, NULL, NULL, 'pro', 'pro-200', NULL, NULL, NULL, NULL, ?, ?, ?, 'clear', NULL, 1, 0)""",
            (t_plan, t_plan, t_plan),
        )
        for s in (230, 240):
            t = (START + timedelta(seconds=s)).timestamp()
            db.execute(
                """INSERT INTO quota_readings (
                    agent, login, pool, window, plan_reported, plan_used, window_reported,
                    window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                    seen_at, source, present, latest
                ) VALUES ('codex', NULL, 'shared', ?, 'plus', 'plus-20', NULL, 10080.0, 20.0, ?, ?, ?, ?, 'transcript', 1, 0)""",
                (WEEK, reset, t, t, t),
            )
        db.commit()

    now = START + timedelta(hours=1)
    before = read_usage_history(config, agent="codex", now=now, graph=True)
    stats = compact_quota_history(config)
    # Runs: [50, 80], [120, 150, 200, 210], [230, 240] — stopped at t=100 and t=220 barriers.
    assert stats == {"merged": 5, "updated": 3}
    after = read_usage_history(config, agent="codex", now=now, graph=True)

    assert [(p["start"], p["end"], p["plan_reported"], p["plan_used"]) for p in after["periods"]] == [
        (p["start"], p["end"], p["plan_reported"], p["plan_used"]) for p in before["periods"]
    ]
    assert [(e["at"], e["event"], e["plan_reported"], e["plan_used"]) for e in after["events"]] == [
        (e["at"], e["event"], e["plan_reported"], e["plan_used"]) for e in before["events"]
    ]

    # backfill_transcript must also refuse to extend [230, 240] across a new account-level plan change at t=250.
    with history_writer(config) as db:
        t_plan2 = (START + timedelta(seconds=250)).timestamp()
        db.execute(
            """INSERT INTO quota_readings (
                agent, login, pool, window, plan_reported, plan_used, window_reported,
                window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                seen_at, source, present, latest
            ) VALUES ('codex', NULL, NULL, NULL, 'team', 'team-200', NULL, NULL, NULL, NULL, ?, ?, NULL, 'set', NULL, 0)""",
            (t_plan2, t_plan2),
        )
        measured = START + timedelta(seconds=260)
        reset_iso = (START + timedelta(days=7)).isoformat().replace("+00:00", "Z")
        backfill_transcript(
            db,
            QuotaReport(
                agent="codex", login=None, plan_reported="plus", plan_used="plus-20",
                source="transcript", measured_at=measured,
                readings=(QuotaReading(
                    pool="shared", window=WEEK, measured_at=measured, window_minutes=10080.0,
                    used_pct=20.0, reset_at=reset_iso, present=True, source="transcript",
                ),),
            ),
            now.timestamp(),
        )
        db.commit()
    rows = read_quota_history(config, agent="codex", pool="shared", window=WEEK, now=now)
    assert (START + timedelta(seconds=260)).isoformat().replace("+00:00", "Z") in [r["first_measured_at"] for r in rows]


def test_compact_large_single_run_counts_one_update(router):
    from datetime import timedelta
    from agroute.quota_history import compact_quota_history, history_writer

    config = router.config
    reset = (START + timedelta(days=7)).timestamp()
    with history_writer(config) as db:
        db.executemany(
            """INSERT INTO quota_readings (
                agent, login, pool, window, plan_reported, plan_used, window_reported,
                window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                seen_at, source, present, latest
            ) VALUES ('codex', NULL, 'shared', ?, 'pro', 'pro', NULL, 10080.0, 15.0, ?, ?, ?, ?, 'transcript', 1, 0)""",
            [(WEEK, reset, (START + timedelta(seconds=i)).timestamp(),
              (START + timedelta(seconds=i)).timestamp(), (START + timedelta(seconds=i)).timestamp())
             for i in range(2500)],
        )
        db.commit()
    assert compact_quota_history(config) == {"merged": 2499, "updated": 1}
    assert compact_quota_history(config) == {"merged": 0, "updated": 0}


def test_bare_tier_interior_replay_preserves_original_window_and_end_reconcile(router):
    from datetime import timedelta
    from agroute.quota_history import (
        QuotaReading, QuotaReport, backfill_transcript, history_writer, record_quota_history,
    )
    from agroute.token_ledger import _SCHEMA as LEDGER_SCHEMA

    config = router.config
    now = START + timedelta(hours=1)
    with history_writer(config) as db:
        for sql in LEDGER_SCHEMA:
            db.execute(sql)
        # Seed compressed bare-tier run [20, 40] under session_5h (used_pct=7.0, reset_at=None).
        for s in (20, 30, 40):
            measured = START + timedelta(seconds=s)
            backfill_transcript(
                db,
                QuotaReport(
                    agent="codex", login=None, plan_reported="pro", plan_used="pro",
                    source="transcript", measured_at=measured,
                    readings=(QuotaReading(
                        pool="extra", window=SESSION, measured_at=measured,
                        used_pct=7.0, reset_at=None, present=True, source="transcript",
                    ),),
                ),
                now.timestamp(),
            )
        db.commit()

    # Live history now exposes only weekly_7d for pool "extra".
    record_quota_history(
        config,
        [QuotaReport(
            agent="codex", login=None, plan_reported="pro", plan_used="pro",
            source="probe", measured_at=START + timedelta(seconds=50),
            readings=(QuotaReading(
                pool="extra", window=WEEK, measured_at=START + timedelta(seconds=50),
                used_pct=9.0, reset_at=None, present=True, source="probe",
            ),),
        )],
        START + timedelta(seconds=50),
    )

    # Replaying interior timestamp t=30 with window=None must match session_5h
    # and NOT insert a duplicate row into weekly_7d.
    with history_writer(config) as db:
        backfill_transcript(
            db,
            QuotaReport(
                agent="codex", login=None, plan_reported="pro", plan_used="pro",
                source="transcript", measured_at=START + timedelta(seconds=30),
                readings=(QuotaReading(
                    pool="extra", window=None, measured_at=START + timedelta(seconds=30),
                    used_pct=7.0, reset_at=None, present=True, source="transcript",
                ),),
            ),
            now.timestamp(),
        )
        # Also exercise out-of-order earlier reading and NULL used_pct/reset_at.
        backfill_transcript(
            db,
            QuotaReport(
                agent="codex", login=None, plan_reported="pro", plan_used="pro",
                source="transcript", measured_at=START + timedelta(seconds=10),
                readings=(QuotaReading(
                    pool="extra", window=SESSION, measured_at=START + timedelta(seconds=10),
                    used_pct=None, reset_at=None, present=True, source="transcript",
                ),),
            ),
            now.timestamp(),
        )
        db.commit()

    weekly_rows = read_quota_history(config, agent="codex", pool="extra", window=WEEK, now=now)
    assert [(r["used_pct"], r["first_measured_at"]) for r in weekly_rows] == [
        (9.0, (START + timedelta(seconds=50)).isoformat().replace("+00:00", "Z"))
    ]

    # Live transcript reconciliation at end-of-run (t=40) keeps start endpoint (t=20).
    record_quota_history(
        config,
        [QuotaReport(
            agent="codex", login=None, plan_reported="pro", plan_used="pro",
            source="transcript", measured_at=START + timedelta(seconds=40),
            readings=(QuotaReading(
                pool="extra", window=SESSION, measured_at=START + timedelta(seconds=40),
                used_pct=7.0, reset_at=None, present=True, source="transcript",
            ),),
        )],
        START + timedelta(seconds=40),
    )
    session_rows = read_quota_history(config, agent="codex", pool="extra", window=SESSION, now=now)
    assert any(r["first_measured_at"] == (START + timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
               and r["last_measured_at"] == (START + timedelta(seconds=20)).isoformat().replace("+00:00", "Z")
               and r["used_pct"] == 7.0 for r in session_rows)
    assert any(r["first_measured_at"] == (START + timedelta(seconds=40)).isoformat().replace("+00:00", "Z")
               and r["used_pct"] == 7.0 for r in session_rows)
