"""Deterministic tracking of Claude Code native subagents (`Agent` tool) from runtime signals.

Two sources feed `agroute-agent-event-v1` records (see `docs/reference.md`):

* runtime-emitted hooks (`PostToolUse` `Agent`/`TaskStop`, `SubagentStart`, `SubagentStop`),
  translated by `agroute.hooks`; and
* runtime-written session state that `ClaudeNativeTracker.scan` reads on demand to backstop
  missed hooks: `<projects>/<project>/<session>/subagents/agent-<id>.meta.json`, runtime task
  notifications in the parent transcript, and (on POSIX) the open `tasks` directory handle each
  live `claude` process holds under `$TMPDIR/claude-<uid>/<project>/<session>/tasks`. On Windows,
  default task roots use `CLAUDE_CODE_TMPDIR` or `%TEMP%` (`<tmp>/claude`), and open-handle
  liveness inspection is unavailable so active subagents without a finish signal stay running
  (unknown) instead of emitting a false `owner_gone`.

Only runtime-written fields are read, except for the first `user` record of `agent-<id>.jsonl`
when reading its route token. A format the tracker does not recognize yields no events.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import BinaryIO

from .file_boundary import (
    active_win32_file_api,
    is_reparse_point,
    is_windows,
    open_regular_file,
    read_regular_file,
)
from .files import atomic_write, expand_path, resolve_path, unlink_file
from .liveness import _binary_base, _list_live_entries, process_start_time
from .route_token import extract_route_token
from .routes import AGENT_EVENT_FORMAT, _spool_dir
from .source_reads import SourceReads, file_stamp, kept, listing
from .validation import format_timestamp

TRACKER_STATE_FORMAT = "agroute-claude-native-tracker-v5"
TRACKER_STATE_DIR = "claude-native-tracker"
SOURCE_META = "state:subagent-meta"
SOURCE_NOTIFICATION = "state:task-notification"
SOURCE_PROCESS = "process"

_ROUTE_TOKEN_RE = re.compile(r"^[ \t]*agroute-route:[ \t]*(route-[0-9a-f]{12})[ \t]*$", re.MULTILINE)
_TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
_TOOL_USE_ID_RE = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")
_STATUS_RE = re.compile(r"<status>(completed|killed|failed)</status>")
_META_NAME_RE = re.compile(r"^agent-([A-Za-z0-9_-]+)\.meta\.json$")
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_READ_BUFFER_BYTES = 1 << 20
_FIRST_LINE_MAX_BYTES = 1 << 20
_CHECKPOINT_BYTES = 256 << 20
_FINGERPRINT_BYTES = 4096  # how much of a transcript, ending at its saved offset, is digested
_TEMP_FILE_RE = re.compile(r"tmp[a-z0-9_]{8}")  # the default name tempfile gives `atomic_write`'s files
_STALE_TEMP_SECONDS = 24 * 3600  # a save takes milliseconds: an older temporary file is a killed one's
_STATUS_REASONS = {"completed": "completed", "killed": "killed", "failed": "failed"}


def route_token(*texts: object) -> str | None:
    """Return the route id from the first `agroute-route: route-<12 hex>` line in `texts`."""
    for text in texts:
        if isinstance(text, str):
            match = _ROUTE_TOKEN_RE.search(text)
            if match:
                return match.group(1)
    return None


def agent_event(
    *,
    agent_id: str,
    owner_session_id: str | None,
    event: str,
    source: str,
    at: str,
    reason: str | None = None,
    route_id: str | None = None,
    route_source: str | None = None,
    model: str | None = None,
    host: str = "claude",
) -> dict:
    """Build one `agroute-agent-event-v1` record."""
    rec = {
        "format": AGENT_EVENT_FORMAT,
        "host": host,
        "agent_id": agent_id,
        "owner_session_id": owner_session_id,
        "event": event,
        "reason": reason,
        "source": source,
        "at": at,
        "route_id": route_id,
        "model": model,
    }
    if route_source is not None:
        rec["route_source"] = route_source
    return rec


def default_projects_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (expand_path(base, "CLAUDE_CONFIG_DIR") if base else Path.home() / ".claude") / "projects"


def default_state_root() -> Path | None:
    """Where transcript offsets are kept: machine-wide, because every repository reads the same transcripts."""
    if os.environ.get("AGROUTE_DISABLE_SPOOL"):
        return None
    isolated = os.environ.get("AGROUTE_STATE_DIR")
    if isolated and not os.environ.get("AGROUTE_SPOOL_DIR"):
        return resolve_path(expand_path(isolated, "AGROUTE_STATE_DIR"), "AGROUTE_STATE_DIR")
    return _spool_dir()


def default_tasks_root() -> Path:
    if is_windows():
        base = os.environ.get("CLAUDE_CODE_TMPDIR") or tempfile.gettempdir()
        return expand_path(base, "CLAUDE_CODE_TMPDIR") / "claude"
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / f"claude-{uid}"


def _session_ids(owner_sessions: Iterable[object] | None) -> list[str]:
    ids: list[str] = []
    for item in owner_sessions or ():
        if isinstance(item, dict):
            if item.get("host") not in (None, "claude"):
                continue
            item = item.get("session_id")
        if isinstance(item, str) and _SAFE_SESSION_RE.match(item) and item not in ids:
            ids.append(item)
    return ids


def _read_meta(path: Path) -> dict | None:
    """Return the parsed `agent-<id>.meta.json`, or `None` when absent or not a recognized shape."""
    try:
        if active_win32_file_api() is not None:
            raw = json.loads(read_regular_file(path, follow_symlinks=False).decode("utf-8"))
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("toolUseId"), str) or not raw["toolUseId"]:
        return None
    if "finished" in raw and not isinstance(raw["finished"], bool):
        return None
    return raw


def _first_message_route_id(transcript: Path) -> tuple[str | None] | None:
    """Return `(route_id,)` from the first complete `user` record of `transcript`, or `None` if unreadable/incomplete."""
    try:
        if active_win32_file_api() is not None:
            fd = open_regular_file(transcript, follow_symlinks=False)
            with os.fdopen(fd, "rb") as handle:
                raw = handle.readline(_FIRST_LINE_MAX_BYTES)
        else:
            with transcript.open("rb") as handle:
                raw = handle.readline(_FIRST_LINE_MAX_BYTES)
    except OSError:
        return None
    if not raw:
        return None
    if not raw.endswith(b"\n"):
        return (None,) if len(raw) == _FIRST_LINE_MAX_BYTES else None
    try:
        rec = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return (None,)
    if not isinstance(rec, dict) or rec.get("type") != "user":
        return (None,)
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return (None,)
    return (extract_route_token(msg.get("content")),)


def _meta_fields(meta: dict | None) -> dict | None:
    """The fields of a subagent's meta file a scan reads; nothing else of the file is kept."""
    return None if meta is None else {key: meta[key] for key in ("toolUseId", "finished", "model") if key in meta}


