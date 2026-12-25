"""Lossless SQLite route events, their typed index, and cross-process howhard decision-summary caching.

SQLite's immediate transactions serialize writes and cache misses. The default
rollback journal also permits read-only access without writable WAL sidecars.

`route_events` is the authoritative append-only log and is never shortened or rewritten.
`route_index` and `route_summaries` store the typed index columns and compact list-row fields
(without `invocation`, `fallback`, `feedback`, `task_text`, `note`, or `forecasts`), verified
against `route_index_meta` and `route_events`. Missing, behind, stale, or corrupted indexes are
rebuilt from `route_events` (persisted when writable, or in memory when read-only).
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import sqlite3
import stat
import zlib

from .files import allowed_wait, parse_json
from .observations import label_hint
from .source_reads import KEPT, db_change_stamp, hold_db_inodes, kept, read_kept_file
from .validation import AgRouteError, format_timestamp

DATABASE = "routes.sqlite3"
HOWHARD_PAYLOADS_DB = "payloads.sqlite3"
ROUTE_CLOSE_FORMAT = "agroute-route-close-v1"
ROUTE_ATTACH_FORMAT = "agroute-route-attach-v1"
ROUTE_ENDED_FORMAT = "agroute-route-ended-v1"
ROUTE_STALE_FORMAT = "agroute-route-stale-v1"
AGENT_EVENT_FORMAT = "agroute-agent-event-v1"
CLOSE_STATUSES = ("done", "switched", "cancelled")
_HEX64 = frozenset("0123456789abcdef")
_INDEX_VERSION = 2
_INDEX_COL_TUPLE = (
    "sequence", "kind", "route_id", "at", "decision_id", "host", "target_agent", "model", "session", "agent", "extra",
)
_INDEX_COLUMNS = ", ".join(_INDEX_COL_TUPLE)
_SUMMARY_COL_TUPLE = ("sequence", "summary")
_META_COL_TUPLE = ("singleton", "version", "top_sequence", "event_count", "checksum")
_DECISION_INDEX_COL_TUPLE = ("decision_id", "size", "summary")
_VALID_KINDS = frozenset({"plan", "close", "attach", "ended", "stale", "agent", "other"})
_INDEX_TABLE = """CREATE TABLE IF NOT EXISTS {name} (
    sequence INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    route_id TEXT,
    at TEXT,
    decision_id TEXT,
    host TEXT,
    target_agent TEXT,
    model TEXT,
    session TEXT,
    agent TEXT,
    extra TEXT
)"""
_SUMMARY_TABLE = """CREATE TABLE IF NOT EXISTS {name} (
    sequence INTEGER PRIMARY KEY,
    summary TEXT NOT NULL
)"""
_META_TABLE = """CREATE TABLE IF NOT EXISTS route_index_meta (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    version INTEGER NOT NULL,
    top_sequence INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    checksum INTEGER NOT NULL
)"""
_DECISION_INDEX_TABLE = """CREATE TABLE IF NOT EXISTS decision_index (
    decision_id TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    summary TEXT NOT NULL
)"""
_FIXED_TABLES = {
    "route_events": """CREATE TABLE IF NOT EXISTS route_events (
    sequence INTEGER PRIMARY KEY,
    payload BLOB NOT NULL,
    source TEXT,
    line_number INTEGER,
    digest TEXT,
    UNIQUE(source, line_number, digest)
)""",
    "decision_summaries": """CREATE TABLE IF NOT EXISTS decision_summaries (
    decision_id TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    summary TEXT NOT NULL,
    PRIMARY KEY(decision_id, mtime_ns, size)
)""",
    "reservation_state": """CREATE TABLE IF NOT EXISTS reservation_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    payload BLOB NOT NULL
)""",
}
_ROUTE_ID_INDEX = "CREATE INDEX IF NOT EXISTS route_index_route_id ON route_index(route_id)"
# No command is read from these tables, and agroute makes them again when their columns differ.
_REBUILT_TABLES = frozenset({
    "route_index", "route_summaries", "route_index_meta", "decision_index", "observation_files", "observation_rows",
})
# Earlier releases stored Claude `SubagentStart`/`SubagentStop` records with host "agy" (#264).
# Antigravity never emits these sources, so the pair identifies those records exactly.
_CLAUDE_SUBAGENT_HOOK_SOURCES = frozenset({"hook:SubagentStart", "hook:SubagentStop"})
_OMITTED_PLAN_FIELDS = frozenset({"invocation", "fallback", "feedback", "task_text", "host_affinity_detail"})
# `<store>` -> `(db_change_stamp, top_sequence, event_count, checksum)` once CRC-verified in this process.
_VERIFIED_STORES: dict[str, tuple[tuple, int, int, int]] = {}


class RouteStoreError(AgRouteError):
    """The route database of the state directory `root` cannot be used."""

    def __init__(self, root: Path, reason) -> None:
        super().__init__(f"route store {root / DATABASE}: {reason}")
        self.root = root


def writable_store(root: Path) -> bool:
    parent = root
    while not parent.exists() and parent.parent != parent:
        parent = parent.parent
    if not os.access(parent, os.W_OK):
        return False
    db = root / DATABASE
    return not db.exists() or os.access(db, os.W_OK)


def _read_db_header(path: Path) -> bytes:
    """Read the 20-byte SQLite header through a kept descriptor so POSIX locks are not dropped."""
    return read_kept_file(path, head=20, follow_symlinks=True)[1]


# Kept under the historical name so tests monkeypatching `route_store.read_regular(path)` still hook
# `review_route_records`'s header check without opening and closing the database file.
read_regular = _read_db_header


def uses_wal(path: Path, *, full: bool = False) -> bool:
    """Whether `path`'s SQLite header (bytes 18-19) names write-ahead logging (version 2)."""
    header = read_regular(path) if full else _read_db_header(path)
    return len(header) >= 20 and 2 in header[18:20]


def _opportunistically_writable(root: Path) -> bool:
    """Only write opportunistic caches/indexes when `routes.sqlite3` or `store.json` already exists."""
    db = root / DATABASE
    try:
        if db.is_file() and uses_wal(db):
            return False
    except OSError:
        return False
    return writable_store(root) and (db.is_file() or (root / "store.json").is_file())


def _table_columns(db: sqlite3.Connection, table: str, schema: str = "main") -> tuple[str, ...]:
    return tuple(row[1] for row in db.execute(f"PRAGMA {schema}.table_info({table})"))


def _words(sql: str) -> str:
    return " ".join(sql.split())


_OWN_SQL = {
    ("table" if name in _FIXED_TABLES else "index", name): _words(sql.replace("IF NOT EXISTS ", ""))
    for name, sql in {**_FIXED_TABLES, "route_index_route_id": _ROUTE_ID_INDEX}.items()
}


# SQLite makes these for `ANALYZE`. They hold only numbers about the indexes.
_OWN_SQL["table", "sqlite_stat1"] = "CREATE TABLE sqlite_stat1(tbl,idx,stat)"
_OWN_SQL["table", "sqlite_stat4"] = "CREATE TABLE sqlite_stat4(tbl,idx,neq,nlt,ndlt,sample)"


