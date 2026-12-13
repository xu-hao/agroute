"""Deterministic tracking of Codex native subagents (`spawn_agent`) from runtime-written state.

Codex records runtime state for every spawned subagent thread without relying on model output:

- `state_<N>.sqlite` (`threads` table, highest numeric `<N>`): child thread `id`, `rollout_path`,
  `source` JSON (`{"subagent": {"thread_spawn": {"parent_thread_id": ..., "agent_path": ...}}}`),
  `agent_path`, `model`, `archived`, `created_at`, and `updated_at`, separating spawned workers
  from non-spawned side-agents (`{"subagent": {"other": "guardian"}}`);
- `thread_history_<N>.sqlite` (`thread_turns` table, latest turn by `rollout_ordinal` / `rowid`),
  with fallback to runtime `event_msg` lifecycle records (`task_started`, `task_complete`,
  `turn_aborted`) in the child's `rollout_path` JSONL when `thread_history_*.sqlite` is absent or
  has no row for the child;
- `thread-writer-locks/<thread_id>.lock`: `flock`ed by the live Codex process owning that thread
  and inspected read-only through `/proc/locks` (never by taking a lock).

Finished (`completed`), interrupted/aborted (`killed`), and failed (`failed`) turns end at their
turn timestamp even when an idle daemon tab still holds the writer lock. An open turn (`inProgress`
or unmatched `task_started`) is `killed` if `archived == 1`, `started` while its writer lock is
held, `owner_gone` when its writer lock is missing or unheld, and unknown (no event) when
`/proc/locks` cannot be read.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3

from .native_agy import _held_lock_keys
from .routes import AGENT_EVENT_FORMAT, ScanTime
from .validation import format_timestamp

STATE_DIR_ENV = "AGROUTE_CODEX_STATE_DIR"
CODEX_HOME_ENV = "CODEX_HOME"

SOURCE_THREADS = "state:codex-threads"
SOURCE_TURNS = "state:thread-turns"
SOURCE_ROLLOUT = "state:codex-rollout"
SOURCE_LOCK = "state:thread-writer-lock"

_STATE_DB_RE = re.compile(r"^state_(\d+)\.sqlite$")
_HISTORY_DB_RE = re.compile(r"^thread_history_(\d+)\.sqlite$")
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_TOKEN_LINE_RE = re.compile(r"^[ \t]*agroute-route:[ \t]*(route-[0-9a-f]{12})[ \t]*$", re.MULTILINE)
_LEAF_ROUTE_ID_RE = re.compile(r"(?<![0-9a-z])(route-[0-9a-f]{12})(?![0-9a-f])")
_LEAF_SUFFIX_RE = re.compile(r"_([0-9a-f]{12})$")
_DB_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$")

_REQUIRED_THREAD_COLUMNS = frozenset(
    {"id", "rollout_path", "created_at", "updated_at", "source", "model", "archived"}
)
_REQUIRED_TURN_COLUMNS = frozenset(
    {"thread_id", "rollout_ordinal", "status", "started_at", "completed_at"}
)
_TURN_STATUSES = frozenset({"inProgress", "completed", "interrupted", "failed"})

_MAX_SPAWN_DEPTH = 32
_LAUNCH_HEAD_LINES = 64
_LAUNCH_HEAD_BYTES = 1 << 20
_EPOCH_MS_THRESHOLD = 10**12


def default_state_dir() -> Path:
    """The Codex state directory (`$AGROUTE_CODEX_STATE_DIR`, else `$CODEX_HOME`, else `~/.codex`)."""
    for env_var in (STATE_DIR_ENV, CODEX_HOME_ENV):
        override = os.environ.get(env_var)
        if override:
            return Path(override)
    return Path.home() / ".codex"


def valid_thread_id(value: object) -> bool:
    """Return True when `value` is a safe Codex thread identifier."""
    return isinstance(value, str) and bool(_THREAD_ID_RE.match(value))


def agent_path_route_id(agent_path: object) -> str | None:
    """Extract `route-<12hex>` from the leaf segment of a Codex `agent_path`, if unambiguous.

    Matches either an explicit `route-<12hex>` token or the trailing `_<12hex>` suffix added by
    `CodexAdapter.tag_native_invocation` on the leaf task name, never inheriting a parent segment's
    route suffix onto an unlinked nested child.
    """
    if not isinstance(agent_path, str):
        return None
    stripped = agent_path.strip().rstrip("/")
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
) -> dict:
    """Build one `agroute-agent-event-v1` record for a Codex native subagent."""
    return {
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


def _iso_timestamp(value: object) -> str | None:
    """Normalize a positive Unix epoch (seconds or milliseconds) or ISO-8601 string to UTC ISO."""
    if type(value) in (int, float) and value > 0:
        seconds = float(value) / 1000.0 if value >= _EPOCH_MS_THRESHOLD else float(value)
        try:
            return format_timestamp(datetime.fromtimestamp(seconds, tz=timezone.utc))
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
        return _iso_timestamp(int(raw))
    match = _DB_TIME_RE.match(raw)
    if not match:
        return None
    day, clock, frac, zone = match.groups()
    micro = (frac or "0")[:6].ljust(6, "0")
    offset = "+00:00" if zone in (None, "Z") else zone
    try:
        parsed = datetime.fromisoformat(f"{day}T{clock}.{micro}{offset}")
        if parsed.year < 1970:
            return None
        return format_timestamp(parsed.astimezone(timezone.utc))
    except (ValueError, OverflowError):
        return None


def _highest_numbered_sqlite(directory: Path, pattern: re.Pattern[str]) -> Path | None:
    """Return the `<prefix>_<N>.sqlite` entry in `directory` with highest numeric `<N>`."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        return None
    best: tuple[int, str, Path] | None = None
    for entry in entries:
        match = pattern.match(entry.name)
        if match is None:
            continue
        candidate = (int(match.group(1)), entry.name, entry)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    return best[2] if best is not None else None


