"""Durable model-route log, howhard decision correlation, and indexed TUI/CLI snapshot builder."""

from __future__ import annotations

from copy import deepcopy
from contextlib import ExitStack, nullcontext, suppress
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import heapq
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from typing import NamedTuple

from .adapters import get_adapter
from .config import load_config
from .files import (
    atomic_write, locked, parse_json, read_regular, read_stdin, repository_is_open, same_name_in_utf8, spool_root,
)
from .liveness import (
    capture_cli_attach_process,
    capture_process_identity,
    discover_owner_process,
    discover_owner_session,
    is_process_alive,
    is_same_process,
    is_this_process_or_ancestor,
)
from . import observations
from .observations import first_line as _first_line, label_hint, resolve_label
from .route_store import (
    RouteStoreError,
    AGENT_EVENT_FORMAT,
    CLOSE_STATUSES,
    DATABASE,
    ROUTE_ATTACH_FORMAT,
    ROUTE_CLOSE_FORMAT,
    ROUTE_ENDED_FORMAT,
    ROUTE_STALE_FORMAT,
    append_route_records,
    decision_summary,
    decision_summary_ex,
    howhard_payload_decisions,
    howhard_payload_task_type,
    indexed_store,
    list_summarize_decision,
    normalize_iso_utc,
    read_event_summaries,
    read_events,
    read_index_rows,
    read_state_facts,
    read_route_records,
    review_route_records,
    stored_decision_list_summaries,
    stored_decision_summaries,
    writable_store,
)
from .source_reads import SourceReads, appended_rows, db_change_stamp
from .state import StoreWriteError, check, claim, git_path, store_write_error
from .trust import ConfigApprovalError, git_fault, registered_store_usable, shell_quote, store_fault
from .usage import _now_utc, _usage_locked, reconcile_reservation_on_close_locked
from .validation import AgRouteError, effort_id, format_timestamp, number, registered_agents, text

SNAPSHOT_FORMAT = "agroute-snapshot-v1"
REPOS_FORMAT = "agroute-repositories-v1"
OBSERVED_STATUSES = frozenset({"clean", "loud", "silent", "interrupted"})
GRADED_OBSERVATION_OUTCOMES = frozenset({"clean", "loud", "silent"})
TERMINAL_ROUTE_STATUSES = frozenset(CLOSE_STATUSES)
# Fields loaded only when one route is opened (`agr show`, the detail view of `agr tui`).
DETAIL_FIELDS = ("invocation", "forecasts", "note", "task_text")

# One state for every agent (#353), in the order the states screen lists them. `derive_state` is the only
# place that chooses one; docs/reference.md states the order of its rules.
STATE_MEANINGS = {
    "planned": "a model was picked, no launch yet",
    "working": "busy now",
    "waiting": "stopped, continues when it gets a message",
    "unknown": "launched, but agr cannot see it",
    "finished": "the agent reported that it is done; no grade yet",
    "exited": "its process ended without an error; no grade yet",
    "failed": "its process ended with an error; no grade yet",
    "killed": "someone stopped it; no grade yet",
    "clean": "graded clean: done without rework or an escaped defect",
    "loud": "graded loud: needed caught rework or a retry",
    "silent": "graded silent: had an escaped defect",
    "interrupted": "graded interrupted: stopped for an operational reason, such as a usage limit",
    "ungraded": "closed on purpose without a grade",
    "switched": "the model was changed during the work",
    "abandoned": "it started, and the session that started it is gone without a grade",
    "called_off": "cancelled after it started",
    "cancelled": "cancelled before it started",
    "replaced": "another plan took its place before it started",
    "expired": "it never started, and the session that planned it is gone",
}
STATES = tuple(STATE_MEANINGS)
GRADES = ("clean", "loud", "silent", "interrupted")
CONTRADICTION_MEANINGS = {"cancelled_and_graded": "cancelled, yet its decision has a graded outcome"}
_END_REASONS = {
    "completed": "finished", "failed": "failed", "killed": "killed", "swarm_kill": "killed",
    "subagent_kill": "killed", "subagent_kill_all": "killed",
}
# The exit status of a stopped process: `-N` from `subprocess`, `128 + N` from a shell (HUP INT QUIT KILL TERM).
_STOPPED_EXIT_CODES = frozenset({-1, -2, -3, -9, -15, 129, 130, 131, 137, 143})
SESSION_END_SOURCE = "hook:SessionEnd"  # the end of an agent that the end of its session shows


def state_name(state: str) -> str:
    """The state as text: `called_off` reads `called off`."""
    return state.replace("_", " ")


def matches_state(row: dict, word: str) -> bool:
    """Whether `--state word` selects `row`: a state, a contradiction kind, or another status word."""
    name = word.lower().replace("-", "_")
    if name in STATE_MEANINGS:
        if name in GRADES and row.get("route_status") is None:
            return row.get("outcome") == name  # a graded howhard receipt that agr did not plan
        return row.get("state") == name
    if name in CONTRADICTION_MEANINGS:
        return name in (row.get("contradictions") or ())
    return word in (row.get("status"), row.get("route_status"), row.get("outcome"), row.get("run_state"))


def _end_evidence(reason, exit_code=None) -> tuple[bool, str]:
    """`(explained, state)` of one end. An unexplained end says only that the run is over."""
    if reason == "cli_exit" and exit_code is not None:
        if exit_code == 0:
            return True, "exited"
        return True, "killed" if exit_code in _STOPPED_EXIT_CODES else "failed"
    if reason == "owner_gone":
        return False, "abandoned"
    state = _END_REASONS.get(reason)
    return (True, state) if state else (False, "exited")


def derive_state(
    *, contradictions, busy: bool, grade: str | None, close_status: str | None, launched: bool, gone: bool,
    waiting: bool, ends,
) -> str | None:
    """The one state of a route agr planned, or `None` when its records contradict each other.

    The first rule that applies wins (docs/reference.md, "Agent states"). `grade` is the howhard outcome,
    `launched` says that a launch is on record, `gone` that the session that planned it is gone, and `ends`
    holds `(time, reason, exit code)` of every end of the run.
    """
    if contradictions:
        return None
    if busy:
        return "working"
    if grade:
        return grade
    if close_status == "done":
        return "ungraded"
    if close_status == "switched":
        return "switched" if launched else "replaced"
    if close_status == "cancelled":
        return "called_off" if launched else "cancelled"
    if gone:
        return "abandoned" if launched else "expired"
    if waiting:
        return "waiting"
    if ends:
        # The newest end that says what happened; an unexplained one only when there is no other.
        evidence = [(*_end_evidence(reason, code), _event_time(at)) for at, reason, code in ends]
        return max(evidence, key=lambda item: (item[0], item[2]))[1]
    return "unknown" if launched else "planned"

_JSON_CACHE: dict[str, tuple[int, int, object]] = {}
# `<howhard journal>` -> `((outcomes_rows, pending_rows), (all_obs, obs_by_decision, raw_obs, obs_by_id))`
_OBSERVATIONS: dict[str, tuple[tuple, tuple]] = {}


def _stat_key(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _read_cached_json(path: Path) -> dict | None:
    """Cache small registry documents; receipts use SQLite decision summaries."""
    key = str(path)
    sig = _stat_key(path)
    if sig is None:
        _JSON_CACHE.pop(key, None)
        return None
    cached = _JSON_CACHE.get(key)
    if cached is not None and cached[:2] == sig:
        return cached[2]  # type: ignore[return-value]
    try:
        data = parse_json(read_regular(path))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    _JSON_CACHE[key] = (*sig, data)
    return data


def _read_cached_jsonl(path: Path) -> list[dict]:
    key = str(path)
    sig = _stat_key(path)
    if sig is None:
        _JSON_CACHE.pop(key, None)
        return []
    cached = _JSON_CACHE.get(key)
    if cached is not None and cached[:2] == sig:
        return cached[2]  # type: ignore[return-value]
    rows: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    _JSON_CACHE[key] = (sig[0], sig[1], rows)
    return rows


def infer_agent_from_model(raw_model: str) -> tuple[str, str]:
    """Return (agent, bare_model) from either a provider-qualified or native model ID."""
    value = (raw_model or "").strip()
    valid = registered_agents()
    for sep in ("/", ":"):
        if sep in value:
            prefix, rest = value.split(sep, 1)
            if prefix in valid and rest:
                return prefix, rest
    for name in valid:
        if get_adapter(name).matches_model_hint(value):
            return name, value
    return "codex", value


@lru_cache(maxsize=65536)
def _normalized_time(raw: str) -> str:
    return normalize_iso_utc(raw)


def _normalize_iso_utc(raw: str | None) -> str:
    """`raw` as a UTC timestamp; the time now for a record that has none."""
    return _normalized_time(raw) if raw and isinstance(raw, str) else normalize_iso_utc(raw)


def _spool_dir() -> Path | None:
    if os.environ.get("AGROUTE_DISABLE_SPOOL"):
        return None
    return spool_root()


def register_repository(config) -> None:
    """Register a repository in the machine-local spool when not using an isolated state dir."""
    if getattr(config, "explicit_state", False):
        return
    spool = _spool_dir()
    if spool is None:
        return
    try:
        reg_path = spool / "repositories.json"
        repo_id = config.project_identity or config.capture_root.name
        entry = {
            "capture_root": str(config.capture_root),
            "state_root": str(config.state_root),
            "repository_id": repo_id,
        }
        cached = _read_cached_json(reg_path)
        if cached and isinstance(cached.get("repositories"), list):
            if any(
                isinstance(r, dict) and r.get("state_root") == entry["state_root"] and r == entry
                for r in cached["repositories"]
            ):
                return
        spool.mkdir(parents=True, exist_ok=True)
        lock_path = spool / "repositories.lock"
        with lock_path.open("a+b") as handle, locked(handle, lock_path):
            existing: list[dict] = []
            if reg_path.exists():
                try:
                    parsed = json.loads(reg_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("repositories"), list):
                        existing = [r for r in parsed["repositories"] if isinstance(r, dict)]
                except (OSError, ValueError):
                    existing = []
            by_state = {r.get("state_root"): r for r in existing if r.get("state_root")}
            if by_state.get(entry["state_root"]) != entry:
                by_state[entry["state_root"]] = entry
                ordered = sorted(by_state.values(), key=lambda r: str(r.get("capture_root", "")))
                atomic_write(
                    reg_path,
                    json.dumps({"format": REPOS_FORMAT, "repositories": ordered}, indent=2, sort_keys=True) + "\n",
                )
    except (OSError, AgRouteError):
        pass


def registered_repositories(config) -> list[dict]:
    """Return repositories to inspect (strictly current state_root when explicit_state is True)."""
    current_id = config.project_identity or config.capture_root.name
    current = {
        "capture_root": str(config.capture_root),
        "state_root": str(config.state_root),
        "repository_id": current_id,
    }
    if getattr(config, "explicit_state", False):
        return [current]
    register_repository(config)
    spool = _spool_dir()
    if spool is None:
        return [current]
    reg_path = spool / "repositories.json"
    data = _read_cached_json(reg_path)
    if not data or not isinstance(data.get("repositories"), list):
        return [current]
    by_state = {current["state_root"]: current}
    for item in data["repositories"]:
        if not isinstance(item, dict):
            continue
        sr = item.get("state_root")
        cr = item.get("capture_root")
        if not (isinstance(sr, str) and isinstance(cr, str) and same_name_in_utf8(sr + cr)):
            continue
        if repository_is_open(cr, sr) and registered_store_usable(cr, sr):
            by_state[sr] = {
                "capture_root": cr,
                "state_root": sr,
                "repository_id": str(item.get("repository_id") or Path(cr).name),
            }
    return list(by_state.values())


def stores_without_record(config) -> dict[str, str | None]:
    """The registered stores that `registered_repositories` leaves out until the user approves them, each with
    its `store_fault` or `git_fault`."""
    spool = None if getattr(config, "explicit_state", False) else _spool_dir()
    data = _read_cached_json(spool / "repositories.json") if spool is not None else None
    items = data.get("repositories") if data else None
    return {
        item["state_root"]: (
            store_fault(item["capture_root"], item["state_root"])
            or (git_fault(item["state_root"]) if Path(item["capture_root"]).is_dir() else None)
        )
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and isinstance(item.get("state_root"), str) and isinstance(item.get("capture_root"), str)
        and item["state_root"] != str(config.state_root)
        and same_name_in_utf8(item["state_root"] + item["capture_root"])
        and repository_is_open(item["capture_root"], item["state_root"])
        and not registered_store_usable(item["capture_root"], item["state_root"])
    }


def wrap_cli_exec_argv(config, route_id, worker_argv):
    """Wrap a worker command as `agr exec <route_id> -- <worker_argv...>` with the active config flags."""
    argv = ["agr", "exec"]
    if config.config_path is not None:
        argv.extend(["--config", str(config.config_path)])
    if config.explicit_state:
        argv.extend(["--state-dir", str(config.state_root)])
    if not config.include_user_config:
        argv.append("--no-user-config")
    return [*argv, route_id, "--", *worker_argv]


def build_worker_cli_invocation(
    config, agent: str, model: str, effort: str | None, *, prompt: str | None = None
) -> dict:
    """Build `agent`'s CLI worker command with the permissions configured under `[agents.<agent>]`."""
    spec = config.agents[agent]
    permissions = {
        name: spec[key]
        for name, key in (("permission_mode", "cli_permission_mode"), ("allowed_tools", "cli_allowed_tools"))
        if spec.get(key)
    }
    return get_adapter(agent).build_cli_invocation(model, effort, prompt=prompt, **permissions)


def build_continuation_invocation(
    config,
    route_id: str,
    *,
    host_agent: str,
    target_agent: str,
    model: str,
    effort: str | None,
    role: str,
    supports_effort: bool = True,
) -> tuple[dict, dict | None]:
    """Return the `(invocation, fallback)` that launches a `--switched-to` continuation route."""
    invocation_effort = effort if supports_effort else None
    if target_agent == host_agent:
        adapter = get_adapter(host_agent)
        invocation = adapter.build_native_invocation(model, invocation_effort, role=role)
        adapter.tag_native_invocation(invocation, route_id)
        cli_res = build_worker_cli_invocation(config, target_agent, model, invocation_effort)
        fallback = {
            "kind": "cli_command",
            "argv": wrap_cli_exec_argv(config, route_id, cli_res["argv"]),
            "worker_argv": list(cli_res["argv"]),
            "prompt_delivery": cli_res["prompt_delivery"],
            "output_capture_adapter": cli_res["capture_adapter"],
        }
        return invocation, fallback
    cli_res = build_worker_cli_invocation(config, target_agent, model, invocation_effort)
    return {
        "kind": "cli_command",
        "argv": wrap_cli_exec_argv(config, route_id, cli_res["argv"]),
        "worker_argv": list(cli_res["argv"]),
        "prompt_delivery": cli_res["prompt_delivery"],
        "output_capture_adapter": cli_res["capture_adapter"],
    }, None


def mint_route_id(
    evaluated_at: str,
    decision_id: str | None,
    host_agent: str,
    target_agent: str,
    model: str,
    effort: str | None,
    *,
    profile: str | None = None,
    meta: dict[str, str] | None = None,
    replaces: str | None = None,
) -> str:
    """Compute the deterministic `route-<12hex>` ID for a planned or switched route."""
    seed = f"{evaluated_at}:{decision_id or 'switched'}:{host_agent}:{target_agent}:{model}:{'' if effort is None else effort}"
    if profile:
        seed = f"{seed}:{profile}"
    if replaces:
        seed = f"{seed}:replaces:{replaces}"
    if meta:
        seed += ":meta:" + json.dumps(meta, sort_keys=True, separators=(",", ":"))
    return "route-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def record_plan_route(
    config,
    plan: dict,
    *,
    locked: bool = False,
    role: str | None = None,
    route_id: str | None = None,
    task_text: str | None = None,
    owner_process: dict | None = None,
    owner_session: dict | None = None,
    switched_from: str | None = None,
    close_record: dict | None = None,
    launch_link: dict | None = None,  # see `scanned_launch_link`, stored before `close_record`
    reservation_snapshot: bytes | None = None,
) -> str:
    """Persist an agr plan execution record (plus optional atomic close record) and return its route_id."""
    effective_from = switched_from if switched_from is not None else plan.get("switched_from")
    if route_id is None:
        route_id = mint_route_id(
            plan["evaluated_at"],
            plan["decision_id"],
            plan["host_agent"],
            plan["target_agent"],
            plan["resolved_target"]["model"],
            plan["resolved_target"]["effort"],
            profile=plan.get("profile"),
            meta=plan.get("meta"),
            replaces=effective_from if isinstance(effective_from, str) and effective_from else None,
        )
    record = {
        "format": "agroute-route-v1",
        "route_id": route_id,
        "created_at": plan["evaluated_at"],
        "repository": str(config.capture_root),
        "repository_id": config.project_identity or config.capture_root.name,
        "host_agent": plan["host_agent"],
        "target_agent": plan["target_agent"],
        "execution_mode": plan["execution_mode"],
        "decision_id": plan["decision_id"],
        "cap_met": plan.get("cap_met"),
        "needs_review": bool(plan.get("needs_review", False)),
        "host_affinity_applied": bool(plan.get("host_affinity_applied", False)),
        "host_affinity_detail": plan.get("host_affinity_detail"),
        "howhard_cell": deepcopy(plan["howhard_cell"]),
        "resolved_target": deepcopy(plan["resolved_target"]),
        "role": (
            role or plan["invocation"].get("parameters", {}).get("Role")
            or plan["invocation"].get("parameters", {}).get("description")
            or "Task Worker"
        ),
        "invocation": deepcopy(plan["invocation"]),
        "fallback": deepcopy(plan.get("fallback")),
        "feedback": deepcopy(plan["feedback"]),
    }
    if plan.get("meta"):
        record["meta"] = deepcopy(plan["meta"])
    if plan.get("profile") is not None:
        record["profile"] = plan["profile"]
    effective_owner = owner_process if owner_process is not None else plan.get("owner_process")
    if isinstance(effective_owner, dict):
        record["owner_process"] = deepcopy(effective_owner)
    effective_session = owner_session if owner_session is not None else plan.get("owner_session")
    if isinstance(effective_session, dict):
        record["owner_session"] = deepcopy(effective_session)
    if isinstance(effective_from, str) and effective_from:
        record["switched_from"] = effective_from
    if isinstance(task_text, str) and task_text.strip():
        record["task_text"] = task_text[:4000]
    if "credit_budget" in plan and plan["credit_budget"] is not None:
        record["credit_budget"] = deepcopy(plan["credit_budget"])
    if "needed_credit_usd" in plan and plan["needed_credit_usd"] is not None:
        record["needed_credit_usd"] = plan["needed_credit_usd"]
    for key in ("credit_p80_usd", "session_cost_usd", "cost_per_credit", "monthly_cost_usd", "weekly_cost_usd"):
        if plan.get(key) is not None:
            record[key] = plan[key]
    for key in ("rate_card", "usd_per_mtok"):
        if plan.get(key) is not None:
            record[key] = deepcopy(plan[key])
    batch = [item for item in (launch_link, close_record, record) if item is not None]
    with (nullcontext() if locked else _usage_locked(config)):
        claim(config)
        record["repository_id"] = config.project_identity or config.capture_root.name
        try:
            append_route_records(config.state_root, batch, reservation_snapshot=reservation_snapshot)
        except AgRouteError as exc:
            if isinstance(exc.__cause__, sqlite3.Error) or not writable_store(config.state_root):
                raise store_write_error(config, config.state_root / "routes.sqlite3", exc) from exc
            raise
    register_repository(config)
    return route_id


def _extract_forecasts(decision_doc: dict | None) -> list[dict]:
    if not isinstance(decision_doc, dict):
        return []
    if isinstance(decision_doc.get("forecasts"), list):
        return decision_doc["forecasts"]
    selection = decision_doc.get("selection")
    if isinstance(selection, dict) and isinstance(selection.get("cells"), list) and selection["cells"]:
        return [f for f in selection["cells"] if isinstance(f, dict)]
    semantic = decision_doc.get("semantic")
    if isinstance(semantic, dict):
        final = semantic.get("final")
        if isinstance(final, dict) and isinstance(final.get("forecasts"), list):
            return [f for f in final["forecasts"] if isinstance(f, dict)]
        worlds = semantic.get("worlds")
        if isinstance(worlds, dict) and isinstance(worlds.get("llm"), list):
            return [f for f in worlds["llm"] if isinstance(f, dict)]
    for key in ("candidates", "cells", "ranking"):
        if isinstance(decision_doc.get(key), list):
            return [f for f in decision_doc[key] if isinstance(f, dict)]
    return []


def _decision_selection_flag(decision_doc: dict | None, key: str, default=None):
    if not isinstance(decision_doc, dict):
        return default
    if decision_doc.get(key) is not None:
        return decision_doc[key]
    selection = decision_doc.get("selection")
    if isinstance(selection, dict) and selection.get(key) is not None:
        return selection[key]
    return default


def _chosen_selection_cell(decision_doc: dict | None, chosen: dict | None) -> dict | None:
    if not isinstance(decision_doc, dict) or not isinstance(chosen, dict):
        return None
    target_model = chosen.get("model")
    target_effort = chosen.get("effort")
    if not isinstance(target_model, str) or (target_effort is not None and not isinstance(target_effort, str)):
        return None
    selection = decision_doc.get("selection")
    panels = []
    if isinstance(selection, dict) and isinstance(selection.get("cells"), list):
        panels.append(selection["cells"])
    for key in ("cells", "candidates", "ranking"):
        if isinstance(decision_doc.get(key), list):
            panels.append(decision_doc[key])
    for panel in panels:
        for item in panel:
            if isinstance(item, dict) and item.get("model") == target_model and item.get("effort") == target_effort:
                return item
    return None


def _summarize_decision(document: dict) -> dict:
    """Keep only display metadata; never retain the multi-MB semantic payload."""
    scalar_fields = (
        "model", "family", "effort", "clean", "loud", "silent", "tokens", "seconds",
        "C_run", "session_cost_usd", "needed_credit_usd", "cost_per_credit", "J",
        "cap_met", "needs_review", "available_credit_usd", "credit_ok",
        "agent", "credit_p80_usd", "tier", "pi",
    )

    def cell_summary(cell):
        result = {key: cell[key] for key in scalar_fields
                  if isinstance(cell.get(key), (str, int, float, bool))}
        if "effort" in cell and cell["effort"] is None:
            result["effort"] = None
        for key in ("P_clean", "P_loud", "P_silent", "credit_budget"):
            value = cell.get(key)
            if isinstance(value, dict):
                result[key] = {k: v for k, v in value.items() if isinstance(v, (int, float, bool))}
        return result

    chosen = document.get("chosen")
    chosen = chosen if isinstance(chosen, dict) else {}
    chosen_cell = _chosen_selection_cell(document, chosen)
    context = document.get("context")
    task_text = context.get("task_text") if isinstance(context, dict) else None
    summary = {
        "task_type": document.get("task_type"),
        "risk_class": document.get("risk_class"),
        "cap_met": _decision_selection_flag(document, "cap_met"),
        "needs_review": _decision_selection_flag(document, "needs_review", False),
        "chosen": cell_summary(chosen),
        "context": {"task_text": task_text[:4000] if isinstance(task_text, str) else None},
        "cells": [cell_summary(chosen_cell)] if chosen_cell is not None else [],
        "forecasts": [cell_summary(cell) for cell in _extract_forecasts(document)[:8]],
    }
    if isinstance(document.get("host"), str):
        summary["host"] = document["host"]
    return summary


