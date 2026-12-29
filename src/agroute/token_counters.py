"""Maintain a chronological partition of Codex counters for each file generation."""

import json
import sqlite3

from .token_events import Response, digest


COUNTER_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS token_codex_labels (
        identity BLOB PRIMARY KEY, model TEXT, speed TEXT, tier TEXT
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS token_counters (
        series TEXT, measured REAL, offset INTEGER, identity BLOB, total TEXT, explicit TEXT,
        damaged INTEGER, rank INTEGER, depth INTEGER,
        baseline REAL, baseline_depth INTEGER,
        amount INTEGER, fresh INTEGER, output INTEGER, cached INTEGER,
        PRIMARY KEY(series, measured, offset), UNIQUE(series, identity)
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS token_totals ON token_counters(series, measured, offset)
       WHERE total IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS token_candidates ON token_counters
       (identity, rank, baseline DESC, baseline_depth DESC, amount, fresh, output, cached, series)""",
    """CREATE INDEX IF NOT EXISTS token_increments ON token_counters(series, measured, offset)
       WHERE total IS NULL""",
)

_REPEAT, _DIRECT, _INFERRED, _AMBIGUOUS = range(4)
_ZERO = (0, 0, 0)
_MAX_GAP = 1024


def _point(row):
    return row["measured"], row["offset"]


def _neighbor(cursor, series, point, *, earlier):
    order = "< (?,?) ORDER BY measured DESC,offset DESC" if earlier else "> (?,?) ORDER BY measured,offset"
    return cursor.execute("SELECT * FROM token_counters WHERE series=? AND total IS NOT NULL "
                          f"AND (measured,offset) {order} LIMIT 1", (series, *point)).fetchone()


def _estimate(cursor, row):
    series, point = row["series"], _point(row)
    explicit = json.loads(row["explicit"]) if row["explicit"] else None
    if not row["total"]:
        return _DIRECT, (0, 0), explicit

    total = json.loads(row["total"])
    prev = _neighbor(cursor, series, point, earlier=True)
    if prev and _conflict(prev, row):
        # The prior observation is itself inconsistent with this total.
        prev = _neighbor(cursor, series, _point(prev), earlier=True)
    baseline = (prev["measured"], prev["depth"]) if prev else (0, 0)
    prior = json.loads(prev["total"]) if prev else _ZERO
    # This partial index contains only last-only records. Limit work under
    # the write lock even for a file missing thousands of cumulative reports.
    increments = cursor.execute(
        "SELECT explicit FROM token_counters WHERE series=? AND total IS NULL "
        "AND (measured,offset) > (?,?) AND (measured,offset) < (?,?) LIMIT ?",
        (series, *(_point(prev) if prev else (0, 0)), *point, _MAX_GAP + 1))
    for index, (last,) in enumerate(increments):
        if index == _MAX_GAP:
            return _AMBIGUOUS, baseline, explicit or _ZERO
        prior = tuple(a + b for a, b in zip(prior, json.loads(last)))
    delta = tuple(a - b for a, b in zip(total, prior))
    if explicit is None:
        following = _neighbor(cursor, series, point, earlier=False)
        # Do not invent a reset when an older observation exceeds the next
        # implicit total. A later explicit reset can resolve the disagreement.
        if following and _conflict(row, following):
            return _AMBIGUOUS, baseline, _ZERO
    if not any(delta):
        return _REPEAT, baseline, _ZERO
    if explicit:
        return _DIRECT, baseline, explicit
    if min(delta) < 0:
        return _AMBIGUOUS, baseline, _ZERO
    return _INFERRED, baseline, delta


def _conflict(left, right):
    if left["explicit"] or right["explicit"]:
        return False
    return any(a > b for a, b in zip(json.loads(left["total"]), json.loads(right["total"])))


def _project(cursor, row):
    rank, baseline, counts = _estimate(cursor, row)
    cursor.execute("UPDATE token_counters SET rank=?,baseline=?,baseline_depth=?,amount=?,fresh=?,output=?,cached=? "
                   "WHERE series=? AND measured=? AND offset=?",
                   (rank, *baseline, sum(counts), *counts, row["series"], *_point(row)))
    # Re-select from current estimates, including when a late reset increased
    # a delta. A historical minimum would keep a superseded estimate forever.
    winner = cursor.execute("SELECT * FROM token_counters WHERE identity=? ORDER BY rank, baseline DESC, "
                            "baseline_depth DESC, amount, fresh, output, cached, series LIMIT 1", (row["identity"],)).fetchone()
    if winner["rank"] == _REPEAT:
        # A shorter fork can miss a reset between two identical totals.
        for kind in (_DIRECT, _INFERRED):
            better = cursor.execute("SELECT * FROM token_counters WHERE identity=? AND rank=? "
                                    "AND (baseline,baseline_depth)>(?,?) ORDER BY baseline DESC, "
                                    "baseline_depth DESC,amount,fresh,output,cached,series LIMIT 1",
                                    (row["identity"], kind, winner["baseline"], winner["baseline_depth"])).fetchone()
            if better:
                winner = better
                break
    counts = tuple(winner[name] for name in ("fresh", "output", "cached"))
    labels = cursor.execute("SELECT model,speed,tier FROM token_codex_labels WHERE identity=?",
                            (row["identity"],)).fetchone()
    response = Response(row["identity"], row["measured"], *labels,
                        (*counts, 0, 0, 0), inferred=winner["rank"] == _INFERRED)
    change = 0 if row["damaged"] else int(rank == _AMBIGUOUS) - int(row["rank"] == _AMBIGUOUS)
    return response, change


def reconcile(db, series, login, offset, response, damaged):
    """Insert once in event time, breaking equal clocks by first file position."""
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    identity = digest("codex", login, response.key.hex())
    total = json.dumps(response.total) if response.total else None
    explicit = json.dumps(response.counts) if response.counts else None
    # Within one timestamp new totals only append, even when an older
    # timestamp arrives late. Count distinct totals, never bytes or replays.
    depth = 0
    if total:
        prev = _neighbor(cursor, series, (response.at, offset), earlier=True)
        depth = prev["depth"] + 1 if prev and prev["measured"] == response.at else 1
    # A repeat has no slice, and any sibling can later restore its contribution.
    # Keep the first valid value per field independently of the winning estimate.
    cursor.execute("""INSERT INTO token_codex_labels (identity,model,speed,tier) VALUES (?,?,?,?)
        ON CONFLICT(identity) DO UPDATE SET model=coalesce(model,excluded.model),
            speed=coalesce(speed,excluded.speed), tier=coalesce(tier,excluded.tier)""",
        (identity, response.model, response.speed, response.service_tier))
    cursor.execute("""INSERT INTO token_counters
        (series,measured,offset,identity,total,explicit,damaged,depth) VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(series,identity) DO UPDATE SET explicit=coalesce(explicit,excluded.explicit)""",
        (series, response.at, offset, identity, total, explicit, damaged, depth))
    current = cursor.execute("SELECT * FROM token_counters WHERE series=? AND identity=?",
                             (series, identity)).fetchone()
    point = _point(current)
    following = _neighbor(cursor, series, point, earlier=False)
    rows = [current, following]
    # The second successor can skip the first and use this point as its
    # baseline or as a last-only increment. No estimate skips two totals.
    if following and not following["explicit"]:
        second = _neighbor(cursor, series, _point(following), earlier=False)
        if second and _conflict(following, second):
            rows.append(second)
    if total:
        rows.append(_neighbor(cursor, series, point, earlier=True))
    changes = [_project(cursor, row) for row in rows if row]
    return [update for update, _ in changes], sum(change for _, change in changes)
