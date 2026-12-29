"""Deterministic tracking of Antigravity native subagents from runtime-written state.

Antigravity writes, for every conversation tree it runs, state that no model authors:

- `conversation_summaries.db`: one row per conversation with `status`
  (`CASCADE_RUN_STATUS_RUNNING` / `CASCADE_RUN_STATUS_IDLE`), `not_fully_idle`, `killed`,
  `parent_conversation_id` and `last_modified_time`;
- `brain/<parent>/.system_generated/subagents/<child>.json`: `state` `SUBAGENT_STATE_ALIVE` or
  `SUBAGENT_STATE_KILLED` for each `invoke_subagent` child and swarm worker;
- `brain/<coordinator>/.system_generated/swarm/members.json`: swarm roster name -> `conversation_id`,
  `phase`, `killed` and `applied_model`;
- `presence/<root conversation>.lock`: `flock`ed by the live `agy` process that owns the tree and
  released when it exits (read through `/proc/locks` on Linux, never by taking the lock; on
  Windows, lock observation is currently unavailable and treated as unknown so active rows never
  emit a false `owner_gone`);
- `brain/<child>/.system_generated/logs/transcript.jsonl`: the launch prompt, model, and runtime
  background-task starts and notifications.

A child is running when it is not killed, its row is active or its transcript shows an uncompleted
background task, and its root conversation's owning process still holds the presence lock; the row
alone goes stale when that process exits. Unreadable or unrecognized state (including unavailable
lock observation on Windows) yields no event unless the roster or DB provides explicit kill
evidence.
"""

from __future__ import annotations

from datetime import datetime, timezone
import errno
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Iterable

from .file_boundary import (
    active_win32_file_api,
    is_reparse_point,
    is_windows,
    iter_dir_nofollow,
    open_regular_file,
    strip_win32_extended_prefix,
)
from .files import expand_path
from .proc_locks import ProcLocksSnapshot, lock_held, read_proc_locks
from .routes import AGENT_EVENT_FORMAT, ScanTime
from .source_reads import SourceReads, connect_db, db_change_stamp, file_stamp, kept

STATE_DIR_ENV = "AGROUTE_AGY_STATE_DIR"

_STATUS_RUNNING = "CASCADE_RUN_STATUS_RUNNING"
_STATUS_IDLE = "CASCADE_RUN_STATUS_IDLE"
_SUBAGENT_KILLED = "SUBAGENT_STATE_KILLED"
_SUBAGENT_ALIVE = "SUBAGENT_STATE_ALIVE"
_REQUIRED_COLUMNS = frozenset(
    {"conversation_id", "status", "parent_conversation_id", "killed", "not_fully_idle", "last_modified_time"}
)
_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
_ROUTE_TOKEN_RE = re.compile(r"agroute-route:\s*(route-[0-9a-f]{12})\b")
_ROUTE_ID_RE = re.compile(r"\b(route-[0-9a-f]{12})\b")
_DB_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$")
_MAX_PARENT_DEPTH = 32
_MIN_REAL_YEAR = 2000
_TRANSCRIPT_HEAD_LINES = 16
_TRANSCRIPT_HEAD_BYTES = 1 << 20
_TRANSCRIPT_TASK_BYTES = 16 << 20
_TASK_START = "Tool is running as a background task with task id:"
_TASK_END_MARKERS = ("finished with result:", "was canceled with result:", "exited with", "failed with")
_TASK_PROGRESS = "background command is still running"
_TASK_DESCRIPTION_RE = re.compile(r"(?m)^[ \t]*Task Description:[ \t]*([^\r\n]*)")
_MESSAGE_CONTENT_RE = re.compile(r"(?:^|[ \t])content=")
_MESSAGE_SENDER_RE = re.compile(r"(?:^|[ \t])sender=([^ \t\r\n]+)")


def default_state_dir() -> Path:
    """The Antigravity CLI state directory (`$AGROUTE_AGY_STATE_DIR`, else `~/.gemini/antigravity-cli`)."""
    override = os.environ.get(STATE_DIR_ENV)
    if override:
        return expand_path(override, STATE_DIR_ENV)
    return Path.home() / ".gemini" / "antigravity-cli"


def valid_conversation_id(value: object) -> bool:
    return isinstance(value, str) and bool(_CONVERSATION_ID_RE.match(value))


