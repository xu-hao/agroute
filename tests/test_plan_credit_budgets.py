"""Behavioral tests for subscription plan presets, quota-group exclusions, and 5h + weekly credit budgets (#37)."""

import json
import os
from pathlib import Path
import time
import tomllib

import pytest

from agroute import AgRouteError, Router, load_config
from agroute.cli import main

NOW = "2026-11-12T12:00:00Z"


def _write_agy_models_cache(candidates):
    spool_dir = Path(os.environ["AGROUTE_SPOOL_DIR"])
    (spool_dir / "agy_models_cache.json").write_text(
        json.dumps(
            {
                "format": "agroute-agy-models-cache-v1",
                "fetched_at": time.time(),
                "candidates": candidates,
            }
        ),
        encoding="utf-8",
    )


def _write_claude_catalog(models):
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "cache/model-catalog/catalog.json"
    entries = [
        {
            "id": m,
            "section": "main",
            "quick_select": True,
            "runtime": {"effort_levels": ["high"], "default_effort": "high"},
        }
        for m in models
    ]
    path.write_text(json.dumps({"catalog": {"config": {"models": entries}}}), encoding="utf-8")


def _write_codex_cache(models):
    path = Path(os.environ["CODEX_HOME"]) / "models_cache.json"
    entries = [
        {
            "slug": m,
            "visibility": "list",
            "priority": i + 1,
            "default_reasoning_level": "high",
            "supported_reasoning_levels": [{"effort": "high"}],
        }
        for i, m in enumerate(models)
    ]
    path.write_text(json.dumps({"models": entries}), encoding="utf-8")


