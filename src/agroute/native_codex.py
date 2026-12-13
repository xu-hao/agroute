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
  and inspected read-only through `/proc/locks` and `/proc/<pid>/fdinfo` (never by taking a lock).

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
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import BinaryIO, TypeVar

from .routes import AGENT_EVENT_FORMAT, ScanTime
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
_LAUNCH_HEAD_LINES = 64
_LAUNCH_HEAD_BYTES = 512 * 1024
_MAX_FORK_SKIP_BYTES = 1024 * 1024
_ROLLOUT_TAIL_BYTES = 1024 * 1024
_MAX_LINE_BYTES = 256 * 1024
_SKIP_CHUNK_BYTES = 64 * 1024
_PROC_LOCKS_READ_CHUNK_BYTES = 64 * 1024
_PROC_LOCKS_ATOMIC_SINGLE_READ_MAX = 3584
_MAX_PROC_LOCKS_BYTES = 4 << 20
_EPOCH_MS_THRESHOLD = 10**12

_NON_CODEX_PRIVILEGED_DAEMONS = frozenset(
    {
        "systemd",
        "(sd-pam)",
        "sshd",
        "gpg-agent",
        "ssh-agent",
        "dbus-daemon",
        "polkitd",
    }
)


def _parse_lock_line_key(line: str) -> tuple[int, int, int] | None:
    """Extract `(major, minor, inode)` from a `/proc/locks` or `fdinfo` `lock:` line."""
    for field in line.split():
        parts = field.split(":")
        if len(parts) != 3:
            continue
        try:
            return (int(parts[0], 16), int(parts[1], 16), int(parts[2]))
        except ValueError:
            continue
    return None


def _proc_state_and_names(pid_dir: Path) -> tuple[str, set[str]]:
    """Return `(task_state, lowercased_names)` for `<proc_root>/<pid>` if readable."""
    state = ""
    names: set[str] = set()
    try:
        raw_stat = (pid_dir / "stat").read_text(encoding="utf-8", errors="replace")
        lp = raw_stat.find("(")
        rp = raw_stat.rfind(")")
        if 0 <= lp < rp:
            comm_stat = raw_stat[lp + 1 : rp].strip().lower()
            if comm_stat:
                names.add(comm_stat)
            rest = raw_stat[rp + 1 :].split()
            if rest:
                state = rest[0]
    except OSError:
        pass
    try:
        comm = (pid_dir / "comm").read_text(encoding="utf-8", errors="replace").strip().lower()
        if comm:
            names.add(comm)
    except OSError:
        pass
    try:
        raw_cmd = (pid_dir / "cmdline").read_bytes()
        if raw_cmd:
            first_arg = raw_cmd.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if first_arg:
                base = os.path.basename(first_arg).lower()
                if base:
                    names.add(base)
                tok0 = os.path.basename(first_arg.split()[0].rstrip(":")).lower()
                if tok0:
                    names.add(tok0)
    except OSError:
        pass
    return state, names


def _read_norm_proc_text(path: Path) -> str | None:
    try:
        return " ".join(path.read_text(encoding="utf-8", errors="replace").split())
    except OSError:
        return None


