"""Two-process POSIX lock preservation and descriptor-bound tests for SQLite reads (#398)."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import pytest

from agroute import Router, native_codex, observations, route_store, routes, source_reads
from agroute.route_store import DATABASE, HOWHARD_PAYLOADS_DB, append_route_records

NOW = "2026-12-25T12:00:00Z"

CONFIG_TOML = """
[routing]
default_host = "codex"

[agents.codex]
native_candidates = [{ model = "gpt-5.4", effort = "high" }]
cli_candidates = [{ model = "gpt-5.4", effort = "high" }]
"""

_PROBE_WRITE_LOCK = """
import sqlite3, sys
db_path = sys.argv[1]
con = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
try:
    con.execute("PRAGMA busy_timeout = 0")
    con.execute("BEGIN IMMEDIATE")
    con.execute("ROLLBACK")
    print("ACQUIRED")
except sqlite3.OperationalError as exc:
    print(f"LOCKED:{exc}")
finally:
    con.close()
"""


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


def _second_process_can_write(db_path: Path, cwd: Path) -> bool:
    """Return True if a separate OS process can acquire BEGIN IMMEDIATE on `db_path`."""
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE_WRITE_LOCK, str(db_path)],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    out = proc.stdout.strip()
    if out == "ACQUIRED":
        return True
    assert out.startswith("LOCKED:"), f"unexpected probe output: {out!r} stderr={proc.stderr!r}"
    return False


def _make_route_repo(tmp_path: Path, name: str) -> tuple[Path, Path, Router, Path]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(CONFIG_TOML, encoding="utf-8")
    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set(
        "codex",
        session_used_pct=10.0,
        session_reset_at="2026-12-26T00:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-31T00:00:00Z",
        now="2026-12-25T11:55:00Z",
    )
    append_route_records(
        router.config.state_root,
        [
            {
                "format": "agroute-route-v1",
                "route_id": f"route-{name}",
                "created_at": NOW,
                "repository": str(repo),
                "repository_id": repo.name,
                "host_agent": "codex",
                "target_agent": "codex",
                "execution_mode": "native",
                "decision_id": "1" * 64,
                "cap_met": True,
                "needs_review": False,
                "howhard_cell": {"model": "codex/gpt-5.4", "effort": "high"},
                "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
                "role": "Worker",
                "task_text": f"Task for {name}",
                "owner_session": {"host": "codex", "session_id": f"sess-{name}"},
                "invocation": {"kind": "native_subagent", "parameters": {"prompt": "hi"}},
            }
        ],
    )
    return repo, cfg, router, router.config.state_root / DATABASE


def _make_payloads_db(hh_root: Path) -> Path:
    hh_root.mkdir(parents=True, exist_ok=True)
    db_path = hh_root / HOWHARD_PAYLOADS_DB
    with closing(sqlite3.connect(db_path)) as db:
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
        db.execute(
            "INSERT OR REPLACE INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("1" * 64, b"", NOW, "{}", "{}", "{}", "implementation", "medium", 1, 0),
        )
        db.commit()
    return db_path


def test_db_change_stamp_and_uses_wal_do_not_drop_write_lock(tmp_path):
    repo, _, _, db_path = _make_route_repo(tmp_path, "stamp-lock")
    holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        # Baseline: without any direct open, a second process is blocked.
        assert not _second_process_can_write(db_path, repo)

        assert source_reads.db_change_stamp(db_path) is not None
        assert not _second_process_can_write(db_path, repo), "db_change_stamp dropped SQLite POSIX write lock"

        assert route_store.uses_wal(db_path) is False
        assert not _second_process_can_write(db_path, repo), "uses_wal dropped SQLite POSIX write lock"

        assert route_store.uses_wal(db_path, full=True) is False
        assert not _second_process_can_write(db_path, repo), "uses_wal(full=True) dropped SQLite POSIX write lock"
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()


@pytest.mark.parametrize("full", [False, True])
def test_uses_wal_alone_does_not_drop_write_lock(tmp_path, full):
    repo, _, _, db_path = _make_route_repo(tmp_path, f"wal-check-{full}")
    holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert not _second_process_can_write(db_path, repo)

        assert route_store.uses_wal(db_path, full=full) is False
        assert not _second_process_can_write(db_path, repo), f"uses_wal(full={full}) dropped SQLite POSIX write lock"
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()


def test_threaded_route_list_read_does_not_drop_other_threads_write_lock(tmp_path):
    repo, cfg, _, db_path = _make_route_repo(tmp_path, "threaded-list")
    holder = sqlite3.connect(db_path, isolation_level=None)
    errors: list[BaseException] = []
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert not _second_process_can_write(db_path, repo)

        def reader() -> None:
            try:
                r = Router(cfg, project=repo, include_user_config=False)
                snap = r.snapshot(all_repos=False, now=NOW, limit=None)
                assert snap["route_count"] == 1
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=reader)
        thread.start()
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert not errors, f"reader thread failed: {errors!r}"
        assert not _second_process_can_write(db_path, repo), "concurrent route list read dropped write lock"
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()


def test_payloads_sqlite3_reads_do_not_drop_write_lock(tmp_path):
    repo, _, _, _ = _make_route_repo(tmp_path, "payloads-lock")
    hh_root = repo / ".git" / "howhard"
    payloads_db = _make_payloads_db(hh_root)
    holder = sqlite3.connect(payloads_db, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert not _second_process_can_write(payloads_db, repo)

        assert route_store.payloads_change_stamp(hh_root) is not None
        assert not _second_process_can_write(payloads_db, repo), "payloads_change_stamp dropped write lock"

        rows = route_store.howhard_payload_decisions(hh_root)
        assert len(rows) == 1
        assert not _second_process_can_write(payloads_db, repo), "howhard_payload_decisions dropped write lock"

        assert route_store.howhard_payload_task_type(hh_root, "1" * 64) == "implementation"
        assert not _second_process_can_write(payloads_db, repo), "howhard_payload_task_type dropped write lock"
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()


def test_wal_mode_write_lock_survives_db_change_stamp_and_uses_wal(tmp_path):
    repo, _, _, db_path = _make_route_repo(tmp_path, "wal-lock")
    with closing(sqlite3.connect(db_path)) as setup:
        setup.execute("PRAGMA journal_mode = WAL")
        setup.commit()
    holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert not _second_process_can_write(db_path, repo)

        assert source_reads.db_change_stamp(db_path) is not None
        assert not _second_process_can_write(db_path, repo), "db_change_stamp dropped WAL -shm write lock"

        assert route_store.uses_wal(db_path) is True
        assert not _second_process_can_write(db_path, repo), "uses_wal dropped WAL write lock"
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()


def test_codex_sqlite_fingerprint_does_not_drop_write_lock(tmp_path):
    repo = tmp_path / "codex-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    codex_db = tmp_path / "state_1.sqlite"
    with closing(sqlite3.connect(codex_db)) as setup:
        setup.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
        setup.commit()
    holder = sqlite3.connect(codex_db, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert not _second_process_can_write(codex_db, repo)

        assert native_codex._sqlite_state_fingerprint(codex_db) is not None
        assert not _second_process_can_write(codex_db, repo), "_sqlite_state_fingerprint dropped write lock"
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()


def test_200_stores_keep_open_fds_bounded_and_preserve_lock_across_eviction(tmp_path):
    repo = tmp_path / "fd-bound-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    dbs: list[Path] = []
    for i in range(200):
        db_path = tmp_path / f"store-{i:03d}.sqlite3"
        with closing(sqlite3.connect(db_path)) as con:
            con.execute("CREATE TABLE t (x INTEGER)")
            con.commit()
        dbs.append(db_path)

    def open_fd_count() -> int:
        return len(os.listdir("/proc/self/fd"))

    # Hold a write transaction on store 0 while scanning all 200 stores repeatedly.
    holder = sqlite3.connect(dbs[0], isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert not _second_process_can_write(dbs[0], repo)
        baseline_fds = open_fd_count()

        for _ in range(2):
            for db_path in dbs:
                assert source_reads.db_change_stamp(db_path) is not None
                assert route_store.uses_wal(db_path) is False

        after_fds = open_fd_count()
        assert after_fds - baseline_fds < 100, f"unbounded descriptor growth: {baseline_fds} -> {after_fds}"
        assert not _second_process_can_write(dbs[0], repo), "LRU eviction dropped write lock on store 0"
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()

    # Delete and replace stores, then verify deleted inodes are released.
    deleted_paths = dbs[1:50]
    for db_path in deleted_paths:
        db_path.unlink()
        assert source_reads.db_change_stamp(db_path) is None

    replaced = dbs[50]
    tmp_new = tmp_path / "replacement.sqlite3"
    with closing(sqlite3.connect(tmp_new)) as con:
        con.execute("CREATE TABLE t (x INTEGER)")
        con.execute("INSERT INTO t VALUES (42)")
        con.commit()
    old_stamp = source_reads.db_change_stamp(replaced)
    os.replace(tmp_new, replaced)
    new_stamp = source_reads.db_change_stamp(replaced)
    assert new_stamp is not None and new_stamp != old_stamp

    # Verify no open fd points to any of the unlinked store files.
    leaked = []
    for fd_name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd_name}")
        except OSError:
            continue
        if "(deleted)" in target and "store-" in target:
            leaked.append(target)
    assert not leaked, f"leaked descriptors to deleted stores: {leaked}"


def test_symlink_and_fifo_behave_as_before(tmp_path):
    real_db = tmp_path / "real.sqlite3"
    with closing(sqlite3.connect(real_db)) as con:
        con.execute("CREATE TABLE t (x INTEGER)")
        con.commit()

    link_db = tmp_path / "link.sqlite3"
    link_db.symlink_to(real_db)
    assert source_reads.db_change_stamp(link_db) is None
    assert route_store.uses_wal(link_db) is False

    fifo_db = tmp_path / "fifo.sqlite3"
    os.mkfifo(fifo_db)
    assert source_reads.db_change_stamp(fifo_db) is None
    with pytest.raises(OSError):
        route_store.uses_wal(fifo_db)
