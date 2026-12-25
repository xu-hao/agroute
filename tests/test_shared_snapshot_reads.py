"""A snapshot over many repositories reads each machine-wide source once (#282)."""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from agroute import native_codex, routes, source_reads, tui
from agroute.adapters import get_adapter
from agroute.native_agy import AgyNativeTracker
from agroute.native_codex import CodexNativeTracker
from agroute.route_store import append_route_records, read_route_records

from test_agy_native_tracker import DEAD_ROOT, ROOT as AGY_ROOT, AgyState, _seed
from test_claude_native_tracker import BOOT as CLAUDE_BOOT, OTHER_SESSION, SESSION as CLAUDE_SESSION, _Runtime
from test_codex_native_tracker import STATE_SCHEMA, CodexState, _spawn_source
from test_tui import _make_snapshot

pytestmark = pytest.mark.skipif(not Path("/proc/locks").is_file(), reason="needs Linux /proc/locks")

OWNER = "01a261aa-ec4a-7082-a793-000000000001"
CHILD_A = "01a26cec-077c-7051-a082-0000000000a1"
CHILD_SUB = "01a26cec-077c-7051-a082-0000000000a2"
CHILD_B = "01a26cec-077c-7051-a082-0000000000b1"
CHILD_OUT = "01a26cec-077c-7051-a082-0000000000c1"
CHILD_NO_CWD = "01a26cec-077c-7051-a082-0000000000d1"
LATE = "01a26cec-077c-7051-a082-0000000000e1"


@pytest.fixture(autouse=True)
def _no_kept_results():
    source_reads.KEPT.clear()
    yield
    source_reads.KEPT.clear()


@pytest.fixture
def codex_state(tmp_path, monkeypatch):
    state_root = tmp_path / "codex-runtime"
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(state_root))
    state = CodexState(state_root)
    yield state
    state.close()


def _running_child(state: CodexState, cid: str, cwd: Path | str, parent: str = OWNER) -> None:
    state.add_thread(cid, source=_spawn_source(parent), cwd=cwd)
    state.add_turn(cid, status="inProgress", started_at=1797120020)
    state.hold_lock(cid)


@pytest.fixture
def repos(tmp_path):
    """Project roots: `a`, one below it, `b`, and a directory no repository covers."""
    roots = {name: tmp_path / name for name in ("a", "a/sub", "b", "outside")}
    for root in roots.values():
        root.mkdir(parents=True, exist_ok=True)
    return roots


def _ids(events: list[dict]) -> set[str]:
    return {event["agent_id"] for event in events}


def _threads_read_counter(monkeypatch) -> list[int]:
    calls: list[int] = []
    original = CodexNativeTracker._read_threads_table

    def counting(self):
        calls.append(1)
        return original(self)

    monkeypatch.setattr(CodexNativeTracker, "_read_threads_table", counting)
    return calls


def _seed_threads(state: CodexState, repos: dict[str, Path]) -> None:
    state.add_thread(OWNER, source="cli", cwd=repos["a"])
    state.hold_lock(OWNER)
    _running_child(state, CHILD_A, repos["a"])
    _running_child(state, CHILD_SUB, repos["a/sub"] / "deep")
    _running_child(state, CHILD_B, repos["b"])
    _running_child(state, CHILD_OUT, repos["outside"])
    _running_child(state, CHILD_NO_CWD, "")


def _requests(repos: dict[str, Path]):
    return [
        ([OWNER], repos["a"]),
        ([OWNER], repos["a/sub"]),
        ([], repos["b"]),
        ([OWNER], repos["b"]),
        ([], repos["outside"]),
    ]


def test_shared_scan_gives_each_repository_what_its_own_scan_gives(codex_state, repos):
    _seed_threads(codex_state, repos)
    tracker = get_adapter("codex").native_agent_tracker()
    requests = _requests(repos)

    shared = tracker.scan_many(requests)

    alone = [CodexNativeTracker(codex_state.root).scan(owners, project_root=root) for owners, root in requests]
    assert [_ids(events) for events in shared] == [_ids(events) for events in alone]
    assert [sorted(e["agent_id"] for e in events) for events in shared] == [
        sorted(e["agent_id"] for e in events) for events in alone
    ]
    # In, below and outside the roots: a child belongs to the repository its working directory is in.
    assert _ids(shared[0]) == {CHILD_A, CHILD_SUB, CHILD_NO_CWD}
    assert _ids(shared[1]) == {CHILD_SUB, CHILD_NO_CWD}
    assert _ids(shared[2]) == {CHILD_B}
    assert _ids(shared[3]) == {CHILD_B, CHILD_NO_CWD}
    assert _ids(shared[4]) == {CHILD_OUT}
    # A thread asked for by two repositories is one event each, not one object shared between them.
    assert next(e for e in shared[0] if e["agent_id"] == CHILD_SUB) is not next(
        e for e in shared[1] if e["agent_id"] == CHILD_SUB
    )


