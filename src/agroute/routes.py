"""Durable model-route log, howhard decision correlation, and TUI/CLI snapshot builder."""

from __future__ import annotations

import atexit
from copy import deepcopy
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import NamedTuple

from .files import atomic_write
from .liveness import (
    capture_cli_attach_process,
    capture_process_identity,
    discover_owner_process,
    discover_owner_session,
    is_process_alive,
)
from .price_store import planned_cell_price
from .route_store import (
    CHANGED_STORES,
    DATABASE,
    _ROUTE_EVENTS,
    _SUMMARY_MISS,
    append_route_records,
    decision_summary,
    decision_summary_final,
    howhard_payload_decisions,
    read_route_records,
    read_route_records_kept,
    writable_store,
)
from .state import check, claim, git_path, store_write_error
from .usage import _now_utc, _usage_locked, reconcile_reservation_on_close_locked
from .adapters import get_adapter
from . import snapshot_cache, source_reads
from .source_reads import KEPT, SourceReads, db_change_stamp, kept
from .validation import AgRouteError, effort_id, format_timestamp, number, registered_agents, text

SNAPSHOT_FORMAT = "agroute-snapshot-v1"
REPOS_FORMAT = "agroute-repositories-v1"
ROUTE_CLOSE_FORMAT = "agroute-route-close-v1"
ROUTE_ATTACH_FORMAT = "agroute-route-attach-v1"
ROUTE_ENDED_FORMAT = "agroute-route-ended-v1"
ROUTE_STALE_FORMAT = "agroute-route-stale-v1"
AGENT_EVENT_FORMAT = "agroute-agent-event-v1"
OBSERVED_STATUSES = frozenset({"clean", "loud", "silent", "interrupted"})
CLOSE_STATUSES = ("done", "switched", "cancelled")
TERMINAL_ROUTE_STATUSES = frozenset(CLOSE_STATUSES)

_JSON_CACHE: dict[str, tuple[int, int, object]] = {}
# Stands for a field an observation does not have. No JSON value is a tuple, so it equals none of them.
_ABSENT = ("absent",)
# The observation fields an observed-decision entry reads.
_OBSERVED_FIELDS = (
    "id", "outcome", "observed_at", "cause", "tokens", "seconds", "cost_usd", "note", "task_text",
    "task_type", "risk_class", "model", "effort",
)
# `<store>` -> the entries built for its routes and for the decisions no route covers, each with the
# inputs it was built from. An entry is only reused while every one of those inputs is the same.
_OBSERVED_ENTRIES: dict[str, dict[tuple, dict]] = {}
_PLAN_ENTRIES: dict[str, dict[str, tuple[tuple, tuple, dict, bool]]] = {}
# The fields of a howhard observation, of its measurement corrections and of a decision event that a
# route entry reads. Only these are kept of a line, which can be many times their size.
_OBSERVATION_KEYS = (
    "id", "amends", "decision_id", "outcome", "observed_at", "cause", "tokens", "seconds", "cost_usd",
    "note", "task_text", "task_type", "risk_class", "model", "effort",
)
_CORRECTION_KEYS = ("tokens", "seconds", "cost_usd")
_EVENT_KEYS = ("decision_id", "at_utc", "task_type")
# `<store>` -> the files of its howhard directory, whose rows are kept under `("store-rows", <file>)`.
_STORE_JSONL: dict[str, tuple[str, ...]] = {}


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
        return cached[2]
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, UnicodeError):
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


def _observation_fields(item: dict) -> dict:
    row = {key: item[key] for key in _OBSERVATION_KEYS if key in item}
    corrections = item.get("measurement_corrections")
    if isinstance(corrections, dict):
        row["measurement_corrections"] = {key: corrections[key] for key in _CORRECTION_KEYS if key in corrections}
    return row


def _event_fields(item: dict) -> dict:
    return {key: item[key] for key in _EVENT_KEYS if key in item}


def _jsonl_rows(path: Path, fields, store: str | None = None) -> list[dict]:
    """The `fields` of each line of a howhard JSONL file, read only as far as it grew (see `appended_rows`)."""
    rows, changed = source_reads.appended_rows(("store-rows", str(path)), path, fields)
    if changed and store is not None:
        CHANGED_STORES.add(store)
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


def _first_line(text: str | None, fallback: str = "task") -> str:
    if not text or not isinstance(text, str):
        return fallback
    for line in text.splitlines():
        cleaned = line.strip()
        while cleaned.startswith(("# ", "## ", "### ", "- ", "* ")):
            cleaned = cleaned.split(" ", 1)[1].strip()
        stripped = " ".join(cleaned.split())
        if stripped:
            return stripped[:160]
    return fallback