def _load_howhard_observations(
    hh_root: Path, store_db: Path | None = None
) -> tuple[list[dict], dict[str, dict], list[dict], dict[str, dict]]:
    """Folded observations from the typed observation index: `(all, by_decision, standalone_raw, by_id)`.

    Rows carry `[file, offset, length]` pointers instead of `task_text` and `note` strings.
    """
    files = tuple(observations.file_rows(hh_root / name, store_db) for name in observations.FILES)
    held = _OBSERVATIONS.get(str(hh_root))
    if held is not None and all(was is now for was, now in zip(held[0], files)):
        return held[1]
    result = _fold_observations([row for rows in files for row in rows])
    _OBSERVATIONS[str(hh_root)] = (files, result)
    return result


def _fold_observations(entries: list[dict]) -> tuple[list[dict], dict[str, dict], list[dict], dict[str, dict]]:
    if not entries:
        return [], {}, [], {}
    by_id: dict[str, dict] = {}
    root_of: dict[str, str] = {}  # each row's id -> the id of the first row of its amends chain
    ordered_ids: dict[str, None] = {}
    for item in observations.applied_order(entries):
        obs_id = item.get("id")
        if not isinstance(obs_id, str) or not obs_id:
            continue
        amends = item.get("amends")
        root = root_of.get(amends) if isinstance(amends, str) else None
        if root is not None:
            prior = by_id[root]
            merged = dict(prior)
            if prior.get("outcome") in OBSERVED_STATUSES:  # a correction does not grade the run again
                merged["graded_at"] = prior.get("graded_at") or prior.get("observed_at")
            for field in ("outcome", "cause", "note", "observed_at"):
                if field in item:
                    merged[field] = item[field]
            for field in ("tokens", "seconds", "cost_usd", "credit_usd", "needed_credit_usd"):
                if item.get(field) is not None:
                    merged[field] = item[field]
            corr = item.get("measurement_corrections")
            if isinstance(corr, dict):
                for field in ("tokens", "seconds", "cost_usd", "credit_usd", "needed_credit_usd"):
                    if field in corr:
                        merged[field] = corr[field]
            if not merged.get("decision_id") and prior.get("decision_id"):
                merged["decision_id"] = prior["decision_id"]
            by_id[root] = merged
            root_of[obs_id] = root
        else:
            by_id[obs_id] = item
            root_of[obs_id] = obs_id
            ordered_ids[obs_id] = None

    folded = [by_id[key] for key in ordered_ids]
    obs_by_decision: dict[str, dict] = {}
    raw_observations: list[dict] = []
    for row in folded:
        decision_id = row.get("decision_id")
        if isinstance(decision_id, str) and decision_id:
            obs_by_decision[decision_id] = row
        else:
            raw_observations.append(row)
    observations_by_id = {row["id"]: row for row in folded}
    return folded, obs_by_decision, raw_observations, observations_by_id


def _resolve_howhard_root(capture_root: Path, state_root: Path) -> Path | None:
    for cand in (state_root.parent / "howhard", capture_root / ".git" / "howhard", capture_root / ".howhard"):
        if cand.is_dir():
            return cand
    return None


def _observation_root(capture_root: Path, store_root: Path | None) -> Path | None:
    """Use the checkout's common howhard journal even with a separate route store."""
    git_dir = capture_root / ".git"
    if git_dir.is_file():
        common = git_path(capture_root, "--git-common-dir")
        if common is not None and (common / "howhard").is_dir():
            return common / "howhard"
    return store_root


def _escape_like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _resolve_plan_route_events(
    state_root: Path, needle: str, *, action: str
) -> tuple[dict, dict | None, dict | None, dict | None, list[dict]]:
    """Locate one planned route by exact ID or unique prefix via `indexed_store` and decode only its events.

    Returns its plan, close record, latest owner process and session, and every attach record with a worker.
    """
    routes_path = state_root / DATABASE
    with indexed_store(state_root) as db:
        if db is None:
            raise AgRouteError(f"{action}: unknown planned route '{needle}' in {routes_path}")
        exact = db.execute(
            "SELECT DISTINCT route_id FROM indexed WHERE kind='plan' AND route_id=?",
            (needle,),
        ).fetchall()
        if exact:
            resolved_id = exact[0][0]
        else:
            matches = [
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT route_id FROM indexed WHERE kind='plan' AND route_id LIKE ? ESCAPE '\\'",
                    (_escape_like(needle) + "%",),
                ).fetchall()
                if isinstance(row[0], str) and row[0].startswith(needle)
            ]
            if len(matches) == 1:
                resolved_id = matches[0]
            elif len(matches) > 1:
                raise AgRouteError(f"{action}: route prefix '{needle}' is ambiguous ({len(matches)} matches)")
            else:
                raise AgRouteError(f"{action}: unknown planned route '{needle}' in {routes_path}")
        seqs = [
            seq
            for (seq,) in db.execute(
                "SELECT sequence FROM indexed WHERE route_id=? ORDER BY sequence",
                (resolved_id,),
            ).fetchall()
        ]
        events = read_events(db, seqs)

    target_rec: dict | None = None
    close_rec: dict | None = None
    owner_proc: dict | None = None
    owner_sess: dict | None = None
    workers: list[dict] = []
    for seq in seqs:
        rec = events.get(seq)
        if rec is None:
            continue
        fmt = rec.get("format")
        if fmt == ROUTE_CLOSE_FORMAT:
            if rec.get("close_status") in CLOSE_STATUSES:
                close_rec = rec
        elif fmt == ROUTE_ATTACH_FORMAT:
            if isinstance(rec.get("owner_process"), dict):
                owner_proc = rec["owner_process"]
            if isinstance(rec.get("owner_session"), dict):
                owner_sess = rec["owner_session"]
            if isinstance(rec.get("worker_process"), dict):
                workers.append(rec)
        elif fmt not in (ROUTE_ENDED_FORMAT, ROUTE_STALE_FORMAT, AGENT_EVENT_FORMAT):
            target_rec = rec
    if target_rec is None:
        raise AgRouteError(f"{action}: unknown planned route '{needle}' in {routes_path}")
    return target_rec, close_rec, owner_proc, owner_sess, workers


def _route_contradictions(route_status: str | None, outcome: str | None) -> list[str]:
    """Contradiction kinds visible on a route row (`cancelled_and_graded` when cancelled yet graded)."""
    if route_status == "cancelled" and outcome in GRADED_OBSERVATION_OUTCOMES:
        return ["cancelled_and_graded"]
    return []


def format_close_command(
    route_id: str,
    *,
    status: str,
    state_root: Path | str | None = None,
    repository: Path | str | None = None,
    superseded_by: str | None = None,
    obs: str | None = None,
) -> str:
    """Format a complete, shell-quoted `agr close` command (including `--state-dir` and `cd`)."""
    parts = ["agr", "close", shell_quote(str(route_id)), "--status", shell_quote(str(status))]
    if obs is not None:
        parts.extend(["--obs", shell_quote(str(obs))])
    if superseded_by is not None:
        val = str(superseded_by)
        parts.extend(["--superseded-by", val if (val.startswith("<") and val.endswith(">")) else shell_quote(val)])
    if state_root is not None:
        parts.extend(["--state-dir", shell_quote(str(state_root))])
    cmd = " ".join(parts)
    if repository is not None:
        return f"(cd {shell_quote(str(repository))} && {cmd})"
    return cmd


def _cancelled_route_in_store(state_root: Path, decision_id: str, *, nonblocking: bool = False) -> str | None:
    """Return a cancelled route ID for `decision_id` in `state_root`, or `None`."""
    try:
        with indexed_store(state_root, write=not nonblocking, wait=0.0 if nonblocking else 30) as db:
            if db is None:
                return None
            plan_rows = db.execute(
                "SELECT DISTINCT route_id FROM indexed WHERE kind='plan' AND decision_id=?",
                (decision_id,),
            ).fetchall()
            route_ids = [r[0] for r in plan_rows if isinstance(r[0], str) and r[0]]
            if not route_ids:
                return None
            seqs: list[int] = []
            for start in range(0, len(route_ids), 500):
                batch = route_ids[start : start + 500]
                placeholders = ", ".join("?" for _ in batch)
                seqs.extend(
                    row[0]
                    for row in db.execute(
                        f"SELECT sequence FROM indexed WHERE kind='close' AND route_id IN ({placeholders})",
                        tuple(batch),
                    ).fetchall()
                )
            if not seqs:
                return None
            seqs.sort()
            events = read_events(db, seqs)
    except (AgRouteError, sqlite3.Error, OSError):
        if not nonblocking:
            raise
        return None
    close_by_id: dict[str, str] = {}
    for seq in seqs:
        rec = events.get(seq)
        if rec is None:
            continue
        rid = rec.get("route_id")
        c_status = rec.get("close_status")
        if isinstance(rid, str) and rid and c_status in CLOSE_STATUSES:
            close_by_id[rid] = str(c_status)
    for rid in route_ids:
        if close_by_id.get(rid) == "cancelled":
            return rid
    return None


def cancelled_route_in_own_store(config, decision_id: str) -> str | None:
    """Return a cancelled route ID for `decision_id` in `config.state_root`, or `None`."""
    return _cancelled_route_in_store(config.state_root, decision_id)


def cancelled_route_in_other_stores(config, decision_id: str) -> tuple[Path, Path, str] | None:
    """Return `(capture_root, state_root, route_id)` if another registered store holds a cancelled route
    for `decision_id`, skipping busy, damaged, missing, or unreadable stores without waiting or writing."""
    if getattr(config, "explicit_state", False):
        return None
    for repo in registered_repositories(config):
        sr = Path(repo["state_root"])
        if sr == config.state_root:
            continue
        rid = _cancelled_route_in_store(sr, decision_id, nonblocking=True)
        if rid is not None:
            return Path(repo["capture_root"]), sr, rid
    return None


def _launched(*, settled: bool, stored: bool, linked: bool) -> bool:
    """Whether a launch is on record, the same for every read (#353).

    A bounded read derives a route that a close or the end of its session settled without a runtime scan,
    so only stored records count for such a route; `scanned_launch_link` stores what only the scan shows.
    """
    return stored or (linked and not settled)


def scanned_launch_link(
    capture_root: Path, state_root: Path, repository_id: str, route_id: str, at: str, route: dict | None = None,
) -> dict | None:
    """The attach record that keeps the link to an agent that only the runtime scan shows, or `None`.

    Store it before the record that settles the route (`_launched`). `route` is its row if one is at hand.
    """
    if _route_has_launch_evidence(state_root, route_id):
        return None
    if route is None:
        route = next(iter(load_hook_routes(
            capture_root, state_root, repository_id, route_ids={route_id}, open_only=False, need_observations=False,
        )), {})
    if not route.get("agent_id"):
        return None
    return {"format": ROUTE_ATTACH_FORMAT, "route_id": route_id, "attached_at": at, "subagent_id": route["agent_id"]}


def _route_has_launch_evidence(state_root: Path, route_id: str) -> bool:
    """Whether `route_id` has an attached worker, subagent, or native agent event in `state_root`."""
    with indexed_store(state_root) as db:
        if db is None:
            return False
        seqs = [
            row[0]
            for row in db.execute(
                "SELECT sequence FROM indexed WHERE kind IN ('attach', 'agent') AND route_id=? ORDER BY sequence",
                (route_id,),
            ).fetchall()
        ]
        if not seqs:
            return False
        events = read_events(db, seqs)
    for seq in seqs:
        rec = events.get(seq)
        if rec is None:
            continue
        fmt = rec.get("format")
        if fmt == AGENT_EVENT_FORMAT:
            return True
        if fmt == ROUTE_ATTACH_FORMAT and (
            isinstance(rec.get("worker_process"), dict)
            or (isinstance(rec.get("subagent_id"), str) and rec["subagent_id"].strip())
            or (isinstance(rec.get("worker_name"), str) and rec["worker_name"].strip())
        ):
            return True
    return False


def resolve_open_plan_route(state_root: Path, identifier: str, *, action: str) -> dict:
    """Resolve an unclosed planned route with its latest owner process by ID or unique prefix."""
    needle = text(identifier, "route_id", max_length=128).strip()
    target_rec, existing_close, owner_proc, owner_sess, _ = _resolve_plan_route_events(
        state_root, needle, action=action
    )
    resolved_id = target_rec["route_id"]
    if existing_close is not None:
        raise AgRouteError(
            f"{action}: route '{resolved_id}' is already closed ({existing_close['close_status']})"
        )
    resolved = dict(target_rec)
    if owner_proc is not None:
        resolved["owner_process"] = owner_proc
    if owner_sess is not None:
        resolved["owner_session"] = owner_sess
    return resolved


def refuse_second_worker(state_root: Path, route_id: str, *, action: str = "exec") -> None:
    """Stop when a worker of the route still runs, also one whose `agr exec` was killed.

    Only `agr exec` and `agr attach` mark their records. The hook guesses its worker, and an unmarked record
    of an earlier version can be such a guess. `agr attach` can name the shell that runs this command.
    """
    for record in _resolve_plan_route_events(state_root, route_id, action=action)[4]:
        worker, source = record["worker_process"], record.get("recorded_by")
        if source in ("exec", "attach") and is_same_process(worker) and not (
                source == "attach" and is_this_process_or_ancestor(worker)):
            raise AgRouteError(f"{action}: route '{route_id}' already has a running worker (process {worker['pid']}); "
                               "wait until it ends or stop it")


def _exec_adapter_host(command: list[str]) -> str | None:
    base = Path(command[0]).name
    for name in registered_agents():
        if get_adapter(name).cli_binary == base:
            return name
    return None


def stored_command(plan: dict) -> list[str]:
    """The worker command that `agr exec` runs for a planned route, or an empty list."""
    from .exec_channel import command_words

    invocation, fallback = (part if isinstance(part, dict) else {} for part in (plan.get("invocation"), plan.get("fallback")))
    command = invocation.get("worker_argv") or fallback.get("worker_argv")
    if command:
        return command_words(command, plan.get("route_id"))
    if invocation.get("argv"):
        legacy = command_words(invocation["argv"], plan.get("route_id"))
        if Path(legacy[0]).name not in ("agr", "agroute"):
            return legacy
    return []


def review_stored_commands(state_root: Path):
    """Yield every command that `agr exec` and resumed turns could run from a store, read as they read it.

    Runs and changes nothing. Raises when a part cannot be read, or holds what agroute never stores.
    """
    from . import exec_channel as xc

    turns = state_root / "exec"
    for directory in (state_root, turns):
        for entry in sorted(directory.iterdir()) if directory.is_dir() else ():
            mode = (entry.stat() if entry.name == "store.json" else entry.lstat()).st_mode  # it holds no command
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or (directory == turns and stat.S_ISSOCK(mode))):
                raise AgRouteError(f"{entry} is not a regular file")
    records, unreadable = review_route_records(state_root)
    for record in records:
        command = stored_command(record)
        if command:
            yield {"route_id": record.get("route_id"), "command": command}
    for entry in sorted(turns.iterdir()) if turns.is_dir() else ():
        if entry.name.lower().endswith(".json"):
            meta = xc.load_channel_meta(state_root, entry.name[:-len(".json")])
            if meta is None:
                raise AgRouteError(f"{entry} cannot be read")
            stored = xc.resume_target(meta)
            if stored is not None:
                yield {"route_id": entry.name[:-len(".json")], "resumed": True, **stored}
    if unreadable:
        raise AgRouteError(f"{state_root / DATABASE} holds {unreadable} records that cannot be read")


def exec_plan_route(config, identifier, worker_argv=None, *, cwd=None, output_file=None,
                    stderr_file=None, stdin=None, stdout=None, stderr=None, now=None,
                    no_channel=False, resume=False) -> int:
    """Run one CLI turn and persist its exact process and exit in the route store."""
    from . import exec_channel as xc

    check(config)
    target = resolve_open_plan_route(config.state_root, identifier, action="exec")
    route_id = target["route_id"]
    prompt = None
    append = False
    if resume:
        meta = xc.load_channel_meta(config.state_root, route_id)
        stored = xc.resume_target(meta)
        if stored is None:
            raise AgRouteError(f"exec: route '{route_id}' has no resumable agr exec session")
        command, cwd = stored["command"], stored["cwd"]
        output_file, stderr_file = stored["output_file"], stored["stderr_file"]
        prompt = read_stdin("exec", stdin) or ""
        if not prompt.strip():
            raise AgRouteError("exec: --resume needs the message on stdin")
        append = True
        stdin = None
    else:
        command = list(worker_argv or [])
        if command[:1] == ["--"]:
            command.pop(0)
        if not command:
            command = stored_command(target)
    if not command:
        raise AgRouteError(f"exec: route '{route_id}' has no CLI worker command")
    prefix = command[:command.index("--")] if "--" in command else command
    if Path(command[0]).name in ("agr", "agroute") and "exec" in prefix[1:]:
        after_exec = prefix[prefix.index("exec", 1) + 1:]
        if any(token.startswith("route-") and route_id.startswith(token) for token in after_exec):
            raise AgRouteError("exec: refusing recursive agr exec command")

    host = _exec_adapter_host(command)
    channel, reason = None, "disabled by --no-channel" if no_channel else None
    if host is None and not no_channel:
        reason = f"{Path(command[0]).name!r} is not a known host CLI"
    if host is not None and not no_channel:
        resume_session = meta["session_id"] if resume else None
        adapter = get_adapter(host)
        channel, reason = adapter.exec_channel(command, prompt=prompt, resume_session=resume_session)
        if channel is None and reason == xc.NO_PROMPT and stdin is None:
            piped = xc.read_stdin_prompt()
            if piped is not None:
                channel, reason = adapter.exec_channel(command, prompt=piped)
    if channel is not None and cwd:
        channel.options["base_dir"] = str(cwd)
    if resume and channel is None:
        raise AgRouteError(f"exec: cannot resume route '{route_id}': {reason}")
    session = None if target.get("owner_session") else discover_owner_session(target["host_agent"])
    _, socket_path = xc.channel_paths(config.state_root, route_id)
    channel_meta = xc.new_channel_meta(
        route_id, host or Path(command[0]).name, command, cwd=cwd, output_file=output_file,
        stderr_file=stderr_file, socket_path=socket_path if channel is not None else None,
        steerable=channel is not None and socket_path is not None,
        reason=reason,
        session_id=meta.get("session_id") if resume else None,
    )
    if channel is not None and socket_path is None:
        channel_meta["reason"] = "no control socket path fits (set XDG_RUNTIME_DIR)"

    with ExitStack() as outputs, ExitStack() as files:  # the outputs close last: the supervisor writes to them
        def destination(path):
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            return outputs.enter_context(path.open("ab" if append else "wb"))

        def destination_that_waits(path):
            """Open a pipe or device. A file is opened later, because opening it creates or empties it."""
            return destination(path) if path is not None and Path(path).exists() and not Path(path).is_file() else None

        def say(text) -> None:
            with suppress(OSError, ValueError):  # nobody may read standard error any more
                print(f"agroute: exec: {text}", file=sys.stderr)

        def discard(path) -> None:
            with suppress(OSError):  # usually already renamed
                path.unlink()

        def kept_running(record, *args) -> bool:
            """Store something about the worker. A store that fails now is no reason to stop it."""
            try:
                record(config.state_root, *args)
                return True
            except (AgRouteError, OSError) as exc:
                say(f"route {route_id} goes on, but its state was not stored: {exc}")
                return False

        def record_session(session_id):
            channel_meta["session_id"] = session_id
            kept_running(xc.write_channel_meta, route_id, channel_meta)

        supervisor, proc, returncode = None, None, None
        prior_handlers, unstored = {}, []
        started = time.monotonic()
        try:
            refuse_second_worker(config.state_root, route_id)  # before waiting for the reader of a pipe
            try:  # not while the lock is held: opening a named pipe waits for its reader
                child_stdout, child_stderr = destination_that_waits(output_file), destination_that_waits(stderr_file)
            except OSError as exc:
                raise AgRouteError(f"exec: failed to launch {command[0]!r}: {exc}") from exc
            # The lock and the claim come first: when they fail, no worker has started.
            with _usage_locked(config):
                refuse_second_worker(config.state_root, route_id)  # again: one may have started since
                claim(config)
                try:
                    # Written before the worker starts, so that no worker starts without one, but in its place only
                    # after that: until then `agr send` must not take this process for one with a worker.
                    prepared, record = xc.prepare_channel_meta(config.state_root, route_id, channel_meta)
                    files.callback(discard, prepared)
                    if channel is not None:
                        supervisor = xc.ExecSupervisor(
                            channel, None, None, socket_path if channel_meta["steerable"] else None,
                        )
                        supervisor.bind_socket()
                        files.callback(supervisor.shutdown)
                    # Only now is it certain that no other `agr exec` of this route writes to these files.
                    if child_stdout is None:
                        child_stdout = destination(output_file) if output_file is not None else stdout
                    if child_stderr is None:
                        child_stderr = destination(stderr_file) if stderr_file is not None else stderr
                    if None not in (output_file, stderr_file) and os.path.sameopenfile(
                            child_stdout.fileno(), child_stderr.fileno()):
                        child_stderr = child_stdout  # one position in the file, so that neither overwrites the other
                    if supervisor is not None:
                        supervisor.output = child_stdout
                        proc = subprocess.Popen(channel.argv, cwd=cwd, stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=child_stderr)
                        supervisor.proc = proc
                    else:
                        proc = subprocess.Popen(command, cwd=cwd, stdin=stdin, stdout=child_stdout, stderr=child_stderr)
                except OSError as exc:
                    raise AgRouteError(f"exec: failed to launch {command[0]!r}: {exc}") from exc
                started = time.monotonic()
                attach = {
                    "format": ROUTE_ATTACH_FORMAT,
                    "route_id": route_id,
                    "attached_at": format_timestamp(_now_utc(now)),
                    "recorded_by": "exec",
                    "worker_process": capture_process_identity(proc.pid) or {
                        "pid": proc.pid, "start_token": None, "boot_id": None,
                    },
                }
                if session is not None:
                    attach["owner_session"] = session
                kept_running(lambda _: os.replace(prepared, record))
                if not kept_running(append_route_records, [attach]):
                    unstored.append(attach)

            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGINT, signal.SIGTERM):
                    prior_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, lambda received, frame: proc.send_signal(received) if proc.poll() is None else None)
            if supervisor is not None:
                supervisor.on_session = record_session
                supervisor.start()
                returncode = supervisor.wait()
            else:
                proc.wait()
        finally:
            for sig, handler in prior_handlers.items():
                signal.signal(sig, handler)
            if proc is not None:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait()
                if returncode is None:
                    returncode = proc.returncode
                unstored.append({
                    "format": ROUTE_ENDED_FORMAT,
                    "route_id": route_id,
                    "ended_at": format_timestamp(_now_utc()),
                    "reason": "cli_exit",
                    "exit_code": returncode,
                    "seconds": round(time.monotonic() - started, 6),
                })
                try:
                    with _usage_locked(config):
                        claim(config)
                        append_route_records(config.state_root, unstored)
                except (AgRouteError, OSError) as exc:
                    say(f"the worker of route {route_id} ended with exit code {returncode}, but that was not stored: {exc}")
    return returncode


