"""Behavioral tests for cancelled routes that also carry a graded observation (#352)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agroute import AgRouteError, Router
from agroute.cli import main
from agroute.route_store import append_route_records
from agroute.tui import _detail_text, _modal_detail, _outcome_cell_label

NOW0 = "2026-12-01T00:00:00Z"
RESET_5H = "2026-12-01T05:00:00Z"
RESET_7D = "2026-12-07T00:00:00Z"
SESSION = "11111111-2222-3333-4444-555555555555"

REPO_CFG = """
[agents.codex]
plan = "plus-20"
host_reserve_pct = 0.0
[[agents.codex.native_candidates]]
model = "gpt-5.4"
effort = "high"
[[agents.codex.cli_candidates]]
model = "gpt-5.4"
effort = "high"

[agents.claude]
plan = "max-20x"
host_reserve_pct = 0.0
[[agents.claude.native_candidates]]
model = "claude-opus-4-6"
effort = "high"
[[agents.claude.cli_candidates]]
model = "claude-opus-4-6"
effort = "high"
"""


def _seed_repo(tmp_path: Path, name: str = "repo", *, init_git: bool = True) -> tuple[Path, Path, Path, Path, Router]:
    repo = tmp_path / name
    if init_git:
        hh_dir = repo / ".git" / "howhard"
        state_dir = repo / ".git" / "agroute"
    else:
        hh_dir = repo / ".howhard"
        state_dir = repo / ".agroute"
    hh_dir.mkdir(parents=True, exist_ok=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(REPO_CFG, encoding="utf-8")
    router = Router(cfg, project=repo, state_directory=state_dir if init_git else None, include_user_config=False)
    for agent in ("codex", "claude"):
        router.usage_set(
            agent,
            session_used_pct=10.0,
            session_reset_at=RESET_5H,
            weekly_used_pct=10.0,
            weekly_reset_at=RESET_7D,
            now=NOW0,
        )
    return repo, cfg, state_dir, hh_dir, router


def _decision(decision_id: str, model: str = "claude/claude-opus-4-6", effort: str = "high") -> dict:
    return {
        "format": "howhard-decision-v11",
        "decision_id": decision_id,
        "chosen": {"model": model, "effort": effort},
        "cap_met": True,
        "needs_review": False,
    }


def _append_obs(hh_dir: Path, **fields) -> None:
    path = hh_dir / "outcomes.jsonl"
    row = {
        "id": "obs-1",
        "decision_id": "a" * 64,
        "model": "claude/claude-opus-4-6",
        "effort": "high",
        "outcome": "clean",
        "observed_at": "2026-12-01T01:00:00+00:00",
        **fields,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


@pytest.mark.parametrize("outcome", ["clean", "loud", "silent"])
def test_cancelled_route_with_graded_observation_exposes_contradiction_and_correction(tmp_path, capsys, outcome):
    repo, cfg, state_dir, hh_dir, router = _seed_repo(tmp_path)
    dec_id = "a" * 64
    plan = router.plan(
        "claude",
        _decision(dec_id),
        prompt="Fix parser bug",
        session_id=SESSION,
        now="2026-12-01T00:01:00Z",
    )
    rid = plan["route_id"]
    router.close_route(rid, status="cancelled", now="2026-12-01T00:02:00Z")
    _append_obs(hh_dir, id="obs-graded-run", decision_id=dec_id, outcome=outcome)

    # Route row preserves route_status and outcome while exposing the contradiction kind.
    shown_json = router.show_route(rid, all_repos=False, now="2026-12-01T01:05:00Z")
    assert shown_json["route_status"] == "cancelled"
    assert shown_json["outcome"] == outcome
    assert shown_json["contradictions"] == ["cancelled_and_graded"]

    listed_json = router.list_routes(all_repos=False, now="2026-12-01T01:05:00Z")["routes"]
    assert len(listed_json) == 1
    assert listed_json[0]["contradictions"] == ["cancelled_and_graded"]
    assert listed_json[0]["route_status"] == "cancelled"
    assert listed_json[0]["outcome"] == outcome

    # CLI list marks the outcome with `!` and explains how to see the correction.
    capsys.readouterr()
    assert main(["list", "--current-repo", "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config"]) == 0
    list_text = capsys.readouterr().out
    assert f"{outcome}!" in list_text
    assert "outcome!:" in list_text
    assert "agr show ROUTE_ID" in list_text

    # CLI show and TUI detail helpers name the contradiction and how to correct it.
    assert main(["show", rid, "--current-repo", "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config"]) == 0
    show_text = capsys.readouterr().out
    assert "Contradictions: cancelled_and_graded" in show_text
    assert "Warning:" in show_text
    assert f"agr close {rid} --status done" in show_text
    assert f"agr close {rid} --status switched --superseded-by" in show_text
    assert "[contradicts cancelled route]" in _detail_text(shown_json)
    assert _outcome_cell_label(shown_json) == f"{outcome}!"

    # Applying the named correction (`--status done`) clears the contradiction.
    assert main([
        "close", rid, "--status", "done",
        "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config",
        "--now", "2026-12-01T01:06:00Z",
    ]) == 0
    capsys.readouterr()
    fixed = router.show_route(rid, all_repos=False, now="2026-12-01T01:07:00Z")
    assert fixed["route_status"] == "done"
    assert fixed["outcome"] == outcome
    assert fixed["contradictions"] == []
    assert "Warning:" not in _modal_detail(fixed)


def test_cancelled_route_correction_with_switched_superseded_by_clears_contradiction(tmp_path):
    repo, cfg, state_dir, hh_dir, router = _seed_repo(tmp_path)
    dec_id = "b" * 64
    r1 = router.plan("claude", _decision(dec_id), prompt="v1", now="2026-12-01T00:01:00Z")["route_id"]
    router.close_route(r1, status="cancelled", now="2026-12-01T00:02:00Z")
    _append_obs(hh_dir, id="obs-replanned", decision_id=dec_id, outcome="clean")

    assert router.show_route(r1, all_repos=False)["contradictions"] == ["cancelled_and_graded"]
    router.close_route(r1, status="switched", superseded_by="route-000000000002", now="2026-12-01T01:05:00Z")
    fixed = router.show_route(r1, all_repos=False)
    assert fixed["route_status"] == "switched"
    assert fixed["outcome"] == "clean"
    assert fixed["superseded_by"] == "route-000000000002"
    assert fixed["contradictions"] == []


def test_cancelled_route_with_interrupted_observation_is_not_a_contradiction(tmp_path, capsys):
    repo, cfg, state_dir, hh_dir, router = _seed_repo(tmp_path)
    dec_id = "c" * 64
    rid = router.plan("claude", _decision(dec_id), prompt="Interrupted run", now="2026-12-01T00:01:00Z")["route_id"]
    router.close_route(rid, status="cancelled", now="2026-12-01T00:02:00Z")
    _append_obs(hh_dir, id="obs-int", decision_id=dec_id, outcome="interrupted", cause="cancelled")

    shown = router.show_route(rid, all_repos=False, now="2026-12-01T01:05:00Z")
    assert shown["route_status"] == "cancelled"
    assert shown["outcome"] == "interrupted"
    assert shown["contradictions"] == []
    assert _outcome_cell_label(shown) == "interrupted"
    assert "contradict" not in _detail_text(shown).lower()
    assert "Warning:" not in _modal_detail(shown)

    capsys.readouterr()
    assert main(["list", "--current-repo", "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config"]) == 0
    list_text = capsys.readouterr().out
    assert "interrupted!" not in list_text
    assert "outcome!:" not in list_text


def test_agr_plan_refuses_to_reuse_decision_of_cancelled_route_in_same_or_registered_repo(tmp_path):
    # Same-repository prevention.
    repo_a = tmp_path / "repo-a"
    (repo_a / ".agroute").mkdir(parents=True)
    (repo_a / ".howhard").mkdir(parents=True)
    cfg_a = repo_a / "agroute.toml"
    cfg_a.write_text(REPO_CFG, encoding="utf-8")
    router_a = Router(cfg_a, project=repo_a, include_user_config=False)
    router_a.config_trust()
    router_a.usage_set("claude", session_used_pct=10.0, session_reset_at=RESET_5H, weekly_used_pct=10.0, weekly_reset_at=RESET_7D, now=NOW0)

    dec_id = "d" * 64
    r1 = router_a.plan("claude", _decision(dec_id), prompt="initial", now="2026-12-01T00:01:00Z")["route_id"]
    router_a.close_route(r1, status="cancelled", now="2026-12-01T00:02:00Z")

    with pytest.raises(AgRouteError, match=r"cancelled route"):
        router_a.plan("claude", _decision(dec_id), prompt="reused in same repo", now="2026-12-01T00:03:00Z")

    # Cross-repository prevention via registered spool repositories.
    repo_b = tmp_path / "repo-b"
    (repo_b / ".agroute").mkdir(parents=True)
    (repo_b / ".howhard").mkdir(parents=True)
    cfg_b = repo_b / "agroute.toml"
    cfg_b.write_text(REPO_CFG, encoding="utf-8")
    router_b = Router(cfg_b, project=repo_b, include_user_config=False)
    router_b.config_trust()
    router_b.usage_set("claude", session_used_pct=10.0, session_reset_at=RESET_5H, weekly_used_pct=10.0, weekly_reset_at=RESET_7D, now=NOW0)

    with pytest.raises(AgRouteError, match=r"cancelled route"):
        router_b.plan("claude", _decision(dec_id), prompt="reused in another repo", now="2026-12-01T00:04:00Z")


def test_agr_close_cancelled_warns_when_graded_observation_or_launch_exists(tmp_path, capsys):
    repo, cfg, state_dir, hh_dir, router = _seed_repo(tmp_path)
    dec_obs = "e" * 64
    r_obs = router.plan("claude", _decision(dec_obs), prompt="already graded", now="2026-12-01T00:01:00Z")["route_id"]
    _append_obs(hh_dir, id="obs-before-cancel", decision_id=dec_obs, outcome="clean")

    capsys.readouterr()
    assert main([
        "close", r_obs, "--status", "cancelled",
        "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config",
        "--now", "2026-12-01T01:05:00Z", "--json",
    ]) == 0
    closed_obs = json.loads(capsys.readouterr().out)
    assert closed_obs["close_status"] == "cancelled"
    assert any("contradiction" in w and "clean" in w for w in closed_obs.get("warnings", []))

    dec_launched = "f" * 64
    r_launched = router.plan("claude", _decision(dec_launched), prompt="launched", now="2026-12-01T00:02:00Z")["route_id"]
    append_route_records(state_dir, [{
        "format": "agroute-route-attach-v1",
        "route_id": r_launched,
        "attached_at": "2026-12-01T00:02:10Z",
        "subagent_id": "agent-123",
    }])
    closed_launched = router.close_route(r_launched, status="cancelled", now="2026-12-01T00:03:00Z")
    assert any("--replaces" in w for w in closed_launched.get("warnings", []))


def test_stop_hook_reminder_warns_against_cancelling_running_or_replanned_routes(tmp_path, monkeypatch, capsys):
    repo, cfg, state_dir, hh_dir, router = _seed_repo(tmp_path)
    plan = router.plan("claude", _decision("1" * 64), prompt="task", session_id=SESSION, now="2026-12-01T00:01:00Z")
    rid = plan["route_id"]

    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "session_id": SESSION, "cwd": str(repo), "stop_hook_active": False,
    })))
    capsys.readouterr()
    assert main(["hook", "stop", "--host", "claude", "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config"]) == 0
    resp = json.loads(capsys.readouterr().out)
    reason = resp["reason"]
    assert f"agr close {rid} --status cancelled" in reason
    assert "agr plan --replaces" in reason
    assert "running" in reason.lower()


def test_calibration_counts_cancelled_and_graded_run_once_and_does_not_drop_measured_use(tmp_path):
    # Case A: single cancelled route whose execution actually ran and produced a clean observation.
    repo, cfg, state_dir, hh_dir, router = _seed_repo(tmp_path)
    dec_a = "2" * 64
    r_a = router.plan(
        "codex",
        _decision(dec_a, model="codex/gpt-5.4"),
        prompt="mistakenly cancelled",
        now="2026-12-01T00:05:00Z",
    )["route_id"]
    router.close_route(r_a, status="cancelled", now="2026-12-01T00:06:00Z")
    _append_obs(
        hh_dir,
        id="obs-single-cancelled",
        decision_id=dec_a,
        model="codex/gpt-5.4",
        outcome="clean",
        needed_credit_usd=2.0,
        observed_at="2026-12-01T00:20:00+00:00",
    )
    router.usage_set(
        "codex",
        session_used_pct=20.0,
        session_reset_at=RESET_5H,
        weekly_used_pct=15.0,
        weekly_reset_at=RESET_7D,
        now="2026-12-01T00:25:00Z",
    )
    cal_a = router.usage_show(agent="codex", now="2026-12-01T00:25:00Z")["agents"]["codex"]["credit_calibration"]["shared"]["session_5h"]
    assert cal_a["matched_intervals"] == 1
    prior = cal_a["prior_credit_usd"]
    assert cal_a["calibrated_credit_usd"] == pytest.approx((0.20 * prior + 2.0) / (0.20 + 0.10))

    # Case B: a cancelled route created BEFORE t_prev sharing decision_id with a later non-cancelled route
    # created AFTER t_prev must not contaminate the later interval or drop its measured use.
    dec_b = "3" * 64
    # Cancelled route planned at 00:26 (before 00:35 anchor snapshot), cancelled at 00:27.
    r_old = router.plan(
        "codex",
        _decision(dec_b, model="codex/gpt-5.4"),
        prompt="old abandoned",
        now="2026-12-01T00:26:00Z",
    )["route_id"]
    router.close_route(r_old, status="cancelled", now="2026-12-01T00:27:00Z")

    # Snapshot at 00:35 advances last_snapshot to 00:35 (20% -> 25%), after r_old was planned & cancelled.
    _append_obs(
        hh_dir,
        id="obs-anchor-step",
        decision_id="4" * 64,
        model="codex/gpt-5.4",
        outcome="clean",
        needed_credit_usd=1.0,
        observed_at="2026-12-01T00:30:00+00:00",
    )
    router.usage_set(
        "codex",
        session_used_pct=25.0,
        session_reset_at=RESET_5H,
        weekly_used_pct=17.0,
        weekly_reset_at=RESET_7D,
        now="2026-12-01T00:35:00Z",
    )
    assert router.usage_show(agent="codex", now="2026-12-01T00:35:00Z")["agents"]["codex"]["credit_calibration"]["shared"]["session_5h"]["matched_intervals"] == 2

    # Non-cancelled sibling route created in the new interval at 00:40 (simulate historical legacy store
    # where the same decision_id was reused before #352 prevented it).
    append_route_records(state_dir, [{
        "format": "agroute-route-v1",
        "route_id": "route-legacy000002",
        "created_at": "2026-12-01T00:40:00Z",
        "repository": str(repo),
        "repository_id": repo.name,
        "host_agent": "codex",
        "target_agent": "codex",
        "execution_mode": "native",
        "decision_id": dec_b,
        "cap_met": True,
        "needs_review": False,
        "howhard_cell": {"model": "codex/gpt-5.4", "effort": "high"},
        "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high", "surface": "native"},
        "role": "Task Worker",
        "invocation": {"kind": "native_tool", "tool_name": "spawn_agent", "parameters": {}},
        "fallback": None,
        "feedback": None,
    }])
    _append_obs(
        hh_dir,
        id="obs-reused-decision",
        decision_id=dec_b,
        model="codex/gpt-5.4",
        outcome="clean",
        needed_credit_usd=2.0,
        observed_at="2026-12-01T00:45:00+00:00",
    )
    router.usage_set(
        "codex",
        session_used_pct=35.0,
        session_reset_at=RESET_5H,
        weekly_used_pct=20.0,
        weekly_reset_at=RESET_7D,
        now="2026-12-01T00:50:00Z",
    )
    cal_b = router.usage_show(agent="codex", now="2026-12-01T00:50:00Z")["agents"]["codex"]["credit_calibration"]["shared"]["session_5h"]
    assert cal_b["matched_intervals"] == 3
