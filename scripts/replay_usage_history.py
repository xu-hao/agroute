"""Replay de-identified local measurements. Only aggregate statistics go to stdout."""

from collections import Counter, defaultdict
from dataclasses import asdict
from fractions import Fraction
from itertools import product
import json
from statistics import median
import sys

from agroute.quota_history import RESET_JITTER_TOLERANCE_SECONDS
from agroute.usage_history import ComparisonRule, _clean_points, _compare, _estimate, _mix_distance

CUTS = (0, 20, 30, 50)


def counts(period):
    return [dict(first=a, last=b, model=mix, speed=None, service_tier=None,
                 credit=Fraction(str(cost)) if ok else None, tokens=tokens)
            for a, b, mix, ok, cost, tokens in period["rows"]]


def priced_runs(period):
    """Monotone stretches separated by resets and unsupported work."""
    rows = counts(period)
    invalid = sorted(r["last"] for r in rows if r["credit"] is None)
    points = []
    gap = 0
    for t, pct in _clean_points(period["readings"], rows):
        crossed = False
        while gap < len(invalid) and invalid[gap] <= t:
            crossed = True
            gap += 1
        if points and (crossed or pct < points[-1][1]):
            yield points, rows
            points = []
        if not points or pct != points[-1][1]:
            points.append((t, pct))
    if points:
        yield points, rows


def segment(rows, start, end):
    counts = [r for r in rows if start[0] < r["first"] and r["last"] <= end[0]]
    delta = Fraction(str(end[1])) - Fraction(str(start[1]))
    if delta <= 1 or not counts or end[0] <= start[0]:
        return None
    row = dict(used_points=delta, full_usd=None, result="not enough data")
    _estimate(row, counts)
    return row if row["full_usd"] else None


def control(period):
    """At most one control per period. Choose by points, without looking at agreement."""
    runs = sorted(priced_runs(period), key=lambda pair: pair[0][-1][1] - pair[0][0][1], reverse=True)
    for points, rows in runs:
        if len(points) < 3:
            continue
        middle = (points[0][1] + points[-1][1]) / 2
        index = min(range(1, len(points)-1), key=lambda i: abs(points[i][1] - middle))
        baseline = segment(rows, points[0], points[index])
        prefixes = [segment(rows, points[index], end) for end in points[index+1:]]
        if baseline and prefixes[-1]:
            return baseline, [p for p in prefixes if p]


def score(controls, rule, *, persist=False):
    alerts = covered = 0
    delays = {str(cut): [] for cut in CUTS[1:]}
    for baseline, prefixes in controls:
        if baseline["used_points"] < rule.min_points:
            continue
        comparable = [p["used_points"] >= rule.min_points and _mix_distance(p, baseline) <= rule.max_mix_distance
                      for p in prefixes]
        covered += any(a and b for a, b in zip(comparable, comparable[1:])) if persist else any(comparable)
        for cut in CUTS:
            prior = None
            for measured in prefixes:
                row = measured.copy()
                for key in ("full_usd", "low_usd", "high_usd"):
                    row[key] *= Fraction(100 - cut, 100)
                _compare(row, [baseline], rule)
                confirmed = prior == row["result"]
                prior = row["result"]
                if persist and not confirmed:
                    continue
                if cut == 0 and row["result"] in ("lower", "higher"):
                    alerts += 1
                    break
                if cut and row["result"] == "lower":
                    delays[str(cut)].append(float(row["used_points"]))
                    break
    misses = sum(len(controls) - len(values) for values in delays.values())
    return dict(pairs=len(controls), alerts=alerts, misses=misses, covered=covered,
                histograms={cut: sorted(Counter(values).items()) for cut, values in delays.items()},
                detected={cut: len(values) for cut, values in delays.items()},
                median_points={cut: median(values) if values else None for cut, values in delays.items()},
                total_points=sum(map(sum, delays.values())))