def send_route_message(config, identifier, message, *, exec_args=()) -> dict:
    """Deliver a user message to a route's live `agr exec` worker, or resume its finished session."""
    from .exec_channel import deliver

    if not isinstance(message, str) or not message.strip():
        raise AgRouteError("send: message must be non-empty text")
    check(config)
    target = resolve_open_plan_route(config.state_root, identifier, action="send")
    return deliver(config, target, "send", message,
                   exec_command=[sys.executable, "-m", "agroute"], exec_args=list(exec_args))


def interrupt_route(config, identifier) -> dict:
    """Stop the current turn of a route's live `agr exec` worker."""
    from .exec_channel import deliver

    check(config)
    target = resolve_open_plan_route(config.state_root, identifier, action="interrupt")
    return deliver(config, target, "interrupt", None, exec_command=[])


def attach_plan_route(
    config,
    identifier: str,
    pid: int | None = None,
    *,
    owner_pid: int | None = None,
    worker_pid: int | None = None,
    session_id: str | None = None,
    host: str | None = None,
    now=None,
) -> dict:
    """Bind a live OS process identity and/or conversation session onto an active planned route."""
    if pid is not None and owner_pid is not None:
        raise AgRouteError("attach: --pid and --owner-pid are mutually exclusive")
    if pid is None and owner_pid is None and worker_pid is None and session_id is None:
        raise AgRouteError("attach: pass --pid, --owner-pid, --worker-pid, and/or --session-id")
    detect_worker = pid is not None and worker_pid is None
    owner_pid = owner_pid if owner_pid is not None else pid
    for label, process_pid in (("pid", owner_pid), ("worker pid", worker_pid)):
        if process_pid is not None and (isinstance(process_pid, bool) or not isinstance(process_pid, int) or process_pid <= 0):
            raise AgRouteError(f"attach: {label} must be a positive integer")
    sess_obj: dict | None = None
    if session_id is not None:
        sess_txt = text(session_id, "session_id", max_length=256).strip()
        if not sess_txt or any(ord(ch) < 32 for ch in sess_txt):
            raise AgRouteError("attach: session_id must be non-empty printable text")
        valid = registered_agents()
        sess_host = host if host in valid else config.default_host
        sess_obj = {"host": sess_host, "session_id": sess_txt}
    attached_iso = format_timestamp(_now_utc(now))
    with _usage_locked(config):
        claim(config)
        target_rec = resolve_open_plan_route(config.state_root, identifier, action="attach")
        if sess_obj is not None and host is None and target_rec.get("host_agent") in registered_agents():
            sess_obj["host"] = target_rec["host_agent"]
        attach_record: dict = {
            "format": ROUTE_ATTACH_FORMAT,
            "route_id": target_rec["route_id"],
            "attached_at": attached_iso,
        }
        if owner_pid is not None:
            if detect_worker:
                prior_owner = target_rec.get("owner_process") if target_rec.get("execution_mode") == "cli" else None
                identity, is_worker = capture_cli_attach_process(owner_pid, owner_process=prior_owner)
            else:
                identity, is_worker = capture_process_identity(owner_pid), False
            if identity is None:
                raise AgRouteError(f"attach: pid {owner_pid} is not a running process")
            attach_record["worker_process" if is_worker else "owner_process"] = identity
        if worker_pid is not None:
            worker_identity = capture_process_identity(worker_pid)
            if worker_identity is None:
                raise AgRouteError(f"attach: worker pid {worker_pid} is not a running process")
            attach_record["worker_process"] = worker_identity
        if "worker_process" in attach_record:
            attach_record["recorded_by"] = "attach"
        if sess_obj is not None:
            attach_record["owner_session"] = sess_obj
        append_route_records(config.state_root, [attach_record])
    register_repository(config)
    return deepcopy(attach_record)


def close_plan_route(
    config,
    identifier: str,
    *,
    status: str | None = None,
    obs: str | None = None,
    howhard_state_dir: str | None = None,
    switched_from: str | None = None,
    superseded_by: str | None = None,
    switched_to: str | None = None,
    effort: str | None = None,
    no_effort: bool = False,
    tokens: int | None = None,
    seconds: float | None = None,
    credit_usd: float | None = None,
    note: str | None = None,
    now=None,
) -> dict:
    """Append an `agroute-route-close-v1` record (and optional switched continuation route) in `routes.sqlite3`."""
    needle = text(identifier, "route_id", max_length=128).strip()
    if status is None:
        close_status = "switched" if (switched_to is not None or superseded_by is not None) else "done"
    else:
        close_status = text(status, "status", label=True, max_length=32)
    if close_status not in CLOSE_STATUSES:
        raise AgRouteError(f"close: status must be one of {list(CLOSE_STATUSES)}, got {close_status!r}")

    obs_id = text(obs, "obs", max_length=256).strip() if obs is not None else None
    if obs_id is not None and close_status == "cancelled":
        raise AgRouteError("close: --obs cannot be combined with --status cancelled")
    if switched_to is not None and close_status != "switched":
        raise AgRouteError("close: --switched-to requires --status switched (or omitted --status)")

    from_id = text(switched_from, "switched_from", max_length=128).strip() if switched_from is not None else None
    sup_id = text(superseded_by, "superseded_by", max_length=128).strip() if superseded_by is not None else None
    note_txt = text(note, "note", max_length=2000) if note is not None else None

    if tokens is not None:
        if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 0:
            raise AgRouteError("close: tokens must be a non-negative integer")
    sec_val = float(number(seconds, "seconds", nonnegative=True)) if seconds is not None else None
    cred_val = float(number(credit_usd, "credit_usd", nonnegative=True)) if credit_usd is not None else None

    now_dt = _now_utc(now)
    closed_iso = format_timestamp(now_dt)
    target_rec, existing_close, attach_owner, attach_sess, _ = _resolve_plan_route_events(
        config.state_root, needle, action="close"
    )
    resolved_route_id = target_rec["route_id"]

    linked_obs_credit: float | None = None
    linked_observation: dict | None = None
    hh_root: Path | None = None
    if howhard_state_dir is not None and obs_id is None:
        raise AgRouteError("close: --howhard-state-dir requires --obs")
    if obs_id is not None:
        if howhard_state_dir is None:
            hh_root = _observation_root(config.capture_root, _resolve_howhard_root(config.capture_root, config.state_root))
            store_db = config.state_root / DATABASE if (config.state_root / DATABASE).is_file() else None
        else:
            hh_root = Path(howhard_state_dir)
            store_db = None
        if hh_root is None:
            raise AgRouteError(f"close: howhard store not found while looking up --obs '{obs_id}'")
        _, _, _, obs_by_id = _load_howhard_observations(hh_root, store_db)
        linked_observation = obs_by_id.get(obs_id)
        if linked_observation is None:
            raise AgRouteError(f"close: unknown howhard observation '{obs_id}'")
        if linked_observation.get("decision_id") not in (None, target_rec.get("decision_id")):
            raise AgRouteError(f"close: observation '{obs_id}' belongs to another decision")
        for k in ("needed_credit_usd", "credit_usd", "cost_usd"):
            if type(linked_observation.get(k)) in (int, float):
                linked_obs_credit = float(linked_observation[k])
                break

    if no_effort and effort is not None:
        raise AgRouteError("close: --effort cannot be combined with --no-effort")

    continuation_record: dict | None = None
    cont_invocation: dict | None = None
    continuation_route_id: str | None = None
    price_warning: str | None = None
    if switched_to is not None:
        raw_sw = text(switched_to, "switched_to", max_length=200).strip()
        if "/" in raw_sw or ":" in raw_sw:
            sep = "/" if "/" in raw_sw else ":"
            prefix, rest = raw_sw.split(sep, 1)
            if prefix not in registered_agents() or not rest.strip():
                raise AgRouteError(f"close: invalid --switched-to model '{raw_sw}'")
            cont_agent, cont_model = prefix, rest.strip()
        else:
            cont_agent, cont_model = infer_agent_from_model(raw_sw)
        prev_target = target_rec.get("resolved_target") or {}
        if no_effort:
            cont_effort: str | None = None
        elif effort is not None:
            cont_effort = effort_id(effort, "effort")
        elif "effort" in prev_target and (
            prev_target["effort"] is None
            or (isinstance(prev_target["effort"], str) and prev_target["effort"].strip())
        ):
            cont_effort = prev_target["effort"]
        else:
            cont_effort = "high"
        host_agent = str(target_rec.get("host_agent") or "agy")
        cont_mode = "native" if cont_agent == host_agent else "cli"
        continuation_route_id = mint_route_id(
            closed_iso,
            f"switch:{resolved_route_id}",
            host_agent,
            cont_agent,
            cont_model,
            cont_effort,
        )
        sup_id = continuation_route_id
        qualified_cont = f"{cont_agent}{config.namespace_separator}{cont_model}"
        configured_cell = next(
            (
                c
                for c in config.agents[cont_agent][f"{cont_mode}_candidates"]
                if c["model"] == cont_model and c["effort"] == cont_effort
            ),
            {"model": cont_model, "effort": cont_effort},
        )
        from .price_store import planned_cell_price

        price_fields, price_warning = planned_cell_price(
            config, cont_agent, configured_cell, cont_mode, qualified_cont, now_dt
        )
        cont_invocation, cont_fallback = build_continuation_invocation(
            config,
            continuation_route_id,
            host_agent=host_agent,
            target_agent=cont_agent,
            model=cont_model,
            effort=cont_effort,
            role=str(target_rec.get("role") or "Task Worker"),
            supports_effort=configured_cell.get("supports_effort") is not False,
        )
        continuation_record = {
            "format": "agroute-route-v1",
            "route_id": continuation_route_id,
            "created_at": closed_iso,
            "repository": str(target_rec.get("repository") or config.capture_root),
            "repository_id": config.project_identity or config.capture_root.name,
            "host_agent": host_agent,
            "target_agent": cont_agent,
            "execution_mode": cont_mode,
            "decision_id": None,
            "switched_from": resolved_route_id,
            "cap_met": None,
            "needs_review": bool(target_rec.get("needs_review", False)),
            "host_affinity_applied": False,
            "host_affinity_detail": None,
            "howhard_cell": {"model": qualified_cont, "effort": cont_effort},
            "resolved_target": {
                "agent": cont_agent,
                "model": cont_model,
                "effort": cont_effort,
                "surface": cont_mode,
            },
            "role": str(target_rec.get("role") or "Task Worker"),
            "invocation": deepcopy(cont_invocation),
            "fallback": deepcopy(cont_fallback),
            "feedback": None,
            **price_fields,
        }
        if isinstance(target_rec.get("task_text"), str):
            continuation_record["task_text"] = target_rec["task_text"]
        prior_owner = attach_owner if attach_owner is not None else target_rec.get("owner_process")
        cont_owner = (
            deepcopy(prior_owner)
            if isinstance(prior_owner, dict) and is_process_alive(prior_owner)
            else discover_owner_process()
        )
        if isinstance(cont_owner, dict):
            continuation_record["owner_process"] = cont_owner
        prior_sess = attach_sess if attach_sess is not None else target_rec.get("owner_session")
        cont_sess = deepcopy(prior_sess) if isinstance(prior_sess, dict) else discover_owner_session(host_agent)
        if isinstance(cont_sess, dict):
            continuation_record["owner_session"] = cont_sess

    launch_link = None
    if close_status in ("switched", "cancelled"):  # these two states depend on whether a launch is on record
        launch_link = scanned_launch_link(
            config.capture_root, config.state_root, config.project_identity or config.capture_root.name,
            resolved_route_id, closed_iso,
        )

    close_record: dict = {
        "format": ROUTE_CLOSE_FORMAT,
        "route_id": resolved_route_id,
        "closed_at": closed_iso,
        "close_status": close_status,
    }
    if obs_id is not None:
        close_record["linked_execution_id"] = obs_id
        if howhard_state_dir is not None and hh_root is not None and linked_observation is not None:
            close_record["external_observation"] = observations.external_observation_snapshot(
                hh_root, linked_observation
            )
    if from_id is not None:
        close_record["switched_from"] = from_id
    if sup_id is not None:
        close_record["superseded_by"] = sup_id
    if tokens is not None:
        close_record["tokens"] = tokens
    if sec_val is not None:
        close_record["seconds"] = sec_val
    if cred_val is not None:
        close_record["credit_usd"] = cred_val
    if note_txt is not None:
        close_record["note"] = note_txt

    close_warnings: list[str] = []
    if price_warning is not None:
        close_warnings.append(f"close: {price_warning}")
    if close_status == "cancelled":
        dec_id = target_rec.get("decision_id")
        linked_id = existing_close.get("linked_execution_id") if isinstance(existing_close, dict) else None
        external_obs = existing_close.get("external_observation") if isinstance(existing_close, dict) else None
        obs_by_dec: dict[str, dict] = {}
        obs_by_id: dict[str, dict] = {}
        if (isinstance(dec_id, str) and dec_id) or (isinstance(linked_id, str) and linked_id):
            cancel_hh_root = _observation_root(
                config.capture_root, _resolve_howhard_root(config.capture_root, config.state_root)
            )
            if cancel_hh_root is not None:
                cancel_store_db = config.state_root / DATABASE if (config.state_root / DATABASE).is_file() else None
                _, obs_by_dec, _, obs_by_id = _load_howhard_observations(cancel_hh_root, cancel_store_db)
        linked_obs = (
            external_obs
            if isinstance(external_obs, dict)
            else (obs_by_id.get(linked_id) if isinstance(linked_id, str) else None)
        )
        dec_obs = obs_by_dec.get(dec_id) if isinstance(dec_id, str) and dec_id else None
        existing_obs = linked_obs if linked_obs is not None else dec_obs
        if isinstance(existing_obs, dict) and existing_obs.get("outcome") in GRADED_OBSERVATION_OUTCOMES:
            local_linked = isinstance(linked_id, str) and linked_obs is not None and obs_by_id.get(linked_id) is not None
            done_cmd = format_close_command(
                resolved_route_id,
                status="done",
                obs=linked_id if local_linked else None,
                state_root=config.state_root,
                repository=config.capture_root,
            )
            switched_cmd = format_close_command(
                resolved_route_id,
                status="switched",
                superseded_by="<ROUTE_ID>",
                state_root=config.state_root,
                repository=config.capture_root,
            )
            if linked_obs is not None and isinstance(linked_id, str):
                close_warnings.append(
                    f"close: route '{resolved_route_id}' previously linked observation '{linked_id}' "
                    f"('{existing_obs['outcome']}'); cancelling drops that link and creates a contradiction until "
                    f"corrected with `{done_cmd}` or `{switched_cmd}`"
                )
            else:
                close_warnings.append(
                    f"close: route '{resolved_route_id}' decision already has a '{existing_obs['outcome']}' "
                    f"observation ({existing_obs.get('id') or 'receipt'}); cancelling creates a contradiction until "
                    f"corrected with `{done_cmd}` or `{switched_cmd}`"
                )
        elif launch_link is not None or _route_has_launch_evidence(config.state_root, resolved_route_id):
            done_cmd = format_close_command(
                resolved_route_id, status="done", state_root=config.state_root, repository=config.capture_root
            )
            close_warnings.append(
                f"close: route '{resolved_route_id}' was launched; if it did work, correct it with "
                f"`{done_cmd}` (a new plan needs a new howhard decision)"
            )

    effective_res_credit = cred_val if cred_val is not None else linked_obs_credit
    with _usage_locked(config):
        claim(config)
        records = [close_record] if launch_link is None else [launch_link, close_record]
        if continuation_record is not None:
            continuation_record["repository_id"] = config.project_identity or config.capture_root.name
            records.append(continuation_record)
        append_route_records(config.state_root, records)
        reconcile_reservation_on_close_locked(
            config,
            resolved_route_id,
            close_status=close_status,
            credit_usd=effective_res_credit,
        )
    register_repository(config)

    result = deepcopy(close_record)
    if continuation_route_id is not None:
        result["continuation_route_id"] = continuation_route_id
        result["continuation_invocation"] = cont_invocation
    if close_warnings:
        result["warnings"] = close_warnings
    return result


_NO_TIME = datetime.min.replace(tzinfo=timezone.utc)  # the time of a record without one


def _event_time(raw) -> datetime:
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return _NO_TIME


class ScanTime(str):
    """Observation time for an untimed tracker event. Serializes as a normal v1 timestamp."""


def _pick_timed_vs_unseq(seq_cand: dict | None, unseq_cand: dict | None) -> dict | None:
    """Resolve one bucket winner from optional sequenced and unsequenced candidates."""
    if seq_cand is None:
        return unseq_cand
    if unseq_cand is None:
        return seq_cand
    s_key = (seq_cand["time_rank"], True, str(seq_cand["reason"] or ""), seq_cand["source"])
    u_key = (unseq_cand["time_rank"], False, str(unseq_cand["reason"] or ""), unseq_cand["source"])
    return seq_cand if s_key >= u_key else unseq_cand


def _combine_timed_and_scan(timed_cand: dict | None, scan_cand: dict | None) -> dict | None:
    """Combine authoritative timed state with untimed scan state, preserving recorded kill times."""
    if timed_cand is None:
        return scan_cand
    if scan_cand is None:
        return timed_cand
    if (
        timed_cand["state"] == scan_cand["state"] == "ended"
        and timed_cand["reason"] == "killed"
        # A scan time does not show that a killed agent ran again, so it cannot make it resumable.
        and (scan_cand["reason"] == "killed" or scan_cand["resumable"])
    ):
        return timed_cand
    t_key = (timed_cand["time_rank"], True, timed_cand["is_seq"], str(timed_cand["reason"] or ""), timed_cand["source"])
    s_key = (scan_cand["time_rank"], False, scan_cand["is_seq"], str(scan_cand["reason"] or ""), scan_cand["source"])
    return timed_cand if t_key >= s_key else scan_cand


def _is_agy_launch_hook_source(source: str | None) -> bool:
    """Return True when source is an Antigravity PostToolUse invoke_subagent hook."""
    # Every invoke_subagent creates a new conversation; swarm add can bring one back.
    return source == "hook:PostToolUse:invoke_subagent"


def _earlier_run_end(start_dt: datetime, start_turn: int, ends) -> datetime | None:
    """Latest end of an earlier run of one agent, or `None` when no run started after an end."""
    earlier: datetime | None = None
    for end_dt, end_turn, resumable in ends:
        if resumable:
            continue
        if end_dt < start_dt or (end_turn > 0 and start_turn > end_turn and end_dt <= start_dt):
            if earlier is None or end_dt > earlier:
                earlier = end_dt
    return earlier


def _attach_route_for_agent(
    candidates: dict[str, datetime] | None,
    refused: set[str],
    earlier_end: datetime | None,
) -> str | None:
    """The single route linking an agent by its launch, or `None` when zero or several match."""
    if not candidates:
        return None
    valid = [
        rid for rid, attached_dt in candidates.items()
        if rid not in refused and (earlier_end is None or attached_dt > earlier_end)
    ]
    return valid[0] if len(valid) == 1 else None


def _collect_hosts_and_attaches(
    records, route_hosts=None, attach_links=None
) -> tuple[dict[str, str], dict[str, dict[str, datetime]]]:
    """Build `{route_id: host_agent}` overrides and `{agent_id: {route_id: max_attached_dt}}` from records."""
    hosts: dict[str, str] = {}
    attaches: dict[str, dict[str, datetime]] = {
        agent_id: dict(by_route) for agent_id, by_route in attach_links.items()
    } if attach_links else {}
    for rec in records:
        fmt = rec.get("format")
        rid = rec.get("route_id")
        if not isinstance(rid, str) or not rid:
            continue
        if fmt == ROUTE_ATTACH_FORMAT:
            sub = rec.get("subagent_id")
            if isinstance(sub, str) and sub:
                slot = attaches.setdefault(sub, {})
                dt = _event_time(rec.get("attached_at"))
                if rid not in slot or dt > slot[rid]:
                    slot[rid] = dt
        elif fmt not in (ROUTE_CLOSE_FORMAT, ROUTE_ENDED_FORMAT, ROUTE_STALE_FORMAT, AGENT_EVENT_FORMAT):
            hosts[rid] = str(rec.get("host_agent") or "agy")
    return hosts, attaches


def _agent_events_by_agent(
    records: list[dict], *, route_hosts=None, attach_links=None
) -> dict[tuple[str, str], dict]:
    """Collapse agent events to one state per (host, agent_id)."""
    rec_hosts, attaches = _collect_hosts_and_attaches(records, route_hosts, attach_links)
    buckets: dict[tuple[str, str], dict] = {}
    for rec in records:
        if rec.get("format") != AGENT_EVENT_FORMAT:
            continue
        host, agent_id, event = rec.get("host"), rec.get("agent_id"), rec.get("event")
        if not (isinstance(host, str) and host and isinstance(agent_id, str) and agent_id):
            continue
        if event not in ("started", "ended"):
            continue
        key = (host, agent_id)
        bucket = buckets.get(key)
        route_id = rec.get("route_id") if isinstance(rec.get("route_id"), str) and rec.get("route_id") else None
        if bucket is None:
            bucket = {
                "host": host,
                "agent_id": agent_id,
                "routes": [],
                "refused": set(),
                "owner_session_id": None,
                "model": None,
                "max_turn": 0,
                "seq_timed": None,
                "seq_scan": None,
                "unseq_timed": None,
                "unseq_scan": None,
                "hook_start": None,  # (time, host process) of the latest start a hook recorded
                "start_dt": _NO_TIME,
                "start_turn": 0,
                "ends": [],
            }
            buckets[key] = bucket
        if route_id is not None:
            bucket["routes"].append((route_id, rec.get("route_source")))
        if isinstance(rec.get("route_refused"), list):
            bucket["refused"].update(r for r in rec["route_refused"] if isinstance(r, str) and r)
        for field in ("owner_session_id", "model"):
            if bucket[field] is None and isinstance(rec.get(field), str):
                bucket[field] = rec[field]

        at = rec.get("at")
        is_scan = isinstance(at, ScanTime) or rec.get("at_kind") == "scan"
        event_dt = _event_time(at)
        is_ended = event == "ended"
        source = str(rec.get("source") or "")
        reason = rec.get("reason")
        resumable = is_ended and reason == "completed" and rec.get("resumable") is True
        rank_dt = _NO_TIME if not is_ended and _is_agy_launch_hook_source(source) else event_dt
        if not is_ended and source.startswith("hook:") and (
            bucket["hook_start"] is None or rank_dt >= bucket["hook_start"][0]
        ):
            bucket["hook_start"] = (rank_dt, rec.get("owner_process"))
        raw_turn = rec.get("turn_seq")
        rec_turn = raw_turn if type(raw_turn) is int and raw_turn > 0 else None
        if is_ended:
            bucket["ends"].append((event_dt, rec_turn or 0, resumable))
        elif not _is_agy_launch_hook_source(source):
            if event_dt > bucket["start_dt"]:
                bucket["start_dt"] = event_dt
            if rec_turn is not None and rec_turn > bucket["start_turn"]:
                bucket["start_turn"] = rec_turn
        time_rank = (rank_dt, is_ended)
        cand_rank = (rank_dt, is_ended, str(reason or ""), source)

        if rec_turn is not None:
            if rec_turn < bucket["max_turn"]:
                continue
            if rec_turn > bucket["max_turn"]:
                bucket["max_turn"] = rec_turn
                bucket["seq_timed"] = None
                bucket["seq_scan"] = None
            slot = "seq_scan" if is_scan else "seq_timed"
            prev = bucket[slot]
            if prev is None or cand_rank > prev["cand_rank"]:
                bucket[slot] = {
                    "cand_rank": cand_rank,
                    "time_rank": time_rank,
                    "is_scan": is_scan,
                    "is_seq": True,
                    "state": "ended" if is_ended else "running",
                    "source": source,
                    "at": at,
                    "reason": reason,
                    "resumable": resumable,
                }
        else:
            slot = "unseq_scan" if is_scan else "unseq_timed"
            prev = bucket[slot]
            if prev is None or cand_rank > prev["cand_rank"]:
                bucket[slot] = {
                    "cand_rank": cand_rank,
                    "time_rank": time_rank,
                    "is_scan": is_scan,
                    "is_seq": False,
                    "state": "ended" if is_ended else "running",
                    "source": source,
                    "at": at,
                    "reason": reason,
                    "resumable": resumable,
                }

    states: dict[tuple[str, str], dict] = {}
    for key, bucket in buckets.items():
        timed_winner = _pick_timed_vs_unseq(bucket["seq_timed"], bucket["unseq_timed"])
        scan_winner = _pick_timed_vs_unseq(bucket["seq_scan"], bucket["unseq_scan"])
        winner = _combine_timed_and_scan(timed_winner, scan_winner)
        assert winner is not None
        route_id, route_source = next(
            ((r, s) for r, s in bucket["routes"] if s != "agy" or r not in bucket["refused"]),
            (None, None),
        )
        if route_id is None and bucket["agent_id"] in attaches:
            candidates = {
                rid: dt
                for rid, dt in attaches[bucket["agent_id"]].items()
                if (rec_hosts.get(rid) or (route_hosts.get(rid) if route_hosts else None)) == bucket["host"]
            }
            earlier = _earlier_run_end(bucket["start_dt"], bucket["start_turn"], bucket["ends"])
            route_id = _attach_route_for_agent(candidates, bucket["refused"], earlier)
        state_entry: dict = {
            "host": bucket["host"],
            "agent_id": bucket["agent_id"],
            "route_id": route_id,
            "state": winner["state"],
            "source": winner["source"],
            "at": winner["at"],
            "reason": winner["reason"],
        }
        if winner["resumable"]:
            state_entry["resumable"] = True
        if route_source:
            state_entry["route_source"] = route_source
        if bucket["hook_start"] and isinstance(bucket["hook_start"][1], dict):
            state_entry["owner_process"] = bucket["hook_start"][1]
        for field in ("owner_session_id", "model"):
            if bucket[field] is not None:
                state_entry[field] = bucket[field]
        states[key] = state_entry
    return states


