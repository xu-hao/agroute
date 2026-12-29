"""Deterministic tracking of Codex native subagents (`spawn_agent`) from runtime-written state.

Codex records runtime state for every spawned subagent thread without relying on model output:

- `state_<N>.sqlite` (`threads` table, highest numeric `<N>`): child thread `id`, `rollout_path`,
  `source` JSON (`{"subagent": {"thread_spawn": {"parent_thread_id": ..., "agent_path": ...}}}`),
  `agent_path`, `cwd`, `model`, `archived`, `created_at`, and `updated_at`, separating spawned
  workers from non-spawned side-agents (`{"subagent": {"other": "guardian"}}`);
- `thread_history_<N>.sqlite` (`thread_turns` table, turns ordered by `rollout_ordinal` / `rowid`),
  with bounded head/tail fallback to runtime `event_msg` lifecycle records (`task_started`,
  `task_complete`, `turn_aborted`) in the child's `rollout_path` JSONL when `thread_history_*.sqlite`
  is absent or has no row for the child;
- `thread-writer-locks/<thread_id>.lock`: `flock`ed by the live Codex process owning that thread
  and inspected read-only through `/proc/locks` and `/proc/<pid>/fdinfo` on Linux (never by taking
  a lock; on Windows, lock observation is currently unavailable and treated as unknown so open
  non-archived turns never emit a false `owner_gone`).

Finished (`completed`), interrupted/aborted (`killed`), and failed (`failed`) turns end at their
turn timestamp (falling back to `threads.updated_at`, then `started_at`) even when an idle daemon
tab still holds the writer lock. An open turn (`inProgress` or unmatched `task_started`) is
`killed` if `archived == 1`, `started` while its writer lock is held, `owner_gone` only when lock
absence is reliably confirmed, and unknown (no event) when lock ownership cannot be verified.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
import hashlib
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import tempfile
from typing import BinaryIO, TypeVar

from .file_boundary import (
    active_win32_file_api,
    is_reparse_point,
    is_windows,
    open_regular_file,
    path_is_relative_to,
    paths_equal,
    strip_win32_extended_prefix,
)
from .files import expand_path
from .proc_locks import ProcLocksSnapshot, lock_held, read_proc_locks
from .routes import AGENT_EVENT_FORMAT, ScanTime
from .source_reads import (
    KEPT, SourceReads, _KEPT_LOCK, connect_db, copy_db_file, db_change_stamp, file_stamp, kept, listing, read_db_file,
)
from .validation import format_timestamp

T = TypeVar("T")

STATE_DIR_ENV = "AGROUTE_CODEX_STATE_DIR"
CODEX_HOME_ENV = "CODEX_HOME"

SOURCE_THREADS = "state:codex-threads"
SOURCE_TURNS = "state:thread-turns"
SOURCE_ROLLOUT = "state:codex-rollout"
SOURCE_LOCK = "state:thread-writer-lock"

_STATE_DB_RE = re.compile(r"state_(\d+)\.sqlite")
_HISTORY_DB_RE = re.compile(r"thread_history_(\d+)\.sqlite")
_THREAD_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TOKEN_LINE_RE = re.compile(r"^[ \t]*agroute-route:[ \t]*(route-[0-9a-f]{12})[ \t]*$", re.MULTILINE)
_LEAF_ROUTE_ID_RE = re.compile(r"(?<![0-9a-z])(route-[0-9a-f]{12})(?![0-9a-f])")
_LEAF_SUFFIX_RE = re.compile(r"_([0-9a-f]{12})\Z")
_DB_TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?")

_REQUIRED_THREAD_COLUMNS = frozenset(
    {"id", "rollout_path", "created_at", "updated_at", "source", "model", "archived"}
)
_REQUIRED_TURN_COLUMNS = frozenset(
    {"thread_id", "rollout_ordinal", "status", "started_at", "completed_at"}
)
_TURN_STATUSES = frozenset({"inProgress", "completed", "interrupted", "failed"})

_MAX_SPAWN_DEPTH = 32
_MAX_SQLITE_SNAPSHOT_ATTEMPTS = 3
_MAX_SQLITE_SNAPSHOT_COPY_BYTES = 16 << 20
_SQLITE_TURN_QUERY_BATCH_SIZE = 500
_LAUNCH_HEAD_LINES = 64
_LAUNCH_HEAD_BYTES = 512 * 1024
_MAX_FORK_SKIP_BYTES = 1024 * 1024
_ROLLOUT_TAIL_BYTES = 1024 * 1024
_MAX_LINE_BYTES = 256 * 1024
_SKIP_CHUNK_BYTES = 64 * 1024
_EPOCH_MS_THRESHOLD = 10**12


def default_state_dir() -> Path:
    """The Codex state directory (`$AGROUTE_CODEX_STATE_DIR`, else `$CODEX_HOME`, else `~/.codex`)."""
    for env_var in (STATE_DIR_ENV, CODEX_HOME_ENV):
        override = os.environ.get(env_var)
        if override:
            return expand_path(override, env_var)
    return Path.home() / ".codex"


def valid_thread_id(value: object) -> bool:
    """Return True when `value` is a safe Codex thread identifier."""
    return isinstance(value, str) and bool(_THREAD_ID_RE.fullmatch(value))


def agent_path_route_id(agent_path: object) -> str | None:
    """Extract `route-<12hex>` from the leaf segment of a Codex `agent_path`, if unambiguous.

    Matches either an explicit `route-<12hex>` token or the trailing `_<12hex>` suffix added by
    `CodexAdapter.tag_native_invocation` on the leaf task name, never inheriting a parent segment's
    route suffix onto an unlinked nested child.
    """
    if not isinstance(agent_path, str):
        return None
    stripped = agent_path.strip()
    if "\n" in stripped or "\r" in stripped:
        return None
    stripped = stripped.rstrip("/")
    if not stripped:
        return None
    leaf = stripped.rsplit("/", 1)[-1]
    if not leaf:
        return None
    explicit = set(_LEAF_ROUTE_ID_RE.findall(leaf))
    if len(explicit) > 1:
        return None
    if len(explicit) == 1:
        return next(iter(explicit))
    suffix = _LEAF_SUFFIX_RE.search(leaf)
    if suffix is not None:
        return f"route-{suffix.group(1)}"
    return None


def agent_event(
    *,
    agent_id: str,
    owner_session_id: str,
    event: str,
    source: str,
    at: str | None,
    reason: str | None = None,
    route_id: str | None = None,
    model: str | None = None,
    turn_seq: int | None = None,
) -> dict:
    """Build one `agroute-agent-event-v1` record for a Codex native subagent."""
    rec = {
        "format": AGENT_EVENT_FORMAT,
        "host": "codex",
        "agent_id": agent_id,
        "owner_session_id": owner_session_id,
        "event": event,
        "reason": reason if event == "ended" else None,
        "source": source,
        "at": at,
        "route_id": route_id,
        "model": model,
    }
    if isinstance(at, ScanTime):
        rec["at_kind"] = "scan"
    if type(turn_seq) is int and turn_seq > 0:
        rec["turn_seq"] = turn_seq
    return rec


def _decode_db_text(storage_type: bytes, value: object) -> str | None:
    """Decode one SQLite TEXT value without allowing a bad row to poison healthy siblings."""
    return value.decode("utf-8") if storage_type == b"text" and isinstance(value, bytes) else None


def _db_flag(value: object) -> bool | None:
    """Parse SQLite boolean flags (`0` / `1` / `bool`)."""
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    return None


def _parse_dt(value: object) -> datetime | None:
    """Parse a positive Unix epoch (seconds or milliseconds) or ISO-8601 string to UTC `datetime`."""
    if type(value) in (int, float) and value > 0:
        seconds = float(value) / 1000.0 if value >= _EPOCH_MS_THRESHOLD else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+", raw):
        return _parse_dt(int(raw))
    match = _DB_TIME_RE.fullmatch(raw)
    if not match:
        return None
    day, clock, frac, zone = match.groups()
    micro = (frac or "0")[:6].ljust(6, "0")
    offset = "+00:00" if zone in (None, "Z") else zone
    try:
        parsed = datetime.fromisoformat(f"{day}T{clock}.{micro}{offset}")
        if parsed.year < 1970:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _iso_timestamp(value: object) -> str | None:
    """Normalize a positive Unix epoch or ISO-8601 string to UTC ISO."""
    parsed = _parse_dt(value)
    return format_timestamp(parsed) if parsed is not None else None


def _highest_numbered_sqlite(directory: Path, pattern: re.Pattern[str]) -> Path | None:
    """Return the `<prefix>_<N>.sqlite` entry in `directory` with highest numeric `<N>`."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        return None
    best: tuple[int, str, Path] | None = None
    for entry in entries:
        match = pattern.fullmatch(entry.name)
        if match is None:
            continue
        candidate = (int(match.group(1)), entry.name, entry)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    return best[2] if best is not None else None