@pytest.mark.parametrize(
    "agent,raw_plan,expected_canonical,expected_credit",
    [
        (
            "agy",
            "free",
            "free",
            {
                "tiers": {
                    "gemini": {"session_5h_credit_usd": 3.0, "weekly_7d_credit_usd": 10.0},
                }
            },
        ),
        (
            "agy",
            "Google AI Plus",
            "plus-8",
            {
                "tiers": {
                    "gemini": {"session_5h_credit_usd": 12.0, "weekly_7d_credit_usd": 50.0},
                }
            },
        ),
        (
            "agy",
            "ultra-100",
            "ultra-100",
            {
                "tiers": {
                    "gemini": {"session_5h_credit_usd": 80.0, "weekly_7d_credit_usd": 337.5},
                    "3p": {"session_5h_credit_usd": 12.5, "weekly_7d_credit_usd": 25.0},
                }
            },
        ),
        (
            "agy",
            "pro-20",
            "pro-20",
            {
                "tiers": {
                    "gemini": {"session_5h_credit_usd": 32.0, "weekly_7d_credit_usd": 135.0},
                    "3p": {"session_5h_credit_usd": 5.0, "weekly_7d_credit_usd": 10.0},
                }
            },
        ),
        (
            "agy",
            "  Google-AI-Pro ",
            "pro-20",
            {
                "tiers": {
                    "gemini": {"session_5h_credit_usd": 32.0, "weekly_7d_credit_usd": 135.0},
                    "3p": {"session_5h_credit_usd": 5.0, "weekly_7d_credit_usd": 10.0},
                }
            },
        ),
        (
            "agy",
            "ultra-200",
            "ultra-200",
            {
                "tiers": {
                    "gemini": {"session_5h_credit_usd": 320.0, "weekly_7d_credit_usd": 1350.0},
                    "3p": {"session_5h_credit_usd": 25.0, "weekly_7d_credit_usd": 50.0},
                }
            },
        ),
        (
            "agy",
            "Google AI Ultra",
            "ultra-200",
            {
                "tiers": {
                    "gemini": {"session_5h_credit_usd": 320.0, "weekly_7d_credit_usd": 1350.0},
                    "3p": {"session_5h_credit_usd": 25.0, "weekly_7d_credit_usd": 50.0},
                }
            },
        ),
        (
            "agy",
            "auto",
            "auto",
            {"tiers": {}},
        ),
        (
            "agy",
            "",
            "",
            {"tiers": {}},
        ),
        (
            "claude",
            "claude-pro",
            "pro-20",
            {"session_5h_credit_usd": 18.0, "weekly_7d_credit_usd": 45.0, "tiers": {}},
        ),
        (
            "claude",
            "max_5x",
            "max-5x",
            {
                "session_5h_credit_usd": 90.0,
                "weekly_7d_credit_usd": 225.0,
                "tiers": {"fable": {"weekly_7d_credit_usd": 75.0}},
            },
        ),
        (
            "claude",
            "max_20x",
            "max-20x",
            {
                "session_5h_credit_usd": 360.0,
                "weekly_7d_credit_usd": 900.0,
                "tiers": {"fable": {"weekly_7d_credit_usd": 300.0}},
            },
        ),
        (
            "codex",
            "chatgpt-plus",
            "plus-20",
            {"session_5h_credit_usd": 20.0, "weekly_7d_credit_usd": 50.0, "tiers": {}},
        ),
        (
            "codex",
            "promax",
            "pro-500",
            {"session_5h_credit_usd": 500.0, "weekly_7d_credit_usd": 1250.0, "tiers": {}},
        ),
        (
            "codex",
            "pro",
            "pro-200",
            {"session_5h_credit_usd": 200.0, "weekly_7d_credit_usd": 500.0, "tiers": {}},
        ),
    ],
)
def test_plan_presets_and_aliases_resolve_correctly(
    tmp_path, agent, raw_plan, expected_canonical, expected_credit
):
    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text(f'[agents.{agent}]\nplan = "{raw_plan}"\n', encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.agents[agent]["plan"] == expected_canonical
    assert cfg.agents[agent]["credit"] == expected_credit


def test_layered_plan_and_credit_overrides_merge_cleanly(tmp_path, monkeypatch):
    user_cfg = tmp_path / "user-config.toml"
    user_cfg.write_text(
        """
[agents.agy]
plan = "pro-20"
exclude_quota_groups = ["3p", "argon"]

[agents.agy.credit.tiers.3p]
session_5h_credit_usd = 12.0

[agents.claude]
plan = "max-5x"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user_cfg))

    proj_dir = tmp_path / "project"
    proj_dir.mkdir()
    (proj_dir / "agroute.toml").write_text(
        """
[agents.agy]
plan = "ultra-200"
exclude_quota_groups = ["3p"]

[agents.agy.credit.tiers.gemini]
weekly_7d_credit_usd = 1500.0

[agents.claude.credit]
session_5h_credit_usd = 100.0
""",
        encoding="utf-8",
    )

    cfg = load_config(project=proj_dir)
    assert cfg.agents["agy"]["plan"] == "ultra-200"
    assert cfg.agents["agy"]["exclude_quota_groups"] == ["3p"]
    # User 3p session_5h_credit_usd override + project gemini weekly_7d_credit_usd override layered over ultra-200
    assert cfg.agents["agy"]["credit"] == {
        "tiers": {
            "gemini": {"session_5h_credit_usd": 320.0, "weekly_7d_credit_usd": 1500.0},
            "3p": {"session_5h_credit_usd": 12.0, "weekly_7d_credit_usd": 50.0},
        }
    }
    assert cfg.agents["claude"]["plan"] == "max-5x"
    assert cfg.agents["claude"]["credit"] == {
        "session_5h_credit_usd": 100.0,
        "weekly_7d_credit_usd": 225.0,
        "tiers": {"fable": {"weekly_7d_credit_usd": 75.0}},
    }


@pytest.mark.parametrize(
    "bad_toml,match",
    [
        ('[agents.agy]\nplan = "enterprise-999"\n', "unknown plan 'enterprise-999' for agent 'agy'"),
        ('[agents.codex]\nplan = "ultra-200"\n', "unknown plan 'ultra-200' for agent 'codex'"),
        ("[agents.claude]\nplan = 20\n", "agents.claude.plan: expected a string"),
        ("[agents.claude.credit]\nsession_5h_credit_usd = 0\n", "expected a positive number"),
        ("[agents.claude.credit]\nweekly_7d_credit_usd = -5.0\n", "expected a positive number"),
        ("[agents.claude.credit]\nsession_5h_credit_usd = true\n", "expected a finite number"),
        ("[agents.claude.credit]\nunknown_field = 10.0\n", "unknown keys"),
        ("[agents.agy.credit.tiers.gemini]\n", "expected at least one of session_5h_credit_usd or weekly_7d_credit_usd"),
        ("[agents.agy.credit.tiers.gemini]\nextra = 1.0\n", "unknown keys"),
        ('[agents.agy]\nexclude_quota_groups = "3p"\n', "expected a list of quota-group labels"),
        ('[agents.agy]\nexclude_quota_groups = [""]\n', "expected a non-empty trimmed string"),
    ],
)
def test_invalid_plan_credit_or_exclude_quota_groups_refused(tmp_path, bad_toml, match):
    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text(bad_toml, encoding="utf-8")
    with pytest.raises(AgRouteError, match=match):
        load_config(cfg_file)


def test_exclude_quota_groups_filters_agy_3p_while_keeping_dynamic_gemini_discovery(tmp_path):
    _write_agy_models_cache(
        [
            {"model": "gemini-4-carbon-high", "effort": "high"},
            {"model": "gemini-3.8-flash-medium", "effort": "medium"},
            {"model": "claude-opus-5-5-high", "effort": "high"},
            {"model": "gpt-oss-120b-medium", "effort": "medium"},
        ]
    )
    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text(
        """
[agents.agy]
plan = "ultra-200"
exclude_quota_groups = ["3p"]
""",
        encoding="utf-8",
    )
    router = Router(cfg_file, project=tmp_path)
    res = router.candidates("agy", include_agents=["agy"], now=NOW)
    admitted_models = [c["model"] for c in res["candidates"]]
    assert admitted_models == ["agy/gemini-4-carbon-high", "agy/gemini-3.8-flash-medium"]

    excluded_by_model = {e["model"]: e["reason"] for e in res["excluded"]}
    assert excluded_by_model["claude-opus-5-5-high"] == "quota_group '3p' is excluded in configuration"
    assert excluded_by_model["gpt-oss-120b-medium"] == "quota_group '3p' is excluded in configuration"

    snap = router.usage_show("agy", now=NOW)["agents"]["agy"]
    assert snap["plan"] == "ultra-200"
    assert snap["models"]["claude-opus-5-5-high"]["eligible"] is False
    assert (
        snap["models"]["claude-opus-5-5-high"]["exclusion_reason"]
        == "quota_group '3p' is excluded in configuration"
    )
    assert snap["models"]["gemini-4-carbon-high"]["eligible"] is True


def test_5h_and_weekly_credit_budget_math_host_reserve_unpriced_exclusion_and_inventory_toml(tmp_path):
    # Include an unpriced preview model alongside priced Gemini, Claude (Fable + Opus), and Codex models
    _write_agy_models_cache(
        [
            {"model": "gemini-4-carbon-high", "effort": "high"},
            {"model": "gemini-preview-unpriced-high", "effort": "high"},
        ]
    )
    _write_claude_catalog(["claude-opus-5-5", "claude-fable-5-2"])
    _write_codex_cache(["gpt-6.1-sol"])

    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text(
        """
[agents.agy]
plan = "ultra-200"
host_reserve_pct = 10.0

[agents.claude]
plan = "max-20x"

[agents.codex]
plan = "plus-20"
""",
        encoding="utf-8",
    )
    router = Router(cfg_file, project=tmp_path)

    # 1. Agy: gemini-5h used 25%, gemini-weekly used 80%.
    # When agy is host (reserve = 10%):
    #   pct_left_5h = 100 - 10 - 25 = 65% -> 0.65 * 320 = 208.0 USD
    #   pct_left_7d = 100 - 10 - 80 = 10% -> 0.10 * 1350 = 135.0 USD (7d is tighter!)
    # When agy is NOT host (reserve = 0%):
    #   pct_left_5h = 100 - 25 = 75% -> 0.75 * 320 = 240.0 USD
    #   pct_left_7d = 100 - 80 = 20% -> 0.20 * 1350 = 270.0 USD (5h is tighter!)
    agy_report = json.dumps(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.75,
                                    "reset_time": "2026-11-12T16:00:00Z",
                                },
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.20,
                                    "reset_time": "2026-11-18T00:00:00Z",
                                },
                            ],
                        }
                    ]
                },
            },
        }
    )
    router.usage_ingest("agy", agy_report, now=NOW)

    # 2. Claude (max-20x: 5h=360, 7d=900, fable 7d=300):
    #   session_5h used 50% -> 180.0 USD left
    #   weekly_7d used 10% -> 810.0 USD left for opus (5h is tighter: available=180.0)
    #   fable weekly used 60% -> 40% * 300 = 120.0 USD left for fable (7d is tighter: available=120.0)
    router.usage_set(
        "claude",
        session_used_pct=50.0,
        weekly_used_pct=10.0,
        tier="fable",
        tier_used_pct=60.0,
        now=NOW,
    )

    # 3. Codex (plus-20: 5h=20, 7d=50): only session_5h reported (20% used -> 16.0 USD), weekly_7d is None
    router.usage_set("codex", session_used_pct=20.0, now=NOW)

    res_host_agy = router.candidates("agy", now=NOW)
    by_model = {c["model"]: c for c in res_host_agy["candidates"]}

    # Unpriced preview model is excluded when credit_budget is active!
    assert "agy/gemini-preview-unpriced-high" not in by_model
    assert any(
        e["agent"] == "agy"
        and e["model"] == "gemini-preview-unpriced-high"
        and e["reason"] == "model has no known price required for credit_budget evaluation"
        for e in res_host_agy["excluded"]
    )

    assert by_model["agy/gemini-4-carbon-high"]["credit_budget"] == {
        "available_credit_usd": 67.5,
        "session_5h_remaining_credit_usd": 176.0,
        "weekly_7d_remaining_credit_usd": 67.5,
    }
    assert by_model["claude/claude-opus-5-5"]["credit_budget"] == {
        "available_credit_usd": 144.0,
        "session_5h_remaining_credit_usd": 144.0,
        "weekly_7d_remaining_credit_usd": 765.0,
    }
    assert by_model["claude/claude-fable-5-2"]["credit_budget"] == {
        "available_credit_usd": 105.0,
        "session_5h_remaining_credit_usd": 144.0,
        "weekly_7d_remaining_credit_usd": 105.0,
    }
    # Codex has no weekly_7d_remaining_credit_usd key (no None values in credit_budget)
    assert by_model["codex/gpt-6.1-sol"]["credit_budget"] == {
        "available_credit_usd": 14.0,
        "session_5h_remaining_credit_usd": 14.0,
    }

    # Check non-host agy (only base 10% 5h / 5% 7d reserve deducted when host is codex)
    res_host_codex = router.candidates("codex", now=NOW)
    by_model_codex_host = {c["model"]: c for c in res_host_codex["candidates"]}
    assert by_model_codex_host["agy/gemini-4-carbon-high"]["credit_budget"] == {
        "available_credit_usd": 202.5,
        "session_5h_remaining_credit_usd": 208.0,
        "weekly_7d_remaining_credit_usd": 202.5,
    }

    # Verify TOML inventory rendering with inline credit_budget tables parses cleanly
    toml_str = router.format_inventory_toml("agy", name="router", now=NOW)
    parsed = tomllib.loads(toml_str)
    inv_by_model = {c["model"]: c for c in parsed["inventories"]["router"]}
    assert inv_by_model["agy/gemini-4-carbon-high"]["credit_budget"] == {
        "available_credit_usd": 67.5,
        "session_5h_remaining_credit_usd": 176.0,
        "weekly_7d_remaining_credit_usd": 67.5,
    }
    assert inv_by_model["codex/gpt-6.1-sol"]["credit_budget"] == {
        "available_credit_usd": 14.0,
        "session_5h_remaining_credit_usd": 14.0,
    }


def test_zero_remaining_credit_excludes_model(tmp_path):
    _write_agy_models_cache([{"model": "gemini-4-carbon-high", "effort": "high"}])
    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text(
        """
[agents.agy]
plan = "pro-20"
max_session_used_pct = 95.0
host_reserve_pct = 10.0
""",
        encoding="utf-8",
    )
    router = Router(cfg_file, project=tmp_path)
    # 85% used on gemini-5h ($32):
    # - target (cli surface): 5% base cutoff reserve ($1.6) -> 4.8 - 1.6 = 3.2 USD remaining
    # - host (native surface): 5% base + 10% host = 15% stacked reserve ($4.8) -> 0 USD remaining!
    router.usage_set("agy", tier="gemini-5h", tier_used_pct=85.0, now=NOW)
    snap = router.usage_show("agy", now=NOW)["agents"]["agy"]
    mq = snap["models"]["gemini-4-carbon-high"]
    assert mq["credit_budget"]["available_credit_usd"] == 3.2

    # The reason names the 4.8 USD (15% of 32 USD: 5% base + 10% host) that the stacked reserve holds back.
    with pytest.raises(AgRouteError, match=r"0 USD remaining after 4\.8 USD reserve"):
        router.candidates("agy", include_agents=["agy"], now=NOW)


def test_plan_enforces_live_credit_budget_and_host_affinity(tmp_path, capsys):
    _write_agy_models_cache([{"model": "gemini-4-carbon-high", "effort": "high"}])
    _write_claude_catalog(["claude-opus-5-5"])
    _write_codex_cache(["gpt-6.1-sol"])

    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text(
        """
[routing]
default_host = "agy"
host_affinity_epsilon = 0.50

[agents.agy]
plan = "pro-20"

[agents.claude]
plan = "pro-20"

[agents.codex]
plan = "plus-20"
""",
        encoding="utf-8",
    )
    router = Router(cfg_file, project=tmp_path)
    # Set initial usage:
    # claude pro-20: 5h=18.0 (10% base rsv = 1.8), 7d=45.0 (5% base rsv = 2.25).
    #   With 50% 5h used -> 40% * 18.0 = 7.2 USD; 10% 7d used -> 85% * 45.0 = 38.25 USD.
    # agy pro-20 gemini: 5h=32.0 (10% base rsv = 3.2). With 80% gemini-5h used -> 10% * 32.0 = 3.2 USD.
    router.usage_set("claude", session_used_pct=50.0, weekly_used_pct=10.0, now=NOW)
    router.usage_set("agy", tier="gemini-5h", tier_used_pct=80.0, now=NOW)
    router.usage_set("codex", session_used_pct=10.0, now=NOW)

    # 1. Decision requiring 4.5 USD on claude/claude-opus-5-5 (available 7.2 USD) succeeds.
    # Even though agy/gemini-4-carbon-high is within host_affinity_epsilon (J=2.3 vs 2.0),
    # agy requires 8.0 USD > 3.2 USD available, so host affinity MUST NOT substitute to agy!
    decision = {
        "decision_id": "dec-credit-ok",
        "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"},
        "cap_met": True,
        "needs_review": False,
        "cells": [
            {
                "model": "claude/claude-opus-5-5",
                "effort": "high",
                "J": 2.0,
                "needed_credit_usd": 4.5,
                "cap_met": True,
            },
            {
                "model": "agy/gemini-4-carbon-high",
                "effort": "high",
                "J": 2.3,
                "needed_credit_usd": 8.0,
                "cap_met": True,
            },
        ],
    }
    plan_ok = router.plan("agy", decision, prompt="run within credit", now=NOW)
    assert plan_ok["host_affinity_applied"] is False
    assert plan_ok["target_agent"] == "claude"
    assert plan_ok["needed_credit_usd"] == 4.5
    assert plan_ok["credit_budget"] == {
        "available_credit_usd": 7.2,
        "session_5h_remaining_credit_usd": 7.2,
        "weekly_7d_remaining_credit_usd": 38.25,
    }
    shown = router.show_route(plan_ok["route_id"], now=NOW)
    assert shown["needed_credit_usd"] == 4.5
    assert shown["credit_budget"]["available_credit_usd"] == 7.2

    # 2. Now live usage on claude moves to 85% used on session_5h -> (90 - 85)% * 18.0 = 0.9 USD remaining.
    # Re-running plan with needed_credit_usd = 4.5 > 0.9 raises AgRouteError!
    router.usage_set("claude", session_used_pct=85.0, weekly_used_pct=10.0, now=NOW)
    with pytest.raises(
        AgRouteError,
        match=(
            r"requires 4\.5 USD credit, exceeding remaining credit 0\.9 USD "
            r"\(session_5h_remaining_credit_usd=0\.9, weekly_7d_remaining_credit_usd=38\.25, "
            r"session_5h_reserve_credit_usd=1\.8, weekly_7d_reserve_credit_usd=2\.25\)"
        ),
    ):
        router.plan("agy", decision, prompt="exceeds live credit", now=NOW)

    # 3. Also verify C_run fallback when needed_credit_usd is absent
    decision_c_run = {
        "decision_id": "dec-c-run",
        "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"},
        "candidates": [
            {
                "model": "claude/claude-opus-5-5",
                "effort": "high",
                "J": 2.0,
                "C_run": 3.5,
                "cap_met": True,
            }
        ],
    }
    with pytest.raises(AgRouteError, match=r"requires 3\.5 USD credit, exceeding remaining credit 0\.9 USD"):
        router.plan("agy", decision_c_run, prompt="c_run fallback", now=NOW)


@pytest.mark.parametrize(
    "raw_plan_tier,expected_plan,expected_5h_usd,expected_7d_usd",
    [
        ("Google AI Ultra", "ultra-200", 208.0, 1012.5),
        ("Google AI Pro", "pro-20", 20.8, 101.25),
        ("Google AI Plus", "plus-8", 7.8, 37.5),
        ("Free", "free", 1.95, 7.5),
    ],
)
def test_auto_plan_resolution_for_agy_statusline_and_clear(
    tmp_path, raw_plan_tier, expected_plan, expected_5h_usd, expected_7d_usd
):
    _write_agy_models_cache([{"model": "gemini-4-carbon-high", "effort": "high"}])
    router = Router(project=tmp_path)
    assert router.config.agents["agy"]["plan"] == "auto"

    statusline_payload = json.dumps(
        {
            "plan_tier": raw_plan_tier,
            "quota": {
                "gemini-5h": {
                    "remaining_fraction": 0.75,
                    "reset_time": "2026-11-12T16:00:00Z",
                },
                "gemini-weekly": {
                    "remaining_fraction": 0.80,
                    "reset_time": "2026-11-18T00:00:00Z",
                },
            },
        }
    )
    router.usage_ingest("agy", statusline_payload, now=NOW)
    snap = router.usage_show("agy", now=NOW)["agents"]["agy"]
    assert snap["plan"] == "auto"
    assert snap["detected_plan"] == expected_plan
    assert snap["effective_plan"] == expected_plan
    assert snap["models"]["gemini-4-carbon-high"]["credit_budget"] == {
        "available_credit_usd": expected_5h_usd,
        "session_5h_remaining_credit_usd": expected_5h_usd,
        "weekly_7d_remaining_credit_usd": expected_7d_usd,
    }

    router.usage_clear("agy")
    cleared = router.usage_show("agy", now=NOW)["agents"]["agy"]
    assert cleared["detected_plan"] is None
    assert cleared["effective_plan"] == ""
    assert "credit_budget" not in cleared["models"]["gemini-4-carbon-high"]


@pytest.mark.parametrize(
    "auth_obj,expected_plan,expected_5h_usd",
    [
        ({"planTier": "max_20x", "subscriptionType": "max"}, "max-20x", 144.0),
        ({"planTier": "max_5x", "subscriptionType": "max"}, "max-5x", 36.0),
        ({"planTier": "pro", "subscriptionType": "pro"}, "pro-20", 7.2),
        ({"subscriptionType": "pro"}, "pro-20", 7.2),
    ],
)
def test_auto_plan_resolution_for_claude_and_codex_telemetry(
    tmp_path, auth_obj, expected_plan, expected_5h_usd
):
    _write_claude_catalog(["claude-opus-5-5"])
    _write_codex_cache(["gpt-6.1-sol"])
    router = Router(project=tmp_path)

    # Auth status alone without quota evidence must still be rejected by parse_native_usage
    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        router.usage_ingest("claude", json.dumps(auth_obj), now=NOW)

    # Combined with a quota event, detected_plan is persisted and resolves auto credit
    claude_stream = "\n".join(
        [
            json.dumps(auth_obj),
            json.dumps(
                {
                    "usage_report": {
                        "rate_limits": {
                            "limits": [
                                {
                                    "kind": "five_hour",
                                    "used_pct": 50.0,
                                    "reset_at": "2026-11-12T16:00:00Z",
                                }
                            ]
                        }
                    }
                }
            ),
        ]
    )
    router.usage_ingest("claude", claude_stream, now=NOW)
    c_snap = router.usage_show("claude", now=NOW)["agents"]["claude"]
    assert c_snap["plan"] == "auto"
    assert c_snap["detected_plan"] == expected_plan
    assert c_snap["effective_plan"] == expected_plan
    assert c_snap["models"]["claude-opus-5-5"]["credit_budget"]["available_credit_usd"] == expected_5h_usd

    # Codex rateLimits with planType = "promax" vs "plus" (25% used + 10% base session reserve -> 65% left)
    for raw_codex_plan, exp_codex_plan, exp_credit in (("promax", "pro-500", 325.0), ("plus", "plus-20", 13.0)):
        codex_rpc = json.dumps(
            {
                "id": 2,
                "result": {
                    "rateLimits": {
                        "planType": raw_codex_plan,
                        "primary": {
                            "usedPercent": 25.0,
                            "windowDurationMins": 300,
                            "resetsAt": "2026-11-12T16:00:00Z",
                        },
                    }
                },
            }
        )
        router.usage_ingest("codex", codex_rpc, now=NOW)
        x_snap = router.usage_show("codex", now=NOW)["agents"]["codex"]
        assert x_snap["detected_plan"] == exp_codex_plan
        assert x_snap["effective_plan"] == exp_codex_plan
        assert x_snap["models"]["gpt-6.1-sol"]["credit_budget"]["available_credit_usd"] == exp_credit


def test_explicit_plan_overrides_detected_plan_and_empty_plan_disables_preset(tmp_path):
    _write_agy_models_cache([{"model": "gemini-4-carbon-high", "effort": "high"}])
    statusline = json.dumps(
        {
            "plan_tier": "Google AI Ultra",
            "quota": {
                "gemini-5h": {
                    "remaining_fraction": 0.50,
                    "reset_time": "2026-11-12T16:00:00Z",
                }
            },
        }
    )

    # 1. Explicit plan = "ultra-100" overrides detected "ultra-200" ((50% - 10% rsv) of 80.0 = 32.0 USD)
    cfg_file = tmp_path / "agroute.toml"
    cfg_file.write_text('[agents.agy]\nplan = "ultra-100"\n', encoding="utf-8")
    r_explicit = Router(cfg_file, project=tmp_path)
    r_explicit.usage_ingest("agy", statusline, now=NOW)
    snap_exp = r_explicit.usage_show("agy", now=NOW)["agents"]["agy"]
    assert snap_exp["plan"] == "ultra-100"
    assert snap_exp["detected_plan"] == "ultra-200"
    assert snap_exp["effective_plan"] == "ultra-100"
    assert snap_exp["models"]["gemini-4-carbon-high"]["credit_budget"]["available_credit_usd"] == 32.0

    # 2. Explicit plan = "" disables preset lookup even when detected_plan is "ultra-200"
    cfg_file.write_text('[agents.agy]\nplan = ""\n', encoding="utf-8")
    r_empty = Router(cfg_file, project=tmp_path)
    snap_empty = r_empty.usage_show("agy", now=NOW)["agents"]["agy"]
    assert snap_empty["plan"] == ""
    assert snap_empty["detected_plan"] == "ultra-200"
    assert snap_empty["effective_plan"] == ""
    assert "credit_budget" not in snap_empty["models"]["gemini-4-carbon-high"]

    # 3. Explicit plan = "" with explicit [agents.agy.credit.tiers.gemini] uses only explicit credit (40% of 50.0 = 20.0 USD)
    cfg_file.write_text(
        '[agents.agy]\nplan = ""\n[agents.agy.credit.tiers.gemini]\nsession_5h_credit_usd = 50.0\n',
        encoding="utf-8",
    )
    r_credit_only = Router(cfg_file, project=tmp_path)
    snap_co = r_credit_only.usage_show("agy", now=NOW)["agents"]["agy"]
    assert snap_co["effective_plan"] == ""
    assert snap_co["models"]["gemini-4-carbon-high"]["credit_budget"]["available_credit_usd"] == 20.0


@pytest.mark.parametrize("plan_tier, stored, reported", [
    ("Google AI Ultra", "ultra-200", "Google AI Ultra"), ("free-tier", "free", "free-tier"), ("Preview_Promo", None, "Preview_Promo"),
])
def test_agy_and_claude_adapter_probe_plan_tier_in_isolated_tmp_path(tmp_path, monkeypatch, plan_tier, stored, reported):
    import subprocess
    import sys
    from types import MethodType
    from agroute.adapters import AgyAdapter, ClaudeAdapter, get_adapter
    from agroute.quota_history import read_quota_history

    bindir = tmp_path / "fake-bin"
    bindir.mkdir()

    # Fake `agy` script:
    # - For `-p /usage`, emits standard JSON `/usage` report
    # - For `--settings <json>`, runs `statusLine.command` passing `{"plan_tier": "Google AI Ultra"}` on stdin
    fake_agy = bindir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "if '-p' in args and '/usage' in args:\n"
        "    print(json.dumps({\n"
        "        'status': 'SUCCESS',\n"
        "        'command': {\n"
        "            'name': 'usage',\n"
        "            'data': {\n"
        "                'groups': [{\n"
        "                    'name': 'Gemini Models',\n"
        "                    'buckets': [{'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.8, 'reset_time': '2026-11-12T16:00:00Z'}]\n"
        "                }]\n"
        "            }\n"
        "        }\n"
        "    }))\n"
        "    sys.exit(0)\n"
        "if '--settings' in args:\n"
        "    idx = args.index('--settings')\n"
        "    settings = json.loads(args[idx + 1])\n"
        "    cmd = settings['statusLine']['command']\n"
        "    subprocess.run(cmd, shell=True, input=json.dumps({'plan_tier': '" + plan_tier + "'}), text=True)\n"
        "    try:\n"
        "        sys.stdin.read(2)\n"
        "    except Exception:\n"
        "        pass\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    # Fake `claude` script:
    # - For `auth status`, emits `{"loggedIn": true, "planTier": "max_20x", "subscriptionType": "max"}`
    # - For `-p /usage`, emits stream-json usage_report
    fake_claude = bindir / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['auth', 'status']:\n"
        "    print(json.dumps({'loggedIn': True, 'planTier': 'max_20x', 'subscriptionType': 'max'}))\n"
        "    sys.exit(0)\n"
        "if '-p' in args and '/usage' in args:\n"
        "    print(json.dumps({'usage_report': {'rate_limits': {'limits': [{'kind': 'five_hour', 'used_pct': 20.0, 'reset_at': '2026-11-12T16:00:00Z'}]}}}))\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])

    agy_adapter = get_adapter("agy")
    monkeypatch.setattr(agy_adapter, "probe_plan_tier", MethodType(AgyAdapter.probe_plan_tier, agy_adapter))
    monkeypatch.setattr(agy_adapter, "probe_usage", MethodType(AgyAdapter.probe_usage, agy_adapter))

    claude_adapter = get_adapter("claude")
    monkeypatch.setattr(claude_adapter, "probe_plan_tier", MethodType(ClaudeAdapter.probe_plan_tier, claude_adapter))
    monkeypatch.setattr(claude_adapter, "probe_usage", MethodType(ClaudeAdapter.probe_usage, claude_adapter))

    router = Router(project=tmp_path)
    probed_agy = router.usage_probe("agy", now=NOW)["probed"]["agy"]
    assert probed_agy["detected_plan"] == stored
    assert {row["plan_reported"] for row in read_quota_history(router.config, agent="agy")} == {reported}

    probed_claude = router.usage_probe("claude", now=NOW)["probed"]["claude"]
    assert probed_claude["detected_plan"] == "max-20x"


def test_cli_config_set_plan_and_show_preserve_comments_and_subtables(tmp_path, capsys):
    user_cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(
        "# User-level agroute configuration\n"
        "[routing]\n"
        'default_host = "agy"\n\n'
        "[agents.agy]\n"
        "# Keep 3p excluded\n"
        'plan = "auto" # inline comment\n'
        'exclude_quota_groups = ["3p"]\n\n'
        "[agents.agy.credit.tiers.gemini]\n"
        "weekly_7d_credit_usd = 400.0\n",
        encoding="utf-8",
    )

    # 1. Update user config via CLI `agr config set-plan agy ultra-100 --json`
    rc = main(["config", "set-plan", "agy", "ultra-100", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["agent"] == "agy"
    assert out["plan"] == "ultra-100"
    assert out["scope"] == "user"
    assert out["config_path"] == str(user_cfg.resolve())
    assert out["credit"] == {
        "tiers": {
            "gemini": {"session_5h_credit_usd": 80.0, "weekly_7d_credit_usd": 400.0},
            "3p": {"session_5h_credit_usd": 12.5, "weekly_7d_credit_usd": 25.0},
        }
    }

    raw_after = user_cfg.read_text(encoding="utf-8")
    assert "# User-level agroute configuration" in raw_after
    assert "# Keep 3p excluded" in raw_after
    assert "# inline comment" in raw_after
    assert 'plan = "ultra-100" # inline comment' in raw_after
    assert 'exclude_quota_groups = ["3p"]' in raw_after
    assert "[agents.agy.credit.tiers.gemini]" in raw_after
    assert "weekly_7d_credit_usd = 400.0" in raw_after

    # 2. Update project config via `--project` (inserting new [agents.claude] section)
    rc_proj = main(["config", "set-plan", "claude", "max_20x", "--project", "--json"])
    assert rc_proj == 0
    out_proj = json.loads(capsys.readouterr().out)
    assert out_proj["agent"] == "claude"
    assert out_proj["plan"] == "max-20x"
    assert out_proj["scope"] == "project"
    proj_cfg = Path.cwd() / "agroute.toml"
    assert proj_cfg.is_file()
    assert 'plan = "max-20x"' in proj_cfg.read_text(encoding="utf-8")

    # 3. Inspect via `agr config show --json`
    rc_show = main(["config", "show", "--json"])
    assert rc_show == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["format"] == "agroute-config-v1"
    assert shown["agents"]["agy"]["plan"] == "ultra-100"
    assert shown["agents"]["agy"]["effective_plan"] == "ultra-100"
    assert shown["agents"]["claude"]["plan"] == "max-20x"
    assert shown["agents"]["claude"]["effective_plan"] == "max-20x"

    # 4. Reset to none (`plan = ""`) and back to `auto`
    assert main(["config", "set-plan", "agy", "none", "--json"]) == 0
    out_none = json.loads(capsys.readouterr().out)
    assert out_none["plan"] == ""
    assert main(["config", "set-plan", "agy", "auto", "--json"]) == 0
    out_auto = json.loads(capsys.readouterr().out)
    assert out_auto["plan"] == "auto"

    # 5. Invalid plan name fails cleanly without corrupting file
    assert main(["config", "set-plan", "agy", "invalid-tier", "--json"]) == 1
    capsys.readouterr()
    assert 'plan = "auto"' in user_cfg.read_text(encoding="utf-8")


def test_overlapping_shared_pool_bounds_tier_model_eligibility_and_credit_budget(tmp_path):
    """Models in a tier-specific pool (e.g. claude fable) also consume the overlapping shared pool."""
    _write_claude_catalog(["claude-opus-5-5", "claude-fable-5-2"])
    _write_codex_cache(["gpt-6.1-sol"])

    cfg_path = tmp_path / "agroute.toml"
    cfg_path.write_text(
        '[agents.agy]\nenabled = false\n\n'
        '[agents.claude]\nplan = "max-20x"\n\n'
        '[agents.codex]\nplan = "plus-20"\n',
        encoding="utf-8",
    )
    router = Router(cfg_path, project=tmp_path)
    router.usage_set("codex", session_used_pct=10.0, now=NOW)

    # Case 1: shared weekly_7d is 94% used (1% = 9.0 USD left after 5% base cutoff reserve of 900),
    # while fable is 63% used (32% = 96.0 USD left after 5% base cutoff reserve of 300).
    # Overlapping shared pool is tighter (9.0 < 96.0), so fable's available_credit_usd must be capped at 9.0.
    router.usage_set(
        "claude",
        session_used_pct=10.0,
        weekly_used_pct=94.0,
        tier="fable",
        tier_used_pct=63.0,
        now=NOW,
    )
    cands = router.candidates("codex", now=NOW)
    by_model = {c["model"]: c for c in cands["candidates"]}
    assert "claude/claude-fable-5-2" in by_model
    assert by_model["claude/claude-fable-5-2"]["credit_budget"] == {
        "available_credit_usd": 9.0,
        "session_5h_remaining_credit_usd": 288.0,
        "weekly_7d_remaining_credit_usd": 9.0,
    }

    # Case 2: shared weekly_7d is 100% used (0 USD left), while fable is still 63% used.
    # fable must be ineligible in usage_show and excluded from candidates because the overlapping shared pool is exhausted.
    router.usage_set(
        "claude",
        session_used_pct=0.0,
        weekly_used_pct=100.0,
        tier="fable",
        tier_used_pct=63.0,
        now=NOW,
    )
    usage = router.usage_show("claude", now=NOW)["agents"]["claude"]["models"]
    assert usage["claude-fable-5-2"]["eligible"] is False
    assert "exhausted" in usage["claude-fable-5-2"]["exclusion_reason"] or "shared" in usage["claude-fable-5-2"]["exclusion_reason"]

    cands_exhausted = router.candidates("codex", now=NOW)
    assert all(c["model"] != "claude/claude-fable-5-2" for c in cands_exhausted["candidates"])
    assert any(e["agent"] == "claude" for e in cands_exhausted["excluded"])

    # Case 3: excluding the overlapping "shared" quota group also excludes fable models.
    cfg_excl = tmp_path / "agroute_excl.toml"
    cfg_excl.write_text(
        '[agents.agy]\nenabled = false\n\n'
        '[agents.claude]\nplan = "max-20x"\nexclude_quota_groups = ["shared"]\n\n'
        '[agents.codex]\nplan = "plus-20"\n',
        encoding="utf-8",
    )
    router_excl = Router(cfg_excl, project=tmp_path)
    router_excl.usage_set("codex", session_used_pct=10.0, now=NOW)
    router_excl.usage_set(
        "claude",
        session_used_pct=10.0,
        weekly_used_pct=10.0,
        tier="fable",
        tier_used_pct=10.0,
        now=NOW,
    )
    cands_excl = router_excl.candidates("codex", now=NOW)
    assert all(c["model"] != "claude/claude-fable-5-2" for c in cands_excl["candidates"])
    assert any(
        e["agent"] == "claude"
        and e["model"] == "claude-fable-5-2"
        and e["reason"] == "quota_group 'shared' is excluded in configuration"
        for e in cands_excl["excluded"]
    )

