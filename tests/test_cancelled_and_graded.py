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
from conftest import write_token_credit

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


def _raw_plan_rec(route_id: str, decision_id: str, *, agent: str = "claude",
                  model: str = "claude-opus-4-6", at: str = "2026-12-01T00:01:00Z", repo: Path | None = None) -> dict:
    rec = {
        "format": "agroute-route-v1", "route_id": route_id, "created_at": at,
        "host_agent": agent, "target_agent": agent, "execution_mode": "native",
        "decision_id": decision_id, "cap_met": True, "needs_review": False,
        "howhard_cell": {"model": f"{agent}/{model}", "effort": "high"},
        "resolved_target": {"agent": agent, "model": model, "effort": "high", "surface": "native"},
        "role": "Task Worker", "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
    }
    if repo is not None:
        rec.update({"repository": str(repo), "repository_id": repo.name})
    return rec


def _set_usage(router: Router, agent: str, sess: float, now: str, *, weekly: float = 15.0) -> None:
    router.usage_set(agent, session_used_pct=sess, session_reset_at=RESET_5H,
                     weekly_used_pct=weekly, weekly_reset_at=RESET_7D, now=now)


def _cal_5h(router: Router, agent: str, now: str) -> dict:
    return router.usage_show(agent=agent, now=now)["agents"][agent]["credit_calibration"]["shared"]["session_5h"]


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
    assert plan_err.count("--status switched --superseded-by") >= 1
    m_plan = re.search(r"if it actually ran, run `([^`]+)`", plan_err)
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
    m_plan2 = re.search(r"if it actually ran, run `([^`]+)`", capsys.readouterr().err)
    assert m_plan2 is not None
    done2 = subprocess.run(["bash", "-c", m_plan2.group(1)], cwd=repo_main, env=env, capture_output=True, text=True)
    assert done2.returncode == 0, done2.stderr
    assert router_other.show_route(other_rid2, all_repos=False)["route_status"] == "done"


def test_wal_mode_other_store_is_skipped_without_creating_sidecars(tmp_path):
    _, _, state_wal, _, router_wal = _seed_repo(tmp_path, "repo wal", init_git=False)
    r_wal = router_wal.plan("claude", _decision("a1" * 32), prompt="wal", now="2026-12-01T00:01:00Z")["route_id"]
    router_wal.close_route(r_wal, status="cancelled", now="2026-12-01T00:02:00Z")
    wal_db = state_wal / "routes.sqlite3"
    with sqlite3.connect(wal_db) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm"):
        side = state_wal / f"routes.sqlite3{suffix}"
        if side.exists():
            side.unlink()
    assert wal_db.read_bytes()[18:20] == b"\x02\x02"
    before = {p.name: p.read_bytes() for p in sorted(state_wal.iterdir())}

    _, _, _, _, router_main = _seed_repo(tmp_path, "repo main", init_git=False)
    res = router_main.plan("claude", _decision("b1" * 32), prompt="main", now="2026-12-01T00:03:00Z")
    assert res["route_id"].startswith("route-")
    after = {p.name: p.read_bytes() for p in sorted(state_wal.iterdir())}
    assert after == before