def _is_link_path(path: Path) -> bool:
    if active_win32_file_api() is None:
        return path.is_symlink()
    try:
        return is_reparse_point(os.lstat(path))
    except OSError:
        return False


def _sqlite_uri(db_path: Path, query: str) -> str:
    resolved = db_path.resolve()
    if is_windows():
        resolved = Path(strip_win32_extended_prefix(str(resolved)))
    return f"{resolved.as_uri()}?{query}"


def _file_version_stamp(path: Path, *, head_bytes: int, tail_bytes: int = 0) -> tuple[object, ...] | None:
    """Capture `(dev, ino, size, mtime_ns, head, tail)` of a regular non-symlink file."""
    try:
        st, head, tail = read_db_file(path, head=head_bytes, tail=tail_bytes, follow_symlinks=False)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, head, tail)


def _sqlite_state_fingerprint(
    db_path: Path,
) -> tuple[tuple[object, ...], list[tuple[str, Path, int]], bool] | None:
    """Capture a consistency stamp for `db_path` + its `-wal`/`-journal` sidecars and `-shm` presence."""
    db_stamp = _file_version_stamp(db_path, head_bytes=100)
    if db_stamp is None:
        return None
    active_sidecars: list[tuple[str, Path, int]] = []
    sidecar_stamps: list[tuple[str, tuple[object, ...] | None]] = []
    shm_present = False
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if _is_link_path(sidecar):
            return None
        try:
            exists = sidecar.is_file()
        except OSError:
            return None
        if suffix == "-shm":
            shm_present = exists
            continue
        if not exists:
            sidecar_stamps.append((suffix, None))
            continue
        stamp = _file_version_stamp(sidecar, head_bytes=32, tail_bytes=24)
        if stamp is None:
            return None
        size = stamp[2]
        if isinstance(size, int) and size > 0:
            active_sidecars.append((suffix, sidecar, size))
            sidecar_stamps.append((suffix, stamp))
        else:
            sidecar_stamps.append((suffix, None))
    return (db_stamp, tuple(sidecar_stamps)), active_sidecars, shm_present


def _query_sqlite_zero_write(
    db_path: Path, query_fn: Callable[[sqlite3.Connection], T | None]
) -> T | None:
    """Query `db_path` without mutating DB/WAL files or copying multi-gigabyte databases into `/tmp`.

    - Clean closed databases (no active `-wal` or `-journal`): open directly with
      `?mode=ro&immutable=1` and verify pre/post `_sqlite_state_fingerprint` stamps.
    - Live WAL databases (active `-wal` > 0 bytes, no active `-journal`, and existing `-shm`):
      open directly in place with `?mode=ro` and `PRAGMA query_only = ON` (zero file copies).
    - Rare unrecovered `-wal` without `-shm` or active rollback `-journal`: copy into a temporary
      directory only when both the DB and active sidecars are within `_MAX_SQLITE_SNAPSHOT_COPY_BYTES`
      (16 MiB); oversized rollback journals open directly with `?mode=ro` + `PRAGMA query_only = ON`,
      and oversized unrecovered `-wal` without `-shm` fails closed to `None`.
    """
    for _ in range(_MAX_SQLITE_SNAPSHOT_ATTEMPTS):
        pre = _sqlite_state_fingerprint(db_path)
        if pre is None:
            return None
        pre_stamp, active_sidecars, shm_present = pre

        if not active_sidecars:
            try:
                with connect_db(db_path, _sqlite_uri(db_path, "mode=ro&immutable=1"), uri=True, timeout=2.0) as con:
                    result = query_fn(con)
            except (sqlite3.Error, OSError):
                return None
            post = _sqlite_state_fingerprint(db_path)
            if post is None:
                return None
            if post[0] == pre_stamp:
                return result
            continue

        active_suffixes = {suffix for suffix, _, _ in active_sidecars}
        if active_suffixes == {"-wal"} and shm_present:
            try:
                with connect_db(db_path, _sqlite_uri(db_path, "mode=ro"), uri=True, timeout=2.0) as con:
                    con.execute("PRAGMA query_only = ON")
                    return query_fn(con)
            except sqlite3.OperationalError:
                # If a live WAL writer checkpoints, closes, and unlinks -wal/-shm between
                # _sqlite_state_fingerprint() and query_fn(con)'s first statement, SQLite's Unix
                # VFS raises OperationalError when sidecar creation is denied (e.g., 0o555 dirs) or
                # on transient lock/I/O contention; retrying re-fingerprints and switches to
                # ?mode=ro&immutable=1. (In a writable dir, Unix VFS may instead recreate a 0-byte
                # -wal and -shm for that query before subsequent scans see it as cleanly closed.)
                continue
            except (sqlite3.Error, OSError):
                return None

        db_size = pre_stamp[0][2]
        sidecars_size = sum(size for _, _, size in active_sidecars)
        if (
            not isinstance(db_size, int)
            or db_size > _MAX_SQLITE_SNAPSHOT_COPY_BYTES
            or sidecars_size > _MAX_SQLITE_SNAPSHOT_COPY_BYTES
        ):
            if "-wal" in active_suffixes:
                return None
            try:
                with connect_db(db_path, _sqlite_uri(db_path, "mode=ro"), uri=True, timeout=2.0) as con:
                    con.execute("PRAGMA query_only = ON")
                    return query_fn(con)
            except (sqlite3.Error, OSError):
                return None

        with tempfile.TemporaryDirectory(prefix="agroute-codex-ro-") as tmp_dir:
            snap_db = Path(tmp_dir) / db_path.name
            try:
                copy_db_file(db_path, snap_db)
                for suffix, sidecar, _ in active_sidecars:
                    copy_db_file(sidecar, Path(tmp_dir) / (db_path.name + suffix))
            except FileNotFoundError:
                # A sidecar disappeared during checkpoint truncation; retry for a fresh stamp.
                continue
            except OSError:
                return None

            post = _sqlite_state_fingerprint(db_path)
            if post is None:
                return None
            if post[0] != pre_stamp:
                continue

            try:
                with connect_db(snap_db, _sqlite_uri(snap_db, "mode=ro"), uri=True, timeout=2.0) as con:
                    con.execute("PRAGMA query_only = ON")
                    return query_fn(con)
            except (sqlite3.Error, OSError):
                return None
    return None


def _safe_file_within(path: Path, root: Path) -> bool:
    """Return True when `path` is a regular non-symlink/non-reparse file inside `root`."""
    try:
        if _is_link_path(root) or not root.is_dir():
            return False
        if _is_link_path(path) or not path.is_file():
            return False
        if is_windows():
            root_abs_s = strip_win32_extended_prefix(os.path.abspath(root))
            path_abs_s = strip_win32_extended_prefix(os.path.abspath(path))
            root_real_s = strip_win32_extended_prefix(str(root.resolve()))
            path_real_s = strip_win32_extended_prefix(str(path.resolve()))
            p_abs = PureWindowsPath(path_abs_s)
            r_abs = PureWindowsPath(root_abs_s)
            r_real = PureWindowsPath(root_real_s)
            if path_is_relative_to(path_abs_s, root_abs_s):
                rel_parts = p_abs.parts[len(r_abs.parts) :]
                cur = Path(root_abs_s)
            elif path_is_relative_to(path_abs_s, root_real_s):
                rel_parts = p_abs.parts[len(r_real.parts) :]
                cur = Path(root_real_s)
            else:
                return False
            for part in rel_parts:
                cur = cur / part
                if _is_link_path(cur):
                    return False
            return path_is_relative_to(path_real_s, root_real_s)
        root_abs = Path(os.path.abspath(root))
        path_abs = Path(os.path.abspath(path))
        root_real = root.resolve()
        if path_abs.is_relative_to(root_abs):
            rel_parts = path_abs.relative_to(root_abs).parts
            cur = root_abs
        elif path_abs.is_relative_to(root_real):
            rel_parts = path_abs.relative_to(root_real).parts
            cur = root_real
        else:
            return False
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return path.resolve().is_relative_to(root_real)
    except OSError:
        return False


def _is_injected_workspace_block(text: str) -> bool:
    """Return True for Codex runtime-injected AGENTS.md / environment_context user blocks."""
    stripped = text.lstrip()
    return stripped.startswith("# AGENTS.md instructions for ") or stripped.startswith("<environment_context>")