def _scan_with(tracker, sessions: list[dict], project_root: Path | None, reads) -> list[dict]:
    kwargs: dict = {}
    if project_root is not None and getattr(tracker, "supports_project_root", False):
        kwargs["project_root"] = project_root
    if reads is not None and getattr(tracker, "supports_snapshot_reads", False):
        kwargs["reads"] = reads
    return tracker.scan(sessions, **kwargs)


def _batch_tracker_events(
    requests: list[tuple[dict[str, list[dict]], Path | None]], reads=None
) -> list[list[dict]]:
    """Runtime-state events for each `(owner_sessions_by_host, project_root)` request, in request order."""
    out: list[list[dict]] = [[] for _ in requests]
    for host in registered_agents():
        try:
            tracker_factory = getattr(get_adapter(host), "native_agent_tracker", None)
            tracker = tracker_factory() if callable(tracker_factory) else None
        except Exception:
            continue
        if tracker is None:
            continue
        sessions = [list(owners.get(host, [])) for owners, _ in requests]
        batched = None
        scan_many = getattr(tracker, "scan_many", None)
        if callable(scan_many):
            try:
                batched = scan_many([(sessions[n], root) for n, (_, root) in enumerate(requests)], reads=reads)
            except Exception:
                batched = None
        for n, (_, root) in enumerate(requests):
            if batched is not None:
                scanned = batched[n]
            else:
                try:
                    scanned = _scan_with(tracker, sessions[n], root, reads)
                except Exception:
                    continue
            out[n].extend(e for e in (scanned or []) if isinstance(e, dict))
    return out


_DEFAULT_BATCH_TRACKER_EVENTS = _batch_tracker_events


def _tracker_events(
    owner_sessions_by_host: dict[str, list[dict]],
    *,
    project_root: Path | None = None,
    reads=None,
) -> list[dict]:
    """Collect runtime-state events from adapter trackers; unrecognized state yields nothing."""
    return _batch_tracker_events([(owner_sessions_by_host, project_root)], reads)[0]


def _route_run_fields(
    *,
    route_status: str,
    closed: bool,
    ended: bool,
    stale: bool,
    owner_alive: bool | None,
    worker_proc: dict | None,
    worker_alive: bool | None,
    launch_linked: bool,
    agent_states: list[dict],
    waiting_agent: dict | None,
) -> dict:
    """Derive run_state, run_evidence and run_source for one route.

    `waiting_agent` is a stopped agent that a message can resume; it makes an open route `waiting`.
    """
    running = [a for a in agent_states if a["state"] == "running"]
    waiting = waiting_agent if route_status in ("routed", "review") else None
    if worker_proc is not None and worker_alive is not None and (worker_alive or not (running or waiting)):
        return {
            "run_state": "running" if worker_alive else "ended",  # whatever was recorded, an end included
            "run_evidence": "deterministic",
            "run_source": "process",
        }
    done = [a for a in agent_states if a["state"] == "ended"]
    if running:
        return {"run_state": "running", "run_evidence": "deterministic", "run_source": running[0].get("source") or None}
    if waiting:
        return {"run_state": "waiting", "run_evidence": "deterministic", "run_source": waiting.get("source") or None}
    if done:
        return {"run_state": "ended", "run_evidence": "deterministic", "run_source": done[0].get("source") or None}
    if closed:
        return {"run_state": "ended", "run_evidence": "model", "run_source": "agr close"}
    if stale:
        return {
            "run_state": "ended",
            "run_evidence": "deterministic",
            "run_source": "process" if owner_alive is False else "state:owner_session",
        }
    if ended:
        return {"run_state": "ended", "run_evidence": "model", "run_source": "hook"}
    if route_status in ("routed", "review") and launch_linked:
        return {"run_state": "running", "run_evidence": "model", "run_source": "agr attach"}
    if route_status in ("routed", "review"):
        return {"run_state": "planned", "run_evidence": "model", "run_source": None}
    return {"run_state": "unknown", "run_evidence": None, "run_source": None}


def _launched_model(host_agent: str, execution_mode: str, planned: str, agents: list[dict]) -> tuple[str | None, bool]:
    """The model the linked native launch reported, and whether it is another version than planned.

    Only a host whose adapter compares launch reports has one (`launch_model_mismatch`); the
    running agent's report is read first, as for `agent_id`.
    """
    if execution_mode != "native":
        return None, False
    try:
        adapter = get_adapter(host_agent)
    except AgRouteError:
        return None, False
    for agent in sorted(agents, key=lambda a: a["state"] != "running"):
        reported = agent.get("model")
        if isinstance(reported, str) and reported:
            mismatch = adapter.launch_model_mismatch(planned, reported)
            return (None, False) if mismatch is None else (reported, mismatch)
    return None, False


def launched_qualified_model(route: dict) -> str:
    """The howhard cell model of the version the launch reported (`<agent>/<actual_model>`)."""
    qualified, planned, actual = str(route["qualified_model"]), str(route["model"]), str(route["actual_model"])
    if planned and qualified.endswith(planned):
        return qualified[: len(qualified) - len(planned)] + actual
    return f"{route['target_agent']}/{actual}"


def launched_model_feedback(route: dict) -> dict:
    """Raw native feedback for a route whose launch reported another version than planned.

    The matched receipt describes the planned model, so it stays unexecuted and the observation
    names the launched one.
    """
    cell = launched_qualified_model(route)
    effort_argv = [] if route.get("effort") is None else [route["effort"]]
    return {
        "mode": "raw_native",
        "decision_id": None,
        "unexecuted_decision_id": route.get("decision_id"),
        "model": cell,
        "effort": route.get("effort"),
        "note": f"Native launch reported {route['actual_model']} instead of the planned {route['model']}",
        "command_template": [
            "howhard", "observe", "<TASK>", cell, *effort_argv,
            "<clean|loud|silent|interrupted>", "--native", "--id", "<EXECUTION_ID>",
            "--text-file", "<ORIGINAL_TASK_FILE>",
            "--project-context", "<ORIGINAL_CONTEXT_JSON>", "--json",
        ],
        "close_command_template": [
            "agr", "close", route["route_id"], "--obs", "<EXECUTION_ID>", "--json",
        ],
    }


def store_holds_route(state_root: Path, route_id: str) -> bool:
    """Whether a plan record (continuations included) in the store has `route_id`."""
    with indexed_store(state_root) as db:
        if db is None:
            return False
        return (
            db.execute("SELECT 1 FROM indexed WHERE kind='plan' AND route_id=? LIMIT 1", (route_id,)).fetchone()
            is not None
        )


def _running_agents(events: list[dict]) -> frozenset[tuple[str, str]]:
    """The agents that runtime scan events show as running."""
    return frozenset(key for key, state in _agent_events_by_agent(events).items() if state["state"] == "running")


def _session_processes(records) -> dict[tuple[str, str], list[dict]]:
    """`{(host, session id): processes}` that the plans and attaches of each agent session name."""
    plans = {rec.get("route_id"): rec for rec in records.plans}
    found: dict[tuple[str, str], list[dict]] = {}
    for item in [*records.plans, *(r for r in records.raw if r.get("format") == ROUTE_ATTACH_FORMAT)]:
        plan = plans.get(item.get("route_id"))
        if plan is None:
            continue
        owner, process = item.get("owner_session") or plan.get("owner_session"), item.get("owner_process")
        if isinstance(owner, dict) and isinstance(owner.get("session_id"), str) and isinstance(process, dict):
            found.setdefault((str(plan.get("host_agent") or "agy"), owner["session_id"]), []).append(process)
    return found


def latest_session_process(state_root: Path, session_id: str) -> dict | None:
    """The owner process that the latest plan or attach of one session names, read as one row."""
    with indexed_store(state_root) as db:
        if db is None:
            return None
        row = db.execute(
            "SELECT sequence FROM indexed WHERE kind IN ('plan', 'attach') AND session = ? "
            "ORDER BY sequence DESC LIMIT 1", (session_id,),
        ).fetchone()
        found = read_event_summaries(db, row) if row else {}
    process = next(iter(found.values()), {}).get("owner_process")
    return process if isinstance(process, dict) else None


def _recorded_session_processes(state_root: Path, session_id: str) -> dict[tuple[str, str], list[dict]]:
    """`_session_processes` of the routes that a plan or attach of one session names, for a read that holds only
    some of them.
    """
    with indexed_store(state_root) as db:
        if db is None:
            return {}
        found = read_event_summaries(db, [row[0] for row in db.execute(
            "SELECT sequence FROM indexed WHERE kind IN ('plan', 'attach') AND route_id IN "
            "(SELECT route_id FROM indexed WHERE kind IN ('plan', 'attach') AND session = ?)", (session_id,),
        )])
    return _session_processes(_sort_route_records([found[seq] for seq in sorted(found)]))


def open_session_agents(state_root: Path, session_id: str) -> list[dict]:
    """The agents of a session, of any host, that its records still show working or waiting."""
    with indexed_store(state_root) as db:
        if db is None:
            return []
        seqs = [row[0] for row in db.execute(
            "SELECT sequence FROM indexed WHERE kind = 'agent' AND (host, agent) IN "
            "(SELECT host, agent FROM indexed WHERE kind = 'agent' AND session = ?)", (session_id,),
        )]
        found = read_event_summaries(db, seqs)
    states = _agent_events_by_agent([found[seq] for seq in sorted(found)])
    return [
        state for state in states.values()
        if (state["state"] == "running" or state.get("resumable")) and state.get("owner_session_id") == session_id
    ]


def _resume_seen_agents(states: dict, runtime: dict) -> dict:
    """`states` where an end that only the end of a session showed yields to a `runtime` scan that sees the agent
    run: it was assumed then, not reported (#353).
    """
    return {
        key: {**state, "state": "running", "reason": None, "source": seen["source"], "at": seen["at"]}
        if state["source"] == SESSION_END_SOURCE and (seen := runtime.get(key)) and seen["state"] == "running"
        else state
        for key, state in states.items()
    }


def _settle_agents(states: dict, events: list[dict], processes: dict, alive, *, recorded=None) -> dict:
    """The agents as they are now (#353). A start record counts as work, and a recorded end as waiting, only
    while its session can still be alive; what the runtime scan `events` show decides over the records.
    A read that holds only some routes of a session gives `recorded(session id)`, the `_session_processes` of
    all of them, so that it decides as a read of every route does.
    """
    runtime = _agent_events_by_agent(events)
    settled = {}
    for key, state in _resume_seen_agents(states, runtime).items():
        seen = runtime.get(key)
        if (state["state"] == "running" or state.get("resumable")) and not (
            seen and (seen["state"] == "running" or seen.get("resumable"))
        ):
            own, session = state.get("owner_process"), (key[0], state.get("owner_session_id"))
            known = [own] if own else list(processes.get(session, ()))
            if recorded and not own and not any(map(alive, known)):  # a plan of the session may not be loaded
                known = recorded(session[1]).get(session, [])
            if known and not any(map(alive, known)):
                state = {name: value for name, value in state.items() if name != "resumable"}
                state.update(state="ended", reason="owner_gone", source="state:process")
        settled[key] = state
    return settled


def _agent_ends(records, *, route_hosts=None, attach_links=None) -> tuple[dict, dict, dict]:
    """`({agent: [(time, reason, None)]}, {agent: time}, {route id: agents})` of the stored `records`: the ends of
    each `(host, agent id)`, when its latest run started, and the agents that a record links to each route, by an
    event that names the route or by a single valid attach that names the agent.
    """
    ends: dict[tuple[str, str], list[tuple]] = {}
    starts: dict[tuple[str, str], datetime] = {}
    start_turns: dict[tuple[str, str], int] = {}
    end_meta: dict[tuple[str, str], list[tuple[datetime, int, bool]]] = {}
    refused: dict[tuple[str, str], set[str]] = {}
    event_routes: dict[tuple[str, str], list[tuple[str, str | None]]] = {}
    linked: dict[str, set[tuple[str, str]]] = {}
    keys: set[tuple[str, str]] = set()
    rec_hosts, attaches = _collect_hosts_and_attaches(records, route_hosts, attach_links)
    for item in records:
        if item.get("format") != AGENT_EVENT_FORMAT:
            continue
        key = (item.get("host"), item.get("agent_id"))
        if not (isinstance(key[0], str) and key[0] and isinstance(key[1], str) and key[1]):
            continue
        keys.add(key)
        rid = item.get("route_id")
        if isinstance(rid, str) and rid:
            event_routes.setdefault(key, []).append((rid, item.get("route_source")))
        if isinstance(item.get("route_refused"), list):
            refused.setdefault(key, set()).update(r for r in item["route_refused"] if isinstance(r, str) and r)
        raw_turn = item.get("turn_seq")
        rec_turn = raw_turn if type(raw_turn) is int and raw_turn > 0 else 0
        at = item.get("at")
        dt = _event_time(at)
        if item.get("event") == "ended":
            ends.setdefault(key, []).append((at, item.get("reason"), None))
            end_meta.setdefault(key, []).append(
                (dt, rec_turn, item.get("reason") == "completed" and item.get("resumable") is True)
            )
        elif item.get("event") == "started" and not _is_agy_launch_hook_source(item.get("source")):
            if dt > starts.get(key, _NO_TIME):
                starts[key] = dt
            if rec_turn > start_turns.get(key, 0):
                start_turns[key] = rec_turn
    for key in keys:
        host, agent_id = key
        ag_refused = refused.get(key, set())
        valid_event_routes = [r for r, s in event_routes.get(key, ()) if s != "agy" or r not in ag_refused]
        if valid_event_routes:
            for r in valid_event_routes:
                linked.setdefault(r, set()).add(key)
            continue
        if agent_id in attaches:
            candidates = {
                rid: dt
                for rid, dt in attaches[agent_id].items()
                if (rec_hosts.get(rid) or (route_hosts.get(rid) if route_hosts else None)) == host
            }
            earlier = _earlier_run_end(starts.get(key, _NO_TIME), start_turns.get(key, 0), end_meta.get(key, ()))
            attached_rid = _attach_route_for_agent(candidates, ag_refused, earlier)
            if attached_rid is not None:
                linked.setdefault(attached_rid, set()).add(key)
    return ends, starts, linked


def _attached_agents(records) -> list[tuple[str, str]]:
    """`(route id, agent id)` of the attach records that name an agent. An attach names no host."""
    return [
        (item["route_id"], item["subagent_id"]) for item in records
        if item.get("format") == ROUTE_ATTACH_FORMAT
        and isinstance(item.get("route_id"), str) and isinstance(item.get("subagent_id"), str) and item["subagent_id"]
    ]


def _latest_run_ends(agents, ends_of: dict, starts: dict) -> list[tuple]:
    """The ends in `ends_of` of the latest run of each of `agents`."""
    return [
        end for agent in agents for end in ends_of.get(agent, ()) if _event_time(end[0]) >= starts.get(agent, _NO_TIME)
    ]


def _recorded_ends(agents, ends_of: dict, starts: dict, ended: tuple | None) -> tuple[list, list]:
    """`(recorded, agent ends)` of a route's latest run, from stored records alone, so that every read of the
    route finds the same (#353). `agents` are those that a record links to the route; a link that only the
    runtime scan shows does not count. `ended` is `(time, reason, exit code)` of the route's ended record, or
    `None`. `recorded` leaves out an end that only the end of a session shows: it says nothing about how the
    run ended.
    """
    agent_ends = _latest_run_ends(agents, ends_of, starts)
    recorded = [end for end in agent_ends if end[1] != "owner_gone"]
    if ended is not None and _of_latest_run(ended[0], agents, starts):
        recorded.append(ended)
    return recorded, agent_ends


def _of_latest_run(at, agents, starts: dict) -> bool:
    """Whether an end at `at` can be of the latest run of one of `agents`: not all of them started again since."""
    return not agents or any(_event_time(at) >= starts.get(agent, _NO_TIME) for agent in agents)


def _ends_one_agent(ended_record: dict, agents: list[dict], ends_of: dict, starts: dict) -> bool:
    """Whether a route's ended record is about one agent: the hook that wrote it recorded that agent's end too.

    Another agent of the route can then still work (#353).
    """
    at = ended_record.get("ended_at")
    keys = [(a["host"], a["agent_id"]) for a in agents]
    return isinstance(at, str) and any(end[0] == at for end in _latest_run_ends(keys, ends_of, starts))


class _Records(NamedTuple):
    """Stored route events sorted by kind; every map is keyed by route id."""

    raw: list[dict]
    plans: list[dict]
    close_by_route: dict[str, dict]
    attach_by_route: dict[str, dict]
    worker_by_route: dict[str, dict]
    worker_name_by_route: dict[str, str]
    subagent_by_route: dict[str, str]
    subagents_by_route: dict[str, set[str]]
    ended_by_route: dict[str, dict]
    session_by_route: dict[str, dict]
    stale_by_route: dict[str, dict]
    launched: set[str]  # routes with a launch on record


def _wrong_async_ended_keys(records) -> set[tuple[str, str]]:
    """Return `(route_id, at)` pairs where a `hook:PostToolUse:Agent` call recorded only `started`."""
    hook_started: set[tuple[str, str]] = set()
    hook_ended: set[tuple[str, str]] = set()
    for item in records:
        if item.get("format") == AGENT_EVENT_FORMAT and item.get("source") == "hook:PostToolUse:Agent":
            rid, at = item.get("route_id"), item.get("at")
            if isinstance(rid, str) and rid and isinstance(at, str) and at:
                if item.get("event") == "started":
                    hook_started.add((rid, at))
                elif item.get("event") == "ended":
                    hook_ended.add((rid, at))
    return hook_started - hook_ended


def _is_wrong_async_ended(item: dict, wrong_ended: set[tuple[str, str]]) -> bool:
    rid = item.get("route_id")
    return (
        isinstance(rid, str)
        and bool(rid)
        and item.get("reason") == "completed"
        and (rid, item.get("ended_at")) in wrong_ended
    )


def _sort_route_records(raw_route_records: list[dict]) -> _Records:
    plan_records: list[dict] = []
    close_by_route: dict[str, dict] = {}
    attach_by_route: dict[str, dict] = {}
    worker_by_route: dict[str, dict] = {}
    worker_name_by_route: dict[str, str] = {}
    subagent_by_route: dict[str, str] = {}
    subagents_by_route: dict[str, set[str]] = {}
    ended_by_route: dict[str, dict] = {}
    session_by_route: dict[str, dict] = {}
    stale_by_route: dict[str, dict] = {}
    launched: set[str] = set()
    wrong_ended = _wrong_async_ended_keys(raw_route_records)
    for item in raw_route_records:
        fmt = item.get("format")
        if fmt == ROUTE_CLOSE_FORMAT:
            rid = item.get("route_id")
            if isinstance(rid, str) and rid and item.get("close_status") in CLOSE_STATUSES:
                close_by_route[rid] = item
        elif fmt == ROUTE_ATTACH_FORMAT:
            rid = item.get("route_id")
            if isinstance(rid, str) and rid:
                op = item.get("owner_process")
                if isinstance(op, dict):
                    attach_by_route[rid] = op
                    ended_by_route.pop(rid, None)
                wp = item.get("worker_process")
                if isinstance(wp, dict):
                    worker_by_route[rid] = wp
                    ended_by_route.pop(rid, None)
                elif isinstance(op, dict):
                    worker_by_route.pop(rid, None)
                wn = item.get("worker_name")
                if isinstance(wn, str) and wn.strip():
                    worker_name_by_route[rid] = wn.strip()
                    launched.add(rid)
                subagent_id = item.get("subagent_id")
                if isinstance(subagent_id, str) and subagent_id:
                    subagent_by_route[rid] = subagent_id
                    subagents_by_route.setdefault(rid, set()).add(subagent_id)
                    launched.add(rid)
                if isinstance(wp, dict):
                    launched.add(rid)
                osess = item.get("owner_session")
                if isinstance(osess, dict):
                    session_by_route[rid] = osess
                stale_by_route.pop(rid, None)
        elif fmt == ROUTE_ENDED_FORMAT:
            rid = item.get("route_id")
            if isinstance(rid, str) and rid:
                if _is_wrong_async_ended(item, wrong_ended):
                    continue
                ended_by_route[rid] = item
                launched.add(rid)
        elif fmt == ROUTE_STALE_FORMAT:
            rid = item.get("route_id")
            if isinstance(rid, str) and rid:
                stale_by_route[rid] = item
        elif fmt == AGENT_EVENT_FORMAT:
            if isinstance(item.get("route_id"), str) and item["route_id"]:
                launched.add(item["route_id"])
        else:
            plan_records.append(item)
    return _Records(
        raw_route_records, plan_records, close_by_route, attach_by_route, worker_by_route,
        worker_name_by_route, subagent_by_route, subagents_by_route, ended_by_route, session_by_route,
        stale_by_route, launched,
    )


