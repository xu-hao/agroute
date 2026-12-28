"""Best-effort history of accepted subscription quota readings."""

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re
import sqlite3

from .files import shared_spool_dir
from .route_store import _is_non_regular_file, open_sqlite_readonly
from .source_reads import connect_db
from .validation import AgRouteError, format_timestamp, parse_timestamp, text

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
    latest INTEGER NOT NULL
)
"""
_LATEST_INDEX = """
CREATE INDEX quota_readings_latest ON quota_readings (agent, login, pool, window)
WHERE latest = 1
"""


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
class QuotaReport:
    agent: str
    login: str | None
    plan_reported: str | None
    plan_used: str | None
    source: str
    measured_at: datetime
    readings: tuple[QuotaReading, ...] = ()
    complete: bool = False
    complete_pool: str | None = None
    reported_series: tuple[tuple[str, str], ...] = ()


def quota_history_path(config):
    spool = shared_spool_dir(config)
    return (config.state_root if spool is None else spool) / "quota_history.sqlite3"


def quota_history_label(value: object) -> str | None:
    """Keep a provider label verbatim when it meets the history's label rules."""
    if value is not None:
        try:
            return text(value, "quota history label", label=True, max_length=64)
        except AgRouteError:
            pass
    return None


def _epoch(value):
    if value is None:
        return None
    return (value if isinstance(value, datetime) else parse_timestamp(value)).timestamp()


def _same_reset(previous, reset):
    if previous is None or reset is None:
        return previous == reset
    return abs(previous - reset) <= RESET_JITTER_TOLERANCE_SECONDS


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


def _record(db, report, reading, previous, now):
    measured = reading.measured_at.timestamp()
    source = reading.source or report.source
    if measured > now:
        return
    if previous is not None and previous["last_measured_at"] <= now:
        last = previous["last_measured_at"]
        if source == "transcript" and measured <= last:
            # Multiple repositories and repeated passive scans can see the same file.
            return
        if (
            measured >= last
            and previous["present"] == reading.present
            and previous["window_minutes"] == reading.window_minutes
            and previous["window_reported"] == reading.window_reported
            and previous["used_pct"] == reading.used_pct
            and previous["rate_limited"] == reading.rate_limited
            and previous["plan_reported"] == report.plan_reported
            and previous["plan_used"] == report.plan_used
            and _same_reset(previous["reset_at"], _epoch(reading.reset_at))
            and (previous["source"] == source or {previous["source"], source}.isdisjoint(_MANUAL))
        ):
            if measured > last:
                db.execute("UPDATE quota_readings SET last_measured_at = ? WHERE id = ?", (measured, previous["id"]))
            return
    if previous is not None:
        db.execute("UPDATE quota_readings SET latest = 0 WHERE id = ?", (previous["id"],))
    db.execute(
        """INSERT INTO quota_readings (
            agent, login, plan_reported, plan_used, pool, window, window_reported, window_minutes, used_pct,
            reset_at, first_measured_at, last_measured_at, source, present, rate_limited, latest
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
        (
            report.agent, report.login, report.plan_reported, report.plan_used, reading.pool,
            reading.window, reading.window_reported, reading.window_minutes, reading.used_pct, _epoch(reading.reset_at),
            measured, measured, source, reading.present, reading.rate_limited,
        ),
    )


def _latest_rows(db, report):
    return {
        (row["pool"], row["window"]): row
        for row in _history_rows(
            db, f"SELECT {_READING_COLUMNS} FROM quota_readings WHERE latest = 1 AND agent = ? AND login IS ? ORDER BY id",
            (report.agent, report.login),
        )
    }


def _record_report(db, report, now):
    if report.measured_at.timestamp() > now:
        return
    latest = _latest_rows(db, report)
    series = {(reading.pool, reading.window): reading for reading in report.readings}
    for key, reading in series.items():
        _record(db, report, reading, latest.get(key), now)
    if report.complete or report.source == "clear":
        if series:
            latest = _latest_rows(db, report)
        reported_series = set(report.reported_series)
        removed = False
        for key, row in latest.items():
            if (
                row["present"]
                and (report.complete_pool is None or key[0] == report.complete_pool)
                and row["last_measured_at"] <= report.measured_at.timestamp()
                and key not in reported_series
            ):
                _record(db, report, QuotaReading(*key, report.measured_at, present=False), row, now)
                removed = True
        account = latest.get((None, None))
        if report.source == "clear" and (not removed or account is not None and account["rate_limited"] is not None):
            _record(db, report, QuotaReading(None, None, report.measured_at, present=None), account, now)


def record_quota_history(config, reports, now_dt):
    """Record a batch in one short transaction. SQLite or filesystem failures skip it."""
    if not reports:
        return
    try:
        path = quota_history_path(config)
        if any(_is_non_regular_file(path.with_name(path.name + suffix)) for suffix in ("", "-journal", "-wal", "-shm")):
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with connect_db(path, timeout=_BUSY_SECONDS, isolation_level=None) as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None:
                    return
                db.execute(_SCHEMA)
                db.execute(_LATEST_INDEX)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                return
            for report in reports:
                _record_report(db, report, now_dt.timestamp())
            db.commit()
    except (OSError, sqlite3.Error, AgRouteError):
        return


def read_quota_history(config, *, agent=None, login=..., pool=None, window=None, since=None, now=None):
    """Read rows in measurement order. Omit login for all logins, or pass None for the default."""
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
    try:
        path = quota_history_path(config)
        with open_sqlite_readonly(path, timeout=_BUSY_SECONDS) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return []
            rows = list(_history_rows(
                db, f"SELECT {_READING_COLUMNS} FROM quota_readings WHERE "
                + " AND ".join(clauses) + " ORDER BY first_measured_at, id", params,
            ))
    except (OSError, AgRouteError):
        return []
    result = []
    for row in rows:
        item = dict(row)
        del item["latest"]
        if item["last_measured_at"] > cutoff:
            # A backwards clock change can split a compressed run. The first
            # observation is the only earlier measurement whose exact time we know.
            item["last_measured_at"] = item["first_measured_at"]
            if earliest is not None and item["last_measured_at"] < earliest:
                continue
        for key in ("reset_at", "first_measured_at", "last_measured_at"):
            if item[key] is not None:
                item[key] = format_timestamp(datetime.fromtimestamp(item[key], timezone.utc))
        for key in ("present", "rate_limited"):
            if item[key] is not None:
                item[key] = bool(item[key])
        result.append(item)
    return result
