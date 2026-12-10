"""Antigravity native delegation through the `swarm` tool for concrete model/effort cells (#33)."""

import json
import os
from pathlib import Path
import time

import pytest

from agroute import AgRouteError, Router
from agroute.adapters import get_adapter
from agroute.cli import main
from agroute.discovery import parse_agy_models_output

NOW = "2026-11-12T12:00:00Z"

# Verbatim `agy models` listing from a host with Antigravity installed.
AGY_MODELS = """Fetching available models...
gemini-4-carbon-medium\tGemini 4 Carbon (Medium)
gemini-4-carbon-high\tGemini 4 Carbon (High)
gemini-4-carbon-low\tGemini 4 Carbon (Low)
gemini-4-argon-medium\tGemini 4 Argon (Medium)
gemini-4-argon-high\tGemini 4 Argon (High)
gemini-4-argon-low\tGemini 4 Argon (Low)
gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)
gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)
gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)
gemini-3.8-flash-high\tGemini 3.8 Flash (High)
gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)
gemini-3.8-flash-low\tGemini 3.8 Flash (Low)
claude-opus-5-5-low\tClaude Opus 5.5 (Low)
claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)
claude-opus-5-5-high\tClaude Opus 5.5 (High)
claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)
claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)
claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)
gpt-oss-120b-medium\tGPT-OSS 120B (Medium)
"""

SLUGS = [line.split("\t")[0] for line in AGY_MODELS.splitlines()[1:]]


@pytest.fixture
def agy_models():
    (Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json").write_text(json.dumps({
        "format": "agroute-agy-models-cache-v1", "fetched_at": time.time(),
        "candidates": parse_agy_models_output(AGY_MODELS)}), encoding="utf-8")


def agy_host_candidates(tmp_path, capsys, *extra):
    output = tmp_path / "candidates.json"
    argv = ["candidates", "--host", "agy", "--include-agents", "agy", "--no-user-config",
            "--state-dir", str(tmp_path / "state"), "--now", NOW, "--output", str(output), "--json", *extra]
    assert main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    return {cell["model"]: cell for cell in payload["candidates"]}


def test_agy_host_candidates_are_the_concrete_agy_models_cells(tmp_path, capsys, agy_models):
    cells = agy_host_candidates(tmp_path, capsys)
    assert set(cells) == {f"agy/{slug}" for slug in SLUGS}
    for slug in SLUGS:
        assert cells[f"agy/{slug}"]["effort"] == slug.rsplit("-", 1)[1]
    for tier in ("pro", "flash", "flash_lite"):
        assert f"agy/{tier}" not in cells
    for effort in ("low", "medium", "high"):
        card = cells[f"agy/gemini-4-carbon-{effort}"]["rate_card"]
        assert (card["provider"], card["model"]) == ("google", f"agy/gemini-4-carbon-{effort}")
        assert card["rates"]["input"] == pytest.approx(2.00)
        assert card["rates"]["output"] == pytest.approx(10.00)
        assert card["rates"]["cache_read"] == pytest.approx(0.10)
        assert not card["source"].startswith("guess:")
        card = cells[f"agy/gemini-4-hydrogen-{effort}"]["rate_card"]
        assert (card["provider"], card["model"]) == ("google", f"agy/gemini-4-hydrogen-{effort}")
        assert card["rates"]["input"] == pytest.approx(1.50)
        assert card["rates"]["output"] == pytest.approx(7.50)
        assert card["rates"]["cache_read"] == pytest.approx(0.075)
        assert not card["source"].startswith("guess:")
        card = cells[f"agy/claude-opus-5-5-{effort}"]["rate_card"]
        assert (card["provider"], card["rates"]["input"]) == ("anthropic", 4)


def test_agy_host_candidates_match_the_cli_surface(tmp_path, capsys, agy_models):
    native = agy_host_candidates(tmp_path, capsys)
    output = tmp_path / "cli.json"
    assert main(["candidates", "--host", "claude", "--include-agents", "agy", "--no-user-config",
                 "--state-dir", str(tmp_path / "state"), "--now", NOW, "--output", str(output), "--json"]) == 0
    cli = {cell["model"]: cell for cell in json.loads(capsys.readouterr().out)["candidates"]}
    assert native == cli