def test_probe7_ten_index_anomaly_cases_match_indexed_store(tmp_path):
    from agroute.routes import _cancelled_route_in_store, cancelled_route_in_other_stores, register_repository

    def make_store(name: str, extra_records: list[dict], sql_tamper: str | None = None):
        _, _, sr, _, rtr = _seed_repo(tmp_path, name, init_git=False)
        register_repository(rtr.config)
        append_route_records(sr, extra_records)
        if sql_tamper:
            with sqlite3.connect(sr / "routes.sqlite3") as db:
                db.executescript(sql_tamper)
                db.commit()
        return sr

    def close_rec(rid: str, status: str) -> dict:
        return {"format": "agroute-route-close-v1", "route_id": rid, "closed_at": "2026-12-01T00:02:00Z", "close_status": status}

    _, _, _, _, router_main = _seed_repo(tmp_path, "probe7-main", init_git=False)
    bulk_recs = [_raw_plan_rec(f"route-b{i:05d}", "80" * 32) for i in range(1050)]
    bulk_recs.append(close_rec("route-b00000", "cancelled"))

    cases = [
        ("c1_missing_close", "11" * 32, [_raw_plan_rec("route-c1", "11" * 32), close_rec("route-c1", "cancelled")],
         "DELETE FROM route_index WHERE kind='close'", "route-c1"),
        ("c2_missing_done", "22" * 32, [_raw_plan_rec("route-c2", "22" * 32), close_rec("route-c2", "cancelled"), close_rec("route-c2", "done")],
         "DELETE FROM route_index WHERE sequence=(SELECT MAX(sequence) FROM route_index WHERE kind='close')", None),
        ("c3_tampered_dec", "33" * 32, [_raw_plan_rec("route-c3", "39" * 32), close_rec("route-c3", "cancelled")],
         f"UPDATE route_index SET decision_id='{'33'*32}' WHERE route_id='route-c3'", None),
        ("c4_bad_meta_cols", "44" * 32, [_raw_plan_rec("route-c4", "44" * 32), close_rec("route-c4", "cancelled")],
         "DROP TABLE route_index_meta; CREATE TABLE route_index_meta(version INT, top_sequence INT);", "route-c4"),
        ("c5_top_gt_max", "55" * 32, [_raw_plan_rec("route-c5", "55" * 32), close_rec("route-c5", "cancelled")],
         "UPDATE route_index_meta SET top_sequence = top_sequence + 50 WHERE singleton = 1", "route-c5"),
        ("c6_tail_done", "66" * 32, [_raw_plan_rec("route-c6", "66" * 32), close_rec("route-c6", "cancelled")],
         f"""DELETE FROM route_index WHERE sequence=(SELECT MAX(sequence) FROM route_index);
             UPDATE route_index_meta SET top_sequence=1, event_count=1;
             INSERT INTO route_events(payload) VALUES ('{json.dumps(close_rec("route-c6", "done"))}');""", None),
        ("c7_tail_cancel", "77" * 32, [_raw_plan_rec("route-c7", "77" * 32)],
         f"INSERT INTO route_events(payload) VALUES ('{json.dumps(close_rec('route-c7', 'cancelled'))}');", "route-c7"),
        ("c8_bulk_ids", "80" * 32, bulk_recs, None, "route-b00000"),
        ("c9_mismatched_rid", "99" * 32, [_raw_plan_rec("route-c9", "99" * 32), close_rec("route-c9", "cancelled")],
         "UPDATE route_index SET route_id='route-other' WHERE route_id='route-c9'", "route-c9"),
        ("c10_attach_dec", "aa" * 32, [
            _raw_plan_rec("route-c10", "bb" * 32),
            {"format": "agroute-route-attach-v1", "route_id": "route-c10", "decision_id": "aa" * 32, "attached_at": "2026-12-01T00:01:30Z"},
            close_rec("route-c10", "cancelled"),
        ], None, None),
    ]
    for label, did, recs, sql_tamper, expected in cases:
        sr = make_store(f"p7-{label}", recs, sql_tamper)
        assert _cancelled_route_in_store(sr, did, nonblocking=True) == expected, label
        other_hit = cancelled_route_in_other_stores(router_main.config, did)
        assert (other_hit[2] if other_hit is not None else None) == expected, label
        assert _cancelled_route_in_store(sr, did) == expected, label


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

        # Close modal and open `?` help screen; verify both `!` (`clean!`) and `?` (`clean?`) are explained.
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("?")
        await pilot.pause()
        help_txt = str(app.screen.query_one("#show-body", Static).render())
        assert "clean!" in help_txt and "did not run" in help_txt
        assert "clean?" in help_txt and "contradiction" in help_txt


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
    launch_warns = closed_launched.get("warnings", [])
    assert len(launch_warns) == 1
    assert "--replaces" not in launch_warns[0]
    assert "unlaunched" not in launch_warns[0]
    assert "was launched" in launch_warns[0] and "new howhard decision" in launch_warns[0]
    m_done = re.search(r"correct it with `([^`]+)`", launch_warns[0])
    assert m_done is not None, launch_warns[0]
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    fix_run = subprocess.run(["bash", "-c", m_done.group(1)], cwd=other_cwd, env=env, capture_output=True, text=True)
    assert fix_run.returncode == 0, fix_run.stderr
    assert router.show_route(r_launched, all_repos=False)["route_status"] == "done"

    # Cancelling a route that already linked a raw observation (`--obs`) must warn before dropping the link.
    r_linked = router.plan("claude", _decision("c" * 63 + "1"), prompt="linked raw", now="2026-12-01T00:04:00Z")["route_id"]
    _append_obs(hh_dir, id="obs-raw-linked", decision_id=None, outcome="clean")
    router.close_route(r_linked, obs="obs-raw-linked", now="2026-12-01T00:04:30Z")
    closed_linked = router.close_route(r_linked, status="cancelled", now="2026-12-01T00:05:00Z")
    assert any("obs-raw-linked" in w and "clean" in w and "--status done" in w for w in closed_linked.get("warnings", []))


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
    repo, _, state_dir, hh_dir, router = _seed_repo(tmp_path)
    dec_a = "2" * 64
    r_a = router.plan("codex", _decision(dec_a, model="codex/gpt-5.4"), prompt="mistakenly cancelled", now="2026-12-01T00:05:00Z")["route_id"]
    router.close_route(r_a, status="cancelled", now="2026-12-01T00:06:00Z")
    _append_obs(hh_dir, id="obs-single-cancelled", decision_id=dec_a, model="codex/gpt-5.4", outcome="clean", needed_credit_usd=2.0, observed_at="2026-12-01T00:20:00+00:00")
    write_token_credit("2026-12-01T00:20:00+00:00", 2.0)
    _set_usage(router, "codex", 20.0, "2026-12-01T00:25:00Z", weekly=15.0)
    cal_a = _cal_5h(router, "codex", "2026-12-01T00:25:00Z")
    assert cal_a["matched_intervals"] == 1
    prior = cal_a["prior_credit_usd"]
    assert cal_a["calibrated_credit_usd"] == pytest.approx((0.20 * prior + 2.0) / (0.20 + 0.10))

    # Case B: a cancelled route created BEFORE t_prev sharing decision_id with a later non-cancelled route
    # created AFTER t_prev must not contaminate the later interval or drop its measured use.
    dec_b = "3" * 64
    r_old = router.plan("codex", _decision(dec_b, model="codex/gpt-5.4"), prompt="old abandoned", now="2026-12-01T00:26:00Z")["route_id"]
    router.close_route(r_old, status="cancelled", now="2026-12-01T00:27:00Z")
    _append_obs(hh_dir, id="obs-anchor-step", decision_id="4" * 64, model="codex/gpt-5.4", outcome="clean", needed_credit_usd=1.0, observed_at="2026-12-01T00:30:00+00:00")
    write_token_credit("2026-12-01T00:30:00+00:00", 1.0)
    _set_usage(router, "codex", 25.0, "2026-12-01T00:35:00Z", weekly=17.0)
    assert _cal_5h(router, "codex", "2026-12-01T00:35:00Z")["matched_intervals"] == 2

    append_route_records(state_dir, [_raw_plan_rec("route-legacy000002", dec_b, agent="codex", model="gpt-5.4", at="2026-12-01T00:40:00Z", repo=repo)])
    _append_obs(hh_dir, id="obs-reused-decision", decision_id=dec_b, model="codex/gpt-5.4", outcome="clean", needed_credit_usd=2.0, observed_at="2026-12-01T00:45:00+00:00")
    write_token_credit("2026-12-01T00:45:00+00:00", 2.0)
    _set_usage(router, "codex", 35.0, "2026-12-01T00:50:00Z", weekly=20.0)
    assert _cal_5h(router, "codex", "2026-12-01T00:50:00Z")["matched_intervals"] == 3


