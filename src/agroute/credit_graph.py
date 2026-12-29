"""Monochrome credit history for a single subscription counter."""

from datetime import timedelta

from .quota_history import pool_identity
from .validation import parse_timestamp


def timeline(rows, selected, prior_limit=None):
    """Associate each observation with its original log row, including plan events."""
    if not rows:
        return [], {}
    account = selected["agent"], selected["login"]
    limit = selected
    if not limit["pool"]:
        candidates = [r for r in rows if r["pool"] and (r["agent"], r["login"]) == account]
        limit = next((r for r in candidates if (r["pool"], r["window"]) == prior_limit),
                     candidates[0] if candidates else selected)
    points, daily = [], {}
    plan_changes = set()
    for index, row in enumerate(rows):
        if (row["agent"], row["login"]) != account:
            continue
        if row["pool"] and (row["window"] != limit["window"] or
                            pool_identity(row["agent"], row["pool"]) != pool_identity(limit["agent"], limit["pool"])):
            continue
        if row.get("event") == "plan changed":
            plan_changes.add(parse_timestamp(row["at"]).date())
        for day, cost in row.get("daily", {}).items():
            daily[day] = None if cost is None or daily.get(day, 0) is None else daily.get(day, 0) + cost
        samples = row.get("samples") or [dict(at=parse_timestamp(row.get("at") or row["end"]),
                                              left=None, boundary=row.get("event"))]
        for sample in samples:
            point = dict(sample, index=index, series=index, pool=limit["pool"], window=limit["window"])
            if (not point.get("opening") and "full" not in point and row.get("full_usd") and point["left"] is not None
                    and parse_timestamp(row["start"]) <= point["at"] <= parse_timestamp(row["end"])):
                point["period"] = row["full_usd"]
            points.append(point)
    for day in plan_changes:
        daily.pop(day, None)
    # A plan change opens the new plan before its first reading, even at End.
    points.sort(key=lambda p: (p["at"], p["boundary"] != "plan changed"))
    # The reader also emits a log event for an early reset. Show one cursor stop.
    starts = {p["at"]: p for p in points if p["boundary"] == "early reset" and "event" not in rows[p["index"]]}
    merged = []
    for point in points:
        row = rows[point["index"]]
        if point["at"] in starts and row.get("event") == "early reset":
            if row == selected:
                starts[point["at"]]["index"] = point["index"]
        else:
            merged.append(point)
    return merged, daily


def _money(value):
    return "—" if value is None else f"${value:.2f}"


def describe(point, daily):
    at = point["at"]
    pct = point["left"]
    full = point.get("full") or point.get("opening") or point.get("period")
    left = "unknown" if pct is None else f"{pct:g}%"
    if full and pct is not None:
        left += f" ≈ {_money(full * pct / 100)}"
    summary = f"{at:%Y-%m-%d %H:%M} UTC   {left} left   Ceiling {_money(full)}"
    work = f"Day {_money(daily.get(at.date()))}"
    if point.get("period"):
        summary += " (period)"
    if "work" in point:
        work += (f"   {point['points']:g} pts / {_money(point['work'])} in {point['hours']:.2f}h"
                 f"   {_money(point['work']/point['hours'])}/h   {1000/full:.2f} pts/$10")
    else:
        work += "   No measured rate"
    return summary, work


def _trace(grid, previous, x, y, ink, *, step=False):
    """Draw between adjacent observations only. Never extend past the last sample."""
    if previous:
        start, level = previous
        for col in range(start + 1, x + 1):
            nxt = y if col == x else level if step else round(
                previous[1] + (y - previous[1]) * (col - start) / (x - start))
            for row in range(min(level, nxt), max(level, nxt)):
                grid[row][col] = "┊" if ink == "┄" else "│"
            grid[nxt][col] = ink
            level = nxt
    grid[y][x] = ink
    return x, y