def test_a_snapshot_over_many_repositories_reads_the_thread_table_once(codex_state, repos, monkeypatch):
    _seed_threads(codex_state, repos)
    reads_of_table = _threads_read_counter(monkeypatch)
    requests = [({"codex": [{"session_id": owners[0], "host": "codex"}] if owners else []}, root)
                for owners, root in _requests(repos)]

    events = routes._batch_tracker_events(requests, source_reads.SourceReads())

    assert len(reads_of_table) == 1
    assert [_ids([e for e in per if e["host"] == "codex"]) for per in events] == [
        {CHILD_A, CHILD_SUB, CHILD_NO_CWD}, {CHILD_SUB, CHILD_NO_CWD}, {CHILD_B}, {CHILD_B, CHILD_NO_CWD}, {CHILD_OUT},
    ]


def test_the_next_snapshot_reads_again_only_when_the_thread_table_changed(codex_state, repos, monkeypatch):
    _seed_threads(codex_state, repos)
    reads_of_table = _threads_read_counter(monkeypatch)
    tracker = get_adapter("codex").native_agent_tracker()
    requests = _requests(repos)

    tracker.scan_many(requests)
    tracker.scan_many(requests)
    assert len(reads_of_table) == 1

    _running_child(codex_state, LATE, repos["b"])
    second = tracker.scan_many(requests)
    assert len(reads_of_table) == 2
    assert LATE in _ids(second[2])


def test_a_write_that_only_reaches_the_wal_is_seen(codex_state, repos):
    _seed_threads(codex_state, repos)
    tracker = get_adapter("codex").native_agent_tracker()
    requests = _requests(repos)
    writer = sqlite3.connect(codex_state.state_db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.commit()
        assert LATE not in _ids(tracker.scan_many(requests)[2])

        main_before = codex_state.state_db.stat()
        writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120060, ?, 'gpt-5.4', 0, ?)",
            (LATE, str(codex_state.rollout_file(LATE)), _spawn_source(OWNER), str(repos["b"])),
        )
        writer.commit()
        main_after = codex_state.state_db.stat()
        assert (main_after.st_size, main_after.st_mtime_ns) == (main_before.st_size, main_before.st_mtime_ns)
        assert Path(f"{codex_state.state_db}-wal").stat().st_size > 0

        codex_state.write_rollout(LATE, [])
        codex_state.add_turn(LATE, status="inProgress", started_at=1797120020)
        codex_state.hold_lock(LATE)
        assert LATE in _ids(tracker.scan_many(requests)[2])
    finally:
        writer.close()


def test_a_source_that_fails_once_is_read_again_by_the_next_snapshot(codex_state, repos, monkeypatch):
    _seed_threads(codex_state, repos)
    tracker = get_adapter("codex").native_agent_tracker()
    original = CodexNativeTracker._read_threads_table
    calls = []

    def fails_first(self):
        calls.append(1)
        return None if len(calls) == 1 else original(self)

    monkeypatch.setattr(CodexNativeTracker, "_read_threads_table", fails_first)
    assert tracker.scan_many(_requests(repos)) == [[], [], [], [], []]
    assert _ids(tracker.scan_many(_requests(repos))[0]) == {CHILD_A, CHILD_SUB, CHILD_NO_CWD}


def test_one_repository_failing_hides_nothing_of_the_others(codex_state, repos, monkeypatch):
    _seed_threads(codex_state, repos)
    tracker = get_adapter("codex").native_agent_tracker()
    original = CodexNativeTracker._select_threads

    def broken_for_b(self, index, owners, project_root, real):
        if project_root == repos["b"]:
            raise RuntimeError("one repository cannot be read")
        return original(self, index, owners, project_root, real)

    monkeypatch.setattr(CodexNativeTracker, "_select_threads", broken_for_b)
    out = tracker.scan_many(_requests(repos))
    assert [_ids(events) for events in out] == [
        {CHILD_A, CHILD_SUB, CHILD_NO_CWD}, {CHILD_SUB, CHILD_NO_CWD}, set(), set(), {CHILD_OUT},
    ]


