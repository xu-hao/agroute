"""Plain decision trace and its ink-only Rich rendering."""

from __future__ import annotations

from math import isfinite

def _number(value):
    return float(value) if type(value) in (int, float) and isfinite(value) else None


def _identity(cell: dict) -> tuple:
    return (cell.get("model"), cell.get("effort"))


def build_decision_trace(document: dict) -> dict:
    """Extract only recorded capability, admission, and cost-race facts."""
    capability = document.get("capability") or {}
    selection = document.get("selection") or {}
    exploration = selection.get("exploration") or {}
    semantic = document.get("semantic") or {}
    sampling = semantic.get("sampling") or {}
    cap_cells = [c for c in capability.get("cells", []) if isinstance(c, dict)]
    by_key = {c.get("key"): c for c in cap_cells}
    ordered = [by_key[k] for k in capability.get("order", []) if k in by_key]
    ordered.extend(c for c in cap_cells if c not in ordered)
    selected = {_identity(c): c for c in selection.get("cells", []) if isinstance(c, dict)}
    spreads = {(c.get("family"), c.get("effort")): c.get("cost_sd")
               for c in sampling.get("cells", []) if isinstance(c, dict)}
    why = {_identity(c): c for c in document.get("why", []) if isinstance(c, dict)}
    competing = {_identity(c) for c in exploration.get("eligible_cells", []) if isinstance(c, dict)}
    chosen = document.get("chosen") or {}
    legacy = document.get("format") != "howhard-decision-v11"
    rows, refused = [], []
    upper_cell = by_key.get(capability.get("upper"), {})
    winner_cell = next((c for c in cap_cells if _identity(c) == _identity(chosen)), {})
    for rank, cell in enumerate(ordered, 1):
        pick = selected.get(_identity(cell), {})
        key = cell.get("key")
        row = {name: cell[name] for name in ("model", "effort", "agent", "key", "P_clear", "prior", "reversal") if name in cell}
        row["rank"] = rank
        row["in_band"] = key in capability.get("band", [])
        row["winner"] = _identity(cell) == _identity(chosen)
        for name in ("tier", "admissible", "credit_ok", "J", "sampled_J"):
            if name in pick:
                row[name] = pick[name]
        if pick:
            row["competing"] = _identity(cell) in competing
            spread = spreads.get((cell.get("family"), cell.get("effort")))
            if _number(spread) is not None:
                row["cost_sd"] = spread
        reason = None
        if pick.get("credit_ok") is False:
            reason = "insufficient credit"
        elif legacy and pick.get("admissible") is False:
            reason = "silent risk exceeds admission limit"
        elif not legacy and pick.get("tier") == "excluded":
            reason = "silent risk excluded by admission tier"
        if reason:
            explanation = why.get(_identity(cell), {})
            row["refusal_reason"] = explanation.get("message") or reason
            refused.append(row)
        else:
            rows.append(row)
    return {
        "capability_format": capability.get("format"),
        "probability_kind": "stated" if capability.get("format") == "howhard-capability-v7" else "position-derived",
        "rows": rows,
        "refused": refused,
        "band_start": capability.get("lower"),
        "band_end": capability.get("upper"),
        "winner": _identity(chosen) if chosen else None,
        "winner_draw": selected.get(_identity(chosen), {}).get("sampled_J"),
        "reach_probability": upper_cell.get("P_clear"),
        "winner_probability": winner_cell.get("P_clear"),
        "exploration_reason": exploration.get("reason"),
        "pool": exploration.get("pool"),
    }


NAME_WIDTH = 44


def _option_label(row: dict, width: int | None = None) -> str:
    """``agent/model / effort``; a long model name is shortened so the effort always shows."""
    model, agent, effort = str(row.get("model", "?")), row.get("agent"), str(row.get("effort", "?"))
    if agent and not model.startswith(f"{agent}/"):
        model = f"{agent}/{model}"
    label = f"{model} / {effort}"
    if width is not None and len(label) > width:
        label = f"{model[:max(1, width - len(effort) - 4)]}… / {effort}"
    return label


def _plot(value, low, high, width=24):
    return max(0, min(width - 1, round((value - low) * (width - 1) / (high - low))))


