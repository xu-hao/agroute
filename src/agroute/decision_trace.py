"""Plain decision trace and its ink-only Rich rendering."""

from __future__ import annotations

from math import isfinite
import re
import textwrap


def _number(value):
    return float(value) if type(value) in (int, float) and isfinite(value) else None


def _identity(cell: dict) -> tuple:
    return (cell.get("model"), cell.get("effort"))


def _refusal_reason(cell: dict, selection: dict, *, legacy: bool) -> str:
    """Explain a refusal using only values frozen in the receipt."""
    if cell.get("credit_ok") is False:
        available = _number(cell.get("available_credit_usd"))
        needed = _number(cell.get("credit_p80_usd"))
        needed_name = "credit_p80_usd"
        if needed is None:
            needed = _number(cell.get("needed_credit_usd"))
            needed_name = "needed_credit_usd"
        if available is not None and needed is not None:
            return f"insufficient credit ({needed_name} {needed:.6g}; available_credit_usd {available:.6g})"
        return "insufficient credit"

    parts = ["silent risk not admissible" if legacy else "tier excluded by silent risk"]
    pi = _number(cell.get("pi"))
    policy = selection.get("sampling_policy") or {}
    trial = _number(policy.get("trial_probability"))
    if pi is not None:
        parts.append(f"pi {pi:.6g}")
    if trial is not None:
        parts.append(f"trial_probability {trial:.6g}")
    risk = cell.get("P_silent_accepted") or {}
    if isinstance(risk, dict):
        for key in ("mean", "upper"):
            value = _number(risk.get(key))
            if value is not None:
                parts.append(f"P_silent_accepted {key} {value:.6g}")
    constants = selection.get("constants") or {}
    epsilon = _number(constants.get("epsilon"))
    if epsilon is not None:
        parts.append(f"epsilon {epsilon:.6g}")
    return "; ".join(parts)


def _extract_project_sections(text: str) -> list[str]:
    """Return section names delimited by form-feed (``\\x0c``) markers in project context text."""
    if "\x0c" not in text:
        return []
    sections: list[str] = []
    for chunk in text.split("\x0c")[1:]:
        first = chunk.splitlines()[0].strip() if chunk.splitlines() else ""
        if first and first not in sections:
            sections.append(first)
    return sections


# howhard 7.1.0 and later end the first `experience.search` query of `semantic.retrieval` with the
# project's observable characteristics and its short description, each on one line and after the
# task prompt and category. Anchoring at the end keeps a task prompt that quotes the markers from
# standing in for the description.
_QUERY_DESCRIPTION = re.compile(r"\nProject characteristics: \{[^\n]*\}\nProject description: ?([^\n]*)\Z")


def _project_description(raw_pc: dict, semantic: dict) -> str | None:
    """The short project description a receipt recorded, or ``None`` for a receipt that has none.

    A project with a description file records it as ``project_context.description``; otherwise howhard
    derives it from the captured README or manifest and records it only in the retrieval query, where an
    empty derivation is an empty string. Receipts from before 7.1.0 record neither.
    """
    written = raw_pc.get("description")
    if isinstance(written, str) and written.strip():
        return " ".join(written.split())
    retrieval = semantic.get("retrieval") if isinstance(semantic.get("retrieval"), list) else []
    for item in retrieval:
        request = item.get("request") if isinstance(item, dict) else None
        if isinstance(request, dict) and request.get("tool") == "experience.search":
            # Only howhard's own first search is the record; later searches are model-authored.
            query = request.get("query")
            found = _QUERY_DESCRIPTION.search(query) if isinstance(query, str) else None
            return " ".join(found.group(1).split()) if found else None
    return None