def test_a_tracker_failing_for_one_repository_leaves_the_other_repositories_events(monkeypatch, tmp_path):
    class Tracker:
        supports_project_root = True

        def scan(self, owners, *, project_root=None, **_):
            if project_root == tmp_path / "bad":
                raise RuntimeError("unreadable")
            return [{"agent_id": f"agent-{project_root.name}"}]

    adapter = get_adapter("codex")
    monkeypatch.setattr(adapter, "native_agent_tracker", lambda *a, **k: Tracker())
    for other in ("claude", "agy"):
        monkeypatch.setattr(get_adapter(other), "native_agent_tracker", lambda *a, **k: None)

    out = routes._batch_tracker_events(
        [({}, tmp_path / "one"), ({}, tmp_path / "bad"), ({}, tmp_path / "two")], source_reads.SourceReads()
    )
    assert out == [[{"agent_id": "agent-one"}], [], [{"agent_id": "agent-two"}]]


# -- the helpers that keep a result between snapshots ----------------------------------------------------


def test_a_result_is_kept_only_under_the_stamp_it_was_read_with():
    loads = []

    def load():
        loads.append(1)
        return ["value", len(loads)]

    assert source_reads.kept("k", ("s", 1), load) == ["value", 1]
    assert source_reads.kept("k", ("s", 1), load) == ["value", 1]
    assert source_reads.kept("k", ("s", 2), load) == ["value", 2]
    # No stamp, or a source that could not be read, is never kept.
    assert source_reads.kept("n", None, load) == ["value", 3]
    assert source_reads.kept("n", None, load) == ["value", 4]
    assert source_reads.kept("u", ("s", 1), lambda: None) is None
    assert source_reads.kept("u", ("s", 1), lambda: ["now readable"]) == ["now readable"]


def test_a_snapshot_reads_a_source_once_and_a_failure_is_not_kept_for_the_next(tmp_path):
    reads = source_reads.SourceReads()
    calls = []

    def load():
        calls.append(1)
        raise OSError("gone")

    for _ in range(2):
        with pytest.raises(OSError):
            reads.once("locks", load)
    assert len(calls) == 1
    with pytest.raises(OSError):
        source_reads.SourceReads().once("locks", load)
    assert len(calls) == 2


def test_a_commit_that_only_reaches_the_wal_changes_the_database_stamp(tmp_path):
    db = tmp_path / "state.sqlite"
    with closing(sqlite3.connect(db)) as con:
        con.executescript(STATE_SCHEMA)
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.commit()
        before = source_reads.db_change_stamp(db)
        main = db.stat()
        for n in range(3):
            writer.execute(
                "INSERT INTO threads (id, rollout_path, created_at, updated_at, source) VALUES (?, 'p', 1, 1, 'cli')",
                (f"t{n}",),
            )
            writer.commit()
            assert db.stat().st_mtime_ns == main.st_mtime_ns
            stamp = source_reads.db_change_stamp(db)
            assert stamp != before
            before = stamp
        assert source_reads.db_change_stamp(db) == before
    finally:
        writer.close()


def test_a_wal_commit_in_the_clock_tick_of_the_one_before_changes_the_database_stamp(tmp_path):
    """The log can keep its size, header, last bytes and times through a commit; its index cannot."""
    db = tmp_path / "state.sqlite"
    wal = Path(f"{db}-wal")
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA synchronous=OFF")  # no wait for the disk: two commits fit in one clock tick
        writer.execute("CREATE TABLE notes (n INTEGER PRIMARY KEY, note TEXT)")

        def commit() -> None:
            writer.execute("INSERT INTO notes (note) VALUES ('a note')")
            writer.commit()

        def log_times() -> tuple[int, int, int]:
            status = wal.stat()
            return status.st_size, status.st_mtime_ns, status.st_ctime_ns

        # A long log that is all in the database: the next commits write over it from its start, so it
        # stays as long as it is.
        for _ in range(400):
            commit()
        writer.execute("PRAGMA wal_checkpoint(RESTART)").fetchall()
        commit()

        same_tick = 0
        for _ in range(100):
            commit()
            before, times = source_reads.db_change_stamp(db), log_times()
            commit()
            if log_times() != times:
                continue  # the clock ticked between the two commits
            same_tick += 1
            assert source_reads.db_change_stamp(db) != before
        if not same_tick:
            pytest.skip("this file system gave every commit its own time")
    finally:
        writer.close()


