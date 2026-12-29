"""Public token ledger and quota history boundaries, with isolated synthetic sessions."""

from datetime import datetime, timedelta, timezone
import hashlib
from itertools import combinations, permutations
import json
import os
from pathlib import Path
import sqlite3
import threading

import pytest

from agroute import Router, cli
from agroute.quota_history import quota_history_path, read_quota_history
from agroute.token_ledger import read_token_slices, scan_tokens, token_progress


def at(minutes=0, seconds=0):
    t = datetime(2026, 1, 1, 12, tzinfo=timezone.utc) + timedelta(minutes=minutes, seconds=seconds)
    return t.isoformat().replace("+00:00", "Z")


def append(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as out:
        for line in lines:
            out.write((line if isinstance(line, bytes) else json.dumps(line).encode()) + b"\n")
    return path


def claude(identity="message-private", output=7, minute=8):
    return {"type": "assistant", "timestamp": at(minute), "requestId": "sensitive-request",
            "message": {"id": identity, "model": "claude-opus-4-6", "content": "sensitive-answer",
                        "usage": {"input_tokens": 30, "output_tokens": output, "cache_read_input_tokens": 50,
                                  "cache_creation_input_tokens": 17, "speed": "fast", "service_tier": "standard",
                                  "cache_creation": {"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 10}}}}


def codex(minute, total, pct, last=None):
    info = {"total_token_usage": {"input_tokens": total, "cached_input_tokens": 20,
                                  "output_tokens": 10, "reasoning_output_tokens": 4}}
    if last:
        info["last_token_usage"] = last
    return {"type": "event_msg", "timestamp": at(minute),
            "payload": {"type": "token_count", "info": info,
                        "rate_limits": {"primary": {"used_percent": pct, "window_minutes": 300},
                                        "plan_type": "pro"}}}


TURN = {"type": "turn_context", "payload": {"model": "gpt-5.4", "service_tier": "priority",
                                             "cwd": "/sensitive-project", "instructions": "sensitive-prompt"}}


@pytest.fixture
def files(tmp_path):
    return (Router(state_directory=tmp_path / "state").config,
            Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects/sensitive-project/session.jsonl",
            Path(os.environ["CODEX_HOME"]) / "sessions/session.jsonl")


def test_claude_repeated_partial_resumed_forked_deleted_and_privacy(files):
    config, path, other = files
    append(path, claude(output=1), claude(), claude("second", minute=9), claude("third", minute=10))
    copied = append(path.parent / "subagents/fork.jsonl", claude(), claude(output=1))
    append(other, TURN)
    assert list(scan_tokens(config))
    assert read_token_slices(config, agent="claude", login=None, since=at(), until=at(10)) == [
        dict(start=at(), first_at=at(8), last_at=at(9), agent="claude", model="claude-opus-4-6",
             login=None, speed="fast", service_tier="standard", input=60, output=14, cache_read=100,
             cache_write=4, cache_write_5m=10, cache_write_1h=20)]
    assert read_token_slices(config, since=at(10))[0]["output"] == 7
    assert not list(scan_tokens(config))
    path.unlink()
    copied.unlink()
    assert not list(scan_tokens(config))
    assert len(read_token_slices(config)) == 2
    data = quota_history_path(config).read_bytes()
    for secret in (b"sensitive", b"message-private", b"session.jsonl", os.fsencode(path.parent), b"price"):
        assert secret not in data
    assert token_progress(config, agent="agy") == {"status": "not measured"}
    assert token_progress(config, agent="codex")["status"] == "not measured"


def test_codex_counters_context_and_dated_backfill_after_live_reading(files):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    router.usage_set("codex", session_used_pct=80, now=at(50))
    original = read_quota_history(config, agent="codex")[0]
    last = {"input_tokens": 27, "cached_input_tokens": 5, "output_tokens": 3}
    append(path, TURN, codex(3, 100, 4), codex(4, 100, 5), codex(11, 127, 6, last))
    append(path.parent.parent / "archived_sessions/fork.jsonl", TURN, codex(3, 100, 4))
    assert list(scan_tokens(config))
    append(path, codex(12, 127, 7), codex(20, 130, 8))
    assert list(scan_tokens(config))
    rows = read_token_slices(config)
    assert [(r["start"], r["input"], r["cache_read"], r["output"]) for r in rows] == [
        (at(), 80, 20, 10), (at(10), 22, 5, 3), (at(20), 3, 0, 0)]
    assert all(r["model"] == "gpt-5.4" and r["service_tier"] == "priority" for r in rows)
    history = read_quota_history(config, agent="codex", window="session_5h")
    assert [(r["used_pct"], r["first_measured_at"]) for r in history] == [
        (4, at(3)), (5, at(4)), (6, at(11)), (7, at(12)), (8, at(20)), (80, at(50))]
    assert history[-1] == original
    assert all(r["source"] == "transcript" and r["plan_reported"] == "pro" for r in history[:-1])
    router.usage_set("codex", session_used_pct=80, now=at(51))
    assert read_quota_history(config, agent="codex", window="session_5h")[-1]["last_measured_at"] == at(51)


def test_interrupt_resume_unread_and_partial_tail(files):
    config, path, _ = files
    append(path, *(claude(str(i)) for i in range(130)), b"\xff", b"{", b"x" * (3 * 1024 * 1024),
           claude("bad", output=True), claude("ok"))
    with path.open("ab") as stream:
        stream.write(json.dumps(claude("partial")).encode())
    scan = scan_tokens(config)
    position = next(scan)
    scan.close()
    progress = token_progress(config, agent="claude")
    assert 0 < position == progress["bytes_read"] < progress["bytes_total"] == path.stat().st_size
    assert progress["status"] == "scanning"
    assert list(scan_tokens(config))
    assert read_token_slices(config)[0]["output"] == 131 * 7
    progress = token_progress(config, agent="claude")
    assert progress["unread"] == 4 and progress["status"] == "incomplete"
    append(path, b"")
    assert list(scan_tokens(config))
    assert read_token_slices(config)[0]["output"] == 132 * 7
    assert not list(scan_tokens(config))
    assert token_progress(config, agent="claude")["unread"] == 4


def test_login_separation_locked_and_unsupported_store(files, tmp_path, monkeypatch):
    config, path, _ = files
    append(path, claude())
    assert list(scan_tokens(config))
    new = tmp_path / "private-login"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(new))
    append(new / "projects/other.jsonl", claude())
    db = sqlite3.connect(quota_history_path(config))
    try:
        db.execute("BEGIN IMMEDIATE")
        assert not list(scan_tokens(config))
        db.rollback()
        assert list(scan_tokens(config))
        key = hashlib.sha256(os.fsencode(new)).hexdigest()[:12]
        assert len(read_token_slices(config)) == 2
        assert len(read_token_slices(config, login=key)) == 1
        assert token_progress(config, agent="claude", login=key)["status"] == "complete"
        db.execute("PRAGMA user_version=99")
        assert not list(scan_tokens(config))
        assert read_token_slices(config) == []
        assert token_progress(config, agent="claude")["status"] == "unavailable"
    finally:
        db.close()


def test_tui_starts_during_blocked_scan_and_stops_worker(files, monkeypatch):
    from agroute import token_ledger, tui, usage_process

    config, path, _ = files
    append(path, claude())
    entered, release = threading.Event(), threading.Event()
    parse = token_ledger.parse_line

    def blocked(*args):
        entered.set()
        assert release.wait(5)
        return parse(*args)

    class Screen:
        usage_screen = usage_process.Screen()

        def run(self):
            assert entered.wait(5)
            assert not read_token_slices(config)
            release.set()

    monkeypatch.setattr(token_ledger, "parse_line", blocked)
    monkeypatch.setattr(tui, "build_app", lambda *args, **kwargs: Screen())
    args = ["--state-dir", str(config.state_root), "tui", "--no-probe"]
    try:
        assert cli.main(args) == 0
    finally:
        release.set()
    assert read_token_slices(config)[0]["output"] == 7
    assert not any(t.name == "agroute-token-ledger" for t in threading.enumerate())


def test_append_reads_only_suffix_and_no_symlinks_or_pipes(files, monkeypatch):
    config, path, _ = files
    append(path, claude())
    os.mkfifo(path.parent / "pipe.jsonl")
    secret = append(path.parent.parent.parent / "private", claude("secret"))
    (path.parent / "link.jsonl").symlink_to(secret)
    assert list(scan_tokens(config))
    position = path.stat().st_size
    fdopen = os.fdopen
    reads = []

    class Track:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def readline(self, *args):
            reads.append(self.stream.tell())
            return self.stream.readline(*args)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

    monkeypatch.setattr(os, "fdopen", lambda *args, **kwargs: Track(fdopen(*args, **kwargs)))
    assert not list(scan_tokens(config))
    append(path, claude("fresh"))
    assert list(scan_tokens(config))
    assert reads == [position]
    assert read_token_slices(config)[0]["output"] == 14


def test_unknown_model_unpriced_alternate_context_and_damaged_line(files):
    config, _, path = files
    broken = codex(6, 200, 5)
    broken["payload"]["info"]["total_token_usage"]["input_tokens"] = "hidden"
    append(path, TURN, codex(3, 100, 4), broken,
           {"type": "turn_context", "payload": {"model": "gpt-preview-unknown"}},
           codex(8, 140, 8), {"type": "turn_context", "payload": {"model": "a/private/path"}},
           codex(9, 180, 9))
    assert list(scan_tokens(config))
    rows = read_token_slices(config)
    assert {r["model"]: r["input"] for r in rows} == {"gpt-5.4": 80, "gpt-preview-unknown": 40, None: 40}
    assert [r["used_pct"] for r in read_quota_history(config)] == [4, 5, 8, 9]
    progress = token_progress(config, agent="codex")
    assert progress["unread"] == 2 and progress["status"] == "incomplete"
    assert (progress["first_at"], progress["last_at"]) == (at(3), at(9))


def test_snapshot_sweep_watermark_and_skipped_row(files):
    from agroute.token_ledger import read_token_snapshot

    config, path, _ = files
    append(path, claude(), claude("later", minute=10))
    now = datetime.fromisoformat(at(20))
    assert list(scan_tokens(config, now=now))
    progress, counts = read_token_snapshot(config, agent="claude")
    assert progress["sweep_at"] == at(20) and progress["status"] == "complete"
    assert len(counts) == 2
    db = sqlite3.connect(quota_history_path(config))
    try:
        db.execute("UPDATE token_slices SET output=-1 WHERE start=(SELECT min(start) FROM token_slices)")
        db.commit()
    finally:
        db.close()
    progress, remaining = read_token_snapshot(config, agent="claude")
    assert progress["status"] == "incomplete"
    assert remaining == counts[1:]
    progress, remaining = read_token_snapshot(config, agent="claude", since=at(10))
    assert progress["status"] == "complete"
    assert remaining == counts[1:]


@pytest.mark.parametrize("background_first", [True, False])
def test_codex_live_and_background_import_same_reading_once(files, background_first):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    append(path, TURN, codex(3, 100, 4))
    if background_first:
        assert list(scan_tokens(config))
    router.usage_show("codex", now=at(6))
    if not background_first:
        assert list(scan_tokens(config))
    rows = read_quota_history(config, agent="codex")
    assert [(r["first_measured_at"], r["used_pct"]) for r in rows] == [(at(3), 4)]


@pytest.mark.parametrize("custom", [False, True])
def test_backfill_then_live_then_clear(files, custom):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    event = codex(3, 100, 4)
    if custom:
        event["payload"]["rate_limits"]["limit_id"] = "custom"
    append(path, event)
    assert list(scan_tokens(config))
    router.usage_show("codex", now=at(6))
    router.usage_clear("codex")
    rows = read_quota_history(config, window="session_5h")
    assert [(r["pool"], r["used_pct"], r["present"]) for r in rows] == [
        ("shared", 4, True), ("shared", None, False)]


def test_replay_retired_compressed_quota(files):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    for minute, pct in enumerate((4, 4, 5), 3):
        append(path, codex(minute, 100, pct))
        router.usage_show("codex", now=at(minute))
    before = read_quota_history(config, window="session_5h")
    assert [(r["used_pct"], r["last_measured_at"]) for r in before] == [(4, at(4)), (5, at(5))]
    assert list(scan_tokens(config))
    assert read_quota_history(config, window="session_5h") == before


def test_sweep_retries_post_watermark_event(files):
    config, _, path = files
    append(path, TURN, codex(3, 100, 4), codex(4, 120, 5))
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(3))))
    assert [r["used_pct"] for r in read_quota_history(config)] == [4]
    assert token_progress(config, agent="codex")["status"] == "incomplete"
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(4))))
    assert [r["used_pct"] for r in read_quota_history(config)] == [4, 5]
    assert read_token_slices(config)[0]["input"] == 100


