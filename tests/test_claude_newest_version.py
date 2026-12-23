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
    """Write a catalog of `models`: a list (each with effort `high`) or `{model: [efforts]}`."""
    efforts = models if isinstance(models, dict) else {model: ["high"] for model in models}
    config: dict = {
        "models": [
            {"id": model, "section": "main", "runtime": {"effort_levels": levels, "default_effort": levels[0]}}
            for model, levels in efforts.items()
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


def _claude(tmp_path, host, config_text="", *, profile=None, usage=None):
    """Claude models offered to host, the exclusion reason of each one left out, and the warnings."""
    router = _router(tmp_path, config_text)[2]
    if usage is not None:
        router.usage_set("claude", now=NOW, **usage)
    result = router.candidates(host, include_agents=["claude"], profile=profile, now=NOW)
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


@pytest.mark.parametrize("opus", [["claude-opus-5-5"], ["claude-opus-5-4", "claude-opus-5-5"]])
def test_alias_target_outside_the_inventory_leaves_no_native_cell_of_the_family(tmp_path, opus):
    targets = {"opus": {"default": "claude-opus-5-6"}, "sonnet": {"default": "claude-sonnet-5-5"}}
    _catalog([*opus, "claude-sonnet-5-5"], targets)
    offered, excluded, warnings = _claude(tmp_path, "claude")
    # The launched version is established, so no other version is planned as if it would run.
    assert offered == ["claude/claude-sonnet-5-5"] and warnings == []
    for model in opus:
        assert "'opus' launches claude-opus-5-6" in excluded[model]
        assert "agr models" in excluded[model] and "[[agents.claude.native_candidates]]" in excluded[model]
    # The CLI takes a full model id, so that surface still offers the newest discovered version.
    assert _claude(tmp_path, "codex")[0] == [f"claude/{opus[-1]}", "claude/claude-sonnet-5-5"]


@pytest.mark.parametrize("pinned", ["opus", "my-gateway-deployment"])
def test_a_pinned_alias_without_a_recognized_version_is_no_evidence(tmp_path, monkeypatch, pinned):
    _catalog(["claude-opus-5-5", "claude-opus-5-6"], {"opus": {"default": "claude-opus-5-6"}})
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", pinned)
    offered, excluded, warnings = _claude(tmp_path, "claude")
    assert offered == ["claude/claude-opus-5-6"] and warnings == []
    assert "launches claude-opus-5-6, not claude-opus-5-5" in excluded["claude-opus-5-5"]


def test_a_long_context_cell_is_replaced_only_by_a_newer_long_context_cell(tmp_path):
    _catalog(["claude-opus-5-5[1m]", "claude-opus-5-6"])
    assert _claude(tmp_path, "codex")[0] == ["claude/claude-opus-5-5[1m]", "claude/claude-opus-5-6"]
    _catalog(["claude-opus-5-5[1m]", "claude-opus-5-5", "claude-opus-5-6", "claude-opus-5-6[1m]"])
    offered, excluded, _ = _claude(tmp_path, "codex")
    assert offered == ["claude/claude-opus-5-6", "claude/claude-opus-5-6[1m]"]
    assert "claude-opus-5-6[1m]" in excluded["claude-opus-5-5[1m]"]
    assert excluded["claude-opus-5-5"].endswith(": claude-opus-5-6")


TIER_RESET = "2026-12-07T00:00:00Z"
NEWER_EXCLUDED_BY_PROFILE = '[profiles.focus]\nexclude_models = ["claude-opus-5-6"]\n'


@pytest.mark.parametrize(
    "config_text,profile,usage,reason",
    [
        ("", None, {"tier": "claude-opus-5-6", "tier_used_pct": 100.0, "tier_reset_at": TIER_RESET}, ""),
        ("", None, {"tier": "claude-opus-5-6", "rate_limited": True, "cooldown_until": TIER_RESET}, ""),
        (NEWER_EXCLUDED_BY_PROFILE, "focus", None, "profile 'focus'"),
        ('[profiles.focus]\ninclude_efforts = ["high"]\n', "focus", None, "effort excluded by profile"),
    ],
    ids=["out-of-quota", "rate-limited", "profile-excluded", "no-usable-effort"],
)
def test_cli_surface_keeps_the_older_version_when_the_newer_is_not_eligible(
    tmp_path, config_text, profile, usage, reason
):
    _catalog({"claude-opus-5-5": ["high"], "claude-opus-5-6": ["low"] if "efforts" in config_text else ["high"]})
    offered, excluded, _ = _claude(tmp_path, "codex", config_text, profile=profile, usage=usage)
    assert offered == ["claude/claude-opus-5-5"]
    assert reason in excluded["claude-opus-5-6"] and "newer" not in excluded["claude-opus-5-6"]


def test_a_profile_that_excludes_the_alias_version_leaves_no_native_cell_of_the_family(tmp_path):
    targets = {"opus": {"default": "claude-opus-5-6"}, "sonnet": {"default": "claude-sonnet-5-5"}}
    _catalog(["claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5"], targets)
    offered, excluded, _ = _claude(tmp_path, "claude", NEWER_EXCLUDED_BY_PROFILE, profile="focus")
    assert offered == ["claude/claude-sonnet-5-5"]
    assert "profile 'focus'" in excluded["claude-opus-5-6"] and "'opus' launches" in excluded["claude-opus-5-5"]


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_prices_pending_asks_only_for_the_versions_candidates_would_offer(tmp_path, host):
    _catalog(["claude-opus-9-8", "claude-opus-9-9"], {"opus": {"default": "claude-opus-9-9"}})
    router = _router(tmp_path)[2]
    wanted = [["claude/claude-opus-9-9"]]
    request = router.candidates(host, include_agents=["claude"], now=NOW)["price_request"]
    assert [row["sample_models"] for row in request["unpriced_models"]] == wanted
    pending = router.prices_pending(host, include_agents=["claude"], now=NOW)["price_request"]
    assert [row["sample_models"] for row in pending["unpriced_models"]] == wanted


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


def _launch(monkeypatch, capsys, planned, resolved_model, *, background=True):
    """The hook's answer to a launch: in the background, or a foreground call that has returned."""
    response = {"status": "async_launched" if background else "completed", "agentId": "a1", "description": "worker"}
    if resolved_model is not None:
        response["resolvedModel"] = resolved_model
    tool_input = {"model": "opus", "prompt": f"do the work\nagroute-route: {planned[3]}\n"}
    if background:
        tool_input["run_in_background"] = True
    return _hook(monkeypatch, capsys, planned, "post-tool", {
        "tool_name": "Agent", "tool_input": tool_input, "tool_response": response,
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
    assert listed[0]["feedback"] == feedback


def test_a_launch_that_reports_the_planned_version_behaves_as_before(planned, monkeypatch, capsys):
    assert _launch(monkeypatch, capsys, planned, "claude-opus-5-5") == {}
    route = json.loads(_show(capsys, planned, "--json"))
    assert route["actual_model"] == "claude-opus-5-5" and route["model_mismatch"] is False
    assert "feedback" not in route
    text = _show(capsys, planned)
    assert "Launched model: claude-opus-5-5" in text and "Warning:" not in text and "Feedback" not in text
    reminder = _stop_text(monkeypatch, capsys, planned)
    assert f"howhard observe {DECISION}" in reminder and "--native" not in reminder


@pytest.mark.parametrize("reported", [None, "opus", "my-gateway-deployment", "claude-opus-5-5[1m]"])
def test_a_launch_that_reports_no_recognized_version_behaves_as_before(planned, monkeypatch, capsys, reported):
    assert _launch(monkeypatch, capsys, planned, reported) == {}
    route = json.loads(_show(capsys, planned, "--json"))
    assert route["actual_model"] == reported and route["model_mismatch"] is False
    assert "feedback" not in route
    assert "Warning:" not in _show(capsys, planned)
    reminder = _stop_text(monkeypatch, capsys, planned)
    assert f"howhard observe {DECISION}" in reminder and "--native" not in reminder


def test_a_route_stored_before_any_launch_report_still_loads(planned, capsys):
    route = json.loads(_show(capsys, planned, "--json"))
    assert route["model"] == "claude-opus-5-5"
    assert route["actual_model"] is None and route["model_mismatch"] is False
    assert "feedback" not in route
    assert "Launched model: —" in _show(capsys, planned)


@pytest.mark.parametrize("background,route_status", [(True, "routed"), (False, "done")])
@pytest.mark.parametrize("reported", ["claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6"])
def test_a_mismatch_warning_never_replaces_the_record_of_the_launch(
    planned, monkeypatch, capsys, background, route_status, reported
):
    out = _launch(monkeypatch, capsys, planned, reported, background=background)
    route = json.loads(_show(capsys, planned, "--json"))
    # A foreground call is its own launch and return: its route ends whatever model it reports.
    assert (route["route_status"], route["actual_model"]) == (route_status, reported)
    if reported == "claude-opus-5-5":
        assert out == {} and route["model_mismatch"] is False
    else:
        assert reported in out["hookSpecificOutput"]["additionalContext"] and route["model_mismatch"] is True
        assert route["feedback"]["model"] == f"claude/{reported}"


def _observe(planned, **row):
    journal = planned[0] / ".git" / "howhard" / "outcomes.jsonl"
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"effort": "high", "outcome": "clean", "observed_at": "2026-12-01T00:05:00Z", **row}) + "\n")


def _list_text(capsys, planned):
    assert main(["list", "--current-repo", "--config", str(planned[1]), "--no-user-config"]) == 0
    return capsys.readouterr().out


def test_a_matched_receipt_on_a_mismatched_route_is_flagged_until_corrected(planned, monkeypatch, capsys):
    route_id = planned[3]
    _launch(monkeypatch, capsys, planned, "claude-opus-5-6")
    _observe(planned, id="by-receipt", decision_id=DECISION, model="claude/claude-opus-5-5")

    route = json.loads(_show(capsys, planned, "--json"))
    assert (route["outcome"], route["outcome_source"]) == ("clean", "mismatched_receipt")
    assert route["model_mismatch"] is True and route["feedback"]["mode"] == "raw_native"
    text = _show(capsys, planned)
    assert "Outcome source: mismatched_receipt" in text
    assert "scores the planned claude-opus-5-5, which did not run; it is not an outcome of claude-opus-5-6" in text
    assert "howhard observe <TASK> claude/claude-opus-5-6 high" in text and f"agr close {route_id} --obs" in text
    listed = _list_text(capsys, planned)
    assert " clean! " in listed and "outcome!: recorded with the plan's receipt for a model that did not run" in listed
    rows = planned[2].snapshot(all_repos=False, now="2026-12-01T00:06:00Z")["routes"]
    assert [row["outcome_source"] for row in rows] == ["mismatched_receipt"]

    # The correction the text names: a raw observation of the launched model, linked to the route.
    _observe(planned, id="raw-launched", model="claude/claude-opus-5-6")
    planned[2].close_route(route_id, obs="raw-launched", now="2026-12-01T00:07:00Z")
    route = json.loads(_show(capsys, planned, "--json"))
    assert (route["outcome"], route["outcome_source"], route["execution_id"]) == ("clean", "linked_raw", "raw-launched")
    assert "clean!" not in _list_text(capsys, planned) and "which did not run" not in _show(capsys, planned)


def test_every_flagged_outcome_keeps_its_mark_in_the_list_column(planned, monkeypatch, capsys):
    from agroute.tui import _outcome_cell_label

    _launch(monkeypatch, capsys, planned, "claude-opus-5-6")
    _observe(planned, id="by-receipt", decision_id=DECISION, model="claude/claude-opus-5-5", outcome="interrupted")
    listed = _list_text(capsys, planned)
    (line,) = [ln for ln in listed.splitlines() if planned[3] in ln]
    column = line[9:20]  # ROUTE is 8 wide, then one space, then OUTCOME is 11 wide
    assert column.rstrip().endswith("!") and column.startswith("interrupt"), line
    assert line[20] == " " and line[21:].startswith("native")
    row = planned[2].show_route(planned[3], all_repos=False)
    assert _outcome_cell_label(row) == "interrupted!"  # the TUI table sizes its column to the cell


def test_a_matched_receipt_on_a_matching_route_is_unchanged(planned, monkeypatch, capsys):
    _launch(monkeypatch, capsys, planned, "claude-opus-5-5")
    _observe(planned, id="by-receipt", decision_id=DECISION, model="claude/claude-opus-5-5")
    route = json.loads(_show(capsys, planned, "--json"))
    assert (route["outcome"], route["outcome_source"]) == ("clean", "matched_receipt")
    listed = _list_text(capsys, planned)
    assert " clean " in listed and "clean!" not in listed and "outcome!" not in listed


def test_the_tui_detail_pane_and_table_show_a_mismatch(planned, monkeypatch, capsys):
    from agroute.tui import _detail_text, _outcome_cell_label

    before = _detail_text(planned[2].show_route(planned[3], all_repos=False))
    assert "launched as" not in before and "receipt of the planned model" not in before
    _launch(monkeypatch, capsys, planned, "claude-opus-5-6")
    capsys.readouterr()
    row = planned[2].show_route(planned[3], all_repos=False)
    assert "target: claude/claude-opus-5-5 (high) · launched as claude-opus-5-6 (not as planned) · type:" in _detail_text(row)
    _observe(planned, id="by-receipt", decision_id=DECISION, model="claude/claude-opus-5-5")
    row = planned[2].show_route(planned[3], all_repos=False)
    assert "outcome: clean [receipt of the planned model; the launch ran claude-opus-5-6]" in _detail_text(row)
    assert _outcome_cell_label(row) == "clean!"
