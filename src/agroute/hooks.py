"""Cross-host lifecycle hook handlers (`agr hook`) for conversation-scoped route liveness."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re

from .adapters import get_adapter
from .config import load_config
from .liveness import discover_live_cli_worker_process
from .route_store import append_route_records, writable_store
from .routes import (
    ROUTE_ATTACH_FORMAT,
    ROUTE_ENDED_FORMAT,
    ROUTE_STALE_FORMAT,
    load_repository_routes,
    registered_repositories,
)
from .state import claim
from .usage import _now_utc, _usage_locked, reconcile_reservation_on_close_locked
from .validation import AgRouteError, format_timestamp, registered_agents

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,256}$")
_ROUTE_ID_RE = re.compile(r"\broute-[0-9a-f]{12}\b")
_AGR_BIN_RE = re.compile(r"(?:^|[\s/\"'])ag(?:r|route)\b")
_AGR_PLAN_RE = re.compile(r"\bplan\b")
_MODEL_FLAG_RE = re.compile(r"(?:--model(?:=|\s+)|-m\s+)['\"]?([A-Za-z0-9._:/-]+)['\"]?")
_AGR_EXEC_RE = re.compile(r"(?:^|[\s/\"'])ag(?:r|route)\s+exec\b")
_CONVERSATION_ID_RE = re.compile(r'"conversationId"\s*:\s*"([^"\\]+)"')
_ROUTE_TOKEN_LINE_RE = re.compile(r"^[ \t]*agroute-route:[ \t]*(route-[0-9a-f]{12})[ \t]*$", re.MULTILINE)


def _infer_host(host: str | None, payload: dict) -> str:
    valid = registered_agents()
    if host in valid:
        return host
    priority = [a for a in ("agy", "codex") if a in valid] + [
        a for a in valid if a not in ("agy", "codex", "claude")
    ] + ([a for a in ("claude",) if a in valid])
    for name in priority:
        if get_adapter(name).matches_host_payload(payload):
            return name
    return "claude"


def _extract_session_id(payload: dict) -> str | None:
    keys: list[str] = ["conversationId", "session_id", "sessionId", "thread_id", "threadId"]
    for name in registered_agents():
        for k in get_adapter(name).session_payload_keys:
            if k not in keys:
                keys.append(k)
    for key in keys:
        val = payload.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and len(cleaned) <= 256 and not any(ord(ch) < 32 for ch in cleaned):
                return cleaned
    return None


def _nonneg_int(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(str(value).strip())
        return parsed if parsed > 0 else 0
    except (TypeError, ValueError):
        return 0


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


def _is_unsettled_route(route: dict) -> bool:
    """Return `True` when a planned route is neither observed, explicitly closed, nor `stale`."""
    rs = route.get("route_status")
    return rs in ("routed", "review") or (rs == "done" and route.get("outcome") is None)


def _open_routes_for_session(config, payload: dict, session_id: str) -> list[tuple[Path, Path, dict]]:
    matched: list[tuple[Path, Path, dict]] = []
    for repo in _candidate_repositories(config, payload):
        cr = Path(repo["capture_root"])
        sr = Path(repo["state_root"])
        routes = load_repository_routes(cr, sr, str(repo["repository_id"]))
        for r in routes:
            if not _is_unsettled_route(r):
                continue
            sess = r.get("owner_session")
            if isinstance(sess, dict) and sess.get("session_id") == session_id:
                matched.append((cr, sr, r))
    return matched


def _repo_config_for(config, cr: Path, sr: Path):
    return (
        config
        if sr == config.state_root
        else load_config(
            None,
            project=cr,
            state_directory=sr if getattr(config, "explicit_state", False) else None,
            include_user_config=False,
        )
    )


def _append_records_by_state_root(
    config,
    records_by_sr: dict[Path, tuple[Path, list[dict]]],
) -> None:
    for sr, (cr, records) in records_by_sr.items():
        if not records or not writable_store(sr):
            continue
        repo_cfg = _repo_config_for(config, cr, sr)
        with _usage_locked(repo_cfg):
            claim(repo_cfg)
            append_route_records(sr, records)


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
        repo_cfg = _repo_config_for(config, cr, sr)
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


def _extract_tool_context(payload: dict) -> tuple[str, dict, bool]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(payload.get("tool_name") or tool_call.get("name") or "").strip()
    raw_args = tool_call.get("args") if "args" in tool_call else payload.get("tool_input")
    if isinstance(raw_args, str):
        try:
            parsed_args = json.loads(raw_args)
            tool_args = parsed_args if isinstance(parsed_args, dict) else {}
        except ValueError:
            tool_args = {}
    elif isinstance(raw_args, dict):
        tool_args = raw_args
    else:
        tool_args = {}

    has_error = bool(payload.get("error")) or bool(payload.get("isError")) or bool(payload.get("toolResultIsError"))
    resp = payload.get("tool_response")
    if isinstance(resp, dict) and (bool(resp.get("is_error")) or bool(resp.get("isError"))):
        has_error = True
    return tool_name, tool_args, has_error


def _invokes_route_creation(command_str: str) -> bool:
    if not command_str or not _AGR_BIN_RE.search(command_str):
        return False
    if _AGR_EXEC_RE.search(command_str):
        return False
    return bool(_AGR_PLAN_RE.search(command_str) or "--switched-to" in command_str)


def _parse_cli_worker_command(command_str: str) -> tuple[str, str | None] | None:
    if not command_str or _AGR_EXEC_RE.search(command_str):
        return None
    cli_agent: str | None = None
    valid = registered_agents()
    for name in valid:
        if get_adapter(name).matches_cli_command(command_str):
            cli_agent = name
            break
    if cli_agent is None:
        return None

    m = _MODEL_FLAG_RE.search(command_str)
    model = m.group(1) if m else None
    if model and "/" in model:
        prefix, rest = model.split("/", 1)
        if prefix in valid and rest:
            model = rest
    return cli_agent, model


def _session_matches_or_unowned(route: dict, sid: str) -> bool:
    sess = route.get("owner_session")
    if isinstance(sess, dict) and sess.get("session_id"):
        return sess.get("session_id") == sid
    return True


def _swarm_roster_name(route: dict) -> str | None:
    wn = route.get("worker_name")
    if isinstance(wn, str) and wn.strip():
        return wn.strip()
    inv = route.get("invocation")
    if isinstance(inv, dict) and inv.get("tool_name") == "swarm":
        params = inv.get("parameters") or {}
        nm = params.get("name")
        if isinstance(nm, str) and nm.strip():
            return nm.strip()
    return None


def _codex_route_tokens(value: object, depth: int = 0) -> set[str]:
    """Extract distinct `agroute-route: route-<12 hex>` tokens from a nested hook value."""
    if depth > 6:
        return set()
    if isinstance(value, str):
        return set(_ROUTE_TOKEN_LINE_RE.findall(value))
    found: set[str] = set()
    if isinstance(value, dict):
        for item in value.values():
            found.update(_codex_route_tokens(item, depth + 1))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.update(_codex_route_tokens(item, depth + 1))
    return found


def _codex_tool_response_dict(payload: dict) -> dict:
    raw = payload.get("tool_response") if payload.get("tool_response") is not None else payload.get("toolResult")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _first_nonempty_str(mapping: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _codex_open_spawn_routes(config, payload: dict, *, open_only: bool = True) -> list[tuple[Path, Path, dict]]:
    out: list[tuple[Path, Path, dict]] = []
    for repo in _candidate_repositories(config, payload):
        cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
        for route in load_repository_routes(cr, sr, str(repo["repository_id"])):
            if (
                (not open_only or route.get("route_status") in ("routed", "review"))
                and route.get("execution_mode") == "native"
                and route.get("host_agent") == "codex"
                and (route.get("invocation") or {}).get("tool_name") == "spawn_agent"
            ):
                out.append((cr, sr, route))
    return out


def _codex_select_single_route(
    routes: list[tuple[Path, Path, dict]],
    *,
    sid: str,
    tokens: set[str],
    require_owner: bool,
    unlinked_only: bool,
    model: str = "",
) -> tuple[Path, Path, dict] | None:
    """Resolve at most one Codex native `spawn_agent` route by token or unique match; never by recency."""
    if tokens:
        if len(tokens) != 1:
            return None
        target = next(iter(tokens))
        for item in routes:
            if item[2]["route_id"] == target and _session_matches_or_unowned(item[2], sid):
                return item
        return None

    wanted_model = model.strip().lower()
    matches: list[tuple[Path, Path, dict]] = []
    for cr, sr, route in routes:
        if require_owner:
            if (route.get("owner_session") or {}).get("session_id") != sid:
                continue
        elif not _session_matches_or_unowned(route, sid):
            continue
        if unlinked_only and route.get("subagent_id"):
            continue
        if wanted_model and str(route.get("model") or "").strip().lower() != wanted_model:
            continue
        matches.append((cr, sr, route))
    return matches[0] if len(matches) == 1 else None


def _handle_codex_spawn_agent(config, payload: dict, tool_args: dict, sid: str, now_iso: str) -> None:
    """Bind `spawn_agent`'s child id (`agent_id` or `task_name`) via `ROUTE_ATTACH_FORMAT`, staying on model protocol."""
    resp = _codex_tool_response_dict(payload)
    child_id = _first_nonempty_str(resp, ("agent_id", "agentId", "id", "task_name"))
    if child_id is None:
        return
    chosen = _codex_select_single_route(
        _codex_open_spawn_routes(config, payload),
        sid=sid,
        tokens=_codex_route_tokens(tool_args),
        require_owner=True,
        unlinked_only=True,
        model=str(tool_args.get("model") or ""),
    )
    if chosen is None:
        return
    cr, sr, route = chosen
    _append_records_by_state_root(config, {sr: (cr, [{
        "format": ROUTE_ATTACH_FORMAT,
        "route_id": route["route_id"],
        "attached_at": now_iso,
        "subagent_id": child_id,
    }])})