def require_own_schema(db: sqlite3.Connection, root: Path) -> None:
    """Refuse a database with a view, a trigger or anything else that agroute did not create.

    Such an object can change a stored command after the user has reviewed it.
    """
    for kind, name, sql in db.execute("SELECT type, name, sql FROM main.sqlite_master"):
        if sql is None and kind == "index" and str(name).startswith("sqlite_autoindex_"):
            continue  # part of the statement of its table
        if isinstance(sql, str):
            if _words(sql) == _OWN_SQL.get((kind, name)):
                continue
            if kind == "table" and name in _REBUILT_TABLES and _words(sql).startswith("CREATE TABLE "):
                continue
        raise RouteStoreError(root, (
            f"agr did not create its {kind} {name!r}, and does not use such a database. "
            "If a newer agr made this state directory, use that version here"
        ))


def _look(path: Path) -> os.stat_result | None:
    """One look at `path` (following symbolic links), `None` when nothing is there.

    `exists()` and then a second look can disagree: SQLite removes the journal at the end of a write.
    """
    try:
        return os.stat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP):
            return None
        raise
    except ValueError:
        return None


def _is_non_regular_file(path: Path) -> bool:
    info = _look(path)
    return info is not None and not stat.S_ISREG(info.st_mode)


@contextmanager
def open_sqlite_readonly(path: Path, *, timeout: float = 30):
    """Open `path` read-only without creating files in WAL mode."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = path if not suffix else path.with_name(path.name + suffix)
        if _is_non_regular_file(candidate):
            raise RouteStoreError(path.parent, f"{candidate} is not a regular file")
    wal, shm = path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")
    pre_stamp, uri = None, path.resolve().as_uri() + "?mode=ro"
    with hold_db_inodes(path):
        try:
            if uses_wal(path):
                has_wal, has_shm = wal.is_symlink() or wal.exists(), shm.is_symlink() or shm.exists()
                if has_wal != has_shm:
                    raise RouteStoreError(path.parent, f"{path} has only one write-ahead sidecar and cannot be read without writing")
                if not has_wal:
                    pre_stamp = db_change_stamp(path)
                    if pre_stamp is None:
                        raise RouteStoreError(path.parent, f"{path} uses write-ahead logging and cannot be read without writing")
                    uri += "&immutable=1"
            connection = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
        except (sqlite3.Error, OSError) as exc:
            raise RouteStoreError(path.parent, exc) from exc
        completed = False
        try:
            connection.execute(f"PRAGMA busy_timeout = {round(timeout * 1000)}")
            yield connection
            completed = True
        except sqlite3.Error as exc:
            raise RouteStoreError(path.parent, exc) from exc
        finally:
            connection.close()
            if (
                completed
                and pre_stamp is not None
                and (
                    db_change_stamp(path) != pre_stamp
                    or wal.is_symlink()
                    or wal.exists()
                    or shm.is_symlink()
                    or shm.exists()
                )
            ):
                raise RouteStoreError(path.parent, f"{path} changed while reading in write-ahead logging mode")


def review_route_records(root: Path) -> tuple[list[dict], int]:
    """The records of a store that the user has not approved yet, and how many cannot be read.

    Raises when a later run could read something else, or when reading would change the store.
    """
    path = root / DATABASE
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        info = _look(sidecar)
        if info is not None and info.st_size:
            raise AgRouteError(f"{sidecar} holds an unfinished change")
    if path.exists():
        # The bytes that name the write and read version: 2 means write-ahead logging.
        if uses_wal(path, full=True):
            raise AgRouteError(f"{path} uses write-ahead logging, so reading it would write files beside it")
        with _connect(root, writable=False, repair=False) as db:
            [(result,)] = db.execute("PRAGMA integrity_check(1)").fetchall()
            # One read gives both results, so a process that writes meanwhile cannot make them differ.
            events = [_event_record(payload) for (payload,) in db.execute("SELECT payload FROM route_events ORDER BY sequence")]
        if result != "ok":
            raise AgRouteError(f"{path} is damaged: {result}")
        # Every other reader ignores a database that is a symbolic link.
        records = [] if path.is_symlink() else [record for record in events if record is not None]
        return records, len(events) - len(records)
    return [], 0


def _roll_back_killed_write(root: Path, exc: sqlite3.OperationalError) -> bool:
    """Undo the change that a killed command left in the journal. A read-only connection cannot do it."""
    if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_READONLY:
        return False
    if not writable_store(root):
        raise RouteStoreError(root, (
            f"a killed command left an unfinished change, and agr needs to write in {root} to undo it"
        )) from exc
    db_path = root / DATABASE
    uri = db_path.resolve().as_uri() + "?mode=rw"
    with hold_db_inodes(db_path), closing(sqlite3.connect(uri, uri=True, timeout=allowed_wait(30))) as db:
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
    return True


def _change_counter(stamp: tuple | None) -> int | None:
    if stamp is None or not isinstance(stamp[0], tuple) or len(stamp[0][4]) < 28 or stamp[1:] != (False, False, False):
        return None
    return int.from_bytes(stamp[0][4][24:28], "big")


def _stepped_stamp(before: tuple | None, after: tuple | None) -> bool:
    """Whether `after` reflects exactly one rollback-journal commit on the same DB file after `before`."""
    c_before, c_after = _change_counter(before), _change_counter(after)
    return (
        c_before is not None
        and c_after is not None
        and before[0][:2] == after[0][:2]
        and c_after == (c_before + 1) & 0xFFFFFFFF
    )


def _same_inode(db_path: Path, stamp: tuple | None) -> bool:
    """Check `(dev, ino)` with `lstat` only (never `open`/`close`, which drops SQLite's POSIX lock)."""
    try:
        st = os.lstat(db_path)
        return stamp is not None and isinstance(stamp[0], tuple) and (st.st_dev, st.st_ino) == stamp[0][:2]
    except OSError:
        return False


def _prepare_write(db: sqlite3.Connection, root: Path) -> None:
    require_own_schema(db, root)
    for statement in _FIXED_TABLES.values():
        db.execute(statement)
    if _table_columns(db, "decision_index") not in ((), _DECISION_INDEX_COL_TUPLE):
        db.execute("DROP TABLE IF EXISTS decision_index")
    db.execute(_DECISION_INDEX_TABLE)


@contextmanager
def _connect(root: Path, *, writable: bool, repair: bool = True, wait: float = 30):
    """A checked connection. `repair=False` is for a store that waits for approval: it is never opened
    for writing, because its journal, like all its files, can come from someone else."""
    timeout = allowed_wait(wait)
    if not writable:
        db_path = root / DATABASE
        if not db_path.exists():
            yield None
            return
        with open_sqlite_readonly(db_path, timeout=timeout) as connection:
            try:
                require_own_schema(connection, root)
            except sqlite3.OperationalError as exc:
                try:
                    is_wal = uses_wal(db_path)
                except OSError as wal_exc:
                    raise RouteStoreError(root, wal_exc) from wal_exc
                if not repair or is_wal or not _roll_back_killed_write(root, exc):
                    raise
                require_own_schema(connection, root)
            yield connection
        return
    for name in (DATABASE, *(f"{DATABASE}{suffix}" for suffix in ("-journal", "-wal", "-shm"))):
        # SQLite opens each of them, and a FIFO would make it wait for ever.
        candidate = root / name
        if _is_non_regular_file(candidate):
            raise RouteStoreError(root, f"{candidate} is not a regular file")
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / DATABASE
    with hold_db_inodes(db_path):
        try:
            connection = sqlite3.connect(db_path, timeout=timeout, isolation_level=None)
        except sqlite3.Error as exc:
            raise RouteStoreError(root, exc) from exc
        try:
            connection.execute(f"PRAGMA busy_timeout = {round(timeout * 1000)}")
            yield connection
        except sqlite3.Error as exc:
            raise RouteStoreError(root, exc) from exc
        finally:
            connection.close()


def _decode(payload):
    try:
        record = parse_json(payload)
    except (ValueError, UnicodeError, TypeError):
        return None
    return record if isinstance(record, dict) else None


def _event_record(payload) -> dict | None:
    """One stored event as a record. Every event a reader decodes goes through here."""
    record = _decode(payload)
    if record is not None and (
        record.get("format") == AGENT_EVENT_FORMAT
        and record.get("host") == "agy"
        and record.get("source") in _CLAUDE_SUBAGENT_HOOK_SOURCES
    ):
        record["host"] = "claude"
    return record


def read_route_records(root: Path) -> list[dict]:
    """Read all route and close events from `<state_root>/routes.sqlite3`."""
    db_path = root / DATABASE
    if db_path.is_symlink() or not db_path.is_file():
        return []
    with _connect(root, writable=False) as db:
        if db is None:
            return []
        rows = (_event_record(payload) for (payload,) in db.execute("SELECT payload FROM route_events ORDER BY sequence"))
        return [record for record in rows if record is not None]


def normalize_iso_utc(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return format_timestamp(datetime.now(timezone.utc))
    candidate = raw.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return format_timestamp(dt)


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _json_text(value: dict, **options) -> str:
    """JSON that UTF-8 can hold. A record with a path that is not valid UTF-8 keeps it as an escape."""
    text = json.dumps(value, ensure_ascii=False, **options)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value, **options)
    return text


def _compact_json(value: dict) -> str:
    return _json_text(value, separators=(",", ":"))


def _event_summary_text(kind: str, record: dict | None) -> str | None:
    """Compact JSON holding only the list-row fields of `record` (`None` for `kind == 'other'`)."""
    if kind == "other" or record is None:
        return None
    if kind == "plan":
        summary = {k: v for k, v in record.items() if k not in _OMITTED_PLAN_FIELDS}
        if isinstance(record.get("task_text"), str):
            hint = label_hint(record["task_text"])
            if hint is not None:
                summary["_label_rec"] = hint
        inv = record.get("invocation")
        if isinstance(inv, dict):
            inv_p = inv.get("parameters")
            if isinstance(inv_p, dict):
                if isinstance(inv_p.get("name"), str) and inv_p["name"].strip():
                    summary["_inv_worker_name"] = inv_p["name"].strip()
                for pk in ("brief", "Prompt", "message", "prompt"):
                    if isinstance(inv_p.get(pk), str) and inv_p[pk].strip():
                        inv_hint = label_hint(inv_p[pk])
                        if inv_hint is not None:
                            summary["_label_inv"] = inv_hint
                        break
        return _compact_json(summary)
    if kind == "close":
        summary = {k: v for k, v in record.items() if k != "note"}
        ext = record.get("external_observation")
        if isinstance(ext, dict):
            ext_summary = {k: v for k, v in ext.items() if k not in ("note", "task_text")}
            if isinstance(ext.get("task_text"), str):
                ext_hint = label_hint(ext["task_text"])
                if ext_hint is not None:
                    ext_summary["_label_obs"] = ext_hint
            summary["external_observation"] = ext_summary
        return _compact_json(summary)
    return _compact_json(record)


def index_row(sequence: int, record: dict | None) -> tuple:
    """`(sequence, kind, route_id, at, decision_id, host, target_agent, model, session, agent, extra)`."""
    kind = "other"
    route_id = at = decision_id = host = target_agent = model = session = agent = extra = None
    if record is None:
        return sequence, kind, route_id, at, decision_id, host, target_agent, model, session, agent, extra
    fmt = record.get("format")
    route_id = _text(record.get("route_id"))
    owner = record.get("owner_session")
    if fmt == ROUTE_CLOSE_FORMAT:
        if route_id and record.get("close_status") in CLOSE_STATUSES:
            kind = "close"
            ext = record.get("external_observation")
            linked = _text(record.get("linked_execution_id"))
            if isinstance(ext, dict):
                ext_id = _text(ext.get("id")) or linked
                extra = f"ext:{ext_id}" if ext_id else None
            else:
                extra = linked
    elif fmt == ROUTE_ATTACH_FORMAT:
        if route_id:
            kind = "attach"
            session = _text(owner.get("session_id")) if isinstance(owner, dict) else None
            if isinstance(record.get("owner_process"), dict) or isinstance(record.get("worker_process"), dict):
                extra = "process"
    elif fmt in (ROUTE_ENDED_FORMAT, ROUTE_STALE_FORMAT):
        if route_id:
            kind = "ended" if fmt == ROUTE_ENDED_FORMAT else "stale"
    elif fmt == AGENT_EVENT_FORMAT:
        host, agent = _text(record.get("host")), _text(record.get("agent_id"))
        if host and agent and record.get("event") in ("started", "ended"):
            kind = "agent"
            at = _text(record.get("at"))
            session = _text(record.get("owner_session_id"))
            raw_turn = record.get("turn_seq")
            turn_seq = raw_turn if type(raw_turn) is int and raw_turn > 0 else 0
            extra = f"{turn_seq}:{record['event']}"
    else:
        if route_id:
            kind = "plan"
            at = normalize_iso_utc(record["created_at"]) if _text(record.get("created_at")) else None
            decision_id = _text(record.get("decision_id"))
            host = str(record.get("host_agent") or "agy")
            resolved = record.get("resolved_target") if isinstance(record.get("resolved_target"), dict) else {}
            target_agent = str(record.get("target_agent") or resolved.get("agent") or host)
            model = str(resolved.get("model") or "unknown")
            session = _text(owner.get("session_id")) if isinstance(owner, dict) else None
    return sequence, kind, route_id, at, decision_id, host, target_agent, model, session, agent, extra


def _entry_crc(row: tuple, summary_text: str | None) -> int:
    encoded = "\x1f".join("" if v is None else f"{type(v).__name__}:{v}" for v in (*row, summary_text)).encode(
        "utf-8", "surrogatepass"
    )
    return zlib.crc32(encoded) & 0xFFFFFFFF


def _valid_index_schema(db: sqlite3.Connection) -> bool:
    return (
        _table_columns(db, "route_index") == _INDEX_COL_TUPLE
        and _table_columns(db, "route_summaries") == _SUMMARY_COL_TUPLE
        and _table_columns(db, "route_index_meta") == _META_COL_TUPLE
    )


def _inspect_main_index(db: sqlite3.Connection, *, verify_crc: bool) -> tuple[str, int, int, int]:
    """Classify `main.route_index`: returns `(state, top_sequence, event_count, checksum)`.

    `state` is `'valid'`, `'behind'`, or `'invalid'`.
    """
    try:
        if not _valid_index_schema(db):
            return "invalid", 0, 0, 0
        ev_count, ev_top = db.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM route_events").fetchone()
        meta = db.execute(
            "SELECT version, top_sequence, event_count, checksum FROM route_index_meta WHERE singleton = 1"
        ).fetchone()
        if meta is None:
            return ("valid", 0, 0, 0) if ev_count == 0 and db.execute("SELECT COUNT(*) FROM route_index").fetchone()[0] == 0 else ("invalid", 0, 0, 0)
        version, top_seq, meta_count, meta_crc = meta
        if (
            version != _INDEX_VERSION
            or type(top_seq) is not int or top_seq < 0
            or type(meta_count) is not int or meta_count < 0
            or type(meta_crc) is not int
            or top_seq > ev_top
        ):
            return "invalid", 0, 0, 0
        ix_count, ix_top = db.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM route_index").fetchone()
        if ix_count != meta_count or ix_top != top_seq:
            return "invalid", 0, 0, 0
        sum_count, sum_top = db.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM route_summaries").fetchone()
        non_other = db.execute("SELECT COUNT(*) FROM route_index WHERE kind != 'other'").fetchone()[0]
        if sum_count != non_other or sum_top > top_seq:
            return "invalid", 0, 0, 0
        after_count = db.execute("SELECT COUNT(*) FROM route_events WHERE sequence > ?", (top_seq,)).fetchone()[0]
        if meta_count + after_count != ev_count:
            return "invalid", 0, 0, 0
        if verify_crc:
            acc = 0
            for joined in db.execute(
                f"SELECT {', '.join('i.' + c for c in _INDEX_COL_TUPLE)}, s.summary "
                "FROM route_index i LEFT JOIN route_summaries s ON s.sequence = i.sequence "
                "ORDER BY i.sequence"
            ):
                ix_row, sum_txt = joined[:11], joined[11]
                if ix_row[1] not in _VALID_KINDS:
                    return "invalid", 0, 0, 0
                if (ix_row[1] == "other") != (sum_txt is None):
                    return "invalid", 0, 0, 0
                acc = (acc + _entry_crc(ix_row, sum_txt)) & 0xFFFFFFFF
            if acc != (meta_crc & 0xFFFFFFFF):
                return "invalid", 0, 0, 0
        return ("behind" if after_count > 0 else "valid"), top_seq, meta_count, meta_crc & 0xFFFFFFFF
    except sqlite3.Error:
        return "invalid", 0, 0, 0


def _build_index_entries(db: sqlite3.Connection, after: int) -> tuple[list[tuple], list[tuple[int, str]], int, int]:
    """Build `(index_rows, summary_rows, top_seq, crc_delta)` for `route_events` after `after`."""
    ix_rows: list[tuple] = []
    sum_rows: list[tuple[int, str]] = []
    top_seq = after
    crc_delta = 0
    for sequence, payload in db.execute(
        "SELECT sequence, payload FROM route_events WHERE sequence > ? ORDER BY sequence",
        (after,),
    ):
        record = _event_record(payload)
        row = index_row(sequence, record)
        sum_txt = _event_summary_text(row[1], record)
        ix_rows.append(row)
        if sum_txt is not None:
            sum_rows.append((sequence, sum_txt))
        top_seq = sequence
        crc_delta = (crc_delta + _entry_crc(row, sum_txt)) & 0xFFFFFFFF
    return ix_rows, sum_rows, top_seq, crc_delta


def _ensure_valid_main_index(db: sqlite3.Connection, *, verify_crc: bool = False) -> tuple[int, int, int]:
    """Ensure `main.route_index`, `route_summaries`, and `route_index_meta` are current (caller in write tx)."""
    state, top_seq, count, crc = _inspect_main_index(db, verify_crc=verify_crc)
    if state == "invalid":
        db.execute("DROP TABLE IF EXISTS route_index")
        db.execute("DROP TABLE IF EXISTS route_summaries")
        db.execute("DROP TABLE IF EXISTS route_index_meta")
        db.execute(_INDEX_TABLE.format(name="route_index"))
        db.execute(_ROUTE_ID_INDEX)
        db.execute(_SUMMARY_TABLE.format(name="route_summaries"))
        db.execute(_META_TABLE)
        top_seq, count, crc = 0, 0, 0
        state = "behind"
    else:
        db.execute(_ROUTE_ID_INDEX)
    if state == "behind":
        ix_rows, sum_rows, new_top, crc_delta = _build_index_entries(db, top_seq)
        if ix_rows:
            marks = ",".join("?" for _ in _INDEX_COL_TUPLE)
            db.executemany(f"INSERT INTO route_index({_INDEX_COLUMNS}) VALUES ({marks})", ix_rows)
            if sum_rows:
                db.executemany("INSERT INTO route_summaries(sequence, summary) VALUES (?,?)", sum_rows)
            top_seq = new_top
            count += len(ix_rows)
            crc = (crc + crc_delta) & 0xFFFFFFFF
        db.execute(
            """INSERT INTO route_index_meta(singleton, version, top_sequence, event_count, checksum)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(singleton) DO UPDATE SET
                version=excluded.version,
                top_sequence=excluded.top_sequence,
                event_count=excluded.event_count,
                checksum=excluded.checksum""",
            (_INDEX_VERSION, top_seq, count, crc),
        )
    return top_seq, count, crc


@contextmanager
def indexed_store(root: Path, *, write: bool = True, wait: float = 30):
    """Yield a read-only connection with verified `indexed` and `indexed_summaries` views, or `None`."""
    db_path = root / DATABASE
    if db_path.is_symlink() or not db_path.is_file():
        _VERIFIED_STORES.pop(str(root), None)
        yield None
        return
    store_key = str(root)
    for may_write in ((True, False) if write else (False,)):
        stamp = db_change_stamp(db_path)
        verified = _VERIFIED_STORES.get(store_key)
        need_crc = stamp is None or verified is None or verified[0] != stamp
        with _connect(root, writable=False, repair=write, wait=wait) as db:
            if db is None:
                yield None
                return
            if not need_crc and verified is not None:
                state, top_seq, count, crc = "valid", *verified[1:]
            else:
                state, top_seq, count, crc = _inspect_main_index(db, verify_crc=True)
            if state != "valid" and may_write and _opportunistically_writable(root):
                same_pre, pre_stamp = False, None
                try:
                    rebuilt = (top_seq, count, crc)
                    with _connect(root, writable=True) as wdb:
                        if wdb is not None:
                            v1 = wdb.execute("PRAGMA data_version").fetchone()[0]
                            pre_stamp = db_change_stamp(db_path)
                            wdb.execute("BEGIN IMMEDIATE")
                            try:
                                same_pre = (
                                    pre_stamp is not None
                                    and wdb.execute("PRAGMA data_version").fetchone()[0] == v1
                                    and _same_inode(db_path, pre_stamp)
                                )
                                _prepare_write(wdb, root)
                                rebuilt = _ensure_valid_main_index(wdb, verify_crc=True)
                                wdb.commit()
                            except BaseException:
                                wdb.rollback()
                                raise
                except AgRouteError:
                    pass
                else:
                    new_stamp = db_change_stamp(db_path)
                    if same_pre and _stepped_stamp(pre_stamp, new_stamp):
                        _VERIFIED_STORES[store_key] = (new_stamp, *rebuilt)
                    else:
                        _VERIFIED_STORES.pop(store_key, None)
                    continue
            if state == "valid" and stamp is not None and need_crc:
                _VERIFIED_STORES[store_key] = (stamp, top_seq, count, crc)
            db.execute("PRAGMA temp_store = MEMORY")
            db.execute(_INDEX_TABLE.format(name="temp.unstored_index"))
            db.execute(_SUMMARY_TABLE.format(name="temp.unstored_summaries"))
            after = top_seq if state in ("valid", "behind") else 0
            if state != "valid":
                ix_rows, sum_rows, _, _ = _build_index_entries(db, after)
                if ix_rows:
                    marks = ",".join("?" for _ in _INDEX_COL_TUPLE)
                    db.executemany(f"INSERT INTO temp.unstored_index({_INDEX_COLUMNS}) VALUES ({marks})", ix_rows)
                if sum_rows:
                    db.executemany("INSERT INTO temp.unstored_summaries(sequence, summary) VALUES (?,?)", sum_rows)
            if state in ("valid", "behind"):
                ix_src = (
                    f"SELECT {_INDEX_COLUMNS} FROM main.route_index "
                    f"UNION ALL SELECT {_INDEX_COLUMNS} FROM temp.unstored_index"
                )
                sum_src = (
                    "SELECT sequence, summary FROM main.route_summaries "
                    "UNION ALL SELECT sequence, summary FROM temp.unstored_summaries"
                )
            else:
                ix_src = f"SELECT {_INDEX_COLUMNS} FROM temp.unstored_index"
                sum_src = "SELECT sequence, summary FROM temp.unstored_summaries"
            db.execute(f"CREATE TEMP VIEW indexed AS {ix_src}")
            db.execute(f"CREATE TEMP VIEW indexed_summaries AS {sum_src}")
            yield db
            return


def read_index_rows(db: sqlite3.Connection, after: int) -> list[tuple]:
    """The index rows of the events after sequence `after`, in sequence order."""
    return db.execute(f"SELECT {_INDEX_COLUMNS} FROM indexed WHERE sequence > ? ORDER BY sequence", (after,)).fetchall()


def read_event_summaries(db: sqlite3.Connection, sequences) -> dict[int, dict]:
    """`{sequence: compact_record}` from `indexed_summaries`, falling back to `route_events` on decode error."""
    found: dict[int, dict] = {}
    wanted = sorted(set(sequences))
    fallback: list[int] = []
    for start in range(0, len(wanted), 500):
        batch = wanted[start : start + 500]
        marks = ",".join("?" for _ in batch)
        seen_in_batch: set[int] = set()
        for sequence, raw_summary in db.execute(
            f"SELECT sequence, summary FROM indexed_summaries WHERE sequence IN ({marks})",
            batch,
        ):
            seen_in_batch.add(sequence)
            record = _decode(raw_summary)
            if record is not None:
                found[sequence] = record
            else:
                fallback.append(sequence)
        for sequence in batch:
            if sequence not in seen_in_batch:
                fallback.append(sequence)
    if fallback:
        for sequence, full_rec in read_events(db, fallback).items():
            row = index_row(sequence, full_rec)
            sum_txt = _event_summary_text(row[1], full_rec)
            parsed = _decode(sum_txt) if sum_txt is not None else None
            if parsed is not None:
                found[sequence] = parsed
    return found


def state_fact(record: dict) -> dict:
    """What a list read derives the state of a route from without loading the route (#353), taken from the
    summary of one event: a close status and the outcome of a linked run, the owning and worker processes, an
    attached agent, a launch, how and when an agent or a launch ended, and what recorded an agent's start.
    What is not set is left out; an exit code of 0 is set.
    """
    fmt = record.get("format")
    if fmt == ROUTE_CLOSE_FORMAT:
        ext = record.get("external_observation")
        fact = {"status": record.get("close_status"),
                "outcome": _text(ext.get("outcome")) if isinstance(ext, dict) else None}
    elif fmt == ROUTE_ENDED_FORMAT:
        code = record.get("exit_code")
        fact = {"at": _text(record.get("ended_at")), "reason": _text(record.get("reason")),
                "exit_code": code if type(code) is int else None}
    elif fmt == AGENT_EVENT_FORMAT:
        fact = {"reason": _text(record.get("reason")) if record.get("event") == "ended" else None,
                "source": _text(record.get("source")) if record.get("event") == "started" else None,
                "hook": record.get("source") == "hook:PostToolUse:Agent"}
    else:  # a plan or an attach
        owner, worker = record.get("owner_process"), record.get("worker_process")
        fact = {"owner": owner if isinstance(owner, dict) else None,
                "worker": worker if isinstance(worker, dict) else None,
                "subagent": _text(record.get("subagent_id"))}
        fact["launch"] = bool(
            _text(record.get("subagent_id")) or _text(record.get("worker_name")) or fact["worker"]
        )
    return {key: value for key, value in fact.items() if value is not None and value is not False}


def read_state_facts(db: sqlite3.Connection, rows: list[tuple]) -> dict[int, dict]:
    """`{sequence: state_fact}` for those of the index `rows` whose event can bear on the state of a route.

    They are read from the stored summaries, so the index stays the one that released versions read and write.
    """
    wanted = [
        row[0] for row in rows
        if row[1] in ("plan", "close", "attach", "ended")
        # An Antigravity start can be a late launch answer, which only its source tells.
        or (row[1] == "agent" and (row[2] or row[5] == "agy" or str(row[10]).endswith(":ended")))
    ]
    facts: dict[int, dict] = {}
    for start in range(0, len(wanted), 2000):  # bounds how many decoded summaries exist at once
        for sequence, record in read_event_summaries(db, wanted[start : start + 2000]).items():
            facts[sequence] = state_fact(record)
    return facts


def read_events(db: sqlite3.Connection, sequences) -> dict[int, dict]:
    """`{sequence: full_record}` for the events at `sequences`; unusable events are omitted.

    So is an event of another route than the stored index says, which a shipped store can hold.
    """
    found: dict[int, dict] = {}
    wanted = sorted(set(sequences))
    for start in range(0, len(wanted), 500):
        batch = wanted[start : start + 500]
        marks = ",".join("?" for _ in batch)
        indexed = dict(db.execute(f"SELECT sequence, route_id FROM indexed WHERE sequence IN ({marks})", batch))
        for sequence, payload in db.execute(
            f"SELECT sequence, payload FROM route_events WHERE sequence IN ({marks})",
            batch,
        ):
            record = _event_record(payload)
            if record is not None and index_row(sequence, record)[2] == indexed.get(sequence):
                found[sequence] = record
    return found


def read_reservation_snapshot(root: Path) -> bytes | None:
    """Return the committed reservation snapshot, or None for a legacy JSON-only store."""
    db_path = root / DATABASE
    if db_path.is_symlink() or not db_path.is_file():
        return None
    with _connect(root, writable=False) as db:
        if db is None:
            return None
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reservation_state'"
        ).fetchone():
            return None
        row = db.execute("SELECT payload FROM reservation_state WHERE singleton = 1").fetchone()
        if row is None:
            return None
        if not isinstance(row[0], bytes):
            raise AgRouteError(f"route store {db_path}: invalid reservation snapshot")
        return row[0]