def _normalize_iso_utc(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return format_timestamp(datetime.now(timezone.utc))
    candidate = raw.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return format_timestamp(dt)


def _spool_dir() -> Path | None:
    if os.environ.get("AGROUTE_DISABLE_SPOOL"):
        return None
    env = os.environ.get("AGROUTE_SPOOL_DIR")
    if env:
        return Path(env).expanduser().resolve()
    xdg = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return (xdg / "agroute").resolve()


def register_repository(config) -> None:
    """Register a repository in the machine-local spool when not using an isolated state dir."""
    if getattr(config, "explicit_state", False):
        return
    spool = _spool_dir()
    if spool is None:
        return
    try:
        spool.mkdir(parents=True, exist_ok=True)
        lock_path = spool / "repositories.lock"
        reg_path = spool / "repositories.json"
        repo_id = config.project_identity or config.capture_root.name
        entry = {
            "capture_root": str(config.capture_root),
            "state_root": str(config.state_root),
            "repository_id": repo_id,
        }
        with lock_path.open("a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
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
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    except OSError:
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
        if isinstance(sr, str) and isinstance(cr, str) and (Path(cr).exists() or Path(sr).exists()):
            by_state[sr] = {
                "capture_root": cr,
                "state_root": sr,
                "repository_id": str(item.get("repository_id") or Path(cr).name),
            }
    return list(by_state.values())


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
    """Return the `(invocation, fallback)` that launches a `--switched-to` continuation route.

    The continuation carries no prompt (the original task text is not stored in full), so a
    native invocation reports the route token for the coordinator to end its prompt with.
    """
    invocation_effort = effort if supports_effort else None
    if target_agent == host_agent:
        adapter = get_adapter(host_agent)
        invocation = adapter.build_native_invocation(model, invocation_effort, role=role)
        adapter.tag_native_invocation(invocation, route_id)
        cli_res = get_adapter(target_agent).build_cli_invocation(model, invocation_effort)
        fallback = {
            "kind": "cli_command",
            "argv": wrap_cli_exec_argv(config, route_id, cli_res["argv"]),
            "worker_argv": list(cli_res["argv"]),
            "prompt_delivery": cli_res["prompt_delivery"],
            "output_capture_adapter": cli_res["capture_adapter"],
        }
        return invocation, fallback
    cli_res = get_adapter(target_agent).build_cli_invocation(model, invocation_effort)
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
    batch = [close_record, record] if close_record is not None else [record]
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


def _load_howhard_observations(hh_root: Path, read=_read_cached_jsonl) -> list[dict]:
    entries = list(read(hh_root / "outcomes.jsonl"))
    entries.extend(read(hh_root / "pending.jsonl"))
    by_id: dict[str, dict] = {}
    ordered_ids: dict[str, None] = {}
    for item in entries:
        obs_id = item.get("id")
        if not isinstance(obs_id, str) or not obs_id:
            continue
        amends = item.get("amends")
        if isinstance(amends, str) and amends in by_id:
            prior = by_id[amends]
            merged = dict(prior)
            for field in ("outcome", "cause", "note", "observed_at"):
                if field in item:
                    merged[field] = item[field]
            for field in ("tokens", "seconds", "cost_usd"):
                if item.get(field) is not None:
                    merged[field] = item[field]
            corr = item.get("measurement_corrections")
            if isinstance(corr, dict):
                for field in ("tokens", "seconds", "cost_usd"):
                    if field in corr:
                        merged[field] = corr[field]
            if not merged.get("decision_id") and prior.get("decision_id"):
                merged["decision_id"] = prior["decision_id"]
            by_id[amends] = merged
            by_id[obs_id] = merged
        else:
            by_id[obs_id] = item
            ordered_ids[obs_id] = None

    return [by_id[key] for key in ordered_ids]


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


def _index_route_events(
    state_root: Path,
) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict], dict[str, dict], dict[str, dict]]:
    plan_by_id: dict[str, dict] = {}
    close_by_id: dict[str, dict] = {}
    attach_by_id: dict[str, dict] = {}
    session_by_id: dict[str, dict] = {}
    stale_by_id: dict[str, dict] = {}
    for rec in read_route_records(state_root):
        fmt = rec.get("format")
        rid = rec.get("route_id")
        if fmt == ROUTE_CLOSE_FORMAT:
            if isinstance(rid, str) and rid and rec.get("close_status") in CLOSE_STATUSES:
                close_by_id[rid] = rec
            continue
        if fmt == ROUTE_ATTACH_FORMAT:
            if isinstance(rid, str) and rid:
                op = rec.get("owner_process")
                if isinstance(op, dict):
                    attach_by_id[rid] = op
                osess = rec.get("owner_session")
                if isinstance(osess, dict):
                    session_by_id[rid] = osess
                stale_by_id.pop(rid, None)
            continue
        if fmt == ROUTE_STALE_FORMAT:
            if isinstance(rid, str) and rid:
                stale_by_id[rid] = rec
            continue
        if fmt == "agroute-route-v1" and isinstance(rid, str) and rid:
            plan_by_id[rid] = rec
    return plan_by_id, close_by_id, attach_by_id, session_by_id, stale_by_id


def resolve_open_plan_route(state_root: Path, identifier: str, *, action: str) -> dict:
    """Resolve an unclosed planned route with its latest owner process by ID or unique prefix."""
    needle = text(identifier, "route_id", max_length=128).strip()
    routes_path = state_root / "routes.sqlite3"
    plan_by_id, close_by_id, attach_by_id, session_by_id, _ = _index_route_events(state_root)
    if needle in plan_by_id:
        target_rec = plan_by_id[needle]
    else:
        matches = [r for rid, r in plan_by_id.items() if rid.startswith(needle)]
        if len(matches) == 1:
            target_rec = matches[0]
        elif len(matches) > 1:
            raise AgRouteError(f"{action}: route prefix '{needle}' is ambiguous ({len(matches)} matches)")
        else:
            raise AgRouteError(f"{action}: unknown planned route '{needle}' in {routes_path}")
    resolved_id = target_rec["route_id"]
    existing_close = close_by_id.get(resolved_id)
    if existing_close is not None:
        raise AgRouteError(
            f"{action}: route '{resolved_id}' is already closed ({existing_close['close_status']})"
        )
    resolved = dict(target_rec)
    if resolved_id in attach_by_id:
        resolved["owner_process"] = attach_by_id[resolved_id]
    if resolved_id in session_by_id:
        resolved["owner_session"] = session_by_id[resolved_id]
    return resolved


def _exec_adapter_host(command: list[str]) -> str | None:
    base = Path(command[0]).name
    for name in registered_agents():
        if get_adapter(name).cli_binary == base:
            return name
    return None