def route_token(text: object) -> str | None:
    """The `agroute-route: route-<12 hex>` token in a launch prompt, if exactly one route is named."""
    if not isinstance(text, str):
        return None
    found = set(_ROUTE_TOKEN_RE.findall(text))
    return found.pop() if len(found) == 1 else None


def roster_route_id(name: object) -> str | None:
    """The route id embedded in a swarm roster name, if any."""
    if not isinstance(name, str):
        return None
    match = _ROUTE_ID_RE.search(name)
    return match.group(1) if match else None


def agent_event(
    *,
    agent_id: str,
    owner_session_id: str,
    event: str,
    source: str,
    at: str | None,
    reason: str | None = None,
    route_id: str | None = None,
    route_source: str | None = None,
    route_refused: Iterable[str] | None = None,
    model: str | None = None,
    resumable: bool = False,
) -> dict:
    """One `agroute-agent-event-v1` record for an Antigravity agent.

    `resumable` marks a worker that stopped but that a message can still wake. It holds only while
    the owning process lives, so only a scan sets it and it is never stored.
    """
    record = {
        "format": AGENT_EVENT_FORMAT,
        "host": "agy",
        "agent_id": agent_id,
        "owner_session_id": owner_session_id,
        "event": event,
        "reason": reason if event == "ended" else None,
        "source": source,
        "at": at,
        "route_id": route_id,
        "model": model,
    }
    if route_source is not None:
        record["route_source"] = route_source
    if route_refused:
        record["route_refused"] = list(route_refused)
    if resumable:
        record["resumable"] = True
    return record


