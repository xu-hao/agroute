"""Bounded list reads, lazy route details, self-healing indexes, and direct single-route lookup (#285)."""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from agroute import Router, observations, route_store, routes, source_reads, tui
from agroute.adapters import get_adapter
from agroute.cli import main
from agroute.liveness import capture_process_identity
from agroute.native_claude import ClaudeNativeTracker
from agroute.native_codex import CodexNativeTracker
from agroute.route_store import DATABASE, append_route_records
from agroute.state import claim
from agroute.validation import AgRouteError

from test_claude_native_tracker import BOOT as CLAUDE_BOOT, SESSION as CLAUDE_SESSION, _Runtime
from test_codex_native_tracker import CodexState, _spawn_source
from test_howhard_payloads_sqlite import _insert_howhard_v9_decision

pytestmark = pytest.mark.skipif(not Path("/proc/locks").is_file(), reason="needs Linux /proc/locks")

NOW = "2026-12-20T12:00:00Z"
CODEX_LIVE_OWNER = "01a261aa-ec4a-7082-a793-000000000101"
CODEX_LIVE_CHILD = "01a26cec-077c-7051-a082-000000000201"

CONFIG_TOML = """
[routing]
default_host = "codex"

[agents.codex]
native_candidates = [{ model = "gpt-5.4", effort = "high" }, { model = "gpt-5.4-mini", effort = "medium" }]
cli_candidates = [{ model = "gpt-5.4", effort = "high" }]

[agents.claude]
native_candidates = [{ model = "claude-sonnet-4-6", effort = "high" }]
cli_candidates = [{ model = "claude-sonnet-4-6", effort = "high" }]

[agents.agy]
native_candidates = [{ model = "gemini-3.1-pro", effort = "high" }]
cli_candidates = [{ model = "gemini-3.1-pro", effort = "high" }]
"""


def _clear_in_memory_caches() -> None:
    source_reads.KEPT.clear()
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    routes._SUMMARIES.clear()
    routes._OBSERVATIONS.clear()
    routes._JSON_CACHE.clear()
    observations._HELD.clear()


@pytest.fixture(autouse=True)
def _clean_caches():
    _clear_in_memory_caches()
    yield
    _clear_in_memory_caches()


