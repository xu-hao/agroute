"""Monochrome credit history for a single subscription counter."""

from bisect import bisect_left, bisect_right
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


ZOOMS = (("6h", 6), ("1d", 24), ("3d", 72), ("7d", 168), ("21d", 504), ("all", None))


class _Blocks:
    """A range query visits two partial blocks and logarithmically many whole blocks."""

    size = 32

    def __init__(self, length, summarize):
        level = [summarize(range(i, min(i + self.size, length))) for i in range(0, length, self.size)]
        self.levels = [level]
        while len(level) > 1:
            level = [summarize(level[i] + level[i+1]) if i+1 < len(level) else level[i]
                     for i in range(0, len(level), 2)]
            self.levels.append(level)

    def representatives(self, lo, hi):
        while lo < hi and lo % self.size:
            yield lo
            lo += 1
        first, stop = lo // self.size, hi // self.size
        for level in self.levels:
            if first >= stop:
                break
            if first % 2:
                yield from level[first]
                first += 1
            if stop % 2:
                stop -= 1
                yield from level[stop]
            first //= 2
            stop //= 2
        yield from range(max(lo, hi - hi % self.size), hi)


def _cap(p):
    return p.get("full") or p.get("opening") or p.get("period")


def _mark(p, dollars=True):
    if p.get("boundary"):
        return {"reset": "R", "early reset": "E", "plan changed": "P"}.get(p["boundary"], "×")
    if p["left"] is None or (dollars and p.get("unpriced_interval")):
        return "×"
    return "Δ" if "change" in p else ""


class GraphView:
    """Exact cursor and time window over an immutable, indexed observation series."""

    def __init__(self, points, daily, cursor, zoom=1):
        self.points = points
        self.times = [p["at"] for p in points]
        self.daily = daily
        self.days = sorted(day for day, value in daily.items() if value)
        self.day_index = _Blocks(len(self.days), lambda ids: [max(ids, key=lambda i: daily[self.days[i]])])
        self.index = _Blocks(len(points), self._summary)
        self.zoom = zoom
        self.center(cursor)
        self._projection_key = None

    def _summary(self, ids):
        # Every intermediate summary uses the same extrema, so merging summaries is exact.
        extrema, flags = {}, {}
        for i in ids:
            p = self.points[i]
            cap, left = _cap(p), p["left"]
            opening = p.get("points", 0)
            values = (cap, left, None if left is None or not cap else cap * left,
                      None if left is None or not cap else cap * (left + opening), p.get("full"))
            for axis, value in enumerate(values):
                if value is None:
                    continue
                low, high = extrema.get(axis, ((value, i), (value, i)))
                extrema[axis] = min(low, (value, i)), max(high, (value, i))
            flags.setdefault((_mark(p), left is None, bool(cap), bool(p.get("full")),
                              bool(p.get("unpriced_interval"))), i)
        keep = {min(ids), max(ids), *flags.values()}
        for low, high in extrema.values():
            keep.update((low[1], high[1]))
        return sorted(keep)

    @property
    def span(self):
        history = self.times[-1] - self.times[0]
        hours = ZOOMS[self.zoom][1]
        return min(history, timedelta(hours=hours)) if hours else history

    def center(self, cursor):
        self.position(self.times[cursor] - min(self.span / 2, self.times[cursor] - self.times[0]))

    def position(self, begin):
        span = self.span
        self.begin = max(self.times[0], min(begin, self.times[-1] - span))
        self.end = self.begin + span

    def reveal(self, i):
        at = self.times[i]
        # Leave room for the next key, even when readings are only milliseconds apart.
        if at < self.begin:
            shift = min(self.span / 4, self.begin - self.times[0])
            self.position(min(at, self.begin - shift))
        elif at > self.end:
            shift = min(self.span / 4, self.times[-1] - self.end)
            self.position(max(at - self.span, self.begin + shift))

    def magnify(self, direction, cursor):
        zoom = min(len(ZOOMS)-1, max(0, self.zoom + direction))
        if zoom != self.zoom:
            self.zoom = zoom
            self.center(cursor)

    def pan(self, direction, cursor):
        old = self.begin
        delta = min(self.span, old - self.times[0] if direction < 0 else self.times[-1] - self.end)
        if not delta:
            return cursor
        self.position(old + direction * delta)
        lo = bisect_left(self.times, self.begin)
        hi = bisect_right(self.times, self.end)
        if lo == hi:
            # Skip empty ranges in one jump. Keep the cursor on an actual observation.
            i = lo - 1 if direction < 0 else hi
            self.reveal(i)
            return i
        target = self.times[cursor] + direction * delta
        i = bisect_left(self.times, target, lo, hi)
        if i == hi or (i > lo and target - self.times[i-1] < self.times[i] - target):
            return i - 1
        return i

    def projection(self, n, x):
        key = self.begin, self.end, n
        if key == self._projection_key:
            return self._projection
        lo, hi = bisect_left(self.times, self.begin), bisect_right(self.times, self.end)
        if hi - lo <= n * 2:
            ids = range(lo, hi)
        else:
            ids = []
            while lo < hi:
                col = x(self.times[lo])
                stop = bisect_right(self.times, col, lo+1, hi, key=x)
                if stop - lo <= self.index.size:
                    ids.extend(range(lo, stop))
                else:
                    ids.extend(self._summary(list(self.index.representatives(lo, stop))))
                lo = stop
        self._projection = [self.points[i] for i in ids]
        self._projection_key = key
        return self._projection

    def bars(self, n, x):
        def column(day):
            noon = self.begin.replace(hour=12, minute=0, second=0, microsecond=0)
            return max(0, min(n-1, x(noon + (day - self.begin.date()))))

        lo = bisect_left(self.days, self.begin.date())
        hi = bisect_right(self.days, self.end.date())
        bars = {}
        while lo < hi:
            col = column(self.days[lo])
            stop = bisect_right(self.days, col, lo+1, hi, key=column)
            bars[col] = max(self.daily[self.days[i]] for i in self.day_index.representatives(lo, stop))
            lo = stop
        return bars

    def overview(self, n, cursor):
        span = self.times[-1] - self.times[0]

        def col(at):
            return round((n-1) * ((at - self.times[0]) / span)) if span else 0

        first, last = col(self.begin), col(self.end) if span else n-1
        track = ["━" if first <= i <= last else "·" for i in range(n)]
        track[col(self.times[cursor])] = "◆"
        return "".join(track)


