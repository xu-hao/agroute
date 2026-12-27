"""Best-effort history of accepted subscription quota readings."""

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from .calibration import RESET_JITTER_TOLERANCE_SECONDS, calibration_path
from .config import OTHER_PLAN, reported_plan_slug
from .route_store import _is_non_regular_file, open_sqlite_readonly
from .source_reads import connect_db
from .validation import AgRouteError, format_timestamp, parse_timestamp

SCHEMA_VERSION = 1
_BUSY_SECONDS = 0.010
_MANUAL = frozenset({"set", "clear"})
_KNOWN_POOLS = frozenset({"shared", "gemini", "3p", "argon", "carbon", "hydrogen", "opus", "sonnet", "haiku"})

_SCHEMA = """
CREATE TABLE quota_readings (
    id INTEGER PRIMARY KEY,
    agent TEXT NOT NULL,
    login TEXT,
    plan_reported TEXT,
    plan_used TEXT,
    pool TEXT,
    window TEXT,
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
    return calibration_path(config).with_name("quota_history.sqlite3")

def quota_plan_label(agent, raw):
    plan = reported_plan_slug(agent, raw)
    if plan == OTHER_PLAN:
        label = raw.strip().lower().encode("utf-8", errors="surrogatepass")
        return "other:" + hashlib.sha256(label).hexdigest()
    return plan



def _pool_key(pool: str | None) -> str | None:
    # Arbitrary tier labels can carry private input. Keep known pool names and stable
    # opaque identifiers for other pools, with the same mapping on reads and writes.
    if pool is None or pool in _KNOWN_POOLS:
        return pool
    if pool.startswith("pool:") and len(pool) == 69 and all(c in "0123456789abcdef" for c in pool[5:]):
        return pool
    return "pool:" + hashlib.sha256(pool.encode("utf-8", errors="surrogatepass")).hexdigest()


def _epoch(value):
    if value is None:
        return None
    return (value if isinstance(value, datetime) else parse_timestamp(value)).timestamp()


def _same_reset(previous, reset):
    if previous is None or reset is None:
        return previous == reset
    return abs(previous - reset) < RESET_JITTER_TOLERANCE_SECONDS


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
            agent, login, plan_reported, plan_used, pool, window, window_minutes, used_pct,
            reset_at, first_measured_at, last_measured_at, source, present, rate_limited, latest
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
        (
            report.agent, report.login, report.plan_reported, report.plan_used, _pool_key(reading.pool),
            reading.window, reading.window_minutes, reading.used_pct, _epoch(reading.reset_at),
            measured, measured, source, reading.present, reading.rate_limited,
        ),
    )


def _latest_rows(db, report):
    return {
        (row["pool"], row["window"]): row
        for row in db.execute(
            "SELECT * FROM quota_readings WHERE latest = 1 AND agent = ? AND login IS ?",
            (report.agent, report.login),
        )
    }


def _record_report(db, report, now):
    if report.measured_at.timestamp() > now:
        return
    latest = _latest_rows(db, report)
    series = {(_pool_key(reading.pool), reading.window): reading for reading in report.readings}
    for key, reading in series.items():
        _record(db, report, reading, latest.get(key), now)
    if report.complete or report.source == "clear":
        if series:
            latest = _latest_rows(db, report)
        reported_series = {(_pool_key(pool), window) for pool, window in report.reported_series}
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
            db.row_factory = sqlite3.Row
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
    for column, value in (("agent", agent), ("pool", _pool_key(pool)), ("window", window)):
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
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM quota_readings WHERE " + " AND ".join(clauses) + " ORDER BY first_measured_at, id",
                params,
            ).fetchall()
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