def _ts(base: datetime, index: int) -> str:
    return (base + timedelta(seconds=index)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_repo(root: Path, name: str) -> tuple[Path, Router]:
    repo = root / name
    (repo / ".git" / "howhard").mkdir(parents=True, exist_ok=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(CONFIG_TOML, encoding="utf-8")
    router = Router(cfg, project=repo, include_user_config=False)
    return repo, router


_SAMPLE_FORECASTS = [
    {
        "model": m,
        "effort": e,
        "clean": 0.91,
        "loud": 0.06,
        "silent": 0.03,
        "tokens": 14000,
        "seconds": 30.0,
        "C_run": 0.09,
        "J": 0.12,
        "cap_met": True,
        "needs_review": False,
    }
    for m, e in (
        ("codex/gpt-5.4", "high"),
        ("codex/gpt-5.4-mini", "medium"),
        ("claude/claude-sonnet-4-6", "high"),
        ("agy/gemini-3.1-pro", "high"),
        ("codex/gpt-5.4", "medium"),
        ("codex/gpt-5.4-mini", "low"),
        ("claude/claude-sonnet-4-6", "medium"),
        ("agy/gemini-3.1-pro", "medium"),
    )
]


def _batch_insert_decisions(hh_root: Path, items: list[tuple[str, str, str, dict]]) -> None:
    """Insert multiple canonical howhard 4.0 receipt rows into `<hh_root>/payloads.sqlite3` in one transaction."""
    import zstandard as zstd

    hh_root.mkdir(parents=True, exist_ok=True)
    compressor = zstd.ZstdCompressor(level=1)
    with closing(sqlite3.connect(hh_root / "payloads.sqlite3")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, payload BLOB NOT NULL)")
        db.execute(
            """CREATE TABLE IF NOT EXISTS decisions (
                decision_id TEXT PRIMARY KEY,
                payload BLOB NOT NULL,
                created_at TEXT NOT NULL,
                chosen TEXT,
                context_summary TEXT,
                selection TEXT,
                task_type TEXT,
                risk_class TEXT,
                cap_met INTEGER,
                needs_review INTEGER
            )"""
        )
        for dec_id, created_at, task_text, chosen in items:
            doc = {
                "format": "howhard-decision-v9",
                "decision_id": dec_id,
                "created_at": created_at,
                "task_type": "implementation",
                "risk_class": "medium",
                "chosen": chosen,
                "selection": {"cap_met": True, "needs_review": False, "cells": _SAMPLE_FORECASTS},
                "context": {"task_text": task_text, "project_context": {"fingerprint": "fp-1"}},
                "forecasts": _SAMPLE_FORECASTS,
            }
            raw = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
            db.execute(
                "INSERT OR REPLACE INTO decisions VALUES (?, ?, ?, ?, ?, ?, 'implementation', 'medium', 1, 0)",
                (
                    dec_id,
                    compressor.compress(raw),
                    created_at,
                    json.dumps(chosen, sort_keys=True, separators=(",", ":")),
                    json.dumps({"task_text": task_text, "project_fingerprint": "fp-1"}, sort_keys=True, separators=(",", ":")),
                    "{}",
                ),
            )
        db.commit()


def _seed_finished_batch(
    repo: Path,
    router: Router,
    codex: CodexState,
    *,
    prefix: str,
    count_plans: int,
    count_unplanned_decisions: int,
    count_standalone_obs: int,
    start_dt: datetime,
) -> dict[str, list[str]]:
    """Fast synthetic fixture builder inserting realistic planned routes, receipts, observations, and dead threads."""
    hh_root = repo / ".git" / "howhard"
    outcomes_path = hh_root / "outcomes.jsonl"
    plan_ids: list[str] = []
    decision_ids: list[str] = []
    standalone_ids: list[str] = []

    raw_records: list[dict] = []
    outcome_lines: list[str] = []
    decision_rows: list[tuple[str, str, str, dict]] = []
    claim(router.config)
    repo_identity = router.config.project_identity or repo.name

    with closing(sqlite3.connect(codex.state_db)) as state_con, closing(
        sqlite3.connect(codex.history_db)
    ) as hist_con:
        for i in range(count_plans):
            at = _ts(start_dt, i * 2)
            closed_at = _ts(start_dt, i * 2 + 1)
            dec_id = hashlib.sha256(f"plan-dec:{prefix}:{i}".encode("utf-8")).hexdigest()
            model = "gpt-5.4" if i % 2 == 0 else "gpt-5.4-mini"
            effort = "high" if i % 2 == 0 else "medium"
            decision_rows.append(
                (
                    dec_id,
                    at,
                    f"Plan task {prefix}-{i}: implement bounded reader\n\n" + ("detail-" * 400),
                    {"model": f"codex/{model}", "effort": effort},
                )
            )
            p_hex = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:4]
            owner_sid = f"01a261aa-0000-7000-8000-{p_hex}{i:08x}"
            child_tid = f"01a26cec-0000-7000-8000-{p_hex}{i:08x}"
            rid = f"route-{hashlib.sha256(f'plan-rid:{prefix}:{i}'.encode('utf-8')).hexdigest()[:12]}"
            plan_ids.append(rid)
            raw_records.append(
                {
                    "format": "agroute-route-v1",
                    "route_id": rid,
                    "created_at": at,
                    "repository": str(repo),
                    "repository_id": repo_identity,
                    "host_agent": "codex",
                    "target_agent": "codex",
                    "execution_mode": "native",
                    "decision_id": dec_id,
                    "cap_met": True,
                    "needs_review": False,
                    "host_affinity_applied": False,
                    "howhard_cell": {"model": f"codex/{model}", "effort": effort},
                    "resolved_target": {"agent": "codex", "model": model, "effort": effort},
                    "role": "Worker",
                    "owner_session": {"host": "codex", "session_id": owner_sid},
                    "task_text": f"Plan task {prefix}-{i}: implement bounded reader\n" + ("body-" * 500),
                    "invocation": {
                        "kind": "native_subagent",
                        "tool": "spawn_agent",
                        "parameters": {
                            "model": model,
                            "reasoning_effort": effort,
                            "message": f"Execute {prefix}-{i}\n\nagroute-route: {rid}\n" + ("cmd-" * 300),
                        },
                    },
                    "fallback": None,
                    "feedback": {"decision_id": dec_id},
                }
            )
            raw_records.append(
                {
                    "format": "agroute-route-close-v1",
                    "route_id": rid,
                    "close_status": "done" if i % 5 != 4 else "cancelled",
                    "closed_at": closed_at,
                    "tokens": 1200 + i,
                    "seconds": 12.5,
                    "note": f"Close note for {rid}: " + ("note-" * 200),
                }
            )
            if i % 5 != 4:
                outcome_lines.append(
                    json.dumps(
                        {
                            "id": f"exec-{prefix}-{i}",
                            "decision_id": dec_id,
                            "outcome": "clean" if i % 3 else "loud",
                            "observed_at": closed_at,
                            "model": f"codex/{model}",
                            "effort": effort,
                            "tokens": 1200 + i,
                            "seconds": 12.5,
                            "cost_usd": 0.04,
                            "task_text": f"Plan task {prefix}-{i}: implement bounded reader\n" + ("obs-" * 400),
                            "note": f"Observation note {prefix}-{i}: " + ("obsnote-" * 150),
                        }
                    )
                    + "\n"
                )
            # Dead historical Codex owner + child thread with rollout file on disk
            rollout_path = codex.write_rollout(
                child_tid,
                [
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": f" Historical work\n\nagroute-route: {rid}"}],
                        },
                    }
                ],
            )
            epoch = int((start_dt + timedelta(seconds=i * 2)).timestamp())
            state_con.execute(
                "INSERT OR REPLACE INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
                "VALUES (?, ?, ?, ?, 'cli', ?, ?, 0, ?)",
                (owner_sid, str(codex.rollout_file(owner_sid)), epoch, epoch + 1, model, effort, str(repo)),
            )
            state_con.execute(
                "INSERT OR REPLACE INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (child_tid, str(rollout_path), epoch, epoch + 1, _spawn_source(owner_sid), model, effort, str(repo)),
            )
            hist_con.execute(
                "INSERT OR REPLACE INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
                "VALUES (?, 'turn-1', 1, 'completed', ?, ?)",
                (child_tid, epoch, epoch + 1),
            )
        state_con.commit()
        hist_con.commit()

    base_unplanned = start_dt + timedelta(seconds=count_plans * 2 + 10)
    for j in range(count_unplanned_decisions):
        at = _ts(base_unplanned, j * 2)
        dec_id = hashlib.sha256(f"unplanned-dec:{prefix}:{j}".encode("utf-8")).hexdigest()
        decision_rows.append(
            (
                dec_id,
                at,
                f"Unplanned receipt {prefix}-{j}\n" + ("unp-" * 400),
                {"model": "claude/claude-sonnet-4-6", "effort": "high"},
            )
        )
        decision_ids.append(dec_id)
        outcome_lines.append(
            json.dumps(
                {
                    "id": f"unp-obs-{prefix}-{j}",
                    "decision_id": dec_id,
                    "outcome": "clean",
                    "observed_at": _ts(base_unplanned, j * 2 + 1),
                    "model": "claude/claude-sonnet-4-6",
                    "effort": "high",
                    "tokens": 900 + j,
                    "seconds": 8.0,
                    "task_text": f"Unplanned receipt {prefix}-{j}\n" + ("unpobs-" * 300),
                    "note": f"Unplanned note {prefix}-{j}",
                }
            )
            + "\n"
        )

    base_obs = base_unplanned + timedelta(seconds=count_unplanned_decisions * 2 + 10)
    for k in range(count_standalone_obs):
        at = _ts(base_obs, k)
        obs_id = f"raw-exec-{prefix}-{k}"
        standalone_ids.append(obs_id)
        outcome_lines.append(
            json.dumps(
                {
                    "id": obs_id,
                    "outcome": "clean" if k % 2 == 0 else "silent",
                    "observed_at": at,
                    "model": "agy/gemini-3.1-pro",
                    "effort": "high",
                    "tokens": 500 + k,
                    "seconds": 4.0,
                    "task_text": f"Standalone observation {prefix}-{k}\n" + ("raw-" * 400),
                    "note": f"Standalone note {prefix}-{k}",
                }
            )
            + "\n"
        )

    if decision_rows:
        _batch_insert_decisions(hh_root, decision_rows)
    if raw_records:
        claim(router.config)
        append_route_records(router.config.state_root, raw_records)
        routes.register_repository(router.config)
    if outcome_lines:
        with outcomes_path.open("a", encoding="utf-8") as handle:
            handle.writelines(outcome_lines)

    return {"plans": plan_ids, "decisions": decision_ids, "standalone": standalone_ids}