def _plan_sessions(records: _Records, plans: list[dict]) -> dict[str, list[dict]]:
    tracked: dict[str, list[dict]] = {}
    for rec in plans:
        rid = str(rec.get("route_id") or "")
        sess = records.session_by_route.get(rid, rec.get("owner_session"))
        if rid and isinstance(sess, dict):
            tracked.setdefault(str(rec.get("host_agent") or "agy"), []).append(sess)
    return tracked


# `<store>` -> `(held_list_summaries, held_full_summaries, receipt_misses)`
_SUMMARIES: dict[str, tuple[dict[str, dict], dict[str, dict], dict[str, tuple]]] = {}


class _Summaries:
    """Receipt summaries of one store: list reads load `decision_index` (no forecasts or task_text);
    detail reads load `decision_summaries`."""

    def __init__(
        self,
        state_root: Path,
        hh_root: Path | None,
        cache_decisions: bool,
        decision_ids=(),
        *,
        detail: bool,
    ) -> None:
        self.state_root, self.hh_root, self.cache_decisions, self.detail = state_root, hh_root, cache_decisions, detail
        self._held_list, self._held_full, self._misses = _SUMMARIES.setdefault(str(state_root), ({}, {}, {}))
        target = self._held_full if detail else self._held_list
        missing = [dec_id for dec_id in decision_ids if dec_id and dec_id not in target]
        if hh_root is not None and missing:
            if detail:
                loaded = stored_decision_summaries(state_root, missing)
                self._held_full.update(loaded)
                for dec_id, full in loaded.items():
                    self._held_list.setdefault(dec_id, list_summarize_decision(full))
            else:
                self._held_list.update(stored_decision_list_summaries(state_root, missing, cache=cache_decisions))
        self._receipts = (
            (db_change_stamp(state_root / DATABASE), db_change_stamp(hh_root / "payloads.sqlite3"))
            if hh_root is not None
            else None
        )

    def get(self, decision_id: str | None) -> dict | None:
        if not decision_id or self.hh_root is None:
            return None
        target = self._held_full if self.detail else self._held_list
        found = target.get(decision_id)
        if found is not None:
            return found
        if not self.detail and decision_id in self._held_full:
            compact = list_summarize_decision(self._held_full[decision_id])
            self._held_list[decision_id] = compact
            return compact
        miss_stamp = self._misses.get(decision_id)
        if (
            miss_stamp is not None
            and self._receipts is not None
            and self._receipts[1] is not None
            and miss_stamp == self._receipts
        ):
            return None
        full, is_final = decision_summary_ex(
            self.state_root, decision_id, self.hh_root, _summarize_decision, cache=self.cache_decisions
        )
        if full is None:
            if self._receipts is not None and self._receipts[1] is not None:
                self._misses[decision_id] = self._receipts
            return None
        self._misses.pop(decision_id, None)
        compact = list_summarize_decision(full)
        if is_final:
            self._held_full[decision_id] = full
            self._held_list[decision_id] = compact
        return full if self.detail else compact


def _observation_text(journal: Path | None, obs: dict) -> str | None:
    """Full `task_text` of an observation (loaded from `journal` only when `detail=True`)."""
    where = obs.get("task_text")
    if isinstance(where, str):
        return where
    if journal is None or not isinstance(where, list):
        return None
    text_val = observations.line_text(journal, where, "task_text")
    return text_val if isinstance(text_val, str) else None


def _observation_note(journal: Path | None, obs: dict | None) -> str | None:
    where = obs.get("note") if isinstance(obs, dict) else None
    if isinstance(where, str):
        return where or None
    if journal is None or not isinstance(where, list):
        return None
    note = observations.line_text(journal, where, "note")
    return str(note) if note else None


def _obs_label_hint(obs: dict | None) -> str | None:
    if not isinstance(obs, dict):
        return None
    if "_label_obs" in obs:
        return obs["_label_obs"]
    raw = obs.get("task_text")
    return label_hint(raw) if isinstance(raw, str) else None


def _dec_label_hint(dec_doc: dict | None) -> str | None:
    if not isinstance(dec_doc, dict):
        return None
    if "_label_dec" in dec_doc:
        return dec_doc["_label_dec"]
    ctx = dec_doc.get("context")
    if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
        return label_hint(ctx["task_text"])
    return None


def _rec_label_hints(rec: dict) -> tuple[str | None, str | None]:
    if "_label_rec" in rec or "_label_inv" in rec:
        return rec.get("_label_rec"), rec.get("_label_inv")
    rec_hint = label_hint(rec["task_text"]) if isinstance(rec.get("task_text"), str) else None
    inv_hint = None
    inv = rec.get("invocation")
    if isinstance(inv, dict):
        inv_p = inv.get("parameters") or {}
        for pk in ("brief", "Prompt", "message", "prompt"):
            if isinstance(inv_p.get(pk), str) and inv_p[pk].strip():
                inv_hint = label_hint(inv_p[pk])
                break
    return rec_hint, inv_hint


def _event_task_type(hh_root: Path | None, ev: dict):
    if "task_type" not in ev and ev.get("_receipt"):
        ev["task_type"] = howhard_payload_task_type(hh_root, ev["decision_id"])
    return ev.get("task_type")


def _row(entry: dict) -> dict:
    for field in DETAIL_FIELDS:
        entry.pop(field, None)
    return entry


class _Correlation:
    """Repository inputs for building route rows (`detail=False` omits `DETAIL_FIELDS` and skips reading them)."""

    def __init__(
        self,
        capture_root: Path,
        state_root: Path,
        repository_id: str,
        records: _Records,
        agent_states: dict,
        hh_root: Path | None,
        journal: Path | None,
        obs_by_decision: dict,
        observations_by_id: dict,
        summaries: _Summaries,
        *,
        alive=None,
        detail: bool = True,
        seen: frozenset = frozenset(),
        agent_ends: dict | None = None,
    ) -> None:
        self.capture_root, self.state_root, self.repository_id = capture_root, state_root, repository_id
        self.records, self.hh_root, self.journal = records, hh_root, journal
        self.summaries, self.detail = summaries, detail
        self.alive = is_process_alive if alive is None else alive
        self.seen = seen  # agents the runtime scan reports as running
        self.agent_ends, self.agent_starts, self.agent_links = agent_ends or ({}, {}, {})  # see `_agent_ends`
        self.stopped: set[tuple[str, str]] = set()  # agents a start record alone no longer shows as running
        self.obs_by_decision = obs_by_decision
        self.observations_by_id = observations_by_id
        self.agents_by_route: dict[str, list[dict]] = {}
        for state in agent_states.values():
            if state["route_id"]:
                self.agents_by_route.setdefault(state["route_id"], []).append(state)
        self.covered_decisions: set[str] = set()
        self.linked_raw_ids: set[str] = set()


def _plan_routes(c: _Correlation, plans: list[dict]) -> list[dict]:
    capture_root, state_root, repository_id = c.capture_root, c.state_root, c.repository_id
    journal, summaries, alive, detail = c.journal, c.summaries, c.alive, c.detail
    (
        _, _, close_by_route, attach_by_route, worker_by_route, worker_name_by_route,
        subagent_by_route, subagents_by_route, ended_by_route, session_by_route, stale_by_route, launched,
    ) = c.records
    agents_by_route, obs_by_decision, observations_by_id = c.agents_by_route, c.obs_by_decision, c.observations_by_id
    covered_decisions, linked_raw_ids = c.covered_decisions, c.linked_raw_ids
    routes: list[dict] = []
    for rec in plans:
        route_id = str(rec.get("route_id") or "")
        if not route_id:
            continue
        dec_id = rec.get("decision_id") if isinstance(rec.get("decision_id"), str) and rec.get("decision_id") else None
        if dec_id:
            covered_decisions.add(dec_id)

        dec_doc = summaries.get(dec_id) if dec_id else None
        close_rec = close_by_route.get(route_id)

        obs = obs_by_decision.get(dec_id) if dec_id else None
        outcome_source: str | None = "matched_receipt" if obs is not None else None
        if close_rec is not None and close_rec.get("linked_execution_id"):
            linked_id = close_rec["linked_execution_id"]
            external = close_rec.get("external_observation")
            linked = external if isinstance(external, dict) else observations_by_id.get(linked_id)
            if linked is not None:
                obs = linked
                outcome_source = "matched_receipt" if linked.get("decision_id") else "linked_raw"
                if external is None and outcome_source == "linked_raw":
                    linked_raw_ids.add(linked_id)

        resolved = rec.get("resolved_target") if isinstance(rec.get("resolved_target"), dict) else {}
        host_agent = str(rec.get("host_agent") or "agy")
        target_agent = str(rec.get("target_agent") or resolved.get("agent") or host_agent)
        model = str(resolved.get("model") or "unknown")
        if "effort" in resolved and resolved["effort"] is None:
            effort: str | None = None
        else:
            effort = str(resolved.get("effort") or "standard")
        qualified = str((rec.get("howhard_cell") or {}).get("model") or f"{target_agent}/{model}")
        needs_review = bool(rec.get("needs_review", False))
        cap_met = rec.get("cap_met")

        owner_proc = attach_by_route.get(route_id, rec.get("owner_process"))
        owner_proc = deepcopy(owner_proc) if isinstance(owner_proc, dict) else None
        owner_alive = alive(owner_proc) if owner_proc is not None else None
        worker_proc = worker_by_route.get(route_id)
        worker_proc = deepcopy(worker_proc) if isinstance(worker_proc, dict) else None
        worker_alive = alive(worker_proc) if worker_proc is not None else None
        if worker_alive and route_id in ended_by_route and not worker_proc.get("start_token"):
            worker_alive = False  # the end stands: without a start token, another process may have the pid now
        worker_name = worker_name_by_route.get(route_id) or rec.get("_inv_worker_name")
        if not worker_name and isinstance(rec.get("invocation"), dict):
            inv_p = rec["invocation"].get("parameters") or {}
            if isinstance(inv_p.get("name"), str) and inv_p["name"].strip():
                worker_name = inv_p["name"].strip()
        owner_sess = session_by_route.get(route_id, rec.get("owner_session"))
        owner_sess = deepcopy(owner_sess) if isinstance(owner_sess, dict) else None
        route_agents = agents_by_route.get(route_id, [])
        execution_mode = str(rec.get("execution_mode") or ("native" if host_agent == target_agent else "cli"))
        actual_model, model_mismatch = _launched_model(host_agent, execution_mode, model, route_agents)
        if model_mismatch and outcome_source == "matched_receipt":
            # The receipt scores the planned model, which did not run. Its measured credit still
            # counts for quota calibration, because that use was real.
            outcome_source = "mismatched_receipt"
        hh_outcome = obs.get("outcome") if isinstance(obs, dict) and obs.get("outcome") in OBSERVED_STATUSES else None
        stale = stale_by_route.get(route_id)
        gone = stale is not None or owner_alive is False
        over = [_event_time(stale.get("stale_at"))] if stale is not None else []
        if hh_outcome:
            over.append(_event_time(obs.get("graded_at") or obs.get("observed_at")))
        if over:
            # After the session ended, or the run was graded, an earlier start record says nothing about now:
            # only the runtime scan shows that such an agent still works (#353).
            live = []
            for agent in route_agents:
                key = (agent["host"], agent["agent_id"])
                if agent["state"] != "running" or key in c.seen or _event_time(agent.get("at")) > max(over):
                    live.append(agent)
                else:
                    c.stopped.add(key)
            route_agents = live
        ended_record = ended_by_route.get(route_id)
        waiting_agents = [a for a in route_agents if a.get("resumable")]
        if ended_record is not None and not _ends_one_agent(ended_record, route_agents, c.agent_ends, c.agent_starts):
            ended_at = _event_time(ended_record.get("ended_at"))
            past = [a for a in route_agents if a["state"] == "running" and _event_time(a.get("at")) <= ended_at]
            c.stopped.update((a["host"], a["agent_id"]) for a in past)  # they count in no running number either
            route_agents = [a for a in route_agents if a not in past]
            # A scan time says when the agent was looked at, not that it ran after the recorded end.
            waiting_agents = [
                a for a in waiting_agents if not isinstance(a.get("at"), ScanTime) and _event_time(a.get("at")) > ended_at
            ]
        elif ended_record is None and worker_alive is False:
            # The wrapped worker's exit has no recorded time, so nothing shows a parked agent is newer.
            waiting_agents = []
        live_agent = any(a["state"] == "running" for a in route_agents)
        open_agent = live_agent or bool(waiting_agents)
        ended = ended_record is not None and not open_agent
        live_worker = worker_alive is True and ended_record is None
        dead_owner = owner_alive is False and not (live_agent or live_worker)

        if close_rec is not None:
            route_status = str(close_rec["close_status"])
        elif hh_outcome:
            route_status = "done"
        elif route_id in stale_by_route or dead_owner:
            route_status = "stale"
        elif ended or (worker_alive is False and not open_agent):
            route_status = "done"
        elif needs_review or cap_met is False:
            route_status = "review"
        else:
            route_status = "routed"

        if hh_outcome:
            outcome: str | None = str(hh_outcome)
        elif close_rec is not None and route_status == "done":
            outcome = "unscored"
            outcome_source = "unscored"
        else:
            outcome = None

        if close_rec is not None and route_status in ("switched", "cancelled"):
            status = route_status
        elif hh_outcome:
            status = str(hh_outcome)
        else:
            status = route_status

        role = str(rec.get("role") or "Task Worker")
        fallback_lbl = role if role != "Task Worker" else (str(obs["id"]) if isinstance(obs, dict) and obs.get("id") else role)
        task_text = None
        if detail:
            if isinstance(dec_doc, dict):
                ctx = dec_doc.get("context")
                if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
                    task_text = ctx["task_text"]
            if not task_text and isinstance(rec.get("task_text"), str):
                task_text = rec["task_text"]
            if not task_text and isinstance(obs, dict) and "task_text" in obs:
                task_text = _observation_text(journal, obs)
            if not task_text and isinstance(rec.get("invocation"), dict):
                inv_params = rec["invocation"].get("parameters") or {}
                for pk in ("brief", "Prompt", "message", "prompt"):
                    if isinstance(inv_params.get(pk), str) and inv_params[pk].strip():
                        task_text = inv_params[pk]
                        break
            label = _first_line(task_text, fallback=fallback_lbl)
        else:
            rec_hint, inv_hint = _rec_label_hints(rec)
            label = resolve_label(
                _dec_label_hint(dec_doc), rec_hint, _obs_label_hint(obs), inv_hint, fallback=fallback_lbl
            )

        task_type = str(
            (dec_doc or {}).get("task_type")
            or (obs or {}).get("task_type")
            or "task"
        )
        risk_class = (dec_doc or {}).get("risk_class") or (obs or {}).get("risk_class")

        obs_tokens = obs.get("tokens") if isinstance(obs, dict) and isinstance(obs.get("tokens"), int) else None
        close_tokens = close_rec.get("tokens") if isinstance(close_rec, dict) and isinstance(close_rec.get("tokens"), int) else None
        obs_secs = float(obs["seconds"]) if isinstance(obs, dict) and type(obs.get("seconds")) in (int, float) else None
        close_secs = float(close_rec["seconds"]) if isinstance(close_rec, dict) and type(close_rec.get("seconds")) in (int, float) else None
        combined_note = None
        if detail:
            obs_note = _observation_note(journal, obs)
            close_note = str(close_rec["note"]) if isinstance(close_rec, dict) and close_rec.get("note") else None
            combined_note = (
                f"{obs_note}\nClose note: {close_note}"
                if (obs_note and close_note and obs_note != close_note)
                else (close_note or obs_note)
            )
        observed_at = (
            _normalize_iso_utc(obs.get("observed_at"))
            if isinstance(obs, dict) and obs.get("observed_at")
            else (_normalize_iso_utc(close_rec.get("closed_at")) if isinstance(close_rec, dict) and close_rec.get("closed_at") else None)
        )
        switched_from_val = (
            (close_rec or {}).get("switched_from")
            or rec.get("switched_from")
        )
        superseded_by_val = (close_rec or {}).get("superseded_by")

        run_fields = _route_run_fields(
            route_status=route_status,
            closed=close_rec is not None,
            ended=ended or (worker_alive is False),
            stale=route_id in stale_by_route or dead_owner,
            owner_alive=owner_alive,
            worker_proc=worker_proc,
            worker_alive=worker_alive,
            launch_linked=route_id in subagent_by_route or route_id in worker_name_by_route or route_id in agents_by_route,
            agent_states=route_agents,
            waiting_agent=waiting_agents[0] if waiting_agents else None,
        )

        linked_agents = agents_by_route.get(route_id, [])  # the runtime scan's links too
        recorded, agent_ends = _recorded_ends(
            c.agent_links.get(route_id, ()), c.agent_ends, c.agent_starts,
            None if ended_record is None else
            (ended_record.get("ended_at"), ended_record.get("reason"), ended_record.get("exit_code")),
        )
        # Recorded ends come first. A read can leave out a closed, stale, graded or ended route, and then it has
        # the stored records alone; for an open one, the runtime scan or the worker process can show the end.
        if close_rec is not None or stale is not None or hh_outcome or ended_record is not None:
            ends = recorded or agent_ends
        else:
            ends = recorded or [(a.get("at"), a.get("reason"), None) for a in route_agents if a["state"] == "ended"]
            if not ends and worker_alive is False:
                ends = [(None, None, None)]
        contradictions = _route_contradictions(route_status, outcome)
        state = derive_state(
            contradictions=contradictions,
            busy=any(a["state"] == "running" for a in route_agents)
            or worker_alive is True,  # work wins over a close and over a recorded end
            grade=hh_outcome,
            close_status=str(close_rec["close_status"]) if close_rec is not None else None,
            launched=_launched(
                settled=close_rec is not None or stale is not None, stored=route_id in launched,
                linked=bool(linked_agents),
            ),
            gone=gone,
            waiting=run_fields["run_state"] == "waiting",
            ends=ends,
        )

        route_entry: dict = {
            "route_id": route_id,
            "decision_id": dec_id,
            "profile": rec.get("profile"),
            "meta": deepcopy(rec.get("meta", {})),
            "status": status,
            "route_status": route_status,
            "execution_mode": execution_mode,
            "repository": str(rec.get("repository") or capture_root),
            "repository_id": str(rec.get("repository_id") or repository_id),
            "state_root": str(state_root),
            "host_agent": host_agent,
            "target_agent": target_agent,
            "model": model,
            "qualified_model": qualified,
            "actual_model": actual_model,
            "model_mismatch": model_mismatch,
            "effort": effort,
            "task_type": task_type,
            "risk_class": str(risk_class) if risk_class else None,
            "role": role,
            "label": label,
            "cap_met": cap_met if isinstance(cap_met, bool) else None,
            "needs_review": needs_review,
            "host_affinity_applied": bool(rec.get("host_affinity_applied", False)),
            "created_at": _normalize_iso_utc(rec.get("created_at")),
            "observed_at": observed_at,
            "outcome": outcome,
            "outcome_source": outcome_source,
            "contradictions": contradictions,
            "state": state,
            "end_not_recorded": state in GRADES and not recorded,
            "cause": str(obs.get("cause")) if isinstance(obs, dict) and obs.get("cause") else None,
            "execution_id": str(obs.get("id")) if isinstance(obs, dict) and obs.get("id") else None,
            "switched_from": str(switched_from_val) if switched_from_val else None,
            "superseded_by": str(superseded_by_val) if superseded_by_val else None,
            "tokens": close_tokens if close_tokens is not None else obs_tokens,
            "seconds": close_secs if close_secs is not None else obs_secs,
            "cost_usd": float(obs["cost_usd"]) if isinstance(obs, dict) and type(obs.get("cost_usd")) in (int, float) else None,
            "owner_process": owner_proc,
            "owner_alive": owner_alive,
            "worker_process": worker_proc,
            "worker_alive": worker_alive,
            "worker_name": worker_name,
            "subagent_id": subagent_by_route.get(route_id),
            "agent_id": next(
                (a["agent_id"] for a in agents_by_route.get(route_id, []) if a["state"] == "running"),
                next((a["agent_id"] for a in agents_by_route.get(route_id, [])), subagent_by_route.get(route_id)),
            ),
            "owner_session": owner_sess,
            **run_fields,
        }
        if model_mismatch:
            # Replaces the plan's feedback: the matched receipt describes a model that did not run.
            route_entry["feedback"] = launched_model_feedback(route_entry)
        if detail:
            route_entry["agent_ids"] = sorted(
                {a["agent_id"] for a in agents_by_route.get(route_id, []) if isinstance(a.get("agent_id"), str) and a["agent_id"]}
                | subagents_by_route.get(route_id, set())
            )
            route_entry["invocation"] = deepcopy(rec["invocation"]) if isinstance(rec.get("invocation"), dict) else None
            route_entry["forecasts"] = _extract_forecasts(dec_doc)
            route_entry["note"] = combined_note
            route_entry["task_text"] = task_text[:4000] if isinstance(task_text, str) else None
        if isinstance(close_rec, dict) and type(close_rec.get("credit_usd")) in (int, float):
            route_entry["credit_usd"] = float(close_rec["credit_usd"])
        if isinstance(rec.get("credit_budget"), dict):
            route_entry["credit_budget"] = deepcopy(rec["credit_budget"])
        if type(rec.get("needed_credit_usd")) in (int, float):
            route_entry["needed_credit_usd"] = float(rec["needed_credit_usd"])
        for key in (
            "credit_p80_usd", "session_cost_usd", "cost_per_credit",
            "monthly_cost_usd", "weekly_cost_usd", "usd_per_mtok",
        ):
            if type(rec.get(key)) in (int, float):
                route_entry[key] = float(rec[key])
        if isinstance(rec.get("rate_card"), dict):
            route_entry["rate_card"] = deepcopy(rec["rate_card"])
        routes.append(route_entry if detail else _row(route_entry))

    return routes