class _ProcFdLockIndex:
    """Read-only per-scan `<proc_root>/<pid>/fd` + `fdinfo/<fd>` lock verifier immune to `/proc/locks` churn."""

    def __init__(
        self,
        *,
        my_uid: int | None,
        fds_by_dev_ino: dict[tuple[int, int], list[tuple[Path, str]]],
        inspected_any_pid: bool,
        unreadable_candidate: bool,
    ) -> None:
        self.my_uid = my_uid
        self.fds_by_dev_ino = fds_by_dev_ino
        self.inspected_any_pid = inspected_any_pid
        self.unreadable_candidate = unreadable_candidate

    @classmethod
    def build(cls, proc_root: Path) -> _ProcFdLockIndex:
        my_uid = os.geteuid() if hasattr(os, "geteuid") else None
        fds_by_dev_ino: dict[tuple[int, int], list[tuple[Path, str]]] = {}
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            return cls(
                my_uid=my_uid,
                fds_by_dev_ino=fds_by_dev_ino,
                inspected_any_pid=False,
                unreadable_candidate=True,
            )

        self_uid_map = _read_norm_proc_text(proc_root / "self" / "uid_map")
        in_child_user_ns = self_uid_map is not None and self_uid_map != "0 0 4294967295"
        self_cgroup = _read_norm_proc_text(proc_root / "self" / "cgroup") if in_child_user_ns else None

        def is_foreign_container(pid_dir: Path) -> bool:
            if not in_child_user_ns:
                return False
            p_uid_map = _read_norm_proc_text(pid_dir / "uid_map")
            if p_uid_map is not None and p_uid_map != self_uid_map:
                return True
            if self_cgroup is not None:
                p_cgroup = _read_norm_proc_text(pid_dir / "cgroup")
                if p_cgroup is not None and p_cgroup != self_cgroup:
                    return True
            return False

        inspected_any_pid = False
        unreadable_candidate = False

        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                pid_st = entry.stat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                unreadable_candidate = True
                continue
            if my_uid is not None and my_uid != 0 and pid_st.st_uid != my_uid:
                continue

            state, names = _proc_state_and_names(entry)
            if state in ("Z", "X"):
                # Kernel `exit_files()` closes all FDs and releases flocks before `EXIT_ZOMBIE`.
                continue

            is_non_codex_daemon = (
                bool(names)
                and not any("codex" in name for name in names)
                and bool(names & _NON_CODEX_PRIVILEGED_DAEMONS)
            )
            candidate_if_unreadable = not is_non_codex_daemon

            fd_dir = entry / "fd"
            try:
                fd_names = os.listdir(fd_dir)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                if candidate_if_unreadable and not is_foreign_container(entry):
                    unreadable_candidate = True
                continue

            inspected_any_pid = True
            for fd_name in fd_names:
                fd_link = fd_dir / fd_name
                try:
                    target = os.readlink(fd_link)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    if candidate_if_unreadable and not is_foreign_container(entry):
                        unreadable_candidate = True
                    continue
                if target.startswith(("socket:", "pipe:", "anon_inode:", "/dev/")):
                    continue
                try:
                    fd_st = fd_link.stat()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    if candidate_if_unreadable and not is_foreign_container(entry):
                        unreadable_candidate = True
                    continue
                fds_by_dev_ino.setdefault((fd_st.st_dev, fd_st.st_ino), []).append((entry, fd_name))

        return cls(
            my_uid=my_uid,
            fds_by_dev_ino=fds_by_dev_ino,
            inspected_any_pid=inspected_any_pid,
            unreadable_candidate=unreadable_candidate,
        )

    def confirm_lock_held(self, st: os.stat_result) -> bool | None:
        if self.my_uid is not None and self.my_uid != 0 and st.st_uid != self.my_uid:
            return None
        want_key = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        want_ino = st.st_ino
        fdinfo_error = False

        for pid_dir, fd_name in self.fds_by_dev_ino.get((st.st_dev, st.st_ino), ()):
            fdinfo_path = pid_dir / "fdinfo" / fd_name
            try:
                fdinfo_text = fdinfo_path.read_text(encoding="ascii", errors="replace")
            except (FileNotFoundError, ProcessLookupError):
                if os.path.lexists(pid_dir / "fd" / fd_name):
                    fdinfo_error = True
                continue
            except OSError:
                fdinfo_error = True
                continue

            for line in fdinfo_text.splitlines():
                if not line.startswith("lock:"):
                    continue
                key = _parse_lock_line_key(line)
                if key is not None and (key == want_key or key[2] == want_ino):
                    return True

        if fdinfo_error or self.unreadable_candidate or not self.inspected_any_pid:
            return None
        return False


class _ProcLocksSnapshot:
    """Observed `<proc_root>/locks` keys with lazy `<proc_root>/<pid>/fdinfo` absence verification."""

    def __init__(
        self,
        proc_root: Path,
        keys: set[tuple[int, int, int]],
        inodes: set[int],
        *,
        single_atomic_read: bool,
    ) -> None:
        self.proc_root = proc_root
        self.keys = keys
        self.inodes = inodes
        self.single_atomic_read = single_atomic_read
        self._fd_index: _ProcFdLockIndex | None = None

    def confirm_via_fdinfo(self, st: os.stat_result) -> bool | None:
        if self._fd_index is None:
            self._fd_index = _ProcFdLockIndex.build(self.proc_root)
        return self._fd_index.confirm_lock_held(st)