@pytest.mark.parametrize("rich_first", [True, False])
def test_codex_session_tier_and_replay_metadata(files, rich_first):
    config, _, path = files
    rich = [{"type": "session_meta", "payload": {"service_tier": "priority"}},
            {"type": "turn_context", "payload": {"model": "gpt-5.4"}}]
    for index, context in enumerate((rich, [], rich) if rich_first else ([], rich, rich)):
        append(path.with_name(f"{index}.jsonl"), *context, codex(3, 100, 4))
        assert list(scan_tokens(config))
    row, = read_token_slices(config)
    assert (row["model"], row["service_tier"], row["input"]) == ("gpt-5.4", "priority", 80)


def test_routing_and_hooks_do_not_start_token_scan(files, tmp_path, monkeypatch):
    import io
    from agroute import token_ledger

    config, path, _ = files
    append(path, claude())
    scans = []

    def spy(*args, **kwargs):
        scans.append(True)
        return iter(())

    monkeypatch.setattr(token_ledger, "scan_tokens", spy)
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({"decision_id": "a" * 64,
                                    "chosen": {"model": "codex/gpt-5.4", "effort": "high"}}))
    hooks = ("session-start", "post-tool", "subagent-start", "subagent-stop", "stop", "session-end")
    for command in (["candidates", "--host", "codex"], ["list"],
                    ["plan", "--host", "codex", "--decision", str(decision), "--prompt", "test"],
                    *(["hook", hook, "--host", "codex"] for hook in hooks)):
        monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
        assert cli.main(["--state-dir", str(config.state_root), *command]) == 0
    assert not scans
    assert token_progress(config, agent="claude") == {"status": "not measured"}