def _decision_routes(c: _Correlation, events: list[dict]) -> list[dict]:
    """Routes for howhard decisions that no plan record covers."""
    capture_root, repository_id, hh_root, journal = c.capture_root, c.repository_id, c.hh_root, c.journal
    summaries, detail, obs_by_decision, covered_decisions = c.summaries, c.detail, c.obs_by_decision, c.covered_decisions
    routes: list[dict] = []
    for ev in events:
        dec_id = ev.get("decision_id")
        if not isinstance(dec_id, str) or not dec_id or dec_id in covered_decisions:
            continue
        covered_decisions.add(dec_id)
        dec_doc = summaries.get(dec_id)
        obs = obs_by_decision.get(dec_id)
        chosen = (dec_doc or {}).get("chosen") if isinstance(dec_doc, dict) else None
        raw_model = str(
            (chosen or {}).get("model")
            or (obs or {}).get("model")
            or "unknown"
        )
        if isinstance(chosen, dict) and "effort" in chosen:
            effort = None if chosen["effort"] is None else str(chosen["effort"] or "standard")
        elif isinstance(obs, dict) and "effort" in obs:
            effort = None if obs["effort"] is None else str(obs["effort"] or "standard")
        else:
            effort = "standard"
        target_agent, bare_model = infer_agent_from_model(raw_model)
        outcome = obs.get("outcome") if isinstance(obs, dict) and obs.get("outcome") in OBSERVED_STATUSES else None
        needs_review = bool(_decision_selection_flag(dec_doc, "needs_review", False))
        cap_met = _decision_selection_flag(dec_doc, "cap_met")
        route_status = None
        status = str(outcome) if outcome else "unrouted"

        task_type = str(
            (dec_doc or {}).get("task_type")
            or (obs or {}).get("task_type")
            or _event_task_type(hh_root, ev)
            or "task"
        )
        risk_class = (dec_doc or {}).get("risk_class") or (obs or {}).get("risk_class")
        fallback_label = str(obs.get("id")) if isinstance(obs, dict) and obs.get("id") else task_type
        task_text = None
        if detail:
            if isinstance(dec_doc, dict):
                ctx = dec_doc.get("context")
                if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
                    task_text = ctx["task_text"]
            if not task_text and isinstance(obs, dict) and "task_text" in obs:
                task_text = _observation_text(journal, obs)
            label = _first_line(task_text, fallback=fallback_label)
        else:
            label = resolve_label(_dec_label_hint(dec_doc), _obs_label_hint(obs), fallback=fallback_label)

        entry: dict = {
            "route_id": f"hh-{dec_id[:12]}",
            "meta": {},
            "decision_id": dec_id,
            "status": status,
            "route_status": route_status,
            "execution_mode": "direct",
            "repository": str(capture_root),
            "repository_id": repository_id,
            "host_agent": target_agent,
            "target_agent": target_agent,
            "model": bare_model,
            "qualified_model": f"{target_agent}/{bare_model}",
            "effort": effort,
            "task_type": task_type,
            "risk_class": str(risk_class) if risk_class else None,
            "role": None,
            "label": label,
            "cap_met": cap_met if isinstance(cap_met, bool) else None,
            "needs_review": needs_review,
            "host_affinity_applied": False,
            "created_at": _normalize_iso_utc(ev.get("at_utc")),
            "observed_at": _normalize_iso_utc(obs.get("observed_at")) if isinstance(obs, dict) and obs.get("observed_at") else None,
            "outcome": outcome,
            "outcome_source": "matched_receipt" if outcome else None,
            "contradictions": [],
            "state": None,
            "end_not_recorded": False,
            "cause": str(obs.get("cause")) if isinstance(obs, dict) and obs.get("cause") else None,
            "execution_id": str(obs.get("id")) if isinstance(obs, dict) and obs.get("id") else None,
            "switched_from": None,
            "superseded_by": None,
            "tokens": obs.get("tokens") if isinstance(obs, dict) and isinstance(obs.get("tokens"), int) else None,
            "seconds": float(obs["seconds"]) if isinstance(obs, dict) and type(obs.get("seconds")) in (int, float) else None,
            "cost_usd": float(obs["cost_usd"]) if isinstance(obs, dict) and type(obs.get("cost_usd")) in (int, float) else None,
            "run_state": "unknown",
            "run_evidence": None,
            "run_source": None,
        }
        if detail:
            entry["invocation"] = None
            entry["forecasts"] = _extract_forecasts(dec_doc)
            entry["note"] = _observation_note(journal, obs)
            entry["task_text"] = task_text[:4000] if isinstance(task_text, str) else None
        chosen_cell = _chosen_selection_cell(dec_doc, chosen)
        if isinstance(chosen_cell, dict):
            if isinstance(chosen_cell.get("credit_budget"), dict):
                entry["credit_budget"] = deepcopy(chosen_cell["credit_budget"])
            for key in ("session_cost_usd", "needed_credit_usd", "credit_p80_usd", "cost_per_credit"):
                if type(chosen_cell.get(key)) in (int, float):
                    entry[key] = float(chosen_cell[key])
        routes.append(entry if detail else _row(entry))

    return routes


@lru_cache(maxsize=65536)
def _observation_route_id(obs_id: str) -> str:
    return "obs-" + hashlib.sha256(obs_id.encode("utf-8")).hexdigest()[:12]


def _observation_routes(c: _Correlation, observations_: list[dict]) -> list[dict]:
    """Routes for standalone observations that no close record links to a route."""
    capture_root, repository_id, journal, detail, linked_raw_ids = (
        c.capture_root, c.repository_id, c.journal, c.detail, c.linked_raw_ids,
    )
    routes: list[dict] = []
    for obs in observations_:
        obs_id = str(obs.get("id") or "")
        if not obs_id or obs_id in linked_raw_ids:
            continue
        raw_model = str(obs.get("model") or "unknown")
        effort = None if ("effort" in obs and obs["effort"] is None) else str(obs.get("effort") or "standard")
        target_agent, bare_model = infer_agent_from_model(raw_model)
        outcome = str(obs.get("outcome")) if obs.get("outcome") in OBSERVED_STATUSES else "routed"
        task_type = str(obs.get("task_type") or "task")
        task_text = None
        if detail:
            task_text = _observation_text(journal, obs)
            label = _first_line(task_text, fallback=obs_id)
        else:
            label = resolve_label(_obs_label_hint(obs), fallback=obs_id)
        entry: dict = {
            "route_id": _observation_route_id(obs_id),
            "decision_id": None,
            "status": outcome,
            "route_status": None,
            "meta": {},
            "execution_mode": "raw",
            "repository": str(capture_root),
            "repository_id": repository_id,
            "host_agent": target_agent,
            "target_agent": target_agent,
            "model": bare_model,
            "qualified_model": f"{target_agent}/{bare_model}",
            "effort": effort,
            "task_type": task_type,
            "risk_class": str(obs["risk_class"]) if obs.get("risk_class") else None,
            "role": None,
            "label": label,
            "cap_met": None,
            "needs_review": False,
            "host_affinity_applied": False,
            "created_at": _normalize_iso_utc(obs.get("observed_at")),
            "observed_at": _normalize_iso_utc(obs.get("observed_at")),
            "outcome": outcome if outcome in OBSERVED_STATUSES else None,
            "outcome_source": "standalone_raw",
            "contradictions": [],
            "state": None,
            "end_not_recorded": False,
            "cause": str(obs.get("cause")) if obs.get("cause") else None,
            "execution_id": obs_id,
            "switched_from": None,
            "superseded_by": None,
            "tokens": obs.get("tokens") if isinstance(obs.get("tokens"), int) else None,
            "seconds": float(obs["seconds"]) if type(obs.get("seconds")) in (int, float) else None,
            "cost_usd": float(obs["cost_usd"]) if type(obs.get("cost_usd")) in (int, float) else None,
            "run_state": "unknown",
            "run_evidence": None,
            "run_source": None,
        }
        if detail:
            entry["invocation"] = None
            entry["forecasts"] = []
            entry["note"] = _observation_note(journal, obs)
            entry["task_text"] = task_text[:4000] if isinstance(task_text, str) else None
        routes.append(entry if detail else _row(entry))

    return routes


def _event_fields(item: dict) -> dict:
    return {key: item[key] for key in ("decision_id", "at_utc", "task_type") if key in item}


def _decision_events(hh_root: Path) -> list[dict]:
    """howhard's decisions: its event log in file order, then its receipt rows, newest first."""
    rows, _ = appended_rows(("decision-events", str(hh_root)), hh_root / "decision-events.jsonl", _event_fields)
    listed = [{**row, "_receipt": True} for row in howhard_payload_decisions(hh_root)]
    return rows + listed


def load_repository_routes(
    capture_root: Path, state_root: Path, repository_id: str, *,
    agents_out: list[dict] | None = None, agents_detail_out: list[dict] | None = None,
    cache_decisions: bool = True,
) -> list[dict]:
    """Load and correlate all agr plan records of one repository in full (`detail=True`)."""
    records = _sort_route_records(read_route_records(state_root))
    tracked_sessions = _plan_sessions(records, records.plans)
    for rec in records.raw:
        if rec.get("format") == AGENT_EVENT_FORMAT:
            host = rec.get("host")
            owner_sid = rec.get("owner_session_id")
            if isinstance(host, str) and host and isinstance(owner_sid, str) and owner_sid:
                tracked_sessions.setdefault(host, []).append({"host": host, "session_id": owner_sid})
    tracked = _tracker_events(tracked_sessions, project_root=capture_root)
    agent_states = _settle_agents(
        _agent_events_by_agent(records.raw + tracked), tracked, _session_processes(records), is_process_alive
    )
    _validate_agent_routes(agent_states, records)
    hh_root = _resolve_howhard_root(capture_root, state_root)
    journal = _observation_root(capture_root, hh_root)
    obs_by_decision: dict[str, dict] = {}
    raw_observations: list[dict] = []
    observations_by_id: dict[str, dict] = {}
    hh_events: list[dict] = []
    if journal is not None:
        store_db = state_root / DATABASE if (cache_decisions and (state_root / DATABASE).is_file()) else None
        _, obs_by_decision, raw_observations, observations_by_id = _load_howhard_observations(journal, store_db)
    if hh_root is not None:
        hh_events = _decision_events(hh_root)
    decision_ids = [rec.get("decision_id") for rec in records.plans if isinstance(rec.get("decision_id"), str)]
    decision_ids.extend(ev.get("decision_id") for ev in hh_events if isinstance(ev.get("decision_id"), str))
    c = _Correlation(
        capture_root, state_root, repository_id, records, agent_states, hh_root, journal,
        obs_by_decision, observations_by_id,
        _Summaries(state_root, hh_root, cache_decisions, decision_ids, detail=True),
        detail=True,
        seen=_running_agents(tracked),
        agent_ends=_agent_ends(records.raw),
    )
    routes = _plan_routes(c, records.plans) + _decision_routes(c, hh_events) + _observation_routes(c, raw_observations)
    _report_agents(agent_states, capture_root, state_root, repository_id, agents_out, agents_detail_out)
    return routes


def _validate_agent_routes(agent_states: dict[tuple[str, str], dict], records: _Records) -> None:
    """Apply strict linking rules only to scan-derived links (`first_message`, `agy`); recorded links stay as-is."""
    plan_by_route = {
        rec["route_id"]: rec for rec in records.plans if isinstance(rec.get("route_id"), str)
    }
    for state in agent_states.values():
        route_id, route_source = state.get("route_id"), state.get("route_source")
        if not route_id or route_source not in ("first_message", "agy"):
            continue
        plan_rec = plan_by_route.get(route_id)
        if plan_rec is None:
            state["route_id"] = None
            continue
        if route_source == "agy":
            owner = records.session_by_route.get(route_id, plan_rec.get("owner_session"))
            sessions = (owner,) if isinstance(owner, dict) and owner.get("session_id") else ()
        else:
            sessions = (plan_rec.get("owner_session"), records.session_by_route.get(route_id))
        if sessions and not any(
            isinstance(s, dict)
            and s.get("session_id") == state.get("owner_session_id")
            and (s.get("host") is None or s.get("host") == state.get("host"))
            for s in sessions
        ):
            state["route_id"] = None


def _report_agents(agent_states, capture_root, state_root, repository_id, agents_out, agents_detail_out) -> None:
    if agents_out is not None:
        agents_out.extend({k: deepcopy(v) for k, v in a.items()
                           if k not in ("owner_session_id", "model", "owner_process")}
                          for a in agent_states.values())
    if agents_detail_out is not None:
        agents_detail_out.extend({**{k: v for k, v in a.items() if k != "owner_process"},
                                  "repository": str(capture_root),
                                  "repository_id": repository_id, "state_root": str(state_root)}
                                 for a in agent_states.values())


class _Store:
    """In-memory view of one repository's `route_index`, synced incrementally from SQLite.

    List reads load compact summaries from `route_summaries` (`load_summaries`), never touching
    `route_events` payloads; full `route_events` records (`load_events`) load only when one route
    is opened with `detail=True`.
    """

    def __init__(self, state_root: Path) -> None:
        self.state_root = state_root
        self._reset()

    def _reset(self) -> None:
        self.stamp: tuple | None = None
        self.dev_ino: tuple | None = None
        self.top = 0
        self.count = 0
        self.plans: dict[int, tuple[str, str | None, str | None]] = {}
        self.plan_meta: dict[int, tuple[str, str, str, str | None]] = {}
        self.plan_at: dict[str, list[int]] = {}
        self.hosts: dict[str, str] = {}
        self.closed: dict[str, str | None] = {}
        self.over: dict[str, set[str]] = {"stale": set(), "ended": set()}
        self.events: dict[str, list[int]] = {}
        self.agents: dict[tuple[str, str], list[int]] = {}
        self.agent_buckets: dict[tuple[str, str], list] = {}
        self.running_agents: set[tuple[str, str]] = set()
        self.route_agents: dict[str, set[tuple[str, str]]] = {}
        self.agents_by_id: dict[str, set[tuple[str, str]]] = {}
        self.session_agents: dict[tuple[str, str], set[tuple[str, str]]] = {}
        self.sessions: set[tuple[str, str]] = set()
        self.attached: list[tuple[str, str]] = []
        # What the state of a route that a list read does not load is derived from; `load_state_facts` fills it.
        self.facts: dict[str, dict] = {}
        self.attach_links: dict[str, dict[str, datetime]] = {}
        self.agent_ends: dict[int, tuple] = {}
        self.agent_starts: dict[tuple[str, str], datetime] = {}  # the latest recorded start of each agent
        self.agent_start_turns: dict[tuple[str, str], int] = {}
        self.agent_end_meta: dict[tuple[str, str], list[tuple[datetime, int]]] = {}
        self.agent_refused: dict[tuple[str, str], set[str]] = {}
        self.agent_event_routes: dict[tuple[str, str], set[tuple[str, bool]]] = {}
        self.hook_started: set[tuple[str, str]] = set()
        self.hook_ended: set[tuple[str, str]] = set()
        self.session_processes: dict[tuple[str, str], list[dict]] = {}  # as `_session_processes` of all records
        self.untold: list[tuple] = []  # the index rows whose events `load_state_facts` has yet to read
        self.decisions: set[str] = set()
        self.summaries: dict[int, dict] = {}
        self.records: dict[int, dict] = {}
        self._named: tuple[int, dict[str, list[dict]]] | None = None

    def sync(self) -> None:
        """Sync index rows appended since the last call, or reset if the store was deleted/replaced/rewritten."""
        stamp = db_change_stamp(self.state_root / DATABASE)
        if stamp is None:
            if self.top or self.plans or self.stamp is not None:
                self._reset()
            return
        if stamp == self.stamp:
            return
        dev_ino = stamp[0][:2] if isinstance(stamp[0], tuple) else None
        if self.dev_ino is not None and dev_ino != self.dev_ino:
            self._reset()
        with indexed_store(self.state_root) as db:
            if db is None:
                self._reset()
                return
            ev_count, ev_top = db.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM route_events").fetchone()
            after_count = db.execute("SELECT COUNT(*) FROM route_events WHERE sequence > ?", (self.top,)).fetchone()[0]
            if ev_top < self.top or self.count + after_count != ev_count:
                self._reset()
            rows = read_index_rows(db, self.top)
        self.untold.extend(rows)
        for sequence, kind, route_id, at, decision_id, host, _target, _model, session, agent, extra in rows:
            self.top = sequence
            self.count += 1
            if kind == "plan":
                self.plans[sequence] = (route_id, at, decision_id)
                self.plan_meta[sequence] = (host, _target or host, _model or "unknown", session)
                self.plan_at.setdefault(route_id, []).append(sequence)
                self.hosts[route_id] = host
                if decision_id:
                    self.decisions.add(decision_id)
                if session:
                    self.sessions.add((host, session))
            elif kind == "agent":
                ag_key = (host, agent)
                self.agents.setdefault(ag_key, []).append(sequence)
                self.agents_by_id.setdefault(agent, set()).add(ag_key)
                if route_id:
                    self.route_agents.setdefault(route_id, set()).add(ag_key)
                if session:
                    self.sessions.add((host, session))
                    self.session_agents.setdefault((host, session), set()).add(ag_key)
                turn_txt, _, ev_name = (extra or "0:ended").partition(":")
                t_num = int(turn_txt) if turn_txt.isdigit() else 0
                rank = (_event_time(at), ev_name == "ended")
                bucket = self.agent_buckets.setdefault(ag_key, [0, None, None])
                if t_num > 0:
                    if t_num > bucket[0]:
                        bucket[0], bucket[1] = t_num, rank
                    elif t_num == bucket[0] and (bucket[1] is None or rank >= bucket[1]):
                        bucket[1] = rank
                elif bucket[2] is None or rank >= bucket[2]:
                    bucket[2] = rank
                seq_r, unseq_r = bucket[1], bucket[2]
                if seq_r is None:
                    win = unseq_r
                elif unseq_r is None:
                    win = seq_r
                else:
                    win = seq_r if (seq_r, True) >= (unseq_r, False) else unseq_r
                if win is not None and not win[1]:
                    self.running_agents.add(ag_key)
                else:
                    self.running_agents.discard(ag_key)
            elif kind != "other":
                self.events.setdefault(route_id, []).append(sequence)
                if kind == "close":
                    self.closed[route_id] = extra
                elif kind == "attach":
                    self.over["stale"].discard(route_id)
                    if extra == "process":
                        self.over["ended"].discard(route_id)
                    if session:
                        self.attached.append((route_id, session))
                else:
                    self.over[kind].add(route_id)
        # Re-fetch current stamp in case `indexed_store` repaired/updated `route_index` on disk.
        self.stamp = db_change_stamp(self.state_root / DATABASE) or stamp
        self.dev_ino = self.stamp[0][:2] if isinstance(self.stamp[0], tuple) else dev_ino

    def load_state_facts(self) -> None:
        """Read what the events synced since the last call say about the state of a route. Only a list read
        derives states from it, so a hook does not pay for it."""
        if not self.untold:
            return
        with indexed_store(self.state_root) as db:
            if db is None:
                return
            facts = read_state_facts(db, self.untold)
        for sequence, kind, route_id, at, _decision, host, _target, _model, session, agent, extra in self.untold:
            fact = facts.get(sequence, {})
            if kind in ("plan", "attach") and fact.get("owner") and route_id in self.plan_at:
                plan_host, _, _, plan_session = self.plan_meta[self.plan_at[route_id][-1]]
                if session or plan_session:
                    self.session_processes.setdefault((plan_host, session or plan_session), []).append(fact["owner"])
            if kind == "plan":
                if "owner" in fact:
                    self.facts.setdefault(route_id, {})["plan_owner"] = fact["owner"]
            elif kind == "agent":
                turn_txt, _, ev_name = (extra or "0:ended").partition(":")
                t_num = int(turn_txt) if turn_txt.isdigit() else 0
                ended = ev_name == "ended"
                key = (host, agent)
                if ended:
                    self.agent_ends[sequence] = (at, fact.get("reason"), None)
                    self.agent_end_meta.setdefault(key, []).append((_event_time(at), t_num))
                elif not _is_agy_launch_hook_source(fact.get("source")):
                    self.agent_starts[key] = max(self.agent_starts.get(key, _NO_TIME), _event_time(at))
                    if t_num > self.agent_start_turns.get(key, 0):
                        self.agent_start_turns[key] = t_num
                if "refused" in fact:
                    self.agent_refused.setdefault(key, set()).update(fact["refused"])
                if route_id:
                    self.agent_event_routes.setdefault(key, set()).add((route_id, bool(fact.get("agy_source"))))
                if fact.get("hook") and route_id:
                    (self.hook_ended if ended else self.hook_started).add((route_id, at))
            elif kind == "close":
                known = self.facts.setdefault(route_id, {})
                known["status"], known["outcome"] = fact.get("status"), fact.get("outcome")
            elif kind == "attach":
                known = self.facts.setdefault(route_id, {})
                if extra == "process":
                    known["ends"] = []
                    known["worker"] = fact.get("worker")  # an owner-only attach ends the worker binding
                if "owner" in fact:
                    known["attach_owner"] = fact["owner"]
                if "subagent" in fact:
                    sub = fact["subagent"]
                    known.setdefault("subagents", set()).add(sub)
                    slot = self.attach_links.setdefault(sub, {})
                    att_dt = _event_time(fact.get("at"))
                    if route_id not in slot or att_dt > slot[route_id]:
                        slot[route_id] = att_dt
                known["launch"] = known.get("launch") or fact.get("launch", False)
            elif kind == "ended":
                known = self.facts.setdefault(route_id, {})
                known["launch"] = True
                known.setdefault("ends", []).append((fact.get("at"), fact.get("reason"), fact.get("exit_code")))
        self.untold = []

    def linked_agents(self, route_id: str) -> set[tuple[str, str]]:
        """The agents that a record links to the route, as `_agent_ends` finds them in all records."""
        found = {
            ag_key
            for ag_key in self.route_agents.get(route_id, ())
            if not (
                (route_id, True) in self.agent_event_routes.get(ag_key, ())
                and (route_id, False) not in self.agent_event_routes.get(ag_key, ())
                and route_id in self.agent_refused.get(ag_key, ())
            )
        }
        host = self.hosts.get(route_id)
        if host is None:
            return found
        for agent_id in self.facts.get(route_id, {}).get("subagents", ()):
            key = (host, agent_id)
            if key not in self.agents:
                continue
            refused = self.agent_refused.get(key, set())
            if any(not agy_src or r not in refused for r, agy_src in self.agent_event_routes.get(key, ())):
                continue
            candidates = {
                rid: dt
                for rid, dt in self.attach_links.get(agent_id, {}).items()
                if self.hosts.get(rid) == host
            }
            earlier = _earlier_run_end(
                self.agent_starts.get(key, _NO_TIME),
                self.agent_start_turns.get(key, 0),
                ((end_dt, end_turn, False) for end_dt, end_turn in self.agent_end_meta.get(key, ())),
            )
            if _attach_route_for_agent(candidates, refused, earlier) == route_id:
                found.add(key)
        return found

    def named_sessions(self) -> dict[str, list[dict]]:
        if self._named is None or self._named[0] != self.top:
            named = set(self.sessions)
            named.update((self.hosts[route_id], session) for route_id, session in self.attached if route_id in self.hosts)
            by_host: dict[str, list[dict]] = {}
            for host, session in sorted(named):
                by_host.setdefault(host, []).append({"host": host, "session_id": session})
            self._named = (self.top, by_host)
        return self._named[1]

    def load_summaries(self, sequences) -> list[dict]:
        """Compact list-only records for `sequences` from `route_summaries` (no `route_events` reads)."""
        wanted = sorted(set(sequences))
        missing = [seq for seq in wanted if seq not in self.summaries]
        if missing:
            fetched: dict[int, dict] = {}
            with indexed_store(self.state_root) as db:
                if db is not None:
                    fetched = read_event_summaries(db, missing)
            self.summaries.update(fetched)
        return [self.summaries[seq] for seq in wanted if seq in self.summaries]

    def load_events(self, sequences) -> list[dict]:
        """Full records for `sequences` from `route_events` (used only when opening a route in detail)."""
        wanted = sorted(set(sequences))
        missing = [seq for seq in wanted if seq not in self.records]
        if missing:
            fetched: dict[int, dict] = {}
            with indexed_store(self.state_root) as db:
                if db is not None:
                    fetched = read_events(db, missing)
            self.records.update(fetched)
        return [self.records[seq] for seq in wanted if seq in self.records]


_STORES: dict[str, _Store] = {}
_SNAPSHOT_LOCK = threading.RLock()


