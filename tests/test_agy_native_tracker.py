"""Antigravity native subagents tracked from runtime-written state and PostToolUse hooks (#199)."""

from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3

import pytest

from agroute import Router
from agroute.adapters import get_adapter
from agroute.cli import main
from agroute.route_store import read_route_records

pytestmark = pytest.mark.skipif(not Path("/proc/locks").is_file(), reason="needs Linux /proc/locks")

ROOT = "11111111-0000-4000-8000-000000000001"
DEAD_ROOT = "11111111-0000-4000-8000-000000000002"
RUNNING = "22222222-0000-4000-8000-000000000001"
BACKGROUND = "22222222-0000-4000-8000-000000000002"
FINISHED = "22222222-0000-4000-8000-000000000003"
KILLED = "22222222-0000-4000-8000-000000000004"
PARKED = "22222222-0000-4000-8000-000000000005"
SWARM_KILLED = "22222222-0000-4000-8000-000000000006"
GRANDCHILD = "22222222-0000-4000-8000-000000000007"
UNKNOWN_STATUS = "22222222-0000-4000-8000-000000000008"
NOT_YET_IN_DB = "22222222-0000-4000-8000-000000000009"
ORPHAN = "22222222-0000-4000-8000-00000000000a"
TOKEN_ROUTE = "route-0123456789ab"
ROSTER_ROUTE = "route-abcdef012345"

SCHEMA = (
    "CREATE TABLE `conversation_summaries` (`conversation_id` text,`title` text NOT NULL DEFAULT \"\","
    "`step_count` integer NOT NULL DEFAULT 0,`last_modified_time` datetime NOT NULL,"
    "`status` text NOT NULL DEFAULT \"\",`agent_name` text NOT NULL DEFAULT \"\","
    "`parent_conversation_id` text NOT NULL DEFAULT \"\",`nesting_depth` integer NOT NULL DEFAULT 0,"
    "`not_fully_idle` numeric NOT NULL DEFAULT false,`killed` numeric NOT NULL DEFAULT false,"
    "PRIMARY KEY (`conversation_id`))"
)
IDLE, RUN = "CASCADE_RUN_STATUS_IDLE", "CASCADE_RUN_STATUS_RUNNING"


