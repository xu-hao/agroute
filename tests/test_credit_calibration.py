"""Empirical Bayes 5h and weekly credit-pool ceiling calibration (#41)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time
import tomllib

import pytest
from conftest import write_token_credit

from agroute import AgRouteError, Router
from agroute.cli import main
from agroute.discovery import parse_agy_models_output

HOWHARD_CELL_KEYS = {"model", "effort", "agent", "usd_per_mtok", "rate_card", "credit_budget", "cost_per_credit"}
HOWHARD_BUDGET_KEYS = {"available_credit_usd", "session_5h_remaining_credit_usd", "weekly_7d_remaining_credit_usd"}


def _seed_models() -> None:
    (Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json").write_text(
        json.dumps(
            {
                "format": "agroute-agy-models-cache-v1",
                "fetched_at": time.time(),
                "candidates": parse_agy_models_output(
                    "Fetching available models...\n"
                    "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
                    "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n"
                ),
            }
        ),
        encoding="utf-8",
    )
    claude_cat = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "cache/model-catalog/catalog.json"
    claude_cat.parent.mkdir(parents=True, exist_ok=True)
    claude_cat.write_text(
        json.dumps(
            {
                "catalog": {
                    "config": {
                        "models": [
                            {
                                "id": "claude-sonnet-5-5",
                                "section": "main",
                                "runtime": {"effort_levels": ["high"]},
                            },
                            {
                                "id": "claude-fable-5-2",
                                "section": "main",
                                "runtime": {"family": "fable", "effort_levels": ["high"]},
                            },
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (Path(os.environ["CODEX_HOME"]) / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6.1-sol",
                        "visibility": "list",
                        "priority": 1,
                        "supported_reasoning_levels": [{"effort": "high"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _ingest_agy_tiers(
    router: Router,
    *,
    now: str,
    g5_pct: float,
    g5_reset: str,
    gw_pct: float,
    gw_reset: str,
    p5_pct: float = 10.0,
    p5_reset: str = "2026-11-12T17:00:00Z",
    pw_pct: float = 10.0,
    pw_reset: str = "2026-11-19T12:00:00Z",
) -> None:
    payload = {
        "plan_tier": "pro-20",
        "quota": {
            "gemini-5h": {"used_pct": g5_pct, "reset_at": g5_reset},
            "gemini-weekly": {"used_pct": gw_pct, "reset_at": gw_reset},
            "3p-5h": {"used_pct": p5_pct, "reset_at": p5_reset},
            "3p-weekly": {"used_pct": pw_pct, "reset_at": pw_reset},
        },
    }
    router.usage_ingest("agy", json.dumps(payload), now=now)


def test_unsupported_agent_preserves_historical_shrinkage_and_surfaces_metadata(tmp_path, capsys):
    _seed_models()
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = repo / ".git" / "agroute"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)

    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nplan = "pro-20"\nhost_reserve_pct = 5.0\n',
        encoding="utf-8",
    )
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)

    # Step 1: Anchor initial snapshot at t0 (`pro-20` gemini priors: 5h = $32.0, weekly = $135.0)
    t0 = "2026-11-12T12:00:00Z"
    _ingest_agy_tiers(
        router,
        now=t0,
        g5_pct=10.0,
        g5_reset="2026-11-12T17:00:00Z",
        gw_pct=20.0,
        gw_reset="2026-11-19T12:00:00Z",
    )
    u0 = router.usage_show(agent="agy", now=t0)["agents"]["agy"]
    m0 = u0["models"]["gemini-4-hydrogen-high"]
    assert m0["credit_calibration"]["session_5h"]["prior_credit_usd"] == pytest.approx(32.0)
    assert m0["credit_calibration"]["session_5h"]["calibrated_credit_usd"] == pytest.approx(32.0)
    assert m0["credit_calibration"]["session_5h"]["effective_sample_windows"] == pytest.approx(0.0)
    # cli surface (target): 10% used + 10% base session cutoff reserve -> 80% of 32.0 = 25.6
    assert m0["credit_budget"]["session_5h_remaining_credit_usd"] == pytest.approx(0.80 * 32.0)

    # Seed pre-ledger statistics. No all-session source exists for Antigravity, so a new
    # observation cannot move these totals, even with a plausible increase in both windows.
    from agroute.calibration import read_calibration_store, write_calibration_store

    historical = read_calibration_store(router.config)
    for window, fraction in (("session_5h", 0.05), ("weekly_7d", 0.01)):
        pool = historical["pools"][f"agy:pro-20:gemini:{window}"]
        pool.update(s_credit=3.0, s_frac=fraction, matched_intervals=1)
    write_calibration_store(router.config, historical)

    # Step 2: Record completed howhard execution (3.00 USD quota credit) at 12:10, then probe at 12:15
    # with +5.0% 5h usage (`delta_frac = 0.05`) and +1.0% weekly usage (`delta_frac = 0.01`),
    # plus 120s (<600s) jitter on `reset_at`.
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "exec-agy-1",
            "decision_id": "dec-agy-1",
            "model": "agy/gemini-4-hydrogen-high",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:10:00Z",
            "needed_credit_usd": 3.00,
        },
    )
    t1 = "2026-11-12T12:15:00Z"
    _ingest_agy_tiers(
        router,
        now=t1,
        g5_pct=15.0,
        g5_reset="2026-11-12T17:02:00Z",  # +120s jitter (<600s) -> same window
        gw_pct=21.0,
        gw_reset="2026-11-19T12:01:30Z",  # +90s jitter (<600s) -> same window
    )

    # Expected empirical Bayes shrinkage (`F0 = 0.20`):
    # 5h: (0.20 * 32.0 + 3.00) / (0.20 + 0.05) = 9.40 / 0.25 = 37.6
    # weekly: (0.20 * 135.0 + 3.00) / (0.20 + 0.01) = 30.0 / 0.21 = 142.857143
    expected_5h_total = 37.6
    expected_7d_total = round(30.0 / 0.21, 6)
    # Target (base 10% on 5h, 5% on 7d): 100 - 15 - 10 = 75% on 5h, 100 - 21 - 5 = 74% on 7d
    expected_5h_rem_target = round(0.75 * expected_5h_total, 6)
    expected_7d_rem_target = round(0.74 * expected_7d_total, 6)
    # Host (base + 5% host = 15% on 5h, 10% on 7d): 100 - 15 - 15 = 70% on 5h, 100 - 21 - 10 = 69% on 7d
    expected_5h_rem_host = round(0.70 * expected_5h_total, 6)
    expected_7d_rem_host = round(0.69 * expected_7d_total, 6)

    cal_disk = json.loads((state_dir / "credit_calibration.json").read_text(encoding="utf-8"))
    assert cal_disk["format"] == "agroute-credit-calibration-v2"
    assert cal_disk["pools"]["agy:pro-20:gemini:session_5h"]["matched_intervals"] == 1
    assert cal_disk["pools"]["agy:pro-20:gemini:weekly_7d"]["matched_intervals"] == 1

    # Verify `usage show` surfaces both target/host pool summaries and per-model calibrated totals
    u1 = router.usage_show(agent="agy", now=t1)["agents"]["agy"]
    assert u1["credit_calibration"]["gemini"]["session_5h"]["calibrated_credit_usd"] == pytest.approx(
        expected_5h_total
    )
    assert u1["credit_calibration"]["gemini"]["weekly_7d"]["calibrated_credit_usd"] == pytest.approx(
        expected_7d_total
    )
    assert u1["credit_calibration"]["gemini"]["session_5h"]["reserve_credit_usd"] == pytest.approx(
        0.10 * expected_5h_total
    )
    assert u1["credit_calibration"]["gemini"]["weekly_7d"]["reserve_credit_usd"] == pytest.approx(
        round(0.05 * expected_7d_total, 6)
    )
    assert u1["host_credit_calibration"]["gemini"]["session_5h"]["reserve_credit_usd"] == pytest.approx(
        0.15 * expected_5h_total
    )
    assert u1["host_credit_calibration"]["gemini"]["weekly_7d"]["reserve_credit_usd"] == pytest.approx(
        round(0.10 * expected_7d_total, 6)
    )
    m1 = u1["models"]["gemini-4-hydrogen-high"]
    assert m1["credit_budget"] == {
        "available_credit_usd": min(expected_5h_rem_target, expected_7d_rem_target),
        "session_5h_remaining_credit_usd": expected_5h_rem_target,
        "weekly_7d_remaining_credit_usd": expected_7d_rem_target,
    }

    # Verify `candidates --json` and `inventory` (JSON + TOML) keep strict howhard cell keys
    # while exposing stacked host `credit_calibration` (`10%+5%=15%` 5h, `5%+5%=10%` 7d) at envelope level
    cands_res = router.candidates("agy", include_agents=["agy"], now=t1)
    assert cands_res["credit_calibration"]["agy"]["gemini"]["session_5h"]["matched_intervals"] == 1
    for cell in cands_res["candidates"]:
        assert set(cell) <= HOWHARD_CELL_KEYS
        assert set(cell["credit_budget"]) <= HOWHARD_BUDGET_KEYS
    hyd_cell = next(c for c in cands_res["candidates"] if c["model"] == "agy/gemini-4-hydrogen-high")
    assert hyd_cell["credit_budget"]["session_5h_remaining_credit_usd"] == pytest.approx(expected_5h_rem_host)
    assert hyd_cell["credit_budget"]["weekly_7d_remaining_credit_usd"] == pytest.approx(expected_7d_rem_host)

    assert (
        main(
            [
                "inventory",
                "--host",
                "agy",
                "--include-agents",
                "agy",
                "--config",
                str(cfg),
                "--state-dir",
                str(state_dir),
                "--no-user-config",
                "--now",
                t1,
            ]
        )
        == 0
    )
    inv_toml_raw = capsys.readouterr().out
    assert "# credit_calibration agy.gemini:" in inv_toml_raw
    assert "monthly_cost_usd=" in inv_toml_raw
    assert "weekly_cost_usd=" in inv_toml_raw
    assert "cost_per_credit=" in inv_toml_raw
    assert "available_credit_usd=" in inv_toml_raw
    parsed_toml = tomllib.loads(inv_toml_raw)
    assert parsed_toml["inventories"]["router"] == cands_res["candidates"]


def test_sub_threshold_accumulation_and_window_rollover(tmp_path):
    _seed_models()
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = repo / ".git" / "agroute"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)

    cfg = repo / "agroute.toml"
    cfg.write_text('[agents.codex]\nplan = "plus-20"\nhost_reserve_pct = 0.0\n', encoding="utf-8")
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)

    # `plus-20` codex priors: session_5h_credit_usd = 20.0, weekly_7d_credit_usd = 50.0
    router.usage_set(
        "codex",
        session_used_pct=10.0,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:00:00Z",
    )

    # +0.15% (< 0.25%) does not match yet and keeps `last_snapshot` anchored at 12:00 (`10.0%`)
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "codex-small-1",
            "model": "codex/gpt-6.1-sol",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:04:00Z",
            "cost_usd": 0.05,
        },
    )
    write_token_credit("2026-11-12T12:04:00Z", 0.05)
    router.usage_set(
        "codex",
        session_used_pct=10.15,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:05:00Z",
    )
    u_mid = router.usage_show(agent="codex", now="2026-11-12T12:05:00Z")["agents"]["codex"]
    assert u_mid["credit_calibration"]["shared"]["session_5h"]["matched_intervals"] == 0

    # Another task ($0.07) pushes usage to 10.40% (`delta_used_pct = 0.40 >= 0.25` from 12:00 anchor):
    # total interval cost = 0.05 + 0.07 = 0.12 over `delta_frac = 0.004` -> implied $30.0!
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "codex-small-2",
            "model": "codex/gpt-6.1-sol",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:08:00Z",
            "cost_usd": 0.07,
        },
    )
    write_token_credit("2026-11-12T12:08:00Z", 0.07)
    router.usage_set(
        "codex",
        session_used_pct=10.40,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:10:00Z",
    )
    u_acc = router.usage_show(agent="codex", now="2026-11-12T12:10:00Z")["agents"]["codex"]
    s5_cal = u_acc["credit_calibration"]["shared"]["session_5h"]
    assert s5_cal["matched_intervals"] == 1
    assert s5_cal["calibrated_credit_usd"] == pytest.approx((0.20 * 20.0 + 0.12) / (0.20 + 0.004))

    # Window rollover when `reset_at` advances by >=600s (or `used_pct` drops): must NOT match across reset
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "codex-across-reset",
            "model": "codex/gpt-6.1-sol",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T17:01:00Z",
            "cost_usd": 1.50,
        },
    )
    write_token_credit("2026-11-12T17:01:00Z", 1.50)
    router.usage_set(
        "codex",
        session_used_pct=20.0,  # Higher number, but `reset_at` shifted by +5h (>=600s)!
        session_reset_at="2026-11-12T22:00:00Z",
        now="2026-11-12T17:05:00Z",
    )
    u_roll = router.usage_show(agent="codex", now="2026-11-12T17:05:00Z")["agents"]["codex"]
    assert u_roll["credit_calibration"]["shared"]["session_5h"]["matched_intervals"] == 1


def test_amends_measurement_corrections_and_execution_usage_fallback(tmp_path):
    _seed_models()
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = repo / ".git" / "agroute"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)

    cfg = repo / "agroute.toml"
    cfg.write_text('[agents.claude]\nplan = "pro-20"\nhost_reserve_pct = 0.0\n', encoding="utf-8")
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)

    # `pro-20` claude session_5h_credit_usd prior = 18.0
    router.usage_set(
        "claude",
        session_used_pct=5.0,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:00:00Z",
    )

    # Observation 1: initial pending entry at 12:10 without `cost_usd`, amended at 12:25 with
    # `measurement_corrections.cost_usd = 1.20` (original `observed_at` stays 12:10 inside `(12:00, 12:20]`).
    # Observation 2: `execution_usage` segments carrying `estimated_cost.usd = 0.80` at 12:15.
    _append_jsonl(
        hh_dir / "pending.jsonl",
        {
            "id": "claude-obs-1",
            "model": "claude/claude-sonnet-5-5",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:10:00Z",
        },
    )
    _append_jsonl(
        hh_dir / "pending.jsonl",
        {
            "id": "claude-obs-1-attach",
            "amends": "claude-obs-1",
            "observed_at": "2026-11-12T12:25:00Z",
            "measurement_corrections": {"cost_usd": 1.20, "tokens": 50000},
        },
    )
    _append_jsonl(
        hh_dir / "pending.jsonl",
        {
            "id": "claude-obs-2",
            "model": "claude/claude-sonnet-5-5",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:15:00Z",
            "execution_usage": {
                "provenance": {"completed": True},
                "segments": [{"estimated_cost": {"usd": 0.80}}],
            },
        },
    )

    # Total cost = 2.00 over +10.0% (`delta_frac = 0.10`) -> implied $20.0
    write_token_credit("2026-11-12T12:15:00Z", 2.00, agent="claude")
    router.usage_set(
        "claude",
        session_used_pct=15.0,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:20:00Z",
    )
    s5 = router.usage_show(agent="claude", now="2026-11-12T12:20:00Z")["agents"]["claude"][
        "credit_calibration"
    ]["shared"]["session_5h"]
    assert s5["matched_intervals"] == 1
    assert s5["calibrated_credit_usd"] == pytest.approx((0.20 * 18.0 + 2.00) / (0.20 + 0.10))


def test_a_correction_of_a_correction_counts_in_calibration(tmp_path):
    _seed_models()
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = repo / ".git" / "agroute"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)

    cfg = repo / "agroute.toml"
    cfg.write_text('[agents.claude]\nplan = "pro-20"\nhost_reserve_pct = 0.0\n', encoding="utf-8")
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)

    # The run is graded at 12:10 without a cost; its correction names the grade and carries 0.30, and a
    # correction of that correction carries 1.20. The last correction counts: the run costs 1.20 + 0.80.
    router.usage_set(
        "claude", session_used_pct=5.0, session_reset_at="2026-11-12T17:00:00Z", now="2026-11-12T12:00:00Z",
    )
    _append_jsonl(hh_dir / "pending.jsonl", {
        "id": "claude-obs-1", "model": "claude/claude-sonnet-5-5", "effort": "high",
        "outcome": "clean", "observed_at": "2026-11-12T12:10:00Z",
    })
    _append_jsonl(hh_dir / "pending.jsonl", {
        "id": "claude-obs-1-fix-1", "amends": "claude-obs-1", "observed_at": "2026-11-12T12:20:00Z",
        "measurement_corrections": {"cost_usd": 0.30},
    })
    _append_jsonl(hh_dir / "pending.jsonl", {
        "id": "claude-obs-1-fix-2", "amends": "claude-obs-1-fix-1", "observed_at": "2026-11-12T12:22:00Z",
        "measurement_corrections": {"cost_usd": 1.20},
    })
    _append_jsonl(hh_dir / "pending.jsonl", {
        "id": "claude-obs-2", "model": "claude/claude-sonnet-5-5", "effort": "high",
        "outcome": "clean", "observed_at": "2026-11-12T12:15:00Z",
        "execution_usage": {"provenance": {"completed": True}, "segments": [{"estimated_cost": {"usd": 0.80}}]},
    })

    write_token_credit("2026-11-12T12:15:00Z", 2.00, agent="claude")
    router.usage_set(
        "claude", session_used_pct=15.0, session_reset_at="2026-11-12T17:00:00Z", now="2026-11-12T12:25:00Z",
    )
    shown = router.usage_show(agent="claude", now="2026-11-12T12:25:00Z")
    s5 = shown["agents"]["claude"]["credit_calibration"]["shared"]["session_5h"]
    assert s5["matched_intervals"] == 1
    assert s5["calibrated_credit_usd"] == pytest.approx((0.20 * 18.0 + 2.00) / (0.20 + 0.10))


def test_a_correction_read_before_its_row_counts_in_calibration(tmp_path):
    _seed_models()
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = repo / ".git" / "agroute"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)

    cfg = repo / "agroute.toml"
    cfg.write_text('[agents.claude]\nplan = "pro-20"\nhost_reserve_pct = 0.0\n', encoding="utf-8")
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)

    # outcomes.jsonl is read before pending.jsonl, so the correction comes first. It names the graded row
    # that has no cost; the row is priced by the correction, and the total is 1.20 + 0.80.
    router.usage_set("claude", session_used_pct=5.0, session_reset_at="2026-11-12T17:00:00Z", now="2026-11-12T12:00:00Z")
    _append_jsonl(hh_dir / "outcomes.jsonl", {
        "id": "claude-obs-1-fix", "amends": "claude-obs-1", "observed_at": "2026-11-12T12:25:00Z",
        "measurement_corrections": {"cost_usd": 1.20},
    })
    _append_jsonl(hh_dir / "pending.jsonl", {
        "id": "claude-obs-1", "model": "claude/claude-sonnet-5-5", "effort": "high",
        "outcome": "clean", "observed_at": "2026-11-12T12:10:00Z",
    })
    _append_jsonl(hh_dir / "pending.jsonl", {
        "id": "claude-obs-2", "model": "claude/claude-sonnet-5-5", "effort": "high",
        "outcome": "clean", "observed_at": "2026-11-12T12:15:00Z",
        "execution_usage": {"provenance": {"completed": True}, "segments": [{"estimated_cost": {"usd": 0.80}}]},
    })

    write_token_credit("2026-11-12T12:15:00Z", 2.00, agent="claude")
    router.usage_set("claude", session_used_pct=15.0, session_reset_at="2026-11-12T17:00:00Z", now="2026-11-12T12:30:00Z")
    shown = router.usage_show(agent="claude", now="2026-11-12T12:30:00Z")
    s5 = shown["agents"]["claude"]["credit_calibration"]["shared"]["session_5h"]
    assert s5["matched_intervals"] == 1
    assert s5["calibrated_credit_usd"] == pytest.approx((0.20 * 18.0 + 2.00) / (0.20 + 0.10))


def test_straddling_routes_unpriced_observations_and_outliers_are_skipped(tmp_path):
    _seed_models()
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = repo / ".git" / "agroute"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)

    cfg = repo / "agroute.toml"
    cfg.write_text('[agents.codex]\nplan = "plus-20"\nhost_reserve_pct = 0.0\n', encoding="utf-8")
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)

    router.usage_set(
        "codex",
        session_used_pct=5.0,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:00:00Z",
    )

    # 1. Straddling unobserved route planned at 12:05 -> interval `(12:00, 12:10]` skipped
    router.plan(
        "codex",
        {
            "decision_id": "dec-inflight",
            "chosen": {"model": "codex/gpt-6.1-sol", "effort": "high"},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="inflight work",
        now="2026-11-12T12:05:00Z",
    )
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "obs-other",
            "decision_id": "dec-other",
            "model": "codex/gpt-6.1-sol",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:06:00Z",
            "cost_usd": 1.00,
        },
    )
    write_token_credit("2026-11-12T12:06:00Z", 1.00)
    router.usage_set(
        "codex",
        session_used_pct=10.0,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:10:00Z",
    )
    assert (
        router.usage_show(agent="codex", now="2026-11-12T12:10:00Z")["agents"]["codex"][
            "credit_calibration"
        ]["shared"]["session_5h"]["matched_intervals"]
        == 0
    )

    # Complete the straddling route at 12:12 so later intervals are unblocked, then test:
    # 2. Outlier interval (`$50.0` over `1.0%` -> implied `$5000` > `10 * $20 = $200`) rejected!
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "obs-inflight-done",
            "decision_id": "dec-inflight",
            "model": "codex/gpt-6.1-sol",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:12:00Z",
            "cost_usd": 50.0,
        },
    )
    write_token_credit("2026-11-12T12:12:00Z", 50.00)
    router.usage_set(
        "codex",
        session_used_pct=11.0,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:15:00Z",
    )
    cal_disk = json.loads((state_dir / "credit_calibration.json").read_text(encoding="utf-8"))
    pool = cal_disk["pools"]["codex:plus-20:shared:session_5h"]
    assert pool["matched_intervals"] == 0
    assert pool["rejected_outliers"] == 1

    # 3. Unpriced observation (`cost_usd = None`) in `(12:15, 12:25]` -> skipped cleanly
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "obs-unpriced",
            "decision_id": "dec-unpriced",
            "model": "codex/gpt-6.1-sol",
            "effort": "high",
            "outcome": "clean",
            "observed_at": "2026-11-12T12:20:00Z",
            "cost_usd": None,
        },
    )
    write_token_credit("2026-11-12T12:20:00Z", 1.00)
    router.usage_set(
        "codex",
        session_used_pct=16.0,
        session_reset_at="2026-11-12T17:00:00Z",
        now="2026-11-12T12:25:00Z",
    )
    assert (
        router.usage_show(agent="codex", now="2026-11-12T12:25:00Z")["agents"]["codex"][
            "credit_calibration"
        ]["shared"]["session_5h"]["matched_intervals"]
        == 0
    )


def test_exponential_forgetting_cap_manual_override_and_clear_preservation(tmp_path):
    _seed_models()
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = repo / ".git" / "agroute"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)

    # Explicit manual `session_5h_credit_usd = 42.0` override on `plus-20`, leaving `weekly_7d_credit_usd` ($50 prior) calibrated!
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.codex]\nplan = "plus-20"\nhost_reserve_pct = 0.0\n\n'
        "[agents.codex.credit]\nsession_5h_credit_usd = 42.0\n",
        encoding="utf-8",
    )
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)

    # Feed 6 weekly intervals of +50% each (`3.0` windows > `F_max = 2.0`), with true ceiling $100 ($50 per 50%):
    base_dt = datetime(2026, 11, 12, 3, tzinfo=timezone.utc)
    for window_idx in range(3):
        day_dt = base_dt + timedelta(days=7 * window_idx)
        w_reset = (day_dt + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        s_reset = (day_dt + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_start = day_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        router.usage_set(
            "codex",
            session_used_pct=10.0,
            session_reset_at=s_reset,
            weekly_used_pct=0.0,
            weekly_reset_at=w_reset,
            now=t_start,
        )
        for step in (1, 2):
            obs_time = (day_dt + timedelta(hours=step)).strftime("%Y-%m-%dT%H:%M:%SZ")
            probe_time = (day_dt + timedelta(hours=step, minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            _append_jsonl(
                hh_dir / "outcomes.jsonl",
                {
                    "id": f"codex-w-{window_idx}-{step}",
                    "model": "codex/gpt-6.1-sol",
                    "effort": "high",
                    "outcome": "clean",
                    "observed_at": obs_time,
                    "cost_usd": 50.0,
                },
            )
            write_token_credit(obs_time, 50.0)
            router.usage_set(
                "codex",
                session_used_pct=10.0 + 10.0 * step,
                session_reset_at=s_reset,
                weekly_used_pct=50.0 * step,
                weekly_reset_at=w_reset,
                now=probe_time,
            )

    u = router.usage_show(agent="codex", now="2026-11-26T06:00:00Z")["agents"]["codex"]
    m_cal = u["models"]["gpt-6.1-sol"]["credit_calibration"]

    # Manual `session_5h_credit_usd = 42.0` stays exact and uncalibrated
    assert m_cal["session_5h"]["manual_override"] is True
    assert m_cal["session_5h"]["calibrated_credit_usd"] == pytest.approx(42.0)

    # `weekly_7d` capped at `effective_sample_windows == 2.0` (`F_max = 2.0`) and converged near $100:
    # `(0.20 * 50 + 200) / (0.20 + 2.0) = 210 / 2.2 = 95.454545`
    assert m_cal["weekly_7d"]["manual_override"] is False
    assert m_cal["weekly_7d"]["effective_sample_windows"] == pytest.approx(2.0)
    assert m_cal["weekly_7d"]["matched_intervals"] == 6
    assert m_cal["weekly_7d"]["calibrated_credit_usd"] == pytest.approx(210.0 / 2.2)

    # `usage clear` resets `last_snapshot` while preserving learned `(s_credit, s_frac)`
    router.usage_clear(agent="codex")
    cal_disk = json.loads((state_dir / "credit_calibration.json").read_text(encoding="utf-8"))
    w_pool = cal_disk["pools"]["codex:plus-20:shared:weekly_7d"]
    assert w_pool["last_snapshot"] is None
    assert w_pool["s_frac"] == pytest.approx(2.0)

    # Unclaimed `credit_calibration.json` in a foreign state directory is refused
    foreign = tmp_path / "foreign-state"
    foreign.mkdir()
    (foreign / "credit_calibration.json").write_text("{}", encoding="utf-8")
    with pytest.raises(AgRouteError, match="unclaimed"):
        Router(cfg, project=repo, state_directory=foreign, include_user_config=False)


def test_unplanned_session_cannot_lower_the_weekly_ceiling(tmp_path):
    cfg = tmp_path / "agroute.toml"
    cfg.write_text('[agents.claude]\nplan = "max-20x"\n', encoding="utf-8")
    router = Router(cfg, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    reset = "2026-12-18T12:00:00Z"
    router.usage_set("claude", weekly_used_pct=10, weekly_reset_at=reset, now="2026-12-12T12:00:00Z")
    route = router.plan(
        "claude",
        {
            "decision_id": "planned",
            "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="planned work",
        now="2026-12-12T12:01:00Z",
    )
    # Sonnet output costs 15 USD per million tokens. Both sessions together use
    # 2.25 USD, exactly 0.25% of the 900 USD ceiling. The close covers only 0.75.
    for session, tokens in (("planned", 50_000), ("unplanned", 100_000)):
        _append_jsonl(
            Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "project" / f"{session}.jsonl",
            {
                "type": "assistant",
                "timestamp": "2026-12-12T12:03:00Z",
                "sessionId": session,
                "requestId": f"req-{session}",
                "message": {
                    "id": f"msg-{session}",
                    "model": "claude-sonnet-4-6",
                    "usage": {
                        "input_tokens": 0, "output_tokens": tokens,
                        "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                    },
                },
            },
        )
    router.close_route(route["route_id"], status="done", credit_usd=0.75, now="2026-12-12T12:05:00Z")
    now = "2026-12-12T12:10:00Z"
    router.usage_set("claude", weekly_used_pct=10.25, weekly_reset_at=reset, now=now)
    shown = router.usage_show(agent="claude", now=now)["agents"]["claude"]
    weekly = shown["credit_calibration"]["shared"]["weekly_7d"]
    from agroute.calibration import posterior_ceiling_credit_usd

    assert 0.75 / 0.0025 == 300
    assert posterior_ceiling_credit_usd(900, 0.75, 0.0025) == 892.592593
    assert weekly["calibrated_credit_usd"] == 900.0
    assert weekly["matched_intervals"] == 1
    assert weekly["effective_sample_windows"] == 0.0025
    assert weekly["remaining_credit_usd"] == pytest.approx(900 * (1 - 0.1025) - weekly["reserve_credit_usd"])
    assert weekly["cost_per_credit"] == pytest.approx((200 * 7 / 30) / (900 + 300))


def _coverage_router(tmp_path):
    _seed_models()
    cfg = tmp_path / "agroute.toml"
    cfg.write_text('[agents.codex]\nplan = "plus-20"\n', encoding="utf-8")
    router = Router(cfg, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    router.usage_set("codex", session_used_pct=10, now="2026-12-12T12:02:00Z")
    return router


def _session_pool(router):
    return json.loads((router.config.state_root / "credit_calibration.json").read_text())["pools"][
        "codex:plus-20:shared:session_5h"
    ]


@pytest.mark.parametrize("problem", ["missing", "partial", "unread", "overlap", "short", "left", "right",
                                     "unpriced", "no-model", "priority", "fast", "bad-tier", "bad-speed",
                                     "linked-root", "linked-dir", "linked-file", "stale", "replay", "login"])
def test_unknown_interval_coverage_advances_without_learning(tmp_path, monkeypatch, problem):
    from agroute import token_ledger

    router = _coverage_router(tmp_path)
    route = router.plan("codex", {
        "decision_id": "planned", "chosen": {"model": "codex/gpt-6.1-sol", "effort": "high"},
        "cap_met": True, "needs_review": False,
    }, prompt="planned", now="2026-12-12T12:03:00Z")
    router.close_route(route["route_id"], status="done", credit_usd=1.0, now="2026-12-12T12:05:00Z")
    if problem == "login":
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "another-login"))
    if problem != "missing":
        write_token_credit("2026-12-12T12:04:00Z", 0.5 if problem == "short" else 1.0)
    path = Path(os.environ["CODEX_HOME"]) / "sessions" / "calibration.jsonl"
    if problem == "overlap":
        # Pause the foreground sweep after it has read the old unread count.
        # A second sweep commits both files, leaving the foreground at EOF.
        path.with_name("unplanned.jsonl").write_bytes(b"{\n")
        enumerate_files = token_ledger._files

        def concurrent_scan(root, failed):
            monkeypatch.setattr(token_ledger, "_files", enumerate_files)
            assert list(token_ledger.scan_tokens(router.config, agent="codex"))
            assert token_ledger.token_progress(router.config, agent="codex")["unread"] == 1
            return enumerate_files(root, failed)

        monkeypatch.setattr(token_ledger, "_files", concurrent_scan)
    if problem.startswith("linked-"):
        # A second response lives behind a link outside the transcript roots.
        target = tmp_path / "outside"
        target.mkdir()
        record = target / "unplanned.jsonl"
        record.write_bytes(path.read_bytes().replace(b"12:04:", b"12:06:"))
        if problem == "linked-root":
            (path.parent.parent / "archived_sessions").symlink_to(target, target_is_directory=True)
        elif problem == "linked-dir":
            (path.parent / "other").symlink_to(target, target_is_directory=True)
        else:
            (path.parent / record.name).symlink_to(record)
    if problem in ("partial", "unread"):
        with path.open("ab") as stream:
            stream.write(b"{" if problem == "partial" else b"bad\n")
    if problem in ("left", "right"):
        minute = "02" if problem == "left" else "09"
        write_token_credit(f"2026-12-12T12:{minute}:00Z", 1.0)
    if problem in ("unpriced", "no-model", "priority", "fast", "bad-tier", "bad-speed"):
        info = {"model": "gpt-6.1-sol", "last_token_usage": {"input_tokens": 1, "output_tokens": 2}}
        if problem == "unpriced":
            info["model"] = "not-priced"
        elif problem == "no-model":
            del info["model"]
        elif problem == "bad-tier":
            info["service_tier"] = "priority "
        elif problem == "bad-speed":
            info["speed"] = "fast "
        elif problem == "priority":
            info["service_tier"] = "priority"
        else:
            info["speed"] = "fast"
        _append_jsonl(path, {"timestamp": "2026-12-12T12:06:00Z", "type": "event_msg",
                             "payload": {"type": "token_count", "info": info}})
    end = "2026-12-12T12:08:00Z"
    if problem in ("stale", "replay"):
        # Replaying the same command clock must not reuse an older complete sweep.
        from agroute.quota_history import quota_history_path
        from agroute.source_reads import connect_db

        stamp = datetime.fromisoformat(end) if problem == "replay" else None
        assert list(token_ledger.scan_tokens(router.config, now=stamp))
        write_token_credit("2026-12-12T12:06:00Z", 1)
        with connect_db(quota_history_path(router.config), isolation_level=None) as db:
            db.execute("BEGIN IMMEDIATE")
            router.usage_set("codex", session_used_pct=15, now=end)
            assert token_ledger.token_progress(router.config, agent="codex")["status"] == "complete"
    elif problem == "right":
        # The sweep completes after the later response. It is the reading that splits a slice.
        report = {"timestamp": end, "type": "event_msg", "payload": {
            "type": "token_count", "rate_limits": {"primary": {"used_percent": 15}},
        }}
        router.usage_ingest("codex", json.dumps(report), now="2026-12-12T12:10:00Z")
        assert token_ledger.token_progress(router.config, agent="codex")["status"] == "complete"
    else:
        router.usage_set("codex", session_used_pct=15, now=end)
    if problem.startswith("linked-"):
        rows = token_ledger.read_token_slices(router.config, agent="codex")
        assert sum(row["output"] for row in rows) == 100_000
    if problem == "overlap":
        progress, rows = token_ledger.read_token_snapshot(router.config, agent="codex")
        assert len(rows) == 1
        assert progress["bytes_read"] == progress["bytes_total"] > 0
        assert (progress["status"], progress["unread"]) == ("incomplete", 1)
    pool = _session_pool(router)
    assert pool["matched_intervals"] == pool["rejected_outliers"] == 0
    assert pool["last_snapshot"]["observed_at"] == end


def test_unrouted_work_uses_actual_bounds_and_recovers_after_ambiguity(tmp_path):
    router = _coverage_router(tmp_path)
    write_token_credit("2026-12-12T12:02:00Z", 1.0)
    write_token_credit("2026-12-12T12:03:00Z", 1.0)
    router.usage_set("codex", session_used_pct=15, now="2026-12-12T12:08:00Z")
    assert _session_pool(router)["matched_intervals"] == 0
    write_token_credit("2026-12-12T12:10:00Z", 1.5)
    router.usage_set("codex", session_used_pct=20, now="2026-12-12T12:10:00Z")
    pool = _session_pool(router)
    assert (pool["matched_intervals"], pool["s_credit"], pool["s_frac"]) == (1, 1.5, 0.05)
    write_token_credit("2026-12-12T12:11:00Z", 1.0)
    router.usage_set("codex", session_used_pct=25, now="2026-12-12T12:15:00Z")
    pool = _session_pool(router)
    # 12:10 and 12:11 now share a slice across the left boundary. Preserve the first match.
    assert (pool["matched_intervals"], pool["s_credit"], pool["s_frac"]) == (1, 1.5, 0.05)


def test_claude_cache_categories_and_overlapping_pools(tmp_path):
    cfg = tmp_path / "agroute.toml"
    cfg.write_text('[agents.claude]\nplan = "max-20x"\n', encoding="utf-8")
    router = Router(cfg, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    router.usage_set("claude", weekly_used_pct=10, tier="fable-weekly", tier_used_pct=20,
                     now="2026-12-12T12:02:00Z")
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "claude.jsonl"
    _append_jsonl(path, {"type": "assistant", "timestamp": "2026-12-12T12:03:00Z", "message": {
        "id": "fable", "model": "claude-fable-5-2", "usage": {
            "speed": "standard", "service_tier": "standard",
            "input_tokens": 100000, "output_tokens": 10000, "cache_read_input_tokens": 100000,
            "cache_creation_input_tokens": 60000,
            "cache_creation": {"ephemeral_5m_input_tokens": 20000, "ephemeral_1h_input_tokens": 30000},
        },
    }})
    write_token_credit("2026-12-12T12:04:00Z", 1.0, agent="claude")
    router.usage_set("claude", weekly_used_pct=10.5, tier="fable-weekly", tier_used_pct=21,
                     now="2026-12-12T12:08:00Z")
    pools = json.loads((router.config.state_root / "credit_calibration.json").read_text())["pools"]
    # 0.8 + 0.4 + 0.02 + 0.10 + 0.20 + 0.48 = 2.00, plus Sonnet solely in shared.
    assert pools["claude:max-20x:fable:weekly_7d"]["s_credit"] == 2
    assert pools["claude:max-20x:shared:weekly_7d"]["s_credit"] == 3


@pytest.mark.parametrize("boundary", ["candidates", "inventory", "plan"])
def test_routing_refresh_does_not_scan_transcripts_for_calibration(tmp_path, monkeypatch, boundary):
    from agroute import token_ledger
    from agroute.adapters import get_adapter

    router = _coverage_router(tmp_path)
    write_token_credit("2026-12-12T12:04:00Z", 1.5)

    def no_scan(*args, **kwargs):
        pytest.fail("routing started a transcript sweep")

    monkeypatch.setattr(token_ledger, "scan_tokens", no_scan)
    monkeypatch.setattr(get_adapter("codex"), "probe_usage", lambda cwd: {"session_5h": {"used_pct": 15, "reset_at": None}})
    options = {}
    if boundary == "plan":
        options["decision"] = {
            "decision_id": "route", "chosen": {"model": "codex/gpt-6.1-sol", "effort": "high"},
            "cap_met": True, "needs_review": False,
        }
    getattr(router, boundary)("codex", include_agents=["codex"], now="2026-12-12T13:02:00Z", **options)
    pool = _session_pool(router)
    assert pool["last_snapshot"]["used_pct"] == 15
    assert pool["matched_intervals"] == 0


def test_direct_probe_and_ingest_include_local_work_and_skip_incomplete_sweep(tmp_path, monkeypatch):
    from agroute.adapters import get_adapter

    router = _coverage_router(tmp_path)
    write_token_credit("2026-12-12T12:04:00Z", 1.5)
    monkeypatch.setattr(get_adapter("codex"), "probe_usage", lambda cwd: {"session_5h": {"used_pct": 15, "reset_at": None}})
    router.usage_probe("codex", now="2026-12-12T12:05:00.123456Z")
    assert _session_pool(router)["s_credit"] == 1.5
    write_token_credit("2026-12-12T12:12:00Z", 1)
    router.usage_ingest("codex", '{"rate_limits":{"primary":{"used_percent":20}}}', now="2026-12-12T12:15:00Z")
    good = _session_pool(router)
    assert (good["matched_intervals"], good["s_credit"], good["s_frac"]) == (2, 2.5, 0.1)
    write_token_credit("2026-12-12T12:24:00Z", 1)
    path = Path(os.environ["CODEX_HOME"]) / "sessions" / "partial.jsonl"
    path.write_bytes(b"{")
    router.usage_set("codex", session_used_pct=25, now="2026-12-12T12:25:00Z")
    pool = _session_pool(router)
    assert (pool["matched_intervals"], pool["s_credit"], pool["s_frac"]) == (2, 2.5, 0.1)
    assert pool["last_snapshot"]["used_pct"] == 25


@pytest.mark.parametrize("boundary", ["tui-auto", "tui-manual", "list", "hook"])
def test_monitoring_and_hooks_do_not_start_an_extra_calibration_sweep(tmp_path, monkeypatch, boundary):
    from agroute import token_ledger
    from agroute.adapters import get_adapter
    from agroute.hooks import run_hook

    router = _coverage_router(tmp_path)
    write_token_credit("2026-12-12T12:04:00Z", 1.5)
    scans = []
    monkeypatch.setattr(token_ledger, "scan_tokens", lambda *args, **kwargs: scans.append(True) or iter(()))
    monkeypatch.setattr(get_adapter("codex"), "probe_usage", lambda cwd: {"session_5h": {"used_pct": 15, "reset_at": None}})
    now = "2026-12-12T13:02:00.123456Z"
    if boundary == "hook":
        assert run_hook(router.config, "stop", json.dumps({"cwd": str(tmp_path)}), host="codex", now=now) == {}
    elif boundary == "list":
        router.list_routes(all_repos=False, now=now)
    else:
        router.tui_probe(manual=boundary == "tui-manual", now=now)
        assert _session_pool(router)["last_snapshot"]["used_pct"] == 15
    assert not scans


@pytest.mark.parametrize(("agent", "other"), [("codex", "claude"), ("claude", "codex")])
def test_usage_update_scans_only_requested_agent(tmp_path, agent, other):
    from agroute.quota_history import read_quota_history
    from agroute.token_ledger import read_token_slices, scan_tokens, token_progress

    router = _coverage_router(tmp_path)
    for provider in (agent, other):
        write_token_credit("2026-12-12T12:04:00Z", 1, agent=provider)
    path = Path(os.environ["CODEX_HOME"]) / "sessions" / "calibration.jsonl"
    row = json.loads(path.read_text())
    row["payload"]["rate_limits"] = {"primary": {"used_percent": 12, "window_minutes": 300}}
    path.write_text(json.dumps(row) + "\n")

    router.usage_set(agent, session_used_pct=15, now="2026-12-12T12:05:00Z")
    history = read_quota_history(router.config, agent="codex")
    assert [r["used_pct"] for r in history if r["source"] == "transcript"] == ([12] if agent == "codex" else [])
    assert read_token_slices(router.config, agent=agent)
    assert not read_token_slices(router.config, agent=other)
    assert token_progress(router.config, agent=other)["status"] == "not measured"

    # The TUI's default sweep must still process both agents.
    finished = set()
    list(scan_tokens(router.config, finished=finished))
    assert finished == {"codex", "claude"}
    assert read_token_slices(router.config, agent=other)