@pytest.mark.parametrize("checkpoint", [True, False])
def test_codex_nonadjacent_replay_keeps_baseline(files, checkpoint):
    config, _, path = files
    first = codex(3, 100, 4, {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10})
    append(path, first, codex(4, 150, 5))
    if checkpoint:
        assert list(scan_tokens(config))
    append(path, first)
    assert list(scan_tokens(config))
    append(path, codex(11, 180, 6))
    assert list(scan_tokens(config))
    assert [(r["input"], r["cache_read"]) for r in read_token_slices(config)] == [(130, 20), (30, 0)]
    assert token_progress(config, agent="codex")["unread"] == 0


@pytest.mark.parametrize("total", ["invalid", 90])
def test_codex_invalid_future_count_does_not_stall(files, total):
    config, _, path = files
    broken = codex(3, total, 4)
    broken["timestamp"] = "9999-01-01T00:00:00Z"
    append(path, broken, codex(4, 100, 5))
    list(scan_tokens(config, now=datetime.fromisoformat(at(4))))
    assert [r["input"] for r in read_token_slices(config)] == [80]
    assert [r["used_pct"] for r in read_quota_history(config)] == [5]
    assert token_progress(config, agent="codex")["unread"] == 1
    assert not list(scan_tokens(config))


def test_post_watermark_quota_survives_bad_counter(files):
    config, _, path = files
    append(path, codex(3, 100, 4), codex(4, "invalid", 5))
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(3))))
    assert token_progress(config, agent="codex")["unread"] == 0
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(4))))
    assert [r["used_pct"] for r in read_quota_history(config)] == [4, 5]
    assert token_progress(config, agent="codex")["unread"] == 1
    assert not list(scan_tokens(config))


@pytest.mark.parametrize("mode", ["batch", "checkpoint", "fork", "reset"])
def test_codex_unchanged_snapshot_replay(files, mode):
    config, _, path = files
    repeat = codex(4, 100, 5, {"input_tokens": 80, "output_tokens": 10})
    append(path, codex(3, 100, 4), repeat, codex(11, 150, 6))
    if mode != "batch":
        assert list(scan_tokens(config))
    if mode == "fork":
        path = path.with_name("fork.jsonl")
        append(path, codex(11, 150, 6))
    if mode == "reset":
        append(path, codex(15, 50, 7, {"input_tokens": 30, "output_tokens": 2}))
    append(path, repeat, codex(21, 80 if mode == "reset" else 180, 8))
    assert list(scan_tokens(config))
    assert [(r["input"], r["last_at"]) for r in read_token_slices(config)] == [
        (80, at(3)), (80, at(15)) if mode == "reset" else (50, at(11)), (30, at(21))]
    assert token_progress(config, agent="codex")["unread"] == 0


def test_claude_clock_guard(files):
    config, path, _ = files
    append(path, dict(claude(), timestamp="9999-01-01T00:00:00Z"), claude("good"), claude("later", minute=10))
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(8))))
    progress = token_progress(config, agent="claude")
    assert progress["unread"] == 1 and progress["status"] == "incomplete"
    assert progress["last_at"] == at(8) and progress["bytes_read"] < progress["bytes_total"]
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(10))))
    progress = token_progress(config, agent="claude")
    assert progress["last_at"] == at(10) and progress["bytes_read"] == progress["bytes_total"]
    assert progress["unread"] == 1 and progress["status"] == "incomplete"
    assert [r["output"] for r in read_token_slices(config)] == [7, 7]


@pytest.mark.parametrize("order", ["fork-first", "original-first", "checkpoint"])
@pytest.mark.parametrize("minute", [4, 14])
def test_codex_repeat_arrival_order(files, order, minute):
    config, _, path = files
    fork = path.with_name("fork.jsonl")
    first = codex(3, 100, 4)
    repeat = codex(minute, 100, 5, {"input_tokens": 80, "output_tokens": 10})
    if order == "fork-first":
        append(fork, repeat)
        assert list(scan_tokens(config))
        assert token_progress(config, agent="codex")["last_at"] == at(minute)
    append(path, first, first)
    if order == "checkpoint":
        assert list(scan_tokens(config))
        append(fork, repeat)
        assert list(scan_tokens(config))
    append(path, repeat)
    assert list(scan_tokens(config))
    if order == "original-first":
        append(fork, repeat)
        assert list(scan_tokens(config))
    assert [(r["input"], r["output"], r["cache_read"]) for r in read_token_slices(config)] == [(80, 10, 20)]
    progress = token_progress(config, agent="codex")
    assert progress["first_at"] == progress["last_at"] == at(3)
    assert progress["status"] == "complete"
    append(fork, codex(21, 150, 6))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [80, 50]
    assert not list(scan_tokens(config))