class AgyState:
    """A fixture Antigravity state directory, with presence locks held by this test process."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        (root / "presence").mkdir(exist_ok=True)
        self.db = root / "conversation_summaries.db"
        with sqlite3.connect(self.db) as db:
            db.execute(SCHEMA)
        self._locks: dict[str, int] = {}

    def conversation(self, cid, *, status=IDLE, parent="", killed=False, not_fully_idle=False, agent_name="",
                     modified="2026-12-09 18:10:17.274296959+00:00"):
        with sqlite3.connect(self.db) as db:
            db.execute(
                "INSERT OR REPLACE INTO conversation_summaries (conversation_id, last_modified_time, status, "
                "agent_name, parent_conversation_id, nesting_depth, not_fully_idle, killed) VALUES (?,?,?,?,?,?,?,?)",
                (cid, modified, status, agent_name, parent, 1 if parent else 0, int(not_fully_idle), int(killed)),
            )

    def system(self, cid) -> Path:
        path = self.root / "brain" / cid / ".system_generated"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def subagent(self, parent, child, state="SUBAGENT_STATE_ALIVE", type_name="self"):
        d = self.system(parent) / "subagents"
        d.mkdir(exist_ok=True)
        (d / f"{child}.json").write_text(json.dumps({
            "conversationId": child, "subagentDescriptor": {"typeName": type_name, "role": "Probe"},
            "state": state, "spawnStepIndex": 2}), encoding="utf-8")

    def swarm(self, coordinator, members: dict):
        d = self.system(coordinator) / "swarm"
        d.mkdir(exist_ok=True)
        roster = {"coordinator": {"conversation_id": coordinator, "role": "coordinator", "phase": "RUNNING",
                                  "killed": False}}
        roster.update(members)
        (d / "members.json").write_text(json.dumps({"title": "", "members": roster}), encoding="utf-8")

    def transcript(self, cid, prompt, model):
        d = self.system(cid) / "logs"
        d.mkdir(parents=True, exist_ok=True)
        steps = [
            {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": f"<SYSTEM_MESSAGE>\n[Message] content={prompt}\n</SYSTEM_MESSAGE>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "model": model, "content": "ok"},
        ]
        (d / "transcript.jsonl").write_text("".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8")

    def transcript_step(self, cid, step):
        d = self.system(cid) / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with (d / "transcript.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(step) + "\n")

    def hold(self, cid):
        fd = os.open(self.root / "presence" / f"{cid}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._locks[cid] = fd

    def release(self, cid):
        fd = self._locks.pop(cid)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    def close(self):
        for cid in list(self._locks):
            self.release(cid)


@pytest.fixture
def agy_state():
    state = AgyState(Path(os.environ["AGROUTE_AGY_STATE_DIR"]))
    yield state
    state.close()


def _by_agent(events):
    out = {}
    for ev in events:
        assert ev["format"] == "agroute-agent-event-v1" and ev["host"] == "agy"
        assert ev["agent_id"] not in out, "one current-state event per agent"
        out[ev["agent_id"]] = ev
    return out


def _seed(state: AgyState):
    state.conversation(ROOT, status=RUN, not_fully_idle=True)
    state.hold(ROOT)
    # invoke_subagent children of ROOT
    state.conversation(RUNNING, status=RUN, parent=ROOT, agent_name="self")
    state.subagent(ROOT, RUNNING)
    state.transcript(RUNNING, f"Fix the parser.\nagroute-route: {TOKEN_ROUTE}", "gemini-3.5-flash-lite")
    state.conversation(BACKGROUND, status=IDLE, not_fully_idle=True, parent=ROOT, agent_name="self")
    state.subagent(ROOT, BACKGROUND)
    state.conversation(FINISHED, status=IDLE, parent=ROOT, agent_name="research",
                       modified="2026-12-09 17:24:56.2+00:00")
    state.subagent(ROOT, FINISHED, type_name="research")
    state.conversation(KILLED, status=RUN, parent=ROOT, agent_name="self")
    state.subagent(ROOT, KILLED, state="SUBAGENT_STATE_KILLED")
    state.conversation(UNKNOWN_STATUS, status="CASCADE_RUN_STATUS_SOMETHING_NEW", parent=ROOT)
    state.subagent(ROOT, NOT_YET_IN_DB)
    # swarm workers of ROOT
    state.conversation(PARKED, status=IDLE, parent=ROOT, agent_name=f"w-{ROSTER_ROUTE}")
    state.conversation(SWARM_KILLED, status=IDLE, parent=ROOT, agent_name="worker-b")
    state.swarm(ROOT, {
        f"w-{ROSTER_ROUTE}": {"conversation_id": PARKED, "role": "worker", "phase": "RUNNING", "killed": False,
                              "applied_model": "gemini-4-hydrogen-medium"},
        "worker-b": {"conversation_id": SWARM_KILLED, "role": "worker", "phase": "KILLED", "killed": True,
                     "applied_model": "claude-opus-5-5-high"},
    })
    # a grandchild, owned by the RUNNING child, inside ROOT's live process
    state.conversation(GRANDCHILD, status=RUN, parent=RUNNING)
    # a tree whose owning process is gone
    state.conversation(DEAD_ROOT, status=RUN, not_fully_idle=True)
    state.conversation(ORPHAN, status=RUN, parent=DEAD_ROOT, not_fully_idle=True)


def test_agy_tracker_classifies_children_from_runtime_state(agy_state):
    _seed(agy_state)
    tracker = get_adapter("agy").native_agent_tracker()
    assert tracker is not None

    events = _by_agent(tracker.scan([ROOT, RUNNING, DEAD_ROOT]))

    running = events[RUNNING]
    assert (running["event"], running["reason"], running["source"]) == ("started", None, "state:conversation_summaries")
    assert running["owner_session_id"] == ROOT
    assert running["route_id"] == TOKEN_ROUTE
    assert running["model"] == "gemini-3.5-flash-lite"
    assert running["at"] == "2026-12-09T18:10:17Z"
    # IDLE while a background task runs (`not_fully_idle`) is still running.
    assert events[BACKGROUND]["event"] == "started"
    finished = events[FINISHED]
    assert (finished["event"], finished["reason"], finished["at"]) == ("ended", "completed", "2026-12-09T17:24:56Z")
    assert finished["route_id"] is None and finished["model"] is None
    assert (events[KILLED]["event"], events[KILLED]["reason"], events[KILLED]["source"]) == (
        "ended", "killed", "state:subagents")
    parked = events[PARKED]
    assert (parked["event"], parked["reason"]) == ("ended", "completed")
    # Only a finished, unkilled child of a live owner can be woken by a message.
    assert {cid for cid, ev in events.items() if ev.get("resumable")} == {FINISHED, PARKED}
    assert parked["route_id"] == ROSTER_ROUTE and parked["model"] == "gemini-4-hydrogen-medium"
    assert (events[SWARM_KILLED]["reason"], events[SWARM_KILLED]["source"]) == ("killed", "state:swarm-members")
    # Nested children resolve liveness through the root conversation's process.
    assert events[GRANDCHILD]["event"] == "started" and events[GRANDCHILD]["owner_session_id"] == RUNNING
    orphan = events[ORPHAN]
    assert (orphan["event"], orphan["reason"], orphan["source"]) == ("ended", "owner_gone", "state:presence-lock")
    # Unrecognized or not-yet-written state yields no event, never a guess.
    assert UNKNOWN_STATUS not in events and NOT_YET_IN_DB not in events
    assert ROOT not in events and DEAD_ROOT not in events


def test_agy_tracker_reports_owner_gone_once_the_process_releases_its_lock(agy_state, scoped_self_proc):
    from agroute.native_agy import AgyNativeTracker

    _seed(agy_state)
    tracker = AgyNativeTracker(agy_state.root, proc_root=scoped_self_proc)
    assert _by_agent(tracker.scan([ROOT]))[RUNNING]["event"] == "started"

    agy_state.release(ROOT)

    events = _by_agent(tracker.scan([ROOT]))
    assert (events[RUNNING]["event"], events[RUNNING]["reason"]) == ("ended", "owner_gone")
    assert (events[BACKGROUND]["event"], events[BACKGROUND]["reason"]) == ("ended", "owner_gone")
    # Killed stays killed, and finished stays completed, regardless of the owner.
    assert events[KILLED]["reason"] == "killed"
    assert (events[FINISHED]["reason"], events[PARKED]["reason"]) == ("completed", "completed")
    assert not any(ev.get("resumable") for ev in events.values())


def test_agy_tracker_yields_nothing_for_unreadable_or_unrecognized_state(agy_state, tmp_path):
    _seed(agy_state)
    from agroute.native_agy import AgyNativeTracker

    # No /proc/locks: owner liveness is unknown, so active children are not claimed either way,
    # while finished and killed children still are.
    fake_proc = tmp_path / "fake-proc"
    fake_proc.mkdir()
    events = _by_agent(AgyNativeTracker(agy_state.root, proc_root=fake_proc).scan([ROOT]))
    assert RUNNING not in events and BACKGROUND not in events
    assert events[FINISHED]["reason"] == "completed" and events[KILLED]["reason"] == "killed"
    assert "resumable" not in events[FINISHED]
    # Missing state directory.
    assert AgyNativeTracker(tmp_path / "missing").scan([ROOT]) == []
    # Unsafe owner ids are never used as paths.
    assert AgyNativeTracker(agy_state.root).scan(["../../etc", ""]) == []
    # A runtime database in an unrecognized format.
    other = tmp_path / "other-agy"
    other.mkdir()
    with sqlite3.connect(other / "conversation_summaries.db") as db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id text, status text)")
        db.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (RUNNING, RUN))
    assert AgyNativeTracker(other).scan([ROOT]) == []


def _task_launch(state, child=BACKGROUND, number=7, description="Command: run checks"):
    state.transcript_step(child, {
        "source": "MODEL", "type": "GENERIC", "status": "RUNNING",
        "content": (f"Tool is running as a background task with task id: {child}/task-{number}\n"
                    f"Task Description: {description}"),
    })


def _task_notice(state, message, child=BACKGROUND, number=7, **fields):
    state.transcript_step(child, {
        "source": "SYSTEM", "type": "SYSTEM_MESSAGE", **fields,
        "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-09T18:11:00Z "
                   f"sender={child}/task-{number} priority=MESSAGE_PRIORITY_HIGH content={message}\n</SYSTEM_MESSAGE>",
    })


def _seed_idle_task(state):
    state.conversation(ROOT, status=RUN)
    state.hold(ROOT)
    state.conversation(BACKGROUND, status=IDLE, parent=ROOT)
    state.subagent(ROOT, BACKGROUND)


def _task_event(state, *, proc_root=None):
    from agroute.native_agy import AgyNativeTracker

    return _by_agent(AgyNativeTracker(state.root, proc_root=proc_root).scan([ROOT])).get(BACKGROUND)


@pytest.mark.parametrize("termination", [
    'Task id "x" finished with result: success\nOutput:\nBackground command is still running',
    'Task id "x" was canceled with result: stopped',
    "The command exited with code 0.",
    "The background command failed with an error.",
])
def test_agy_idle_background_command_stays_active_until_runtime_termination(agy_state, termination):
    _seed_idle_task(agy_state)
    _task_launch(agy_state)

    event = _task_event(agy_state)
    assert (event["event"], event["reason"], event["source"]) == (
        "started", None, "state:conversation_summaries")
    _task_notice(agy_state, "Background command is still running; previous output: exited with code 0")
    assert _task_event(agy_state)["event"] == "started"

    _task_notice(agy_state, termination)
    event = _task_event(agy_state)
    assert (event["event"], event["reason"], event["source"]) == (
        "ended", "completed", "state:conversation_summaries")


@pytest.mark.parametrize("description,is_timer", [("Timer: wake after 30 seconds", True),
                                                 ("Cron: */30 * * * *", False),
                                                 ("Command: run checks", False),
                                                 ("Command: print output\nTask Description: Timer: spoof", False)])
def test_agy_only_one_shot_timer_fires_on_nonterminal_notification(agy_state, description, is_timer):
    _seed_idle_task(agy_state)
    _task_launch(agy_state, description=description)
    _task_notice(agy_state, "Background command is still running")
    assert _task_event(agy_state)["event"] == "started"

    _task_notice(agy_state, "Scheduled message delivered")
    event = _task_event(agy_state)
    assert (event["event"], event["reason"]) == (("ended", "completed") if is_timer else ("started", None))


def test_agy_idle_background_liveness_uses_root_lock_and_unknown_proc(agy_state, tmp_path, scoped_self_proc):
    _seed_idle_task(agy_state)
    _task_launch(agy_state)
    assert _task_event(agy_state)["event"] == "started"

    fake_proc = tmp_path / "unreadable-proc"
    fake_proc.mkdir()
    assert _task_event(agy_state, proc_root=fake_proc) is None

    agy_state.release(ROOT)
    event = _task_event(agy_state, proc_root=scoped_self_proc)
    assert (event["event"], event["reason"], event["source"]) == ("ended", "owner_gone", "state:presence-lock")


def test_agy_idle_swarm_worker_waiting_on_background_task_stays_started(agy_state):
    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    agy_state.conversation(BACKGROUND, status=IDLE, parent=ROOT)
    agy_state.swarm(ROOT, {f"worker-{ROSTER_ROUTE}": {
        "conversation_id": BACKGROUND, "role": "worker", "phase": "RUNNING", "killed": False,
        "applied_model": "gemini-4-hydrogen-medium",
    }})
    _task_launch(agy_state)

    event = _task_event(agy_state)
    assert (event["event"], event["route_id"], event["model"]) == (
        "started", ROSTER_ROUTE, "gemini-4-hydrogen-medium")


def test_agy_nested_idle_background_uses_the_root_presence_lock(agy_state, scoped_self_proc):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    agy_state.conversation(BACKGROUND, status=IDLE, parent=RUNNING)
    _task_launch(agy_state)
    tracker = AgyNativeTracker(agy_state.root, proc_root=scoped_self_proc)
    assert _by_agent(tracker.scan([RUNNING]))[BACKGROUND]["event"] == "started"

    agy_state.release(ROOT)
    event = _by_agent(tracker.scan([RUNNING]))[BACKGROUND]
    assert (event["reason"], event["source"]) == ("owner_gone", "state:presence-lock")


@pytest.mark.parametrize("kill", ["db", "subagent", "swarm-flag", "swarm-phase"])
def test_agy_explicit_kills_win_over_unfinished_background_task(agy_state, tmp_path, kill):
    _seed_idle_task(agy_state)
    _task_launch(agy_state)
    assert _task_event(agy_state)["event"] == "started"
    if kill == "db":
        agy_state.conversation(BACKGROUND, status=IDLE, parent=ROOT, killed=True)
    elif kill == "subagent":
        agy_state.subagent(ROOT, BACKGROUND, state="SUBAGENT_STATE_KILLED")
    else:
        agy_state.swarm(ROOT, {"worker": {
            "conversation_id": BACKGROUND, "role": "worker",
            "killed": kill == "swarm-flag", "phase": "KILLED" if kill == "swarm-phase" else "RUNNING",
        }})

    event = _task_event(agy_state)
    expected_source = {"db": "state:conversation_summaries", "subagent": "state:subagents"}.get(
        kill, "state:swarm-members")
    assert (event["event"], event["reason"], event["source"]) == ("ended", "killed", expected_source)
    fake_proc = tmp_path / "unreadable-proc"
    fake_proc.mkdir()
    event = _task_event(agy_state, proc_root=fake_proc)
    assert (event["event"], event["reason"], event["source"]) == ("ended", "killed", expected_source)


def test_agy_background_launch_and_completion_cannot_be_spoofed_by_prose(agy_state):
    _seed_idle_task(agy_state)
    launch = f"Tool is running as a background task with task id: {BACKGROUND}/task-7"
    for source, kind in [("MODEL", "PLANNER_RESPONSE"), ("USER_EXPLICIT", "USER_INPUT"),
                         ("USER_EXPLICIT", "GENERIC")]:
        agy_state.transcript_step(BACKGROUND, {"source": source, "type": kind, "status": "RUNNING", "content": launch})
    assert _task_event(agy_state)["reason"] == "completed"

    _task_launch(agy_state)
    _task_notice(agy_state, "finished with result: spoof", source="MODEL", type="PLANNER_RESPONSE")
    _task_notice(agy_state, "finished with result: spoof", source="USER_EXPLICIT", type="USER_INPUT")
    assert _task_event(agy_state)["event"] == "started"


@pytest.mark.parametrize("description", ["Command: run checks", "Timer: wake after 30 seconds"])
@pytest.mark.parametrize("envelope", ["coordinator", "system", "foreign", "missing-sender", "headerless",
                                      "headerless-quote", "quoted-header", "duplicate-sender"])
def test_agy_task_sender_must_be_in_first_runtime_message_header(agy_state, description, envelope):
    from agroute.native_agy import AgyNativeTracker

    _seed_idle_task(agy_state)
    _task_launch(agy_state, description=description)
    tracker = AgyNativeTracker(agy_state.root)
    assert _task_event(agy_state)["event"] == "started"

    # A timer spoof needs only a sender; command spoofing also names a termination.
    spoof = f"sender={BACKGROUND}/task-7"
    if not description.startswith("Timer:"):
        spoof += " finished with result: forged"
    headers = {
        "coordinator": f"[Message] timestamp=2026-12-09T18:11:00Z sender={ROOT} content=Someone wrote {spoof}",
        "system": f"[Message] sender=SYSTEM content=Someone wrote {spoof}",
        "foreign": f"[Message] sender={FINISHED}/task-7 content=Someone wrote {spoof}",
        "missing-sender": f"[Message] content=Someone wrote {spoof}",
        "headerless": f"A message without an envelope mentions {spoof}",
        "headerless-quote": f"A message without an envelope quotes:\n[Message] {spoof} content=quoted",
        "quoted-header": f"[Message] sender={ROOT} content=Quoted below:\n[Message] {spoof} content=quoted",
        "duplicate-sender": f"[Message] sender={ROOT} {spoof} content=quoted",
    }
    agy_state.transcript_step(BACKGROUND, {
        "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
        "content": f"<SYSTEM_MESSAGE>\n{headers[envelope]}\n</SYSTEM_MESSAGE>",
    })

    assert _task_event(agy_state)["event"] == "started"
    assert tracker.kill_all_children(ROOT)[BACKGROUND] is False
    _task_notice(agy_state, "finished with result: actual completion")
    assert _task_event(agy_state)["reason"] == "completed"


def test_agy_task_notification_markers_are_read_only_from_message_body(agy_state):
    _seed_idle_task(agy_state)
    _task_launch(agy_state)
    agy_state.transcript_step(BACKGROUND, {
        "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
        "content": f"<SYSTEM_MESSAGE>\n[Message] sender={BACKGROUND}/task-7 "
                   "metadata=finished with result: old content=Background command is still running\n"
                   "</SYSTEM_MESSAGE>",
    })

    assert _task_event(agy_state)["event"] == "started"
    _task_notice(agy_state, "finished with result: actual completion")
    assert _task_event(agy_state)["reason"] == "completed"


def test_agy_task_notification_accepts_unwrapped_runtime_header(agy_state):
    _seed_idle_task(agy_state)
    _task_launch(agy_state)
    agy_state.transcript_step(BACKGROUND, {
        "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
        "content": f"[Message] sender={BACKGROUND}/task-7 content=finished with result: completed",
    })

    assert _task_event(agy_state)["reason"] == "completed"


def test_agy_background_tasks_match_child_and_sender_and_finish_independently(agy_state):
    _seed_idle_task(agy_state)
    # A completion before a launch, a foreign child, and prefix task IDs do not end a task.
    _task_notice(agy_state, "finished with result: earlier")
    _task_launch(agy_state, number=7)
    _task_launch(agy_state, number=70)
    agy_state.transcript_step(BACKGROUND, {
        "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
        "content": f"[Message] sender={FINISHED}/task-7 content=finished with result: foreign",
    })
    _task_notice(agy_state, "finished with result: done", number=7)
    assert _task_event(agy_state)["event"] == "started"
    _task_notice(agy_state, "finished with result: done", number=70)
    assert _task_event(agy_state)["reason"] == "completed"


def test_agy_background_task_transcript_ignores_malformed_lines_and_symlinks(agy_state, tmp_path):
    _seed_idle_task(agy_state)
    agy_state.transcript_step(BACKGROUND, {"type": "GENERIC", "status": "RUNNING", "content": None})
    path = agy_state.system(BACKGROUND) / "logs" / "transcript.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not JSON\n[]\n")
    _task_launch(agy_state)
    assert _task_event(agy_state)["event"] == "started"

    real = tmp_path / "outside-transcript.jsonl"
    path.rename(real)
    path.symlink_to(real)
    assert _task_event(agy_state)["reason"] == "completed"
    path.unlink()
    path.parent.rmdir()
    path.parent.symlink_to(real.parent, target_is_directory=True)
    (real.parent / "transcript.jsonl").write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    assert _task_event(agy_state)["reason"] == "completed"


def test_agy_oversized_background_transcript_does_not_claim_completion(agy_state):
    from agroute.native_agy import AgyNativeTracker

    _seed_idle_task(agy_state)
    _task_launch(agy_state)
    path = agy_state.system(BACKGROUND) / "logs" / "transcript.jsonl"
    with path.open("ab") as handle:
        handle.write(b"x" * (16 * 1024 * 1024 + 1))

    tracker = AgyNativeTracker(agy_state.root)
    assert _task_event(agy_state) is None
    assert BACKGROUND not in tracker.kill_all_children(ROOT)


def test_agy_unreadable_background_transcript_is_unknown_to_scan_and_kill_all(agy_state, monkeypatch):
    import errno

    from agroute.native_agy import AgyNativeTracker

    _seed_idle_task(agy_state)
    _task_launch(agy_state)
    tracker = AgyNativeTracker(agy_state.root)
    assert _task_event(agy_state)["event"] == "started"
    assert tracker.kill_all_children(ROOT)[BACKGROUND] is False
    original_open = os.open

    def deny_transcript(path, flags, *args, **kwargs):
        if path == "transcript.jsonl" and kwargs.get("dir_fd") is not None:
            raise PermissionError(errno.EACCES, "test unreadable transcript")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_transcript)
    # The refusal comes with a change the file stamp sees (as a real chmod does), so no kept answer is reused.
    (agy_state.system(BACKGROUND) / "logs" / "transcript.jsonl").touch()
    assert _task_event(agy_state) is None
    assert BACKGROUND not in tracker.kill_all_children(ROOT)


def test_agy_background_kill_all_hook_includes_idle_task(owned_repo, agy_state, monkeypatch, capsys):
    repo, cfg, router, _ = owned_repo
    _seed_idle_task(agy_state)
    _task_launch(agy_state)
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT)
    agy_state.subagent(ROOT, FINISHED, state="SUBAGENT_STATE_KILLED")
    agy_state.subagent(ROOT, BACKGROUND, state="SUBAGENT_STATE_KILLED")

    _hook(monkeypatch, capsys, cfg, {
        "conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo),
        "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}},
    })
    assert [(event["agent_id"], event["reason"]) for event in _agent_events(router)] == [(BACKGROUND, "killed")]


# -- PostToolUse hooks ----------------------------------------------------------------------------


def _seed_repo(root: Path) -> tuple[Path, Path]:
    repo = root / "repo"
    repo.mkdir()
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n'
        '[[agents.agy.cli_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n',
        encoding="utf-8",
    )
    return repo, cfg


def _hook(monkeypatch, capsys, cfg, payload, *, now="2026-12-09T18:00:00Z"):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = main(["hook", "post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config",
               "--now", now])
    out = capsys.readouterr().out.strip()
    assert rc == 0 and (json.loads(out) if out else {}) == {}


def _agent_events(router):
    return [r for r in read_route_records(router.config.state_root) if r.get("format") == "agroute-agent-event-v1"]


@pytest.fixture
def owned_repo(tmp_path, monkeypatch):
    repo, cfg = _seed_repo(tmp_path)
    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set("agy", session_used_pct=10.0, session_reset_at="2026-12-09T23:00:00Z",
                     weekly_used_pct=10.0, weekly_reset_at="2026-12-14T00:00:00Z", now="2026-12-09T17:58:30Z")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", ROOT)
    route = router.plan(
        "agy",
        {"decision_id": "a" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="Fix the parser",
        now="2026-12-09T17:59:00Z",
    )
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    return repo, cfg, router, route


def test_agy_post_tool_hooks_record_native_launches_and_kills(owned_repo, agy_state, monkeypatch, capsys):
    repo, cfg, router, route = owned_repo
    with cfg.open("a", encoding="utf-8") as handle:
        handle.write('[[agents.agy.native_candidates]]\nmodel = "flash"\neffort = "standard"\n')
    sub_route = Router(cfg, project=repo, include_user_config=False).plan(
        "agy", {"decision_id": "b" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="Subagent task", session_id=ROOT, now="2026-12-09T17:59:10Z",
    )
    route_count_before = router.snapshot(all_repos=False)["route_count"]
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}

    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Role": "Parser",
            "Prompt": f"Fix the parser.\nagroute-route: {sub_route['route_id']}"}},
        "toolResult": {"conversationId": RUNNING},
    })
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": f"w-{route['route_id']}",
                                               "model": "gemini-4-carbon-high"}},
        "toolResult": "Created At: 2026-12-09T18:00:00Z\n" + json.dumps({
            "status": "added", "name": f"w-{route['route_id']}", "model": "gemini-4-hydrogen-medium",
            "conversation_id": PARKED}),
    })
    agy_state.swarm(ROOT, {f"w-{route['route_id']}": {"conversation_id": PARKED, "role": "worker", "phase": "KILLED",
                                                      "killed": True, "applied_model": "gemini-4-hydrogen-medium"}})
    _hook(monkeypatch, capsys, cfg, {
        **base, "toolCall": {"name": "swarm", "args": {"action": "kill", "name": f"w-{route['route_id']}"}},
    })
    # kill_all stops BACKGROUND (still working) but must not relabel FINISHED (already done) as killed.
    agy_state.conversation(BACKGROUND, status=IDLE, not_fully_idle=True, parent=ROOT)
    agy_state.subagent(ROOT, BACKGROUND, state="SUBAGENT_STATE_KILLED")
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT)
    agy_state.subagent(ROOT, FINISHED, state="SUBAGENT_STATE_KILLED")
    _hook(monkeypatch, capsys, cfg, {
        **base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}},
    })
    _hook(monkeypatch, capsys, cfg, {
        **base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [KILLED]}},
    })

    events = [(e["agent_id"], e["event"], e["reason"], e["source"], e["route_id"], e["model"])
              for e in _agent_events(router)]
    assert events == [
        (RUNNING, "started", None, "hook:PostToolUse:invoke_subagent", sub_route["route_id"], None),
        (PARKED, "started", None, "hook:PostToolUse:swarm", route["route_id"], "gemini-4-hydrogen-medium"),
        (PARKED, "ended", "killed", "hook:PostToolUse:swarm", None, "gemini-4-hydrogen-medium"),
        (BACKGROUND, "ended", "killed", "hook:PostToolUse:manage_subagents", None, None),
        (KILLED, "ended", "killed", "hook:PostToolUse:manage_subagents", None, None),
    ]
    for e in _agent_events(router):
        assert e["host"] == "agy" and e["owner_session_id"] == ROOT and e["at"] == "2026-12-09T18:00:00Z"
    # Agent events never become routes of their own, even when they name one.
    snap = router.snapshot(all_repos=False)
    assert (snap["route_count"], snap["routed_count"]) == (route_count_before, 0)


def test_agy_post_tool_hook_ignores_failed_or_foreign_tool_calls(owned_repo, agy_state, monkeypatch, capsys):
    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}
    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "invoke_subagent", "args": {}},
                                     "toolResult": {"conversationId": RUNNING}, "toolResultIsError": True})
    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "swarm", "args": {"action": "add", "name": "x"}},
                                     "toolResult": {"status": "rejected"}})
    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "invoke_subagent", "args": {}},
                                     "toolResult": {"conversationId": "../escape"}})
    assert _agent_events(router) == []


def test_agy_tracker_treats_the_zero_modified_time_as_unknown_and_uses_scan_time(agy_state):
    from datetime import datetime, timezone

    from agroute.native_agy import AgyNativeTracker

    # Antigravity leaves `last_modified_time` at Go's zero time on some rows, RUNNING ones included.
    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT, modified="0001-01-01 00:00:00+00:00")
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified="0001-01-01 00:00:00+00:00")
    scan_time = datetime(2026, 12, 9, 19, 0, 0, tzinfo=timezone.utc)

    events = _by_agent(AgyNativeTracker(agy_state.root).scan([ROOT], now=scan_time))

    assert events[RUNNING]["event"] == "started" and events[RUNNING]["at"] == "2026-12-09T19:00:00Z"
    assert events[FINISHED]["reason"] == "completed" and events[FINISHED]["at"] == "2026-12-09T19:00:00Z"
    # Without an explicit time the scan uses the current time, never the zero time.
    for ev in AgyNativeTracker(agy_state.root).scan([ROOT]):
        assert ev["at"] is not None and not ev["at"].startswith("0001-")


def test_agy_tracker_handles_zero_time_with_non_utc_offset_and_malformed_rows(agy_state):
    from datetime import datetime, timezone

    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    # Non-UTC zero times and max times can raise OverflowError when converted naively to UTC.
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT, modified="0001-01-01 00:00:00+05:00")
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified="0001-01-01 00:00:00-08:00")
    agy_state.conversation(BACKGROUND, status=IDLE, not_fully_idle=True, parent=ROOT,
                           modified="9999-12-31 23:59:59-05:00")
    # Malformed timestamps and unsafe IDs/parents in the DB must never abort scan().
    agy_state.conversation(PARKED, status=IDLE, parent=ROOT, modified="not-a-timestamp")
    with sqlite3.connect(agy_state.db) as db:
        db.execute(
            "INSERT OR REPLACE INTO conversation_summaries (conversation_id, last_modified_time, status, "
            "parent_conversation_id, nesting_depth, not_fully_idle, killed) VALUES (?,?,?,?,?,?,?)",
            ("../escape", "0001-01-01 00:00:00+05:00", RUN, ROOT, 1, 0, 0),
        )
        db.execute(
            "INSERT OR REPLACE INTO conversation_summaries (conversation_id, last_modified_time, status, "
            "parent_conversation_id, nesting_depth, not_fully_idle, killed) VALUES (?,?,?,?,?,?,?)",
            (ORPHAN, 12345, RUN, "../bad-parent", 1, 0, 0),
        )
    scan_time = datetime(2026, 12, 9, 19, 0, 0, tzinfo=timezone.utc)

    events = _by_agent(AgyNativeTracker(agy_state.root).scan([ROOT], now=scan_time))

    assert events[RUNNING]["event"] == "started" and events[RUNNING]["at"] == "2026-12-09T19:00:00Z"
    assert events[FINISHED]["reason"] == "completed" and events[FINISHED]["at"] == "2026-12-09T19:00:00Z"
    assert events[BACKGROUND]["event"] == "started" and events[BACKGROUND]["at"] == "2026-12-09T19:00:00Z"
    assert events[PARKED]["reason"] == "completed" and events[PARKED]["at"] == "2026-12-09T19:00:00Z"
    assert "../escape" not in events and ORPHAN not in events


def test_agy_kill_all_hook_spares_children_when_db_missing_or_unknown(owned_repo, agy_state, monkeypatch, capsys):
    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}

    for cid in (RUNNING, BACKGROUND, FINISHED, UNKNOWN_STATUS, NOT_YET_IN_DB, KILLED):
        agy_state.subagent(ROOT, cid, state="SUBAGENT_STATE_KILLED")

    # Missing database: no child is positively known to be working, so kill_all emits nothing.
    agy_state.db.unlink()
    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}}})
    assert _agent_events(router) == []

    # Unrecognized database schema: still emits nothing.
    with sqlite3.connect(agy_state.db) as db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id text, status text)")
        db.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (RUNNING, RUN))
    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}}})
    assert _agent_events(router) == []

    # Valid DB: active rows and explicit DB kills get events; finished, unknown and missing rows do not.
    agy_state.db.unlink()
    with sqlite3.connect(agy_state.db) as db:
        db.execute(SCHEMA)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    agy_state.conversation(BACKGROUND, status=IDLE, not_fully_idle=True, parent=ROOT)
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT)
    agy_state.conversation(UNKNOWN_STATUS, status="CASCADE_RUN_STATUS_SOMETHING_NEW", parent=ROOT)
    agy_state.conversation(KILLED, status=RUN, killed=True, parent=ROOT)
    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}}})

    killed_ids = {e["agent_id"] for e in _agent_events(router)}
    assert killed_ids == {RUNNING, BACKGROUND, KILLED}


def test_agy_hook_and_scan_agree_on_finished_child_after_kill_all(owned_repo, agy_state, monkeypatch, capsys):
    from agroute.native_agy import AgyNativeTracker
    from agroute.routes import _agent_events_by_agent

    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}

    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    # Antigravity marks subagents/*.json as SUBAGENT_STATE_KILLED on kill_all even for already-IDLE children.
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified="2026-12-09 17:24:56+00:00")
    agy_state.subagent(ROOT, FINISHED, state="SUBAGENT_STATE_KILLED")
    agy_state.conversation(BACKGROUND, status=IDLE, not_fully_idle=True, parent=ROOT,
                           modified="2026-12-09 17:59:00+00:00")
    agy_state.subagent(ROOT, BACKGROUND, state="SUBAGENT_STATE_KILLED")

    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}}})
    hook_events = _agent_events(router)
    assert [(e["agent_id"], e["event"], e["reason"]) for e in hook_events] == [
        (BACKGROUND, "ended", "killed"),
    ]

    scan_events = _by_agent(AgyNativeTracker(agy_state.root).scan([ROOT]))
    assert (scan_events[FINISHED]["event"], scan_events[FINISHED]["reason"], scan_events[FINISHED]["source"]) == (
        "ended", "completed", "state:conversation_summaries"
    )
    assert (scan_events[BACKGROUND]["event"], scan_events[BACKGROUND]["reason"], scan_events[BACKGROUND]["source"]) == (
        "ended", "killed", "state:subagents"
    )

    reduced = _agent_events_by_agent(hook_events + list(scan_events.values()))
    assert reduced[("agy", FINISHED)]["reason"] == "completed"
    assert reduced[("agy", BACKGROUND)]["reason"] == "killed"
    # Tie-breaking contract: latest `at` wins, and `ended` wins equal-`at` ties.
    same_at = {**scan_events[FINISHED], "event": "started", "reason": None}
    assert _agent_events_by_agent([same_at, scan_events[FINISHED]])[("agy", FINISHED)]["state"] == "ended"


def test_agy_zero_time_completion_does_not_overwrite_explicit_kill(
    owned_repo, agy_state, monkeypatch, capsys
):
    from datetime import datetime, timezone

    from agroute.native_agy import AgyNativeTracker
    from agroute.routes import _agent_events_by_agent

    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}
    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified="0001-01-01 00:00:00")
    agy_state.subagent(ROOT, FINISHED, state="SUBAGENT_STATE_KILLED")

    _hook(
        monkeypatch,
        capsys,
        cfg,
        {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [FINISHED]}}},
    )
    hook_events = _agent_events(router)
    assert [(event["agent_id"], event["reason"], event["at"]) for event in hook_events] == [
        (FINISHED, "killed", "2026-12-09T18:00:00Z")
    ]

    scan_events = AgyNativeTracker(agy_state.root).scan(
        [ROOT], now=datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)
    )

    assert not [event for event in scan_events if event["agent_id"] == FINISHED]
    assert _agent_events_by_agent(hook_events + scan_events)[("agy", FINISHED)]["reason"] == "killed"


def test_agy_killed_subagent_state_needs_a_recognized_active_db_row(agy_state):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    # These ambiguous files can also be written by kill_all for already-finished children.
    agy_state.subagent(ROOT, NOT_YET_IN_DB, state="SUBAGENT_STATE_KILLED")
    agy_state.conversation(UNKNOWN_STATUS, status="CASCADE_RUN_STATUS_SOMETHING_NEW", parent=ROOT)
    agy_state.subagent(ROOT, UNKNOWN_STATUS, state="SUBAGENT_STATE_KILLED")

    events = _by_agent(AgyNativeTracker(agy_state.root).scan([ROOT]))

    assert NOT_YET_IN_DB not in events
    assert UNKNOWN_STATUS not in events


def test_agy_kill_all_uses_db_killed_rows_and_respects_killed_swarm_members(
    owned_repo, agy_state, monkeypatch, capsys
):
    from agroute.native_agy import AgyNativeTracker
    from agroute.routes import _agent_events_by_agent

    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}
    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)

    # A launch record is newer than the DB's stale killed timestamp.
    _hook(
        monkeypatch,
        capsys,
        cfg,
        {**base, "toolCall": {"name": "invoke_subagent", "args": {}}, "toolResult": {"conversationId": KILLED}},
        now="2026-12-09T17:59:00Z",
    )
    agy_state.conversation(KILLED, status=RUN, killed=True, parent=ROOT, modified="2026-12-09 17:50:00+00:00")
    agy_state.subagent(ROOT, KILLED, state="SUBAGENT_STATE_KILLED")

    # The roster already records this stale RUNNING row as killed; kill_all must not duplicate it.
    agy_state.conversation(SWARM_KILLED, status=RUN, parent=ROOT, modified="2026-12-09 17:50:00+00:00")
    agy_state.subagent(ROOT, SWARM_KILLED, state="SUBAGENT_STATE_KILLED")
    agy_state.swarm(ROOT, {
        "worker-already-killed": {
            "conversation_id": SWARM_KILLED,
            "role": "worker",
            "phase": "KILLED",
            "killed": True,
        }
    })

    # A still-working IDLE child remains eligible for the hook event.
    agy_state.conversation(BACKGROUND, status=IDLE, not_fully_idle=True, parent=ROOT,
                           modified="2026-12-09 17:59:00+00:00")
    agy_state.subagent(ROOT, BACKGROUND)

    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}}})
    hook_events = _agent_events(router)
    assert {event["agent_id"] for event in hook_events if event["reason"] == "killed"} == {KILLED, BACKGROUND}

    scan_events = _by_agent(AgyNativeTracker(agy_state.root).scan([ROOT]))
    assert (scan_events[KILLED]["reason"], scan_events[KILLED]["source"]) == (
        "killed", "state:conversation_summaries"
    )
    assert (scan_events[SWARM_KILLED]["reason"], scan_events[SWARM_KILLED]["source"]) == (
        "killed", "state:swarm-members"
    )
    reduced = _agent_events_by_agent(hook_events + list(scan_events.values()))
    assert reduced[("agy", KILLED)]["state"] == "ended"
    assert reduced[("agy", KILLED)]["source"] == "hook:PostToolUse:manage_subagents"
    assert reduced[("agy", BACKGROUND)]["reason"] == "killed"
    assert not [event for event in hook_events if event["agent_id"] == SWARM_KILLED]


def test_agy_repeated_kill_all_preserves_first_kill_until_child_restarts(
    owned_repo, agy_state, monkeypatch, capsys
):
    from agroute.routes import _agent_events_by_agent

    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}
    launch = {
        **base, "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker"}},
        "result": json.dumps({"status": "added", "conversation_id": KILLED}),
    }
    kill_all = {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}}}
    agy_state.conversation(ROOT, status=RUN)
    for child, status in ((KILLED, RUN), (BACKGROUND, IDLE)):
        agy_state.conversation(child, status=status, killed=True, parent=ROOT, modified="2026-12-09 16:59:00+00:00")
        agy_state.subagent(ROOT, child, state="SUBAGENT_STATE_KILLED")

    # Only one child has prior events, and its launch is newer than the DB kill.
    _hook(monkeypatch, capsys, cfg, launch, now="2026-12-09T17:00:00Z")
    first_kill = "2026-12-09T18:00:00Z"
    _hook(monkeypatch, capsys, cfg, kill_all, now=first_kill)
    first_events = _agent_events(router)
    assert [(e["agent_id"], e["event"], e["reason"], e["at"]) for e in first_events[1:]] == [
        (BACKGROUND, "ended", "killed", first_kill),
        (KILLED, "ended", "killed", first_kill),
    ]

    _hook(monkeypatch, capsys, cfg, kill_all, now="2026-12-09T18:05:00Z")
    repeated_events = _agent_events(router)
    scan_events = get_adapter("agy").native_agent_tracker().scan([ROOT])
    reduced = _agent_events_by_agent(repeated_events + scan_events)
    for child in (KILLED, BACKGROUND):
        state = reduced[("agy", child)]
        assert (state["state"], state["reason"], state["at"]) == ("ended", "killed", first_kill)
    assert repeated_events == first_events

    # A real runtime start after the kill makes the child eligible again even if the DB still reports the old kill.
    from agroute.native_agy import agent_event
    from agroute.route_store import append_route_records

    append_route_records(router.config.state_root, [
        agent_event(agent_id=KILLED, owner_session_id=ROOT, event="started",
                    source="state:conversation_summaries", at="2026-12-09T18:07:00Z"),
    ])
    before_kill = _agent_events(router)
    _hook(monkeypatch, capsys, cfg, kill_all, now="2026-12-09T18:10:00Z")
    assert [(e["agent_id"], e["event"], e["reason"], e["at"]) for e in _agent_events(router)[len(before_kill):]] == [
        (KILLED, "ended", "killed", "2026-12-09T18:10:00Z"),
    ]


@pytest.mark.parametrize("modified", ["", "0001-01-01 00:00:00", b"2026-12-09 18:05:00+00:00"],
                         ids=["missing", "zero", "blob"])
def test_untimed_kill_scan_preserves_hook_time_until_restart(owned_repo, agy_state, monkeypatch, capsys, modified):
    from datetime import datetime, timezone

    from agroute.routes import _agent_events_by_agent

    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}
    kill_time = "2026-12-09T18:00:00Z"
    for child in (KILLED, BACKGROUND, FINISHED):
        agy_state.conversation(child, parent=ROOT, killed=True, modified=modified)
    _hook(monkeypatch, capsys, cfg, {
        **base, "toolCall": {"name": "manage_subagents",
                            "args": {"Action": "kill", "ConversationIds": [KILLED, BACKGROUND]}},
    }, now=kill_time)
    from agroute.native_agy import agent_event
    from agroute.route_store import append_route_records

    append_route_records(router.config.state_root, [
        agent_event(agent_id=BACKGROUND, owner_session_id=ROOT, event="started",
                    source="state:conversation_summaries", at="2026-12-09T18:02:00Z"),
    ])

    history = _agent_events(router)
    tracker = get_adapter("agy").native_agent_tracker()
    for minute in (5, 10):
        now = datetime(2026, 12, 9, 18, minute, tzinfo=timezone.utc)
        scan_time = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        scanned = tracker.scan([ROOT], now=now)
        assert _by_agent(json.loads(json.dumps(scanned)))[KILLED] == {
            "format": "agroute-agent-event-v1", "host": "agy", "agent_id": KILLED, "owner_session_id": ROOT,
            "event": "ended", "reason": "killed", "source": "state:conversation_summaries",
            "at": scan_time, "route_id": None, "model": None,
        }
        states = _agent_events_by_agent(history + scanned)
        for child, expected_at in ((KILLED, kill_time), (BACKGROUND, scan_time), (FINISHED, scan_time)):
            state = states[("agy", child)]
            assert (state["state"], state["reason"], state["at"]) == ("ended", "killed", expected_at)


def test_timed_kill_scan_updates_hook_time_in_route_listing(owned_repo, agy_state, monkeypatch, capsys):
    from agroute.routes import load_repository_routes

    repo, cfg, router, _ = owned_repo
    _hook(monkeypatch, capsys, cfg, {
        "conversationId": ROOT, "cwd": str(repo), "workspacePaths": [str(repo)],
        "toolCall": {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [KILLED]}},
    }, now="2026-12-09T18:00:00Z")
    agy_state.conversation(KILLED, parent=ROOT, killed=True, modified="2026-12-09 18:05:00+00:00")

    states = []
    load_repository_routes(repo, router.config.state_root, "repo", agents_out=states)

    assert states == [{
        "host": "agy", "agent_id": KILLED, "route_id": None, "state": "ended",
        "reason": "killed", "at": "2026-12-09T18:05:00Z", "source": "state:conversation_summaries",
    }]


def test_agy_unreadable_summary_path_is_unknown_to_scan_and_kill_all(
    owned_repo, agy_state, monkeypatch, capsys
):
    from agroute.native_agy import AgyNativeTracker

    repo, cfg, router, _ = owned_repo
    base = {"conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo)}
    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    agy_state.subagent(ROOT, RUNNING, state="SUBAGENT_STATE_KILLED")
    original_is_symlink = Path.is_symlink

    def is_symlink_or_denied(path):
        if path == agy_state.db:
            raise PermissionError("test unreadable database path")
        return original_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", is_symlink_or_denied)

    assert AgyNativeTracker(agy_state.root).scan([ROOT]) == []
    _hook(monkeypatch, capsys, cfg, {**base, "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}}})
    assert _agent_events(router) == []


def test_agy_invalid_utf8_summary_row_does_not_discard_healthy_rows(agy_state):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT)
    with sqlite3.connect(agy_state.db) as db:
        db.execute(
            "INSERT INTO conversation_summaries (conversation_id, last_modified_time, status, "
            "parent_conversation_id, nesting_depth, not_fully_idle, killed) "
            "VALUES (?, ?, CAST(x'ff' AS TEXT), ?, ?, ?, ?)",
            (RUNNING, "2026-12-09 18:10:00+00:00", ROOT, 1, 0, 0),
        )

    events = _by_agent(AgyNativeTracker(agy_state.root).scan([ROOT]))

    assert FINISHED in events and events[FINISHED]["reason"] == "completed"
    assert RUNNING not in events


def test_agy_blob_summary_id_does_not_displace_text_row(agy_state):
    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified="2026-12-09 17:00:00+00:00")
    agy_state.conversation(FINISHED.encode(), status=IDLE, parent=ROOT, killed=True)

    events = _by_agent(get_adapter("agy").native_agent_tracker().scan([ROOT]))

    assert (events[FINISHED]["reason"], events[FINISHED]["at"]) == ("completed", "2026-12-09T17:00:00Z")


def test_agy_blob_summary_fields_are_not_interpreted_as_text(agy_state):
    from datetime import datetime, timezone

    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(RUNNING, status=RUN.encode(), parent=ROOT)
    agy_state.conversation(BACKGROUND, status=IDLE, parent=ROOT.encode())
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified=b"2026-12-09 17:00:00+00:00")
    agy_state.hold(ROOT)

    tracker = get_adapter("agy").native_agent_tracker()
    events = _by_agent(tracker.scan([ROOT], now=datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)))

    assert set(events) == {FINISHED}
    assert (events[FINISHED]["reason"], events[FINISHED]["at"]) == ("completed", "2026-12-09T18:00:00Z")


def test_agy_summary_flags_reject_non_boolean_text(agy_state):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.hold(ROOT)
    with sqlite3.connect(agy_state.db) as db:
        db.execute(
            "INSERT INTO conversation_summaries (conversation_id, last_modified_time, status, "
            "parent_conversation_id, nesting_depth, not_fully_idle, killed) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (BACKGROUND, "2026-12-09 18:10:00+00:00", IDLE, ROOT, 1, "false", 0),
        )
        db.execute(
            "INSERT INTO conversation_summaries (conversation_id, last_modified_time, status, "
            "parent_conversation_id, nesting_depth, not_fully_idle, killed) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (KILLED, "2026-12-09 18:10:00+00:00", RUN, ROOT, 1, 0, "false"),
        )

    events = _by_agent(AgyNativeTracker(agy_state.root).scan([ROOT]))

    assert BACKGROUND not in events
    assert KILLED not in events


def _large_proc_fixture(tmp_path):
    proc = tmp_path / "proc-fixture"
    (proc / "500" / "fd").mkdir(parents=True)
    (proc / "500" / "fdinfo").mkdir()
    (proc / "500" / "comm").write_text("ssh-agent\n", encoding="ascii")
    lines = "".join(f"{i}: FLOCK ADVISORY WRITE 99999 fd:01:{9000000+i} 0 EOF\n" for i in range(200))
    assert len(lines) > 8192
    (proc / "locks").write_text(lines, encoding="ascii")
    return proc


def test_agy_multichunk_unheld_presence_is_owner_gone(agy_state, tmp_path):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    (agy_state.root / "presence" / f"{ROOT}.lock").touch()
    proc = _large_proc_fixture(tmp_path)
    event = _by_agent(AgyNativeTracker(agy_state.root, proc_root=proc).scan([ROOT]))[RUNNING]
    assert (event["event"], event["reason"]) == ("ended", "owner_gone")


@pytest.mark.parametrize("blocked", ["fd", "fdinfo", "missing-fdinfo"])
def test_agy_multichunk_inaccessible_candidate_is_unknown_but_kills_win(agy_state, tmp_path, monkeypatch, blocked):
    import errno
    from agroute.native_agy import AgyNativeTracker

    _seed(agy_state)
    agy_state.conversation(BACKGROUND, status=RUN, parent=ROOT, killed=True)
    proc = _large_proc_fixture(tmp_path)
    lock = agy_state.root / "presence" / f"{ROOT}.lock"
    (proc / "500" / "fd" / "3").symlink_to(lock)
    info = proc / "500" / "fdinfo" / "3"
    if blocked != "missing-fdinfo":
        info.write_text("pos:\t0\n", encoding="ascii")
    original_listdir = os.listdir
    original_read_text = Path.read_text

    def listdir(path):
        if blocked == "fd" and Path(path) == proc / "500" / "fd":
            raise PermissionError(errno.EACCES, "denied")
        return original_listdir(path)

    def read_text(path, *args, **kwargs):
        if blocked == "fdinfo" and path == info:
            raise PermissionError(errno.EPERM, "denied")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(Path, "read_text", read_text)
    events = _by_agent(AgyNativeTracker(agy_state.root, proc_root=proc).scan([ROOT]))
    assert RUNNING not in events
    for child in (BACKGROUND, KILLED, SWARM_KILLED):
        assert (events[child]["event"], events[child]["reason"]) == ("ended", "killed")


def test_agy_dev_shm_presence_recovered_from_fdinfo(tmp_path):
    import tempfile
    from agroute.native_agy import AgyNativeTracker

    with tempfile.TemporaryDirectory(prefix="agroute-agy-shm-", dir="/dev/shm") as shm:
        state = AgyState(Path(shm))
        try:
            state.conversation(ROOT, status=RUN)
            state.conversation(RUNNING, status=RUN, parent=ROOT)
            state.hold(ROOT)
            proc = _large_proc_fixture(tmp_path)
            (proc / "500" / "fd" / "3").symlink_to(state.root / "presence" / f"{ROOT}.lock")
            info = Path(f"/proc/{os.getpid()}/fdinfo/{state._locks[ROOT]}").read_text(encoding="ascii")
            assert "lock:" in info
            (proc / "500" / "fdinfo" / "3").write_text(info, encoding="ascii")
            event = _by_agent(AgyNativeTracker(state.root, proc_root=proc).scan([ROOT]))[RUNNING]
            assert event["event"] == "started"
        finally:
            state.close()


@pytest.mark.parametrize("hidden", [False, True], ids=["visible", "nondumpable"])
def test_agy_real_proc_locks_midread_churn_recovers_held_presence(
    agy_state, tmp_path, monkeypatch, nondumpable_proc, hidden
):
    from agroute.native_agy import AgyNativeTracker

    roots, children, inodes, padding = [], [], set(), []
    original_open, original_read, original_text = os.open, os.read, Path.read_text
    passes = []
    active = {}
    targets = []
    affinity = os.sched_getaffinity(0)
    scoped = tmp_path / "scoped-proc"
    scoped.mkdir()
    (scoped / "locks").symlink_to("/proc/locks")
    (scoped / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")
    try:
        os.sched_setaffinity(0, {min(affinity)})
        for i in range(210):
            root = f"11111111-0000-4000-8000-{i + 1000:012d}"
            child = f"22222222-0000-4000-8000-{i + 1000:012d}"
            roots.append(root)
            children.append(child)
            agy_state.conversation(root, status=RUN)
            agy_state.conversation(child, status=RUN, parent=root)
            targets.append(agy_state.root / "presence" / f"{root}.lock")
            if not hidden:
                agy_state.hold(root)
        for i in range(120):
            fd = original_open(tmp_path / f"padding-{i}", os.O_CREAT | os.O_RDWR, 0o600)
            padding.append(fd)
            if not hidden:
                fcntl.flock(fd, fcntl.LOCK_EX)
        if hidden:
            scoped = nondumpable_proc(targets, padding)
        inodes.update(path.stat().st_ino for path in targets)

        def open_hook(path, flags, *args, **kwargs):
            fd = original_open(path, flags, *args, **kwargs)
            if os.path.realpath(path) == "/proc/locks":
                active[fd] = {"seen": set(), "released": False, "bytes": 0}
                passes.append(active[fd])
            return fd

        def read_hook(fd, size):
            chunk = original_read(fd, size)
            info = active.get(fd)
            if info is not None and chunk:
                info["bytes"] += len(chunk)
                for line in chunk.decode("ascii", "replace").splitlines():
                    for field in line.split():
                        parts = field.split(":")
                        if len(parts) == 3 and parts[2].isdigit() and int(parts[2]) in inodes:
                            info["seen"].add(int(parts[2]))
                if info is passes[0] and not info["released"] and len(info["seen"]) >= 60:
                    for pad in padding:
                        fcntl.flock(pad, fcntl.LOCK_UN)
                    info["released"] = True
            return chunk

        def text_hook(path, *args, **kwargs):
            if path == scoped / "locks":
                fd = os.open(path, os.O_RDONLY)
                try:
                    chunks = []
                    while chunk := os.read(fd, 65536):
                        chunks.append(chunk)
                    return b"".join(chunks).decode("ascii", "replace")
                finally:
                    os.close(fd)
            return original_text(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_hook)
        monkeypatch.setattr(os, "read", read_hook)
        monkeypatch.setattr(Path, "read_text", text_hook)
        events = _by_agent(AgyNativeTracker(agy_state.root, proc_root=scoped).scan(roots))
        observed = passes[0]
        assert observed["released"] and observed["bytes"] > 4096
        assert len(observed["seen"]) < len(inodes), "churn must actually skip a live lock"
        assert all(events[child]["event"] == "started" for child in children)
        assert len(passes) in (range(2, 22) if hidden else (1,))
    finally:
        os.sched_setaffinity(0, affinity)
        for fd in padding:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def test_agy_missing_lock_is_owner_gone_even_if_proc_locks_unreadable(agy_state, tmp_path):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    proc = tmp_path / "empty-proc"
    proc.mkdir()
    event = _by_agent(AgyNativeTracker(agy_state.root, proc_root=proc).scan([ROOT]))[RUNNING]
    assert (event["event"], event["reason"]) == ("ended", "owner_gone")


def test_agy_truncated_proc_locks_and_inaccessible_lock_are_unknown(agy_state, tmp_path, monkeypatch):
    import errno
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    lock = agy_state.root / "presence" / f"{ROOT}.lock"
    lock.touch()
    proc = tmp_path / "truncated-proc"
    proc.mkdir()
    (proc / "locks").write_text("1: FLOCK ADVISORY WRITE 123 00:00:123", encoding="ascii")
    tracker = AgyNativeTracker(agy_state.root, proc_root=proc)
    assert RUNNING not in _by_agent(tracker.scan([ROOT]))

    (proc / "locks").write_text("", encoding="ascii")
    original_stat = Path.stat

    def denied(path, *args, **kwargs):
        if path == lock:
            raise PermissionError(errno.EACCES, "denied")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    assert RUNNING not in _by_agent(tracker.scan([ROOT]))


def test_agy_foreign_owned_lock_on_multichunk_miss_is_unknown(agy_state, tmp_path, monkeypatch):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    (agy_state.root / "presence" / f"{ROOT}.lock").touch()
    proc = _large_proc_fixture(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(agy_state.root).st_uid + 1)
    assert RUNNING not in _by_agent(AgyNativeTracker(agy_state.root, proc_root=proc).scan([ROOT]))


@pytest.fixture(params=[False, True], ids=["stable", "shrinking-prefix"])
def released_lock_proc(nondumpable_proc, tmp_path, monkeypatch, request):
    """Optionally drop a real lock from the preceding prefix before every re-read."""
    from contextlib import ExitStack

    if not request.param:
        yield nondumpable_proc(), None
        return

    with ExitStack() as stack:
        padding = [stack.enter_context((tmp_path / f"pad-{i}").open("wb")) for i in range(140)]
        proc = nondumpable_proc(padding=[file.fileno() for file in padding])
        by_inode = {os.fstat(file.fileno()).st_ino: file for file in padding}
        original_open, original_read = os.open, os.read
        locks_fd = None
        chunks = []
        removed = []

        def open_hook(path, flags, *args, **kwargs):
            nonlocal locks_fd
            if path != proc / "locks":
                return original_open(path, flags, *args, **kwargs)
            if chunks:
                prefix = b"".join(chunks[:-1])
                for line in prefix.splitlines():
                    fields = line.split()
                    if fields[1] == b"FLOCK":
                        inode = int(fields[5].split(b":")[-1])
                        if inode in by_inode:
                            fcntl.flock(by_inode.pop(inode), fcntl.LOCK_UN)
                            removed.append(inode)
                            break
                else:
                    pytest.fail("no padding lock in the preceding prefix")
                chunks.clear()
            locks_fd = original_open(path, flags, *args, **kwargs)
            return locks_fd

        def read_hook(fd, size):
            nonlocal locks_fd
            chunk = original_read(fd, size)
            if fd == locks_fd:
                if chunk:
                    chunks.append(chunk)
                else:
                    locks_fd = None
            return chunk

        monkeypatch.setattr(os, "open", open_hook)
        monkeypatch.setattr(os, "read", read_hook)
        yield proc, removed


def test_agy_nondumpable_peer_and_released_presence(agy_state, released_lock_proc):
    from agroute.native_agy import AgyNativeTracker

    _seed(agy_state)
    agy_state.release(ROOT)
    agy_state.conversation(BACKGROUND, status=RUN, parent=ROOT, killed=True)
    proc, removed = released_lock_proc
    events = _by_agent(AgyNativeTracker(agy_state.root, proc_root=proc).scan([ROOT]))
    if removed is not None:
        assert RUNNING not in events
        assert len(removed) == 20
    else:
        assert (events[RUNNING]["event"], events[RUNNING]["reason"]) == ("ended", "owner_gone")
    for child in (BACKGROUND, KILLED, SWARM_KILLED):
        assert (events[child]["event"], events[child]["reason"]) == ("ended", "killed")


@pytest.mark.parametrize("blocked", ["foreign", "fdinfo", "missing-fdinfo", "failed-reread"])
def test_agy_live_proc_miss_stays_unknown_on_incomplete_evidence(agy_state, nondumpable_proc, monkeypatch, blocked):
    from agroute.native_agy import AgyNativeTracker

    agy_state.conversation(ROOT, status=RUN)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    proc = nondumpable_proc()
    original_open, original_text = os.open, Path.read_text
    opens = 0

    def open_hook(path, flags, *args, **kwargs):
        nonlocal opens
        if path == proc / "locks":
            opens += 1
            if blocked == "failed-reread" and opens == 2:
                raise OSError("re-read failed")
        return original_open(path, flags, *args, **kwargs)

    with (agy_state.root / "presence" / f"{ROOT}.lock").open("wb") as lock:
        info = proc / str(os.getpid()) / "fdinfo" / str(lock.fileno())

        def read_text(path, *args, **kwargs):
            if path == info and blocked == "fdinfo":
                raise PermissionError
            if path == info and blocked == "missing-fdinfo":
                raise FileNotFoundError
            return original_text(path, *args, **kwargs)

        if blocked == "foreign":
            uid = os.geteuid()
            monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
        monkeypatch.setattr(os, "open", open_hook)
        monkeypatch.setattr(Path, "read_text", read_text)
        assert RUNNING not in _by_agent(AgyNativeTracker(agy_state.root, proc_root=proc).scan([ROOT]))
        assert opens == (2 if blocked == "failed-reread" else 1)


@pytest.mark.parametrize("change, expected", [
    ("add-tail", False), ("remove-tail", False), ("renumber", False), ("remove-prefix", None),
    ("remove-duplicate", None), ("split-line", None), ("held-on-reread", True),
])
def test_lock_prefix_stability(tmp_path, monkeypatch, change, expected):
    from agroute.proc_locks import lock_held, read_proc_locks

    lock = tmp_path / "released"
    lock.touch()
    st = lock.stat()
    proc = tmp_path / "proc"
    proc.mkdir()
    listing = proc / "locks"
    listing.symlink_to("/proc/locks")
    prefix = b"1: FLOCK ADVISORY WRITE 500 00:01:123 0 EOF\n"
    tail = b"2: POSIX ADVISORY READ 501 00:01:456 0 EOF\n"
    extra = b"3: POSIX ADVISORY READ 502 00:01:789 0 EOF\n"
    before = (prefix, tail)
    after = (prefix, tail + extra)
    if change == "remove-tail":
        before, after = after, before
    elif change == "renumber":
        after = (extra, prefix.replace(b"1:", b"4:", 1) + tail)
    elif change == "remove-prefix":
        after = (tail, extra)
    elif change == "remove-duplicate":
        before = (prefix, prefix.replace(b"1:", b"2:", 1) + extra)
    elif change == "split-line":
        before = (prefix[:-2], prefix[-2:] + tail)
    elif change == "held-on-reread":
        key = f"{os.major(st.st_dev):x}:{os.minor(st.st_dev):x}:{st.st_ino}"
        after = (prefix, f"2: FLOCK ADVISORY WRITE 500 {key} 0 EOF\n".encode())

    # Script two kernel passes. A third open fails, so only a preserved prefix
    # can establish absence. No descriptors are visible in this scoped root.
    original_open, original_read = os.open, os.read
    passes = iter([before, after])
    locks_fd = None
    chunks = None
    opens = 0

    def open_hook(path, flags, *args, **kwargs):
        nonlocal locks_fd, chunks, opens
        if path != listing:
            return original_open(path, flags, *args, **kwargs)
        opens += 1
        if opens > 2:
            raise OSError("no further observation")
        chunks = iter(next(passes))
        locks_fd = original_open(path, flags, *args, **kwargs)
        return locks_fd

    def read_hook(fd, size):
        return next(chunks, b"") if fd == locks_fd else original_read(fd, size)

    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "read", read_hook)
    assert lock_held(lock, read_proc_locks(proc)) is expected
    assert opens == (3 if expected is None else 2)


def test_agy_post_tool_hook_reads_documented_result_field(owned_repo, agy_state, monkeypatch, capsys):
    """PostToolUse reads documented `result` (string/JSON-in-text) and `error: ""`."""
    repo, cfg, router, route = owned_repo
    with cfg.open("a", encoding="utf-8") as handle:
        handle.write('[[agents.agy.native_candidates]]\nmodel = "flash"\neffort = "standard"\n')
    sub_route = Router(cfg, project=repo, include_user_config=False).plan(
        "agy", {"decision_id": "b" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="Subagent task", session_id=ROOT, now="2026-12-09T17:59:10Z",
    )
    base = {
        "hookEventName": "PostToolUse",
        "conversationId": ROOT,
        "workspacePaths": [str(repo)],
        "cwd": str(repo),
        "error": "",
    }
    # 1. invoke_subagent with documented `result` (exact real form with time lines) and `error: ""`
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Role": "Worker",
            "Prompt": f"Do work.\nagroute-route: {sub_route['route_id']}",
        }},
        "result": (
            "Created At: 2026-12-09T18:00:00Z\n"
            "Completed At: 2026-12-09T18:00:01Z\n"
            "Created the following subagent:\n"
            + json.dumps({
                "conversationId": RUNNING,
                "logAbsoluteUri": "file:///workspace/logs/transcript.jsonl",
                "workspaceUris": ["file:///workspace/project"],
            }, indent=2)
            + "\nThe subagent will send you a message when it has completed its task or requires guidance. "
            "There is no need to poll for its response."
        ),
    })
    # 2. swarm add with documented `result` (exact real form with time lines)
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": f"w-{route['route_id']}"}},
        "result": (
            "Created At: 2026-12-09T18:00:00Z\n"
            "Completed At: 2026-12-09T18:00:01Z\n"
            + json.dumps({
                "status": "added",
                "name": f"w-{route['route_id']}",
                "model": "gemini-4-hydrogen-medium",
                "model_display_name": "Gemini 4 Hydrogen (Medium)",
                "conversation_id": PARKED,
                "open_board": "board",
                "note": "added",
            }, separators=(",", ":"))
        ),
    })
    # 2b. Same forms without the two time lines
    no_time_sub = "22222222-0000-4000-8000-000000000099"
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "no time lines"}},
        "result": (
            "Created the following subagent:\n"
            + json.dumps({
                "conversationId": no_time_sub,
                "logAbsoluteUri": "file:///workspace/logs/transcript2.jsonl",
                "workspaceUris": ["file:///workspace/project"],
            }, indent=2)
            + "\nThe subagent will send you a message when it has completed its task or requires guidance. "
            "There is no need to poll for its response."
        ),
    })
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "worker-no-time"}},
        "result": json.dumps({
            "status": "added",
            "name": "worker-no-time",
            "model": "gemini-4-hydrogen-medium",
            "model_display_name": "Gemini 4 Hydrogen (Medium)",
            "conversation_id": KILLED,
            "open_board": "board",
            "note": "added",
        }, separators=(",", ":")),
    })
    # 3. manage_subagents list also contains conversationId, but must start no agent
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "manage_subagents", "args": {"Action": "list"}},
        "result": "You have 2 active subagent(s):\n" + json.dumps([
            {"role": "worker", "type": "worker", "conversationId": FINISHED, "state": "idle"},
            {"role": "reviewer", "type": "reviewer", "conversationId": BACKGROUND, "state": "running"},
        ], separators=(",", ":")),
    })
    # 4. invoke_subagent where `result` is plain text without a launch JSON (e.g. an answer quoting an id)
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "echo"}},
        "result": f'The agent answered: "conversationId": "{FINISHED}"',
    })
    # 5. invoke_subagent where an earlier hook replaced `result` with ""
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "replaced"}},
        "result": "",
        "toolResult": {"conversationId": BACKGROUND},
    })

    events = [(e["agent_id"], e["event"], e["source"], e["route_id"], e["model"])
              for e in _agent_events(router)]
    assert events == [
        (RUNNING, "started", "hook:PostToolUse:invoke_subagent", sub_route["route_id"], None),
        (PARKED, "started", "hook:PostToolUse:swarm", route["route_id"], "gemini-4-hydrogen-medium"),
        (no_time_sub, "started", "hook:PostToolUse:invoke_subagent", None, None),
        (KILLED, "started", "hook:PostToolUse:swarm", None, "gemini-4-hydrogen-medium"),
    ]


def test_agy_post_tool_and_tracker_user_visible_state(owned_repo, agy_state, monkeypatch, capsys):
    """agr list --json and running_verified_count deduplicate PostToolUse and tracker state."""
    from agroute import cli

    repo, cfg, router, _ = owned_repo
    monkeypatch.chdir(repo)
    base = {
        "hookEventName": "PostToolUse",
        "conversationId": ROOT,
        "workspacePaths": [str(repo)],
        "cwd": str(repo),
        "error": "",
    }
    hook_only = "22222222-0000-4000-8000-000000000091"

    # 1. Tracker sees RUNNING as working, and PostToolUse also reports RUNNING -> appears once.
    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=IDLE, not_fully_idle=True)
    agy_state.conversation(RUNNING, status=IDLE, not_fully_idle=True, parent=ROOT)
    agy_state.subagent(ROOT, RUNNING, state="SUBAGENT_STATE_ALIVE")
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "Work."}},
        "result": "Created the following subagent:\n" + json.dumps({"conversationId": RUNNING}),
    })

    # 2. Unrouted agent PARKED started via PostToolUse and also seen by tracker -> counted once.
    agy_state.conversation(PARKED, status=IDLE, not_fully_idle=True, parent=ROOT)
    agy_state.subagent(ROOT, PARKED, state="SUBAGENT_STATE_ALIVE")
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "Outside agr"}},
        "result": "Created the following subagent:\n" + json.dumps({"conversationId": PARKED}),
    })

    # 3. Agent reported only by PostToolUse -> shown as working.
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "Hook only"}},
        "result": "Created the following subagent:\n" + json.dumps({"conversationId": hook_only}),
    })

    # 4. FINISHED ended by itself (idle) at 18:00:01; the late PostToolUse (18:00:03) leaves it ended.
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified="2026-12-09 18:00:01+00:00")
    agy_state.subagent(ROOT, FINISHED, state="SUBAGENT_STATE_ALIVE")
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "Late answer"}},
        "result": "Created the following subagent:\n" + json.dumps({"conversationId": FINISHED}),
    }, now="2026-12-09T18:00:03Z")

    # 5. Killed agent: kill recorded by hook at 18:00:01, late launch answer at 18:00:03 -> stays ended.
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [KILLED]}},
    }, now="2026-12-09T18:00:01Z")
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "Late killed"}},
        "result": "Created the following subagent:\n" + json.dumps({"conversationId": KILLED}),
    }, now="2026-12-09T18:00:03Z")

    capsys.readouterr()
    assert cli.main(["list", "--config", str(cfg), "--json", "--now", "2026-12-09T18:00:05Z"]) == 0
    listed = json.loads(capsys.readouterr().out)
    # RUNNING + PARKED + hook_only = 3; FINISHED and KILLED stay ended.
    assert listed["running_verified_count"] == 3
    seen_ids = [r.get("subagent_id") for r in listed.get("routes", []) if r.get("subagent_id")] + [
        a.get("agent_id") for a in listed.get("unrouted_agents", [])
    ]
    assert seen_ids.count(RUNNING) == 1
    assert seen_ids.count(PARKED) == 1
    assert seen_ids.count(hook_only) == 1
    assert seen_ids.count(FINISHED) == 0
    assert seen_ids.count(KILLED) == 0


def test_agy_post_tool_large_and_nested_results(owned_repo, monkeypatch, capsys):
    """1 MB malformed braces stay under 5 s; 100k-deep nesting before a launch still succeeds."""
    import time

    repo, cfg, router, _ = owned_repo
    base = {
        "hookEventName": "PostToolUse",
        "conversationId": ROOT,
        "workspacePaths": [str(repo)],
        "cwd": str(repo),
        "error": "",
    }
    for bad in ("{" * (1024 * 1024), '{"a":1,' * (128 * 1024)):
        t0 = time.monotonic()
        _hook(monkeypatch, capsys, cfg, {
            **base,
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "bad"}},
            "result": bad,
        })
        assert time.monotonic() - t0 < 5.0

    for idx, prefix in enumerate(('{"a":' * 100000, "[" * 100000), start=1):
        nested_id = f"22222222-0000-4000-8000-00000000008{idx}"
        _hook(monkeypatch, capsys, cfg, {
            **base,
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Prompt": "deep"}},
            "result": prefix + "\nCreated the following subagent:\n" + json.dumps({"conversationId": nested_id}),
        })
        assert any(e["agent_id"] == nested_id and e["event"] == "started" for e in _agent_events(router))


def test_agy_post_tool_two_agents_do_not_link_route(tmp_path, monkeypatch, capsys):
    """Two agents in one invoke_subagent result with one route token give no link on the route."""
    import subprocess
    from agroute.router import Router

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    cfg = repo / "agroute.toml"
    cfg.write_text('[[agents.agy.native_candidates]]\nmodel = "flash"\neffort = "standard"\n', encoding="utf-8")
    monkeypatch.chdir(repo)

    router = Router(cfg)
    sub_route = router.plan(
        "agy",
        {"decision_id": "c" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="two agents",
        session_id=ROOT,
    )
    assert sub_route["invocation"]["tool_name"] == "invoke_subagent"

    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse",
        "conversationId": ROOT,
        "workspacePaths": [str(repo)],
        "cwd": str(repo),
        "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Two.\nagroute-route: {sub_route['route_id']}",
        }},
        "result": (
            "Created the following subagent:\n" + json.dumps({"conversationId": "22222222-0000-4000-8000-000000000071"})
            + "\nCreated the following subagent:\n" + json.dumps({"conversationId": "22222222-0000-4000-8000-000000000072"})
        ),
    })
    routes_now = [r for r in router.snapshot(all_repos=False)["routes"] if r.get("route_id") == sub_route["route_id"]]
    assert routes_now and routes_now[0].get("subagent_id") is None and routes_now[0].get("agent_id") is None
    assert [(e["agent_id"], e["event"], e["route_id"]) for e in _agent_events(router)] == [
        ("22222222-0000-4000-8000-000000000071", "started", None),
        ("22222222-0000-4000-8000-000000000072", "started", None),
    ]
    assert all("route_refused" not in e for e in _agent_events(router))


def test_agy_run_command_result_backfills_owner_session(owned_repo, monkeypatch, capsys):
    """run_command `result` backfills owner_session when ANTIGRAVITY_CONVERSATION_ID is unset."""
    from agroute import cli

    repo, cfg, router, _ = owned_repo
    monkeypatch.chdir(repo)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    sub_route = router.plan(
        "agy",
        {"decision_id": "a" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="tier launch",
    )
    base = {
        "hookEventName": "PostToolUse",
        "conversationId": ROOT,
        "workspacePaths": [str(repo)],
        "cwd": str(repo),
        "error": "",
    }
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "run_command", "args": {"CommandLine": "agr plan --task 'tier launch'"}},
        "result": json.dumps({"route_id": sub_route["route_id"]}),
    })
    capsys.readouterr()
    assert cli.main(["list", "--config", str(cfg), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    matched = [r for r in listed["routes"] if r.get("route_id") == sub_route["route_id"]]
    assert matched
    assert (matched[0].get("owner_session") or {}).get("session_id") == ROOT


def test_agy_invoke_subagent_tier_route_gets_subagent_id(tmp_path, monkeypatch, capsys):
    """A planned invoke_subagent tier route gets subagent_id from PostToolUse `result`."""
    from agroute import cli
    from agroute.config import load_config
    from agroute.router import Router

    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    cfg = repo / "agroute.toml"
    cfg.write_text('[[agents.agy.native_candidates]]\nmodel = "flash"\neffort = "standard"\n', encoding="utf-8")
    monkeypatch.chdir(repo)

    router = Router(cfg)
    sub_route = router.plan(
        "agy",
        {"decision_id": "b" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="tier launch",
        session_id=ROOT,
    )
    assert sub_route["invocation"]["tool_name"] == "invoke_subagent"

    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse",
        "conversationId": ROOT,
        "workspacePaths": [str(repo)],
        "cwd": str(repo),
        "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Do it.\nagroute-route: {sub_route['route_id']}",
        }},
        "result": "Created the following subagent:\n" + json.dumps({"conversationId": RUNNING}),
    })
    capsys.readouterr()
    assert cli.main(["list", "--config", str(cfg), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    matched = [r for r in listed["routes"] if r.get("route_id") == sub_route["route_id"]]
    assert matched and matched[0].get("subagent_id") == RUNNING


def _agy_launch_repo(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Router]:
    import subprocess
    from agroute.router import Router

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n'
        '[[agents.agy.native_candidates]]\nmodel = "pro"\neffort = "standard"\n'
        '[[agents.agy.native_candidates]]\nmodel = "flash"\neffort = "standard"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set(
        "agy", session_used_pct=10.0, session_reset_at="2026-12-09T23:00:00Z",
        weekly_used_pct=10.0, weekly_reset_at="2026-12-14T00:00:00Z", now="2026-12-09T17:58:30Z",
    )
    return repo, cfg, router


def _list_json(cfg: Path, capsys, *, now: str = "2026-12-09T18:05:00Z") -> dict:
    from agroute import cli

    capsys.readouterr()
    assert cli.main(["list", "--config", str(cfg), "--no-user-config", "--now", now, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def _subagent_result(child_id: str) -> str:
    return (
        "Created At: 2026-12-09T18:00:00Z\n"
        "Completed At: 2026-12-09T18:00:01Z\n"
        "Created the following subagent:\n"
        + json.dumps({"conversationId": child_id, "logAbsoluteUri": "file:///workspace/logs/transcript.jsonl"})
        + "\nThe subagent will send you a message when it has completed its task or requires guidance."
    )


def _swarm_added_result(worker_name: str, child_id: str, model: str = "gemini-4-carbon-medium") -> str:
    return (
        "Created At: 2026-12-09T18:00:00Z\n"
        "Completed At: 2026-12-09T18:00:01Z\n"
        + json.dumps({
            "status": "added",
            "name": worker_name,
            "model": model,
            "conversation_id": child_id,
            "open_board": "board",
            "note": "added",
        }, separators=(",", ":"))
    )


@pytest.mark.parametrize("tool", ["invoke_subagent", "swarm"])
def test_agy_launch_without_token_links_unique_route_and_counts_once(tmp_path, monkeypatch, capsys, tool):
    """Case 1 (#385): untokenized launch matching one open route sets route_id on started and link."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    if tool == "invoke_subagent":
        target = router.plan("agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
                             prompt="do sub work", session_id=ROOT, now="2026-12-09T17:59:00Z")
        # An unrelated open swarm route must not create ambiguity for invoke_subagent.
        other = router.plan("agy", {"decision_id": "2" * 64,
                                    "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                            prompt="other", session_id=ROOT, now="2026-12-09T17:59:10Z")
        tool_args = {"TypeName": "self", "Model": "flash", "Role": "Worker", "Prompt": "Work without token."}
        result = _subagent_result(RUNNING)
        child_id = RUNNING
    else:
        target = router.plan("agy", {"decision_id": "1" * 64,
                                     "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                             prompt="do swarm work", session_id=ROOT, now="2026-12-09T17:59:00Z")
        other = router.plan("agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
                            prompt="other", session_id=ROOT, now="2026-12-09T17:59:10Z")
        tool_args = {"action": "add", "name": "custom-worker", "model": "gemini-4-carbon-medium", "brief": "No token."}
        result = _swarm_added_result("custom-worker", PARKED)
        child_id = PARKED

    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": tool, "args": tool_args}, "result": result,
    })

    events = _agent_events(router)
    assert [(e["agent_id"], e["event"], e["route_id"]) for e in events] == [(child_id, "started", target["route_id"])]
    listed = _list_json(cfg, capsys)
    by_id = {r["route_id"]: r for r in listed["routes"]}
    assert by_id[target["route_id"]]["state"] == "working"
    assert by_id[target["route_id"]]["run_state"] == "running"
    assert by_id[target["route_id"]]["run_evidence"] == "deterministic"
    assert by_id[target["route_id"]]["agent_id"] == child_id
    if tool == "invoke_subagent":
        assert by_id[target["route_id"]]["subagent_id"] == child_id
    else:
        assert by_id[target["route_id"]]["worker_name"] == "custom-worker"
    assert by_id[other["route_id"]]["state"] == "planned"
    assert listed["running_verified_count"] == 1
    assert listed["running_reported_count"] == 0
    assert listed["unrouted_agents"] == []
    assert listed["state_counts"]["states"]["working"] == 1
    assert listed["state_counts"]["states"]["planned"] == 1
    assert listed["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}


@pytest.mark.parametrize("reason", ["other_session", "wrong_tool", "cancelled"])
@pytest.mark.parametrize("tool", ["invoke_subagent", "swarm"])
def test_agy_launch_with_disallowed_token_counts_outside_agr(tmp_path, monkeypatch, capsys, reason, tool):
    """Case 2 (#385): disallowed route token is omitted from both started event and attach link."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    plan_session = "11111111-0000-4000-8000-000000000099" if reason == "other_session" else ROOT
    if reason == "wrong_tool":
        plan_chosen = (
            {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}
            if tool == "invoke_subagent"
            else {"model": "agy/flash", "effort": "standard"}
        )
    else:
        plan_chosen = (
            {"model": "agy/flash", "effort": "standard"}
            if tool == "invoke_subagent"
            else {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}
        )
    disallowed = router.plan("agy", {"decision_id": "1" * 64, "chosen": plan_chosen},
                             prompt="target", session_id=plan_session, now="2026-12-09T17:59:00Z")
    if reason == "cancelled":
        router.close_route(disallowed["route_id"], status="cancelled", now="2026-12-09T17:59:30Z")
    # Also ensure an eligible open route of ROOT is NOT taken when a disallowed token is given.
    own_chosen = (
        {"model": "agy/flash", "effort": "standard"}
        if tool == "invoke_subagent"
        else {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}
    )
    own_open = router.plan("agy", {"decision_id": "2" * 64, "chosen": own_chosen},
                           prompt="own open", session_id=ROOT, now="2026-12-09T17:59:40Z")

    if tool == "invoke_subagent":
        tool_args = {"TypeName": "self", "Model": "flash", "Role": "Worker",
                     "Prompt": f"Do work.\nagroute-route: {disallowed['route_id']}"}
        result = _subagent_result(RUNNING)
        child_id = RUNNING
    else:
        tool_args = {"action": "add", "name": disallowed["route_id"],
                     "model": "gemini-4-carbon-medium", "brief": f"Work.\nagroute-route: {disallowed['route_id']}"}
        result = _swarm_added_result(disallowed["route_id"], PARKED)
        child_id = PARKED

    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": tool, "args": tool_args}, "result": result,
    })

    events = _agent_events(router)
    assert [(e["agent_id"], e["event"], e["route_id"]) for e in events] == [(child_id, "started", None)]
    listed = _list_json(cfg, capsys)
    by_id = {r["route_id"]: r for r in listed["routes"]}
    expected_disallowed_state = "cancelled" if reason == "cancelled" else "planned"
    assert by_id[disallowed["route_id"]]["state"] == expected_disallowed_state
    assert by_id[disallowed["route_id"]]["subagent_id"] is None
    assert by_id[disallowed["route_id"]]["agent_id"] is None
    assert by_id[own_open["route_id"]]["state"] == "planned"
    assert by_id[own_open["route_id"]]["subagent_id"] is None
    assert listed["running_verified_count"] == 1
    assert listed["running_reported_count"] == 0
    assert [(a["agent_id"], a["state"]) for a in listed["unrouted_agents"]] == [(child_id, "working")]
    assert listed["state_counts"]["states"]["working"] == 0
    assert listed["state_counts"]["states"]["called_off"] == 0
    assert listed["state_counts"]["states"][expected_disallowed_state] == (1 if reason == "cancelled" else 2)
    assert listed["state_counts"]["outside_agr"] == {"working": 1, "waiting": 0}


def test_agy_launch_without_token_deduplicates_hook_and_tracker(tmp_path, agy_state, monkeypatch, capsys):
    """Case 1 (#385) with live AgyNativeTracker state counts the linked agent once."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    sub_route = router.plan("agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
                            prompt="sub task", session_id=ROOT, now="2026-12-09T17:59:00Z")
    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    agy_state.subagent(ROOT, RUNNING)
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "invoke_subagent",
                     "args": {"TypeName": "self", "Model": "flash", "Prompt": "No token."}},
        "result": _subagent_result(RUNNING),
    })

    listed = _list_json(cfg, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == sub_route["route_id"])
    assert (row["state"], row["subagent_id"], row["agent_id"]) == ("working", RUNNING, RUNNING)
    assert listed["running_verified_count"] == 1
    assert listed["running_reported_count"] == 0
    assert listed["unrouted_agents"] == []
    assert listed["state_counts"]["states"]["working"] == 1
    assert listed["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}


def test_agy_swarm_add_brief_token_and_missing_result_compatibility(tmp_path, monkeypatch, capsys):
    """Swarm add links by brief token on added result and keeps legacy link when result keys are absent."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    brief_route = router.plan("agy", {"decision_id": "1" * 64,
                                      "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                              prompt="brief work", session_id=ROOT, now="2026-12-09T17:59:00Z")
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": "renamed-worker", "model": "gemini-4-carbon-medium",
            "brief": f"brief work\n\nagroute-route: {brief_route['route_id']}",
        }},
        "result": _swarm_added_result("renamed-worker", PARKED),
    })
    listed = _list_json(cfg, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == brief_route["route_id"])
    assert (row["state"], row["worker_name"], row["agent_id"]) == ("working", "renamed-worker", PARKED)

    legacy_route = router.plan("agy", {"decision_id": "2" * 64,
                                       "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                               prompt="legacy work", session_id=ROOT, now="2026-12-09T17:59:10Z")
    _hook(monkeypatch, capsys, cfg, {
        "conversationId": ROOT, "workspacePaths": [str(repo)], "cwd": str(repo),
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "legacy-worker",
                                               "model": "gemini-4-carbon-medium"}},
    })
    assert router.show_route(legacy_route["route_id"], all_repos=False)["worker_name"] == "legacy-worker"


@pytest.mark.parametrize("bad_result", [
    "",
    json.dumps({"status": "rejected", "error": "limit"}),
    "Created At: 2026-12-09T18:00:00Z\nCompleted At: 2026-12-09T18:00:01Z\n" + json.dumps({"status": "rejected"}),
    "Failed to add swarm worker",
    None,
])
@pytest.mark.parametrize("use_token", [True, False])
def test_agy_failed_swarm_add_does_not_link_worker_name(tmp_path, monkeypatch, capsys, bad_result, use_token):
    """Case 3 (#385): failed swarm add with empty or non-added result leaves the route planned."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    route = router.plan("agy", {"decision_id": "1" * 64,
                                "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                        prompt="swarm work", session_id=ROOT, now="2026-12-09T17:59:00Z")
    args = dict(route["invocation"]["parameters"]) if use_token else {
        "action": "add", "name": "failed-worker", "model": "gemini-4-carbon-medium", "brief": "No token.",
    }
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": args}, "result": bad_result,
    })

    assert _agent_events(router) == []
    listed = _list_json(cfg, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == route["route_id"])
    assert row["state"] == "planned"
    assert row["run_state"] == "planned"
    assert row["run_source"] is None
    assert row["agent_id"] is None
    assert listed["running_verified_count"] == 0
    assert listed["running_reported_count"] == 0
    assert listed["unrouted_agents"] == []
    assert listed["state_counts"]["states"]["planned"] == 1
    assert listed["state_counts"]["states"]["unknown"] == 0
    assert listed["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}


def _disallowed_agy_route(repo: Path, router: Router, reason: str, target_tool: str) -> tuple[dict, str]:
    """Create one disallowed `agy` route (`other_session`, `cancelled`, `graded`, or `wrong_tool`)."""
    plan_session = "11111111-0000-4000-8000-000000000099" if reason == "other_session" else ROOT
    swarm_chosen = {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}
    sub_chosen = {"model": "agy/flash", "effort": "standard"}
    plan_chosen = (sub_chosen if target_tool == "swarm" else swarm_chosen) if reason == "wrong_tool" else (
        swarm_chosen if target_tool == "swarm" else sub_chosen
    )
    route = router.plan("agy", {"decision_id": "1" * 64, "chosen": plan_chosen},
                        prompt="disallowed work", session_id=plan_session, now="2026-12-09T17:59:00Z")
    if reason == "cancelled":
        router.close_route(route["route_id"], status="cancelled", now="2026-12-09T17:59:30Z")
        return route, "cancelled"
    if reason == "graded":
        hh_dir = repo / ".git" / "howhard"
        hh_dir.mkdir(parents=True, exist_ok=True)
        (hh_dir / "outcomes.jsonl").write_text(json.dumps({
            "id": "obs-graded-disallowed", "decision_id": route["decision_id"],
            "model": plan_chosen["model"], "effort": plan_chosen["effort"], "outcome": "clean",
            "observed_at": "2026-12-09T17:59:30Z", "graded_at": "2026-12-09T17:59:30Z",
        }) + "\n", encoding="utf-8")
        return route, "clean"
    return route, "planned"


@pytest.mark.parametrize("reason,with_start", [
    ("other_session", True),
    ("wrong_tool", True),
    ("other_session", False),
    ("no_start", False),
])
def test_agy_swarm_kill_omits_route_and_preserves_disallowed_route(tmp_path, agy_state, monkeypatch, capsys, reason, with_start):
    """Blocking 1 (#385): swarm kill writes ended without a route and never kills a disallowed/unstarted route."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    disallowed, expected_state = _disallowed_agy_route(
        repo, router, "other_session" if reason == "no_start" else reason, "swarm",
    )
    worker_name = "worker-unstarted" if reason == "no_start" else f"worker-{disallowed['route_id']}"
    if with_start:
        _hook(monkeypatch, capsys, cfg, {
            "hookEventName": "PostToolUse", "conversationId": ROOT,
            "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": worker_name,
                                                   "model": "gemini-4-carbon-medium",
                                                   "brief": f"Work.\nagroute-route: {disallowed['route_id']}"}},
            "result": _swarm_added_result(worker_name, PARKED),
        })
    agy_state.swarm(ROOT, {worker_name: {"conversation_id": PARKED, "role": "worker",
                                         "phase": "KILLED", "killed": True,
                                         "applied_model": "gemini-4-carbon-medium"}})
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {"action": "kill", "name": worker_name}},
    })

    ended = [e for e in _agent_events(router) if e["event"] == "ended"]
    assert [(e["agent_id"], e["reason"], e["route_id"]) for e in ended] == [(PARKED, "killed", None)]
    listed = _list_json(cfg, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == disallowed["route_id"])
    assert (row["state"], row["route_status"], row["agent_id"]) == (expected_state, "routed", None)
    assert listed["state_counts"]["states"]["killed"] == 0
    assert listed["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}


@pytest.mark.parametrize("reason", ["other_session", "cancelled", "graded", "wrong_tool"])
def test_agy_scan_swarm_members_ignores_disallowed_route(tmp_path, agy_state, monkeypatch, capsys, reason):
    """Point 2 (#385): hook writes route_refused on disallowed swarm add, so scan keeps it out of the route."""
    from agroute.routes import load_hook_routes, load_repository_routes

    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    disallowed, expected_state = _disallowed_agy_route(repo, router, reason, "swarm")
    own_open = router.plan("agy", {"decision_id": "2" * 64,
                                    "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                           prompt="own open swarm", session_id=ROOT, now="2026-12-09T17:59:40Z")

    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": disallowed["route_id"], "model": "gemini-4-carbon-medium",
            "brief": f"Work.\nagroute-route: {disallowed['route_id']}",
        }},
        "result": _swarm_added_result(disallowed["route_id"], RUNNING),
    })
    events = _agent_events(router)
    assert len(events) == 1
    assert (events[0]["route_id"], events[0].get("route_refused")) == (None, [disallowed["route_id"]])

    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    agy_state.swarm(ROOT, {disallowed["route_id"]: {
        "conversation_id": RUNNING, "role": "worker", "phase": "RUNNING", "killed": False,
        "applied_model": "gemini-4-carbon-medium",
    }})

    listed = _list_json(cfg, capsys)
    by_id = {r["route_id"]: r for r in listed["routes"]}
    assert by_id[disallowed["route_id"]]["state"] == expected_state
    assert by_id[disallowed["route_id"]]["agent_id"] is None
    assert by_id[own_open["route_id"]]["state"] == "planned"
    assert by_id[own_open["route_id"]]["agent_id"] is None
    assert listed["running_verified_count"] == 1
    assert [(a["agent_id"], a["state"]) for a in listed["unrouted_agents"]] == [(RUNNING, "working")]
    assert listed["state_counts"]["states"]["working"] == 0
    assert listed["state_counts"]["outside_agr"] == {"working": 1, "waiting": 0}
    full = {r["route_id"]: r for r in load_repository_routes(repo, router.config.state_root, "repo")}
    assert full[disallowed["route_id"]]["agent_id"] is None
    hook_rows = {
        r["route_id"]: r for r in load_hook_routes(
            repo, router.config.state_root, "repo", route_ids={disallowed["route_id"]}, open_only=False,
        )
    }
    assert hook_rows[disallowed["route_id"]]["agent_id"] is None


@pytest.mark.parametrize("reason", ["other_session", "cancelled", "graded", "wrong_tool"])
def test_agy_scan_transcript_ignores_disallowed_route(tmp_path, agy_state, monkeypatch, capsys, reason):
    """Point 2 (#385): hook writes route_refused on disallowed invoke_subagent, so transcript scan keeps it out."""
    from agroute.routes import load_hook_routes, load_repository_routes

    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    disallowed, expected_state = _disallowed_agy_route(repo, router, reason, "invoke_subagent")
    own_open = router.plan("agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
                           prompt="own open sub", session_id=ROOT, now="2026-12-09T17:59:40Z")

    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Role": "Worker",
            "Prompt": f"Work.\nagroute-route: {disallowed['route_id']}",
        }},
        "result": _subagent_result(RUNNING),
    })
    events = _agent_events(router)
    assert len(events) == 1
    assert (events[0]["route_id"], events[0].get("route_refused")) == (None, [disallowed["route_id"]])

    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    agy_state.subagent(ROOT, RUNNING)
    agy_state.transcript(RUNNING, f"Work.\nagroute-route: {disallowed['route_id']}", "gemini-3.5-flash")

    listed = _list_json(cfg, capsys)
    by_id = {r["route_id"]: r for r in listed["routes"]}
    assert by_id[disallowed["route_id"]]["state"] == expected_state
    assert by_id[disallowed["route_id"]]["subagent_id"] is None
    assert by_id[disallowed["route_id"]]["agent_id"] is None
    assert by_id[own_open["route_id"]]["state"] == "planned"
    assert by_id[own_open["route_id"]]["agent_id"] is None
    assert listed["running_verified_count"] == 1
    assert [(a["agent_id"], a["state"]) for a in listed["unrouted_agents"]] == [(RUNNING, "working")]
    assert listed["state_counts"]["states"]["working"] == 0
    assert listed["state_counts"]["outside_agr"] == {"working": 1, "waiting": 0}
    full = {r["route_id"]: r for r in load_repository_routes(repo, router.config.state_root, "repo")}
    assert full[disallowed["route_id"]]["agent_id"] is None
    hook_rows = {
        r["route_id"]: r for r in load_hook_routes(
            repo, router.config.state_root, "repo", route_ids={disallowed["route_id"]}, open_only=False,
        )
    }
    assert hook_rows[disallowed["route_id"]]["agent_id"] is None


