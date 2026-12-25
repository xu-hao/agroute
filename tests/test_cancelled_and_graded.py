"""Behavioral tests for cancelled routes that also carry a graded observation (#352)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

import pytest

from agroute import AgRouteError, Router
from agroute.cli import main
from agroute.route_store import append_route_records
from agroute.tui import _detail_text, _modal_detail, _outcome_cell_label

textual = pytest.importorskip("textual", reason="the TUI dependency is not installed")
from agroute.tui import build_app  # noqa: E402
from textual.widgets import DataTable, Static  # noqa: E402
from tui_helpers import settle  # noqa: E402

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


def _seed_repo(
    tmp_path: Path, name: str = "repo", *, init_git: bool = True, extra_cfg: str = ""
) -> tuple[Path, Path, Path, Path, Router]:
    repo = tmp_path / name
    if init_git:
        hh_dir = repo / ".git" / "howhard"
        state_dir = repo / ".git" / "agroute"
    else:
        hh_dir = repo / ".howhard"
        state_dir = repo / ".agroute"
    hh_dir.mkdir(parents=True, exist_ok=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(REPO_CFG + ("\n" + extra_cfg if extra_cfg else ""), encoding="utf-8")
    router = Router(cfg, project=repo, state_directory=state_dir if init_git else None, include_user_config=False)
    if not init_git:
        router.config_trust()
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

    # CLI list marks the outcome with `?` (distinct from `!`) and explains `outcome?:`.
    capsys.readouterr()
    assert main(["list", "--current-repo", "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config"]) == 0
    list_text = capsys.readouterr().out
    assert f"{outcome}?" in list_text
    assert f"{outcome}!" not in list_text
    assert "outcome?:" in list_text
    assert "outcome!:" not in list_text
    assert "agr show ROUTE_ID" in list_text

    # CLI show and TUI detail helpers name the contradiction and how to correct it.
    assert main(["show", rid, "--current-repo", "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config"]) == 0
    show_text = capsys.readouterr().out
    assert "Contradictions: cancelled_and_graded" in show_text
    assert "Warning:" in show_text
    assert f"agr close {rid} --status done" in show_text
    assert f"agr close {rid} --status switched --superseded-by" in show_text
    assert "[contradicts cancelled route]" in _detail_text(shown_json)
    assert _outcome_cell_label(shown_json) == f"{outcome}?"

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


def test_list_and_outcome_cell_distinguish_mismatched_receipt_from_cancelled_and_graded(tmp_path, capsys):
    repo, cfg, state_dir, hh_dir, router = _seed_repo(tmp_path)
    dec_cg = "1" * 64
    r_cg = router.plan("claude", _decision(dec_cg), prompt="cancelled+clean", now="2026-12-01T00:01:00Z")["route_id"]
    router.close_route(r_cg, status="cancelled", now="2026-12-01T00:02:00Z")
    _append_obs(hh_dir, id="obs-cg", decision_id=dec_cg, outcome="clean")

    dec_mm = "2" * 64
    r_mm = router.plan("claude", _decision(dec_mm), prompt="mismatched", now="2026-12-01T00:03:00Z")["route_id"]
    append_route_records(state_dir, [{
        "format": "agroute-agent-event-v1",
        "host": "claude",
        "agent_id": "agent-mm",
        "owner_session_id": SESSION,
        "event": "started",
        "reason": None,
        "source": "hook:PostToolUse:Agent",
        "at": "2026-12-01T00:03:05Z",
        "route_id": r_mm,
        "model": "claude-opus-4-7",
    }])
    _append_obs(hh_dir, id="obs-mm", decision_id=dec_mm, outcome="clean")

    capsys.readouterr()
    assert main(["list", "--current-repo", "--config", str(cfg), "--state-dir", str(state_dir), "--no-user-config"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    cg_line = next(ln for ln in lines if r_cg in ln)
    mm_line = next(ln for ln in lines if r_mm in ln)
    assert " clean? " in cg_line
    assert " clean! " in mm_line
    footer_marks = [ln.split(":", 1)[0] for ln in lines if ln.startswith("outcome")]
    assert footer_marks == ["outcome!", "outcome?"]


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
    assert "interrupted?" not in list_text
    assert "interrupted!" not in list_text
    assert "outcome?:" not in list_text


def test_agr_plan_refuses_to_reuse_decision_of_cancelled_route_in_same_or_registered_repo(tmp_path):
    repo_a, _, _, _, router_a = _seed_repo(tmp_path, "repo-a", init_git=False)

    dec_id = "d" * 64
    r1 = router_a.plan("claude", _decision(dec_id), prompt="initial", now="2026-12-01T00:01:00Z")["route_id"]
    router_a.close_route(r1, status="cancelled", now="2026-12-01T00:02:00Z")

    with pytest.raises(AgRouteError, match=r"cancelled route"):
        router_a.plan("claude", _decision(dec_id), prompt="reused in same repo", now="2026-12-01T00:03:00Z")

    _, _, _, _, router_b = _seed_repo(tmp_path, "repo-b", init_git=False)
    with pytest.raises(AgRouteError, match=r"cancelled route"):
        router_b.plan("claude", _decision(dec_id), prompt="reused in another repo", now="2026-12-01T00:04:00Z")


def test_locked_damaged_and_unindexed_other_store_is_skipped_without_waiting_or_writing(tmp_path):
    repo_other, _, state_other, _, router_other = _seed_repo(tmp_path, "repo other", init_git=False)
    other_db = state_other / "routes.sqlite3"
    r_seed = router_other.plan("claude", _decision("e" * 64), prompt="other", now="2026-12-01T00:01:00Z")["route_id"]
    router_other.close_route(r_seed, status="cancelled", now="2026-12-01T00:02:00Z")

    repo_main, _, _, _, router_main = _seed_repo(tmp_path, "repo-main", init_git=False)

    # 1. Locked other store with BEGIN EXCLUSIVE (DELETE journal mode): must not wait 30s.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1]); "
            "c.execute('PRAGMA journal_mode=DELETE'); c.execute('BEGIN EXCLUSIVE'); "
            "print('LOCKED', flush=True); time.sleep(5)",
            str(other_db),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        t0 = time.monotonic()
        res = router_main.plan("claude", _decision("f" * 64), prompt="main fresh", now="2026-12-01T00:05:00Z")
        elapsed = time.monotonic() - t0
        assert res["route_id"].startswith("route-")
        assert elapsed < 3.0
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    # 2. Unindexed other store must never have its index rebuilt or file modified by a check in main.
    with sqlite3.connect(other_db) as db:
        db.execute("DROP TABLE route_index")
        db.execute("DROP TABLE route_summaries")
        db.execute("DROP TABLE route_index_meta")
        db.commit()
    before_bytes = other_db.read_bytes()
    res2 = router_main.plan("claude", _decision("1" * 64), prompt="main fresh 2", now="2026-12-01T00:06:00Z")
    assert res2["route_id"].startswith("route-")
    assert other_db.read_bytes() == before_bytes
    with pytest.raises(AgRouteError, match=r"cancelled route"):
        router_main.plan("claude", _decision("e" * 64), prompt="fallback scan finds it", now="2026-12-01T00:07:00Z")
    assert other_db.read_bytes() == before_bytes

    # 3. Damaged other store is skipped at once.
    other_db.write_bytes(b"not a sqlite database!!!")
    res3 = router_main.plan("claude", _decision("2" * 64), prompt="main fresh 3", now="2026-12-01T00:08:00Z")
    assert res3["route_id"].startswith("route-")


def test_printed_correction_commands_from_other_repo_run_literally(tmp_path, capsys):
    repo_other, cfg_other, state_other, hh_other, router_other = _seed_repo(tmp_path, "other repo", init_git=False)
    dec_id = "3" * 64
    other_rid = router_other.plan("claude", _decision(dec_id), prompt="cross repo", now="2026-12-01T00:01:00Z")["route_id"]
    router_other.close_route(other_rid, status="cancelled", now="2026-12-01T00:02:00Z")
    _append_obs(hh_other, id="obs-cross", decision_id=dec_id, outcome="clean")

    repo_main, cfg_main, _, _, _ = _seed_repo(tmp_path, "main repo", init_git=False)
    dec_file = repo_main / "dec.json"
    dec_file.write_text(json.dumps(_decision(dec_id)), encoding="utf-8")

    # 1. agr plan from main_repo refuses and prints a literal shell command that works from main_repo.
    capsys.readouterr()
    rc = main([
        "plan", "--host", "claude", "--decision", str(dec_file), "--prompt", "retry",
        "--now", "2026-12-01T00:03:00Z", "--config", str(cfg_main), "--no-user-config",
    ])
    assert rc == 1
    plan_err = capsys.readouterr().err
    m_plan = re.search(r"update it with `([^`]+)`", plan_err)
    assert m_plan is not None, plan_err
    plan_cmd = m_plan.group(1)
    assert "--state-dir" in plan_cmd

    # 2. agr show from main_repo on other_rid prints literal shell commands with --state-dir.
    assert main(["show", other_rid, "--config", str(cfg_main), "--no-user-config"]) == 0
    show_out = capsys.readouterr().out
    m_show = re.search(r"if this route actually ran, run `([^`]+)`", show_out)
    assert m_show is not None, show_out
    show_cmd = m_show.group(1)
    assert "--state-dir" in show_cmd

    # Run the printed command literally from repo_main.
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    done = subprocess.run(["bash", "-c", show_cmd], cwd=repo_main, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert router_other.show_route(other_rid, all_repos=False)["route_status"] == "done"
    assert router_other.show_route(other_rid, all_repos=False)["contradictions"] == []

    # Re-planning with dec_id in main_repo now succeeds because other_rid is no longer cancelled.
    assert main([
        "plan", "--host", "claude", "--decision", str(dec_file), "--prompt", "after fix",
        "--now", "2026-12-01T00:04:00Z", "--config", str(cfg_main), "--no-user-config",
    ]) == 0
    capsys.readouterr()

    # Also verify plan_cmd runs literally when another route is cancelled.
    dec2 = "4" * 64
    other_rid2 = router_other.plan("claude", _decision(dec2), prompt="cross repo 2", now="2026-12-01T00:05:00Z")["route_id"]
    router_other.close_route(other_rid2, status="cancelled", now="2026-12-01T00:06:00Z")
    dec2_file = repo_main / "dec2.json"
    dec2_file.write_text(json.dumps(_decision(dec2)), encoding="utf-8")
    capsys.readouterr()
    assert main([
        "plan", "--host", "claude", "--decision", str(dec2_file), "--prompt", "retry2",
        "--now", "2026-12-01T00:07:00Z", "--config", str(cfg_main), "--no-user-config",
    ]) == 1
    m_plan2 = re.search(r"update it with `([^`]+)`", capsys.readouterr().err)
    assert m_plan2 is not None
    done2 = subprocess.run(["bash", "-c", m_plan2.group(1)], cwd=repo_main, env=env, capture_output=True, text=True)
    assert done2.returncode == 0, done2.stderr
    assert router_other.show_route(other_rid2, all_repos=False)["route_status"] == "done"


def test_pre_plan_hook_refusal_allows_new_plan_with_same_decision(tmp_path):
    gate_flag = tmp_path / "allow.flag"
    hook = tmp_path / "hook.py"
    hook.write_text(
        f"import sys, pathlib\nsys.exit(0 if pathlib.Path({str(gate_flag)!r}).exists() else 1)\n",
        encoding="utf-8",
    )
    extra = f'[hooks]\npre_plan = [{json.dumps(sys.executable)}, {json.dumps(str(hook))}]\n'
    _, _, _, _, router = _seed_repo(tmp_path, extra_cfg=extra)
    router.config_trust()
    dec_id = "5" * 64

    with pytest.raises(AgRouteError, match=r"pre_plan"):
        router.plan("claude", _decision(dec_id), prompt="blocked once", now="2026-12-01T00:01:00Z")

    gate_flag.write_text("ok", encoding="utf-8")
    admitted = router.plan("claude", _decision(dec_id), prompt="allowed second try", now="2026-12-01T00:02:00Z")
    assert admitted["route_id"].startswith("route-")


def test_failed_launch_closed_cancelled_and_replaces_on_cancelled_route(tmp_path):
    _, _, _, _, router = _seed_repo(tmp_path)
    dec1 = "6" * 64
    r1 = router.plan("claude", _decision(dec1), prompt="launch failed", now="2026-12-01T00:01:00Z")["route_id"]
    router.close_route(r1, status="cancelled", note="launch failed", now="2026-12-01T00:02:00Z")

    # --replaces on an already-cancelled route is refused even with a fresh decision.
    dec2 = "7" * 64
    with pytest.raises(AgRouteError, match=r"already closed \(cancelled\)"):
        router.plan("claude", _decision(dec2), prompt="retry", replaces=r1, now="2026-12-01T00:03:00Z")

    # Reusing dec1 after cancelling is also refused.
    with pytest.raises(AgRouteError, match=r"cancelled route"):
        router.plan("claude", _decision(dec1), prompt="retry same dec", now="2026-12-01T00:03:30Z")

    # Following the skill: retry with a fresh howhard decision (without --replaces) succeeds.
    r2 = router.plan("claude", _decision(dec2), prompt="retry fresh dec", now="2026-12-01T00:04:00Z")["route_id"]
    assert r2 != r1


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(80, 30), (140, 36)], ids=["80cols", "wide"])
async def test_tui_marks_detail_and_modal_at_80_columns_and_wide(tmp_path, size):
    repo, _, state_dir, hh_dir, router = _seed_repo(tmp_path, "tui-repo", init_git=False)
    dec_cg = "8" * 64
    r_cg = router.plan("claude", _decision(dec_cg), prompt="Cancelled graded task", now="2026-12-01T00:01:00Z")["route_id"]
    router.close_route(r_cg, status="cancelled", now="2026-12-01T00:02:00Z")
    _append_obs(hh_dir, id="obs-tui-cg", decision_id=dec_cg, outcome="clean")

    dec_mm = "9" * 64
    r_mm = router.plan("claude", _decision(dec_mm), prompt="Mismatched task", now="2026-12-01T00:03:00Z")["route_id"]
    append_route_records(state_dir, [{
        "format": "agroute-agent-event-v1",
        "host": "claude",
        "agent_id": "agent-tui-mm",
        "owner_session_id": SESSION,
        "event": "started",
        "reason": None,
        "source": "hook:PostToolUse:Agent",
        "at": "2026-12-01T00:03:05Z",
        "route_id": r_mm,
        "model": "claude-opus-4-7",
    }])
    _append_obs(hh_dir, id="obs-tui-mm", decision_id=dec_mm, outcome="clean")

    app = build_app(
        lambda: router.snapshot(all_repos=False, now="2026-12-01T01:05:00Z"),
        detail_loader=lambda row: router.show_route(row["route_id"], all_repos=False, now="2026-12-01T01:05:00Z"),
        refresh_interval=60.0,
    )
    async with app.run_test(size=size) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        assert str(table.get_row(r_cg)[1]) == "clean?"
        assert str(table.get_row(r_mm)[1]) == "clean!"

        # Move cursor to r_cg (ordered newest first: r_mm is row 0, r_cg is row 1).
        table.move_cursor(row=1)
        await settle(app, pilot)
        detail_txt = str(app.query_one("#route-detail", Static).render())
        assert "[contradicts cancelled route]" in detail_txt

        # Open modal and check contradiction label + warning + --state-dir correction command.
        await pilot.press("enter")
        await pilot.pause()
        modal_txt = str(app.screen.query_one("#show-body", Static).render())
        assert "Contradictions: cancelled_and_graded" in modal_txt
        assert "Warning:" in modal_txt
        assert "--state-dir" in modal_txt
        assert f"agr close {r_cg} --status done" in modal_txt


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
    r_old = router.plan(
        "codex",
        _decision(dec_b, model="codex/gpt-5.4"),
        prompt="old abandoned",
        now="2026-12-01T00:26:00Z",
    )["route_id"]
    router.close_route(r_old, status="cancelled", now="2026-12-01T00:27:00Z")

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