@pytest.mark.parametrize("fork_first", [False, True])
@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_codex_partial_fork_evidence(files, fork_first, checkpoint, explicit):
    config, _, path = files
    first, changed = codex(3, 100, 4), codex(11, 150, 6)
    last = {"input_tokens": 15, "output_tokens": 2}
    original = codex(11, 150, 6, last) if explicit else changed
    for fork in (fork_first, not fork_first):
        target = path.with_name("fork.jsonl") if fork else path
        if not fork:
            append(target, TURN, first)
            if checkpoint:
                assert list(scan_tokens(config))
        append(target, changed if fork else original, changed)
        assert list(scan_tokens(config))
    append(path, codex(21, 180, 7))
    assert list(scan_tokens(config))
    assert [(r["input"], r["cache_read"], r["output"]) for r in read_token_slices(config)] == [
        (80, 20, 10), (15, 0, 2) if explicit else (50, 0, 0), (30, 0, 0)]
    assert not list(scan_tokens(config))


@pytest.mark.parametrize("stamp", ["1970-01-01T00:00:00Z", "1969-12-31T23:59:59Z", "invalid", "0"])
def test_invalid_times_leave_context_intact(files, stamp):
    config, path, other = files
    append(path, dict(claude("bad"), timestamp=stamp), claude())
    append(other, TURN, dict(TURN, timestamp=stamp, payload={"model": "wrong"}),
           dict(codex(2, 80, 3), timestamp=stamp), codex(3, 100, 4))
    assert list(scan_tokens(config))
    for agent, unread in (("claude", 1), ("codex", 2)):
        progress = token_progress(config, agent=agent)
        assert (progress["status"], progress["unread"]) == ("incomplete", unread)
    row, = read_token_slices(config, agent="codex")
    assert (row["input"], row["model"]) == (80, "gpt-5.4")
    assert [r["used_pct"] for r in read_quota_history(config)] == [4]


def test_overlapping_sweep_preserves_unread(files, monkeypatch):
    from agroute import token_ledger

    config, _, path = files
    append(path, TURN, codex(3, 100, 4), b"{")
    enumerate_files = token_ledger._files

    def concurrent_scan(root, failed):
        monkeypatch.setattr(token_ledger, "_files", enumerate_files)
        assert list(scan_tokens(config))
        return enumerate_files(root, failed)

    monkeypatch.setattr(token_ledger, "_files", concurrent_scan)
    assert not list(scan_tokens(config))
    progress, rows = token_ledger.read_token_snapshot(config, agent="codex")
    assert [r["input"] for r in rows] == [80]
    assert (progress["status"], progress["unread"]) == ("incomplete", 1)


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_codex_closest_baseline_survives_checkpoint(files, order):
    config, _, path = files
    a, b, c = codex(3, 100, 4), codex(11, 150, 5), codex(21, 180, 6)
    histories = ((a, c), (b, c), (a, b, c))
    for index in order:
        target = path.with_name(f"{index}.jsonl")
        for event in histories[index]:
            append(target, event)
            assert list(scan_tokens(config))
        target.unlink()
    assert [r["input"] for r in read_token_slices(config)] == [80, 50, 30]
    assert token_progress(config, agent="codex")["status"] == "complete"


def test_codex_last_only_then_cumulative_recovery(files):
    config, _, path = files
    middle = codex(11, 120, 5, {"input_tokens": 20, "output_tokens": 0})
    del middle["payload"]["info"]["total_token_usage"]
    append(path, codex(3, 100, 4), middle)
    assert list(scan_tokens(config))
    append(path, middle, codex(21, 150, 6))
    assert list(scan_tokens(config))
    append(path, codex(31, 190, 7))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [80, 20, 30, 40]
    assert token_progress(config, agent="codex")["status"] == "complete"


@pytest.mark.parametrize("checkpoint", [False, True])
def test_codex_same_snapshot_gains_last_usage(files, checkpoint):
    config, _, path = files
    append(path, codex(3, 100, 4))
    if checkpoint:
        assert list(scan_tokens(config))
    append(path, codex(3, 100, 4, {"input_tokens": 15, "output_tokens": 2}), codex(11, 150, 6))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [15, 50]


@pytest.mark.parametrize("fork_first", [True, False])
@pytest.mark.parametrize("reset", [True, False])
def test_codex_fork_partial_baseline_and_reset(files, fork_first, reset):
    config, _, path = files
    middle = codex(11, 50, 5, {"input_tokens": 20, "output_tokens": 0})
    if not reset:
        del middle["payload"]["info"]["total_token_usage"]
    final = codex(21, 80 if reset else 150, 6)
    for fork in (fork_first, not fork_first):
        if fork:
            append(path.with_name("fork.jsonl"), middle, final)
        else:
            append(path, codex(3, 100, 4), middle, final)
        assert list(scan_tokens(config))
    append(path, codex(31, 120 if reset else 190, 7))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [80, 20, 30, 40]
    assert token_progress(config, agent="codex")["status"] == "complete"


@pytest.mark.parametrize("background_first", [True, False])
@pytest.mark.parametrize("clock", ["measured_at", "observed_at"])
@pytest.mark.parametrize("minute", [2, 7, None])
def test_codex_window_clock_in_both_imports(files, background_first, clock, minute):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    event = codex(3, 100, 4)
    limits = event["payload"]["rate_limits"]
    limits["primary"][clock] = at(minute) if minute else "bad"
    limits["secondary"] = {"used_percent": 9, "window_minutes": 10080}
    append(path, TURN, event)
    expected = []
    if minute == 2:
        expected.append(("shared", "session_5h", "primary", 300, at(2), at(2), 4, "transcript"))
    if minute is not None:
        expected.append(("shared", "weekly_7d", "secondary", 10080, at(3), at(3), 9, "transcript"))
    for background in (background_first, not background_first):
        if background:
            assert list(scan_tokens(config, now=datetime.fromisoformat(at(6))))
            assert len(read_token_slices(config, agent="codex")) == 1
        else:
            router.usage_show("codex", now=at(6))
        rows = read_quota_history(config, agent="codex")
        assert [(r["pool"], r["window"], r["window_reported"], r["window_minutes"],
                 r["first_measured_at"], r["last_measured_at"], r["used_pct"], r["source"])
                for r in rows] == expected


@pytest.mark.parametrize("background_first", [True, False])
def test_codex_split_window_metadata(files, background_first):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    event = codex(3, 100, 4)
    event["payload"]["info"]["rate_limits"] = {
        "secondary": {"used_percent": 9, "window_minutes": 10080, "observed_at": at(1)},
    }
    event["rate_limits"] = {"tiers": {
        "extra-5h": {"used_percent": 8, "window_minutes": 300, "observed_at": at(2)},
    }}
    append(path, TURN, event)
    previous = None
    for background in (background_first, not background_first):
        if background:
            assert list(scan_tokens(config, now=datetime.fromisoformat(at(6))))
        else:
            router.usage_show("codex", now=at(6))
        rows = read_quota_history(config, agent="codex")
        assert [(r["pool"], r["window"], r["first_measured_at"], r["source"]) for r in rows] == [
            ("shared", "weekly_7d", at(1), "transcript"),
            ("extra", "session_5h", at(2), "transcript"),
            ("shared", "session_5h", at(3), "transcript"),
        ]
        metadata = [{k: v for k, v in row.items() if k != "id"} for row in rows]
        if previous:
            assert metadata == previous
        previous = metadata