def candidate_scores(controls, *, persist=False):
    """One aggregate row per rule, with no measurement or account identifiers."""
    rows = []
    for values in product([2, 4, 8, 16, 32], [0, 5, 10, 20, 40, 80], [0, 5, 10, 15, 20]):
        stats = score(controls, ComparisonRule(*values), persist=persist)
        rows.append([*values, stats["covered"], stats["alerts"], stats["total_points"],
                     *stats["detected"].values()])
    return rows


def tune(rows, pairs, weight):
    def rank(row):
        points, mix, change, covered, alerts, delay, *detections = row
        hits = sum(detections)
        loss = 3 * weight * alerts + 3 * pairs - hits
        return (loss, delay / hits if hits else float("inf"), -covered, mix, -change, -points)

    return ComparisonRule(*min(rows, key=rank)[:3])


def reset_groups(periods):
    """Merge jitter before splitting the sample. Keep each stratum in its own comparison."""
    last = key = None
    grouped = defaultdict(list)
    for period in sorted(periods, key=lambda p: p["reset_rel_seconds"]):
        reset = period["reset_rel_seconds"]
        if last is None or reset - last > RESET_JITTER_TOLERANCE_SECONDS:
            key = reset
        last = reset
        grouped[key].append(period)
    return grouped


def observed(groups, rule):
    """Separate, unlabelled between-period comparisons using the production coverage guard."""
    previous = defaultdict(list)
    results = Counter()
    for records in groups.values():
        chosen = {}
        for period in records:
            values = period["readings"]
            if any(a[1] > b[1] for a, b in zip(values, values[1:])):
                continue
            rows = counts(period)
            points = list(_clean_points(values, rows))
            if len(points) < 2:
                continue
            row = segment(rows, points[0], points[-1])
            if not row or row["used_points"] < rule.min_points:
                continue
            key = period["provider"], period["group"], period["window"]
            if key not in chosen or row["used_points"] > chosen[key]["used_points"]:
                chosen[key] = row
        for key, row in chosen.items():
            _compare(row, previous[key], rule)
            previous[key].append(row)
            results[row["result"]] += 1
    return dict(results)


def replay(periods):
    groups = reset_groups(periods)
    controls = defaultdict(list)
    for reset, records in groups.items():
        # A differently rounded copy of the same reset must not count twice.
        candidates = {}
        for period in records:
            pair = control(period)
            if pair:
                width = pair[0]["used_points"] + pair[1][-1]["used_points"]
                identity = period["provider"], period["group"], period["window"]
                if identity not in candidates or width > candidates[identity][0]:
                    candidates[identity] = width, pair
        if candidates:
            controls[reset] = [pair for _, pair in candidates.values()]
    resets = sorted(controls)
    if len(resets) < 2:
        raise ValueError("Need at least two distinct reset groups")
    split = max(1, len(resets)*2//3)
    train = [pair for key in resets[:split] for pair in controls[key]]
    test = [pair for key in resets[split:] for pair in controls[key]]
    evidence = dict(training_pairs=len(train), held_out_pairs=len(test),
                    candidates=candidate_scores(train), persistence=candidate_scores(train, persist=True),
                    evaluations={})

    def evaluate(weight, persist=False):
        key = "persistence" if persist else "candidates"
        rule = tune(evidence[key], len(train), weight)
        held = score(test, rule, persist=persist)
        evidence["evaluations"]["persistence" if persist else str(weight)] = dict(
            rule=asdict(rule), covered=held["covered"], alerts=held["alerts"], histograms=held["histograms"])
        return dict(rule=asdict(rule), training=score(train, rule, persist=persist),
                    held_out=held, observed=observed(groups, rule))

    return dict(evidence=evidence, periods=len(periods), groups=len(groups), resets=len(resets), training_resets=split,
                **evaluate(1.5), equal=evaluate(1), conservative=evaluate(2), persistence=evaluate(1.5, True),
                unrestricted=score(test, ComparisonRule(2, 100, 0)))


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as source:
        data = json.load(source)
    if data["units"] != "seconds":
        raise ValueError("expected seconds relative to reset")
    print(json.dumps(replay(data["periods"]), indent=2))