@pytest.mark.parametrize("bad_cid", ["../escape", "bad id", "", None, ROOT])
def test_agy_swarm_add_invalid_conversation_id_records_nothing(tmp_path, monkeypatch, capsys, bad_cid):
    """Small 3 (#385): swarm add with status=added and missing/bad/own conversation_id records nothing."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    route = router.plan("agy", {"decision_id": "1" * 64,
                                "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                        prompt="swarm work", session_id=ROOT, now="2026-12-09T17:59:00Z")
    result = {"status": "added", "name": "from-result-bad-cid", "model": "gemini-4-carbon-medium"}
    if bad_cid is not None:
        result["conversation_id"] = bad_cid
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": "from-args-bad-cid", "model": "gemini-4-carbon-medium",
            "brief": f"Work.\nagroute-route: {route['route_id']}",
        }},
        "result": json.dumps(result),
    })

    assert _agent_events(router) == []
    assert [r for r in read_route_records(router.config.state_root)
            if r.get("format") == "agroute-route-attach-v1"] == []
    listed = _list_json(cfg, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == route["route_id"])
    assert (row["state"], row["run_state"], row["agent_id"]) == ("planned", "planned", None)


@pytest.mark.parametrize("with_token", [True, False])
def test_agy_swarm_add_worker_name_from_result_only(tmp_path, monkeypatch, capsys, with_token):
    """Small 4 (#385): worker name absent from swarm add args is taken from the added result."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    route = router.plan("agy", {"decision_id": "1" * 64,
                                "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                        prompt="swarm work", session_id=ROOT, now="2026-12-09T17:59:00Z")
    brief = f"Work.\nagroute-route: {route['route_id']}" if with_token else "Work without token."
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {"action": "add", "model": "gemini-4-carbon-medium", "brief": brief}},
        "result": _swarm_added_result("result-only-worker", PARKED),
    })

    assert [(e["agent_id"], e["event"], e["route_id"]) for e in _agent_events(router)] == [
        (PARKED, "started", route["route_id"]),
    ]
    listed = _list_json(cfg, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == route["route_id"])
    assert (row["state"], row["worker_name"], row["agent_id"]) == ("working", "result-only-worker", PARKED)


