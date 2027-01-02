"""A credential-free realtime terminal view of all AGRoute model routes."""

from __future__ import annotations

import codecs
from datetime import datetime, timezone
import json
import shlex
import sys
import threading
import time
from typing import Any, Callable
import unicodedata

from . import credit_graph, frame, usage_process
from .adapters import get_adapter
from .config import FREE_PLAN
from .decision_trace import build_decision_trace, render_decision_inputs, render_decision_trace
from .message_log import read_agent_messages
from .routes import (
    CONTRADICTION_MEANINGS, DETAIL_FIELDS, GRADES, OBSERVED_STATUSES, STATE_MEANINGS, STATES,
    format_close_command, load_route_detail, state_name,
)
from .trust import shell_quote, shown_path
from .validation import AgRouteError, displayable, inventory_agents, parse_timestamp, registered_agents

App = None
Text = None  # type: ignore[assignment,misc]
_KeyedText = None  # type: ignore[assignment,misc]


def plain_char(ch: str) -> str | None:
    """An ASCII character of the same width for a line or sign of the text output, else `None`."""
    sign = {"—": "-", "–": "-", "…": ".", "·": "-", "→": ">"}.get(ch)
    if sign is not None:
        return sign
    name = unicodedata.name(ch, "")
    if name.startswith("BOX DRAWINGS "):
        return "+" if " AND " in name else "|" if name.endswith("VERTICAL") else "-"
    if name.endswith(" BLOCK"):
        return "|" if name.startswith(("LEFT ", "RIGHT ")) else "_" if "EIGHTH" in name else "#"
    return None


def _plain_cells(error: UnicodeError) -> tuple[str, int]:
    """Encoding error handler that keeps the width of each character, so the screen stays aligned."""
    if not isinstance(error, UnicodeEncodeError):
        raise error
    from rich.cells import cell_len

    text = error.object[error.start:error.end]
    return "".join(plain_char(ch) or "?" * cell_len(ch) for ch in text), error.end


def _load_textual() -> bool:
    """Import Textual lazily when the TUI is built so `agr list` and `agr show` stay fast."""
    if App is None:
        try:
            import asyncio
            from rich.table import Table as rich_table
            from rich.text import Text as rich_text
            from textual.app import App as textual_app, ComposeResult
            from textual.binding import Binding
            from textual.containers import Vertical, VerticalScroll
            from textual.css.query import NoMatches
            from textual.events import Resize
            from textual.screen import ModalScreen
            from textual.widgets import DataTable, Footer, Input, Label, OptionList, Static
            from textual.widgets.option_list import Option
        except ImportError:  # pragma: no cover - the package declares Textual; CLI guard is tested
            return False

        class KeyedText(rich_text):
            route_id: str = ""

        globals().update(
            asyncio=asyncio,
            Text=rich_text,
            _KeyedText=KeyedText,
            App=textual_app,
            ComposeResult=ComposeResult,
            Binding=Binding,
            Vertical=Vertical,
            VerticalScroll=VerticalScroll,
            NoMatches=NoMatches,
            Resize=Resize,
            ModalScreen=ModalScreen,
            DataTable=DataTable,
            Footer=Footer,
            Input=Input,
            Label=Label,
            OptionList=OptionList,
            Static=Static,
            Option=Option,
            Table=rich_table,
        )
    return True


_MISSING = (
    "the route TUI needs Textual — install agroute\n"
    "(the scriptable view is: agr list)"
)

_COMPACT_TABLE_WIDTH = 80
_MODE_TABLE_WIDTH = 92  # from here on MODE (6) and 2-unit AGE (7) fit with at least 10 cells for MODEL
_COMPACT_MODEL_WIDTH = 5
_COMPACT_LABEL_WIDTH = 5
_WIDE_MODEL_WIDTH = 24
# The longest state is `interrupted*`, the longest outcome with both marks `interrupted!?`.
_STATE_WIDTH = 12
_OUTCOME_WIDTH = 13
_ROUTE_DROP = ("MODE", "REPO", "AGENT", "EFFORT", "LABEL", "OUTCOME")
_QUOTA_COLS = (
    ("POOL", "pool_label"), ("PLAN", "plan_label"), ("ROLE", "role"), ("STATUS", "status_label"),
    ("WIN", "win_label"), ("%USED", "pct_used"), ("%RSV(nom)", "pct_rsv_nom"), ("%RSV(eff)", "pct_rsv_eff"),
    ("%LEFT", "pct_left"), ("$CAP", "credit_cap"), ("$USED", "credit_used"), ("$RSV(nom)", "credit_rsv_nom"),
    ("$LIVE", "credit_live"), ("$RSV(eff)", "credit_rsv_eff"), ("$LEFT", "credit_left"), ("RESETS", "resets"),
)
_QUOTA_DROP = ("$RSV(nom)", "%RSV(nom)", "$RSV(eff)", "%RSV(eff)", "$LIVE", "$USED", "$CAP", "PLAN", "RESETS", "$LEFT")


def _table_width(table: DataTable, row_count: int, fallback: DataTable | None = None) -> int:
    ref = table if table.size.width > 0 else (fallback or table)
    width = ref.size.width or _COMPACT_TABLE_WIDTH
    if row_count + (table.header_height if table.show_header else 0) > ref.size.height > 0:
        width -= table.styles.scrollbar_size_vertical
    return max(1, width)


def _route_columns(avail: int) -> list[tuple[str, int]]:
    """Route columns and widths fitting `avail` with whole headers and short values."""
    wide = avail >= _MODE_TABLE_WIDTH
    cols = {
        "STATE": _STATE_WIDTH, "OUTCOME": _OUTCOME_WIDTH, "MODE": 6, "REPO": 7, "AGENT": 8,
        "MODEL": _COMPACT_MODEL_WIDTH, "EFFORT": 6, "LABEL": _COMPACT_LABEL_WIDTH, "AGE": 7 if wide else 5,
    }
    order = [c for c in ("STATE", "OUTCOME", "MODE", "REPO", "AGENT", "MODEL", "EFFORT", "LABEL", "AGE")
             if wide or c != "MODE"]
    for drop in _ROUTE_DROP:
        if sum(cols[c] + 2 for c in order) <= avail:
            break
        if drop in order:
            order.remove(drop)
    extra = max(0, avail - sum(cols[c] + 2 for c in order))
    model_extra = min(extra, _WIDE_MODEL_WIDTH - _COMPACT_MODEL_WIDTH)
    cols["MODEL"] += model_extra
    if "LABEL" in order:
        cols["LABEL"] += extra - model_extra
    return [(c, cols[c]) for c in order]


def _quota_columns(rows: list[dict], avail: int) -> list[tuple[int, str, int]]:
    """Quota columns in display order; drop optional ones so headers and cells stay whole."""
    widths = {lbl: max(len(lbl), *(len(displayable(str(r[f]))) for r in rows)) if rows else len(lbl)
              for lbl, f in _QUOTA_COLS}
    kept = {lbl for lbl, _ in _QUOTA_COLS}
    for drop in _QUOTA_DROP:
        if sum(widths[lbl] + 2 for lbl, _ in _QUOTA_COLS if lbl in kept) <= avail:
            break
        kept.discard(drop)
    rest = sum(widths[lbl] + 2 for lbl, _ in _QUOTA_COLS if lbl in kept and lbl != "POOL")
    if widths["POOL"] + 2 + rest > avail:
        widths["POOL"] = max(4, avail - rest - 2)
    return [(i, lbl, widths[lbl]) for i, (lbl, _) in enumerate(_QUOTA_COLS) if lbl in kept]


def _sync_columns(table: DataTable, wanted: list[tuple[str, int]]) -> None:
    current = [(str(c.label), None if c.auto_width else c.width) for c in table.ordered_columns]
    if current != wanted:
        table.clear(columns=True)
        for lbl, width in wanted:
            table.add_column(lbl, width=width)
    table.virtual_size = table.virtual_size.with_width(
        sum(c.get_render_width(table) for c in table.ordered_columns)
    )


