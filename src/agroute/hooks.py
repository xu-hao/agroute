"""Cross-host lifecycle hook handlers (`agr hook`) for conversation-scoped route liveness."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re

from .config import load_config
from .route_store import append_route_records, writable_store
from .routes import (
    ROUTE_ATTACH_FORMAT,
    ROUTE_STALE_FORMAT,
    load_repository_routes,
    registered_repositories,
)
from .state import claim
from .usage import _now_utc, _usage_locked, reconcile_reservation_on_close_locked
from .validation import AGENTS, format_timestamp

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,256}$")
_ROUTE_ID_RE = re.compile(r"\broute-[0-9a-f]{12}\b")


def _infer_host(host: str | None, payload: dict) -> str:
    if host in AGENTS:
        return host
    if "conversationId" in payload or "fullyIdle" in payload:
        return "agy"
    if "thread_id" in payload or "threadId" in payload:
        return "codex"
    return "claude"


def _extract_session_id(payload: dict) -> str | None:
    for key in ("conversationId", "session_id", "sessionId", "thread_id", "threadId"):
        val = payload.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and len(cleaned) <= 256 and not any(ord(ch) < 32 for ch in cleaned):
                return cleaned
    return None


def _candidate_repositories(config, payload: dict) -> list[dict]:
    by_state: dict[str, dict] = {
        str(config.state_root): {
            "capture_root": str(config.capture_root),
            "state_root": str(config.state_root),
            "repository_id": config.project_identity or config.capture_root.name,
        }
    }
    if not getattr(config, "explicit_state", False):
        raw_paths: list[str] = []
        ws = payload.get("workspacePaths")
        if isinstance(ws, list):
            raw_paths.extend(p for p in ws if isinstance(p, str) and p.strip())
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            raw_paths.append(cwd.strip())
        for raw_p in raw_paths:
            p = Path(raw_p)
            if not p.is_dir():
                continue
            try:
                sub_cfg = load_config(None, project=p, include_user_config=False)
            except Exception:
                continue
            by_state.setdefault(
                str(sub_cfg.state_root),
                {
                    "capture_root": str(sub_cfg.capture_root),
                    "state_root": str(sub_cfg.state_root),
                    "repository_id": sub_cfg.project_identity or sub_cfg.capture_root.name,
                },
            )
        for item in registered_repositories(config):
            sr = item.get("state_root")
            if isinstance(sr, str) and sr:
                by_state.setdefault(sr, item)
    return [
        entry
        for entry in by_state.values()
        if (Path(entry["state_root"]) / "routes.sqlite3").is_file()
    ]


def _open_routes_for_session(config, payload: dict, session_id: str) -> list[tuple[Path, Path, dict]]:
    matched: list[tuple[Path, Path, dict]] = []
    for repo in _candidate_repositories(config, payload):
        cr = Path(repo["capture_root"])
        sr = Path(repo["state_root"])
        routes = load_repository_routes(cr, sr, str(repo["repository_id"]))
        for r in routes:
            if r.get("route_status") not in ("routed", "review"):
                continue
            sess = r.get("owner_session")
            if isinstance(sess, dict) and sess.get("session_id") == session_id:
                matched.append((cr, sr, r))
    return matched


def _mark_routes_stale(
    config,
    open_items: list[tuple[Path, Path, dict]],
    *,
    session_id: str,
    reason: str,
    now_dt,
) -> None:
    stale_iso = format_timestamp(now_dt)
    by_sr: dict[Path, tuple[Path, list[dict]]] = {}
    for cr, sr, route in open_items:
        slot = by_sr.setdefault(sr, (cr, []))
        slot[1].append(route)
    for sr, (cr, routes) in by_sr.items():
        if not writable_store(sr):
            continue
        repo_cfg = (
            config
            if sr == config.state_root
            else load_config(
                None,
                project=cr,
                state_directory=sr if getattr(config, "explicit_state", False) else None,
                include_user_config=False,
            )
        )
        records = [
            {
                "format": ROUTE_STALE_FORMAT,
                "route_id": r["route_id"],
                "stale_at": stale_iso,
                "session_id": session_id,
                "reason": reason,
            }
            for r in routes
        ]
        with _usage_locked(repo_cfg):
            claim(repo_cfg)
            append_route_records(sr, records)
            for r in routes:
                reconcile_reservation_on_close_locked(
                    repo_cfg, r["route_id"], close_status="cancelled"
                )


def _handle_session_start(payload: dict) -> dict:
    sid = _extract_session_id(payload)
    env_path = os.environ.get("CLAUDE_ENV_FILE")
    if sid and env_path and _SAFE_SESSION_RE.match(sid):
        p = Path(env_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as handle:
            handle.write(f"export AGROUTE_SESSION_ID={sid}\n")
    return {}


def _handle_post_tool(config, host: str, payload: dict, now_dt) -> dict:
    sid = _extract_session_id(payload)
    if not sid:
        return {}
    haystack = json.dumps(
        {
            "tool_input": payload.get("tool_input"),
            "toolCall": payload.get("toolCall"),
            "tool_response": payload.get("tool_response"),
            "toolResult": payload.get("toolResult"),
        },
        default=str,
    )
    if "agr" not in haystack and "agroute" not in haystack and "route-" not in haystack:
        return {}
    mentioned_ids = set(_ROUTE_ID_RE.findall(haystack))
    if not mentioned_ids:
        return {}

    attached_iso = format_timestamp(now_dt)
    for repo in _candidate_repositories(config, payload):
        cr = Path(repo["capture_root"])
        sr = Path(repo["state_root"])
        if not writable_store(sr):
            continue
        routes = load_repository_routes(cr, sr, str(repo["repository_id"]))
        targets = [
            r["route_id"]
            for r in routes
            if r["route_id"] in mentioned_ids
            and r.get("route_status") in ("routed", "review")
            and r.get("owner_session") is None
        ]
        if not targets:
            continue
        repo_cfg = (
            config
            if sr == config.state_root
            else load_config(
                None,
                project=cr,
                state_directory=sr if getattr(config, "explicit_state", False) else None,
                include_user_config=False,
            )
        )
        records = [
            {
                "format": ROUTE_ATTACH_FORMAT,
                "route_id": rid,
                "attached_at": attached_iso,
                "owner_session": {"host": host, "session_id": sid},
            }
            for rid in targets
        ]
        with _usage_locked(repo_cfg):
            claim(repo_cfg)
            append_route_records(sr, records)
    return {}


def _handle_stop(config, host: str, payload: dict, now_dt) -> dict:
    sid = _extract_session_id(payload)
    if not sid:
        return {}

    if host == "agy" or "fullyIdle" in payload:
        if payload.get("fullyIdle") is False:
            return {}
        open_items = _open_routes_for_session(config, payload, sid)
        if not open_items:
            return {}
        term_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
        cont_active = bool(payload.get("continuationActive", False))
        if term_reason == "NO_TOOL_CALL" and not cont_active:
            ids = ", ".join(r["route_id"] for _, _, r in open_items[:6])
            return {
                "decision": "continue",
                "reason": (
                    f"Open agroute route(s) ({ids}) in this conversation have no howhard observation or "
                    f"agr close yet. Record howhard observe (or agr close --status cancelled if abandoned) "
                    f"before ending the turn."
                ),
            }
        _mark_routes_stale(
            config, open_items, session_id=sid, reason=term_reason.lower(), now_dt=now_dt
        )
        return {}

    open_items = _open_routes_for_session(config, payload, sid)
    if not open_items:
        return {}
    if not bool(payload.get("stop_hook_active", False)):
        ids = ", ".join(r["route_id"] for _, _, r in open_items[:6])
        return {
            "decision": "block",
            "reason": (
                f"Open agroute route(s) ({ids}) in this session have no howhard observation or agr close yet. "
                f"If their workflow is finished or abandoned, record howhard observe or agr close now; if "
                f"background work is still running, state that briefly and stop."
            ),
        }
    return {}


def _handle_session_end(config, payload: dict, now_dt) -> dict:
    sid = _extract_session_id(payload)
    if not sid:
        return {}
    open_items = _open_routes_for_session(config, payload, sid)
    if open_items:
        reason = str(payload.get("reason") or "session_end")
        _mark_routes_stale(config, open_items, session_id=sid, reason=reason, now_dt=now_dt)
    return {}


def run_hook(config, event: str, raw_stdin: str, *, host: str | None = None, now=None) -> dict:
    """Process one host lifecycle hook event; always fail open (`{}`) on invalid payloads or I/O errors."""
    try:
        parsed = json.loads(raw_stdin) if raw_stdin and raw_stdin.strip() else {}
        if not isinstance(parsed, dict):
            return {}
        now_dt = _now_utc(now)
        eff_host = _infer_host(host, parsed)
        if event == "session-start":
            return _handle_session_start(parsed)
        if event == "post-tool":
            return _handle_post_tool(config, eff_host, parsed, now_dt)
        if event == "stop":
            return _handle_stop(config, eff_host, parsed, now_dt)
        if event == "session-end":
            return _handle_session_end(config, parsed, now_dt)
        return {}
    except Exception:
        return {}