def _iso_from_db(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = _DB_TIME_RE.match(value.strip())
    if not match:
        return None
    day, clock, frac, zone = match.groups()
    micro = (frac or "0")[:6].ljust(6, "0")
    offset = "+00:00" if zone in (None, "Z") else zone
    try:
        parsed = datetime.fromisoformat(f"{day}T{clock}.{micro}{offset}")
        if parsed.year < _MIN_REAL_YEAR:
            # Antigravity leaves Go's zero time (`0001-01-01 00:00:00`) on some rows: no real timestamp.
            return None
        parsed = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    if parsed.year < _MIN_REAL_YEAR:
        return None
    return _iso(parsed)


def _decode_db_text(storage_type: bytes, value: object) -> str | None:
    """Decode one SQLite TEXT value without allowing a bad row to poison its siblings."""
    return value.decode("utf-8") if storage_type == b"text" and isinstance(value, bytes) else None


def _db_flag(value: object) -> bool | None:
    """Parse SQLite boolean flags without treating nonempty malformed text as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _subagent_state(path: Path) -> tuple:
    """`(conversation id, state)` of one subagent state file, or `()` when it names no recognized state."""
    data = _read_json(path)
    if data is None:
        return ()
    cid, state = data.get("conversationId"), data.get("state")
    if valid_conversation_id(cid) and state in (_SUBAGENT_ALIVE, _SUBAGENT_KILLED):
        return (cid, state)
    return ()


def _is_link_or_reparse(path: Path) -> bool:
    if active_win32_file_api() is None:
        return path.is_symlink()
    try:
        return is_reparse_point(os.lstat(path))
    except OSError:
        return False


def _sqlite_ro_uri(db_path: Path) -> str:
    resolved = db_path.resolve()
    if is_windows():
        resolved = Path(strip_win32_extended_prefix(str(resolved)))
    return f"{resolved.as_uri()}?mode=ro"


def _read_json(path: Path) -> dict | None:
    try:
        if active_win32_file_api() is not None:
            st = os.lstat(path)
            if is_reparse_point(st) or not stat.S_ISREG(st.st_mode):
                return None
            fd = open_regular_file(path, follow_symlinks=False, expected_stat=st)
            with os.fdopen(fd, "rb") as handle:
                data = json.loads(handle.read().decode("utf-8"))
        else:
            if path.is_symlink() or not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


@lru_cache(maxsize=8192)
def _task_patterns(conversation_id: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    start = re.compile(re.escape(_TASK_START) + r"\s*" + re.escape(conversation_id) + r"/task-(\d+)(?=\s|$)")
    return start, re.compile(re.escape(conversation_id) + r"/task-(\d+)")


class _Summaries(dict):
    """The conversation summaries, with each conversation's children found once instead of once per owner."""

    def __init__(self, rows: dict[str, dict]) -> None:
        super().__init__(rows)
        self.children_of: dict[str, set[str]] = {}
        for cid, row in rows.items():
            self.children_of.setdefault(row["parent"], set()).add(cid)


class AgyNativeTracker:
    """Derive `agroute-agent-event-v1` records for Antigravity subagents from runtime state."""

    supports_snapshot_reads = True

    def __init__(self, state_dir: Path | None = None, *, proc_root: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self._explicit_proc_root = proc_root is not None
        self.proc_root = Path(proc_root) if proc_root is not None else Path("/proc")

    def _locks_unavailable(self) -> bool:
        # Windows exposes no validated read-only observer for Antigravity's presence lock
        # (byte range, sharing mode, and unlink-on-exit are unverified and Win32 has no /proc/locks).
        return not self._explicit_proc_root and is_windows()

    # -- runtime state readers -------------------------------------------------

    def _summaries(self) -> dict[str, dict] | None:
        db_path = self.state_dir / "conversation_summaries.db"
        try:
            if _is_link_or_reparse(db_path) or not db_path.is_file():
                return None
            with connect_db(db_path, _sqlite_ro_uri(db_path), uri=True, timeout=2.0) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
                if not _REQUIRED_COLUMNS <= columns:
                    return None
                # Decode TEXT after fetching each row so one invalid UTF-8 value cannot discard
                # otherwise healthy conversation rows. SQLite returns both TEXT and BLOB as bytes
                # with this factory, so also fetch the storage class of each text field.
                db.text_factory = bytes
                rows = db.execute(
                    "SELECT typeof(conversation_id), conversation_id, typeof(status), status, "
                    "typeof(parent_conversation_id), parent_conversation_id, killed, not_fully_idle, "
                    "typeof(last_modified_time), last_modified_time FROM conversation_summaries"
                ).fetchall()
        except (sqlite3.Error, OSError):
            return None

        summaries: dict[str, dict] = {}
        for cid_type, cid, status_type, status, parent_type, parent, killed, nfi, modified_type, modified in rows:
            try:
                cid = _decode_db_text(cid_type, cid)
                status = _decode_db_text(status_type, status)
                parent = _decode_db_text(parent_type, parent)
                modified = _decode_db_text(modified_type, modified)
            except UnicodeDecodeError:
                continue
            killed_flag = _db_flag(killed)
            not_fully_idle_flag = _db_flag(nfi)
            if not valid_conversation_id(cid) or killed_flag is None or not_fully_idle_flag is None:
                continue
            summaries[cid] = {
                "status": status or "",
                "parent": parent if valid_conversation_id(parent) else "",
                "killed": killed_flag,
                "not_fully_idle": not_fully_idle_flag,
                "at": _iso_from_db(modified),
            }
        return _Summaries(summaries)

    def _system_dir(self, conversation_id: str) -> Path:
        return self.state_dir / "brain" / conversation_id / ".system_generated"

    def subagent_states(self, owner: str, *, kept_reads: bool = False) -> dict[str, str]:
        """Child conversation id -> runtime subagent state for one owning conversation."""
        out: dict[str, str] = {}
        directory = self._system_dir(owner) / "subagents"
        try:
            if active_win32_file_api() is not None:
                with iter_dir_nofollow(directory) as scanned:
                    entries = sorted(directory / entry.name for entry in scanned)
            else:
                entries = sorted(directory.iterdir()) if directory.is_dir() and not directory.is_symlink() else []
        except OSError:
            return out
        for path in entries:
            if path.suffix != ".json":
                continue
            if kept_reads:
                # Kept while the file is unchanged: only the two fields read here, not the file.
                found = kept(("agy-sub", str(path)), file_stamp(path), lambda path=path: _subagent_state(path))
            else:
                found = _subagent_state(path)
            if found:
                out[found[0]] = found[1]
        return out

    def kill_all_children(self, owner: str) -> dict[str, bool]:
        """Map children eligible for kill_all to their DB killed flags."""
        summaries = self._summaries()
        if summaries is None:
            return {}
        members = self.swarm_members(owner)
        return {
            cid: row["killed"]
            for cid, row in summaries.items()
            if row["parent"] == owner
            and not (members.get(cid) or {}).get("killed")
            and (
                row["killed"]
                or row["status"] == _STATUS_RUNNING
                or (row["status"] == _STATUS_IDLE and (
                    row["not_fully_idle"] or self._uncompleted_background_tasks(cid) is True
                ))
            )
        }

    def swarm_members(self, owner: str, *, kept_reads: bool = False) -> dict[str, dict]:
        """Worker conversation id -> `{name, killed, model}` from a coordinator's swarm roster."""
        path = self._system_dir(owner) / "swarm" / "members.json"
        if kept_reads:
            # Kept while the roster file is unchanged; the copy keeps a caller from changing the kept one.
            found = kept(("agy-members", str(path), owner), file_stamp(path), lambda: (self._members(path, owner),))
            return {cid: dict(member) for cid, member in found[0].items()}
        return self._members(path, owner)

    def _members(self, path: Path, owner: str) -> dict[str, dict]:
        data = _read_json(path)
        members = data.get("members") if isinstance(data, dict) else None
        out: dict[str, dict] = {}
        if not isinstance(members, dict):
            return out
        for name, member in members.items():
            if not isinstance(member, dict) or member.get("role") == "coordinator":
                continue
            cid = member.get("conversation_id")
            if not valid_conversation_id(cid) or cid == owner:
                continue
            model = member.get("applied_model") or member.get("model")
            out[cid] = {
                "name": name,
                "killed": member.get("killed") is True or member.get("phase") == "KILLED",
                "model": model if isinstance(model, str) and model else None,
            }
        return out

    def _transcript_bytes(self, conversation_id: str, limit: int) -> bytes | None:
        """Read at most limit + 1 bytes without following symlinks or junctions below the state directory.

        Missing paths, symlinks, junctions, and non-regular files supply no evidence; other read
        failures are unknown. On POSIX, opening each directory by descriptor prevents symlink races;
        on Windows, each component is checked for reparse points and the opened handle is validated
        through `file_boundary.open_regular_file`.
        """
        if not valid_conversation_id(conversation_id):
            return b""
        if active_win32_file_api() is not None or not (
            hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
        ):
            return self._transcript_bytes_win32(conversation_id, limit)
        directory_fd = None
        file_fd = None
        try:
            directory_fd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
            for part in ("brain", conversation_id, ".system_generated", "logs"):
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = next_fd
            file_fd = os.open("transcript.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                return b""
            with os.fdopen(file_fd, "rb") as handle:
                file_fd = None
                return handle.read(limit + 1)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                return b""
            return None
        finally:
            if file_fd is not None:
                os.close(file_fd)
            if directory_fd is not None:
                os.close(directory_fd)

    def _transcript_bytes_win32(self, conversation_id: str, limit: int) -> bytes | None:
        try:
            if not stat.S_ISDIR(os.stat(self.state_dir).st_mode):
                return b""
            current = self.state_dir
            for part in ("brain", conversation_id, ".system_generated", "logs"):
                current = current / part
                st = os.lstat(current)
                if is_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
                    return b""
            transcript = current / "transcript.jsonl"
            st = os.lstat(transcript)
            if is_reparse_point(st) or not stat.S_ISREG(st.st_mode):
                return b""
            file_fd = open_regular_file(transcript, follow_symlinks=False, expected_stat=st)
            with os.fdopen(file_fd, "rb") as handle:
                return handle.read(limit + 1)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.EINVAL):
                return b""
            return None

    def _transcript_stamp(self, conversation_id: str) -> tuple | None:
        """What identifies one state of a conversation's transcript file, or None when it has none.

        A stamp that matches an earlier one only reuses what a full, symlink-safe read of that state
        produced: a path swapped for a symlink or another file shows another inode or time.
        """
        return file_stamp(
            self.state_dir / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
        )

    def _transcript_head(
        self, conversation_id: str, reads: SourceReads | None = None, stamp: tuple | None = None
    ) -> tuple[str | None, str | None]:
        """`(route_id, model)` from the first transcript steps, kept while the transcript is unchanged."""
        if reads is None:
            return self._read_transcript_head(conversation_id)
        return kept(
            ("agy-head", str(self.state_dir), conversation_id),
            stamp if stamp is not None else self._transcript_stamp(conversation_id),
            lambda: self._read_transcript_head(conversation_id),
        ) or (None, None)

    def _read_transcript_head(self, conversation_id: str) -> tuple[str | None, str | None]:
        route_id: str | None = None
        model: str | None = None
        data = self._transcript_bytes(conversation_id, _TRANSCRIPT_HEAD_BYTES)
        if not data:
            return route_id, model
        for index, line in enumerate(data[:_TRANSCRIPT_HEAD_BYTES].splitlines()[:_TRANSCRIPT_HEAD_LINES]):
            try:
                step = json.loads(line)
            except (ValueError, UnicodeDecodeError, RecursionError):
                continue
            if not isinstance(step, dict):
                continue
            if index == 0:
                route_id = route_token(step.get("content"))
            if model is None and step.get("type") == "PLANNER_RESPONSE":
                candidate = step.get("model")
                model = candidate if isinstance(candidate, str) and candidate else None
        return route_id, model

    def _uncompleted_background_tasks(
        self, conversation_id: str, reads: SourceReads | None = None, stamp: tuple | None = None
    ) -> bool | None:
        """Whether a runtime task remains open, or None if the bounded read is incomplete.

        With `reads`, an answer is kept while the transcript is unchanged (an incomplete read is not kept).
        """
        if reads is None:
            return self._read_uncompleted_background_tasks(conversation_id)
        known = kept(
            ("agy-tasks", str(self.state_dir), conversation_id),
            stamp if stamp is not None else self._transcript_stamp(conversation_id),
            lambda: None if (open_ := self._read_uncompleted_background_tasks(conversation_id)) is None else (open_,),
        )
        return known[0] if known is not None else None

    def _read_uncompleted_background_tasks(self, conversation_id: str) -> bool | None:
        data = self._transcript_bytes(conversation_id, _TRANSCRIPT_TASK_BYTES)
        if data is None or len(data) > _TRANSCRIPT_TASK_BYTES:
            return None
        start_re, sender_re = _task_patterns(conversation_id)
        tasks: dict[str, bool] = {}
        for line in data.splitlines():
            try:
                step = json.loads(line)
            except (ValueError, UnicodeDecodeError, RecursionError):
                continue
            if not isinstance(step, dict) or not isinstance(step.get("content"), str):
                continue
            content = step["content"]
            if (step.get("type") == "GENERIC" and step.get("status") == "RUNNING"
                    and step.get("source") in (None, "MODEL", "SYSTEM", "TOOL")):
                match = start_re.search(content)
                if match:
                    description = _TASK_DESCRIPTION_RE.search(content, match.end())
                    tasks[match.group(1)] = bool(description and description.group(1).startswith("Timer:"))
            elif step.get("source") == "SYSTEM" and step.get("type") == "SYSTEM_MESSAGE":
                # Only the first runtime header is authoritative. Text following its
                # content= field, including quoted headers on later lines, is message data.
                message = content.lstrip()
                if message.startswith("<SYSTEM_MESSAGE>"):
                    message = message[len("<SYSTEM_MESSAGE>"):].lstrip()
                if not message.startswith("[Message]"):
                    continue
                fields = message[len("[Message]"):]
                if fields and fields[0] not in " \t":
                    continue
                header_line = fields.partition("\n")[0]
                body_marker = _MESSAGE_CONTENT_RE.search(header_line)
                if body_marker is None:
                    continue
                senders = _MESSAGE_SENDER_RE.findall(header_line[:body_marker.start()])
                if len(senders) != 1:
                    continue
                match = sender_re.fullmatch(senders[0])
                if not match or match.group(1) not in tasks:
                    continue
                text = fields[body_marker.end():].lower()
                ends = [position for marker in _TASK_END_MARKERS if (position := text.find(marker)) >= 0]
                progress = text.find(_TASK_PROGRESS)
                # A progress update can include old output with a termination phrase, and a
                # termination's output can include a prior progress line. Prefer the first.
                if progress >= 0 and (not ends or progress < min(ends)):
                    continue
                if tasks[match.group(1)] or ends:
                    del tasks[match.group(1)]
        return bool(tasks)

    def _root_of(self, conversation_id: str, summaries: dict[str, dict]) -> str | None:
        current = conversation_id
        for _ in range(_MAX_PARENT_DEPTH):
            row = summaries.get(current)
            if row is None:
                return current
            parent = row["parent"]
            if not parent:
                return current
            current = parent
        return None

    def _owner_alive(self, root: str, locks: ProcLocksSnapshot | None) -> bool | None:
        if self._locks_unavailable() and locks is None:
            return None
        return lock_held(self.state_dir / "presence" / f"{root}.lock", locks)

    # -- public API -------------------------------------------------------------

    def _shared_summaries(self, reads: SourceReads) -> dict[str, dict] | None:
        """The conversation summaries, read once per snapshot and kept while the database is unchanged."""
        db_path = self.state_dir / "conversation_summaries.db"
        return reads.fresh(("agy-summaries", str(db_path)), db_change_stamp(db_path), self._summaries)

    @staticmethod
    def _owners(owner_sessions: Iterable[str | dict] | None) -> dict[str, None]:
        owners: dict[str, None] = {}
        for session in owner_sessions or ():
            if isinstance(session, dict):
                if session.get("host") not in (None, "agy"):
                    continue
                session = session.get("session_id")
            if valid_conversation_id(session):
                owners[session] = None
        return owners

    def scan_live(
        self,
        requests: Iterable[tuple[Iterable[str | dict], Iterable[str | dict], Path | None]],
        *,
        now: datetime | None = None,
        reads: SourceReads | None = None,
    ) -> list[tuple[list[dict], set[str]]] | None:
        """`scan` for `(sessions, live_only, project_root)` requests, skipping dead `live_only` conversations.

        A child runs only while the process owning its root conversation holds the presence lock.
        Each request gets `(events, live)`: the events of `sessions` and of those of `live_only`
        whose root's lock is held or cannot be told (`live`). `None` when `/proc/locks` cannot be read.
        """
        reads = reads if reads is not None else SourceReads()
        if self._locks_unavailable():
            return None
        locks = reads.once(("proc-locks", str(self.proc_root)), lambda: read_proc_locks(self.proc_root))
        if locks is None:
            return None
        summaries = self._shared_summaries(reads)
        batch: list[tuple[list[str], Path | None]] = []
        live_sets: list[set[str]] = []
        for sessions, live_only, root_dir in requests:
            live: set[str] = set()
            for owner in self._owners(live_only) if summaries is not None else ():
                root = self._root_of(owner, summaries)
                if (
                    root is None
                    or reads.once(
                        ("agy-alive", str(self.state_dir), root),
                        lambda root=root: self._owner_alive(root, locks),
                    )
                    is not False
                ):
                    live.add(owner)
            live_sets.append(live)
            batch.append(([*self._owners(sessions), *sorted(live)], root_dir))
        scanned = self.scan_many(batch, now=now, reads=reads)
        return list(zip(scanned, live_sets))

    def scan(
        self,
        owner_sessions: Iterable[str | dict],
        *,
        now: datetime | None = None,
        reads: SourceReads | None = None,
    ) -> list[dict]:
        """Agent events for every native child of each owning Antigravity conversation.

        Each child yields one event describing its current state: `started` while it runs, or
        `ended` with reason `killed`, `owner_gone` or `completed`. `at` is the runtime's own
        timestamp for that state, so a swarm worker woken after idling reports a later `started`;
        a row without a real timestamp (Antigravity's zero time) normally reports the scan time
        (`now`). A zero-time `IDLE` completion with `SUBAGENT_STATE_KILLED` yields no scan event,
        because that fabricated time could replace an explicit kill hook. A `completed` child carries
        `resumable: true` when its subagent file does not say killed and the process owning its root
        conversation is known to be alive: a message can wake it. Children whose state
        cannot be read or is not recognized yield nothing unless the roster or DB says killed.
        """
        return self._scan_requests([(owner_sessions, None)], now, reads, strict=True)[0]

    def scan_many(
        self,
        requests: Iterable[tuple[Iterable[str | dict], Path | None]],
        *,
        now: datetime | None = None,
        reads: SourceReads | None = None,
    ) -> list[list[dict]]:
        """`scan` for several `(owner_sessions, project_root)` requests at once; the root is not used.

        The summaries and the lock table are read once for all of them, and an owner several requests
        name is worked out once. Each request gets what `scan` alone would return for it, and a request
        whose scan would fail gets no events, without hiding those of the others.
        """
        return self._scan_requests(requests, now, reads, strict=False)

    def _scan_requests(self, requests, now: datetime | None, reads: SourceReads | None, *, strict: bool) -> list[list[dict]]:
        asked: list[dict[str, None]] = []
        for owner_sessions, _ in requests:
            owners: dict[str, None] = {}
            for session in owner_sessions or ():
                if isinstance(session, dict):
                    if session.get("host") not in (None, "agy"):
                        continue
                    session = session.get("session_id")
                if valid_conversation_id(session):
                    owners[session] = None
            asked.append(owners)
        results: list[list[dict]] = [[] for _ in asked]
        if not any(asked):
            return results
        scan_at = ScanTime(_iso(now if now is not None else datetime.now(timezone.utc)))
        reads = reads if reads is not None else SourceReads()
        summaries = self._shared_summaries(reads)
        if summaries is None:
            return results
        by_owner: dict[str, list[dict] | Exception] = {}
        for n, owners in enumerate(asked):
            for owner in owners:
                if owner not in by_owner:
                    try:
                        by_owner[owner] = self._owner_events(owner, summaries, reads, scan_at)
                    except Exception as exc:
                        by_owner[owner] = exc
                if isinstance(by_owner[owner], Exception):
                    if strict:
                        raise by_owner[owner]
                    break  # this request's scan fails, as it would alone; the others are unaffected
            else:
                results[n] = [dict(event) for owner in owners for event in by_owner[owner]]
        return results

    def _owner_events(self, owner: str, summaries: dict[str, dict], reads: SourceReads, scan_at: str) -> list[dict]:
        """The events of every native child of one owning conversation."""
        def locks() -> ProcLocksSnapshot | None:
            if self._locks_unavailable():
                return None
            return reads.once(("proc-locks", str(self.proc_root)), lambda: read_proc_locks(self.proc_root))

        events: list[dict] = []
        subagents = self.subagent_states(owner, kept_reads=True)
        members = self.swarm_members(owner, kept_reads=True)
        children = set(summaries.children_of.get(owner, ())) if isinstance(summaries, _Summaries) else {
            cid for cid, row in summaries.items() if row["parent"] == owner
        }
        children |= set(subagents) | set(members)
        children.discard(owner)
        root = self._root_of(owner, summaries)
        owner_alive: list[bool | None] = []

        def alive_now(root=root, owner_alive=owner_alive) -> bool | None:
            # The owner's presence lock does not matter to a killed child, so it is looked at
            # (once per owner) when the first active or finished child is met.
            if not owner_alive:
                owner_alive.append(self._owner_alive(root, locks()) if root is not None else None)
            return owner_alive[0]

        for child in sorted(children):
            if not valid_conversation_id(child):
                continue
            row = summaries.get(child)
            member = members.get(child)
            stamp = self._transcript_stamp(child)
            token_route, transcript_model = self._transcript_head(child, reads, stamp)
            route_id = roster_route_id(member["name"]) if member else None
            route_id = route_id or token_route
            model = (member or {}).get("model") or transcript_model
            at = (row["at"] if row else None) or scan_at

            def emit(event: str, source: str, reason: str | None = None, resumable: bool = False) -> None:
                events.append(
                    agent_event(
                        agent_id=child,
                        owner_session_id=owner,
                        event=event,
                        reason=reason,
                        source=source,
                        at=at,
                        route_id=route_id,
                        route_source="agy" if route_id else None,
                        model=model,
                        resumable=resumable,
                    )
                )

            if member is not None and member["killed"]:
                emit("ended", "state:swarm-members", "killed")
            elif row is not None and row["killed"]:
                emit("ended", "state:conversation_summaries", "killed")
            elif row is None or row["status"] not in (_STATUS_RUNNING, _STATUS_IDLE):
                continue
            else:
                active = row["status"] == _STATUS_RUNNING or row["not_fully_idle"]
                if not active:
                    active = self._uncompleted_background_tasks(child, reads, stamp)
                if active is None:
                    continue
                if active and subagents.get(child) == _SUBAGENT_KILLED:
                    emit("ended", "state:subagents", "killed")
                elif not active:
                    # A non-killed IDLE row normally stays completed when kill_all also marks its
                    # subagent file. Without a usable DB timestamp, scan time could outrank a kill hook.
                    killed = subagents.get(child) == _SUBAGENT_KILLED
                    if row["at"] is None and killed:
                        continue
                    emit("ended", "state:conversation_summaries", "completed",
                         resumable=not killed and alive_now() is True)
                elif (alive := alive_now()) is None:
                    continue
                elif not alive:
                    emit("ended", "state:presence-lock", "owner_gone")
                else:
                    emit("started", "state:conversation_summaries")
        return events
