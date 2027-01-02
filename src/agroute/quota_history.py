"""Best-effort history of accepted subscription quota readings."""

from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
import re
import sqlite3

from .files import shared_spool_dir
from .route_store import _is_non_regular_file, open_sqlite_readonly
from .source_reads import connect_db
from .validation import AgRouteError, format_timestamp, parse_timestamp

SCHEMA_VERSION = 1
RESET_JITTER_TOLERANCE_SECONDS = 60.0
_BUSY_SECONDS = 0.010
_MANUAL = frozenset({"set", "clear"})
_SOURCES = _MANUAL | {"probe", "transcript", "status_line", "ingest"}
_WINDOWS = ("session_5h", "weekly_7d")
_LOGIN = re.compile(r"[0-9a-f]{12}")
_MIN_EPOCH = datetime.min.replace(tzinfo=timezone.utc).timestamp()
_END_EPOCH = datetime.max.replace(tzinfo=timezone.utc).timestamp()

_READING_COLUMNS = """
id, agent, login, plan_reported, plan_used, pool, window, window_reported, window_minutes, used_pct, reset_at,
first_measured_at, last_measured_at, source, present, rate_limited, latest
"""
_SCHEMA = """
CREATE TABLE quota_readings (
    id INTEGER PRIMARY KEY,
    agent TEXT NOT NULL,
    login TEXT,
    plan_reported TEXT,
    plan_used TEXT,
    pool TEXT,
    window TEXT,
    window_reported TEXT,
    window_minutes REAL,
    used_pct REAL,
    reset_at REAL,
    first_measured_at REAL NOT NULL,
    last_measured_at REAL NOT NULL,
    source TEXT NOT NULL,
    present INTEGER,
    rate_limited INTEGER,
    latest INTEGER NOT NULL,
    seen_at REAL,
    rejection_active INTEGER,
    companion_id INTEGER
)
"""
_LATEST_INDEX = """
CREATE INDEX quota_readings_latest ON quota_readings (agent, login, pool, window)
WHERE latest = 1
"""
_SERIES_INDEX = """
CREATE INDEX quota_readings_series ON quota_readings (agent, login, pool, window, id)
"""
_ORDER_INDEX = """
CREATE INDEX IF NOT EXISTS quota_readings_order ON quota_readings (first_measured_at, id)
"""
_LABEL = re.compile(r"[A-Za-z0-9 ._+-]{1,64}")


@dataclass(frozen=True)
class QuotaReading:
    pool: str | None
    window: str | None
    measured_at: datetime
    window_minutes: float | None = None
    used_pct: float | None = None
    reset_at: str | None = None
    present: bool | None = True
    source: str | None = None
    rate_limited: bool | None = None
    window_reported: str | None = None


@dataclass(frozen=True)
class QuotaCoverage:
    """Pools whose missing windows this report can establish."""
    only: tuple[str, ...] | None = None
    exclude: tuple[str, ...] = ()

    def covers(self, pool):
        return (self.only is None or pool in self.only) and pool not in self.exclude


@dataclass(frozen=True)
class QuotaReport:
    agent: str
    login: str | None
    plan_reported: str | None
    plan_used: str | None
    source: str
    measured_at: datetime
    readings: tuple[QuotaReading, ...] = ()
    coverage: QuotaCoverage | None = None
    reported_series: tuple[tuple[str, str | None], ...] = ()


def quota_history_path(config):
    spool = shared_spool_dir(config)
    return (config.state_root if spool is None else spool) / "quota_history.sqlite3"


def quota_history_label(value: object) -> str | None:
    """Keep a provider label verbatim when it meets the history's label rules."""
    if (
        isinstance(value, str)
        and value not in (".", "..")
        and value.strip() == value
        and _LABEL.fullmatch(value) is not None
    ):
        return value
    return None


def _epoch(value):
    if value is None:
        return None
    return (value if isinstance(value, datetime) else parse_timestamp(value)).timestamp()