def plan(tmp_path, model, effort, *, config=None, role="Parser Builder", prompt="implement parser", workspace="inherit"):
    router = Router(config, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    return router.plan(
        "agy",
        {"decision_id": "dec-swarm", "chosen": {"model": model, "effort": effort},
         "cap_met": True, "needs_review": False},
        prompt=prompt,
        role=role,
        workspace=workspace,
    )


def test_concrete_slug_plans_a_swarm_worker(tmp_path, agy_models):
    result = plan(tmp_path, "agy/claude-opus-5-5-high", "high", workspace="share")
    assert result["execution_mode"] == "native"
    route_id = result["route_id"]
    assert result["invocation"] == {
        "kind": "native_tool",
        "tool_name": "swarm",
        "parameters": {
            "action": "add",
            # The roster name is the route ID, so a hook can link the worker back to its route.
            "name": route_id,
            "model": "claude-opus-5-5-high",
            "workspace": "share",
            "brief": f"implement parser\n\nagroute-route: {route_id}",
        },
        "route_token": f"agroute-route: {route_id}",
        "route_token_embedded": True,
    }
    assert result["fallback"]["argv"][:2] == ["agr", "exec"]
    assert result["fallback"]["worker_argv"][:7] == [
        "agy", "--output-format", "stream-json", "--model", "claude-opus-5-5-high", "--effort", "high",
    ]


def test_carbon_slug_plans_a_swarm_worker(tmp_path, agy_models):
    result = plan(tmp_path, "agy/gemini-4-carbon-medium", "medium", role="Doc Writer")
    assert result["invocation"]["tool_name"] == "swarm"
    assert result["invocation"]["parameters"]["model"] == "gemini-4-carbon-medium"
    assert result["invocation"]["parameters"]["name"] == result["route_id"]


@pytest.mark.parametrize("tier", ["pro", "flash", "flash_lite", "inherit"])
def test_configured_legacy_tier_plans_invoke_subagent(tmp_path, tier):
    config = tmp_path / "agroute.toml"
    config.write_text(f'[[agents.agy.native_candidates]]\nmodel = "{tier}"\neffort = "standard"\n', encoding="utf-8")
    result = plan(tmp_path, f"agy/{tier}", "standard", config=config)
    route_id = result["route_id"]
    assert result["invocation"] == {
        "kind": "native_tool",
        "tool_name": "invoke_subagent",
        "parameters": {
            "TypeName": "self",
            "Model": tier,
            "Role": "Parser Builder",
            "Workspace": "inherit",
            "Prompt": f"implement parser\n\nagroute-route: {route_id}",
        },
        "route_token": f"agroute-route: {route_id}",
        "route_token_embedded": True,
    }


def test_configured_concrete_native_candidate_is_accepted(tmp_path):
    config = tmp_path / "agroute.toml"
    config.write_text('[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n',
                      encoding="utf-8")
    result = plan(tmp_path, "agy/gemini-4-carbon-high", "high", config=config)
    assert result["invocation"]["tool_name"] == "swarm"


def test_configured_native_candidate_rejects_a_non_slug(tmp_path):
    config = tmp_path / "agroute.toml"
    config.write_text('[[agents.agy.native_candidates]]\nmodel = "Gemini Carbon!"\neffort = "high"\n',
                      encoding="utf-8")
    with pytest.raises(AgRouteError, match="Antigravity native"):
        Router(config, project=tmp_path, include_user_config=False)


@pytest.mark.parametrize(
    "role,name",
    [
        ("Parser Builder", "parser-builder"),
        ("  Review / QA  v2 ", "review-qa-v2"),
        ("docs_writer", "docs-writer"),
        ("", "task-worker"),
        ("!!!", "task-worker"),
        ("all", "task-worker"),
        ("Coordinator", "task-worker"),
        ("Empirical Credit Pool Calibration Worker", "empirical-credit-pool-ca"),
        ("12345678901234567890123-trailing", "12345678901234567890123"),
        ("a" * 30, "a" * 24),
    ],
)
def test_swarm_worker_name_is_a_clean_roster_slug(role, name):
    invocation = get_adapter("agy").build_native_invocation("gemini-4-argon-high", "high", role=role)
    assert invocation["parameters"]["name"] == name
    assert len(invocation["parameters"]["name"]) <= 24
    assert not invocation["parameters"]["name"].endswith("-")
    assert "brief" not in invocation["parameters"]


def test_fixed_effort_agy_models_omit_effort_flag_in_cli_and_fallback(tmp_path):
    raw = (
        "Fetching available models...\n"
        "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
        "gemini-pro-orchestrator\tOrchestrator (Carbon)\n"
        "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
        "gemini-pro-orchestrator-argon\tOrchestrator (Argon)\n"
    )
    parsed = parse_agy_models_output(raw)
    by_model = {c["model"]: c for c in parsed}
    assert by_model["gemini-4-neon-low"]["supports_effort"] is True
    for slug in ("gemini-pro-orchestrator", "gemini-pro-orchestrator-neon", "gemini-pro-orchestrator-argon"):
        assert by_model[slug]["effort"] is None
        assert by_model[slug]["supports_effort"] is False

    (Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json").write_text(
        json.dumps({"format": "agroute-agy-models-cache-v1", "fetched_at": time.time(), "candidates": parsed}),
        encoding="utf-8",
    )

    # Native agy host -> fallback CLI omits --effort for fixed-effort orchestrator and records effort=None.
    native_plan = plan(tmp_path, "agy/gemini-pro-orchestrator-argon", None, prompt="review PR")
    assert native_plan["execution_mode"] == "native"
    assert native_plan["resolved_target"]["effort"] is None
    assert native_plan["howhard_cell"]["effort"] is None
    assert native_plan["feedback"]["effort"] is None
    assert native_plan["fallback"]["feedback"]["effort"] is None
    assert native_plan["fallback"]["feedback"]["command_template"][:5] == [
        "howhard", "observe", "<TASK>", "agy/gemini-pro-orchestrator-argon", "<clean|loud|silent|interrupted>",
    ]
    assert native_plan["fallback"]["worker_argv"] == [
        "agy", "--output-format", "stream-json", "--model", "gemini-pro-orchestrator-argon", "-p", "review PR",
    ]
    assert "--effort" not in native_plan["fallback"]["argv"]

    # supports_effort must never leak into howhard candidate cells.
    cands_out = Router(project=tmp_path, state_directory=tmp_path / "state", include_user_config=False).candidates("agy")
    assert all("supports_effort" not in cell for cell in cands_out["candidates"])
    orch_cands = [c for c in cands_out["candidates"] if "orchestrator" in c["model"]]
    assert len(orch_cands) == 3
    assert all(c["effort"] is None for c in orch_cands)

    # Cross-agent claude -> agy CLI omits --effort for fixed-effort orchestrator, keeps --effort for effort-variant slug.
    router = Router(project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    cli_orch = router.plan(
        "claude",
        {"decision_id": "dec-orch", "chosen": {"model": "agy/gemini-pro-orchestrator", "effort": None},
         "cap_met": True, "needs_review": False},
        prompt="audit",
    )
    assert cli_orch["execution_mode"] == "cli"
    assert cli_orch["resolved_target"]["effort"] is None
    assert cli_orch["invocation"]["worker_argv"] == [
        "agy", "--output-format", "stream-json", "--model", "gemini-pro-orchestrator", "-p", "audit",
    ]
    assert "--effort" not in cli_orch["invocation"]["argv"]

    cli_neon = router.plan(
        "claude",
        {"decision_id": "dec-neon", "chosen": {"model": "agy/gemini-4-neon-low", "effort": "low"},
         "cap_met": True, "needs_review": False},
        prompt="audit",
    )
    assert cli_neon["invocation"]["worker_argv"] == [
        "agy", "--output-format", "stream-json", "--model", "gemini-4-neon-low", "--effort", "low", "-p", "audit",
    ]


def test_legacy_agy_cache_without_supports_effort_still_omits_effort_for_fixed_effort_slug(tmp_path):
    legacy = [
        {"model": "gemini-pro-orchestrator-argon", "effort": "medium", "tier": "pro", "display_name": "Orchestrator (Argon)"},
        {"model": "gemini-4-neon-low", "effort": "low", "tier": "pro", "display_name": "Gemini 4 Neon (Low)"},
    ]
    (Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json").write_text(
        json.dumps({"format": "agroute-agy-models-cache-v1", "fetched_at": time.time(), "candidates": legacy}),
        encoding="utf-8",
    )
    orch = plan(tmp_path, "agy/gemini-pro-orchestrator-argon", None, prompt="audit")
    assert orch["resolved_target"]["effort"] is None
    assert "--effort" not in orch["fallback"]["worker_argv"]
    neon = plan(tmp_path, "agy/gemini-4-neon-low", "low", prompt="audit")
    assert "--effort" in neon["fallback"]["worker_argv"]


def test_configured_supports_effort_false_omits_effort_flag(tmp_path):
    config = tmp_path / "agroute.toml"
    config.write_text(
        '[[agents.agy.native_candidates]]\nmodel = "custom-fixed-model"\neffort = "medium"\nsupports_effort = false\n'
        '[[agents.agy.cli_candidates]]\nmodel = "custom-fixed-model"\neffort = "medium"\nsupports_effort = false\n',
        encoding="utf-8",
    )
    native_plan = plan(tmp_path, "agy/custom-fixed-model", "medium", config=config, prompt="check")
    assert native_plan["fallback"]["worker_argv"] == [
        "agy", "--output-format", "stream-json", "--model", "custom-fixed-model", "-p", "check",
    ]
    router = Router(config, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    cli_plan = router.plan(
        "claude",
        {"decision_id": "dec-custom", "chosen": {"model": "agy/custom-fixed-model", "effort": "medium"},
         "cap_met": True, "needs_review": False},
        prompt="check",
    )
    assert cli_plan["invocation"]["worker_argv"] == [
        "agy", "--output-format", "stream-json", "--model", "custom-fixed-model", "-p", "check",
    ]

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text(
        '[[agents.agy.cli_candidates]]\nmodel = "custom-fixed-model"\neffort = "medium"\nsupports_effort = "no"\n',
        encoding="utf-8",
    )
    with pytest.raises(AgRouteError, match="supports_effort"):
        Router(bad_cfg, project=tmp_path, include_user_config=False)