def append_route_records(
    root: Path, records: list[dict], *, reservation_snapshot: bytes | None = None,
) -> None:
    if (root / DATABASE).is_symlink():
        raise AgRouteError(f"route store: refusing symlink at {root / DATABASE}")
    if not writable_store(root):
        raise AgRouteError(f"route store is read-only: {root}")
    store_key = str(root)
    db_path = root / DATABASE
    same_pre, pre_stamp = False, None
    with _connect(root, writable=True) as db:
        v1 = db.execute("PRAGMA data_version").fetchone()[0]
        pre_stamp = db_change_stamp(db_path)
        db.execute("BEGIN IMMEDIATE")
        try:
            same_pre = (
                pre_stamp is not None
                and db.execute("PRAGMA data_version").fetchone()[0] == v1
                and _same_inode(db_path, pre_stamp)
            )
            _prepare_write(db, root)
            verified = _VERIFIED_STORES.get(store_key)
            if (
                verified is not None
                and same_pre
                and pre_stamp == verified[0]
                and db.execute(
                    "SELECT version, top_sequence, event_count, checksum FROM route_index_meta WHERE singleton = 1"
                ).fetchone() == (_INDEX_VERSION, *verified[1:])
            ):
                _, top_seq, count, crc = verified
            else:
                top_seq, count, crc = _ensure_valid_main_index(db)
            marks = ",".join("?" for _ in _INDEX_COL_TUPLE)
            for record in records:
                payload = _json_text(record).encode("utf-8")
                sequence = db.execute("INSERT INTO route_events(payload) VALUES (?)", (payload,)).lastrowid
                decoded = _event_record(payload)
                row = index_row(sequence, decoded)
                sum_txt = _event_summary_text(row[1], decoded)
                db.execute(f"INSERT INTO route_index({_INDEX_COLUMNS}) VALUES ({marks})", row)
                if sum_txt is not None:
                    db.execute("INSERT INTO route_summaries(sequence, summary) VALUES (?,?)", (sequence, sum_txt))
                top_seq = sequence
                count += 1
                crc = (crc + _entry_crc(row, sum_txt)) & 0xFFFFFFFF
            if records:
                db.execute(
                    """INSERT INTO route_index_meta(singleton, version, top_sequence, event_count, checksum)
                    VALUES (1, ?, ?, ?, ?)
                    ON CONFLICT(singleton) DO UPDATE SET
                        version=excluded.version,
                        top_sequence=excluded.top_sequence,
                        event_count=excluded.event_count,
                        checksum=excluded.checksum""",
                    (_INDEX_VERSION, top_seq, count, crc),
                )
            if reservation_snapshot is not None:
                db.execute(
                    """INSERT INTO reservation_state(singleton, payload) VALUES (1, ?)
                    ON CONFLICT(singleton) DO UPDATE SET payload=excluded.payload""",
                    (reservation_snapshot,),
                )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    new_stamp = db_change_stamp(db_path)
    if same_pre and new_stamp is not None and (
        _stepped_stamp(pre_stamp, new_stamp)
        or (not records and reservation_snapshot is None and new_stamp == pre_stamp)
    ):
        _VERIFIED_STORES[store_key] = (new_stamp, top_seq, count, crc)
    else:
        _VERIFIED_STORES.pop(store_key, None)