def _money(value):
    return "—" if value is None else f"${value:.2f}"


def describe(point, daily, width=None):
    at = point["at"]
    pct = point["left"]
    full = _cap(point)
    left = "unknown" if pct is None else f"{pct:g}%"
    if full and pct is not None:
        left += f" ≈ {_money(full * pct / 100)}"
    summary = f"{at:%Y-%m-%d %H:%M:%S} UTC   {left} left   Ceiling {_money(full)}"
    work = f"Day {_money(daily.get(at.date()))}"
    if point.get("period"):
        summary += " (period)"
    if width is not None and width < len(summary):
        summary = f"{at:%m-%d %H:%M:%S} UTC  {left} left"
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
            if level == nxt:
                grid[nxt][col] = ink
            elif ink == "━":
                grid[level][col], grid[nxt][col] = ("┓", "┗") if level < nxt else ("┛", "┏")
                for row in range(min(level, nxt) + 1, max(level, nxt)):
                    grid[row][col] = "┃"
            else:
                for row in range(min(level, nxt), max(level, nxt)):
                    grid[row][col] = "┊" if ink == "┄" else "│"
                grid[nxt][col] = ink
            level = nxt
    grid[y][x] = ink
    return x, y


def _ticks(begin, end, n):
    span = end - begin
    pattern = "%m-%d" if span >= timedelta(days=3) else "%m-%d %H:%M"
    if span < timedelta(minutes=4):
        pattern = "%H:%M:%S"
    size = len(begin.strftime(pattern))
    count = min(6, n // (size + 3) - 1)
    if count < 1 or span < timedelta(seconds=1):
        return begin.strftime(pattern)[:n]
    unit = 86400 if pattern == "%m-%d" else 1 if pattern == "%H:%M:%S" else 60
    count = min(count, int(span.total_seconds() / unit))
    ticks = [" "] * n
    for i in range(count + 1):
        label = (begin + span * (i/count)).strftime(pattern)
        col = round((n-size) * i/count)
        ticks[col:col+size] = label
    return "".join(ticks)


def render(view, cursor, width, height):
    """Draw a single screen. Reserve space for exact selection and navigation first."""
    point = view.points[cursor]
    begin, end = view.begin, view.end
    n = max(1, width - 9)
    secondary = 2 if height >= 20 else 1 if height >= 14 else 0
    rate_height = 3 if height >= 20 else secondary
    h = max(1, height - 6 - (secondary + rate_height + 2 if secondary else 0))
    seconds = max(0.000001, (end - begin).total_seconds())

    def x(at):
        return round((n-1) * (at - begin).total_seconds() / seconds)

    visible = view.projection(n, x)
    caps = [_cap(p) for p in visible]
    rates = [1000/p["full"] if "full" in p else None for p in visible]
    dollars = any(caps)
    ceiling = max(filter(None, caps), default=100)
    peak = max(filter(None, rates), default=1)
    credit, work, burn = ([[" "] * n for _ in range(size)] for size in (h, secondary, rate_height))
    marks = [" "] * n
    for p in visible:
        col = x(p["at"])
        if mark := _mark(p, dollars):
            # A change in rate must never obscure a reset in the same cell.
            priority = " Δ×REP"
            if priority.index(mark) > priority.index(marks[col]):
                marks[col] = mark
    for line in credit + work + burn:
        line[x(point["at"])] = "·"

    for grid, values, maximum, ink in (
        (credit, caps, ceiling, "┄"),
        (credit, [None if p["left"] is None or (dollars and not cap) else
                  p["left"] * (cap or 100) / 100 for p, cap in zip(visible, caps)], ceiling, "━"),
        (burn, rates, peak, "─"),
    ):
        if not grid:
            continue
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
            if "start" in p and (ink != "━" or last is None or last[0] == x(p["start"])):
                # The interval's estimate applies from its opening reading.
                # The marker stays at the close, when the evidence became available.
                left = max(0, x(p["start"]))
                opening = y
                if ink == "━":
                    fraction = (p["left"] + p["points"]) / 100
                    opening = round((1 - fraction * (caps[i] or 100) / maximum) * (len(grid)-1))
                if last and last[0] == left:
                    for k in range(min(last[1], opening)+1, max(last[1], opening)):
                        grid[k][left] = "┊" if ink == "┄" else "│"
                last = left, opening
            last = _trace(grid, last, x(p["at"]), y, ink, step=ink != "━" or p["window"] == "rolling")
            if ink != "┄":
                grid[y][last[0]] = "•" if grid is credit else "▪"

    # The exact cursor can fall between representatives of a dense column.
    cap = _cap(point)
    if point["left"] is not None and (cap or not dollars):
        row = round((1 - point["left"] * (cap or 100) / 100 / ceiling) * (h-1))
        credit[row][x(point["at"])] = "●"

    bars = view.bars(n, x) if secondary else {}
    top = max(bars.values(), default=1)
    for col, cost in bars.items():
        radius = min(3, int(n * 86400 / seconds / 3))
        for line in work[-max(1, round(cost / top * secondary)):]:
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

    unit = "$" if dollars else "%"
    position = f"{cursor + 1}/{len(view.points)}"
    zoom = ZOOMS[view.zoom][0]
    title = f"{zoom}  {position}   ━ Remaining"
    if width >= 46:
        title += "  ┄ Ceiling" if dollars else "  (%)"
    legend = "R reset  E early  P plan  Δ shift  × gap"
    if len(title) + len(legend) + 2 > width:
        legend = "R reset E early P plan Δ shift × gap"
    if len(title) + len(legend) + 2 > width:
        legend = "R E P Δ ×"
    lines = [title + "  " + legend.rjust(width-len(title)-2),
             " " * 9 + "".join(marks), *axis(credit, ceiling, unit)]
    if secondary:
        lines.extend(["WORK / DAY   Local tokens at list prices" + ("" if bars else " · unavailable"),
                      *axis(work, top, "$"),
                      "QUOTA USED PER $10 OF WORK" + ("" if any(rates) else " · unavailable"),
                      *axis(burn, peak, "")])
    summary, work_detail = describe(point, view.daily, width)
    lines.extend(["    UTC  " + _ticks(begin, end, n),
                  "    ALL  " + view.overview(n, cursor), summary, work_detail])
    if height < 7:
        lines = [title, summary, "    ALL  " + view.overview(n, cursor), work_detail]
    return [line[:width].rstrip() for line in lines[:height]]