def test_snapshot_cache_module_and_directory_are_gone(tmp_path, monkeypatch):
    with pytest.raises(ImportError):
        __import__("agroute.snapshot_cache")

    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    try:
        repo, router = _make_repo(tmp_path, "alpha")
        dec_id, _ = _insert_howhard_v9_decision(
            repo / ".git" / "howhard",
            task_text="Verify snapshot-cache is not created",
            created_at="2026-12-20T10:00:00Z",
        )
        planned = router.plan(
            "codex",
            {"decision_id": dec_id, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt="Verify no snapshot-cache directory",
            now="2026-12-20T10:00:05Z",
        )
        snap = router.snapshot(now=NOW)
        assert snap["route_count"] == 1
        assert router.show_route(planned["route_id"], now=NOW)["route_id"] == planned["route_id"]
        spool = Path(os.environ["AGROUTE_SPOOL_DIR"])
        assert not (spool / "snapshot-cache").exists()
        assert not list(tmp_path.rglob("snapshot-cache"))
    finally:
        codex.close()


def test_adding_1000_older_finished_routes_adds_zero_record_or_detail_reads(tmp_path, monkeypatch, capsys):
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    try:
        repo_a, router_a = _make_repo(tmp_path, "repo-a")
        repo_b, router_b = _make_repo(tmp_path, "repo-b")

        # Seed 220 recent finished routes (110 per repo) from 2026-12-20T06:00:00Z onward,
        # plus 3 active routes (including one verified running Codex child thread).
        recent_start = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)
        _seed_finished_batch(
            repo_a, router_a, codex, prefix="reca",
            count_plans=80, count_unplanned_decisions=15, count_standalone_obs=15, start_dt=recent_start,
        )
        _seed_finished_batch(
            repo_b, router_b, codex, prefix="recb",
            count_plans=80, count_unplanned_decisions=15, count_standalone_obs=15,
            start_dt=recent_start + timedelta(minutes=10),
        )

        codex.add_thread(CODEX_LIVE_OWNER, source="cli", cwd=repo_a)
        codex.hold_lock(CODEX_LIVE_OWNER)
        live_dec, _ = _insert_howhard_v9_decision(
            repo_a / ".git" / "howhard",
            task_text="Active live worker task\nMore details below",
            created_at="2026-12-20T11:50:00Z",
        )
        live_plan = router_a.plan(
            "codex",
            {"decision_id": live_dec, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt="Active live worker prompt",
            session_id=CODEX_LIVE_OWNER,
            now="2026-12-20T11:50:05Z",
        )
        codex.add_thread(
            CODEX_LIVE_CHILD,
            source=_spawn_source(CODEX_LIVE_OWNER),
            cwd=repo_a,
            rollout_records=[
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"Live work\n\nagroute-route: {live_plan['route_id']}"}],
                    },
                }
            ],
        )
        codex.add_turn(CODEX_LIVE_CHILD, status="inProgress", started_at=1797767410)
        codex.hold_lock(CODEX_LIVE_CHILD)

        review_dec, _ = _insert_howhard_v9_decision(
            repo_b / ".git" / "howhard",
            task_text="Active review route\nSecond line",
            created_at="2026-12-20T11:52:00Z",
        )
        review_plan = router_b.plan(
            "codex",
            {
                "decision_id": review_dec,
                "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
                "selection": {"cap_met": True, "needs_review": True},
            },
            prompt="Review worker",
            now="2026-12-20T11:52:05Z",
        )

        # Warm the store indexes once (as durable state already on disk) before measuring cold-process reads.
        router_a.snapshot(now=NOW, limit=200)

        def measure_cold_reads() -> tuple[dict, dict, dict[str, int]]:
            _clear_in_memory_caches()
            counts = {
                "route_events": 0,
                "route_summaries": 0,
                "decision_list_summaries": 0,
                "decision_full_summaries": 0,
                "decision_summary_ex": 0,
                "observation_line_text": 0,
                "codex_rollouts": 0,
            }
            orig_events = routes.read_events
            orig_summaries = routes.read_event_summaries
            orig_dec_list = routes.stored_decision_list_summaries
            orig_dec_full = routes.stored_decision_summaries
            orig_dec_ex = routes.decision_summary_ex
            orig_line_text = observations.line_text
            orig_rollout = CodexNativeTracker._inspect_rollout

            with monkeypatch.context() as patch:
                def count_events(db, sequences):
                    seq_list = list(sequences)
                    counts["route_events"] += len(seq_list)
                    return orig_events(db, seq_list)

                def count_summaries(db, sequences):
                    seq_list = list(sequences)
                    counts["route_summaries"] += len(seq_list)
                    return orig_summaries(db, seq_list)

                def count_dec_list(state_root, ids, **kw):
                    id_list = list(ids)
                    counts["decision_list_summaries"] += len(id_list)
                    return orig_dec_list(state_root, id_list, **kw)

                def count_dec_full(state_root, ids):
                    id_list = list(ids)
                    counts["decision_full_summaries"] += len(id_list)
                    return orig_dec_full(state_root, id_list)

                def count_dec_ex(*args, **kwargs):
                    counts["decision_summary_ex"] += 1
                    return orig_dec_ex(*args, **kwargs)

                def count_line(*args, **kwargs):
                    counts["observation_line_text"] += 1
                    return orig_line_text(*args, **kwargs)

                def count_rollout(self, *args, **kwargs):
                    counts["codex_rollouts"] += 1
                    return orig_rollout(self, *args, **kwargs)

                patch.setattr(routes, "read_events", count_events)
                patch.setattr(routes, "read_event_summaries", count_summaries)
                patch.setattr(routes, "stored_decision_list_summaries", count_dec_list)
                patch.setattr(routes, "stored_decision_summaries", count_dec_full)
                patch.setattr(routes, "decision_summary_ex", count_dec_ex)
                patch.setattr(observations, "line_text", count_line)
                patch.setattr(CodexNativeTracker, "_inspect_rollout", count_rollout)

                fresh_router = Router(repo_a / "agroute.toml", project=repo_a, include_user_config=False)
                tui_snap = fresh_router.snapshot(now=NOW, limit=200)
                _clear_in_memory_caches()
                assert main(["list", "--config", str(repo_a / "agroute.toml"), "--no-user-config", "--now", NOW, "--json"]) == 0
                list_snap = json.loads(capsys.readouterr().out)
            return tui_snap, list_snap, counts

        tui_before, list_before, counts_before = measure_cold_reads()

        # Verify bounded payload shape and absence of detail reads during list/TUI snapshot reads.
        assert len(tui_before["routes"]) == 202  # 2 active + 200 newest finished
        assert len(list_before["routes"]) == 50  # agr list --limit defaults to 50 total returned rows
        assert tui_before["route_count"] == 222
        assert tui_before["routed_count"] == 2
        assert tui_before["observed_count"] == 220
        assert {live_plan["route_id"], review_plan["route_id"]} <= {r["route_id"] for r in tui_before["routes"]}
        assert counts_before["route_events"] == 0
        assert counts_before["decision_full_summaries"] == 0
        assert counts_before["decision_summary_ex"] == 0
        assert counts_before["observation_line_text"] == 0
        for row in tui_before["routes"]:
            for field in routes.DETAIL_FIELDS:
                assert field not in row

        # Now add 1,000 older finished routes (500 per repo: 350 planned + 75 unplanned receipts + 75 standalone obs)
        # dated earlier than the 220 recent routes, and allow index sync once so the store is at steady state.
        old_start = datetime(2026, 12, 19, 0, 0, 0, tzinfo=timezone.utc)
        _seed_finished_batch(
            repo_a, router_a, codex, prefix="olda",
            count_plans=350, count_unplanned_decisions=75, count_standalone_obs=75, start_dt=old_start,
        )
        _seed_finished_batch(
            repo_b, router_b, codex, prefix="oldb",
            count_plans=350, count_unplanned_decisions=75, count_standalone_obs=75,
            start_dt=old_start + timedelta(hours=2),
        )
        router_a.snapshot(now=NOW, limit=200)  # persist index rows for the newly added records

        tui_after, list_after, counts_after = measure_cold_reads()

        # Adding 1,000 older finished routes must add ZERO extra route/summary/receipt/observation/rollout reads!
        assert counts_after == counts_before
        assert [r["route_id"] for r in tui_after["routes"]] == [r["route_id"] for r in tui_before["routes"]]
        assert [r["route_id"] for r in list_after["routes"]] == [r["route_id"] for r in list_before["routes"]]
        assert tui_after["route_count"] == 1222
        assert tui_after["routed_count"] == 2
        assert tui_after["observed_count"] == 1220
        assert list_after["route_count"] == 1222
    finally:
        codex.close()