def _decompress_zstd(blob: bytes) -> bytes | None:
    try:
        from compression import zstd as std_zstd  # type: ignore[import-not-found]

        return std_zstd.decompress(blob)
    except ImportError:
        pass
    except Exception:
        return None
    try:
        import zstandard

        return zstandard.ZstdDecompressor().decompress(blob)
    except ImportError:
        return None
    except Exception:
        return None


def _query_howhard_payloads(hh_root: Path | None, query):
    if hh_root is None:
        return None
    path = hh_root / HOWHARD_PAYLOADS_DB
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with open_sqlite_readonly(path, timeout=30) as db:
            return query(db)
    except (RouteStoreError, sqlite3.Error, OSError):
        return None


def _summary_from_howhard_columns(
    chosen_raw,
    context_raw,
    task_type,
    risk_class,
    cap_met,
    needs_review,
) -> dict:
    chosen: dict = {}
    if isinstance(chosen_raw, str):
        try:
            parsed = json.loads(chosen_raw)
            if isinstance(parsed, dict):
                chosen = {k: parsed[k] for k in ("model", "family", "effort") if isinstance(parsed.get(k), str)}
                if "effort" in parsed and parsed["effort"] is None:
                    chosen["effort"] = None
        except ValueError:
            pass
    task_text = None
    if isinstance(context_raw, str):
        try:
            ctx = json.loads(context_raw)
            if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
                task_text = ctx["task_text"][:4000]
        except ValueError:
            pass
    return {
        "task_type": task_type if isinstance(task_type, str) else None,
        "risk_class": risk_class if isinstance(risk_class, str) else None,
        "cap_met": bool(cap_met) if isinstance(cap_met, int) else None,
        "needs_review": bool(needs_review) if isinstance(needs_review, int) else False,
        "chosen": chosen,
        "context": {"task_text": task_text},
        "cells": [],
        "forecasts": [],
    }