def exec_plan_route(config, identifier, worker_argv=None, *, cwd=None, output_file=None,
                    stderr_file=None, stdin=None, stdout=None, stderr=None, now=None,
                    no_channel=False, resume=False) -> int:
    """Run one CLI turn and persist its exact process and exit in the route store.

    Workers whose argv the host adapter recognizes run behind an input channel and a control
    socket so `agr send` / `agr interrupt` can reach them; `resume` reruns the route's recorded
    worker on its recorded session with the message read from stdin.
    """
    from . import exec_channel as xc

    check(config)
    target = resolve_open_plan_route(config.state_root, identifier, action="exec")
    route_id = target["route_id"]
    prompt = None
    append = False
    if resume:
        meta = xc.load_channel_meta(config.state_root, route_id)
        if meta is None or not meta.get("session_id") or not meta.get("steerable"):
            raise AgRouteError(f"exec: route '{route_id}' has no resumable agr exec session")
        command = list(meta["worker_argv"])
        cwd = meta.get("cwd")
        output_file, stderr_file = meta.get("output_file"), meta.get("stderr_file")
        prompt = (stdin.read() if stdin is not None else sys.stdin.read()) or ""
        if not prompt.strip():
            raise AgRouteError("exec: --resume needs the message on stdin")
        append = True
        stdin = None
    else:
        command = list(worker_argv or [])
        if command[:1] == ["--"]:
            command.pop(0)
        if not command:
            invocation = target.get("invocation") or {}
            fallback = target.get("fallback") or {}
            command = list(invocation.get("worker_argv") or fallback.get("worker_argv") or [])
            legacy_argv = list(invocation.get("argv") or [])
            if not command and legacy_argv and Path(legacy_argv[0]).name not in ("agr", "agroute"):
                command = legacy_argv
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

    with ExitStack() as files:
        def destination(path, inherited):
            if path is None:
                return inherited
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            return files.enter_context(path.open("ab" if append else "wb"))

        supervisor = None
        try:
            child_stdout = destination(output_file, stdout)
            child_stderr = destination(stderr_file, stderr)
            if channel is not None:
                supervisor = xc.ExecSupervisor(
                    channel, None, child_stdout, socket_path if channel_meta["steerable"] else None,
                )
                supervisor.bind_socket()
                files.callback(supervisor.shutdown)
                proc = subprocess.Popen(channel.argv, cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=child_stderr)
                supervisor.proc = proc
            else:
                proc = subprocess.Popen(command, cwd=cwd, stdin=stdin, stdout=child_stdout, stderr=child_stderr)
        except OSError as exc:
            raise AgRouteError(f"exec: failed to launch {command[0]!r}: {exc}") from exc

        def record_session(session_id):
            channel_meta["session_id"] = session_id
            xc.write_channel_meta(config.state_root, route_id, channel_meta)

        xc.write_channel_meta(config.state_root, route_id, channel_meta)
        started = time.monotonic()
        prior_handlers = {}
        returncode = None
        try:
            identity = capture_process_identity(proc.pid) or {
                "pid": proc.pid, "start_token": None, "boot_id": None,
            }
            attach = {
                "format": ROUTE_ATTACH_FORMAT,
                "route_id": route_id,
                "attached_at": format_timestamp(_now_utc(now)),
                "worker_process": identity,
            }
            if not target.get("owner_session"):
                session = discover_owner_session(target["host_agent"])
                if session is not None:
                    attach["owner_session"] = session
            with _usage_locked(config):
                claim(config)
                append_route_records(config.state_root, [attach])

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
            if proc.poll() is None:
                proc.terminate()
                proc.wait()
            if returncode is None:
                returncode = proc.returncode
            ended = {
                "format": ROUTE_ENDED_FORMAT,
                "route_id": route_id,
                "ended_at": format_timestamp(_now_utc()),
                "reason": "cli_exit",
                "exit_code": returncode,
                "seconds": round(time.monotonic() - started, 6),
            }
            with _usage_locked(config):
                claim(config)
                append_route_records(config.state_root, [ended])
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
    routes_path = config.state_root / "routes.sqlite3"
    plan_by_id, _, attach_by_id, session_by_id, _ = _index_route_events(config.state_root)

    if needle in plan_by_id:
        target_rec = plan_by_id[needle]
    else:
        matches = [r for rid, r in plan_by_id.items() if rid.startswith(needle)]
        if len(matches) == 1:
            target_rec = matches[0]
        elif len(matches) > 1:
            raise AgRouteError(f"close: route prefix '{needle}' is ambiguous ({len(matches)} matches)")
        else:
            raise AgRouteError(f"close: unknown planned route '{needle}' in {routes_path}")

    resolved_route_id = target_rec["route_id"]

    linked_obs_credit: float | None = None
    if howhard_state_dir is not None and obs_id is None:
        raise AgRouteError("close: --howhard-state-dir requires --obs")
    if obs_id is not None:
        if howhard_state_dir is None:
            hh_root = _observation_root(config.capture_root, _resolve_howhard_root(config.capture_root, config.state_root))
        else:
            hh_root = Path(howhard_state_dir)
        if hh_root is None:
            raise AgRouteError(f"close: howhard store not found while looking up --obs '{obs_id}'")
        linked_observation = next((row for row in _load_howhard_observations(hh_root) if row["id"] == obs_id), None)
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
        # Offline by design: closing never probes usage, discovers models, or re-runs --profile
        # candidate admission, so the unscored continuation route intentionally leaves `profile`
        # unset (exposed as `null` on read; use `agr plan --profile ... --replaces ...` instead).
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
        prior_owner = attach_by_id.get(resolved_route_id, target_rec.get("owner_process"))
        cont_owner = (
            deepcopy(prior_owner)
            if isinstance(prior_owner, dict) and is_process_alive(prior_owner)
            else discover_owner_process()
        )
        if isinstance(cont_owner, dict):
            continuation_record["owner_process"] = cont_owner
        prior_sess = session_by_id.get(resolved_route_id, target_rec.get("owner_session"))
        cont_sess = deepcopy(prior_sess) if isinstance(prior_sess, dict) else discover_owner_session(host_agent)
        if isinstance(cont_sess, dict):
            continuation_record["owner_session"] = cont_sess

    close_record: dict = {
        "format": ROUTE_CLOSE_FORMAT,
        "route_id": resolved_route_id,
        "closed_at": closed_iso,
        "close_status": close_status,
    }
    if obs_id is not None:
        close_record["linked_execution_id"] = obs_id
        if howhard_state_dir is not None:
            close_record["external_observation"] = _observation_fields(linked_observation)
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

    effective_res_credit = cred_val if cred_val is not None else linked_obs_credit
    with _usage_locked(config):
        claim(config)
        records = [close_record]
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
    if price_warning is not None:
        result["warnings"] = [f"close: {price_warning}"]
    return result


def _event_time(raw) -> datetime:
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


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
        and timed_cand["reason"] == scan_cand["reason"] == "killed"
    ):
        return timed_cand
    t_key = (timed_cand["time_rank"], True, timed_cand["is_seq"], str(timed_cand["reason"] or ""), timed_cand["source"])
    s_key = (scan_cand["time_rank"], False, scan_cand["is_seq"], str(scan_cand["reason"] or ""), scan_cand["source"])
    return timed_cand if t_key >= s_key else scan_cand


def _agent_events_by_agent(records: list[dict]) -> dict[tuple[str, str], dict]:
    """Collapse agent events to one state per (host, agent_id).

    Sequenced records (`turn_seq >= 1`, timed or untimed) filter first to the highest `turn_seq`
    so an older turn can never override a newer turn. Among surviving records (`turn_seq == max_turn`
    or unsequenced), timed records (`not isinstance(at, ScanTime)` and `at_kind != "scan"`) and
    untimed scan records (`isinstance(at, ScanTime)` or `at_kind == "scan"`) resolve independently
    to one timed winner and one scan winner, preserving the timed winner's recorded kill timestamp
    and source when an untimed kill scan confirms an already-killed timed state and comparing
    strictly by `(at, ended_wins_ties)` otherwise.
    """
    buckets: dict[tuple[str, str], dict] = {}
    _fold_agent_events(buckets, records)
    return {key: _agent_state(bucket) for key, bucket in buckets.items()}


# `<store>` -> (its stored records, their events folded per agent, the state of each agent from them),
# and `<store>` -> (those records, the last tracker events, the state of each agent from both).
_AGENT_FOLDS: dict[str, tuple[list, dict, dict]] = {}
_TRACKED_STATES: dict[str, tuple[list, list, dict]] = {}


def _agent_states(store: str, stored: list[dict], tracker_events: list[dict]) -> dict[tuple[str, str], dict]:
    """`_agent_events_by_agent(stored + tracker_events)`, folding the stored records once while they stay the same list.

    The stored records are folded again only when the store was read again; each refresh folds just the
    tracker events onto a copy of the agents they name. The result is not to be modified.
    """
    held = _AGENT_FOLDS.get(store)
    if held is None or held[0] is not stored:
        buckets: dict[tuple[str, str], dict] = {}
        _fold_agent_events(buckets, stored)
        held = _AGENT_FOLDS[store] = (stored, buckets, {key: _agent_state(bucket) for key, bucket in buckets.items()})
    if not tracker_events:
        return held[2]
    last = _TRACKED_STATES.get(store)
    if last is not None and last[0] is stored and last[1] == tracker_events:
        return last[2]  # the trackers report what they did last time: mostly agents that ended long ago
    buckets = dict(held[1])
    named: dict[tuple[str, str], None] = {}
    _fold_agent_events(buckets, tracker_events, named)
    states = dict(held[2])
    for key in named:
        states[key] = _agent_state(buckets[key])
    _TRACKED_STATES[store] = (stored, tracker_events, states)
    return states


