"""Monochrome credit history for a single subscription counter."""

from bisect import bisect_left, bisect_right
from datetime import datetime, time, timedelta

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

_BRAILLE_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)
_BAR_BLOCKS = " ▁▂▃▄▅▆▇█"


def overview_capacity(width, total_days=None):
    """Return (day_capacity, strip_width) adapted to width; snap to whole weeks when overflowing."""
    strip_w = max(1, width - 10) if width >= 11 else max(1, width - 9)
    raw_fit = max(1, strip_w // 4)
    snapped = (raw_fit // 7) * 7 if raw_fit >= 7 else raw_fit
    if total_days is not None and total_days <= raw_fit:
        return total_days, strip_w
    return snapped, strip_w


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
        self.first_day = self.times[0].date()
        self.last_day = self.times[-1].date()
        self.total_days = (self.last_day - self.first_day).days + 1
        self.overview_capacity = 14
        self.overview_step = 14
        self.overview_start = self._clamped_overview_start(
            self.times[cursor].date() - timedelta(days=self.overview_capacity - 1),
            self.overview_capacity,
        )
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

    def _clamped_overview_start(self, start_day, cap):
        if self.total_days <= cap:
            return self.first_day
        max_start = self.last_day - timedelta(days=cap - 1)
        return max(self.first_day, min(max_start, start_day))

    def _follow_overview(self, cursor):
        cap = self.overview_capacity
        if self.total_days <= cap:
            self.overview_start = self.first_day
            return
        cur_day = self.times[cursor].date()
        ov_end = self.overview_start + timedelta(days=cap - 1)
        if cur_day < self.overview_start:
            self.overview_start = self._clamped_overview_start(cur_day, cap)
        elif cur_day > ov_end:
            self.overview_start = self._clamped_overview_start(cur_day - timedelta(days=cap - 1), cap)

    def sync_overview(self, cursor, cap, step=None):
        """Keep the overview capacity synced to terminal width while keeping the cursor visible."""
        self.overview_capacity = cap
        if step is not None:
            self.overview_step = step
        if self.total_days <= cap:
            self.overview_start = self.first_day
            return
        self._follow_overview(cursor)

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
        self._follow_overview(i)

    def magnify(self, direction, cursor):
        zoom = min(len(ZOOMS)-1, max(0, self.zoom + direction))
        if zoom != self.zoom:
            self.zoom = zoom
            self.center(cursor)
            self._follow_overview(cursor)

    def pan(self, direction, cursor):
        old = self.begin
        delta = min(self.span, old - self.times[0] if direction < 0 else self.times[-1] - self.end)
        if not delta:
            self._follow_overview(cursor)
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
            i -= 1
        self._follow_overview(i)
        return i

    def pan_overview(self, direction, cursor):
        """Page the overview strip earlier (-1) or later (+1) by one snapped overview span."""
        cap = self.overview_capacity
        step = self.overview_step or cap
        if self.total_days <= cap:
            return cursor
        old_start = self.overview_start
        new_start = self._clamped_overview_start(old_start + timedelta(days=direction * step), cap)
        if new_start == old_start:
            return cursor
        new_end = new_start + timedelta(days=cap - 1)
        tz = self.times[0].tzinfo
        ov_t0 = datetime.combine(new_start, time.min, tzinfo=tz)
        ov_t1 = datetime.combine(new_end + timedelta(days=1), time.min, tzinfo=tz)
        lo = bisect_left(self.times, ov_t0)
        hi = bisect_left(self.times, ov_t1)
        if lo < hi:
            self.overview_start = new_start
            target = self.times[cursor] + timedelta(days=direction * step)
            target = max(ov_t0, min(self.times[hi - 1], target))
            idx = bisect_left(self.times, target, lo, hi)
            if idx == hi or (idx > lo and target - self.times[idx - 1] < self.times[idx] - target):
                new_cursor = idx - 1
            else:
                new_cursor = idx
        elif direction < 0 and lo > 0:
            new_cursor = lo - 1
            obs_day = self.times[new_cursor].date()
            self.overview_start = self._clamped_overview_start(obs_day, cap)
        elif direction > 0 and hi < len(self.times):
            new_cursor = hi
            obs_day = self.times[new_cursor].date()
            self.overview_start = self._clamped_overview_start(obs_day - timedelta(days=cap - 1), cap)
        else:
            return cursor
        self.center(new_cursor)
        return new_cursor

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


def _money(value):
    return "—" if value is None else f"${value:,.2f}"


def _fmt_axis(value, unit):
    if unit == "%":
        return f"{value:.3g}%"
    if value == 0:
        return "$0"
    if value >= 1000:
        return f"${value / 1000:.3g}k"
    return f"${value:.3g}" if value >= 10 else f"${value:.2g}"


def _fmt_day_peak(peak):
    if peak <= 0:
        return "$0/d"
    if peak >= 1000:
        text = f"${peak / 1000:.3g}k/d"
        return text if len(text) <= 7 else f"${peak / 1000:.2g}k/d"
    return f"${peak:.0f}/d" if peak >= 10 else f"${peak:.2g}/d"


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


def describe_detail(point, row, daily, width=None):
    """Format selected reading details for the standard #detail-pane."""
    at = point["at"]
    pct = point["left"]
    full = _cap(point)

    boundary = point.get("boundary")
    if boundary:
        code = {"reset": "R", "early reset": "E", "plan changed": "P"}.get(boundary, "×")
        event_val = f"{code} {boundary}"
    elif "change" in point:
        event_val = f"Δ rate shift ({point['burn_change']:+.0f}%)"
    elif row and "event" in row:
        event_val = f"! {row['event']}"
    else:
        event_val = "—"

    if pct is None:
        quota_val = "unknown"
    elif full:
        quota_val = f"{pct:g}% left ({_money(full * pct / 100)})"
    else:
        quota_val = f"{pct:g}% left"

    if full is None:
        ceil_val = "—"
    elif point.get("period"):
        ceil_val = f"{_money(full)} (period estimate)"
    else:
        ceil_val = _money(full)

    day_val = _money(daily.get(at.date()))
    if "work" in point:
        rate_val = 1000 / point["full"]
        cmp_str = f" ({point['burn_change']:+.0f}% vs prior)" if "burn_change" in point else ""
        hourly = _money(point["work"] / point["hours"]) if point.get("hours") else "—"
        rate_str = (
            f"{point['points']:g} pts / {_money(point['work'])} in {point['hours']:.2f}h "
            f"({hourly}/h) · {rate_val:.2f} pts/$10{cmp_str} · Day {day_val}"
        )
    else:
        rate_str = f"No measured rate · Day {day_val}"

    if width is not None and width < 76:
        line1 = f"Time {at:%m-%d %H:%M} UTC · {event_val}"
        line2 = f"Quota {quota_val} · Ceil {ceil_val}"
        if len(line2) > width and full and pct is not None:
            compact_ceil = _money(full) if not point.get("period") else f"{_money(full)} (per)"
            line2 = f"Quota {pct:g}% ({_money(full * pct / 100)}) · Ceil {compact_ceil}"
        if "work" in point:
            rate_val = 1000 / point["full"]
            cmp_s = f"{point['burn_change']:+.0f}% vs prior · " if "burn_change" in point else ""
            hourly = _money(point["work"] / point["hours"]) if point.get("hours") else "—"
            line3 = f"Rate {point['points']:g}p/{_money(point['work'])} {point['hours']:.1f}h ({hourly}/h)"
            line4 = f"Burn {rate_val:.2f}p/$10 · {cmp_s}Day {day_val}"
            return "\n".join((line1, line2, line3, line4))
        line3 = f"Rate No measured rate · Day {day_val}"
        return "\n".join((line1, line2, line3))

    line1 = f"  Time     {f'{at:%Y-%m-%d %H:%M:%S} UTC':<28}  Event    {event_val}"
    line2 = f"  Quota    {quota_val:<28}  Ceiling  {ceil_val}"
    line3 = f"  Rate     {rate_str}"
    if width is not None and len(line3) > width and " · Day " in rate_str:
        head, tail = rate_str.rsplit(" · Day ", 1)
        return "\n".join((line1, line2, f"  Rate     {head}", f"  Day      {tail}"))
    return "\n".join((line1, line2, line3))


def _set_subpixel(canvas, px, py):
    rows = len(canvas)
    cols = len(canvas[0]) if rows else 0
    if 0 <= py < rows * 4 and 0 <= px < cols * 2:
        canvas[py // 4][px // 2] |= _BRAILLE_BITS[py % 4][px % 2]


def _braille_line(canvas, x0, y0, x1, y1):
    """Draw a 2x4 Braille subpixel segment using integer Bresenham."""
    dx = abs(x1 - x0)
    dy = abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx - dy
    x, y = x0, y0
    while True:
        _set_subpixel(canvas, x, y)
        if x == x1 and y == y1:
            break
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            x += sx
        if e2 < dx:
            err += dx
            y += sy


def _trace_ceiling(grid, previous, x, y):
    if previous:
        start, level = previous
        for col in range(start + 1, x + 1):
            nxt = y if col == x else level
            if level != nxt:
                for row in range(min(level, nxt), max(level, nxt)):
                    grid[row][col] = "┊"
            grid[nxt][col] = "┄"
            level = nxt
    grid[y][x] = "┄"
    return x, y


def _x_axis(begin, end, n, col_fn, boundaries):
    """Render the X-axis rule and non-colliding time + bracket-free event ticks."""
    axis_chars = ["─"] * n
    label_chars = [" "] * n

    def can_place(start, size, pad=1):
        lo = max(0, start - pad)
        hi = min(n, start + size + pad)
        return all(ch == " " for ch in label_chars[lo:hi])

    def write_label(col, lbl, pad=1, anchor_left=False):
        if len(lbl) > n:
            return False
        start = 0 if anchor_left else max(0, min(n - len(lbl), col - len(lbl) // 2))
        if not can_place(start, len(lbl), pad=pad):
            return False
        label_chars[start:start + len(lbl)] = lbl
        if 0 <= col < n:
            axis_chars[col] = "┴"
        return True

    priority = "PREP×"
    ordered_bounds = sorted(
        boundaries.items(),
        key=lambda item: (priority.index(item[1][0]) if item[1][0] in priority else 9, item[0]),
    )
    for col, (code, at) in ordered_bounds:
        axis_chars[col] = "┴"
        lbl = f"{code} {at:%H:%M}"
        if not write_label(col, lbl, pad=1):
            write_label(col, code, pad=1)

    span = end - begin
    if span >= timedelta(seconds=1):
        if span < timedelta(minutes=4):
            candidates = [begin + span * (i / 4) for i in range(5)]
            fmt_first = "%H:%M:%S"
            fmt_next = "%H:%M:%S"
        elif span < timedelta(days=3):
            step_hours = 1 if span <= timedelta(hours=6) else 6 if span <= timedelta(days=1) else 12
            step = timedelta(hours=step_hours)
            base = begin.replace(minute=0, second=0, microsecond=0)
            base = base.replace(hour=(base.hour // step_hours) * step_hours)
            candidates = [begin]
            cur = base + step
            while cur < end:
                candidates.append(cur)
                cur += step
            candidates.append(end)
            fmt_first = "%m-%d %H:%M"
            fmt_next = "%H:%M"
        else:
            step_days = 1 if span <= timedelta(days=7) else 3 if span <= timedelta(days=21) else 7
            step = timedelta(days=step_days)
            cur = begin.replace(hour=0, minute=0, second=0, microsecond=0)
            if cur < begin:
                cur += timedelta(days=1)
            candidates = [begin]
            while cur < end:
                candidates.append(cur)
                cur += step
            candidates.append(end)
            fmt_first = "%m-%d"
            fmt_next = "%m-%d"

        prev_date = None
        # Place endpoints (begin, end) before interior ticks so the right edge is never crowded out.
        endpoints = [candidates[0]]
        if len(candidates) > 1:
            endpoints.append(candidates[-1])
        for idx, tick_at in enumerate(endpoints):
            col = col_fn(tick_at)
            lbl = tick_at.strftime(fmt_first)
            if write_label(col, lbl, pad=2, anchor_left=(idx == 0 and col == 0)):
                prev_date = tick_at.date()
        prev_date = candidates[0].date()
        for tick_at in candidates[1:-1]:
            col = col_fn(tick_at)
            if fmt_next == "%H:%M" and tick_at.date() != prev_date:
                lbl = tick_at.strftime("%m-%d %H:%M")
            else:
                lbl = tick_at.strftime(fmt_next)
            if write_label(col, lbl, pad=2):
                prev_date = tick_at.date()
    elif n >= 8:
        lbl = begin.strftime("%H:%M:%S")[:n]
        write_label(0, lbl, pad=2, anchor_left=True)

    return f"{'':>7} └{''.join(axis_chars)}", f"{'':>9}{''.join(label_chars).rstrip()}"


def _render_overview(view, cursor, width, *, show_daily):
    """Render the width-adaptive week-snapped overview scrubber and $/day minimap."""
    snapped, _ = overview_capacity(width)
    cap, strip_w = overview_capacity(width, view.total_days)
    view.sync_overview(cursor, cap, step=snapped)

    shown_days = min(view.total_days, cap)
    ov_start = view.overview_start
    ov_end = ov_start + timedelta(days=shown_days - 1)
    has_earlier = ov_start > view.first_day
    has_later = ov_end < view.last_day

    days = [ov_start + timedelta(days=i) for i in range(shown_days)]
    slots = [
        (i * strip_w // shown_days, (i + 1) * strip_w // shown_days)
        for i in range(shown_days)
    ]

    tz = view.times[0].tzinfo
    ov_t0 = datetime.combine(ov_start, time.min, tzinfo=tz)
    ov_seconds = max(1.0, shown_days * 86400.0)

    def ov_col(at):
        frac = (at - ov_t0).total_seconds() / ov_seconds
        return max(0, min(strip_w - 1, round(frac * (strip_w - 1))))

    left_arrow = "◀" if has_earlier else " "
    right_arrow = "▶" if has_later else ""

    lines = []
    if show_daily:
        day_costs = [view.daily.get(day) for day in days]
        peak_day = max((cost for cost in day_costs if cost), default=0.0)
        bar_row = [" "] * strip_w
        if peak_day > 0:
            for (sc, ec), cost in zip(slots, day_costs):
                if not cost or cost <= 0:
                    continue
                slot_w = ec - sc
                bar_w = max(1, slot_w - 2) if slot_w >= 4 else max(1, slot_w - 1) if slot_w >= 2 else 1
                level = max(1, min(8, round(8 * cost / peak_day)))
                glyph = _BAR_BLOCKS[level]
                for c in range(sc, min(ec, sc + bar_w)):
                    bar_row[c] = glyph
        peak_lbl = _fmt_day_peak(peak_day)
        lines.append(f"{peak_lbl:>7} {left_arrow}{''.join(bar_row)}{right_arrow}".rstrip())

    # Overview rail: active window `━`, outside `·`, midnight ticks `╵`, cursor `◆`.
    win_start = view.begin
    win_end = view.end
    ov_t1 = ov_t0 + timedelta(days=shown_days)
    if win_end < ov_t0 or win_start > ov_t1:
        w0, w1 = -1, -1
    else:
        w0 = ov_col(max(win_start, ov_t0))
        w1 = ov_col(min(win_end, ov_t1))
        if w1 < w0:
            w0, w1 = w1, w0

    rail = ["━" if w0 <= c <= w1 else "·" for c in range(strip_w)]
    for sc, _ec in slots:
        if 0 <= sc < strip_w:
            rail[sc] = "╵"

    cursor_at = view.times[cursor]
    if ov_t0 <= cursor_at <= ov_t1:
        rail[ov_col(cursor_at)] = "◆"

    if view.total_days <= cap:
        span_lbl = "All"
    elif cap >= 7:
        span_lbl = f"{cap // 7}w"
    else:
        span_lbl = f"{cap}d"
    lines.append(f"{span_lbl:^7} {left_arrow}{''.join(rail)}{right_arrow}".rstrip())

    # Non-colliding overview day labels positioned within each day's column slot.
    day_labels = [" "] * strip_w
    prev_end = -1
    for i, (day, (sc, ec)) in enumerate(zip(days, slots)):
        lbl = f"{day:%m-%d}" if i == 0 else f"{day:%d}"
        pos = sc if i == 0 else max(sc, prev_end + 1)
        limit = strip_w if i == 0 else ec
        if pos > prev_end and pos + len(lbl) <= limit:
            day_labels[pos:pos + len(lbl)] = lbl
            prev_end = pos + len(lbl)
    lines.append(f"{'':>9}{''.join(day_labels).rstrip()}")
    return lines


def render(view, cursor, width, height):
    """Draw a single screen with Braille curves, X-axis event markers, and week-snapped overview."""
    point = view.points[cursor]
    begin, end = view.begin, view.end
    n = max(1, width - 9)
    has_burn = any("full" in p for p in view.points)
    has_daily = bool(view.days)

    if height < 7:
        zoom = ZOOMS[view.zoom][0]
        summary, work_detail = describe(point, view.daily, width)
        ov_lines = _render_overview(view, cursor, width, show_daily=False)
        lines = [f"{zoom} {cursor + 1}/{len(view.points)}", summary, ov_lines[0], work_detail]
        return [line[:width].rstrip() for line in lines[:height]]

    # Allocate bottom bands conservatively so the main Remaining curve keeps readable height.
    base_bottom = 4  # x_rule + x_labels + overview_rail + overview_labels
    show_daily = has_daily and (height - base_bottom >= 4)
    bottom = base_bottom + (1 if show_daily else 0)
    burn_h = 1 if (has_burn and height - bottom >= 4) else 0
    bottom += burn_h
    show_spacer = (height - bottom) >= 6
    bottom += 1 if show_spacer else 0
    h = max(1, height - bottom)

    seconds = max(0.000001, (end - begin).total_seconds())

    def px_fn(at):
        return max(0, min(2 * n - 1, round((2 * n - 1) * (at - begin).total_seconds() / seconds)))

    def col_fn(at):
        return px_fn(at) // 2

    visible = view.projection(n, px_fn)
    caps = [_cap(p) for p in visible]
    rates = [1000 / p["full"] if "full" in p else None for p in visible]
    dollars = any(caps)
    ceiling = max(filter(None, caps), default=100)
    peak = max(filter(None, rates), default=1)

    boundaries = {}
    priority = "×REP"
    for p in visible:
        if b := p.get("boundary"):
            code = {"reset": "R", "early reset": "E", "plan changed": "P"}.get(b, "×")
            col = col_fn(p["at"])
            prev = boundaries.get(col)
            if prev is None or priority.index(code) > priority.index(prev[0]):
                boundaries[col] = (code, p["at"])

    # Ceiling dotted line (┄ / ┊).
    ceil_grid = [[" "] * n for _ in range(h)]
    last_ceil = None
    for i, (p, cap_val) in enumerate(zip(visible, caps)):
        if cap_val is None:
            last_ceil = None
            continue
        if i and (p["series"] != visible[i - 1]["series"] or p["boundary"]
                  or (dollars and p.get("unpriced_interval"))):
            last_ceil = None
        cy = round((1 - cap_val / ceiling) * (h - 1))
        if "start" in p and (last_ceil is None or last_ceil[0] == col_fn(p["start"])):
            left_c = max(0, col_fn(p["start"]))
            if last_ceil and last_ceil[0] == left_c:
                for k in range(min(last_ceil[1], cy) + 1, max(last_ceil[1], cy)):
                    ceil_grid[k][left_c] = "┊"
            last_ceil = left_c, cy
        last_ceil = _trace_ceiling(ceil_grid, last_ceil, col_fn(p["at"]), cy)

    # Remaining curve in 2x4 Braille subpixels.
    rem_mask = [[0] * n for _ in range(h)]
    rem_values = [
        None if p["left"] is None or (dollars and not cap_val)
        else p["left"] * (cap_val or 100) / 100
        for p, cap_val in zip(visible, caps)
    ]
    last_rem = None
    rem_max_py = max(0, 4 * h - 1)
    for i, (p, value) in enumerate(zip(visible, rem_values)):
        if value is None:
            last_rem = None
            continue
        if i and (p["series"] != visible[i - 1]["series"] or p["boundary"]
                  or (dollars and p.get("unpriced_interval"))):
            last_rem = None
        py = max(0, min(rem_max_py, round((1 - value / ceiling) * rem_max_py)))
        px = px_fn(p["at"])
        if "start" in p and (last_rem is None or last_rem[0] == px_fn(p["start"])):
            start_px = max(0, px_fn(p["start"]))
            fraction = (p["left"] + p["points"]) / 100
            open_py = max(0, min(rem_max_py, round((1 - fraction * (caps[i] or 100) / ceiling) * rem_max_py)))
            if last_rem and last_rem[0] == start_px and last_rem[1] != open_py:
                _braille_line(rem_mask, start_px, last_rem[1], start_px, open_py)
            last_rem = start_px, open_py
        if last_rem:
            if p["window"] == "rolling":
                _braille_line(rem_mask, last_rem[0], last_rem[1], px, last_rem[1])
                _braille_line(rem_mask, px, last_rem[1], px, py)
            else:
                _braille_line(rem_mask, last_rem[0], last_rem[1], px, py)
        else:
            _set_subpixel(rem_mask, px, py)
        last_rem = px, py

    # Burn rate in 2x4 Braille subpixels.
    burn_mask = [[0] * n for _ in range(burn_h)] if burn_h else []
    if burn_h:
        last_burn = None
        burn_max_py = max(0, 4 * burn_h - 1)
        for i, (p, rate) in enumerate(zip(visible, rates)):
            if rate is None:
                last_burn = None
                continue
            if i and (p["series"] != visible[i - 1]["series"] or p["boundary"]
                      or (dollars and p.get("unpriced_interval"))):
                last_burn = None
            py = max(0, min(burn_max_py, round((1 - rate / peak) * burn_max_py)))
            px = px_fn(p["at"])
            if "start" in p:
                start_px = max(0, px_fn(p["start"]))
                if last_burn is not None:
                    _braille_line(burn_mask, last_burn[0], last_burn[1], start_px, py)
                _braille_line(burn_mask, start_px, py, px, py)
            elif last_burn is not None:
                _braille_line(burn_mask, last_burn[0], last_burn[1], px, py)
            else:
                _set_subpixel(burn_mask, px, py)
            last_burn = px, py

    # Cursor dot ● coordinates.
    cap = _cap(point)
    cur_col = col_fn(point["at"])
    cur_rem_row = None
    if point["left"] is not None and (cap or not dollars):
        cur_rem_py = max(0, min(rem_max_py, round((1 - point["left"] * (cap or 100) / 100 / ceiling) * rem_max_py)))
        cur_rem_row = cur_rem_py // 4
    cur_burn_row = None
    if burn_h and "full" in point:
        burn_max_py = max(0, 4 * burn_h - 1)
        cur_burn_py = max(0, min(burn_max_py, round((1 - (1000 / point["full"]) / peak) * burn_max_py)))
        cur_burn_row = cur_burn_py // 4

    # Composite main chart rows.
    unit = "$" if dollars else "%"
    mid_row = h // 2 if h >= 3 else -1
    lines = []
    for r in range(h):
        row_chars = []
        for c in range(n):
            if r == cur_rem_row and c == cur_col:
                row_chars.append("●")
            elif rem_mask[r][c]:
                row_chars.append(chr(0x2800 | rem_mask[r][c]))
            elif ceil_grid[r][c] != " ":
                row_chars.append(ceil_grid[r][c])
            elif c in boundaries:
                row_chars.append("┊")
            else:
                row_chars.append(" ")
        if r == 0:
            label = _fmt_axis(ceiling, unit)
            sep = "┼"
        elif r == h - 1:
            label = _fmt_axis(0, unit)
            sep = "┼"
        elif r == mid_row:
            mid_val = ceiling * (1 - r / (h - 1)) if h > 1 else ceiling / 2
            label = _fmt_axis(mid_val, unit)
            sep = "┼"
        else:
            label = ""
            sep = "│"
        lines.append(f"{label:>7} {sep}{''.join(row_chars)}".rstrip())

    # Composite Burn row(s).
    for r in range(burn_h):
        row_chars = []
        for c in range(n):
            if r == cur_burn_row and c == cur_col:
                row_chars.append("●")
            elif burn_mask[r][c]:
                row_chars.append(chr(0x2800 | burn_mask[r][c]))
            elif c in boundaries:
                row_chars.append("┊")
            else:
                row_chars.append(" ")
        label = "Burn" if r == 0 else ""
        lines.append(f"{label:>7} │{''.join(row_chars)}".rstrip())

    # X-axis rule & labels.
    x_rule, x_labels = _x_axis(begin, end, n, col_fn, boundaries)
    lines.extend((x_rule, x_labels))
    if show_spacer:
        lines.append("")
    lines.extend(_render_overview(view, cursor, width, show_daily=show_daily))
    return [line[:width].rstrip() for line in lines[:height]]
