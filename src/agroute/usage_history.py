"""Read-only comparison of local work between subscription measurements."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import math
from statistics import median

from .adapters import get_adapter
from .config import OTHER_PLAN, reported_plan_slug
from .price_store import read_effective_snapshot
from .pricing import GUESS_VERSION, RATE_CATEGORIES, resolve_price
from .quota_history import RESET_JITTER_TOLERANCE_SECONDS, _read_quota_rows, pool_identity
from .token_ledger import read_token_snapshot
from .usage import _now_utc
from .validation import AgRouteError, format_timestamp, parse_timestamp

_WINDOWS = {"5h": "session_5h", "7d": "weekly_7d"}
_DURATION = {"session_5h": 300, "weekly_7d": 10080}
_EARLY_RESET_DROP_POINTS = Fraction(50)
_EARLY_RESET_MIN_USED_PCT = Fraction(25)
_EARLY_RESET_MAX_AFTER_PCT = Fraction(5)
_CAVEATS = [
    "A full limit measures local work at standard list prices. It does not establish a provider change.",
    "Use on another machine or on the web, missing records, other models, fast mode and models "
    "without a price can change the estimate.",
]


@dataclass(frozen=True)
class ComparisonRule:
    min_points: int
    max_mix_distance: float
    min_change_pct: float


# Selected with scripts/replay_usage_history.py.
_RULE = ComparisonRule(min_points=2, max_mix_distance=5, min_change_pct=20)


def _plan_key(agent, reported, used):
    slug = reported_plan_slug(agent, reported)
    return (reported.casefold() if slug == OTHER_PLAN else slug, used)


def _as_datetime(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    return parse_timestamp(value)


def _observations(rows):
    # Backfill can put other readings inside a run compressed by the live writer.
    observations = []
    for row in rows:
        first, last = row["first_measured_at"], row["last_measured_at"]
        observations.append((_as_datetime(first), row))
        if last != first:
            # Compression can extend a counter without restating the plan.
            # Retain any intervening account update at the second endpoint.
            observations.append((_as_datetime(last), dict(row, plan_reported=None, plan_used=None)))
    return sorted(observations, key=lambda pair: pair[0])


def _periods(rows, window, *, graph=False):
    periods, events = [], []
    active, plans = {}, {}
    reset_epochs = defaultdict(int)
    for at, row in _observations(rows):
        account = row["agent"], row["login"]
        previous = plans.get(account, (None, None))
        reported = row["plan_reported"] or previous[0]
        used = row["plan_used"] or previous[1]
        identity = dict(agent=row["agent"], login=row["login"], plan_reported=reported, plan_used=used)
        if account in plans and _plan_key(account[0], *previous) != _plan_key(account[0], reported, used):
            before = previous[0] or previous[1] or "unknown"
            after = reported or used or "unknown"
            events.append(dict(identity, at=format_timestamp(at), pool=None, window=None, event="plan changed",
                               reason=f"Plan changed from {before} ({previous[1]}) to {after} ({used})."))
            for key in list(active):
                if key[:2] == account:
                    del active[key]
        plans[account] = reported, used
        if not row["pool"] or (window and window != row["window"]):
            continue
        identity.update(pool=row["pool"], window=row["window"])
        pool = pool_identity(row["agent"], row["pool"])
        key = (*account, pool, row["window"])
        current = active.get(key)
        reset = _as_datetime(row["reset_at"]) if row["reset_at"] is not None else None
        pct = row["used_pct"]
        duration = row["window_minutes"]
        changes = []
        boundary = None
        if not row["present"]:
            active.pop(key, None)
            if row["source"] == "clear":
                changes.append(("cleared", "The window was cleared manually."))
            else:
                changes.append(("window absent", "The window is no longer reported."))
        elif current:
            old = current["reset"]
            points = current["points"]
            used_any = any(p > 0 for _, p in points)
            shifted = old and reset and abs((reset - old).total_seconds()) > RESET_JITTER_TOLERANCE_SECONDS
            idle_sliding = bool(
                shifted and at < old and not used_any
                and (pct in (None, 0) or reset > old)
            )
            elapsed = (at - current.get("active_since", current["first"])).total_seconds()
            expired = (old and at >= old) or (not idle_sliding and elapsed >= current["window_minutes"] * 60)
            dropped = points and pct is not None and pct < math.nextafter(points[-1][1], -math.inf)
            counter_early_reset = False
            if dropped and old is not None and at < old and not shifted:
                prev_pct, curr_pct = Fraction(str(points[-1][1])), Fraction(str(pct))
                counter_early_reset = (
                    prev_pct - curr_pct >= _EARLY_RESET_DROP_POINTS
                    or (prev_pct >= _EARLY_RESET_MIN_USED_PCT and curr_pct <= _EARLY_RESET_MAX_AFTER_PCT)
                )
            if duration and duration != current["window_minutes"]:
                changes.append(("duration changed", f"Window length changed to {duration:g} minutes."))
            if shifted and at < old and not idle_sliding:
                changes.append(("early reset", "The reset time moved before the expected reset."))
            elif counter_early_reset:
                changes.append(("early reset", "The counter reset before the expected reset time."))
            if (shifted and not idle_sliding) or counter_early_reset or expired or changes or (dropped and old is None):
                boundary = "break"
                if (shifted and at < old and not idle_sliding) or counter_early_reset:
                    boundary = "early reset"
                    if counter_early_reset:
                        reset_epochs[key] += 1
                elif old and at >= old:
                    boundary = "reset"
                current = None
            elif idle_sliding:
                current["active_since"] = at
                current["resets"] = []
            elif dropped:
                current["retracted"] = True
        for event, reason in changes:
            events.append(dict(identity, at=format_timestamp(at), event=event, reason=reason))
        if not row["present"]:
            continue
        if current is None:
            current = dict(identity, pool_key=pool, first=at, reset=reset,
                           reset_epoch=reset_epochs[key],
                           window_minutes=duration or _DURATION[row["window"]], points=[], resets=[],
                           samples=[], boundary=boundary)
            active[key] = current
            periods.append(current)
        current["last"] = at
        if reset:
            current["reset"] = reset
            current["resets"].append(reset)
        if graph:
            current["samples"].append((at, pct))
        if pct is not None:
            current["points"].append((at, pct))
    return periods, events


def _price(row, now, snapshot):
    model = row["model"]
    if (row["speed"] not in (None, "normal", "standard", "fast", "high")
            or row["service_tier"] not in (None, "standard", "default", "priority", "fast")):
        return None
    card = resolve_price(model, now, snapshot) if model else None
    if not card or card["version"] == GUESS_VERSION:
        return None
    if card["provider"] != {"claude": "anthropic", "codex": "openai"}[row["agent"]]:
        return None
    credit = sum(row[k] * Fraction(str(card["rates"][k])) for k in RATE_CATEGORIES) / 1_000_000
    return credit if math.isfinite(credit) and credit > 0 else None


def _load(config, account, now, snapshot, since, until):
    agent, login = account
    status, rows = read_token_snapshot(
        config, agent=agent, login=login, since=since - timedelta(minutes=10), until=until + timedelta(seconds=1)
    )
    for row in rows:
        row["first"] = parse_timestamp(row["first_at"])
        row["last"] = parse_timestamp(row["last_at"])
        row["start"] = parse_timestamp(row["start"])
        row["tokens"] = sum(row[k] for k in RATE_CATEGORIES)
        row["credit"] = _price(row, now, snapshot)
    return dict(status, agent=agent, login=login), rows


def _interval(period, rows, start, end, pools):
    # Starts are ordered, but responses in different slices of one bucket can interleave.
    left = bisect_left(rows, start - timedelta(minutes=10), key=lambda r: r["start"])
    right = bisect_right(rows, end, key=lambda r: r["start"])
    slug = period["pool_key"].lower()
    # Tier periods for each name are disjoint and ordered by first observation.
    # Only count a tier when its observations bracket this response slice.
    suffix = "-5h" if period["window"] == "session_5h" else "-weekly"
    state = {"session_5h": {}, "weekly_7d": {}}
    adapter = get_adapter(period["agent"])
    counts = []
    for row in rows[left:right]:
        if row["last"] <= start or row["first"] > end:
            continue
        if row["model"] and pools:
            # Keep the period's own tier for boundary checks. A slice
            # straddling an endpoint must invalidate that endpoint.
            tiers = {} if slug == "shared" else {slug + suffix: {}}
            for name, spans in pools.items():
                index = bisect_right(spans, row["first"], key=lambda span: span[0])
                if index and spans[index - 1][1] >= row["last"]:
                    tiers[name + suffix] = {}
            state["tiers"] = tiers
            groups = adapter.resolve_quota_pools(row["model"], {}, state)
            if not any(group == slug for group, *_ in groups):
                continue
        counts.append(row)
    return counts


def _clean_points(points, counts):
    """Keep measurements whose open-left or closed-right edge cannot divide a slice."""
    intervals = sorted((r["first"], r["last"]) for r in counts)
    right = None
    index = 0
    for t, pct in points:
        while index < len(intervals) and intervals[index][0] <= t:
            end = intervals[index][1]
            right = end if right is None else max(right, end)
            index += 1
        if right is None or t >= right:
            yield t, pct


def _measure(period, status, rows, pools):
    points = [(t, Fraction(str(pct))) for t, pct in period["points"]]
    start, first = points[0] if points else (period["first"], 0)
    end, last = points[-1] if points else (period["last"], 0)
    delta = last - first
    row = {key: period[key] for key in ("agent", "login", "plan_used", "plan_reported", "pool", "window",
                                        "window_minutes")}
    row.update(start=format_timestamp(start), end=format_timestamp(end), reset_at=format_timestamp(period["reset"]),
               used_points=delta, credit_usd=None, full_usd=None, low_usd=None, high_usd=None, unpriced_pct=None,
               mix=[], baseline_usd=None, baseline_count=0, change_pct=None, result="not enough data", reason="")
    if period.get("retracted"):
        row["used_points"] = None
    if status["status"] == "not measured":
        row.update(result="not measured", reason="No local token counts for this agent and login.")
    elif status["status"] != "complete":
        row["reason"] = f"Local token coverage is {status['status']}."
    elif parse_timestamp(status["sweep_at"]) < end:
        row["reason"] = "The complete token sweep predates the last measurement."
    elif period.get("retracted"):
        row["reason"] = "The counter fell without a new reset time."
    elif start >= end or delta <= 1:
        row["reason"] = "Too few used points to bound the estimate."
    else:
        counts = _interval(period, rows, start, end, pools)
        clean = list(_clean_points(points, counts))
        if len(clean) < 2 or clean[0][0] == clean[-1][0] or clean[-1][1] - clean[0][1] <= 1:
            row["reason"] = "A token slice crosses a measurement boundary."
        else:
            start, first = clean[0]
            end, last = clean[-1]
            row.update(start=format_timestamp(start), end=format_timestamp(end), used_points=last-first)
            selected = [r for r in counts if r["first"] > start and r["last"] <= end]
            if selected:
                _estimate(row, selected)
            else:
                row["reason"] = "No matching token counts between measurements."
    return row


def _estimate(row, counts):
    total = sum(r["tokens"] for r in counts)
    unknown = sum(r["tokens"] for r in counts if r["credit"] is None)
    row["unpriced_pct"] = 100 * unknown / total
    by_model = defaultdict(Fraction)
    for r in counts:
        by_model[r["model"], r["speed"], r["service_tier"]] += r["credit"] or 0
    credit = sum(by_model.values())
    row["credit_usd"] = credit
    row["mix"] = [dict(model=model, speed=speed, service_tier=tier, share_pct=100 * amount / credit if credit else 0)
                  for (model, speed, tier), amount in by_model.items()]
    if unknown:
        row["reason"] = "Some tokens have no verified list price."
        return
    delta = row["used_points"]
    row.update(full_usd=100 * credit / delta, low_usd=100 * credit / (delta + 1),
               high_usd=100 * credit / (delta - 1))


def _mix_distance(left, right):
    def shares(row):
        return {(m["model"], m["speed"], m["service_tier"]): m["share_pct"] for m in row["mix"]}

    a, b = shares(left), shares(right)
    return sum(abs(a.get(key, 0) - b.get(key, 0)) for key in a.keys() | b.keys()) / 2


def _compare(row, previous, rule):
    if row["full_usd"] is None:
        return
    if row["used_points"] < rule.min_points:
        row["reason"] = f"Fewer than {rule.min_points} used points."
        return
    if not previous:
        return
    matched = [p for p in previous if _mix_distance(row, p) <= rule.max_mix_distance]
    baseline = matched or previous
    center = median(r["full_usd"] for r in baseline)
    change = 100 * (row["full_usd"] - center) / center
    overlap = (row["low_usd"] <= median(r["high_usd"] for r in baseline)
               and row["high_usd"] >= median(r["low_usd"] for r in baseline))
    if overlap:
        row.update(result="same", reason="The rounding ranges overlap.")
    elif abs(change) < rule.min_change_pct:
        row.update(result="same", reason="The difference is too small to distinguish from ordinary variation.")
    elif not matched:
        row.update(result="other models", reason="The mix of models, speeds or service tiers changed.")
        return
    else:
        direction = "lower" if change < 0 else "higher"
        count = len(matched)
        comparison = "the earlier comparable period" if count == 1 else f"the median of {count} comparable periods"
        row.update(result=direction, reason=f"Measured work per full limit was {float(abs(change)):.1f}% {direction} "
                   f"than {comparison}.")
    row.update(baseline_usd=center, baseline_count=len(baseline), change_pct=change)


def _representatives(series):
    """Select one eligible measurement per reset, even across interruptions."""
    # A fragment may drift by a few seconds at each reading. Include intermediate
    # reset times when linking neighboring timestamps, just as in replay.
    groups = {}
    last = None
    for reset in sorted({t for period, _ in series for t in period["resets"]}):
        if last is None or (reset - last).total_seconds() > RESET_JITTER_TOLERANCE_SECONDS:
            group = reset
        groups[reset] = group
        last = reset

    candidates = defaultdict(list)
    for index, (period, row) in enumerate(series):
        if row["full_usd"] is None or row["used_points"] < _RULE.min_points:
            _compare(row, [], _RULE)
            continue
        # Without a reset timestamp retain the counter-based period boundaries.
        key = (groups[period["reset"]], period.get("reset_epoch", 0)) if period["reset"] in groups else index
        candidates[key].append(index)
        row["reason"] = "Another segment represents this reset in comparisons."
    return {max(indices, key=lambda i: series[i][1]["used_points"]) for indices in candidates.values()}


def _graph_samples(period, status, rows, pools):
    """Keep observations and price disjoint intervals between clean endpoints."""
    readings = period["samples"]

    # Price local work on the day recorded, even when the quota hardly moved.
    by_day = defaultdict(list)
    if status["status"] == "complete" and parse_timestamp(status["sweep_at"]) >= period["last"]:
        for count in _interval(period, rows, period["first"], period["last"], pools):
            if count["first"] > period["first"] and count["last"] <= period["last"]:
                by_day[count["last"].date()].append(count["credit"])
    daily = {day: float(sum(costs)) if None not in costs else None for day, costs in by_day.items()}

    samples = []
    previous = None
    anchor = 0
    gap = timedelta(hours=36)
    for i, (at, pct) in enumerate(readings):
        boundary = None if i else period["boundary"]
        if i and at - readings[i - 1][0] > gap:
            boundary = "break"
        sample = dict(at=at, left=None if pct is None else 100 - pct, boundary=boundary)
        samples.append(sample)
        if not i or boundary or pct is None or readings[i - 1][1] is None:
            previous = None
            anchor = i
            continue
        start, initial = readings[anchor]
        # When a single step is below the rounding floor, aim for ten
        # points and flush any remainder at the end of the continuous run.
        target = 10 if i > anchor + 1 else _RULE.min_points
        if (pct - initial < target and i + 1 < len(readings)
                and readings[i + 1][1] is not None and readings[i + 1][0] - at <= gap):
            continue
        part = dict(period, points=[readings[anchor], readings[i]])
        opening = anchor
        anchor = i
        measured = _measure(part, status, rows, pools)
        if not measured["full_usd"] or measured["used_points"] < _RULE.min_points:
            # A later interval may still price this closing observation.
            # Record missing evidence on each incoming edge independently.
            for reading in samples[opening + 1:i + 1]:
                reading["unpriced_interval"] = True
            previous = None
            continue
        for reading in samples[opening:i]:
            if "full" not in reading:
                reading["opening"] = float(measured["full_usd"])
        sample.update(start=start, full=float(measured["full_usd"]), points=float(measured["used_points"]),
                      work=float(measured["credit_usd"]), hours=(at - start).total_seconds() / 3600)
        if previous:
            _compare(measured, [previous], _RULE)
            if measured["result"] in ("lower", "higher"):
                sample["prior"] = float(previous["full_usd"])
                sample["change"] = float(measured["change_pct"])
                sample["burn_change"] = float(100 * (previous["full_usd"] / measured["full_usd"] - 1))
            elif measured["result"] == "other models":
                sample["mix_changed"] = True
        previous = measured
    return samples, daily


def read_usage_history(config, *, agent=None, window=None, now=None, progress=None, graph=False):
    """Compute a local report. The callback may raise to cancel between periods."""
    now = _now_utc(now)
    selected = _WINDOWS.get(window, window)
    if selected is not None and selected not in _DURATION:
        raise AgRouteError("history window must be 5h or 7d")
    periods, events = _periods(
        _read_quota_rows(config, agent=agent, now=now, progress=progress),
        selected,
        graph=graph,
    )
    caveats = list(_CAVEATS)
    if progress:
        progress(0, len(periods))
    try:
        snapshot, warning = read_effective_snapshot(config, now)
    except AgRouteError:
        snapshot, warning = None, True
    if warning:
        caveats.append("Some saved prices could not be read.")
    accounts = {}
    bounds = {}
    pools = defaultdict(lambda: defaultdict(list))

    def scope(p):
        return (p["agent"], p["login"], _plan_key(p["agent"], p["plan_reported"], p["plan_used"]),
                p["window"])

    for p in periods:
        account = p["agent"], p["login"]
        since, until = bounds.get(account, (p["first"], p["last"]))
        bounds[account] = min(since, p["first"]), max(until, p["last"])
        if p["pool_key"] != "shared":
            pools[scope(p)][p["pool_key"].lower()].append((p["first"], p["last"]))
    results = []
    series = defaultdict(list)
    for p in periods:
        account = p["agent"], p["login"]
        if account not in accounts:
            accounts[account] = _load(config, account, now, snapshot, *bounds[account])
        row = _measure(p, *accounts[account], pools[scope(p)])
        key = (*account, _plan_key(p["agent"], p["plan_reported"], p["plan_used"]),
               p["pool_key"], p["window"], p["window_minutes"])
        series[key].append((p, row))
        results.append(row)
    done = 0
    for entries in series.values():
        representatives = _representatives(entries)
        previous = []
        for index, (p, row) in enumerate(entries):
            if graph:
                account = p["agent"], p["login"]
                row["samples"], row["daily"] = _graph_samples(p, *accounts[account], pools[scope(p)])
            if index in representatives:
                row["reason"] = "No earlier comparable period."
                _compare(row, previous, _RULE)
                previous.append(row)
            done += 1
            if progress:
                progress(done, len(periods))
    # Baselines share these rows. Keep exact ratios until every comparison is done.
    for row in results:
        for key, value in row.items():
            if isinstance(value, Fraction):
                row[key] = float(value)
        for share in row["mix"]:
            share["share_pct"] = float(share["share_pct"])
    if window is None and agent in (None, "openhands") and config.agents.get("openhands", {}).get("enabled"):
        from .meter import history
        results.append(history(config, now, graph))
    return dict(periods=sorted(results, key=lambda r: parse_timestamp(r["end"]), reverse=True),
                events=events[::-1], progress=[s for s, _ in accounts.values()], caveats=caveats)


def format_usage_history(report):
    """Render measured periods and account or window events together."""
    lines = []
    for row in report["periods"] + report["events"]:
        name = f"{row['agent']} {row['login'] or 'default'} {row['plan_used'] or row['plan_reported'] or '-'}"
        if row["pool"]:
            name += f" {row['pool']} {row['window']}"
        if "event" in row:
            lines.append((row["at"], f"{name} {row['event']} — {row['reason']}"))
            continue
        estimate = "—"
        if row["full_usd"] is not None:
            estimate = f"${row['full_usd']:.2f} ({row['low_usd']:.2f}–{row['high_usd']:.2f})"
        change = f" {row['change_pct']:+.1f}%" if row["change_pct"] is not None else ""
        points = f"{row['used_points']:g}" if row["used_points"] is not None else "?"
        lines.append((row["end"], f"{name} since {row['start']} {points} points "
                      f"{estimate} {row['result']}{change} — {row['reason']}"))
    text = [f"{at} {line}" for at, line in sorted(lines, key=lambda item: parse_timestamp(item[0]), reverse=True)]
    return "\n".join((text or ["No quota history available."]) + report["caveats"])