def _fold_agent_events(buckets: dict, records: list[dict], named: dict | None = None) -> None:
    """Fold `records` into `buckets`. With `named`, a bucket is copied before its first change and noted there."""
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
        if named is not None and key not in named:
            named[key] = None
            if bucket is not None:
                bucket = buckets[key] = dict(bucket)
        route_id = rec.get("route_id") if isinstance(rec.get("route_id"), str) and rec.get("route_id") else None
        if bucket is None:
            bucket = {
                "host": host,
                "agent_id": agent_id,
                "route_id": route_id,
                "owner_session_id": None,
                "model": None,
                "max_turn": 0,
                "seq_timed": None,
                "seq_scan": None,
                "unseq_timed": None,
                "unseq_scan": None,
            }
            buckets[key] = bucket
        if bucket["route_id"] is None and route_id is not None:
            bucket["route_id"] = route_id
        for field in ("owner_session_id", "model"):
            if bucket[field] is None and isinstance(rec.get(field), str):
                bucket[field] = rec[field]

        at = rec.get("at")
        is_scan = isinstance(at, ScanTime) or rec.get("at_kind") == "scan"
        event_dt = _event_time(at)
        is_ended = event == "ended"
        source = str(rec.get("source") or "")
        reason = rec.get("reason")
        raw_turn = rec.get("turn_seq")
        rec_turn = raw_turn if type(raw_turn) is int and raw_turn > 0 else None
        time_rank = (event_dt, is_ended)
        cand_rank = (event_dt, is_ended, str(reason or ""), source)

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
                }


def _agent_state(bucket: dict) -> dict:
    timed_winner = _pick_timed_vs_unseq(bucket["seq_timed"], bucket["unseq_timed"])
    scan_winner = _pick_timed_vs_unseq(bucket["seq_scan"], bucket["unseq_scan"])
    winner = _combine_timed_and_scan(timed_winner, scan_winner)
    assert winner is not None
    state_entry: dict = {
        "host": bucket["host"],
        "agent_id": bucket["agent_id"],
        "route_id": bucket["route_id"],
        "state": winner["state"],
        "source": winner["source"],
        "at": winner["at"],
        "reason": winner["reason"],
    }
    for field in ("owner_session_id", "model"):
        if bucket[field] is not None:
            state_entry[field] = bucket[field]
    return state_entry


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
    """Runtime-state events for each `(owner_sessions_by_host, project_root)` request, in request order.

    The requests of one snapshot share `reads`, so a machine-wide source (Codex's thread table,
    Antigravity's summaries, `/proc/locks`) is read once however many repositories ask. A tracker or
    request that fails yields no events for itself and hides nothing of the others.
    """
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
) -> dict:
    """Derive run_state, run_evidence and run_source for one route."""
    running = [a for a in agent_states if a["state"] == "running"]
    if worker_proc is not None and worker_alive is not None and (worker_alive or not running):
        return {
            "run_state": "running" if worker_alive and not closed and not ended else "ended",
            "run_evidence": "deterministic",
            "run_source": "process",
        }
    done = [a for a in agent_states if a["state"] == "ended"]
    if running:
        return {"run_state": "running", "run_evidence": "deterministic", "run_source": running[0].get("source") or None}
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


_NON_PLAN_FORMATS = frozenset(
    {ROUTE_CLOSE_FORMAT, ROUTE_ATTACH_FORMAT, ROUTE_ENDED_FORMAT, ROUTE_STALE_FORMAT, AGENT_EVENT_FORMAT}
)


def store_holds_route(state_root: Path, route_id: str) -> bool:
    """Whether a plan record (continuations included) in the store has `route_id`.

    Reads stored records only: no tracker scan, transcript read or howhard join.
    """
    return any(
        r.get("format") not in _NON_PLAN_FORMATS and r.get("route_id") == route_id
        for r in read_route_records(state_root)
    )


class _RouteRecords(NamedTuple):
    """One repository's stored route records, sorted by kind, and the sessions its trackers must scan."""

    raw: list[dict]
    plans: list[dict]
    close_by_route: dict[str, dict]
    attach_by_route: dict[str, dict]
    worker_by_route: dict[str, dict]
    worker_name_by_route: dict[str, str]
    subagent_by_route: dict[str, str]
    ended_by_route: dict[str, dict]
    session_by_route: dict[str, dict]
    stale_by_route: dict[str, dict]
    tracked_sessions: dict[str, list[dict]]


def _parse_route_records(state_root: Path) -> _RouteRecords:
    """The stored records of one repository; kept while its route store is unchanged, so read-only."""
    store = str(state_root)

    stamp = db_change_stamp(state_root / DATABASE)

    def read() -> _RouteRecords:
        if stamp is not None:
            CHANGED_STORES.add(store)  # kept under the new stamp, so saved again
        return _read_route_records(state_root)

    return kept(("route-records", store), stamp, read)  # type: ignore[return-value]


def _read_route_records(state_root: Path) -> _RouteRecords:
    raw_route_records = read_route_records_kept(state_root)
    plan_records: list[dict] = []
    close_by_route: dict[str, dict] = {}
    attach_by_route: dict[str, dict] = {}
    worker_by_route: dict[str, dict] = {}
    worker_name_by_route: dict[str, str] = {}
    subagent_by_route: dict[str, str] = {}
    ended_by_route: dict[str, dict] = {}
    session_by_route: dict[str, dict] = {}
    stale_by_route: dict[str, dict] = {}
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
                subagent_id = item.get("subagent_id")
                if isinstance(subagent_id, str) and subagent_id:
                    subagent_by_route[rid] = subagent_id
                osess = item.get("owner_session")
                if isinstance(osess, dict):
                    session_by_route[rid] = osess
                stale_by_route.pop(rid, None)
        elif fmt == ROUTE_ENDED_FORMAT:
            rid = item.get("route_id")
            if isinstance(rid, str) and rid:
                ended_by_route[rid] = item
        elif fmt == ROUTE_STALE_FORMAT:
            rid = item.get("route_id")
            if isinstance(rid, str) and rid:
                stale_by_route[rid] = item
        elif fmt == AGENT_EVENT_FORMAT:
            continue
        else:
            plan_records.append(item)

    tracked_sessions: dict[str, list[dict]] = {}
    for rec in plan_records:
        rid = str(rec.get("route_id") or "")
        sess = session_by_route.get(rid, rec.get("owner_session"))
        if rid and isinstance(sess, dict):
            tracked_sessions.setdefault(str(rec.get("host_agent") or "agy"), []).append(sess)
    for rec in raw_route_records:
        if rec.get("format") == AGENT_EVENT_FORMAT:
            host = rec.get("host")
            owner_sid = rec.get("owner_session_id")
            if isinstance(host, str) and host and isinstance(owner_sid, str) and owner_sid:
                tracked_sessions.setdefault(host, []).append({"host": host, "session_id": owner_sid})
    return _RouteRecords(
        raw_route_records, plan_records, close_by_route, attach_by_route, worker_by_route,
        worker_name_by_route, subagent_by_route, ended_by_route, session_by_route, stale_by_route,
        tracked_sessions,
    )


