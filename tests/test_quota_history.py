"""Quota history through public usage and routing entry points."""

from datetime import datetime, timedelta, timezone
import hashlib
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
    ingest(router, 0)
    ingest(router, 1, reset=at(290, 599))
    ingest(router, 2, reset=at(280))
    ingest(router, 3, reset=at(280), duration=270, weekly=False)
    ingest(router, 4, reset=at(280), duration=270, plan="pro")
    ingest(router, 5, reset=at(280), duration=270, plan="pro", pct=9)
    session = read_quota_history(router.config, agent="codex", login=None, pool="shared", window=SESSION)
    assert [(r["first_measured_at"], r["last_measured_at"]) for r in session] == [
        (at(0), at(1)), (at(2), at(2)), (at(3), at(3)), (at(4), at(4)), (at(5), at(5)),
    ]
    assert [(r["window_minutes"], r["used_pct"], r["reset_at"], r["plan_reported"]) for r in session] == [
        (300, 10, at(290), "plus"), (300, 10, at(280), "plus"),
        (270, 10, at(280), "plus"), (270, 10, at(280), "pro"),
        (270, 9, at(280), "pro"),
    ]
    weekly = read_quota_history(router.config, window=WEEK)
    assert [(r["first_measured_at"], r["present"], r["used_pct"]) for r in weekly] == [
        (at(0), True, 20), (at(3), False, None), (at(4), True, 20),
    ]
    assert read_quota_history(router.config, window=SESSION, since=at(1)) == session
    assert read_quota_history(router.config, window=SESSION, since=at(1, 1)) == session[1:]
    assert read_quota_history(router.config, agent="claude") == []
    assert read_quota_history(router.config, pool="sonnet") == []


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
        start = time.monotonic()
        result = router.usage_set("codex", session_used_pct=12, now=at(1))
        assert result["usage"]["session_5h"]["used_pct"] == 12
        assert time.monotonic() - start < 1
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