def test_codex_malformed_limit_container_preserves_valid_siblings(files):
    config, _, path = files
    event = codex(3, 100, 4)
    event["rate_limits"] = "bad"
    append(path, TURN, event)
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(6))))
    assert token_progress(config, agent="codex")["unread"] == 1
    assert len(read_token_slices(config, agent="codex")) == 1
    rows = read_quota_history(config, agent="codex")
    assert [(r["first_measured_at"], r["used_pct"]) for r in rows] == [(at(3), 4)]
    Router(state_directory=config.state_root).usage_show("codex", now=at(6))
    assert [(r["first_measured_at"], r["used_pct"]) for r in read_quota_history(config)] == [(at(3), 4)]


@pytest.mark.parametrize("kind", ["root", "directory", "file", "dangling", "pipe"])
def test_skipped_transcript_prevents_complete_snapshot(files, tmp_path, kind):
    from agroute.token_ledger import read_token_snapshot

    config, _, path = files
    append(path, TURN, codex(3, 100, 4))
    hidden = append(tmp_path / "hidden" / "secret.jsonl", TURN, codex(11, 200, 5))
    if kind == "root":
        (path.parent.parent / "archived_sessions").symlink_to(hidden.parent)
    elif kind == "directory":
        (path.parent / "nested").symlink_to(hidden.parent)
    elif kind == "pipe":
        os.mkfifo(path.parent / "pipe.jsonl")
    else:
        (path.parent / "link.jsonl").symlink_to(hidden if kind == "file" else tmp_path / "missing")
    assert list(scan_tokens(config))
    progress, rows = read_token_snapshot(config, agent="codex")
    assert [row["input"] for row in rows] == [80]
    assert (progress["status"], progress["files_unreadable"]) == ("incomplete", 1)


@pytest.mark.parametrize("where", ["claude", "session_meta", "turn_context", "info", "payload", "last", "total"])
@pytest.mark.parametrize("field", ["model", "speed", "service_tier"])
def test_damaged_explicit_label_prevents_complete_snapshot(files, where, field):
    from agroute.token_ledger import read_token_snapshot

    config, path, other = files
    invalid = "priority/fast"
    if where == "claude":
        event = claude()
        message = event["message"]
        (message if field == "model" else message["usage"])[field] = invalid
        append(path, event)
    else:
        last = {"input_tokens": 80, "output_tokens": 10}
        event = codex(3, 100, 4, last)
        payload = event["payload"]
        session = {"type": "session_meta", "payload": {field: "default"}}
        turn = {"type": "turn_context", "payload": {}}
        {"session_meta": session["payload"], "turn_context": turn["payload"],
         "info": payload["info"], "payload": payload, "last": last,
         "total": payload["info"]["total_token_usage"]}[where][field] = invalid
        append(other, session, turn, event)
    assert list(scan_tokens(config))
    agent = "claude" if where == "claude" else "codex"
    progress, rows = read_token_snapshot(config, agent=agent)
    assert (progress["status"], progress["unread"]) == ("incomplete", 1)
    assert len(rows) == 1 and rows[0][field] is None
    assert invalid.encode() not in quota_history_path(config).read_bytes()


@pytest.mark.parametrize("background_first", [True, False])
def test_codex_bare_tier_uses_history_window(files, background_first):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    event = codex(3, 100, 4)
    event["payload"]["rate_limits"]["tiers"] = {"extra": {"used_percent": 7, "measured_at": at(2)}}
    append(path, event, *([TURN] * 70))  # Cross a checkpoint after resolving the implicit window.
    for background in (background_first, not background_first):
        if background:
            assert list(scan_tokens(config, now=datetime.fromisoformat(at(6))))
        else:
            router.usage_show("codex", now=at(6))
        if background:
            assert token_progress(config, agent="codex")["status"] == "complete"
        rows = read_quota_history(config, agent="codex", pool="extra")
        assert [(r["window"], r["first_measured_at"], r["source"]) for r in rows] == [
            ("weekly_7d", at(2), "transcript")]


@pytest.mark.parametrize("damage", ["primary", "secondary", "tiers", "tier", "info", "limits"])
def test_codex_unread_nested_container(files, damage):
    config, _, path = files
    event = codex(3, 100, 4)
    payload = event["payload"]
    if damage == "info":
        payload["info"] = []
    elif damage == "tier":
        payload["rate_limits"]["tiers"] = {"extra": []}
    elif damage == "limits":
        event["rate_limits"] = []
    else:
        payload["rate_limits"][damage] = "invalid"
        if damage == "primary":
            payload["rate_limits"]["secondary"] = {"used_percent": 4}
    append(path, TURN, event)
    assert list(scan_tokens(config))
    assert token_progress(config, agent="codex")["unread"] == 1
    assert len(read_token_slices(config, agent="codex")) == int(damage != "info")
    assert [r["used_pct"] for r in read_quota_history(config)] == [4]


@pytest.mark.parametrize("session_first", [True, False])
@pytest.mark.parametrize("archived", [True, False])
def test_archived_bare_tier_keeps_original_window(files, session_first, archived):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    if session_first:
        router.usage_set("codex", tier="extra-5h", tier_used_pct=5, now=at(1))
    event = codex(3, 100, 4)
    event["payload"]["rate_limits"]["tiers"] = {"extra": {"used_percent": 7, "measured_at": at(2)}}
    append(path.parent.parent / "archived_sessions/original.jsonl" if archived else path, event)
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(4))))
    window = "session_5h" if session_first else "weekly_7d"
    tier = "extra-weekly" if session_first else "extra-5h"
    router.usage_set("codex", tier=tier, tier_used_pct=9, now=at(6))
    before = read_quota_history(config, agent="codex", pool="extra")
    assert any(r["used_pct"] == 9 and r["window"] != window for r in before)
    assert [(r["window"], r["first_measured_at"]) for r in before if r["used_pct"] == 7] == [(window, at(2))]
    append(path.parent.parent / "archived_sessions/copy.jsonl", event)
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(7))))
    assert read_quota_history(config, agent="codex", pool="extra") == before
    router.usage_clear("codex")
    cleared = read_quota_history(config, agent="codex", pool="extra")
    assert any(not r["present"] for r in cleared)
    append(path.parent.parent / "archived_sessions/replay.jsonl", event)
    assert list(scan_tokens(config))
    assert read_quota_history(config, agent="codex", pool="extra") == cleared