def _cost_plot(row: dict, low: float, high: float, winner_draw: float | None) -> Text:
    from rich.text import Text

    width = 24
    chars = [" "] * width
    mean, sd, draw = (_number(row.get(k)) for k in ("J", "cost_sd", "sampled_J"))
    if mean is None:
        return Text(" " * width)
    center = _plot(mean, low, high)
    if sd is not None:
        left, right = sorted((_plot(mean - sd, low, high), _plot(mean + sd, low, high)))
        chars[left:right + 1] = ["━" if row.get("competing") else "┄"] * (right - left + 1)
        chars[left] = "┣" if row.get("competing") else "├"
        chars[right] = "┫" if row.get("competing") else "┤"
    chars[center] = "█"
    if row.get("in_band") and winner_draw is not None:
        chars[_plot(winner_draw, low, high)] = "┊"
    if draw is not None:
        chars[_plot(draw, low, high)] = "★" if row.get("winner") else "●"
    result = Text("".join(chars), style="black on white")
    for index, char in enumerate(chars):
        if char in "█●★":
            result.stylize("bold #12437a on white" if char != "★" else "bold #14602c on white", index, index + 1)
    return result


def render_decision_trace(trace: dict, *, order: str = "capability") -> list[Text]:
    """Draw a scrollable graph; color adds emphasis but shapes carry every meaning."""
    from rich.text import Text

    rows = list(trace["rows"])
    if order == "cost":
        rows.sort(key=lambda r: (_number(r.get("J")) is None, _number(r.get("J")) or 0, r["rank"]))
    all_forecasts = [r for r in trace["rows"] + trace["refused"] if _number(r.get("J")) is not None]
    values = [x for r in all_forecasts for x in (
        _number(r.get("J")),
        (_number(r.get("J")) or 0) - (_number(r.get("cost_sd")) or 0),
        (_number(r.get("J")) or 0) + (_number(r.get("cost_sd")) or 0),
        _number(r.get("sampled_J")),
    ) if x is not None]
    low, high = (min(values), max(values)) if values else (0., 1.)
    if low == high:
        high += 1
    stated = trace["probability_kind"] == "stated"
    name_width = min(NAME_WIDTH, max((len(_option_label(r)) for r in rows), default=0))
    lines = [Text(f"Capability: {trace['probability_kind']} P_clear ({trace.get('capability_format') or 'unknown format'})  │  order: {order}", style="black on white")]
    if trace.get("pool") or trace.get("exploration_reason"):
        lines.append(Text("  ".join(part for part in (
            f"Pool: {trace['pool']}" if trace.get("pool") else "",
            f"Race: {trace['exploration_reason']}" if trace.get("exploration_reason") else "",
        ) if part), style="black on white"))
    lines.append(Text("Fit bracket [fit]; ┃ band reach; ┊ winning cost draw; × refused or dropped", style="black on white"))
    lines.append(Text("#rank  option / effort                P_clear " + ("stated → posterior" if stated else "position-derived") + "  │ cost race (expected █  interval ┣━┫/├┄┤  draw ●  winner ★)", style="bold black on white"))
    for row in rows:
        p = _number(row.get("P_clear"))
        bar = [" "] * 21
        if p is not None:
            bar[:max(0, min(20, round(p * 20)))] = ["█"] * max(0, min(20, round(p * 20)))
        # The reach marker passes through every fit-band row. The bracket carries
        # band membership when the order is changed to cost.
        if row["in_band"]:
            reach = _number(trace.get("reach_probability"))
            if reach is not None:
                bar[max(0, min(20, round(reach * 20)))] = "┃"
        cap = Text("".join(bar), style="black on white")
        for i, ch in enumerate(bar):
            if ch in "█┃":
                cap.stylize("bold #12437a on white", i, i + 1)
        prefix = f"#{row['rank']:<3}  {_option_label(row, name_width):{name_width}}  "
        label = f" {p:.2f}" if p is not None else ""
        if stated and _number(row.get("prior")) is not None:
            label = f" {row['prior']:.2f} →" + label
        if row.get("reversal"):
            label += " ↶ reversal"
        label += " [fit]" if row["in_band"] else ""
        line = Text(prefix, style="black on white")
        line.append(cap)
        line.append(label + "  │ ", style="black on white")
        if "J" in row:
            line.append(_cost_plot(row, low, high, _number(trace.get("winner_draw"))))
            line.append(f"  {row['J']:.2f}" + (f" ±{row['cost_sd']:.2f}" if "cost_sd" in row else "") + (f"  draw {row['sampled_J']:.2f}" if "sampled_J" in row else "") + ("  × out" if not row.get("competing") else ""), style="black on white")
        lines.append(line)
    if trace["refused"]:
        lines.append(Text("─" * 40 + " refused before race", style="black on white"))
        for row in trace["refused"]:
            lines.append(Text(f"× #{row['rank']} {_option_label(row)}: {row['refusal_reason']}", style="black on white"))
    return lines
