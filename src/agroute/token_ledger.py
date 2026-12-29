"""Resumable local token accounting. The TUI worker and explicit usage updates can sweep transcripts."""

from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
from functools import partial
import json
import os
import sqlite3
import stat
import threading

from .discovery import _claude_home, _codex_home
from .quota_history import (
    _BUSY_SECONDS, _LOGIN, SCHEMA_VERSION, _epoch, backfill_transcript, history_writer, quota_history_path,
)
from .route_store import open_sqlite_readonly
from .state import check, claim, identity_locked
from .token_counters import COUNTER_SCHEMA, reconcile
from .token_events import AfterSweep, digest, label, parse_line
from .usage import _agent_login_key, _usage_locked
from .validation import AgRouteError, format_timestamp

_LINE = 1024 * 1024
_BATCH = 64
_CATEGORIES = ("input", "output", "cache_read", "cache_write", "cache_write_5m", "cache_write_1h")
_COUNTS = ", ".join(f"{key} INTEGER NOT NULL" for key in _CATEGORIES)
_SCHEMA = (
    *COUNTER_SCHEMA,
    """CREATE TABLE IF NOT EXISTS token_files (
        file BLOB PRIMARY KEY, agent TEXT, login TEXT, position INTEGER NOT NULL, context TEXT NOT NULL, unread INTEGER NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS token_progress (
        agent TEXT, login TEXT, sweep_at REAL, scanning INTEGER, bytes_read INTEGER, bytes_total INTEGER,
        unread INTEGER, files_unreadable INTEGER, PRIMARY KEY (agent, login)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS token_pending_claude (
        id BLOB PRIMARY KEY, measured REAL, model TEXT, speed TEXT, service_tier TEXT
    ) WITHOUT ROWID""",
    f"""CREATE TABLE IF NOT EXISTS token_responses (
        id BLOB PRIMARY KEY, measured REAL, slice_id INTEGER, inferred INTEGER, {_COUNTS}
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS token_times ON token_responses(slice_id,measured)",
    f"""CREATE TABLE IF NOT EXISTS token_slices (
        id INTEGER PRIMARY KEY, start INTEGER, agent TEXT, login TEXT, model TEXT, speed TEXT, service_tier TEXT,
        {_COUNTS}, UNIQUE(start, agent, login, model, speed, service_tier)
    )""",
    "CREATE INDEX IF NOT EXISTS token_by_login ON token_slices(agent,login,start)",
    """CREATE INDEX IF NOT EXISTS quota_backfill_end ON quota_readings
       (agent, login, pool, window, last_measured_at)""",
    """CREATE INDEX IF NOT EXISTS quota_backfill ON quota_readings
       (agent, login, pool, window, first_measured_at)""",
)
_ERRORS = (sqlite3.Error, OSError, AgRouteError)


def _subtract(db, slice_id, counts):
    subtract = ",".join(f"{name}={name}-?" for name in _CATEGORIES)
    db.execute(f"UPDATE token_slices SET {subtract} WHERE id=?", (*counts, slice_id))


def _drop_empty(db, slice_id):
    db.execute("DELETE FROM token_slices WHERE id=? AND NOT EXISTS "
               "(SELECT 1 FROM token_responses WHERE slice_id=?)", (slice_id, slice_id))


def _remove(db, key):
    previous = db.execute("SELECT * FROM token_responses WHERE id=?", (key,)).fetchone()
    if previous:
        _, _, slice_id, _, *counts = previous
        _subtract(db, slice_id, counts)
        db.execute("DELETE FROM token_responses WHERE id=?", (key,))
        _drop_empty(db, slice_id)


def _add(db, agent, login, response):
    key = response.key if agent == "codex" else digest(agent, login, response.key.hex())
    if agent == "codex" and not any(response.counts):
        _remove(db, key)
        return
    counts = response.counts
    inferred = response.inferred
    measured = response.at
    metadata = (response.model or "", response.speed or "", response.service_tier or "")
    previous = db.execute("SELECT * FROM token_responses WHERE id=?", (key,)).fetchone()
    if agent == "claude" and not previous:
        # Keep metadata across checkpoints without creating a measurement.
        pending = db.execute("SELECT measured,model,speed,service_tier FROM token_pending_claude WHERE id=?",
                             (key,)).fetchone()
        if pending:
            measured = min(measured, pending[0])
            metadata = tuple(a or b for a, b in zip(pending[1:], metadata))
        if not any(counts):
            db.execute("INSERT OR REPLACE INTO token_pending_claude VALUES (?,?,?,?,?)",
                       (key, measured, *metadata))
            return
        if pending:
            db.execute("DELETE FROM token_pending_claude WHERE id=?", (key,))
    if previous:
        _, at, old_id, old_inferred, *old = previous
        old_meta = db.execute("SELECT model,speed,service_tier FROM token_slices WHERE id=?", (old_id,)).fetchone()
        metadata = tuple(a or b for a, b in zip(old_meta, metadata))
        if agent == "claude":
            # Claude can split a message into records with growing counts.
            # A later record may break down an earlier generic cache total.
            merged = list(map(max, old, counts))
            merged[3] = max(0, max(sum(old[3:]), sum(counts[3:])) - sum(merged[4:]))
            counts = tuple(merged)
        if at <= response.at and inferred == old_inferred and counts == tuple(old) and metadata == old_meta:
            return
        measured = min(measured, at)
        _subtract(db, old_id, old)
    start = int(measured // 600) * 600
    dimensions = (start, agent, login, *metadata)
    add = ",".join(f"{name}={name}+excluded.{name}" for name in _CATEGORIES)
    db.execute(f"""INSERT INTO token_slices VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT DO UPDATE SET {add}""", (*dimensions, *counts))
    slice_id, = db.execute(
        "SELECT id FROM token_slices WHERE start=? AND agent=? AND login=? AND model=? AND speed=? AND service_tier=?",
        dimensions,
    ).fetchone()
    db.execute("INSERT OR REPLACE INTO token_responses VALUES (?,?,?,?,?,?,?,?,?,?)",
               (key, measured, slice_id, inferred, *counts))

    if previous and previous[2] != slice_id:
        _drop_empty(db, previous[2])


def _files(root, failed):
    pending = [root]
    while pending:
        parent = pending.pop()
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError as exc:
            if parent != root:  # An optional transcript root may never have existed.
                failed(exc)
            continue
        except OSError as exc:
            failed(exc)
            continue
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    path = os.path.join(parent, entry.name)
                    try:
                        # Never resolve a link to decide whether it hides a directory.
                        if entry.is_symlink():
                            failed(None)
                        elif entry.is_dir(follow_symlinks=False):
                            pending.append(path)
                        elif entry.name.endswith(".jsonl"):
                            st = entry.stat(follow_symlinks=False)
                            if stat.S_ISREG(st.st_mode):
                                yield path, st
                            else:
                                failed(None)
                    except OSError as exc:
                        failed(exc)
        except OSError as exc:
            failed(exc)
        finally:
            os.close(fd)


def _read_batch(stream, config, agent, end, context, now):
    responses, reports, unread = [], [], 0

    start = stream.tell()
    for _ in range(_BATCH):
        at = stream.tell()
        if at >= end or at - start >= _LINE:
            break
        raw = stream.readline(min(end - at, _LINE + 1))
        if context.get("skipping") or len(raw) > _LINE:
            unread += int(not context.get("skipping"))
            context["skipping"] = not raw.endswith(b"\n")
            continue
        if not raw.endswith(b"\n"):
            # The writer may still be appending this record.
            stream.seek(at)
            break
        try:
            response, report, bad = parse_line(config, agent, raw, context, now)
        except AfterSweep:
            stream.seek(at)
            break
        unread += bad
        if response:
            responses.append((response, at, bad))
        if report:
            reports.append(report)
    return responses, reports, unread


def _cursor(db, key):
    return db.execute("SELECT position,context,unread FROM token_files WHERE file=?", (key,)).fetchone()


def _scan(db, config, agent, roots, stop, now, write_lock):
    login = _agent_login_key(agent) or ""
    errors = 0

    def failed(exc):
        nonlocal errors
        errors += 1

    def progress(scanning):
        db.execute("INSERT OR REPLACE INTO token_progress VALUES (?,?,?,?,?,?,?,?)",
                   (agent, login, now.timestamp(), scanning, done, total, unread, errors))

    def durable_unread():
        return db.execute("SELECT coalesce(sum(unread),0) FROM token_files WHERE agent=? AND login=?",
                          (agent, login)).fetchone()[0]

    done = total = 0
    unread = durable_unread()
    with write_lock():
        progress(True)
    pending = []
    inventory_version = db.execute("PRAGMA data_version").fetchone()
    for root in roots:
        for path, st in _files(root, failed):
            if stop.is_set():
                return
            key = digest(agent, login, path, st.st_dev, st.st_ino)
            row = _cursor(db, key)
            offset, state, bad = row or (0, "{}", 0)
            if st.st_size < offset and db.execute("PRAGMA data_version").fetchone() != inventory_version:
                # A different connection may have checkpointed a refill
                # between the directory stat and our first cursor lookup.
                try:
                    fresh = os.stat(path, follow_symlinks=False)
                except OSError as exc:
                    failed(exc)
                    continue
                if not os.path.samestat(st, fresh):
                    errors += 1
                    continue
                st = fresh
            if st.st_size < offset:
                # A complete line may never arrive before the file regrows
                # past its old cursor. Checkpoint the new generation now.
                with write_lock(), db:
                    db.execute("BEGIN IMMEDIATE")
                    if _cursor(db, key) != row:
                        db.rollback()
                        return
                    offset, state = 0, json.dumps({"series": os.urandom(16).hex()})
                    row = (offset, state, bad)
                    db.execute("UPDATE token_files SET position=?,context=? WHERE file=?", (offset, state, key))
            done += offset
            total += st.st_size
            if offset < st.st_size:
                pending.append((path, st, key, row, offset, state, bad))
    with write_lock():
        progress(True)
    for path, st, key, row, offset, state, bad in pending:
        if stop.is_set():
            return
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                if not os.path.samestat(st, os.fstat(fd)):
                    errors += 1
                    continue
                stream.seek(offset)
                context = json.loads(state)
                while offset < st.st_size and not stop.is_set():
                    responses, reports, extra = _read_batch(
                        stream, config, agent, st.st_size, context, now
                    )
                    position = stream.tell()
                    if position == offset:
                        break
                    with write_lock(), db:
                        db.execute("BEGIN IMMEDIATE")
                        if _cursor(db, key) != row:
                            # Another screen advanced the file. Retry on the next sweep.
                            db.rollback()
                            return
                        for response, position_in_file, damaged in responses:
                            if agent == "codex":
                                if "series" not in context:
                                    context["series"] = os.urandom(16).hex()
                                updates, change = reconcile(db, context["series"], login, position_in_file,
                                                            response, damaged)
                                extra += change
                                for update in updates:
                                    _add(db, agent, login, update)
                            else:
                                _add(db, agent, login, response)
                        for report in reports:
                            backfill_transcript(db, report, now.timestamp())
                        done += position - offset
                        unread += extra
                        bad += extra
                        row = (position, json.dumps(context), bad)
                        db.execute("INSERT OR REPLACE INTO token_files VALUES (?,?,?,?,?,?)", (key, agent, login, *row))
                        progress(True)
                    offset = position
                    yield position
        except OSError as exc:
            failed(exc)
    if not stop.is_set():
        # Another scanner can finish a file before this inventory sees it.
        with write_lock(), db:
            db.execute("BEGIN IMMEDIATE")
            unread = durable_unread()
            progress(False)
        return True


def scan_tokens(config, *, agent=None, stop=None, now=None, finished=None):
    """Iterate a sweep, optionally recording which agents published final progress this time."""
    stop = stop or threading.Event()
    now = now or datetime.now(timezone.utc)
    try:
        local = quota_history_path(config).parent == config.state_root
        with ExitStack() as stack:
            # A first scan can be the only writer in an explicit state directory.
            # Establish its identity under both locks, then release the project
            # lock before walking or reading any transcripts.
            # A calibration sweep shares SQLite with concurrent usage updates.
            # Order each write behind their existing lock, never the inventory,
            # transcript reads, or a yield. Background sweeps stay independent.
            write_lock = partial(_usage_locked, config) if agent is not None else nullcontext
            with identity_locked(config) if local and agent is None else write_lock():
                db = stack.enter_context(history_writer(config))
                if local:
                    claim(config)
                with db:
                    for sql in _SCHEMA:
                        db.execute(sql)
            for provider in ("codex", "claude"):
                if stop.is_set():
                    return
                if agent is not None and agent != provider:
                    continue
                if provider == "codex":
                    home = _codex_home()
                    roots = (home / "sessions", home / "archived_sessions")
                else:
                    roots = (_claude_home() / "projects",)
                published = yield from _scan(db, config, provider, roots, stop, now, write_lock)
                if published and finished is not None:
                    finished.add(provider)
    except (*_ERRORS, ValueError, OverflowError, TypeError, AttributeError):
        return


@contextmanager
def background_tokens(config):
    """Run only for the life of an interactive screen."""
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            for _ in scan_tokens(config, stop=stop):
                if stop.is_set():
                    return
            stop.wait(60)

    thread = threading.Thread(target=worker, name="agroute-token-ledger", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


@contextmanager
def _reader(config):
    path = quota_history_path(config)
    if path.parent == config.state_root:
        check(config)
    with open_sqlite_readonly(path, timeout=_BUSY_SECONDS) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise AgRouteError("unsupported history version")
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row
        db.text_factory = lambda b: b.decode(errors="surrogateescape")
        yield db


def _slices(db, agent, login, since, until):
    sql = """SELECT *,
        (SELECT min(measured) FROM token_responses WHERE slice_id=token_slices.id) AS first_at,
        (SELECT max(measured) FROM token_responses WHERE slice_id=token_slices.id) AS last_at
        FROM token_slices WHERE 1"""
    params = []
    for clause, value in (("agent=?", agent), ("login=?", (login or "") if login is not ... else None),
                          ("start>=?", _epoch(since)), ("start<?", _epoch(until))):
        if value is not None:
            sql += " AND " + clause
            params.append(value)
    result = []
    valid = True
    cutoff = datetime.now(timezone.utc).timestamp()
    for row in db.execute(sql + " ORDER BY start, agent, login, model, speed, service_tier", params):
        if not (
            row["agent"] in ("codex", "claude")
            and isinstance(row["login"], str) and (not row["login"] or _LOGIN.fullmatch(row["login"]))
            and all(row[k] == "" or label(row[k]) for k in ("model", "speed", "service_tier"))
            and type(row["start"]) is int and row["start"] > 0 and row["start"] % 600 == 0
            and all(type(row[k]) in (int, float) and row["start"] <= row[k] < row["start"] + 600
                    for k in ("first_at", "last_at"))
            and row["last_at"] <= cutoff
            and all(type(row[k]) is int and row[k] >= 0 for k in _CATEGORIES)
            and any(row[k] for k in _CATEGORIES)
        ):
            valid = False
            continue
        item = dict(row)
        del item["id"]
        for key in ("start", "first_at", "last_at"):
            item[key] = format_timestamp(item[key])
        for key in ("login", "model", "speed", "service_tier"):
            item[key] = item[key] or None
        result.append(item)
    return result, valid


def read_token_slices(config, *, agent=None, login=..., since=None, until=None):
    """Select UTC slice starts in [since, until). None identifies the default login."""
    try:
        with _reader(config) as db:
            return _slices(db, agent, login, since, until)[0]
    except _ERRORS:
        return []


def _progress(db, agent, login):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='token_progress'").fetchone():
        return {"status": "not measured"}
    where = "agent=?" if login is ... else "agent=? AND login=?"
    args = (agent,) if login is ... else (agent, login or "")
    rows = db.execute(f"SELECT * FROM token_progress WHERE {where}", args).fetchall()
    if not rows:
        return {"status": "not measured"}
    fields = ("bytes_read", "bytes_total", "unread", "files_unreadable")
    if not all(
        row["scanning"] in (0, 1) and row["bytes_read"] <= row["bytes_total"]
        and all(type(row[k]) is int and row[k] >= 0 for k in fields)
        and type(row["sweep_at"]) in (int, float) and 0 < row["sweep_at"] <= datetime.now(timezone.utc).timestamp()
        for row in rows
    ):
        return {"status": "unavailable"}
    result = {k: sum(row[k] for row in rows) for k in fields}
    result["sweep_at"] = format_timestamp(min(row["sweep_at"] for row in rows))
    for name, order in (("first_at", "ASC"), ("last_at", "DESC")):
        row = db.execute(f"SELECT (SELECT measured FROM token_responses WHERE slice_id=token_slices.id "
                         f"ORDER BY measured {order} LIMIT 1) AS observed FROM token_slices WHERE {where} "
                         f"ORDER BY start {order}, observed {order} LIMIT 1", args).fetchone()
        result[name] = format_timestamp(row[0]) if row else None
    result["status"] = (
        "scanning" if any(row["scanning"] for row in rows)
        else "incomplete" if result["unread"] or result["files_unreadable"]
        or result["bytes_read"] < result["bytes_total"]
        else "complete" if result["first_at"] else "not measured"
    )
    return result


def _snapshot(config, agent, login, interval):
    try:
        if agent not in ("codex", "claude") or not quota_history_path(config).exists():
            return {"status": "not measured"}, []
        with _reader(config) as db:
            result = _progress(db, agent, login)
            if interval is None or result["status"] in ("not measured", "unavailable"):
                return result, []
            counts, valid = _slices(db, agent, login, *interval)
            if not valid:
                result["status"] = "incomplete"
            return result, counts
    except (*_ERRORS, ValueError, TypeError, OverflowError):
        return {"status": "unavailable"}, []


def token_progress(config, *, agent, login=...):
    """Coverage and scan progress, independent of whether a model has a price."""
    return _snapshot(config, agent, login, None)[0]


def read_token_snapshot(config, *, agent, login=None, since=None, until=None):
    """One consistent read of progress and slices for a login. Skipped rows invalidate coverage."""
    return _snapshot(config, agent, login, (since, until))