def test_explicit_windows_at_same_time_remain_distinct(files):
    config, _, path = files
    event = codex(3, 100, 4)
    event["payload"]["rate_limits"]["tiers"] = {
        name: {"used_percent": 7, "measured_at": at(2)} for name in ("extra-weekly", "extra-5h")
    }
    append(path, event, event)
    assert list(scan_tokens(config))
    rows = read_quota_history(config, agent="codex", pool="extra")
    assert sorted((r["window"], r["used_pct"]) for r in rows) == [("session_5h", 7), ("weekly_7d", 7)]


@pytest.mark.parametrize("damage", [[], False, 0, "", None, {"ephemeral_5m_input_tokens": False,
                                                          "ephemeral_1h_input_tokens": 10}])
def test_cache_split_retains_total(files, damage):
    config, path, _ = files
    event = claude()
    event["message"]["usage"]["cache_creation"] = damage
    append(path, event)
    assert list(scan_tokens(config))
    progress = token_progress(config, agent="claude")
    assert progress["unread"] == int(damage is not None)
    assert progress["status"] == ("complete" if damage is None else "incomplete")
    row, = read_token_slices(config)
    long = 10 if isinstance(damage, dict) else 0
    assert (row["cache_write"], row["cache_write_5m"], row["cache_write_1h"]) == (17 - long, 0, long)


@pytest.mark.parametrize("key", ["last_token_usage", "total_token_usage"])
@pytest.mark.parametrize("damage", [[], False, 0, "", None, {}, {"input_tokens": False, "output_tokens": 1}])
def test_counter_retains_sibling(files, key, damage):
    config, _, path = files
    event = codex(3, 100, 4, {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10})
    event["payload"]["info"][key] = damage
    append(path, TURN, event, codex(11, 130, 5))
    assert list(scan_tokens(config))
    progress = token_progress(config, agent="codex")
    assert progress["unread"] == int(damage is not None)
    assert progress["status"] == ("complete" if damage is None else "incomplete")
    assert [(r["input"], r["cache_read"], r["output"]) for r in read_token_slices(config)] == [
        (80, 20, 10), (30, 0, 0)]
    assert [r["used_pct"] for r in read_quota_history(config)] == [4, 5]


@pytest.mark.parametrize("value", [False, 0, [], "", None])
def test_repeated_counter_validates_service_label(files, value):
    config, _, path = files
    repeat = codex(4, 100, 5)
    repeat["payload"]["info"]["service_tier"] = value
    append(path, TURN, codex(3, 100, 4), repeat)
    assert list(scan_tokens(config))
    assert token_progress(config, agent="codex")["unread"] == int(value is not None)
    row, = read_token_slices(config)
    assert (row["input"], row["service_tier"]) == (80, "priority")


@pytest.mark.parametrize("original_positions", [None, *combinations(range(5), 2)])
@pytest.mark.parametrize("last_only", [False, True])
def test_codex_out_of_order_explicit(files, original_positions, last_only):
    config, _, path = files
    a = codex(3, 100, 4, {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10})
    if last_only:
        del a["payload"]["info"]["total_token_usage"]
    b = codex(11, 150, 5, {"input_tokens": 50, "output_tokens": 0})
    c = codex(21, 180, 6)
    fork = path.with_name("fork.jsonl")
    if original_positions is None:
        append(fork, b, a, c)
        assert list(scan_tokens(config))
        append(path, a, b)
        assert list(scan_tokens(config))
    else:
        # All interleavings preserving each file's own order.
        original, copied = iter((a, b)), iter((b, a, c))
        for index in range(5):
            if index in original_positions:
                append(path, next(original))
            else:
                append(fork, next(copied))
            assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [80, 50, 30]
    assert token_progress(config, agent="codex")["status"] == "complete"


def test_codex_out_of_order_ambiguous(files):
    config, _, path = files
    append(path, codex(11, 150, 5), codex(3, 200, 4), codex(21, 180, 6))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [130, 30]
    assert token_progress(config, agent="codex")["unread"] == 1


@pytest.mark.parametrize("reset", [True, False])
def test_codex_tied_time_uses_file_order(files, reset):
    config, _, path = files
    a = codex(3, 100, 4)
    b = codex(3, 50 if reset else 150, 5, {"input_tokens": 20 if reset else 50, "output_tokens": 0})
    append(path.with_name("fork.jsonl"), b)
    assert list(scan_tokens(config))
    append(path, a, b)
    assert list(scan_tokens(config))
    append(path, a, codex(21, 80 if reset else 180, 6))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [100 if reset else 130, 30]
    assert token_progress(config, agent="codex")["status"] == "complete"


def test_codex_older_copy_enriches_metadata(files):
    config, _, path = files
    a = codex(3, 100, 4)
    append(path, a, codex(11, 150, 5))
    assert list(scan_tokens(config))
    a["payload"]["info"]["model"] = "gpt-5.4"
    append(path, a, codex(21, 180, 6))
    assert list(scan_tokens(config))
    assert [(r["input"], r["model"]) for r in read_token_slices(config)] == [
        (80, "gpt-5.4"), (50, None), (30, None)]


def test_codex_many_tied_counters_across_batches(files):
    config, _, path = files
    append(path, *(codex(3, value, 4) for value in range(100, 170)), codex(3, 120, 4), codex(21, 180, 6))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [149, 11]
    assert token_progress(config, agent="codex")["status"] == "complete"


def test_codex_reset_between_equal_totals(files):
    config, _, path = files
    late = codex(6, 50, 5, {"input_tokens": 20, "output_tokens": 0})
    append(path, codex(3, 100, 4), codex(11, 100, 5), late, codex(21, 130, 6))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [100, 50, 30]