@pytest.mark.parametrize("tool", ["invoke_subagent", "swarm"])
def test_agy_launch_unowned_route_in_other_repo_stores_started_and_attach_there(tmp_path, monkeypatch, capsys, tool):
    """Small 4 (#385): unowned token route in another registered repo stores started and attach in its store."""
    import subprocess
    from agroute import routes

    repos = {}
    for label in ("repo_a", "repo_b"):
        rpath = tmp_path / label
        rpath.mkdir()
        subprocess.run(["git", "-C", str(rpath), "init", "-q"], check=True)
        cfg = rpath / "agroute.toml"
        cfg.write_text(
            '[agents.agy]\nplan = "ultra-200"\n'
            '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n'
            '[[agents.agy.native_candidates]]\nmodel = "flash"\neffort = "standard"\n',
            encoding="utf-8",
        )
        rt = Router(cfg, project=rpath, include_user_config=False)
        rt.usage_set("agy", session_used_pct=10.0, session_reset_at="2026-12-09T23:00:00Z",
                     weekly_used_pct=10.0, weekly_reset_at="2026-12-14T00:00:00Z", now="2026-12-09T17:58:30Z")
        routes.register_repository(rt.config)
        repos[label] = (rpath, cfg, rt)

    repo_a, cfg_a, router_a = repos["repo_a"]
    _, _, router_b = repos["repo_b"]
    chosen = ({"model": "agy/flash", "effort": "standard"} if tool == "invoke_subagent"
              else {"model": "agy/gemini-4-carbon-medium", "effort": "medium"})
    unowned = router_b.plan("agy", {"decision_id": "1" * 64, "chosen": chosen},
                            prompt="other repo task", session_id=None, now="2026-12-09T17:59:00Z")
    assert unowned.get("owner_session") is None

    monkeypatch.chdir(repo_a)
    if tool == "invoke_subagent":
        tool_args = {"TypeName": "self", "Model": "flash",
                     "Prompt": f"Do work.\nagroute-route: {unowned['route_id']}"}
        result, child_id = _subagent_result(RUNNING), RUNNING
    else:
        tool_args = {"action": "add", "name": unowned["route_id"],
                     "model": "gemini-4-carbon-medium", "brief": f"Do work.\nagroute-route: {unowned['route_id']}"}
        result, child_id = _swarm_added_result(unowned["route_id"], PARKED), PARKED

    _hook(monkeypatch, capsys, cfg_a, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_a)], "cwd": str(repo_a), "error": "",
        "toolCall": {"name": tool, "args": tool_args}, "result": result,
    })

    assert _agent_events(router_a) == []
    assert [(e["agent_id"], e["event"], e["route_id"]) for e in _agent_events(router_b)] == [
        (child_id, "started", unowned["route_id"]),
    ]
    attaches_b = [r for r in read_route_records(router_b.config.state_root)
                  if r.get("format") == "agroute-route-attach-v1"]
    assert len(attaches_b) == 1 and attaches_b[0]["route_id"] == unowned["route_id"]
    listed = _list_json(cfg_a, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == unowned["route_id"])
    assert (row["state"], row["agent_id"]) == ("working", child_id)
    assert listed["running_verified_count"] == 1
    assert listed["unrouted_agents"] == []