def _extract_inputs(document: dict) -> dict:
    """Extract recorded task, project context, policy, reasoning, memory, and evidence inputs."""
    context = document.get("context") if isinstance(document.get("context"), dict) else {}
    semantic = document.get("semantic") if isinstance(document.get("semantic"), dict) else {}
    raw_pc = context.get("project_context") if isinstance(context.get("project_context"), dict) else None
    project_context = None
    if raw_pc is not None:
        raw_text = raw_pc.get("text") if isinstance(raw_pc.get("text"), str) else None
        raw_params = raw_pc.get("parameters") if isinstance(raw_pc.get("parameters"), dict) else None
        params = (
            {k: v for k, v in raw_params.items() if v is None or isinstance(v, (str, int, float, bool))}
            if raw_params is not None
            else {}
        )
        project_context = {
            "revision": raw_pc.get("revision") if isinstance(raw_pc.get("revision"), str) else None,
            "fingerprint": raw_pc.get("fingerprint") if isinstance(raw_pc.get("fingerprint"), str) else None,
            "truncated": raw_pc.get("truncated") if type(raw_pc.get("truncated")) is bool else None,
            "parameters": params,
            "description": _project_description(raw_pc, semantic),
            "text": raw_text,
            "sections": _extract_project_sections(raw_text) if raw_text else [],
        }

    selection = document.get("selection") if isinstance(document.get("selection"), dict) else {}
    raw_constants = selection.get("constants") if isinstance(selection.get("constants"), dict) else {}
    constants = {k: _number(v) for k, v in raw_constants.items() if _number(v) is not None}

    raw_cost_policy = document.get("cost_policy") if isinstance(document.get("cost_policy"), dict) else {}
    cost_policy = {}
    for key in ("comparison", "basis"):
        if isinstance(raw_cost_policy.get(key), str):
            cost_policy[key] = raw_cost_policy[key]
    if type(raw_cost_policy.get("worker_money_included")) is bool:
        cost_policy["worker_money_included"] = raw_cost_policy["worker_money_included"]
    if isinstance(raw_cost_policy.get("unknown_price_models"), list):
        unknown_models = [m for m in raw_cost_policy["unknown_price_models"] if isinstance(m, str)]
        if unknown_models:
            cost_policy["unknown_price_models"] = unknown_models

    capability = document.get("capability") if isinstance(document.get("capability"), dict) else {}

    memories = []
    for item in semantic.get("memories") or []:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "")
        memories.append({
            "id": mid,
            "title": str(item.get("title") or ""),
            "scope": str(item.get("scope") or ""),
            "active": bool(item.get("active", True)),
            "is_execution": mid.startswith("execution:"),
            "body": item.get("body") if isinstance(item.get("body"), str) else "",
        })

    raw_ec = semantic.get("evidence_candidates") if isinstance(semantic.get("evidence_candidates"), dict) else None
    evidence_candidates = None
    if raw_ec is not None:
        cands = []
        for item in raw_ec.get("candidates") or []:
            if not isinstance(item, dict):
                continue
            cands.append({
                "id": str(item.get("id") or ""),
                "family": str(item.get("family") or ""),
                "effort": item.get("effort"),
                "agent": item.get("agent") if isinstance(item.get("agent"), str) else None,
                "outcome": str(item.get("outcome") or ""),
                "similarity": _number(item.get("similarity")),
                "days": _number(item.get("days")),
                "active_seconds": _number(item.get("active_seconds")),
                "ticket": item.get("ticket") if isinstance(item.get("ticket"), str) else None,
            })
        matched = raw_ec.get("matched")
        evidence_candidates = {
            "matched": matched if type(matched) is int else len(cands),
            "candidates": cands,
        }

    stored_forecasts = []
    for item in semantic.get("stored_forecasts") or []:
        if not isinstance(item, dict):
            continue
        sources = item.get("sources") if isinstance(item.get("sources"), list) else []
        stored_forecasts.append({
            "family": str(item.get("family") or ""),
            "effort": item.get("effort"),
            "source_count": len(sources),
        })

    return {
        "task_type": document.get("task_type") if isinstance(document.get("task_type"), str) else None,
        "risk_class": document.get("risk_class") if isinstance(document.get("risk_class"), str) else None,
        "host": document.get("host") if isinstance(document.get("host"), str) else None,
        "has_host": "host" in document,
        "project": document.get("project") if isinstance(document.get("project"), str) else None,
        "seed": document.get("seed") if type(document.get("seed")) is int else None,
        "task_text": context.get("task_text") if isinstance(context.get("task_text"), str) else None,
        "project_context": project_context,
        "constants": constants,
        "cost_policy": cost_policy,
        "capability_reason": capability.get("reason") if isinstance(capability.get("reason"), str) else None,
        "semantic_reason": semantic.get("reason") if isinstance(semantic.get("reason"), str) else None,
        "memories": memories,
        "evidence_candidates": evidence_candidates,
        "stored_forecasts": stored_forecasts,
    }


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
        took_part = row["winner"] or _identity(cell) in competing
        refused_before_race = not took_part and (
            pick.get("credit_ok") is False
            or (pick.get("admissible") is False if legacy else pick.get("tier") == "excluded")
        )
        if refused_before_race:
            row["refusal_reason"] = _refusal_reason(pick, selection, legacy=legacy)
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
        "inputs": _extract_inputs(document),
    }