def _safe_file_within(path: Path, root: Path) -> bool:
    """Return True when `path` is a regular non-symlink file inside `root` with no symlinked components."""
    try:
        if root.is_symlink() or not root.is_dir():
            return False
        if path.is_symlink() or not path.is_file():
            return False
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
            if item.get("type") == "encrypted_content" or "encrypted_content" in item and "text" not in item:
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


class CodexNativeTracker:
    """Derive `agroute-agent-event-v1` records for Codex native subagents from runtime state."""

    def __init__(self, state_dir: Path | None = None, *, proc_root: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.proc_root = Path(proc_root) if proc_root is not None else Path("/proc")

    # -- SQLite & rollout readers ----------------------------------------------

    def _read_threads(self) -> dict[str, dict] | None:
        if self.state_dir.is_symlink() or not self.state_dir.is_dir():
            return None
        db_path = _highest_numbered_sqlite(self.state_dir, _STATE_DB_RE)
        if db_path is None or db_path.is_symlink() or not db_path.is_file():
            return None
        db = None
        try:
            db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if not _REQUIRED_THREAD_COLUMNS <= columns:
                return None
            has_agent_path = "agent_path" in columns
            has_created_ms = "created_at_ms" in columns
            has_updated_ms = "updated_at_ms" in columns
            has_archived_at = "archived_at" in columns

            agent_path_expr = "typeof(agent_path), agent_path" if has_agent_path else "'null', NULL"
            created_ms_expr = "created_at_ms" if has_created_ms else "NULL"
            updated_ms_expr = "updated_at_ms" if has_updated_ms else "NULL"
            archived_at_expr = "archived_at" if has_archived_at else "NULL"

            db.text_factory = bytes
            rows = db.execute(
                "SELECT typeof(id), id, typeof(rollout_path), rollout_path, "
                "created_at, updated_at, typeof(source), source, typeof(model), model, "
                f"archived, {agent_path_expr}, {created_ms_expr}, {updated_ms_expr}, {archived_at_expr} "
                "FROM threads"
            ).fetchall()
        except (sqlite3.Error, OSError):
            return None
        finally:
            if db is not None:
                db.close()

        threads: dict[str, dict] = {}
        for (
            id_t,
            raw_id,
            rp_t,
            raw_rp,
            created_at,
            updated_at,
            src_t,
            raw_src,
            model_t,
            raw_model,
            archived,
            ap_t,
            raw_ap,
            created_ms,
            updated_ms,
            archived_at,
        ) in rows:
            try:
                tid = _decode_db_text(id_t, raw_id)
                rollout_path = _decode_db_text(rp_t, raw_rp)
                source = _decode_db_text(src_t, raw_src)
                model = _decode_db_text(model_t, raw_model)
                col_agent_path = _decode_db_text(ap_t, raw_ap)
            except UnicodeDecodeError:
                continue
            archived_flag = _db_flag(archived)
            if not valid_thread_id(tid) or archived_flag is None or source is None:
                continue
            spawn = _parse_spawn_source(source)
            if spawn is None:
                continue
            parent_id, src_agent_path = spawn
            if parent_id == tid:
                continue
            threads[tid] = {
                "id": tid,
                "parent": parent_id,
                "rollout_path": rollout_path or "",
                "model": model if isinstance(model, str) and model else None,
                "archived": archived_flag,
                "col_agent_path": col_agent_path if isinstance(col_agent_path, str) and col_agent_path.strip() else None,
                "src_agent_path": src_agent_path,
                "created_at": _iso_timestamp(created_ms) or _iso_timestamp(created_at),
                "updated_at": _iso_timestamp(updated_ms) or _iso_timestamp(updated_at),
                "archived_at": _iso_timestamp(archived_at),
            }
        return threads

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

    def _read_latest_turns(self) -> tuple[bool, dict[str, dict]] | None:
        """Return `(history_present, {thread_id: latest_turn})` or `None` if a present history DB is invalid."""
        db_path = _highest_numbered_sqlite(self.state_dir, _HISTORY_DB_RE)
        if db_path is None:
            return False, {}
        if db_path.is_symlink() or not db_path.is_file():
            return None
        db = None
        try:
            db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
            columns = {row[1] for row in db.execute("PRAGMA table_info(thread_turns)")}
            if not _REQUIRED_TURN_COLUMNS <= columns:
                return None
            db.text_factory = bytes
            rows = db.execute(
                "SELECT typeof(thread_id), thread_id, rollout_ordinal, rowid, "
                "typeof(status), status, started_at, completed_at "
                "FROM thread_turns"
            ).fetchall()
        except (sqlite3.Error, OSError):
            return None
        finally:
            if db is not None:
                db.close()

        latest: dict[str, dict] = {}
        for tid_t, raw_tid, ordinal, rowid, status_t, raw_status, started_at, completed_at in rows:
            try:
                tid = _decode_db_text(tid_t, raw_tid)
                status = _decode_db_text(status_t, raw_status)
            except UnicodeDecodeError:
                continue
            if not valid_thread_id(tid) or type(rowid) is not int:
                continue
            ord_rank = ordinal if type(ordinal) is int else -1
            rank = (ord_rank, rowid)
            prev = latest.get(tid)
            if prev is None or rank >= prev["_rank"]:
                latest[tid] = {
                    "_rank": rank,
                    "status": status,
                    "started_at": _iso_timestamp(started_at),
                    "completed_at": _iso_timestamp(completed_at),
                    "source": SOURCE_TURNS,
                }
        for entry in latest.values():
            entry.pop("_rank", None)
        return True, latest

    def _inspect_rollout(
        self, raw_path: str, *, need_turn_state: bool, own_agent_path: str | None = None
    ) -> tuple[str, str | None, dict | None]:
        """Inspect a child's rollout JSONL for launch `route_id` token and optional turn lifecycle fallback.

        Returns `(token_state, token_route_id, turn_dict)` where `token_state` is `"unique"`,
        `"ambiguous"`, or `"absent"`.
        """
        path = self._resolve_child_rollout_path(raw_path)
        if path is None:
            return "absent", None, None

        start_ordinal = 0
        in_launch = True
        launch_lines = 0
        launch_bytes = 0
        tokens: set[str] = set()
        turn_starts = 0
        current_started_at: str | None = None
        latest_turn: dict | None = None

        try:
            with path.open("rb") as handle:
                for index, raw in enumerate(handle):
                    if index == 0:
                        try:
                            first = json.loads(raw)
                        except ValueError:
                            first = None
                        if isinstance(first, dict) and first.get("type") == "session_meta":
                            pl = first.get("payload")
                            if isinstance(pl, dict):
                                ord_val = pl.get("subagent_history_start_ordinal")
                                if type(ord_val) is int and ord_val > 0:
                                    start_ordinal = ord_val
                            continue
                    if index < start_ordinal:
                        continue
                    if not in_launch and not need_turn_state:
                        break
                    if not in_launch and b"event_msg" not in raw:
                        continue
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue

                    rtype = record.get("type")
                    payload = record.get("payload")
                    pl = payload if isinstance(payload, dict) else {}
                    rec_ts = _iso_timestamp(record.get("timestamp"))

                    if rtype == "event_msg":
                        etype = pl.get("type")
                        if etype == "task_started":
                            turn_starts += 1
                            if turn_starts > 1:
                                in_launch = False
                            started_iso = rec_ts or _iso_timestamp(pl.get("started_at"))
                            current_started_at = started_iso
                            latest_turn = {
                                "status": "inProgress",
                                "started_at": started_iso,
                                "completed_at": None,
                                "source": SOURCE_ROLLOUT,
                            }
                        elif etype == "task_complete":
                            in_launch = False
                            started_iso = _iso_timestamp(pl.get("started_at")) or current_started_at
                            completed_iso = rec_ts or _iso_timestamp(pl.get("completed_at")) or started_iso
                            latest_turn = {
                                "status": "completed",
                                "started_at": started_iso,
                                "completed_at": completed_iso,
                                "source": SOURCE_ROLLOUT,
                            }
                        elif etype == "turn_aborted":
                            in_launch = False
                            started_iso = _iso_timestamp(pl.get("started_at")) or current_started_at
                            completed_iso = rec_ts or _iso_timestamp(pl.get("completed_at")) or started_iso
                            latest_turn = {
                                "status": "interrupted",
                                "started_at": started_iso,
                                "completed_at": completed_iso,
                                "source": SOURCE_ROLLOUT,
                            }
                        elif etype in ("task_failed", "turn_failed"):
                            in_launch = False
                            started_iso = _iso_timestamp(pl.get("started_at")) or current_started_at
                            completed_iso = rec_ts or _iso_timestamp(pl.get("completed_at")) or started_iso
                            latest_turn = {
                                "status": "failed",
                                "started_at": started_iso,
                                "completed_at": completed_iso,
                                "source": SOURCE_ROLLOUT,
                            }

                    if not in_launch:
                        continue

                    launch_lines += 1
                    launch_bytes += len(raw)
                    if launch_lines > _LAUNCH_HEAD_LINES or launch_bytes > _LAUNCH_HEAD_BYTES:
                        in_launch = False
                        continue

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
                        continue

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
        except OSError:
            return "absent", None, None

        if len(tokens) == 1:
            return "unique", next(iter(tokens)), latest_turn
        if len(tokens) > 1:
            return "ambiguous", None, latest_turn
        return "absent", None, latest_turn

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

    def _writer_lock_held(self, child_id: str, locks: tuple[set[tuple[int, int, int]], set[int]]) -> bool | None:
        """Return True if held, False if missing/unheld, or None if the lock path is a symlink."""
        locks_dir = self.state_dir / "thread-writer-locks"
        if locks_dir.is_symlink():
            return None
        lock_path = locks_dir / f"{child_id}.lock"
        if lock_path.is_symlink():
            return None
        try:
            st = lock_path.stat()
        except FileNotFoundError:
            return False
        except OSError:
            return None
        keys, inodes = locks
        if (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino) in keys:
            return True
        # Btrfs subvolumes can report a different device in `stat()` than in `/proc/locks`.
        same_device = any((k[0], k[1]) == (os.major(st.st_dev), os.minor(st.st_dev)) for k in keys)
        return not same_device and st.st_ino in inodes

    def _discover_descendants(self, owners: Iterable[str], threads: dict[str, dict]) -> list[str]:
        """Discover spawned children and nested descendants of `owners` up to `_MAX_SPAWN_DEPTH`."""
        children_by_parent: dict[str, list[str]] = {}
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

    def scan(self, owner_sessions: Iterable[str | dict], *, now: datetime | None = None) -> list[dict]:
        """Return `agroute-agent-event-v1` records for spawned Codex subagents of `owner_sessions`."""
        owners: dict[str, None] = {}
        for session in owner_sessions or ():
            if isinstance(session, dict):
                if session.get("host") not in (None, "codex"):
                    continue
                session = session.get("session_id")
            if valid_thread_id(session):
                owners[session] = None
        if not owners:
            return []

        threads = self._read_threads()
        if threads is None:
            return []
        turns_result = self._read_latest_turns()
        if turns_result is None:
            return []
        _, turns_by_thread = turns_result

        descendants = self._discover_descendants(owners.keys(), threads)
        if not descendants:
            return []

        scan_at = ScanTime(format_timestamp(now if now is not None else datetime.now(timezone.utc)))
        locks: tuple[set[tuple[int, int, int]], set[int]] | None = None
        locks_loaded = False
        events: list[dict] = []

        for child_id in descendants:
            thread = threads[child_id]
            db_turn = turns_by_thread.get(child_id)
            token_state, token_route, rollout_turn = self._inspect_rollout(
                thread["rollout_path"],
                need_turn_state=db_turn is None,
                own_agent_path=thread["col_agent_path"] or thread["src_agent_path"],
            )
            turn = db_turn if db_turn is not None else rollout_turn
            if turn is None:
                continue
            status = turn.get("status")
            if status not in _TURN_STATUSES:
                continue

            route_id = self._resolve_route_id(thread, token_state, token_route)
            parent_id = thread["parent"]
            model = thread["model"]
            turn_source = str(turn.get("source") or SOURCE_THREADS)

            if status == "completed":
                at = turn.get("completed_at") or turn.get("started_at") or thread["updated_at"] or thread["created_at"] or scan_at
                events.append(
                    agent_event(
                        agent_id=child_id,
                        owner_session_id=parent_id,
                        event="ended",
                        reason="completed",
                        source=turn_source,
                        at=at,
                        route_id=route_id,
                        model=model,
                    )
                )
            elif status == "interrupted":
                at = turn.get("completed_at") or turn.get("started_at") or thread["updated_at"] or thread["created_at"] or scan_at
                events.append(
                    agent_event(
                        agent_id=child_id,
                        owner_session_id=parent_id,
                        event="ended",
                        reason="killed",
                        source=turn_source,
                        at=at,
                        route_id=route_id,
                        model=model,
                    )
                )
            elif status == "failed":
                at = turn.get("completed_at") or turn.get("started_at") or thread["updated_at"] or thread["created_at"] or scan_at
                events.append(
                    agent_event(
                        agent_id=child_id,
                        owner_session_id=parent_id,
                        event="ended",
                        reason="failed",
                        source=turn_source,
                        at=at,
                        route_id=route_id,
                        model=model,
                    )
                )
            elif status == "inProgress":
                if thread["archived"]:
                    at = thread["archived_at"] or thread["updated_at"] or turn.get("started_at") or scan_at
                    events.append(
                        agent_event(
                            agent_id=child_id,
                            owner_session_id=parent_id,
                            event="ended",
                            reason="killed",
                            source=SOURCE_THREADS,
                            at=at,
                            route_id=route_id,
                            model=model,
                        )
                    )
                    continue
                if not locks_loaded:
                    locks = _held_lock_keys(self.proc_root)
                    locks_loaded = True
                if locks is None:
                    continue
                held = self._writer_lock_held(child_id, locks)
                if held is None:
                    continue
                if held:
                    at = turn.get("started_at") or thread["updated_at"] or thread["created_at"] or scan_at
                    events.append(
                        agent_event(
                            agent_id=child_id,
                            owner_session_id=parent_id,
                            event="started",
                            source=SOURCE_THREADS,
                            at=at,
                            route_id=route_id,
                            model=model,
                        )
                    )
                else:
                    at = thread["updated_at"] or turn.get("started_at") or thread["created_at"] or scan_at
                    events.append(
                        agent_event(
                            agent_id=child_id,
                            owner_session_id=parent_id,
                            event="ended",
                            reason="owner_gone",
                            source=SOURCE_LOCK,
                            at=at,
                            route_id=route_id,
                            model=model,
                        )
                    )

        return events