def test_a_directory_listing_sees_a_file_created_just_after_it_was_read(tmp_path):
    directory = tmp_path / "projects"
    directory.mkdir()
    assert source_reads.listing(directory) == frozenset()
    (directory / "one.jsonl").write_text("{}\n", encoding="utf-8")
    assert source_reads.listing(directory) == {"one.jsonl"}
    (directory / "two.jsonl").write_text("{}\n", encoding="utf-8")
    assert source_reads.listing(directory) == {"one.jsonl", "two.jsonl"}


def test_route_records_read_incrementally_equal_a_full_read(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    store = routes._Store(root)

    def synced_records() -> list[dict]:
        store.sync()
        seqs = [seq for seqs in store.events.values() for seq in seqs]
        return store.load_events(seqs)

    append_route_records(root, [{"format": "agroute-route-attach-v1", "route_id": "route-1", "n": 1}])
    assert synced_records() == read_route_records(root)
    append_route_records(root, [{"format": "agroute-route-attach-v1", "route_id": "route-1", "n": n} for n in (2, 3)])
    kept_view = synced_records()
    assert kept_view == read_route_records(root)
    assert len(kept_view) == 3
    # A changed history (a row removed) resets the incremental index view and matches a fresh read.
    with closing(sqlite3.connect(root / "routes.sqlite3")) as con:
        con.execute("DELETE FROM route_events WHERE sequence = (SELECT max(sequence) FROM route_events)")
        con.commit()
    assert synced_records() == read_route_records(root)
    assert len(synced_records()) == 2


def _facts(events: list[dict]) -> list[tuple]:
    return sorted(
        (e["agent_id"], e["event"], e["reason"], e["source"], e["route_id"], e["model"], str(e["at"]))
        for e in events
    )


def _outcome(read):
    try:
        return read()
    except Exception as exc:
        return type(exc)


def test_the_size_limit_of_a_database_copy_is_part_of_what_a_kept_read_stands_for(tmp_path, monkeypatch):
    state = CodexState(tmp_path / "codex")
    writer = None
    try:
        state.add_thread(OWNER, source="cli", cwd=tmp_path)
        writer = sqlite3.connect(state.state_db)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120060, ?, 'gpt-5.4', 'high', 0, ?)",
            (CHILD_A, str(state.write_rollout(CHILD_A, [])), _spawn_source(OWNER), str(tmp_path)),
        )
        writer.commit()
        state.add_turn(CHILD_A, status="completed", started_at=1797120020, completed_at=1797120030)
        now = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)

        def scan():
            Path(f"{state.state_db}-shm").unlink(missing_ok=True)
            return _outcome(
                lambda: _facts(CodexNativeTracker(state.root).scan([OWNER], now=now, reads=source_reads.SourceReads()))
            )

        def unkept():
            source_reads.KEPT.clear()
            return scan()

        within = unkept()
        assert within and within == scan()
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 1)
        over = scan()
        assert over != within
        assert over == unkept()
        monkeypatch.undo()
        assert scan() == within
    finally:
        if writer is not None:
            writer.close()
        state.close()


def test_one_antigravity_pass_gives_each_repository_what_its_own_scan_gives(tmp_path, monkeypatch, scoped_self_proc):
    state = AgyState(Path(os.environ["AGROUTE_AGY_STATE_DIR"]))
    try:
        _seed(state)
        now = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)
        requests = [([AGY_ROOT], tmp_path), ([DEAD_ROOT], None), ([AGY_ROOT, DEAD_ROOT], tmp_path), ([], None)]

        grouped = AgyNativeTracker(state.root, proc_root=scoped_self_proc).scan_many(
            requests, now=now, reads=source_reads.SourceReads()
        )

        alone = [
            AgyNativeTracker(state.root, proc_root=scoped_self_proc).scan(owners, now=now) for owners, _ in requests
        ]
        assert [_facts(events) for events in grouped] == [_facts(events) for events in alone]
        assert grouped[0] and grouped[2] and not grouped[3]
        assert not {id(e) for e in grouped[0]} & {id(e) for e in grouped[2]}

        real = AgyNativeTracker._owner_events

        def fails_for_one(self, owner, *args, **kwargs):
            if owner == DEAD_ROOT:
                raise OSError("unreadable")
            return real(self, owner, *args, **kwargs)

        monkeypatch.setattr(AgyNativeTracker, "_owner_events", fails_for_one)
        partial = AgyNativeTracker(state.root, proc_root=scoped_self_proc).scan_many(
            requests, now=now, reads=source_reads.SourceReads()
        )
        assert [_facts(events) for events in partial] == [_facts(alone[0]), [], [], []]
        with pytest.raises(OSError):
            AgyNativeTracker(state.root, proc_root=scoped_self_proc).scan([DEAD_ROOT], now=now)
    finally:
        state.close()