def render(points, daily, cursor, width, height):
    """Return the aligned traces, axes and cursor details for a sliding time range."""
    point = points[cursor]
    span = timedelta(days=21)
    end = min(points[-1]["at"], point["at"] + span / 2)
    begin = max(points[0]["at"], end - span)
    end = min(points[-1]["at"], begin + span)
    visible = [p for p in points if begin <= p["at"] <= end]
    n = max(12, width - 9)
    h = max(4, height - 13)
    seconds = max(1, (end - begin).total_seconds())

    def x(at):
        return round((n-1) * (at - begin).total_seconds() / seconds)

    caps = [p.get("full") or p.get("opening") or p.get("period") for p in visible]
    rates = [1000/p["full"] if "full" in p else None for p in visible]
    dollars = any(caps)
    ceiling = max(filter(None, caps), default=100)
    peak = max(filter(None, rates), default=1)
    credit, work, burn = ([[" "] * n for _ in range(size)] for size in (h, 3, 3))
    marks = [" "] * n
    for p in visible:
        col = x(p["at"])
        boundary = p.get("boundary")
        if boundary or "change" in p:
            marks[col] = {"reset": "R", "early reset": "E", "plan changed": "P"}.get(
                boundary, "Δ" if "change" in p else "×")
            for line in credit + work + burn:
                line[col] = "│" if boundary else "┊"
    for line in credit + work + burn:
        if line[x(point["at"])] == " ":
            line[x(point["at"])] = "·"

    for grid, values, maximum, ink in (
        (credit, caps, ceiling, "┄"),
        (credit, [None if p["left"] is None or (dollars and not cap) else
                  p["left"] * (cap or 100) / 100 for p, cap in zip(visible, caps)], ceiling, "─"),
        (burn, rates, peak, "━"),
    ):
        last = None
        for i, (p, value) in enumerate(zip(visible, values)):
            if value is None:
                last = None
                continue
            if i and (p["series"] != visible[i-1]["series"] or p["boundary"]
                      or (dollars and p.get("unpriced_interval"))):
                last = None
            y = round((1 - value / maximum) * (len(grid)-1))
            # Preserve intermediate observations on the solid trace.
            if "start" in p and (ink != "─" or last is None or last[0] == x(p["start"])):
                # The interval's estimate applies from its opening reading.
                # The marker stays at the close, when the evidence became available.
                left = max(0, x(p["start"]))
                opening = y
                if ink == "─":
                    fraction = (p["left"] + p["points"]) / 100
                    opening = round((1 - fraction * (caps[i] or 100) / maximum) * (len(grid)-1))
                if last and last[0] == left:
                    for k in range(min(last[1], opening)+1, max(last[1], opening)):
                        grid[k][left] = "┊" if ink == "┄" else "│"
                last = left, opening
            last = _trace(grid, last, x(p["at"]), y, ink, step=ink != "─")
            if ink != "┄":
                grid[y][last[0]] = "●" if p is point else "•"

    bars = {day: cost for day, cost in daily.items() if begin.date() <= day <= end.date() and cost}
    top = max(bars.values(), default=1)
    for day, cost in bars.items():
        mid = begin.replace(hour=12, minute=0, second=0, microsecond=0) + (day - begin.date())
        col = max(0, min(n-1, x(mid)))
        radius = min(3, int(n * 86400 / seconds / 3))
        for line in work[-max(1, round(cost / top * 3)):]:
            for j in range(max(0, col-radius), min(n, col+radius+1)):
                line[j] = "█"

    def axis(grid, maximum, unit):
        for i, line in enumerate(grid):
            label = ""
            if i in (0, len(grid)-1) or (grid is credit and i == len(grid)//2):
                value = maximum if i == 0 else 0 if i == len(grid)-1 else maximum / 2
                label = f"${value:.3g}" if unit == "$" else f"{value:.3g}{unit}"
                if (grid is work and not bars) or (grid is burn and not any(rates)):
                    label = "—"
            yield f"{label:>7} │{''.join(line)}"

    ticks = [" "] * n
    count = max(1, min(n // 16, int(seconds // 86400) or 2))
    for i in range(count + 1 if end > begin else 1):
        t = begin + (end-begin) * (i/count)
        label = t.strftime("%m-%d" if seconds >= count*86400 else "%m-%d %H:%M")
        col = min(n-len(label), max(0, x(t)-len(label)//2))
        ticks[col:col+len(label)] = label
    unit = "$" if dollars else "%"
    legend = "─ Remaining   " + ("┄ Est. ceiling" if dollars else "(observed %)  ")
    lines = [legend + "   R reset  E early  P plan  Δ shift  × gap",
             " " * 9 + "".join(marks), *axis(credit, ceiling, unit),
             "WORK / DAY   Local tokens at list prices" + ("" if bars else " · unavailable"),
             *axis(work, top, "$"),
             "QUOTA USED PER $10 OF WORK   Higher = less work per limit" + ("" if any(rates) else " · unavailable"),
             *axis(burn, peak, ""), " " * 9 + "".join(ticks), *describe(point, daily)]
    return "\n".join(line[:width].rstrip() for line in lines)
