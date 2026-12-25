"""Public-boundary tests for read paths without per-decision writes or repeated index checks (#365)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
import zstandard as zstd

from agroute import Router, observations, route_store, routes, source_reads
from agroute.cli import main
from agroute.route_store import DATABASE, append_route_records, indexed_store, review_route_records

NOW = "2026-12-25T12:00:00Z"
N_ROUTES = 3000

CONFIG_TOML = """
[routing]
default_host = "codex"

[agents.codex]
native_candidates = [{ model = "gpt-5.4", effort = "high" }]
cli_candidates = [{ model = "gpt-5.4", effort = "high" }]

[agents.claude]
native_candidates = [{ model = "claude-sonnet-4-6", effort = "high" }]
cli_candidates = [{ model = "claude-sonnet-4-6", effort = "high" }]

[agents.agy]
native_candidates = [{ model = "gemini-3.1-pro", effort = "high" }]
cli_candidates = [{ model = "gemini-3.1-pro", effort = "high" }]
"""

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
        ("claude/claude-sonnet-4-6", "high"),
        ("agy/gemini-3.1-pro", "high"),
    )
]


def _clear_caches() -> None:
    source_reads.KEPT.clear()
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    routes._SUMMARIES.clear()
    routes._OBSERVATIONS.clear()
    routes._JSON_CACHE.clear()
    observations._HELD.clear()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for rel in (
        home / ".config",
        home / ".local" / "share",
        home / ".codex",
        home / ".claude",
        tmp_path / "spool",
        tmp_path / "tmp",
    ):
        rel.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:/usr/bin:/bin")
    for var in ("AGROUTE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    empty_repo = tmp_path / "cwd-repo"
    empty_repo.mkdir()
    subprocess.run(["git", "init", "-q", str(empty_repo)], check=True)
    monkeypatch.chdir(empty_repo)
    _clear_caches()
    yield
    _clear_caches()


def _insert_decisions(
    hh_root: Path, decisions: list[tuple[str, str, str, dict]], *, empty: bool = False, blob_mode: str = "valid",
) -> None:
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
        if not empty:
            rows = []
            for dec_id, created_at, task_text, chosen in decisions:
                if blob_mode == "summary_only":
                    blob = b""
                elif blob_mode == "bad_payload":
                    blob = b"not-valid-zstd"
                else:
                    doc = {
                        "format": "howhard-decision-v9",
                        "decision_id": dec_id,
                        "created_at": created_at,
                        "task_type": "implementation",
                        "risk_class": "medium",
                        "chosen": chosen,
                        "selection": {"cap_met": True, "needs_review": False, "cells": _SAMPLE_FORECASTS},
                        "context": {"task_text": task_text},
                        "forecasts": _SAMPLE_FORECASTS,
                    }
                    raw = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
                    blob = compressor.compress(raw)
                rows.append(
                    (
                        dec_id,
                        blob,
                        created_at,
                        json.dumps(chosen, sort_keys=True, separators=(",", ":")),
                        json.dumps({"task_text": task_text}, sort_keys=True, separators=(",", ":")),
                        "{}",
                        "implementation",
                        "medium",
                        1,
                        0,
                    )
                )
            db.executemany("INSERT OR REPLACE INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        db.commit()


def _make_store(
    tmp_path: Path, name: str, mode: str, n_routes: int = N_ROUTES, *, with_pre_plan: bool = False
) -> tuple[Path, Path, Router, list[tuple[str, str, str, dict]]]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    hh_root = repo / ".git" / "howhard"
    hh_root.mkdir(parents=True, exist_ok=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(CONFIG_TOML, encoding="utf-8")

    if with_pre_plan:
        hook_script = tmp_path / f"{name}-pre-plan.py"
        hook_script.write_text(
            "import json, sys\n"
            "data = json.load(sys.stdin)\n"
            "active = data.get('active_routes', [])\n"
            "print(json.dumps({'warnings': [f'active={len(active)}']}))\n",
            encoding="utf-8",
        )
        user_cfg = Path(tmp_path / "home" / ".config" / "agroute" / "config.toml")
        user_cfg.parent.mkdir(parents=True, exist_ok=True)
        user_cfg.write_text(
            f'[hooks]\npre_plan = ["{sys.executable}", "{hook_script}"]\n',
            encoding="utf-8",
        )

    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set(
        "codex",
        session_used_pct=10.0,
        session_reset_at="2026-12-26T00:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-31T00:00:00Z",
        now="2026-12-25T11:55:00Z",
    )

    start_dt = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
    records = []
    decisions: list[tuple[str, str, str, dict]] = []
    for i in range(n_routes):
        rid = f"route-t{i:06d}"
        dec_id = f"{i + 1:064x}"
        ts = (start_dt + timedelta(seconds=i * 2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_close = (start_dt + timedelta(seconds=i * 2 + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        records.append(
            {
                "format": "agroute-route-v1",
                "route_id": rid,
                "created_at": ts,
                "repository": str(repo),
                "repository_id": repo.name,
                "host_agent": "codex",
                "target_agent": "codex",
                "execution_mode": "native",
                "decision_id": dec_id,
                "cap_met": True,
                "needs_review": False,
                "howhard_cell": {"model": "codex/gpt-5.4", "effort": "high"},
                "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
                "role": "Worker",
                "task_text": f"Task {i}",
                "owner_session": {"host": "codex", "session_id": f"sess-{i}"},
                "invocation": {"kind": "native_subagent", "parameters": {"prompt": f"Task {i}"}},
            }
        )
        if i < n_routes - 2:
            records.append(
                {
                    "format": "agroute-route-close-v1",
                    "route_id": rid,
                    "closed_at": ts_close,
                    "close_status": "done",
                }
            )
        decisions.append((dec_id, ts, f"Howhard task {i}", {"model": "codex/gpt-5.4", "effort": "high"}))

    append_route_records(router.config.state_root, records)
    if mode == "none_known":
        _insert_decisions(hh_root, decisions, empty=True)
    elif mode in ("all_known", "summary_only", "bad_payload"):
        _insert_decisions(hh_root, decisions, empty=False, blob_mode="valid" if mode == "all_known" else mode)

    # Warm route_index on disk, then clear decision summary caches so reads start cold on summaries.
    router.snapshot(now=NOW, limit=0)
    with closing(sqlite3.connect(router.config.state_root / DATABASE)) as db:
        db.execute("DELETE FROM decision_summaries")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_index'").fetchone():
            db.execute("DELETE FROM decision_index")
        db.commit()
    _clear_caches()
    return repo, cfg, router, decisions


def _instrument(monkeypatch) -> dict[str, int]:
    stats = {
        "routes_ro_connects": 0,
        "routes_rw_connects": 0,
        "payloads_connects": 0,
        "write_txs": 0,
        "index_checks": 0,
    }
    rw_paths: list[str] = []
    orig_connect = route_store.sqlite3.connect
    orig_inspect = route_store._inspect_main_index

    class CountingConn(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if isinstance(sql, str) and "BEGIN IMMEDIATE" in sql.upper():
                stats["write_txs"] += 1
            return super().execute(sql, parameters)

    def wrapped_connect(database, *args, **kwargs):
        s = str(database)
        if "payloads.sqlite3" in s:
            stats["payloads_connects"] += 1
        elif "routes.sqlite3" in s:
            if "mode=ro" in s:
                stats["routes_ro_connects"] += 1
            else:
                stats["routes_rw_connects"] += 1
                rw_paths.append(s)
                kwargs.setdefault("factory", CountingConn)
        return orig_connect(database, *args, **kwargs)

    def wrapped_inspect(*args, **kwargs):
        stats["index_checks"] += 1
        return orig_inspect(*args, **kwargs)

    monkeypatch.setattr(route_store.sqlite3, "connect", wrapped_connect)
    monkeypatch.setattr(route_store, "_inspect_main_index", wrapped_inspect)
    stats["_rw_paths"] = rw_paths  # type: ignore[assignment]
    return stats


@pytest.mark.parametrize("mode", ["no_howhard", "none_known", "all_known"])
def test_list_all_3000_routes_bounded_writes_and_index_checks(tmp_path, monkeypatch, capsys, mode):
    repo, cfg, _, _ = _make_store(tmp_path, f"list-{mode}", mode, n_routes=N_ROUTES)
    monkeypatch.chdir(repo)
    stats = _instrument(monkeypatch)

    rc = main(["list", "--config", str(cfg), "--no-user-config", "--now", NOW, "--json", "--all"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["routes"]) == N_ROUTES
    assert listed["route_count"] == N_ROUTES

    if mode == "no_howhard":
        assert stats["write_txs"] == 0
        assert stats["routes_rw_connects"] == 0
        assert stats["payloads_connects"] == 0
    elif mode == "none_known":
        assert stats["write_txs"] == 0
        assert stats["routes_rw_connects"] == 0
        assert stats["payloads_connects"] <= 2
    else:
        assert stats["write_txs"] == 1
        assert stats["routes_rw_connects"] == 1
        assert stats["payloads_connects"] <= 2
    assert stats["index_checks"] <= 1
    assert stats["routes_ro_connects"] <= 10

    # A second cold-process read after caching should perform zero writes and zero payloads reads when all_known.
    if mode == "all_known":
        _clear_caches()
        for k in stats:
            if k != "_rw_paths":
                stats[k] = 0
        rc2 = main(["list", "--config", str(cfg), "--no-user-config", "--now", NOW, "--json", "--all"])
        assert rc2 == 0
        listed2 = json.loads(capsys.readouterr().out)
        assert len(listed2["routes"]) == N_ROUTES
        assert stats["write_txs"] == 0
        assert stats["routes_rw_connects"] == 0
        assert stats["payloads_connects"] <= 1
        assert stats["index_checks"] <= 1


@pytest.mark.parametrize("mode", ["no_howhard", "none_known", "all_known"])
def test_plan_with_pre_plan_hook_on_3000_routes_bounded_connections_and_writes(tmp_path, monkeypatch, capsys, mode):
    repo, cfg, _, _ = _make_store(tmp_path, f"plan-{mode}", mode, n_routes=N_ROUTES, with_pre_plan=True)
    monkeypatch.chdir(repo)
    dec_file = tmp_path / f"dec-{mode}.json"
    dec_file.write_text(
        json.dumps({"decision_id": "f" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}}),
        encoding="utf-8",
    )
    stats = _instrument(monkeypatch)

    rc = main([
        "plan", "--config", str(cfg),
        "--host", "codex", "--decision", str(dec_file),
        "--prompt", "test plan", "--now", NOW, "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert "pre_plan: active=2" in out["warnings"]
    assert stats["write_txs"] == 1
    assert stats["routes_rw_connects"] == 1
    assert stats["index_checks"] <= 1
    assert stats["routes_ro_connects"] <= 15
    assert stats["payloads_connects"] <= (0 if mode == "no_howhard" else 3)


@pytest.mark.parametrize("mode", ["no_howhard", "none_known", "all_known"])
def test_tui_refresh_caches_unknown_decisions_until_howhard_changes(tmp_path, monkeypatch, mode):
    repo, cfg, _, decisions = _make_store(tmp_path, f"tui-{mode}", mode, n_routes=60)
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    stats = _instrument(monkeypatch)

    snap1 = router.snapshot(now=NOW, limit=200)
    assert snap1["route_count"] == 60
    assert stats["write_txs"] == (1 if mode == "all_known" else 0)
    assert stats["index_checks"] <= 1

    # Second steady refresh: nothing changed, zero writes, zero index checks, zero payloads connects.
    for k in stats:
        if k != "_rw_paths":
            stats[k] = 0
    snap2 = router.snapshot(now=NOW, limit=200)
    assert snap2["route_count"] == 60
    assert stats["write_txs"] == 0
    assert stats["index_checks"] == 0
    assert stats["payloads_connects"] == 0

    # Appending a new route to routes.sqlite3 does NOT re-query payloads.sqlite3 for previously unknown decisions.
    new_dec = "a" * 64
    append_route_records(
        router.config.state_root,
        [
            {
                "format": "agroute-route-v1",
                "route_id": "route-new-1",
                "created_at": "2026-12-25T11:59:00Z",
                "repository": str(repo),
                "repository_id": repo.name,
                "host_agent": "codex",
                "target_agent": "codex",
                "execution_mode": "native",
                "decision_id": new_dec,
                "cap_met": True,
                "needs_review": False,
                "howhard_cell": {"model": "codex/gpt-5.4", "effort": "high"},
                "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
                "role": "Worker",
                "task_text": "New task",
                "owner_session": {"host": "codex", "session_id": "sess-new"},
                "invocation": {"kind": "native_subagent", "parameters": {"prompt": "New task"}},
            }
        ],
    )
    for k in stats:
        if k != "_rw_paths":
            stats[k] = 0
    snap3 = router.snapshot(now=NOW, limit=200)
    assert snap3["route_count"] == 61
    assert stats["write_txs"] == 0
    assert stats["payloads_connects"] == (0 if mode == "no_howhard" else 1)

    # Inserting a previously unknown decision into payloads.sqlite3 is picked up on the next refresh.
    _insert_decisions(
        repo / ".git" / "howhard",
        [(new_dec, "2026-12-25T11:59:00Z", "Updated task label from howhard", {"model": "codex/gpt-5.4", "effort": "high"})],
        empty=False,
    )
    for k in stats:
        if k != "_rw_paths":
            stats[k] = 0
    snap4 = router.snapshot(now=NOW, limit=200)
    assert snap4["route_count"] == 61
    assert stats["write_txs"] == 1
    assert stats["payloads_connects"] <= 2
    shown = router.show_route("route-new-1", all_repos=False, now=NOW)
    assert shown["label"] == "Updated task label from howhard"


def test_readonly_wal_and_concurrent_readers_never_write_or_block(tmp_path, monkeypatch, capsys):
    # 1. Read-only store with howhard payloads still reads summaries in memory without writing.
    repo, cfg, router, decisions = _make_store(tmp_path, "readonly", "all_known", n_routes=20)
    state_dir = router.config.state_root
    db_path = state_dir / DATABASE
    monkeypatch.chdir(repo)
    orig_dir_mode = state_dir.stat().st_mode
    orig_db_mode = db_path.stat().st_mode
    stats = _instrument(monkeypatch)
    try:
        db_path.chmod(0o444)
        state_dir.chmod(0o555)
        rc = main(["list", "--config", str(cfg), "--no-user-config", "--now", NOW, "--json", "--all"])
        assert rc == 0
        listed = json.loads(capsys.readouterr().out)
        assert len(listed["routes"]) == 20
        assert stats["write_txs"] == 0
        assert stats["routes_rw_connects"] == 0
    finally:
        state_dir.chmod(orig_dir_mode)
        db_path.chmod(orig_db_mode)

    # 2. WAL-mode store: review_route_records refuses without creating sidecars; reads succeed without writing or sidecars (#368).
    wal_repo, wal_cfg, wal_router, _ = _make_store(tmp_path, "wal-store", "no_howhard", n_routes=5)
    wal_state = wal_router.config.state_root
    wal_db = wal_state / DATABASE
    with closing(sqlite3.connect(wal_db)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.commit()
    for suffix in ("-wal", "-shm"):
        wal_db.with_name(wal_db.name + suffix).unlink(missing_ok=True)
    with pytest.raises(Exception, match="write-ahead logging"):
        review_route_records(wal_state)
    rw_paths: list[str] = stats["_rw_paths"]  # type: ignore[assignment]
    for k in stats:
        if k != "_rw_paths":
            stats[k] = 0
    rw_paths.clear()
    monkeypatch.chdir(wal_repo)
    with indexed_store(wal_state, write=False, wait=0.0) as db:
        assert db is not None
    wal_snap = wal_router.snapshot(all_repos=False, now=NOW, limit=None)
    assert wal_snap["route_count"] == 5
    assert stats["write_txs"] == 0
    assert stats["routes_rw_connects"] == 0
    rc_wal = main(["list", "--config", str(wal_cfg), "--no-user-config", "--now", NOW, "--json", "--all"])
    assert rc_wal == 0
    wal_listed = json.loads(capsys.readouterr().out)
    assert any(r["route_id"] == "route-t000000" for r in wal_listed["routes"])
    assert str(wal_db) not in rw_paths
    assert not wal_db.with_name(wal_db.name + "-wal").exists()
    assert not wal_db.with_name(wal_db.name + "-shm").exists()

    # 3. Concurrent readers on a store with no howhard data succeed with zero writes.
    c_repo, c_cfg, _, _ = _make_store(tmp_path, "concurrent", "no_howhard", n_routes=100)
    monkeypatch.chdir(c_repo)
    _clear_caches()
    for k in stats:
        if k != "_rw_paths":
            stats[k] = 0

    def read_once(_idx: int) -> int:
        r = Router(c_cfg, project=c_repo, include_user_config=False)
        snap = r.snapshot(all_repos=False, now=NOW, limit=None)
        return snap["route_count"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(read_once, range(2)))
    assert results == [100, 100]
    assert stats["write_txs"] == 0
    assert stats["routes_rw_connects"] == 0


@pytest.mark.parametrize("mode", ["summary_only", "bad_payload"])
def test_summary_only_and_bad_payload_no_writes_after_first_run_and_no_lock_wait(tmp_path, monkeypatch, capsys, mode):
    repo, cfg, router, _ = _make_store(tmp_path, f"fb-{mode}", mode, n_routes=60)
    monkeypatch.chdir(repo)
    db_path = router.config.state_root / DATABASE
    stats = _instrument(monkeypatch)

    # 3 fresh runs (clearing in-memory caches each time): only run 1 stores fallback rows.
    for run in range(3):
        _clear_caches()
        for k in stats:
            if k != "_rw_paths":
                stats[k] = 0
        rc = main(["list", "--config", str(cfg), "--no-user-config", "--now", NOW, "--json", "--all"])
        assert rc == 0
        listed = json.loads(capsys.readouterr().out)
        assert len(listed["routes"]) == 60
        expected_tx = 1 if run == 0 else 0
        assert stats["write_txs"] == expected_tx, f"{mode} run {run}: write_txs={stats['write_txs']}"
        assert stats["routes_rw_connects"] == expected_tx, f"{mode} run {run}: rw={stats['routes_rw_connects']}"

    # Foreign write lock held on routes.sqlite3: a fresh read must succeed with zero writes and no lock wait.
    _clear_caches()
    holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        for k in stats:
            if k != "_rw_paths":
                stats[k] = 0
        with monkeypatch.context() as patch:
            patch.setattr(route_store, "allowed_wait", lambda _seconds: 0.5)
            rc = main(["list", "--config", str(cfg), "--no-user-config", "--now", NOW, "--json", "--all"])
        assert rc == 0
        listed = json.loads(capsys.readouterr().out)
        assert len(listed["routes"]) == 60
        assert stats["write_txs"] == 0
        assert stats["routes_rw_connects"] == 0
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()

    # In-process fallback memo: a second refresh in the same process does not re-query payloads.sqlite3.
    _clear_caches()
    r = Router(cfg, project=repo, include_user_config=False)
    r.snapshot(now=NOW, limit=200)
    for k in stats:
        if k != "_rw_paths":
            stats[k] = 0
    r.snapshot(now=NOW, limit=200)
    assert stats["write_txs"] == 0
    assert stats["payloads_connects"] == 0
    assert stats["index_checks"] == 0


def test_prepare_write_rebuilds_decision_index_with_wrong_columns(tmp_path, monkeypatch, capsys):
    repo, cfg, router, _ = _make_store(tmp_path, "bad-ix", "all_known", n_routes=5)
    monkeypatch.chdir(repo)
    db_path = router.config.state_root / DATABASE
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("DROP TABLE IF EXISTS decision_index")
        db.execute("CREATE TABLE decision_index (decision_id TEXT PRIMARY KEY, old_col TEXT)")
        db.commit()
    rc = main(["list", "--config", str(cfg), "--no-user-config", "--now", NOW, "--json", "--all"])
    assert rc == 0
    assert len(json.loads(capsys.readouterr().out)["routes"]) == 5
    with closing(sqlite3.connect(db_path)) as db:
        cols = tuple(row[1] for row in db.execute("PRAGMA table_info(decision_index)"))
    assert cols == ("decision_id", "size", "summary")


def test_change_counter_checks_catch_same_tick_and_post_commit_writes(tmp_path, monkeypatch):
    def fake_stamp(counter: int, ino: int = 1):
        hdr = bytearray(100)
        hdr[24:28] = counter.to_bytes(4, "big")
        return ((1, ino, 4096, (10, 10), bytes(hdr), b""), False, False, False)

    assert route_store._stepped_stamp(fake_stamp(1), fake_stamp(2)) is True
    assert route_store._stepped_stamp(fake_stamp(1), fake_stamp(3)) is False
    assert route_store._stepped_stamp(fake_stamp(1), fake_stamp(1)) is False
    assert route_store._stepped_stamp(fake_stamp(1, ino=1), fake_stamp(2, ino=2)) is False

    repo, cfg, router, _ = _make_store(tmp_path, "cc-race", "no_howhard", n_routes=3)
    monkeypatch.chdir(repo)
    state_root = router.config.state_root
    db_path = state_root / DATABASE
    router.snapshot(all_repos=False, now=NOW, limit=0)
    assert str(state_root) in route_store._VERIFIED_STORES

    # A concurrent commit before append_route_records (even with identical size/mtime) invalidates reuse.
    orig_st = db_path.stat()
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS reservation_state (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), payload BLOB NOT NULL)")
        db.execute("INSERT OR REPLACE INTO reservation_state VALUES (1, ?)", (b"{}",))
        db.commit()
    import os
    os.utime(db_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    checked = {"count": 0}
    orig_ensure = route_store._ensure_valid_main_index

    def spy_ensure(db, *, verify_crc=False):
        checked["count"] += 1
        return orig_ensure(db, verify_crc=verify_crc)

    monkeypatch.setattr(route_store, "_ensure_valid_main_index", spy_ensure)
    append_route_records(
        state_root,
        [{
            "format": "agroute-route-v1",
            "route_id": "route-cc-new",
            "created_at": NOW,
            "repository": str(repo),
            "repository_id": repo.name,
            "host_agent": "codex",
            "target_agent": "codex",
            "execution_mode": "native",
            "decision_id": "b" * 64,
            "cap_met": True,
            "needs_review": False,
            "howhard_cell": {"model": "codex/gpt-5.4", "effort": "high"},
            "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
            "role": "Worker",
            "task_text": "CC test",
            "owner_session": {"host": "codex", "session_id": "sess-cc"},
            "invocation": {"kind": "native_subagent", "parameters": {"prompt": "CC test"}},
        }],
    )
    assert checked["count"] == 1