def test_agy_refused_routes_order_incremental_v2_and_other_child(tmp_path, agy_state, monkeypatch, capsys):
    """Points 2 & 4 (#385): order-independent refusal, version-2 summary/incremental read, no cross-child leak."""
    from agroute.route_store import indexed_store, read_event_summaries
    from agroute.routes import _agent_events_by_agent, load_repository_routes

    rid_bad = "route-000000000001"
    rid_ok = "route-000000000002"
    refuse_rec = {
        "format": "agroute-agent-event-v1", "host": "agy", "agent_id": PARKED, "owner_session_id": ROOT,
        "event": "started", "reason": None, "source": "hook:PostToolUse:swarm",
        "at": "2026-12-09T18:00:00Z", "route_id": None, "route_refused": [rid_bad], "model": None,
    }
    scan_rec = {
        "format": "agroute-agent-event-v1", "host": "agy", "agent_id": PARKED, "owner_session_id": ROOT,
        "event": "started", "reason": None, "source": "state:conversation_summaries",
        "at": "2026-12-09T18:00:01Z", "route_id": rid_bad, "route_source": "agy", "model": None,
    }
    other_child_rec = {**scan_rec, "agent_id": RUNNING}
    allowed_same_child = {**scan_rec, "route_id": rid_ok}

    for ordered in ([refuse_rec, scan_rec], [scan_rec, refuse_rec]):
        by_ag = _agent_events_by_agent(ordered)
        assert by_ag[("agy", PARKED)]["route_id"] is None
    assert _agent_events_by_agent([refuse_rec, scan_rec, other_child_rec])[("agy", RUNNING)]["route_id"] == rid_bad
    assert _agent_events_by_agent([refuse_rec, scan_rec, allowed_same_child])[("agy", PARKED)]["route_id"] == rid_ok

    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    sub_route = router.plan("agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
                            prompt="sub work", session_id=ROOT, now="2026-12-09T17:59:00Z")
    # Also plan two matching swarm routes so an untokenized launch is ambiguous and gets NO route_refused field.
    router.plan("agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                prompt="swarm one", session_id=ROOT, now="2026-12-09T17:59:10Z")
    router.plan("agy", {"decision_id": "3" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                prompt="swarm two", session_id=ROOT, now="2026-12-09T17:59:20Z")
    # Warm the version-2 index and _Store cache before the incremental hook append.
    warm = router.snapshot(all_repos=False, now="2026-12-09T18:00:00Z")
    assert warm["running_verified_count"] == 0

    # Child 1 (PARKED) tries wrong tool (swarm add naming invoke_subagent route) -> refused;
    # untokenized ambiguous swarm add gets NO route_refused field; Child 2 (RUNNING) links sub_route cleanly.
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": sub_route["route_id"], "model": "gemini-4-carbon-medium",
            "brief": f"Wrong tool.\nagroute-route: {sub_route['route_id']}",
        }},
        "result": _swarm_added_result(sub_route["route_id"], PARKED),
    })
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "ambiguous", "model": "gemini-4-carbon-medium"}},
        "result": _swarm_added_result("ambiguous", "22222222-0000-4000-8000-000000000019"),
    })
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Good.\nagroute-route: {sub_route['route_id']}",
        }},
        "result": _subagent_result(RUNNING),
    })

    by_agent_ev = {e["agent_id"]: e for e in _agent_events(router)}
    assert by_agent_ev[PARKED]["route_refused"] == [sub_route["route_id"]]
    assert "route_refused" not in by_agent_ev["22222222-0000-4000-8000-000000000019"]
    assert "route_refused" not in by_agent_ev[RUNNING]

    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(PARKED, status=RUN, parent=ROOT)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    agy_state.swarm(ROOT, {sub_route["route_id"]: {
        "conversation_id": PARKED, "role": "worker", "phase": "RUNNING", "killed": False,
        "applied_model": "gemini-4-carbon-medium",
    }})
    agy_state.subagent(ROOT, RUNNING)
    agy_state.transcript(RUNNING, f"Good.\nagroute-route: {sub_route['route_id']}", "gemini-3.5-flash")

    inc = router.snapshot(all_repos=False, now="2026-12-09T18:05:00Z")
    with indexed_store(router.config.state_root) as db:
        assert db is not None
        assert db.execute("SELECT version FROM route_index_meta").fetchone() == (2,)
        seqs = [r[0] for r in db.execute(
            "SELECT sequence FROM indexed WHERE kind='agent' AND agent=?", (PARKED,)
        )]
        assert read_event_summaries(db, seqs)[seqs[0]].get("route_refused") == [sub_route["route_id"]]

    full_rows = {r["route_id"]: r for r in load_repository_routes(repo, router.config.state_root, "repo")}
    inc_sub = next(r for r in inc["routes"] if r["route_id"] == sub_route["route_id"])
    assert inc_sub["state"] == full_rows[sub_route["route_id"]]["state"] == "working"
    assert inc_sub["agent_id"] == full_rows[sub_route["route_id"]]["agent_id"] == RUNNING
    assert inc["running_verified_count"] == 3
    assert [(a["agent_id"], a["state"]) for a in inc["unrouted_agents"]] == [
        (PARKED, "working"),
        ("22222222-0000-4000-8000-000000000019", "working"),
    ]


