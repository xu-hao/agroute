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
    expected.append((at(2), True, None, status == "rejected"))
    assert [(r["first_measured_at"], r["present"], r["used_pct"], r["rate_limited"])
            for r in read_quota_history(router.config, agent="claude", window=SESSION)] == expected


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
@pytest.mark.parametrize("operation", ["probe", "hook", "plan"])
def test_history_faults_do_not_block_probe_hook_or_plan(router, monkeypatch, tmp_path, fault, operation):
    from agroute import quota_history, usage
    from agroute.cli import main
    from test_pre_plan_hook_and_meta import plan, setup_router

    if operation == "plan":
        router = setup_router(Path.cwd(), "print('{}')")
    path = quota_history_path(router.config)
    elapsed_writes = []
    original_record = usage.record_quota_history

    def timed_record(config, reports, now):
        if not reports:
            return original_record(config, reports, now)
        start = time.monotonic()
        try:
            return original_record(config, reports, now)
        finally:
            elapsed_writes.append(time.monotonic() - start)

    monkeypatch.setattr(usage, "record_quota_history", timed_record)
    router.usage_ingest("codex", '{"session_5h":{"used_pct":9}}', now=at(0, -1))
    elapsed_writes.clear()
    router.usage_ingest("codex", '{"session_5h":{"used_pct":10}}', now=at(0))
    (healthy_write,) = elapsed_writes
    elapsed_writes.clear()

    def run_hook():
        env_file = tmp_path / "hook.env"
        env_file.write_text("")
        monkeypatch.setenv("CLAUDE_ENV_FILE", str(env_file))
        monkeypatch.setattr(sys, "stdin", io.StringIO('{"session_id":"test-history-hook"}'))
        start = time.monotonic()
        assert main(["hook", "session-start", "--host", "claude"]) == 0
        elapsed = time.monotonic() - start
        assert env_file.read_text() == "export AGROUTE_SESSION_ID=test-history-hook\n"
        return elapsed

    healthy_hook = run_hook() if operation == "hook" else None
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
        elif operation == "plan":
            assert plan(router)["route_id"]
        else:
            assert run_hook() < healthy_hook + 2 * quota_history._BUSY_SECONDS
    finally:
        if locker is not None:
            try:
                locker.communicate("\n", timeout=5)
            except subprocess.TimeoutExpired:
                locker.kill()
                locker.communicate()
                raise
    if operation == "hook":
        assert not elapsed_writes
    else:
        assert elapsed_writes
        # Measure only the history work. Leave two busy-timeout intervals of
        # headroom for scheduling. Recovering from a damaged row also pays
        # the normal cost of committing a successful write to disk.
        disk_write = healthy_write if fault == "damaged-value" else 0
        assert sum(elapsed_writes) < disk_write + quota_history._BUSY_SECONDS * (len(elapsed_writes) + 2)
        if fault == "damaged-value":
            assert any(r["source"] == "probe" for r in read_quota_history(router.config, agent="codex"))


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