class _Repository:
    """One repository during one bounded list or single-route read."""

    def __init__(self, repo: dict, cache_decisions: bool) -> None:
        self.capture_root, self.state_root = Path(repo["capture_root"]), Path(repo["state_root"])
        self.repository_id = str(repo["repository_id"])
        self.cache_decisions = cache_decisions
        self.store = store = _STORES.setdefault(str(self.state_root), _Store(self.state_root))
        store.sync()
        store.load_state_facts()  # at once: after this read writes to the store, an open verifies it again
        self.hh_root = _resolve_howhard_root(self.capture_root, self.state_root)
        self.journal = _observation_root(self.capture_root, self.hh_root)
        self.obs_by_decision: dict[str, dict] = {}
        self.raw_observations: list[dict] = []
        self.observations_by_id: dict[str, dict] = {}
        events: list[dict] = []
        if self.journal is not None:
            store_db = self.state_root / DATABASE if (cache_decisions and (self.state_root / DATABASE).is_file()) else None
            _, self.obs_by_decision, self.raw_observations, self.observations_by_id = _load_howhard_observations(
                self.journal, store_db
            )
        if self.hh_root is not None:
            events = _decision_events(self.hh_root)

        self.open: list[int] = []
        self.finished: list[int] = []
        # Finished only by a worker-ended record: a later running or waiting agent reopens these.
        self.reopenable: set[str] = set()
        linked: set[str] = set()
        stale, ended = store.over["stale"], store.over["ended"]
        ended_candidates = [
            route_id for route_id, _, decision_id in store.plans.values()
            if route_id in ended
            and route_id not in store.closed
            and route_id not in stale
            and any(host == "claude" for host, _ in store.linked_agents(route_id))
            and not (
                decision_id
                and (obs := self.obs_by_decision.get(decision_id)) is not None
                and obs.get("outcome") in OBSERVED_STATUSES
            )
        ]
        real_ended: set[str] = set()
        if ended_candidates:
            check_seqs: list[int] = []
            for route_id in ended_candidates:
                check_seqs.extend(store.events.get(route_id, ()))
                for ag_key in store.linked_agents(route_id):
                    check_seqs.extend(store.agents.get(ag_key, ()))
            real_ended = set(_sort_route_records(store.load_summaries(check_seqs)).ended_by_route)
        non_claude_ended = {
            route_id for route_id in ended
            if not any(host == "claude" for host, _ in store.linked_agents(route_id))
        }
        real_ended.update(non_claude_ended)
        for sequence, (route_id, _, decision_id) in store.plans.items():
            obs = self.obs_by_decision.get(decision_id) if decision_id else None
            if route_id in store.closed:
                close_extra = store.closed[route_id]
                if isinstance(close_extra, str) and not close_extra.startswith("ext:"):
                    linked_obs = self.observations_by_id.get(close_extra)
                    if linked_obs is not None and not linked_obs.get("decision_id"):
                        linked.add(close_extra)
                self.finished.append(sequence)
            elif route_id in stale or (obs is not None and obs.get("outcome") in OBSERVED_STATUSES):
                self.finished.append(sequence)
            elif route_id in real_ended:
                self.finished.append(sequence)
                self.reopenable.add(route_id)
            else:
                self.open.append(sequence)
        seen: set[str] = set()
        self.decisions: list[dict] = []
        for ev in events:
            dec_id = ev.get("decision_id")
            if isinstance(dec_id, str) and dec_id and dec_id not in store.decisions and dec_id not in seen:
                seen.add(dec_id)
                self.decisions.append(ev)
        self.standalone = [o for o in self.raw_observations if str(o.get("id") or "") and str(o["id"]) not in linked]
        self.selected: set[int] = set(self.open)
        self.shown_decisions: list[dict] = []
        self.shown_standalone: list[dict] = []
        self.agent_states: dict[tuple[str, str], dict] = {}
        self.seen: frozenset = frozenset()  # see `_running_agents`
        self.runtime: list[dict] = []  # what the runtime scan shows
        self.stored_agent_records: list[dict] = []
        self.stopped: set[tuple[str, str]] = set()

    @property
    def count(self) -> int:
        return len(self.store.plans) + len(self.decisions) + len(self.standalone)

    def finished_keys(self, now_iso: str) -> list[tuple[str, str, object]]:
        plans = self.store.plans
        keys: list[tuple[str, str, object]] = [
            (plans[sequence][1] or now_iso, plans[sequence][0], sequence) for sequence in self.finished
        ]
        keys.extend((_normalize_iso_utc(ev.get("at_utc")), f"hh-{ev['decision_id'][:12]}", ev) for ev in self.decisions)
        keys.extend(
            (_normalize_iso_utc(o.get("observed_at")), _observation_route_id(str(o["id"])), o) for o in self.standalone
        )
        return keys

    def identifiers(self) -> list[tuple[tuple, object]]:
        store = self.store
        found: list[tuple[tuple, object]] = []
        for sequence, (route_id, _, decision_id) in store.plans.items():
            obs = self.obs_by_decision.get(decision_id) if decision_id else None
            execution_id = str(obs["id"]) if obs is not None and obs.get("id") else None
            if route_id in store.closed:
                close_extra = store.closed[route_id]
                if isinstance(close_extra, str):
                    if close_extra.startswith("ext:"):
                        execution_id = close_extra[4:] or execution_id
                    elif close_extra in self.observations_by_id:
                        execution_id = close_extra
            found.append(((route_id, decision_id, execution_id), sequence))
        for ev in self.decisions:
            obs = self.obs_by_decision.get(ev["decision_id"])
            execution_id = str(obs["id"]) if obs is not None and obs.get("id") else None
            found.append(((f"hh-{ev['decision_id'][:12]}", ev["decision_id"], execution_id), ev))
        found.extend(((_observation_route_id(str(o["id"])), None, str(o["id"])), o) for o in self.standalone)
        return found

    def only(self, what) -> None:
        self.selected = set()
        self.shown_decisions = []
        self.shown_standalone = []
        self.select(what)

    def select(self, what) -> None:
        if isinstance(what, int):
            self.selected.add(what)
        elif isinstance(what, dict) and "_line" in what:
            self.shown_standalone.append(what)
        else:
            self.shown_decisions.append(what)

    def records(self, *, detail: bool) -> _Records:
        store = self.store
        wanted = set(self.selected)
        for sequence in self.selected:
            route_id = store.plans[sequence][0]
            wanted.update(store.events.get(route_id, ()))
            for ag_key in store.linked_agents(route_id):
                wanted.update(store.agents.get(ag_key, ()))
        loaded = store.load_events(wanted) if detail else store.load_summaries(wanted)
        return _sort_route_records(loaded)

    def sessions(
        self, more: set[tuple[str, str]], *, detail: bool, scan_all_named: bool
    ) -> tuple[dict[str, list[dict]], dict[str, list[dict]], bool]:
        """`(sessions to read in full, sessions to read while live, has_codex)`."""
        store = self.store
        full_keys: set[tuple[str, str]] = set(more)
        has_codex = False
        records = self.records(detail=detail)
        summary_or_rec = store.records if detail else store.summaries
        for sequence in self.selected:
            route_id = store.plans[sequence][0]
            plan_rec = summary_or_rec.get(sequence) or {}
            session = records.session_by_route.get(route_id, plan_rec.get("owner_session"))
            host = store.hosts.get(route_id, "agy")
            if host == "codex":
                has_codex = True
            if isinstance(session, dict) and isinstance(session.get("session_id"), str) and session["session_id"]:
                full_keys.add((host, session["session_id"]))
            if not scan_all_named:
                for ag_key in store.linked_agents(route_id):
                    for ag_seq in store.agents.get(ag_key, ()):
                        for ag_rec in store.load_summaries([ag_seq]):
                            osid = ag_rec.get("owner_session_id")
                            if isinstance(osid, str) and osid:
                                full_keys.add((ag_key[0], osid))
        full: dict[str, list[dict]] = {}
        for host, session_id in sorted(full_keys):
            full.setdefault(host, []).append({"host": host, "session_id": session_id})
        return full, (store.named_sessions() if scan_all_named else {}), has_codex

    def fold(
        self,
        events: list[dict],
        scanned: set[tuple[str, str]],
        bounded: set[str],
        *,
        include_stored_running: bool = True,
    ) -> set[tuple[str, str]]:
        store = self.store
        named = {
            (e["host"], e["agent_id"]) for e in events
            if isinstance(e.get("host"), str) and isinstance(e.get("agent_id"), str)
        }
        agents = set(named)
        if include_stored_running:
            agents.update(store.running_agents)
        for sequence in self.selected:
            agents.update(store.linked_agents(store.plans[sequence][0]))
        for session in scanned:
            agents.update(store.session_agents.get(session, ()))
        agents.update(agent for agent in store.agents if agent[0] not in bounded)
        stored = store.load_summaries(sequence for agent in agents for sequence in store.agents.get(agent, ()))
        relevant_attaches = {
            ag_id: store.attach_links[ag_id]
            for _, ag_id in agents
            if ag_id in store.attach_links
        }
        states = _agent_events_by_agent(stored + events, route_hosts=store.hosts, attach_links=relevant_attaches)
        # Before `_selected_routes` looks for running agents, so that it loads the route of each.
        self.agent_states = _resume_seen_agents(states, _agent_events_by_agent(events))
        self.seen, self.stored_agent_records, self.runtime = _running_agents(events), stored, events
        return {
            (host, state["owner_session_id"])
            for (host, agent), state in self.agent_states.items()
            if state["state"] == "running" and (host, agent) not in named and host in bounded
            and state.get("owner_session_id") and (host, state["owner_session_id"]) not in scanned
        }

    def build(self, alive, *, detail: bool) -> list[dict]:
        records = self.records(detail=detail)
        self.agent_states = _settle_agents(self.agent_states, self.runtime, self.store.session_processes, alive)
        _validate_agent_routes(self.agent_states, records)
        decision_ids = [rec.get("decision_id") for rec in records.plans if isinstance(rec.get("decision_id"), str)]
        decision_ids.extend(ev["decision_id"] for ev in self.shown_decisions)
        relevant_attaches = {
            ag_id: self.store.attach_links[ag_id]
            for _, ag_id in self.agent_states
            if ag_id in self.store.attach_links
        }
        c = _Correlation(
            self.capture_root, self.state_root, self.repository_id, records, self.agent_states,
            self.hh_root, self.journal, self.obs_by_decision, self.observations_by_id,
            _Summaries(self.state_root, self.hh_root, self.cache_decisions, decision_ids, detail=detail),
            alive=alive, detail=detail, seen=self.seen,
            agent_ends=_agent_ends(
                records.raw + self.stored_agent_records,
                route_hosts=self.store.hosts,
                attach_links=relevant_attaches,
            ),
        )
        routes = (
            _plan_routes(c, records.plans)
            + _decision_routes(c, self.shown_decisions)
            + _observation_routes(c, self.shown_standalone)
        )
        self.stopped = c.stopped
        return routes

    def select_live_workers(self, alive) -> None:
        """Load the routes whose wrapped worker still runs: only its process shows that it works (#353)."""
        store = self.store
        for route_id, facts in store.facts.items():
            worker = facts.get("worker")
            if worker and alive(worker):
                self.selected.update(store.plan_at.get(route_id, ()))

    def unloaded_states(self, alive):
        """`(route id, state, end not recorded, contradictions)` of the planned routes this read did not load.

        They come from the indexes alone. A route with a running agent or a live worker is loaded
        (`_selected_routes`), and so is a reopenable one with a waiting agent; a closed or stale one never waits.
        """
        store = self.store
        loaded = {store.plans[sequence][0] for sequence in self.selected}
        wrong = store.hook_started - store.hook_ended  # as `_wrong_async_ended_keys`
        for route_id, sequences in store.plan_at.items():
            if route_id in loaded:
                continue
            facts = store.facts.get(route_id, {})
            decision_id = store.plans[sequences[-1]][2]
            obs = self.obs_by_decision.get(decision_id) if decision_id else None
            link = store.closed.get(route_id)
            if link:
                if link.startswith("ext:"):
                    obs = {"outcome": facts.get("outcome")}
                else:
                    obs = self.observations_by_id.get(link, obs)
            grade = obs.get("outcome") if obs and obs.get("outcome") in OBSERVED_STATUSES else None
            close_status = facts.get("status") if route_id in store.closed else None
            agents = store.linked_agents(route_id)
            ends_of = {
                agent: [end for seq in store.agents.get(agent, ()) if (end := store.agent_ends.get(seq))]
                for agent in agents
            }
            ended = [end for end in facts.get("ends", ()) if not (end[1] == "completed" and (route_id, end[0]) in wrong)]
            recorded, agent_ends = _recorded_ends(agents, ends_of, store.agent_starts, ended[-1] if ended else None)
            owner = facts.get("attach_owner") or facts.get("plan_owner")
            contradictions = _route_contradictions(close_status, grade)
            state = derive_state(
                contradictions=contradictions, busy=False, grade=grade, close_status=close_status,
                launched=bool(facts.get("launch")) or route_id in store.route_agents,
                gone=route_id in store.over["stale"] or (owner is not None and not alive(owner)),
                waiting=False, ends=recorded or agent_ends,  # as `_plan_routes` for such a route
            )
            yield route_id, state, state in GRADES and not recorded, contradictions


def _bounded_tracker_events(
    requests: list[tuple[dict, dict, Path | None, bool]],
    reads: SourceReads,
    *,
    scan_all_named: bool,
) -> tuple[list[list[dict]], list[set[tuple[str, str]]], set[str]]:
    """Runtime-state events for each `(full_sessions, live_sessions, project_root, has_codex)` request."""
    if _batch_tracker_events is not _DEFAULT_BATCH_TRACKER_EVENTS:
        merged = [
            ({h: [*full.get(h, ()), *live.get(h, ())] for h in set(full) | set(live)}, root)
            for full, live, root, _ in requests
        ]
        return _batch_tracker_events(merged, reads), [set() for _ in requests], set()

    events: list[list[dict]] = [[] for _ in requests]
    read: list[set[tuple[str, str]]] = [set() for _ in requests]
    bounded: set[str] = set()
    for host in registered_agents():
        if not scan_all_named and not any(
            full.get(host) or live.get(host) or (host == "codex" and has_codex)
            for full, live, _, has_codex in requests
        ):
            bounded.add(host)
            continue
        try:
            tracker_factory = getattr(get_adapter(host), "native_agent_tracker", None)
            tracker = tracker_factory() if callable(tracker_factory) else None
        except Exception:
            continue
        if tracker is None:
            continue
        asked = [(list(full.get(host, ())), list(live.get(host, ())), root) for full, live, root, _ in requests]
        scan_live = getattr(tracker, "scan_live", None)
        found = None
        if callable(scan_live):
            try:
                found = scan_live(asked, reads=reads)
            except Exception:
                found = None
        if found is not None:
            bounded.add(host)
        for n, (full, live, root) in enumerate(asked):
            if found is not None:
                scanned, held = found[n]
                read[n].update((host, s["session_id"]) for s in full if isinstance(s.get("session_id"), str))
                read[n].update((host, session) for session in held)
            else:
                try:
                    scanned = _scan_with(tracker, full + live, root, reads)
                except Exception:
                    continue
            events[n].extend(e for e in (scanned or []) if isinstance(e, dict))
    return events, read, bounded


def _repositories(router, all_repos: bool) -> list[_Repository]:
    cache_decisions = os.environ.get("AGROUTE_IN_PRE_PLAN") != "1"
    if cache_decisions and writable_store(router.config.state_root) and _resolve_howhard_root(
        router.config.capture_root, router.config.state_root
    ) is not None:
        try:
            with _usage_locked(router.config):
                claim(router.config)
        except StoreWriteError:
            cache_decisions = False  # reading goes on without a store to keep the summaries in
    repos = registered_repositories(router.config) if all_repos else [
        {
            "capture_root": str(router.config.capture_root),
            "state_root": str(router.config.state_root),
            "repository_id": router.config.project_identity or router.config.capture_root.name,
        }
    ]
    return [_Repository(repo, cache_decisions) for repo in repos if repo["state_root"] not in router.unreadable_stores]


def _skipping_unreadable(router, all_repos: bool, read):
    """`read(repositories)`, without the stores of other repositories that cannot be read.

    `router.unreadable_stores` then names them with the error of each.
    """
    others = router.stores_without_record
    if others is None:
        others = stores_without_record(router.config) if all_repos else {}
    router.unreadable_stores = {path: fault for path, fault in others.items() if fault is not None}
    while True:
        try:
            return read(_repositories(router, all_repos))
        except RouteStoreError as exc:
            root = str(exc.root)
            if not all_repos or root == str(router.config.state_root) or root in router.unreadable_stores:
                raise
            router.unreadable_stores[root] = str(exc)


def _liveness(reads: SourceReads):
    """`is_process_alive`, checked once per process in one read."""

    def alive(process: dict) -> bool:
        key = ("alive", process.get("pid"), process.get("boot_id"), process.get("start_token"))
        return reads.once(key, lambda: is_process_alive(process))

    return alive


def _selected_routes(
    repositories: list[_Repository],
    *,
    detail: bool,
    follow_agents: bool,
    scan_all_named: bool = True,
) -> tuple[list[dict], list[dict]]:
    reads = SourceReads()
    alive = _liveness(reads)
    if follow_agents:
        for repository in repositories:
            repository.select_live_workers(alive)

    owners: dict[str, list[_Repository]] = {}
    for repository in repositories:
        for route_id in repository.store.plan_at:
            owners.setdefault(route_id, []).append(repository)

    if any(repository.selected for repository in repositories) or scan_all_named:
        more: list[set[tuple[str, str]]] = [set() for _ in repositories]
        for _ in range(4):
            reqs = []
            for n, repository in enumerate(repositories):
                full, live_only, has_codex = repository.sessions(
                    more[n], detail=detail, scan_all_named=scan_all_named
                )
                root = (
                    repository.capture_root
                    if (scan_all_named or has_codex or "codex" in full)
                    else None
                )
                reqs.append((full, live_only, root, has_codex))
            events, read, bounded = _bounded_tracker_events(reqs, reads, scan_all_named=scan_all_named)
            again = False
            for n, repository in enumerate(repositories):
                needed = (
                    repository.fold(
                        events[n], read[n], bounded, include_stored_running=scan_all_named
                    )
                    - more[n]
                )
                more[n] |= needed
                again = again or bool(needed)
            if follow_agents:
                for running in repositories:
                    for state in running.agent_states.values():
                        if not state["route_id"] or not (state["state"] == "running" or state.get("resumable")):
                            continue
                        for repository in owners.get(state["route_id"], ()):
                            if state["state"] != "running" and state["route_id"] not in repository.reopenable:
                                continue
                            plans = set(repository.store.plan_at[state["route_id"]])
                            if not plans <= repository.selected:
                                repository.selected |= plans
                                again = True
            if not again:
                break

    routes: list[dict] = []
    agent_states: list[dict] = []
    for repository in repositories:
        routes.extend(repository.build(alive, detail=detail))
    # The hooks copy an agent's events to each repository of its session: what one of them stops, all do.
    stopped = set().union(*(repository.stopped for repository in repositories))
    for repository in repositories:
        reported: list[dict] = []
        _report_agents(
            repository.agent_states, repository.capture_root, repository.state_root, repository.repository_id,
            None, reported,
        )
        agent_states.extend(
            a for a in reported
            if a["state"] != "running" or (a["host"], a["agent_id"]) not in stopped
        )
    routes.sort(key=lambda r: (r["created_at"], r["route_id"]), reverse=True)
    wrapped_live = _wrapped_live(routes)
    recorded = {a["route_id"] for a in agent_states if a["state"] == "running" and a.get("route_id") in owners}
    for route in routes:
        route.pop("agent_ids", None)
        route["running_verified"] = route["route_id"] in wrapped_live or route["route_id"] in recorded
    return routes, agent_states


def _wrapped_live(routes: list[dict]) -> set[str]:
    # A worker that still runs counts, whatever was written about its route: closed, graded or stale (#353).
    return {
        r["route_id"]
        for r in routes
        if r.get("worker_process") is not None
        and r.get("worker_alive") is True
        and r.get("run_state") == "running"
        and r.get("run_evidence") == "deterministic"
    }


def _unrouted(agent_states: list[dict], linked: set[tuple[str, str]], state: str) -> dict[tuple[str, str], dict]:
    """The agents started outside agr that are `working` or `waiting`, one entry per (host, agent id)."""
    found: dict[tuple[str, str], dict] = {}
    for agent in sorted(agent_states, key=lambda a: (a["host"], a["agent_id"], a["repository_id"])):
        identity = (agent["host"], agent["agent_id"])
        running = agent["state"] == "running"
        wanted = running if state == "working" else not running and bool(agent.get("resumable"))
        if not wanted or identity in linked:
            continue
        repository = {k: agent.get(k) for k in ("repository", "repository_id", "state_root")}
        entry = found.setdefault(identity, {
            **{k: agent.get(k) for k in ("host", "agent_id", "source", "at", "model",
                                          "owner_session_id", "repository", "repository_id", "state_root")},
            "state": state,
        })
        memberships = entry.setdefault("repositories", [])
        if repository not in memberships:
            memberships.append(repository)
    return found


def _state_counts(counted, working_outside: int, waiting_outside: int) -> dict:
    """The states screen's numbers: each planned route under one state, or under one contradiction."""
    states = dict.fromkeys(STATES, 0)
    end_not_recorded = dict.fromkeys(GRADES, 0)
    contradictions = dict.fromkeys(CONTRADICTION_MEANINGS, 0)
    for state, missing, kinds in counted:
        if state is None:
            contradictions[kinds[0]] += 1
        elif missing:
            end_not_recorded[state] += 1
        else:
            states[state] += 1
    return {
        "states": states,
        "end_not_recorded": end_not_recorded,
        "contradictions": contradictions,
        "outside_agr": {"working": working_outside, "waiting": waiting_outside},
    }