def _extract_plaintext_blocks(content: object, *, skip_workspace_context: bool = False) -> list[str]:
    """Extract plaintext strings from a rollout message `content` field, ignoring encrypted blocks."""
    if isinstance(content, str):
        if skip_workspace_context and _is_injected_workspace_block(content):
            return []
        return [content]
    if not isinstance(content, list):
        return []
    blocks: list[str] = []
    for item in content:
        if isinstance(item, str):
            text = item
        elif isinstance(item, dict):
            if item.get("type") == "encrypted_content" or ("encrypted_content" in item and "text" not in item):
                continue
            raw_text = item.get("text")
            text = raw_text if isinstance(raw_text, str) else ""
        else:
            continue
        if not text:
            continue
        if skip_workspace_context and _is_injected_workspace_block(text):
            continue
        blocks.append(text)
    return blocks


def _parse_spawn_source(raw_source: str | None) -> tuple[str, str | None] | None:
    """Return `(parent_thread_id, source_agent_path)` for a spawned subagent, else `None`."""
    if not isinstance(raw_source, str) or not raw_source.lstrip().startswith("{"):
        return None
    try:
        parsed = json.loads(raw_source)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    subagent = parsed.get("subagent")
    if not isinstance(subagent, dict) or "other" in subagent:
        return None
    spawn = subagent.get("thread_spawn")
    if not isinstance(spawn, dict):
        return None
    parent_id = spawn.get("parent_thread_id")
    if not valid_thread_id(parent_id):
        return None
    raw_path = spawn.get("agent_path")
    agent_path = raw_path if isinstance(raw_path, str) and raw_path.strip() else None
    return parent_id, agent_path


def _drain_to_newline(handle: BinaryIO, budget: int) -> tuple[int, bool, bool]:
    """Drain remaining bytes of the current line in bounded chunks.

    Returns `(bytes_consumed, reached_newline, hit_eof)`.
    """
    consumed = 0
    while consumed < budget:
        step = handle.readline(min(_SKIP_CHUNK_BYTES, budget - consumed))
        if not step:
            return consumed, False, True
        consumed += len(step)
        if step.endswith(b"\n"):
            return consumed, True, False
    return consumed, False, False


def _read_bounded_line(handle: BinaryIO, budget: int) -> tuple[bytes | None, int, bool]:
    """Read at most one line within `budget`, refusing to buffer lines larger than `_MAX_LINE_BYTES`.

    Returns `(line_bytes_or_None_if_oversized, bytes_consumed, hit_eof)`.
    """
    if budget <= 0:
        return None, 0, False
    cap = min(_MAX_LINE_BYTES + 1, budget)
    chunk = handle.readline(cap)
    if not chunk:
        return None, 0, True
    consumed = len(chunk)
    if chunk.endswith(b"\n") and consumed <= _MAX_LINE_BYTES:
        return chunk, consumed, False
    if not chunk.endswith(b"\n") and consumed < cap and consumed <= _MAX_LINE_BYTES:
        # `readline(cap)` returned fewer than `cap` bytes without `\n`, which only occurs at EOF.
        return chunk, consumed, True
    extra, _, eof = _drain_to_newline(handle, budget - consumed)
    return None, consumed + extra, eof


def _parse_rollout_turn_event(
    record: dict, current_started_dt: datetime | None
) -> tuple[dict | None, datetime | None]:
    """Extract one turn lifecycle dict from an `event_msg` record, if recognized."""
    if record.get("type") != "event_msg":
        return None, current_started_dt
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None, current_started_dt
    etype = payload.get("type")
    raw_turn_id = payload.get("turn_id")
    turn_id = raw_turn_id if isinstance(raw_turn_id, str) and raw_turn_id else None
    rec_dt = _parse_dt(record.get("timestamp"))
    if etype == "task_started":
        started_dt = rec_dt or _parse_dt(payload.get("started_at"))
        return (
            {
                "turn_id": turn_id,
                "status": "inProgress",
                "started_at": started_dt,
                "completed_at": None,
                "source": SOURCE_ROLLOUT,
            },
            started_dt,
        )
    if etype in ("task_complete", "turn_aborted", "task_failed", "turn_failed"):
        status = (
            "completed"
            if etype == "task_complete"
            else ("interrupted" if etype == "turn_aborted" else "failed")
        )
        started_dt = _parse_dt(payload.get("started_at")) or current_started_dt
        completed_dt = rec_dt or _parse_dt(payload.get("completed_at"))
        return (
            {
                "turn_id": turn_id,
                "status": status,
                "started_at": started_dt,
                "completed_at": completed_dt,
                "source": SOURCE_ROLLOUT,
            },
            current_started_dt,
        )
    return None, current_started_dt


def _resolve_turn_sequence(
    turns: list[dict], thread: dict, *, exact_sequence: bool = True
) -> dict | None:
    """Resolve a child's ordered turn sequence into a monotonic latest turn state.

    - Terminal turns without `completed_at` prefer `threads.updated_at` before `started_at`.
    - Completion is clamped only against an observed `started_at` (or preceding turn end), never
      against a synthetic `threads.updated_at` fallback when `started_at` is missing.
    - Higher-ordinal resumed turns (`index > 0`) guarantee a start timestamp strictly greater
      than the preceding turn's end timestamp when SQLite truncates both to the same second.
    """
    if not turns:
        return None
    updated_dt = thread["updated_dt"]
    created_dt = thread["created_dt"]
    last_end_dt: datetime | None = None
    resolved_last: dict | None = None

    for index, raw_turn in enumerate(turns):
        status = raw_turn.get("status")
        is_final = index == len(turns) - 1
        if status not in _TURN_STATUSES:
            if is_final:
                return None
            continue

        raw_start_dt = (
            raw_turn["started_at"]
            if isinstance(raw_turn.get("started_at"), datetime)
            else _parse_dt(raw_turn.get("started_at"))
        )
        raw_comp_dt = (
            raw_turn["completed_at"]
            if isinstance(raw_turn.get("completed_at"), datetime)
            else _parse_dt(raw_turn.get("completed_at"))
        )
        turn_seq = (index + 1) if exact_sequence else None

        floor_start_dt = raw_start_dt
        if last_end_dt is not None and (floor_start_dt is None or floor_start_dt <= last_end_dt):
            floor_start_dt = last_end_dt + timedelta(microseconds=1)

        if status in ("completed", "interrupted", "failed"):
            if raw_comp_dt is not None:
                end_dt = raw_comp_dt
            elif is_final and updated_dt is not None:
                end_dt = updated_dt
            elif raw_start_dt is not None:
                end_dt = raw_start_dt
            else:
                end_dt = updated_dt or created_dt
            if floor_start_dt is not None and (end_dt is None or end_dt < floor_start_dt):
                end_dt = floor_start_dt
            last_end_dt = end_dt
            resolved_last = {
                "status": status,
                "started_dt": floor_start_dt,
                "completed_dt": end_dt,
                "turn_seq": turn_seq,
                "source": raw_turn["source"],
            }
        else:
            open_start_dt = floor_start_dt if floor_start_dt is not None else (updated_dt or created_dt)
            resolved_last = {
                "status": "inProgress",
                "started_dt": open_start_dt,
                "completed_dt": None,
                "turn_seq": turn_seq,
                "source": raw_turn["source"],
            }

    return resolved_last


_UNPARSED = object()


def _parse_thread_row(row: tuple) -> tuple[str, str | None, dict | None] | None:
    """`(thread id, own cwd, spawned thread or None)` of one `threads` row, or `None` for an unusable row."""
    (
        id_t, raw_id, rp_t, raw_rp, created_at, updated_at, src_t, raw_src, model_t, raw_model,
        archived, ap_t, raw_ap, cwd_t, raw_cwd, created_ms, updated_ms, archived_at,
    ) = row
    try:
        tid = _decode_db_text(id_t, raw_id)
        rollout_path = _decode_db_text(rp_t, raw_rp)
        source = _decode_db_text(src_t, raw_src)
        model = _decode_db_text(model_t, raw_model)
        col_agent_path = _decode_db_text(ap_t, raw_ap)
        # A directory name can hold bytes that are not UTF-8, and white space at its end.
        cwd_val = os.fsdecode(raw_cwd) if cwd_t == b"text" and isinstance(raw_cwd, bytes) else None
    except UnicodeDecodeError:
        return None
    archived_flag = _db_flag(archived)
    if not valid_thread_id(tid) or archived_flag is None or source is None:
        return None
    own_cwd = cwd_val if cwd_val and cwd_val.strip() else None
    spawn = _parse_spawn_source(source)
    if spawn is None:
        return tid, own_cwd, None
    parent_id, src_agent_path = spawn
    if parent_id == tid:
        return tid, own_cwd, None
    created_dt = _parse_dt(created_ms) or _parse_dt(created_at)
    updated_dt = _parse_dt(updated_ms) or _parse_dt(updated_at)
    archived_dt = _parse_dt(archived_at)
    return tid, own_cwd, {
        "id": tid,
        "parent": parent_id,
        "rollout_path": rollout_path or "",
        "model": model if isinstance(model, str) and model else None,
        "archived": archived_flag,
        "col_agent_path": col_agent_path if isinstance(col_agent_path, str) and col_agent_path.strip() else None,
        "src_agent_path": src_agent_path,
        "created_dt": created_dt,
        "updated_dt": updated_dt,
        "archived_dt": archived_dt,
        "created_at": format_timestamp(created_dt) if created_dt is not None else None,
        "updated_at": format_timestamp(updated_dt) if updated_dt is not None else None,
        "archived_at": format_timestamp(archived_dt) if archived_dt is not None else None,
    }