def list_summarize_decision(summary: dict) -> dict:
    """Compact list-only decision metadata without `forecasts` or `context.task_text`."""
    out: dict = {
        "task_type": summary.get("task_type"),
        "risk_class": summary.get("risk_class"),
        "cap_met": summary.get("cap_met"),
        "needs_review": summary.get("needs_review", False),
        "chosen": summary.get("chosen") if isinstance(summary.get("chosen"), dict) else {},
        "cells": summary.get("cells") if isinstance(summary.get("cells"), list) else [],
    }
    if isinstance(summary.get("host"), str):
        out["host"] = summary["host"]
    if "_label_dec" in summary:
        out["_label_dec"] = summary["_label_dec"]
    else:
        ctx = summary.get("context")
        if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
            hint = label_hint(ctx["task_text"])
            if hint is not None:
                out["_label_dec"] = hint
    return out


def howhard_payload_decisions(hh_root: Path | None) -> list[dict]:
    """List decisions in `<hh_root>/payloads.sqlite3`, newest first, without inflating blobs."""
    if hh_root is None:
        return []
    path = hh_root / HOWHARD_PAYLOADS_DB
    key = ("hh-payload-rows", str(path))
    stamp = db_change_stamp(path)
    held = KEPT.get(key)
    if stamp is not None and held is not None and held[0] == stamp:
        return held[1]
    rows = kept(key, stamp, lambda: _read_payload_decisions(hh_root))
    return rows if rows is not None else []


