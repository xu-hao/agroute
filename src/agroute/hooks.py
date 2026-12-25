"""Cross-host lifecycle hook handlers (`agr hook`) for conversation-scoped route liveness."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex

from .adapters import get_adapter
from .config import load_config
from .liveness import discover_live_cli_worker_process, discover_owner_process, is_process_alive
from .native_claude import agent_event as claude_agent_event, route_token as claude_route_token
from .files import waiting_at_most
from .route_store import RouteStoreError, append_route_records, indexed_store, read_events, writable_store
from .route_token import route_tokens_in
from .routes import (
    AGENT_EVENT_FORMAT,
    ROUTE_ATTACH_FORMAT,
    ROUTE_ENDED_FORMAT,
    ROUTE_STALE_FORMAT,
    SESSION_END_SOURCE,
    _observation_root,
    _resolve_howhard_root,
    launched_qualified_model,
    live_bound_worker_pids,
    latest_session_process,
    load_hook_routes,
    open_session_agents,
    registered_repositories,
    scanned_launch_link,
)
from .state import claim
from .usage import _now_utc, _usage_locked
from .trust import ConfigApprovalError, shell_quote
from .validation import AgRouteError, format_timestamp, registered_agents

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,256}$")
_ROUTE_ID_RE = re.compile(r"\broute-[0-9a-f]{12}\b")
_AGR_BIN_RE = re.compile(r"(?:^|[\s/\"'])ag(?:r|route)\b")
_AGR_PLAN_RE = re.compile(r"\bplan\b")
_MODEL_FLAG_RE = re.compile(r"(?:--model(?:=|\s+)|-m\s+)['\"]?([A-Za-z0-9._:/-]+)['\"]?")
_AGR_EXEC_RE = re.compile(r"(?:^|[\s/\"'])ag(?:r|route)\s+exec\b")
_REMINDER_MAX_ROUTES = 8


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


def _readable(state_root: str) -> bool:
    """Whether a route store can be read. One that cannot must not keep the others from an event."""
    try:
        with indexed_store(Path(state_root)) as db:
            return db is not None
    except RouteStoreError:
        return False


def _own_repository_entries(config, payload: dict) -> list[dict]:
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
            raw_paths.append(cwd)
        for raw_p in raw_paths:
            p = Path(raw_p)
            if not p.is_dir():
                continue
            try:
                sub_cfg = load_config(None, project=p, include_user_config=False)
                sub_state_root = sub_cfg.state_root
            except Exception:
                continue
            by_state.setdefault(
                str(sub_state_root),
                {
                    "capture_root": str(sub_cfg.capture_root),
                    "state_root": str(sub_state_root),
                    "repository_id": sub_cfg.project_identity or sub_cfg.capture_root.name,
                },
            )
    return list(by_state.values())


def _ordered_repositories(config, payload: dict) -> list[dict]:
    """Own repositories first, then registered repositories without opening their stores."""
    entries = _own_repository_entries(config, payload)
    if not getattr(config, "explicit_state", False):
        seen = {entry["state_root"] for entry in entries}
        for item in registered_repositories(config):
            sr = item.get("state_root")
            if isinstance(sr, str) and sr and sr not in seen:
                seen.add(sr)
                entries.append(item)
    return entries


def _candidate_repositories(config, payload: dict) -> list[dict]:
    return [
        entry
        for entry in _ordered_repositories(config, payload)
        if _readable(entry["state_root"])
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
        routes = load_hook_routes(
            cr,
            sr,
            str(repo["repository_id"]),
            session_id=session_id,
            open_only=True,
            detail=False,
            need_observations=True,
            run_trackers=True,
            skip_trackers_unless_ended=False,
        )
        for r in routes:
            if not _is_unsettled_route(r):
                continue
            sess = r.get("owner_session")
            if isinstance(sess, dict) and sess.get("session_id") == session_id:
                matched.append((cr, sr, r))
    return matched


@dataclass(frozen=True)
class LaunchLink:
    """The outcome of linking one native agent launch to a planned route.

    `method` is `token` (the launch names the route), `unique` (exactly one open route matches
    the owner session, host tool and model), `ambiguous` (several match: `route_id` stays
    `None` and `candidates` lists them) or `none` (nothing matches, or the token names no
    open route). A launch is never linked by recency.
    """

    route_id: str | None
    method: str
    candidates: tuple[str, ...] = ()
    state_root: Path | None = None
    capture_root: Path | None = None


def _linked_route_ids_for(state_root: Path, route_ids) -> set[str]:
    """Subset of `route_ids` that already have a launch linked: an agent event, bound subagent, or worker name."""
    wanted = sorted({rid for rid in route_ids if isinstance(rid, str) and rid})
    if not wanted:
        return set()
    linked: set[str] = set()
    attach_seqs: list[int] = []
    with indexed_store(state_root) as db:
        if db is None:
            return set()
        marks = ",".join("?" for _ in wanted)
        for seq, kind, rid in db.execute(
            f"SELECT sequence, kind, route_id FROM indexed "
            f"WHERE kind IN ('agent', 'attach') AND route_id IN ({marks})",
            wanted,
        ):
            if kind == "agent":
                linked.add(rid)
            elif kind == "attach":
                attach_seqs.append(seq)
        if attach_seqs:
            for rec in read_events(db, attach_seqs).values():
                rid = rec.get("route_id")
                if isinstance(rid, str) and rid and (rec.get("subagent_id") or rec.get("worker_name")):
                    linked.add(rid)
    return linked


def link_native_launch(
    config,
    payload: dict,
    *,
    host: str,
    tool: str,
    model: str | None = None,
    launch_input: object = None,
    session_id: str | None = None,
    include_linked: bool = False,
) -> LaunchLink:
    """Link a native agent launch to the open route it carries out; never guess by recency.

    The host trackers call this with the launch tool's name (`Agent`, `spawn_agent`,
    `invoke_subagent` or `swarm`), the model the launch reports (`None` when unknown),
    and the launch tool input (a dict or text) that may carry the route token.

    1. A launch whose input names exactly one route (`agroute-route: route-<id>` or a
       worker name embedding the id) links to that route when it is open and native on
       `host`, planned for the launch `tool`, and owned by `session_id` (an unknown
       `session_id` links only a route no session owns). The token is text the model copied,
       so a link by token is model-reported. A token naming no such route, or two different
       routes, links nothing and never falls back to step 2.
    2. Otherwise the launch links only when exactly one open native route on `host` has the
       same owner session, launch tool and normalized model (`AgentAdapter.normalize_model`,
       so `opus` equals `claude-opus-5-5`), and no launch linked yet unless `include_linked`.
       More than one match is `ambiguous`.

    The caller records the link (an agent event with the returned `route_id`, a route attach)
    in `state_root`; this function only reads.
    """
    sid = session_id or _extract_session_id(payload)
    try:
        adapter = get_adapter(host)
    except AgRouteError:
        return LaunchLink(None, "none")
    tokens = route_tokens_in(launch_input)
    if tokens:
        if len(tokens) != 1:
            return LaunchLink(None, "none")
        token = next(iter(tokens))

        def owner(route: dict) -> str | None:
            sess = route.get("owner_session")
            return sess.get("session_id") if isinstance(sess, dict) else None

        for repo in _owning_repositories(config, payload, token):
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            for route in load_hook_routes(
                cr,
                sr,
                str(repo["repository_id"]),
                route_ids=(token,),
                host=host,
                execution_mode="native",
                open_only=True,
                detail=True,
                need_observations=True,
                run_trackers=True,
                skip_trackers_unless_ended=True,
            ):
                # The token is text the model copied, so it must also agree with what the hook
                # knows: the launch tool, and the owner session (an unknown session links only
                # a route no session owns).
                if (
                    route["route_id"] == token
                    and route.get("host_agent") == host
                    and route.get("route_status") in ("routed", "review")
                    and (route.get("invocation") or {}).get("tool_name") == tool
                    and owner(route) in (None, sid)
                ):
                    return LaunchLink(token, "token", (token,), sr, cr)
        return LaunchLink(None, "none")

    if sid is None:
        return LaunchLink(None, "none")
    wanted = adapter.normalize_model(model) if isinstance(model, str) and model.strip() else None
    model_matcher = (lambda m: adapter.normalize_model(m) == wanted) if wanted is not None else None

    def owner(route: dict) -> str | None:
        sess = route.get("owner_session")
        return sess.get("session_id") if isinstance(sess, dict) else None

    matches: list[tuple[Path, Path, dict]] = []
    for repo in _candidate_repositories(config, payload):
        cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
        candidates = [
            route
            for route in load_hook_routes(
                cr,
                sr,
                str(repo["repository_id"]),
                session_id=sid,
                host=host,
                execution_mode="native",
                open_only=True,
                model_matcher=model_matcher,
                detail=True,
                need_observations=True,
                run_trackers=True,
                skip_trackers_unless_ended=True,
            )
            if route.get("host_agent") == host
            and route.get("route_status") in ("routed", "review")
            and owner(route) == sid
            and (route.get("invocation") or {}).get("tool_name") == tool
            and (wanted is None or adapter.normalize_model(str(route.get("model") or "")) == wanted)
        ]
        if not candidates:
            continue
        linked = (
            set()
            if include_linked
            else _linked_route_ids_for(sr, (route["route_id"] for route in candidates))
        )
        for route in candidates:
            if not include_linked and (
                route["route_id"] in linked or route.get("subagent_id") or route.get("agent_id")
            ):
                continue
            matches.append((cr, sr, route))
    ids = tuple(route["route_id"] for _, _, route in matches)
    if len(matches) == 1:
        cr, sr, route = matches[0]
        return LaunchLink(route["route_id"], "unique", ids, sr, cr)
    return LaunchLink(None, "ambiguous" if matches else "none", ids)


def _repo_config_for(config, cr: Path, sr: Path):
    """The configuration of the repository at `cr`, or None while its project `state_dir` waits for approval."""
    if sr == config.state_root:
        return config
    repo_cfg = load_config(
        None,
        project=cr,
        state_directory=sr if getattr(config, "explicit_state", False) else None,
        include_user_config=False,
    )
    try:
        repo_cfg.state_root
    except ConfigApprovalError:
        return None
    return repo_cfg


def _with_host_process(state_root: Path, records: list[dict]) -> list[dict]:
    """A start record names the process that hosts its session, unless the latest plan or attach of that
    session names a live one, so that the record stops counting as work once that process ends (#353).
    """
    over = {r.get("agent_id") for r in records if r.get("event") == "ended" and not r.get("resumable")}
    found: list[dict | None] = []
    out = []
    for record in records:
        if record.get("format") == AGENT_EVENT_FORMAT and record.get("event") == "started" \
                and record.get("agent_id") not in over:
            known = latest_session_process(state_root, record["owner_session_id"])
            if known is None or not is_process_alive(known):
                if not found:
                    found.append(discover_owner_process())
                if found[0] is not None:
                    record = {**record, "owner_process": found[0]}
        out.append(record)
    return out


def _append_records_by_state_root(
    config,
    records_by_sr: dict[Path, tuple[Path, list[dict]]],
    *,
    filter_records: Callable[[Path, list[dict]], list[dict]] | None = None,
) -> None:
    for sr, (cr, records) in records_by_sr.items():
        if not records or not writable_store(sr):
            continue
        repo_cfg = _repo_config_for(config, cr, sr)
        if repo_cfg is None:
            continue
        with suppress(AgRouteError, OSError), _usage_locked(repo_cfg):  # the other stores still get theirs
            if filter_records is not None:
                records = filter_records(sr, records)
            if records:
                claim(repo_cfg)
                append_route_records(sr, _with_host_process(sr, records))


def _record_agents_gone(config, payload: dict, session_id: str, now_iso: str) -> None:
    """A session that ends takes its native agents with it: record their end too, for agents started outside
    agr and on closed routes, which no stale record reaches (#353).
    """
    by_sr: dict[Path, tuple[Path, list[dict]]] = {}
    for repo in _candidate_repositories(config, payload):
        cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
        events = [  # the plugin's hooks say "claude" for Codex sessions too: take each agent's own host
            claude_agent_event(agent_id=agent["agent_id"], owner_session_id=session_id, event="ended",
                               reason="owner_gone", source=SESSION_END_SOURCE, at=now_iso,
                               route_id=agent["route_id"], host=agent["host"])
            for agent in open_session_agents(sr, session_id)
        ]
        if events:
            by_sr[sr] = (cr, events)
    _append_records_by_state_root(config, by_sr)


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
        if repo_cfg is None:
            continue
        links = [
            scanned_launch_link(cr, sr, repo_cfg.project_identity or cr.name, r["route_id"], stale_iso, route=r)
            for r in routes
        ]
        records = [link for link in links if link is not None] + [
            {
                "format": ROUTE_STALE_FORMAT,
                "route_id": r["route_id"],
                "stale_at": stale_iso,
                "session_id": session_id,
                "reason": reason,
            }
            for r in routes
        ]
        with suppress(AgRouteError, OSError), _usage_locked(repo_cfg):
            from .usage import reconcile_reservation_on_close_locked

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
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            resp = None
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
    return wn.strip() if isinstance(wn, str) and wn.strip() else None


def _store_holds_route_if_readable(sr: Path, route_id: str) -> bool | None:
    """Whether `sr` holds a plan record for `route_id`, or `None` if unreadable/absent."""
    try:
        with indexed_store(sr) as db:
            if db is None:
                return None
            return (
                db.execute("SELECT 1 FROM indexed WHERE kind='plan' AND route_id=? LIMIT 1", (route_id,)).fetchone()
                is not None
            )
    except RouteStoreError:
        return None


def _claude_agent_launched(sr: Path, agent_id: str) -> bool | None:
    """Whether `sr` recorded a Claude `started` agent event for `agent_id`, or `None` if unreadable/absent."""
    try:
        with indexed_store(sr) as db:
            if db is None:
                return None
            return (
                db.execute(
                    "SELECT 1 FROM indexed WHERE kind='agent' AND host='claude' AND agent=? "
                    "AND (extra='started' OR extra LIKE '%:started') LIMIT 1",
                    (agent_id,),
                ).fetchone()
                is not None
            )
    except RouteStoreError:
        return None


def _owning_repositories(config, payload: dict, route_id: str | None) -> list[dict]:
    """Candidate repositories that own a Claude agent: the one holding `route_id`, else the hook's own.

    The hook's own repository is the configured one plus the one resolved from the payload `cwd`;
    other registered repositories on the host never receive the event.
    """
    own_entries = _own_repository_entries(config, payload)
    readable_states: dict[str, bool] = {}
    if route_id:
        holders: list[dict] = []
        for repo in own_entries:
            held = _store_holds_route_if_readable(Path(repo["state_root"]), route_id)
            readable_states[repo["state_root"]] = held is not None
            if held:
                holders.append(repo)
        if holders:
            return holders
        if not getattr(config, "explicit_state", False):
            seen = {repo["state_root"] for repo in own_entries}
            for repo in registered_repositories(config):
                sr = repo.get("state_root")
                if not isinstance(sr, str) or not sr or sr in seen:
                    continue
                seen.add(sr)
                if _store_holds_route_if_readable(Path(sr), route_id):
                    holders.append(repo)
            if holders:
                return holders

    own_roots = {str(config.state_root)}
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip() and Path(cwd).is_dir() and not getattr(config, "explicit_state", False):
        try:
            own_roots.add(str(load_config(None, project=Path(cwd), include_user_config=False).state_root))
        except Exception:
            pass
    out: list[dict] = []
    for repo in own_entries:
        sr = repo["state_root"]
        if sr not in own_roots:
            continue
        is_ok = readable_states.get(sr)
        if is_ok is None:
            is_ok = _readable(sr)
        if is_ok:
            out.append(repo)
    return out


def _record_claude_agent_events(
    config, payload: dict, agent_id: str, build, *, require_launched: bool, route_id: str | None = None
) -> None:
    """Append `build(sr)` events for a Claude agent to its owning repository (that saw it launched, if required)."""
    by_sr: dict[Path, tuple[Path, list[dict]]] = {}
    if require_launched:
        # `SubagentStop` and `TaskStop` carry no route token: the owner is whichever store recorded `started`.
        entries = _own_repository_entries(config, payload)
        if not getattr(config, "explicit_state", False):
            seen = {entry["state_root"] for entry in entries}
            for item in registered_repositories(config):
                sr = item.get("state_root")
                if isinstance(sr, str) and sr and sr not in seen:
                    seen.add(sr)
                    entries.append(item)
        for repo in entries:
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            if _claude_agent_launched(sr, agent_id):
                by_sr[sr] = (cr, build(sr))
    else:
        for repo in _owning_repositories(config, payload, route_id):
            cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
            by_sr[sr] = (cr, build(sr))
    _append_records_by_state_root(config, by_sr)


def _launch_model_warning(config, payload: dict, route_id: str) -> str | None:
    """What to tell the coordinator when the launch linked to `route_id` reported another version."""
    for repo in _owning_repositories(config, payload, route_id):
        cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
        for route in load_hook_routes(
            cr,
            sr,
            str(repo["repository_id"]),
            route_ids=(route_id,),
            open_only=False,
            need_observations=False,
            run_trackers=False,
        ):
            if route.get("route_id") == route_id and route.get("model_mismatch"):
                return (
                    f"agroute: route {route_id} was planned for {route['model']}, but the launch reported "
                    f"{route['actual_model']}. The route keeps the planned model and records the launched one. "
                    f"Do not use the plan's matched receipt: record raw native feedback for "
                    f"{launched_qualified_model(route)} (agr show {route_id} prints the commands)."
                )
    return None


def _handle_claude_agent_tool(
    config, payload: dict, tool_name: str, tool_args: dict, sid: str, now_iso: str
) -> str | None:
    """Translate `PostToolUse` `Agent` and `TaskStop` into agent events (never from model text).

    Returns a warning when the launch reported another model version than its route planned.
    """
    resp = payload.get("tool_response")
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            resp = None
    if not isinstance(resp, dict):
        resp = {}
    if resp.get("is_error"):
        return None
    if tool_name == "TaskStop":
        task_id = tool_args.get("task_id") or tool_args.get("taskId") or resp.get("task_id")
        if isinstance(task_id, str) and task_id.strip():
            task_id = task_id.strip()
            _record_claude_agent_events(
                config, payload, task_id,
                lambda sr: [claude_agent_event(
                    agent_id=task_id, owner_session_id=sid, event="ended", reason="killed",
                    source="hook:PostToolUse:TaskStop", at=now_iso,
                )],
                require_launched=True,
            )
        return None
    agent_id = resp.get("agentId")
    status = resp.get("status")
    if not isinstance(agent_id, str) or not agent_id.strip() or status not in ("async_launched", "completed"):
        return None
    agent_id = agent_id.strip()
    model = resp.get("resolvedModel") if isinstance(resp.get("resolvedModel"), str) else None
    token = claude_route_token(tool_args.get("prompt"), resp.get("prompt"))
    source = "hook:PostToolUse:Agent"

    def build(sr: Path) -> list[dict]:
        common = {"agent_id": agent_id, "owner_session_id": sid, "source": source, "at": now_iso,
                  "route_id": token, "model": model}
        out = [claude_agent_event(event="started", **common)]
        if status == "completed":
            out.append(claude_agent_event(event="ended", reason="completed", **common))
        return out

    _record_claude_agent_events(config, payload, agent_id, build, require_launched=False, route_id=token)
    return _launch_model_warning(config, payload, token) if token and model else None


def _handle_subagent(config, payload: dict, event: str, now_dt) -> dict:
    """`SubagentStart` / `SubagentStop`; side agents (empty `agent_type`) and unknown ids are ignored."""
    sid = _extract_session_id(payload)
    agent_id = payload.get("agent_id")
    agent_type = payload.get("agent_type")
    if not sid or not isinstance(agent_id, str) or not agent_id.strip():
        return {}
    if not isinstance(agent_type, str) or not agent_type.strip():
        return {}
    agent_id = agent_id.strip()
    now_iso = format_timestamp(now_dt)
    started = event == "subagent-start"
    _record_claude_agent_events(
        config, payload, agent_id,
        lambda sr: [claude_agent_event(
            agent_id=agent_id, owner_session_id=sid, event="started" if started else "ended",
            reason=None if started else "completed",
            source="hook:SubagentStart" if started else "hook:SubagentStop", at=now_iso,
        )],
        require_launched=not started,
    )
    return {}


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
        for route in load_hook_routes(
            cr,
            sr,
            str(repo["repository_id"]),
            host="codex",
            execution_mode="native",
            open_only=open_only,
            detail=True,
            need_observations=True,
            run_trackers=True,
            skip_trackers_unless_ended=True,
        ):
            if (
                (not open_only or route.get("route_status") in ("routed", "review"))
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
        if unlinked_only and (route.get("subagent_id") or route.get("agent_id")):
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
    link = link_native_launch(
        config,
        payload,
        host="codex",
        tool="spawn_agent",
        model=str(tool_args.get("model") or "").strip() or None,
        launch_input=tool_args,
        session_id=sid,
    )
    if link.route_id is None or link.state_root is None or link.capture_root is None:
        return
    _append_records_by_state_root(config, {link.state_root: (link.capture_root, [{
        "format": ROUTE_ATTACH_FORMAT,
        "route_id": link.route_id,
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
    tokens = route_tokens_in(tool_args)
    if tokens:
        chosen = _codex_select_single_route(open_routes, sid=sid, tokens=tokens, require_owner=False, unlinked_only=False)
        targets = [chosen] if chosen is not None else []
    else:
        from .native_codex import agent_path_route_id

        closed_id = _first_nonempty_str(tool_args, ("id", "agent_id", "agentId", "target", "subagent_id"))
        if closed_id is None:
            closed_id = _first_nonempty_str(_codex_tool_response_dict(payload), ("agent_id", "agentId", "id", "target"))
        closed_route_id = agent_path_route_id(closed_id)
        linked_any = [
            item
            for item in all_routes
            if closed_id is not None
            and (
                closed_id in (item[2].get("subagent_id"), item[2].get("agent_id"))
                or (closed_route_id is not None and item[2].get("route_id") == closed_route_id)
            )
        ]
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


def _tool_result(payload: dict) -> object:
    raw = payload.get("result")
    if raw is None:
        raw = payload.get("toolResult")
    if raw is None:
        raw = payload.get("tool_response")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            return raw
    return raw


def _tool_result_dicts(result: object, *, marker: str | None = None) -> list[dict]:
    """Return top-level JSON objects from a parsed or plain-text tool result."""
    if isinstance(result, dict):
        return [result]
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)]
    if not isinstance(result, str) or "{" not in result:
        return []
    decoder = json.JSONDecoder()
    if marker is None:
        pos = result.find("{")
        try:
            obj, _ = decoder.raw_decode(result, pos)
        except (ValueError, RecursionError):
            return []
        return [obj] if isinstance(obj, dict) else []

    dicts: list[dict] = []
    pos = 0
    while True:
        idx = result.find(marker, pos)
        if idx == -1:
            break
        line_start = result.rfind("\n", 0, idx) + 1
        line_end = result.find("\n", idx)
        if line_end == -1:
            break
        if result[line_start:line_end] != marker:
            pos = line_end + 1
            continue
        start = line_end + 1
        while start < len(result) and result[start].isspace():
            start += 1
        try:
            obj, end = decoder.raw_decode(result, start)
        except (ValueError, RecursionError):
            break
        if isinstance(obj, dict):
            dicts.append(obj)
        pos = end
    return dicts


def _launched_subagent_ids(payload: dict, sid: str) -> list[str]:
    """Return validated child conversation IDs from an invoke_subagent tool result."""
    from .native_agy import valid_conversation_id

    return list(dict.fromkeys(
        c
        for d in _tool_result_dicts(_tool_result(payload), marker="Created the following subagent:")
        for c in (d.get("conversationId") or d.get("conversation_id"),)
        if isinstance(c, str) and valid_conversation_id(c) and c != sid
    ))


def _append_agent_events(config, payload: dict, sid: str, events: list[dict], *, db_killed: set[str]) -> None:
    """Append agent events to the stores holding this session's routes, else to the configured store."""
    if not events:
        return
    repos = _candidate_repositories(config, payload)
    owned: dict[Path, tuple[Path, list[dict]]] = {}
    for repo in repos:
        cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
        if load_hook_routes(
            cr,
            sr,
            str(repo["repository_id"]),
            session_id=sid,
            open_only=False,
            detail=False,
            need_observations=False,
            run_trackers=False,
        ):
            owned[sr] = (cr, list(events))
    if not owned and repos:
        first = repos[0]
        owned[Path(first["state_root"])] = (Path(first["capture_root"]), list(events))

    def filter_repeated_kills(state_root: Path, records: list[dict]) -> list[dict]:
        from .route_store import read_route_records
        from .routes import _agent_events_by_agent

        # Check persisted state under the same lock as the append so overlapping hooks see prior kills.
        states = _agent_events_by_agent([
            record for record in read_route_records(state_root)
            if record.get("host") == "agy" and record.get("owner_session_id") == sid
        ])
        repeated = {
            cid for (_, cid), state in states.items()
            if cid in db_killed and state["state"] == "ended" and state["reason"] == "killed"
        }
        return [record for record in records if record["agent_id"] not in repeated]

    _append_records_by_state_root(config, owned, filter_records=filter_repeated_kills if db_killed else None)


def _launch_route(
    config, payload: dict, *, host: str, tool: str, tool_args: dict, sid: str, launch_input: object = None
) -> LaunchLink:
    """Decide once which open route an Antigravity launch belongs to, using `link_native_launch`."""
    model = str(tool_args.get("Model" if tool == "invoke_subagent" else "model") or "").strip() or None
    return link_native_launch(
        config, payload, host=host, tool=tool, model=model,
        launch_input=tool_args if launch_input is None else launch_input, session_id=sid,
    )


def _record_agy_launch(
    config, payload: dict, *, host: str, tool: str, sid: str, now_iso: str,
    link: LaunchLink, agent_ids: list[str], model: str | None, attach_key: str, attach_val: str,
    launch_input: object = None,
) -> None:
    """Append the `started` event and route attach link using one shared launch decision."""
    started = []
    if host == "agy" and agent_ids:
        from .native_agy import agent_event

        refused = sorted(route_tokens_in(launch_input)) if link.route_id is None and launch_input is not None else []
        started = [
            agent_event(agent_id=cid, owner_session_id=sid, event="started",
                        source=f"hook:PostToolUse:{tool}", at=now_iso, route_id=link.route_id, route_refused=refused or None, model=model)
            for cid in agent_ids
        ]
    attach = (
        {"format": ROUTE_ATTACH_FORMAT, "route_id": link.route_id, "attached_at": now_iso, attach_key: attach_val}
        if attach_val and link.route_id is not None else None
    )
    if link.route_id is not None and link.state_root is not None:
        records = [*started, attach] if attach is not None else started
        if records:
            _append_records_by_state_root(config, {link.state_root: (link.capture_root, records)})
    elif started:
        _append_agent_events(config, payload, sid, started, db_killed=set())


def _handle_agy_swarm_add(
    config, host: str, tool_args: dict, payload: dict, sid: str, now_iso: str, name: str
) -> None:
    """Link and record a `swarm` `add` launch only when a present result confirms `status: added`."""
    has_result = any(k in payload for k in ("result", "toolResult", "tool_response"))
    added = next((d for d in _tool_result_dicts(_tool_result(payload)) if d.get("status") == "added"), None)
    if has_result and added is None:
        return
    worker_name = name or (
        added.get("name").strip() if isinstance(added, dict) and isinstance(added.get("name"), str) else ""
    )
    if not worker_name and added is None:
        return
    agent_ids: list[str] = []
    model: str | None = None
    if host == "agy" and added is not None:
        from .native_agy import valid_conversation_id

        cid, raw_model = added.get("conversation_id"), added.get("model")
        if not valid_conversation_id(cid) or cid == sid:
            return
        agent_ids = [cid]
        model = raw_model if isinstance(raw_model, str) and raw_model else None
    launch_input = tool_args if name or not worker_name else {**tool_args, "name": worker_name}
    link = _launch_route(
        config, payload, host=host, tool="swarm", tool_args=tool_args, sid=sid, launch_input=launch_input
    )
    _record_agy_launch(
        config, payload, host=host, tool="swarm", sid=sid, now_iso=now_iso,
        link=link, agent_ids=agent_ids, model=model, attach_key="worker_name", attach_val=worker_name,
        launch_input=launch_input,
    )


def _inspect_agy_kill_store(
    sr: Path,
    sid: str,
    agent_ids: list[str],
    *,
    worker_name: str | None = None,
    hint_rids: set[str] = frozenset(),
    check_attach_subagents: bool = False,
    check_open_subagent_routes: bool = False,
) -> dict | None:
    """One indexed read of `sr` for an Antigravity kill; returns None if unreadable or absent."""
    try:
        with indexed_store(sr) as db:
            if db is None:
                return None
            own_agents: dict[str, set[str]] = {}
            foreign_agents: set[str] = set()
            if agent_ids:
                marks = ",".join("?" for _ in agent_ids)
                for agent, sess, rid in db.execute(
                    f"SELECT DISTINCT agent, session, route_id FROM indexed "
                    f"WHERE kind='agent' AND host='agy' AND agent IN ({marks})",
                    agent_ids,
                ):
                    if sess == sid:
                        own_agents.setdefault(agent, set())
                        if isinstance(rid, str) and rid:
                            own_agents[agent].add(rid)
                    elif isinstance(sess, str) and sess:
                        foreign_agents.add(agent)
            has_session_route = (
                db.execute(
                    "SELECT 1 FROM indexed WHERE kind IN ('plan', 'attach') AND session=? LIMIT 1",
                    (sid,),
                ).fetchone()
                is not None
            )
            candidate_rids: set[str] = {rid for rids in own_agents.values() for rid in rids}
            if hint_rids:
                marks = ",".join("?" for _ in hint_rids)
                for (rid,) in db.execute(
                    f"SELECT DISTINCT route_id FROM indexed WHERE kind='plan' AND host='agy' AND route_id IN ({marks})",
                    sorted(hint_rids),
                ):
                    candidate_rids.add(rid)
            attach_agents: dict[str, set[str]] = {}
            if (check_attach_subagents and agent_ids) or worker_name or check_open_subagent_routes:
                open_attach_seqs = [
                    seq
                    for (seq,) in db.execute(
                        "SELECT a.sequence FROM indexed a "
                        "JOIN indexed p ON p.route_id = a.route_id "
                        "WHERE a.kind='attach' AND p.kind='plan' AND p.host='agy' "
                        "AND p.route_id NOT IN ("
                        "  SELECT route_id FROM indexed WHERE kind IN ('close', 'ended', 'stale') AND route_id IS NOT NULL"
                        ")"
                    )
                ]
                if open_attach_seqs:
                    id_set = set(agent_ids)
                    for rec in read_events(db, open_attach_seqs).values():
                        rid = rec.get("route_id")
                        if not isinstance(rid, str) or not rid:
                            continue
                        sub_id = rec.get("subagent_id")
                        wn = rec.get("worker_name")
                        if (
                            check_attach_subagents
                            and isinstance(sub_id, str)
                            and sub_id in id_set
                            and sub_id not in foreign_agents
                        ):
                            candidate_rids.add(rid)
                            attach_agents.setdefault(sub_id, set()).add(rid)
                        if worker_name and isinstance(wn, str) and wn.strip() == worker_name:
                            candidate_rids.add(rid)
                        if check_open_subagent_routes and isinstance(sub_id, str) and sub_id:
                            candidate_rids.add(rid)
            foreign_routes: set[str] = set()
            own_routes: set[str] = set()
            if candidate_rids:
                marks = ",".join("?" for _ in candidate_rids)
                for rid, sess in db.execute(
                    f"SELECT DISTINCT route_id, session FROM indexed "
                    f"WHERE kind='agent' AND host='agy' AND route_id IN ({marks}) AND session IS NOT NULL",
                    sorted(candidate_rids),
                ):
                    if sess == sid:
                        own_routes.add(rid)
                    else:
                        foreign_routes.add(rid)
            return {
                "own_agents": own_agents,
                "foreign_agents": foreign_agents,
                "attach_agents": attach_agents,
                "has_session_route": has_session_route,
                "candidate_rids": candidate_rids - foreign_routes,
                "own_routes": own_routes,
            }
    except RouteStoreError:
        return None


def _handle_agy_kill(
    config,
    host: str,
    payload: dict,
    sid: str,
    now_iso: str,
    *,
    route_tool: str,
    end_reason: str,
    events_by_agent: dict[str, dict],
    db_killed: set[str],
    worker_name: str | None = None,
    hint_rids: set[str] = frozenset(),
    check_open_subagent_routes: bool = False,
) -> None:
    """Record Antigravity kill agent events and route ends in the route's own store, opening only needed stores."""
    agent_ids = list(events_by_agent)
    id_set = set(agent_ids)
    if not agent_ids and not worker_name and not check_open_subagent_routes:
        return

    repos = _ordered_repositories(config, payload)
    own_count = len(_own_repository_entries(config, payload))
    by_sr: dict[Path, tuple[Path, list[dict]]] = {}
    placed_stores: dict[str, list[tuple[Path, Path]]] = {}
    all_foreign_agents: set[str] = set()
    session_repos: list[tuple[Path, Path]] = []
    first_readable: tuple[Path, Path] | None = None

    for idx, repo in enumerate(repos):
        if idx >= own_count and agent_ids and len(placed_stores) == len(agent_ids):
            break
        cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
        info = _inspect_agy_kill_store(
            sr,
            sid,
            agent_ids,
            worker_name=worker_name,
            hint_rids=hint_rids,
            check_attach_subagents=route_tool == "invoke_subagent",
            check_open_subagent_routes=check_open_subagent_routes,
        )
        if info is None:
            continue
        if first_readable is None:
            first_readable = (cr, sr)
        if info["has_session_route"]:
            session_repos.append((cr, sr))
        all_foreign_agents.update(info["foreign_agents"])
        for cid in info["own_agents"]:
            placed_stores.setdefault(cid, []).append((cr, sr))
        for cid in info["attach_agents"]:
            if (cr, sr) not in placed_stores.get(cid, ()):
                placed_stores.setdefault(cid, []).append((cr, sr))

        if info["candidate_rids"]:
            for r in load_hook_routes(
                cr,
                sr,
                str(repo["repository_id"]),
                route_ids=info["candidate_rids"],
                open_only=True,
                detail=True,
                need_observations=True,
                run_trackers=True,
                skip_trackers_unless_ended=True,
            ):
                if r.get("route_status") not in ("routed", "review"):
                    continue
                if (r.get("invocation") or {}).get("tool_name") != route_tool:
                    continue
                if not _session_matches_or_unowned(r, sid):
                    continue
                rid = r["route_id"]
                if route_tool == "swarm":
                    matched = _swarm_roster_name(r) == worker_name or (r.get("agent_id") in id_set)
                    matched_cid = r.get("agent_id") if r.get("agent_id") in id_set else None
                else:
                    sub_id, ag_id = r.get("subagent_id"), r.get("agent_id")
                    if check_open_subagent_routes:
                        sess_id = (r.get("owner_session") or {}).get("session_id")
                        matched_cid = sub_id if sub_id in id_set else (ag_id if ag_id in id_set else None)
                        owned_by_sid = (
                            sess_id == sid
                            or rid in info["own_routes"]
                            or (matched_cid is not None and matched_cid not in info["foreign_agents"])
                        )
                        matched = bool(sub_id or ag_id) and owned_by_sid and (
                            matched_cid is not None or r.get("run_state") == "running"
                        )
                    else:
                        matched_cid = sub_id if sub_id in id_set else (ag_id if ag_id in id_set else None)
                        matched = matched_cid is not None and matched_cid not in info["foreign_agents"]
                if not matched:
                    continue
                by_sr.setdefault(sr, (cr, []))[1].append({
                    "format": ROUTE_ENDED_FORMAT,
                    "route_id": rid,
                    "ended_at": now_iso,
                    "reason": end_reason,
                })
                if matched_cid is not None and (cr, sr) not in placed_stores.get(matched_cid, ()):
                    placed_stores.setdefault(matched_cid, []).append((cr, sr))

    if host == "agy" and events_by_agent:
        fallback_targets = session_repos or ([first_readable] if first_readable is not None else [])
        for cid, ev in events_by_agent.items():
            targets = placed_stores.get(cid)
            if targets is None:
                if cid in all_foreign_agents:
                    continue
                targets = fallback_targets
            for cr, sr in targets:
                by_sr.setdefault(sr, (cr, []))[1].append(dict(ev))

    def filter_repeated_kills(state_root: Path, records: list[dict]) -> list[dict]:
        from .route_store import read_route_records
        from .routes import _agent_events_by_agent

        states = _agent_events_by_agent([
            record for record in read_route_records(state_root)
            if record.get("host") == "agy" and record.get("owner_session_id") == sid
        ])
        repeated = {
            cid for (_, cid), state in states.items()
            if cid in db_killed and state["state"] == "ended" and state["reason"] == "killed"
        }
        return [
            record for record in records
            if record.get("format") != AGENT_EVENT_FORMAT or record.get("agent_id") not in repeated
        ]

    _append_records_by_state_root(config, by_sr, filter_records=filter_repeated_kills if db_killed else None)


def _handle_post_tool(config, host: str, payload: dict, now_dt) -> dict:
    """Record what a tool call shows, then add any warning for the coordinator to an empty answer."""
    warnings: list[str] = []
    out = _record_post_tool(config, host, payload, now_dt, warnings)
    if warnings and not out:
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n".join(warnings)}}
    return out


def _record_post_tool(config, host: str, payload: dict, now_dt, warnings: list[str]) -> dict:
    sid = _extract_session_id(payload)
    if not sid:
        return {}
    tool_name, tool_args, has_error = _extract_tool_context(payload)
    if has_error:
        return {}

    now_iso = format_timestamp(now_dt)

    if host == "claude" and tool_name in ("Agent", "TaskStop"):
        warning = _handle_claude_agent_tool(config, payload, tool_name, tool_args, sid, now_iso)
        if warning:
            # Not returned here: a foreground launch still has its route end to record below.
            warnings.append(warning)
        if tool_name == "TaskStop":
            return {}

    if tool_name == "spawn_agent":
        _handle_codex_spawn_agent(config, payload, tool_args, sid, now_iso)
        return {}

    if tool_name == "close_agent":
        _handle_codex_close_agent(config, payload, tool_args, sid, now_iso)
        return {}

    if tool_name == "invoke_subagent":
        child_ids = _launched_subagent_ids(payload, sid)
        if not child_ids:
            return {}
        link = (
            _launch_route(config, payload, host=host, tool="invoke_subagent", tool_args=tool_args, sid=sid)
            if len(child_ids) == 1 else LaunchLink(None, "none")
        )
        _record_agy_launch(
            config, payload, host=host, tool="invoke_subagent", sid=sid, now_iso=now_iso, link=link,
            agent_ids=child_ids, model=None,
            attach_key="subagent_id", attach_val=child_ids[0].strip() if len(child_ids) == 1 else "",
            launch_input=tool_args if len(child_ids) == 1 else None,
        )
        return {}

    completion_tools: dict[str, tuple[str, str, str]] = {}
    for agent_name in registered_agents():
        for comp_tool, (launch_tool, ended_reason) in get_adapter(agent_name).native_completion_tools().items():
            completion_tools[comp_tool] = (agent_name, launch_tool, ended_reason)

    if tool_name in completion_tools:
        expected_host, expected_tool, ended_reason = completion_tools[tool_name]
        if tool_name == "Agent":
            raw_resp = payload.get("tool_response")
            if raw_resp is not None:
                resp = raw_resp
                if isinstance(resp, str):
                    try:
                        resp = json.loads(resp)
                    except ValueError:
                        return {}
                if not isinstance(resp, dict):
                    return {}
                if bool(resp.get("is_error")) or bool(resp.get("isError")):
                    return {}
                if resp.get("status") != "completed":
                    return {}
            else:
                rib = tool_args.get("run_in_background")
                is_bg = rib.strip().lower() not in ("", "false", "0", "no") if isinstance(rib, str) else bool(rib)
                if is_bg:
                    return {}
        requested_model = str(tool_args.get("model") or "").strip() if tool_name == "Agent" else ""
        if tool_name == "Agent" and not requested_model and not route_tokens_in(tool_args):
            # A synchronous `Agent` call is its own launch and completion, so no earlier
            # linked launch can be required. Without a token or a model, nothing says this
            # call is the planned route's agent rather than an unrelated one: leave it open.
            return {}
        link = link_native_launch(
            config,
            payload,
            host=expected_host,
            tool=expected_tool,
            model=requested_model or None,
            launch_input=tool_args,
            session_id=sid,
            include_linked=True,
        )
        if link.route_id is not None and link.state_root is not None:
            _append_records_by_state_root(config, {link.state_root: (link.capture_root, [{
                "format": ROUTE_ENDED_FORMAT, "route_id": link.route_id,
                "ended_at": now_iso,
                "reason": ended_reason,
            }])})
        return {}

    if tool_name == "swarm":
        action = str(tool_args.get("action") or "").strip().lower()
        name = str(tool_args.get("name") or "").strip()
        if action not in ("add", "kill") or (action == "kill" and not name):
            return {}
        if action == "kill":
            events_by_agent: dict[str, dict] = {}
            hint_rids: set[str] = set()
            if host == "agy":
                from .native_agy import AgyNativeTracker, agent_event, roster_route_id

                members = AgyNativeTracker().swarm_members(sid)
                events_by_agent = {
                    cid: agent_event(
                        agent_id=cid, owner_session_id=sid, event="ended", reason="killed",
                        source="hook:PostToolUse:swarm", at=now_iso, route_id=None, model=m["model"],
                    )
                    for cid, m in members.items()
                    if m["name"] == name
                }
                hint = roster_route_id(name)
                if hint:
                    hint_rids.add(hint)
            _handle_agy_kill(
                config, host, payload, sid, now_iso,
                route_tool="swarm", end_reason="swarm_kill",
                events_by_agent=events_by_agent, db_killed=set(),
                worker_name=name, hint_rids=hint_rids,
            )
            return {}
        _handle_agy_swarm_add(config, host, tool_args, payload, sid, now_iso, name)
        return {}

    if tool_name == "manage_subagents":
        sub_action = str(tool_args.get("Action") or tool_args.get("action") or "").strip().lower()
        if sub_action not in ("kill_all", "kill"):
            return {}
        from .native_agy import AgyNativeTracker, agent_event, valid_conversation_id

        db_killed: set[str] = set()
        check_open_subagent_routes = False
        hint_rids = set()
        if sub_action == "kill_all":
            check_open_subagent_routes = True
            if host == "agy":
                tracker = AgyNativeTracker()
                killable = tracker.kill_all_children(sid)
                raw_ids = [c for c in tracker.subagent_states(sid) if c in killable]
                db_killed = {c for c in raw_ids if killable[c]}
            else:
                raw_ids = []
        else:
            raw = tool_args.get("ConversationIds") or tool_args.get("conversationIds") or []
            raw_ids = [v for v in raw if isinstance(v, str)] if isinstance(raw, list) else []
        valid_ids = [c for c in dict.fromkeys(raw_ids) if valid_conversation_id(c) and c != sid]
        events_by_agent = {
            c: agent_event(
                agent_id=c, owner_session_id=sid, event="ended", reason="killed",
                source="hook:PostToolUse:manage_subagents", at=now_iso,
            )
            for c in valid_ids
        }
        if host == "agy" and valid_ids:
            tracker = AgyNativeTracker()
            for c in valid_ids:
                tok, _ = tracker._transcript_head(c)
                if tok:
                    hint_rids.add(tok)
        _handle_agy_kill(
            config, host, payload, sid, now_iso,
            route_tool="invoke_subagent",
            end_reason="subagent_kill_all" if sub_action == "kill_all" else "subagent_kill",
            events_by_agent=events_by_agent, db_killed=db_killed,
            hint_rids=hint_rids, check_open_subagent_routes=check_open_subagent_routes,
        )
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
        result_val = _tool_result(payload)
        output_haystack = result_val if isinstance(result_val, str) else json.dumps(result_val, default=str)
        input_ids = set(_ROUTE_ID_RE.findall(command_str))
        created_ids = set(_ROUTE_ID_RE.findall(output_haystack)) - input_ids
        if created_ids:
            by_sr = {}
            for repo in _candidate_repositories(config, payload):
                cr, sr = Path(repo["capture_root"]), Path(repo["state_root"])
                routes = load_hook_routes(
                    cr,
                    sr,
                    str(repo["repository_id"]),
                    route_ids=created_ids,
                    open_only=True,
                    detail=False,
                    need_observations=True,
                    run_trackers=False,
                )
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
            bound_pids.update(live_bound_worker_pids(sr))
            routes = load_hook_routes(
                cr,
                sr,
                str(repo["repository_id"]),
                session_id=sid,
                include_unowned=True,
                target_agent=cli_agent,
                execution_mode="cli",
                open_only=True,
                detail=False,
                need_observations=True,
                run_trackers=True,
                skip_trackers_unless_ended=False,
            )
            for r in routes:
                if r.get("execution_mode") != "cli" or not _is_unsettled_route(r):
                    continue
                if r.get("worker_alive") is True:
                    continue  # its worker runs, so this command neither is that worker nor ends it (#353)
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


def _finished_command(route: dict, project: Path, state_root: Path) -> str:
    journal = _observation_root(project, _resolve_howhard_root(project, state_root))
    store = " --state-dir " + shell_quote(str(journal)) if journal is not None else ""
    outcome = "<clean|loud|silent|interrupted>"
    decision = route.get("decision_id")
    mismatch = bool(route.get("model_mismatch"))
    if decision and not route.get("host_affinity_applied") and not mismatch:
        return f"howhard observe {shlex.quote(decision)} {outcome} --id <EXECUTION_ID> --json{store}"

    # A launch that reported another version is scored as that version, never with the planned receipt.
    cell = shlex.quote(launched_qualified_model(route) if mismatch else route["qualified_model"])
    if route.get("effort") is not None:
        cell += " " + shlex.quote(route["effort"])
    close = shlex.join(["agr", "close", route["route_id"]])
    return (
        f"howhard observe <TASK> {cell} {outcome} --native --id <EXECUTION_ID> "
        f"--text-file <ORIGINAL_TASK_FILE> --project-context <ORIGINAL_CONTEXT_JSON> --json{store} "
        f"&& {close} --obs <EXECUTION_ID> --state-dir {shell_quote(str(state_root))} --json"
    )


def _stop_reminder(open_items: list[tuple[Path, Path, dict]], *, closing: str) -> str:
    """Reconcile the coordinator's open routes: what is open, whether a launch is linked, what to run."""
    shown = open_items[:_REMINDER_MAX_ROUTES]
    ids_by_root: dict[Path, list[str]] = {}
    for _, sr, route in shown:
        if route.get("execution_mode") == "native":
            ids_by_root.setdefault(sr, []).append(route["route_id"])
    linked_by_root: dict[Path, set[str]] = {
        sr: _linked_route_ids_for(sr, rids) for sr, rids in ids_by_root.items()
    }
    lines = [
        f"{len(open_items)} agroute route(s) from this conversation have no howhard observation or "
        f"agr close yet. Whether these agents finished rests on what you report, so record the howhard outcome "
        f"for finished work or cancel an abandoned route (never cancel a running worker or a route whose "
        f"decision you will re-plan; use agr plan --replaces instead):"
    ]
    for cr, sr, route in shown:
        rid = route["route_id"]
        if route.get("execution_mode") == "native":
            if rid in linked_by_root.get(sr, ()) or route.get("subagent_id") or route.get("agent_id"):
                state = "launch linked"
            else:
                state = (
                    f"no linked launch (never launched; launched in the background, which is not "
                    f"linked; or the launch call did not end with `agroute-route: {rid}`)"
                )
        else:
            state = "wrapped agr exec worker"
        if route.get("model_mismatch"):
            state += f"; launched as {route['actual_model']}, not the planned model, so record raw native feedback"
        lines.append(f"- {rid} ({route.get('target_agent')}/{route.get('model')}, {route.get('execution_mode')}): {state}")
        owner = shell_quote(str(cr))
        cancel = shlex.join(["agr", "close", rid, "--status", "cancelled", "--state-dir"]) + " " + shell_quote(str(sr))
        lines.append(f"    finished: (cd {owner} && {_finished_command(route, cr, sr)})")
        lines.append(f"    abandoned or never launched: (cd {owner} && {cancel})")
    if len(open_items) > _REMINDER_MAX_ROUTES:
        lines.append(
            f"- ...and {len(open_items) - _REMINDER_MAX_ROUTES} more open route(s); "
            f"Settle these routes to see the rest."
        )
    lines.append(closing)
    return "\n".join(lines)


def _handle_stop(config, host: str, payload: dict) -> dict:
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
        # The end of a turn is not the end of the conversation: remind once, and leave the routes open.
        term_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
        cont_active = bool(payload.get("continuationActive", False)) or _nonneg_int(payload.get("executionNum")) > 0
        if term_reason != "NO_TOOL_CALL" or cont_active:
            return {}
        open_items = _open_routes_for_session(config, payload, sid)
        if not open_items:
            return {}
        return {
            "decision": "continue",
            "reason": _stop_reminder(
                open_items,
                closing=(
                    "Record the howhard observation or agr close for each finished or abandoned route before "
                    "ending the turn. Leave a route open if its worker still has work to do."
                ),
            ),
        }

    if bool(payload.get("stop_hook_active", False)):
        return {}
    open_items = _open_routes_for_session(config, payload, sid)
    if not open_items:
        return {}
    return {
        "decision": "block",
        "reason": _stop_reminder(
            open_items,
            closing=(
                "If their workflow is finished or abandoned, record howhard observe or agr close now; "
                "if background work is still running, state that briefly and stop."
            ),
        ),
    }


def _handle_session_end(config, payload: dict, now_dt) -> dict:
    sid = _extract_session_id(payload)
    if not sid:
        return {}
    open_items = _open_routes_for_session(config, payload, sid)
    if open_items:
        reason = str(payload.get("reason") or "session_end")
        _mark_routes_stale(config, open_items, session_id=sid, reason=reason, now_dt=now_dt)
    _record_agents_gone(config, payload, sid, format_timestamp(now_dt))
    return {}


@waiting_at_most(4.0)  # for all locks together: a host stops a hook after 10 seconds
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
        if event in ("subagent-start", "subagent-stop"):
            return _handle_subagent(config, parsed, event, now_dt)
        if event == "stop":
            return _handle_stop(config, eff_host, parsed)
        if event == "session-end":
            return _handle_session_end(config, parsed, now_dt)
        return {}
    except Exception:
        return {}
