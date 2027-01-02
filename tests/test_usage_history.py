"""Synthetic, isolated quota readings and local responses through public entry points."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

import pytest

from agroute import Router, cli
from agroute.token_ledger import scan_tokens


def at(minutes):
    return (datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def router(tmp_path):
    return Router(state_directory=tmp_path / "state")


def work(minute, credit, model="claude-opus-4-6", speed="standard", tier="standard"):
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "test" / "example.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    message = dict(id=f"response-{minute}", model=model, usage=dict(
        input_tokens=round(credit * 200_000), output_tokens=0, speed=speed, service_tier=tier))
    with path.open("a") as stream:
        print(json.dumps(dict(timestamp=at(minute), type="assistant", message=message)), file=stream)


def period(router, start, credit, points=10, **kwargs):
    for offset, pct in [(0, 10), (20, 10 + points)]:
        router.usage_set("claude", session_used_pct=pct, session_reset_at=at(start+300), now=at(start+offset))
    work(start+10, credit, **kwargs)


def history(router, capsys, *flags, structured=True):
    args = ["--state-dir", str(router.config.state_root), "usage", "history", *flags]
    assert cli.main(args + (["--json"] if structured else [])) == 0
    out = capsys.readouterr().out
    return json.loads(out) if structured else out


def test_report_arithmetic_and_cli_read_only(router, capsys):
    period(router, 0, 50)
    list(scan_tokens(router.config))
    root = router.config.state_root

    def snapshot():
        return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    before = snapshot()
    row, = history(router, capsys, "--agent", "claude", "--window", "5h")["periods"]
    assert row["credit_usd"] == 50
    assert row["used_points"] == 10
    assert row["full_usd"] == 500
    assert round(row["low_usd"], 2) == 454.55
    assert round(row["high_usd"], 2) == 555.56
    assert history(router, capsys, "--window", "7d")["periods"] == []
    assert history(router, capsys, "--agent", "codex")["periods"] == []
    text = history(router, capsys, structured=False)
    assert "500.00" in text and "another machine" in text
    assert snapshot() == before


def test_concurrent_windows_and_events(router, capsys):
    for minute, pct, plan, reset in [(0, 5, "plus", 280), (20, 40, "plus", 280),
                                     (30, 2, "plus", 325), (40, 3, "pro", 325)]:
        router.usage_ingest("codex", json.dumps({"rate_limits": {
            "primary": {"used_percent": pct, "window_minutes": 300, "reset_at": at(reset)},
            "secondary": {"used_percent": 10 + minute} if minute < 30 else None,
            "plan_type": plan}}), now=at(minute))
    report = history(router, capsys)
    assert {row["event"] for row in report["events"]} >= {"early reset", "window absent", "plan changed"}
    assert [row["used_points"] for row in report["periods"] if row["window"] == "weekly_7d"] == [20]
    assert {row["result"] for row in report["periods"]} == {"not measured"}
    session = history(router, capsys, "--window", "5h")
    assert len(session["periods"]) == 3
    assert "window absent" not in {row["event"] for row in session["events"]}


def test_progress_and_empty(router):
    from agroute.usage_history import read_usage_history

    config = router.config
    report = read_usage_history(config)
    assert report["periods"] == report["events"] == []
    assert not config.state_root.exists()
    period(router, 0, 50)
    progress = []
    read_usage_history(config, progress=lambda done, total: progress.append((done, total)))
    assert progress == [(0, 1), (1, 1)]

    def cancel(done, total):
        raise InterruptedError

    with pytest.raises(InterruptedError):
        read_usage_history(config, progress=cancel)


def test_slice_edges_and_unpriced_tokens(router, capsys):
    period(router, 0, 50, 50)
    work(0, 100)
    work(20, 50)
    work(300, 1)
    work(301, 2)
    period(router, 300, 100, 50)
    period(router, 600, 50, 50)
    work(611, 50, model="unlisted")
    list(scan_tokens(router.config))
    unknown, ambiguous, clean = history(router, capsys)["periods"]
    assert clean["credit_usd"] == 100
    assert unknown["unpriced_pct"] == 50
    assert unknown["result"] == ambiguous["result"] == "not enough data"
    assert "slice" in ambiguous["reason"]


@pytest.mark.parametrize("change", [{"speed": "fast"}, {"tier": "priority"}, {"model": "claude-sonnet-4-6"}])
def test_model_mix_and_recovery(router, capsys, change):
    for i, credit in enumerate([250, 250, 125, 250, 375]):
        period(router, 300*i, credit, 50)
    period(router, 1500, 125, 50, **change)
    list(scan_tokens(router.config))
    rows = history(router, capsys)["periods"][::-1]
    assert [r["result"] for r in rows] == [
        "not enough data", "same", "lower", "same", "higher", "other models"]
    assert [r["change_pct"] for r in rows[1:5]] == pytest.approx([0, -50, 0, 50])
    assert rows[-1]["change_pct"] is None
    assert all(r["reason"] for r in rows)
    assert "lower -50.0%" in history(router, capsys, structured=False)


def test_login_isolation(router, capsys, tmp_path, monkeypatch):
    period(router, 0, 100, 50)
    list(scan_tokens(router.config))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "second"))
    period(router, 300, 200, 50)
    list(scan_tokens(router.config))
    latest, first = history(router, capsys)["periods"]
    assert latest["login"] != first["login"]
    assert latest["baseline_usd"] is None
    assert [latest["credit_usd"], first["credit_usd"]] == [200, 100]


def test_incomplete_and_stale_sweep(router, capsys):
    period(router, 0, 100, 50)
    list(scan_tokens(router.config, now=datetime.fromisoformat(at(15))))
    row, = history(router, capsys)["periods"]
    assert "predates" in row["reason"]
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "test" / "bad.jsonl"
    path.write_text("broken\n")
    list(scan_tokens(router.config))
    row, = history(router, capsys)["periods"]
    assert "incomplete" in row["reason"]
    assert row["full_usd"] is None


def test_shared_and_tier_windows(router, capsys):
    for minute, pct in [(0, 10), (20, 60)]:
        router.usage_set("claude", session_used_pct=pct, weekly_used_pct=pct, tier="opus-weekly",
                         tier_used_pct=pct, now=at(minute))
    work(10, 50)
    work(11, 50, model="claude-sonnet-4-6")
    list(scan_tokens(router.config))
    results = history(router, capsys)["periods"]
    assert {(r["pool"], r["window"]): r["credit_usd"] for r in results} == {
        ("shared", "session_5h"): 80, ("shared", "weekly_7d"): 80, ("opus", "weekly_7d"): 50}


def scan_sol_response(router):
    path = Path(os.environ["CODEX_HOME"]) / "sessions" / "a.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    turns = [
        {"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "service_tier": "priority"}},
        {"type": "event_msg", "timestamp": at(18), "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 2_000_000, "cached_input_tokens": 1_000_000,
                                  "output_tokens": 1_000_000, "reasoning_output_tokens": 250_000}}}},
    ]
    path.write_text("".join(json.dumps(event) + "\n" for event in turns))
    list(scan_tokens(router.config))


def test_native_dotted_pool(router, capsys):
    for minute, pct in [(5, 10), (20, 60)]:
        primary = {"usedPercent": pct, "windowDurationMins": 300}
        limits = {"codex": {"primary": primary},
                  "a": {"normalModelSlug": "GPT-6.1-Sol", "primary": primary},
                  "b": {"normalModelSlug": "GPT-6-1-Sol", "primary": primary}}
        router.usage_ingest("codex", json.dumps({"id": 2, "result": {
            "rateLimits": limits["codex"], "rateLimitsByLimitId": limits}}), now=at(minute))
    scan_sol_response(router)
    rows = history(router, capsys)["periods"]
    assert {r["pool"]: r["credit_usd"] for r in rows} == {
        "GPT-6.1-Sol": pytest.approx(12.1), "GPT-6-1-Sol": None, "shared": None}


def test_compressed_run_with_plan_update(tmp_path, capsys):
    config = tmp_path / "agroute.toml"
    config.write_text('[agents.codex]\nplan = "plus"\n')
    router = Router(config, state_directory=tmp_path / "state")
    primary = {"used_percent": 10}
    for minute, limits in [(0, {"plan_type": "plus", "primary": primary}),
                           (5, {"plan_type": "pro", "cooldown_until": at(6)}), (10, {"primary": primary}),
                           (20, {"primary": {"used_percent": 60}})]:
        router.usage_ingest("codex", json.dumps({"rate_limits": limits}), now=at(minute))
    report = history(router, capsys)
    assert [(e["event"], e["at"]) for e in report["events"]] == [("plan changed", at(5))]
    latest, previous = report["periods"]
    assert (latest["plan_reported"], latest["plan_used"], latest["start"], latest["used_points"]) == (
        "pro", "plus-20", at(10), 50)
    assert previous["plan_reported"] == "plus"


@pytest.mark.parametrize("scenario", ["future", "new plan", "overlap"])
def test_codex_current_card_uses_all_categories_and_coalesced_endpoint(router, capsys, scenario):
    for minute, pct in [(0, 10), (15, 60), (20, 60)]:
        router.usage_set("codex", session_used_pct=pct, now=at(minute))
    scan_sol_response(router)
    row, = history(router, capsys)["periods"]
    assert row["end"] == at(20)
    assert row["credit_usd"] == pytest.approx(12.1)
    assert row["mix"][0]["service_tier"] == "priority"
    prior, = history(router, capsys, "--now", at(15))["periods"]
    assert prior["end"] == at(15)
    assert prior["full_usd"] is None

    if scenario == "new plan":
        router.usage_ingest("codex", json.dumps({"rate_limits": {"plan_type": "free"}}), now=at(21))
    start = {"future": 305, "new plan": 22, "overlap": 5}[scenario]
    for minute, pct in [(start, 10), (start + 15, 60)]:
        router.usage_set("codex", tier="sol-5h", tier_used_pct=pct, now=at(minute))
    report = history(router, capsys, "--window", "5h")
    pools = {p["pool"]: p for p in report["periods"]}
    if scenario == "overlap":
        assert pools["sol"]["credit_usd"] == pytest.approx(12.1)
        assert pools["shared"]["full_usd"] is None
    else:
        assert pools["shared"] == row
        if scenario == "new plan":
            assert any(event["event"] == "plan changed" for event in report["events"])


def test_discard_only_ambiguous_endpoints(router, capsys):
    for minute, pct in [(0, 10), (10, 30), (20, 80)]:
        router.usage_set("claude", session_used_pct=pct, now=at(minute))
    work(0, 100)
    work(1, 100)
    work(11, 250)
    list(scan_tokens(router.config))
    row, = history(router, capsys)["periods"]
    assert row["start"] == at(10)
    assert row["used_points"] == 50
    assert row["credit_usd"] == 250


def test_rounding_overlap_and_low_points(router, capsys):
    period(router, 0, 250, 50)
    period(router, 300, 245, 50)
    period(router, 600, 5, 1)
    list(scan_tokens(router.config))
    tiny, overlap, _ = history(router, capsys)["periods"]
    assert overlap["result"] == "same"
    assert "overlap" in overlap["reason"]
    assert tiny["result"] == "not enough data"
    assert tiny["full_usd"] is None


def test_absent_window_and_login_without_tokens(router, capsys):
    router.usage_set("agy", session_used_pct=20, now=at(0))
    router.usage_clear("agy")
    report = history(router, capsys)
    assert report["periods"][0]["result"] == "not measured"
    assert report["events"][0]["event"] == "cleared"


def test_replay_public_script():
    import runpy

    replay = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "replay_usage_history.py"))["replay"]
    periods = [dict(reset_rel_seconds=1000*i, provider="codex", group=1, window="weekly_7d", readings=[[0, 0], [1, 20], [2, 24], [3, 28], [4, 40]],
                    rows=[[j, j, 1, True, amount, 100] for j, amount in enumerate([100, 20, 20, 60], 1)])
               for i in range(3)]
    output = replay(periods + [dict(periods[-1], reset_rel_seconds=2060)])
    assert len(output["evidence"]["candidates"]) == 150
    assert output["training_resets"] == 2
    assert output["observed"] == {"not enough data": 1, "same": 2}
    assert output["groups"] == output["resets"] == 3
    assert output["held_out"]["alerts"] == 0
    assert output["held_out"]["detected"] == {"20": 1, "30": 1, "50": 1}
    assert output["held_out"]["median_points"] == {"20": 8, "30": 4, "50": 4}
    with pytest.raises(ValueError):
        replay(periods[:1])


def test_no_change_from_retracted_counter_within_same_reset(router, capsys):
    for minute, pct in [(0, 10), (20, 65), (30, 60), (60, 100)]:
        router.usage_set("claude", session_used_pct=pct, session_reset_at=at(300), now=at(minute))
    work(10, 275)
    work(40, 20)
    list(scan_tokens(router.config))
    report = history(router, capsys)
    assert len(report["periods"]) == 1
    assert report["periods"][0]["result"] == "not enough data"
    assert report["periods"][0]["full_usd"] is None
    assert "counter" in report["periods"][0]["reason"]
    assert not report["events"]


def test_manual_plan_event_and_duration_at_jitter_boundary(router, capsys):
    for minute, duration, reset in [(0, 300, 300), (20, 300, 301), (40, 280, 301)]:
        router.usage_ingest("codex", json.dumps({"rate_limits": {"plan_type": "plus",
            "primary": {"used_percent": 10+minute, "window_minutes": duration, "reset_at": at(reset)}
        }}), now=at(minute))
    router.usage_ingest("codex", json.dumps({"rate_limits": {"plan_type": "free"}}), now=at(45))
    report = history(router, capsys, "--window", "5h")
    assert len(report["periods"]) == 2
    assert [e["event"] for e in report["events"]] == ["plan changed", "duration changed"]


def test_unknown_service_tier_and_price(router, capsys):
    period(router, 0, 250, 50, tier="unrecognized-tier")
    period(router, 300, 250, 50, model="claude-unknown")
    list(scan_tokens(router.config))
    for row in history(router, capsys)["periods"]:
        assert row["result"] == "not enough data"
        assert row["full_usd"] is None
        assert row["unpriced_pct"] == 100


def test_claude_all_six_price_categories(router, capsys):
    for minute, pct in [(0, 0), (20, 100)]:
        router.usage_set("claude", weekly_used_pct=pct, now=at(minute))
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "x" / "a.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    usage = dict(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_input_tokens=1_000_000,
                 cache_creation_input_tokens=3_000_000,
                 cache_creation=dict(ephemeral_5m_input_tokens=1_000_000, ephemeral_1h_input_tokens=1_000_000))
    path.write_text(json.dumps(dict(type="assistant", timestamp=at(10),
                                   message=dict(id="response", model="claude-opus-4-6", usage=usage)))+"\n")
    list(scan_tokens(router.config))
    row, = history(router, capsys)["periods"]
    assert row["full_usd"] == row["credit_usd"] == 5 + 25 + .5 + 6.25 + 6.25 + 10


def test_price_revision_recomputes_old_periods(router, capsys):
    from agroute.pricing import RATE_CATEGORIES

    period(router, 0, 250, 50, model="new-model")
    period(router, 300, 250, 50, model="wrapper")
    list(scan_tokens(router.config))

    def read(now):
        return history(router, capsys, "--now", at(now))["periods"]

    assert read(500)[1]["unpriced_pct"] == 100
    router.prices_resolve({"models": {
        "new-model": dict(status="priced", provider="anthropic", source="https://example.invalid",
                          rates=dict.fromkeys(RATE_CATEGORIES, 2)),
        "wrapper": dict(status="alias", alias_of="new-model", reason="estimated equivalence")
    }}, now=at(501))
    alias, priced = read(502)
    assert priced["credit_usd"] == 100
    assert priced["unpriced_pct"] == 0
    assert alias["result"] == "not enough data"
    assert alias["unpriced_pct"] == 100


def test_partial_window_report_and_wrong_agent_model(router, capsys):
    router.usage_set("claude", session_used_pct=10, weekly_used_pct=10, now=at(0))
    router.usage_set("claude", session_used_pct=60, now=at(20))
    work(10, 100, model="gpt-6.1-sol")
    list(scan_tokens(router.config))
    report = history(router, capsys)
    assert report["events"] == []
    session, weekly = report["periods"]
    assert session["unpriced_pct"] == 100
    assert weekly["used_points"] == 0
    assert weekly["end"] == at(0)
    assert weekly["reason"] != session["reason"]


def test_no_fictitious_shift_from_one_slow_stretch(router, capsys):
    period(router, 0, 250, 50)
    for minute, pct in [(300, 10), (320, 35), (340, 60)]:
        router.usage_set("claude", session_used_pct=pct, session_reset_at=at(600), now=at(minute))
    work(310, 50)
    work(330, 200)
    list(scan_tokens(router.config))
    recent, old = history(router, capsys)["periods"]
    assert recent["result"] == "same"
    assert recent["baseline_usd"] == old["full_usd"] == 500


def test_weekly_only_login_and_report_thresholds(router, capsys):
    # The second period moves exactly five percent of credit to fast responses.
    for start, credit, fast in [(0, 250, 0), (10080, 190, 10), (20160, 175, 0)]:
        for offset, pct in [(0, 10), (20, 60)]:
            router.usage_set("claude", weekly_used_pct=pct, weekly_reset_at=at(start+10080), now=at(start+offset))
        work(start+10, credit)
        if fast:
            work(start+11, fast, speed="fast")
    list(scan_tokens(router.config))
    report = history(router, capsys)
    small, lower, first = report["periods"]
    assert {row["window"] for row in report["periods"]} == {"weekly_7d"}
    assert history(router, capsys, "--window", "5h")["periods"] == []
    assert first["full_usd"] == 500
    assert lower["result"] == "lower"
    assert lower["change_pct"] == -20
    assert small["baseline_usd"] == 450
    assert small["result"] == "lower"


@pytest.mark.parametrize(("points", "credit", "expected"), [
    (1.9, 1.9, "not enough data"), (2, 2, "lower"),
    (50, 205, "same"), (50, 200, "lower"), (50, 300, "higher")
])
def test_minimum_points_and_materiality(router, capsys, points, credit, expected):
    period(router, 0, 250, 50)
    period(router, 300, credit, points)
    list(scan_tokens(router.config))
    latest, _ = history(router, capsys)["periods"]
    assert latest["result"] == expected


def test_recompute_replay_tables():
    import runpy
    from dataclasses import asdict
    from itertools import product
    from statistics import median

    from agroute.usage_history import _RULE

    tune = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "replay_usage_history.py"))["tune"]
    evidence = json.loads(Path(__file__).with_name("usage_history_scores.json").read_text())
    training, held = evidence["training_pairs"], evidence["held_out_pairs"]
    assert (training, held) == (10, 5)
    grid = list(product([2, 4, 8, 16, 32], [0, 5, 10, 20, 40, 80], [0, 5, 10, 15, 20]))
    winners = []
    for name in ("1", "1.5", "2", "persistence"):
        rows = evidence["persistence" if name == "persistence" else "candidates"]
        assert [tuple(row[:3]) for row in rows] == grid
        weight = 1.5 if name == "persistence" else float(name)
        rule = tune(rows, training, weight)
        evaluation = evidence["evaluations"][name]
        assert asdict(rule) == evaluation["rule"]
        values = list(asdict(rule).values())
        row = next(row for row in rows if row[:3] == values)
        covered, alerts, _, *hits = row[3:]
        misses = 3 * training - sum(hits)
        winners.append((*values, covered, alerts, misses, 4.5 * alerts + misses,
                        evaluation["covered"], evaluation["alerts"]))
        if name == "1.5":
            assert rule == _RULE
            delays = []
            for cut, detected in zip(("20", "30", "50"), hits, strict=True):
                samples = [points for points, count in evaluation["histograms"][cut] for _ in range(count)]
                delays.append((detected, len(samples), held - len(samples), median(samples)))
            assert delays == [(3, 1, 4, 15), (5, 2, 3, 19), (5, 3, 2, 15)]
    assert winners == [
        (2, 40, 20, 8, 4, 9, 27, 5, 2),
        (2, 5, 20, 5, 2, 17, 26, 3, 0),
        (32, 0, 20, 1, 0, 27, 27, 0, 0),
        (32, 0, 20, 1, 0, 27, 27, 0, 0),
    ]


def test_tier_slice_crossing_first_reading_prevents_estimate(router, capsys):
    for minute, pct in [(1, 10), (20, 60)]:
        router.usage_set("claude", tier="opus-weekly", tier_used_pct=pct, now=at(minute))
    work(0, 10)
    work(2, 10)
    work(11, 50)
    list(scan_tokens(router.config))
    row, = history(router, capsys)["periods"]
    assert row["full_usd"] is None
    assert "slice" in row["reason"]


@pytest.mark.parametrize(("credit", "expected"), [
    (0.40, "lower"), (0.60, "higher"),
    (0.400005, "same"), (0.599995, "same"),
])
def test_fractional_materiality(router, capsys, credit, expected):
    period(router, 0, 0.50, 50)
    period(router, 300, credit, 50)
    list(scan_tokens(router.config))
    latest, first = history(router, capsys)["periods"]
    assert latest["baseline_usd"] == first["full_usd"] == 1
    assert latest["full_usd"] == pytest.approx(2 * credit)
    assert latest["result"] == expected
    if expected == "lower":
        text = history(router, capsys, structured=False)
        assert "Measured work per full limit was 20.0% lower" in text
        for cause in ("another machine", "on the web", "other models", "fast mode", "models without a price"):
            assert cause in text


@pytest.mark.parametrize("field", ["plan_reported", "pool", "window", "window_minutes", "login"])
def test_unpaired_periods_have_no_baseline(router, capsys, field, tmp_path, monkeypatch):
    for start, tokens in [(0, 100_000), (300, 50_000)]:
        changed = field if start else None
        if changed == "login":
            monkeypatch.setenv("CODEX_HOME", str(tmp_path / "second"))
        for offset, pct in [(0, 10), (20, 60)]:
            duration = 295 if changed == "window_minutes" else 300
            reading = dict(used_percent=pct, window_minutes=duration, reset_at=at(start + duration))
            limits = {"plan_type": "pro" if changed == "plan_reported" else "plus"}
            if changed == "pool":
                limits["tiers"] = {"sol-5h": reading}
            else:
                # Keep reported minutes fixed even when the named slot changes.
                limits["weekly_7d" if changed == "window" else "session_5h"] = reading
            router.usage_ingest("codex", json.dumps({"rate_limits": limits}), now=at(start + offset))
        path = Path(os.environ["CODEX_HOME"]) / "sessions" / f"{start}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        turns = [
            {"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}},
            {"type": "event_msg", "timestamp": at(start + 10), "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": tokens, "output_tokens": 0}}}},
        ]
        path.write_text("".join(json.dumps(event) + "\n" for event in turns))
        list(scan_tokens(router.config))
    latest, first = history(router, capsys)["periods"]
    keys = ("agent", "login", "plan_reported", "pool", "window", "window_minutes")
    assert [k for k in keys if first[k] != latest[k]] == [field]
    assert first["mix"] == latest["mix"]
    assert first["used_points"] == latest["used_points"] == 50
    assert first["full_usd"] == 2 * latest["full_usd"] > 0
    assert latest["baseline_usd"] is latest["change_pct"] is None
    assert latest["baseline_count"] == 0
    assert latest["reason"] == "No earlier comparable period."


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("case", ["overlap", "change", "mix"])
def test_exact_boundaries(router, capsys, case, offset):
    if case == "overlap":
        period(router, 0, .005, 4)
        period(router, 300, (600 + offset) / 200_000, 4)
        expected = "same" if offset >= 0 else "lower"
    elif case == "change":
        period(router, 0, .175, 50)
        period(router, 300, (28_000 + offset) / 200_000, 50)
        expected = "lower" if offset <= 0 else "same"
    else:
        period(router, 0, .005, 50)
        period(router, 300, 323 / 200_000, 50)
        work(311, (17 + offset) / 200_000, tier="priority")
        expected = "lower" if offset <= 0 else "other models"
    list(scan_tokens(router.config))
    latest, earlier = history(router, capsys)["periods"]
    assert latest["result"] == expected
    if offset == 0:
        if case == "overlap":
            assert earlier["low_usd"] == latest["high_usd"] == .10
        elif case == "change":
            assert latest["change_pct"] == -20
        else:
            assert sorted(m["share_pct"] for m in latest["mix"]) == [5, 95]


def test_exact_replay_boundary():
    import runpy

    replay = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "replay_usage_history.py"))["replay"]
    periods = [dict(reset_rel_seconds=1000*i, provider="claude", group=1, window="session_5h",
                    readings=[[0, 0], [1, 50], [2, 100]],
                    rows=[[j, j, 1, True, cost, round(cost * 200_000)] for j in (1, 2)])
               for i, cost in enumerate([.175, .14])]
    output = replay(periods)
    assert output["rule"]["min_change_pct"] == 20
    assert output["held_out"]["detected"]["20"] == 1
    assert output["observed"] == {"not enough data": 1, "lower": 1}


@pytest.mark.parametrize(("event", "reset", "points"), [
    ("window absent", 300, 30), ("cleared", 301, 30), ("plan changed", 299, 40),
    ("window absent", 302, 30),
])
def test_returning_window_baselines(router, capsys, monkeypatch, event, reset, points):
    def ingest(minute, **limits):
        router.usage_ingest("codex", json.dumps({"rate_limits": limits}), now=at(minute))

    def span(start, first, delta, expiry, credit):
        for minute, pct in [(start, first), (start + 20, first + delta)]:
            ingest(minute, plan_type="plus", primary=dict(used_percent=pct, window_minutes=300,
                                                         reset_at=at(expiry)))
        path = Path(os.environ["CODEX_HOME"]) / "sessions" / f"{start}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        turns = [
            dict(type="turn_context", payload=dict(model="gpt-6.1-sol")),
            dict(type="event_msg", timestamp=at(start + 10), payload=dict(type="token_count", info=dict(
                total_token_usage=dict(input_tokens=credit * 500_000, output_tokens=0)))),
        ]
        path.write_text("".join(json.dumps(turn) + "\n" for turn in turns))

    span(0, 10, 30, 300, 150)
    if event == "cleared":
        with monkeypatch.context() as patch:
            patch.setattr("agroute.usage._now_utc", lambda: datetime.fromisoformat(at(25)))
            router.usage_clear("codex")
    elif event == "plan changed":
        ingest(25, plan_type="pro", primary=dict(used_percent=40, reset_at=at(300)))
    else:
        ingest(25, plan_type="plus", primary=None, secondary=dict(used_percent=5, window_minutes=10080))
    span(30, 40, points, reset, 75)
    span(310, 10, 30, 610, 150)
    list(scan_tokens(router.config))
    report = history(router, capsys, "--window", "5h")
    assert event in {e["event"] for e in report["events"]}
    later, returned, first = [r for r in report["periods"] if r["plan_reported"] == "plus"]
    assert [first["credit_usd"], returned["credit_usd"]] == [150, 75]
    if reset == 302:
        assert returned["change_pct"] == -50
        assert later["baseline_count"] == 2
    else:
        assert returned["result"] == "not enough data"
        assert returned["change_pct"] is None
        assert later["baseline_count"] == 1
        assert later["baseline_usd"] == (500 if points == 30 else 187.5)


@pytest.mark.parametrize("label, bucket, reset", [
    ("Gemini Models", "gemini", 290),
    ("Gemini Models", "gemini", 310),
    ("Claude and GPT models", "3p", 290),
    ("Gemini 4 Argon", "gemini-argon-wtu", 290),
    ("Gemini 4 Argon Preview", "gemini-argon-wtu", 310),
])
def test_agy_pool_identity_across_reports(router, capsys, label, bucket, reset):
    group = dict(name=label, buckets=[dict(window="5h", remaining_fraction=0.9, reset_time=at(290))])
    table = dict(status="SUCCESS", command=dict(name="usage", data=dict(groups=[group])))
    status = {"quota": {bucket + "-5h": dict(remaining_fraction=0.8, reset_time=at(reset))}}
    router.usage_ingest("agy", json.dumps(table), now=at(0))
    router.usage_ingest("agy", json.dumps(status), now=at(1))

    result = history(router, capsys, "--agent", "agy", "--window", "5h")
    events = [(r["event"], r["pool"]) for r in result["events"]]
    periods = [(r["pool"], r["used_points"], r["result"]) for r in result["periods"]]
    if reset == 290:
        assert periods == [(label, 10, "not measured")]
        assert events == []
    else:
        assert events == ([("window absent", label)] if label.endswith("Preview") else [("early reset", bucket)])
        assert periods == [(bucket, 0, "not measured"), (label, 0, "not measured")]


def test_read_usage_history_reports_progress_during_large_load(router):
    from agroute.quota_history import history_writer
    from agroute.usage_history import read_usage_history

    config = router.config
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    reset = (start + timedelta(days=7)).timestamp()
    with history_writer(config) as db:
        rows = [
            (
                "codex", None, "shared", "weekly_7d", "pro", "pro", None, 10080.0,
                float(i % 100), reset,
                (start + timedelta(seconds=i * 10)).timestamp(),
                (start + timedelta(seconds=i * 10)).timestamp(),
                (start + timedelta(seconds=i * 10)).timestamp(),
            )
            for i in range(1200)
        ]
        db.executemany(
            """INSERT INTO quota_readings (
                agent, login, pool, window, plan_reported, plan_used, window_reported,
                window_minutes, used_pct, reset_at, first_measured_at, last_measured_at,
                seen_at, source, present, latest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'transcript', 1, 0)""",
            rows,
        )
        db.commit()

    calls = []
    report = read_usage_history(
        config,
        agent="codex",
        now=start + timedelta(days=1),
        graph=True,
        progress=lambda done, total: calls.append((done, total)),
    )
    assert report["periods"]
    load_calls = [c for c in calls if c[1] == 1200]
    assert len(load_calls) >= 2
    assert load_calls[-1] == (1200, 1200)
    assert calls[-1] == (len(report["periods"]), len(report["periods"]))

    # Cancellation during load aborts immediately before period processing.
    seen = []
    def cancel_on_load(done, total):
        seen.append((done, total))
        raise InterruptedError

    with pytest.raises(InterruptedError):
        read_usage_history(config, agent="codex", now=start + timedelta(days=1), progress=cancel_on_load)
    assert seen == [calls[0]]


def test_early_reset_without_reset_time_moving_and_retraction_distinction(router, capsys):
    # Exact Antigravity scenario 1 from #475: 100.0 -> 0.0 -> 6.41 with unchanged reset_at.
    reset_1 = "2027-01-02T21:51:50Z"
    for ts, used in [
        ("2027-01-01T17:17:05Z", 100.0),
        ("2027-01-01T22:23:39Z", 100.0),
        ("2027-01-01T22:54:32Z", 0.0),
        ("2027-01-01T23:47:07Z", 6.41),
    ]:
        router.usage_ingest("agy", json.dumps({"quota": {
            "gemini-weekly": {"remaining_fraction": round((100 - used) / 100, 6), "reset_time": reset_1}
        }}), now=ts)

    report = history(router, capsys, "--agent", "agy", "--window", "7d", "--now", "2027-01-02T00:00:00Z")
    assert [(e["event"], e["at"]) for e in report["events"]] == [("early reset", "2027-01-01T22:54:32Z")]
    assert "reset before the expected reset time" in report["events"][0]["reason"]
    after, before = report["periods"]
    assert (before["start"], before["end"], before["used_points"]) == (
        "2027-01-01T17:17:05Z", "2027-01-01T22:23:39Z", 0
    )
    assert (after["start"], after["end"], after["used_points"]) == (
        "2027-01-01T22:54:32Z", "2027-01-01T23:47:07Z", pytest.approx(6.41)
    )

    # Exact scenario 2 from #475 (96.6 -> 2.9 used, i.e. 3.4% -> 97.1% left) with priced work across resets
    # so both epochs participate independently as baselines without merging under unchanged reset_at.
    for minute, pct in [(0, 46.6), (20, 96.6), (30, 2.9), (50, 52.9)]:
        router.usage_set("claude", weekly_used_pct=pct, weekly_reset_at=at(10080), now=at(minute))
    work(10, 250)
    work(40, 250)
    list(scan_tokens(router.config))
    claude_report = history(router, capsys, "--agent", "claude", "--window", "7d")
    assert [(e["event"], e["at"]) for e in claude_report["events"]] == [("early reset", at(30))]
    second, first = claude_report["periods"]
    assert (first["used_points"], first["full_usd"], first["result"]) == (50, 500, "not enough data")
    assert (second["used_points"], second["full_usd"], second["baseline_usd"], second["result"]) == (
        50, 500, 500, "same"
    )

    # Boundary around thresholds (using exact decimal differences via Fraction):
    # - 25.0% -> 5.0% resets near zero (`>= 25%` to `<= 5%`), so it splits as an early reset.
    # - 24.9% -> 5.0% and 25.0% -> 5.1% stay below both rules (`drop < 50` and not `>=25% -> <=5%`),
    #   so they stay in one retracted period.
    # - 70.1% -> 20.1% drops by exactly `50` decimal points (`70.1 - 20.1 == 49.99999999999999` in IEEE float),
    #   so exact Fraction comparison splits it as an early reset even when post-reset usage is > 5%.
    # - 70.0% -> 20.1% drops by `49.9` points, staying in one retracted period.
    for index, (before_pct, after_pct) in enumerate([
        (25.0, 5.0),
        (24.9, 5.0),
        (25.0, 5.1),
        (70.1, 20.1),
        (70.0, 20.1),
    ]):
        pool = f"tier-{index}-5h"
        for offset, pct in [(0, 10.0), (10, before_pct), (20, after_pct)]:
            router.usage_set("codex", tier=pool, tier_used_pct=pct, tier_reset_at=at(300), now=at(offset))
    codex_report = history(router, capsys, "--agent", "codex", "--window", "5h")
    codex_events = {e["pool"]: e["event"] for e in codex_report["events"]}
    assert codex_events == {"tier-0": "early reset", "tier-3": "early reset"}
    for pool, count in [("tier-0", 2), ("tier-1", 1), ("tier-2", 1), ("tier-3", 2), ("tier-4", 1)]:
        assert sum(1 for p in codex_report["periods"] if p["pool"] == pool) == count

    # Genuine minor retraction (e.g. 40% -> 25% where counter does not return near 0%
    # or drop by at least half the window) stays retracted in one period without an early reset event.
    for minute, pct in [(600, 10), (620, 40), (630, 25), (650, 50)]:
        router.usage_set("claude", session_used_pct=pct, session_reset_at=at(900), now=at(minute))
    work(610, 150)
    work(640, 125)
    list(scan_tokens(router.config))
    retracted = history(router, capsys, "--agent", "claude", "--window", "5h")
    assert retracted["events"] == []
    assert len(retracted["periods"]) == 1
    assert retracted["periods"][0]["used_points"] is None
    assert "counter fell" in retracted["periods"][0]["reason"].lower()


def test_idle_sliding_reset_at_zero_used_emits_no_spurious_early_reset(router, capsys):
    # 1. Multi-window idle sliding (> 12h of 30m probes on a 5h window at 0% used):
    # reset_at = now + 5h slides across >2 full window durations with zero spurious early resets.
    for probe in range(25):  # 0m .. 720m (12 hours)
        minute = probe * 30
        router.usage_ingest("agy", json.dumps({"quota": {
            "gemini-5h": {"remaining_fraction": 1.0, "reset_time": at(minute + 300)}
        }}), now=at(minute))
    idle_report = history(router, capsys, "--agent", "agy", "--window", "5h")
    assert idle_report["events"] == []
    assert len(idle_report["periods"]) == 1
    assert (idle_report["periods"][0]["start"], idle_report["periods"][0]["end"],
            idle_report["periods"][0]["used_points"]) == (at(0), at(720), 0)

    # 2. Idle-to-active transition (0% -> 15% used) when sliding reset_at anchors forward (reset > old):
    # must NOT emit a spurious early reset and MUST preserve the 0% -> 15% spend delta (15 used_points).
    router.usage_ingest("agy", json.dumps({"quota": {
        "gemini-5h": {"remaining_fraction": 0.85, "reset_time": at(740 + 300)}
    }}), now=at(740))
    anchored_report = history(router, capsys, "--agent", "agy", "--window", "5h")
    assert anchored_report["events"] == []
    assert len(anchored_report["periods"]) == 1
    assert (anchored_report["periods"][0]["start"], anchored_report["periods"][0]["end"],
            anchored_report["periods"][0]["reset_at"], anchored_report["periods"][0]["used_points"]) == (
        at(0), at(740), at(1040), 15
    )

    # 3. Once real usage (> 0%) was recorded in the period, a shifted reset_at before old reset IS an early reset.
    router.usage_ingest("agy", json.dumps({"quota": {
        "gemini-5h": {"remaining_fraction": 1.0, "reset_time": at(755 + 300)}
    }}), now=at(755))
    active_report = history(router, capsys, "--agent", "agy", "--window", "5h")
    assert [(e["event"], e["at"]) for e in active_report["events"]] == [("early reset", at(755))]
    assert len(active_report["periods"]) == 2

    # 4. Conversely, if reset_at moves EARLIER (`reset < old`) on the first positive reading (`0% -> 20%`),
    # it still splits and emits an early reset rather than silently absorbing an earlier deadline.
    router.usage_ingest("agy", json.dumps({"quota": {
        "3p-5h": {"remaining_fraction": 1.0, "reset_time": at(1200)}
    }}), now=at(900))
    router.usage_ingest("agy", json.dumps({"quota": {
        "3p-5h": {"remaining_fraction": 0.80, "reset_time": at(1100)}
    }}), now=at(915))
    earlier_report = history(router, capsys, "--agent", "agy", "--window", "5h")
    events_3p = [(e["event"], e["at"]) for e in earlier_report["events"] if e["pool"] == "3p"]
    assert events_3p == [("early reset", at(915))]
    assert sum(1 for p in earlier_report["periods"] if p["pool"] == "3p") == 2

    # 5. Discarded sliding reset timestamps during idle (even <= 60s apart) do not stay in period["resets"]
    # or chain separate periods in _representatives().
    for step, pct, reset_min in [(0, 0, 200), (1, 0, 201), (2, 50, 203)]:
        router.usage_set("codex", session_used_pct=pct, session_reset_at=at(reset_min), now=at(step))
    from agroute.quota_history import read_quota_history
    from agroute.usage_history import _periods
    codex_periods, _ = _periods(read_quota_history(router.config, agent="codex"), "session_5h")
    shared_session = [p for p in codex_periods if p["pool"] == "shared"]
    assert len(shared_session) == 1
    assert shared_session[0]["resets"] == [datetime.fromisoformat(at(203))]
