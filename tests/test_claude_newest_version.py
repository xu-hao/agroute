"""Newest Claude version preference and the version a native launch reports (#307)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from agroute import Router
from agroute.cli import main

NOW = "2026-12-01T00:00:00Z"
SESSION = "11111111-aaaa-bbbb-cccc-222222222222"
ALIAS_ENV = tuple(f"ANTHROPIC_DEFAULT_{family}_MODEL" for family in ("OPUS", "SONNET", "HAIKU", "FABLE"))
PROVIDER_ENV = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")


@pytest.fixture(autouse=True)
def _no_ambient_alias_settings(monkeypatch):
    for var in (*ALIAS_ENV, *PROVIDER_ENV):
        monkeypatch.delenv(var, raising=False)


def _catalog(models, alias_targets=None):
    config: dict = {
        "models": [
            {"id": model, "section": "main", "runtime": {"effort_levels": ["high"], "default_effort": "high"}}
            for model in models
        ]
    }
    if alias_targets is not None:
        config["provider_alias_targets"] = alias_targets
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "cache/model-catalog/catalog.json"
    path.write_text(json.dumps({"catalog": {"config": config}}), encoding="utf-8")


def _router(tmp_path, config_text=""):
    root = tmp_path / "repo"
    (root / ".git" / "howhard").mkdir(parents=True, exist_ok=True)
    cfg = root / "agroute.toml"
    cfg.write_text(config_text, encoding="utf-8")
    router = Router(cfg, project=root, include_user_config=False)
    router.usage_set(
        "claude",
        session_used_pct=10.0,
        session_reset_at="2026-12-01T05:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-07T00:00:00Z",
        now=NOW,
    )
    return root, cfg, router


def _claude(tmp_path, host, config_text=""):
    """Claude models offered to host, the exclusion reason of each one left out, and the warnings."""
    router = _router(tmp_path, config_text)[2]
    result = router.candidates(host, include_agents=["claude"], now=NOW)
    offered = [cell["model"] for cell in result["candidates"]]
    excluded = {item["model"]: item["reason"] for item in result["excluded"] if item["model"]}
    return offered, excluded, result["warnings"]


# -- which versions are offered ---------------------------------------------------------------


def test_native_offers_only_the_version_the_alias_launches(tmp_path):
    _catalog(
        ["claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6"],
        {"opus": {"default": "claude-opus-5-6"}, "sonnet": {"default": "claude-sonnet-5-6"}},
    )
    offered, excluded, warnings = _claude(tmp_path, "claude")
    assert offered == ["claude/claude-opus-5-6", "claude/claude-sonnet-5-6"]
    assert "'opus'" in excluded["claude-opus-5-5"] and "claude-opus-5-6" in excluded["claude-opus-5-5"]
    assert warnings == []


def test_native_follows_the_documented_alias_environment_variable(tmp_path, monkeypatch):
    _catalog(["claude-opus-5-5", "claude-opus-5-6"], {"opus": {"default": "claude-opus-5-6"}})
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "claude-opus-5-5")
    offered, excluded, _ = _claude(tmp_path, "claude")
    # The alias is pinned to the older version, so the newer one cannot be launched natively.
    assert offered == ["claude/claude-opus-5-5"]
    assert "claude-opus-5-5" in excluded["claude-opus-5-6"]


def test_native_uses_the_provider_target_when_a_provider_is_selected(tmp_path, monkeypatch):
    _catalog(
        ["claude-opus-5-5", "claude-opus-5-6"],
        {"opus": {"default": "claude-opus-5-6", "per_provider": {"bedrock": "claude-opus-5-5"}}},
    )
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    assert _claude(tmp_path, "claude")[0] == ["claude/claude-opus-5-5"]


def test_unknown_alias_target_is_reported_and_the_newest_version_is_offered(tmp_path):
    _catalog(["claude-opus-5-5", "claude-opus-5-6"])
    offered, excluded, warnings = _claude(tmp_path, "claude")
    assert offered == ["claude/claude-opus-5-6"]
    assert "newer" in excluded["claude-opus-5-5"]
    assert any("'opus'" in w and "cannot be established" in w for w in warnings)


def test_alias_target_outside_the_inventory_is_reported_not_assumed(tmp_path):
    _catalog(["claude-opus-5-5"], {"opus": {"default": "claude-opus-5-6"}})
    offered, excluded, warnings = _claude(tmp_path, "claude")
    # A single discovered version keeps routing; the output says which version the alias launches.
    assert offered == ["claude/claude-opus-5-5"] and excluded == {}
    assert any("claude-opus-5-6" in w and "'opus'" in w for w in warnings)


def test_a_single_version_without_alias_evidence_is_offered_as_before(tmp_path):
    _catalog(["claude-opus-5-5", "claude-sonnet-5-5"])
    offered, excluded, warnings = _claude(tmp_path, "claude")
    assert offered == ["claude/claude-opus-5-5", "claude/claude-sonnet-5-5"]
    assert excluded == {} and warnings == []


def test_cli_surface_drops_the_older_version_when_the_newer_is_eligible(tmp_path):
    _catalog(["claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5"])
    offered, excluded, warnings = _claude(tmp_path, "codex")
    assert offered == ["claude/claude-opus-5-6", "claude/claude-sonnet-5-5"]
    assert "claude-opus-5-6" in excluded["claude-opus-5-5"] and "newer" in excluded["claude-opus-5-5"]
    assert warnings == []


def test_versions_are_compared_as_numbers(tmp_path):
    _catalog(["claude-opus-5-10", "claude-opus-5-9", "claude-opus-5", "claude-haiku-4-5", "claude-haiku-4-5-20251001"])
    offered, excluded, _ = _claude(tmp_path, "codex")
    # 5.10 is newer than 5.9; a dated id is the same version as the undated one.
    assert offered == ["claude/claude-opus-5-10", "claude/claude-haiku-4-5", "claude/claude-haiku-4-5-20251001"]
    assert set(excluded) == {"claude-opus-5-9", "claude-opus-5"}


def test_unrecognized_model_ids_are_left_alone(tmp_path):
    models = ["claude-opus-next", "claude-opus-5-6", "claude-3-5-sonnet-20241022", "claude-sonnet-5-6", "my-opus"]
    _catalog(models, {"opus": {"default": "claude-opus-5-6"}, "sonnet": {"default": "claude-sonnet-5-6"}})
    for host in ("claude", "codex"):
        offered, excluded, _ = _claude(tmp_path, host)
        assert offered == [f"claude/{model}" for model in models] and excluded == {}


PLAN_BUDGET = '[agents.claude]\nplan = "max_20x"\n'


def test_cli_surface_falls_back_to_the_older_version_when_the_newer_is_unpriced(tmp_path):
    # claude-opus-9-9 has no price, which the plan's credit budget requires.
    _catalog(["claude-opus-9-9", "claude-opus-5-5"])
    offered, excluded, _ = _claude(tmp_path, "codex", PLAN_BUDGET)
    assert offered == ["claude/claude-opus-5-5"]
    assert "price" in excluded["claude-opus-9-9"]


def test_native_does_not_offer_an_older_version_the_alias_cannot_launch(tmp_path):
    _catalog(["claude-opus-9-9", "claude-opus-5-5", "claude-sonnet-5-5"], {"opus": {"default": "claude-opus-9-9"}})
    offered, excluded, _ = _claude(tmp_path, "claude", PLAN_BUDGET)
    assert offered == ["claude/claude-sonnet-5-5"]
    assert "price" in excluded["claude-opus-9-9"] and "'opus'" in excluded["claude-opus-5-5"]


@pytest.mark.parametrize("host,surface", [("claude", "native"), ("codex", "cli")])
def test_an_explicit_candidate_list_wins(tmp_path, host, surface):
    _catalog(["claude-opus-5-6"], {"opus": {"default": "claude-opus-5-6"}})
    config_text = "".join(
        f'[[agents.claude.{surface}_candidates]]\nmodel = "{model}"\neffort = "high"\n'
        for model in ("claude-opus-5-5", "claude-opus-5-6")
    )
    offered, excluded, warnings = _claude(tmp_path, host, config_text)
    assert offered == ["claude/claude-opus-5-5", "claude/claude-opus-5-6"]
    assert excluded == {} and warnings == []


def test_codex_and_antigravity_inventories_are_unchanged(tmp_path):
    _catalog(["claude-opus-5-5", "claude-opus-5-6"])
    result = _router(tmp_path)[2].candidates("claude", now=NOW)
    others = [cell["model"] for cell in result["candidates"] if cell["agent"] != "claude"]
    assert others == ["codex/gpt-5.4", "codex/gpt-5.4", "codex/gpt-5.4-mini", "agy/gemini-2.5-pro", "agy/gemini-2.5-flash"]


# -- the version a native launch reports -------------------------------------------------------

EXPLICIT_OPUS_55 = PLAN_BUDGET + '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
DECISION = "a" * 64


@pytest.fixture
def planned(tmp_path):
    """A native Claude route planned for claude-opus-5-5 in a session."""
    root, cfg, router = _router(tmp_path, EXPLICIT_OPUS_55)
    plan = router.plan(
        "claude",
        {"decision_id": DECISION, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        prompt="native worker",
        session_id=SESSION,
        now="2026-12-01T00:01:00Z",
    )
    assert plan["feedback"]["mode"] == "matched_receipt"
    return root, cfg, router, plan["route_id"]


def _hook(monkeypatch, capsys, planned, event, payload):
    root, cfg = planned[0], planned[1]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SESSION, "cwd": str(root), **payload})))
    assert main(["hook", event, "--host", "claude", "--config", str(cfg), "--no-user-config"]) == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out) if out else {}


def _launch(monkeypatch, capsys, planned, resolved_model):
    response = {"status": "async_launched", "agentId": "a1", "description": "worker"}
    if resolved_model is not None:
        response["resolvedModel"] = resolved_model
    return _hook(monkeypatch, capsys, planned, "post-tool", {
        "tool_name": "Agent",
        "tool_input": {"model": "opus", "prompt": f"do the work\nagroute-route: {planned[3]}\n", "run_in_background": True},
        "tool_response": response,
    })


def _show(capsys, planned, *flags):
    cfg, route_id = planned[1], planned[3]
    assert main(["show", route_id, "--current-repo", "--config", str(cfg), "--no-user-config", *flags]) == 0
    return capsys.readouterr().out


def _stop_text(monkeypatch, capsys, planned):
    return _hook(monkeypatch, capsys, planned, "stop", {})["reason"]


def test_a_launch_that_reports_another_version_is_recorded_and_redirects_feedback(planned, monkeypatch, capsys):
    route_id = planned[3]
    out = _launch(monkeypatch, capsys, planned, "claude-opus-5-6")
    warning = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert route_id in warning and "claude-opus-5-5" in warning and "claude-opus-5-6" in warning

    route = json.loads(_show(capsys, planned, "--json"))
    assert route["model"] == "claude-opus-5-5" and route["qualified_model"] == "claude/claude-opus-5-5"
    assert route["actual_model"] == "claude-opus-5-6" and route["model_mismatch"] is True
    feedback = route["feedback"]
    assert feedback["mode"] == "raw_native" and feedback["decision_id"] is None
    assert feedback["unexecuted_decision_id"] == DECISION
    assert feedback["model"] == "claude/claude-opus-5-6" and feedback["effort"] == "high"
    assert feedback["command_template"][:5] == ["howhard", "observe", "<TASK>", "claude/claude-opus-5-6", "high"]
    assert "--native" in feedback["command_template"] and DECISION not in feedback["command_template"]
    assert feedback["close_command_template"][:3] == ["agr", "close", route_id]

    text = _show(capsys, planned)
    assert "Bare model: claude-opus-5-5" in text
    assert "Launched model: claude-opus-5-6" in text
    assert "Warning: the launch reported claude-opus-5-6, not the planned claude-opus-5-5" in text
    assert "howhard observe <TASK> claude/claude-opus-5-6 high" in text and "--native" in text

    reminder = _stop_text(monkeypatch, capsys, planned)
    assert "howhard observe <TASK> claude/claude-opus-5-6 high" in reminder and "--native" in reminder
    assert f"agr close {route_id} --obs <EXECUTION_ID>" in reminder
    assert f"howhard observe {DECISION}" not in reminder
    assert "launched as claude-opus-5-6" in reminder

    listed = planned[2].snapshot(all_repos=False, now="2026-12-01T00:02:00Z")["routes"]
    assert [(row["model"], row["actual_model"], row["model_mismatch"]) for row in listed] == [
        ("claude-opus-5-5", "claude-opus-5-6", True)
    ]


def test_a_launch_that_reports_the_planned_version_behaves_as_before(planned, monkeypatch, capsys):
    assert _launch(monkeypatch, capsys, planned, "claude-opus-5-5") == {}
    route = json.loads(_show(capsys, planned, "--json"))
    assert route["actual_model"] == "claude-opus-5-5" and route["model_mismatch"] is False
    assert route["feedback"]["mode"] == "matched_receipt" and route["feedback"]["decision_id"] == DECISION
    text = _show(capsys, planned)
    assert "Launched model: claude-opus-5-5" in text and "Warning:" not in text
    reminder = _stop_text(monkeypatch, capsys, planned)
    assert f"howhard observe {DECISION}" in reminder and "--native" not in reminder


@pytest.mark.parametrize("reported", [None, "opus", "my-gateway-deployment", "claude-opus-5-5[1m]"])
def test_a_launch_that_reports_no_recognized_version_behaves_as_before(planned, monkeypatch, capsys, reported):
    assert _launch(monkeypatch, capsys, planned, reported) == {}
    route = json.loads(_show(capsys, planned, "--json"))
    assert route["actual_model"] == reported and route["model_mismatch"] is False
    assert route["feedback"]["mode"] == "matched_receipt"
    assert "Warning:" not in _show(capsys, planned)
    reminder = _stop_text(monkeypatch, capsys, planned)
    assert f"howhard observe {DECISION}" in reminder and "--native" not in reminder


def test_a_route_stored_before_any_launch_report_still_loads(planned, capsys):
    route = json.loads(_show(capsys, planned, "--json"))
    assert route["model"] == "claude-opus-5-5"
    assert route["actual_model"] is None and route["model_mismatch"] is False
    assert route["feedback"]["mode"] == "matched_receipt"
    assert "Launched model: —" in _show(capsys, planned)