class _ThreadIndex:
    """The spawned threads of one read of the state database, indexed for the scans that share it."""

    __slots__ = ("threads", "cwd_by_tid", "children", "by_cwd")

    def __init__(self, threads, cwd_by_tid, children, by_cwd) -> None:
        self.threads = threads  # spawned thread id -> row
        self.cwd_by_tid = cwd_by_tid  # thread id -> own cwd
        self.children = children  # parent id -> sorted spawned child ids
        self.by_cwd = by_cwd  # effective cwd, inherited from the root thread -> sorted thread ids


class _RealPaths:
    """Canonical paths worked out once per snapshot, so a directory is resolved once whatever asks."""

    def __init__(self) -> None:
        self._real: dict[str, str | None] = {}
        self._roots: dict[Path, str] = {}

    def __call__(self, path: object) -> str | None:
        key = str(path)
        if key not in self._real:
            try:
                if is_windows():
                    cleaned = strip_win32_extended_prefix(key)
                    if os.path.isabs(key):
                        self._real[key] = strip_win32_extended_prefix(os.path.realpath(key))
                    elif PureWindowsPath(cleaned).is_absolute():
                        self._real[key] = ntpath.normpath(cleaned)
                    else:
                        self._real[key] = None
                else:
                    self._real[key] = os.path.realpath(key) if os.path.isabs(key) else None
            except (OSError, ValueError):
                self._real[key] = None
        return self._real[key]

    def inside(self, cwd: str, project_root: Path) -> bool:
        """Whether `cwd` resolves canonically inside or equal to `project_root`."""
        where = self(cwd)
        if where is None:
            return False
        root = self._roots.get(project_root)
        if root is None:
            try:
                if is_windows():
                    cleaned_root = strip_win32_extended_prefix(str(project_root))
                    if os.path.isabs(project_root) or not PureWindowsPath(cleaned_root).is_absolute():
                        root = strip_win32_extended_prefix(os.path.realpath(project_root))
                    else:
                        root = ntpath.normpath(cleaned_root)
                else:
                    root = os.path.realpath(project_root)
                self._roots[project_root] = root
            except (OSError, ValueError):
                return False
        if is_windows():
            return paths_equal(where, root) or path_is_relative_to(where, root)
        return where == root or where.startswith(root if root.endswith(os.sep) else root + os.sep)


