"""Deterministic Codex native subagent tracking from state_*.sqlite, turn status, and locks (#235)."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import pytest

from agroute import Router, get_adapter, native_codex
from agroute.message_log import MISSING, read_agent_messages
from agroute.route_store import append_route_records
from tui_helpers import settle

pytestmark = pytest.mark.skipif(not Path("/proc/locks").is_file(), reason="needs Linux /proc/locks")

ROOT = "01a261aa-ec4a-7082-a793-000000000001"
OTHER_ROOT = "01a261aa-ec4a-7082-a793-000000000002"
LIVE = "01a26cec-077c-7051-a082-000000000011"
ORPHAN_UNHELD = "01a26cec-077c-7051-a082-000000000012"
ORPHAN_NO_LOCK = "01a26cec-077c-7051-a082-000000000013"
COMPLETED_LOCKED = "01a26cec-077c-7051-a082-000000000014"
INTERRUPTED = "01a26cec-077c-7051-a082-000000000015"
FAILED = "01a26cec-077c-7051-a082-000000000016"
ARCHIVED_OPEN = "01a26cec-077c-7051-a082-000000000017"
ARCHIVED_DONE = "01a26cec-077c-7051-a082-000000000018"
GUARDIAN = "01a26cec-077c-7051-a082-000000000019"
GRANDCHILD = "01a26cec-077c-7051-a082-00000000001a"
UNLINKED_LIVE = "01a26cec-077c-7051-a082-00000000001b"
ROLLOUT_FALLBACK_CHILD = "01a26cec-077c-7051-a082-00000000001c"

STATE_SCHEMA = """
CREATE TABLE threads (
    id TEXT PRIMARY KEY,
    rollout_path TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    model TEXT,
    reasoning_effort TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    cwd TEXT NOT NULL DEFAULT '',
    agent_path TEXT,
    agent_nickname TEXT,
    agent_role TEXT
);
"""

HISTORY_SCHEMA = """
CREATE TABLE thread_turns (
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    rollout_ordinal INTEGER NOT NULL,
    status TEXT NOT NULL,
    started_at INTEGER,
    completed_at INTEGER,
    duration_ms INTEGER
);
"""


def _spawn_source(parent: str, *, agent_path: str | None = None, depth: int = 1) -> str:
    spawn: dict[str, object] = {"parent_thread_id": parent, "depth": depth}
    if agent_path is not None:
        spawn["agent_path"] = agent_path
    return json.dumps({"subagent": {"thread_spawn": spawn}})


class CodexState:
    """Synthetic Codex runtime directory owning temporary SQLite DBs, rollouts, and flocks."""

    def __init__(self, root: Path, *, state_num: int = 5, with_history: bool = True, history_num: int = 1) -> None:
        self.root = root
        self.sessions = root / "sessions" / "2026" / "12" / "13"
        self.locks_dir = root / "thread-writer-locks"
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self.state_db = root / f"state_{state_num}.sqlite"
        with closing(sqlite3.connect(self.state_db)) as con:
            con.executescript(STATE_SCHEMA)
            con.commit()
        self.history_db: Path | None = None
        if with_history:
            self.history_db = root / f"thread_history_{history_num}.sqlite"
            with closing(sqlite3.connect(self.history_db)) as con:
                con.executescript(HISTORY_SCHEMA)
                con.commit()
        self._held_fds: dict[str, int] = {}

    def rollout_file(self, thread_id: str) -> Path:
        return self.sessions / f"rollout-2026-12-13T00-00-00-{thread_id}.jsonl"

    def write_rollout(
        self, thread_id: str, records: list[dict], *, prepend_session_meta: bool = True
    ) -> Path:
        path = self.rollout_file(thread_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        full_records = list(records)
        if prepend_session_meta and full_records and full_records[0].get("type") != "session_meta":
            full_records.insert(0, {"type": "session_meta", "payload": {"id": thread_id}})
        path.write_text("".join(json.dumps(r) + "\n" for r in full_records), encoding="utf-8")
        return path

    def add_thread(
        self,
        thread_id: str,
        *,
        source: str,
        model: str | None = "gpt-5.4",
        effort: str | None = "high",
        created_at: int = 1797120000,
        updated_at: int = 1797120060,
        archived: int = 0,
        cwd: str | Path = "",
        agent_path: str | None = None,
        rollout_records: list[dict] | None = None,
        rollout_path: Path | str | None = None,
    ) -> Path:
        if rollout_path is None:
            rp = self.write_rollout(thread_id, rollout_records or [])
        else:
            rp = Path(rollout_path)
        with closing(sqlite3.connect(self.state_db)) as con:
            con.execute(
                "INSERT OR REPLACE INTO threads "
                "(id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd, agent_path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (thread_id, str(rp), created_at, updated_at, source, model, effort, archived, str(cwd), agent_path),
            )
            con.commit()
        return rp

    def add_turn(
        self,
        thread_id: str,
        *,
        turn_id: str = "turn-1",
        ordinal: int = 1,
        status: str = "inProgress",
        started_at: int | None = 1797120010,
        completed_at: int | None = None,
    ) -> None:
        assert self.history_db is not None
        with closing(sqlite3.connect(self.history_db)) as con:
            con.execute(
                "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (thread_id, turn_id, ordinal, status, started_at, completed_at),
            )
            con.commit()

    def touch_lock(self, thread_id: str) -> Path:
        path = self.locks_dir / f"{thread_id}.lock"
        path.write_text("", encoding="utf-8")
        return path

    def hold_lock(self, thread_id: str) -> Path:
        if thread_id in self._held_fds:
            return self.locks_dir / f"{thread_id}.lock"
        path = self.locks_dir / f"{thread_id}.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._held_fds[thread_id] = fd
        return path

    def release_lock(self, thread_id: str) -> None:
        fd = self._held_fds.pop(thread_id, None)
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def close(self) -> None:
        for tid in list(self._held_fds):
            self.release_lock(tid)
        _remove_path_tree(self.root)


def _remove_path_tree(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
        return
    if not target.exists():
        return
    for dirpath, dirnames, filenames in os.walk(target, topdown=True):
        dp = Path(dirpath)
        if not dp.is_symlink():
            try:
                dp.chmod(0o700)
            except OSError:
                pass
        for fname in filenames:
            fp = dp / fname
            if not fp.is_symlink():
                try:
                    fp.chmod(0o600)
                except OSError:
                    pass
    shutil.rmtree(target, ignore_errors=True)


@pytest.fixture(autouse=True)
def _cleanup_created_test_trees(tmp_path):
    baseline = set(tmp_path.iterdir())
    spool_dir = tmp_path / "agroute-spool"
    spool_baseline = set(spool_dir.iterdir()) if spool_dir.is_dir() else set()
    yield
    if spool_dir.is_dir():
        for item in list(spool_dir.iterdir()):
            if item not in spool_baseline:
                _remove_path_tree(item)
    for entry in list(tmp_path.iterdir()):
        if entry not in baseline:
            _remove_path_tree(entry)


@pytest.fixture
def codex_state(tmp_path, monkeypatch):
    state_root = tmp_path / "codex-runtime"
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(state_root))
    state = CodexState(state_root)
    yield state
    state.close()


def _by_agent(events: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for ev in events:
        assert ev["format"] == "agroute-agent-event-v1"
        assert ev["host"] == "codex"
        assert ev["agent_id"] not in out, f"duplicate event for {ev['agent_id']}"
        out[ev["agent_id"]] = ev
    return out


def _seed_repo(root: Path) -> tuple[Path, Router]:
    repo = root / "repo"
    (repo / ".git" / "howhard").mkdir(parents=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.codex]\nplan = "plus-20"\n'
        "[agents.codex.credit]\nsession_5h_credit_usd = 20.0\nweekly_7d_credit_usd = 50.0\n"
        '[[agents.codex.native_candidates]]\nmodel = "gpt-5.4"\neffort = "high"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-5.4"\neffort = "high"\n',
        encoding="utf-8",
    )
    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set(
        "codex",
        session_used_pct=10.0,
        session_reset_at="2026-12-13T08:00:00Z",
        weekly_used_pct=15.0,
        weekly_reset_at="2026-12-19T00:00:00Z",
        now="2026-12-13T00:00:00Z",
    )
    return repo, router


def test_codex_tracker_classifies_turn_states_locks_archive_and_ignores_guardian(
    codex_state: CodexState, scoped_self_proc
):
    codex_state.add_thread(ROOT, source="cli")
    codex_state.hold_lock(ROOT)

    # 1. Live inProgress + held lock -> started (at = turn start timestamp).
    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path="/root/worker_0123456789ab"),
        agent_path="/root/worker_0123456789ab",
        model="gpt-5.4",
        created_at=1797120000,
        updated_at=1797120050,
    )
    codex_state.add_turn(LIVE, status="inProgress", started_at=1797120020)
    codex_state.hold_lock(LIVE)

    # 2a. Crashed orphan inProgress + lock file present on disk but NOT held -> ended (owner_gone).
    codex_state.add_thread(ORPHAN_UNHELD, source=_spawn_source(ROOT), updated_at=1797120040)
    codex_state.add_turn(ORPHAN_UNHELD, status="inProgress", started_at=1797120015)
    codex_state.touch_lock(ORPHAN_UNHELD)

    # 2b. Crashed orphan inProgress + lock file missing -> ended (owner_gone).
    codex_state.add_thread(ORPHAN_NO_LOCK, source=_spawn_source(ROOT), updated_at=1797120045)
    codex_state.add_turn(ORPHAN_NO_LOCK, status="inProgress", started_at=1797120018)

    # 3. Completed turn with writer lock STILL held by an idle loaded daemon tab -> ended (completed).
    codex_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), updated_at=1797120090)
    codex_state.add_turn(
        COMPLETED_LOCKED, status="completed", started_at=1797120010, completed_at=1797120085
    )
    codex_state.hold_lock(COMPLETED_LOCKED)

    # 4. Interrupted turn (even with lock held) -> ended (killed).
    codex_state.add_thread(INTERRUPTED, source=_spawn_source(ROOT), updated_at=1797120070)
    codex_state.add_turn(INTERRUPTED, status="interrupted", started_at=1797120012, completed_at=1797120066)
    codex_state.hold_lock(INTERRUPTED)

    # 5. Failed turn -> ended (failed).
    codex_state.add_thread(FAILED, source=_spawn_source(ROOT), updated_at=1797120075)
    codex_state.add_turn(FAILED, status="failed", started_at=1797120014, completed_at=1797120072)

    # 6. Open turn on an archived child -> ended (killed); completed archived child stays completed.
    codex_state.add_thread(ARCHIVED_OPEN, source=_spawn_source(ROOT), archived=1, updated_at=1797120080)
    codex_state.add_turn(ARCHIVED_OPEN, status="inProgress", started_at=1797120016)
    codex_state.hold_lock(ARCHIVED_OPEN)

    codex_state.add_thread(ARCHIVED_DONE, source=_spawn_source(ROOT), archived=1, updated_at=1797120099)
    codex_state.add_turn(ARCHIVED_DONE, status="completed", started_at=1797120016, completed_at=1797120095)

    # 7. Guardian side-agent and child of unrelated session must be strictly ignored.
    codex_state.add_thread(
        GUARDIAN,
        source=json.dumps({"subagent": {"other": "guardian"}}),
        model="codex-auto-review",
    )
    codex_state.add_turn(GUARDIAN, status="inProgress", started_at=1797120030)
    codex_state.hold_lock(GUARDIAN)

    codex_state.add_thread("unrelated-child", source=_spawn_source(OTHER_ROOT))
    codex_state.add_turn("unrelated-child", status="inProgress", started_at=1797120030)
    codex_state.hold_lock("unrelated-child")

    # 8. Child missing from thread_turns falls back cleanly to its rollout JSONL.
    codex_state.add_thread(
        ROLLOUT_FALLBACK_CHILD,
        source=_spawn_source(ROOT),
        rollout_records=[
            {"timestamp": "2026-12-13T00:01:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
            {"timestamp": "2026-12-13T00:02:00Z", "type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t1"}},
        ],
    )

    tracker = get_adapter("codex").native_agent_tracker(proc_root=scoped_self_proc)
    assert tracker is not None
    events = _by_agent(tracker.scan([{"host": "codex", "session_id": ROOT}]))

    live = events[LIVE]
    assert (live["event"], live["reason"], live["source"]) == ("started", None, "state:codex-threads")
    assert live["owner_session_id"] == ROOT
    assert live["model"] == "gpt-5.4"
    assert live["route_id"] == "route-0123456789ab"
    assert live["at"] == format_epoch(1797120020)

    for orphan_id in (ORPHAN_UNHELD, ORPHAN_NO_LOCK):
        orphan = events[orphan_id]
        assert (orphan["event"], orphan["reason"], orphan["source"]) == (
            "ended",
            "owner_gone",
            "state:thread-writer-lock",
        )

    done = events[COMPLETED_LOCKED]
    assert (done["event"], done["reason"]) == ("ended", "completed")
    assert done["at"] == format_epoch(1797120085)

    killed = events[INTERRUPTED]
    assert (killed["event"], killed["reason"]) == ("ended", "killed")
    assert killed["at"] == format_epoch(1797120066)

    failed = events[FAILED]
    assert (failed["event"], failed["reason"]) == ("ended", "failed")
    assert failed["at"] == format_epoch(1797120072)

    assert (events[ARCHIVED_OPEN]["event"], events[ARCHIVED_OPEN]["reason"]) == ("ended", "killed")
    assert (events[ARCHIVED_DONE]["event"], events[ARCHIVED_DONE]["reason"]) == ("ended", "completed")
    assert (events[ROLLOUT_FALLBACK_CHILD]["event"], events[ROLLOUT_FALLBACK_CHILD]["reason"]) == ("ended", "killed")
    assert events[ROLLOUT_FALLBACK_CHILD]["at"] == "2026-12-13T00:02:00Z"

    assert GUARDIAN not in events
    assert ROOT not in events
    assert "unrelated-child" not in events

    # Releasing the held writer lock transitions the active child to owner_gone.
    codex_state.release_lock(LIVE)
    after_release = _by_agent(tracker.scan([ROOT]))
    assert (after_release[LIVE]["event"], after_release[LIVE]["reason"], after_release[LIVE]["source"]) == (
        "ended",
        "owner_gone",
        "state:thread-writer-lock",
    )


def format_epoch(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def test_multi_turn_child_resuming_after_completion_emits_newer_started(codex_state: CodexState, tmp_path):
    _, router = _seed_repo(tmp_path)
    plan = router.plan(
        "codex",
        {"decision_id": "1" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="multi-turn worker",
        session_id=ROOT,
        now="2026-12-13T00:00:00Z",
    )
    rid = plan["route_id"]
    task_name = plan["invocation"]["parameters"]["task_name"]

    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path=f"/root/{task_name}"),
        agent_path=f"/root/{task_name}",
        model="gpt-5.4",
        created_at=1797120005,
        updated_at=1797120060,
    )
    codex_state.add_turn(LIVE, turn_id="t1", ordinal=1, status="completed", started_at=1797120010, completed_at=1797120060)
    codex_state.hold_lock(LIVE)

    tracker = get_adapter("codex").native_agent_tracker()
    first = _by_agent(tracker.scan([ROOT]))[LIVE]
    assert (first["event"], first["reason"], first["at"]) == ("ended", "completed", format_epoch(1797120060))
    assert router.show_route(rid, all_repos=False)["run_state"] == "ended"

    # Persist the turn-1 ended event, then wake the child for turn 2 via send_input.
    append_route_records(router.config.state_root, [first])
    codex_state.add_turn(LIVE, turn_id="t2", ordinal=2, status="inProgress", started_at=1797120120, completed_at=None)

    second = _by_agent(tracker.scan([ROOT]))[LIVE]
    assert (second["event"], second["reason"], second["source"]) == ("started", None, "state:codex-threads")
    assert second["at"] == format_epoch(1797120120)
    assert second["at"] > first["at"]

    shown = router.show_route(rid, all_repos=False)
    assert shown["run_state"] == "running"
    assert shown["run_evidence"] == "deterministic"
    assert shown["agent_id"] == LIVE


def test_route_linking_from_encrypted_agent_path_plaintext_tokens_and_unlinked_agents(
    codex_state: CodexState, tmp_path
):
    _, router = _seed_repo(tmp_path)

    def make_plan(digit: str, role: str) -> tuple[str, dict]:
        res = router.plan(
            "codex",
            {"decision_id": digit * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt="investigate",
            role=role,
            session_id=ROOT,
            now=f"2026-12-13T00:0{digit}:00Z",
        )
        return res["route_id"], res["invocation"]["parameters"]

    r_encrypted, params_enc = make_plan("1", "Encrypted Worker")
    r_plaintext_v2, _ = make_plan("2", "Plaintext V2")
    r_plaintext_v1, _ = make_plan("3", "Plaintext V1")

    # 1. Encrypted spawn_agent payload: only agent_path carries the _<12hex> suffix, and assistant
    # reply text containing a decoy agroute-route line must NEVER be used.
    enc_child = "01a26cec-077c-7051-a082-000000000101"
    enc_path = f"/root/{params_enc['task_name']}"
    codex_state.add_thread(
        enc_child,
        source=_spawn_source(ROOT, agent_path=enc_path),
        agent_path=None,  # verify fallback to source.subagent.thread_spawn.agent_path too
        rollout_records=[
            {"type": "session_meta", "payload": {"id": enc_child, "agent_path": enc_path}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1797120100}},
            {
                "type": "response_item",
                "payload": {
                    "type": "agent_message",
                    "author": "/root",
                    "recipient": enc_path,
                    "content": [
                        {"type": "input_text", "text": "Message Type: NEW_TASK"},
                        {"type": "encrypted_content", "encrypted_content": "gAAAAABencryptedpayload=="},
                    ],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "agroute-route: route-ffffffffffff"}],
                },
            },
        ],
    )
    codex_state.add_turn(enc_child, status="inProgress", started_at=1797120100)
    codex_state.hold_lock(enc_child)

    # 2. Plaintext v2 agent_message launch token (including quoted prior token & forked history before start_ordinal).
    pt_v2_child = "01a26cec-077c-7051-a082-000000000102"
    codex_state.add_thread(
        pt_v2_child,
        source=_spawn_source(ROOT, agent_path="/root/custom_name"),
        agent_path="/root/custom_name",
        rollout_records=[
            {
                "type": "session_meta",
                "payload": {
                    "id": pt_v2_child,
                    "parent_thread_id": ROOT,
                    "forked_from_id": ROOT,
                    "subagent_history_start_ordinal": 2,
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Parent prompt\n\nagroute-route: route-deadbeefcafe"}],
                },
            },
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1797120110}},
            {
                "type": "response_item",
                "payload": {
                    "type": "agent_message",
                    "author": "/root",
                    "recipient": "/root/custom_name",
                    "content": [
                        {
                            "type": "input_text",
                            "text": f"Reused brief:\n> agroute-route: route-aaaaaaaaaaaa\n\nagroute-route: {r_plaintext_v2}",
                        }
                    ],
                },
            },
        ],
    )
    codex_state.add_turn(pt_v2_child, status="inProgress", started_at=1797120110)
    codex_state.hold_lock(pt_v2_child)

    # 3. Plaintext v1 user message launch token.
    pt_v1_child = "01a26cec-077c-7051-a082-000000000103"
    codex_state.add_thread(
        pt_v1_child,
        source=_spawn_source(ROOT),
        rollout_records=[
            {"type": "session_meta", "payload": {"id": pt_v1_child}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1797120120}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /repo\n..."}],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"Run checks\n\nagroute-route: {r_plaintext_v1}"}],
                },
            },
        ],
    )
    codex_state.add_turn(pt_v1_child, status="inProgress", started_at=1797120120)
    codex_state.hold_lock(pt_v1_child)

    # 4. Unlinked live child (non-12hex suffix and decoy assistant token) -> route_id is None -> unrouted_agents.
    codex_state.add_thread(
        UNLINKED_LIVE,
        source=_spawn_source(ROOT, agent_path="/root/ad_hoc_helper_6290"),
        agent_path="/root/ad_hoc_helper_6290",
        model="gpt-5.4-mini",
        rollout_records=[
            {"type": "session_meta", "payload": {"id": UNLINKED_LIVE}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1797120130}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": f"agroute-route: {r_encrypted}"}],
                },
            },
        ],
    )
    codex_state.add_turn(UNLINKED_LIVE, status="inProgress", started_at=1797120130)
    codex_state.hold_lock(UNLINKED_LIVE)

    # 5. Contradictory plaintext tokens must link nothing even if agent_path has a suffix.
    ambig_child = "01a26cec-077c-7051-a082-000000000105"
    codex_state.add_thread(
        ambig_child,
        source=_spawn_source(ROOT, agent_path="/root/worker_112233445566"),
        agent_path="/root/worker_112233445566",
        rollout_records=[
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "started_at": 1797120140}},
            {
                "type": "response_item",
                "payload": {
                    "type": "user" if False else "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": f"agroute-route: {r_plaintext_v1}\nagroute-route: {r_plaintext_v2}",
                        }
                    ],
                },
            },
        ],
    )
    codex_state.add_turn(ambig_child, status="inProgress", started_at=1797120140)
    codex_state.hold_lock(ambig_child)

    snap = router.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    routes_by_id = {r["route_id"]: r for r in snap["routes"]}
    assert routes_by_id[r_encrypted]["agent_id"] == enc_child
    assert routes_by_id[r_encrypted]["run_state"] == "running"
    assert routes_by_id[r_encrypted]["run_evidence"] == "deterministic"
    assert routes_by_id[r_plaintext_v2]["agent_id"] == pt_v2_child
    assert routes_by_id[r_plaintext_v1]["agent_id"] == pt_v1_child

    assert snap["running_verified_count"] == 5
    unrouted_ids = {a["agent_id"]: a for a in snap["unrouted_agents"]}
    assert set(unrouted_ids) == {UNLINKED_LIVE, ambig_child}
    assert unrouted_ids[UNLINKED_LIVE]["model"] == "gpt-5.4-mini"
    assert unrouted_ids[UNLINKED_LIVE]["owner_session_id"] == ROOT


def test_rollout_fallback_without_thread_history_and_highest_numeric_db_selection(tmp_path):
    state_dir = tmp_path / "codex-no-history"
    # Create lower state_2.sqlite (empty) and higher numeric state_10.sqlite (active data).
    lower = CodexState(state_dir, state_num=2, with_history=False)
    lower.close()
    higher = CodexState(state_dir, state_num=10, with_history=False)
    try:
        higher.add_thread(
            LIVE,
            source=_spawn_source(ROOT, agent_path="/root/worker_abcdef012345"),
            agent_path="/root/worker_abcdef012345",
            rollout_records=[
                {"timestamp": "2026-12-13T02:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"timestamp": "2026-12-13T02:01:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
                {"timestamp": "2026-12-13T02:05:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
            ],
        )
        higher.hold_lock(LIVE)

        higher.add_thread(
            COMPLETED_LOCKED,
            source=_spawn_source(ROOT),
            rollout_records=[
                {"timestamp": "2026-12-13T02:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"timestamp": "2026-12-13T02:03:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        higher.hold_lock(COMPLETED_LOCKED)

        higher.add_thread(
            ORPHAN_NO_LOCK,
            source=_spawn_source(ROOT),
            rollout_records=[
                {"timestamp": "2026-12-13T02:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
            ],
        )

        tracker = get_adapter("codex").native_agent_tracker(state_dir=state_dir)
        events = _by_agent(tracker.scan([ROOT]))
        assert (events[LIVE]["event"], events[LIVE]["at"], events[LIVE]["route_id"]) == (
            "started",
            "2026-12-13T02:05:00Z",
            "route-abcdef012345",
        )
        assert (events[COMPLETED_LOCKED]["event"], events[COMPLETED_LOCKED]["reason"], events[COMPLETED_LOCKED]["at"]) == (
            "ended",
            "completed",
            "2026-12-13T02:03:00Z",
        )
        assert (events[ORPHAN_NO_LOCK]["event"], events[ORPHAN_NO_LOCK]["reason"]) == ("ended", "owner_gone")
    finally:
        higher.close()


def test_nested_grandchild_tracking_and_agent_path_isolation(codex_state: CodexState):
    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path="/root/parent_worker_111122223333", depth=1),
        agent_path="/root/parent_worker_111122223333",
    )
    codex_state.add_turn(LIVE, status="inProgress", started_at=1797120010)
    codex_state.hold_lock(LIVE)

    # Grandchild spawned by LIVE without its own route suffix must NOT inherit LIVE's route_id.
    codex_state.add_thread(
        GRANDCHILD,
        source=_spawn_source(LIVE, agent_path="/root/parent_worker_111122223333/sub_helper", depth=2),
        agent_path="/root/parent_worker_111122223333/sub_helper",
        model="gpt-5.4-mini",
    )
    codex_state.add_turn(GRANDCHILD, status="inProgress", started_at=1797120025)
    codex_state.hold_lock(GRANDCHILD)

    tracker = get_adapter("codex").native_agent_tracker()
    # Scanning only ROOT must discover both LIVE and nested GRANDCHILD, without duplicates if LIVE is also passed.
    events_from_root = _by_agent(tracker.scan([ROOT]))
    assert events_from_root[LIVE]["owner_session_id"] == ROOT
    assert events_from_root[LIVE]["route_id"] == "route-111122223333"
    assert events_from_root[GRANDCHILD]["owner_session_id"] == LIVE
    assert events_from_root[GRANDCHILD]["route_id"] is None
    assert events_from_root[GRANDCHILD]["event"] == "started"

    events_both = _by_agent(tracker.scan([ROOT, LIVE]))
    assert set(events_both) == {LIVE, GRANDCHILD}

    # Explicit `route-<12hex>` in leaf agent_path also links, while cycles and depth > 32 stop cleanly.
    explicit_child = "01a26cec-077c-7051-a082-000000000201"
    codex_state.add_thread(
        explicit_child,
        source=_spawn_source(LIVE, agent_path="/root/parent_worker_111122223333/route-444455556666", depth=2),
        agent_path="/root/parent_worker_111122223333/route-444455556666",
    )
    codex_state.add_turn(explicit_child, status="completed", started_at=1797120030, completed_at=1797120040)

    # Corrupt 2-node cycle in SQLite must never loop or emit the scanned owner as its own descendant.
    codex_state.add_thread("cycle-a", source=_spawn_source("cycle-b"))
    codex_state.add_turn("cycle-a", status="completed", started_at=1797120030, completed_at=1797120040)
    codex_state.add_thread("cycle-b", source=_spawn_source("cycle-a"))
    codex_state.add_turn("cycle-b", status="completed", started_at=1797120030, completed_at=1797120040)
    assert set(_by_agent(tracker.scan(["cycle-a"]))) == {"cycle-b"}

    # Chain exceeding bounded depth (32) stops at depth 32 without failing.
    parent = GRANDCHILD
    for depth in range(3, 38):
        cid = f"deep-node-{depth}"
        codex_state.add_thread(cid, source=_spawn_source(parent, depth=depth))
        codex_state.add_turn(cid, status="completed", started_at=1797120030, completed_at=1797120040)
        parent = cid
    deep_events = _by_agent(tracker.scan([ROOT]))
    assert deep_events[explicit_child]["route_id"] == "route-444455556666"
    assert "deep-node-32" in deep_events
    assert "deep-node-33" not in deep_events


def test_unreadable_proc_locks_symlinks_btrfs_inode_fallback_and_bad_schema(
    codex_state: CodexState, tmp_path, monkeypatch
):
    from agroute.native_codex import CodexNativeTracker, default_state_dir

    # 0. Four-tier state directory resolution: explicit arg > $AGROUTE_CODEX_STATE_DIR > $CODEX_HOME > ~/.codex.
    explicit_dir = tmp_path / "explicit-codex"
    assert CodexNativeTracker(explicit_dir).state_dir == explicit_dir
    assert default_state_dir() == codex_state.root
    monkeypatch.delenv("AGROUTE_CODEX_STATE_DIR", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "env-codex-home"))
    assert default_state_dir() == tmp_path / "env-codex-home"
    monkeypatch.delenv("CODEX_HOME", raising=False)
    fake_home = tmp_path / "fake-user-home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    assert default_state_dir() == fake_home / ".codex"
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(codex_state.root))

    codex_state.add_thread(LIVE, source=_spawn_source(ROOT))
    codex_state.add_turn(LIVE, status="inProgress", started_at=1797120010)
    lock_file = codex_state.hold_lock(LIVE)

    codex_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT))
    codex_state.add_turn(COMPLETED_LOCKED, status="completed", started_at=1797120010, completed_at=1797120020)

    codex_state.add_thread("unknown-turn-status", source=_spawn_source(ROOT))
    codex_state.add_turn("unknown-turn-status", status="brandNewFutureStatus", started_at=1797120010)

    # Malformed UTF-8 / flag rows in SQLite must not poison healthy siblings, and symlinked or
    # out-of-tree rollout paths must never be read during rollout fallback.
    outside = tmp_path / "outside-rollout.jsonl"
    outside.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "outside-rp"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "x1"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "x1"}})
        + "\n",
        encoding="utf-8",
    )
    codex_state.add_thread("outside-rp", source=_spawn_source(ROOT), rollout_path=outside)
    sym_rp = codex_state.sessions / "symlink-rollout.jsonl"
    os.symlink(outside, sym_rp)
    codex_state.add_thread("symlink-rp", source=_spawn_source(ROOT), rollout_path=sym_rp)
    with sqlite3.connect(codex_state.state_db) as con:
        con.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, archived) "
            "VALUES (?, ?, 100, 200, ?, 'gpt-5.4', 'not-a-bool')",
            ("bad-flag-child", str(outside), _spawn_source(ROOT)),
        )
        con.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, archived) "
            "VALUES (?, ?, 100, 200, ?, 'gpt-5.4', 0)",
            (b"\xff\xfe", str(outside), _spawn_source(ROOT)),
        )

    # 1. Missing /proc/locks -> open inProgress yields unknown (no event), while completed still emits.
    empty_proc = tmp_path / "empty-proc"
    empty_proc.mkdir()
    tracker = get_adapter("codex").native_agent_tracker(state_dir=codex_state.root, proc_root=empty_proc)
    events = _by_agent(tracker.scan([ROOT]))
    assert LIVE not in events
    assert "unknown-turn-status" not in events
    assert "outside-rp" not in events
    assert "symlink-rp" not in events
    assert "bad-flag-child" not in events
    assert events[COMPLETED_LOCKED]["reason"] == "completed"

    # 2. Btrfs bare-inode fallback in /proc/locks (different major:minor device, matching bare inode).
    btrfs_proc = tmp_path / "btrfs-proc"
    btrfs_proc.mkdir()
    st = lock_file.stat()
    fake_major = (os.major(st.st_dev) + 1) & 0xFF
    fake_minor = (os.minor(st.st_dev) + 7) & 0xFF
    (btrfs_proc / "locks").write_text(
        f"1: FLOCK  ADVISORY  WRITE 12345 {fake_major:02x}:{fake_minor:02x}:{st.st_ino} 0 EOF\n",
        encoding="utf-8",
    )
    btrfs_tracker = get_adapter("codex").native_agent_tracker(state_dir=codex_state.root, proc_root=btrfs_proc)
    assert _by_agent(btrfs_tracker.scan([ROOT]))[LIVE]["event"] == "started"

    # 3. Malformed owner IDs, missing state dir, symlinked DB, and unrecognized DB schema yield [].
    assert tracker.scan(["../../etc/passwd", "", "bad/id"]) == []
    assert get_adapter("codex").native_agent_tracker(state_dir=tmp_path / "nonexistent").scan([ROOT]) == []

    sym_dir = tmp_path / "sym-codex"
    sym_dir.mkdir()
    os.symlink(codex_state.state_db, sym_dir / "state_5.sqlite")
    assert get_adapter("codex").native_agent_tracker(state_dir=sym_dir).scan([ROOT]) == []

    # Symlinked thread_history_*.sqlite and symlinked writer lock are refused cleanly.
    sym_hist_dir = tmp_path / "sym-hist-codex"
    sym_hist_state = CodexState(sym_hist_dir, with_history=False)
    try:
        sym_hist_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT))
        os.symlink(codex_state.history_db, sym_hist_dir / "thread_history_1.sqlite")
        assert get_adapter("codex").native_agent_tracker(state_dir=sym_hist_dir).scan([ROOT]) == []
    finally:
        sym_hist_state.close()

    sym_lock_dir = tmp_path / "sym-lock-codex"
    sym_lock_state = CodexState(sym_lock_dir)
    try:
        sym_lock_state.add_thread(LIVE, source=_spawn_source(ROOT))
        sym_lock_state.add_turn(LIVE, status="inProgress", started_at=1797120010)
        os.symlink(lock_file, sym_lock_state.locks_dir / f"{LIVE}.lock")
        assert get_adapter("codex").native_agent_tracker(state_dir=sym_lock_dir).scan([ROOT]) == []
    finally:
        sym_lock_state.close()

    # Read-only SQLite files inside a read-only state directory still scan cleanly via ?mode=ro,
    # and highest numeric thread_history_<N>.sqlite + rowid tie-breaking select the latest turn.
    ro_dir = tmp_path / "readonly-codex"
    ro_state = CodexState(ro_dir, history_num=2)
    try:
        ro_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT))
        ro_state.add_turn(COMPLETED_LOCKED, ordinal=1, status="inProgress", started_at=1797120010)
        hist_10 = ro_dir / "thread_history_10.sqlite"
        with sqlite3.connect(hist_10) as con:
            con.executescript(HISTORY_SCHEMA)
            con.execute(
                "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
                "VALUES (?, 't1', 1, 'inProgress', 1797120010, NULL)",
                (COMPLETED_LOCKED,),
            )
            con.execute(
                "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
                "VALUES (?, 't1', 1, 'completed', 1797120010, 1797120055)",
                (COMPLETED_LOCKED,),
            )
        for p in (ro_state.state_db, ro_state.history_db, hist_10):
            assert p is not None
            p.chmod(0o444)
        ro_dir.chmod(0o555)
        ro_events = _by_agent(get_adapter("codex").native_agent_tracker(state_dir=ro_dir).scan([ROOT]))
        assert (ro_events[COMPLETED_LOCKED]["event"], ro_events[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
    finally:
        ro_dir.chmod(0o755)
        ro_state.close()

    bad_dir = tmp_path / "bad-schema"
    bad_dir.mkdir()
    with sqlite3.connect(bad_dir / "state_1.sqlite") as con:
        con.execute("CREATE TABLE threads (id TEXT, source TEXT)")
    assert get_adapter("codex").native_agent_tracker(state_dir=bad_dir).scan([ROOT]) == []


def test_message_log_reads_codex_child_rollout_by_agent_id(codex_state: CodexState, tmp_path):
    _, router = _seed_repo(tmp_path)
    plan = router.plan(
        "codex",
        {"decision_id": "9" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="inspect child messages",
        session_id=ROOT,
        now="2026-12-13T00:00:00Z",
    )
    rid = plan["route_id"]
    task_name = plan["invocation"]["parameters"]["task_name"]

    # Seed parent rollout with decoy text to prove read_agent_messages never substitutes parent transcript.
    codex_state.add_thread(
        ROOT,
        source="cli",
        rollout_records=[
            {
                "timestamp": "2026-12-13T00:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "COORDINATOR_ONLY_TEXT"}],
                },
            }
        ],
    )
    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path=f"/root/{task_name}"),
        agent_path=f"/root/{task_name}",
        rollout_records=[
            {"timestamp": "2026-12-13T00:01:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
            {
                "timestamp": "2026-12-13T00:01:02Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Child worker assignment"}],
                },
            },
            {
                "timestamp": "2026-12-13T00:01:15Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Child worker findings ready."}],
                },
            },
        ],
    )
    codex_state.add_turn(LIVE, status="inProgress", started_at=1797120060)
    codex_state.hold_lock(LIVE)

    # Also seed an unlinked live child to verify unrouted_agents message log reading.
    codex_state.add_thread(
        UNLINKED_LIVE,
        source=_spawn_source(ROOT, agent_path="/root/unlinked_worker"),
        rollout_records=[
            {"timestamp": "2026-12-13T00:02:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "u1"}},
            {
                "timestamp": "2026-12-13T00:02:05Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "Unlinked worker progress"},
            },
        ],
    )
    codex_state.add_turn(UNLINKED_LIVE, status="inProgress", started_at=1797120120)
    codex_state.hold_lock(UNLINKED_LIVE)

    shown_running = router.show_route(rid, all_repos=False)
    assert shown_running["agent_id"] == LIVE
    msg_running = read_agent_messages(shown_running)
    assert "USER\nChild worker assignment" in msg_running
    assert "ASSISTANT\nChild worker findings ready." in msg_running
    assert "COORDINATOR_ONLY_TEXT" not in msg_running

    # After child completes, route still retains agent_id and its transcript remains readable.
    codex_state.add_turn(LIVE, turn_id="t1", ordinal=2, status="completed", started_at=1797120060, completed_at=1797120090)
    shown_done = router.show_route(rid, all_repos=False)
    assert shown_done["run_state"] == "ended"
    assert shown_done["agent_id"] == LIVE
    assert "ASSISTANT\nChild worker findings ready." in read_agent_messages(shown_done)

    snap = router.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    unrouted = [a for a in snap["unrouted_agents"] if a["agent_id"] == UNLINKED_LIVE]
    assert len(unrouted) == 1
    assert "ASSISTANT\nUnlinked worker progress" in read_agent_messages(unrouted[0])
    assert read_agent_messages({"host": "codex", "agent_id": "01a26cec-077c-7051-a082-999999999999"}) == MISSING


def test_same_second_resumed_turn_outranks_persisted_ended(codex_state: CodexState, tmp_path):
    _, router = _seed_repo(tmp_path)
    plan = router.plan(
        "codex",
        {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="same-second multi-turn worker",
        session_id=ROOT,
        now="2026-12-13T00:00:00Z",
    )
    rid = plan["route_id"]
    task_name = plan["invocation"]["parameters"]["task_name"]

    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path=f"/root/{task_name}"),
        agent_path=f"/root/{task_name}",
        model="gpt-5.4",
        created_at=1797120060,
        updated_at=1797120060,
    )
    codex_state.add_turn(
        LIVE,
        turn_id="t1",
        ordinal=1,
        status="completed",
        started_at=1797120060,
        completed_at=1797120060,
    )
    codex_state.hold_lock(LIVE)

    tracker = get_adapter("codex").native_agent_tracker()
    first = _by_agent(tracker.scan([ROOT]))[LIVE]
    assert (first["event"], first["reason"], first["at"]) == ("ended", "completed", format_epoch(1797120060))
    append_route_records(router.config.state_root, [first])

    # Turn 2 starts in the exact same integer second (1797120060), including after a persisted
    # sub-second ended record from an earlier rollout snapshot in that same second.
    append_route_records(
        router.config.state_root,
        [dict(first, at="2026-12-13T00:01:00.750000Z")],
    )
    codex_state.add_turn(
        LIVE,
        turn_id="t2",
        ordinal=2,
        status="inProgress",
        started_at=1797120060,
        completed_at=None,
    )

    from agroute.validation import parse_timestamp

    second = _by_agent(tracker.scan([ROOT]))[LIVE]
    assert (second["event"], second["reason"], second["source"]) == ("started", None, "state:codex-threads")
    assert parse_timestamp(second["at"]) > parse_timestamp(first["at"])

    snap = router.list_routes(all_repos=False, now="2026-12-13T00:02:00Z")
    assert snap["running_verified_count"] == 1
    shown = router.show_route(rid, all_repos=False)
    assert shown["run_state"] == "running"
    assert shown["run_evidence"] == "deterministic"
    assert shown["agent_id"] == LIVE

    # Also verify rollout-fallback same-second wakeup when child has no row in thread_turns.
    codex_state.add_thread(
        ROLLOUT_FALLBACK_CHILD,
        source=_spawn_source(ROOT),
        rollout_records=[
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "r1", "started_at": 1797120060}},
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "r1", "started_at": 1797120060, "completed_at": 1797120060},
            },
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "r2", "started_at": 1797120060}},
        ],
    )
    codex_state.hold_lock(ROLLOUT_FALLBACK_CHILD)
    rollout_resumed = _by_agent(tracker.scan([ROOT]))[ROLLOUT_FALLBACK_CHILD]
    assert rollout_resumed["event"] == "started"
    assert parse_timestamp(rollout_resumed["at"]) > parse_timestamp(format_epoch(1797120060))


def test_unlinked_codex_child_discovered_with_zero_plans_and_after_all_routes_closed(
    codex_state: CodexState, tmp_path
):
    repo, router = _seed_repo(tmp_path)
    other_repo = tmp_path / "unrelated-repo"
    other_repo.mkdir()

    # 1. Zero route plans in `repo`: ROOT runs in `repo / "subdir"`, while OTHER_ROOT runs in `other_repo`.
    codex_state.add_thread(ROOT, source="cli", cwd=repo / "subdir")
    codex_state.add_thread(
        UNLINKED_LIVE,
        source=_spawn_source(ROOT, agent_path="/root/zero_plan_worker"),
        agent_path="/root/zero_plan_worker",
        model="gpt-5.4-mini",
        cwd=repo / "subdir",
    )
    codex_state.add_turn(UNLINKED_LIVE, status="inProgress", started_at=1797120020)
    codex_state.hold_lock(UNLINKED_LIVE)

    codex_state.add_thread(OTHER_ROOT, source="cli", cwd=other_repo)
    codex_state.add_thread(
        "other-repo-child",
        source=_spawn_source(OTHER_ROOT, agent_path="/root/other_worker"),
        cwd=other_repo,
    )
    codex_state.add_turn("other-repo-child", status="inProgress", started_at=1797120020)
    codex_state.hold_lock("other-repo-child")

    zero_plan_snap = router.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    assert zero_plan_snap["routes"] == []
    assert zero_plan_snap["running_verified_count"] == 1
    assert [a["agent_id"] for a in zero_plan_snap["unrouted_agents"]] == [UNLINKED_LIVE]

    # 2. Only closed routes in `repo` (even when the session row has empty `cwd`):
    # closing the session's last route must not drop its still-running unlinked Codex child.
    closed_owner = "01a261aa-ec4a-7082-a793-000000000099"
    closed_unlinked = "01a26cec-077c-7051-a082-00000000009a"
    codex_state.release_lock(UNLINKED_LIVE)
    codex_state.add_thread(closed_owner, source="cli", cwd="")
    codex_state.add_thread(
        closed_unlinked,
        source=_spawn_source(closed_owner, agent_path="/root/post_close_helper"),
        cwd="",
    )
    codex_state.add_turn(closed_unlinked, status="inProgress", started_at=1797120030)
    codex_state.hold_lock(closed_unlinked)

    rid = router.plan(
        "codex",
        {"decision_id": "b" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="closed route",
        session_id=closed_owner,
        now="2026-12-13T00:00:10Z",
    )["route_id"]
    router.close_route(rid, status="done", now="2026-12-13T00:00:40Z")

    after_close_snap = router.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    assert after_close_snap["routed_count"] == 0
    assert after_close_snap["running_verified_count"] == 1
    assert [a["agent_id"] for a in after_close_snap["unrouted_agents"]] == [closed_unlinked]


def test_terminal_turn_without_completed_at_prefers_updated_at_over_started_at(
    codex_state: CodexState, tmp_path
):
    _, router = _seed_repo(tmp_path)
    cases = [
        (COMPLETED_LOCKED, "completed", "completed", "c"),
        (INTERRUPTED, "interrupted", "killed", "d"),
        (FAILED, "failed", "failed", "e"),
    ]
    route_ids: dict[str, str] = {}
    for child_id, turn_status, _, digit in cases:
        plan = router.plan(
            "codex",
            {"decision_id": digit * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt=f"terminal-{turn_status}",
            role=f"worker {digit}",
            session_id=ROOT,
            now="2026-12-13T00:00:05Z",
        )
        rid = plan["route_id"]
        route_ids[child_id] = rid
        task_name = plan["invocation"]["parameters"]["task_name"]
        codex_state.add_thread(
            child_id,
            source=_spawn_source(ROOT, agent_path=f"/root/{task_name}"),
            agent_path=f"/root/{task_name}",
            created_at=1797120005,
            updated_at=1797120085,
        )
        codex_state.add_turn(
            child_id,
            status=turn_status,
            started_at=1797120010,
            completed_at=None,
        )
        # Persist a started record after started_at (1797120010) but before updated_at (1797120085).
        append_route_records(
            router.config.state_root,
            [
                {
                    "format": "agroute-agent-event-v1",
                    "host": "codex",
                    "agent_id": child_id,
                    "owner_session_id": ROOT,
                    "event": "started",
                    "reason": None,
                    "source": "state:codex-threads",
                    "at": format_epoch(1797120050),
                    "route_id": rid,
                    "model": "gpt-5.4",
                }
            ],
        )

    tracker = get_adapter("codex").native_agent_tracker()
    events = _by_agent(tracker.scan([ROOT]))
    for child_id, _, expected_reason, _ in cases:
        ev = events[child_id]
        assert (ev["event"], ev["reason"], ev["at"]) == ("ended", expected_reason, format_epoch(1797120085))
        assert router.show_route(route_ids[child_id], all_repos=False)["run_state"] == "ended"

    assert router.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")["running_verified_count"] == 0


def test_oversized_rollout_and_huge_single_line_read_is_strictly_byte_bounded(tmp_path, monkeypatch):
    state_dir = tmp_path / "codex-oversized"
    state = CodexState(state_dir, with_history=False)
    try:
        huge_rp = state.rollout_file(COMPLETED_LOCKED)
        huge_rp.parent.mkdir(parents=True, exist_ok=True)
        # Build a > 6 MiB rollout containing a single 5.5 MiB line without intermediate newlines,
        # preceded by a plaintext route token in the launch head and followed by task_complete at the tail.
        with huge_rp.open("wb") as out:
            out.write(
                (
                    json.dumps({"type": "session_meta", "payload": {"id": COMPLETED_LOCKED}})
                    + "\n"
                    + json.dumps(
                        {
                            "timestamp": "2026-12-13T03:00:00Z",
                            "type": "event_msg",
                            "payload": {"type": "task_started", "turn_id": "t1"},
                        }
                    )
                    + "\n"
                    + json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "Brief\n\nagroute-route: route-abcdef012345"}],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
            out.write(b'{"type":"response_item","payload":{"blob":"')
            out.write(b"x" * (5500 * 1024))
            out.write(b'"}}\n')
            for idx in range(2000):
                out.write(
                    (
                        json.dumps({"type": "response_item", "payload": {"idx": idx, "pad": "p" * 400}}) + "\n"
                    ).encode("utf-8")
                )
            out.write(
                (
                    json.dumps(
                        {
                            "timestamp": "2026-12-13T03:05:00Z",
                            "type": "event_msg",
                            "payload": {"type": "task_complete", "turn_id": "t1"},
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )

        file_size = huge_rp.stat().st_size
        assert file_size > 6 * 1024 * 1024
        state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), rollout_path=huge_rp)
        state.hold_lock(COMPLETED_LOCKED)

        read_stats = {"total_bytes": 0, "max_chunk": 0}
        real_open = Path.open

        class CountingHandle:
            def __init__(self, inner):
                self._inner = inner

            def read(self, size: int = -1):
                data = self._inner.read(size)
                read_stats["total_bytes"] += len(data)
                read_stats["max_chunk"] = max(read_stats["max_chunk"], len(data))
                return data

            def readline(self, size: int = -1):
                data = self._inner.readline(size)
                read_stats["total_bytes"] += len(data)
                read_stats["max_chunk"] = max(read_stats["max_chunk"], len(data))
                return data

            def __iter__(self):
                return self

            def __next__(self):
                line = self.readline()
                if not line:
                    raise StopIteration
                return line

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

        def tracked_open(self_path: Path, *args, **kwargs):
            handle = real_open(self_path, *args, **kwargs)
            if self_path == huge_rp:
                return CountingHandle(handle)
            return handle

        monkeypatch.setattr(Path, "open", tracked_open)
        tracker = get_adapter("codex").native_agent_tracker(state_dir=state_dir)
        ev = _by_agent(tracker.scan([ROOT]))[COMPLETED_LOCKED]
        assert (ev["event"], ev["reason"], ev["at"], ev["route_id"]) == (
            "ended",
            "completed",
            "2026-12-13T03:05:00Z",
            "route-abcdef012345",
        )
        assert read_stats["max_chunk"] <= 262_145
        assert read_stats["total_bytes"] <= 3 * 1024 * 1024

        # If an oversized rollout's final 1 MiB tail contains no lifecycle event_msg across a
        # skipped middle gap, the tracker yields unknown (no event) instead of guessing from stale head state.
        gap_rp = state.rollout_file(ORPHAN_NO_LOCK)
        with gap_rp.open("wb") as out:
            out.write(
                (
                    json.dumps({"type": "session_meta", "payload": {"id": ORPHAN_NO_LOCK}})
                    + "\n"
                    + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "g1"}})
                    + "\n"
                    + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "g1"}})
                    + "\n"
                ).encode("utf-8")
            )
            for idx in range(5000):
                out.write((json.dumps({"type": "response_item", "payload": {"pad": "z" * 450}}) + "\n").encode("utf-8"))
        state.add_thread(ORPHAN_NO_LOCK, source=_spawn_source(ROOT), rollout_path=gap_rp)
        assert ORPHAN_NO_LOCK not in _by_agent(tracker.scan([ROOT]))
    finally:
        state.close()


def _snapshot_tree_state(root: Path, *, allow_sidecars: bool = False) -> dict[str, tuple[int, int, int, str]]:
    snap: dict[str, tuple[int, int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if not allow_sidecars:
            assert not any(rel.endswith(suffix) for suffix in ("-wal", "-shm", "-journal")), (
                f"unexpected SQLite sidecar created: {rel}"
            )
        st = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "dir"
        snap[rel] = (st.st_mode, st.st_size, st.st_mtime_ns, digest)
    return snap


@pytest.mark.asyncio
async def test_tui_active_agents_and_strict_no_write_runtime_contract(codex_state: CodexState, tmp_path):
    pytest.importorskip("textual")
    from agroute.tui import build_app
    from textual.widgets import DataTable, Input, Static

    repo, router = _seed_repo(tmp_path)
    plan = router.plan(
        "codex",
        {"decision_id": "f" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="routed tui worker",
        session_id=ROOT,
        now="2026-12-13T00:00:00Z",
    )
    rid = plan["route_id"]
    task_name = plan["invocation"]["parameters"]["task_name"]

    codex_state.add_thread(ROOT, source="cli", cwd=repo)
    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path=f"/root/{task_name}"),
        agent_path=f"/root/{task_name}",
        cwd=repo,
        rollout_records=[
            {"timestamp": "2026-12-13T00:01:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
            {
                "timestamp": "2026-12-13T00:01:05Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ROUTED_TUI_LOG_BODY"}],
                },
            },
        ],
    )
    codex_state.add_turn(LIVE, status="inProgress", started_at=1797120060)
    codex_state.hold_lock(LIVE)

    codex_state.add_thread(
        UNLINKED_LIVE,
        source=_spawn_source(ROOT, agent_path="/root/tui_unlinked_helper"),
        agent_path="/root/tui_unlinked_helper",
        model="gpt-5.4-mini",
        cwd=repo,
        rollout_records=[
            {"timestamp": "2026-12-13T00:02:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "u1"}},
            {
                "timestamp": "2026-12-13T00:02:05Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "UNLINKED_TUI_LOG_BODY"},
            },
        ],
    )
    codex_state.add_turn(UNLINKED_LIVE, status="inProgress", started_at=1797120120)
    codex_state.hold_lock(UNLINKED_LIVE)

    codex_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), cwd=repo)
    codex_state.add_turn(COMPLETED_LOCKED, status="completed", started_at=1797120010, completed_at=1797120040)
    codex_state.hold_lock(COMPLETED_LOCKED)

    before_writable = _snapshot_tree_state(codex_state.root)

    app = build_app(
        lambda: router.list_routes(all_repos=False, now="2026-12-13T01:00:00Z"),
        refresh_interval=60,
        probe_factory=None,
    )
    async with app.run_test(size=(120, 30)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        await pilot.press("s")
        await pilot.pause()
        app.screen.query_one("#filter-query", Input).value = "Working"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 1
        row_keys = [str(r.key.value) for r in table.ordered_rows]
        assert row_keys == [rid]

        # Open bound message log modal via `g` on the selected live Codex worker.
        await pilot.press("g")
        await settle(app, pilot)
        first_modal = str(app.screen.query_one("#show-body", Static).render())
        await pilot.press("escape")
        await pilot.pause()
        assert "ROUTED_TUI_LOG_BODY" in first_modal

        # Outside agents appear under Started outside agr.
        await pilot.press("s")
        await pilot.pause()
        app.screen.query_one("#filter-query", Input).value = "Started outside agr"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 1
        assert any(UNLINKED_LIVE in str(r.key.value) for r in table.ordered_rows)
        await pilot.press("g")
        await settle(app, pilot)
        second_modal = str(app.screen.query_one("#show-body", Static).render())
        await pilot.press("escape")
        await pilot.pause()
        assert "UNLINKED_TUI_LOG_BODY" in second_modal

        # Close the route and complete LIVE: with zero open plans left, UNLINKED_LIVE still shows under Started outside agr.
        router.close_route(rid, status="done", now="2026-12-13T00:10:00Z")
        codex_state.add_turn(LIVE, turn_id="t1", ordinal=2, status="completed", started_at=1797120060, completed_at=1797120600)
        before_writable = _snapshot_tree_state(codex_state.root)
        app.action_refresh()
        await settle(app, pilot)
        assert table.row_count == 1
        await pilot.press("g")
        await settle(app, pilot)
        assert "UNLINKED_TUI_LOG_BODY" in str(app.screen.query_one("#show-body", Static).render())
        await pilot.press("escape")
        await pilot.pause()

    # Verify strict no-write contract on writable directory (zero file, mtime, size, or byte changes; zero WAL/SHM).
    assert _snapshot_tree_state(codex_state.root) == before_writable

    # Also verify strict no-write contract when the entire Codex state tree is read-only.
    for path in sorted(codex_state.root.rglob("*"), reverse=True):
        if not path.is_symlink():
            path.chmod(0o555 if path.is_dir() else 0o444)
    codex_state.root.chmod(0o555)
    before_ro = _snapshot_tree_state(codex_state.root)
    ro_snap = router.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    assert [a["agent_id"] for a in ro_snap["unrouted_agents"]] == [UNLINKED_LIVE]
    assert _snapshot_tree_state(codex_state.root) == before_ro


def test_fixture_teardown_removes_created_codex_runtime_trees(tmp_path):
    transient_root = tmp_path / "transient-codex-tree"
    transient = CodexState(transient_root)
    transient.add_thread(LIVE, source=_spawn_source(ROOT))
    transient.add_turn(LIVE, status="inProgress", started_at=1797120010)
    transient.hold_lock(LIVE)
    assert transient_root.is_dir()
    transient.close()
    assert not transient_root.exists()


def _snapshot_non_shm_state(root: Path) -> dict[str, tuple[int, int, int, str]]:
    return {
        rel: entry
        for rel, entry in _snapshot_tree_state(root, allow_sidecars=True).items()
        if not rel.endswith("-shm")
    }


def test_wal_mode_clean_and_live_uncheckpointed_databases_preserve_zero_write_contract(
    tmp_path, monkeypatch
):
    wal_dir = tmp_path / "codex-wal-runtime"
    wal_state = CodexState(wal_dir)
    state_writer = None
    hist_writer = None
    try:
        for db_file in (wal_state.state_db, wal_state.history_db):
            assert db_file is not None
            con = sqlite3.connect(db_file)
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            con.commit()
            con.close()

        wal_state.add_thread(LIVE, source=_spawn_source(ROOT))
        wal_state.add_turn(LIVE, status="inProgress", started_at=1797120010)
        wal_state.hold_lock(LIVE)

        copy_calls: list[tuple[str, str]] = []
        real_copyfile = native_codex.copy_db_file

        def spy_copyfile(src, dst, *args, **kwargs):
            copy_calls.append((str(src), str(dst)))
            return real_copyfile(src, dst, *args, **kwargs)

        monkeypatch.setattr(native_codex, "copy_db_file", spy_copyfile)
        monkeypatch.setattr(shutil, "copyfile", spy_copyfile)

        # 1. Cleanly closed WAL-mode databases have no -wal/-shm sidecars; scanning must NOT create them
        # in either a writable or a 0o555 read-only directory.
        before_clean = _snapshot_tree_state(wal_dir, allow_sidecars=False)
        tracker = get_adapter("codex").native_agent_tracker(state_dir=wal_dir)
        clean_events = _by_agent(tracker.scan([ROOT]))
        assert clean_events[LIVE]["event"] == "started"
        assert _snapshot_tree_state(wal_dir, allow_sidecars=False) == before_clean
        assert copy_calls == []

        wal_dir.chmod(0o555)
        try:
            ro_clean_events = _by_agent(tracker.scan([ROOT]))
            assert ro_clean_events[LIVE]["event"] == "started"
            assert _snapshot_tree_state(wal_dir, allow_sidecars=False) == before_clean
            assert copy_calls == []
        finally:
            wal_dir.chmod(0o755)

        # 2. Live uncheckpointed WAL writers (existing -wal + -shm): committed rows sitting only in -wal
        # must be read directly in place with ZERO temp-dir file copies, leaving directory entries and all
        # non-SHM files (main DBs, -wal files, rollouts, locks) 100% byte-for-byte, size, and mtime identical
        # and -shm file sizes unchanged.
        rp = wal_state.write_rollout(COMPLETED_LOCKED, [])
        state_writer = sqlite3.connect(wal_state.state_db)
        state_writer.execute("PRAGMA wal_autocheckpoint=0")
        state_writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120090, ?, 'gpt-5.4', 'high', 0, '')",
            (COMPLETED_LOCKED, str(rp), _spawn_source(ROOT)),
        )
        state_writer.commit()

        assert wal_state.history_db is not None
        hist_writer = sqlite3.connect(wal_state.history_db)
        hist_writer.execute("PRAGMA wal_autocheckpoint=0")
        hist_writer.execute(
            "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
            "VALUES (?, 't-wal', 1, 'completed', 1797120020, 1797120088)",
            (COMPLETED_LOCKED,),
        )
        hist_writer.commit()
        assert (wal_dir / "state_5.sqlite-wal").stat().st_size > 0
        assert (wal_dir / "state_5.sqlite-shm").is_file()
        assert (wal_dir / "thread_history_1.sqlite-wal").stat().st_size > 0
        assert (wal_dir / "thread_history_1.sqlite-shm").is_file()

        before_live_all = _snapshot_tree_state(wal_dir, allow_sidecars=True)
        before_live_non_shm = _snapshot_non_shm_state(wal_dir)
        live_events = _by_agent(tracker.scan([ROOT]))
        assert copy_calls == []
        assert live_events[LIVE]["event"] == "started"
        assert (live_events[COMPLETED_LOCKED]["event"], live_events[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
        after_live_all = _snapshot_tree_state(wal_dir, allow_sidecars=True)
        assert set(after_live_all) == set(before_live_all)
        assert _snapshot_non_shm_state(wal_dir) == before_live_non_shm
        for shm_rel in ("state_5.sqlite-shm", "thread_history_1.sqlite-shm"):
            assert after_live_all[shm_rel][:2] == before_live_all[shm_rel][:2]

        # 3. Read-only live WAL (all files 0o444 inside a 0o555 directory while writers remain open):
        # scanning still reads live uncheckpointed WAL rows with ZERO bytes modified even in -shm.
        for path in sorted(wal_dir.rglob("*"), reverse=True):
            if not path.is_symlink():
                path.chmod(0o555 if path.is_dir() else 0o444)
        wal_dir.chmod(0o555)
        try:
            before_ro_live = _snapshot_tree_state(wal_dir, allow_sidecars=True)
            ro_live_events = _by_agent(tracker.scan([ROOT]))
            assert copy_calls == []
            assert ro_live_events[LIVE]["event"] == "started"
            assert (
                ro_live_events[COMPLETED_LOCKED]["event"],
                ro_live_events[COMPLETED_LOCKED]["reason"],
            ) == ("ended", "completed")
            assert _snapshot_tree_state(wal_dir, allow_sidecars=True) == before_ro_live
        finally:
            wal_dir.chmod(0o755)
            for path in sorted(wal_dir.rglob("*")):
                if not path.is_symlink():
                    path.chmod(0o755 if path.is_dir() else 0o644)
    finally:
        if state_writer is not None:
            state_writer.close()
        if hist_writer is not None:
            hist_writer.close()
        wal_state.close()


def test_zero_plan_discovery_resolves_symlinks_canonically_and_isolates_shared_parent_children(
    codex_state: CodexState, tmp_path
):
    def make_repo(name: str) -> tuple[Path, Router]:
        repo_dir = tmp_path / name
        (repo_dir / ".git" / "howhard").mkdir(parents=True)
        cfg = repo_dir / "agroute.toml"
        cfg.write_text(
            '[agents.codex]\nplan = "plus-20"\n'
            "[agents.codex.credit]\nsession_5h_credit_usd = 20.0\nweekly_7d_credit_usd = 50.0\n"
            '[[agents.codex.native_candidates]]\nmodel = "gpt-5.4"\neffort = "high"\n',
            encoding="utf-8",
        )
        r = Router(cfg, project=repo_dir, include_user_config=False)
        r.usage_set(
            "codex",
            session_used_pct=10.0,
            session_reset_at="2026-12-13T08:00:00Z",
            weekly_used_pct=15.0,
            weekly_reset_at="2026-12-19T00:00:00Z",
            now="2026-12-13T00:00:00Z",
        )
        return repo_dir, r

    repo_a, router_a = make_repo("repo-a")
    repo_b, router_b = make_repo("repo-b")
    os.symlink(repo_b, repo_a / "linked-b")

    # Shared parent ROOT lives in repo_a, with one child in repo_a, one child in repo_b,
    # and one child whose cwd path traverses a symlink inside repo_a into repo_b.
    codex_state.add_thread(ROOT, source="cli", cwd=repo_a)
    for cid, child_cwd in (
        ("child-in-a", repo_a),
        ("child-in-b", repo_b),
        ("child-via-symlink-to-b", repo_a / "linked-b" / "sub"),
    ):
        codex_state.add_thread(cid, source=_spawn_source(ROOT), cwd=child_cwd)
        codex_state.add_turn(cid, status="inProgress", started_at=1797120020)
        codex_state.hold_lock(cid)

    snap_a = router_a.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    assert snap_a["running_verified_count"] == 1
    assert [a["agent_id"] for a in snap_a["unrouted_agents"]] == ["child-in-a"]

    snap_b = router_b.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    assert snap_b["running_verified_count"] == 2
    assert sorted(a["agent_id"] for a in snap_b["unrouted_agents"]) == [
        "child-in-b",
        "child-via-symlink-to-b",
    ]


def test_oversized_rollout_record_closes_launch_window_and_invalidates_prior_lifecycle(tmp_path):
    state_dir = tmp_path / "codex-oversized-invalidation"
    state = CodexState(state_dir, with_history=False)
    try:
        # 1. task_started followed by a valid 300 KiB task_complete (> 256 KiB line cap):
        # omitted completion must invalidate prior task_started rather than yielding false inProgress.
        oversized_done = "01a26cec-077c-7051-a082-000000000301"
        done_rp = state.write_rollout(
            oversized_done,
            [
                {"timestamp": "2026-12-13T04:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {
                    "timestamp": "2026-12-13T04:01:00Z",
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "m" * (300 * 1024)},
                },
            ],
        )
        state.add_thread(oversized_done, source=_spawn_source(ROOT), rollout_path=done_rp)
        state.hold_lock(oversized_done)

        # 2. 300 KiB assistant reply followed by a later user message containing agroute-route:
        # omitted assistant record must close the launch window so the later user token is NOT linked.
        oversized_asst = "01a26cec-077c-7051-a082-000000000302"
        asst_rp = state.write_rollout(
            oversized_asst,
            [
                {"type": "session_meta", "payload": {"id": oversized_asst}},
                {"timestamp": "2026-12-13T04:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "a" * (300 * 1024)}],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Follow-up\n\nagroute-route: route-112233445566"}],
                    },
                },
                {"timestamp": "2026-12-13T04:02:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        state.add_thread(oversized_asst, source=_spawn_source(ROOT), rollout_path=asst_rp)

        tracker = get_adapter("codex").native_agent_tracker(state_dir=state_dir)
        events = _by_agent(tracker.scan([ROOT]))
        assert oversized_done not in events
        assert (events[oversized_asst]["event"], events[oversized_asst]["reason"]) == ("ended", "completed")
        assert events[oversized_asst]["route_id"] is None
    finally:
        state.close()


def test_exhausted_fork_prefix_budget_yields_unknown_without_leaking_parent_lifecycle(tmp_path):
    state_dir = tmp_path / "codex-fork-budget"
    state = CodexState(state_dir, with_history=False)
    try:
        fork_child = "01a26cec-077c-7051-a082-000000000303"
        fork_rp = state.write_rollout(
            fork_child,
            [
                {
                    "type": "session_meta",
                    "payload": {
                        "id": fork_child,
                        "parent_thread_id": ROOT,
                        "forked_from_id": ROOT,
                        "subagent_history_start_ordinal": 5,
                    },
                },
                {"type": "response_item", "payload": {"inherited_blob": "p" * (1150 * 1024)}},
                {"timestamp": "2026-12-13T04:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "p1"}},
                {"timestamp": "2026-12-13T04:01:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "p1"}},
            ],
        )
        state.add_thread(fork_child, source=_spawn_source(ROOT), rollout_path=fork_rp)
        tracker = get_adapter("codex").native_agent_tracker(state_dir=state_dir)
        assert tracker.scan([ROOT]) == []
    finally:
        state.close()


def test_resumed_turn_honors_later_same_second_kill_and_preserves_json_roundtrip(
    codex_state: CodexState, tmp_path
):
    from agroute.routes import _agent_events_by_agent

    # 1. A later kill in the same second (.900000Z) after a resumed turn start (.100000Z) MUST stay
    # ended/killed in either reduction order, and JSON round-tripping must give the exact same verdict.
    kill_ev = {
        "format": "agroute-agent-event-v1",
        "host": "codex",
        "agent_id": LIVE,
        "owner_session_id": ROOT,
        "event": "ended",
        "reason": "killed",
        "source": "hook:PostToolUse:close_agent",
        "at": "2026-12-13T00:01:00.900000Z",
        "route_id": "route-0123456789ab",
        "model": "gpt-5.4",
    }
    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path="/root/worker_0123456789ab"),
        agent_path="/root/worker_0123456789ab",
        created_at=1797120060,
        updated_at=1797120060,
    )
    codex_state.add_turn(LIVE, turn_id="t1", ordinal=1, status="completed", started_at=1797120059, completed_at=1797120059)
    codex_state.add_turn(LIVE, turn_id="t2", ordinal=2, status="inProgress", started_at="2026-12-13T00:01:00.100000Z")
    codex_state.hold_lock(LIVE)

    tracker = get_adapter("codex").native_agent_tracker()
    resumed_start = _by_agent(tracker.scan([ROOT]))[LIVE]
    assert resumed_start["event"] == "started"

    for seq in ([kill_ev, resumed_start], [resumed_start, kill_ev]):
        in_mem = _agent_events_by_agent(seq)[("codex", LIVE)]
        round_tripped = _agent_events_by_agent(json.loads(json.dumps(seq)))[("codex", LIVE)]
        assert in_mem == round_tripped
        assert (in_mem["state"], in_mem["reason"]) == ("ended", "killed")

    # 2. Conversely, Turn 1 ended at .750000Z (turn_seq=1) + Turn 2 started at integer 1797120060 (turn_seq=2)
    # reduces to running identically before and after JSON round-trip.
    no_hist_dir = tmp_path / "rollout-turn1"
    no_hist = CodexState(no_hist_dir, with_history=False)
    try:
        no_hist.add_thread(
            COMPLETED_LOCKED,
            source=_spawn_source(ROOT),
            rollout_records=[
                {"timestamp": "2026-12-13T00:01:00.100000Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"timestamp": "2026-12-13T00:01:00.750000Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        t1_rollout_end = _by_agent(get_adapter("codex").native_agent_tracker(state_dir=no_hist_dir).scan([ROOT]))[
            COMPLETED_LOCKED
        ]
    finally:
        no_hist.close()

    codex_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), created_at=1797120060, updated_at=1797120060)
    codex_state.add_turn(COMPLETED_LOCKED, turn_id="t1", ordinal=1, status="completed", started_at=1797120060, completed_at=1797120060)
    codex_state.add_turn(COMPLETED_LOCKED, turn_id="t2", ordinal=2, status="inProgress", started_at=1797120060)
    codex_state.hold_lock(COMPLETED_LOCKED)
    t2_db_start = _by_agent(tracker.scan([ROOT]))[COMPLETED_LOCKED]

    for seq in ([t1_rollout_end, t2_db_start], [t2_db_start, t1_rollout_end]):
        in_mem = _agent_events_by_agent(seq)[("codex", COMPLETED_LOCKED)]
        round_tripped = _agent_events_by_agent(json.loads(json.dumps(seq)))[("codex", COMPLETED_LOCKED)]
        assert in_mem == round_tripped
        assert in_mem["state"] == "running"


def test_terminal_turn_with_explicit_completed_at_and_missing_started_at_is_not_clamped_to_updated_at(
    codex_state: CodexState,
):
    for cid, status, expected_reason in (
        (COMPLETED_LOCKED, "completed", "completed"),
        (INTERRUPTED, "interrupted", "killed"),
        (FAILED, "failed", "failed"),
    ):
        codex_state.add_thread(cid, source=_spawn_source(ROOT), created_at=1797120000, updated_at=1797120159)
        codex_state.add_turn(cid, status=status, started_at=None, completed_at=1797120050)

    events = _by_agent(get_adapter("codex").native_agent_tracker().scan([ROOT]))
    for cid, _, expected_reason in (
        (COMPLETED_LOCKED, "completed", "completed"),
        (INTERRUPTED, "interrupted", "killed"),
        (FAILED, "failed", "failed"),
    ):
        assert (events[cid]["event"], events[cid]["reason"], events[cid]["at"]) == (
            "ended",
            expected_reason,
            format_epoch(1797120050),
        )


def test_valid_thread_id_rejects_trailing_newline(codex_state: CodexState):
    from agroute.native_codex import agent_path_route_id, valid_thread_id

    assert valid_thread_id("child-1") is True
    assert valid_thread_id("child\n") is False
    assert valid_thread_id(f"{ROOT}\n") is False
    assert agent_path_route_id("/root/worker_0123456789ab\n") == "route-0123456789ab"
    assert agent_path_route_id("/root/worker_0123456789ab\nextra") is None

    codex_state.add_thread(LIVE, source=_spawn_source(ROOT))
    codex_state.add_turn(LIVE, status="completed", started_at=1797120010, completed_at=1797120020)
    tracker = get_adapter("codex").native_agent_tracker()
    assert tracker.scan(["child\n", f"{ROOT}\n"]) == []


def test_proc_locks_atomic_read_under_concurrent_head_churn_above_8k(codex_state: CodexState, tmp_path):
    # Acquire 5 live child writer locks FIRST, then push them across /proc/locks multi-read
    # boundaries while a separate OS process churns a head lock in /proc/locks.
    children = [f"01a26cec-077c-7051-a082-00000000040{i}" for i in range(5)]
    for cid in children:
        codex_state.add_thread(cid, source=_spawn_source(ROOT))
        codex_state.add_turn(cid, status="inProgress", started_at=1797120010)
        codex_state.hold_lock(cid)

    pad_dir = tmp_path / "pad-locks"
    pad_dir.mkdir()
    pad_fds: list[int] = []
    churn_file = pad_dir / "churn.lock"
    proc: subprocess.Popen[bytes] | None = None
    try:
        current_lines = len(Path("/proc/locks").read_text(encoding="ascii", errors="replace").splitlines())
        # Place the 5 target locks right across the 8192-byte boundary (~line 110..118).
        needed_pad = max(10, 115 - current_lines)
        for idx in range(needed_pad):
            fd = os.open(pad_dir / f"pad-{idx}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            pad_fds.append(fd)

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import fcntl, os, sys\n"
                    "p = sys.argv[1]\n"
                    "print('ready', flush=True)\n"
                    "while True:\n"
                    "    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)\n"
                    "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
                    "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                    "    os.close(fd)\n"
                ),
                str(churn_file),
            ],
            stdout=subprocess.PIPE,
        )
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == b"ready"

        tracker = get_adapter("codex").native_agent_tracker()
        for _ in range(120):
            events = _by_agent(tracker.scan([ROOT]))
            assert all(events[cid]["event"] == "started" for cid in children)
    finally:
        if proc is not None:
            proc.kill()
            proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
        for fd in pad_fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def test_wal_snapshot_detects_concurrent_checkpoint_between_db_and_wal_copy(tmp_path, monkeypatch):
    wal_dir = tmp_path / "codex-wal-race"
    wal_state = CodexState(wal_dir, with_history=False)
    writer = None
    try:
        with closing(sqlite3.connect(wal_state.state_db)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            con.commit()

        rp_a = wal_state.write_rollout(
            LIVE,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "a1"}},
                {"timestamp": "2026-12-13T05:01:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "a1"}},
            ],
        )
        rp_b = wal_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "b1"}},
                {"timestamp": "2026-12-13T05:02:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "b1"}},
            ],
        )

        # Commit row A (LIVE) plus multi-page B-tree padding into the uncheckpointed -wal so A and B
        # reside on distinct SQLite leaf pages (guaranteeing an unretried torn DB+WAL copy loses A).
        writer = sqlite3.connect(wal_state.state_db)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120060, ?, 'gpt-5.4', 'high', 0, '')",
            (LIVE, str(rp_a), _spawn_source(ROOT)),
        )
        for idx in range(30):
            pad_id = f"zzzz-wal-page-pad-{idx:02d}"
            writer.execute(
                "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
                "VALUES (?, ?, 1797120000, 1797120060, 'cli', 'gpt-5.4', 'high', 0, ?)",
                (pad_id, str(rp_a), "/" + ("p" * 300)),
            )
        writer.commit()
        (wal_dir / "state_5.sqlite-shm").unlink(missing_ok=True)

        real_copyfile = native_codex.copy_db_file
        inject_count = {"n": 0, "limit": 1, "db_copies": 0}

        def racing_copyfile(src, dst, *args, **kwargs):
            res = real_copyfile(src, dst, *args, **kwargs)
            if Path(src) == wal_state.state_db:
                inject_count["db_copies"] += 1
                if inject_count["n"] < inject_count["limit"]:
                    inject_count["n"] += 1
                    # Between copying main DB and copying -wal: checkpoint+truncate A into main DB,
                    # then commit B into the truncated -wal on a distinct leaf page so (old DB copy + new WAL copy)
                    # is genuinely torn (has B without A).
                    assert writer is not None
                    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    writer.execute(
                        "INSERT OR REPLACE INTO threads "
                        "(id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
                        "VALUES (?, ?, 1797120000, ?, ?, 'gpt-5.4', 'high', 0, '')",
                        ("zzzz-zz-" + COMPLETED_LOCKED, str(rp_b), 1797120070 + inject_count["n"], _spawn_source(ROOT)),
                    )
                    writer.commit()
                    (wal_dir / "state_5.sqlite-shm").unlink(missing_ok=True)
            return res

        monkeypatch.setattr(native_codex, "copy_db_file", racing_copyfile)
        tracker = get_adapter("codex").native_agent_tracker(state_dir=wal_dir)

        # 1. Transient checkpoint on attempt 1: retry executes (>= 2 DB copies) and observes BOTH A and B.
        events = _by_agent(tracker.scan([ROOT]))
        assert inject_count["n"] == 1
        assert inject_count["db_copies"] >= 2
        assert LIVE in events and ("zzzz-zz-" + COMPLETED_LOCKED) in events

        # 2. Continuous checkpoint across every retry attempt: fails closed to [] rather than returning torn state.
        extra_rp = wal_state.write_rollout(
            INTERRUPTED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "c1"}},
                {"timestamp": "2026-12-13T05:03:00Z", "type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "c1"}},
            ],
        )
        writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120090, ?, 'gpt-5.4', 'high', 0, '')",
            (INTERRUPTED, str(extra_rp), _spawn_source(ROOT)),
        )
        writer.commit()
        (wal_dir / "state_5.sqlite-shm").unlink(missing_ok=True)
        inject_count["n"] = 0
        inject_count["limit"] = 99
        assert tracker.scan([ROOT]) == []
    finally:
        if writer is not None:
            writer.close()
        wal_state.close()


def test_proc_locks_real_kernel_midread_churn_and_fdinfo_fallback(tmp_path, monkeypatch):
    # 1. Real Linux kernel /proc/locks probe: pin to highest allowed CPU, hold 210 target flocks +
    # 120 padding flocks, re-lock padding at the start of each /proc/locks open, and unlock padding
    # mid-read right after real kernel reads observe >= 125 targets (forcing procfs seq_file to skip
    # trailing held targets). Read-only /proc/<pid>/fd + fdinfo verification must recover 100% of
    # the 210 held targets (`started`) while classifying an unheld lock file as `owner_gone`.
    churn_dir = tmp_path / "codex-real-kernel-churn"
    state = CodexState(churn_dir)
    orig_aff = os.sched_getaffinity(0) if hasattr(os, "sched_getaffinity") else None
    pad_fds: list[int] = []
    orig_open = os.open
    orig_read = os.read
    try:
        if orig_aff:
            os.sched_setaffinity(0, {sorted(orig_aff)[-1]})

        target_ids: list[str] = []
        target_inos: set[int] = set()
        for idx in range(210):
            tid = f"01a26cec-077c-7051-a082-{idx + 1000:012d}"
            target_ids.append(tid)
            state.add_thread(tid, source=_spawn_source(ROOT))
            state.add_turn(tid, status="inProgress", started_at=1797120010)
            lp = state.hold_lock(tid)
            target_inos.add(lp.stat().st_ino)

        state.add_thread(ORPHAN_UNHELD, source=_spawn_source(ROOT))
        state.add_turn(ORPHAN_UNHELD, status="inProgress", started_at=1797120015)
        state.touch_lock(ORPHAN_UNHELD)

        pad_dir = tmp_path / "kernel-churn-pad"
        pad_dir.mkdir()
        for idx in range(120):
            pfd = orig_open(pad_dir / f"pad-{idx}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(pfd, fcntl.LOCK_EX)
            pad_fds.append(pfd)

        active_locks_fds: dict[int, dict[str, object]] = {}
        proc_locks_path = os.path.realpath("/proc/locks")

        def hooked_open(path, flags, *args, **kwargs):
            try:
                is_proc_locks = os.path.realpath(path) == proc_locks_path
            except OSError:
                is_proc_locks = False
            if is_proc_locks:
                for pfd in pad_fds:
                    fcntl.flock(pfd, fcntl.LOCK_EX)
            fd = orig_open(path, flags, *args, **kwargs)
            if is_proc_locks:
                active_locks_fds[fd] = {"seen": set(), "unlocked": False}
            return fd

        def hooked_read(fd, n):
            chunk = orig_read(fd, n)
            info = active_locks_fds.get(fd)
            if info is not None:
                if not chunk:
                    active_locks_fds.pop(fd, None)
                else:
                    seen = info["seen"]
                    assert isinstance(seen, set)
                    for line in chunk.decode("ascii", "replace").splitlines():
                        for field in line.split():
                            parts = field.split(":")
                            if len(parts) == 3:
                                try:
                                    ino = int(parts[2])
                                except ValueError:
                                    continue
                                if ino in target_inos:
                                    seen.add(ino)
                    if not info["unlocked"] and len(seen) >= 125:
                        for pfd in pad_fds:
                            fcntl.flock(pfd, fcntl.LOCK_UN)
                        info["unlocked"] = True
            return chunk

        monkeypatch.setattr(os, "open", hooked_open)
        monkeypatch.setattr(os, "read", hooked_read)

        real_tracker = get_adapter("codex").native_agent_tracker(state_dir=churn_dir)
        events = _by_agent(real_tracker.scan([ROOT]))

        # Also exercise the exact same real-kernel `/proc/locks` mid-read churn against a scoped
        # real-kernel proc_root exposing only `/proc/locks` and `/proc/<self_pid>` so deterministic
        # `ORPHAN_UNHELD -> ended/owner_gone` is verified from real kernel procfs without depending
        # on whether an ambient CI runner host has unrelated unreadable same-UID processes.
        scoped_real_proc = tmp_path / "scoped-real-proc"
        scoped_real_proc.mkdir()
        os.symlink("/proc/locks", scoped_real_proc / "locks")
        os.symlink(f"/proc/{os.getpid()}", scoped_real_proc / str(os.getpid()))
        scoped_real_tracker = get_adapter("codex").native_agent_tracker(
            state_dir=churn_dir, proc_root=scoped_real_proc
        )
        scoped_events = _by_agent(scoped_real_tracker.scan([ROOT]))

        monkeypatch.setattr(os, "open", orig_open)
        monkeypatch.setattr(os, "read", orig_read)

        missing_live = [tid for tid in target_ids if events.get(tid, {}).get("event") != "started"]
        assert missing_live == []
        if ORPHAN_UNHELD in events:
            assert (events[ORPHAN_UNHELD]["event"], events[ORPHAN_UNHELD]["reason"]) == (
                "ended",
                "owner_gone",
            )
        assert [tid for tid in target_ids if scoped_events.get(tid, {}).get("event") != "started"] == []
        assert (scoped_events[ORPHAN_UNHELD]["event"], scoped_events[ORPHAN_UNHELD]["reason"]) == (
            "ended",
            "owner_gone",
        )

        # 2. Synthetic multi-chunk <proc_root>/locks (> 4 KiB) + <proc_root>/<pid>/fdinfo verification,
        # including fail-closed `unknown` when a candidate process's fd/fdinfo cannot be inspected (EACCES / missing fdinfo).
        single_dir = tmp_path / "codex-fake-fdinfo"
        s_state = CodexState(single_dir)
        try:
            s_state.add_thread(LIVE, source=_spawn_source(ROOT))
            s_state.add_turn(LIVE, status="inProgress", started_at=1797120010)
            live_lock = s_state.hold_lock(LIVE)
            live_st = live_lock.stat()

            s_state.add_thread(ORPHAN_UNHELD, source=_spawn_source(ROOT))
            s_state.add_turn(ORPHAN_UNHELD, status="inProgress", started_at=1797120015)
            orphan_lock = s_state.touch_lock(ORPHAN_UNHELD)
            orphan_st = orphan_lock.stat()

            fake_proc = tmp_path / "multichunk-fdinfo-proc"
            (fake_proc / "500" / "fd").mkdir(parents=True)
            (fake_proc / "500" / "fdinfo").mkdir(parents=True)
            (fake_proc / "500" / "comm").write_text("codex\n", encoding="ascii")
            pad_lines = "".join(
                f"{idx}: FLOCK  ADVISORY  WRITE 99999 fd:01:{9000000 + idx} 0 EOF\n" for idx in range(1, 200)
            )
            assert len(pad_lines.encode("ascii")) > 8192
            (fake_proc / "locks").write_text(pad_lines, encoding="ascii")

            os.symlink(live_lock, fake_proc / "500" / "fd" / "3")
            (fake_proc / "500" / "fdinfo" / "3").write_text(
                f"pos:\t0\nflags:\t02100002\nino:\t{live_st.st_ino}\n"
                f"lock:\t1: FLOCK  ADVISORY  WRITE 500 {os.major(live_st.st_dev):02x}:{os.minor(live_st.st_dev):02x}:{live_st.st_ino} 0 EOF\n",
                encoding="ascii",
            )
            os.symlink(orphan_lock, fake_proc / "500" / "fd" / "4")
            (fake_proc / "500" / "fdinfo" / "4").write_text(
                f"pos:\t0\nflags:\t02100002\nino:\t{orphan_st.st_ino}\n",
                encoding="ascii",
            )

            mc_tracker = get_adapter("codex").native_agent_tracker(state_dir=single_dir, proc_root=fake_proc)
            mc_events = _by_agent(mc_tracker.scan([ROOT]))
            assert mc_events[LIVE]["event"] == "started"
            assert (mc_events[ORPHAN_UNHELD]["event"], mc_events[ORPHAN_UNHELD]["reason"]) == ("ended", "owner_gone")

            # Missing fdinfo on an open lock FD -> fail-closed unknown for that lock.
            (fake_proc / "500" / "fdinfo" / "3").unlink()
            missing_fdinfo_events = _by_agent(mc_tracker.scan([ROOT]))
            assert LIVE not in missing_fdinfo_events

            # EACCES on a candidate codex process's fd directory -> fail-closed unknown for all unconfirmed locks.
            (fake_proc / "500" / "fd").chmod(0o000)
            try:
                if os.geteuid() != 0:
                    assert mc_tracker.scan([ROOT]) == []
            finally:
                (fake_proc / "500" / "fd").chmod(0o755)
        finally:
            s_state.close()
    finally:
        monkeypatch.setattr(os, "open", orig_open)
        monkeypatch.setattr(os, "read", orig_read)
        if orig_aff:
            os.sched_setaffinity(0, orig_aff)
        for pfd in pad_fds:
            try:
                fcntl.flock(pfd, fcntl.LOCK_UN)
            finally:
                orig_close = os.close
                orig_close(pfd)
        state.close()


def test_oversized_or_malformed_session_meta_hiding_fork_boundary_yields_unknown(tmp_path):
    state_dir = tmp_path / "codex-oversized-meta"
    state = CodexState(state_dir, with_history=False)
    try:
        bad_headers = [
            {
                "type": "session_meta",
                "payload": {
                    "id": "01a26cec-077c-7051-a082-000000000501",
                    "parent_thread_id": ROOT,
                    "forked_from_id": ROOT,
                    "subagent_history_start_ordinal": 3,
                    "base_instructions": "B" * (300 * 1024),
                },
            },
            {},
            {"type": "session_meta", "payload": []},
            {"type": "session_meta", "payload": {"subagent_history_start_ordinal": "3"}},
            {"type": "session_meta", "payload": {"subagent_history_start_ordinal": -1}},
            {"type": "session_meta", "payload": {"subagent_history_start_ordinal": True}},
        ]
        for idx, header in enumerate(bad_headers, start=1):
            cid = f"01a26cec-077c-7051-a082-{500 + idx:012d}"
            rp = state.write_rollout(
                cid,
                [
                    header,
                    {
                        "timestamp": "2026-12-13T05:00:00Z",
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": "parent-t1"},
                    },
                ],
                prepend_session_meta=False,
            )
            state.add_thread(cid, source=_spawn_source(ROOT), rollout_path=rp)
            state.hold_lock(cid)

        assert get_adapter("codex").native_agent_tracker(state_dir=state_dir).scan([ROOT]) == []
    finally:
        state.close()


def test_mixed_sequenced_and_unsequenced_events_reduce_identically_in_all_permutations(
    codex_state: CodexState, tmp_path
):
    from agroute.routes import _agent_events_by_agent

    _, router = _seed_repo(tmp_path)
    plan = router.plan(
        "codex",
        {"decision_id": "7" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="3-record order independence",
        session_id=ROOT,
        now="2026-12-13T00:00:00Z",
    )
    rid = plan["route_id"]
    task_name = plan["invocation"]["parameters"]["task_name"]

    turn1_end = {
        "format": "agroute-agent-event-v1",
        "host": "codex",
        "agent_id": LIVE,
        "owner_session_id": ROOT,
        "event": "ended",
        "reason": "completed",
        "source": "state:codex-rollout",
        "at": "2026-12-13T00:01:00.950000Z",
        "route_id": rid,
        "model": "gpt-5.4",
        "turn_seq": 1,
    }
    unseq_kill = {
        "format": "agroute-agent-event-v1",
        "host": "codex",
        "agent_id": LIVE,
        "owner_session_id": ROOT,
        "event": "ended",
        "reason": "killed",
        "source": "hook:PostToolUse:close_agent",
        "at": "2026-12-13T00:01:00.900000Z",
        "route_id": rid,
        "model": "gpt-5.4",
    }
    turn2_coarse_start = {
        "format": "agroute-agent-event-v1",
        "host": "codex",
        "agent_id": LIVE,
        "owner_session_id": ROOT,
        "event": "started",
        "reason": None,
        "source": "state:codex-threads",
        "at": "2026-12-13T00:01:00.100000Z",
        "route_id": rid,
        "model": "gpt-5.4",
        "turn_seq": 2,
    }

    # 1. All 6 permutations of [turn1 @ .950 (seq=1), kill @ .900 (unseq), turn2 @ .100 (seq=2)]
    # must reduce to ended/killed identically in-memory and after JSON round-trip.
    for perm in itertools.permutations([turn1_end, unseq_kill, turn2_coarse_start], 3):
        records = list(perm)
        in_mem = _agent_events_by_agent(records)[("codex", LIVE)]
        round_tripped = _agent_events_by_agent(json.loads(json.dumps(records)))[("codex", LIVE)]
        assert in_mem == round_tripped
        assert (in_mem["state"], in_mem["reason"]) == ("ended", "killed")

    # Verify the persisted-events-first order through Router.list_routes / show_route as well.
    append_route_records(router.config.state_root, [turn1_end, unseq_kill])
    codex_state.add_thread(
        LIVE,
        source=_spawn_source(ROOT, agent_path=f"/root/{task_name}"),
        agent_path=f"/root/{task_name}",
        created_at=1797120060,
        updated_at=1797120060,
    )
    codex_state.add_turn(LIVE, turn_id="t1", ordinal=1, status="completed", started_at=1797120059, completed_at=1797120059)
    codex_state.add_turn(LIVE, turn_id="t2", ordinal=2, status="inProgress", started_at="2026-12-13T00:01:00.100000Z")
    codex_state.hold_lock(LIVE)
    assert router.show_route(rid, all_repos=False)["run_state"] == "ended"
    assert router.list_routes(all_repos=False, now="2026-12-13T00:02:00Z")["running_verified_count"] == 0

    # 2. When Turn 2 starts strictly AFTER the unsequenced kill (.920 > .900), all 6 permutations reduce to running.
    turn2_later_start = dict(turn2_coarse_start, at="2026-12-13T00:01:00.920000Z")
    for perm in itertools.permutations([turn1_end, unseq_kill, turn2_later_start], 3):
        records = list(perm)
        in_mem = _agent_events_by_agent(records)[("codex", LIVE)]
        round_tripped = _agent_events_by_agent(json.loads(json.dumps(records)))[("codex", LIVE)]
        assert in_mem == round_tripped
        assert in_mem["state"] == "running"


def test_scoped_scan_with_known_owner_excludes_foreign_cwd_children_while_preserving_empty_cwd(
    codex_state: CodexState, tmp_path
):
    repo_a, router_a = _seed_repo(tmp_path)
    repo_b = tmp_path / "foreign-repo-b"
    repo_b.mkdir()

    codex_state.add_thread(ROOT, source="cli", cwd=repo_a)
    for cid, child_cwd in (
        ("child-repo-a", repo_a),
        ("child-repo-b", repo_b),
        ("child-empty-cwd", ""),
    ):
        codex_state.add_thread(cid, source=_spawn_source(ROOT), cwd=child_cwd)
        codex_state.add_turn(cid, status="inProgress", started_at=1797120020)
        codex_state.hold_lock(cid)

    tracker = get_adapter("codex").native_agent_tracker()
    # Unscoped scan returns all descendants of explicit owner ROOT.
    assert set(_by_agent(tracker.scan([ROOT]))) == {"child-repo-a", "child-repo-b", "child-empty-cwd"}
    # Repository-scoped scan with known owner excludes foreign-cwd child while keeping matching & empty-cwd children.
    assert set(_by_agent(tracker.scan([ROOT], project_root=repo_a))) == {"child-repo-a", "child-empty-cwd"}

    # Even with zero plans, a persisted agent event in repo_a supplies ROOT as a known owner;
    # Router.list_routes on repo_a must NOT leak child-repo-b.
    append_route_records(
        router_a.config.state_root,
        [
            {
                "format": "agroute-agent-event-v1",
                "host": "codex",
                "agent_id": "historical-done-child",
                "owner_session_id": ROOT,
                "event": "ended",
                "reason": "completed",
                "source": "state:thread-turns",
                "at": "2026-12-13T00:00:05Z",
                "route_id": None,
                "model": "gpt-5.4",
            }
        ],
    )
    snap_a = router_a.list_routes(all_repos=False, now="2026-12-13T01:00:00Z")
    assert snap_a["running_verified_count"] == 2
    assert sorted(a["agent_id"] for a in snap_a["unrouted_agents"]) == ["child-empty-cwd", "child-repo-a"]


def test_scantime_kill_confirmation_after_resumed_turn_is_order_and_json_invariant():
    import itertools
    from agroute.native_agy import agent_event as agy_agent_event
    from agroute.native_codex import agent_event as codex_agent_event
    from agroute.routes import ScanTime, _agent_events_by_agent

    old_kill = {
        "format": "agroute-agent-event-v1",
        "host": "codex",
        "agent_id": LIVE,
        "owner_session_id": ROOT,
        "event": "ended",
        "reason": "killed",
        "source": "hook:PostToolUse:close_agent",
        "at": "2026-12-13T00:00:01Z",
        "route_id": None,
        "model": "gpt-5.4",
    }
    resumed_start = codex_agent_event(
        agent_id=LIVE,
        owner_session_id=ROOT,
        event="started",
        source="state:codex-threads",
        at="2026-12-13T00:00:02Z",
        route_id=None,
        model="gpt-5.4",
        turn_seq=2,
    )
    scan_kill = codex_agent_event(
        agent_id=LIVE,
        owner_session_id=ROOT,
        event="ended",
        reason="killed",
        source="state:codex-threads",
        at=ScanTime("2026-12-13T00:00:03Z"),
        route_id=None,
        model="gpt-5.4",
    )

    # 1. When a worker resumed at t=2 after an old kill at t=1, a live untimed kill scan at t=3
    # (whether unsequenced OR carrying the resumed turn's `turn_seq=2`) must end the worker at t=3
    # with the scan source across ALL 6 permutations and identically after JSON round-trip.
    seq_scan_kill = codex_agent_event(
        agent_id=LIVE,
        owner_session_id=ROOT,
        event="ended",
        reason="killed",
        source="state:codex-threads",
        at=ScanTime("2026-12-13T00:00:03Z"),
        route_id=None,
        model="gpt-5.4",
        turn_seq=2,
    )
    for kill_cand in (scan_kill, seq_scan_kill):
        for perm in itertools.permutations([old_kill, resumed_start, kill_cand]):
            direct = _agent_events_by_agent(list(perm))[("codex", LIVE)]
            roundtripped = _agent_events_by_agent(json.loads(json.dumps(list(perm))))[("codex", LIVE)]
            assert direct["state"] == "ended"
            assert direct["reason"] == "killed"
            assert str(direct["at"]) == "2026-12-13T00:00:03Z"
            assert direct["source"] == "state:codex-threads"
            assert roundtripped["state"] == "ended"
            assert roundtripped["reason"] == "killed"
            assert roundtripped["at"] == "2026-12-13T00:00:03Z"
            assert roundtripped["source"] == "state:codex-threads"

    # 2. Issue #209 preservation across BOTH memory and JSON round-trip:
    # when the authoritative timed state is already ended/killed (t=1), an untimed Codex scan kill
    # confirmation (t=3, serialized with `at_kind = "scan"`) preserves the recorded kill timestamp
    # AND source in both orders, both in memory and after JSON round-trip.
    for pair in ([old_kill, scan_kill], [scan_kill, old_kill]):
        for payload in (pair, json.loads(json.dumps(pair))):
            confirmed = _agent_events_by_agent(payload)[("codex", LIVE)]
            assert confirmed["state"] == "ended"
            assert confirmed["reason"] == "killed"
            assert confirmed["at"] == "2026-12-13T00:00:01Z"
            assert confirmed["source"] == "hook:PostToolUse:close_agent"

    agy_old_kill = agy_agent_event(
        agent_id=LIVE,
        owner_session_id=ROOT,
        event="ended",
        reason="killed",
        source="hook:PostToolUse:swarm",
        at="2026-12-13T00:00:01Z",
    )
    agy_scan_kill = agy_agent_event(
        agent_id=LIVE,
        owner_session_id=ROOT,
        event="ended",
        reason="killed",
        source="state:conversation_summaries",
        at=ScanTime("2026-12-13T00:00:03Z"),
    )
    for pair in ([agy_old_kill, agy_scan_kill], [agy_scan_kill, agy_old_kill]):
        confirmed = _agent_events_by_agent(pair)[("agy", LIVE)]
        assert confirmed["state"] == "ended"
        assert confirmed["reason"] == "killed"
        assert confirmed["at"] == "2026-12-13T00:00:01Z"
        assert confirmed["source"] == "hook:PostToolUse:swarm"


def test_older_untimed_turn_seq_never_overrides_newer_timed_turn_across_orders_or_json():
    import itertools
    from agroute.native_codex import agent_event as codex_agent_event
    from agroute.routes import ScanTime, _agent_events_by_agent

    old_kill = {
        "format": "agroute-agent-event-v1",
        "host": "codex",
        "agent_id": LIVE,
        "owner_session_id": ROOT,
        "event": "ended",
        "reason": "killed",
        "source": "hook:PostToolUse:close_agent",
        "at": "2026-12-13T00:00:01Z",
        "route_id": None,
        "model": "gpt-5.4",
    }
    turn3_start = codex_agent_event(
        agent_id=LIVE,
        owner_session_id=ROOT,
        event="started",
        source="state:codex-threads",
        at="2026-12-13T00:00:02Z",
        model="gpt-5.4",
        turn_seq=3,
    )
    turn2_scan_kill = codex_agent_event(
        agent_id=LIVE,
        owner_session_id=ROOT,
        event="ended",
        reason="killed",
        source="state:codex-threads",
        at=ScanTime("2026-12-13T00:00:03Z"),
        model="gpt-5.4",
        turn_seq=2,
    )
    for records in (
        [turn3_start, turn2_scan_kill],
        [turn2_scan_kill, turn3_start],
        *itertools.permutations([old_kill, turn3_start, turn2_scan_kill]),
    ):
        for payload in (list(records), json.loads(json.dumps(list(records)))):
            verdict = _agent_events_by_agent(payload)[("codex", LIVE)]
            assert verdict["state"] == "running"
            assert verdict["at"] == "2026-12-13T00:00:02Z"


def test_dev_shm_writer_lock_recovered_via_fdinfo(tmp_path):
    import tempfile

    assert Path("/dev/shm").is_dir()
    shm_root = Path(tempfile.mkdtemp(prefix="agroute-codex-shm-", dir="/dev/shm"))
    shm_state: CodexState | None = None
    try:
        shm_state = CodexState(shm_root)
        shm_state.add_thread(LIVE, source=_spawn_source(ROOT))
        shm_state.add_turn(LIVE, status="inProgress", started_at=1797120010)
        live_lock = shm_state.hold_lock(LIVE)
        held_fd = shm_state._held_fds[LIVE]
        real_fdinfo = Path(f"/proc/{os.getpid()}/fdinfo/{held_fd}").read_text(encoding="ascii")
        assert "lock:" in real_fdinfo

        fake_proc = tmp_path / "shm-fdinfo-proc"
        (fake_proc / "400" / "fd").mkdir(parents=True)
        (fake_proc / "400" / "fdinfo").mkdir(parents=True)
        (fake_proc / "400" / "comm").write_text("codex\n", encoding="ascii")

        pad_lines = "".join(
            f"{idx}: FLOCK  ADVISORY  WRITE 99999 fd:01:{9000000 + idx} 0 EOF\n" for idx in range(1, 200)
        )
        assert len(pad_lines.encode("ascii")) > 8192
        (fake_proc / "locks").write_text(pad_lines, encoding="ascii")

        os.symlink(live_lock, fake_proc / "400" / "fd" / "3")
        (fake_proc / "400" / "fdinfo" / "3").write_text(real_fdinfo, encoding="ascii")

        tracker = get_adapter("codex").native_agent_tracker(state_dir=shm_root, proc_root=fake_proc)
        events = _by_agent(tracker.scan([ROOT]))
        assert events[LIVE]["event"] == "started"
    finally:
        if shm_state is not None:
            shm_state.close()
        shutil.rmtree(shm_root, ignore_errors=True)


def test_non_codex_comm_eacces_fails_closed_to_unknown(codex_state: CodexState, tmp_path, monkeypatch):
    import errno

    codex_state.add_thread(ORPHAN_UNHELD, source=_spawn_source(ROOT))
    codex_state.add_turn(ORPHAN_UNHELD, status="inProgress", started_at=1797120015)
    codex_state.touch_lock(ORPHAN_UNHELD)

    fake_proc = tmp_path / "non-codex-eacces-proc"
    (fake_proc / "400" / "fd").mkdir(parents=True)
    (fake_proc / "400" / "fdinfo").mkdir(parents=True)
    (fake_proc / "400" / "comm").write_text("codex\n", encoding="ascii")
    (fake_proc / "500" / "fd").mkdir(parents=True)
    (fake_proc / "500" / "fdinfo").mkdir(parents=True)
    (fake_proc / "500" / "comm").write_text("ssh-agent\n", encoding="ascii")

    pad_lines = "".join(
        f"{idx}: FLOCK  ADVISORY  WRITE 99999 fd:01:{9000000 + idx} 0 EOF\n" for idx in range(1, 200)
    )
    assert len(pad_lines.encode("ascii")) > 8192
    (fake_proc / "locks").write_text(pad_lines, encoding="ascii")

    orig_listdir = os.listdir
    blocked_fd_dir = fake_proc / "500" / "fd"

    def eacces_on_ssh_agent(target_dir):
        if Path(target_dir) == blocked_fd_dir:
            raise PermissionError(errno.EACCES, "Permission denied", str(target_dir))
        return orig_listdir(target_dir)

    monkeypatch.setattr(os, "listdir", eacces_on_ssh_agent)
    tracker = get_adapter("codex").native_agent_tracker(state_dir=codex_state.root, proc_root=fake_proc)
    assert tracker.scan([ROOT]) == []


def test_codex_nondumpable_peer_does_not_hide_released_lock(codex_state, nondumpable_proc):
    codex_state.add_thread(ORPHAN_UNHELD, source=_spawn_source(ROOT))
    codex_state.add_turn(ORPHAN_UNHELD, status="inProgress", started_at=1797120015)
    codex_state.touch_lock(ORPHAN_UNHELD)
    tracker = get_adapter("codex").native_agent_tracker(state_dir=codex_state.root, proc_root=nondumpable_proc())
    event = _by_agent(tracker.scan([ROOT]))[ORPHAN_UNHELD]
    assert (event["event"], event["reason"]) == ("ended", "owner_gone")


def test_oversized_db_and_unrecovered_wal_or_rollback_journal_never_copy_to_tmp(
    tmp_path, monkeypatch
):
    import agroute.native_codex as native_codex

    # 1. Unrecovered WAL without -shm when DB exceeds _MAX_SQLITE_SNAPSHOT_COPY_BYTES (> 16 MiB):
    # must NEVER call shutil.copyfile, must NEVER create -shm in state_dir, and must fail closed to [].
    wal_dir = tmp_path / "codex-oversized-wal"
    wal_state = CodexState(wal_dir, with_history=False)
    writer = None
    try:
        with closing(sqlite3.connect(wal_state.state_db)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            con.commit()

        rp = wal_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"timestamp": "2026-12-13T05:01:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        writer = sqlite3.connect(wal_state.state_db)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120090, ?, 'gpt-5.4', 'high', 0, '')",
            (COMPLETED_LOCKED, str(rp), _spawn_source(ROOT)),
        )
        writer.commit()

        copy_calls: list[tuple[str, str]] = []
        real_copyfile = native_codex.copy_db_file

        def spy_copyfile(src, dst, *args, **kwargs):
            copy_calls.append((str(src), str(dst)))
            return real_copyfile(src, dst, *args, **kwargs)

        monkeypatch.setattr(native_codex, "copy_db_file", spy_copyfile)
        monkeypatch.setattr(shutil, "copyfile", spy_copyfile)
        tracker = get_adapter("codex").native_agent_tracker(state_dir=wal_dir)

        # 1a. Live WAL with existing -shm still works even when main DB is sparse-extended > 16 MiB,
        # because live WAL with -shm opens directly via ?mode=ro + PRAGMA query_only = ON with zero copy.
        orig_db_bytes = wal_state.state_db.read_bytes()
        os.truncate(wal_state.state_db, (16 << 20) + 65536)
        assert wal_state.state_db.stat().st_size > (16 << 20)
        live_oversized_events = _by_agent(tracker.scan([ROOT]))
        assert copy_calls == []
        assert (
            live_oversized_events[COMPLETED_LOCKED]["event"],
            live_oversized_events[COMPLETED_LOCKED]["reason"],
        ) == ("ended", "completed")

        # 1b. Remove -shm so -wal is unrecovered without -shm while DB > 16 MiB:
        # must refuse to copy > 16 MiB into /tmp, must not create -shm, and must fail closed to [].
        shm_path = wal_dir / "state_5.sqlite-shm"
        shm_path.unlink()
        assert not shm_path.exists()
        before_unrecovered = _snapshot_tree_state(wal_dir, allow_sidecars=True)
        assert tracker.scan([ROOT]) == []
        assert copy_calls == []
        assert not shm_path.exists()
        assert _snapshot_tree_state(wal_dir, allow_sidecars=True) == before_unrecovered

        # 1c. Restore original small DB size (<= 16 MiB) with missing -shm:
        # small unrecovered WAL uses bounded fallback copy, reads the WAL row, and creates no -shm in wal_dir.
        wal_state.state_db.write_bytes(orig_db_bytes)
        small_unrecovered = _by_agent(tracker.scan([ROOT]))
        assert (
            small_unrecovered[COMPLETED_LOCKED]["event"],
            small_unrecovered[COMPLETED_LOCKED]["reason"],
        ) == ("ended", "completed")
        assert len(copy_calls) == 2
        assert not shm_path.exists()

        # 1d. Monkeypatch _MAX_SQLITE_SNAPSHOT_COPY_BYTES to a tiny cap (e.g. 128 bytes) so sidecar/DB exceeds cap:
        # must not call copyfile and must fail closed to [].
        copy_calls.clear()
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 128, raising=False)
        assert tracker.scan([ROOT]) == []
        assert copy_calls == []
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 16 << 20, raising=False)
    finally:
        if writer is not None:
            writer.close()
        wal_state.close()

    # 2. Oversized database with an active rollback -journal (> 16 MiB):
    # never copies into /tmp; reads directly via ?mode=ro + PRAGMA query_only = ON.
    journal_dir = tmp_path / "codex-oversized-journal"
    j_state = CodexState(journal_dir, with_history=False)
    try:
        j_rp = j_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "j1"}},
                {"timestamp": "2026-12-13T05:02:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "j1"}},
            ],
        )
        j_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), rollout_path=j_rp)
        # Create a non-empty -journal sidecar and set a small copy cap so the DB exceeds the copy cap.
        journal_sidecar = journal_dir / "state_5.sqlite-journal"
        journal_sidecar.write_bytes(b"\x00" * 512)
        copy_calls_j: list[tuple[str, str]] = []
        monkeypatch.setattr(
            native_codex,
            "copy_db_file",
            lambda src, dst, *a, **kw: copy_calls_j.append((str(src), str(dst))),
        )
        monkeypatch.setattr(
            shutil,
            "copyfile",
            lambda src, dst, *a, **kw: copy_calls_j.append((str(src), str(dst))),
        )
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 128, raising=False)
        before_journal = _snapshot_tree_state(journal_dir, allow_sidecars=True)
        j_events = _by_agent(get_adapter("codex").native_agent_tracker(state_dir=journal_dir).scan([ROOT]))
        assert copy_calls_j == []
        assert (j_events[COMPLETED_LOCKED]["event"], j_events[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
        assert _snapshot_tree_state(journal_dir, allow_sidecars=True) == before_journal
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 16 << 20, raising=False)
    finally:
        j_state.close()

    # 3. Live WAL writer closes and unlinks -wal/-shm mid-open in a 0o555 directory:
    # attempt 1 raises sqlite3.OperationalError on ?mode=ro without -shm in 0o555 dir, and
    # attempt 2 cleanly falls back to ?mode=ro&immutable=1 with zero copies.
    race_dir = tmp_path / "codex-wal-close-race"
    r_state = CodexState(race_dir, with_history=False)
    r_writer = None
    try:
        with closing(sqlite3.connect(r_state.state_db)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            con.commit()
        r_rp = r_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "r1"}},
                {"timestamp": "2026-12-13T05:03:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "r1"}},
            ],
        )
        r_writer = sqlite3.connect(r_state.state_db)
        r_writer.execute("PRAGMA wal_autocheckpoint=0")
        r_writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120090, ?, 'gpt-5.4', 'high', 0, '')",
            (COMPLETED_LOCKED, str(r_rp), _spawn_source(ROOT)),
        )
        r_writer.commit()

        real_connect = sqlite3.connect
        connect_uris: list[str] = []

        def mid_open_close_connect(database, *args, **kwargs):
            nonlocal r_writer
            uri_str = str(database)
            connect_uris.append(uri_str)
            if len(connect_uris) == 1 and uri_str.endswith("?mode=ro"):
                # Simulate the live writer checkpointing and closing right before sqlite3.connect(?mode=ro)
                # opens the files, while the directory becomes 0o555 so SQLite cannot recreate -shm.
                assert r_writer is not None
                r_writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                r_writer.close()
                r_writer = None
                race_dir.chmod(0o555)
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", mid_open_close_connect)
        r_events = _by_agent(get_adapter("codex").native_agent_tracker(state_dir=race_dir).scan([ROOT]))
        assert (r_events[COMPLETED_LOCKED]["event"], r_events[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
        assert any(u.endswith("?mode=ro") for u in connect_uris)
        assert any(u.endswith("?mode=ro&immutable=1") for u in connect_uris)
    finally:
        race_dir.chmod(0o755)
        if r_writer is not None:
            r_writer.close()
        r_state.close()


def test_scan_skips_thread_history_when_no_descendants_and_batches_filtered_thread_turns(
    tmp_path, monkeypatch
):
    state_dir = tmp_path / "codex-batched-turns"
    state = CodexState(state_dir)
    try:
        # Seed ROOT and an unrelated thread in state_5.sqlite + thread_turns, with zero descendants of ROOT.
        state.add_thread(ROOT, source="cli")
        state.add_thread("unrelated-worker", source=_spawn_source(OTHER_ROOT))
        state.add_turn("unrelated-worker", status="inProgress", started_at=1797120010)

        real_connect = sqlite3.connect
        connected_targets: list[str] = []
        history_queries: list[str] = []

        def spy_connect(database, *args, **kwargs):
            target = str(database)
            connected_targets.append(target)
            con = real_connect(database, *args, **kwargs)
            if "thread_history_" in target:
                con.set_trace_callback(history_queries.append)
            return con

        monkeypatch.setattr(sqlite3, "connect", spy_connect)
        tracker = get_adapter("codex").native_agent_tracker(state_dir=state_dir)

        # 1. Zero matching descendants -> scan() returns [] WITHOUT opening thread_history_1.sqlite!
        assert tracker.scan([ROOT]) == []
        assert any("state_5.sqlite" in t for t in connected_targets)
        assert not any("thread_history_" in t for t in connected_targets)
        assert history_queries == []

        # Also when project_root filters out all descendants of ROOT, thread_history_1.sqlite is not opened.
        repo_a = tmp_path / "repo-a"
        repo_b = tmp_path / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()
        state.add_thread("foreign-only-child", source=_spawn_source(ROOT), cwd=repo_b)
        state.add_turn("foreign-only-child", status="inProgress", started_at=1797120010)
        connected_targets.clear()
        history_queries.clear()
        assert tracker.scan([ROOT], project_root=repo_a) == []
        assert not any("thread_history_" in t for t in connected_targets)
        assert history_queries == []

        # 2. Seed > 500 matching descendants (1,050 children of ROOT in repo_a) plus 200 unrelated turns.
        descendant_ids = [f"01a26cec-077c-7051-a082-{idx:012d}" for idx in range(1, 1051)]
        with closing(real_connect(state.state_db)) as s_con, closing(real_connect(state.history_db)) as h_con:
            for idx, cid in enumerate(descendant_ids, start=1):
                rp = state.rollout_file(cid)
                s_con.execute(
                    "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
                    "VALUES (?, ?, 1797120000, 1797120090, ?, 'gpt-5.4', 'high', 0, ?)",
                    (cid, str(rp), _spawn_source(ROOT), str(repo_a)),
                )
                h_con.execute(
                    "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
                    "VALUES (?, ?, 1, 'completed', 1797120010, ?)",
                    (cid, f"t-{idx}", 1797120020 + (idx % 30)),
                )
            for idx in range(200):
                h_con.execute(
                    "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
                    "VALUES (?, 'u-1', 1, 'completed', 1797120010, 1797120050)",
                    (f"unrelated-bulk-{idx:04d}",),
                )
            s_con.commit()
            h_con.commit()

        connected_targets.clear()
        history_queries.clear()
        events = _by_agent(tracker.scan([ROOT], project_root=repo_a))
        assert len(events) == 1050
        assert set(events) == set(descendant_ids)
        assert all(ev["event"] == "ended" and ev["reason"] == "completed" for ev in events.values())

        select_queries = [q for q in history_queries if q.lstrip().upper().startswith("SELECT ")]
        assert len(select_queries) == 3  # 1,050 descendants batched in chunks of <= 500 -> 500 + 500 + 50
        assert all("WHERE thread_id IN (" in q for q in select_queries)

        # 3. Corrupt or bad-schema thread_history_1.sqlite still fails closed to [] when descendants exist.
        assert state.history_db is not None
        state.history_db.write_bytes(b"not a valid sqlite database")
        assert tracker.scan([ROOT], project_root=repo_a) == []
    finally:
        state.close()


class _SqliteIoSpy:
    """Capture copy, tempdir, SQLite connection/SQL, and optional file-open calls during scans."""

    def __init__(self, monkeypatch, *, track_opens: bool = False) -> None:
        self.active = False
        self.copy_calls: list[tuple[str, str]] = []
        self.tempdir_calls: list[str] = []
        self.connect_uris: list[str] = []
        self.executed_sql: list[str] = []
        self.opened_paths: list[Path] = []
        self.real_copyfile = shutil.copyfile
        real_copy_db = native_codex.copy_db_file
        self.real_connect = sqlite3.connect
        real_tempdir = tempfile.TemporaryDirectory

        def spy_copyfile(src, dst, *args, **kwargs):
            if self.active:
                self.copy_calls.append((str(src), str(dst)))
            return real_copy_db(src, dst, *args, **kwargs)

        def fail_direct_copyfile(src, dst, *args, **kwargs):
            if self.active:
                self.copy_calls.append((str(src), str(dst)))
                raise AssertionError(f"unexpected direct shutil.copyfile({src}, {dst})")
            return self.real_copyfile(src, dst, *args, **kwargs)

        def spy_tempdir(*args, **kwargs):
            if self.active:
                prefix = str(kwargs.get("prefix", "")) or (str(args[0]) if args else "")
                self.tempdir_calls.append(prefix)
            return real_tempdir(*args, **kwargs)

        def spy_connect(database, *args, **kwargs):
            con = self.real_connect(database, *args, **kwargs)
            if self.active:
                self.connect_uris.append(str(database))
                con.set_trace_callback(self.executed_sql.append)
            return con

        monkeypatch.setattr(native_codex, "copy_db_file", spy_copyfile)
        monkeypatch.setattr(shutil, "copyfile", fail_direct_copyfile)
        monkeypatch.setattr(tempfile, "TemporaryDirectory", spy_tempdir)
        monkeypatch.setattr(sqlite3, "connect", spy_connect)

        if track_opens:
            real_os_open = os.open
            real_path_open = Path.open

            def spy_os_open(path, flags, *args, **kwargs):
                if self.active:
                    try:
                        self.opened_paths.append(Path(os.fspath(path)))
                    except TypeError:
                        pass
                return real_os_open(path, flags, *args, **kwargs)

            def spy_path_open(self_path: Path, *args, **kwargs):
                if self.active:
                    self.opened_paths.append(self_path)
                return real_path_open(self_path, *args, **kwargs)

            monkeypatch.setattr(os, "open", spy_os_open)
            monkeypatch.setattr(Path, "open", spy_path_open)

    def reset(self) -> None:
        self.copy_calls.clear()
        self.tempdir_calls.clear()
        self.connect_uris.clear()
        self.executed_sql.clear()
        self.opened_paths.clear()

    def run(self, fn):
        self.reset()
        self.active = True
        try:
            return fn()
        finally:
            self.active = False


def test_symlinked_sqlite_sidecars_fail_closed_without_copy_or_target_mutation(
    tmp_path, monkeypatch
):
    import agroute.native_codex as native_codex

    targets_dir = tmp_path / "external-targets"
    targets_dir.mkdir()
    spy = _SqliteIoSpy(monkeypatch, track_opens=True)

    def _file_stamp(path: Path) -> tuple[int, int, int, str]:
        st = path.lstat()
        return (st.st_mode, st.st_size, st.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())

    def _assert_rejected_cleanly(state_dir: Path, db_path: Path, sidecar: Path, target: Path) -> None:
        target_before = _file_stamp(target)

        def _probe() -> None:
            assert native_codex._sqlite_state_fingerprint(db_path) is None
            assert (
                native_codex._query_sqlite_zero_write(
                    db_path, lambda con: con.execute("SELECT 1").fetchall()
                )
                is None
            )
            assert get_adapter("codex").native_agent_tracker(state_dir=state_dir).scan([ROOT]) == []

        spy.run(_probe)
        assert spy.copy_calls == []
        assert spy.tempdir_calls == []
        assert not any(db_path.name in uri for uri in spy.connect_uris)
        assert sidecar not in spy.opened_paths
        assert target not in spy.opened_paths
        assert _file_stamp(target) == target_before

    # 1. state_5.sqlite live WAL with regular active -wal (> 0 bytes) and symlinked -shm
    # pointing to a real -shm file -> rejected by _sqlite_state_fingerprint(), never enters ?mode=ro.
    wal_dir = tmp_path / "codex-sym-state-wal"
    wal_state = CodexState(wal_dir, with_history=False)
    wal_writer = None
    try:
        with closing(spy.real_connect(wal_state.state_db)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            con.commit()
        rp = wal_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"timestamp": "2026-12-13T05:01:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        wal_writer = spy.real_connect(wal_state.state_db)
        wal_writer.execute("PRAGMA wal_autocheckpoint=0")
        wal_writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120090, ?, 'gpt-5.4', 'high', 0, '')",
            (COMPLETED_LOCKED, str(rp), _spawn_source(ROOT)),
        )
        wal_writer.commit()

        state_wal = wal_dir / "state_5.sqlite-wal"
        state_shm = wal_dir / "state_5.sqlite-shm"
        assert state_wal.stat().st_size > 0
        assert state_shm.is_file()

        real_shm = targets_dir / "real-state.shm"
        state_shm.replace(real_shm)
        os.symlink(real_shm, state_shm)
        assert not state_wal.is_symlink() and state_wal.stat().st_size > 0
        assert state_shm.is_symlink()

        before_shm_tree = _snapshot_tree_state(wal_dir, allow_sidecars=True)
        _assert_rejected_cleanly(wal_dir, wal_state.state_db, state_shm, real_shm)
        assert _snapshot_tree_state(wal_dir, allow_sidecars=True) == before_shm_tree

        # Control: regular -shm allows in-place ?mode=ro read with zero copy calls.
        state_shm.unlink()
        spy.real_copyfile(real_shm, state_shm)
        ctrl_events = _by_agent(
            spy.run(lambda: get_adapter("codex").native_agent_tracker(state_dir=wal_dir).scan([ROOT]))
        )
        assert (ctrl_events[COMPLETED_LOCKED]["event"], ctrl_events[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
        assert spy.copy_calls == []

        # 2. state_5.sqlite with symlinked -wal (both with regular -shm present and without -shm).
        real_wal = targets_dir / "real-state.wal"
        state_wal.replace(real_wal)
        os.symlink(real_wal, state_wal)
        _assert_rejected_cleanly(wal_dir, wal_state.state_db, state_wal, real_wal)

        state_shm.unlink()
        _assert_rejected_cleanly(wal_dir, wal_state.state_db, state_wal, real_wal)

        # Control: restoring regular -wal reads the uncheckpointed row cleanly.
        state_wal.unlink()
        spy.real_copyfile(real_wal, state_wal)
        wal_ctrl = _by_agent(get_adapter("codex").native_agent_tracker(state_dir=wal_dir).scan([ROOT]))
        assert (wal_ctrl[COMPLETED_LOCKED]["event"], wal_ctrl[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
    finally:
        if wal_writer is not None:
            wal_writer.close()
        wal_state.close()

    # 3. state_5.sqlite with symlinked rollback -journal pointing to a real PERSIST -journal file.
    j_dir = tmp_path / "codex-sym-state-journal"
    j_state = CodexState(j_dir, with_history=False)
    try:
        j_rp = j_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "j1"}},
                {"timestamp": "2026-12-13T05:02:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "j1"}},
            ],
        )
        j_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), rollout_path=j_rp)
        with closing(spy.real_connect(j_state.state_db)) as con:
            assert con.execute("PRAGMA journal_mode=PERSIST").fetchone()[0].lower() == "persist"
            con.execute("UPDATE threads SET updated_at = 1797120095 WHERE id = ?", (COMPLETED_LOCKED,))
            con.commit()

        state_journal = j_dir / "state_5.sqlite-journal"
        assert state_journal.is_file() and state_journal.stat().st_size > 0
        real_journal = targets_dir / "real-state.journal"
        state_journal.replace(real_journal)
        os.symlink(real_journal, state_journal)
        _assert_rejected_cleanly(j_dir, j_state.state_db, state_journal, real_journal)

        state_journal.unlink()
        spy.real_copyfile(real_journal, state_journal)
        j_ctrl = _by_agent(get_adapter("codex").native_agent_tracker(state_dir=j_dir).scan([ROOT]))
        assert (j_ctrl[COMPLETED_LOCKED]["event"], j_ctrl[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
    finally:
        j_state.close()

    # 4. thread_history_1.sqlite with symlinked -shm, -wal, and -journal while state_5.sqlite is clean.
    h_dir = tmp_path / "codex-sym-history"
    h_state = CodexState(h_dir)
    h_writer = None
    try:
        assert h_state.history_db is not None
        # Empty rollout ensures rollout fallback cannot mask a rejected history DB.
        h_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), rollout_records=[])
        with closing(spy.real_connect(h_state.history_db)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            con.commit()
        h_writer = spy.real_connect(h_state.history_db)
        h_writer.execute("PRAGMA wal_autocheckpoint=0")
        h_writer.execute(
            "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status, started_at, completed_at) "
            "VALUES (?, 'h1', 1, 'completed', 1797120010, 1797120055)",
            (COMPLETED_LOCKED,),
        )
        h_writer.commit()

        hist_wal = h_dir / "thread_history_1.sqlite-wal"
        hist_shm = h_dir / "thread_history_1.sqlite-shm"
        assert hist_wal.stat().st_size > 0 and hist_shm.is_file()

        real_h_shm = targets_dir / "real-hist.shm"
        hist_shm.replace(real_h_shm)
        os.symlink(real_h_shm, hist_shm)
        _assert_rejected_cleanly(h_dir, h_state.history_db, hist_shm, real_h_shm)
        hist_shm.unlink()
        spy.real_copyfile(real_h_shm, hist_shm)

        real_h_wal = targets_dir / "real-hist.wal"
        hist_wal.replace(real_h_wal)
        os.symlink(real_h_wal, hist_wal)
        _assert_rejected_cleanly(h_dir, h_state.history_db, hist_wal, real_h_wal)
        hist_wal.unlink()
        spy.real_copyfile(real_h_wal, hist_wal)

        h_wal_ctrl = _by_agent(get_adapter("codex").native_agent_tracker(state_dir=h_dir).scan([ROOT]))
        assert (h_wal_ctrl[COMPLETED_LOCKED]["event"], h_wal_ctrl[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
        h_writer.close()
        h_writer = None

        with closing(spy.real_connect(h_state.history_db)) as con:
            assert con.execute("PRAGMA journal_mode=PERSIST").fetchone()[0].lower() == "persist"
            con.execute("UPDATE thread_turns SET completed_at = 1797120058 WHERE thread_id = ?", (COMPLETED_LOCKED,))
            con.commit()
        hist_journal = h_dir / "thread_history_1.sqlite-journal"
        assert hist_journal.is_file() and hist_journal.stat().st_size > 0
        real_h_journal = targets_dir / "real-hist.journal"
        hist_journal.replace(real_h_journal)
        os.symlink(real_h_journal, hist_journal)
        _assert_rejected_cleanly(h_dir, h_state.history_db, hist_journal, real_h_journal)
    finally:
        if h_writer is not None:
            h_writer.close()
        h_state.close()


def test_oversized_sidecars_with_small_main_db_respect_snapshot_cap(tmp_path, monkeypatch):
    import agroute.native_codex as native_codex

    isolated_tmp = tmp_path / "isolated-tmp"
    isolated_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(isolated_tmp))
    spy = _SqliteIoSpy(monkeypatch)

    # 1. Small main DB (<= cap) + oversized active -wal (> cap) without -shm:
    # NEVER calls shutil.copyfile or creates agroute-codex-ro-* temp dirs, and fails closed cleanly.
    wal_dir = tmp_path / "codex-oversized-wal-sidecar"
    wal_state = CodexState(wal_dir, with_history=False)
    writer = None
    try:
        with closing(spy.real_connect(wal_state.state_db)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            con.commit()
        rp = wal_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "w1"}},
                {"timestamp": "2026-12-13T05:01:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "w1"}},
            ],
        )
        writer = spy.real_connect(wal_state.state_db)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120090, ?, 'gpt-5.4', 'high', 0, '')",
            (COMPLETED_LOCKED, str(rp), _spawn_source(ROOT)),
        )
        writer.commit()
        for step in range(25):
            writer.execute(
                "UPDATE threads SET updated_at = ? WHERE id = ?",
                (1797120091 + step, COMPLETED_LOCKED),
            )
            writer.commit()

        shm_path = wal_dir / "state_5.sqlite-shm"
        wal_path = wal_dir / "state_5.sqlite-wal"
        shm_path.unlink()
        assert not shm_path.exists()
        db_size = wal_state.state_db.stat().st_size
        wal_size = wal_path.stat().st_size
        assert db_size < wal_size

        tracker = get_adapter("codex").native_agent_tracker(state_dir=wal_dir)

        def _assert_oversized_wal_fails_closed() -> None:
            assert (
                wal_state.state_db.stat().st_size
                <= native_codex._MAX_SQLITE_SNAPSHOT_COPY_BYTES
                < wal_path.stat().st_size
            )
            before_tree = _snapshot_tree_state(wal_dir, allow_sidecars=True)

            def _probe() -> None:
                assert (
                    native_codex._query_sqlite_zero_write(
                        wal_state.state_db, lambda con: con.execute("SELECT id FROM threads").fetchall()
                    )
                    is None
                )
                assert tracker.scan([ROOT]) == []

            spy.run(_probe)
            assert spy.copy_calls == []
            assert spy.tempdir_calls == []
            assert list(isolated_tmp.iterdir()) == []
            assert spy.connect_uris == []
            assert not shm_path.exists()
            assert _snapshot_tree_state(wal_dir, allow_sidecars=True) == before_tree

        # 1a. Monkeypatched cap between db_size and wal_size (db_size <= cap < sidecars_size).
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", db_size, raising=False)
        _assert_oversized_wal_fails_closed()

        # 1b. Control: restoring cap to 16 MiB (both db_size and wal_size <= cap) reads via bounded copy.
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 16 << 20, raising=False)
        wal_ctrl = _by_agent(spy.run(lambda: tracker.scan([ROOT])))
        assert (wal_ctrl[COMPLETED_LOCKED]["event"], wal_ctrl[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
        assert len(spy.copy_calls) == 2
        assert spy.tempdir_calls == ["agroute-codex-ro-"]
        assert not shm_path.exists()

        # 1c. Real default 16 MiB cap with sparse-extended -wal > 16 MiB while db_size <= 16 MiB.
        os.truncate(wal_path, (16 << 20) + 65536)
        _assert_oversized_wal_fails_closed()
    finally:
        if writer is not None:
            writer.close()
        wal_state.close()

    # 2. Small main DB (<= cap) + oversized active rollback -journal (> cap):
    # NEVER calls shutil.copyfile or creates agroute-codex-ro-* temp dirs, and opens directly via
    # ?mode=ro + PRAGMA query_only = ON so rows remain readable cleanly.
    journal_dir = tmp_path / "codex-oversized-journal-sidecar"
    j_state = CodexState(journal_dir, with_history=False)
    try:
        j_rp = j_state.write_rollout(
            COMPLETED_LOCKED,
            [
                {"timestamp": "2026-12-13T05:00:00Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "j1"}},
                {"timestamp": "2026-12-13T05:02:00Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "j1"}},
            ],
        )
        j_state.add_thread(COMPLETED_LOCKED, source=_spawn_source(ROOT), rollout_path=j_rp)
        with closing(spy.real_connect(j_state.state_db)) as con:
            assert con.execute("PRAGMA journal_mode=PERSIST").fetchone()[0].lower() == "persist"
            con.execute("UPDATE threads SET updated_at = 1797120095 WHERE id = ?", (COMPLETED_LOCKED,))
            con.commit()
            con.execute("VACUUM")

        journal_path = journal_dir / "state_5.sqlite-journal"
        assert journal_path.is_file()
        j_db_size = j_state.state_db.stat().st_size
        j_size = journal_path.stat().st_size
        assert j_db_size < j_size

        j_tracker = get_adapter("codex").native_agent_tracker(state_dir=journal_dir)
        expected_uri = f"{j_state.state_db.resolve().as_uri()}?mode=ro"

        def _assert_oversized_journal_reads_directly() -> None:
            assert (
                j_state.state_db.stat().st_size
                <= native_codex._MAX_SQLITE_SNAPSHOT_COPY_BYTES
                < journal_path.stat().st_size
            )
            before_tree = _snapshot_tree_state(journal_dir, allow_sidecars=True)

            def _probe() -> tuple[list[tuple], dict[str, dict]]:
                rows = native_codex._query_sqlite_zero_write(
                    j_state.state_db, lambda con: con.execute("SELECT id FROM threads").fetchall()
                )
                return rows, _by_agent(j_tracker.scan([ROOT]))

            direct_rows, j_events = spy.run(_probe)
            assert direct_rows == [(COMPLETED_LOCKED,)]
            assert (j_events[COMPLETED_LOCKED]["event"], j_events[COMPLETED_LOCKED]["reason"]) == (
                "ended",
                "completed",
            )
            assert spy.copy_calls == []
            assert spy.tempdir_calls == []
            assert list(isolated_tmp.iterdir()) == []
            assert spy.connect_uris == [expected_uri, expected_uri]
            assert spy.executed_sql.count("PRAGMA query_only = ON") == 2
            assert _snapshot_tree_state(journal_dir, allow_sidecars=True) == before_tree

        # 2a. Monkeypatched cap between j_db_size and j_size (db_size <= cap < sidecars_size).
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", j_db_size, raising=False)
        _assert_oversized_journal_reads_directly()

        # 2b. Control: restoring cap to 16 MiB (both j_db_size and j_size <= cap) uses bounded snapshot copy.
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 16 << 20, raising=False)
        j_ctrl = _by_agent(spy.run(lambda: j_tracker.scan([ROOT])))
        assert (j_ctrl[COMPLETED_LOCKED]["event"], j_ctrl[COMPLETED_LOCKED]["reason"]) == (
            "ended",
            "completed",
        )
        assert len(spy.copy_calls) == 2
        assert spy.tempdir_calls == ["agroute-codex-ro-"]

        # 2c. Real default 16 MiB cap with sparse-extended -journal > 16 MiB while j_db_size <= 16 MiB.
        os.truncate(journal_path, (16 << 20) + 4096)
        _assert_oversized_journal_reads_directly()
    finally:
        j_state.close()