@pytest.mark.parametrize("order", list(permutations(range(4))))
@pytest.mark.parametrize("middle", ["explicit", "implicit", "last-only"])
def test_codex_split_inferred_delta(files, order, middle):
    config, _, path = files
    b = codex(11, 150, 5, {"input_tokens": 50, "output_tokens": 0})
    if middle == "last-only":
        del b["payload"]["info"]["total_token_usage"]
    elif middle == "implicit":
        del b["payload"]["info"]["last_token_usage"]
    events = [codex(3, 100, 4), b, codex(21, 180, 6), codex(31, 210, 7)]
    for i in order:
        append(path, events[i])
        assert list(scan_tokens(config))
    expected = [(80, 20, 10), (50, 0, 0), (30, 0, 0), (30, 0, 0)]
    for target in (path, path.with_name("fork.jsonl")):
        assert [(r["input"], r["cache_read"], r["output"]) for r in read_token_slices(config)] == expected
        assert token_progress(config, agent="codex")["status"] == "complete"
        append(target, *events)
        assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [80, 50, 30, 30]


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_codex_late_reset_replaces_stale_estimate(files, order):
    config, _, path = files
    events = [codex(3, 100, 4), codex(11, 50, 5, {"input_tokens": 20, "output_tokens": 0}),
              codex(21, 130, 6)]
    for index in order:
        append(path, events[index])
        assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [80, 20, 80]
    assert token_progress(config, agent="codex")["status"] == "complete"


@pytest.mark.parametrize("fork_first", [True, False])
def test_codex_incomplete_fork_misses_reset(files, fork_first):
    config, _, path = files
    a, repeat = codex(3, 100, 4), codex(21, 100, 6)
    reset = codex(11, 50, 5, {"input_tokens": 20, "output_tokens": 0})
    for fork in (fork_first, not fork_first):
        if fork:
            append(path.with_name("fork.jsonl"), a, repeat)
        else:
            append(path, a, repeat, reset)
        assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [80, 20, 50]
    assert token_progress(config, agent="codex")["status"] == "complete"


@pytest.mark.parametrize("length", [1024, 1025])
def test_codex_bounded_gap_and_late_split(files, length):
    config, _, path = files
    records = []
    for index in range(length):
        record = codex(3, 100, 4, {"input_tokens": 1, "output_tokens": 0})
        record["timestamp"] = at(4, 2 * index + 1)
        del record["payload"]["info"]["total_token_usage"], record["payload"]["rate_limits"]
        records.append(record)
    append(path, codex(3, 100, 4), *records, codex(45, 100 + length + 30, 6))
    assert list(scan_tokens(config))
    assert token_progress(config, agent="codex")["unread"] == int(length > 1024)
    assert sum(row["input"] for row in read_token_slices(config)) == 80 + length + (30 if length == 1024 else 0)
    append(path, codex(14, 400, 5))
    assert list(scan_tokens(config))
    assert token_progress(config, agent="codex")["status"] == "complete"
    assert sum(row["input"] for row in read_token_slices(config)) == 80 + length + 30


def test_codex_older_implicit_before_first_total(files):
    config, _, path = files
    append(path, codex(11, 150, 5), codex(3, 80, 4), codex(21, 180, 6))
    assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [60, 70, 30]
    assert token_progress(config, agent="codex")["status"] == "complete"


@pytest.mark.parametrize("order", list(permutations(range(4))))
@pytest.mark.parametrize("last_only", [False, True])
def test_codex_late_baseline_across_unread_total(files, order, last_only):
    config, _, path = files
    middle = codex(11, 120, 5)
    if last_only:
        middle["payload"]["info"] = {"last_token_usage": {"input_tokens": 20, "output_tokens": 0}}
    events = [codex(3, 100, 4), middle, codex(21, 200, 6), codex(31, 150, 7)]
    for index in order:
        append(path, events[index])
        assert list(scan_tokens(config))
    for replay in (False, True):
        if replay:
            append(path, *events)
            assert list(scan_tokens(config))
        assert [(r["start"], r["input"]) for r in read_token_slices(config)] == [
            (at(), 80), (at(10), 20), (at(30), 30)]
        assert token_progress(config, agent="codex")["unread"] == 1


@pytest.mark.parametrize("partial", [0, 23])
def test_observed_shrink_resets_generation_before_complete_record(files, partial):
    config, _, path = files
    append(path, TURN, codex(3, 100, 4))
    assert list(scan_tokens(config))
    size = path.stat().st_size
    replacement = json.dumps(codex(21, 130, 6)).encode().ljust(size - 1) + b"\n"
    path.write_bytes(replacement[:partial])
    list(scan_tokens(config))
    progress = token_progress(config, agent="codex")
    assert (progress["bytes_read"], progress["bytes_total"]) == (0, partial)
    with path.open("ab") as stream:
        stream.write(replacement[partial:])
    list(scan_tokens(config))
    assert [(r["model"], r["input"]) for r in read_token_slices(config)] == [
        ("gpt-5.4", 80), (None, 110)]
    assert token_progress(config, agent="codex")["status"] == "complete"
    assert not list(scan_tokens(config))


@pytest.mark.parametrize("fork_first", [True, False])
@pytest.mark.parametrize("order", ["together", "checkpoint", "late-reset"])
@pytest.mark.parametrize("total", [100, 130])
def test_tied_reset_in_longer_history(files, fork_first, order, total):
    config, _, path = files
    a = codex(3, 100, 4)
    b = codex(3, 50, 5, {"input_tokens": 20, "output_tokens": 0})
    c = codex(21, total, 6)
    for fork in (fork_first, not fork_first):
        target = path.with_name("fork.jsonl") if fork else path
        if fork:
            # Padding and replays are no evidence of extra counter history.
            append(target, b" " * 512 + json.dumps(a).encode(), a, a, c)
        elif order == "together":
            append(target, a, b, c)
        else:
            first, second = (c, b) if order == "late-reset" else (b, c)
            append(target, a, first)
            assert list(scan_tokens(config))
            append(target, second)
        assert list(scan_tokens(config))
    assert [r["input"] for r in read_token_slices(config)] == [100, total - 50]
    assert token_progress(config, agent="codex")["status"] == "complete"
    assert not list(scan_tokens(config))


def test_shrink_does_not_rewind_concurrent_checkpoint(files, monkeypatch):
    from agroute import token_ledger

    config, _, path = files
    append(path, TURN, codex(3, 100, 4), b"{")
    assert list(scan_tokens(config))
    path.write_bytes(b"")
    cursor = token_ledger._cursor

    def refill_after_inventory(db, key):
        old = cursor(db, key)
        monkeypatch.setattr(token_ledger, "_cursor", cursor)
        list(scan_tokens(config))
        append(path, codex(21, 130, 6), b"{")
        sweep = scan_tokens(config)
        assert next(sweep) == path.stat().st_size
        sweep.close()
        return old

    monkeypatch.setattr(token_ledger, "_cursor", refill_after_inventory)
    assert not list(scan_tokens(config))
    assert not list(scan_tokens(config))
    assert token_progress(config, agent="codex")["unread"] == 2
    assert [r["input"] for r in read_token_slices(config)] == [80, 110]