def test_one_claude_pass_gives_each_repository_what_its_own_scan_gives(tmp_path):
    def machine(name: str) -> _Runtime:
        runtime = _Runtime(tmp_path / name)
        runtime.boot()
        runtime.claude_process(4242, CLAUDE_SESSION, started=CLAUDE_BOOT + 500)
        runtime.meta("done", finished=True)
        runtime.meta("open")
        runtime.meta("other", session=OTHER_SESSION)
        runtime.notify("open", "completed")
        return runtime

    requests = [
        ([CLAUDE_SESSION], tmp_path), ([OTHER_SESSION], None), ([CLAUDE_SESSION, OTHER_SESSION], None), ([], None)
    ]

    grouped = machine("grouped").tracker().scan_many(requests, reads=source_reads.SourceReads())

    runtime = machine("alone")
    alone = [runtime.tracker().scan(owners) for owners, _ in requests]

    def facts(events):
        return sorted((e["agent_id"], e["event"], e["reason"], e["source"]) for e in events)

    assert [facts(events) for events in grouped] == [facts(events) for events in alone]
    assert grouped[0] and grouped[1] and not grouped[3]
    assert not {id(e) for e in grouped[0]} & {id(e) for e in grouped[2]}


def test_a_file_read_in_the_clock_tick_it_was_written_in_is_read_again(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_text("one", encoding="utf-8")
    written = max(path.stat().st_mtime_ns, path.stat().st_ctime_ns)
    reads: list[str] = []

    def read() -> str:
        reads.append(path.read_text(encoding="utf-8"))
        return reads[-1]

    def state() -> str:
        return source_reads.kept(("test-state", str(path)), source_reads.file_stamp(path), read)

    monkeypatch.setattr(source_reads, "_clock_ns", lambda: written)
    assert [state(), state()] == ["one", "one"] and len(reads) == 2
    monkeypatch.setattr(source_reads, "_clock_ns", lambda: written + 5_000_000)
    assert state() == "one" and len(reads) == 3
    monkeypatch.setattr(source_reads, "_clock_ns", lambda: written + 1_000_000_000)
    assert [state(), state(), state()] == ["one"] * 3 and len(reads) == 4


def test_an_appended_file_is_read_from_where_the_last_read_ended(tmp_path, monkeypatch):
    path = tmp_path / "rows.jsonl"
    parsed: list[dict] = []

    def fields(row: dict) -> dict:
        parsed.append(row)
        return {"n": row["n"]}

    def read() -> list[dict]:
        rows, _ = source_reads.appended_rows(("test-rows", str(path)), path, fields)
        assert rows == [{"n": json.loads(line)["n"]} for line in path.read_text().splitlines() if line.endswith("}")]
        return rows

    def write(rows: list[int], mode: str = "a", whole: bool = True) -> None:
        with path.open(mode, encoding="utf-8") as handle:
            handle.write("".join(json.dumps({"n": n, "pad": "x" * 10}) + "\n" for n in rows)[: None if whole else -4])

    assert source_reads.appended_rows(("test-rows", str(path)), path, fields) == ([], False)
    write([1, 2, 3])
    assert len(read()) == 3 and len(parsed) == 3
    read()
    assert len(parsed) == 3
    write([4, 5])
    assert len(read()) == 5 and len(parsed) == 5
    write([6], whole=False)
    assert len(read()) == 5
    with path.open("a", encoding="utf-8") as handle:
        handle.write('x"}\n')
    assert [row["n"] for row in read()] == [1, 2, 3, 4, 5, 6]
    del parsed[:]
    size = path.stat().st_size
    monkeypatch.setattr(source_reads, "_clock_ns", lambda: path.stat().st_mtime_ns)
    assert len(read()) == 6
    del parsed[:]
    write([7, 8, 9, 1, 2, 3], mode="w")
    assert path.stat().st_size == size
    assert [row["n"] for row in read()] == [7, 8, 9, 1, 2, 3] and len(parsed) == 6
    write([4], mode="w")
    assert [row["n"] for row in read()] == [4]
    path.unlink()
    assert source_reads.appended_rows(("test-rows", str(path)), path, fields)[0] == []


def test_an_earlier_line_changed_in_a_log_is_seen_once_the_file_is_replaced(tmp_path):
    path = tmp_path / "outcomes.jsonl"

    def lines(first: str, count: int) -> str:
        outcomes = [first] + ["failed"] * (count - 1)
        return "".join(
            json.dumps({"id": n, "outcome": outcome, "pad": "x" * 2000}) + "\n" for n, outcome in enumerate(outcomes)
        )

    def read() -> list[str]:
        rows, _ = source_reads.appended_rows(("test-rows", str(path)), path, lambda row: row["outcome"])
        return rows

    path.write_text(lines("failed", 10), encoding="utf-8")
    assert read() == ["failed"] * 10
    replacement = tmp_path / "outcomes.jsonl.new"
    replacement.write_text(lines("passed", 11), encoding="utf-8")
    replacement.replace(path)
    assert read() == ["passed"] + ["failed"] * 10


def test_a_new_turn_reads_only_the_turns_of_its_own_thread(tmp_path, monkeypatch):
    state = CodexState(tmp_path / "codex")
    try:
        state.add_thread(OWNER, source="cli", cwd=tmp_path)
        children = [f"01a26cec-077c-7051-a082-0000000000b{n}" for n in range(4)]
        for child in children:
            state.add_thread(child, source=_spawn_source(OWNER), cwd=tmp_path)
            state.add_turn(child, status="completed", started_at=1797120020, completed_at=1797120030)
        read: list[set[bytes]] = []
        real = CodexNativeTracker._turns_from_rows
        monkeypatch.setattr(
            CodexNativeTracker,
            "_turns_from_rows",
            staticmethod(lambda rows: read.append({row[1] for row in rows}) or real(rows)),
        )
        now = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)

        def scan():
            return _facts(CodexNativeTracker(state.root).scan([OWNER], now=now, reads=source_reads.SourceReads()))

        first = scan()
        assert len(first) == 4 and len(read) == 4
        del read[:]
        state.add_turn(
            children[2], turn_id="turn-2", ordinal=2, status="interrupted",
            started_at=1797120040, completed_at=1797120050,
        )
        second = scan()
        assert read == [{children[2].encode()}]
        assert second != first
        source_reads.KEPT.clear()
        assert scan() == second
    finally:
        state.close()