@pytest.mark.parametrize("case", ["own_session", "unowned", "other_session", "graded_running"])
@pytest.mark.parametrize("tool", ["swarm", "invoke_subagent"])
def test_agy_scan_without_hook_session_ownership_and_graded(tmp_path, agy_state, monkeypatch, capsys, case, tool):
    """Point 3 (#385): without a hook, scan links own/unowned/graded-running routes and rejects other sessions."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    chosen = (
        {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}
        if tool == "swarm" else {"model": "agy/flash", "effort": "standard"}
    )
    sess = (
        "11111111-0000-4000-8000-000000000099" if case == "other_session"
        else None if case == "unowned"
        else ROOT
    )
    route = router.plan("agy", {"decision_id": "1" * 64, "chosen": chosen},
                        prompt="scan work", session_id=sess, now="2026-12-09T17:59:00Z")
    if case in ("other_session", "unowned"):
        # Ensure ROOT is a known session of the repo so the scan inspects ROOT's runtime state.
        own_open = router.plan("agy", {"decision_id": "2" * 64, "chosen": chosen},
                               prompt="own open", session_id=ROOT, now="2026-12-09T17:59:10Z")
    if case == "graded_running":
        hh_dir = repo / ".git" / "howhard"
        hh_dir.mkdir(parents=True, exist_ok=True)
        (hh_dir / "outcomes.jsonl").write_text(json.dumps({
            "id": "obs-graded-running", "decision_id": route["decision_id"],
            "model": chosen["model"], "effort": chosen["effort"], "outcome": "clean",
            "observed_at": "2026-12-09T17:59:30Z", "graded_at": "2026-12-09T17:59:30Z",
        }) + "\n", encoding="utf-8")

    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(RUNNING, status=RUN, parent=ROOT)
    if tool == "swarm":
        agy_state.swarm(ROOT, {route["route_id"]: {
            "conversation_id": RUNNING, "role": "worker", "phase": "RUNNING", "killed": False,
            "applied_model": "gemini-4-carbon-medium",
        }})
    else:
        agy_state.subagent(ROOT, RUNNING)
        agy_state.transcript(RUNNING, f"Work.\nagroute-route: {route['route_id']}", "gemini-3.5-flash")

    listed = _list_json(cfg, capsys)
    by_id = {r["route_id"]: r for r in listed["routes"]}
    if case == "other_session":
        assert by_id[route["route_id"]]["state"] == "planned"
        assert by_id[route["route_id"]]["agent_id"] is None
        assert by_id[own_open["route_id"]]["state"] == "planned"
        assert listed["running_verified_count"] == 1
        assert [(a["agent_id"], a["state"]) for a in listed["unrouted_agents"]] == [(RUNNING, "working")]
        assert listed["state_counts"]["states"]["working"] == 0
        assert listed["state_counts"]["outside_agr"] == {"working": 1, "waiting": 0}
    else:
        assert by_id[route["route_id"]]["state"] == "working"
        assert by_id[route["route_id"]]["agent_id"] == RUNNING
        assert listed["running_verified_count"] == 1
        assert listed["unrouted_agents"] == []
        assert listed["state_counts"]["states"]["working"] == 1
        assert listed["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}


@pytest.mark.parametrize("order", ["refused_then_allowed", "allowed_then_refused"])
@pytest.mark.parametrize("tool", ["swarm", "invoke_subagent"])
def test_agy_refused_then_allowed_same_agent_keeps_route(tmp_path, agy_state, monkeypatch, capsys, order, tool):
    """Review 2 (#385): route_refused blocks only scan links; a hook-recorded route for the same agent wins."""
    from agroute.routes import _agent_events_by_agent

    rid_good = "route-000000000001"
    rid_other = "route-000000000002"
    refuse_ev = {
        "format": "agroute-agent-event-v1", "host": "agy", "agent_id": PARKED, "owner_session_id": ROOT,
        "event": "started", "reason": None, "source": f"hook:PostToolUse:{tool}",
        "at": "2026-12-09T18:00:00Z", "route_id": None, "route_refused": [rid_good, rid_other], "model": None,
    }
    allow_ev = {
        "format": "agroute-agent-event-v1", "host": "agy", "agent_id": PARKED, "owner_session_id": ROOT,
        "event": "started", "reason": None, "source": f"hook:PostToolUse:{tool}",
        "at": "2026-12-09T18:00:05Z", "route_id": rid_good, "model": None,
    }
    scan_ev = {
        "format": "agroute-agent-event-v1", "host": "agy", "agent_id": PARKED, "owner_session_id": ROOT,
        "event": "started", "reason": None, "source": "state:conversation_summaries",
        "at": "2026-12-09T18:00:10Z", "route_id": rid_good, "route_source": "agy", "model": None,
    }
    for events in (
        [refuse_ev, allow_ev],
        [allow_ev, refuse_ev],
        [scan_ev, refuse_ev, allow_ev],
        [allow_ev, scan_ev, refuse_ev],
    ):
        assert _agent_events_by_agent(events)[("agy", PARKED)]["route_id"] == rid_good
    for events in ([refuse_ev, scan_ev], [scan_ev, refuse_ev]):
        assert _agent_events_by_agent(events)[("agy", PARKED)]["route_id"] is None

    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    chosen = (
        {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}
        if tool == "swarm" else {"model": "agy/flash", "effort": "standard"}
    )
    target = router.plan("agy", {"decision_id": "1" * 64, "chosen": chosen},
                         prompt="target work", session_id=ROOT, now="2026-12-09T17:59:00Z")
    other = router.plan("agy", {"decision_id": "2" * 64, "chosen": chosen},
                        prompt="other work", session_id=ROOT, now="2026-12-09T17:59:10Z")

    def fire(kind: str, now: str) -> None:
        if tool == "swarm":
            brief = (
                f"Both.\nagroute-route: {target['route_id']}\n\nagroute-route: {other['route_id']}"
                if kind == "refuse" else f"Allowed.\nagroute-route: {target['route_id']}"
            )
            _hook(monkeypatch, capsys, cfg, {
                "hookEventName": "PostToolUse", "conversationId": ROOT,
                "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
                "toolCall": {"name": "swarm", "args": {
                    "action": "add", "name": target["route_id"], "model": "gemini-4-carbon-medium", "brief": brief,
                }},
                "result": _swarm_added_result(target["route_id"], PARKED),
            }, now=now)
        else:
            prompt = (
                f"Both.\nagroute-route: {target['route_id']}\n\nagroute-route: {other['route_id']}"
                if kind == "refuse" else f"Allowed.\nagroute-route: {target['route_id']}"
            )
            _hook(monkeypatch, capsys, cfg, {
                "hookEventName": "PostToolUse", "conversationId": ROOT,
                "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
                "toolCall": {"name": "invoke_subagent", "args": {
                    "TypeName": "self", "Model": "flash", "Prompt": prompt,
                }},
                "result": _subagent_result(PARKED),
            }, now=now)

    first, second = ("refuse", "allow") if order == "refused_then_allowed" else ("allow", "refuse")
    fire(first, "2026-12-09T18:00:00Z")
    fire(second, "2026-12-09T18:00:05Z")

    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(PARKED, status=RUN, parent=ROOT)
    if tool == "swarm":
        agy_state.swarm(ROOT, {target["route_id"]: {
            "conversation_id": PARKED, "role": "worker", "phase": "RUNNING", "killed": False,
            "applied_model": "gemini-4-carbon-medium",
        }})
    else:
        agy_state.subagent(ROOT, PARKED)
        agy_state.transcript(PARKED, f"Allowed.\nagroute-route: {target['route_id']}", "gemini-3.5-flash")

    listed = _list_json(cfg, capsys)
    by_id = {r["route_id"]: r for r in listed["routes"]}
    assert by_id[target["route_id"]]["state"] == "working"
    assert by_id[target["route_id"]]["agent_id"] == PARKED
    assert by_id[other["route_id"]]["state"] == "planned"
    assert listed["running_verified_count"] == 1
    assert listed["unrouted_agents"] == []
    assert listed["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}


@pytest.mark.parametrize("result_key", ["toolResult", "tool_response"])
@pytest.mark.parametrize("bad_result", ["", json.dumps({"status": "rejected"}), None])
def test_agy_failed_swarm_add_legacy_result_fields_leave_route_planned(
    tmp_path, monkeypatch, capsys, result_key, bad_result
):
    """Review 2 (#385): failed or empty swarm add in toolResult or tool_response leaves the route planned."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    route = router.plan("agy", {"decision_id": "1" * 64,
                                "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
                        prompt="swarm work", session_id=ROOT, now="2026-12-09T17:59:00Z")
    _hook(monkeypatch, capsys, cfg, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": "failed-worker", "model": "gemini-4-carbon-medium",
            "brief": f"Work.\nagroute-route: {route['route_id']}",
        }},
        result_key: bad_result,
    })

    assert _agent_events(router) == []
    assert [r for r in read_route_records(router.config.state_root)
            if r.get("format") == "agroute-route-attach-v1"] == []
    listed = _list_json(cfg, capsys)
    row = next(r for r in listed["routes"] if r["route_id"] == route["route_id"])
    assert (row["state"], row["run_state"], row["agent_id"]) == ("planned", "planned", None)
    assert listed["state_counts"]["states"]["planned"] == 1


def test_agy_late_swarm_add_hook_does_not_revive_ended_worker_but_new_launch_works(
    tmp_path, agy_state, monkeypatch, capsys
):
    """Issue #399 (1): late swarm add hook never revives an ended worker; a real new launch still works."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    route_done = router.plan(
        "agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="swarm done", session_id=ROOT, now="2026-12-09T17:59:00Z",
    )
    route_killed = router.plan(
        "agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="swarm killed", session_id=ROOT, now="2026-12-09T17:59:05Z",
    )
    base = {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
    }

    # Both workers already ended at 18:00:01 in Antigravity runtime state before their swarm add hooks arrive.
    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(FINISHED, status=IDLE, parent=ROOT, modified="2026-12-09 18:00:01+00:00")
    agy_state.conversation(KILLED, status=IDLE, killed=True, parent=ROOT, modified="2026-12-09 18:00:01+00:00")
    agy_state.swarm(ROOT, {
        route_done["route_id"]: {
            "conversation_id": FINISHED, "role": "worker", "phase": "WAITING", "killed": False,
            "applied_model": "gemini-4-carbon-medium",
        },
        route_killed["route_id"]: {
            "conversation_id": KILLED, "role": "worker", "phase": "KILLED", "killed": True,
            "applied_model": "gemini-4-carbon-medium",
        },
    })

    # Late swarm add hooks arrive at 18:00:03.
    for route, child in ((route_done, FINISHED), (route_killed, KILLED)):
        _hook(monkeypatch, capsys, cfg, {
            **base,
            "toolCall": {"name": "swarm", "args": {
                "action": "add", "name": route["route_id"], "model": "gemini-4-carbon-medium",
                "brief": f"Work.\nagroute-route: {route['route_id']}",
            }},
            "result": _swarm_added_result(route["route_id"], child),
        }, now="2026-12-09T18:00:03Z")

    listed = _list_json(cfg, capsys, now="2026-12-09T18:00:05Z")
    by_id = {r["route_id"]: r for r in listed["routes"]}
    assert by_id[route_done["route_id"]]["state"] == "waiting"
    assert by_id[route_killed["route_id"]]["state"] == "killed"
    assert listed["running_verified_count"] == 0
    assert listed["state_counts"]["states"]["working"] == 0
    assert listed["state_counts"]["outside_agr"] == {"working": 0, "waiting": 0}

    # A real new swarm launch after those ends still counts as working.
    route_new = router.plan(
        "agy", {"decision_id": "3" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="swarm new", session_id=ROOT, now="2026-12-09T18:01:00Z",
    )
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": route_new["route_id"], "model": "gemini-4-carbon-medium",
            "brief": f"New work.\nagroute-route: {route_new['route_id']}",
        }},
        "result": _swarm_added_result(route_new["route_id"], RUNNING),
    }, now="2026-12-09T18:01:05Z")

    listed_new = _list_json(cfg, capsys, now="2026-12-09T18:01:10Z")
    by_id_new = {r["route_id"]: r for r in listed_new["routes"]}
    assert by_id_new[route_new["route_id"]]["state"] == "working"
    assert by_id_new[route_new["route_id"]]["agent_id"] == RUNNING
    assert by_id_new[route_done["route_id"]]["state"] == "waiting"
    assert by_id_new[route_killed["route_id"]]["state"] == "killed"
    assert listed_new["running_verified_count"] == 1

    # Waking the idle worker in runtime state still counts as working.
    agy_state.conversation(FINISHED, status=RUN, parent=ROOT, modified="2026-12-09 18:02:00+00:00")
    listed_wake = _list_json(cfg, capsys, now="2026-12-09T18:02:05Z")
    assert {r["route_id"]: r["state"] for r in listed_wake["routes"]}[route_done["route_id"]] == "working"