NAME_WIDTH = 44


def _option_label(row: dict, width: int | None = None) -> str:
    """``agent/model / effort``; a long model name is shortened so the effort always shows."""
    model, agent = str(row.get("model", "?")), row.get("agent")
    if "effort" in row:
        effort = "—" if row["effort"] is None else str(row["effort"])
    else:
        effort = "?"
    if agent and not model.startswith(f"{agent}/"):
        model = f"{agent}/{model}"
    label = f"{model} / {effort}"
    if width is not None and len(label) > width:
        label = f"{model[:max(1, width - len(effort) - 4)]}… / {effort}"
    return label


PLOT_WIDTH = 40
PROBABILITY_LABEL_WIDTH = 55


def _plot(value, low, high, width=PLOT_WIDTH):
    return max(0, min(width - 1, round((value - low) * (width - 1) / (high - low))))


def _cost_plot(row: dict, low: float, high: float, winner_draw: float | None) -> Text:
    from rich.text import Text

    width = PLOT_WIDTH
    chars = [" "] * width
    mean, sd, draw = (_number(row.get(k)) for k in ("J", "cost_sd", "sampled_J"))
    if mean is None:
        return Text(" " * width)
    if sd is not None:
        left, right = sorted((_plot(mean - sd, low, high), _plot(mean + sd, low, high)))
        chars[left:right + 1] = ["━" if row.get("competing") else "┄"] * (right - left + 1)
        chars[left] = "┣" if row.get("competing") else "├"
        chars[right] = "┫" if row.get("competing") else "┤"

    occupied = set()

    def mark(value: float, glyph: str, *, right_first: bool = True) -> None:
        position = _plot(value, low, high)
        for distance in range(width):
            candidates = (position + distance, position - distance) if right_first else (position - distance, position + distance)
            for candidate in candidates:
                if 0 <= candidate < width and candidate not in occupied:
                    chars[candidate] = glyph
                    occupied.add(candidate)
                    return

    # The point estimate wins collisions, followed by expected cost and the
    # dashed guide. A lower-priority mark moves to the nearest free column.
    if draw is not None:
        mark(draw, "★" if row.get("winner") else "●")
    mark(mean, "█", right_first=draw is None or mean >= draw)
    if row.get("in_band") and winner_draw is not None:
        mark(winner_draw, "┊")
    result = Text("".join(chars), style="black on white")
    for index, char in enumerate(chars):
        if char in "█●★":
            result.stylize("bold #12437a on white" if char != "★" else "bold #14602c on white", index, index + 1)
    return result


def _wrap_block(text: str, width: int, *, indent: str = "  ", max_lines: int | None = None) -> tuple[list[str], bool]:
    """Wrap multi-line text cleanly, turning ``\\x0c<section>`` markers into dividers."""
    inner_width = max(20, width - len(indent))
    out: list[str] = []
    chunks = text.replace("\r\n", "\n").replace("\r", "\n").split("\x0c")
    for idx, chunk in enumerate(chunks):
        chunk_lines = chunk.split("\n")
        if idx > 0 and chunk_lines:
            section = chunk_lines[0].strip()
            chunk_lines = chunk_lines[1:]
            if section:
                out.append(f"{indent}── {section} ──")
        for raw_line in chunk_lines:
            if not raw_line.strip():
                if idx == 0 and not out:
                    continue
                out.append("")
                continue
            wrapped = textwrap.wrap(
                raw_line,
                width=inner_width,
                break_long_words=True,
                break_on_hyphens=False,
                replace_whitespace=False,
                drop_whitespace=True,
            )
            out.extend(f"{indent}{part}" for part in (wrapped or [""]))
    if max_lines is not None and len(out) > max_lines:
        return out[:max_lines], True
    return out, False


def _fmt_effort(value: object) -> str:
    return "—" if value is None else str(value)