# -- the terminal screen does not read again the moment a read ends --------------------------------------


@pytest.mark.asyncio
async def test_timed_refresh_rests_in_proportion_to_the_last_read(monkeypatch):
    now = [100.0]
    took = [1.0]
    monkeypatch.setattr(tui, "time", SimpleNamespace(monotonic=lambda: now[0]))
    reads = []

    def snapshot():
        reads.append(now[0])
        now[0] += took[0]
        return deepcopy(_make_snapshot())

    async def tick(seconds, refresh):
        now[0] += seconds
        refresh()
        await app.workers.wait_for_complete()

    app = tui.build_app(snapshot, refresh_interval=3600.0)
    async with app.run_test(size=(150, 32)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(reads) == 1

        # After a one-second read the next four seconds are a rest.
        for _ in range(3):
            await tick(1.0, app._timed_refresh)
        assert len(reads) == 1
        await tick(2.0, app._timed_refresh)
        assert len(reads) == 2

        # `r` reads at once, whatever the rest.
        await tick(0.1, app.action_refresh)
        assert len(reads) == 3

        # A very slow read rests no longer than the limit.
        took[0] = 600.0
        await tick(0.1, app.action_refresh)
        assert len(reads) == 4
        took[0] = 1.0
        await tick(tui.READ_REST_MAX_SECONDS - 0.5, app._timed_refresh)
        assert len(reads) == 4
        await tick(1.0, app._timed_refresh)
        assert len(reads) == 5