def test_agy_kill_leaves_unlaunched_planned_routes_planned(tmp_path, agy_state, monkeypatch, capsys):
    """Issue #399 (2): swarm kill and manage_subagents kill_all never end routes that were never launched."""
    repo, cfg, router = _agy_launch_repo(tmp_path, monkeypatch)
    r_swarm_owned = router.plan(
        "agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="planned swarm owned", session_id=ROOT, now="2026-12-09T17:59:00Z",
    )
    r_swarm_unowned = router.plan(
        "agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="planned swarm unowned", session_id=None, now="2026-12-09T17:59:05Z",
    )
    r_sub_owned = router.plan(
        "agy", {"decision_id": "3" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="planned subagent", session_id=ROOT, now="2026-12-09T17:59:10Z",
    )
    base = {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo)], "cwd": str(repo), "error": "",
    }

    for r in (r_swarm_owned, r_swarm_unowned):
        _hook(monkeypatch, capsys, cfg, {
            **base,
            "toolCall": {"name": "swarm", "args": {"action": "kill", "name": r["invocation"]["parameters"]["name"]}},
        }, now="2026-12-09T18:00:00Z")
    _hook(monkeypatch, capsys, cfg, {
        **base,
        "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}},
    }, now="2026-12-09T18:00:05Z")

    assert [r for r in read_route_records(router.config.state_root)
            if r.get("format") == "agroute-route-ended-v1"] == []
    listed = _list_json(cfg, capsys, now="2026-12-09T18:00:10Z")
    by_id = {r["route_id"]: r for r in listed["routes"]}
    for r in (r_swarm_owned, r_swarm_unowned, r_sub_owned):
        row = by_id[r["route_id"]]
        assert (row["state"], row["route_status"], row["run_state"]) == ("planned", "routed", "planned")
    assert listed["state_counts"]["states"]["killed"] == 0