def _same_reset(previous, reset):
    if previous is None or reset is None:
        return previous == reset
    return abs(previous - reset) <= RESET_JITTER_TOLERANCE_SECONDS


def _same_percentage(previous, incoming):
    if previous is None or incoming is None:
        return previous == incoming
    # Multiplying a utilization fraction by 100 can land one float away
    # from a directly reported percentage. Compare with the stored value.
    return math.nextafter(previous, incoming) == incoming


def _valid_time(value):
    return type(value) in (int, float) and _MIN_EPOCH <= value < _END_EPOCH


def _valid_row(row):
    """Validate SQLite values before a row can participate in history."""
    login, pool, window = row["login"], row["pool"], row["window"]
    first, last, reset = row["first_measured_at"], row["last_measured_at"], row["reset_at"]
    minutes, pct = row["window_minutes"], row["used_pct"]
    return (
        type(row["id"]) is int and row["id"] > 0
        and quota_history_label(row["agent"]) is not None
        and (login is None or isinstance(login, str) and _LOGIN.fullmatch(login) is not None)
        and all(value is None or quota_history_label(value) is not None
                for value in (row["plan_reported"], row["plan_used"], pool, row["window_reported"]))
        and (window is None and pool is None or window in _WINDOWS and pool is not None)
        and (minutes is None or type(minutes) in (int, float) and math.isfinite(minutes) and minutes > 0)
        and (pct is None or type(pct) in (int, float) and 0 <= pct <= 100)
        and (reset is None or _valid_time(reset))
        and _valid_time(first) and _valid_time(last) and first <= last
        and row["source"] in _SOURCES
        and row["present"] in (None, 0, 1)
        and row["rate_limited"] in (None, 0, 1)
        and row["latest"] in (0, 1)
    )


def _history_rows(db, query, params):
    db.row_factory = sqlite3.Row
    # A malformed TEXT value must not abort iteration before we can skip its row.
    db.text_factory = lambda value: value.decode("utf-8", errors="surrogateescape")
    return (row for row in db.execute(query, params) if _valid_row(row))


def _same_plan(agent, previous, incoming):
    if previous == incoming:
        return True
    if previous is None or incoming is None:
        return False
    from .config import OTHER_PLAN, reported_plan_slug

    prev_slug = reported_plan_slug(agent, previous)
    new_slug = reported_plan_slug(agent, incoming)
    if prev_slug is None or new_slug is None or prev_slug != new_slug:
        return False
    if prev_slug == OTHER_PLAN:
        return previous.casefold() == incoming.casefold()
    return True


# Only these Antigravity table labels and bucket IDs identify the same pool.
# Keep each row's original spelling. Routing aliases can combine unrelated groups.
_AGY_POOLS = (
    ("gemini", "Gemini Models"),
    ("3p", "Claude and GPT models"),
    ("gemini-argon-wtu", "Gemini 4 Argon"),
)


def _pool_labels(agent, pool):
    if agent == "agy":
        for pair in _AGY_POOLS:
            if pool in pair:
                return pair
    return (pool,)


def pool_identity(agent, pool):
    """Group readings by the writer's exact aliases while retaining their display labels."""
    return _pool_labels(agent, pool)[0]


def _last_stated(db, report, reading, previous, column, now):
    value = previous[column]
    if value is not None:
        return value
    # Keep each lookup ordered by the series index, including for aliases.
    newest = None
    for pool in _pool_labels(report.agent, reading.pool):
        rows = _history_rows(
            db,
            f"SELECT {_READING_COLUMNS} FROM quota_readings "
            f"WHERE agent = ? AND login IS ? AND pool IS ? AND window IS ? "
            # A historical import keeps seen_at on a non-latest row.
            "AND (latest=1 OR seen_at IS NULL) "
            f"AND first_measured_at <= ? AND {column} IS NOT NULL "
            "ORDER BY id DESC",
            (report.agent, report.login, pool, reading.window, now),
        )
        row = next(rows, None)
        if row is not None and (newest is None or row["id"] > newest["id"]):
            newest = row
    return None if newest is None else newest[column]