def _short_model(model: object, width: int) -> str:
    """Drop the maker prefix, then cut the middle so sibling models stay distinct."""
    name = displayable(str(model or "—"))
    if len(name) <= width:
        return name
    for prefix in ("claude-", "gemini-", "gpt-"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    if len(name) <= width or width <= 1:
        return name[:width]
    head = (width - 1) // 2
    tail = width - 1 - head
    return f"{name[:head]}…{name[-tail:]}" if tail else name[: width - 1] + "…"


async def _off_loop(operation: Callable[[], object]) -> object:
    """Run bounded router I/O without owning the event loop's default executor."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[object] = loop.create_future()

    def deliver(value: object = None, error: BaseException | None = None) -> None:
        if future.done():
            return
        if error is None:
            future.set_result(value)
        else:
            future.set_exception(error)

    def invoke() -> None:
        try:
            value = operation()
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(deliver, None, exc)
            except RuntimeError:
                pass
        else:
            try:
                loop.call_soon_threadsafe(deliver, value, None)
            except RuntimeError:
                pass

    threading.Thread(target=invoke, name="agroute-tui-io", daemon=True).start()
    return await future


def _moment(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _elapsed(start: datetime | None, end: datetime | None, *, compact: bool = False) -> str:
    if start is None or end is None:
        return "—"
    seconds = max(0, round((end - start).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m" if compact else f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h" if compact else f"{hours}h{minutes:02d}m"
    days, hours = divmod(hours, 24)
    if days >= 10000:
        return f"{days // 365}y"
    return f"{days}d" if compact or days >= 1000 else f"{days}d{hours:02d}h"


def _age(row: dict, now: datetime | None = None, *, compact: bool = False) -> str:
    now = now or datetime.now(timezone.utc)
    return _elapsed(_moment(row.get("created_at")), now, compact=compact)


# Black on white, no tints: the word says the state; weight and one strong hue only draw the eye.
_STATE_STYLES = {
    "working": "bold", "waiting": "bold", "unknown": "bold", "failed": "bold red", "killed": "bold red",
}

_OUTCOME_STYLES = {
    "clean": "bold green",
    "loud": "bold red",
    "silent": "bold magenta",
    "interrupted": "bold dark_orange",
    "unscored": "dim",
}


def _row_route_status(row: dict) -> str | None:
    if "route_status" in row:
        val = row.get("route_status")
        return str(val) if val else None
    if row.get("execution_mode") == "raw":
        return None
    st = str(row.get("status") or "routed")
    if st in OBSERVED_STATUSES:
        return "done"
    return st


def _row_route_label(row: dict) -> str:
    if row.get("unrouted_agent"):
        return "agent"
    rs = _row_route_status(row)
    if rs is None:
        return "—"
    if rs == "done" and (row.get("needs_review") or row.get("cap_met") is False):
        return "done*"
    return rs


def _row_state_label(row: dict) -> str:
    """The `STATE` cell: the state, or `conflict` for contradicting records; `*` marks a route to review."""
    if row.get("contradictions"):
        return "conflict"
    state = row.get("state")
    if not state:
        return "—"
    review = "*" if row.get("needs_review") or row.get("cap_met") is False else ""
    return f"{state_name(state)}{review}"


def _state_style(row: dict) -> str | None:
    return "bold red" if row.get("contradictions") else _STATE_STYLES.get(row.get("state"))


def _state_text(row: dict) -> str:
    """The state as the details give it, saying what the records lack or contradict."""
    if row.get("contradictions"):
        return f"conflict ({', '.join(row['contradictions'])})"
    state = row.get("state")
    if not state:
        return "—"
    return state_name(state) + (" (end not recorded)" if row.get("end_not_recorded") else "")


def _row_outcome_label(row: dict) -> str:
    out = row.get("outcome")
    if out:
        return str(out)
    st = row.get("status")
    if st in OBSERVED_STATUSES:
        return str(st)
    return "—"


def _outcome_cell_label(row: dict, width: int | None = None) -> str:
    """The outcome as shown in a table: `!` marks a mismatched receipt and `?` marks a contradiction.

    Within `width` the label is cut and the mark kept. An agent started outside agr has no outcome.
    """
    if row.get("unrouted_agent"):
        return "outside agr"
    label = _row_outcome_label(row)
    mark = (
        ("!" if row.get("outcome_source") == "mismatched_receipt" else "")
        + ("?" if row.get("contradictions") else "")
    )
    if not mark:
        return label if width is None else label[:width]
    if width is None:
        return f"{label}{mark}"
    keep = max(0, width - len(mark))
    return f"{label[:keep]}{mark}"[:width]


def _run_label(row: dict) -> str:
    """Short running-state label; model-reported state is never shown as verified."""
    state = row.get("run_state")
    if state is None or state == "unknown":
        return "—"
    if state == "running":
        return "running" if row.get("run_evidence") == "deterministic" else "running?"
    return str(state)


def _run_detail(row: dict) -> str:
    state = row.get("run_state")
    if state is None:
        return "—"
    evidence = {"deterministic": "verified", "model": "model-reported"}.get(row.get("run_evidence"))
    parts = [str(state)]
    if evidence:
        parts.append(evidence)
    if row.get("run_source"):
        parts.append(f"via {row['run_source']}")
    return " · ".join(parts)


def _is_active_row(row: dict) -> bool:
    if row.get("unrouted_agent"):
        return True
    rs = _row_route_status(row)
    return rs in ("routed", "review")


def _is_live_row(row: dict) -> bool:
    """A row that is working or waiting: listed however old, also when history is hidden."""
    return row.get("state") in ("working", "waiting") or bool(row.get("running_verified"))


def _row_matches_state(row: dict, needle: str) -> bool:
    """Whether the state filter `needle` selects `row`.

    `s` offers the states, the contradiction kinds and `outside`. The states screen narrows to exactly
    one of its counts: `planned:STATE`, `end:GRADE`, `contradiction:KIND` or `outside:STATE`.
    """
    scope, _, name = needle.rpartition(":")
    planned = _row_route_status(row) is not None
    if scope in ("planned", "end"):
        return planned and row.get("state") == name and bool(row.get("end_not_recorded")) == (scope == "end")
    if scope == "outside" or name == "outside":
        return bool(row.get("unrouted_agent")) and name in ("outside", row.get("state"))
    if row.get("unrouted_agent"):
        return False
    if name in CONTRADICTION_MEANINGS:
        return name in (row.get("contradictions") or ())
    if name in GRADES and not planned:
        return _row_outcome_label(row) == name  # a graded receipt that agr did not plan
    return row.get("state") == name


def _state_filter_label(needle: str) -> str:
    """A state filter as the header and the picker name it."""
    scope, _, name = needle.rpartition(":")
    if name == "outside":
        return "Started outside agr"
    suffix = {"end": ", end not recorded", "outside": ", outside agr"}.get(scope, "")
    return state_name(name).capitalize() + suffix


def _compact_cell(value: object, style: str | None = None, *, route_id: str = "") -> Text:
    """Render one fixed-width table value with an explicit overflow marker."""
    cell = _KeyedText(displayable(str(value)), style=style, no_wrap=True, overflow="ellipsis")
    cell.route_id = route_id
    return cell


def _cell_equal(a: object, b: object) -> bool:
    """Compare table cells by both content and formatting."""
    if Text is not None and isinstance(a, Text) and isinstance(b, Text):
        return (
            a.plain == b.plain
            and a.style == b.style
            and a._spans == b._spans
            and getattr(a, "route_id", "") == getattr(b, "route_id", "")
        )
    return a == b


def _repository_label(repository: object) -> str:
    identity = str(repository or "").rstrip("/")
    if identity.endswith("/.git"):
        identity = identity[:-5].rstrip("/")
    elif identity.endswith(".git"):
        identity = identity[:-4]
    return identity.rsplit("/", 1)[-1] or str(repository or "—")


def _repository_memberships(row: dict) -> list[dict]:
    memberships = row.get("repositories")
    if isinstance(memberships, list):
        return [entry for entry in memberships if isinstance(entry, dict)]
    return [{"repository": row.get("repository"), "repository_id": row.get("repository_id")}]


def _matches_repository(row: dict, value: str) -> bool:
    return any(value in (entry.get("repository_id"), entry.get("repository"),
                         _repository_label(entry.get("repository")))
               for entry in _repository_memberships(row))


def _agent_label(row: dict) -> str:
    host = str(row.get("host_agent") or "")
    target = str(row.get("target_agent") or "")
    if host and target and host != target:
        return f"{host}→{target}"
    return target or host or "—"


def _effort_label(effort: object) -> str:
    val = str(effort or "—")
    return "std" if val == "standard" else val


def _invocation_summary(invocation: dict | None, *, mode: str | None = None, loaded: bool = True) -> str:
    if not isinstance(invocation, dict):
        if not loaded and mode in ("native", "cli"):
            return "loading …"
        return "howhard direct decision"
    kind = invocation.get("kind")
    if kind == "native_tool":
        tool_name = invocation.get("tool_name", "native")
        params = invocation.get("parameters") or {}
        compact = {k: v for k, v in params.items() if k not in ("Prompt", "prompt", "message")}
        return f"native_tool {tool_name} {json.dumps(compact, sort_keys=True)}"
    if kind == "cli_command":
        argv = invocation.get("argv") or []
        shown = list(argv[:10])
        if len(argv) > 10:
            shown.append("…")
        return f"cli_command {' '.join(shell_quote(str(a)) for a in shown)}"
    return json.dumps(invocation, sort_keys=True)


def _owner_pid_summary(row: dict) -> str | None:
    proc = row.get("owner_process")
    if not isinstance(proc, dict) or not isinstance(proc.get("pid"), int):
        return None
    alive = row.get("owner_alive")
    state = "alive" if alive is True else ("exited" if alive is False else "recorded")
    return f"{proc['pid']} ({state})"


def _worker_pid_summary(row: dict) -> str | None:
    proc = row.get("worker_process")
    if not isinstance(proc, dict) or not isinstance(proc.get("pid"), int):
        return None
    alive = row.get("worker_alive")
    state = "alive" if alive is True else ("exited" if alive is False else "recorded")
    return f"{proc['pid']} ({state})"


def _owner_session_summary(row: dict, *, compact: bool = False) -> str | None:
    sess = row.get("owner_session")
    if not isinstance(sess, dict):
        return None
    sid = sess.get("session_id")
    if not isinstance(sid, str) or not sid:
        return None
    host = sess.get("host")
    full = f"{host}:{sid}" if isinstance(host, str) and host else sid
    if compact and len(full) > 28:
        return full[:27] + "…"
    return full


def _shown(row: dict) -> tuple:
    """What a listed row shows of its record; its details are read again when this changes."""
    return tuple(row.get(key) for key in ("status", "route_status", "run_state", "state", "observed_at"))


def _as_listed(full: dict, row: dict) -> dict:
    """The full record with the state of the listed row, so that the table and the details agree."""
    return {**full, **{key: row[key] for key in ("state", "end_not_recorded", "contradictions") if key in row}}


def _main_numbers(counts: dict) -> str:
    """The numbers on the top line; agents started outside agr follow apart when there are any."""
    states, outside = counts.get("states") or {}, counts.get("outside_agr") or {}
    shown = []
    for name in ("working", "waiting", "finished", "exited", "failed", "killed", "unknown"):
        count = states.get(name, 0)
        if count or name not in ("failed", "killed", "unknown"):
            shown.append(f"{count} {name}")
    working_out, waiting_out = outside.get("working", 0), outside.get("waiting", 0)
    if working_out or waiting_out:
        shown.append(f"outside agr: {working_out} working · {waiting_out} waiting")
    if any((counts.get("contradictions") or {}).values()):
        shown.append("! check records (S)")
    return " · ".join(shown)


def _state_options(counts: dict) -> list:
    """The states screen: every state with its count, zeros too, then what is counted apart."""
    states, missing = counts.get("states") or {}, counts.get("end_not_recorded") or {}
    kinds, outside = counts.get("contradictions") or {}, counts.get("outside_agr") or {}

    def line(key: str, name: str, count: int, meaning: str = ""):
        grid = Table.grid(padding=(0, 1), expand=True)
        grid.add_column(width=29, no_wrap=True)  # "Interrupted, end not recorded"
        grid.add_column(width=5, justify="right")
        grid.add_column(ratio=1)
        grid.add_row(name, str(count), meaning)
        return Option(grid, id=key)

    return [
        *(line(f"planned:{s}", state_name(s).capitalize(), states.get(s, 0), STATE_MEANINGS[s]) for s in STATES),
        Option("End not recorded: graded, but the records hold no end", disabled=True),
        *(line(f"end:{g}", f"{g.capitalize()}, end not recorded", missing.get(g, 0)) for g in GRADES),
        Option("Records that contradict each other", disabled=True),
        *(line(f"contradiction:{k}", state_name(k).capitalize(), kinds.get(k, 0), meaning)
          for k, meaning in CONTRADICTION_MEANINGS.items()),
        Option("Started outside agr", disabled=True),
        *(line(f"outside:{s}", f"{state_name(s).capitalize()}, outside agr", outside.get(s, 0))
          for s in ("working", "waiting")),
    ]


def _detail_text(row: dict) -> str:
    cap = "yes" if row.get("cap_met") is True else ("no" if row.get("cap_met") is False else "—")
    review = " · needs_review" if row.get("needs_review") else ""
    affinity = " · host_affinity" if row.get("host_affinity_applied") else ""
    risk = row.get("risk_class") or "—"
    route_lbl = _row_route_label(row)
    outcome_raw = _row_outcome_label(row)
    outcome = "pending" if outcome_raw == "—" else outcome_raw
    cause = row.get("cause")
    outcome_text = f"{outcome} ({cause})" if cause else outcome
    if row.get("outcome_source") == "linked_raw":
        outcome_text += " [linked --native]"
    if row.get("outcome_source") == "mismatched_receipt":
        outcome_text += f" [receipt of the planned model; the launch ran {row.get('actual_model')}]"
    if "cancelled_and_graded" in (row.get("contradictions") or ()):
        outcome_text += " [contradicts cancelled route]"
    exec_id = row.get("execution_id") or "—"
    tokens = f"{row['tokens']:,}" if isinstance(row.get("tokens"), int) else "—"
    cost = f"${row['cost_usd']:.4f}" if type(row.get("cost_usd")) in (int, float) else "—"
    session_cost = f"${row['session_cost_usd']:.4f}" if type(row.get("session_cost_usd")) in (int, float) else "—"
    needed_credit = f"${row['needed_credit_usd']:.4f} credit" if type(row.get("needed_credit_usd")) in (int, float) else "—"
    budget = row.get("credit_budget") or {}
    available_credit = (f"${budget['available_credit_usd']:.4f} credit"
                        if type(budget.get("available_credit_usd")) in (int, float) else "—")
    dur = f"{row['seconds']:.1f}s" if type(row.get("seconds")) in (int, float) else "—"
    sess_txt = _owner_session_summary(row, compact=True)
    sess_suffix = f" · session: {sess_txt}" if sess_txt else ""
    owner_txt = _owner_pid_summary(row)
    pid_suffix = f" · owner_pid: {owner_txt}" if owner_txt else ""
    worker_txt = _worker_pid_summary(row)
    worker_suffix = f" · worker_pid: {worker_txt}" if worker_txt else ""
    eff_suffix = f" ({row['effort'] if row.get('effort') is not None else '—'})"
    launched = f" · launched as {row['actual_model']} (not as planned)" if row.get("model_mismatch") else ""
    return displayable(
        f"state: {_state_text(row)} · run state: {_run_detail(row)}\n"
        f"{row['route_id']} · route={route_lbl} · {row['execution_mode']} "
        f"({row['host_agent']} → {row['target_agent']}) · {shown_path(_repository_label(row['repository']))}\n"
        f"target: {row['qualified_model']}{eff_suffix}{launched} · type: {row['task_type']} · "
        f"risk: {risk} · cap_met: {cap}{review}{affinity}\n"
        f"invocation: {_invocation_summary(row.get('invocation'), mode=row.get('execution_mode'), loaded='invocation' in row)}\n"
        f"selection: session_cost_usd={session_cost} · needed_credit_usd={needed_credit} · available_credit_usd={available_credit}\n"
        f"outcome: {outcome_text} · exec_id: {exec_id} · tokens: {tokens} · duration: {dur} · observed cost: {cost}\n"
        f"label: {row['label']}\n"
        f"routed: {row['created_at']} · observed: {row.get('observed_at') or '—'}{sess_suffix}{pid_suffix}{worker_suffix}"
    )


def _command_text(argv: list) -> str:
    """A command template as one line; `<PLACEHOLDER>` parts stay unquoted."""
    return " ".join(
        part if part.startswith("<") and part.endswith(">") else shlex.quote(part) for part in map(str, argv)
    )


def _modal_detail(row: dict) -> str:
    route_lbl = _row_route_label(row)
    outcome_raw = _row_outcome_label(row)
    outcome_disp = "pending" if outcome_raw == "—" else outcome_raw
    lines = [
        f"Route ID: {row['route_id']}",
        f"Decision ID: {row.get('decision_id') or '—'}",
        f"Profile: {row.get('profile') or '—'}",
        f"State: {_state_text(row)}",
        f"Route status (agroute): {route_lbl}",
        f"Status: {row['status']}",
        f"Execution mode: {row['execution_mode']}",
        f"Host agent: {row['host_agent']}",
        f"Target agent: {row['target_agent']}",
        f"Qualified model: {row['qualified_model']}",
        f"Bare model: {row['model']}",
        f"Launched model: {row.get('actual_model') or '—'}",
        f"Effort: {row['effort'] if row.get('effort') is not None else '—'}",
        f"Task type: {row['task_type']}",
        f"Risk class: {row.get('risk_class') or '—'}",
        f"Cap met: {row.get('cap_met') if row.get('cap_met') is not None else '—'}",
        f"Needs review: {'yes' if row.get('needs_review') else 'no'}",
        f"Host affinity applied: {'yes' if row.get('host_affinity_applied') else 'no'}",
        f"Repository: {shown_path(row['repository'])} ({row['repository_id']})",
        f"Label: {row['label']}",
        f"Routed at: {row['created_at']}",
        f"Observed at: {row.get('observed_at') or '—'}",
        f"Owner session: {_owner_session_summary(row) or '—'}",
        f"Owner PID: {_owner_pid_summary(row) or '—'}",
        f"Worker PID: {_worker_pid_summary(row) or '—'}",
        f"Run state: {row.get('run_state') or '—'}",
        f"Run evidence: {row.get('run_evidence') or '—'}",
        f"Run source: {row.get('run_source') or '—'}",
        f"Outcome: {outcome_disp}",
        f"Outcome source: {row.get('outcome_source') or '—'}",
        f"Cause: {row.get('cause') or '—'}",
        f"Execution ID: {row.get('execution_id') or '—'}",
        f"Switched from: {row.get('switched_from') or '—'}",
        f"Superseded by: {row.get('superseded_by') or '—'}",
        f"Tokens: {row['tokens'] if row.get('tokens') is not None else '—'}",
        f"Seconds: {row['seconds'] if row.get('seconds') is not None else '—'}",
        f"Observed cost USD: {row['cost_usd'] if row.get('cost_usd') is not None else '—'}",
        f"Closed credit USD: {row.get('credit_usd', '—')}",
        f"Session cost USD: {row.get('session_cost_usd', '—')}",
        f"Needed credit USD: {row.get('needed_credit_usd', '—')}",
        f"Available credit USD: {(row.get('credit_budget') or {}).get('available_credit_usd', '—')}",
        f"Cost per credit: {row.get('cost_per_credit', '—')}",
        f"Monthly subscription cost USD: {row.get('monthly_cost_usd', '—')}",
        f"Weekly subscription cost USD: {row.get('weekly_cost_usd', '—')}",
        f"Invocation: {json.dumps(row['invocation'], sort_keys=True) if row.get('invocation') else '—'}",
    ]
    contradictions = row.get("contradictions") or []
    if contradictions:
        lines.append(f"Contradictions: {', '.join(contradictions)}")
    if row.get("model_mismatch"):
        lines.append(
            f"Warning: the launch reported {row['actual_model']}, not the planned {row['model']}; "
            f"record raw native feedback for the launched model, not the plan's matched receipt"
        )
    if row.get("outcome_source") == "mismatched_receipt":
        lines.append(
            f"Warning: this outcome was recorded with the plan's matched receipt, so it scores the planned "
            f"{row['model']}, which did not run; it is not an outcome of {row['actual_model']}. To correct it, "
            f"record the raw native feedback below and link it with the close command"
        )
    if "cancelled_and_graded" in contradictions:
        exec_hint = row.get("execution_id") or "observation"
        done_cmd = format_close_command(
            row["route_id"],
            status="done",
            state_root=row.get("state_root"),
            repository=row.get("repository"),
        )
        switched_cmd = format_close_command(
            row["route_id"],
            status="switched",
            superseded_by="<ROUTE_ID>",
            state_root=row.get("state_root"),
            repository=row.get("repository"),
        )
        lines.append(
            f"Warning: this route is cancelled, yet its decision has a '{outcome_disp}' observation "
            f"({exec_hint}). To correct it: if this route actually ran, run `{done_cmd}`; if another "
            f"route replaced it on the same decision, run `{switched_cmd}`"
        )
    feedback = row.get("feedback") or {}
    for label, key in (("Feedback", "command_template"), ("Feedback close", "close_command_template")):
        if feedback.get(key):
            lines.append(f"{label} ({feedback.get('mode')}): {_command_text(feedback[key])}")
    if row.get("meta"):
        lines.append("Meta: " + ", ".join(f"{k}={v}" for k, v in sorted(row["meta"].items())))
    forecasts = row.get("forecasts") or []
    if forecasts:
        lines.append("\nForecast panel (top 8):")
        for item in forecasts[:8]:
            model = item.get("model") or item.get("family") or "?"
            eff = "—" if ("effort" in item and item["effort"] is None) else (item.get("effort") or "?")
            clean = item.get("clean")
            loud = item.get("loud")
            silent = item.get("silent")
            if not _is_num(clean) and isinstance(item.get("P_clean"), dict):
                clean = item["P_clean"].get("mean")
                loud = (item.get("P_loud") or {}).get("mean") if isinstance(item.get("P_loud"), dict) else None
                silent = (item.get("P_silent") or {}).get("mean") if isinstance(item.get("P_silent"), dict) else None
            if _is_num(clean):
                extras = []
                if _is_num(item.get("J")):
                    extras.append(f"J=${float(item['J']):.2f}")
                if _is_num(item.get("needed_credit_usd")):
                    extras.append(f"credit=${float(item['needed_credit_usd']):.2f}")
                suffix = f" ({', '.join(extras)})" if extras else ""
                lines.append(
                    f"  {model} ({eff}): clean={float(clean):.3f} loud={float(loud or 0):.3f} silent={float(silent or 0):.3f}{suffix}"
                )
            else:
                lines.append(f"  {json.dumps(item, sort_keys=True)}")
    if row.get("note"):
        lines.append(f"\nObservation note:\n{row['note']}")
    if row.get("task_text"):
        lines.append(f"\nTask prompt excerpt:\n{row['task_text']}")
    if row.get("decision_id"):
        lines.append("\nDecision trace & full context/inputs: press d (then c) from the routes view.")
    return displayable("\n".join(lines))


def _is_num(value: object) -> bool:
    return type(value) in (int, float)


def _fmt_credit(amount: float, *, compact: bool = False) -> str:
    value = float(amount)
    if not compact:
        return f"${value:.2f}"
    if abs(value) < 0.005:
        return "$0"
    if value >= 1000.0:
        return f"${value:,.0f}"
    if value >= 100.0:
        return f"${value:.0f}"
    if abs(value - round(value)) < 0.005:
        return f"${round(value):.0f}"
    return f"${value:.2f}"


def _fmt_pct_val(value: float) -> str:
    if abs(value - round(value)) < 0.05:
        return f"{round(value):.0f}%"
    return f"{value:.1f}%"


def _reset_countdown(reset_at: str | None, now: datetime) -> str:
    reset_dt = _moment(reset_at)
    if reset_dt is None:
        return "—"
    seconds = int((reset_dt - now).total_seconds())
    if seconds <= 0:
        return "now"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600:02d}h"


def _uses_top_level_fallback(name: str, pool_name: str) -> bool:
    try:
        return get_adapter(name).uses_top_level_fallback_for_pool(pool_name)
    except AgRouteError:
        return False


def _pool_window_state(name: str, info: dict, pool_name: str, win_key: str) -> dict:
    if pool_name == "shared":
        return info.get(win_key) or {}
    tiers = info.get("tiers") or {}
    if win_key == "session_5h":
        win = tiers.get(f"{pool_name}-5h")
        if isinstance(win, dict):
            return win
        if _uses_top_level_fallback(name, pool_name):
            return info.get("session_5h") or {}
        return {}
    for candidate in (f"{pool_name}-weekly", pool_name):
        win = tiers.get(candidate)
        if isinstance(win, dict):
            return win
    if _uses_top_level_fallback(name, pool_name):
        return info.get("weekly_7d") or {}
    return {}


def _ordered_pool_entries(name: str, cal: dict | None) -> list[tuple[str, dict | None]]:
    if not isinstance(cal, dict) or not cal:
        return [("shared", None)]
    try:
        preferred = get_adapter(name).default_pool_order()
    except AgRouteError:
        preferred = ["shared"]
    ordered_keys: list[str] = []
    for key in preferred:
        if key in cal and isinstance(cal[key], dict):
            ordered_keys.append(key)
    for key, val in cal.items():
        if key not in ordered_keys and isinstance(val, dict):
            ordered_keys.append(key)
    if not ordered_keys:
        return [("shared", None)]
    return [(key, cal[key]) for key in ordered_keys]


def _calibration_for_view(info: dict, *, is_host: bool) -> dict | None:
    cal = (
        info.get("host_credit_calibration")
        if is_host and isinstance(info.get("host_credit_calibration"), dict) and info["host_credit_calibration"]
        else info.get("credit_calibration")
    )
    if not isinstance(cal, dict) or not cal:
        return None
    limits = info.get("quota_limits") or {}
    max_session = float(limits.get("max_session_used_pct", 90.0))
    max_weekly = float(limits.get("max_weekly_used_pct", 95.0))
    max_tier = float(limits.get("max_tier_used_pct", 95.0))
    host_rsv_pct = float(limits.get("host_reserve_pct", 0.0))
    has_limits_usd = ("min_remaining_credit_usd" in limits) or ("host_reserve_credit_usd" in limits)
    min_rem_usd = float(limits.get("min_remaining_credit_usd", 0.0))
    host_rsv_usd = float(limits.get("host_reserve_credit_usd", 0.0)) if is_host else 0.0

    adjusted: dict[str, dict] = {}
    for pool_name, pool_meta in cal.items():
        if not isinstance(pool_meta, dict):
            continue
        p_copy = dict(pool_meta)
        rem_vals: list[float] = []
        for win_key in ("session_5h", "weekly_7d"):
            w_meta = pool_meta.get(win_key)
            if not isinstance(w_meta, dict):
                continue
            w_copy = dict(w_meta)
            eff_pool = str(w_meta.get("pool_group") or pool_name)
            target_base_lim = max_session if win_key == "session_5h" else max_weekly
            if is_host:
                host_base_lim = max(0.0, target_base_lim - host_rsv_pct)
                eff_lim = host_base_lim if eff_pool == "shared" else min(max_tier, host_base_lim)
            else:
                eff_lim = target_base_lim if eff_pool == "shared" else min(max_tier, target_base_lim)
            pct_rsv_nom = max(0.0, 100.0 - eff_lim)

            if has_limits_usd:
                usd_rsv_nom = min_rem_usd + host_rsv_usd
            elif _is_num(w_meta.get("reserve_credit_usd")):
                usd_rsv_nom = float(w_meta["reserve_credit_usd"])
            else:
                usd_rsv_nom = 0.0

            ceiling = w_meta.get("calibrated_credit_usd")
            used_pct = w_meta.get("used_pct")
            reserved_usd = float(w_meta.get("reserved_credit_usd") or 0.0)
            if _is_num(ceiling):
                held_back = max(float(ceiling) * pct_rsv_nom / 100.0, usd_rsv_nom)
                w_copy["reserve_credit_usd"] = round(held_back, 6)
                if _is_num(used_pct):
                    rem = max(0.0, (100.0 - float(used_pct)) / 100.0 * float(ceiling) - held_back - reserved_usd)
                    w_copy["remaining_credit_usd"] = round(rem, 6)
                    rem_vals.append(w_copy["remaining_credit_usd"])
            p_copy[win_key] = w_copy
        if rem_vals:
            p_copy["available_credit_usd"] = min(rem_vals)
        adjusted[pool_name] = p_copy
    return adjusted


_QUOTA_STATUS_STYLES = {
    "OK": "bold green",
    "BLOCKED": "bold red",
    "LOGIN": "bold dark_orange",
    "FREE": "bold dark_orange",
    "OFF": "dim",
    "EXCLUDED": "dim",
}

_ROLE_FILTER_CYCLE: tuple[str, ...] = ("all", "target", "host", "agy", "claude", "codex")


def role_filter_cycle() -> tuple[str, ...]:
    """Cycle through backends with subscription quota windows."""
    return ("all", "target", "host", *sorted(set(registered_agents()) - {"openhands"}))


def _auth_login_required(info: dict) -> bool:
    return (info.get("auth") or {}).get("status") in ("expired", "logged_out")


def _on_free_plan(info: dict) -> bool:
    return info.get("detected_plan") == FREE_PLAN


def _roles_for_agent(agent: str, role_filter: str) -> tuple[str, ...]:
    if role_filter == "all":
        return ("target", "host")
    if role_filter == "target":
        return ("target",)
    if role_filter == "host":
        return ("host",)
    return ("host",) if agent == role_filter else ("target",)


def _automatic_check_wait(agents_info: dict) -> str:
    """The next automatic usage check that a failure makes wait, with the key that starts it now; "" when none waits."""
    due = [(info["automatic_check_due"], name) for name, info in agents_info.items() if info.get("automatic_check_due")]
    if not due:
        return ""
    when, name = min(due)
    return f"next automatic check: {name} {parse_timestamp(when).strftime('%H:%M UTC')} (P: now)"


def _agent_status_summary(agents_info: dict) -> str:
    parts = []
    for name in inventory_agents(registered_agents(), agents_info):
        info = agents_info.get(name) or {}
        if not info.get("enabled", True):
            st = "OFF"
        elif _auth_login_required(info):
            st = "LOGIN"
        elif _on_free_plan(info):
            st = "FREE"
        elif info.get("eligible_as_target", True):
            st = "OK"
        else:
            st = "BLOCKED"
        parts.append(f"{name} {st}")
    return " · ".join(parts)


def _compute_window_quota_metrics(
    pool_name: str,
    w_key: str,
    w_state: dict,
    w_cal: dict | None,
    limits: dict,
    *,
    is_host: bool,
) -> dict[str, Any]:
    max_session = float(limits.get("max_session_used_pct", 90.0))
    max_weekly = float(limits.get("max_weekly_used_pct", 95.0))
    max_tier = float(limits.get("max_tier_used_pct", 95.0))
    cfg_host_rsv_pct = float(limits.get("host_reserve_pct", 0.0))

    target_base_lim = max_session if w_key == "session_5h" else max_weekly
    target_eff_lim = target_base_lim if pool_name == "shared" else min(max_tier, target_base_lim)
    base_pct_rsv = max(0.0, 100.0 - target_eff_lim)

    if is_host:
        host_base_lim = max(0.0, target_base_lim - cfg_host_rsv_pct)
        eff_lim = host_base_lim if pool_name == "shared" else min(max_tier, host_base_lim)
        pct_rsv_nom = max(0.0, 100.0 - eff_lim)
        host_pct_add = max(0.0, pct_rsv_nom - base_pct_rsv)
    else:
        eff_lim = target_eff_lim
        pct_rsv_nom = base_pct_rsv
        host_pct_add = 0.0

    u_pct = (
        w_cal.get("used_pct")
        if isinstance(w_cal, dict) and _is_num(w_cal.get("used_pct"))
        else w_state.get("used_pct")
    )
    ceiling = w_cal.get("calibrated_credit_usd") if isinstance(w_cal, dict) else None
    live_rsv = float(w_cal.get("reserved_credit_usd") or 0.0) if isinstance(w_cal, dict) else 0.0

    has_limits_usd = ("min_remaining_credit_usd" in limits) or ("host_reserve_credit_usd" in limits)
    if has_limits_usd:
        min_rem = float(limits.get("min_remaining_credit_usd", 0.0))
        host_add = float(limits.get("host_reserve_credit_usd", 0.0)) if is_host else 0.0
        usd_rsv_nom = min_rem + host_add
        has_nom_usd = _is_num(ceiling) or usd_rsv_nom > 0.0
    elif isinstance(w_cal, dict) and _is_num(w_cal.get("reserve_credit_usd")):
        min_rem = float(w_cal["reserve_credit_usd"])
        host_add = 0.0
        usd_rsv_nom = min_rem
        has_nom_usd = True
    else:
        min_rem = 0.0
        host_add = 0.0
        usd_rsv_nom = 0.0
        has_nom_usd = False

    # $RSV(nom) shows only the configured dollar reserve; active in-flight reservations from
    # `agr plan` are shown separately in $LIVE.
    if has_nom_usd and (_is_num(ceiling) or usd_rsv_nom > 0.0):
        c_rsv_nom_str = _fmt_credit(usd_rsv_nom, compact=True)
    else:
        c_rsv_nom_str = "—"
    c_live_str = _fmt_credit(live_rsv, compact=True) if live_rsv > 0.0 else "—"

    if _is_num(ceiling) and float(ceiling) > 0.0:
        ceil_f = float(ceiling)
        usd_rsv_eff: float | None = (
            max(pct_rsv_nom / 100.0 * ceil_f, usd_rsv_nom if has_nom_usd else 0.0) + live_rsv
        )
        # Keep %RSV(eff) == $RSV(eff) / $CAP so %LEFT agrees with $LEFT.
        pct_rsv_eff = min(100.0, usd_rsv_eff / ceil_f * 100.0)
        c_rsv_eff_str = _fmt_credit(usd_rsv_eff, compact=True)
    else:
        usd_rsv_eff = None
        pct_rsv_eff = pct_rsv_nom
        c_rsv_eff_str = "—"

    p_used_str = _fmt_pct_val(float(u_pct)) if _is_num(u_pct) else "—"
    p_rsv_nom_str = _fmt_pct_val(pct_rsv_nom)
    p_rsv_eff_str = _fmt_pct_val(pct_rsv_eff)
    p_left_str = _fmt_pct_val(max(0.0, 100.0 - float(u_pct) - pct_rsv_eff)) if _is_num(u_pct) else "—"

    c_cap_str = _fmt_credit(float(ceiling), compact=True) if _is_num(ceiling) else "—"
    if _is_num(ceiling) and _is_num(u_pct) and usd_rsv_eff is not None:
        used_usd = max(0.0, float(u_pct) / 100.0 * float(ceiling))
        left_usd = max(0.0, float(ceiling) - used_usd - usd_rsv_eff)
        c_used_str = _fmt_credit(used_usd, compact=True)
        c_left_str = _fmt_credit(left_usd, compact=True)
    elif _is_num(ceiling) and _is_num(u_pct):
        c_used_str = "$0"
        c_left_str = "$0"
    else:
        c_used_str = "—"
        c_left_str = "—"

    return {
        "w_state": w_state,
        "u_pct": u_pct,
        "eff_lim": eff_lim,
        "base_pct_rsv": base_pct_rsv,
        "host_pct_add": host_pct_add,
        "pct_rsv_nom_val": pct_rsv_nom,
        "pct_rsv_eff_val": pct_rsv_eff,
        "has_limits_usd": has_limits_usd,
        "has_nom_usd": has_nom_usd,
        "min_rem_usd": min_rem,
        "host_add_usd": host_add,
        "usd_rsv_nom_val": usd_rsv_nom,
        "live_rsv_val": live_rsv,
        "usd_rsv_eff_val": usd_rsv_eff,
        "pct_used": p_used_str,
        "pct_rsv_nom": p_rsv_nom_str,
        "pct_rsv_eff": p_rsv_eff_str,
        "pct_left": p_left_str,
        "credit_cap": c_cap_str,
        "credit_used": c_used_str,
        "credit_rsv_nom": c_rsv_nom_str,
        "credit_live": c_live_str,
        "credit_rsv_eff": c_rsv_eff_str,
        "credit_left": c_left_str,
    }


def _build_quota_rows(snapshot: dict, *, role_filter: str = "all", now: datetime) -> list[dict]:
    rows_out: list[dict] = []
    agents = snapshot.get("agents") or {}

    for name in registered_agents():
        info = agents.get(name) or {}
        if name == "openhands":
            continue  # Metered dollars have a rolling credits graph and no subscription windows.
        limits = info.get("quota_limits") or {}
        excluded_groups = set(limits.get("exclude_quota_groups") or ())

        cal_by_role = {
            "target": _calibration_for_view(info, is_host=False),
            "host": _calibration_for_view(info, is_host=True),
        }
        pool_entries = _ordered_pool_entries(name, cal_by_role["target"])
        multi_named = len(pool_entries) > 1 or (pool_entries and pool_entries[0][0] != "shared")
        roles = _roles_for_agent(name, role_filter)

        models_map = info.get("models") or {}
        has_native_flags = any(
            "native_eligible" in m for m in models_map.values() if isinstance(m, dict)
        )

        for pool_name, base_pool_meta in pool_entries:
            pool_label = f"{name}/{pool_name}" if multi_named else name
            raw_plan = (
                (FREE_PLAN if _on_free_plan(info) else None)
                or info.get("effective_plan")
                or (base_pool_meta.get("plan") if isinstance(base_pool_meta, dict) else None)
                or info.get("detected_plan")
                or info.get("plan")
            )
            plan_label = str(raw_plan) if raw_plan and str(raw_plan) not in ("auto", "none") else "—"

            win_specs: list[tuple[str, str]] = []
            if isinstance(base_pool_meta, dict):
                for w_short, w_key in (("5h", "session_5h"), ("7d", "weekly_7d")):
                    w_cal = base_pool_meta.get(w_key)
                    if not isinstance(w_cal, dict):
                        continue
                    if pool_name != "shared" and w_cal.get("pool_group") == "shared":
                        continue
                    win_specs.append((w_short, w_key))
            if not win_specs:
                win_specs = [("5h", "session_5h"), ("7d", "weekly_7d")]

            status_by_role: dict[str, str] = {}
            metrics_by_role_win: dict[tuple[str, str], dict[str, Any]] = {}
            pool_meta_by_role: dict[str, dict | None] = {}

            for role in roles:
                is_host = role == "host"
                cal_role = cal_by_role[role]
                pool_meta = cal_role.get(pool_name) if isinstance(cal_role, dict) else None
                pool_meta_by_role[role] = pool_meta

                for w_short, w_key in win_specs:
                    w_state = _pool_window_state(name, info, pool_name, w_key)
                    w_cal = pool_meta.get(w_key) if isinstance(pool_meta, dict) else None
                    metrics_by_role_win[(role, w_short)] = _compute_window_quota_metrics(
                        pool_name,
                        w_key,
                        w_state,
                        w_cal,
                        limits,
                        is_host=is_host,
                    )

                if not info.get("enabled", True):
                    status_by_role[role] = "OFF"
                elif pool_name in excluded_groups:
                    status_by_role[role] = "EXCLUDED"
                elif _auth_login_required(info):
                    status_by_role[role] = "LOGIN"
                elif _on_free_plan(info):
                    status_by_role[role] = "FREE"
                else:
                    pool_blocked = bool(
                        info.get("rate_limited")
                        or info.get("cooldown_until")
                    )
                    if isinstance(pool_meta, dict) and _is_num(pool_meta.get("available_credit_usd")):
                        if float(pool_meta["available_credit_usd"]) <= 0.0:
                            pool_blocked = True
                    for ws, _wk in win_specs:
                        m_win = metrics_by_role_win[(role, ws)]
                        if m_win["w_state"].get("status") == "rejected":
                            pool_blocked = True
                        elif _is_num(m_win["u_pct"]) and float(m_win["u_pct"]) >= m_win["eff_lim"]:
                            pool_blocked = True
                    pool_models = [
                        m
                        for m in models_map.values()
                        if isinstance(m, dict) and m.get("quota_group") == pool_name
                    ]
                    if pool_models:
                        if is_host and has_native_flags:
                            if not any(m.get("native_eligible", False) for m in pool_models):
                                pool_blocked = True
                        elif not any(m.get("eligible", True) for m in pool_models):
                            pool_blocked = True
                    elif len(pool_entries) == 1:
                        agent_elig_key = "eligible_as_host_native" if is_host else "eligible_as_target"
                        if not info.get(agent_elig_key, True):
                            pool_blocked = True
                    status_by_role[role] = "BLOCKED" if pool_blocked else "OK"

            reset_by_win = {
                w_short: _reset_countdown(_pool_window_state(name, info, pool_name, w_key).get("reset_at"), now)
                for w_short, w_key in win_specs
            }
            # Order rows left-to-right across leading columns: POOL -> ROLE -> WIN
            # (target 5h/7d rows precede host 5h/7d rows within each pool).
            for role in roles:
                for w_short, _w_key in win_specs:
                    m_win = metrics_by_role_win[(role, w_short)]
                    rows_out.append(
                        {
                            "key": f"{name}:{pool_name}:{w_short}:{role}",
                            "agent": name,
                            "pool_name": pool_name,
                            "pool_label": pool_label,
                            "plan_label": plan_label,
                            "role": role,
                            "status_label": status_by_role[role],
                            "win_short": w_short,
                            "win_label": w_short,
                            "pct_used": m_win["pct_used"],
                            "pct_rsv_nom": m_win["pct_rsv_nom"],
                            "pct_rsv_eff": m_win["pct_rsv_eff"],
                            "pct_left": m_win["pct_left"],
                            "credit_cap": m_win["credit_cap"],
                            "credit_used": m_win["credit_used"],
                            "credit_rsv_nom": m_win["credit_rsv_nom"],
                            "credit_live": m_win["credit_live"],
                            "credit_rsv_eff": m_win["credit_rsv_eff"],
                            "credit_left": m_win["credit_left"],
                            "resets": reset_by_win[w_short],
                            "metrics": m_win,
                            "pool_meta": pool_meta_by_role[role],
                            "info": info,
                        }
                    )

    return rows_out


def _quota_detail_text(qrow: dict) -> str:
    agent = qrow["agent"]
    pool_name = qrow["pool_name"]
    role = qrow["role"]
    info = qrow.get("info") or {}
    pool_meta = qrow.get("pool_meta") if isinstance(qrow.get("pool_meta"), dict) else {}
    m_win = qrow.get("metrics") or {}

    monthly = info.get("monthly_cost_usd")
    monthly_str = f"${float(monthly):.2f}/mo" if _is_num(monthly) else "—"

    models_map = info.get("models") or {}
    has_native_flags = any(
        "native_eligible" in m for m in models_map.values() if isinstance(m, dict)
    )
    pool_models = [
        (mid, m)
        for mid, m in models_map.items()
        if isinstance(m, dict) and m.get("quota_group", "shared") == pool_name
    ]
    if not pool_models and models_map:
        pool_models = [(mid, m) for mid, m in models_map.items() if isinstance(m, dict)]

    cpc = pool_meta.get("cost_per_credit")
    if not _is_num(cpc):
        cpc = next((m.get("cost_per_credit") for _, m in pool_models if _is_num(m.get("cost_per_credit"))), None)
    cpc_str = f"{float(cpc):.4f}" if _is_num(cpc) else "—"

    t_elig = info.get("eligible_as_target", True)
    t_reason = info.get("target_exclusion_reason") or "eligible"
    h_elig = info.get("eligible_as_host_native", True)
    h_reason = info.get("host_native_exclusion_reason") or "eligible"

    if role == "host":
        pct_nom_detail = (
            f"{qrow['pct_rsv_nom']} "
            f"({_fmt_pct_val(float(m_win.get('base_pct_rsv', 0.0)))}+"
            f"{_fmt_pct_val(float(m_win.get('host_pct_add', 0.0)))} host)"
        )
        if m_win.get("has_nom_usd"):
            if m_win.get("has_limits_usd"):
                usd_nom_detail = (
                    f"{_fmt_credit(float(m_win['usd_rsv_nom_val']))} "
                    f"({_fmt_credit(float(m_win['min_rem_usd']))}+"
                    f"{_fmt_credit(float(m_win['host_add_usd']))} host)"
                )
            else:
                usd_nom_detail = _fmt_credit(float(m_win["usd_rsv_nom_val"]))
        else:
            usd_nom_detail = "—"
    else:
        pct_nom_detail = qrow["pct_rsv_nom"]
        usd_nom_detail = (
            _fmt_credit(float(m_win["usd_rsv_nom_val"])) if m_win.get("has_nom_usd") else "—"
        )

    live_val = float(m_win.get("live_rsv_val") or 0.0)
    live_detail = f" · live {_fmt_credit(live_val)}" if live_val > 0.0 else ""
    eff_usd_val = m_win.get("usd_rsv_eff_val")
    eff_usd_detail = _fmt_credit(float(eff_usd_val)) if _is_num(eff_usd_val) else "—"
    reserve_line = (
        f"reserves ({qrow['win_short']} {role}): nominal {pct_nom_detail} / {usd_nom_detail}"
        f"{live_detail} -> effective {qrow['pct_rsv_eff']} / {eff_usd_detail}"
    )

    s5_state = _pool_window_state(agent, info, pool_name, "session_5h")
    s5_cal = pool_meta.get("session_5h") if isinstance(pool_meta, dict) else None
    s5_pct = (
        s5_cal.get("used_pct")
        if isinstance(s5_cal, dict) and _is_num(s5_cal.get("used_pct"))
        else s5_state.get("used_pct")
    )
    s5_pct_str = _fmt_pct_val(float(s5_pct)) if _is_num(s5_pct) else "—"
    s5_cred = _window_credit_detail(s5_cal, s5_pct)

    w7_state = _pool_window_state(agent, info, pool_name, "weekly_7d")
    w7_cal = pool_meta.get("weekly_7d") if isinstance(pool_meta, dict) else None
    w7_pct = (
        w7_cal.get("used_pct")
        if isinstance(w7_cal, dict) and _is_num(w7_cal.get("used_pct"))
        else w7_state.get("used_pct")
    )
    w7_pct_str = _fmt_pct_val(float(w7_pct)) if _is_num(w7_pct) else "—"
    w7_cred = _window_credit_detail(w7_cal, w7_pct)

    if role == "host" and has_native_flags:
        elig_count = sum(1 for _, m in pool_models if m.get("native_eligible", False))
    else:
        elig_count = sum(1 for _, m in pool_models if m.get("eligible", True))
    s5_reset = (
        f"{s5_state.get('reset_at') or '—'}"
        + (f" ({qrow['resets']})" if qrow["win_short"] == "5h" and qrow["resets"] != "—" else "")
    )
    w7_reset = (
        f"{w7_state.get('reset_at') or '—'}"
        + (f" ({qrow['resets']})" if qrow["win_short"] == "7d" and qrow["resets"] != "—" else "")
    )
    return (
        f"{qrow['pool_label']} [{pool_name} · {role}] · plan: {qrow['plan_label']} · subscription: {monthly_str} · "
        f"cost_per_credit: {cpc_str} · status: {qrow['status_label']}\n"
        f"target_eligible: {t_elig} ({t_reason}) · host_native_eligible: {h_elig} ({h_reason})\n"
        f"{reserve_line}\n"
        f"5h session: {s5_pct_str}{s5_cred} · reset: {s5_reset}\n"
        f"7d weekly:  {w7_pct_str}{w7_cred} · reset: {w7_reset}\n"
        f"models ({pool_name}): {elig_count}/{len(pool_models)} eligible · "
        f"left ({qrow['win_short']}): {qrow['pct_left']} / {qrow['credit_left']} · (Enter for full breakdown)"
    )


def _primary_credit_pool(name: str, info: dict) -> dict | None:
    cal = info.get("credit_calibration")
    if not isinstance(cal, dict) or not cal:
        return None
    if isinstance(cal.get("shared"), dict):
        return cal["shared"]
    try:
        adapter = get_adapter(name)
    except AgRouteError:
        adapter = None
    if adapter is not None:
        for pool_name in adapter.default_pool_order():
            if (
                pool_name != "shared"
                and adapter.uses_top_level_fallback_for_pool(pool_name)
                and isinstance(cal.get(pool_name), dict)
            ):
                return cal[pool_name]
    if len(cal) == 1:
        sole = next(iter(cal.values()))
        return sole if isinstance(sole, dict) else None
    return None


def _window_credit_detail(win_cal: dict | None, used_pct: object) -> str:
    if not isinstance(win_cal, dict):
        return ""
    ceiling = win_cal.get("calibrated_credit_usd")
    rem = win_cal.get("remaining_credit_usd")
    reserve = win_cal.get("reserve_credit_usd")
    if not _is_num(ceiling):
        if _is_num(rem):
            return f" (~{_fmt_credit(rem)} left)"
        return ""
    if _is_num(used_pct):
        used_credit = max(0.0, float(used_pct) / 100.0 * float(ceiling))
        parts = [f"~{_fmt_credit(used_credit)}/{_fmt_credit(ceiling)} credit"]
        if _is_num(rem):
            parts.append(f"~{_fmt_credit(rem)} left")
        if _is_num(reserve) and float(reserve) > 0.0:
            parts.append(f"{_fmt_credit(reserve)} reserve")
        return f" ({', '.join(parts)})"
    parts = [f"est. ceiling ~{_fmt_credit(ceiling)} credit"]
    if _is_num(reserve) and float(reserve) > 0.0:
        parts.append(f"{_fmt_credit(reserve)} reserve")
    return f" ({', '.join(parts)})"


def _badge_credit_suffix(name: str, info: dict) -> str:
    primary = _primary_credit_pool(name, info)
    if not isinstance(primary, dict):
        return ""
    s5_rem = (primary.get("session_5h") or {}).get("remaining_credit_usd")
    w7_rem = (primary.get("weekly_7d") or {}).get("remaining_credit_usd")
    if _is_num(s5_rem) and _is_num(w7_rem):
        return f" (~{_fmt_credit(s5_rem, compact=True)}/{_fmt_credit(w7_rem, compact=True)})"
    if _is_num(s5_rem):
        return f" (~{_fmt_credit(s5_rem, compact=True)}/—)"
    if _is_num(w7_rem):
        return f" (—/~{_fmt_credit(w7_rem, compact=True)})"
    avail = primary.get("available_credit_usd")
    if _is_num(avail):
        return f" (~{_fmt_credit(avail, compact=True)})"
    return ""


def _agent_quota_badge(name: str, info: dict) -> str:
    if not info.get("enabled", True):
        return f"{name} off"
    if info.get("meter"):
        return f"{name} ${info['meter']['available_usd']:.2f}"
    if _auth_login_required(info):
        return f"{name} login"
    if _on_free_plan(info):
        return f"{name} free"
    if not info.get("eligible_as_target", True):
        return f"{name} lim"
    s5 = (info.get("session_5h") or {}).get("used_pct")
    w7 = (info.get("weekly_7d") or {}).get("used_pct")
    credit_suffix = _badge_credit_suffix(name, info)
    if _is_num(s5) or _is_num(w7):
        s_txt = f"{s5:.0f}%" if _is_num(s5) else "—"
        w_txt = f"{w7:.0f}%" if _is_num(w7) else "—"
        return f"{name} {s_txt}/{w_txt}{credit_suffix}"
    return f"{name} ok{credit_suffix}"


def _usage_modal_body(snapshot: dict) -> str:
    lines = [f"Evaluated at: {snapshot.get('captured_at', '—')}", ""]
    agents = snapshot.get("agents") or {}
    for name in registered_agents():
        info = agents.get(name) or {}
        if name == "openhands":
            if counter := info.get("meter"):
                lines.append(f"[{name}] ${counter['spent_usd']:.6g} spent, "
                             f"${counter['reserved_usd']:.6g} reserved, ${counter['available_usd']:.6g} available")
            continue
        s5 = info.get("session_5h") or {}
        w7 = info.get("weekly_7d") or {}
        primary = _primary_credit_pool(name, info)
        s5_cal = primary.get("session_5h") if isinstance(primary, dict) else None
        w7_cal = primary.get("weekly_7d") if isinstance(primary, dict) else None
        lines.append(f"[{name}]")
        lines.append(f"  Enabled: {info.get('enabled', True)}")
        if info.get("monthly_cost_usd") is not None:
            weekly_cost = info.get("weekly_cost_usd")
            lines.append(
                f"  Subscription cost: monthly_cost_usd=${info['monthly_cost_usd']:.2f}, "
                f"weekly_cost_usd=${weekly_cost:.2f}"
                if _is_num(weekly_cost)
                else f"  Subscription cost: monthly_cost_usd=${info['monthly_cost_usd']:.2f}"
            )
        lines.append(
            f"  Eligible as target: {info.get('eligible_as_target', True)}"
            + (f" ({info['target_exclusion_reason']})" if info.get("target_exclusion_reason") else "")
        )
        lines.append(
            f"  Eligible as host native: {info.get('eligible_as_host_native', True)}"
            + (f" ({info['host_native_exclusion_reason']})" if info.get("host_native_exclusion_reason") else "")
        )
        auth_info = info.get("auth") or {}
        if auth_info.get("status"):
            lines.append(f"  Auth: {auth_info['status']} ({auth_info.get('error') or '—'})")
        s5_credit = _window_credit_detail(s5_cal, s5.get("used_pct"))
        w7_credit = _window_credit_detail(w7_cal, w7.get("used_pct"))
        lines.append(
            f"  5h session used: {s5.get('used_pct') if s5.get('used_pct') is not None else '—'}%"
            f"{s5_credit} (reset: {s5.get('reset_at') or '—'})"
        )
        lines.append(
            f"  7d weekly used:  {w7.get('used_pct') if w7.get('used_pct') is not None else '—'}%"
            f"{w7_credit} (reset: {w7.get('reset_at') or '—'})"
        )
        lines.append(
            f"  Rate-limited: {info.get('rate_limited', False)} "
            f"(cooldown: {info.get('cooldown_until') or '—'})"
        )
        cal_pools = info.get("credit_calibration") or {}
        if isinstance(cal_pools, dict) and cal_pools:
            plan_label = info.get("effective_plan") or next(
                (p.get("plan") for p in cal_pools.values() if isinstance(p, dict) and p.get("plan")),
                None,
            )
            lines.append(
                f"  Estimated credit pools (plan: {plan_label}):"
                if plan_label
                else "  Estimated credit pools:"
            )
            for pool_name, p_meta in cal_pools.items():
                if not isinstance(p_meta, dict):
                    continue
                parts = []
                avail = p_meta.get("available_credit_usd")
                if _is_num(avail):
                    parts.append(f"available=~{_fmt_credit(avail)} credit")
                for win_key, label in (("session_5h", "5h"), ("weekly_7d", "7d")):
                    w_meta = p_meta.get(win_key)
                    if not isinstance(w_meta, dict):
                        continue
                    w_pct = w_meta.get("used_pct")
                    pct_str = f"{w_pct:.1f}%" if _is_num(w_pct) else "—%"
                    parts.append(f"{label}={pct_str}{_window_credit_detail(w_meta, w_pct)}")
                if parts:
                    lines.append(f"    {pool_name}: {' | '.join(parts)}")
        tiers = info.get("tiers") or {}
        if tiers:
            tiers = {name: {k: "unknown" if v is None and k in ("observed_at", "measured_at") else v for k, v in win.items()}
                     for name, win in tiers.items()}
            lines.append(f"  Tiers: {json.dumps(tiers, sort_keys=True)}")
        models = info.get("models") or {}
        if models:
            lines.append("  Per-model quota:")
            for mid, mq in models.items():
                ms5 = (mq.get("session_5h") or {}).get("used_pct")
                mw7 = (mq.get("weekly_7d") or {}).get("used_pct")
                budget = mq.get("credit_budget") or {}
                m_cal = mq.get("credit_calibration") or {}
                ms5_rem = budget.get("session_5h_remaining_credit_usd")
                mw7_rem = budget.get("weekly_7d_remaining_credit_usd")
                if not _is_num(ms5_rem) and isinstance(m_cal.get("session_5h"), dict):
                    ms5_rem = m_cal["session_5h"].get("remaining_credit_usd")
                if not _is_num(mw7_rem) and isinstance(m_cal.get("weekly_7d"), dict):
                    mw7_rem = m_cal["weekly_7d"].get("remaining_credit_usd")
                s_str = f"{ms5:.1f}%" if _is_num(ms5) else "—"
                if _is_num(ms5_rem):
                    s_str += f" (~{_fmt_credit(ms5_rem)} left)"
                w_str = f"{mw7:.1f}%" if _is_num(mw7) else "—"
                if _is_num(mw7_rem):
                    w_str += f" (~{_fmt_credit(mw7_rem)} left)"
                if mq.get("eligible", True):
                    elig_str = "eligible"
                elif _auth_login_required(info):
                    elig_str = f"login required ({mq.get('exclusion_reason')})"
                else:
                    elig_str = f"blocked ({mq.get('exclusion_reason')})"
                cost_per_credit = mq.get("cost_per_credit")
                budget_str = (
                    f" available_credit_usd=${budget['available_credit_usd']:.2f} credit"
                    if _is_num(budget.get("available_credit_usd"))
                    else ""
                )
                lines.append(
                    f"    {name}/{mid} [{mq.get('quota_group', 'shared')}]: 5h={s_str} 7d={w_str} "
                    f"cost_per_credit={cost_per_credit if cost_per_credit is not None else '—'}{budget_str} -> {elig_str}"
                )
        lines.append("")
    return "\n".join(lines).rstrip()


DETAIL_REST_SECONDS = 0.15  # how long the cursor rests on a row before its full record is loaded

# The periodic refresh waits this many times as long as the last read took (at most READ_REST_MAX_SECONDS), so
# the read thread is busy for about 1/(1 + factor) of the time, and a slow first read does not leave the
# screen unrefreshed for long.
READ_REST_FACTOR = 4.0
READ_REST_MAX_SECONDS = 5.0


_CREDIT_SIGNS = {"metered": "$", "higher": "▲", "lower": "▼", "same": "=", "other models": "≠",
                 "not measured": "—", "not enough data": "?"}
_CREDIT_WINDOWS = {"rolling": "rolling", "session_5h": "5h", "weekly_7d": "7d", None: "all"}


def _credit_limit(row):
    return f"{row['pool'] or 'all'} {_CREDIT_WINDOWS[row['window']]}"


def _credit_limit_key(row):
    from .quota_history import pool_identity

    return f"{pool_identity(row['agent'], row['pool'])} {_CREDIT_WINDOWS[row['window']]}"


def _credit_change(row):
    if "event" in row:
        return f"! {row['event']}"
    change = row["change_pct"]
    suffix = f" {change:+.1f}%" if change is not None else ""
    return f"{_CREDIT_SIGNS[row['result']]} {row['result']}{suffix}"


def _credit_detail(row, caveats):
    identity = (f"{row['agent']} / {row['login'] or 'default'} · plan {row['plan_used'] or 'unknown'} "
                f"(reported {row['plan_reported'] or 'unknown'}) · {_credit_limit(row)}")
    if "meter" in row:
        return f"{identity}\n{row['reason']}"
    if "event" in row:
        return f"{identity}\n{row['at']} · {_credit_change(row)}. {row['reason']}"
    lines = [identity + f" ({row['window_minutes']:g} minutes)",
             f"{row['start']} – {row['end']} · {_credit_change(row)}. {row['reason']}"]
    if row["full_usd"] is not None:
        lines.append(f"A full limit allowed an estimated ${row['full_usd']:.2f} of local work "
                     f"(${row['low_usd']:.2f}–${row['high_usd']:.2f}).")
    if count := row["baseline_count"]:
        baseline = "The earlier period" if count == 1 else f"The median across {count} earlier periods"
        lines.append(f"{baseline} allowed ${row['baseline_usd']:.2f}.")
    mix = ", ".join(f"{m['model']} / {m['speed'] or 'unknown speed'} / "
                    f"{m['service_tier'] or 'unknown tier'} {m['share_pct']:.1f}%" for m in row["mix"])
    lines.append(f"The model mix by list price was {mix}." if mix else "The model mix is unknown.")
    unknown = row["unpriced_pct"]
    lines.append(f"{unknown:.1f}% of tokens had no price." if unknown is not None else "The unpriced share is unknown.")
    return "\n".join(lines + caveats)


def _credit_table(rows, avail):
    """Size to real cell widths. Omit optional columns as a whole on narrow screens."""
    from rich.cells import cell_len

    peak = max((row.get("full_usd") or 0 for row in rows), default=0)
    cells = []
    for row in rows:
        full = row.get("full_usd")
        points = row.get("used_points")
        period = row["at"][:10] if "event" in row else f"{row['start'][5:10]}–{row['end'][5:10]}"
        cells.append(dict(
            PERIOD=period, AGENT=row["agent"], LOGIN=row["login"] or "default",
            PLAN=row["plan_used"] or row["plan_reported"] or "—", LIMIT=_credit_limit(row),
            USED=f"{points:g}%" if points is not None else "—",
            WORK="█" * max(1, round(10 * full / peak)) if full else "—",
            FULL=f"${full:.2f}" if full is not None else "—",
            RANGE=f"{row['low_usd']:.2f}–{row['high_usd']:.2f}" if full is not None else "—",
            CHANGE=_credit_change(row),
        ))
    widths = {name: max([len(name)] + [cell_len(row[name]) for row in cells])
              for name in ("PERIOD", "AGENT", "LOGIN", "PLAN", "LIMIT", "USED", "WORK", "FULL", "RANGE", "CHANGE")}
    for name in ("LOGIN", "PLAN", "RANGE", "AGENT", "WORK", "LIMIT", "FULL", "USED"):
        if sum(w + 2 for w in widths.values()) <= avail:
            break
        del widths[name]
    return list(widths.items()), [[_compact_cell(row[name]) for name in widths] for row in cells]


def _credit_marks(rows):
    """Only the newest evidence for this login can mark a quota, including withdrawals."""
    from .quota_history import pool_identity
    from .usage import _agent_login_key

    logins = {agent: _agent_login_key(agent) for agent in registered_agents()}
    marks = {}
    changed = set()
    for row in rows:
        agent = row["agent"]
        if row["login"] != logins.get(agent) or agent in changed:
            continue
        if row["pool"] is None:
            changed.add(agent)
            continue
        key = (agent, pool_identity(agent, row["pool"]), _CREDIT_WINDOWS[row["window"]])
        if key not in marks:
            marks[key] = row
    return marks


def build_app(
    snapshot_factory: Callable[[], dict],
    *,
    credit_factory: Callable[[Callable[[int, int], None]], dict] | None = None,
    decision_loader: Callable[[dict], dict | None] | None = None,
    message_loader: Callable[[dict], str] | None = None,
    refresh_interval: float = 1.0,
    probe_factory: Callable[[bool], Any] | None = None,
    limit: int | None = 200,
    initial_repository_filter: str | None = None,
    initial_agent_filter: str | None = None,
    history_factory: Callable[[], dict] | None = None,
    detail_loader: Callable[[dict], dict | None] | None = None,
):
    """Build the standalone TUI app without opening network connections or credentials."""
    if not _load_textual():  # pragma: no cover
        raise RuntimeError(_MISSING)
    if refresh_interval <= 0:
        raise ValueError("refresh_interval must be positive")
    effective_detail_loader = detail_loader or load_route_detail

    class Show(ModalScreen[None]):
        BINDINGS = [Binding("escape,enter,q", "close", "close")]

        def __init__(self, title: str, body: str, *, wide: bool = False) -> None:
            super().__init__()
            self.title_text = title
            self.body_text = body
            self.wide = wide

        def compose(self) -> ComposeResult:
            with Vertical(id="show", classes="wide" if self.wide else ""):
                yield Label(self.title_text, markup=False, id="show-title")
                with VerticalScroll(id="show-scroll"):
                    yield Static(self.body_text, markup=False, id="show-body")
                yield Static("Enter close", markup=False, id="show-keys", classes="status")

        def on_mount(self) -> None:
            if self.wide:
                self.query_one("#show", Vertical).styles.height = "94%"
                self.query_one("#show-scroll", VerticalScroll).styles.height = "1fr"

        def action_close(self) -> None:
            self.dismiss(None)

    class DecisionTrace(ModalScreen[None]):
        CSS = """
        DecisionTrace, DecisionTrace #show, DecisionTrace #show-title,
        DecisionTrace #show-scroll, DecisionTrace #trace-body,
        DecisionTrace #show-keys { background: #ffffff; color: #000000; }
        DecisionTrace #show-scroll {
            overflow-x: auto;
            scrollbar-background: #ffffff;
            scrollbar-background-hover: #ffffff;
            scrollbar-background-active: #ffffff;
            scrollbar-color: #000000;
            scrollbar-color-hover: #000000;
            scrollbar-color-active: #000000;
            scrollbar-corner-color: #ffffff;
        }
        DecisionTrace #trace-body { text-wrap: nowrap; }
        """
        BINDINGS = [Binding("o", "toggle_order", "capability/cost order"),
                    Binding("c", "toggle_context", "context/inputs"),
                    Binding("escape,enter,q", "close", "close")]

        def __init__(self, trace: dict) -> None:
            super().__init__()
            self.trace = trace
            self.order = "capability"
            self.mode = "trace"

        def compose(self) -> ComposeResult:
            with Vertical(id="show", classes="wide"):
                yield Label("Decision trace", markup=False, id="show-title")
                with VerticalScroll(id="show-scroll"):
                    yield Static(id="trace-body")
                yield Static(
                    "o order · c context/inputs · Esc/Enter close",
                    markup=False,
                    id="show-keys",
                    classes="status",
                )

        def on_mount(self) -> None:
            self.query_one("#show", Vertical).styles.height = "94%"
            self.query_one("#show-scroll", VerticalScroll).styles.height = "1fr"
            self._update_trace()

        def _update_trace(self) -> None:
            title = self.query_one("#show-title", Label)
            scroll = self.query_one("#show-scroll", VerticalScroll)
            if self.mode == "inputs":
                title.update("Decision inputs & context")
                viewport = max(60, (scroll.size.width or self.size.width or 100) - 4)
                lines = render_decision_inputs(self.trace, width=viewport)
            else:
                title.update("Decision trace")
                lines = render_decision_trace(self.trace, order=self.order)
            body = self.query_one("#trace-body", Static)
            body.styles.width = max((len(line.plain) for line in lines), default=1)
            body.update(Text("\n").join(lines))

        def on_resize(self, _event: Resize) -> None:
            if self.mode == "inputs":
                self._update_trace()

        def action_toggle_order(self) -> None:
            switched_from_inputs = self.mode == "inputs"
            self.mode = "trace"
            self.order = "cost" if self.order == "capability" else "capability"
            if switched_from_inputs:
                scroll = self.query_one("#show-scroll", VerticalScroll)
                scroll.scroll_to(x=0, y=0, animate=False, force=True, immediate=True)
            self._update_trace()

        def action_toggle_context(self) -> None:
            self.mode = "inputs" if self.mode == "trace" else "trace"
            scroll = self.query_one("#show-scroll", VerticalScroll)
            scroll.scroll_to(x=0, y=0, animate=False, force=True, immediate=True)
            self._update_trace()

        def action_close(self) -> None:
            self.dismiss(None)

    class MessageLog(ModalScreen[None]):
        BINDINGS = [Binding("escape,q", "close", "close"),
                    Binding("r", "refresh", "refresh messages")]

        def __init__(self, row: dict) -> None:
            super().__init__()
            self.row = dict(row)  # identity stays fixed when selection or liveness changes
            self._reading = False

        def compose(self) -> ComposeResult:
            with Vertical(id="show", classes="wide"):
                yield Label(f"Agent messages · {self.row.get('agent_id') or self.row['route_id']}", markup=False, id="show-title")
                with VerticalScroll(id="show-scroll"):
                    yield Static("Loading messages …", markup=False, id="show-body")
                yield Static("r refresh · Esc close", markup=False, id="show-keys", classes="status")

        def on_mount(self) -> None:
            self.query_one("#show", Vertical).styles.height = "94%"
            self.query_one("#show-scroll", VerticalScroll).styles.height = "1fr"
            self.action_refresh()
            self.set_interval(refresh_interval, self.action_refresh)

        def action_refresh(self) -> None:
            if self._reading:
                return
            self._reading = True

            async def work() -> None:
                try:
                    result = await _off_loop(lambda: (message_loader or read_agent_messages)(self.row))
                except (OSError, ValueError, AgRouteError):
                    result = "No transcript available for this worker."
                finally:
                    self._reading = False
                if self.is_mounted:
                    self.query_one("#show-body", Static).update(str(result))

            self.run_worker(work(), group="message-log")

        def action_close(self) -> None:
            self.dismiss(None)

    class FilterPicker(ModalScreen[tuple[bool, str | None]]):
        BINDINGS = [Binding("escape", "cancel", "keep current filter")]

        def __init__(
            self,
            title: str,
            all_label: str,
            choices: list[tuple[str, str]],
            current: str | None,
        ) -> None:
            super().__init__()
            self.title_text = title
            self.all_label = all_label
            self.choices = choices
            self.current = current
            self._visible_choices: list[tuple[str | None, str]] = []

        def compose(self) -> ComposeResult:
            with Vertical(id="filter-picker"):
                yield Label(self.title_text, markup=False, id="filter-title")
                yield Input(
                    placeholder="Type to narrow choices",
                    id="filter-query",
                )
                yield OptionList(id="filter-options")
                yield Static(
                    "Type to narrow · Tab choices · Enter apply · Esc keep current",
                    markup=False,
                    id="filter-keys",
                    classes="status",
                )

        def on_mount(self) -> None:
            self._render_options("")
            self.query_one("#filter-query", Input).focus()

        def _render_options(self, query: str) -> None:
            needle = query.strip().casefold()
            matches = [
                (value, label)
                for value, label in self.choices
                if not needle or needle in label.casefold()
            ]
            self._visible_choices = [(None, self.all_label), *matches]
            options = self.query_one("#filter-options", OptionList)
            options.clear_options()
            options.add_options(
                Option(
                    Text(label, no_wrap=True, overflow="ellipsis"),
                    id=f"filter-choice-{index}",
                )
                for index, (_value, label) in enumerate(self._visible_choices)
            )
            if needle:
                options.highlighted = 1 if matches else None
                return
            options.highlighted = next(
                (
                    index
                    for index, (value, _label) in enumerate(self._visible_choices)
                    if value == self.current
                ),
                0,
            )

        def _accept(self, index: int | None) -> None:
            if index is None or not 0 <= index < len(self._visible_choices):
                return
            self.dismiss((True, self._visible_choices[index][0]))

        def on_input_changed(self, event: Input.Changed) -> None:
            self._render_options(event.value)

        def on_input_submitted(self, _event: Input.Submitted) -> None:
            options = self.query_one("#filter-options", OptionList)
            self._accept(options.highlighted)

        def on_option_list_option_selected(
            self, event: OptionList.OptionSelected
        ) -> None:
            self._accept(event.option_index)

        def action_cancel(self) -> None:
            self.dismiss((False, None))

    class States(ModalScreen[str | None]):
        """Every state with its count; choosing one shows its agents."""

        CSS = """
        #states-list { height: 1fr; border: none; padding: 0 1; background: #ffffff; color: #111111; }
        #states-list:focus { background-tint: transparent; }  /* plain white, no focus tint */
        #states-list > .option-list--option-hover { background: #ffffff; }
        #states-list > .option-list--option-highlighted { background: #111111; color: #ffffff; }
        #states-list > .option-list--option-disabled { color: #111111; text-style: bold; }
        """
        BINDINGS = [Binding("escape,q,S", "close", "close")]

        def __init__(self, counts: dict) -> None:
            super().__init__()
            self.counts = counts

        def _title(self) -> str:
            planned = sum(
                sum(self.counts.get(part, {}).values()) for part in ("states", "end_not_recorded", "contradictions")
            )
            return f"Agent states · {planned} routes planned by agr"

        def show_counts(self, counts: dict) -> None:
            """Follow a newer read; the lines keep their order, so the marked state stays marked."""
            if counts == self.counts:
                return
            self.counts = counts
            self.query_one("#states-title", Label).update(self._title())
            options = self.query_one("#states-list", OptionList)
            for option in _state_options(counts):
                if option.id is not None:
                    options.replace_option_prompt(option.id, option.prompt)

        def compose(self) -> ComposeResult:
            with Vertical(id="show", classes="wide"):
                yield Label(self._title(), markup=False, id="states-title")
                yield OptionList(id="states-list")
                yield Static("Enter show these agents · Esc close", markup=False, id="show-keys", classes="status")

        def on_mount(self) -> None:
            self.query_one("#show", Vertical).styles.height = "94%"
            options = self.query_one("#states-list", OptionList)
            options.add_options(_state_options(self.counts))
            options.highlighted = 0
            options.focus()

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self.dismiss(event.option.id)

        def action_close(self) -> None:
            self.dismiss(None)

    class _ResizingTable(DataTable):
        resize_callback: Callable[[], None] | None = None

        def on_resize(self, _event: Resize) -> None:
            if self.resize_callback is not None:
                self.call_after_refresh(self.resize_callback)

    class RouteTable(_ResizingTable):
        BINDINGS = [
            Binding("d", "app.decision_trace", "decision trace", show=False),
            Binding("g", "app.messages", "agent messages", show=False),
            Binding("enter", "select_cursor", "details"),
            Binding("tab", "app.toggle_view", "switch view", show=False),
            *DataTable.BINDINGS[1:],
        ]

    class QuotaTable(_ResizingTable):
        BINDINGS = [
            Binding("enter", "select_cursor", "breakdown"),
            Binding("tab", "app.toggle_view", "switch view", show=False),
            *DataTable.BINDINGS[1:],
        ]

    class _FittingFooter(Footer):
        """Native Footer that hides trailing entries rather than clipping them mid-label."""

        def compose(self) -> ComposeResult:
            yield from super().compose()
            self.call_after_refresh(self._fit_keys)

        def on_resize(self, _event: Resize) -> None:
            self.call_after_refresh(self._fit_keys)

        def _fit_keys(self) -> None:
            if not self.is_mounted:
                return
            avail = self.size.width or (self.app.size.width if self.app else 0)
            if avail <= 0:
                return
            used = 0
            overflowed = False
            for child in self.children:
                if overflowed:
                    child.display = False
                    continue
                child.display = True
                margin = child.styles.margin
                pad = child.styles.padding
                text_w = child.render().cell_len if hasattr(child, "render") else 0
                w = text_w + pad.left + pad.right + margin.left + margin.right
                if w <= 0:
                    continue
                if used + w > avail and used > 0:
                    child.display = False
                    overflowed = True
                else:
                    used += w

    class CreditGraph(Static, can_focus=True):
        BINDINGS = [
            Binding("enter", "app.toggle_log", "log", key_display="Enter"),
            Binding("a", "app.agent", "agent"),
            Binding("l", "app.credit_limit", "limit"),
            Binding("pageup", "app.pan_credit(-1)", "pan", key_display="PgUp/PgDn"),
            Binding("pagedown", "app.pan_credit(1)", "pan", show=False),
            Binding("question_mark", "app.keys", "keys", key_display="?"),
            Binding("[", "app.pan_overview(-1)", "weeks", key_display="[/]"),
            Binding("]", "app.pan_overview(1)", "weeks", show=False),
            Binding("plus", "app.zoom_credit(-1)", "zoom", key_display="+/-"),
            Binding("minus", "app.zoom_credit(1)", "zoom", show=False),
            Binding("left", "app.inspect_credit(-1)", "inspect", key_display="←/→"),
            Binding("right", "app.inspect_credit(1)", "inspect", show=False),
            Binding("home", "app.inspect_credit('home')", "first", show=False),
            Binding("end", "app.inspect_credit(0)", "latest", show=False),
            Binding("tab", "app.toggle_view", "switch view", show=False),
        ]

        def on_resize(self, event):
            self.app._draw_graph()

    class CreditTable(QuotaTable):
        BINDINGS = [
            Binding("enter", "app.toggle_log", "graph", key_display="Enter"),
            Binding("a", "app.agent", "agent"),
            Binding("l", "app.credit_limit", "limit"),
            Binding("d", "select_cursor", "details"),
            Binding("question_mark", "app.keys", "keys", key_display="?"),
            Binding("left", "detail(-1)", "scroll", key_display="←/→"),
            Binding("right", "detail(1)", "scroll", show=False),
            Binding("tab", "app.toggle_view", "switch view", show=False),
            *DataTable.BINDINGS[1:],
        ]

        def action_detail(self, direction: int):
            self.screen.query_one("#detail-pane").scroll_relative(y=direction, animate=False)

    class RouterApp(App):
        TITLE = "AGRoute"
        CSS = frame.CSS + """
        #credit-graph { height: 1fr; background: #ffffff; color: #111111; }
        #routes, #quotas, #credits { min-height: 4; height: 1fr; }
        #detail-pane { height: 8; overflow: hidden auto; background: #ffffff; }
        #detail-pane.graph-detail { height: auto; max-height: 6; overflow: hidden hidden; }
        #route-detail { height: auto; }

        #filter-picker { width: 76%; max-width: 96; height: 70%; max-height: 24;
                         padding: 0 1; background: #ffffff; color: #111111;
                         border: double #111111; }
        #filter-title { height: auto; padding: 0 1; background: #ddddda;
                        color: #111111; text-style: bold; }
        #filter-query { margin: 1 1 0 1; }
        #filter-options { height: 1fr; margin: 0 1; background: #ffffff;
                          color: #111111; }
        #filter-options > .option-list--option-highlighted { background: #111111; color: #ffffff; }
        #filter-keys { height: 1; }
        #trace-body { height: auto; background: #ffffff; color: #000000; }
        """
        ENABLE_COMMAND_PALETTE = False
        BINDINGS = [
            Binding("d", "decision_trace", "decision trace", show=False),
            Binding("g", "messages", "agent messages", show=False),
            Binding("l", "credit_limit", "credit pool/window", show=False),
            Binding("u", "toggle_view", "quotas/routes"),
            Binding("a", "agent", "agent"),
            Binding("c", "credit_history", "credits"),
            Binding("p", "repository", "repo"),
            Binding("m", "model", "model"),
            Binding("s", "state", "state"),
            Binding("h", "history", "history"),
            Binding("H", "cycle_role_filter", "role"),
            Binding("P", "probe", "probe"),
            Binding("S", "states", "states"),
            Binding("r", "refresh", "refresh"),
            Binding("q", "quit", "quit"),
            Binding("question_mark", "keys", "keys"),
        ]
        _KEY_HELP = {
            "a": "agent filter",
            "c": "credit history",
            "p": "repository filter",
            "m": "model filter",
            "s": "state filter",
            "h": "hide/show history",
            "H": "cycle quota role filter",
            "S": "states screen",
        }

        def __init__(self) -> None:
            super().__init__()
            self.usage_screen = usage_process.Screen()  # the checks of this screen end when it closes (#375)
            self.theme = "textual-light"
            self._snapshot_factory = snapshot_factory
            self._view: str = "routes"
            self._rows: dict[str, dict] = {}
            self._graph = False
            self._credit_view = None
            self._graph_pending = False
            self._points = []
            self._daily = {}
            self._cursor = 0
            self._credit_rows = []
            self._visible_credits = []
            self._credit_caveats = []
            self._credit_marks = {}
            self._credit_status = ""
            self._credit_cancel = None
            self._limit_filter = None
            self._quota_rows: dict[str, dict] = {}
            self._visible_route_count = 0
            self._total_route_count = 0
            self._left_out = 0  # matching routes of the state filter that the history limit leaves out
            self._reading = False
            self._probing = False
            self._refresh_pending = False
            self._next_timed_read = 0.0
            self._history = False
            self._details: dict[str, tuple[tuple, dict]] = {}
            self._detail_timer = None
            self._last_probe = float("-inf")
            self._message = "loading …"
            self._read_error: str | None = None
            self._snapshot: dict | None = None
            self._role_filter: str = "all"
            self._show_history = True
            self._repository_filter: str | None = initial_repository_filter
            self._agent_filter: str | None = initial_agent_filter
            self._model_filter: str | None = None
            self._state_filter: str | None = None

        def compose(self) -> ComposeResult:
            with Vertical():
                yield Static(
                    "MACHINE │ AGROUTE │ loading",
                    markup=False,
                    classes="subject",
                    id="route-subject",
                )
                yield RouteTable(id="routes", cursor_type="row")
                yield QuotaTable(id="quotas", cursor_type="row")
                yield CreditGraph("", markup=False, id="credit-graph")
                yield CreditTable(id="credits", cursor_type="row")
                yield Static("", markup=False, classes="detail-rule", id="route-rule")
                with VerticalScroll(id="detail-pane", can_focus=False):
                    yield Static(
                        "loading AGRoute …",
                        markup=False,
                        classes="detail",
                        id="route-detail",
                    )
                yield Static(
                    "reading routes …",
                    markup=False,
                    classes="status",
                    id="route-status",
                )
            yield _FittingFooter()

        def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
            if len(self.screen_stack) > 1:
                return True
            if action == "credit_limit":
                return self._view == "credits"
            if action == "cycle_role_filter":
                return self._view == "quotas"
            if action in ("decision_trace", "messages", "repository", "model", "state", "history"):
                return self._view == "routes"
            if action in ("probe", "states"):
                return self._view != "credits"
            return True

        def _main_widget(
            self,
            selector: str,
            expect_type: type[Any] | None = None,
        ) -> Any | None:
            if not self.is_running:
                return None
            try:
                stack = self.screen_stack
            except KeyError:
                return None
            if not stack:
                return None
            try:
                widget = stack[0].query_one(selector, expect_type)
            except NoMatches:
                return None
            return widget if widget.is_mounted else None

        def _stop_detail_timer(self) -> None:
            if self._detail_timer is not None:
                self._detail_timer.stop()
                self._detail_timer = None

        def on_mount(self) -> None:
            table = self._main_widget("#routes", RouteTable)
            quotas = self._main_widget("#quotas", QuotaTable)
            if table is None or quotas is None:
                return
            table.resize_callback = self._render_resized_table
            table.cell_padding = 1
            for label, width in _route_columns(_table_width(table, 0)):
                table.add_column(label, width=width)
            credits = self.query_one("#credits", QuotaTable)
            self.query_one("#credit-graph").display = False
            credits.display = False
            credits.resize_callback = self._render_credits
            quotas.display = False
            quotas.resize_callback = self._render_resized_table
            quotas.cell_padding = 1
            quotas.add_columns(
                "POOL",
                "PLAN",
                "ROLE",
                "STATUS",
                "WIN",
                "%USED",
                "%RSV(nom)",
                "%RSV(eff)",
                "%LEFT",
                "$CAP",
                "$USED",
                "$RSV(nom)",
                "$LIVE",
                "$RSV(eff)",
                "$LEFT",
                "RESETS",
            )
            table.focus()
            self.action_refresh()
            self._start_probe(False)
            self.set_interval(refresh_interval, self._timed_refresh)

        def on_unmount(self) -> None:
            self._cancel_credits()
            self._stop_detail_timer()

        def _render_resized_table(self) -> None:
            if self.is_running and self._snapshot is not None:
                self._render_snapshot(self._snapshot)

        def _timed_refresh(self) -> None:
            """The periodic refresh. It waits READ_REST_FACTOR times as long as the last read took, up to a limit.

            A read of every repository costs a fixed amount even when nothing changed, so reading again
            the moment one ends would keep a core busy. `r` and a finished probe still read at once.
            """
            if not self.is_running:
                return
            if self._view != "credits" and time.monotonic() >= self._next_timed_read:
                self._refresh_snapshot()

        def action_refresh(self) -> None:
            if self._view in ("credits", "quotas"):
                self._load_credits()
            if self._view != "credits":
                self._refresh_snapshot()

        def _refresh_snapshot(self) -> None:
            if not self.is_running:
                return
            self._start_probe(False)
            if self._reading:
                return
            self._reading = True
            started = time.monotonic()

            async def work() -> None:
                try:
                    history = self._needs_history()
                    try:
                        result = await _off_loop(history_factory if history else self._snapshot_factory)
                    except AgRouteError as exc:
                        self._read_failed(exc)
                        return
                finally:
                    now = time.monotonic()
                    self._next_timed_read = now + min(READ_REST_FACTOR * (now - started), READ_REST_MAX_SECONDS)
                self._history = history
                self._apply_snapshot(result)  # type: ignore[arg-type]

            self.run_worker(work(), group="route-snapshot")

        def _needs_history(self) -> bool:
            """Whether active filters can match completed routes older than the bounded list read."""
            if history_factory is None:
                return False
            # A state filter also shows rows that history hiding leaves out, except for working and
            # waiting ones, which every list read holds however old the route is.
            state = (self._state_filter or "").rpartition(":")[2]
            if state not in ("", "working", "waiting", "outside"):
                return True
            return self._show_history and any(
                (self._repository_filter, self._agent_filter, self._model_filter)
            )

        async def _read_history(self) -> None:
            """Load all history before opening a filter picker so every value across history is offered."""
            if history_factory is None or self._history or not self._show_history or self._snapshot is None:
                return
            try:
                snapshot = await _off_loop(history_factory)
            except AgRouteError:
                return
            if not self.is_running:
                return
            self._history = True
            self._snapshot = snapshot  # type: ignore[assignment]
            self._render_snapshot(snapshot)  # type: ignore[arg-type]

        async def _detail(self, row: dict) -> dict:
            """Load the full detail record of `row` once while the row displays the same state."""
            if row.get("unrouted_agent") or all(field in row for field in DETAIL_FIELDS):
                return row
            shown = _shown(row)
            held = self._details.get(row["route_id"])
            if held is not None and held[0] == shown:
                return _as_listed(held[1], row)
            try:
                full = await _off_loop(lambda: effective_detail_loader(row))
            except (AgRouteError, OSError, ValueError):
                full = None
            if not isinstance(full, dict):
                return row
            if len(self._details) >= 256:
                self._details.clear()
            self._details[row["route_id"]] = (shown, full)
            return _as_listed(full, row)

        def action_probe(self) -> None:
            self._start_probe(True)

        def _start_probe(self, manual: bool) -> None:
            if probe_factory is None or self._probing:
                return
            if not manual and time.monotonic() - self._last_probe < 60:
                return
            self._probing = True
            self._last_probe = time.monotonic()

            async def work() -> None:
                try:
                    with usage_process.terminate_guard():  # SIGTERM ends the check too (#375)
                        await _off_loop(lambda: self.usage_screen.run(lambda: probe_factory(manual)))
                except Exception:
                    # A provider failure must not terminate the interface.
                    pass
                finally:
                    self._last_probe = time.monotonic()
                    self._probing = False
                    if self.is_running:
                        if self._reading:
                            self._refresh_pending = True
                        else:
                            self.action_refresh()

            self.run_worker(work(), group="usage-probe")

        def _read_failed(self, exc: AgRouteError) -> None:
            if not self.is_running:
                return
            self._reading = False
            self._read_error = str(exc)
            self._message = f"unavailable · {exc}"
            if self._view == "credits":
                return
            subject = self._main_widget("#route-subject", Static)
            if subject is not None:
                subject.update("MACHINE │ AGROUTE │ unavailable")
            status = self._main_widget("#route-status", Static)
            if status is not None:
                status.update(self._message)
            if not self._rows:
                detail = self._main_widget("#route-detail", Static)
                if detail is not None:
                    detail.update("AGRoute unavailable\n" + str(exc))

        def _selected_id(self) -> str | None:
            table = self._main_widget("#routes", DataTable)
            if table is None or table.row_count == 0 or table.cursor_row is None:
                return None
            key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
            return str(key.value)

        def _selected(self) -> dict | None:
            selected = self._selected_id()
            return self._rows.get(selected) if selected else None

        def _selected_quota_id(self) -> str | None:
            table = self._main_widget("#quotas", DataTable)
            if table is None or table.row_count == 0 or table.cursor_row is None:
                return None
            key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
            return str(key.value)

        def _selected_quota(self) -> dict | None:
            selected = self._selected_quota_id()
            return self._quota_rows.get(selected) if selected else None

        def _apply_snapshot(self, snapshot: dict) -> None:
            if not self.is_running:
                return
            self._reading = False
            self._read_error = None
            self._snapshot = snapshot
            self._render_snapshot(snapshot)
            for screen in self.screen_stack:
                if isinstance(screen, States) and screen.is_mounted:
                    screen.show_counts(snapshot.get("state_counts") or {})
            if self._refresh_pending:
                self._refresh_pending = False
                self.action_refresh()

        def _render_snapshot(self, snapshot: dict) -> None:
            table = self._main_widget("#routes", DataTable)
            quotas_table = self._main_widget("#quotas", DataTable)
            if table is None or quotas_table is None:
                return
            selected = self._selected_id()
            viewport = (table.scroll_x, table.scroll_y)
            all_rows = list(snapshot.get("routes") or [])
            outside = self._unrouted_rows(snapshot)
            show_outside = self._state_filter == "outside" or (self._state_filter or "").startswith("outside:")
            ordered = (
                sorted(outside, key=lambda row: str(row.get("created_at") or ""), reverse=True)
                if show_outside
                else list(all_rows)
            )
            if self._state_filter is None and not self._show_history:
                ordered = [row for row in ordered if _is_active_row(row) or _is_live_row(row)]
            if self._repository_filter is not None:
                ordered = [
                    row
                    for row in ordered
                    if _matches_repository(row, self._repository_filter)
                ]
            if self._agent_filter is not None:
                ordered = [row for row in ordered if row["target_agent"] == self._agent_filter]
            if self._model_filter is not None:
                ordered = [row for row in ordered if row["model"] == self._model_filter]
            if self._state_filter is not None:
                ordered = [row for row in ordered if _row_matches_state(row, self._state_filter)]

            matching = len(ordered)
            if limit is not None:
                completed = 0
                visible = []
                for row in ordered:
                    if _is_active_row(row) or _is_live_row(row):
                        visible.append(row)
                    elif completed < limit:
                        visible.append(row)
                        completed += 1
                ordered = visible
            # A state list must add up to the number on the states screen, or say what it leaves out.
            self._left_out = matching - len(ordered) if self._state_filter is not None else 0

            self._visible_route_count = len(ordered)
            self._total_route_count = len(outside) if show_outside else snapshot.get("route_count", len(all_rows))
            self._rows = {row["route_id"]: row for row in ordered}
            r_width = _table_width(table, len(ordered))
            wanted = _route_columns(r_width)
            _sync_columns(table, wanted)
            model_width = dict(wanted)["MODEL"]
            now = _moment(snapshot.get("captured_at")) or datetime.now(timezone.utc)
            rendered = {}
            for row in ordered:
                out_lbl = _row_outcome_label(row)
                cells = {
                    "STATE": _compact_cell(_row_state_label(row), style=_state_style(row), route_id=row["route_id"]),
                    "OUTCOME": _compact_cell(
                        _outcome_cell_label(row, _OUTCOME_WIDTH),
                        style="bold red" if row.get("contradictions") else _OUTCOME_STYLES.get(out_lbl),
                    ),
                    "MODE": _compact_cell(row["execution_mode"]),
                    "REPO": _compact_cell(shown_path(_repository_label(row["repository"]))),
                    "AGENT": _compact_cell(_agent_label(row)),
                    "MODEL": _compact_cell(_short_model(row["model"], model_width)),
                    "EFFORT": _compact_cell(_effort_label(row["effort"])),
                    "LABEL": _compact_cell(row["label"]),
                    "AGE": _compact_cell(_age(row, now, compact=r_width < _MODE_TABLE_WIDTH)),
                }
                rendered[row["route_id"]] = tuple(cells[label] for label, _ in wanted)

            existing = [str(row.key.value) for row in table.ordered_rows]
            existing_set = set(existing)
            desired = [row["route_id"] for row in ordered]
            desired_set = set(desired)

            for route_id in desired:
                if route_id not in existing_set:
                    table.add_row(*rendered[route_id], key=route_id)
            for route_id in existing:
                if route_id not in desired_set:
                    table.remove_row(route_id)

            columns = table.ordered_columns
            for route_id in desired:
                current = table.get_row(route_id)
                for column, old, new in zip(columns, current, rendered[route_id]):
                    if not _cell_equal(old, new):
                        table.update_cell(route_id, column.key, new)

            current_order = [str(row.key.value) for row in table.ordered_rows]
            if current_order != desired:
                positions = {route_id: index for index, route_id in enumerate(desired)}
                table.sort(
                    columns[0].key,
                    key=lambda value: positions.get(getattr(value, "route_id", ""), len(positions)),
                )

            if selected in self._rows:
                table.move_cursor(
                    row=desired.index(selected),
                    scroll=False,
                )
            elif ordered:
                table.move_cursor(row=0, scroll=False)

            table.call_after_refresh(
                table.scroll_to,
                x=viewport[0],
                y=viewport[1],
                animate=False,
                force=True,
                immediate=True,
            )

            # Populate #quotas DataTable incrementally while preserving cursor selection.
            selected_quota = self._selected_quota_id()
            q_viewport = (quotas_table.scroll_x, quotas_table.scroll_y)
            q_ordered = _build_quota_rows(snapshot, role_filter=self._role_filter, now=now)
            if self._credit_marks:
                from .quota_history import pool_identity

                for qrow in q_ordered:
                    agent = qrow["agent"]
                    key = (agent, pool_identity(agent, qrow["pool_name"]), qrow["win_short"])
                    latest = self._credit_marks.get(key)
                    if (latest and latest["plan_used"] == qrow["plan_label"]
                            and latest.get("result") in ("higher", "lower")):
                        result = latest["result"]
                        qrow["win_label"] += f" {_CREDIT_SIGNS[result]} {result}"
            self._quota_rows = {qrow["key"]: qrow for qrow in q_ordered}
            q_width = _table_width(quotas_table, len(q_ordered), table)
            q_wanted = _quota_columns(q_ordered, q_width)
            _sync_columns(quotas_table, [(lbl, width) for _, lbl, width in q_wanted])
            q_rendered = {}
            for qrow in q_ordered:
                st_lbl = qrow["status_label"]
                full_q = (
                    _compact_cell(qrow["pool_label"], route_id=qrow["key"]),
                    _compact_cell(qrow["plan_label"]),
                    _compact_cell(qrow["role"]),
                    _compact_cell(st_lbl, style=_QUOTA_STATUS_STYLES.get(st_lbl)),
                    _compact_cell(qrow["win_label"]),
                    _compact_cell(qrow["pct_used"]),
                    _compact_cell(qrow["pct_rsv_nom"]),
                    _compact_cell(qrow["pct_rsv_eff"]),
                    _compact_cell(qrow["pct_left"]),
                    _compact_cell(qrow["credit_cap"]),
                    _compact_cell(qrow["credit_used"]),
                    _compact_cell(qrow["credit_rsv_nom"]),
                    _compact_cell(qrow["credit_live"]),
                    _compact_cell(qrow["credit_rsv_eff"]),
                    _compact_cell(qrow["credit_left"]),
                    _compact_cell(qrow["resets"]),
                )
                q_rendered[qrow["key"]] = tuple(full_q[i] for i, _, _ in q_wanted)

            q_existing = [str(row.key.value) for row in quotas_table.ordered_rows]
            q_existing_set = set(q_existing)
            q_desired = [qrow["key"] for qrow in q_ordered]
            q_desired_set = set(q_desired)

            for qkey in q_desired:
                if qkey not in q_existing_set:
                    quotas_table.add_row(*q_rendered[qkey], key=qkey)
            for qkey in q_existing:
                if qkey not in q_desired_set:
                    quotas_table.remove_row(qkey)

            q_columns = quotas_table.ordered_columns
            for qkey in q_desired:
                current = quotas_table.get_row(qkey)
                for column, old, new in zip(q_columns, current, q_rendered[qkey]):
                    if not _cell_equal(old, new):
                        quotas_table.update_cell(qkey, column.key, new, update_width=False)

            q_current_order = [str(row.key.value) for row in quotas_table.ordered_rows]
            if q_current_order != q_desired:
                q_positions = {qkey: index for index, qkey in enumerate(q_desired)}
                quotas_table.sort(
                    q_columns[0].key,
                    key=lambda value: q_positions.get(getattr(value, "route_id", ""), len(q_positions)),
                )

            fallback_quota = None
            if selected_quota and selected_quota not in self._quota_rows and ":" in selected_quota:
                prefix, old_role = selected_quota.rsplit(":", 1)
                alt = f"{prefix}:{'host' if old_role == 'target' else 'target'}"
                if alt in self._quota_rows:
                    fallback_quota = alt

            if selected_quota in self._quota_rows:
                quotas_table.move_cursor(
                    row=q_desired.index(selected_quota),
                    scroll=False,
                )
            elif fallback_quota is not None:
                quotas_table.move_cursor(
                    row=q_desired.index(fallback_quota),
                    scroll=False,
                )
            elif q_ordered:
                quotas_table.move_cursor(row=0, scroll=False)

            quotas_table.call_after_refresh(
                quotas_table.scroll_to,
                x=q_viewport[0],
                y=q_viewport[1],
                animate=False,
                force=True,
                immediate=True,
            )

            self._update_subject_and_status(snapshot)
            self._update_detail()

        def _update_subject_and_status(self, snapshot: dict) -> None:
            if self._view == "credits":
                subject = self._main_widget("#route-subject", Static)
                status = self._main_widget("#route-status", Static)
                if subject is not None and status is not None:
                    if self._graph:
                        self._draw_graph()
                        return
                    subject.update(f"CREDIT HISTORY │ {self._agent_filter or 'all agents'} · "
                                   f"{self._limit_filter or 'all limits'} · a agent · l limit · d details")
                    status.update(self._credit_status or "Newest first · r refresh · u quotas · c routes")
                return
            if self._read_error is not None:
                subject = self._main_widget("#route-subject", Static)
                if subject is not None:
                    subject.update("MACHINE │ AGROUTE │ unavailable")
                status = self._main_widget("#route-status", Static)
                if status is not None:
                    status.update(self._message)
                return
            history = "shown · h hide" if self._show_history else "hidden · h show"
            repository = "all repos"
            if self._repository_filter is not None:
                repository = next(
                    (
                        _repository_label(entry.get("repository"))
                        for row in self._filter_rows()
                        for entry in _repository_memberships(row)
                        if self._repository_filter in (
                            entry.get("repository_id"), entry.get("repository"),
                            _repository_label(entry.get("repository")))
                    ),
                    self._repository_filter,
                )
            agent = self._agent_filter or "all agents"
            model = self._model_filter or "all models"
            state = _state_filter_label(self._state_filter) if self._state_filter else "all states"
            subject = self._main_widget("#route-subject", Static)
            if subject is not None:
                if self._view == "quotas":
                    subject.update(
                        f"MACHINE │ AGROUTE │ routes (u) · [QUOTAS] │ "
                        f"role filter: {self._role_filter} (H) · {len(self._quota_rows)} quota rows · "
                        f"P probe · Enter full breakdown"
                    )
                else:
                    subject.update(
                        f"MACHINE │ AGROUTE │ [ROUTES] · quotas (u) │ "
                        f"{_main_numbers(snapshot.get('state_counts') or {})} · "
                        f"{shown_path(repository)} · {agent} · {model} · {state} · history {history}"
                    )
            agent_summary = _agent_status_summary(snapshot.get("agents") or {})
            left_out = f"{self._left_out} older routes not shown · " if self._left_out else ""
            self._message = (
                f"{left_out}{agent_summary} · showing {self._visible_route_count}/{self._total_route_count} routes · "
                f"read {snapshot.get('captured_at', '—')}"
            )
            # A screen without probes never checks, so it names no automatic check.
            waiting = _automatic_check_wait(snapshot.get("agents") or {}) if probe_factory is not None else ""
            if self._view == "quotas" and waiting:
                self._message = f"{waiting} · {self._message}"
            if self._view == "quotas" and self._credit_status:
                self._message = f"{self._credit_status} · {self._message}"
            status = self._main_widget("#route-status", Static)
            if status is not None:
                status.update(self._message)

        def _update_detail(self) -> None:
            rule_widget = self._main_widget("#route-rule", Static)
            detail_widget = self._main_widget("#route-detail", Static)
            if rule_widget is None or detail_widget is None:
                return
            width = max(1, self.size.width - 2)
            if self._view == "credits" and self._graph:
                self._stop_detail_timer()
                prefix = "── SELECTED READING "
                rule = prefix + "─" * (width - len(prefix)) if width > len(prefix) + 2 else "─" * width
                rule_widget.update(rule)
                if self._points:
                    point = self._points[self._cursor]
                    row = self._visible_credits[point["index"]]
                    body = credit_graph.describe_detail(
                        point, row, self._daily, width=max(1, self.size.width - 4)
                    )
                else:
                    body = self._credit_status or "No quota history available for this selection."
                if body != detail_widget.content:
                    detail_widget.update(body)
                    detail_widget.parent.scroll_home(animate=False)
                return
            rule = "─" * width
            rule_widget.update(rule)
            if self._view == "credits":
                self._stop_detail_timer()
                credit = self._selected_credit()
                body = (_credit_detail(credit, self._credit_caveats) if credit else
                        self._credit_status or "No quota history available for this selection.")
                if credit and not self._graph and self._points:
                    point = self._points[self._cursor]
                    if self._visible_credits[point["index"]] is credit and credit.get("samples"):
                        lines = list(credit_graph.describe(point, self._daily))
                        if "start" in point:
                            lines.append(f"Interval {point['start'].isoformat()} – {point['at'].isoformat()}")
                        if "prior" in point:
                            lines.append(f"Prior interval {1000/point['prior']:.2f} pts/$10 · "
                                         f"ceiling ${point['prior']:.2f}")
                        body = "\n".join((*lines, body))
                if body != detail_widget.content:
                    detail_widget.update(body)
                    detail_widget.parent.scroll_home(animate=False)
                return
            if self._view == "quotas":
                self._stop_detail_timer()
                qrow = self._selected_quota()
                if qrow is None:
                    detail_widget.update(
                        "no quota pools"
                        if self._snapshot is not None
                        else "loading AGRoute …"
                    )
                    return
                detail_widget.update(_quota_detail_text(qrow))
                return
            row = self._selected()
            if row is None:
                self._stop_detail_timer()
                detail_widget.update(
                    "no matching routes"
                    if self._snapshot is not None
                    else "loading AGRoute …"
                )
                return
            if row.get("unrouted_agent"):
                self._stop_detail_timer()
                detail_widget.update(
                    f"{row['target_agent']} agent {row['agent_id']} · {row['state']} · "
                    f"started outside agr · g message log"
                )
                return
            held = self._details.get(row["route_id"])
            full_row = _as_listed(held[1], row) if (held is not None and held[0] == _shown(row)) else row
            detail_widget.update(_detail_text(full_row))
            self._stop_detail_timer()
            if not all(field in full_row for field in DETAIL_FIELDS):
                self._detail_timer = self.set_timer(
                    DETAIL_REST_SECONDS, lambda rid=row["route_id"]: self._load_detail(rid)
                )

        def _load_detail(self, route_id: str) -> None:
            if not self.is_running:
                return
            row = self._selected()
            if row is None or row["route_id"] != route_id or self._view != "routes":
                return

            async def work() -> None:
                await self._detail(row)
                if self.is_running and self._selected_id() == route_id and route_id in self._details:
                    self._update_detail()

            self.run_worker(work(), group="route-detail", exclusive=True)

        def _cancel_credits(self):
            if self._credit_cancel is not None:
                self._credit_cancel.set()
                self._credit_cancel = None

        def _load_credits(self):
            if credit_factory is None:
                return
            self._cancel_credits()
            cancel = self._credit_cancel = threading.Event()
            self._credit_status = "Counting credit history …"
            self._update_subject_and_status(self._snapshot or {})
            self._credit_marks = {}
            loop = asyncio.get_running_loop()

            def update(done, total):
                if self.is_running and not cancel.is_set():
                    self._credit_status = f"Counting credit history · {done}/{total} periods"
                    self._update_subject_and_status(self._snapshot or {})

            def progress(done, total):
                if cancel.is_set():
                    raise asyncio.CancelledError
                if done % max(1, total // 100) == 0 or done == total:
                    loop.call_soon_threadsafe(update, done, total)

            def read():
                report = credit_factory(progress)
                rows = sorted(report["periods"] + report["events"],
                              key=lambda r: parse_timestamp(r.get("end") or r["at"]), reverse=True)
                return rows, report["caveats"], _credit_marks(rows)

            async def work():
                try:
                    result = await _off_loop(read)
                except (AgRouteError, OSError, ValueError):
                    if cancel.is_set():
                        return
                    self._credit_status = "Credit history unavailable · r retry"
                    self._credit_rows = []
                else:
                    if cancel.is_set():
                        return
                    self._credit_status = ""
                    self._credit_rows, self._credit_caveats, self._credit_marks = result
                if self.is_running:
                    self._render_credits()
                    if self._snapshot is not None:
                        self._render_snapshot(self._snapshot)
                    else:
                        self._update_subject_and_status({})

            self.run_worker(work(), group="credits", exclusive=True)

        def _render_credits(self, selected=None):
            table = self._main_widget("#credits", DataTable)
            if table is None or self._view != "credits":
                return
            selected = selected or self._selected_credit()
            rows = [row for row in self._credit_rows if not self._agent_filter or row["agent"] == self._agent_filter]
            if self._limit_filter:
                rows = [row for row in rows if _credit_limit_key(row) == self._limit_filter or row["pool"] is None]
            if not self._graph and self._points and rows != self._visible_credits:
                self._points = []
            self._visible_credits = rows
            if self._graph:
                self._set_series(selected)
                self._update_detail()
                return
            columns, cells = _credit_table(rows, _table_width(table, len(rows)))
            table.clear()
            _sync_columns(table, columns)
            for values in cells:
                table.add_row(*values)
            if selected is not None:
                for index, row in enumerate(rows):
                    if _credit_limit_key(row) != _credit_limit_key(selected):
                        continue
                    if all(row.get(k) == selected.get(k) for k in (
                        "agent", "login", "plan_used", "plan_reported", "start", "at", "event"
                    )):
                        table.move_cursor(row=index)
                        break
            self._update_detail()

        def _set_series(self, selected):
            prior = self._points[self._cursor] if self._points else {}
            old = prior.get("at")
            limit = prior.get("pool"), prior.get("window")
            rows = self._visible_credits
            if selected and not any(r["agent"] == selected["agent"] and r["login"] == selected["login"]
                                    and _credit_limit_key(r) == _credit_limit_key(selected) for r in rows):
                selected = None
            self._points, self._daily = credit_graph.timeline(rows, selected or (rows and rows[0]), limit)
            self._cursor = max(0, len(self._points)-1)
            if selected:
                for i, point in enumerate(self._points):
                    row = rows[point["index"]]
                    if all(row.get(k) == selected.get(k) for k in ("start", "at", "event", "plan_used")):
                        self._cursor = i
                        if point["at"] == old:
                            break
            zoom = self._credit_view.zoom if self._credit_view else 1
            self._credit_view = (credit_graph.GraphView(self._points, self._daily, self._cursor, zoom)
                                 if self._points else None)
            self._draw_graph()

        def action_zoom_credit(self, direction):
            if self._points:
                self._credit_view.magnify(direction, self._cursor)
                self._schedule_graph()

        def action_pan_credit(self, direction):
            if self._points:
                self._cursor = self._credit_view.pan(direction, self._cursor)
                self._schedule_graph()

        def action_pan_overview(self, direction):
            if self._points and self._credit_view is not None:
                self._cursor = self._credit_view.pan_overview(direction, self._cursor)
                self._schedule_graph()

        def action_inspect_credit(self, direction):
            if self._points:
                last = len(self._points)-1
                if direction == "home":
                    self._cursor = 0
                elif direction == 0:
                    self._cursor = last
                else:
                    self._cursor = min(last, max(0, self._cursor + direction))
                self._credit_view.reveal(self._cursor)
                self._schedule_graph()

        def _schedule_graph(self):
            # Apply every key, but paint only once for a burst of queued input.
            if not self._graph_pending:
                self._graph_pending = True
                self.call_later(self._draw_graph)

        def _update_footer_compact(self) -> None:
            footer = self._main_widget("Footer", Footer)
            if footer is not None:
                footer.compact = self._view == "credits" and self.size.width <= 80
                if hasattr(footer, "_fit_keys"):
                    footer.call_after_refresh(footer._fit_keys)

        def _draw_graph(self):
            self._graph_pending = False
            graph = self._main_widget("#credit-graph")
            if not self._graph or graph is None:
                return
            self._update_footer_compact()
            subject = f"CREDITS │ {self._agent_filter or 'all agents'} · {self._limit_filter or 'all limits'}"
            status = ""
            if self._points:
                point = self._points[self._cursor]
                row = self._visible_credits[point["index"]]
                account = row["agent"] if not row["login"] else f"{row['agent']}/{row['login']}"
                plan = row["plan_used"] or row["plan_reported"] or "unknown"
                limit = _credit_limit(row if row["pool"] else point)
                zoom = credit_graph.ZOOMS[self._credit_view.zoom][0]
                pos = f"{self._cursor + 1}/{len(self._points)}"
                subject = f"CREDITS │ {account} · {plan} · {limit} · {zoom} · {pos}"
                if len(subject) + 2 > graph.size.width:
                    subject = subject.removeprefix("CREDITS │ ")
                plot = credit_graph.render(self._credit_view, self._cursor, graph.size.width, graph.size.height)
                graph.update(Text("\n".join(plot), no_wrap=True), layout=False)
                if "change" in point:
                    status = (f"vs prior  {point['burn_change']:+.0f}% quota/$10 ≡ "
                              f"{point['change']:+.0f}% ceiling")
                elif point.get("mix_changed"):
                    status = "Other models or speeds"
                else:
                    status = point.get("boundary") or "Period " + _credit_change(row)
                status += " · Other devices can skew rates"
            else:
                graph.update(self._credit_status or "No quota history available for this selection.")
            heading = self._main_widget("#route-subject")
            if heading is not None and subject != heading.content:
                heading.update(subject)
            status_widget = self._main_widget("#route-status")
            if status_widget is not None:
                status_widget.update(self._credit_status or status, layout=False)
            self._update_detail()

        def _show_graph(self, show):
            self._graph = show
            graph = self.query_one("#credit-graph")
            graph.display = show
            self.query_one("#route-rule").display = True
            detail_pane = self.query_one("#detail-pane")
            detail_pane.display = True
            detail_pane.set_class(show, "graph-detail")
            if show:
                self.query_one("#credits").display = False
                graph.focus()
            self._update_footer_compact()
            self.refresh_bindings()

        def action_toggle_log(self):
            selected = self._selected_credit()
            if self._graph:
                self._show_graph(False)
                table = self.query_one("#credits")
                table.display = True
                table.focus()
                self._render_credits(selected)
            else:
                self._show_graph(True)
                self._set_series(selected)
            self._update_subject_and_status(self._snapshot or {})
            self._update_footer_compact()
            self.refresh_bindings()

        def _selected_credit(self):
            if self._graph:
                return self._visible_credits[self._points[self._cursor]["index"]] if self._points else None
            table = self._main_widget("#credits", DataTable)
            if table is not None and 0 <= table.cursor_row < len(self._visible_credits):
                return self._visible_credits[table.cursor_row]
            return None

        def action_credit_limit(self):
            if self._view != "credits":
                return
            limits = {}
            for row in self._credit_rows:
                if row["pool"] and (not self._agent_filter or row["agent"] == self._agent_filter):
                    limits.setdefault(_credit_limit_key(row), set()).add(_credit_limit(row))
            choices = [(key, " / ".join(sorted(labels))) for key, labels in sorted(limits.items())]

            def apply(result):
                if result:
                    self._limit_filter = result[1]
                    self._render_credits()
                    self._update_subject_and_status(self._snapshot or {})

            self.push_screen(FilterPicker("Pool and window", "All limits", choices,
                                          self._limit_filter), apply)

        def action_credit_history(self):
            self._switch_view("routes" if self._view == "credits" else "credits")

        def action_toggle_view(self):
            self._switch_view("routes" if self._view == "quotas" else "quotas")

        def _switch_view(self, view):
            if not self.is_running or len(self.screen_stack) > 1:
                return
            self.query_one("#detail-pane").scroll_home(animate=False)
            self._view = view
            for name in ("routes", "quotas", "credits"):
                table = self.query_one("#" + name, DataTable)
                table.display = name == view
                if table.display:
                    table.focus()
            if view == "credits":
                self._points = []
                self._credit_view = None
            self._show_graph(view == "credits")
            if view == "routes":
                self._cancel_credits()
                if self._needs_history() != self._history:
                    self._refresh_snapshot()
            else:
                self._load_credits()
                self._render_credits()
            if self._snapshot is not None:
                self._render_snapshot(self._snapshot)
            else:
                self._update_subject_and_status({})
            self._update_detail()
            self._update_footer_compact()
            self.refresh_bindings()

        def action_cycle_role_filter(self) -> None:
            cycle = role_filter_cycle()
            idx = (
                cycle.index(self._role_filter)
                if self._role_filter in cycle
                else 0
            )
            self._role_filter = cycle[(idx + 1) % len(cycle)]
            if self._snapshot is not None:
                self._render_snapshot(self._snapshot)

        def on_resize(self, _event: Resize) -> None:
            self._update_footer_compact()
            self._update_detail()

        def on_data_table_row_highlighted(
            self, event: DataTable.RowHighlighted
        ) -> None:
            if event.data_table.id == "credits" and self._view == "credits":
                self._update_detail()
            elif event.data_table.id == "quotas" and self._view == "quotas":
                self._update_detail()
            elif event.data_table.id == "routes" and self._view == "routes":
                self._update_detail()

        async def on_data_table_row_selected(
            self, event: DataTable.RowSelected
        ) -> None:
            if event.data_table.id == "credits":
                if credit := self._selected_credit():
                    modal = Show("Credit history", _credit_detail(credit, self._credit_caveats), wide=True)
                    self.push_screen(modal)
                return
            if event.data_table.id == "quotas":
                if self._snapshot is not None:
                    self.push_screen(
                        Show(
                            "Agent Usage & Eligibility",
                            _usage_modal_body(self._snapshot),
                            wide=True,
                        )
                    )
                return
            row = self._selected()
            if row is not None:
                if row.get("unrouted_agent"):
                    self.push_screen(Show(
                        "Agent details",
                        f"Agent: {row['agent_id']}\nHost: {row['target_agent']}\nState: {row['state']}\n"
                        f"Started outside agr\nPress g for message log.",
                    ))
                    return
                self._stop_detail_timer()
                eff_suffix = f" ({row['effort'] if row.get('effort') is not None else '—'})"
                detail_row = await self._detail(row)
                if not self.is_running:
                    return
                self.push_screen(
                    Show(
                        f"{row['qualified_model']}{eff_suffix} · {row['route_id']}",
                        _modal_detail(detail_row),
                        wide=True,
                    )
                )

        def action_history(self) -> None:
            self._show_history = not self._show_history
            if self._snapshot is not None:
                self._render_snapshot(self._snapshot)
            if self._needs_history() != self._history:
                self.action_refresh()

        async def action_decision_trace(self) -> None:
            if self._view != "routes":
                return
            row = self._selected()
            if row is None:
                return
            if not row.get("decision_id") or decision_loader is None:
                self.push_screen(Show("Decision trace", "No linked decision receipt for this route."))
                return
            try:
                document = await _off_loop(lambda: decision_loader(row))
            except (AgRouteError, OSError, ValueError):
                document = None
            if not self.is_running:
                return
            if not isinstance(document, dict):
                self.push_screen(Show("Decision trace", "No linked decision receipt for this route."))
            else:
                self.push_screen(DecisionTrace(build_decision_trace(document)))

        def action_messages(self) -> None:
            if self._view != "routes":
                return
            row = self._selected()
            if row is not None:
                self.push_screen(MessageLog(row))

        def _filter_rows(self) -> list[dict]:
            if self._snapshot is None:
                return []
            if self._state_filter == "outside" or (self._state_filter or "").startswith("outside:"):
                return self._unrouted_rows(self._snapshot)
            rows = list(self._snapshot.get("routes") or [])
            if not self._show_history:
                rows = [r for r in rows if _is_active_row(r) or _is_live_row(r)]
            return rows

        @staticmethod
        def _unrouted_rows(snapshot: dict) -> list[dict]:
            return [{
                "route_id": f"agent:{a['host']}:{a['agent_id']}:{a.get('repository_id') or ''}",
                "route_status": None, "status": "unrouted", "outcome": None,
                "execution_mode": "native", "unrouted_agent": True,
                "repository": a.get("repository") or "—",
                "repository_id": a.get("repository_id") or "", "state_root": a.get("state_root"),
                "repositories": a.get("repositories"),
                "host_agent": a["host"], "target_agent": a["host"],
                "agent_id": a["agent_id"], "owner_session_id": a.get("owner_session_id"),
                "model": a.get("model") or "—", "qualified_model": a.get("model") or "—",
                "effort": None, "label": f"agent {a['agent_id']}",
                "created_at": a.get("at"), "state": state,
                "run_state": "running" if state == "working" else state, "running_verified": state == "working",
            } for state, key in (("working", "unrouted_agents"), ("waiting", "waiting_unrouted_agents"))
                for a in snapshot.get(key) or []]

        async def action_repository(self) -> None:
            await self._read_history()
            if not self.is_running:
                return
            seen: dict[str, str] = {}
            for row in self._filter_rows():
                for entry in _repository_memberships(row):
                    repo_id = str(entry.get("repository_id") or "")
                    repository = str(entry.get("repository") or "—")
                    seen.setdefault(repo_id, f"{shown_path(_repository_label(repository))} · {shown_path(repository)}")
            if self._repository_filter is not None:
                seen.setdefault(self._repository_filter, shown_path(self._repository_filter))
            choices = sorted(seen.items(), key=lambda item: item[1].lower())
            self.push_screen(
                FilterPicker(
                    "Repository filter",
                    "All repositories",
                    choices,
                    self._repository_filter,
                ),
                self._apply_repository_filter,
            )

        def _apply_repository_filter(
            self, result: tuple[bool, str | None] | None
        ) -> None:
            if not result or not result[0]:
                return
            self._repository_filter = result[1]
            if self._snapshot is not None:
                self._render_snapshot(self._snapshot)
            if self._needs_history() != self._history:
                self.action_refresh()

        async def action_agent(self) -> None:
            if self._view != "credits":
                await self._read_history()
            if not self.is_running:
                return
            agents = {str(row["target_agent"]) for row in self._filter_rows()}
            agents.update(inventory_agents(registered_agents(), (self._snapshot or {}).get("agents") or {}))
            if self._agent_filter is not None:
                agents.add(self._agent_filter)
            choices = [(ag, ag) for ag in sorted(agents)]
            self.push_screen(
                FilterPicker(
                    "Target agent filter",
                    "All agents",
                    choices,
                    self._agent_filter,
                ),
                self._apply_agent_filter,
            )

        def _apply_agent_filter(
            self, result: tuple[bool, str | None] | None
        ) -> None:
            if not result or not result[0]:
                return
            self._agent_filter = result[1]
            self._limit_filter = None
            self._render_credits()
            if self._view == "credits":
                self._update_subject_and_status(self._snapshot or {})
                return
            if self._snapshot is not None:
                self._render_snapshot(self._snapshot)
            if self._needs_history() != self._history:
                self.action_refresh()

        async def action_model(self) -> None:
            await self._read_history()
            if not self.is_running:
                return
            models = {str(row["model"]) for row in self._filter_rows()}
            if self._model_filter is not None:
                models.add(self._model_filter)
            choices = [(m, m) for m in sorted(models)]
            self.push_screen(
                FilterPicker(
                    "Model filter",
                    "All models",
                    choices,
                    self._model_filter,
                ),
                self._apply_model_filter,
            )

        def _apply_model_filter(
            self, result: tuple[bool, str | None] | None
        ) -> None:
            if not result or not result[0]:
                return
            self._model_filter = result[1]
            if self._snapshot is not None:
                self._render_snapshot(self._snapshot)
            if self._needs_history() != self._history:
                self.action_refresh()

        async def action_state(self) -> None:
            await self._read_history()
            if not self.is_running:
                return
            choices = [(name, _state_filter_label(name)) for name in (*STATES, *CONTRADICTION_MEANINGS, "outside")]
            current = self._state_filter
            if current is not None and current not in dict(choices):  # such as a state of the states screen
                label = _state_filter_label(current)
                same = next((i for i, (_, name) in enumerate(choices) if name == label), None)
                if same is None:
                    choices.append((current, label))
                else:
                    choices[same] = (current, label)  # one entry for each name, here the current filter
            self.push_screen(
                FilterPicker(
                    "State filter",
                    "All states",
                    choices,
                    current,
                ),
                self._apply_state_filter,
            )

        def action_states(self) -> None:
            if self._snapshot is None:
                return

            def chosen(value: str | None) -> None:
                if value is None or not self.is_running:
                    return
                if self._view != "routes":
                    self.action_toggle_view()
                self._apply_state_filter((True, value))

            self.push_screen(States(self._snapshot.get("state_counts") or {}), chosen)

        def _apply_state_filter(
            self, result: tuple[bool, str | None] | None
        ) -> None:
            if not result or not result[0]:
                return
            self._state_filter = result[1]
            if self._snapshot is not None:
                self._render_snapshot(self._snapshot)
            if self._needs_history() != self._history:
                self.action_refresh()

        def action_keys(self) -> None:
            lines = [
                f"{key:14} {description}"
                for key, description in [
                    ("enter", "show selected route details, quota breakdown or switch credit graph/log"),
                    ("←/→ · Home/End", "inspect a reading · first / latest (log arrows scroll explanation)"),
                    ("+ / -", "zoom credit graph through 6h, 1d, 3d, 7d, 21d, all"),
                    ("PgUp / PgDn", "pan one credit window earlier / later"),
                    ("[ / ]", "pan credit overview earlier / later by one week-snapped window"),
                    ("d in log", "full credit period details"),
                    ("g", "show selected agent message log"),
                    ("u / tab", "toggle routes / quotas view"),
                    *((b.key, self._KEY_HELP.get(b.key, b.description)) for b in self.BINDINGS if b.key not in ("u", "g")),
                ]
            ]
            self.push_screen(
                Show(
                    "Keys",
                    "\n".join(lines)
                    + "\n\nSTATE (one per agent; S shows every state with its count):"
                    + "".join(f"\n  {state_name(s):12} {meaning}" for s, meaning in STATE_MEANINGS.items())
                    + "\n  conflict     records that contradict each other; counted apart from the states"
                    + "\n  —            a howhard receipt or raw observation that agr did not plan"
                    + "\n  *            the route needs review (needs_review or cap_met=false)"
                    + "\n  outside agr  an agent started outside agr, listed under its filter (s or S) while it works or waits"
                    + "\n\nROUTE STATUS (in the details; agroute's lifecycle): routed, review, stale, done,"
                    + "\n  switched or cancelled. The run state there also says how it is known."
                    + "\n\nOUTCOME (howhard observation):"
                    + "\n  clean       observed execution completed without rework or escaped defect"
                    + "\n  loud        observed execution required caught rework/retry"
                    + "\n  silent      observed execution had an escaped defect"
                    + "\n  interrupted observed execution stopped operationally (e.g. usage_limit)"
                    + "\n  unscored    route closed as done in agroute without scoring howhard"
                    + "\n  ! (clean!)  outcome recorded with the plan's receipt for a model that did not run"
                    + "\n  ? (clean?)  contradiction: cancelled route whose decision has a graded outcome"
                    + "\n\nQUOTA STATUS (#route-status / #quotas):"
                    + "\n  OK          within configured quota and credit reserves"
                    + "\n  BLOCKED     quota, rate-limit, or credit reserve exhausted"
                    + "\n  LOGIN       CLI authentication expired or logged out"
                    + "\n  FREE        free plan without a subscription, not offered"
                    + "\n  EXCLUDED    quota pool excluded by configuration"
                    + "\n  OFF         agent disabled in configuration",
                )
            )

    return RouterApp()


def run(
    snapshot_factory: Callable[[], dict],
    *,
    token_config=None,
    credit_factory=None,
    decision_loader: Callable[[dict], dict | None] | None = None,
    refresh_interval: float = 1.0,
    probe_factory: Callable[[bool], Any] | None = None,
    limit: int | None = 200,
    initial_repository_filter: str | None = None,
    initial_agent_filter: str | None = None,
    history_factory: Callable[[], dict] | None = None,
    detail_loader: Callable[[dict], dict | None] | None = None,
) -> int:
    if not _load_textual():  # pragma: no cover
        print(_MISSING)
        return 2
    if hasattr(sys.__stderr__, "reconfigure"):  # where Textual draws the screen
        codecs.register_error("agroute-plain-cells", _plain_cells)
        sys.__stderr__.reconfigure(errors="agroute-plain-cells")
    app = build_app(
        snapshot_factory,
        credit_factory=credit_factory,
        decision_loader=decision_loader,
        refresh_interval=refresh_interval,
        probe_factory=probe_factory,
        limit=limit,
        initial_repository_filter=initial_repository_filter,
        initial_agent_filter=initial_agent_filter,
        history_factory=history_factory,
        detail_loader=detail_loader,
    )
    try:
        from contextlib import nullcontext
        from .token_ledger import background_tokens

        with background_tokens(token_config) if token_config is not None else nullcontext():
            app.run()
    finally:
        app.usage_screen.close()  # the checks of a closed screen end with their children (#375)
    return 0