def _held_lock_keys(proc_root: Path) -> _ProcLocksSnapshot | None:
    """Read `<proc_root>/locks` up to `_MAX_PROC_LOCKS_BYTES`, or `None` if unreadable/truncated."""
    locks_path = proc_root / "locks"
    fd = -1
    chunk_count = 0
    total_bytes = 0
    chunks: list[bytes] = []
    try:
        fd = os.open(locks_path, os.O_RDONLY)
        while True:
            chunk = os.read(fd, _PROC_LOCKS_READ_CHUNK_BYTES)
            if not chunk:
                break
            chunk_count += 1
            total_bytes += len(chunk)
            if total_bytes > _MAX_PROC_LOCKS_BYTES:
                return None
            chunks.append(chunk)
        text = b"".join(chunks).decode("ascii", errors="replace")
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    keys: set[tuple[int, int, int]] = set()
    inodes: set[int] = set()
    for line in text.splitlines():
        key = _parse_lock_line_key(line)
        if key is not None:
            keys.add(key)
            inodes.add(key[2])
    single_atomic_read = chunk_count == 0 or (
        chunk_count == 1 and total_bytes <= _PROC_LOCKS_ATOMIC_SINGLE_READ_MAX
    )
    return _ProcLocksSnapshot(proc_root, keys, inodes, single_atomic_read=single_atomic_read)


def default_state_dir() -> Path:
    """The Codex state directory (`$AGROUTE_CODEX_STATE_DIR`, else `$CODEX_HOME`, else `~/.codex`)."""
    for env_var in (STATE_DIR_ENV, CODEX_HOME_ENV):
        override = os.environ.get(env_var)
        if override:
            return Path(override)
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


def _file_version_stamp(path: Path, *, head_bytes: int, tail_bytes: int = 0) -> tuple[object, ...] | None:
    """Capture `(dev, ino, size, mtime_ns, head, tail)` of a regular non-symlink file."""
    if path.is_symlink() or not path.is_file():
        return None
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        st = os.fstat(fd)
        head = os.read(fd, head_bytes) if head_bytes > 0 else b""
        tail = b""
        if tail_bytes > 0 and st.st_size > 0:
            os.lseek(fd, max(0, st.st_size - tail_bytes), os.SEEK_SET)
            tail = os.read(fd, tail_bytes)
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, head, tail)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _sqlite_state_fingerprint(
    db_path: Path,
) -> tuple[tuple[object, ...], list[tuple[str, Path]]] | None:
    """Capture a consistency stamp for `db_path` + its `-wal`/`-journal` sidecars."""
    db_stamp = _file_version_stamp(db_path, head_bytes=100)
    if db_stamp is None:
        return None
    active_sidecars: list[tuple[str, Path]] = []
    sidecar_stamps: list[tuple[str, tuple[object, ...] | None]] = []
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.is_symlink():
            return None
        if suffix not in ("-wal", "-journal"):
            continue
        try:
            exists = sidecar.is_file()
        except OSError:
            return None
        if not exists:
            sidecar_stamps.append((suffix, None))
            continue
        stamp = _file_version_stamp(sidecar, head_bytes=32, tail_bytes=24)
        if stamp is None:
            return None
        size = stamp[2]
        if isinstance(size, int) and size > 0:
            active_sidecars.append((suffix, sidecar))
            sidecar_stamps.append((suffix, stamp))
        else:
            sidecar_stamps.append((suffix, None))
    return (db_stamp, tuple(sidecar_stamps)), active_sidecars


def _query_sqlite_zero_write(
    db_path: Path, query_fn: Callable[[sqlite3.Connection], T | None]
) -> T | None:
    """Query `db_path` with zero writes to `db_path.parent` and optimistic snapshot verification.

    Verifies that main-DB and WAL/journal headers, sizes, inodes, and frame tails remain unchanged
    across the read or copy, retrying up to `_MAX_SQLITE_SNAPSHOT_ATTEMPTS` on concurrent
    checkpoints/writes and returning `None` rather than a torn cross-checkpoint view.
    """
    for _ in range(_MAX_SQLITE_SNAPSHOT_ATTEMPTS):
        pre = _sqlite_state_fingerprint(db_path)
        if pre is None:
            return None
        pre_stamp, active_sidecars = pre

        if not active_sidecars:
            con: sqlite3.Connection | None = None
            try:
                con = sqlite3.connect(
                    f"{db_path.resolve().as_uri()}?mode=ro&immutable=1",
                    uri=True,
                    timeout=2.0,
                )
                result = query_fn(con)
            except (sqlite3.Error, OSError):
                return None
            finally:
                if con is not None:
                    con.close()
            post = _sqlite_state_fingerprint(db_path)
            if post is None:
                return None
            if post[0] == pre_stamp:
                return result
            continue

        with tempfile.TemporaryDirectory(prefix="agroute-codex-ro-") as tmp_dir:
            snap_db = Path(tmp_dir) / db_path.name
            con = None
            try:
                shutil.copyfile(db_path, snap_db)
                for suffix, sidecar in active_sidecars:
                    shutil.copyfile(sidecar, Path(tmp_dir) / (db_path.name + suffix))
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
                con = sqlite3.connect(f"{snap_db.as_uri()}?mode=ro", uri=True, timeout=2.0)
                return query_fn(con)
            except (sqlite3.Error, OSError):
                return None
            finally:
                if con is not None:
                    con.close()
    return None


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