def _handle_codex_close_agent(config, payload: dict, tool_args: dict, sid: str, now_iso: str) -> None:
    """End only the Codex route linked to `closed_id`, or a single unlinked route when `closed_id` has no link."""
    all_routes = [
        item
        for item in _codex_open_spawn_routes(config, payload, open_only=False)
        if _session_matches_or_unowned(item[2], sid)
    ]
    open_routes = [item for item in all_routes if item[2].get("route_status") in ("routed", "review")]
    if not open_routes:
        return
    tokens = _codex_route_tokens(tool_args)
    if tokens:
        chosen = _codex_select_single_route(open_routes, sid=sid, tokens=tokens, require_owner=False, unlinked_only=False)
        targets = [chosen] if chosen is not None else []
    else:
        closed_id = _first_nonempty_str(tool_args, ("id", "agent_id", "agentId", "target", "subagent_id"))
        if closed_id is None:
            closed_id = _first_nonempty_str(_codex_tool_response_dict(payload), ("agent_id", "agentId", "id", "target"))
        linked_any = [item for item in all_routes if closed_id is not None and item[2].get("subagent_id") == closed_id]
        if linked_any:
            targets = [item for item in linked_any if item[2].get("route_status") in ("routed", "review")]
        else:
            single = _codex_select_single_route(
                open_routes, sid=sid, tokens=set(), require_owner=False, unlinked_only=True
            )
            targets = [single] if single is not None else []

    if not targets:
        return
    reason = get_adapter("codex").native_completion_tools().get("close_agent", ("spawn_agent", "agent_close"))[1]
    by_sr: dict[Path, tuple[Path, list[dict]]] = {}
    for cr, sr, route in targets:
        by_sr.setdefault(sr, (cr, []))[1].append({
            "format": ROUTE_ENDED_FORMAT,
            "route_id": route["route_id"],
            "ended_at": now_iso,
            "reason": reason,
        })
    _append_records_by_state_root(config, by_sr)