def _fingerprint(block: bytes) -> str:
    """The digest saved with an offset, to tell later whether the bytes before it are still there."""
    return hashlib.sha256(block).hexdigest()


def _new_state(transcript: Path) -> dict:
    return {
        "format": TRACKER_STATE_FORMAT,
        "transcript": str(transcript),
        "offset": 0,
        "fingerprint": _fingerprint(b""),
        "notifications": {},
    }


def _read_state(path: Path) -> dict | None:
    """Return the saved state of one transcript, or `None` when absent or not the current shape."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("format") != TRACKER_STATE_FORMAT:
        return None
    if not isinstance(raw.get("transcript"), str) or not isinstance(raw.get("notifications"), dict):
        return None
    if type(raw.get("offset")) is not int or raw["offset"] < 0:
        return None
    if not isinstance(raw.get("fingerprint"), str):
        return None
    return raw


def _unchanged_block(handle: BinaryIO, entry: dict) -> bytes | None:
    """Return the bytes the saved fingerprint covers if the transcript still has them, else `None`.

    Reads at most `_FINGERPRINT_BYTES`, the ones just before the saved offset. A transcript that
    ends before the offset, or has other bytes there, was shortened, rewritten or replaced.
    """
    offset = entry["offset"]
    start = max(0, offset - _FINGERPRINT_BYTES)
    handle.seek(start)
    block = handle.read(offset - start)
    if len(block) != offset - start or _fingerprint(block) != entry["fingerprint"]:
        return None
    return block


class ClaudeNativeTracker:
    """Derive agent events for Claude Code subagents from runtime-written session state."""

    supports_snapshot_reads = True

    def __init__(
        self,
        *,
        projects_dir: Path | None = None,
        tasks_root: Path | None = None,
        proc_root: Path | None = None,
        state_root: Path | None = None,
        now=None,
    ) -> None:
        self.projects_dir = Path(projects_dir) if projects_dir is not None else default_projects_dir()
        self.tasks_root = Path(tasks_root) if tasks_root is not None else default_tasks_root()
        self._explicit_proc_root = proc_root is not None
        self.proc_root = Path(proc_root) if proc_root is not None else None
        state_root = state_root if state_root is not None else default_state_root()
        self.state_dir = Path(state_root) / TRACKER_STATE_DIR if state_root is not None else None
        self._now = now

    # -- persisted incremental transcript offsets ------------------------------------------

    def _state_file(self, transcript: Path) -> Path | None:
        """One file per transcript: concurrent calls cannot drop each other's offsets."""
        if self.state_dir is None:
            return None
        return self.state_dir / f"{hashlib.sha256(os.fsencode(transcript)).hexdigest()[:32]}.json"

    def _load(self, transcript: Path) -> dict:
        path = self._state_file(transcript)
        raw = _read_state(path) if path is not None else None
        if raw is not None and raw["transcript"] == str(transcript):
            return raw
        return _new_state(transcript)

    def _save(self, transcript: Path, entry: dict, window: bytes) -> None:
        """Save `entry` with the fingerprint of `window`, the bytes read just before its offset."""
        path = self._state_file(transcript)
        if path is None:
            return
        try:
            if not path.exists():
                self._prune()
            # Not flushed to disk: a file lost or cut short by a power failure is not a recognized
            # state, so its transcript is read again from the start.
            atomic_write(path, json.dumps({**entry, "fingerprint": _fingerprint(window)}, sort_keys=True), durable=False)
        except OSError:
            pass  # an unwritable store only costs a longer read next time

    def _prune(self) -> None:
        """Drop the state of deleted transcripts and the temporary files killed saves left behind."""
        for path in self.state_dir.glob("*.json"):
            state = _read_state(path)
            if state is None or not os.path.exists(state["transcript"]):
                unlink_file(path, missing_ok=True)
        too_old = time.time() - _STALE_TEMP_SECONDS
        for path in self.state_dir.glob("tmp*"):
            try:
                if _TEMP_FILE_RE.fullmatch(path.name) and path.stat().st_mtime < too_old:
                    unlink_file(path)
            except OSError:
                continue  # already gone, or not ours to remove

    def _notifications(self, transcript: Path) -> dict[str, tuple[str, str | None]]:
        """Return `{task-id or tool-use-id: (status, record time)}` read incrementally from `transcript`.

        Only the runtime's own notification record counts: a `user` record whose `origin` is
        `{kind: task-notification, producer: session-task}` and whose message content is the
        notification text. The same text inside assistant messages, tool results, queue echoes or
        human input is model- or user-controlled and is ignored.

        A transcript can reach gigabytes, so it is read one record at a time, and the offset is
        saved along the way: a hook stopped by its timeout resumes instead of starting over.
        The offset is saved with a digest of the last `_FINGERPRINT_BYTES` read before it. A
        transcript that no longer has those bytes there was shortened, rewritten or replaced:
        its saved state is dropped and it is read again from the start.
        """
        entry = self._load(transcript)
        saved = entry["offset"]
        window = b""  # the last bytes read before the offset, which the saved digest covers
        try:
            if active_win32_file_api() is not None:
                fd = open_regular_file(transcript, follow_symlinks=True)
                handle_cm = os.fdopen(fd, "rb", buffering=_READ_BUFFER_BYTES)
            else:
                handle_cm = transcript.open("rb", buffering=_READ_BUFFER_BYTES)
            with handle_cm as handle:
                window = _unchanged_block(handle, entry)
                if window is None:
                    entry, saved, window = _new_state(transcript), -1, b""  # -1: replace the stale file
                handle.seek(entry["offset"])
                for raw in handle:
                    if not raw.endswith(b"\n"):
                        break  # a partial trailing line is read again next time
                    if b"<task-notification>" in raw:
                        self._collect(raw, entry["notifications"])
                    entry["offset"] += len(raw)
                    window = (raw if len(raw) >= _FINGERPRINT_BYTES else window + raw)[-_FINGERPRINT_BYTES:]
                    if entry["offset"] - saved >= _CHECKPOINT_BYTES:
                        self._save(transcript, entry, window)
                        saved = entry["offset"]
        except OSError:
            pass  # keep what was read; the rest is read next time
        if entry["offset"] != saved:
            self._save(transcript, entry, window)
        return self._found(entry)

    @staticmethod
    def _collect(raw: bytes, found: dict) -> None:
        try:
            record = json.loads(raw)
        except ValueError:
            return
        for ident, status in _runtime_notifications(record):
            found[ident] = [status, _record_time(record)]

    @staticmethod
    def _found(entry: dict) -> dict[str, tuple[str, str | None]]:
        out: dict[str, tuple[str, str | None]] = {}
        for ident, value in entry["notifications"].items():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                out[ident] = (value[0], value[1] if isinstance(value[1], str) else None)
        return out

    # -- live claude processes -------------------------------------------------------------

    def _live_sessions(self) -> dict[str, float | None] | None:
        """Sessions held open by live `claude` processes, each with when its holders started.

        The value is the earliest start (epoch seconds) among the processes holding the session, or
        `None` when one of their start times cannot be read. The whole result is `None` when the
        live processes are unknowable.
        """
        if not self._explicit_proc_root and is_windows():
            # Windows lacks /proc/<pid>/fd and an unprivileged read-only API for another
            # process's open directory handles; return unknown rather than fabricating owner_gone.
            return None
        proc = self.proc_root if self.proc_root is not None else Path("/proc")
        try:
            if not proc.is_dir():
                return None
            list(proc.iterdir())  # an unreadable proc root is unknown, never "no process"
        except OSError:
            return None
        roots = {os.path.normpath(str(self.tasks_root)), os.path.realpath(self.tasks_root)}
        live: dict[str, float | None] = {}
        for pid, entry in _list_live_entries(proc).items():
            if _binary_base(entry) != "claude":
                continue
            try:
                links = list((proc / str(pid) / "fd").iterdir())
            except OSError:
                return None  # cannot prove which session this process owns
            held: set[str] = set()
            for link in links:
                try:
                    target = os.path.normpath(os.readlink(link))
                except OSError:
                    continue
                for root in roots:
                    if not target.startswith(root + os.sep):
                        continue
                    parts = target[len(root) + 1 :].split(os.sep)
                    if len(parts) >= 3 and parts[2] == "tasks":
                        held.add(parts[1])
            started = process_start_time(entry, proc_root=proc)
            for session in held:
                if session not in live:
                    live[session] = started
                elif live[session] is None or started is None:
                    live[session] = None  # the earliest holder is unknown
                else:
                    live[session] = min(live[session], started)
        return live

    # -- scan ------------------------------------------------------------------------------

    def scan_live(
        self, requests: Iterable[tuple], *, reads: SourceReads | None = None
    ) -> list[tuple[list[dict], set[str]]] | None:
        """`scan` for `(sessions, live_only, project_root)` requests, skipping dead `live_only` sessions.

        A subagent runs only while a live `claude` process holds its session. Each request gets
        `(events, live)`: the events of `sessions` and of those of `live_only` held by a live process.
        `None` when live processes cannot be read.
        """
        reads = reads if reads is not None else SourceReads()
        held = reads.once(("claude-live", str(self.tasks_root), str(self.proc_root)), self._live_sessions)
        if held is None:
            return None
        batch: list[tuple[list[str], Path | None]] = []
        live_sets: list[set[str]] = []
        for sessions, live_only, root_dir in requests:
            live = {session for session in _session_ids(live_only) if session in held}
            live_sets.append(live)
            batch.append(([*_session_ids(sessions), *sorted(live)], root_dir))
        scanned = self.scan_many(batch, reads=reads)
        return list(zip(scanned, live_sets))

    def scan(self, owner_sessions: Iterable[object] | None, *, reads: SourceReads | None = None) -> list[dict]:
        """Return agent events for the subagents of `owner_sessions` found in runtime state."""
        return self._scan_requests([(owner_sessions, None)], reads, strict=True)[0]

    def scan_many(self, requests: Iterable[tuple], *, reads: SourceReads | None = None) -> list[list[dict]]:
        """`scan` for several `(owner_sessions, project_root)` requests at once; the root is not used.

        The project directories and the live processes are read once for all of them, and a session
        several requests name is worked out once. Each request gets what `scan` alone would return for
        it, and a request whose scan would fail gets no events, without hiding those of the others.
        """
        return self._scan_requests(requests, reads, strict=False)

    def _scan_requests(self, requests, reads: SourceReads | None, *, strict: bool) -> list[list[dict]]:
        asked = [_session_ids(owner_sessions) for owner_sessions, _ in requests]
        results: list[list[dict]] = [[] for _ in asked]
        if not any(asked) or not self.projects_dir.is_dir():
            return results
        reads = reads if reads is not None else SourceReads()
        by_session: dict[str, list[dict] | Exception] = {}
        for n, sessions in enumerate(asked):
            for session in sessions:
                if session not in by_session:
                    try:
                        by_session[session] = self._session_events(session, reads)
                    except Exception as exc:
                        by_session[session] = exc
                if isinstance(by_session[session], Exception):
                    if strict:
                        raise by_session[session]
                    break  # this request's scan fails, as it would alone; the others are unaffected
            else:
                results[n] = [dict(event) for session in sessions for event in by_session[session]]
        return results

    def _session_events(self, session: str, reads: SourceReads) -> list[dict]:
        """The events of the subagents of one owning session."""
        projects = reads.once(
            ("claude-projects", str(self.projects_dir)),
            lambda: sorted(p for p in self.projects_dir.iterdir() if p.is_dir()),
        )
        names = reads.once(
            ("claude-names", str(self.projects_dir)), lambda: {project: listing(project) for project in projects}
        )
        at = reads.once(
            ("claude-scan-at", id(self)),
            lambda: format_timestamp(self._now) if self._now is not None else _utc_now_iso(),
        )
        live: dict[str, float | None] | None = None
        live_loaded = False
        events: list[dict] = []
        for project in projects:
            if names[project] is not None and session not in names[project]:
                continue  # no such session here; the listing is of the project directory itself
            sub_dir = project / session / "subagents"
            if active_win32_file_api() is not None:
                try:
                    sub_st = os.lstat(sub_dir)
                except OSError:
                    continue
                if is_reparse_point(sub_st) or not stat.S_ISDIR(sub_st.st_mode):
                    continue
            elif not sub_dir.is_dir():
                continue
            notes = self._notifications(project / f"{session}.jsonl")
            sub_names = listing(sub_dir)
            if sub_names is None:
                sub_names = frozenset(p.name for p in sub_dir.glob("agent-*.meta.json"))
            for meta_name in sorted(n for n in sub_names if n.startswith("agent-") and n.endswith(".meta.json")):
                meta_path = sub_dir / meta_name
                name = _META_NAME_RE.match(meta_name)
                if name is None:
                    continue
                meta, meta_mtime = kept(
                    ("claude-meta", str(meta_path)),
                    file_stamp(meta_path),
                    lambda meta_path=meta_path: (_meta_fields(_read_meta(meta_path)), _mtime_iso(meta_path)),
                )
                if meta is None:
                    continue
                agent_id = name.group(1)
                model = meta.get("model") if isinstance(meta.get("model"), str) else None
                transcript_path = sub_dir / f"agent-{agent_id}.jsonl"
                try:
                    st = transcript_path.stat()
                    file_id: tuple[int, int] | None = (
                        None if st.st_dev == 0 and st.st_ino == 0 else (st.st_dev, st.st_ino)
                    )
                except OSError:
                    file_id = None
                kept_route = kept(
                    ("claude-first-route", str(transcript_path)),
                    file_id,
                    lambda p=transcript_path: _first_message_route_id(p),
                )
                route_id = kept_route[0] if kept_route is not None else None
                meta_at = meta_mtime or at
                ended: tuple[str, str, str] | None = None
                if meta.get("finished") is True:
                    ended = ("completed", SOURCE_META, meta_at)
                else:
                    status, note_at = notes.get(agent_id) or notes.get(meta["toolUseId"]) or (None, None)
                    if status in _STATUS_REASONS:
                        ended = (_STATUS_REASONS[status], SOURCE_NOTIFICATION, note_at or at)
                if ended is None:
                    if not live_loaded:
                        live = reads.once(
                            ("claude-live", str(self.tasks_root), str(self.proc_root)), self._live_sessions
                        )
                        live_loaded = True
                    if live is not None and session not in live:
                        ended = ("owner_gone", SOURCE_PROCESS, at)  # the runtime gives no time
                    elif live is not None and live[session] is not None:
                        # A subagent cannot outlive the process that started it, so one last
                        # written before the live process started belongs to a dead process.
                        written = _last_written(sub_dir, agent_id)
                        if written is not None and written < live[session]:
                            ended = ("owner_gone", SOURCE_PROCESS, _epoch_iso(live[session]))
                common = {
                    "agent_id": agent_id,
                    "owner_session_id": session,
                    "model": model,
                    "route_id": route_id,
                    "route_source": "first_message" if route_id is not None else None,
                }
                events.append(agent_event(event="started", source=SOURCE_META, at=meta_at, **common))
                if ended is not None:
                    events.append(
                        agent_event(event="ended", reason=ended[0], source=ended[1], at=ended[2], **common)
                    )
        return events