def test_lazy_detail_loads_only_for_opened_route_in_cli_and_tui(tmp_path, monkeypatch, capsys):
    pytest.importorskip("textual")
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    try:
        repo, router = _make_repo(tmp_path, "lazy")
        seeded = _seed_finished_batch(
            repo, router, codex, prefix="lazy",
            count_plans=6, count_unplanned_decisions=2, count_standalone_obs=2,
            start_dt=datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc),
        )
        target_plan = seeded["plans"][-1]
        target_unplanned = f"hh-{seeded['decisions'][-1][:12]}"
        target_obs_id = seeded["standalone"][-1]

        # Warm index once so we measure steady-state reads.
        router.snapshot(now=NOW, limit=50)
        _clear_in_memory_caches()

        detail_reads = {"events": 0, "full_decisions": 0, "obs_lines": 0}
        orig_events = routes.read_events
        orig_full_dec = routes.stored_decision_summaries
        orig_line = observations.line_text

        def wrap_events(db, seqs):
            seq_list = list(seqs)
            detail_reads["events"] += len(seq_list)
            return orig_events(db, seq_list)

        def wrap_full_dec(sr, ids):
            id_list = list(ids)
            detail_reads["full_decisions"] += len(id_list)
            return orig_full_dec(sr, id_list)

        def wrap_line(*a, **kw):
            detail_reads["obs_lines"] += 1
            return orig_line(*a, **kw)

        monkeypatch.setattr(routes, "read_events", wrap_events)
        monkeypatch.setattr(routes, "stored_decision_summaries", wrap_full_dec)
        monkeypatch.setattr(observations, "line_text", wrap_line)

        # 1. `agr list --json` loads zero detail fields and performs zero detail reads.
        assert main(["list", "--config", str(repo / "agroute.toml"), "--no-user-config", "--now", NOW, "--json"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert len(listed["routes"]) == 10
        assert detail_reads == {"events": 0, "full_decisions": 0, "obs_lines": 0}
        for row in listed["routes"]:
            assert not (set(routes.DETAIL_FIELDS) & set(row))

        # 2. `agr show <plan_id> --json` loads full detail ONLY for that single planned route (plan + close = 2 events, 1 decision, 1 obs note).
        assert main(["show", target_plan, "--config", str(repo / "agroute.toml"), "--no-user-config", "--now", NOW, "--json"]) == 0
        shown_plan = json.loads(capsys.readouterr().out)
        assert shown_plan["route_id"] == target_plan
        assert isinstance(shown_plan["invocation"], dict)
        assert len(shown_plan["forecasts"]) == 8
        assert "Plan task lazy-5" in shown_plan["task_text"]
        assert "Close note for" in shown_plan["note"] and "Observation note" in shown_plan["note"]
        assert detail_reads["events"] == 2
        assert detail_reads["full_decisions"] == 1
        assert detail_reads["obs_lines"] == 1  # observation note (task_text came from decision receipt)

        # 3. `agr show <hh-id> --json` loads only that single unplanned receipt's decision & note.
        assert main(["show", target_unplanned, "--config", str(repo / "agroute.toml"), "--no-user-config", "--now", NOW, "--json"]) == 0
        shown_unp = json.loads(capsys.readouterr().out)
        assert shown_unp["route_id"] == target_unplanned
        assert shown_unp["invocation"] is None
        assert len(shown_unp["forecasts"]) == 8
        assert "Unplanned receipt lazy-1" in shown_unp["task_text"]
        assert shown_unp["note"] == "Unplanned note lazy-1"
        assert detail_reads["events"] == 2
        assert detail_reads["full_decisions"] == 2

        # 4. `agr show <execution_id> --json` for a standalone observation reads only its task_text and note lines.
        before_lines = detail_reads["obs_lines"]
        assert main(["show", target_obs_id, "--config", str(repo / "agroute.toml"), "--no-user-config", "--now", NOW, "--json"]) == 0
        shown_obs = json.loads(capsys.readouterr().out)
        assert shown_obs["execution_id"] == target_obs_id
        assert shown_obs["forecasts"] == []
        assert "Standalone observation lazy-1" in shown_obs["task_text"]
        assert shown_obs["note"] == "Standalone note lazy-1"
        assert detail_reads["events"] == 2
        assert detail_reads["full_decisions"] == 2
        assert detail_reads["obs_lines"] == before_lines + 2

        # 5. In `agr tui`, opening the app loads 0 details on initial render (before cursor rest elapses),
        # pressing Enter loads details for ONLY the selected row, and resting cursor loads only that row.
        _clear_in_memory_caches()
        detail_reads.update(events=0, full_decisions=0, obs_lines=0)
        loaded_for: list[str] = []
        monkeypatch.setattr(tui, "DETAIL_REST_SECONDS", 60.0)

        def tracked_detail(row: dict) -> dict:
            loaded_for.append(row["route_id"])
            return routes.load_route_detail(row)

        other_plan = seeded["plans"][0]

        async def exercise_tui() -> tuple[str, str, str]:
            app = tui.build_app(
                lambda: router.snapshot(now=NOW, limit=200),
                history_factory=lambda: router.snapshot(now=NOW, limit=None),
                detail_loader=tracked_detail,
                refresh_interval=3600.0,
                probe_factory=None,
            )
            async with app.run_test(size=(160, 40)) as pilot:
                await app.workers.wait_for_complete()
                assert loaded_for == []
                # Select a planned route and open its detail modal with Enter.
                table = app.query_one("#routes")
                ordered_keys = [str(r.key.value) for r in table.ordered_rows]
                table.move_cursor(row=ordered_keys.index(target_plan))
                await pilot.press("enter")
                await pilot.pause()
                body = str(app.screen.query_one("#show-body").render())
                await pilot.press("escape")
                await pilot.pause()
                # Also trigger cursor-rest detail loading on another planned route and verify #route-detail updates
                # from "invocation: loading …" to the loaded invocation dict!
                table.move_cursor(row=ordered_keys.index(other_plan))
                await pilot.pause()
                pane_before = str(app.query_one("#route-detail").render())
                app._load_detail(other_plan)
                await app.workers.wait_for_complete()
                await pilot.pause()
                pane_after = str(app.query_one("#route-detail").render())
                return body, pane_before, pane_after

        modal_text, pane_before, pane_after = asyncio.run(exercise_tui())
        assert loaded_for == [target_plan, other_plan]
        assert "Forecast panel (top 8):" in modal_text
        assert "Plan task lazy-5" in modal_text
        assert "Close note for" in modal_text
        assert "invocation: loading …" in pane_before
        assert "native_subagent" in pane_after
        assert detail_reads["events"] == 4
        assert detail_reads["full_decisions"] == 2
    finally:
        codex.close()


def test_show_route_performs_direct_single_route_lookup_without_snapshot_or_unrelated_scans(tmp_path, monkeypatch):
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    claude_runtime = _Runtime(tmp_path / "claude-machine")
    claude_runtime.boot()
    claude_runtime.claude_process(4242, CLAUDE_SESSION, started=CLAUDE_BOOT + 500)
    claude_runtime.meta("worker-1")
    claude = get_adapter("claude")
    real_claude_tracker = claude.native_agent_tracker
    monkeypatch.setattr(
        claude,
        "native_agent_tracker",
        lambda **paths: real_claude_tracker(
            proc_root=claude_runtime.proc, tasks_root=claude_runtime.tasks, **paths
        ),
    )
    try:
        repo_target, router_target = _make_repo(tmp_path, "target-repo")
        repo_noise, router_noise = _make_repo(tmp_path, "noise-repo")

        # Populate noise-repo with Codex threads/rollouts and a live Claude session route.
        noise_seeded = _seed_finished_batch(
            repo_noise, router_noise, codex, prefix="nois",
            count_plans=40, count_unplanned_decisions=10, count_standalone_obs=10,
            start_dt=datetime(2026, 12, 20, 7, 0, 0, tzinfo=timezone.utc),
        )
        assert noise_seeded["plans"]
        claude_dec, _ = _insert_howhard_v9_decision(
            repo_noise / ".git" / "howhard",
            task_text="Claude route in noise repo",
            created_at="2026-12-20T11:00:00Z",
        )
        router_noise.plan(
            "claude",
            {"decision_id": claude_dec, "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"}},
            prompt="Claude work",
            session_id=CLAUDE_SESSION,
            now="2026-12-20T11:00:05Z",
        )

        # Target repo has one planned Claude route (without session) closed with an external howhard store observation,
        # plus one planned Agy route so Codex/Claude trackers are completely unneeded when showing the Agy route!
        ext_hh = tmp_path / "external-howhard"
        ext_hh.mkdir()
        (ext_hh / "outcomes.jsonl").write_text(
            json.dumps(
                {
                    "id": "ext-exec-99",
                    "outcome": "clean",
                    "observed_at": "2026-12-20T11:10:00Z",
                    "model": "agy/gemini-3.1-pro",
                    "effort": "high",
                    "tokens": 777,
                    "seconds": 6.5,
                    "task_text": "External observation prompt",
                    "note": "External observation note",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        agy_dec, _ = _insert_howhard_v9_decision(
            repo_target / ".git" / "howhard",
            task_text="Target Agy route task\nLine two",
            created_at="2026-12-20T11:05:00Z",
        )
        agy_plan = router_target.plan(
            "agy",
            {"decision_id": agy_dec, "chosen": {"model": "agy/gemini-3.1-pro", "effort": "high"}},
            prompt="Target Agy prompt",
            now="2026-12-20T11:05:05Z",
        )
        router_target.close_route(
            agy_plan["route_id"],
            obs="ext-exec-99",
            howhard_state_dir=ext_hh,
            note="Local close note",
            now="2026-12-20T11:11:00Z",
        )

        # Ensure indexes exist on disk, then clear memory and forbid build_snapshot + Codex/Claude tracker scans!
        router_noise.snapshot(now=NOW, limit=10)
        _clear_in_memory_caches()

        def forbidden_snapshot(*args, **kwargs):
            raise AssertionError("show_route must not call build_snapshot")

        def forbidden_codex_threads(self):
            raise AssertionError("show_route for an agy route must not scan Codex threads")

        def forbidden_claude_scan(*args, **kwargs):
            raise AssertionError("show_route for an agy route must not scan Claude transcripts")

        monkeypatch.setattr(routes, "build_snapshot", forbidden_snapshot)
        monkeypatch.setattr(CodexNativeTracker, "_read_threads_table", forbidden_codex_threads)
        monkeypatch.setattr(ClaudeNativeTracker, "scan_live", forbidden_claude_scan)

        # Lookup from noise_router (all_repos=True) finds the target route across repositories via indexes alone!
        by_id = router_noise.show_route(agy_plan["route_id"], now=NOW)
        assert by_id["route_id"] == agy_plan["route_id"]
        assert by_id["outcome"] == "clean"
        assert by_id["execution_id"] == "ext-exec-99"
        assert "External observation note" in by_id["note"] and "Local close note" in by_id["note"]
        assert len(by_id["forecasts"]) == 8

        # Unique prefix, decision_id, and external execution_id all resolve directly as well.
        assert router_noise.show_route(agy_plan["route_id"][:12], now=NOW)["route_id"] == agy_plan["route_id"]
        assert router_noise.show_route(agy_dec, now=NOW)["route_id"] == agy_plan["route_id"]
        assert router_noise.show_route("ext-exec-99", now=NOW)["route_id"] == agy_plan["route_id"]

        with pytest.raises(AgRouteError, match="ambiguous"):
            router_noise.show_route("route-", now=NOW)
        with pytest.raises(AgRouteError, match="unknown route"):
            router_noise.show_route("route-doesnotexist", now=NOW)
    finally:
        codex.close()


def test_backward_compatible_and_self_healing_indexes_never_rewrite_route_events(tmp_path, monkeypatch):
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    try:
        repo, router = _make_repo(tmp_path, "compat")
        _seed_finished_batch(
            repo, router, codex, prefix="cmpt",
            count_plans=12, count_unplanned_decisions=4, count_standalone_obs=4,
            start_dt=datetime(2026, 12, 20, 8, 0, 0, tzinfo=timezone.utc),
        )
        baseline = router.snapshot(now=NOW, limit=None)
        sample_id = baseline["routes"][0]["route_id"]
        baseline_show = router.show_route(sample_id, now=NOW)

        db_path = router.config.state_root / DATABASE
        with closing(sqlite3.connect(db_path)) as con:
            original_events = con.execute("SELECT sequence, payload FROM route_events ORDER BY sequence").fetchall()
            # Simulate a store created by an older agroute release (only route_events + decision_summaries + reservation_state).
            for table in (
                "route_index",
                "route_summaries",
                "route_index_meta",
                "decision_index",
                "observation_files",
                "observation_rows",
            ):
                con.execute(f"DROP TABLE IF EXISTS {table}")
            con.commit()

        # 1. Read-only legacy store (0o444 file in 0o555 dir) builds TEMP index in memory without touching disk.
        if os.geteuid() != 0:
            _clear_in_memory_caches()
            state_dir = router.config.state_root
            os.chmod(db_path, 0o444)
            os.chmod(state_dir, 0o555)
            try:
                ro_snap = router.snapshot(now=NOW, limit=None)
                assert ro_snap == baseline
                assert router.show_route(sample_id, now=NOW) == baseline_show
            finally:
                os.chmod(state_dir, 0o755)
                os.chmod(db_path, 0o644)

        # 2. Writable legacy store builds indexes cleanly while leaving route_events byte-for-byte untouched.
        _clear_in_memory_caches()
        rebuilt_snap = router.snapshot(now=NOW, limit=None)
        assert rebuilt_snap == baseline
        with closing(sqlite3.connect(db_path)) as con:
            after_events = con.execute("SELECT sequence, payload FROM route_events ORDER BY sequence").fetchall()
        assert after_events == original_events

        # 3. Older release appending raw rows directly to route_events (leaving route_index behind) is indexed incrementally.
        legacy_rid = "route-abcde0000001"
        raw_plan = json.dumps(
            {
                "format": "agroute-route-v1",
                "route_id": legacy_rid,
                "created_at": "2026-12-20T11:55:00Z",
                "repository": str(repo),
                "repository_id": repo.name,
                "host_agent": "codex",
                "target_agent": "codex",
                "execution_mode": "native",
                "decision_id": None,
                "cap_met": True,
                "needs_review": False,
                "howhard_cell": {"model": "codex/gpt-5.4", "effort": "high"},
                "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
                "role": "LegacyWorker",
                "task_text": "Inserted by older agr binary",
                "invocation": {"kind": "native_subagent", "parameters": {}},
            }
        )
        with closing(sqlite3.connect(db_path)) as con:
            con.execute("INSERT INTO route_events (payload) VALUES (?)", (raw_plan,))
            con.commit()
        after_legacy = router.snapshot(now=NOW, limit=None)
        assert after_legacy["route_count"] == baseline["route_count"] + 1
        assert after_legacy["routes"][0]["route_id"] == legacy_rid
        assert after_legacy["routes"][0]["label"] == "Inserted by older agr binary"

        # 4. Corrupting route_summaries, route_index, route_index_meta, decision_index, or observation_rows self-heals.
        expected = router.snapshot(now=NOW, limit=None)

        def assert_heals(corrupt_fn) -> None:
            _clear_in_memory_caches()
            with closing(sqlite3.connect(db_path)) as con:
                corrupt_fn(con)
                con.commit()
            assert router.snapshot(now=NOW, limit=None) == expected
            assert router.show_route(sample_id, now=NOW) == baseline_show

        assert_heals(lambda con: con.execute("UPDATE route_summaries SET summary = '{not-json'"))
        assert_heals(
            lambda con: con.execute(
                "UPDATE route_summaries SET summary = json_set(summary, '$._label_rec', 'TAMPERED')"
            )
        )
        assert_heals(lambda con: con.execute("DELETE FROM route_index WHERE sequence = 1"))
        assert_heals(lambda con: con.execute("UPDATE route_index_meta SET checksum = (checksum + 1) % 4294967296"))
        assert_heals(lambda con: con.execute("DROP TABLE route_summaries"))
        assert_heals(lambda con: con.execute("UPDATE decision_index SET summary = '{broken'"))
        assert_heals(lambda con: con.execute("UPDATE observation_rows SET row = '{broken'"))
        assert_heals(lambda con: con.execute("UPDATE observation_files SET checksum = (checksum + 1) % 4294967296"))

        # 5. Rewriting outcomes.jsonl in place to the exact same byte length is caught via stamp/fingerprint and re-indexed.
        outcomes_file = repo / ".git" / "howhard" / "outcomes.jsonl"
        old_text = outcomes_file.read_text(encoding="utf-8")
        assert '"outcome": "silent"' in old_text
        new_text = old_text.replace('"outcome": "silent"', '"outcome": "clean" ', 1)
        assert len(new_text.encode("utf-8")) == len(old_text.encode("utf-8"))
        replacement = outcomes_file.with_suffix(".jsonl.new")
        replacement.write_text(new_text, encoding="utf-8")
        replacement.replace(outcomes_file)
        resynced = router.snapshot(now=NOW, limit=None)
        silent_before = sum(1 for r in expected["routes"] if r["outcome"] == "silent")
        silent_after = sum(1 for r in resynced["routes"] if r["outcome"] == "silent")
        assert silent_after == silent_before - 1
    finally:
        codex.close()


def test_live_running_status_is_never_cached_and_surfaces_old_finished_routes_with_live_agents(tmp_path, monkeypatch):
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    proc = None
    try:
        repo, router = _make_repo(tmp_path, "live-check")
        # Create an old closed route (#0, oldest in history) whose Codex child thread is STILL running,
        # followed by 120 newer finished routes so #0 is way beyond `limit=20`.
        old_owner = "01a261aa-ec4a-7082-a793-000000000901"
        old_child = "01a26cec-077c-7082-a082-000000000902"
        codex.add_thread(old_owner, source="cli", cwd=repo)
        codex.hold_lock(old_owner)
        old_dec, _ = _insert_howhard_v9_decision(
            repo / ".git" / "howhard",
            task_text="Old closed route whose child is still running",
            created_at="2026-12-18T01:00:00Z",
        )
        old_plan = router.plan(
            "codex",
            {"decision_id": old_dec, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt="Old work",
            session_id=old_owner,
            now="2026-12-18T01:00:05Z",
        )
        router.close_route(old_plan["route_id"], status="done", now="2026-12-18T01:05:00Z")
        codex.add_thread(
            old_child,
            source=_spawn_source(old_owner),
            cwd=repo,
            rollout_records=[
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": f"Still running\n\nagroute-route: {old_plan['route_id']}"}
                        ],
                    },
                }
            ],
        )
        codex.add_turn(old_child, status="inProgress", started_at=1797642010)
        codex.hold_lock(old_child)

        _seed_finished_batch(
            repo, router, codex, prefix="newr",
            count_plans=120, count_unplanned_decisions=0, count_standalone_obs=0,
            start_dt=datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc),
        )

        # Also create an active CLI route attached to a real live OS subprocess.
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        proc_dec, _ = _insert_howhard_v9_decision(
            repo / ".git" / "howhard",
            task_text="Wrapped CLI worker process",
            created_at="2026-12-20T11:58:00Z",
        )
        proc_plan = router.plan(
            "agy",
            {"decision_id": proc_dec, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt="CLI worker",
            now="2026-12-20T11:58:05Z",
        )
        append_route_records(
            router.config.state_root,
            [
                {
                    "format": "agroute-route-attach-v1",
                    "route_id": proc_plan["route_id"],
                    "owner_process": capture_process_identity(os.getpid()),
                    "worker_process": capture_process_identity(proc.pid),
                }
            ],
        )

        # Even with limit=20, old_plan (121st oldest!) is loaded because its native agent is live!
        snap1 = router.snapshot(now=NOW, limit=20)
        by_id1 = {r["route_id"]: r for r in snap1["routes"]}
        assert old_plan["route_id"] in by_id1
        assert by_id1[old_plan["route_id"]]["running_verified"] is True
        assert by_id1[proc_plan["route_id"]]["worker_alive"] is True
        assert by_id1[proc_plan["route_id"]]["running_verified"] is True
        assert snap1["running_verified_count"] == 2
        assert len(snap1["routes"]) == 22  # 1 open + 1 old live-agent route + 20 newest finished

        # Release the Codex lock and kill the worker process WITHOUT touching any file or SQLite database:
        # the very next snapshot and show_route see both as ended immediately!
        codex.release_lock(old_child)
        proc.kill()
        proc.wait()

        snap2 = router.snapshot(now=NOW, limit=20)
        by_id2 = {r["route_id"]: r for r in snap2["routes"]}
        assert snap2["running_verified_count"] == 0
        assert old_plan["route_id"] not in by_id2  # no longer live, and older than the 20 newest finished routes
        assert router.show_route(proc_plan["route_id"], now=NOW)["worker_alive"] is False
        assert router.show_route(proc_plan["route_id"], now=NOW)["run_state"] == "ended"
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        codex.close()


def test_non_final_zstd_fallback_summary_upgrades_when_zstd_is_restored(tmp_path, monkeypatch):
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    try:
        repo, router = _make_repo(tmp_path, "zstd-upgrade")
        dec_id, _ = _insert_howhard_v9_decision(
            repo / ".git" / "howhard",
            task_text="Zstd fallback check",
            created_at="2026-12-20T10:00:00Z",
        )
        planned = router.plan(
            "codex",
            {"decision_id": dec_id, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt="Zstd fallback prompt",
            now="2026-12-20T10:00:05Z",
        )
        with monkeypatch.context() as patch:
            patch.setattr(route_store, "_decompress_zstd", lambda _blob: None)
            assert router.show_route(planned["route_id"], now=NOW)["forecasts"] == []
            assert router.show_route(planned["route_id"], now=NOW)["forecasts"] == []
        assert len(router.show_route(planned["route_id"], now=NOW)["forecasts"]) == 8
    finally:
        codex.close()


def test_filters_all_flag_label_precedence_and_immutability_match_full_correlation(tmp_path, monkeypatch, capsys):
    pytest.importorskip("textual")
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    try:
        repo_a, router_a = _make_repo(tmp_path, "filter-a")
        repo_b, router_b = _make_repo(tmp_path, "filter-b")

        # Include tricky whitespace/multiline task_text edge cases to prove compact label_hint == full _first_line.
        edge_cases = [
            ("   \n\t  ", "Fallback plan text\nSecond line"),
            ("\n\n  Leading blank lines title  \nBody line", "Ignored plan text"),
            ("A" * 260 + "\nSecond", "Ignored"),
        ]
        for idx, (receipt_task, plan_task) in enumerate(edge_cases):
            dec_id, _ = _insert_howhard_v9_decision(
                repo_a / ".git" / "howhard",
                task_text=receipt_task,
                created_at=f"2026-12-19T01:00:0{idx}Z",
            )
            planned = router_a.plan(
                "codex",
                {"decision_id": dec_id, "chosen": {"model": "codex/gpt-5.4-mini", "effort": "medium"}},
                prompt=plan_task,
                now=f"2026-12-19T01:00:1{idx}Z",
            )
            router_a.close_route(planned["route_id"], status="switched" if idx == 0 else "done", now=f"2026-12-19T01:01:0{idx}Z")

        # Add 65 newer finished routes in repo_b so repo_a's edge-case routes sit past agr list's default limit=50!
        _seed_finished_batch(
            repo_b, router_b, codex, prefix="filb",
            count_plans=55, count_unplanned_decisions=5, count_standalone_obs=5,
            start_dt=datetime(2026, 12, 20, 4, 0, 0, tzinfo=timezone.utc),
        )

        # Compare `build_snapshot(..., limit=None, detail=True)` against `detail=False` across both repos.
        full_detail_snap = routes.build_snapshot(router_a, now=NOW, limit=None, detail=True)
        full_list_snap = router_a.snapshot(now=NOW, limit=None)
        assert [r["route_id"] for r in full_list_snap["routes"]] == [r["route_id"] for r in full_detail_snap["routes"]]
        for compact_row, full_row in zip(full_list_snap["routes"], full_detail_snap["routes"]):
            stripped = {k: v for k, v in full_row.items() if k not in routes.DETAIL_FIELDS}
            assert compact_row == stripped

        # Verify `agr list` filters (--repo, --agent, --model, --state, --all) find the older repo_a routes past 50!
        common = ["--config", str(repo_b / "agroute.toml"), "--no-user-config", "--now", NOW, "--json"]
        assert main(["list", *common]) == 0
        default_50 = json.loads(capsys.readouterr().out)
        assert len(default_50["routes"]) == 50
        assert all(r["repository"] == str(repo_b) for r in default_50["routes"])

        assert main(["list", "--all", *common]) == 0
        all_rows = json.loads(capsys.readouterr().out)
        assert len(all_rows["routes"]) == 68

        assert main(["list", "--repo", "filter-a", *common]) == 0
        repo_a_rows = json.loads(capsys.readouterr().out)["routes"]
        assert len(repo_a_rows) == 3

        assert main(["list", "--state", "switched", *common]) == 0
        switched_rows = json.loads(capsys.readouterr().out)["routes"]
        assert len(switched_rows) == 1 and switched_rows[0]["repository"] == str(repo_a)

        assert main(["list", "--model", "claude-sonnet-4-6", *common]) == 0
        claude_rows = json.loads(capsys.readouterr().out)["routes"]
        assert len(claude_rows) == 5 and all(r["model"] == "claude-sonnet-4-6" for r in claude_rows)

        # Verify caller mutation of returned snapshot rows never corrupts subsequent snapshots,
        # and TUI filter picker (`p` + search input) loads history via history_factory to offer `filter-a`.
        first = router_b.snapshot(now=NOW, limit=50)
        saved = deepcopy(first)
        for row in first["routes"]:
            row["label"] = "MUTATED"
            del row["status"]
        assert router_b.snapshot(now=NOW, limit=50) == saved

        async def filter_in_tui() -> list[str]:
            app = tui.build_app(
                lambda: router_b.snapshot(now=NOW, limit=50),
                history_factory=lambda: router_b.snapshot(now=NOW, limit=None),
                refresh_interval=3600.0,
                probe_factory=None,
            )
            async with app.run_test(size=(160, 40)) as pilot:
                await app.workers.wait_for_complete()
                await pilot.press("p")
                await app.workers.wait_for_complete()
                await pilot.pause()
                for ch in "filter-a":
                    await pilot.press(ch)
                await pilot.pause()
                await pilot.press("enter")
                await app.workers.wait_for_complete()
                await pilot.pause()
                table = app.query_one("#routes")
                return [str(r.key.value) for r in table.ordered_rows]

        visible_after_repo_filter = asyncio.run(filter_in_tui())
        assert set(visible_after_repo_filter) == {r["route_id"] for r in repo_a_rows}
    finally:
        codex.close()


def test_stored_unrouted_running_agents_surface_without_loading_historical_ended_agents(tmp_path, monkeypatch):
    codex = CodexState(tmp_path / "codex")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex.root))
    try:
        _, router = _make_repo(tmp_path, "unrouted-hook-agents")
        claim(router.config)
        ended_events = []
        for i in range(250):
            ended_events.append(
                {
                    "format": "agroute-agent-event-v1",
                    "host": "claude",
                    "agent_id": f"done-agent-{i}",
                    "owner_session_id": f"dead-sess-{i}",
                    "event": "started",
                    "source": "hook:SubagentStart",
                    "at": "2026-12-19T01:00:00Z",
                    "route_id": None,
                    "model": "claude-sonnet-4-6",
                }
            )
            ended_events.append(
                {
                    "format": "agroute-agent-event-v1",
                    "host": "claude",
                    "agent_id": f"done-agent-{i}",
                    "owner_session_id": f"dead-sess-{i}",
                    "event": "ended",
                    "reason": "completed",
                    "source": "hook:SubagentStop",
                    "at": "2026-12-19T01:00:05Z",
                    "route_id": None,
                    "model": "claude-sonnet-4-6",
                }
            )
        live_event = {
            "format": "agroute-agent-event-v1",
            "host": "claude",
            "agent_id": "lone-running-1",
            "owner_session_id": "lone-sess-1",
            "event": "started",
            "source": "hook:SubagentStart",
            "at": "2026-12-20T11:59:00Z",
            "route_id": None,
            "model": "claude-sonnet-4-6",
        }
        append_route_records(router.config.state_root, [*ended_events, live_event])

        _clear_in_memory_caches()
        summary_reads = [0]
        orig_summaries = routes.read_event_summaries

        def count_summaries(db, sequences):
            seq_list = list(sequences)
            summary_reads[0] += len(seq_list)
            return orig_summaries(db, seq_list)

        monkeypatch.setattr(routes, "read_event_summaries", count_summaries)
        snap = router.snapshot(all_repos=False, now=NOW)
        assert snap["running_verified_count"] == 1
        assert [a["agent_id"] for a in snap["unrouted_agents"]] == ["lone-running-1"]
        assert summary_reads[0] == 1  # Only the 1 running agent summary was read; all 500 ended rows skipped!
    finally:
        codex.close()