class CodexNativeTracker:
    """Derive `agroute-agent-event-v1` records for Codex native subagents from runtime state."""

    supports_project_root = True
    supports_snapshot_reads = True

    def __init__(self, state_dir: Path | None = None, *, proc_root: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self._explicit_proc_root = proc_root is not None
        self.proc_root = Path(proc_root) if proc_root is not None else Path("/proc")

    def _locks_unavailable(self) -> bool:
        # Windows exposes no validated read-only observer for Codex's thread-writer-locks
        # (byte range, sharing mode, and unlink-on-exit are unverified and Win32 has no /proc/locks).
        return not self._explicit_proc_root and is_windows()

    # -- SQLite & rollout readers ----------------------------------------------

    def _read_threads_table(self) -> tuple[dict[str, dict], dict[str, str]] | None:
        """Return `(spawned_threads, cwd_by_thread_id)` from highest numeric `state_<N>.sqlite`."""
        if _is_link_path(self.state_dir) or not self.state_dir.is_dir():
            return None
        db_path = _highest_numbered_sqlite(self.state_dir, _STATE_DB_RE)
        if db_path is None:
            return None

        def fetch_rows(db: sqlite3.Connection) -> list[tuple] | None:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if not _REQUIRED_THREAD_COLUMNS <= columns:
                return None
            agent_path_expr = "typeof(agent_path), agent_path" if "agent_path" in columns else "'null', NULL"
            cwd_expr = "typeof(cwd), cwd" if "cwd" in columns else "'null', NULL"
            created_ms_expr = "created_at_ms" if "created_at_ms" in columns else "NULL"
            updated_ms_expr = "updated_at_ms" if "updated_at_ms" in columns else "NULL"
            archived_at_expr = "archived_at" if "archived_at" in columns else "NULL"
            db.text_factory = bytes
            return db.execute(
                "SELECT typeof(id), id, typeof(rollout_path), rollout_path, "
                "created_at, updated_at, typeof(source), source, typeof(model), model, "
                f"archived, {agent_path_expr}, {cwd_expr}, {created_ms_expr}, {updated_ms_expr}, {archived_at_expr} "
                "FROM threads"
            ).fetchall()

        rows = _query_sqlite_zero_write(db_path, fetch_rows)
        if rows is None:
            return None

        memo_key = ("codex-rows", str(db_path))
        prior = KEPT.get(memo_key, (None, {}))[1]
        current: dict[bytes, tuple | None] = {}
        threads: dict[str, dict] = {}
        cwd_by_tid: dict[str, str] = {}
        parsed_new = False
        for row in rows:
            # A row that is the same as in the last read parses to the same thread, so only new or
            # changed rows are parsed again. Rows are told apart by a digest of all their columns.
            digest = hashlib.blake2b(repr(row).encode("utf-8", "backslashreplace"), digest_size=16).digest()
            parsed = prior.get(digest, _UNPARSED)
            if parsed is _UNPARSED:
                parsed = _parse_thread_row(row)
                parsed_new = True
            current[digest] = parsed
            if parsed is None:
                continue
            tid, cwd_val, thread = parsed
            if cwd_val is not None:
                cwd_by_tid[tid] = cwd_val
            if thread is not None:
                threads[tid] = thread
        with _KEPT_LOCK:
            KEPT[memo_key] = (None, current)
        return threads, cwd_by_tid

    def _read_threads(self) -> dict[str, dict] | None:
        loaded = self._read_threads_table()
        return loaded[0] if loaded is not None else None

    def _effective_cwd(
        self, tid: str, threads: dict[str, dict], cwd_by_tid: dict[str, str], *, include_root: bool
    ) -> tuple[str | None, bool]:
        """Return `(effective_cwd, valid_depth)` for spawned thread `tid`.

        When `include_root` is True (zero-plan discovery), inherits `cwd` all the way from the
        non-spawned root thread. When False (explicit-owner filtering), checks only the spawned
        subagent chain so empty-`cwd` workers inherit explicit-owner scope while any non-empty
        subagent `cwd` is enforced against `project_root`.
        """
        own_cwd = cwd_by_tid.get(tid)
        current = tid
        seen = {current}
        for _ in range(_MAX_SPAWN_DEPTH):
            row = threads.get(current)
            if row is None:
                return own_cwd, True
            parent_id = row["parent"]
            if parent_id in seen:
                return None, False
            if parent_id not in threads:
                if include_root and own_cwd is None and parent_id in cwd_by_tid:
                    own_cwd = cwd_by_tid[parent_id]
                return own_cwd, True
            if own_cwd is None and parent_id in cwd_by_tid:
                own_cwd = cwd_by_tid[parent_id]
            seen.add(parent_id)
            current = parent_id
        return None, False

    def _resolve_child_rollout_path(self, raw_path: str) -> Path | None:
        if not raw_path:
            return None
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.state_dir / candidate
        return candidate if _safe_file_within(candidate, self.state_dir) else None

    def rollout_path(self, thread_id: str) -> Path | None:
        """Return the validated child `rollout_path` from `state_*.sqlite` when inside `state_dir`."""
        if not valid_thread_id(thread_id):
            return None
        threads = self._read_threads()
        if threads is None or thread_id not in threads:
            return None
        return self._resolve_child_rollout_path(threads[thread_id]["rollout_path"])

    def _read_turns_by_thread(
        self, thread_ids: Iterable[str] | None = None, *, parse: Callable[[list[tuple]], T] | None = None
    ) -> tuple[bool, dict[str, list[dict]]] | T | None:
        """Return `(history_present, {thread_id: ordered_turns})` or `None` if a present DB is invalid.

        `parse` replaces the reading of the fetched rows into that pair.
        """
        target_ids: list[str] | None = None
        if thread_ids is not None:
            target_ids = [tid for tid in dict.fromkeys(thread_ids) if valid_thread_id(tid)]
            if not target_ids:
                return False, {}
        db_path = _highest_numbered_sqlite(self.state_dir, _HISTORY_DB_RE)
        if db_path is None:
            return False, {}

        def fetch_rows(db: sqlite3.Connection) -> list[tuple] | None:
            columns = {row[1] for row in db.execute("PRAGMA table_info(thread_turns)")}
            if not _REQUIRED_TURN_COLUMNS <= columns:
                return None
            turn_id_expr = "typeof(turn_id), turn_id" if "turn_id" in columns else "'null', NULL"
            db.text_factory = bytes
            select_prefix = (
                "SELECT typeof(thread_id), thread_id, rollout_ordinal, rowid, "
                f"typeof(status), status, started_at, completed_at, {turn_id_expr} "
                "FROM thread_turns"
            )
            if target_ids is None:
                return db.execute(select_prefix).fetchall()
            out: list[tuple] = []
            for start in range(0, len(target_ids), _SQLITE_TURN_QUERY_BATCH_SIZE):
                batch = target_ids[start : start + _SQLITE_TURN_QUERY_BATCH_SIZE]
                placeholders = ",".join("?" for _ in batch)
                out.extend(
                    db.execute(
                        f"{select_prefix} WHERE thread_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                )
            return out

        rows = _query_sqlite_zero_write(db_path, fetch_rows)
        if rows is None:
            return None
        if parse is not None:
            return parse(rows)
        return self._turns_from_rows(rows)

    @staticmethod
    def _turns_from_rows(rows: list[tuple]) -> tuple[bool, dict[str, list[dict]]]:
        raw_by_thread: dict[str, list[dict]] = {}
        for tid_t, raw_tid, ordinal, rowid, status_t, raw_status, started_at, completed_at, turn_id_t, raw_turn_id in rows:
            try:
                tid = _decode_db_text(tid_t, raw_tid)
                status = _decode_db_text(status_t, raw_status)
                turn_id = _decode_db_text(turn_id_t, raw_turn_id)
            except UnicodeDecodeError:
                continue
            if not valid_thread_id(tid) or type(rowid) is not int:
                continue
            ord_rank = ordinal if type(ordinal) is int else -1
            raw_by_thread.setdefault(tid, []).append(
                {
                    "_rank": (ord_rank, rowid),
                    "turn_id": turn_id if isinstance(turn_id, str) and turn_id else None,
                    "status": status,
                    "started_at": _parse_dt(started_at),
                    "completed_at": _parse_dt(completed_at),
                    "source": SOURCE_TURNS,
                }
            )
        by_thread: dict[str, list[dict]] = {}
        for tid, turn_list in raw_by_thread.items():
            turn_list.sort(key=lambda item: item["_rank"])
            deduped: list[dict] = []
            index_by_turn_id: dict[str, int] = {}
            for item in turn_list:
                item.pop("_rank", None)
                t_id = item.get("turn_id")
                if isinstance(t_id, str) and t_id in index_by_turn_id:
                    prev = deduped[index_by_turn_id[t_id]]
                    if item["started_at"] is None:
                        item["started_at"] = prev["started_at"]
                    deduped[index_by_turn_id[t_id]] = item
                else:
                    if isinstance(t_id, str):
                        index_by_turn_id[t_id] = len(deduped)
                    deduped.append(item)
            by_thread[tid] = deduped
        return True, by_thread

    def _inspect_rollout(
        self, raw_path: str, *, need_turn_state: bool, own_agent_path: str | None = None
    ) -> tuple[str, str | None, list[dict], bool]:
        """Inspect a child's rollout JSONL within strict byte and line-size bounds.

        Returns `(token_state, token_route_id, ordered_turn_events, exact_turn_sequence)` where
        `token_state` is `"unique"`, `"ambiguous"`, or `"absent"`.
        """
        path = self._resolve_child_rollout_path(raw_path)
        if path is None:
            return "absent", None, [], True

        start_ordinal = 0
        in_launch = True
        launch_lines = 0
        tokens: set[str] = set()
        turn_starts = 0
        current_started_dt: datetime | None = None
        turns: list[dict] = []
        exact_sequence = True

        try:
            file_size = path.stat().st_size
            if active_win32_file_api() is not None:
                fd = open_regular_file(path, follow_symlinks=False)
                handle_cm = os.fdopen(fd, "rb")
            else:
                handle_cm = path.open("rb")
            with handle_cm as handle:
                head_budget = _LAUNCH_HEAD_BYTES
                first_raw, used, eof = _read_bounded_line(handle, head_budget)
                head_budget -= used
                if first_raw is None:
                    # Empty or oversized first record: cannot verify whether session_meta declares
                    # a fork boundary (`subagent_history_start_ordinal`), so refuse tail parsing.
                    return "absent", None, [], False
                try:
                    first_obj = json.loads(first_raw)
                except ValueError:
                    return "absent", None, [], False
                if not isinstance(first_obj, dict):
                    return "absent", None, [], False

                if first_obj.get("type") != "session_meta":
                    return "absent", None, [], False
                pl = first_obj.get("payload")
                if not isinstance(pl, dict):
                    return "absent", None, [], False
                ord_val = pl.get("subagent_history_start_ordinal")
                if ord_val is not None:
                    if type(ord_val) is not int or ord_val < 0:
                        return "absent", None, [], False
                    start_ordinal = ord_val
                skip_first_record = True

                if start_ordinal > 1:
                    if eof:
                        return "absent", None, [], False
                    skip_budget = _MAX_FORK_SKIP_BYTES
                    skipped_lines = 1
                    while skipped_lines < start_ordinal and skip_budget > 0:
                        used_skip, reached_nl, eof = _drain_to_newline(handle, skip_budget)
                        skip_budget -= used_skip
                        if reached_nl:
                            skipped_lines += 1
                        if eof or not reached_nl:
                            break
                    if skipped_lines < start_ordinal:
                        # Cannot establish where inherited parent history ends within budget.
                        return "absent", None, [], False

                def append_rollout_turn(turn_ev: dict) -> None:
                    if (
                        turn_ev["status"] != "inProgress"
                        and turns
                        and turns[-1]["status"] == "inProgress"
                        and (
                            turn_ev.get("turn_id") is None
                            or turns[-1].get("turn_id") in (None, turn_ev.get("turn_id"))
                        )
                    ):
                        if turn_ev["started_at"] is None:
                            turn_ev["started_at"] = turns[-1]["started_at"]
                        turns[-1] = turn_ev
                    else:
                        turns.append(turn_ev)

                def consume_launch_and_head_turn(raw_line: bytes) -> None:
                    nonlocal in_launch, launch_lines, turn_starts, current_started_dt, exact_sequence
                    try:
                        record = json.loads(raw_line)
                    except ValueError:
                        in_launch = False
                        if turns:
                            exact_sequence = False
                        turns.clear()
                        return
                    if not isinstance(record, dict):
                        in_launch = False
                        if turns:
                            exact_sequence = False
                        turns.clear()
                        return

                    turn_ev, current_started_dt = _parse_rollout_turn_event(record, current_started_dt)
                    if turn_ev is not None:
                        if turn_ev["status"] == "inProgress":
                            turn_starts += 1
                            if turn_starts > 1:
                                in_launch = False
                        else:
                            in_launch = False
                        append_rollout_turn(turn_ev)

                    if not in_launch:
                        return

                    launch_lines += 1
                    if launch_lines > _LAUNCH_HEAD_LINES:
                        in_launch = False
                        return

                    rtype = record.get("type")
                    payload = record.get("payload")
                    pl = payload if isinstance(payload, dict) else {}

                    if (
                        (
                            rtype == "response_item"
                            and (
                                (pl.get("type") == "message" and pl.get("role") == "assistant")
                                or (
                                    pl.get("type") == "agent_message"
                                    and own_agent_path is not None
                                    and pl.get("author") == own_agent_path
                                )
                                or pl.get("type")
                                in (
                                    "reasoning",
                                    "function_call",
                                    "function_call_output",
                                    "custom_tool_call",
                                    "custom_tool_call_output",
                                    "web_search_call",
                                    "local_shell_call",
                                )
                            )
                        )
                        or (rtype == "event_msg" and pl.get("type") in ("agent_message", "agent_reasoning"))
                        or rtype == "item.completed"
                    ):
                        in_launch = False
                        return

                    if rtype == "response_item" and pl.get("type") == "agent_message":
                        for block in _extract_plaintext_blocks(pl.get("content")):
                            tokens.update(_TOKEN_LINE_RE.findall(block))
                    elif rtype == "response_item" and pl.get("type") == "message" and pl.get("role") == "user":
                        for block in _extract_plaintext_blocks(
                            pl.get("content"), skip_workspace_context=True
                        ):
                            tokens.update(_TOKEN_LINE_RE.findall(block))
                    elif rtype == "event_msg" and pl.get("type") == "user_message":
                        for key in ("message", "text"):
                            val = pl.get(key)
                            if isinstance(val, str) and not _is_injected_workspace_block(val):
                                tokens.update(_TOKEN_LINE_RE.findall(val))

                if not skip_first_record and start_ordinal == 0:
                    consume_launch_and_head_turn(first_raw)

                while in_launch and not eof and head_budget > 0:
                    raw_line, used, eof = _read_bounded_line(handle, head_budget)
                    head_budget -= used
                    if raw_line is None:
                        if used > 0:
                            # An unread/oversized record closes the launch window and invalidates
                            # earlier lifecycle evidence until a subsequent readable lifecycle record.
                            in_launch = False
                            if turns:
                                exact_sequence = False
                            turns.clear()
                        break
                    consume_launch_and_head_turn(raw_line)

                if need_turn_state and not eof:
                    head_end_offset = handle.tell()
                    if head_end_offset < file_size:
                        remaining_file = file_size - head_end_offset
                        skipped_gap = remaining_file > _ROLLOUT_TAIL_BYTES
                        if skipped_gap:
                            exact_sequence = False
                            turns.clear()
                            handle.seek(file_size - _ROLLOUT_TAIL_BYTES)
                            tail_budget = _ROLLOUT_TAIL_BYTES
                            used_partial, reached_nl, tail_eof = _drain_to_newline(handle, tail_budget)
                            tail_budget -= used_partial
                            if not reached_nl:
                                tail_eof = True
                        else:
                            tail_budget = remaining_file + _SKIP_CHUNK_BYTES
                            tail_eof = False

                        while not tail_eof and tail_budget > 0:
                            raw_line, used, tail_eof = _read_bounded_line(handle, tail_budget)
                            tail_budget -= used
                            if raw_line is None:
                                if used > 0:
                                    if turns:
                                        exact_sequence = False
                                    turns.clear()
                                continue
                            if b"event_msg" not in raw_line:
                                continue
                            try:
                                record = json.loads(raw_line)
                            except ValueError:
                                if turns:
                                    exact_sequence = False
                                turns.clear()
                                continue
                            if not isinstance(record, dict):
                                if turns:
                                    exact_sequence = False
                                turns.clear()
                                continue
                            turn_ev, current_started_dt = _parse_rollout_turn_event(
                                record, current_started_dt
                            )
                            if turn_ev is not None:
                                append_rollout_turn(turn_ev)
        except OSError:
            return "absent", None, [], True

        if len(tokens) == 1:
            return "unique", next(iter(tokens)), turns, exact_sequence
        if len(tokens) > 1:
            return "ambiguous", None, turns, exact_sequence
        return "absent", None, turns, exact_sequence

    def _resolve_route_id(self, thread: dict, token_state: str, token_route: str | None) -> str | None:
        if token_state == "unique":
            return token_route
        if token_state == "ambiguous":
            return None
        col_route = agent_path_route_id(thread["col_agent_path"])
        src_route = agent_path_route_id(thread["src_agent_path"])
        if col_route and src_route and col_route != src_route:
            return None
        return col_route or src_route

    def _writer_lock_held(self, child_id: str, locks: ProcLocksSnapshot | None) -> bool | None:
        locks_dir = self.state_dir / "thread-writer-locks"
        if _is_link_path(locks_dir):
            return None
        lock_path = locks_dir / f"{child_id}.lock"
        if _is_link_path(lock_path):
            return None
        if self._locks_unavailable() and locks is None:
            return None
        return lock_held(lock_path, locks)

    def _discover_descendants(
        self,
        owners: Iterable[str],
        threads: dict[str, dict],
        children_by_parent: dict[str, list[str]] | None = None,
    ) -> list[str]:
        """Discover spawned children and nested descendants of `owners` up to `_MAX_SPAWN_DEPTH`."""
        if children_by_parent is None:
            children_by_parent = {}
            for tid, row in threads.items():
                children_by_parent.setdefault(row["parent"], []).append(tid)
            for kids in children_by_parent.values():
                kids.sort()

        visited: set[str] = set()
        discovered: list[str] = []
        queue: deque[tuple[str, int, frozenset[str]]] = deque(
            (owner, 0, frozenset({owner})) for owner in owners
        )
        while queue:
            parent_id, depth, ancestors = queue.popleft()
            if depth >= _MAX_SPAWN_DEPTH:
                continue
            for child_id in children_by_parent.get(parent_id, ()):
                if child_id in ancestors or child_id in visited:
                    continue
                visited.add(child_id)
                discovered.append(child_id)
                queue.append((child_id, depth + 1, ancestors | {child_id}))
        discovered.sort()
        return discovered

    # -- public API -------------------------------------------------------------

    def _threads_index(self, reads: SourceReads) -> _ThreadIndex | None:
        """The spawned threads of the state database, read once per snapshot and kept while it is unchanged."""

        def load() -> _ThreadIndex | None:
            if _is_link_path(self.state_dir) or not self.state_dir.is_dir():
                return None
            db_path = _highest_numbered_sqlite(self.state_dir, _STATE_DB_RE)
            if db_path is None:
                return None
            stamp = db_change_stamp(db_path)
            key = ("codex-threads", str(self.state_dir))

            def build() -> _ThreadIndex | None:
                loaded = self._read_threads_table()
                return None if loaded is None else self._index_threads(*loaded)

            # The size limit on a snapshot copy decides whether the table can be read at all.
            limits = _MAX_SQLITE_SNAPSHOT_COPY_BYTES
            return reads.fresh(key, (str(db_path), stamp, limits) if stamp is not None else None, build)

        return reads.once(("codex-threads-index", str(self.state_dir)), load)

    def _shared_turns(
        self, reads: SourceReads, wanted: list[str]
    ) -> tuple[bool, dict[str, list[dict]]] | None:
        """The turn history of `wanted`, read once per snapshot and kept while its database is unchanged."""
        history = _highest_numbered_sqlite(self.state_dir, _HISTORY_DB_RE)
        stamp = db_change_stamp(history) if history is not None else None
        asked = hashlib.blake2b("\n".join(wanted).encode("utf-8", "backslashreplace"), digest_size=16).digest()
        key = ("codex-turn-rows", str(self.state_dir))

        def rows_unchanged_or_parsed(rows: list[tuple]) -> tuple[bool, dict[str, list[dict]]]:
            # The database changes with every turn of any thread, the rows of one thread far less: the
            # same rows read to the same turns, whichever state of the database they came from.
            groups: dict[tuple, list[tuple]] = {}
            for row in rows:
                groups.setdefault(row[:2], []).append(row)
            held = KEPT.get(key)
            prior = held[1] if held is not None and held[0] == "by-thread" else {}
            current: dict[tuple, tuple[list[tuple], dict[str, list[dict]]]] = {}
            by_thread: dict[str, list[dict]] = {}
            for ident, group in groups.items():
                was = prior.get(ident)
                if was is not None and was[0] == group:  # ids, statuses and times: no text to keep out
                    parsed = was[1]
                else:
                    parsed = self._turns_from_rows(group)[1]
                if any(tid in by_thread for tid in parsed):
                    return self._turns_from_rows(rows)  # two spellings of one thread id: read them together
                by_thread.update(parsed)
                current[ident] = (group, parsed)
            with _KEPT_LOCK:
                KEPT[key] = ("by-thread", current)
            return True, by_thread

        return reads.fresh(
            ("codex-turns", str(self.state_dir)),
            (str(history), stamp, asked, _MAX_SQLITE_SNAPSHOT_COPY_BYTES) if stamp is not None else None,
            lambda: self._read_turns_by_thread(wanted, parse=rows_unchanged_or_parsed),
        )

    def _index_threads(self, threads: dict[str, dict], cwd_by_tid: dict[str, str]) -> _ThreadIndex:
        children: dict[str, list[str]] = {}
        for tid, row in threads.items():
            children.setdefault(row["parent"], []).append(tid)
        for kids in children.values():
            kids.sort()
        by_cwd: dict[str, list[str]] = {}
        for tid in sorted(threads):
            cwd, valid_depth = self._effective_cwd(tid, threads, cwd_by_tid, include_root=True)
            if valid_depth and cwd is not None:
                by_cwd.setdefault(cwd, []).append(tid)
        return _ThreadIndex(threads, cwd_by_tid, children, by_cwd)

    def _select_threads(
        self,
        index: _ThreadIndex,
        owners: Iterable[str],
        project_root: Path | None,
        real: _RealPaths,
    ) -> list[str]:
        """The spawned threads one owner set and project root ask for, sorted."""
        selected: set[str] = set()
        owners = list(owners)
        if owners:
            for cid in self._discover_descendants(owners, index.threads, index.children):
                if project_root is not None:
                    sub_cwd, valid_depth = self._effective_cwd(
                        cid, index.threads, index.cwd_by_tid, include_root=False
                    )
                    if not valid_depth or (sub_cwd is not None and not real.inside(sub_cwd, project_root)):
                        continue
                selected.add(cid)
        if project_root is not None:
            for cwd, tids in index.by_cwd.items():
                if real.inside(cwd, project_root):
                    selected.update(tids)
        return sorted(selected)

    def _rollout_stamp(self, raw_path: str, reads: SourceReads) -> tuple | None:
        """The identity of a rollout file when it is plainly inside the state directory, else `None`.

        Each directory below the state directory and the file itself must be a real one (no symlink), the
        checks `_safe_file_within` makes; the directories are looked at once per snapshot. A path this
        cannot vouch for has no stamp, and is read through `_resolve_child_rollout_path` in full.
        """
        if not raw_path:
            return None
        if is_windows():
            root_clean = strip_win32_extended_prefix(str(self.state_dir))
            cand_raw = strip_win32_extended_prefix(raw_path)
            r_parts = PureWindowsPath(root_clean).parts
            p_cand = PureWindowsPath(cand_raw)
            if not p_cand.is_absolute():
                p_cand = PureWindowsPath(root_clean) / p_cand
            if ".." in p_cand.parts or not path_is_relative_to(str(p_cand), root_clean):
                return None
            rel_parts = p_cand.parts[len(r_parts) :]
            if not rel_parts:
                return None
            if not reads.once(("codex-root-ok", root_clean), lambda: not _is_link_path(self.state_dir) and self.state_dir.is_dir()):
                return None
            safe_dirs = reads.once(("codex-safe-dirs", root_clean), dict)
            current = self.state_dir
            *dirs, name = rel_parts
            for part in dirs:
                current = current / part
                key = str(current)
                ok = safe_dirs.get(key)
                if ok is None:
                    try:
                        st = os.lstat(current)
                    except OSError:
                        return None
                    ok = safe_dirs[key] = (not is_reparse_point(st) and stat.S_ISDIR(st.st_mode))
                if not ok:
                    return None
            return file_stamp(current / name)
        root = str(self.state_dir)
        candidate = raw_path if os.path.isabs(raw_path) else os.path.join(root, raw_path)
        candidate = os.path.normpath(candidate)
        if not candidate.startswith(root.rstrip(os.sep) + os.sep) or candidate != os.path.abspath(candidate):
            return None
        if not reads.once(("codex-root-ok", root), lambda: not self.state_dir.is_symlink() and self.state_dir.is_dir()):
            return None
        safe_dirs = reads.once(("codex-safe-dirs", root), dict)
        current = root.rstrip(os.sep)
        *dirs, name = candidate[len(current) + 1 :].split(os.sep)
        for part in dirs:
            current = current + os.sep + part
            ok = safe_dirs.get(current)
            if ok is None:
                try:
                    mode = os.lstat(current).st_mode
                except OSError:
                    return None
                ok = safe_dirs[current] = stat.S_ISDIR(mode)
            if not ok:
                return None
        return file_stamp(current + os.sep + name)

    def _inspect_rollout_shared(
        self, reads: SourceReads, raw_path: str, *, need_turn_state: bool, own_agent_path: str | None
    ) -> tuple[str, str | None, list[dict], bool]:
        """`_inspect_rollout`, reusing the result of an earlier snapshot while the rollout file is unchanged."""
        key = ("codex-rollout", str(self.state_dir), raw_path, need_turn_state, own_agent_path)
        return kept(  # type: ignore[return-value]
            key,
            self._rollout_stamp(raw_path, reads),
            lambda: self._inspect_rollout(
                raw_path, need_turn_state=need_turn_state, own_agent_path=own_agent_path
            ),
        )

    def _thread_event(
        self,
        child_id: str,
        thread: dict,
        db_turns: list[dict] | None,
        reads: SourceReads,
        scan_at: str,
    ) -> dict | None:
        """The event describing the current state of one spawned thread, or `None` when it has none."""
        token_state, token_route, rollout_turns, exact_rollout_seq = self._inspect_rollout_shared(
            reads,
            thread["rollout_path"],
            need_turn_state=not db_turns,
            own_agent_path=thread["col_agent_path"] or thread["src_agent_path"],
        )
        if db_turns:
            turn = _resolve_turn_sequence(db_turns, thread, exact_sequence=True)
        else:
            turn = _resolve_turn_sequence(rollout_turns, thread, exact_sequence=exact_rollout_seq)
        if turn is None:
            return None
        status = turn["status"]
        route_id = self._resolve_route_id(thread, token_state, token_route)
        parent_id = thread["parent"]
        model = thread["model"]
        turn_source = str(turn.get("source") or SOURCE_THREADS)
        turn_seq = turn.get("turn_seq")

        def event(kind: str, source: str, at: str, reason: str | None = None) -> dict:
            return agent_event(
                agent_id=child_id,
                owner_session_id=parent_id,
                event=kind,
                reason=reason,
                source=source,
                at=at,
                route_id=route_id,
                model=model,
                turn_seq=turn_seq,
            )

        if status in ("completed", "interrupted", "failed"):
            reason = "completed" if status == "completed" else ("killed" if status == "interrupted" else "failed")
            end_dt = turn["completed_dt"]
            return event("ended", turn_source, format_timestamp(end_dt) if end_dt is not None else scan_at, reason)
        if status != "inProgress":
            return None
        start_iso = format_timestamp(turn["started_dt"]) if turn["started_dt"] is not None else None
        if thread["archived"]:
            at = thread["archived_at"] or thread["updated_at"] or start_iso or scan_at
            return event("ended", SOURCE_THREADS, at, "killed")
        locks = (
            None
            if self._locks_unavailable()
            else reads.once(("proc-locks", str(self.proc_root)), lambda: read_proc_locks(self.proc_root))
        )
        held = self._writer_lock_held(child_id, locks)
        if held is None:
            return None
        if held:
            return event("started", SOURCE_THREADS, start_iso or thread["updated_at"] or thread["created_at"] or scan_at)
        owner_gone_dt = thread["updated_dt"]
        if turn["started_dt"] is not None and (owner_gone_dt is None or owner_gone_dt < turn["started_dt"]):
            owner_gone_dt = turn["started_dt"]
        at = format_timestamp(owner_gone_dt) if owner_gone_dt is not None else (thread["created_at"] or scan_at)
        return event("ended", SOURCE_LOCK, at, "owner_gone")

    # -- public API -------------------------------------------------------------

    def scan(
        self,
        owner_sessions: Iterable[str | dict],
        *,
        now: datetime | None = None,
        project_root: Path | None = None,
        reads: SourceReads | None = None,
    ) -> list[dict]:
        """Return `agroute-agent-event-v1` records for spawned Codex subagents of `owner_sessions`."""
        return self.scan_many([(owner_sessions, project_root)], now=now, reads=reads)[0]

    def scan_many(
        self,
        requests: Iterable[tuple[Iterable[str | dict], Path | None]],
        *,
        now: datetime | None = None,
        reads: SourceReads | None = None,
    ) -> list[list[dict]]:
        """`scan` for several `(owner_sessions, project_root)` requests that share one set of reads.

        The thread table, the turn history, the rollouts and the writer locks are each read once for
        all requests, and a thread asked for by several requests is worked out once. Each request gets
        what `scan` alone would return for it.
        """
        reads = reads if reads is not None else SourceReads()
        asked: list[tuple[dict[str, None], Path | None]] = []
        for owner_sessions, project_root in requests:
            owners: dict[str, None] = {}
            for session in owner_sessions or ():
                if isinstance(session, dict):
                    if session.get("host") not in (None, "codex"):
                        continue
                    session = session.get("session_id")
                if valid_thread_id(session):
                    owners[session] = None
            asked.append((owners, project_root))
        results: list[list[dict]] = [[] for _ in asked]
        active = [n for n, (owners, root) in enumerate(asked) if owners or root is not None]
        if not active:
            return results
        index = self._threads_index(reads)
        if index is None:
            return results

        real = reads.once(("codex-real-paths", str(self.state_dir)), _RealPaths)
        chosen: dict[int, list[str]] = {}
        for n in active:
            try:
                chosen[n] = self._select_threads(index, asked[n][0].keys(), asked[n][1], real)
            except Exception:
                chosen[n] = []  # one repository's unreadable path hides no other repository
        wanted = sorted({tid for tids in chosen.values() for tid in tids})
        if not wanted:
            return results

        turns_result = self._shared_turns(reads, wanted)
        if turns_result is None:
            return results
        _, turns_by_thread = turns_result

        scan_at = ScanTime(format_timestamp(now if now is not None else datetime.now(timezone.utc)))
        event_by_thread: dict[str, dict | None] = {}
        for child_id in wanted:
            try:
                event_by_thread[child_id] = self._thread_event(
                    child_id, index.threads[child_id], turns_by_thread.get(child_id), reads, scan_at
                )
            except Exception:
                event_by_thread[child_id] = None
        for n, tids in chosen.items():
            results[n] = [dict(event_by_thread[t]) for t in tids if event_by_thread.get(t) is not None]
        return results

    @staticmethod
    def _owners_set(owner_sessions: Iterable[str | dict] | None) -> dict[str, None]:
        owners: dict[str, None] = {}
        for session in owner_sessions or ():
            if isinstance(session, dict):
                if session.get("host") not in (None, "codex"):
                    continue
                session = session.get("session_id")
            if valid_thread_id(session) and session not in owners:
                owners[session] = None
        return owners

    def _live_threads(self, locks: ProcLocksSnapshot) -> set[str] | None:
        """The threads whose writer lock is held or cannot be told; `None` when the lock directory is unreadable."""
        locks_dir = self.state_dir / "thread-writer-locks"
        names = None if _is_link_path(locks_dir) else listing(locks_dir)
        if names is None:
            return None if os.path.lexists(locks_dir) else set()
        threads = {name[: -len(".lock")] for name in names if name.endswith(".lock")}
        return {tid for tid in threads if valid_thread_id(tid) and self._writer_lock_held(tid, locks) is not False}

    def _read_live_threads(self, live: set[str], owners: list[str]) -> tuple[dict[str, dict], dict[str, str]] | None:
        """`(spawned threads, cwd by thread)` of `live` threads, descendants of `owners`, and ancestors of both."""
        if _is_link_path(self.state_dir) or not self.state_dir.is_dir():
            return None
        db_path = _highest_numbered_sqlite(self.state_dir, _STATE_DB_RE)
        if db_path is None:
            return None

        def fetch(db: sqlite3.Connection) -> tuple[dict[str, dict], dict[str, str]] | None:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if not _REQUIRED_THREAD_COLUMNS <= columns:
                return None
            agent_path_expr = "typeof(agent_path), agent_path" if "agent_path" in columns else "'null', NULL"
            cwd_expr = "typeof(cwd), cwd" if "cwd" in columns else "'null', NULL"
            created_ms_expr = "created_at_ms" if "created_at_ms" in columns else "NULL"
            updated_ms_expr = "updated_at_ms" if "updated_at_ms" in columns else "NULL"
            archived_at_expr = "archived_at" if "archived_at" in columns else "NULL"
            db.text_factory = bytes
            select = (
                "SELECT typeof(id), id, typeof(rollout_path), rollout_path, "
                "created_at, updated_at, typeof(source), source, typeof(model), model, "
                f"archived, {agent_path_expr}, {cwd_expr}, {created_ms_expr}, {updated_ms_expr}, {archived_at_expr} "
                "FROM threads "
            )
            wanted = set(live) | set(owners)
            if owners:
                children: dict[str, list[str]] = {}
                for id_type, raw_id, source_type, raw_source in db.execute(
                    "SELECT typeof(id), id, typeof(source), source FROM threads "
                    "WHERE (source >= '{' AND source < '|') OR source < '!'"
                ):
                    try:
                        tid = _decode_db_text(id_type, raw_id)
                        spawn = _parse_spawn_source(_decode_db_text(source_type, raw_source))
                    except UnicodeDecodeError:
                        continue
                    if spawn is not None and valid_thread_id(tid) and spawn[0] != tid:
                        children.setdefault(spawn[0], []).append(tid)
                level = set(owners)
                for _ in range(_MAX_SPAWN_DEPTH):
                    level = {child for parent in level for child in children.get(parent, ())} - wanted
                    if not level:
                        break
                    wanted |= level
            threads: dict[str, dict] = {}
            cwd_by_tid: dict[str, str] = {}
            asked: set[str] = set()
            for _ in range(_MAX_SPAWN_DEPTH + 1):
                missing = sorted(wanted - asked)
                if not missing:
                    break
                asked |= wanted
                for start in range(0, len(missing), _SQLITE_TURN_QUERY_BATCH_SIZE):
                    batch = missing[start : start + _SQLITE_TURN_QUERY_BATCH_SIZE]
                    marks = ",".join("?" for _ in batch)
                    for row in db.execute(f"{select}WHERE id IN ({marks})", batch).fetchall():
                        parsed = _parse_thread_row(row)
                        if parsed is None:
                            continue
                        tid, cwd_val, thread = parsed
                        if cwd_val is not None:
                            cwd_by_tid[tid] = cwd_val
                        if thread is not None:
                            threads[tid] = thread
                            wanted.add(thread["parent"])
            return threads, cwd_by_tid

        return _query_sqlite_zero_write(db_path, fetch)

    def scan_live(
        self,
        requests: Iterable[tuple[Iterable[str | dict], Iterable[str | dict], Path | None]],
        *,
        now: datetime | None = None,
        reads: SourceReads | None = None,
    ) -> list[tuple[list[dict], set[str]]] | None:
        """`scan` for `(sessions, live_only, project_root)` requests, reading only threads that can matter.

        Reads the descendants of `sessions` and any thread with a held writer lock among descendants
        of `live_only` or inside `project_root`. Returns `None` when `/proc/locks` or
        `thread-writer-locks` cannot be read.
        """
        reads = reads if reads is not None else SourceReads()
        asked = [(self._owners_set(full), self._owners_set(live_only), root) for full, live_only, root in requests]
        if self._locks_unavailable():
            return None
        locks = reads.once(("proc-locks", str(self.proc_root)), lambda: read_proc_locks(self.proc_root))
        if locks is None:
            return None
        live = reads.once(("codex-live", str(self.state_dir)), lambda: self._live_threads(locks))
        if live is None:
            return None
        nothing: list[tuple[list[dict], set[str]]] = [([], set()) for _ in asked]
        owners = sorted({owner for full, _, _ in asked for owner in full})
        if not live and not owners:
            return nothing

        db_path = _highest_numbered_sqlite(self.state_dir, _STATE_DB_RE) if self.state_dir.is_dir() else None
        stamp = db_change_stamp(db_path) if db_path is not None else None
        part = reads.fresh(
            ("codex-live-rows", str(self.state_dir)),
            (str(db_path), stamp, tuple(owners), tuple(sorted(live)), _MAX_SQLITE_SNAPSHOT_COPY_BYTES)
            if stamp is not None
            else None,
            lambda: self._read_live_threads(live, owners),
        )
        index = None if part is None else self._index_threads(*part)
        if index is None:
            return nothing

        def ancestors(tid: str) -> list[str]:
            found = []
            for _ in range(_MAX_SPAWN_DEPTH):
                thread = index.threads.get(tid)
                if thread is None or thread["parent"] in found:
                    break
                tid = thread["parent"]
                found.append(tid)
            return found

        holders = set(live).union(*(ancestors(tid) for tid in live))
        real = reads.once(("codex-real-paths", str(self.state_dir)), _RealPaths)
        chosen: dict[int, list[str]] = {}
        for n, (full, live_only, root) in enumerate(asked):
            combined = [*full, *live_only]
            if not combined and root is None:
                continue
            try:
                tids = self._select_threads(index, combined, root, real)
            except Exception:
                tids = []
            chosen[n] = [tid for tid in tids if tid in live or any(owner in full for owner in ancestors(tid))]

        results: list[list[dict]] = [[] for _ in asked]
        wanted = sorted({tid for tids in chosen.values() for tid in tids})
        if wanted:
            turns_result = self._shared_turns(reads, wanted)
            if turns_result is not None:
                _, turns_by_thread = turns_result
                scan_at = ScanTime(format_timestamp(now if now is not None else datetime.now(timezone.utc)))
                event_by_thread: dict[str, dict | None] = {}
                for child_id in wanted:
                    try:
                        event_by_thread[child_id] = self._thread_event(
                            child_id, index.threads[child_id], turns_by_thread.get(child_id), reads, scan_at
                        )
                    except Exception:
                        event_by_thread[child_id] = None
                for n, tids in chosen.items():
                    results[n] = [dict(event_by_thread[t]) for t in tids if event_by_thread.get(t) is not None]
        return [(found, {owner for owner in live_only if owner in holders}) for found, (_, live_only, _) in zip(results, asked)]