def _read_payload_decisions(hh_root: Path | None) -> list[dict] | None:
    def query(db: sqlite3.Connection) -> tuple[dict, list]:
        ids = dict(db.execute("SELECT rowid, decision_id FROM decisions"))
        try:
            times = db.execute("SELECT rowid, created_at FROM decisions INDEXED BY decisions_created_at").fetchall()
        except sqlite3.Error:
            times = db.execute("SELECT rowid, created_at FROM decisions").fetchall()
        return ids, times

    fetched = _query_howhard_payloads(hh_root, query)
    if fetched is None:
        return None
    ids, times = fetched
    pairs = [
        (created_at, ids[rowid])
        for rowid, created_at in times
        if isinstance(ids.get(rowid), str) and ids[rowid]
    ]
    pairs.sort(key=lambda item: (str(item[0]) if item[0] is not None else "", item[1]), reverse=True)
    return [
        {"decision_id": dec_id, "at_utc": str(created_at) if created_at is not None else None}
        for created_at, dec_id in pairs
    ]


def howhard_payload_task_type(hh_root: Path | None, decision_id: str) -> str | None:
    """The `task_type` column of one decision row, or `None`."""
    row = _query_howhard_payloads(
        hh_root, lambda db: db.execute("SELECT task_type FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
    )
    return row[0] if row is not None and isinstance(row[0], str) else None


def stored_decision_summaries(root: Path, decision_ids) -> dict[str, dict]:
    """Full stored summaries (with `forecasts` and `task_text`) for `decision_ids`, in one read."""
    wanted = sorted({dec_id for dec_id in decision_ids if dec_id})
    found: dict[str, dict] = {}
    db_path = root / DATABASE
    if not wanted or db_path.is_symlink() or not db_path.is_file():
        return found
    with _connect(root, writable=False) as db:
        if db is None or not _table_columns(db, "decision_summaries"):
            return found
        for start in range(0, len(wanted), 500):
            batch = wanted[start : start + 500]
            marks = ",".join("?" for _ in batch)
            try:
                for dec_id, summary in db.execute(
                    f"SELECT decision_id, summary FROM decision_summaries "
                    f"WHERE mtime_ns=-1 AND size>0 AND decision_id IN ({marks})",
                    batch,
                ):
                    parsed = _decode(summary)
                    if parsed is not None:
                        found[dec_id] = parsed
            except sqlite3.Error:
                return found
    return found


def payloads_change_stamp(hh_root: Path | None) -> tuple | bool | None:
    """Stamp of `<hh_root>/payloads.sqlite3`; `False` when absent, `None` for symlinks/FIFOs/unreadable."""
    if hh_root is None:
        return False
    path = hh_root / HOWHARD_PAYLOADS_DB
    stamp = db_change_stamp(path)
    if stamp is not None:
        return stamp
    try:
        os.lstat(path)
        return None
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _read_decision_rows(
    db: sqlite3.Connection, wanted: list[str], *, check_ix: bool,
) -> tuple[dict[str, tuple[dict, bool]], dict[str, dict], list[tuple[str, int, str]]]:
    final: dict[str, tuple[dict, bool]] = {}
    fallbacks: dict[str, dict] = {}
    backfill: list[tuple[str, int, str]] = []
    if not wanted or not _table_columns(db, "decision_summaries") or not db.execute("SELECT 1 FROM decision_summaries LIMIT 1").fetchone():
        return final, fallbacks, backfill
    has_ix = check_ix and _table_columns(db, "decision_index") == _DECISION_INDEX_COL_TUPLE
    for start in range(0, len(wanted), 500):
        batch = wanted[start : start + 500]
        marks = ",".join("?" for _ in batch)
        valid_ix: set[str] = set()
        if has_ix:
            try:
                valid_ix = {d for (d,) in db.execute(f"SELECT decision_id FROM decision_index WHERE size>0 AND decision_id IN ({marks})", batch)}
            except sqlite3.Error:
                pass
        for dec_id, size, raw in db.execute(
            f"SELECT decision_id, size, summary FROM decision_summaries "
            f"WHERE mtime_ns=-1 AND decision_id IN ({marks}) ORDER BY decision_id, size DESC",
            batch,
        ):
            if dec_id in final:
                continue
            parsed = _decode(raw)
            if parsed is None:
                continue
            if size > 0:
                final[dec_id] = (parsed, True)
                if check_ix and dec_id not in valid_ix:
                    backfill.append((dec_id, int(size), _compact_json(list_summarize_decision(parsed))))
            elif dec_id not in fallbacks:
                fallbacks[dec_id] = parsed
    return final, fallbacks, backfill


def stored_decision_list_summaries(
    root: Path, decision_ids, *, cache: bool = True, backfill_out: list | None = None,
) -> dict[str, dict]:
    """Compact list summaries (without `forecasts` or `task_text`) for `decision_ids`."""
    wanted = sorted({dec_id for dec_id in decision_ids if dec_id})
    found: dict[str, dict] = {}
    db_path = root / DATABASE
    if not wanted or db_path.is_symlink() or not db_path.is_file():
        return found
    missing: list[str] = []
    with _connect(root, writable=False) as db:
        if db is None:
            return found
        has_list_ix = _table_columns(db, "decision_index") == _DECISION_INDEX_COL_TUPLE
        if has_list_ix:
            for start in range(0, len(wanted), 500):
                batch = wanted[start : start + 500]
                marks = ",".join("?" for _ in batch)
                try:
                    for dec_id, raw in db.execute(
                        f"SELECT decision_id, summary FROM decision_index WHERE size>0 AND decision_id IN ({marks})",
                        batch,
                    ):
                        parsed = _decode(raw)
                        if parsed is not None and "forecasts" not in parsed and "context" not in parsed:
                            found[dec_id] = parsed
                except sqlite3.Error:
                    found.clear()
                    break
        missing = [dec_id for dec_id in wanted if dec_id not in found]
        backfill: list[tuple[str, int, str]] = []
        if missing and _table_columns(db, "decision_summaries"):
            for start in range(0, len(missing), 500):
                batch = missing[start : start + 500]
                marks = ",".join("?" for _ in batch)
                try:
                    for dec_id, size, raw in db.execute(
                        f"SELECT decision_id, size, summary FROM decision_summaries "
                        f"WHERE mtime_ns=-1 AND size>0 AND decision_id IN ({marks})",
                        batch,
                    ):
                        full = _decode(raw)
                        if full is not None:
                            compact = list_summarize_decision(full)
                            found[dec_id] = compact
                            backfill.append((dec_id, int(size), _compact_json(compact)))
                except sqlite3.Error:
                    break
    if backfill:
        if backfill_out is not None:
            backfill_out.extend(backfill)
        elif cache:
            load_decision_summaries(root, (), None, None, cache=True, backfill=backfill)
    return found


def load_howhard_decision_document(hh_root: Path | None, decision_id: str) -> dict | None:
    """Inflate one canonical receipt JSON dict from `<hh_root>/payloads.sqlite3` by 64-hex ID."""
    if len(decision_id) != 64 or not all(ch in _HEX64 for ch in decision_id):
        return None
    row = _query_howhard_payloads(
        hh_root, lambda db: db.execute("SELECT payload FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
    )
    if row is None or not isinstance(row[0], (bytes, bytearray, memoryview)):
        return None
    raw = _decompress_zstd(bytes(row[0]))
    if raw is None:
        return None
    doc = _decode(raw)
    if doc is not None:
        doc.setdefault("decision_id", decision_id)
    return doc


def decision_summary(root: Path, decision_id: str, hh_root: Path | None, extract, *, cache=True) -> dict | None:
    """Decompress a `howhard` 4.0 receipt at most once across writable-store processes."""
    return decision_summary_ex(root, decision_id, hh_root, extract, cache=cache)[0]


def load_decision_summaries(
    root: Path, decision_ids, hh_root: Path | None, extract, *, cache: bool = True, backfill=None,
) -> dict[str, tuple[dict, bool]]:
    """Load `(summary, is_final)` for `decision_ids` with zero writes when nothing changes and at most one write tx."""
    wanted = sorted({dec_id for dec_id in decision_ids if dec_id})
    results: dict[str, tuple[dict, bool]] = {}
    fallbacks: dict[str, dict] = {}
    backfill_rows = list(backfill or ())
    db_path = root / DATABASE
    if wanted and not db_path.is_symlink() and db_path.is_file():
        with _connect(root, writable=False) as db:
            if db is not None:
                results, fallbacks, found_bf = _read_decision_rows(db, wanted, check_ix=cache and backfill is None)
                backfill_rows.extend(found_bf)
    to_fetch = [dec_id for dec_id in wanted if dec_id not in results]

    def _fetch(hh_db: sqlite3.Connection) -> list[tuple]:
        found: list[tuple] = []
        for start in range(0, len(to_fetch), 500):
            batch = to_fetch[start : start + 500]
            marks = ",".join("?" for _ in batch)
            try:
                found.extend(hh_db.execute(
                    "SELECT decision_id, payload, chosen, context_summary, task_type, risk_class, cap_met, needs_review "
                    f"FROM decisions WHERE decision_id IN ({marks})",
                    batch,
                ).fetchall())
            except sqlite3.Error:
                break
        return found

    payload_rows: list[tuple] = (_query_howhard_payloads(hh_root, _fetch) or []) if to_fetch else []

    def _try_inflate(raw_blob):
        blob = bytes(raw_blob) if isinstance(raw_blob, (bytes, bytearray, memoryview)) else b""
        raw = _decompress_zstd(blob) if blob else None
        document = _decode(raw) if raw is not None else None
        if document is None:
            return None, 0
        summary = extract(document)
        del document, raw
        return summary, max(1, len(blob))

    def _inflate(rows: list[tuple]) -> tuple[list[tuple], list[tuple]]:
        final_out, fb_out = [], []
        for dec_id, raw_blob, *cols in rows:
            if dec_id in results:
                continue
            summary, size_marker = _try_inflate(raw_blob)
            if summary is not None:
                final_out.append((dec_id, size_marker, json.dumps(summary), _compact_json(list_summarize_decision(summary))))
                results[dec_id] = (summary, True)
            elif dec_id in fallbacks:
                results[dec_id] = (fallbacks[dec_id], False)
            else:
                summary = _summary_from_howhard_columns(*cols)
                fb_out.append((dec_id, json.dumps(summary)))
                results[dec_id] = (summary, False)
        return final_out, fb_out

    # For rows that already have a size=0 fallback, check whether inflation now succeeds BEFORE BEGIN IMMEDIATE.
    pre_final: list[tuple] = []
    pending_rows: list[tuple] = []
    for row in payload_rows:
        dec_id, raw_blob = row[0], row[1]
        if dec_id in results:
            continue
        if dec_id in fallbacks:
            summary, size_marker = _try_inflate(raw_blob)
            if summary is not None:
                pre_final.append((dec_id, size_marker, json.dumps(summary), _compact_json(list_summarize_decision(summary))))
                results[dec_id] = (summary, True)
            else:
                results[dec_id] = (fallbacks[dec_id], False)
        else:
            pending_rows.append(row)

    if (pre_final or pending_rows or backfill_rows) and cache and _opportunistically_writable(root):
        store_key = str(root)
        verified, wrote, same_pre, pre_stamp = _VERIFIED_STORES.get(store_key), False, False, None
        try:
            with _connect(root, writable=True) as wdb:
                if wdb is not None:
                    v1 = wdb.execute("PRAGMA data_version").fetchone()[0]
                    pre_stamp = db_change_stamp(db_path)
                    wdb.execute("BEGIN IMMEDIATE")
                    try:
                        same_pre = (
                            pre_stamp is not None
                            and wdb.execute("PRAGMA data_version").fetchone()[0] == v1
                            and _same_inode(db_path, pre_stamp)
                        )
                        _prepare_write(wdb, root)
                        if pending_rows:
                            rechecked, rec_fb, _ = _read_decision_rows(wdb, [r[0] for r in pending_rows], check_ix=False)
                            results.update(rechecked)
                            for dec_id, fb in rec_fb.items():
                                fallbacks.setdefault(dec_id, fb)
                        final_rows, fallback_rows = _inflate(pending_rows)
                        all_final = pre_final + final_rows
                        if backfill_rows:
                            wdb.executemany("INSERT OR REPLACE INTO decision_index(decision_id, size, summary) VALUES (?,?,?)", backfill_rows)
                        if all_final:
                            wdb.executemany("DELETE FROM decision_summaries WHERE decision_id=? AND mtime_ns=-1", [(d,) for d, _, _, _ in all_final])
                            wdb.executemany("INSERT OR REPLACE INTO decision_summaries VALUES (?, -1, ?, ?)", [(d, sz, txt) for d, sz, txt, _ in all_final])
                            wdb.executemany("INSERT OR REPLACE INTO decision_index(decision_id, size, summary) VALUES (?,?,?)", [(d, sz, ctxt) for d, sz, _, ctxt in all_final])
                        if fallback_rows:
                            wdb.executemany(
                                "INSERT INTO decision_summaries SELECT ?, -1, 0, ? "
                                "WHERE NOT EXISTS (SELECT 1 FROM decision_summaries WHERE decision_id=? AND mtime_ns=-1)",
                                [(d, txt, d) for d, txt in fallback_rows],
                            )
                        if backfill_rows or all_final or fallback_rows:
                            wdb.commit()
                            wrote = True
                        else:
                            wdb.rollback()
                    except BaseException:
                        wdb.rollback()
                        raise
        except AgRouteError:
            _inflate(pending_rows)
        if wrote:
            new_stamp = db_change_stamp(db_path)
            if verified is not None and same_pre and pre_stamp == verified[0] and _stepped_stamp(pre_stamp, new_stamp):
                _VERIFIED_STORES[store_key] = (new_stamp, *verified[1:])
            else:
                _VERIFIED_STORES.pop(store_key, None)
    else:
        _inflate(pending_rows)
    for dec_id in to_fetch:
        if dec_id not in results and dec_id in fallbacks:
            results[dec_id] = (fallbacks[dec_id], False)
    return results


def decision_summary_ex(
    root: Path, decision_id: str, hh_root: Path | None, extract, *, cache=True
) -> tuple[dict | None, bool]:
    """Return `(summary, is_final)` where `is_final` is `True` when derived from an inflated receipt."""
    if not decision_id:
        return None, False
    return load_decision_summaries(root, (decision_id,), hh_root, extract, cache=cache).get(decision_id, (None, False))