def _same_provenance(first, second):
    return first == second or {first, second}.isdisjoint(_MANUAL)


def _measurement_rows(db, previous):
    """The newest row can point to the other measurement, in either arrival order."""
    companion = None
    link = previous["companion_id"]
    if type(link) is int and 0 < link < previous["id"]:
        rows = _history_rows(
            db, f"SELECT {_READING_COLUMNS} FROM quota_readings "
            "WHERE id = ? AND agent = ? AND login IS ? AND window IS ? "
            "AND present IS ? AND latest = 0 AND last_measured_at <= ?",
            (link, previous["agent"], previous["login"], previous["window"],
             previous["present"], previous["seen_at"]),
        )
        companion = next(rows, None)
        if companion is not None and (
            companion["pool"] not in _pool_labels(previous["agent"], previous["pool"])
            or not _same_provenance(previous["source"], companion["source"])
        ):
            companion = None
    pct, status = (previous, companion) if previous["used_pct"] is not None else (companion, previous)
    if pct is not None and pct["used_pct"] is None:
        pct = None
    if status is not None and (status["used_pct"] is not None or status["rate_limited"] != previous["rejection_active"]):
        status = None
    return pct, status


def _record(db, report, reading, previous, now):
    measured = reading.measured_at.timestamp()
    source = reading.source or report.source
    if measured > now:
        return
    reset = _epoch(reading.reset_at)
    if previous is not None and previous["seen_at"] <= now:
        last = previous["seen_at"]
        if measured < last or (source == "transcript" and measured == last):
            return
    if source == "transcript" and report.agent == "codex" and db.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='quota_backfill'"
    ).fetchone():
        # Consume the matching historical copy only after accepting the live
        # timestamp. The normal live path can then compress or promote it.
        # When a compressed backfill run spans past this timestamp, keep its
        # other endpoint instead of discarding the rest of the run.
        db.execute(
            "DELETE FROM quota_readings WHERE agent=? AND login IS ? AND pool IS ? AND window IS ? "
            "AND first_measured_at=? AND last_measured_at=? AND used_pct IS ? AND latest=0 AND seen_at IS NOT NULL",
            (report.agent, report.login, reading.pool, reading.window, measured, measured, reading.used_pct),
        )
        db.execute(
            "UPDATE quota_readings SET first_measured_at=last_measured_at "
            "WHERE agent=? AND login IS ? AND pool IS ? AND window IS ? "
            "AND first_measured_at=? AND last_measured_at>? AND used_pct IS ? AND latest=0 AND seen_at IS NOT NULL",
            (report.agent, report.login, reading.pool, reading.window, measured, measured, reading.used_pct),
        )
        db.execute(
            "UPDATE quota_readings SET last_measured_at=first_measured_at, seen_at=first_measured_at "
            "WHERE agent=? AND login IS ? AND pool IS ? AND window IS ? "
            "AND first_measured_at<? AND last_measured_at=? AND used_pct IS ? AND latest=0 AND seen_at IS NOT NULL",
            (report.agent, report.login, reading.pool, reading.window, measured, measured, reading.used_pct),
        )
    active = False
    companion_id = None
    if previous is not None and previous["seen_at"] <= now:
        last = previous["seen_at"]
        pct_row, status_row = _measurement_rows(db, previous)
        old_pct = pct_row["used_pct"] if pct_row is not None else None
        same_pct = _same_percentage(old_pct, reading.used_pct)
        old_reset = _last_stated(db, report, reading, previous, "reset_at", now) if reset is not None else None
        same_reset = reset is None or _same_reset(old_reset, reset)
        same_presence = previous["present"] == reading.present
        same_source = _same_provenance(previous["source"], source)
        same_limit = (
            same_presence and same_reset
            and (report.plan_used is None or _last_stated(db, report, reading, previous, "plan_used", now) == report.plan_used)
            and (
                report.plan_reported is None
                or _same_plan(report.agent, _last_stated(db, report, reading, previous, "plan_reported", now), report.plan_reported)
            )
            and (
                reading.window_minutes is None
                or _last_stated(db, report, reading, previous, "window_minutes", now) == reading.window_minutes
            )
            and same_source
        )
        active = previous["rejection_active"]
        if (
            same_limit
            and (reading.used_pct is None or same_pct)
            and (reading.rate_limited is None or active == reading.rate_limited)
        ):
            # An event can advance the series clock without measuring a percentage.
            if measured > last:
                db.execute("UPDATE quota_readings SET seen_at = ? WHERE id = ?", (measured, previous["id"]))
                if reading.used_pct is not None:
                    db.execute("UPDATE quota_readings SET last_measured_at = ? WHERE id = ?", (measured, pct_row["id"]))
                if reading.rate_limited is not None and status_row is not None:
                    db.execute("UPDATE quota_readings SET last_measured_at = ? WHERE id = ?", (measured, status_row["id"]))
                if (reading.used_pct is None and reading.rate_limited is None
                        and previous["used_pct"] is None and previous["rate_limited"] is None):
                    db.execute("UPDATE quota_readings SET last_measured_at = ? WHERE id = ?", (measured, previous["id"]))
            return
        if (not same_presence or not same_source or (old_reset is not None and not same_reset)
                or (not same_pct and reading.used_pct is not None and old_pct is not None and reading.used_pct < old_pct)):
            active = False
        elif reading.used_pct is not None and reading.rate_limited is None and status_row is not None:
            companion_id = status_row["id"]
        elif same_limit and reading.used_pct is None and pct_row is not None:
            companion_id = pct_row["id"]
    if reading.rate_limited is not None:
        active = reading.rate_limited
    if previous is not None:
        db.execute("UPDATE quota_readings SET latest = 0, seen_at = NULL, rejection_active = NULL, "
                   "companion_id = NULL WHERE id = ?", (previous["id"],))
    db.execute(
        """INSERT INTO quota_readings (
            agent, login, plan_reported, plan_used, pool, window, window_reported, window_minutes, used_pct,
            reset_at, first_measured_at, last_measured_at, source, present, rate_limited, latest,
            seen_at, rejection_active, companion_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
        (
            report.agent, report.login, report.plan_reported, report.plan_used, reading.pool,
            reading.window, reading.window_reported, reading.window_minutes, reading.used_pct, reset,
            measured, measured, source, reading.present, reading.rate_limited, measured, active, companion_id,
        ),
    )


def _latest_rows(db, report):
    return {
        (pool_identity(report.agent, row["pool"]), row["window"]): row
        for row in _history_rows(
            db, f"SELECT {_READING_COLUMNS}, seen_at, rejection_active, companion_id FROM quota_readings "
            "WHERE latest = 1 AND agent = ? AND login IS ? ORDER BY id",
            (report.agent, report.login),
        )
        if _valid_time(row["seen_at"]) and row["seen_at"] >= row["last_measured_at"]
        and row["rejection_active"] in (0, 1)
    }


def _series_key(agent, latest, pool, window, now):
    pool = pool_identity(agent, pool)
    if pool is not None and window is None:
        # Bare tiers default to weekly unless history identifies a single
        # session window. Never borrow evidence across logins or clock rollbacks.
        session = latest.get((pool, "session_5h"))
        weekly = latest.get((pool, "weekly_7d"))
        window = "weekly_7d"
        if session is not None and session["seen_at"] <= now and (
            weekly is None or weekly["seen_at"] > now or (session["present"] and not weekly["present"])
        ):
            window = "session_5h"
    return pool, window


def _matching_window(db, report, reading):
    # A bare tier has no duration in its replay identity. Search both indexed
    # endpoints before resolving it against potentially newer live history.
    windows = _WINDOWS if reading.window is None else (reading.window, reading.window)
    at = reading.measured_at.timestamp()
    params = (report.agent, report.login, reading.pool, *windows, at, reading.used_pct)
    match = db.execute(
        "SELECT window FROM quota_readings WHERE agent=? AND login IS ? AND pool=? AND window IN (?,?) "
        "AND first_measured_at=? AND used_pct IS ? AND present=1 "
        "UNION ALL SELECT window FROM quota_readings WHERE agent=? AND login IS ? AND pool=? AND window IN (?,?) "
        "AND last_measured_at=? AND used_pct IS ? AND present=1 LIMIT 1",
        (*params, *params),
    ).fetchone()
    if match:
        return match[0]
    # Compressed runs also cover interior replay timestamps. Using unary `+`
    # on first_measured_at steers SQLite to quota_backfill_end (last_measured_at >= at)
    # so chronological inserts stay O(log N) instead of scanning all prior rows.
    for window in (windows if reading.window is None else (reading.window,)):
        interior = db.execute(
            "SELECT window FROM quota_readings WHERE agent=? AND login IS ? AND pool=? AND window=? "
            "AND last_measured_at>=? AND +first_measured_at<=? AND used_pct IS ? AND present=1 LIMIT 1",
            (report.agent, report.login, reading.pool, window, at, at, reading.used_pct),
        ).fetchone()
        if interior:
            return interior[0]
    return None


def _reading_key(db, report, latest, reading, now):
    if (reading.pool and reading.window is None and report.agent == "codex"
            and report.source == "transcript" and db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='quota_backfill'"
            ).fetchone()):
        if window := _matching_window(db, report, reading):
            return reading.pool, window
    return _series_key(report.agent, latest, reading.pool, reading.window, now)


def _record_report(db, report, now):
    if report.measured_at.timestamp() > now:
        return
    latest = _latest_rows(db, report)
    series = {_reading_key(db, report, latest, r, now): r for r in report.readings}
    resolved = {(reading.pool, reading.window): key for key, reading in series.items()}
    reported_series = {
        resolved.get((pool, window)) or _series_key(report.agent, latest, pool, window, now)
        for pool, window in report.reported_series
    }
    for key, reading in series.items():
        if key[1] != reading.window:
            reading = replace(reading, window=key[1])
        _record(db, report, reading, latest.get(key), now)
    if report.coverage or report.source == "clear":
        if series:
            latest = _latest_rows(db, report)
        removed = False
        for key, row in latest.items():
            if (
                row["present"]
                and (report.coverage is None or report.coverage.covers(key[0]))
                and row["seen_at"] <= report.measured_at.timestamp()
                and key not in reported_series
            ):
                missing = QuotaReading(row["pool"], row["window"], report.measured_at, present=False)
                _record(db, report, missing, row, now)
                removed = True
        account = latest.get((None, None))
        if report.source == "clear" and (not removed or account is not None and account["rate_limited"] is not None):
            _record(db, report, QuotaReading(None, None, report.measured_at, present=None), account, now)


@contextmanager
def history_writer(config):
    """Open a verified history store with one immediate transaction in progress."""
    path = quota_history_path(config)
    if any(_is_non_regular_file(path.with_name(path.name + suffix)) for suffix in ("", "-journal", "-wal", "-shm")):
        raise AgRouteError("unsafe history store")
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect_db(path, timeout=_BUSY_SECONDS, isolation_level=None) as db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None:
                raise AgRouteError("unknown history store")
            db.execute(_SCHEMA)
            db.execute(_LATEST_INDEX)
            db.execute(_SERIES_INDEX)
            db.execute(_ORDER_INDEX)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise AgRouteError("unsupported history version")
        else:
            db.execute(_ORDER_INDEX)
        yield db


def record_quota_history(config, reports, now_dt):
    """Record a batch in one short transaction. SQLite or filesystem failures skip it."""
    if not reports:
        return
    try:
        with history_writer(config) as db:
            for report in reports:
                _record_report(db, report, now_dt.timestamp())
            db.commit()
    except (OSError, sqlite3.Error, AgRouteError):
        return


def _is_backfill_row(row):
    return (
        row["source"] == "transcript"
        and row["present"] == 1
        and row["latest"] == 0
        and row["seen_at"] is not None
        and row["rate_limited"] is None
    )


def _same_backfill_run(previous, *, plan_reported, plan_used, window_reported,
                       window_minutes, used_pct, reset_at):
    return (
        previous["plan_reported"] == plan_reported
        and previous["plan_used"] == plan_used
        and previous["window_reported"] == window_reported
        and previous["window_minutes"] == window_minutes
        and _same_percentage(previous["used_pct"], used_pct)
        and _same_reset(previous["reset_at"], reset_at)
    )


def backfill_transcript(db, report, now):
    """Insert dated evidence without changing the live comparison state or inferring removals."""
    latest = None
    factories = db.row_factory, db.text_factory
    try:
        for reading in report.readings:
            at = reading.measured_at.timestamp()
            if at > now or not reading.pool or _matching_window(db, report, reading):
                continue
            if reading.window is None:
                if latest is None:
                    # The ledger compares cursor tuples after every batch. History
                    # reads install sqlite3.Row, so restore the ledger's factories.
                    latest = _latest_rows(db, report)
                _, window = _series_key(report.agent, latest, reading.pool, None, now)
                reading = replace(reading, window=window)
            reset = _epoch(reading.reset_at)
            # Extend the immediately preceding unchanged backfill run when no
            # other reading in this series or account-level plan change falls
            # between it and the new timestamp.
            db.row_factory = sqlite3.Row
            db.text_factory = lambda value: value.decode("utf-8", errors="surrogateescape")
            prev = db.execute(
                f"SELECT {_READING_COLUMNS}, seen_at FROM quota_readings "
                "WHERE agent=? AND login IS ? AND pool=? AND window=? AND last_measured_at <= ? "
                "ORDER BY last_measured_at DESC, id DESC LIMIT 1",
                (report.agent, report.login, reading.pool, reading.window, at),
            ).fetchone()
            if (
                prev is not None
                and _valid_row(prev)
                and _is_backfill_row(prev)
                and _same_backfill_run(
                    prev,
                    plan_reported=report.plan_reported,
                    plan_used=report.plan_used,
                    window_reported=reading.window_reported,
                    window_minutes=reading.window_minutes,
                    used_pct=reading.used_pct,
                    reset_at=reset,
                )
                and not db.execute(
                    "SELECT 1 FROM quota_readings "
                    "WHERE agent=? AND login IS ? AND pool=? AND window=? "
                    "AND first_measured_at > ? AND first_measured_at <= ? LIMIT 1",
                    (report.agent, report.login, reading.pool, reading.window, prev["last_measured_at"], at),
                ).fetchone()
                and not db.execute(
                    # Unary `+` steers SQLite to quota_readings_order (first_measured_at)
                    # instead of scanning every (agent, login) row through quota_backfill.
                    "SELECT 1 FROM quota_readings "
                    "WHERE +agent=? AND login IS ? "
                    "AND first_measured_at > ? AND first_measured_at <= ? "
                    "AND ((plan_reported IS NOT NULL AND plan_reported IS NOT ?) "
                    "     OR (plan_used IS NOT NULL AND plan_used IS NOT ?)) LIMIT 1",
                    (report.agent, report.login, prev["last_measured_at"], at,
                     report.plan_reported, report.plan_used),
                ).fetchone()
            ):
                if at > prev["last_measured_at"]:
                    db.execute(
                        "UPDATE quota_readings SET last_measured_at = ?, seen_at = ? WHERE id = ?",
                        (at, at, prev["id"]),
                    )
                continue
            db.execute(
                """INSERT INTO quota_readings (
                    agent, login, pool, window, plan_reported, plan_used, window_reported, window_minutes,
                    used_pct, reset_at, first_measured_at, last_measured_at, seen_at, source, present, latest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'transcript', 1, 0)""",
                (report.agent, report.login, reading.pool, reading.window,
                 report.plan_reported, report.plan_used, reading.window_reported, reading.window_minutes,
                 reading.used_pct, reset, at, at, at),
            )
    finally:
        db.row_factory, db.text_factory = factories


def _has_barrier(timestamps, after, up_to):
    if not timestamps:
        return False
    idx = bisect_right(timestamps, after)
    return idx < len(timestamps) and timestamps[idx] <= up_to


def compact_transcript_runs(db):
    """Merge consecutive unchanged transcript backfill rows in place inside an active transaction."""
    factories = db.row_factory, db.text_factory
    merged = 0
    updated = 0

    try:
        db.row_factory = sqlite3.Row
        db.text_factory = lambda value: value.decode("utf-8", errors="surrogateescape")

        # Collect account-level plan-change timestamps (including pool IS NULL rows)
        # before any mutation so merges never cross a plan change.
        plan_barriers = {}
        last_plan = {}
        plan_rows = db.execute(
            f"SELECT {_READING_COLUMNS} FROM quota_readings "
            "WHERE plan_reported IS NOT NULL OR plan_used IS NOT NULL "
            "ORDER BY first_measured_at, id"
        )
        for row in plan_rows:
            if not _valid_row(row):
                continue
            acct = (row["agent"], row["login"])
            prev = last_plan.get(acct, (None, None))
            reported = row["plan_reported"] if row["plan_reported"] is not None else prev[0]
            used = row["plan_used"] if row["plan_used"] is not None else prev[1]
            if acct in last_plan and (reported, used) != prev:
                plan_barriers.setdefault(acct, []).append(row["first_measured_at"])
            last_plan[acct] = (reported, used)

        # Fetch distinct series before mutating any row.
        series_list = db.execute(
            "SELECT DISTINCT agent, login, pool, window FROM quota_readings "
            "WHERE pool IS NOT NULL AND window IS NOT NULL"
        ).fetchall()

        for series in series_list:
            agent, login, pool, window = series["agent"], series["login"], series["pool"], series["window"]
            rows = db.execute(
                f"SELECT {_READING_COLUMNS}, seen_at FROM quota_readings "
                "WHERE agent=? AND login IS ? AND pool=? AND window=? "
                "ORDER BY first_measured_at, last_measured_at, id",
                (agent, login, pool, window),
            ).fetchall()

            # Track every endpoint of non-backfill (and invalid) rows as merge barriers
            # so overlapping compressed rows never let backfill rows merge past them.
            barriers = []
            for row in rows:
                if not _valid_row(row) or not _is_backfill_row(row):
                    first = row["first_measured_at"]
                    last = row["last_measured_at"]
                    if _valid_time(first):
                        barriers.append(first)
                    if _valid_time(last) and last != first:
                        barriers.append(last)
            barriers.sort()
            acct_plan_ts = plan_barriers.get((agent, login), ())

            updates = []
            delete_ids = []
            run_row = None
            run_last = None
            run_changed = False

            def commit_run():
                nonlocal run_row, run_last, run_changed
                if run_row is not None and run_changed:
                    updates.append((run_last, run_last, run_row["id"]))
                run_row = None
                run_last = None
                run_changed = False

            for row in rows:
                if not _valid_row(row) or not _is_backfill_row(row):
                    commit_run()
                    continue
                if (
                    run_row is not None
                    and _same_backfill_run(
                        run_row,
                        plan_reported=row["plan_reported"],
                        plan_used=row["plan_used"],
                        window_reported=row["window_reported"],
                        window_minutes=row["window_minutes"],
                        used_pct=row["used_pct"],
                        reset_at=row["reset_at"],
                    )
                    and not _has_barrier(barriers, run_last, row["first_measured_at"])
                    and not _has_barrier(acct_plan_ts, run_last, row["first_measured_at"])
                ):
                    delete_ids.append((row["id"],))
                    if row["last_measured_at"] > run_last:
                        run_last = row["last_measured_at"]
                        run_changed = True
                else:
                    commit_run()
                    run_row = row
                    run_last = row["last_measured_at"]
                    run_changed = False
            commit_run()

            if updates:
                db.executemany(
                    "UPDATE quota_readings SET last_measured_at = ?, seen_at = ? WHERE id = ?",
                    updates,
                )
                updated += len(updates)
            if delete_ids:
                db.executemany("DELETE FROM quota_readings WHERE id = ?", delete_ids)
                merged += len(delete_ids)

        return {"merged": merged, "updated": updated}
    finally:
        db.row_factory, db.text_factory = factories


def compact_quota_history(config):
    """Safely compact consecutive unchanged transcript backfill runs in the history store."""
    with history_writer(config) as db:
        stats = compact_transcript_runs(db)
        db.commit()
    return stats


class _ProgressAbort(Exception):
    """Carry a callback exception past SQLite's readonly OSError fallback."""

    def __init__(self, exc):
        self.exc = exc


def _read_quota_rows(config, *, agent=None, login=..., pool=None, window=None, since=None, now=None, progress=None):
    """Read validated rows in measurement order with epoch timestamps and int flags."""
    clauses = ["first_measured_at <= ?"]
    cutoff = datetime.now(timezone.utc).timestamp() if now is None else _epoch(now)
    params = [cutoff]
    for column, value in (("agent", agent), ("pool", pool), ("window", window)):
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    if login is not ...:
        clauses.append("login IS ?")
        params.append(login)
    earliest = _epoch(since)
    if earliest is not None:
        if earliest > cutoff:
            return []
        clauses.append("last_measured_at >= ?")
        params.append(earliest)
    where = " AND ".join(clauses)
    try:
        path = quota_history_path(config)
        with open_sqlite_readonly(path, timeout=_BUSY_SECONDS) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return []
            total = None
            step = None
            if progress is not None:
                count = db.execute(f"SELECT COUNT(*) FROM quota_readings WHERE {where}", params).fetchone()[0]
                if count >= 1000:
                    total = count
                    step = max(1, total // 100)
            result = []
            for idx, row in enumerate(_history_rows(
                db, f"SELECT {_READING_COLUMNS} FROM quota_readings WHERE {where} ORDER BY first_measured_at, id",
                params,
            ), 1):
                item = dict(row)
                del item["latest"]
                if item["last_measured_at"] > cutoff:
                    # A backwards clock change can split a compressed run. The first
                    # observation is the only earlier measurement whose exact time we know.
                    item["last_measured_at"] = item["first_measured_at"]
                    if earliest is not None and item["last_measured_at"] < earliest:
                        continue
                result.append(item)
                if step is not None and (idx % step == 0 or idx == total):
                    try:
                        progress(idx, total)
                    except BaseException as exc:
                        # Do not let the readonly OSError handler swallow callback
                        # cancellations such as InterruptedError (an OSError subclass).
                        raise _ProgressAbort(exc) from exc
            return result
    except _ProgressAbort as abort:
        raise abort.exc
    except (OSError, AgRouteError):
        return []


def read_quota_history(config, *, agent=None, login=..., pool=None, window=None, since=None, now=None):
    """Read rows in measurement order. Omit login for all logins, or pass None for the default."""
    rows = _read_quota_rows(config, agent=agent, login=login, pool=pool, window=window, since=since, now=now)
    for item in rows:
        for key in ("reset_at", "first_measured_at", "last_measured_at"):
            if item[key] is not None:
                item[key] = format_timestamp(datetime.fromtimestamp(item[key], timezone.utc))
        for key in ("present", "rate_limited"):
            if item[key] is not None:
                item[key] = bool(item[key])
    return rows