def test_stale_file_size_does_not_rewind_newer_checkpoint(files, monkeypatch):
    from agroute import token_ledger

    config, _, path = files
    append(path, TURN, codex(3, 100, 4))
    assert list(scan_tokens(config))
    path.write_bytes(b"")
    inventory = token_ledger._files

    def refill_before_cursor(root, failed):
        for item in inventory(root, failed):
            monkeypatch.setattr(token_ledger, "_files", inventory)
            list(scan_tokens(config))
            append(path, codex(21, 130, 6), b"{")
            assert list(scan_tokens(config))
            yield item

    monkeypatch.setattr(token_ledger, "_files", refill_before_cursor)
    list(scan_tokens(config))
    assert not list(scan_tokens(config))
    assert token_progress(config, agent="codex")["unread"] == 1
    assert [r["input"] for r in read_token_slices(config)] == [80, 110]


@pytest.mark.parametrize("zero_first", [True, False])
def test_claude_zero_fragment_across_checkpoints(files, zero_first):
    from agroute.token_ledger import read_token_snapshot

    config, path, _ = files
    zero = claude(minute=9)
    zero["message"]["usage"] = dict(input_tokens=0, output_tokens=0, speed="fast", service_tier="standard")
    work = claude(minute=11)
    work["message"]["usage"] = dict(input_tokens=30, output_tokens=7)
    first, second = (zero, work) if zero_first else (work, zero)
    append(path, first)
    assert list(scan_tokens(config))
    progress, rows = read_token_snapshot(config, agent="claude")
    if zero_first:
        assert progress["status"] == "not measured"
        assert progress["first_at"] is progress["last_at"] is None
        assert rows == read_token_slices(config) == []
        data = quota_history_path(config).read_bytes()
        assert b"sensitive" not in data and b"message-private" not in data
    else:
        assert progress["first_at"] == at(11)
        assert rows[0]["speed"] is None

    append(path, second)
    assert list(scan_tokens(config))
    assert not list(scan_tokens(config))
    progress, rows = read_token_snapshot(config, agent="claude")
    assert progress["status"] == "complete"
    assert progress["first_at"] == progress["last_at"] == at(9)
    assert rows == [dict(start=at(), first_at=at(9), last_at=at(9), agent="claude", model="claude-opus-4-6",
                         login=None, speed="fast", service_tier="standard", input=30, output=7, cache_read=0,
                         cache_write=0, cache_write_5m=0, cache_write_1h=0)]


@pytest.mark.parametrize("labelled_first", [True, False])
def test_codex_late_reset_recovers_fork_labels(files, labelled_first):
    config, _, path = files
    fork = path.with_name("fork.jsonl")
    turn = dict(TURN, payload=dict(TURN["payload"], speed="fast"))
    for labelled in (labelled_first, not labelled_first):
        append(fork if labelled else path, *([turn] if labelled else []),
               codex(3, 100, 4), codex(21, 100, 6))
        assert list(scan_tokens(config))
    assert [row["input"] for row in read_token_slices(config)] == [80]
    fork.unlink()
    append(path, codex(11, 50, 5, {"input_tokens": 20, "output_tokens": 0}))
    assert list(scan_tokens(config))
    assert not list(scan_tokens(config))
    assert [(r["first_at"], r["input"], r["model"], r["speed"], r["service_tier"])
            for r in read_token_slices(config)] == [
        (at(3), 80, "gpt-5.4", "fast", "priority"),
        (at(11), 20, None, None, None),
        (at(21), 50, "gpt-5.4", "fast", "priority")]


@pytest.mark.parametrize("model_first", [True, False])
def test_codex_split_fork_labels_survive_repeated_total(files, model_first):
    config, _, path = files
    for model in (model_first, not model_first):
        labels = {"model": "gpt-5.4"} if model else {"speed": "fast", "service_tier": "priority"}
        append(path.with_name(f"{model}.jsonl"), dict(TURN, payload=labels),
               codex(3, 100, 4), codex(21, 100, 6))
        assert list(scan_tokens(config))
    append(path, codex(3, 100, 4), codex(21, 100, 6),
           codex(11, 50, 5, {"input_tokens": 20, "output_tokens": 0}))
    assert list(scan_tokens(config))
    assert [(r["input"], r["model"], r["speed"], r["service_tier"])
            for r in read_token_slices(config, since=at(20))] == [(50, "gpt-5.4", "fast", "priority")]


@pytest.mark.parametrize("kind", ["turn_context", "session_meta"])
@pytest.mark.parametrize("background_first", [True, False])
@pytest.mark.parametrize("location", ["event", "payload", "info"])
def test_codex_context_quota(files, kind, background_first, location):
    config, _, path = files
    router = Router(state_directory=config.state_root)
    payload = dict(TURN["payload"], info={})
    event = {"type": kind, "timestamp": at(2), "payload": payload}
    source = {"event": event, "payload": payload, "info": payload["info"]}[location]
    source["rate_limits"] = {
        "primary": {"used_percent": 3, "window_minutes": 300},
        "secondary": {"used_percent": 9, "observed_at": at(1)},
    }
    append(path, event, codex(3, 100, 4))
    if not background_first:
        router.usage_show("codex", now=at(6))
    assert list(scan_tokens(config, now=datetime.fromisoformat(at(6))))
    if background_first:
        router.usage_show("codex", now=at(6))
    rows = read_quota_history(config, agent="codex")
    assert [(r["window"], r["first_measured_at"], r["used_pct"]) for r in rows] == [
        ("weekly_7d", at(1), 9), ("session_5h", at(2), 3), ("session_5h", at(3), 4)]
    assert token_progress(config, agent="codex")["unread"] == 0
    assert [(r["model"], r["input"]) for r in read_token_slices(config)] == [("gpt-5.4", 80)]


@pytest.mark.parametrize("damage", [{"info": []}, {"info": {"rate_limits": {"secondary": []}}}])
def test_codex_context_quota_survives_nested_damage(files, damage):
    config, _, path = files
    event = dict(TURN, timestamp=at(2), payload={**TURN["payload"], **damage},
                 rate_limits={"primary": {"used_percent": 3}})
    append(path, event, codex(3, 100, 4))
    assert list(scan_tokens(config))
    assert [r["used_pct"] for r in read_quota_history(config)] == [3, 4]
    assert token_progress(config, agent="codex")["unread"] == 1
    assert read_token_slices(config)[0]["model"] == "gpt-5.4"