def build_snapshot(
    router, *, all_repos: bool = True, now=None, limit: int | None = 200, detail: bool = False
) -> dict:
    """Build a usage + routes snapshot for the TUI and CLI.

    `routes` holds every route that is open (`routed` or `review`), works, or has a verified running agent,
    plus the `limit` newest finished routes (`limit=None` loads all of them). By default (`detail=False`),
    rows omit `DETAIL_FIELDS` (`invocation`, `forecasts`, `note`, `task_text`) and read only the compact
    indexes. Counts (`route_count`, `routed_count`, `observed_count`, `state_counts`) cover all history.
    """
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise AgRouteError("limit: expected a non-negative integer")

    def read(repositories):
        now_iso = format_timestamp(datetime.now(timezone.utc))
        keys = [(key, repository) for repository in repositories for key in repository.finished_keys(now_iso)]
        if limit is not None:
            keys = heapq.nlargest(limit, keys, key=lambda item: item[0][:2])
        for (_, _, what), repository in keys:
            repository.select(what)
        routes, agent_states = _selected_routes(repositories, detail=detail, follow_agents=True, scan_all_named=True)
        alive = _liveness(SourceReads())
        unloaded = [
            (str(repository.state_root), *found)
            for repository in repositories for found in repository.unloaded_states(alive)
        ]
        return repositories, routes, agent_states, unloaded

    with _SNAPSHOT_LOCK:
        now_dt = _now_utc(now)
        repositories, routes, agent_states, unloaded = _skipping_unreadable(router, all_repos, read)
        usage = router.usage_show(now=now)

    # Every route agr planned once, loaded or not: the state counts cover all history.
    counted = {(root, route_id): (state, missing, kinds) for root, route_id, state, missing, kinds in unloaded}
    counted.update(
        ((r["state_root"], r["route_id"]), (r["state"], r["end_not_recorded"], r["contradictions"]))
        for r in routes if r.get("route_status") is not None
    )
    route_count = sum(repository.count for repository in repositories)
    routed_count = sum(1 for r in routes if r.get("route_status") in ("routed", "review"))
    wrapped_live = _wrapped_live(routes)
    running_agents = {
        (a["host"], a["agent_id"])
        for a in agent_states
        if a["state"] == "running" and a.get("route_id") not in wrapped_live
    }
    running_reported_count = sum(
        1
        for r in routes
        if r.get("route_status") in ("routed", "review")
        and r.get("run_state") == "running"
        and r.get("run_evidence") == "model"
    )
    waiting_count = sum(1 for r in routes if r.get("run_state") == "waiting")
    if limit is not None:
        over = [
            r for r in routes
            if r.get("route_status") not in ("routed", "review") and not r["running_verified"]
            and r.get("state") != "working"  # a working route is always listed
        ]
        beyond = {id(r) for r in over[limit:]}
        routes = [r for r in routes if id(r) not in beyond]
    route_ids = {route_id for repository in repositories for route_id in repository.store.plan_at}
    linked_agents = {(a["host"], a["agent_id"]) for a in agent_states if a.get("route_id") in route_ids}
    unrouted_by_identity, waiting_by_identity = (
        _unrouted(agent_states, linked_agents, state) for state in ("working", "waiting")
    )
    waiting_unrouted = [v for k, v in waiting_by_identity.items() if k not in unrouted_by_identity]
    return {
        "format": SNAPSHOT_FORMAT,
        "captured_at": format_timestamp(now_dt),
        "default_host": router.config.default_host,
        "agents": usage["agents"],
        "routed_count": routed_count,
        "observed_count": route_count - routed_count,
        "route_count": route_count,
        "running_verified_count": len(wrapped_live) + len(running_agents),
        "running_reported_count": running_reported_count,
        "waiting_count": waiting_count,
        "state_counts": _state_counts(counted.values(), len(unrouted_by_identity), len(waiting_unrouted)),
        "unrouted_agents": list(unrouted_by_identity.values()),
        "waiting_unrouted_agents": waiting_unrouted,
        "routes": routes,
    }


def show_route(router, identifier: str, *, all_repos: bool = True, now=None) -> dict:
    """Resolve and load one route in full (`detail=True`) directly via the indexes."""
    needle = (identifier or "").strip()
    if not needle:
        raise AgRouteError("show: route identifier must be non-empty")

    def read(repositories):
        known = [
            (repository, ids, what)
            for repository in repositories
            for ids, what in repository.identifiers()
        ]
        found = [item for item in known if needle in item[1]]
        if len(found) > 1:
            raise AgRouteError(f"show: identifier '{needle}' matched multiple routes")
        if not found:
            found = [
                item
                for item in known
                if any(isinstance(value, str) and value.startswith(needle) for value in item[1])
            ]
            if len(found) > 1:
                raise AgRouteError(f"show: prefix '{needle}' is ambiguous ({len(found)} matches)")
            if not found:
                raise AgRouteError(f"show: unknown route '{needle}'")
        repository, _, what = found[0]
        repository.only(what)
        routes, _ = _selected_routes(
            [repository], detail=True, follow_agents=False, scan_all_named=False
        )
        if not routes:
            raise AgRouteError(f"show: the stored record of route '{needle}' cannot be read")
        return routes[0]

    with _SNAPSHOT_LOCK:
        return _skipping_unreadable(router, all_repos, read)


def load_route_detail(row: dict) -> dict:
    """Load the full `detail=True` record for a single list `row` from its owning repository."""
    if not isinstance(row, dict) or row.get("unrouted_agent") or all(k in row for k in DETAIL_FIELDS):
        return row
    repo_path = row.get("repository")
    route_id = row.get("route_id")
    if not isinstance(repo_path, str) or not repo_path or not isinstance(route_id, str) or not route_id:
        return row
    capture_root = Path(repo_path)
    raw_sr = row.get("state_root")
    if isinstance(raw_sr, str) and raw_sr:
        state_root = Path(raw_sr)
    else:
        if not capture_root.exists():
            return row
        try:
            state_root = load_config(None, project=capture_root, include_user_config=False).state_root
        except ConfigApprovalError:
            return row
    if not capture_root.exists() and not state_root.exists():
        return row
    repo_entry = {
        "capture_root": str(capture_root),
        "state_root": str(state_root),
        "repository_id": str(row.get("repository_id") or capture_root.name),
    }
    cache_decisions = os.environ.get("AGROUTE_IN_PRE_PLAN") != "1"
    with _SNAPSHOT_LOCK:
        repository = _Repository(repo_entry, cache_decisions)
        match = next((what for ids, what in repository.identifiers() if ids[0] == route_id), None)
        if match is None:
            return row
        repository.only(match)
        routes, _ = _selected_routes(
            [repository], detail=True, follow_agents=False, scan_all_named=False
        )
        return routes[0] if routes else row


def find_route(snapshot: dict, identifier: str) -> dict:
    """Resolve one route from an in-memory snapshot dict by exact or prefix match."""
    needle = (identifier or "").strip()
    if not needle:
        raise AgRouteError("show: route identifier must be non-empty")
    routes = snapshot.get("routes") or []
    exact = [
        r
        for r in routes
        if needle in (r.get("route_id"), r.get("decision_id"), r.get("execution_id"))
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise AgRouteError(f"show: identifier '{needle}' matched multiple routes")
    prefix = [
        r
        for r in routes
        if (isinstance(r.get("route_id"), str) and r["route_id"].startswith(needle))
        or (isinstance(r.get("decision_id"), str) and r["decision_id"].startswith(needle))
        or (isinstance(r.get("execution_id"), str) and r["execution_id"].startswith(needle))
    ]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        raise AgRouteError(f"show: prefix '{needle}' is ambiguous ({len(prefix)} matches)")
    raise AgRouteError(f"show: unknown route '{needle}'")


class _NullSummaries:
    """No-op receipt summary provider for hook lookups that never read decision text or forecasts."""

    def get(self, decision_id: str | None) -> dict | None:
        return None


def _needs_hook_tracker(records: _Records, plans: list[dict], alive) -> bool:
    for rec in plans:
        rid = str(rec.get("route_id") or "")
        if rid in records.ended_by_route:
            return True
        owner_proc = records.attach_by_route.get(rid, rec.get("owner_process"))
        if isinstance(owner_proc, dict) and alive(owner_proc) is False:
            return True
        worker_proc = records.worker_by_route.get(rid)
        if isinstance(worker_proc, dict) and alive(worker_proc) is False:
            return True
    return False


def _filter_hook_plans(
    records: _Records,
    plans: list[dict],
    *,
    host: str | None,
    target_agent: str | None,
    execution_mode: str | None,
    model_matcher,
    session_id: str | None,
    include_unowned: bool,
    open_only: bool,
    obs_by_decision: dict[str, dict],
) -> list[dict]:
    kept_plans: list[dict] = []
    for rec in plans:
        rid = str(rec.get("route_id") or "")
        if not rid:
            continue
        host_agent = str(rec.get("host_agent") or "agy")
        resolved = rec.get("resolved_target") if isinstance(rec.get("resolved_target"), dict) else {}
        rec_target = str(rec.get("target_agent") or resolved.get("agent") or host_agent)
        rec_model = str(resolved.get("model") or "unknown")
        mode = str(rec.get("execution_mode") or ("native" if host_agent == rec_target else "cli"))
        if host is not None and host_agent != host:
            continue
        if target_agent is not None and rec_target != target_agent:
            continue
        if model_matcher is not None and not model_matcher(rec_model):
            continue
        if execution_mode is not None and mode != execution_mode:
            continue
        if session_id is not None:
            owner_sess = records.session_by_route.get(rid, rec.get("owner_session"))
            owner_sid = owner_sess.get("session_id") if isinstance(owner_sess, dict) else None
            if include_unowned:
                if owner_sid not in (None, session_id):
                    continue
            elif owner_sid != session_id:
                continue
        if open_only:
            if rid in records.close_by_route or rid in records.stale_by_route:
                continue
            dec_id = rec.get("decision_id")
            obs = obs_by_decision.get(dec_id) if isinstance(dec_id, str) and dec_id else None
            if isinstance(obs, dict) and obs.get("outcome") in OBSERVED_STATUSES:
                continue
        kept_plans.append(rec)
    return kept_plans


def _hook_tracked_sessions(records: _Records, plans: list[dict]) -> dict[str, list[dict]]:
    tracked: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    for rec in plans:
        rid = str(rec.get("route_id") or "")
        sess = records.session_by_route.get(rid, rec.get("owner_session"))
        if isinstance(sess, dict) and isinstance(sess.get("session_id"), str) and sess["session_id"]:
            host = str(rec.get("host_agent") or "agy")
            key = (host, sess["session_id"])
            if key not in seen:
                seen.add(key)
                tracked.setdefault(host, []).append({"host": host, "session_id": sess["session_id"]})
    for rec in records.raw:
        if rec.get("format") == AGENT_EVENT_FORMAT:
            host = rec.get("host")
            owner_sid = rec.get("owner_session_id")
            if isinstance(host, str) and host and isinstance(owner_sid, str) and owner_sid:
                key = (host, owner_sid)
                if key not in seen:
                    seen.add(key)
                    tracked.setdefault(host, []).append({"host": host, "session_id": owner_sid})
    return tracked


def live_bound_worker_pids(state_root: Path) -> set[int]:
    """Return PIDs of currently live `worker_process` attachments in `state_root` via `route_index`."""
    db_path = state_root / DATABASE
    if db_path.is_symlink() or not db_path.is_file():
        return set()
    with indexed_store(state_root) as db:
        if db is None:
            return set()
        seqs = [
            row[0]
            for row in db.execute("SELECT sequence FROM indexed WHERE kind='attach' AND extra='process' ORDER BY sequence")
        ]
        if not seqs:
            return set()
        attaches = read_event_summaries(db, seqs)
    worker_by_route: dict[str, dict] = {}
    for seq in seqs:
        rec = attaches.get(seq)
        if rec is None:
            continue
        rid = rec.get("route_id")
        if not isinstance(rid, str) or not rid:
            continue
        wp = rec.get("worker_process")
        if isinstance(wp, dict):
            worker_by_route[rid] = wp
        elif isinstance(rec.get("owner_process"), dict):
            worker_by_route.pop(rid, None)
    return {
        wp["pid"]
        for wp in worker_by_route.values()
        if isinstance(wp.get("pid"), int) and is_process_alive(wp) is True
    }


def _conflicting_attach_links(
    db: sqlite3.Connection, attached_ids, exclude_seqs: set[int]
) -> tuple[dict[str, str], dict[str, dict[str, datetime]]]:
    """Return `(hosts, attach_links)` for other routes in `db` that also attach any id in `attached_ids`."""
    wanted = set(attached_ids)
    if not wanted:
        return {}, {}
    other_seqs = [
        seq for (seq,) in db.execute(
            "SELECT i.sequence FROM indexed i JOIN indexed_summaries s ON s.sequence = i.sequence "
            "WHERE i.kind = 'attach' AND instr(s.summary, 'subagent_id') > 0"
        )
        if seq not in exclude_seqs
    ]
    if not other_seqs:
        return {}, {}
    hosts: dict[str, str] = {}
    attach_links: dict[str, dict[str, datetime]] = {}
    conflict_rids: set[str] = set()
    for rec in read_event_summaries(db, other_seqs).values():
        sub = rec.get("subagent_id")
        rid = rec.get("route_id")
        if isinstance(sub, str) and sub in wanted and isinstance(rid, str) and rid:
            conflict_rids.add(rid)
            slot = attach_links.setdefault(sub, {})
            dt = _event_time(rec.get("attached_at"))
            if rid not in slot or dt > slot[rid]:
                slot[rid] = dt
    if conflict_rids:
        marks = ",".join("?" for _ in conflict_rids)
        for rid, rhost in db.execute(
            f"SELECT route_id, host FROM indexed WHERE kind='plan' AND route_id IN ({marks}) ORDER BY sequence",
            sorted(conflict_rids),
        ):
            if isinstance(rid, str) and rid:
                hosts[rid] = rhost or "agy"
    return hosts, attach_links


def _select_hook_records_by_ids(
    state_root: Path,
    route_ids,
    *,
    host: str | None,
    target_agent: str | None,
    open_only: bool,
    model_matcher,
    detail: bool,
) -> tuple[_Records | None, set[int], dict[str, str], dict[str, dict[str, datetime]]]:
    wanted_ids = sorted({rid for rid in route_ids if isinstance(rid, str) and rid})
    if not wanted_ids:
        return None, set(), {}, {}
    with indexed_store(state_root) as db:
        if db is None:
            return None, set(), {}, {}
        marks = ",".join("?" for _ in wanted_ids)
        ix_rows = db.execute(
            f"SELECT sequence, kind, route_id, host, target_agent, model FROM indexed "
            f"WHERE route_id IN ({marks}) ORDER BY sequence",
            wanted_ids,
        ).fetchall()
        seqs_by_rid: dict[str, list[int]] = {}
        matched_rids: set[str] = set()
        closed_or_stale: set[str] = set()
        for seq, kind, rid, p_host, p_target, p_model in ix_rows:
            if not isinstance(rid, str) or not rid:
                continue
            seqs_by_rid.setdefault(rid, []).append(seq)
            if kind in ("close", "stale"):
                closed_or_stale.add(rid)
            elif kind == "plan":
                if host is not None and (p_host or "agy") != host:
                    continue
                if target_agent is not None and (p_target or p_host or "agy") != target_agent:
                    continue
                if model_matcher is not None and not model_matcher(p_model or "unknown"):
                    continue
                matched_rids.add(rid)
        if open_only:
            matched_rids -= closed_or_stale
        if not matched_rids:
            return None, set(), {}, {}
        wanted_seqs = [seq for rid in matched_rids for seq in seqs_by_rid.get(rid, ())]
        loaded_map = read_events(db, wanted_seqs) if detail else read_event_summaries(db, wanted_seqs)
        agent_ids = {
            (rec.get("host"), rec.get("agent_id"))
            for rec in loaded_map.values()
            if rec.get("format") == AGENT_EVENT_FORMAT
            and isinstance(rec.get("host"), str)
            and isinstance(rec.get("agent_id"), str)
        }
        attached = sorted({agent_id for _, agent_id in _attached_agents(loaded_map.values())})
        extra_hosts: dict[str, str] = {}
        extra_attaches: dict[str, dict[str, datetime]] = {}
        if attached:  # one scan for all of them: the index has none for agents
            marks = ",".join("?" for _ in attached)
            agent_ids.update(db.execute(
                f"SELECT host, agent FROM indexed WHERE kind='agent' AND agent IN ({marks})", attached))
            extra_hosts, extra_attaches = _conflicting_attach_links(db, attached, set(loaded_map))
        if agent_ids:
            extra_agent_seqs: list[int] = []
            for ag_host, ag_id in sorted(agent_ids):
                for (seq,) in db.execute(
                    "SELECT sequence FROM indexed WHERE kind='agent' AND host=? AND agent=?",
                    (ag_host, ag_id),
                ):
                    if seq not in loaded_map:
                        extra_agent_seqs.append(seq)
            if extra_agent_seqs:
                loaded_map.update(read_event_summaries(db, extra_agent_seqs))
    return _sort_route_records([loaded_map[seq] for seq in sorted(loaded_map)]), set(loaded_map), extra_hosts, extra_attaches


def _select_hook_records_from_store(
    store: _Store,
    *,
    session_id: str | None,
    include_unowned: bool,
    host: str | None,
    target_agent: str | None,
    open_only: bool,
    model_matcher,
    detail: bool,
    obs_loader,
) -> tuple[_Records | None, set[int], dict[str, str], dict[str, dict[str, datetime]]]:
    store.sync()
    attached_sessions: dict[str, set[str]] = {}
    for rid, sess in store.attached:
        attached_sessions.setdefault(rid, set()).add(sess)

    candidate_seqs: list[int] = []
    candidate_rids: set[str] = set()
    for seq, (rid, _, _) in store.plans.items():
        if open_only and (rid in store.closed or rid in store.over["stale"]):
            continue
        p_host, p_target, p_model, p_sess = store.plan_meta[seq]
        if host is not None and p_host != host:
            continue
        if target_agent is not None and p_target != target_agent:
            continue
        if model_matcher is not None and not model_matcher(p_model):
            continue
        if session_id is not None:
            att = attached_sessions.get(rid, ())
            if include_unowned:
                if p_sess not in (None, session_id) and session_id not in att:
                    continue
            elif p_sess != session_id and session_id not in att:
                continue
        candidate_seqs.append(seq)
        candidate_rids.add(rid)
    if not candidate_seqs:
        return None, set(), {}, {}

    obs_by_decision, _ = obs_loader()
    if open_only and obs_by_decision:
        filtered_seqs: list[int] = []
        filtered_rids: set[str] = set()
        for seq in candidate_seqs:
            rid, _, dec_id = store.plans[seq]
            obs = obs_by_decision.get(dec_id) if dec_id else None
            if rid not in store.closed and isinstance(obs, dict) and obs.get("outcome") in OBSERVED_STATUSES:
                continue
            filtered_seqs.append(seq)
            filtered_rids.add(rid)
        candidate_seqs, candidate_rids = filtered_seqs, filtered_rids
        if not candidate_seqs:
            return None, set(), {}, {}

    wanted_seqs = set(candidate_seqs)
    for rid in candidate_rids:
        wanted_seqs.update(store.events.get(rid, ()))
        for ag_key in store.route_agents.get(rid, ()):
            wanted_seqs.update(store.agents.get(ag_key, ()))
    loaded = store.load_events(wanted_seqs) if detail else store.load_summaries(wanted_seqs)
    attached_ids = {agent_id for _, agent_id in _attached_agents(loaded)}
    attached = {
        seq for agent_id in attached_ids
        for key in store.agents_by_id.get(agent_id, ()) for seq in store.agents[key]
    } - wanted_seqs
    if attached:  # the events of an agent that only an attach links to its route
        wanted_seqs |= attached
        loaded = store.load_events(wanted_seqs) if detail else store.load_summaries(wanted_seqs)
    extra_hosts: dict[str, str] = {}
    extra_attaches: dict[str, dict[str, datetime]] = {}
    if attached_ids:
        if not store.untold:
            extra_hosts = store.hosts
            extra_attaches = {ag_id: store.attach_links[ag_id] for ag_id in attached_ids if ag_id in store.attach_links}
        else:
            with indexed_store(store.state_root) as db:
                if db is not None:
                    extra_hosts, extra_attaches = _conflicting_attach_links(db, attached_ids, wanted_seqs)
    return _sort_route_records(loaded), wanted_seqs, extra_hosts, extra_attaches


def load_hook_routes(
    capture_root: Path,
    state_root: Path,
    repository_id: str,
    *,
    route_ids=None,
    session_id: str | None = None,
    include_unowned: bool = False,
    host: str | None = None,
    target_agent: str | None = None,
    execution_mode: str | None = None,
    open_only: bool = True,
    model_matcher=None,
    detail: bool = False,
    need_observations: bool = True,
    run_trackers: bool = True,
    skip_trackers_unless_ended: bool = False,
) -> list[dict]:
    """Load only matching planned routes from `state_root` via `route_index`, skipping unrelated history."""
    db_path = state_root / DATABASE
    if db_path.is_symlink() or not db_path.is_file():
        return []

    reads = SourceReads()

    def alive(process: dict) -> bool:
        key = ("alive", process.get("pid"), process.get("boot_id"), process.get("start_token"))
        return reads.once(key, lambda: is_process_alive(process))

    hh_root = _resolve_howhard_root(capture_root, state_root)
    journal = _observation_root(capture_root, hh_root)
    obs_cache: tuple[dict[str, dict], dict[str, dict]] | None = None

    def load_obs() -> tuple[dict[str, dict], dict[str, dict]]:
        nonlocal obs_cache
        if obs_cache is None:
            if need_observations and journal is not None:
                _, by_dec, _, by_id = _load_howhard_observations(journal, None)
                obs_cache = (by_dec, by_id)
            else:
                obs_cache = ({}, {})
        return obs_cache

    store: _Store | None = None
    if route_ids is not None:
        records, wanted_seqs, extra_hosts, extra_attaches = _select_hook_records_by_ids(
            state_root,
            route_ids,
            host=host,
            target_agent=target_agent,
            open_only=open_only,
            model_matcher=model_matcher,
            detail=detail,
        )
    else:
        store = _STORES.setdefault(str(state_root), _Store(state_root))
        records, wanted_seqs, extra_hosts, extra_attaches = _select_hook_records_from_store(
            store,
            session_id=session_id,
            include_unowned=include_unowned,
            host=host,
            target_agent=target_agent,
            open_only=open_only,
            model_matcher=model_matcher,
            detail=detail,
            obs_loader=load_obs,
        )
    if records is None:
        return []

    obs_by_decision, observations_by_id = load_obs()
    plans = _filter_hook_plans(
        records,
        records.plans,
        host=host,
        target_agent=target_agent,
        execution_mode=execution_mode,
        model_matcher=model_matcher,
        session_id=session_id,
        include_unowned=include_unowned,
        open_only=open_only,
        obs_by_decision=obs_by_decision,
    )
    if not plans:
        return []

    agent_records = list(records.raw)
    scanned_events: list[dict] = []  # what the runtime scan shows now
    if run_trackers and (not skip_trackers_unless_ended or _needs_hook_tracker(records, plans, alive)):
        tracked = _hook_tracked_sessions(records, plans)
        if tracked:
            if store is not None:
                extra_seqs: set[int] = set()
                for t_host, sess_list in tracked.items():
                    for sess_entry in sess_list:
                        for ag_key in store.session_agents.get((t_host, sess_entry["session_id"]), ()):
                            extra_seqs.update(store.agents.get(ag_key, ()))
                extra_seqs -= wanted_seqs
                if extra_seqs:
                    agent_records.extend(store.load_summaries(extra_seqs))
            else:
                with indexed_store(state_root) as db:
                    if db is not None:
                        extra = {s for h, sl in tracked.items() for se in sl for (s,) in db.execute(
                            "SELECT sequence FROM indexed WHERE kind='agent' AND host=? AND session=?", (h, se["session_id"])
                        )} - wanted_seqs
                        agent_records.extend(read_event_summaries(db, sorted(extra)).values())
            has_codex = "codex" in tracked
            scanned, _, _ = _bounded_tracker_events(
                [(tracked, {}, capture_root if has_codex else None, has_codex)],
                reads,
                scan_all_named=False,
            )
            scanned_events = scanned[0]
            agent_records.extend(scanned_events)

    agent_states = _settle_agents(
        _agent_events_by_agent(agent_records, route_hosts=extra_hosts, attach_links=extra_attaches),
        scanned_events, _session_processes(records), alive,
        recorded=lru_cache(maxsize=None)(lambda session: _recorded_session_processes(state_root, session)),
    )
    _validate_agent_routes(agent_states, records)
    c = _Correlation(
        capture_root, state_root, repository_id, records, agent_states, hh_root, journal,
        obs_by_decision, observations_by_id, _NullSummaries(), alive=alive, detail=detail,
        # as a list read, so that a hook does not decide differently than agr list
        seen=_running_agents(scanned_events),
        agent_ends=_agent_ends(records.raw, route_hosts=extra_hosts, attach_links=extra_attaches),
    )
    return _plan_routes(c, plans)