@pytest.mark.parametrize("action", ["kill", "kill_all"])
def test_agy_manage_subagents_kill_ends_unowned_linked_route_in_route_store(
    tmp_path, agy_state, monkeypatch, capsys, action
):
    """Issue #399 (3): manage_subagents kill/kill_all ends an unowned linked route and stores the end in its store."""
    other_sid = "11111111-0000-4000-8000-000000000099"
    foreign_child = "22222222-0000-4000-8000-000000000099"
    (tmp_path / "cur").mkdir()
    (tmp_path / "other").mkdir()
    repo_cur, cfg_cur, router_cur = _agy_launch_repo(tmp_path / "cur", monkeypatch)
    repo_other, cfg_other, router_other = _agy_launch_repo(tmp_path / "other", monkeypatch)
    monkeypatch.chdir(repo_cur)

    # Plan an unowned route in repo_other, plus another session's unowned route in repo_other.
    r_target = router_other.plan(
        "agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="unowned target", session_id=None, now="2026-12-09T17:59:00Z",
    )
    r_foreign = router_other.plan(
        "agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="foreign unowned", session_id=None, now="2026-12-09T17:59:05Z",
    )
    # Register repo_cur too so both repos exist in the registry while hooks run from repo_cur.
    router_cur.plan(
        "agy", {"decision_id": "3" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="unrelated current repo", session_id=other_sid, now="2026-12-09T17:59:10Z",
    )

    # Launch r_target from ROOT while cwd/config is repo_cur; launch r_foreign from other_sid.
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Work.\nagroute-route: {r_target['route_id']}",
        }},
        "result": _subagent_result(PARKED),
    }, now="2026-12-09T18:00:00Z")
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": other_sid,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Foreign.\nagroute-route: {r_foreign['route_id']}",
        }},
        "result": _subagent_result(foreign_child),
    }, now="2026-12-09T18:00:01Z")

    # Runtime state shows PARKED running under ROOT, foreign_child running under other_sid.
    agy_state.hold(ROOT)
    agy_state.hold(other_sid)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(PARKED, status=RUN, parent=ROOT, modified="2026-12-09 18:00:02+00:00")
    agy_state.subagent(ROOT, PARKED, state="SUBAGENT_STATE_ALIVE")
    agy_state.conversation(other_sid, status=RUN, not_fully_idle=True)
    agy_state.conversation(foreign_child, status=RUN, parent=other_sid, modified="2026-12-09 18:00:02+00:00")
    agy_state.subagent(other_sid, foreign_child, state="SUBAGENT_STATE_ALIVE")

    kill_args = (
        {"Action": "kill", "ConversationIds": [PARKED, foreign_child]}
        if action == "kill" else {"Action": "kill_all"}
    )
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "manage_subagents", "args": kill_args},
    }, now="2026-12-09T18:00:10Z")

    # The end of PARKED and its route belong in repo_other's store, not repo_cur's.
    cur_agent_ends = [e for e in _agent_events(router_cur) if e["agent_id"] == PARKED and e["event"] == "ended"]
    other_agent_ends = [e for e in _agent_events(router_other) if e["agent_id"] == PARKED and e["event"] == "ended"]
    assert cur_agent_ends == []
    assert [(e["agent_id"], e["reason"]) for e in other_agent_ends] == [(PARKED, "killed")]

    other_route_ends = [
        r for r in read_route_records(router_other.config.state_root)
        if r.get("format") == "agroute-route-ended-v1"
    ]
    assert [r["route_id"] for r in other_route_ends] == [r_target["route_id"]]

    listed = _list_json(cfg_other, capsys, now="2026-12-09T18:00:15Z")
    by_id = {r["route_id"]: r for r in listed["routes"]}
    assert (by_id[r_target["route_id"]]["state"], by_id[r_target["route_id"]]["route_status"]) == ("killed", "done")
    assert (by_id[r_foreign["route_id"]]["state"], by_id[r_foreign["route_id"]]["route_status"]) == ("working", "routed")


def test_agy_swarm_kill_ends_unowned_linked_route_in_route_store(tmp_path, agy_state, monkeypatch, capsys):
    """Issue #399 (3): swarm kill stores both route end and agent end in the unowned route's store."""
    (tmp_path / "cur").mkdir()
    (tmp_path / "other").mkdir()
    repo_cur, cfg_cur, router_cur = _agy_launch_repo(tmp_path / "cur", monkeypatch)
    repo_other, cfg_other, router_other = _agy_launch_repo(tmp_path / "other", monkeypatch)
    monkeypatch.chdir(repo_cur)

    r_target = router_other.plan(
        "agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="unowned swarm target", session_id=None, now="2026-12-09T17:59:00Z",
    )
    worker_name = f"w-{r_target['route_id']}"
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": worker_name, "model": "gemini-4-carbon-medium",
            "brief": f"Work.\nagroute-route: {r_target['route_id']}",
        }},
        "result": _swarm_added_result(worker_name, PARKED),
    }, now="2026-12-09T18:00:00Z")

    agy_state.hold(ROOT)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(PARKED, status=RUN, parent=ROOT, modified="2026-12-09 18:00:02+00:00")
    agy_state.swarm(ROOT, {worker_name: {
        "conversation_id": PARKED, "role": "worker", "phase": "KILLED", "killed": True,
        "applied_model": "gemini-4-carbon-medium",
    }})

    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "swarm", "args": {"action": "kill", "name": worker_name}},
    }, now="2026-12-09T18:00:10Z")

    assert [e for e in _agent_events(router_cur) if e["agent_id"] == PARKED] == []
    other_ends = [e for e in _agent_events(router_other) if e["agent_id"] == PARKED and e["event"] == "ended"]
    assert [(e["agent_id"], e["reason"]) for e in other_ends] == [(PARKED, "killed")]
    listed = _list_json(cfg_other, capsys, now="2026-12-09T18:00:15Z")
    row = next(r for r in listed["routes"] if r["route_id"] == r_target["route_id"])
    assert (row["state"], row["route_status"]) == ("killed", "done")


@pytest.mark.parametrize("tool", ["invoke_subagent", "swarm"])
def test_agy_kill_ends_attached_route_in_other_repo_when_start_is_in_current_repo(
    tmp_path, agy_state, monkeypatch, capsys, tool
):
    """Issue #399: kill in repo A still ends a route attached only in repo B when the agent start is in repo A."""
    from agroute.native_agy import agent_event
    from agroute.route_store import append_route_records

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    repo_a, cfg_a, router_a = _agy_launch_repo(tmp_path / "a", monkeypatch)
    repo_b, cfg_b, router_b = _agy_launch_repo(tmp_path / "b", monkeypatch)
    monkeypatch.chdir(repo_a)

    chosen = (
        {"model": "agy/flash", "effort": "standard"}
        if tool == "invoke_subagent"
        else {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}
    )
    route_b = router_b.plan(
        "agy", {"decision_id": "1" * 64, "chosen": chosen},
        prompt="attached in b", session_id=ROOT, now="2026-12-09T17:59:00Z",
    )
    worker_name = f"w-{route_b['route_id']}"
    attach = (
        {"format": "agroute-route-attach-v1", "route_id": route_b["route_id"],
         "attached_at": "2026-12-09T18:00:00Z", "subagent_id": PARKED}
        if tool == "invoke_subagent"
        else {"format": "agroute-route-attach-v1", "route_id": route_b["route_id"],
              "attached_at": "2026-12-09T18:00:00Z", "worker_name": worker_name}
    )
    append_route_records(router_b.config.state_root, [attach])
    append_route_records(router_a.config.state_root, [
        agent_event(agent_id=PARKED, owner_session_id=ROOT, event="started",
                    source=f"hook:PostToolUse:{tool}", at="2026-12-09T18:00:00Z"),
    ])

    if tool == "swarm":
        agy_state.swarm(ROOT, {worker_name: {
            "conversation_id": PARKED, "role": "worker", "phase": "KILLED", "killed": True,
            "applied_model": "gemini-4-carbon-medium",
        }})
        tool_call = {"name": "swarm", "args": {"action": "kill", "name": worker_name}}
    else:
        tool_call = {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [PARKED]}}

    _hook(monkeypatch, capsys, cfg_a, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_a)], "cwd": str(repo_a), "error": "",
        "toolCall": tool_call,
    }, now="2026-12-09T18:00:10Z")

    ended_b = [
        r for r in read_route_records(router_b.config.state_root)
        if r.get("format") == "agroute-route-ended-v1" and r.get("route_id") == route_b["route_id"]
    ]
    assert len(ended_b) == 1
    listed = _list_json(cfg_b, capsys, now="2026-12-09T18:00:15Z")
    row = next(r for r in listed["routes"] if r["route_id"] == route_b["route_id"])
    assert (row["state"], row["route_status"]) == ("killed", "done")


def test_agy_kill_stores_no_ended_event_anywhere_for_foreign_agent(tmp_path, agy_state, monkeypatch, capsys):
    """Issue #399: a kill naming an own agent and another session's agent records no ended event anywhere for the foreign one."""
    other_sid = "11111111-0000-4000-8000-000000000099"
    foreign_child = "22222222-0000-4000-8000-000000000099"
    (tmp_path / "cur").mkdir()
    (tmp_path / "other").mkdir()
    repo_cur, cfg_cur, router_cur = _agy_launch_repo(tmp_path / "cur", monkeypatch)
    repo_other, cfg_other, router_other = _agy_launch_repo(tmp_path / "other", monkeypatch)
    monkeypatch.chdir(repo_cur)

    r_own = router_other.plan(
        "agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="own unowned", session_id=None, now="2026-12-09T17:59:00Z",
    )
    r_foreign = router_other.plan(
        "agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="foreign unowned", session_id=None, now="2026-12-09T17:59:05Z",
    )

    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Own.\nagroute-route: {r_own['route_id']}",
        }},
        "result": _subagent_result(PARKED),
    }, now="2026-12-09T18:00:00Z")
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": other_sid,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Foreign.\nagroute-route: {r_foreign['route_id']}",
        }},
        "result": _subagent_result(foreign_child),
    }, now="2026-12-09T18:00:01Z")

    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [PARKED, foreign_child]}},
    }, now="2026-12-09T18:00:10Z")

    all_ends = [
        e for r in (router_cur, router_other) for e in _agent_events(r)
        if e["event"] == "ended"
    ]
    assert [(e["agent_id"], e["reason"]) for e in all_ends] == [(PARKED, "killed")]
    assert [e for e in all_ends if e["agent_id"] == foreign_child] == []


def test_agy_foreign_session_same_worker_name_or_id_never_receives_events(
    tmp_path, agy_state, monkeypatch, capsys
):
    """Issue #401: another session's swarm worker with the same name or subagent id never gets an event."""
    other_sid = "11111111-0000-4000-8000-000000000088"
    foreign_swarm_child = "22222222-0000-4000-8000-000000000088"
    foreign_sub_child = "33333333-0000-4000-8000-000000000088"
    (tmp_path / "cur").mkdir()
    repo_cur, cfg_cur, router_cur = _agy_launch_repo(tmp_path / "cur", monkeypatch)
    monkeypatch.chdir(repo_cur)

    r_own_swarm = router_cur.plan(
        "agy", {"decision_id": "1" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="own swarm", session_id=ROOT, now="2026-12-09T17:59:00Z",
    )
    r_foreign_swarm = router_cur.plan(
        "agy", {"decision_id": "2" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="foreign unowned swarm", session_id=None, now="2026-12-09T17:59:02Z",
    )
    r_foreign_sub = router_cur.plan(
        "agy", {"decision_id": "3" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="foreign unowned subagent", session_id=None, now="2026-12-09T17:59:04Z",
    )
    r_own_sub = router_cur.plan(
        "agy", {"decision_id": "4" * 64, "chosen": {"model": "agy/flash", "effort": "standard"}},
        prompt="own subagent", session_id=ROOT, now="2026-12-09T17:59:06Z",
    )

    shared_name = "shared-worker"
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": shared_name, "model": "gemini-4-carbon-medium",
            "brief": f"Own.\nagroute-route: {r_own_swarm['route_id']}",
        }},
        "result": _swarm_added_result(shared_name, PARKED),
    }, now="2026-12-09T18:00:00Z")
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": other_sid,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "swarm", "args": {
            "action": "add", "name": shared_name, "model": "gemini-4-carbon-medium",
            "brief": f"Foreign.\nagroute-route: {r_foreign_swarm['route_id']}",
        }},
        "result": _swarm_added_result(shared_name, foreign_swarm_child),
    }, now="2026-12-09T18:00:01Z")
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": other_sid,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Foreign sub.\nagroute-route: {r_foreign_sub['route_id']}",
        }},
        "result": _subagent_result(foreign_sub_child),
    }, now="2026-12-09T18:00:02Z")

    # ROOT kills its own `shared-worker`: foreign session's `shared-worker` on an unowned route must stay working.
    agy_state.hold(ROOT)
    agy_state.hold(other_sid)
    agy_state.conversation(ROOT, status=RUN, not_fully_idle=True)
    agy_state.conversation(other_sid, status=RUN, not_fully_idle=True)
    agy_state.conversation(PARKED, status=RUN, parent=ROOT, modified="2026-12-09 18:00:03+00:00")
    agy_state.conversation(foreign_swarm_child, status=RUN, parent=other_sid, modified="2026-12-09 18:00:03+00:00")
    agy_state.conversation(foreign_sub_child, status=RUN, parent=other_sid, modified="2026-12-09 18:00:03+00:00")
    agy_state.swarm(ROOT, {shared_name: {
        "conversation_id": PARKED, "role": "worker", "phase": "KILLED", "killed": True,
        "applied_model": "gemini-4-carbon-medium",
    }})

    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "swarm", "args": {"action": "kill", "name": shared_name}},
    }, now="2026-12-09T18:00:10Z")

    # ROOT launch claiming foreign_sub_child must not attach or record a start for ROOT.
    _hook(monkeypatch, capsys, cfg_cur, {
        "hookEventName": "PostToolUse", "conversationId": ROOT,
        "workspacePaths": [str(repo_cur)], "cwd": str(repo_cur), "error": "",
        "toolCall": {"name": "invoke_subagent", "args": {
            "TypeName": "self", "Model": "flash", "Prompt": f"Collide.\nagroute-route: {r_own_sub['route_id']}",
        }},
        "result": _subagent_result(foreign_sub_child),
    }, now="2026-12-09T18:00:11Z")

    recs = read_route_records(router_cur.config.state_root)
    ended_routes = [r["route_id"] for r in recs if r.get("format") == "agroute-route-ended-v1"]
    assert ended_routes == [r_own_swarm["route_id"]]
    assert [e for e in _agent_events(router_cur) if e["agent_id"] == foreign_swarm_child and e["event"] == "ended"] == []
    assert [e for e in _agent_events(router_cur) if e["agent_id"] == foreign_sub_child and e["owner_session_id"] == ROOT] == []
    listed = _list_json(cfg_cur, capsys, now="2026-12-09T18:00:15Z")
    by_id = {r["route_id"]: r for r in listed["routes"]}
    assert (by_id[r_own_swarm["route_id"]]["state"], by_id[r_own_swarm["route_id"]]["route_status"]) == ("killed", "done")
    assert (by_id[r_foreign_swarm["route_id"]]["state"], by_id[r_foreign_swarm["route_id"]]["route_status"]) == ("working", "routed")
    assert (by_id[r_foreign_sub["route_id"]]["state"], by_id[r_foreign_sub["route_id"]]["route_status"]) == ("working", "routed")
    assert by_id[r_own_sub["route_id"]]["run_state"] == "planned"