def _observed_entry(ev: dict, dec_id: str, dec_doc: dict | None, obs: dict | None, capture_root: Path, repository_id: str) -> dict:
    """The route entry of a howhard decision no agr route covers, from its summary and its observation."""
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

    task_text = None
    if isinstance(dec_doc, dict):
        ctx = dec_doc.get("context")
        if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
            task_text = ctx["task_text"]
    if not task_text and isinstance(obs, dict) and isinstance(obs.get("task_text"), str):
        task_text = obs["task_text"]

    task_type = str(
        (dec_doc or {}).get("task_type")
        or (obs or {}).get("task_type")
        or ev.get("task_type")
        or "task"
    )
    risk_class = (dec_doc or {}).get("risk_class") or (obs or {}).get("risk_class")
    fallback_label = str(obs.get("id")) if isinstance(obs, dict) and obs.get("id") else task_type
    label = _first_line(task_text, fallback=fallback_label)

    entry = {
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
        "cause": str(obs.get("cause")) if isinstance(obs, dict) and obs.get("cause") else None,
        "execution_id": str(obs.get("id")) if isinstance(obs, dict) and obs.get("id") else None,
        "switched_from": None,
        "superseded_by": None,
        "tokens": obs.get("tokens") if isinstance(obs, dict) and isinstance(obs.get("tokens"), int) else None,
        "seconds": float(obs["seconds"]) if isinstance(obs, dict) and type(obs.get("seconds")) in (int, float) else None,
        "cost_usd": float(obs["cost_usd"]) if isinstance(obs, dict) and type(obs.get("cost_usd")) in (int, float) else None,
        "invocation": None,
        "forecasts": _extract_forecasts(dec_doc),
        "note": str(obs.get("note")) if isinstance(obs, dict) and obs.get("note") else None,
        "task_text": task_text[:4000] if isinstance(task_text, str) else None,
        "run_state": "unknown",
        "run_evidence": None,
        "run_source": None,
    }
    chosen_cell = _chosen_selection_cell(dec_doc, chosen)
    if isinstance(chosen_cell, dict):
        if isinstance(chosen_cell.get("credit_budget"), dict):
            entry["credit_budget"] = deepcopy(chosen_cell["credit_budget"])
        for key in ("session_cost_usd", "needed_credit_usd", "credit_p80_usd", "cost_per_credit"):
            if type(chosen_cell.get(key)) in (int, float):
                entry[key] = float(chosen_cell[key])
    return entry


