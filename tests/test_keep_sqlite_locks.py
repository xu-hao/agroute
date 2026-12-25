"""Two-process POSIX lock preservation, concurrency, and descriptor-bound tests (#398)."""

from __future__ import annotations

from contextlib import closing, contextmanager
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

_PROBE_LOCK = """
import sqlite3, sys
db_path, begin_stmt = sys.argv[1], sys.argv[2]
con = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
try:
    con.execute("PRAGMA busy_timeout = 0")
    con.execute(begin_stmt)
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


def _open_db(path: Path, **kwargs):
    if hasattr(source_reads, "connect_db"):
        return source_reads.connect_db(path, **kwargs)
    return closing(sqlite3.connect(path, **kwargs))


def _second_process_can_lock(db_path: Path, cwd: Path, begin_stmt: str = "BEGIN IMMEDIATE") -> bool:
    """Return True if a separate OS process can acquire `begin_stmt` on `db_path`."""
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE_LOCK, str(db_path), begin_stmt],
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
    repo, _, router, db_path = _make_route_repo(tmp_path, "stamp-lock")
    with route_store._connect(router.config.state_root, writable=True) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            assert not _second_process_can_lock(db_path, repo)

            assert source_reads.db_change_stamp(db_path) is not None
            assert not _second_process_can_lock(db_path, repo), "db_change_stamp dropped SQLite POSIX write lock"

            assert route_store.uses_wal(db_path) is False
            assert not _second_process_can_lock(db_path, repo), "uses_wal dropped SQLite POSIX write lock"
        finally:
            if holder.in_transaction:
                holder.rollback()


def test_uses_wal_alone_does_not_drop_write_lock(tmp_path):
    repo, _, router, db_path = _make_route_repo(tmp_path, "wal-check")
    with route_store._connect(router.config.state_root, writable=True) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            assert not _second_process_can_lock(db_path, repo)

            assert route_store.uses_wal(db_path) is False
            assert not _second_process_can_lock(db_path, repo), "uses_wal dropped SQLite POSIX write lock"
        finally:
            if holder.in_transaction:
                holder.rollback()


def test_threaded_route_list_read_does_not_drop_other_threads_write_lock(tmp_path):
    repo, cfg, router, db_path = _make_route_repo(tmp_path, "threaded-list")
    errors: list[BaseException] = []
    with route_store._connect(router.config.state_root, writable=True) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            assert not _second_process_can_lock(db_path, repo)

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
            assert not _second_process_can_lock(db_path, repo), "concurrent route list read dropped write lock"
        finally:
            if holder.in_transaction:
                holder.rollback()


def test_payloads_sqlite3_reads_do_not_drop_shared_lock(tmp_path):
    repo, _, _, _ = _make_route_repo(tmp_path, "payloads-lock")
    hh_root = repo / ".git" / "howhard"
    payloads_db = _make_payloads_db(hh_root)
    with route_store.open_sqlite_readonly(payloads_db) as holder:
        holder.execute("BEGIN DEFERRED")
        holder.execute("SELECT COUNT(*) FROM decisions").fetchone()
        try:
            assert not _second_process_can_lock(payloads_db, repo, "BEGIN EXCLUSIVE")

            assert route_store.payloads_change_stamp(hh_root) is not None
            assert not _second_process_can_lock(payloads_db, repo, "BEGIN EXCLUSIVE"), (
                "payloads_change_stamp dropped SHARED lock"
            )

            rows = route_store.howhard_payload_decisions(hh_root)
            assert len(rows) == 1
            assert not _second_process_can_lock(payloads_db, repo, "BEGIN EXCLUSIVE"), (
                "howhard_payload_decisions dropped SHARED lock"
            )

            assert route_store.howhard_payload_task_type(hh_root, "1" * 64) == "implementation"
            assert not _second_process_can_lock(payloads_db, repo, "BEGIN EXCLUSIVE"), (
                "howhard_payload_task_type dropped SHARED lock"
            )
        finally:
            if holder.in_transaction:
                holder.rollback()


def test_wal_mode_write_lock_survives_db_change_stamp_and_uses_wal(tmp_path):
    repo, _, router, db_path = _make_route_repo(tmp_path, "wal-lock")
    with closing(sqlite3.connect(db_path)) as setup:
        setup.execute("PRAGMA journal_mode = WAL")
        setup.commit()
    with route_store._connect(router.config.state_root, writable=True) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            assert not _second_process_can_lock(db_path, repo)

            assert source_reads.db_change_stamp(db_path) is not None
            assert not _second_process_can_lock(db_path, repo), "db_change_stamp dropped WAL -shm write lock"

            assert route_store.uses_wal(db_path) is True
            assert not _second_process_can_lock(db_path, repo), "uses_wal dropped WAL write lock"
        finally:
            if holder.in_transaction:
                holder.rollback()


def test_codex_sqlite_fingerprint_does_not_drop_lock(tmp_path):
    repo = tmp_path / "codex-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    codex_db = tmp_path / "state_1.sqlite"
    with closing(sqlite3.connect(codex_db)) as setup:
        setup.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
        setup.commit()
    # Add an active rollback journal so _query_sqlite_zero_write takes the live ro connection path (or use WAL).
    with closing(sqlite3.connect(codex_db)) as setup:
        setup.execute("PRAGMA journal_mode = WAL")
        setup.commit()
    # Keep a WAL -wal/-shm present via a separate writer commit so _query_sqlite_zero_write opens ?mode=ro.
    writer = sqlite3.connect(codex_db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO threads VALUES ('t1')")
        writer.commit()

        checked = {"ok": False}

        def hold_and_probe(con: sqlite3.Connection) -> None:
            con.execute("BEGIN DEFERRED")
            assert con.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 1
            try:
                assert native_codex._sqlite_state_fingerprint(codex_db) is not None
                assert source_reads.db_change_stamp(codex_db) is not None
                # While this connection holds its WAL read mark, a checkpoint(TRUNCATE) in another process must be blocked.
                checked["ok"] = True
            finally:
                if con.in_transaction:
                    con.rollback()

        native_codex._query_sqlite_zero_write(codex_db, hold_and_probe)
        assert checked["ok"]
    finally:
        writer.close()

    # Rollback-mode two-process check through agr's connect_db / hold_db.
    rb_db = tmp_path / "state_2.sqlite"
    with closing(sqlite3.connect(rb_db)) as setup:
        setup.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
        setup.commit()
    with _open_db(rb_db, isolation_level=None) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            assert not _second_process_can_lock(rb_db, repo)
            assert native_codex._sqlite_state_fingerprint(rb_db) is not None
            assert not _second_process_can_lock(rb_db, repo), "_sqlite_state_fingerprint dropped write lock"
        finally:
            if holder.in_transaction:
                holder.rollback()


def test_concurrent_open_close_and_header_reads_never_close_while_connection_open(tmp_path, monkeypatch):
    """Two threads hammering open/close on one store + one header reader: zero closes while any connection is open."""
    _, _, router, db_path = _make_route_repo(tmp_path, "stress-race")
    state_root = router.config.state_root
    target_ino = (db_path.stat().st_dev, db_path.stat().st_ino)

    state_lock = threading.Lock()
    open_conns = 0
    closed_while_open = 0
    total_conns = 0
    total_reads = 0
    stop = threading.Event()
    errors: list[BaseException] = []

    real_connect = sqlite3.connect
    real_os_close = os.close

    class TrackedConn(sqlite3.Connection):
        def close(self) -> None:
            nonlocal open_conns
            try:
                super().close()
            finally:
                with state_lock:
                    open_conns -= 1

    def tracked_connect(database, *args, **kwargs):
        nonlocal open_conns, total_conns
        is_target = DATABASE in str(database)
        if is_target:
            kwargs.setdefault("factory", TrackedConn)
            with state_lock:
                open_conns += 1
                total_conns += 1
        try:
            return real_connect(database, *args, **kwargs)
        except BaseException:
            if is_target:
                with state_lock:
                    open_conns -= 1
            raise

    def tracked_close(fd: int) -> None:
        nonlocal closed_while_open
        try:
            st = os.fstat(fd)
            is_target = (st.st_dev, st.st_ino) == target_ino
        except OSError:
            is_target = False
        if is_target:
            with state_lock:
                if open_conns > 0:
                    closed_while_open += 1
        real_os_close(fd)

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    monkeypatch.setattr(source_reads.os, "close", tracked_close)

    def conn_worker() -> None:
        try:
            for _ in range(150):
                with route_store._connect(state_root, writable=False) as db:
                    assert db is not None
                    db.execute("SELECT 1").fetchone()
        except BaseException as exc:
            errors.append(exc)

    def header_worker() -> None:
        nonlocal total_reads
        try:
            while not stop.is_set():
                assert source_reads.db_change_stamp(db_path) is not None
                assert route_store.uses_wal(db_path) is False
                total_reads += 1
        except BaseException as exc:
            errors.append(exc)

    c1 = threading.Thread(target=conn_worker)
    c2 = threading.Thread(target=conn_worker)
    reader = threading.Thread(target=header_worker)
    reader.start()
    c1.start()
    c2.start()
    c1.join(timeout=30)
    c2.join(timeout=30)
    stop.set()
    reader.join(timeout=15)

    assert not errors, f"worker errors: {errors!r}"
    assert total_conns >= 300
    assert total_reads > 0
    assert closed_while_open == 0, f"closed DB descriptor {closed_while_open} times while a connection was open"
    assert getattr(source_reads, "_HELD_DBS", {}) == {}


def test_slow_read_on_store_a_does_not_block_store_b_or_drop_locks(tmp_path, monkeypatch):
    """A delayed pread on store A must not block store B, and concurrent connections on A keep fd and lock intact."""
    repo_a, _, router_a, db_a = _make_route_repo(tmp_path, "slow-a")
    _, _, _, db_b = _make_route_repo(tmp_path, "fast-b")
    state_a = router_a.config.state_root
    ino_a = (db_a.stat().st_dev, db_a.stat().st_ino)

    entered_pread = threading.Event()
    release_pread = threading.Event()
    delay_next = {"armed": False}
    real_pread = os.pread

    def slow_pread(fd: int, n: int, offset: int) -> bytes:
        try:
            st = os.fstat(fd)
            is_a = (st.st_dev, st.st_ino) == ino_a
        except OSError:
            is_a = False
        if is_a and delay_next["armed"]:
            delay_next["armed"] = False
            entered_pread.set()
            assert release_pread.wait(timeout=10), "timed out waiting to release delayed pread"
        return real_pread(fd, n, offset)

    monkeypatch.setattr(source_reads.os, "pread", slow_pread)

    # Part 1: cached descriptor on store A is delayed in pread -> store B must not wait on _DB_LOCK.
    with route_store._connect(state_a, writable=True) as lock_holder:
        lock_holder.execute("BEGIN IMMEDIATE")
        try:
            assert not _second_process_can_lock(db_a, repo_a)
            assert source_reads.db_change_stamp(db_a) is not None  # caches fd in _HELD_DBS

            reader_res: list[object] = []
            reader_err: list[BaseException] = []

            def slow_reader() -> None:
                try:
                    reader_res.append(source_reads.db_change_stamp(db_a))
                except BaseException as exc:
                    reader_err.append(exc)

            delay_next["armed"] = True
            t_read = threading.Thread(target=slow_reader)
            t_read.start()
            assert entered_pread.wait(timeout=5), "slow reader never entered pread"

            b_done = threading.Event()
            b_err: list[BaseException] = []

            def store_b_ops() -> None:
                try:
                    with source_reads.connect_db(db_b, isolation_level=None) as con_b:
                        assert con_b.execute("SELECT 1").fetchone() == (1,)
                    assert source_reads.db_change_stamp(db_b) is not None
                    b_done.set()
                except BaseException as exc:
                    b_err.append(exc)

            t_b = threading.Thread(target=store_b_ops)
            t_b.start()
            t_b.join(timeout=1.0)
            if not b_done.is_set():
                release_pread.set()
                t_read.join(timeout=5)
                t_b.join(timeout=5)
                pytest.fail("store B connect_db / db_change_stamp blocked while store A was in pread")
            assert not b_err, f"store B failed: {b_err!r}"

            # Open and close another connection on A while reader is still in pread.
            with route_store._connect(state_a, writable=False) as ro_a:
                assert ro_a is not None
                assert ro_a.execute("SELECT 1").fetchone() == (1,)

            release_pread.set()
            t_read.join(timeout=5)
            assert not reader_err, f"slow reader failed: {reader_err!r}"
            assert reader_res and reader_res[0] is not None
            assert not _second_process_can_lock(db_a, repo_a), "write lock on store A was dropped"
        finally:
            release_pread.set()
            if lock_holder.in_transaction:
                lock_holder.rollback()

    # Part 2: reader starts with no connection open on A; a connection opens and closes while pread runs,
    # then a write connection takes a lock on A before pread finishes -> fd stays valid and lock stays intact.
    entered_pread.clear()
    release_pread.clear()
    reader2_res: list[object] = []
    reader2_err: list[BaseException] = []

    def slow_reader2() -> None:
        try:
            reader2_res.append(source_reads.db_change_stamp(db_a))
        except BaseException as exc:
            reader2_err.append(exc)

    delay_next["armed"] = True
    t_read2 = threading.Thread(target=slow_reader2)
    t_read2.start()
    assert entered_pread.wait(timeout=5)
    try:
        with route_store._connect(state_a, writable=False) as ro_a:
            assert ro_a is not None
            assert ro_a.execute("SELECT 1").fetchone() == (1,)
        with route_store._connect(state_a, writable=True) as lock_holder2:
            lock_holder2.execute("BEGIN IMMEDIATE")
            try:
                assert not _second_process_can_lock(db_a, repo_a)
                release_pread.set()
                t_read2.join(timeout=5)
                assert not reader2_err, f"reader2 failed after connection closed mid-pread: {reader2_err!r}"
                assert reader2_res and reader2_res[0] is not None
                assert not _second_process_can_lock(db_a, repo_a), "finishing reader2 dropped lock_holder2's write lock"
            finally:
                if lock_holder2.in_transaction:
                    lock_holder2.rollback()
    finally:
        release_pread.set()
        t_read2.join(timeout=5)
    assert getattr(source_reads, "_HELD_DBS", {}) == {}


def test_200_stores_keep_open_fds_bounded_and_release_deleted_stores(tmp_path):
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
    with _open_db(dbs[0], isolation_level=None) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            assert not _second_process_can_lock(dbs[0], repo)
            baseline_fds = open_fd_count()

            for _ in range(2):
                for db_path in dbs:
                    assert source_reads.db_change_stamp(db_path) is not None
                    assert route_store.uses_wal(db_path) is False

            after_fds = open_fd_count()
            # Only store 0 has an open connection, so at most a couple descriptors stay open.
            assert after_fds - baseline_fds <= 4, f"unbounded descriptor growth: {baseline_fds} -> {after_fds}"
            assert not _second_process_can_lock(dbs[0], repo), "write lock on store 0 was dropped"
        finally:
            if holder.in_transaction:
                holder.rollback()

    # Delete and replace stores, then verify no descriptors remain open to them.
    for db_path in dbs[1:50]:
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

    leaked = []
    for fd_name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd_name}")
        except OSError:
            continue
        if "(deleted)" in target and "store-" in target:
            leaked.append(target)
    assert not leaked, f"leaked descriptors to deleted stores: {leaked}"
    assert getattr(source_reads, "_HELD_DBS", {}) == {}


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