def _render_inputs_lines(inputs: dict, *, full: bool, width: int) -> list[Text]:
    from rich.text import Text

    lines: list[Text] = []
    wrap_width = max(40, width)

    def add(content: str, *, bold: bool = False) -> None:
        style = "bold black on white" if bold else "black on white"
        lines.append(Text(content, style=style))

    def add_wrapped(
        content: str, *, indent: str = "", continuation: str = "  ", bold: bool = False, max_lines: int | None = None
    ) -> bool:
        """Add the wrapped content, at most ``max_lines`` lines; say whether lines were left out."""
        if not content:
            add("", bold=bold)
            return False
        wrapped = textwrap.wrap(
            content,
            width=wrap_width,
            initial_indent=indent,
            subsequent_indent=continuation,
            break_long_words=True,
            break_on_hyphens=False,
            replace_whitespace=False,
            drop_whitespace=True,
        )
        parts = wrapped or [indent]
        for part in parts[:max_lines]:
            add(part, bold=bold)
        return max_lines is not None and len(parts) > max_lines

    meta_parts = []
    if inputs.get("task_type"):
        meta_parts.append(f"task_type={inputs['task_type']}")
    if inputs.get("risk_class"):
        meta_parts.append(f"risk={inputs['risk_class']}")
    if inputs.get("host"):
        meta_parts.append(f"host={inputs['host']}")
    elif inputs.get("has_host"):
        meta_parts.append("host=unnamed")
    if inputs.get("project"):
        meta_parts.append(f"project={inputs['project']}")
    if inputs.get("seed") is not None:
        meta_parts.append(f"seed={inputs['seed']}")
    if meta_parts:
        add_wrapped("Metadata: " + " · ".join(meta_parts))

    constants = inputs.get("constants") or {}
    if constants:
        const_parts = []
        for key in ("C_loud", "C_silent", "lambda_per_hour", "epsilon", "explore_within"):
            if key in constants:
                val = constants[key]
                if key in ("C_loud", "C_silent"):
                    const_parts.append(f"{key}=${val:g}")
                elif key == "lambda_per_hour":
                    const_parts.append(f"{key}=${val:g}/h")
                else:
                    const_parts.append(f"{key}={val:g}")
        for key, val in sorted(constants.items()):
            if key not in ("C_loud", "C_silent", "lambda_per_hour", "epsilon", "explore_within"):
                const_parts.append(f"{key}={val:g}")
        add_wrapped("Constants: " + " · ".join(const_parts))

    cost_policy = inputs.get("cost_policy") or {}
    if cost_policy:
        cp_parts = []
        if "comparison" in cost_policy:
            cp_parts.append(f"comparison={cost_policy['comparison']}")
        if "worker_money_included" in cost_policy:
            cp_parts.append(f"worker_money_included={cost_policy['worker_money_included']}")
        if "basis" in cost_policy:
            cp_parts.append(f"basis={cost_policy['basis']}")
        unknown = cost_policy.get("unknown_price_models") or []
        if unknown:
            cp_parts.append(f"unknown_price_models={len(unknown)}")
        if cp_parts:
            add_wrapped("Cost policy: " + " · ".join(cp_parts))

    task_text = inputs.get("task_text")
    if isinstance(task_text, str):
        add("Task prompt:", bold=True)
        if task_text.strip():
            wrapped, truncated = _wrap_block(task_text, wrap_width, max_lines=None if full else 8)
            for part in wrapped:
                add(part)
            if truncated:
                add_wrapped("… (press c for full task & project context)", indent="  ", continuation="  ")
        else:
            add("  (empty)")

    pc = inputs.get("project_context")
    if isinstance(pc, dict):
        add("Project context:", bold=True)
        pc_meta = []
        if pc.get("revision"):
            rev = pc["revision"]
            pc_meta.append(f"revision={rev if full else rev[:12]}")
        if pc.get("fingerprint"):
            fp = pc["fingerprint"]
            pc_meta.append(f"fingerprint={fp if full else fp[:12]}")
        if pc.get("truncated") is not None:
            pc_meta.append(f"truncated={pc['truncated']}")
        if pc_meta:
            add_wrapped(" · ".join(pc_meta), indent="  ", continuation="  ")
        params = pc.get("parameters") or {}
        param_parts = [f"{k}={v}" for k, v in sorted(params.items()) if v is not None]
        if param_parts:
            add_wrapped("parameters: " + ", ".join(param_parts), indent="  ", continuation="  ")
        sections = pc.get("sections") or []
        if sections:
            add_wrapped("sections: " + ", ".join(sections), indent="  ", continuation="  ")
        description = pc.get("description")
        pc_text = pc.get("text")
        if description:
            # The short description stands in for the captured README, manifests, and source heads.
            if add_wrapped(f"description: {description}", indent="  ", continuation="    ", max_lines=None if full else 6):
                add_wrapped("… (press c for full project context)", indent="  ", continuation="  ")
        elif description == "":
            add("  description: (empty)")
        elif isinstance(pc_text, str) and pc_text.strip():
            wrapped, truncated = _wrap_block(pc_text, wrap_width, max_lines=None if full else 6)
            for part in wrapped:
                add(part)
            if truncated:
                add_wrapped("… (press c for full project context)", indent="  ", continuation="  ")
        elif not pc_meta and not param_parts and not sections:
            add("  (empty)")

    cap_reason = inputs.get("capability_reason")
    if cap_reason:
        add("Filter reasoning:", bold=True)
        for part in _wrap_block(cap_reason, wrap_width)[0]:
            add(part)

    sem_reason = inputs.get("semantic_reason")
    if sem_reason:
        add("Forecast reasoning:", bold=True)
        for part in _wrap_block(sem_reason, wrap_width)[0]:
            add(part)

    stored_fc = inputs.get("stored_forecasts") or []
    if stored_fc:
        add_wrapped(f"Reused prototype forecasts: {len(stored_fc)} cells", bold=True)
        if full:
            for item in stored_fc:
                add_wrapped(
                    f"{item['family']} / {_fmt_effort(item['effort'])} ({item['source_count']} prototype sources)",
                    indent="  ",
                    continuation="    ",
                )

    memories = inputs.get("memories") or []
    if memories:
        lessons = [m for m in memories if not m.get("is_execution")]
        exec_mems = [m for m in memories if m.get("is_execution")]
        add_wrapped(f"Memories: {len(lessons)} lessons, {len(exec_mems)} execution records", bold=True)
        shown_lessons = lessons if full else lessons[:8]
        for mem in shown_lessons:
            scope = f" [{mem['scope']}]" if mem.get("scope") else ""
            status = "" if mem.get("active", True) else " (inactive)"
            title = mem.get("title") or mem.get("id")
            add_wrapped(f"{mem['id']}: {title}{scope}{status}", indent="  ", continuation="    ")
            if full and mem.get("body"):
                for part in _wrap_block(mem["body"], wrap_width, indent="    ", max_lines=None)[0]:
                    add(part)
        if not full and len(lessons) > len(shown_lessons):
            add_wrapped(
                f"… (+{len(lessons) - len(shown_lessons)} more lessons; press c for full view)",
                indent="  ",
                continuation="  ",
            )
        if full and exec_mems:
            add_wrapped(f"Execution memories ({len(exec_mems)}):", indent="  ", continuation="  ")
            for mem in exec_mems:
                add_wrapped(f"{mem['id']}: {mem.get('title') or ''}", indent="    ", continuation="      ")

    ec = inputs.get("evidence_candidates")
    if isinstance(ec, dict):
        cands = ec.get("candidates") or []
        add_wrapped(f"Evidence candidates: {ec.get('matched', len(cands))} matched ({len(cands)} listed)", bold=True)
        shown_cands = cands if full else cands[:8]
        for item in shown_cands:
            parts = [item["id"], item["outcome"]]
            if item.get("family"):
                parts.append(f"family={item['family']}")
            parts.append(f"effort={_fmt_effort(item.get('effort'))}")
            if item.get("similarity") is not None:
                parts.append(f"sim={item['similarity']:.3f}")
            if item.get("days") is not None:
                parts.append(f"days={item['days']:.1f}")
            if item.get("active_seconds") is not None:
                parts.append(f"active={item['active_seconds']:.0f}s")
            if item.get("ticket"):
                parts.append(f"ticket={item['ticket']}")
            add_wrapped(" · ".join(parts), indent="  ", continuation="    ")
        if not full and len(cands) > len(shown_cands):
            add_wrapped(
                f"… (+{len(cands) - len(shown_cands)} more runs; press c for full view)",
                indent="  ",
                continuation="  ",
            )

    return lines