def _utc_now_iso() -> str:
    return format_timestamp(datetime.now(timezone.utc))


def _mtime_iso(path: Path) -> str | None:
    try:
        return format_timestamp(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
    except (OSError, ValueError, OverflowError):
        return None


def _epoch_iso(epoch: float) -> str:
    return format_timestamp(datetime.fromtimestamp(epoch, timezone.utc))


def _last_written(sub_dir: Path, agent_id: str) -> float | None:
    """Epoch second a subagent's runtime state was last written, or `None` when unreadable.

    The state is its `agent-<id>.meta.json` and, once it has run, its own `agent-<id>.jsonl`
    transcript, which a resumed subagent keeps appending to.
    """
    newest: float | None = None
    for name, required in ((f"agent-{agent_id}.meta.json", True), (f"agent-{agent_id}.jsonl", False)):
        try:
            written = (sub_dir / name).stat().st_mtime
        except FileNotFoundError:
            if required:
                return None
            continue
        except OSError:
            return None
        newest = written if newest is None else max(newest, written)
    return newest


def _record_time(record: dict) -> str | None:
    attachment = record.get("attachment")
    stamp = attachment.get("timestamp") if isinstance(attachment, dict) else None
    if not isinstance(stamp, str):
        stamp = record.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        return format_timestamp(stamp.replace("Z", "+00:00") if stamp.endswith("Z") else stamp)
    except (ValueError, TypeError):
        return None


def _runtime_notifications(record: object) -> list[tuple[str, str]]:
    """`(id, status)` pairs from one transcript record, only if the runtime itself wrote it.

    The runtime writes a notification as a `user` record (dequeued between turns) or as an
    `attachment` record (`queued_command`, absorbed mid-turn), both with the origin
    `{kind: task-notification, producer: session-task}`. Only the envelope header is read: the
    text before `<summary>` or `<result>`. A subagent's own reply sits inside `<result>`.
    """
    if not isinstance(record, dict):
        return []
    content: object = None
    if record.get("type") == "user":
        message = record.get("message")
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
        origin = record.get("origin")
    elif record.get("type") == "attachment":
        attachment = record.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
            return []
        if attachment.get("commandMode") != "task-notification":
            return []
        content = attachment.get("prompt")
        origin = attachment.get("origin")
    else:
        return []
    if not isinstance(origin, dict) or origin.get("kind") != "task-notification" or origin.get("producer") != "session-task":
        return []
    if not isinstance(content, str) or not content.lstrip().startswith("<task-notification>"):
        return []
    header = re.split(r"<summary>|<result>", content, maxsplit=1)[0]
    status = _STATUS_RE.search(header)
    if status is None:
        return []
    out: list[tuple[str, str]] = []
    for pattern in (_TASK_ID_RE, _TOOL_USE_ID_RE):
        ident = pattern.search(header)
        if ident is not None:
            out.append((ident.group(1), status.group(1)))
    return out