def test_calibration_non_cancelled_decisions_scoped_to_agent_pool_and_unlinked_routes(tmp_path):
    _, _, _, hh_dir, router = _seed_repo(tmp_path)

    # Probe6 Case 6: cancelled codex route spans t_prev (00:10); non-cancelled claude route shares dec_6.
    dec_6 = "91" * 32
    r_codex = router.plan("codex", _decision(dec_6, model="codex/gpt-5.4"), prompt="cx", now="2026-12-01T00:01:00Z")["route_id"]
    router.close_route(r_codex, status="cancelled", now="2026-12-01T00:02:00Z")
    _set_usage(router, "codex", 12.0, "2026-12-01T00:10:00Z", weekly=11.0)
    _append_obs(hh_dir, id="obs-p6-cx", decision_id=dec_6, model="codex/gpt-5.4", outcome="clean", needed_credit_usd=2.0, observed_at="2026-12-01T00:20:00+00:00")
    write_token_credit("2026-12-01T00:20:00+00:00", 2.0)
    append_route_records(router.config.state_root, [_raw_plan_rec("route-p6c600000001", dec_6, agent="claude", model="claude-opus-4-6", at="2026-12-01T00:15:00Z")])
    router.close_route("route-p6c600000001", status="done", now="2026-12-01T00:25:00Z")
    _set_usage(router, "codex", 22.0, "2026-12-01T00:30:00Z", weekly=15.0)
    assert _cal_5h(router, "codex", "2026-12-01T00:30:00Z")["matched_intervals"] == 0

    # Probe6 Case 7: cancelled codex route (before t_prev=00:40) on dec_7 vs done codex route on dec_7 linking its own raw obs.
    dec_7 = "92" * 32
    r_c7 = router.plan("codex", _decision(dec_7, model="codex/gpt-5.4"), prompt="c7", now="2026-12-01T00:35:00Z")["route_id"]
    router.close_route(r_c7, status="cancelled", now="2026-12-01T00:36:00Z")
    _set_usage(router, "codex", 24.0, "2026-12-01T00:40:00Z", weekly=16.0)
    _append_obs(hh_dir, id="obs-p6-dec7", decision_id=dec_7, model="codex/gpt-5.4", outcome="clean", needed_credit_usd=2.0, observed_at="2026-12-01T00:45:00+00:00")
    write_token_credit("2026-12-01T00:45:00+00:00", 2.0)
    _append_obs(hh_dir, id="obs-p6-raw7", decision_id=None, model="codex/gpt-5.4", outcome="clean", needed_credit_usd=1.0, observed_at="2026-12-01T00:46:00+00:00")
    write_token_credit("2026-12-01T00:46:00+00:00", 1.0)
    append_route_records(router.config.state_root, [_raw_plan_rec("route-p6d700000001", dec_7, agent="codex", model="gpt-5.4", at="2026-12-01T00:42:00Z")])
    router.close_route("route-p6d700000001", status="done", obs="obs-p6-raw7", now="2026-12-01T00:47:00Z")
    _set_usage(router, "codex", 39.0, "2026-12-01T00:50:00Z", weekly=20.0)
    assert _cal_5h(router, "codex", "2026-12-01T00:50:00Z")["matched_intervals"] == 0