def _cwd_matches_project(cwd_str: str, project_root: Path) -> bool:
    """Return True when `cwd_str` resolves canonically inside or equal to `project_root`."""
    raw = cwd_str.strip()
    if not raw or not os.path.isabs(raw):
        return False
    try:
        proj_real = Path(os.path.realpath(project_root))
        cwd_real = Path(os.path.realpath(raw))
        return cwd_real.is_relative_to(proj_real)
    except (OSError, ValueError):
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


class CodexNativeTracker:
    """Derive `agroute-agent-event-v1` records for Codex native subagents from runtime state."""

    supports_project_root = True

    def __init__(self, state_dir: Path | None = None, *, proc_root: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.proc_root = Path(proc_root) if proc_root is not None else Path("/proc")

    # -- SQLite & rollout readers ----------------------------------------------

    def _read_threads_table(self) -> tuple[dict[str, dict], dict[str, str]] | None:
        """Return `(spawned_threads, cwd_by_thread_id)` from highest numeric `state_<N>.sqlite`."""
        if self.state_dir.is_symlink() or not self.state_dir.is_dir():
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

        threads: dict[str, dict] = {}
        cwd_by_tid: dict[str, str] = {}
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
            cwd_t,
            raw_cwd,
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
                cwd_val = _decode_db_text(cwd_t, raw_cwd)
            except UnicodeDecodeError:
                continue
            archived_flag = _db_flag(archived)
            if not valid_thread_id(tid) or archived_flag is None or source is None:
                continue
            if isinstance(cwd_val, str) and cwd_val.strip():
                cwd_by_tid[tid] = cwd_val.strip()
            spawn = _parse_spawn_source(source)
            if spawn is None:
                continue
            parent_id, src_agent_path = spawn
            if parent_id == tid:
                continue
            created_dt = _parse_dt(created_ms) or _parse_dt(created_at)
            updated_dt = _parse_dt(updated_ms) or _parse_dt(updated_at)
            archived_dt = _parse_dt(archived_at)
            threads[tid] = {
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

    def _discover_project_threads(
        self, project_root: Path, threads: dict[str, dict], cwd_by_tid: dict[str, str]
    ) -> list[str]:
        """Discover spawned threads whose effective canonical `cwd` lies inside `project_root`."""
        matched: list[str] = []
        for tid in sorted(threads):
            eff_cwd, valid_depth = self._effective_cwd(
                tid, threads, cwd_by_tid, include_root=True
            )
            if valid_depth and eff_cwd is not None and _cwd_matches_project(eff_cwd, project_root):
                matched.append(tid)
        return matched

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

    def _read_turns_by_thread(self) -> tuple[bool, dict[str, list[dict]]] | None:
        """Return `(history_present, {thread_id: ordered_turns})` or `None` if a present DB is invalid."""
        db_path = _highest_numbered_sqlite(self.state_dir, _HISTORY_DB_RE)
        if db_path is None:
            return False, {}

        def fetch_rows(db: sqlite3.Connection) -> list[tuple] | None:
            columns = {row[1] for row in db.execute("PRAGMA table_info(thread_turns)")}
            if not _REQUIRED_TURN_COLUMNS <= columns:
                return None
            turn_id_expr = "typeof(turn_id), turn_id" if "turn_id" in columns else "'null', NULL"
            db.text_factory = bytes
            return db.execute(
                "SELECT typeof(thread_id), thread_id, rollout_ordinal, rowid, "
                f"typeof(status), status, started_at, completed_at, {turn_id_expr} "
                "FROM thread_turns"
            ).fetchall()

        rows = _query_sqlite_zero_write(db_path, fetch_rows)
        if rows is None:
            return None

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
            with path.open("rb") as handle:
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

    @staticmethod
    def _matches_snapshot(st: os.stat_result, locks: _ProcLocksSnapshot) -> bool:
        key = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        if key in locks.keys:
            return True
        # Btrfs subvolumes can report a different device in `stat()` than in `/proc/locks`.
        same_device = any((k[0], k[1]) == (key[0], key[1]) for k in locks.keys)
        return not same_device and st.st_ino in locks.inodes

    def _writer_lock_held(self, child_id: str, locks: _ProcLocksSnapshot) -> bool | None:
        """Return True if held, False if reliably absent/unheld, or None if unknown."""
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
        if self._matches_snapshot(st, locks):
            return True
        if locks.single_atomic_read:
            return False
        return locks.confirm_via_fdinfo(st)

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

    def scan(
        self,
        owner_sessions: Iterable[str | dict],
        *,
        now: datetime | None = None,
        project_root: Path | None = None,
    ) -> list[dict]:
        """Return `agroute-agent-event-v1` records for spawned Codex subagents of `owner_sessions`."""
        owners: dict[str, None] = {}
        for session in owner_sessions or ():
            if isinstance(session, dict):
                if session.get("host") not in (None, "codex"):
                    continue
                session = session.get("session_id")
            if valid_thread_id(session):
                owners[session] = None
        if not owners and project_root is None:
            return []

        loaded = self._read_threads_table()
        if loaded is None:
            return []
        threads, cwd_by_tid = loaded
        turns_result = self._read_turns_by_thread()
        if turns_result is None:
            return []
        _, turns_by_thread = turns_result

        descendants_set: set[str] = set()
        if owners:
            for cid in self._discover_descendants(owners.keys(), threads):
                if project_root is not None:
                    sub_cwd, valid_depth = self._effective_cwd(
                        cid, threads, cwd_by_tid, include_root=False
                    )
                    if not valid_depth or (
                        sub_cwd is not None and not _cwd_matches_project(sub_cwd, project_root)
                    ):
                        continue
                descendants_set.add(cid)
        if project_root is not None:
            descendants_set.update(self._discover_project_threads(project_root, threads, cwd_by_tid))
        descendants = sorted(descendants_set)
        if not descendants:
            return []

        scan_at = ScanTime(format_timestamp(now if now is not None else datetime.now(timezone.utc)))
        locks: _ProcLocksSnapshot | None = None
        locks_loaded = False
        events: list[dict] = []

        for child_id in descendants:
            thread = threads[child_id]
            db_turns = turns_by_thread.get(child_id)
            token_state, token_route, rollout_turns, exact_rollout_seq = self._inspect_rollout(
                thread["rollout_path"],
                need_turn_state=not db_turns,
                own_agent_path=thread["col_agent_path"] or thread["src_agent_path"],
            )
            if db_turns:
                turn = _resolve_turn_sequence(db_turns, thread, exact_sequence=True)
            else:
                turn = _resolve_turn_sequence(
                    rollout_turns, thread, exact_sequence=exact_rollout_seq
                )
            if turn is None:
                continue
            status = turn["status"]
            route_id = self._resolve_route_id(thread, token_state, token_route)
            parent_id = thread["parent"]
            model = thread["model"]
            turn_source = str(turn.get("source") or SOURCE_THREADS)
            turn_seq = turn.get("turn_seq")

            if status in ("completed", "interrupted", "failed"):
                reason = "completed" if status == "completed" else ("killed" if status == "interrupted" else "failed")
                end_dt = turn["completed_dt"]
                at: str = format_timestamp(end_dt) if end_dt is not None else scan_at
                events.append(
                    agent_event(
                        agent_id=child_id,
                        owner_session_id=parent_id,
                        event="ended",
                        reason=reason,
                        source=turn_source,
                        at=at,
                        route_id=route_id,
                        model=model,
                        turn_seq=turn_seq,
                    )
                )
            elif status == "inProgress":
                start_iso = format_timestamp(turn["started_dt"]) if turn["started_dt"] is not None else None
                if thread["archived"]:
                    at = thread["archived_at"] or thread["updated_at"] or start_iso or scan_at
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
                            turn_seq=turn_seq,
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
                    at = start_iso or thread["updated_at"] or thread["created_at"] or scan_at
                    events.append(
                        agent_event(
                            agent_id=child_id,
                            owner_session_id=parent_id,
                            event="started",
                            source=SOURCE_THREADS,
                            at=at,
                            route_id=route_id,
                            model=model,
                            turn_seq=turn_seq,
                        )
                    )
                else:
                    owner_gone_dt = thread["updated_dt"]
                    if turn["started_dt"] is not None and (
                        owner_gone_dt is None or owner_gone_dt < turn["started_dt"]
                    ):
                        owner_gone_dt = turn["started_dt"]
                    at = (
                        format_timestamp(owner_gone_dt)
                        if owner_gone_dt is not None
                        else (thread["created_at"] or scan_at)
                    )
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
                            turn_seq=turn_seq,
                        )
                    )

        return events
