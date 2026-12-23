"""Behavioral tests for first-class null effort on fixed-effort models (#186)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
import tomllib

import pytest

from agroute import AgRouteError, Router
from agroute.adapters import get_adapter
from agroute.calibration import _collect_telemetry_sources
from agroute.cli import main
from agroute.decision_trace import build_decision_trace, render_decision_trace
from agroute.discovery import discover_claude_candidates, discover_codex_candidates, parse_agy_models_output
from agroute.tui import _detail_text, _modal_detail, build_app
from agroute.validation import effort_id
from tui_helpers import settle

NOW = "2026-12-07T12:00:00Z"


def test_effort_id_accepts_none_and_refuses_string_sentinels():
    assert effort_id(None) is None
    assert effort_id("high") == "high"
    for bad in ("", "model_default", "none", "None", "null", "NULL", "bad effort", 123):
        with pytest.raises(AgRouteError):
            effort_id(bad)


def test_config_omitted_effort_normalizes_to_none_and_refuses_contradictory_supports_effort(tmp_path):
    cfg_path = tmp_path / "agroute.toml"
    cfg_path.write_text(
        '[agents.agy]\n'
        '[[agents.agy.native_candidates]]\n'
        'model = "gemini-pro-orchestrator-neon"\n'
        'usd_per_mtok = 2.0\n'
        '[[agents.agy.cli_candidates]]\n'
        'model = "gemini-pro-orchestrator-neon"\n'
        'usd_per_mtok = 2.0\n'
        '[agents.claude]\nenabled = false\n'
        '[agents.codex]\nenabled = false\n',
        encoding="utf-8",
    )
    router = Router(cfg_path, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    assert router.config.agents["agy"]["native_candidates"][0]["effort"] is None
    assert router.config.agents["agy"]["cli_candidates"][0]["effort"] is None

    cands = router.candidates("agy", now=NOW)["candidates"]
    assert len(cands) == 1
    assert cands[0]["model"] == "agy/gemini-pro-orchestrator-neon"
    assert cands[0]["effort"] is None

    # TOML inventory omits null effort so howhard.toml stays valid TOML.
    toml_text = router.format_inventory_toml("agy", now=NOW)
    parsed_toml = tomllib.loads(toml_text)
    assert parsed_toml["inventories"]["router"] == [{
        "model": "agy/gemini-pro-orchestrator-neon",
        "agent": "agy",
        "cost_per_credit": 1.0,
        "usd_per_mtok": 2.0,
    }]

    # Duplicate omitted effort is refused.
    dup_cfg = tmp_path / "dup.toml"
    dup_cfg.write_text(
        '[[agents.agy.native_candidates]]\nmodel = "gemini-pro-orchestrator-neon"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-pro-orchestrator-neon"\n',
        encoding="utf-8",
    )
    with pytest.raises(AgRouteError, match="duplicate candidate cell"):
        Router(dup_cfg, project=tmp_path, include_user_config=False)

    # Contradictory supports_effort = true with omitted effort is refused.
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text(
        '[[agents.agy.native_candidates]]\nmodel = "gemini-pro-orchestrator-neon"\nsupports_effort = true\n',
        encoding="utf-8",
    )
    with pytest.raises(AgRouteError, match="supports_effort"):
        Router(bad_cfg, project=tmp_path, include_user_config=False)


def test_discovery_emits_null_effort_for_fixed_effort_models_across_agents(tmp_path):
    # Codex empty supported_reasoning_levels -> effort=None, supports_effort=False.
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(
        json.dumps({
            "models": [
                {"slug": "gpt-7-fixed", "visibility": "list", "supported_reasoning_levels": []},
                {"slug": "gpt-7-flex", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]},
            ]
        }),
        encoding="utf-8",
    )
    codex_cands = {c["model"]: c for c in discover_codex_candidates(codex_home=codex_home)}
    assert codex_cands["gpt-7-fixed"]["effort"] is None
    assert codex_cands["gpt-7-fixed"]["supports_effort"] is False
    assert codex_cands["gpt-7-flex"]["effort"] == "high"
    assert codex_cands["gpt-7-flex"]["supports_effort"] is True

    # Claude empty effort_levels -> effort=None, supports_effort=False.
    claude_home = tmp_path / "claude_home"
    cat_dir = claude_home / "cache" / "model-catalog"
    cat_dir.mkdir(parents=True)
    (cat_dir / "catalog.json").write_text(
        json.dumps({
            "catalog": {
                "config": {
                    "models": [
                        {"id": "claude-fixed-1", "section": "main", "runtime": {"family": "haiku", "effort_levels": []}},
                        {"id": "claude-flex-1", "section": "main", "runtime": {"family": "sonnet", "effort_levels": ["high"]}},
                    ]
                }
            }
        }),
        encoding="utf-8",
    )
    claude_cands = {c["model"]: c for c in discover_claude_candidates(claude_home=claude_home)}
    assert claude_cands["claude-fixed-1"]["effort"] is None
    assert claude_cands["claude-fixed-1"]["supports_effort"] is False
    assert claude_cands["claude-flex-1"]["effort"] == "high"
    assert claude_cands["claude-flex-1"]["supports_effort"] is True

    # Legacy cached agy orchestrator with supports_effort=False and effort="medium" upgrades to effort=None.
    (Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json").write_text(
        json.dumps({
            "format": "agroute-agy-models-cache-v1",
            "fetched_at": time.time(),
            "candidates": [
                {"model": "gemini-pro-orchestrator-neon", "effort": "medium", "tier": "pro",
                 "supports_effort": False, "display_name": "Orchestrator (Neon)"},
            ],
        }),
        encoding="utf-8",
    )
    agy_cands = get_adapter("agy").discover_candidates("native")
    assert agy_cands[0]["effort"] is None
    assert agy_cands[0]["supports_effort"] is False
    assert get_adapter("agy").rate_card_key("gemini-pro-orchestrator-neon", None, "native") == "gemini-pro-orchestrator-neon"
    assert get_adapter("agy").rate_card_key("gemini-4-neon-None", None, "native") == "gemini-4-neon-None"


def test_host_affinity_and_close_preserve_null_effort_and_three_arg_observe_template(tmp_path, capsys):
    cfg_path = tmp_path / "agroute.toml"
    cfg_path.write_text(
        '[routing]\nhost_affinity_epsilon = 1.0\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-pro-orchestrator-neon"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
        '[agents.claude]\nenabled = false\n',
        encoding="utf-8",
    )
    router = Router(cfg_path, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    decision = {
        "decision_id": "a" * 64,
        "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
        "cap_met": True,
        "needs_review": False,
        "cells": [
            {"model": "codex/gpt-6.2-sol", "effort": "high", "J": 10.0, "admissible": True},
            {"model": "agy/gemini-pro-orchestrator-neon", "effort": None, "J": 10.5, "admissible": True},
        ],
    }
    planned = router.plan("agy", decision, prompt="Review null effort", now=NOW)
    assert planned["host_affinity_applied"] is True
    assert planned["resolved_target"]["model"] == "gemini-pro-orchestrator-neon"
    assert planned["resolved_target"]["effort"] is None
    assert planned["feedback"]["effort"] is None
    assert "(None)" not in planned["feedback"]["note"]
    assert None not in planned["feedback"]["command_template"]
    assert planned["feedback"]["command_template"][:5] == [
        "howhard", "observe", "<TASK>", "agy/gemini-pro-orchestrator-neon", "<clean|loud|silent|interrupted>",
    ]

    # agr list (JSON and table) preserves None and renders em-dash cleanly.
    flags = ["--config", str(cfg_path), "--state-dir", str(tmp_path / "state"), "--no-user-config", "--current-repo", "--now", NOW]
    assert main(["list", *flags, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["routes"]
    assert rows[0]["effort"] is None

    assert main(["list", *flags]) == 0
    table_out = capsys.readouterr().out
    assert "gemini-pro-orchestrato" in table_out
    assert "—" in table_out
    assert "None" not in table_out

    # agr close --switched-to inherits effort=None from the null-effort route.
    closed = router.close_route(
        planned["route_id"],
        switched_to="agy/gemini-pro-orchestrator-argon",
        now=NOW,
    )
    cont = router.show_route(closed["continuation_route_id"], now=NOW)
    assert cont["effort"] is None

    # agr close --switched-to --no-effort sets effort=None even when switching from a string-effort route.
    router_str = Router(cfg_path, project=tmp_path, state_directory=tmp_path / "state2", include_user_config=False)
    str_plan = router_str.plan(
        "agy",
        {"decision_id": "b" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}, "cap_met": True},
        prompt="Switch to fixed",
        now=NOW,
    )
    assert main([
        "close", str_plan["route_id"],
        "--switched-to", "agy/gemini-pro-orchestrator-neon",
        "--no-effort",
        "--config", str(cfg_path),
        "--state-dir", str(tmp_path / "state2"),
        "--no-user-config",
        "--now", NOW,
        "--json",
    ]) == 0
    close_res = json.loads(capsys.readouterr().out)
    cont2 = router_str.show_route(close_res["continuation_route_id"], now=NOW)
    assert cont2["effort"] is None

    with pytest.raises(AgRouteError, match="--no-effort"):
        router_str.close_route(
            close_res["continuation_route_id"],
            effort="high",
            no_effort=True,
            now=NOW,
        )

    with pytest.raises(SystemExit) as exc:
        main([
            "close", close_res["continuation_route_id"],
            "--effort", "high",
            "--no-effort",
            "--config", str(cfg_path),
            "--state-dir", str(tmp_path / "state2"),
            "--no-user-config",
            "--now", NOW,
        ])
    assert exc.value.code == 2
    assert "--no-effort" in capsys.readouterr().err


def test_plan_panel_extraction_and_credit_fit_with_null_effort(tmp_path):
    """Router.plan() extracts credit/cost fields from panel cells and checks credit fit when chosen.effort is None."""
    cfg_path = tmp_path / "agroute.toml"
    cfg_path.write_text(
        '[agents.agy]\n'
        'plan = "ultra-200"\n'
        'min_remaining_credit_usd = 0.0\n'
        'host_reserve_credit_usd = 0.0\n'
        '[agents.agy.credit.tiers.gemini]\n'
        'session_5h_credit_usd = 10.0\n'
        'weekly_7d_credit_usd = 10.0\n'
        '[[agents.agy.native_candidates]]\n'
        'model = "gemini-pro-orchestrator-neon"\n'
        'tier = "pro"\n'
        'usd_per_mtok = 2.0\n'
        '[agents.claude]\nenabled = false\n'
        '[agents.codex]\nenabled = false\n',
        encoding="utf-8",
    )
    router = Router(cfg_path, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    # 50% used on $10 ceiling => $5.00 available credit.
    router.usage_set("agy", session_used_pct=50.0, weekly_used_pct=50.0, now=NOW)
    decision_fit = {
        "decision_id": "d" * 64,
        "chosen": {"model": "agy/gemini-pro-orchestrator-neon", "effort": None},
        "cap_met": True,
        "needs_review": False,
        "selection": {
            "cells": [
                {
                    "model": "agy/gemini-pro-orchestrator-neon",
                    "effort": None,
                    "J": 8.0,
                    "admissible": True,
                    "needed_credit_usd": 1.25,
                    "credit_p80_usd": 1.50,
                    "session_cost_usd": 0.40,
                    "cost_per_credit": 0.32,
                }
            ]
        },
    }
    planned = router.plan("agy", decision_fit, prompt="Panel extract null effort", now=NOW)
    assert planned["resolved_target"]["effort"] is None
    assert planned["needed_credit_usd"] == pytest.approx(1.25)
    assert planned["credit_p80_usd"] == pytest.approx(1.50)
    assert planned["session_cost_usd"] == pytest.approx(0.40)
    assert planned["cost_per_credit"] == pytest.approx(0.32)

    # Exceeding available credit ($5.00) must fail credit-fit enforcement.
    decision_over = {
        "decision_id": "e" * 64,
        "chosen": {"model": "agy/gemini-pro-orchestrator-neon", "effort": None},
        "cap_met": True,
        "needs_review": False,
        "selection": {
            "cells": [
                {
                    "model": "agy/gemini-pro-orchestrator-neon",
                    "effort": None,
                    "J": 8.0,
                    "admissible": True,
                    "needed_credit_usd": 8.50,
                    "credit_p80_usd": 9.00,
                    "session_cost_usd": 2.72,
                    "cost_per_credit": 0.32,
                }
            ]
        },
    }
    with pytest.raises(AgRouteError, match="credit"):
        router.plan("agy", decision_over, prompt="Panel over budget null effort", now=NOW)


def test_route_store_column_fallback_and_calibration_routes_preserve_null_effort(tmp_path):
    """Column fallback in payloads.sqlite3 and closed-route calibration synthesis both preserve effort=None."""
    import sqlite3

    repo = tmp_path / "repo"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)
    state_dir = repo / ".git" / "agroute"

    # 1. Corrupt/empty payload blob in payloads.sqlite3 forces _summary_from_howhard_columns() fallback.
    dec_fallback = "f" * 64
    db = sqlite3.connect(hh_dir / "payloads.sqlite3")
    try:
        db.execute(
            """
            CREATE TABLE decisions (
                decision_id TEXT PRIMARY KEY,
                created_at TEXT,
                task_type TEXT,
                risk_class TEXT,
                cap_met INTEGER,
                needs_review INTEGER,
                chosen TEXT,
                context_summary TEXT,
                payload BLOB
            )
            """
        )
        db.execute(
            "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                dec_fallback,
                NOW,
                "review",
                "standard",
                1,
                0,
                json.dumps({"model": "agy/gemini-pro-orchestrator-neon", "family": "orch", "effort": None}),
                json.dumps({"task_text": "Fallback column null effort"}),
                b"",
            ),
        )
        db.commit()
    finally:
        db.close()

    cfg_path = tmp_path / "agroute.toml"
    cfg_path.write_text(
        '[[agents.agy.native_candidates]]\nmodel = "gemini-pro-orchestrator-neon"\nusd_per_mtok = 2.0\n'
        '[agents.claude]\nenabled = false\n[agents.codex]\nenabled = false\n',
        encoding="utf-8",
    )
    router = Router(cfg_path, project=repo, state_directory=state_dir, include_user_config=False)
    snap = router.snapshot(all_repos=False, now=NOW)
    fallback_row = next(r for r in snap["routes"] if r.get("decision_id") == dec_fallback)
    assert fallback_row["model"] == "gemini-pro-orchestrator-neon"
    assert fallback_row["effort"] is None

    # 2. Plan a null-effort route and close it with credit_usd -> _load_routes_file and close:<id> preserve effort=None.
    planned = router.plan(
        "agy",
        {
            "decision_id": "1" * 64,
            "chosen": {"model": "agy/gemini-pro-orchestrator-neon", "effort": None},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="Calibration closed null effort",
        now=NOW,
    )
    router.close_route(planned["route_id"], status="done", credit_usd=0.42, now=NOW)

    _, obs_list, route_list = _collect_telemetry_sources(router.config)
    loaded_route = next(r for r in route_list if r["route_id"] == planned["route_id"])
    assert loaded_route["effort"] is None
    synth_obs = next(o for o in obs_list if o["id"] == f"close:{planned['route_id']}")
    assert synth_obs["effort"] is None
    assert synth_obs["credit_usd"] == pytest.approx(0.42)


def test_howhard_direct_and_raw_null_effort_preserved_in_snapshot_calibration_tui_and_trace(tmp_path):
    from conftest import write_howhard_payload_decision

    repo = tmp_path / "repo"
    hh_dir = repo / ".git" / "howhard"
    hh_dir.mkdir(parents=True)
    state_dir = repo / ".git" / "agroute"
    dec_id = "c" * 64
    receipt = {
        "format": "howhard-decision-v11",
        "decision_id": dec_id,
        "task_type": "review",
        "risk_class": "standard",
        "chosen": {"model": "agy/gemini-pro-orchestrator-neon", "family": "orch", "effort": None},
        "context": {"task_text": "Inspect orchestrator null effort"},
        "capability": {
            "format": "howhard-capability-v7",
            "order": ["k1"],
            "lower": "k1",
            "upper": "k1",
            "band": ["k1"],
            "cells": [{
                "key": "k1",
                "model": "agy/gemini-pro-orchestrator-neon",
                "family": "orch",
                "effort": None,
                "agent": "agy",
                "position": 0,
                "P_clear": 0.90,
                "prior": 0.88,
                "reversal": False,
            }],
        },
        "selection": {
            "cells": [{
                "model": "agy/gemini-pro-orchestrator-neon",
                "family": "orch",
                "effort": None,
                "J": 12.0,
                "sampled_J": 11.5,
                "credit_ok": True,
                "tier": "trusted",
                "admissible": True,
                "P_clean": {"mean": 0.9},
                "P_loud": {"mean": 0.08},
                "P_silent": {"mean": 0.02},
                "session_cost_usd": 0.35,
                "needed_credit_usd": 0.70,
                "credit_p80_usd": 0.85,
                "cost_per_credit": 0.50,
                "credit_budget": {"available_credit_usd": 4.20},
            }],
            "exploration": {
                "pool": "trusted-and-on-trial",
                "reason": "single",
                "eligible_cells": [{"model": "agy/gemini-pro-orchestrator-neon", "effort": None}],
            },
        },
        "semantic": {"sampling": {"cells": [{"family": "orch", "effort": None, "cost_sd": 2.0}]}},
    }
    write_howhard_payload_decision(hh_dir, dec_id, receipt, created_at=NOW)
    (hh_dir / "outcomes.jsonl").write_text(
        json.dumps({
            "id": "obs-raw-null",
            "observed_at": NOW,
            "outcome": "clean",
            "cause": None,
            "model": "agy/gemini-pro-orchestrator-argon",
            "effort": None,
            "task_type": "review",
            "task_text": "Standalone null-effort run",
        }) + "\n",
        encoding="utf-8",
    )

    router = Router(project=repo, state_directory=state_dir, include_user_config=False)
    snap = router.snapshot(all_repos=False, now=NOW)
    by_model = {r["model"]: r for r in snap["routes"]}
    assert by_model["gemini-pro-orchestrator-neon"]["effort"] is None
    assert by_model["gemini-pro-orchestrator-argon"]["effort"] is None

    # Calibration preserves effort=None instead of turning it into "standard".
    _, obs_list, _ = _collect_telemetry_sources(router.config)
    assert any(o["id"] == "obs-raw-null" and o["effort"] is None for o in obs_list)

    # TUI detail & modal rendering show em-dash and never "(None)" or "Effort: None".
    row = by_model["gemini-pro-orchestrator-neon"]
    assert row["session_cost_usd"] == pytest.approx(0.35)
    assert row["needed_credit_usd"] == pytest.approx(0.70)
    assert row["credit_p80_usd"] == pytest.approx(0.85)
    assert row["cost_per_credit"] == pytest.approx(0.50)
    assert (row.get("credit_budget") or {}).get("available_credit_usd") == pytest.approx(4.20)
    detail = _detail_text(row)
    assert "(None)" not in detail
    assert "target: agy/gemini-pro-orchestrator-neon (—) ·" in detail
    full_row = router.show_route(row["route_id"], all_repos=False, now=NOW)
    modal = _modal_detail(full_row)
    assert "Effort: —" in modal
    assert "Effort: None" not in modal
    assert "(—):" in modal

    # Decision trace renders "agy/gemini-pro-orchestrator-neon / —" without "None".
    trace = build_decision_trace(receipt)
    assert trace["winner"] == ("agy/gemini-pro-orchestrator-neon", None)
    plain = "\n".join(line.plain for line in render_decision_trace(trace))
    assert "agy/gemini-pro-orchestrator-neon / —" in plain
    assert "None" not in plain


@pytest.mark.asyncio
async def test_tui_renders_em_dash_for_null_effort_route_and_modal_title():
    from textual.widgets import DataTable, Label, Static

    snapshot = {
        "format": "agroute-snapshot-v1",
        "captured_at": NOW,
        "routed_count": 1,
        "observed_count": 0,
        "agents": {
            "agy": {"enabled": True, "eligible_as_target": True, "eligible_as_host_native": True},
            "claude": {"enabled": True, "eligible_as_target": True, "eligible_as_host_native": True},
            "codex": {"enabled": True, "eligible_as_target": True, "eligible_as_host_native": True},
        },
        "routes": [{
            "route_id": "route-null00000001",
            "decision_id": None,
            "status": "routed",
            "route_status": "routed",
            "execution_mode": "native",
            "repository": "/tmp/demo",
            "repository_id": "demo",
            "host_agent": "agy",
            "target_agent": "agy",
            "model": "gemini-pro-orchestrator-neon",
            "qualified_model": "agy/gemini-pro-orchestrator-neon",
            "effort": None,
            "task_type": "review",
            "risk_class": "standard",
            "role": "Reviewer",
            "label": "Check null effort rendering",
            "cap_met": True,
            "needs_review": False,
            "host_affinity_applied": False,
            "created_at": NOW,
            "observed_at": None,
            "outcome": None,
            "outcome_source": None,
            "cause": None,
            "execution_id": None,
            "switched_from": None,
            "superseded_by": None,
            "tokens": None,
            "seconds": None,
            "cost_usd": None,
            "invocation": None,
            "forecasts": [],
            "note": None,
            "task_text": None,
        }],
    }
    app = build_app(lambda: snapshot, refresh_interval=60.0)
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        row_cells = table.get_row("route-null00000001")
        assert str(row_cells[6]) == "—"
        detail_txt = str(app.query_one("#route-detail", Static).render())
        assert "(None)" not in detail_txt
        assert "target: agy/gemini-pro-orchestrator-neon (—) ·" in detail_txt
        await pilot.press("enter")
        await pilot.pause()
        title_txt = str(app.screen.query_one("#show-title", Label).render())
        assert title_txt == "agy/gemini-pro-orchestrator-neon (—) · route-null00000001"
        body_txt = str(app.screen.query_one("#show-body", Static).render())
        assert "Effort: —" in body_txt


def test_real_howhard_round_trip_with_null_effort_candidates_and_toml(tmp_path):
    howhard = pytest.importorskip("howhard", minversion="7.0.0")
    from howhard.native import validate
    from howhard.validation import HowHardError

    try:
        validate([{"model": "probe/fixed", "effort": None}])
    except HowHardError:
        pytest.skip("installed howhard does not yet accept null effort")

    cfg_path = tmp_path / "agroute.toml"
    cfg_path.write_text(
        '[[agents.agy.native_candidates]]\nmodel = "gemini-pro-orchestrator-neon"\nusd_per_mtok = 2.0\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-neon-high"\neffort = "high"\nusd_per_mtok = 3.0\n'
        '[agents.claude]\nenabled = false\n[agents.codex]\nenabled = false\n',
        encoding="utf-8",
    )
    router = Router(cfg_path, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    cells = router.candidates("agy", now=NOW)["candidates"]
    toml_cells = tomllib.loads(router.format_inventory_toml("agy", now=NOW))["inventories"]["router"]

    assert validate(cells) == validate(toml_cells)
    assert any(c["model"] == "agy/gemini-pro-orchestrator-neon" and c["effort"] is None for c in validate(cells))

    class FixedLLM:
        def complete(self, request):
            if request["kind"] == "learn":
                return {"operations": [], "reason": "test"}
            if request["kind"] == "filter":
                if request.get("phase") == "baseline":
                    return {"filter": {"P_clear": {c["key"]: 0.85 for c in request["cells"]}}, "reason": "test"}
                return {"memory_filters": [], "reason": "test"}
            if request.get("phase") == "baseline":
                return {
                    "forecasts": [
                        {
                            "family": c["family"],
                            "effort": c["effort"],
                            "clean": 0.90 if c["effort"] is None else 0.85,
                            "loud": 0.08 if c["effort"] is None else 0.12,
                            "silent": 0.02 if c["effort"] is None else 0.03,
                            "tokens": 4000 if c["effort"] is None else 8000,
                            "seconds": 20.0,
                        }
                        for c in request["cells"]
                    ],
                    "reason": "test",
                }
            return {"memory_forecasts": [], "reason": "test"}

    hh_dir = tmp_path / "hh-project"
    hh_dir.mkdir()
    engine = howhard.Engine(directory=hh_dir, llm=FixedLLM())
    decision = engine.pick("review", native_candidates=cells, task_text="Review null effort", host="agy", seed=5)
    assert decision["chosen"]["model"] == "agy/gemini-pro-orchestrator-neon"
    assert decision["chosen"]["effort"] is None

    planned = router.plan("agy", decision, prompt="Review null effort", now=NOW)
    assert planned["resolved_target"]["effort"] is None
    assert "--effort" not in planned["fallback"]["worker_argv"]

    obs = engine.observe_decision(decision["decision_id"], "clean", id="exec-rt-1", seconds=18.0)
    assert obs["effort"] is None