def _clone(value):
    """A copy of JSON-shaped data, so a route never shares nested values with the records it came from."""
    if isinstance(value, dict):
        return {k: _clone(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone(v) for v in value]
    return value


def load_repository_routes(
    capture_root: Path, state_root: Path, repository_id: str, *,
    agents_out: list[dict] | None = None, agents_detail_out: list[dict] | None = None,
    cache_decisions: bool = True, records: _RouteRecords | None = None,
    tracker_events: list[dict] | None = None, reads: SourceReads | None = None,
) -> list[dict]:
    """Load and correlate agr plan records with agr close events, howhard decisions, and outcomes.

    When `agents_out` is given, it receives the per-agent running states (`host`, `agent_id`,
    `route_id`, `state`, `source`) derived from `agroute-agent-event-v1` records and tracker scans.
    `agents_detail_out` additionally carries exact transcript identity and repository scope
    for dashboard use.
    """
    (
        raw_route_records, plan_records, close_by_route, attach_by_route, worker_by_route,
        worker_name_by_route, subagent_by_route, ended_by_route, session_by_route, stale_by_route,
        tracked_sessions,
    ) = records if records is not None else _parse_route_records(state_root)
    if tracker_events is None:
        tracker_events = _tracker_events(tracked_sessions, project_root=capture_root)
    shared = reads if reads is not None else SourceReads()

    def _alive(process: dict) -> bool:
        # A process record is looked at once per snapshot, however many routes name it.
        key = ("alive", process.get("pid"), process.get("boot_id"), process.get("start_token")) if isinstance(process, dict) else None
        if key is None:
            return is_process_alive(process)
        return shared.once(key, lambda: is_process_alive(process))

    agent_states = _agent_states(str(state_root), raw_route_records, tracker_events)
    agents_by_route: dict[str, list[dict]] = {}
    for state in agent_states.values():
        if state["route_id"]:
            agents_by_route.setdefault(state["route_id"], []).append(state)

    hh_root = _resolve_howhard_root(capture_root, state_root)

    journal = _observation_root(capture_root, hh_root)
    observations: list[dict] = []
    obs_by_decision: dict[str, dict] = {}
    raw_observations: list[dict] = []
    hh_events: list[dict] = []
    store = str(state_root)
    logs = tuple(str(journal / name) for name in ("outcomes.jsonl", "pending.jsonl")) if journal else ()
    if hh_root is not None:
        logs += (str(hh_root / "decision-events.jsonl"),)
    for path in _STORE_JSONL.get(store, ()):
        if path not in logs:  # read under a howhard directory that is gone: not kept, and not saved again
            KEPT.pop(("store-rows", path), None)
            CHANGED_STORES.add(store)
    _STORE_JSONL[store] = logs
    if journal is not None:
        observations = _load_howhard_observations(
            journal, lambda path: _jsonl_rows(path, _observation_fields, store)
        )
        for row in observations:
            decision_id = row.get("decision_id")
            if isinstance(decision_id, str) and decision_id:
                obs_by_decision[decision_id] = row
            else:
                raw_observations.append(row)
    if hh_root is not None:
        hh_events = list(_jsonl_rows(hh_root / "decision-events.jsonl", _event_fields, store))
        hh_events.extend(howhard_payload_decisions(hh_root))
    plans = _PLAN_ENTRIES.setdefault(store, {})
    observed = _OBSERVED_ENTRIES.setdefault(store, {})
    seen_plans: set[str] = set()
    seen_observed: set[tuple] = set()

    observations_by_id = {row["id"]: row for row in observations}
    linked_raw_ids: set[str] = set()

    routes: list[dict] = []
    covered_decisions: set[str] = set()

    for rec in plan_records:
        route_id = str(rec.get("route_id") or "")
        if not route_id:
            continue
        dec_id = rec.get("decision_id") if isinstance(rec.get("decision_id"), str) and rec.get("decision_id") else None
        if dec_id:
            covered_decisions.add(dec_id)

        close_rec = close_by_route.get(route_id)

        obs = obs_by_decision.get(dec_id) if dec_id else None
        outcome_source: str | None = "matched_receipt" if obs is not None else None
        if close_rec is not None and close_rec.get("linked_execution_id"):
            linked_id = close_rec["linked_execution_id"]
            external = close_rec.get("external_observation")
            linked = external if external is not None else observations_by_id.get(linked_id)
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
        owner_alive = _alive(owner_proc) if isinstance(owner_proc, dict) else None
        worker_proc = worker_by_route.get(route_id)
        worker_alive = _alive(worker_proc) if isinstance(worker_proc, dict) else None
        route_agents = agents_by_route.get(route_id, [])
        # A route is a function of its stored records, the observation and receipt it matched, who is
        # alive and what the trackers saw. When none of those changed since the last refresh, so did
        # nothing in the route: reuse it. The records are compared by identity (an unchanged store
        # hands back the same objects) and the cache keeps them alive, so an identity cannot be reused.
        refs = (
            rec, close_rec, attach_by_route.get(route_id), worker_by_route.get(route_id),
            session_by_route.get(route_id), ended_by_route.get(route_id), stale_by_route.get(route_id),
        )
        try:
            values = (
                str(capture_root), str(state_root), repository_id, cache_decisions, hh_root is not None,
                worker_name_by_route.get(route_id), subagent_by_route.get(route_id), owner_alive, worker_alive,
                tuple((a["host"], a["agent_id"], a["state"], a["source"], str(a["at"]), a["reason"]) for a in route_agents),
                None if obs is None else tuple(obs.get(k, _ABSENT) for k in _OBSERVED_FIELDS + ("tokens",)),
                outcome_source,
            )
            plan_key = route_id
            held_plan = plans.get(plan_key)
            hash(values)
            seen_plans.add(route_id)
        except TypeError:
            plan_key, held_plan = None, None
        if (
            held_plan is not None
            and held_plan[1] == values
            and all(a is b for a, b in zip(held_plan[0], refs))
        ):
            routes.append(dict(held_plan[2]))
            continue
        dec_doc = decision_summary(state_root, dec_id, hh_root, _summarize_decision, cache=cache_decisions) if (dec_id and hh_root is not None) else None
        owner_proc = _clone(owner_proc) if isinstance(owner_proc, dict) else None
        worker_proc = _clone(worker_proc) if isinstance(worker_proc, dict) else None
        worker_name = worker_name_by_route.get(route_id)
        if not worker_name and isinstance(rec.get("invocation"), dict):
            inv_p = rec["invocation"].get("parameters") or {}
            if isinstance(inv_p.get("name"), str) and inv_p["name"].strip():
                worker_name = inv_p["name"].strip()
        owner_sess = session_by_route.get(route_id, rec.get("owner_session"))
        owner_sess = _clone(owner_sess) if isinstance(owner_sess, dict) else None
        ended_record = ended_by_route.get(route_id)
        if ended_record is not None:
            ended_at = _event_time(ended_record.get("ended_at"))
            route_agents = [a for a in route_agents if a["state"] != "running" or _event_time(a.get("at")) > ended_at]
        live_agent = any(a["state"] == "running" for a in route_agents)
        ended = ended_record is not None and not live_agent
        live_worker = worker_alive is True and ended_record is None
        dead_owner = owner_alive is False and not (live_agent or live_worker)

        hh_outcome = obs.get("outcome") if isinstance(obs, dict) and obs.get("outcome") in OBSERVED_STATUSES else None
        if close_rec is not None:
            route_status = str(close_rec["close_status"])
        elif hh_outcome:
            route_status = "done"
        elif route_id in stale_by_route or dead_owner:
            route_status = "stale"
        elif ended or (worker_alive is False and not live_agent):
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

        task_text = None
        if isinstance(dec_doc, dict):
            ctx = dec_doc.get("context")
            if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
                task_text = ctx["task_text"]
        if not task_text and isinstance(rec.get("task_text"), str):
            task_text = rec["task_text"]
        if not task_text and isinstance(obs, dict) and isinstance(obs.get("task_text"), str):
            task_text = obs["task_text"]
        if not task_text and isinstance(rec.get("invocation"), dict):
            inv_params = rec["invocation"].get("parameters") or {}
            for pk in ("brief", "Prompt", "message", "prompt"):
                if isinstance(inv_params.get(pk), str) and inv_params[pk].strip():
                    task_text = inv_params[pk]
                    break

        role = str(rec.get("role") or "Task Worker")
        label = _first_line(task_text, fallback=role if role != "Task Worker" else (obs.get("id") if obs else role))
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
        obs_note = str(obs["note"]) if isinstance(obs, dict) and obs.get("note") else None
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
        )

        route_entry = {
            "route_id": route_id,
            "decision_id": dec_id,
            "profile": rec.get("profile"),
            "meta": _clone(rec.get("meta", {})),
            "status": status,
            "route_status": route_status,
            "execution_mode": str(rec.get("execution_mode") or ("native" if host_agent == target_agent else "cli")),
            "repository": str(rec.get("repository") or capture_root),
            "repository_id": str(rec.get("repository_id") or repository_id),
            "state_root": str(state_root),
            "host_agent": host_agent,
            "target_agent": target_agent,
            "model": model,
            "qualified_model": qualified,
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
            "cause": str(obs.get("cause")) if isinstance(obs, dict) and obs.get("cause") else None,
            "execution_id": str(obs.get("id")) if isinstance(obs, dict) and obs.get("id") else None,
            "switched_from": str(switched_from_val) if switched_from_val else None,
            "superseded_by": str(superseded_by_val) if superseded_by_val else None,
            "tokens": close_tokens if close_tokens is not None else obs_tokens,
            "seconds": close_secs if close_secs is not None else obs_secs,
            "cost_usd": float(obs["cost_usd"]) if isinstance(obs, dict) and type(obs.get("cost_usd")) in (int, float) else None,
            # Shared with the stored record, like every nested value of a kept entry: read-only for consumers.
            "invocation": rec["invocation"] if isinstance(rec.get("invocation"), dict) else None,
            "forecasts": _extract_forecasts(dec_doc),
            "note": combined_note,
            "task_text": task_text[:4000] if isinstance(task_text, str) else None,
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
        if isinstance(close_rec, dict) and type(close_rec.get("credit_usd")) in (int, float):
            route_entry["credit_usd"] = float(close_rec["credit_usd"])
        if isinstance(rec.get("credit_budget"), dict):
            route_entry["credit_budget"] = _clone(rec["credit_budget"])
        if type(rec.get("needed_credit_usd")) in (int, float):
            route_entry["needed_credit_usd"] = float(rec["needed_credit_usd"])
        for key in (
            "credit_p80_usd", "session_cost_usd", "cost_per_credit",
            "monthly_cost_usd", "weekly_cost_usd", "usd_per_mtok",
        ):
            if type(rec.get(key)) in (int, float):
                route_entry[key] = float(rec[key])
        if isinstance(rec.get("rate_card"), dict):
            route_entry["rate_card"] = _clone(rec["rate_card"])
        if plan_key is not None and not (dec_id and hh_root is not None and not decision_summary_final(state_root, dec_id, _summarize_decision)):
            # Only the entry of a route that is not running, with no live worker and no running agent, is
            # also saved for other processes; like every kept entry it is reused only while the owner
            # and worker are found exactly as alive, and the agents in exactly the states, it was built with.
            settled = (
                worker_alive is not True
                and (owner_alive is not True or route_entry["run_state"] == "ended")
                and not any(a["state"] == "running" or isinstance(a["at"], ScanTime) for a in route_agents)
            )
            plans[plan_key] = (refs, values, dict(route_entry), settled)
            if settled or (held_plan is not None and held_plan[3]):
                CHANGED_STORES.add(store)  # what is saved of this store changed
        routes.append(route_entry)
    if len(plans) != len(seen_plans):  # also when an entry was not kept: then nothing is gone
        for gone in [route_id for route_id in plans if route_id not in seen_plans]:
            if plans.pop(gone)[3]:
                CHANGED_STORES.add(store)

    for ev in hh_events:
        dec_id = ev.get("decision_id")
        if not isinstance(dec_id, str) or not dec_id or dec_id in covered_decisions:
            continue
        covered_decisions.add(dec_id)
        obs = obs_by_decision.get(dec_id)
        # The entry is a function of the receipt (immutable once its summary is final), the event row and
        # the observation fields it reads, so an unchanged decision keeps its entry between refreshes.
        try:
            key = (
                str(state_root), str(capture_root), repository_id, dec_id, ev.get("at_utc"), ev.get("task_type"),
                None if obs is None else tuple(obs.get(k, _ABSENT) for k in _OBSERVED_FIELDS),
            )
            held = observed.get(key)
            seen_observed.add(key)
        except TypeError:  # an unhashable value in a malformed row: build the entry without keeping it
            key, held = None, None
        if held is not None:
            routes.append(dict(held))
            continue
        dec_doc = decision_summary(state_root, dec_id, hh_root, _summarize_decision, cache=cache_decisions) if hh_root is not None else None
        entry = _observed_entry(ev, dec_id, dec_doc, obs, capture_root, repository_id)
        if key is not None and hh_root is not None and decision_summary_final(state_root, dec_id, _summarize_decision):
            observed[key] = dict(entry)
            CHANGED_STORES.add(store)
        routes.append(entry)
    if len(observed) != len(seen_observed):
        for gone in [key for key in observed if key not in seen_observed]:
            del observed[gone]
            CHANGED_STORES.add(store)

    for obs in raw_observations:
        obs_id = str(obs.get("id") or "")
        if not obs_id or obs_id in linked_raw_ids:
            continue
        raw_model = str(obs.get("model") or "unknown")
        effort = None if ("effort" in obs and obs["effort"] is None) else str(obs.get("effort") or "standard")
        target_agent, bare_model = infer_agent_from_model(raw_model)
        outcome = str(obs.get("outcome")) if obs.get("outcome") in OBSERVED_STATUSES else "routed"
        task_text = obs.get("task_text") if isinstance(obs.get("task_text"), str) else None
        task_type = str(obs.get("task_type") or "task")
        label = _first_line(task_text, fallback=obs_id)
        short_hash = hashlib.sha256(obs_id.encode("utf-8")).hexdigest()[:12]
        routes.append(
            {
                "route_id": f"obs-{short_hash}",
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
                "cause": str(obs.get("cause")) if obs.get("cause") else None,
                "execution_id": obs_id,
                "switched_from": None,
                "superseded_by": None,
                "tokens": obs.get("tokens") if isinstance(obs.get("tokens"), int) else None,
                "seconds": float(obs["seconds"]) if type(obs.get("seconds")) in (int, float) else None,
                "cost_usd": float(obs["cost_usd"]) if type(obs.get("cost_usd")) in (int, float) else None,
                "invocation": None,
                "forecasts": [],
                "note": str(obs.get("note")) if obs.get("note") else None,
                "task_text": task_text[:4000] if isinstance(task_text, str) else None,
                "run_state": "unknown",
                "run_evidence": None,
                "run_source": None,
            }
        )

    if agents_out is not None:
        agents_out.extend({k: v for k, v in a.items()
                           if k not in ("owner_session_id", "model")}
                          for a in agent_states.values())
    if agents_detail_out is not None:
        agents_detail_out.extend({**a, "repository": str(capture_root),
                                  "repository_id": repository_id, "state_root": str(state_root)}
                                 for a in agent_states.values())
    return routes


_SNAPSHOT_LOCK = threading.RLock()
# The cache files this process looked for, and the cache directory, stores and registry scope of its last
# complete snapshot of all repositories: what `flush_snapshot_cache` saves when the process ends.
_RESTORED: set[tuple[str, str]] = set()
_LAST_FULL: list = []
_FLUSH_AT_EXIT = [False]


def _snapshot_cache_dir() -> Path | None:
    """The machine-local cache directory, beside the Claude tracker's state; `None` when the spool is off."""
    from .native_claude import default_state_root

    root = default_state_root()
    return root / snapshot_cache.CACHE_DIR if root is not None else None


def _store_file(cache: Path, store: str) -> Path:
    name = hashlib.blake2b(os.fsencode(store), digest_size=12).hexdigest()
    return cache / f"{snapshot_cache.STORE_FILE_PREFIX}{name}.bin"


def _restore_store(cache: Path, store: str) -> None:
    """Take over what another process saved about one repository's store, once, if this one read nothing yet.

    What is restored is used exactly like what this process read itself: the records only under the
    store's change stamp or after the appended events were read, the observation rows only under their
    files' stamps, and an entry only while each input it was built from is the same now.
    """
    mark = (str(cache), store)
    if mark in _RESTORED:
        return
    _RESTORED.add(mark)
    if store in _ROUTE_EVENTS or store in _PLAN_ENTRIES or ("route-records", store) in KEPT:
        return
    saved = snapshot_cache.load(_store_file(cache, store))
    if not (isinstance(saved, tuple) and len(saved) == 7 and saved[0] == store):
        return
    _, events, records, plans, observed, misses, jsonl = saved
    if not (
        (events is None or (isinstance(events, tuple) and len(events) == 3 and isinstance(events[2], list)))
        and (records is None or (isinstance(records, tuple) and len(records) == 2 and isinstance(records[1], _RouteRecords)))
        and isinstance(plans, dict) and all(isinstance(v, tuple) and len(v) == 4 for v in plans.values())
        and isinstance(observed, dict)
        and (misses is None or (isinstance(misses, tuple) and len(misses) == 2 and isinstance(misses[1], set)))
        and isinstance(jsonl, dict)
        and all(isinstance(v, tuple) and len(v) == 2 and isinstance(v[1], tuple) and len(v[1]) == 4 for v in jsonl.values())
    ):
        CHANGED_STORES.add(store)  # not this format's shape: written again
        return
    if events is not None:
        _ROUTE_EVENTS[store] = events
    if records is not None:
        KEPT[("route-records", store)] = records
    _PLAN_ENTRIES[store] = plans
    _OBSERVED_ENTRIES[store] = observed
    if misses is not None:
        _SUMMARY_MISS[store] = misses
    for path, rows in jsonl.items():
        KEPT.setdefault(("store-rows", path), rows)
    if jsonl:
        _STORE_JSONL[store] = tuple(jsonl)


def _save_store(cache: Path, store: str) -> bool:
    """Save one repository's records, observation rows and settled entries in one file.

    One file, so the entries keep pointing at the very records they were built from. It holds the task
    text and invocations that the repository's own route store and howhard files already hold, and no
    longer than they do: with its route store and its howhard directory gone, the file is removed.
    """
    events = _ROUTE_EVENTS.get(store)
    records = KEPT.get(("route-records", store))
    plans = {route_id: held for route_id, held in _PLAN_ENTRIES.get(store, {}).items() if held[3]}
    observed = _OBSERVED_ENTRIES.get(store, {})
    jsonl = {path: KEPT[("store-rows", path)] for path in _STORE_JSONL.get(store, ()) if ("store-rows", path) in KEPT}
    if events is None and records is None and not plans and not observed and not jsonl:
        try:
            _store_file(cache, store).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True
    return snapshot_cache.save(
        _store_file(cache, store), (store, events, records, plans, observed, _SUMMARY_MISS.get(store), jsonl)
    )


def flush_snapshot_cache() -> None:
    """Save what the last complete snapshot of all repositories found changed, for the next process.

    Runs when the process ends, so no refresh waits for it. Only what changed is written, each file is
    replaced whole, and the files of repositories that are no longer registered are removed.
    """
    if not _SNAPSHOT_LOCK.acquire(timeout=2.0):
        return  # a snapshot is still being built in another thread: its state is not saved half-done
    try:
        if not _LAST_FULL:
            return
        cache, stores, whole_registry = _LAST_FULL
        del _LAST_FULL[:]
        if not cache.parent.is_dir():
            return
        source_reads.save_asked(cache / snapshot_cache.FACTS_FILE)
        for store in stores:
            if store in CHANGED_STORES:
                CHANGED_STORES.discard(store)
                _save_store(cache, store)
        try:
            names = os.listdir(cache)
        except OSError:
            return
        expected = {_store_file(cache, store).name for store in stores}
        too_old = time.time() - 24 * 3600
        for name in names:
            path = cache / name
            try:
                if name.startswith(snapshot_cache.STORE_FILE_PREFIX):
                    if whole_registry and name not in expected:
                        path.unlink()
                elif name.startswith(snapshot_cache.TEMPORARY_PREFIX) and path.stat().st_mtime < too_old:
                    path.unlink()  # left by a writer that was killed
            except OSError:
                continue
    except Exception:
        pass  # the cache is only older next time
    finally:
        _SNAPSHOT_LOCK.release()


def build_snapshot(router, *, all_repos: bool = True, now=None) -> dict:
    """Build a complete usage + routes snapshot for the TUI and CLI."""
    with _SNAPSHOT_LOCK:
        try:
            return _build_snapshot(router, all_repos=all_repos, now=now)
        except BaseException:
            if all_repos:
                source_reads.untrack()
                del _LAST_FULL[:]
            raise


def _build_snapshot(router, *, all_repos: bool, now) -> dict:
    now_dt = _now_utc(now)
    cache_decisions = os.environ.get("AGROUTE_IN_PRE_PLAN") != "1"
    if cache_decisions and writable_store(router.config.state_root) and _resolve_howhard_root(
        router.config.capture_root, router.config.state_root
    ) is not None:
        with _usage_locked(router.config):
            claim(router.config)
    cache = _snapshot_cache_dir() if all_repos else None
    if cache is not None:
        with snapshot_cache.loading():
            source_reads.load_saved(cache / snapshot_cache.FACTS_FILE)
        source_reads.track()
    usage = router.usage_show(now=now)
    repos = registered_repositories(router.config) if all_repos else [
        {
            "capture_root": str(router.config.capture_root),
            "state_root": str(router.config.state_root),
            "repository_id": router.config.project_identity or router.config.capture_root.name,
        }
    ]
    all_routes: list[dict] = []
    agent_states: list[dict] = []
    if cache is not None:
        with snapshot_cache.loading():
            for repo in repos:
                _restore_store(cache, str(Path(repo["state_root"])))
    reads = SourceReads()
    parsed = [(repo, Path(repo["capture_root"]), _parse_route_records(Path(repo["state_root"]))) for repo in repos]
    tracked = _batch_tracker_events([(rec.tracked_sessions, root) for _, root, rec in parsed], reads)
    for (repo, capture_root, rec), events in zip(parsed, tracked):
        all_routes.extend(
            load_repository_routes(
                capture_root,
                Path(repo["state_root"]),
                str(repo["repository_id"]),
                agents_detail_out=agent_states,
                cache_decisions=cache_decisions,
                records=rec,
                tracker_events=events,
                reads=reads,
            )
        )
    all_routes.sort(key=lambda r: (r["created_at"], r["route_id"]), reverse=True)
    routed_count = sum(1 for r in all_routes if r.get("route_status") in ("routed", "review"))
    observed_count = sum(1 for r in all_routes if r.get("route_status") not in ("routed", "review"))
    wrapped_live = {
        r["route_id"]
        for r in all_routes
        if r.get("route_status") in ("routed", "review")
        and r.get("worker_process") is not None
        and r.get("worker_alive") is True
        and r.get("run_state") == "running"
        and r.get("run_evidence") == "deterministic"
    }
    running_agents = {
        (a["host"], a["agent_id"])
        for a in agent_states
        if a["state"] == "running" and a.get("route_id") not in wrapped_live
    }
    running_verified_count = len(wrapped_live) + len(running_agents)
    route_ids = {r["route_id"] for r in all_routes}
    # The routes the count rests on, whatever their status, so no consumer repeats the rule.
    running_verified_routes = wrapped_live | {
        a["route_id"] for a in agent_states if a["state"] == "running" and a.get("route_id") in route_ids
    }
    for route in all_routes:
        route["running_verified"] = route["route_id"] in running_verified_routes
    linked_agents = {
        (a["host"], a["agent_id"])
        for a in agent_states if a.get("route_id") in route_ids
    }
    unrouted_by_identity: dict[tuple[str, str], dict] = {}
    for agent in sorted(agent_states, key=lambda a: (a["host"], a["agent_id"], a["repository_id"])):
        identity = (agent["host"], agent["agent_id"])
        if agent["state"] != "running" or identity in linked_agents:
            continue
        repository = {k: agent.get(k) for k in ("repository", "repository_id", "state_root")}
        entry = unrouted_by_identity.setdefault(identity, {
            k: agent.get(k) for k in ("host", "agent_id", "source", "at", "model",
                                       "owner_session_id", "repository", "repository_id", "state_root")
        })
        memberships = entry.setdefault("repositories", [])
        if repository not in memberships:
            memberships.append(repository)
    unrouted_agents = list(unrouted_by_identity.values())
    running_reported_count = sum(
        1
        for r in all_routes
        if r.get("route_status") in ("routed", "review")
        and r.get("run_state") == "running"
        and r.get("run_evidence") == "model"
    )
    if cache is not None:
        _LAST_FULL[:] = [
            cache, [str(Path(repo["state_root"])) for repo in repos],
            not getattr(router.config, "explicit_state", False),
        ]
        if not _FLUSH_AT_EXIT[0]:
            _FLUSH_AT_EXIT[0] = True
            atexit.register(flush_snapshot_cache)
    return {
        "format": SNAPSHOT_FORMAT,
        "captured_at": format_timestamp(now_dt),
        "default_host": router.config.default_host,
        "agents": usage["agents"],
        "routed_count": routed_count,
        "observed_count": observed_count,
        "running_verified_count": running_verified_count,
        "running_reported_count": running_reported_count,
        "unrouted_agents": unrouted_agents,
        "routes": all_routes,
    }


def find_route(snapshot: dict, identifier: str) -> dict:
    """Resolve one route by exact or prefix match on route_id, decision_id, or execution_id."""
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