def render_decision_inputs(trace: dict, *, width: int = 100) -> list[Text]:
    """Render the full wrapped task, project context, policy, reasoning, memory, and evidence view."""
    from rich.text import Text

    wrap_width = max(40, width)
    header_text = "Decision inputs & context  │  press c for capability & cost trace"
    header_lines = textwrap.wrap(
        header_text,
        width=wrap_width,
        break_long_words=True,
        break_on_hyphens=False,
    ) or [header_text]
    lines = [Text(part, style="bold black on white") for part in header_lines]
    lines.append(Text("─" * min(wrap_width, 100), style="black on white"))
    inputs = trace.get("inputs") if isinstance(trace, dict) else None
    rendered = _render_inputs_lines(inputs, full=True, width=wrap_width) if isinstance(inputs, dict) else []
    if not rendered:
        lines.append(Text("No decision inputs recorded in this receipt.", style="black on white"))
    else:
        lines.extend(rendered)
    for line in lines:
        line.no_wrap = True
    return lines


def render_decision_trace(trace: dict, *, order: str = "capability", width: int = 110) -> list[Text]:
    """Draw a scrollable graph; color adds emphasis but shapes carry every meaning."""
    from rich.text import Text

    rows = list(trace["rows"])
    if order == "cost":
        rows.sort(key=lambda r: (_number(r.get("J")) is None, _number(r.get("J")) or 0, r["rank"]))
    all_forecasts = [r for r in trace["rows"] if _number(r.get("J")) is not None]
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
    name_width = min(NAME_WIDTH, max((len(_option_label(r)) for r in rows + trace["refused"]), default=0))
    lines = [Text(f"Capability: {trace['probability_kind']} P_clear ({trace.get('capability_format') or 'unknown format'})  │  order: {order}", style="black on white")]
    if trace.get("pool") or trace.get("exploration_reason"):
        lines.append(Text("  ".join(part for part in (
            f"Pool: {trace['pool']}" if trace.get("pool") else "",
            f"Race: {trace['exploration_reason']}" if trace.get("exploration_reason") else "",
        ) if part), style="black on white"))
    lines.append(Text("Fit bracket [fit]; ┃ band reach; ┊ winning cost draw; × refused or dropped", style="black on white"))
    # The header uses the rows' column widths, so its titles sit over their columns.
    kind = "stated → posterior" if stated else "position-derived"
    lines.append(Text(f"{'#rank':<6}{'option / effort':<{name_width}}  {'P_clear':<21}{kind:<{PROBABILITY_LABEL_WIDTH}} │ "
                      "cost race (expected █  interval ┣━┫/├┄┤  draw ●  winner ★)", style="bold black on white"))
    def render_row(row: dict) -> Text:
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
        if row.get("tier"):
            label += f" [{row['tier']}]"
        line = Text(prefix, style="black on white")
        line.append(cap)
        line.append(f"{label:<{PROBABILITY_LABEL_WIDTH}} │ ", style="black on white")
        if "refusal_reason" in row:
            line.append("× " + row["refusal_reason"], style="black on white")
        elif "J" in row:
            line.append(_cost_plot(row, low, high, _number(trace.get("winner_draw"))))
            line.append(f"  {row['J']:.2f}" + (f" ±{row['cost_sd']:.2f}" if "cost_sd" in row else "") + (f"  draw {row['sampled_J']:.2f}" if "sampled_J" in row else "") + ("  × out" if not row.get("competing") else ""), style="black on white")
        return line

    lines.extend(render_row(row) for row in rows)
    if trace["refused"]:
        lines.append(Text("─" * 40 + " refused before race", style="black on white"))
        lines.extend(render_row(row) for row in trace["refused"])
    inputs = trace.get("inputs") if isinstance(trace, dict) else None
    rendered_inputs = _render_inputs_lines(inputs, full=False, width=max(40, width)) if isinstance(inputs, dict) else []
    if rendered_inputs:
        lines.append(Text("", style="black on white"))
        lines.append(Text("─" * 40 + " decision inputs (press c for full view)", style="bold black on white"))
        lines.extend(rendered_inputs)
    for line in lines:
        line.no_wrap = True
    return lines