def _handle_post_tool(config, host: str, payload: dict, now_dt) -> dict:
    sid = _extract_session_id(payload)
    if not sid:
        return {}
    tool_name, tool_args, has_error = _extract_tool_context(payload)
    if has_error:
        return {}

    now_iso = format_timestamp(now_dt)

    if tool_name == "spawn_agent":
        _handle_codex_spawn_agent(config, payload, tool_args, sid, now_iso)
        return {}

    if tool_name == "close_agent":
        _handle_codex_close_agent(config, payload, tool_args, sid, now_iso)
        return {}

    if tool_name == "invoke_subagent":
        raw_result = payload.get("toolResult") or payload.get("tool_response")
        child_id = None
        if isinstance(raw_result, dict):
            child_id = raw_result.get("conversationId")
        if not isinstance(child_id, str):
            match = _CONVERSATION_ID_RE.search(json.dumps(raw_result) if isinstance(raw_result, dict) else str(raw_result))
            child_id = match.group(1) if match else None
        if not isinstance(child_id, str) or not child_id.strip():
            return {}
        candidates = []
        for repo in _candidate_repositories(config, payload):
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            for route in load_repository_routes(cr, sr, str(repo["repository_id"])):
                if (route.get("route_status") in ("routed", "review")
                    and (route.get("invocation") or {}).get("tool_name") == "invoke_subagent"
                    and (route.get("owner_session") or {}).get("session_id") == sid
                    and route.get("subagent_id") is None):
                    candidates.append((cr, sr, route))
        if candidates:
            cr, sr, route = max(candidates, key=lambda item: item[2]["created_at"])
            _append_records_by_state_root(config, {sr: (cr, [{
                "format": ROUTE_ATTACH_FORMAT, "route_id": route["route_id"],
                "attached_at": now_iso, "subagent_id": child_id.strip(),
            }])})
        return {}

    completion_tools: dict[str, tuple[str, str, str]] = {}
    for agent_name in registered_agents():
        for comp_tool, (launch_tool, ended_reason) in get_adapter(agent_name).native_completion_tools().items():
            completion_tools[comp_tool] = (agent_name, launch_tool, ended_reason)

    if tool_name in completion_tools:
        expected_host, expected_tool, ended_reason = completion_tools[tool_name]
        if tool_name == "Agent" and bool(tool_args.get("run_in_background")):
            return {}
        requested_model = str(tool_args.get("model") or "").strip() if tool_name == "Agent" else ""
        candidates = []
        for repo in _candidate_repositories(config, payload):
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            for route in load_repository_routes(cr, sr, str(repo["repository_id"])):
                if (route.get("route_status") in ("routed", "review")
                    and route.get("execution_mode") == "native"
                    and route.get("host_agent") == expected_host
                    and (route.get("invocation") or {}).get("tool_name") == expected_tool
                    and _session_matches_or_unowned(route, sid)
                    and (not requested_model or route.get("model") == requested_model)):
                    candidates.append((cr, sr, route))
        if candidates:
            cr, sr, route = max(candidates, key=lambda item: item[2]["created_at"])
            _append_records_by_state_root(config, {sr: (cr, [{
                "format": ROUTE_ENDED_FORMAT, "route_id": route["route_id"],
                "ended_at": now_iso,
                "reason": ended_reason,
            }])})
        return {}

    if tool_name == "swarm":
        action = str(tool_args.get("action") or "").strip().lower()
        name = str(tool_args.get("name") or "").strip()
        if not name or action not in ("add", "kill"):
            return {}
        by_sr: dict[Path, tuple[Path, list[dict]]] = {}
        for repo in _candidate_repositories(config, payload):
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            routes = load_repository_routes(cr, sr, str(repo["repository_id"]))
            if action == "kill":
                for r in routes:
                    if r.get("route_status") not in ("routed", "review"):
                        continue
                    if (r.get("invocation") or {}).get("tool_name") != "swarm":
                        continue
                    if _swarm_roster_name(r) == name and _session_matches_or_unowned(r, sid):
                        by_sr.setdefault(sr, (cr, []))[1].append(
                            {
                                "format": ROUTE_ENDED_FORMAT,
                                "route_id": r["route_id"],
                                "ended_at": now_iso,
                                "reason": "swarm_kill",
                            }
                        )
            elif action == "add":
                already_named = any(
                    r.get("route_status") in ("routed", "review")
                    and (r.get("invocation") or {}).get("tool_name") == "swarm"
                    and _swarm_roster_name(r) == name
                    and _session_matches_or_unowned(r, sid)
                    for r in routes
                )
                if not already_named:
                    req_model = str(tool_args.get("model") or "").strip()
                    candidates = [
                        r
                        for r in routes
                        if r.get("route_status") in ("routed", "review")
                        and (r.get("invocation") or {}).get("tool_name") == "swarm"
                        and _swarm_roster_name(r) == "task-worker"
                        and (r.get("owner_session") or {}).get("session_id") == sid
                        and (not req_model or r.get("model") == req_model)
                    ]
                    if candidates:
                        candidates.sort(key=lambda r: r["created_at"], reverse=True)
                        by_sr.setdefault(sr, (cr, []))[1].append(
                            {
                                "format": ROUTE_ATTACH_FORMAT,
                                "route_id": candidates[0]["route_id"],
                                "attached_at": now_iso,
                                "worker_name": name,
                            }
                        )
        _append_records_by_state_root(config, by_sr)
        return {}

    if tool_name == "manage_subagents":
        sub_action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        if sub_action not in ("kill_all", "kill"):
            return {}
        ids = tool_args.get("ConversationIds") or tool_args.get("conversationIds") or []
        ids = {value for value in ids if isinstance(value, str)} if isinstance(ids, list) else set()
        by_sr = {}
        for repo in _candidate_repositories(config, payload):
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            routes = load_repository_routes(cr, sr, str(repo["repository_id"]))
            for r in routes:
                if (
                    r.get("route_status") in ("routed", "review")
                    and (r.get("invocation") or {}).get("tool_name") == "invoke_subagent"
                    and (r.get("owner_session") or {}).get("session_id") == sid
                    and (sub_action == "kill_all" or r.get("subagent_id") in ids)
                ):
                    by_sr.setdefault(sr, (cr, []))[1].append(
                        {
                            "format": ROUTE_ENDED_FORMAT,
                            "route_id": r["route_id"],
                            "ended_at": now_iso,
                            "reason": "subagent_kill_all" if sub_action == "kill_all" else "subagent_kill",
                        }
                    )
        _append_records_by_state_root(config, by_sr)
        return {}

    if tool_name not in ("Bash", "run_command", ""):
        return {}

    raw_cmd = tool_args.get("command") if "command" in tool_args else tool_args.get("CommandLine")
    command_str = str(raw_cmd) if isinstance(raw_cmd, str) else ""
    if not command_str:
        return {}

    # 1. Backfill `owner_session` strictly from route-creation outputs (`agr plan` / `--switched-to`),
    # never from read/inspection commands or input arguments.
    if _invokes_route_creation(command_str):
        output_haystack = json.dumps(
            {
                "tool_response": payload.get("tool_response"),
                "toolResult": payload.get("toolResult"),
            },
            default=str,
        )
        input_ids = set(_ROUTE_ID_RE.findall(command_str))
        created_ids = set(_ROUTE_ID_RE.findall(output_haystack)) - input_ids
        if created_ids:
            by_sr = {}
            for repo in _candidate_repositories(config, payload):
                cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
                routes = load_repository_routes(cr, sr, str(repo["repository_id"]))
                for r in routes:
                    if (
                        r["route_id"] in created_ids
                        and r.get("route_status") in ("routed", "review")
                        and r.get("owner_session") is None
                    ):
                        by_sr.setdefault(sr, (cr, []))[1].append(
                            {
                                "format": ROUTE_ATTACH_FORMAT,
                                "route_id": r["route_id"],
                                "attached_at": now_iso,
                                "owner_session": {"host": host, "session_id": sid},
                            }
                        )
            _append_records_by_state_root(config, by_sr)

    # 2. Track cross-agent CLI worker execution (`codex exec`, `claude -p`, `agy -p`).
    cli_spec = _parse_cli_worker_command(command_str)
    if cli_spec is not None:
        cli_agent, cli_model = cli_spec
        all_candidates: list[tuple[Path, Path, dict]] = []
        bound_pids: set[int] = set()
        for repo in _candidate_repositories(config, payload):
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            routes = load_repository_routes(cr, sr, str(repo["repository_id"]))
            for r in routes:
                wp = r.get("worker_process")
                if r.get("worker_alive") is True and isinstance(wp, dict) and isinstance(wp.get("pid"), int):
                    bound_pids.add(wp["pid"])
                if r.get("execution_mode") != "cli" or not _is_unsettled_route(r):
                    continue
                if r.get("target_agent") != cli_agent:
                    continue
                if cli_model is not None and r.get("model") != cli_model:
                    continue
                if not _session_matches_or_unowned(r, sid):
                    continue
                all_candidates.append((cr, sr, r))

        if all_candidates:
            all_candidates.sort(
                key=lambda item: (
                    item[2].get("worker_alive") is not True,
                    item[2].get("route_status") in ("routed", "review"),
                    item[2]["created_at"],
                ),
                reverse=True,
            )
            cr, sr, target_route = all_candidates[0]
            owner_pid = (target_route.get("owner_process") or {}).get("pid")
            live_worker = discover_live_cli_worker_process(
                cli_agent,
                target_route.get("model"),
                owner_pid=owner_pid if isinstance(owner_pid, int) else None,
                exclude_pids=bound_pids,
            )
            by_sr = {}
            if live_worker is not None:
                attach_rec: dict = {
                    "format": ROUTE_ATTACH_FORMAT,
                    "route_id": target_route["route_id"],
                    "attached_at": now_iso,
                    "worker_process": live_worker,
                }
                if target_route.get("owner_session") is None:
                    attach_rec["owner_session"] = {"host": host, "session_id": sid}
                by_sr[sr] = (cr, [attach_rec])
            elif not bool(tool_args.get("IsDaemon")) and target_route.get("route_status") in ("routed", "review"):
                by_sr[sr] = (
                    cr,
                    [
                        {
                            "format": ROUTE_ENDED_FORMAT,
                            "route_id": target_route["route_id"],
                            "ended_at": now_iso,
                            "reason": "cli_exit",
                        }
                    ],
                )
            _append_records_by_state_root(config, by_sr)

    return {}


def _handle_stop(config, host: str, payload: dict, now_dt) -> dict:
    sid = _extract_session_id(payload)
    if not sid:
        return {}

    try:
        host_uses_idle_stop = get_adapter(host).uses_idle_stop_protocol
    except AgRouteError:
        host_uses_idle_stop = False
    if host_uses_idle_stop or any(
        get_adapter(name).handles_stop_payload(payload) for name in registered_agents()
    ):
        # Antigravity encodes Stop payloads with protojson (`omitempty`), omitting `fullyIdle` when false.
        if not bool(payload.get("fullyIdle", False)):
            return {}
        open_items = _open_routes_for_session(config, payload, sid)
        if not open_items:
            return {}
        term_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
        cont_active = bool(payload.get("continuationActive", False)) or _nonneg_int(payload.get("executionNum")) > 0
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
