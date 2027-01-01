"""Lightweight native quota and rate-limit tracking across Codex, Claude Code, and Antigravity."""

from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
from http import HTTPStatus
import inspect
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import stat
import subprocess
import sys
import time
import uuid

from . import usage_process
from .process_launch import resolve_executable
from .adapters import get_adapter
from .files import atomic_write, locked, parse_json, read_regular, spool_root
from .proc_locks import lock_file, unlock_file
from .quota_history import QuotaCoverage, QuotaReading, QuotaReport, quota_history_label, record_quota_history
from .source_reads import file_stamp, kept
from .route_store import append_route_records, read_reservation_snapshot
from .state import StoreWriteError, _is_writable_dir, check, claim, identity_locked, store_write_error
from .trust import ConfigApprovalError, require_approval
from .validation import (
    AGENTS,
    AgRouteAuthError,
    AgRouteError,
    AgRouteNoQuotaWindowsError,
    AgRouteProbeTimeoutError,
    agent_id,
    boolean,
    format_timestamp,
    keys,
    number,
    percentage,
    parse_timestamp,
    registered_agents,
    table,
    text,
)

USAGE_STORE_FORMAT = "agroute-usage-store-v1"
RESERVATIONS_STORE_FORMAT = "agroute-reservations-v1"
RESERVATION_TTL_SECONDS = 18000.0
PROBE_TIMEOUT_SECONDS = 15
CODEX_RENEWAL_SECONDS = 1
REFRESH_ATTEMPTS = 2
AUTOMATIC_CHECK_SECONDS = 60.0
AUTOMATIC_CHECK_MAX_SECONDS = 1800.0
# Patch marker: the report covers every quota window the agent currently has.
COMPLETE_REPORT = "complete_report"
_HISTORY_COMPLETE = "_history_complete"
_HISTORY_WINDOW_FIELDS = (
    "window_minutes", "_history_source", "_history_alias", "_history_route", "_history_window",
    "_history_status_reset_at", "_history_used_pct",
)
# `plan_reported_at` is stored as this scope without evidence, because an older release refuses a new key.
PLAN_REPORT = "plan-report"
# `seen_until` is stored in the same way: evidence dated up to this future time was known to the last good probe.
SEEN_UNTIL = "seen-until"
# Evidence that is so much later than now is not from a clock change but from another process or computer.
CLOCK_TOLERANCE_SECONDS = 5
EPOCH_TIMESTAMP = "1970-01-01T00:00:00Z"
LATEST_TIMESTAMP = "9999-12-31T23:59:59Z"
INVALID_TIME_ERRORS = (ValueError, TypeError, AttributeError, OverflowError, OSError)


def _empty_window():
    return {"used_pct": None, "reset_at": None}


def _empty_agent_state():
    return {
        "session_5h": _empty_window(),
        "weekly_7d": _empty_window(),
        "rate_limited": False,
        "cooldown_until": None,
        "tiers": {},
        "updated_at": None,
        "source": None,
        "detected_plan": None,
        "plan_reported_at": None,
        "seen_until": None,
        "availability": _empty_window(),
        "scope_availability": {},
        "probe": {},
        "auth": {},
    }


def _empty_store():
    return {
        "format": USAGE_STORE_FORMAT,
        "agents": {name: _empty_agent_state() for name in registered_agents()},
    }


def _now_utc(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.utcoffset() is None:
            raise AgRouteError("now: expected timezone-aware ISO-8601 timestamp")
        return now.astimezone(timezone.utc)
    return parse_timestamp(now, "now")


def _validate_window(win, where):
    table(win, where)
    keys(
        win,
        ["used_pct", "reset_at"],
        ["status", "error", "observed_at", "measured_at", "event_id", "superseded_events"],
        where=where,
    )
    used = win["used_pct"]
    if used is not None:
        used = percentage(used, f"{where}.used_pct")
    reset_at = win["reset_at"]
    if reset_at is not None:
        reset_at = format_timestamp(parse_timestamp(reset_at, f"{where}.reset_at"))
    result = {"used_pct": used, "reset_at": reset_at}
    if "status" in win:
        if win["status"] not in ("rejected", "allowed", "reported", "not_started", "invalid"):
            raise AgRouteError(f"{where}.status: unsupported availability status")
        if win["status"] == "not_started":
            if reset_at is not None:
                raise AgRouteError(f"{where}.reset_at: must be null when status is 'not_started'")
            if used != 0.0:
                raise AgRouteError(f"{where}.used_pct: must be 0.0 when status is 'not_started'")
        elif win["status"] == "invalid":
            if used is not None or reset_at is not None:
                raise AgRouteError(f"{where}: invalid window must leave used_pct and reset_at null")
        result["status"] = win["status"]
    if win.get("error") is not None:
        result["error"] = text(win["error"], f"{where}.error", max_length=1024)
    for key in ("observed_at", "measured_at"):
        if win.get(key) is not None:
            result[key] = format_timestamp(parse_timestamp(win[key], f"{where}.{key}"))
    if win.get("event_id") is not None:
        result["event_id"] = text(win["event_id"], f"{where}.event_id", max_length=64)
    if "superseded_events" in win:
        ids = win["superseded_events"]
        if not isinstance(ids, list) or any(not isinstance(value, str) or len(value) > 64 for value in ids):
            raise AgRouteError(f"{where}.superseded_events: expected event identities")
        result["superseded_events"] = list(dict.fromkeys(ids))
    return result


def _without_history_fields(win):
    return {key: value for key, value in win.items() if key not in _HISTORY_WINDOW_FIELDS}


def _validate_probe(raw, where):
    table(raw, where)
    keys(raw, [], ["attempted_at", "succeeded_at", "failed_at", "error", "warnings"], where=where)
    result = {}
    for key in ("attempted_at", "succeeded_at", "failed_at"):
        if raw.get(key) is not None:
            result[key] = format_timestamp(parse_timestamp(raw[key], f"{where}.{key}"))
    if raw.get("error") is not None:
        result["error"] = text(raw["error"], f"{where}.error", max_length=4096)
    warnings = raw.get("warnings", [])
    if not isinstance(warnings, list) or any(not isinstance(value, str) for value in warnings):
        raise AgRouteError(f"{where}.warnings: expected warning strings")
    result["warnings"] = warnings
    return result


def _validate_auth(raw, where):
    table(raw, where)
    keys(raw, [], ["status", "observed_at", "error", "event_id", "superseded_events"], where=where)
    result = {}
    if raw.get("status") is not None:
        if raw["status"] not in ("expired", "logged_out"):
            raise AgRouteError(f"{where}.status: unsupported auth status")
        result["status"] = raw["status"]
    if raw.get("observed_at") is not None:
        result["observed_at"] = format_timestamp(parse_timestamp(raw["observed_at"], f"{where}.observed_at"))
    if raw.get("error") is not None:
        result["error"] = text(raw["error"], f"{where}.error", max_length=4096)
    if raw.get("event_id") is not None:
        result["event_id"] = text(raw["event_id"], f"{where}.event_id", max_length=64)
    if "superseded_events" in raw:
        ids = raw["superseded_events"]
        if not isinstance(ids, list) or any(not isinstance(value, str) or len(value) > 64 for value in ids):
            raise AgRouteError(f"{where}.superseded_events: expected event identities")
        result["superseded_events"] = list(dict.fromkeys(ids))
    return result


def _validate_store_payload(payload, *, agent: str | None = None):
    table(payload, "usage store")
    keys(payload, ["format", "agents"], where="usage store")
    if payload["format"] != USAGE_STORE_FORMAT:
        raise AgRouteError(f"usage store: unsupported format {payload['format']!r}")
    agents_obj = table(payload["agents"], "usage store.agents")
    if agent is None:
        valid_agents = registered_agents()
        extra_agents = tuple(name for name in valid_agents if name not in AGENTS)
        keys(agents_obj, AGENTS, optional=extra_agents, where="usage store.agents")
    else:
        valid_agents = (agent,)
        keys(agents_obj, [agent], where="usage store.agents")
    normalized = {"format": USAGE_STORE_FORMAT, "agents": {}}
    for name in valid_agents:
        where = f"usage store.agents.{name}"
        if name not in agents_obj:
            normalized["agents"][name] = _empty_agent_state()
            get_adapter(name).migrate_usage_state(normalized["agents"][name], {})
            continue
        raw = table(agents_obj[name], where)
        keys(
            raw,
            ["session_5h", "weekly_7d", "rate_limited", "cooldown_until", "tiers", "updated_at", "source"],
            ["availability", "scope_availability", "probe", "detected_plan", "plan_reported_at", "seen_until",
             "late_until", "auth"],
            where=where,
        )
        s5 = _validate_window(raw["session_5h"], f"{where}.session_5h")
        w7 = _validate_window(raw["weekly_7d"], f"{where}.weekly_7d")
        rl = boolean(raw["rate_limited"], f"{where}.rate_limited")
        cd = raw["cooldown_until"]
        if cd is not None:
            cd = format_timestamp(parse_timestamp(cd, f"{where}.cooldown_until"))
        tiers_raw = table(raw["tiers"], f"{where}.tiers")
        tiers = {}
        for tier_name, tier_win in tiers_raw.items():
            text(tier_name, f"{where}.tiers.{tier_name}", label=True, max_length=64)
            tiers[tier_name] = _validate_window(tier_win, f"{where}.tiers.{tier_name}")
        scoped = {}
        for scope, win in table(raw.get("scope_availability", {}), f"{where}.scope_availability").items():
            text(scope, f"{where}.scope_availability.{scope}", label=True, max_length=57)
            scoped[scope] = _validate_window(win, f"{where}.scope_availability.{scope}")
        updated = raw["updated_at"]
        if updated is not None:
            updated = format_timestamp(parse_timestamp(updated, f"{where}.updated_at"))
        src = raw["source"]
        if src is not None:
            src = text(src, f"{where}.source", max_length=64)
        det_plan = raw.get("detected_plan")
        if det_plan is not None:
            det_plan = text(det_plan, f"{where}.detected_plan", max_length=64)
            from .config import normalize_plan_slug
            det_plan = normalize_plan_slug(name, det_plan) or det_plan
        plan_time = raw.get("plan_reported_at")
        if plan_time is not None:
            plan_time = format_timestamp(parse_timestamp(plan_time, f"{where}.plan_reported_at"))
        entry = scoped.pop(PLAN_REPORT, None)
        if entry is not None and entry.get("event_id") == (det_plan or "none"):  # else an older release changed the plan
            plan_time = entry.get("observed_at")
        seen_until = raw.get("seen_until") or scoped.pop(SEEN_UNTIL, {}).get("event_id")
        if seen_until is not None:
            seen_until = format_timestamp(parse_timestamp(seen_until, f"{where}.seen_until"))
        normalized["agents"][name] = {
            "session_5h": s5,
            "weekly_7d": w7,
            "rate_limited": rl,
            "cooldown_until": cd,
            "tiers": tiers,
            "updated_at": updated,
            "source": src,
            "detected_plan": det_plan,
            "plan_reported_at": plan_time,
            "seen_until": seen_until,
            "availability": _validate_window(raw.get("availability", _empty_window()), f"{where}.availability"),
            "scope_availability": scoped,
            "probe": _validate_probe(raw.get("probe", {}), f"{where}.probe"),
            "auth": _validate_auth(raw.get("auth", {}), f"{where}.auth"),
        }
        get_adapter(name).migrate_usage_state(normalized["agents"][name], raw)
    return normalized


def _migrate_legacy_agy_epoch_windows(state):
    """Normalize pre-fix persisted Antigravity epoch sentinels on load."""
    for key, win in list(_patch_windows(state)):
        if win.get("reset_at") != EPOCH_TIMESTAMP:
            continue
        if win.get("used_pct") is not None and abs(float(win["used_pct"])) <= 1e-9 and win.get("status") in (
            None,
            "reported",
            "not_started",
        ):
            updated = dict(win)
            updated["used_pct"] = 0.0
            updated["reset_at"] = None
            updated["status"] = "not_started"
            _put_window(state, key, updated)
        else:
            rem_desc = (
                f"{100.0 - float(win['used_pct']):.1f}% remaining"
                if win.get("used_pct") is not None
                else "unknown remaining"
            )
            updated = {
                "used_pct": None,
                "reset_at": None,
                "status": "invalid",
                "error": f"{key}: epoch reset_at {EPOCH_TIMESTAMP} with {rem_desc} (<100% remaining) is invalid",
            }
            if win.get("observed_at"):
                updated["observed_at"] = win["observed_at"]
            _put_window(state, key, updated)


def _codex_availability(limited, cooldown=None, observed_at=None):
    status = "rejected" if limited or cooldown else "allowed"
    window = {"used_pct": None, "reset_at": cooldown, "status": status}
    if observed_at is not None:
        window["observed_at"] = observed_at
    return window


def _normalize_codex_limit(patch):
    if "rate_limited" in patch or "cooldown_until" in patch:
        limited = patch.pop("rate_limited", None)
        cooldown = patch.pop("cooldown_until", None)
        patch["availability"] = _codex_availability(limited, cooldown, patch.get("updated_at"))


def _migrate_codex_limit(state):
    """Put legacy global refusals on their own clock before merging newer counters."""
    if state.get("rate_limited") or state.get("cooldown_until"):
        window = _codex_availability(True, state.get("cooldown_until"), state.get("updated_at"))
        state["availability"] = _merge_window(state.get("availability") or _empty_window(), window)
        state["rate_limited"], state["cooldown_until"] = False, None


def _migrate_legacy_claude_state(state):
    """Retain old telemetry cooldowns as ordered, recoverable availability evidence."""
    if not state["rate_limited"] or state["source"] not in ("probe", "ingest", "discovered"):
        return
    matches = [key for key in ("session_5h", "weekly_7d")
               if state["cooldown_until"] and state[key]["reset_at"] == state["cooldown_until"]]
    key = matches[0] if len(matches) == 1 else "availability"
    win = {"used_pct": None, "reset_at": state["cooldown_until"], "status": "rejected"}
    if state["updated_at"]:
        win["observed_at"] = state["updated_at"]
    state[key] = win
    state["rate_limited"], state["cooldown_until"] = False, None


@contextmanager
def _usage_locked(config):
    with identity_locked(config):
        lock_path = config.state_root / "usage.lock"
        try:
            config.state_root.mkdir(parents=True, exist_ok=True)
            handle = lock_path.open("a+b")
        except OSError as exc:
            raise store_write_error(config, lock_path, exc) from exc
        with handle, locked(handle, lock_path):
            check(config)
            yield


def _newest_first(paths, now_dt):
    """`(late, current)` paths, newest first. A clock change can leave files that were written later than now."""
    found = sorted(((path.stat().st_mtime, path) for path in paths), key=lambda item: item[0], reverse=True)
    late = [path for modified, path in found if modified > now_dt.timestamp()]
    return late, [path for _, path in found[len(late):]]


def _discover_codex_live_patch(now_dt=None) -> dict:
    """Discover latest rate_limits from ${CODEX_HOME:-~/.codex}/sessions rollout JSONL files."""
    from .discovery import _codex_home

    now_dt = now_dt or _now_utc()
    sessions_dir = _codex_home() / "sessions"
    if not sessions_dir.is_dir():
        return {}
    try:
        candidates: list[Path] = []
        late: list[Path] = []
        # Walk newest year/month/day directories first for speed
        for year_dir in sorted(sessions_dir.iterdir(), reverse=True):
            if not year_dir.is_dir():
                continue
            for month_dir in sorted(year_dir.iterdir(), reverse=True):
                if not month_dir.is_dir():
                    continue
                for day_dir in sorted(month_dir.iterdir(), reverse=True):
                    if not day_dir.is_dir():
                        continue
                    ahead, files = _newest_first(day_dir.glob("*.jsonl"), now_dt)
                    late.extend(ahead)
                    candidates.extend(files[:3])
                    if len(candidates) >= 3:
                        break
                if len(candidates) >= 3:
                    break
            if len(candidates) >= 3:
                break
        if not candidates and not late:
            late, candidates = _newest_first(sessions_dir.rglob("*.jsonl"), now_dt)
    except OSError:
        return {}

    found, late_found = [], []
    for path in late[:3] + candidates[:3]:
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                read_len = min(size, 256 * 1024)
                f.seek(size - read_len)
                tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        late_seen = False
        for line in reversed(tail.splitlines()):
            if '"rate_limits"' not in line:
                continue
            patch: dict = {}
            observed = EPOCH_TIMESTAMP
            try:
                if not _parse_json_events(line, patch) or not patch:
                    continue
                # File touches do not refresh an old quota measurement.
                stamp = json.loads(line).get("timestamp")
                if stamp is not None:
                    observed = format_timestamp(parse_timestamp(stamp, "codex event timestamp"))
                    for _, win in _patch_windows(patch):
                        win.setdefault("observed_at", observed)
                        if win.get("used_pct") is not None:
                            win.setdefault("measured_at", observed)
            except INVALID_TIME_ERRORS:
                continue
            if parse_timestamp(observed) <= now_dt:
                found.append((observed, patch))
                break
            if not late_seen:
                late_seen = True
                late_found.append((observed, patch))

    def newest(items):
        return max(items, key=lambda item: parse_timestamp(item[0]))[1] if items else {}

    return {**newest(found), **({"_history_transcript": True} if found else {}),
            **({"_late": newest(late_found)} if late_found else {})}


def _is_valid_claude_assistant_turn(obj: dict) -> bool:
    if obj.get("type") != "assistant":
        return False
    if obj.get("error") or obj.get("isApiErrorMessage") or obj.get("is_error"):
        return False
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return False
    if msg.get("model") == "<synthetic>" or msg.get("error"):
        return False
    return True


def _discover_claude_live_patch(now_dt=None) -> dict:
    """Reconcile bounded recent transcript evidence by quota and event time."""
    from .discovery import _claude_home

    now_dt = now_dt or _now_utc()
    projects_dir = _claude_home() / "projects"
    if not projects_dir.is_dir():
        return {}
    files = _newest_transcripts(projects_dir, 5, now_dt)
    if files is None:
        return {}
    stamps = tuple((str(path), file_stamp(path)) for path in files)
    stamp = None if any(s is None for _, s in stamps) else stamps
    # The result follows from the newest transcripts alone, so it is kept while they are unchanged.
    patch, latest = kept(("claude-live-patch", str(projects_dir)), stamp, lambda: _claude_live_patch(files))
    if latest is not None and latest > now_dt:  # rare, and the result then depends on the time too
        patch = {**_claude_live_patch(files, now_dt)[0], "_late": patch}
    return deepcopy(patch)


def _newest_transcripts(projects_dir: Path, count: int, now_dt) -> list[Path] | None:
    """The `count` most recently modified `*.jsonl` files below `projects_dir`, newest first; `None` if unreadable.

    Files that were modified later than now, after a clock change, come first and have their own `count`.
    """
    found: list[tuple[int, str]] = []
    pending = [str(projects_dir)]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.name.endswith(".jsonl"):
                        found.append((entry.stat().st_mtime_ns, entry.path))
    except OSError:
        return None
    found.sort(reverse=True)
    late = sum(modified > now_dt.timestamp() * 1e9 for modified, _ in found)
    return [Path(path) for _, path in found[:min(late, count)] + found[late:late + count]]


def _claude_live_patch(files: list[Path], now_dt=None) -> tuple[dict, datetime | None]:
    """The evidence of the lines up to `now_dt`, or of all lines, and the time of the latest line."""
    patch = {}
    latest = None
    latest_explicit_valid_ts: str | None = None
    auth_explicit_ts = False
    for path in reversed(files):
        try:
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                start_offset = max(0, size - 256 * 1024)
                handle.seek(start_offset)
                tail = handle.read().decode("utf-8", errors="replace")
            fallback_time = format_timestamp(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
        except OSError:
            continue
        offset = start_offset
        for raw_line in tail.splitlines(keepends=True):
            line, line_offset = raw_line.strip(), offset
            offset += len(raw_line.encode("utf-8"))
            if not any(
                token in line
                for token in (
                    '"rate_limit_event"',
                    '"rate_limit_info"',
                    '"rateLimitInfo"',
                    '"authentication_failed"',
                    '"authentication_error"',
                    "Failed to authenticate",
                    '"api_error_status"',
                    '"loggedIn"',
                    '"usage_report"',
                    '"assistant"',
                    '"result"',
                    '"error"',
                )
            ):
                continue
            obj = None
            brace = line.find("{")
            if brace >= 0:
                try:
                    parsed = json.loads(line[brace:].strip())
                    if isinstance(parsed, dict):
                        obj = parsed
                except ValueError:
                    pass
            event_patch = {}
            try:
                line_time = parse_timestamp((obj or {}).get("timestamp") or fallback_time)
                recognized = _parse_json_events(line, event_patch, agent="claude")
            except INVALID_TIME_ERRORS:
                continue
            latest = max(latest or line_time, line_time)
            if now_dt is not None and line_time > now_dt:
                continue
            if recognized:
                ev_id = hashlib.sha256(f"{path}:{line_offset}:{line}".encode()).hexdigest()
                if isinstance(event_patch.get("auth"), dict):
                    auth_entry = deepcopy(event_patch["auth"])
                    explicit_ts = obj.get("timestamp") if isinstance(obj, dict) else None
                    auth_obs = auth_entry.setdefault("observed_at", fallback_time)
                    auth_entry["event_id"] = ev_id
                    if (
                        latest_explicit_valid_ts is not None
                        and explicit_ts is not None
                        and parse_timestamp(auth_obs) < parse_timestamp(latest_explicit_valid_ts)
                    ):
                        continue
                    prev_auth = patch.get("auth")
                    if (
                        not isinstance(prev_auth, dict)
                        or not prev_auth.get("observed_at")
                        or parse_timestamp(auth_obs) >= parse_timestamp(prev_auth["observed_at"])
                    ):
                        superseded = list(prev_auth.get("superseded_events", [])) if isinstance(prev_auth, dict) else []
                        if isinstance(prev_auth, dict) and prev_auth.get("event_id") and prev_auth["event_id"] != ev_id:
                            superseded.append(prev_auth["event_id"])
                        if superseded:
                            auth_entry["superseded_events"] = list(dict.fromkeys(superseded))[-256:]
                        patch["auth"] = auth_entry
                        auth_explicit_ts = explicit_ts is not None
                else:
                    for key, win in _patch_windows(event_patch, include_history=True):
                        win.setdefault("observed_at", fallback_time)
                        if win.get("used_pct") is not None:
                            win.setdefault("measured_at", win["observed_at"])
                        win["event_id"] = ev_id
                        previous = _get_window(patch, key)
                        _put_window(patch, key, _merge_window(previous, win))
                    _take_history_completeness(patch, event_patch, format_timestamp(line_time))
                    if "_history_plan" in event_patch and (
                        not patch.get("plan_reported_at") or line_time >= parse_timestamp(patch["plan_reported_at"])
                    ):
                        patch["_history_plan"] = event_patch["_history_plan"]
                        patch["plan_reported_at"] = format_timestamp(line_time)
                    patch.setdefault("warnings", []).extend(event_patch.get("warnings", []))
                    has_allowed = any(win.get("status") == "allowed" for _, win in _patch_windows(event_patch))
                    has_rejected = any(win.get("status") == "rejected" for _, win in _patch_windows(event_patch))
                    is_valid_usage_rep = (
                        isinstance(obj, dict)
                        and isinstance(obj.get("usage_report"), dict)
                        and any(key != "availability" and _window_has_evidence(win) for key, win in _patch_windows(event_patch))
                    )
                    if (has_allowed and not has_rejected) or is_valid_usage_rep:
                        valid_obs = (obj.get("timestamp") if isinstance(obj, dict) else None) or fallback_time
                        if isinstance(obj, dict) and obj.get("timestamp") is not None:
                            try:
                                ts_norm = format_timestamp(parse_timestamp(obj["timestamp"], "claude event timestamp"))
                                if latest_explicit_valid_ts is None or parse_timestamp(ts_norm) >= parse_timestamp(latest_explicit_valid_ts):
                                    latest_explicit_valid_ts = ts_norm
                            except AgRouteError:
                                pass
                        if isinstance(patch.get("auth"), dict):
                            auth_obs = patch["auth"].get("observed_at")
                            try:
                                if not auth_explicit_ts or not auth_obs or parse_timestamp(valid_obs) >= parse_timestamp(auth_obs):
                                    patch.pop("auth", None)
                                    auth_explicit_ts = False
                            except AgRouteError:
                                pass
            elif isinstance(obj, dict) and _is_valid_claude_assistant_turn(obj):
                valid_obs = obj.get("timestamp") or fallback_time
                if obj.get("timestamp") is not None:
                    try:
                        ts_norm = format_timestamp(parse_timestamp(obj["timestamp"], "claude event timestamp"))
                        if latest_explicit_valid_ts is None or parse_timestamp(ts_norm) >= parse_timestamp(latest_explicit_valid_ts):
                            latest_explicit_valid_ts = ts_norm
                    except AgRouteError:
                        pass
                if isinstance(patch.get("auth"), dict):
                    auth_obs = patch["auth"].get("observed_at")
                    try:
                        if not auth_explicit_ts or not auth_obs or parse_timestamp(valid_obs) >= parse_timestamp(auth_obs):
                            patch.pop("auth", None)
                            auth_explicit_ts = False
                    except AgRouteError:
                        pass
    return patch, latest


def _live_usage_cache_file() -> Path | None:
    if os.environ.get("AGROUTE_DISABLE_SPOOL"):
        return None
    if os.environ.get("AGROUTE_STATE_DIR") and not os.environ.get("AGROUTE_SPOOL_DIR"):
        return None
    return spool_root() / "live_usage_cache.json"


_IN_REFRESH_LOOP: ContextVar[bool] = ContextVar("agroute_in_refresh_loop", default=False)

CLAUDE_AUTH_CHECK_TIMEOUT_SECONDS = 5
AGY_PLAN_PROBE_TIMEOUT_SECONDS = 6
AGY_PLAN_STOP_TIMEOUT_SECONDS = 3
CODEX_RPC_STOP_TIMEOUT_SECONDS = 4
PROBE_WAIT_NOTICE_SECONDS = 2.0
PROBE_WAIT_BUFFER_SECONDS = 10.0


def _agent_login_dir(agent_name: str) -> tuple[str | None, str]:
    """Return `(env_value_or_None, default_dir)` for `agent_name`."""
    if agent_name == "claude":
        return os.environ.get("CLAUDE_CONFIG_DIR") or None, "~/.claude"
    if agent_name == "codex":
        return os.environ.get("CODEX_HOME") or None, "~/.codex"
    return None, agent_name


def _agent_login_key(agent_name: str) -> str | None:
    env_val, default_dir = _agent_login_dir(agent_name)
    if not env_val:
        return None
    login = os.path.realpath(os.path.expanduser(env_val))
    if login == os.path.realpath(os.path.expanduser(default_dir)):
        return None
    return hashlib.sha256(os.fsencode(login)).hexdigest()[:12]


def _agent_usage_paths(config, agent_name: str) -> tuple[Path | None, Path | None]:
    key = _agent_login_key(agent_name)
    cache_path = _live_usage_cache_file()
    if key is None:
        return (config.state_root / "usage.json" if config is not None else None), cache_path
    return (
        (config.state_root / f"usage-{agent_name}-{key}.json" if config is not None else None),
        (cache_path.parent / f"live_usage_cache-{agent_name}-{key}.json" if cache_path is not None else None),
    )


def _usage_probe_lock_path(config, agent_name: str) -> Path | None:
    try:
        cache_path = _live_usage_cache_file()
        if cache_path is None:
            return None
        env_val, default_dir = _agent_login_dir(agent_name)
        login = (
            os.path.realpath(os.path.expanduser(env_val or default_dir))
            if agent_name in ("claude", "codex")
            else agent_name
        )
        raw = f"{login}\0{config.state_root.resolve()}"
        key = hashlib.sha256(os.fsencode(raw)).hexdigest()[:12]
        return cache_path.parent / f"usage_probe_{agent_name}_{key}.lock"
    except (OSError, RuntimeError, ValueError, AgRouteError):  # an unusable folder: check without the lock
        return None


def _probe_attempt_timeout_seconds(config, agent_name: str) -> float:
    if config.agents[agent_name]["usage_probe_cmd"]:
        return float(PROBE_TIMEOUT_SECONDS)
    if agent_name == "claude":
        from .adapters import CLAUDE_PROBE_TIMEOUT_SECONDS
        # /usage + one-turn fallback + auth status (+ --text) + probe_plan_tier
        return float(2 * CLAUDE_PROBE_TIMEOUT_SECONDS + 3 * CLAUDE_AUTH_CHECK_TIMEOUT_SECONDS)
    if agent_name == "agy":
        return float(PROBE_TIMEOUT_SECONDS + AGY_PLAN_PROBE_TIMEOUT_SECONDS + AGY_PLAN_STOP_TIMEOUT_SECONDS)
    if agent_name == "codex":
        return float(PROBE_TIMEOUT_SECONDS + CODEX_RPC_STOP_TIMEOUT_SECONDS)
    return float(PROBE_TIMEOUT_SECONDS)


def _probe_wait_seconds(config, agent_name: str) -> float:
    return float(REFRESH_ATTEMPTS * _probe_attempt_timeout_seconds(config, agent_name))


_LOCK_RECORD_MAX_BYTES = 65536


def _open_usage_probe_lock_no_nofollow(lock_path: Path):
    """Open or create a writable regular lock file without O_NOFOLLOW, refusing links and non-regular files."""
    extra = (
        getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    for _ in range(4):
        try:
            lst = os.lstat(lock_path)
        except FileNotFoundError:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | extra, 0o600)
            except FileExistsError:
                continue
            except OSError:
                return None
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    os.close(fd)
                    return None
                return os.fdopen(fd, "rb")
            except OSError:
                with suppress(OSError):
                    os.close(fd)
                return None
        except OSError:
            return None

        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return None
        try:
            fd = os.open(lock_path, os.O_RDWR | extra)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                os.close(fd)
                return None
            if lst.st_ino and (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                os.close(fd)
                continue
            return os.fdopen(fd, "rb")
        except OSError:
            with suppress(OSError):
                os.close(fd)
            return None
    return None


def _open_usage_probe_lock(lock_path: Path | None):
    """Open a writable regular lock file (mode 0600) without blocking or following symlinks."""
    if lock_path is None:
        return None
    with suppress(OSError):
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not o_nofollow:
        return _open_usage_probe_lock_no_nofollow(lock_path)
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | o_nofollow
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except OSError:
        with suppress(OSError):
            os.close(fd)
        return None


def _read_lock_record(handle) -> dict:
    try:
        fd = handle.fileno()
        os.lseek(fd, 0, os.SEEK_SET)
        data = os.read(fd, _LOCK_RECORD_MAX_BYTES)
        obj = parse_json(data.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_lock_record(handle, failure: str | None, *, final: bool, wait: dict | None = None) -> None:
    record = {"id": uuid.uuid4().hex, "failure": failure, "final": final, **(wait or {})}
    payload = json.dumps(record).encode("utf-8")
    if len(payload) > _LOCK_RECORD_MAX_BYTES:
        record["failure"] = failure[:4096] if failure else None
        payload = json.dumps(record).encode("utf-8")
    if len(payload) > _LOCK_RECORD_MAX_BYTES:
        record = {"id": record["id"], "failure": None, "final": final}
        payload = json.dumps(record).encode("utf-8")
    with suppress(OSError):
        fd = handle.fileno()
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            step = os.write(fd, view[written:])
            if step <= 0:
                break
            written += step


def _emit_wait_notice(agent_name: str) -> None:
    with suppress(OSError, ValueError):
        if sys.stderr is not None:
            sys.stderr.write(f"agroute: waiting for another {agent_name} usage check\n")
            sys.stderr.flush()


def failed_check_wait(now, count: int) -> dict:
    """The lock-record fields of a failed check, dated when the check ends (#362)."""
    return {"failed_at": format_timestamp(_now_utc(now)), "failures": count}


def recorded_wait(record, now_dt):
    """`(due, failures)` of the failed check that a usage lock record keeps: `due` is when the automatic check may run
    again (None: now), `failures` the failures in a row (0: none). A damaged record, or one dated after now (a clock set
    back), counts as none. The wait is 60 seconds, doubled per further failure, at most 30 minutes."""
    failed_at = record.get("failed_at") if isinstance(record, dict) else None
    failures = record.get("failures") if isinstance(record, dict) else None
    if not (isinstance(failed_at, str) and type(failures) is int and failures > 0):
        return None, 0
    try:
        failed_at = parse_timestamp(failed_at, "failed_at")
    except (AgRouteError, *INVALID_TIME_ERRORS):
        return None, 0
    if failed_at > now_dt:
        return None, 0
    wait = min(AUTOMATIC_CHECK_MAX_SECONDS, AUTOMATIC_CHECK_SECONDS * 2 ** min(failures - 1, 5))
    try:
        due = failed_at + timedelta(seconds=wait)
    except OverflowError:  # past the last representable time: the wait holds to the end of time
        due = datetime.max.replace(tzinfo=timezone.utc)
    return (due if due > now_dt else None), failures


def automatic_wait(config, name: str, state, now_dt):
    """`(due, failures)` of the wait of `name`, which counts only while the store still shows its failure (#362)."""
    if _probe_failure_reason(state) is None:
        return None, 0
    return recorded_wait(read_usage_probe_record(config, name), now_dt)


def read_usage_probe_record(config, name: str) -> dict:
    """The record of the usage check lock of `name`, read without creating the lock file; {} if none is read."""
    try:
        path = _usage_probe_lock_path(config, name)
        if path is None:
            return {}
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return {}
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(path, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                return {}
            if lst.st_ino and (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                return {}
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                return _read_lock_record(handle)
        finally:
            if fd >= 0:
                os.close(fd)
    except OSError:
        return {}


class _UsageProbeLocks:
    def __init__(self, handles: dict[str, object], shared_failures: dict[str, str]):
        self._handles = handles
        self.shared_failures = shared_failures

    def is_locked(self, name: str) -> bool:
        return name in self._handles

    def reused_failure(self, name: str) -> str | None:
        return self.shared_failures.get(name)

    def write_result(self, name: str, failure: str | None, *, final: bool, wait: dict | None = None) -> None:
        handle = self._handles.get(name)
        if handle is not None:
            _write_lock_record(handle, failure, final=final, wait=wait)


def _unlock_and_remove(handles: dict[str, object], locked_names: list[str], name: str) -> None:
    if name in locked_names:
        with suppress(OSError):
            unlock_file(handles[name])
        locked_names.remove(name)


@contextmanager
def _acquire_usage_probe_locks(
    config,
    agents,
    *,
    notify_wait: bool = True,
    accept_results: bool = True,
    final_only: bool = True,
    host=None,
    now=None,
    pending_refresh=None,
):
    ordered = sorted(set(agents))
    total_wait = sum(_probe_wait_seconds(config, name) for name in ordered) + PROBE_WAIT_BUFFER_SECONDS
    start = time.monotonic()
    give_up = start + total_wait
    should_notify = notify_wait and os.environ.get("AGROUTE_IN_PRE_PLAN") != "1"
    notified = False

    # 1. Open every due agent's lock file and read its record id before any lock attempt.
    handles: dict[str, object] = {}
    before_ids: dict[str, str | None] = {}
    for name in ordered:
        handle = _open_usage_probe_lock(_usage_probe_lock_path(config, name))
        if handle is not None:
            handles[name] = handle
            before_ids[name] = _read_lock_record(handle).get("id")

    remaining = list(handles.keys())
    locked_names: list[str] = []
    shared_failures: dict[str, str] = {}
    try:
        # 2. Poll without holding locks while waiting, inspecting every remaining record each round.
        while remaining:
            taken: list[str] = []
            busy = False
            for name in list(remaining):
                try:
                    lock_file(handles[name], shared=False)
                except BlockingIOError:
                    busy = True
                    break
                except OSError:
                    remaining.remove(name)
                    with suppress(OSError):
                        handles.pop(name).close()
                    continue
                taken.append(name)
            if busy:
                for name in reversed(taken):
                    with suppress(OSError):
                        unlock_file(handles[name])
            else:
                locked_names = taken

            if accept_results:
                check_store = False
                for name in list(remaining):
                    rec = _read_lock_record(handles[name])
                    rec_id = rec.get("id")
                    if not isinstance(rec_id, str) or not rec_id or rec_id == before_ids[name]:
                        continue
                    failure = rec.get("failure")
                    is_final = rec.get("final") is True
                    if isinstance(failure, str) and failure:
                        if not final_only or is_final:
                            shared_failures[name] = failure
                            _unlock_and_remove(handles, locked_names, name)
                            remaining.remove(name)
                        continue
                    if failure is None and is_final:
                        before_ids[name] = rec_id
                        check_store = True
                if check_store:
                    now_dt = _now_utc(now)
                    if pending_refresh is not None:
                        pending_refresh.reload_if_unmodified(config, now_dt)
                    store = read_store(config, now_dt) if pending_refresh is None else pending_refresh.store
                    for name in list(remaining):
                        cfg, state = config.agents[name], store["agents"][name]
                        still_due = (
                            cfg["enabled"]
                            and not _fresh_global_block(state, cfg, now_dt, agent_name=name)
                            and _refresh_trigger(name, state, cfg, now_dt, is_host=(name == host))[0] is not None
                        )
                        if not still_due:
                            _unlock_and_remove(handles, locked_names, name)
                            remaining.remove(name)

            if not remaining or (not busy and all(name in locked_names for name in remaining)):
                break
            now_mono = time.monotonic()
            if should_notify and not notified and now_mono - start >= PROBE_WAIT_NOTICE_SECONDS:
                notified = True
                _emit_wait_notice(remaining[0])
            if now_mono > give_up:
                for name in reversed(locked_names):
                    with suppress(OSError):
                        unlock_file(handles[name])
                locked_names = []
                break
            time.sleep(0.05)

        held = {name: handles[name] for name in locked_names}
        yield _UsageProbeLocks(held, shared_failures)
    finally:
        for name in reversed(locked_names):
            with suppress(OSError):
                unlock_file(handles[name])
        for handle in handles.values():
            with suppress(OSError):
                handle.close()


def _read_shared_probe_cache(agent_name: str) -> dict:
    _, cache_path = _agent_usage_paths(None, agent_name)
    if cache_path is None or not os.path.isfile(cache_path):
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    agents_map = raw.get("agents")
    if not isinstance(agents_map, dict):
        return {}
    entry = agents_map.get(agent_name)
    if not isinstance(entry, dict):
        return {}
    if isinstance(entry.get("scope_availability"), dict):
        for key in (PLAN_REPORT, SEEN_UNTIL):  # an older release copies them from the store
            entry["scope_availability"].pop(key, None)
    try:
        for key, win in _patch_windows(entry):
            _validate_window(win, key)
        for part in _dated_parts(entry):
            _future_keys(part, _now_utc())
        if entry.get("cooldown_until") is not None:
            parse_timestamp(entry["cooldown_until"], "cooldown_until")
    except INVALID_TIME_ERRORS:
        return {}  # it is only a cache
    return entry


def _write_shared_probe_cache(agent_name: str, state: dict) -> None:
    _, cache_path = _agent_usage_paths(None, agent_name)
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict = {}
        if cache_path.is_file():
            try:
                existing = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
        if not isinstance(existing, dict):
            existing = {}
        agents_map = existing.get("agents")
        if not isinstance(agents_map, dict):
            agents_map = {}
        cached = deepcopy(state)
        cached.pop("seen_until", None)
        cached.pop("late_until", None)
        agents_map[agent_name] = cached
        existing["agents"] = agents_map
        atomic_write(cache_path, json.dumps(existing, indent=2, sort_keys=True) + "\n")
    except OSError:
        pass


def _clear_shared_probe_cache(agent_names) -> None:
    by_path: dict[Path, list[str]] = {}
    for name in agent_names:
        _, cache_path = _agent_usage_paths(None, name)
        if cache_path is not None and cache_path.is_file():
            by_path.setdefault(cache_path, []).append(name)
    for cache_path, names in by_path.items():
        try:
            existing = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        agents_map = existing.get("agents") if isinstance(existing, dict) else None
        if not isinstance(agents_map, dict) or not any(name in agents_map for name in names):
            continue
        for name in names:
            agents_map.pop(name, None)
        atomic_write(cache_path, json.dumps(existing, indent=2, sort_keys=True) + "\n")


def discover_live_usage_patch(agent_name: str, now_dt=None) -> dict:
    from .adapters import get_adapter

    try:
        fn = get_adapter(agent_name).discover_live_usage_patch
        return fn(now=now_dt) if "now" in inspect.signature(fn).parameters else fn()
    except Exception:
        return _read_shared_probe_cache(agent_name)


def _read_usage_file(path: Path, *, agent: str | None = None) -> dict:
    if not path.exists():
        return _empty_store() if agent is None else {"format": USAGE_STORE_FORMAT, "agents": {agent: _empty_agent_state()}}
    try:
        raw = parse_json(read_regular(path))
    except (OSError, ValueError) as exc:
        raise AgRouteError(f"usage store: invalid JSON at {path}: {exc}") from exc
    return _validate_store_payload(raw, agent=agent)


def _read_raw_store(config):
    check(config)
    common_path = config.state_root / "usage.json"
    store = _read_usage_file(common_path)
    for name in registered_agents():
        login_path, _ = _agent_usage_paths(config, name)
        if login_path is not None and login_path != common_path:
            store["agents"][name] = _read_usage_file(login_path, agent=name)["agents"][name]
    return store


def read_store(config, now_dt=None):
    now_dt = now_dt or _now_utc()
    history = []
    store, recovered = _read_reconciled_store(config, now_dt=now_dt, history=history)
    in_hook = os.environ.get("AGROUTE_IN_PRE_PLAN") == "1"
    if recovered and not in_hook and _is_writable_dir(config.identity_path.parent):
        try:
            with _usage_locked(config):
                # Re-read after locking so concurrent updates cannot be overwritten.
                return _read_store_locked(config, now_dt)
        except (OSError, StoreWriteError):
            # Passive reads still work when recovery cannot be made durable.
            pass
    if not in_hook:
        record_quota_history(config, history, now_dt)
    return store


def _read_store_locked(config, now_dt=None, *, agent=None):
    """Reconcile passive evidence and retain recovery identities under the usage lock."""
    now_dt = now_dt or _now_utc()
    history = []
    store, recovered = _read_reconciled_store(config, now_dt=now_dt, history=history, agent=agent)
    if recovered:
        write_store(config, store)
    if os.environ.get("AGROUTE_IN_PRE_PLAN") != "1":
        record_quota_history(config, history, now_dt)
    return store


def _dated_parts(state):
    """Every part of a state or patch that carries the time of an observation."""
    yield from (part for part in (state, state.get("probe"), state.get("auth")) if isinstance(part, dict))
    yield from (win for _, win in _patch_windows(state))


OBSERVATION_TIMES = (
    "observed_at", "measured_at", "updated_at", "plan_reported_at", "attempted_at", "succeeded_at", "failed_at",
)


def _future_keys(part, now_dt):
    return [key for key in OBSERVATION_TIMES if part.get(key) and parse_timestamp(part[key]) > now_dt]


def _age_future_data(state, now_dt):
    """After a clock change, stored data from the future counts as the oldest: it loses against every report."""
    for part in _dated_parts(state):
        part.update(dict.fromkeys(_future_keys(part, now_dt), EPOCH_TIMESTAMP))


def _order_time(state, value):
    """The time that stored evidence has against passive evidence; aged data holds until a probe runs."""
    return state.get("probe", {}).get("attempted_at") or LATEST_TIMESTAMP if value == EPOCH_TIMESTAMP else value


def _at_limit(win, cfg, now_dt):
    if win.get("reset_at") and now_dt >= parse_timestamp(win["reset_at"]):
        return False
    limit = min(cfg[key] for key in ("max_session_used_pct", "max_weekly_used_pct", "max_tier_used_pct"))
    used = win.get("used_pct")
    return win.get("status") == "rejected" or bool(win.get("error")) or (
        used is not None and used >= limit - cfg["host_reserve_pct"]
    )


def _without_replaced(state, patch, cfg, now_dt):
    """Passive evidence that may replace `state`: no older window replaces an aged one, unless it is at its limit."""
    result = deepcopy(patch)
    for key, win in list(_patch_windows(result)):
        own, seen = _get_window(state, key).get("observed_at"), win.get("observed_at")
        if own != EPOCH_TIMESTAMP or not seen or _at_limit(win, cfg, now_dt):
            continue
        if parse_timestamp(seen) <= parse_timestamp(_order_time(state, own)):
            container, _, name = key.rpartition(".")
            del (result[container] if container else result)[name]
    return result


def _with_retired_events(part, known):
    """`part` with the events that a probe already ended, so that none of them counts again."""
    events = list(dict.fromkeys(known.get("superseded_events", []) + part.get("superseded_events", [])))[-256:]
    return {**part, "superseded_events": events} if events else part


def _keep_late_limits(name, state, patch, cfg, now_dt):
    """Take over limits that are dated later than now, as aged data. After a clock change they are the last known state.

    One successful probe settles them: `seen_until` then covers their time.
    """
    from .config import FREE_PLAN

    def counts(value, event=None, known=None):
        if event and event in (known or {}).get("superseded_events", []):
            return False
        if not value or (parse_timestamp(value) - now_dt).total_seconds() <= CLOCK_TOLERANCE_SECONDS:
            return False
        if state["seen_until"] and parse_timestamp(value) <= parse_timestamp(state["seen_until"]):
            return False
        state["late_until"] = _latest(state.get("late_until"), value)
        return True

    patch = deepcopy(patch)
    if name == "codex":
        _migrate_codex_limit(patch)
    for key, win in _patch_windows(patch):
        known = _get_window(state, key)
        if (_at_limit(win, cfg, now_dt) and counts(win.get("observed_at"), win.get("event_id"), known)
                and not _at_limit(known, cfg, now_dt)):
            win = _validate_window(_without_history_fields(win), f"late.{name}.{key}")
            win["observed_at"] = EPOCH_TIMESTAMP
            if win.get("used_pct") is not None:
                win["measured_at"] = EPOCH_TIMESTAMP
            _put_window(state, key, _with_retired_events(win, known))
    if patch.get("detected_plan") == FREE_PLAN and counts(patch.get("plan_reported_at")) and state["detected_plan"] != FREE_PLAN:
        state["detected_plan"], state["plan_reported_at"] = FREE_PLAN, EPOCH_TIMESTAMP
    auth, known = patch.get("auth") or {}, state.get("auth") or {}
    if counts(auth.get("observed_at"), auth.get("event_id"), known) and auth.get("status") and not known.get("status"):
        auth = {**_validate_auth(auth, f"late.{name}.auth"), "observed_at": EPOCH_TIMESTAMP}
        state["auth"] = _with_retired_events(auth, known)


def _date(value):
    return "unknown" if value in (None, EPOCH_TIMESTAMP) else value


def state_for_output(value):
    """A state for a user: the oldest possible time is an unknown one."""
    if isinstance(value, list):
        return [state_for_output(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: None if key in OBSERVATION_TIMES and item == EPOCH_TIMESTAMP else state_for_output(item)
        for key, item in value.items() if key not in ("seen_until", "late_until")
    }


def _without_future(patch, now_dt):
    """Passive evidence without the parts that are dated later than now. They count when their time has come."""
    result = deepcopy(patch)
    late = _future_keys(result, now_dt)
    if late or any(_future_keys(win, now_dt) for _, win in _patch_windows(patch)):
        result.pop(_HISTORY_COMPLETE, None)
        result.pop(COMPLETE_REPORT, None)
    if "plan_reported_at" in late:
        result.pop("detected_plan", None)
        result.pop("_history_plan", None)
    for key in late:
        del result[key]
    for key in ("probe", "auth", "session_5h", "weekly_7d", "availability"):
        if isinstance(result.get(key), dict) and _future_keys(result[key], now_dt):
            del result[key]
    for container in ("tiers", "scope_availability"):
        if container in result:
            result[container] = {k: win for k, win in result[container].items() if not _future_keys(win, now_dt)}
    return result


def _latest(*times):
    return max((value for value in times if value), key=parse_timestamp, default=None)


def _window_time(patch):
    return _latest(*(win.get("observed_at") for _, win in _patch_windows(patch)))


def _accepted_history_window(previous, incoming):
    """The evidence accepted by _merge_window, before it inherits any old counters."""
    old, seen = previous.get("observed_at"), incoming.get("observed_at")
    event = incoming.get("event_id")
    return (
        event not in previous.get("superseded_events", ())
        and (not old or not seen or parse_timestamp(seen) >= parse_timestamp(old))
    )


def _quota_history_windows(name, windows):
    for key, win in windows.items():
        minutes = win.get("window_minutes")
        if minutes is not None:
            try:
                minutes = number(minutes, "window_minutes", positive=True)
            except AgRouteError:
                minutes = None
        if key in ("session_5h", "weekly_7d"):
            pool, window = ("gemini" if name == "agy" else "shared"), key
        elif key.startswith("_history_tiers."):
            _, window, pool = key.split(".", 2)
        elif key.startswith("tiers."):
            pool = key.removeprefix("tiers.")
            pool, window = _bucket_identity(pool)
            if not window and any(windows.get(f"{key}-{suffix}") == win for suffix in ("5h", "weekly")):
                continue  # Adapters also expose a bare alias of a named window.
        else:
            continue
        if not window:
            # Resolve an unstated duration against the login's history inside the write transaction.
            window = None if minutes is None else ("session_5h" if minutes <= 360 else "weekly_7d")
        if win.get("_history_alias") or quota_history_label(pool) is None:
            continue
        if win.get("status") == "invalid" or (not _window_has_evidence(win) and minutes is None):
            continue
        yield pool, window, win, minutes


def _quota_history_report(config, name, state, patch, accepted, source, now_dt, *, plan_accepted=True):
    from .config import FREE_PLAN, normalize_plan_slug

    plan_at = patch.get("plan_reported_at")
    reported = quota_history_label(patch.get("_history_plan", patch.get("detected_plan")))
    names_plan = "_history_plan" in patch or patch.get("detected_plan") is not None
    state_plan_at = state.get("plan_reported_at")
    older_than_state_plan = (
        plan_at and state_plan_at and state_plan_at != EPOCH_TIMESTAMP
        and parse_timestamp(state_plan_at) <= now_dt
        and parse_timestamp(plan_at) < parse_timestamp(state_plan_at)
    )
    plan_unusable = not plan_accepted or older_than_state_plan or (
        plan_at and (plan_at == EPOCH_TIMESTAMP or parse_timestamp(plan_at) > now_dt)
    )
    if plan_unusable:
        reported = None
        names_plan = False
    configured = config.agents[name].get("plan")
    detected = state.get("detected_plan")
    if plan_unusable or state.get("plan_reported_at") and (
        state["plan_reported_at"] == EPOCH_TIMESTAMP or parse_timestamp(state["plan_reported_at"]) > now_dt
    ):
        detected = None
    used = quota_history_label(
        FREE_PLAN if detected == FREE_PLAN else normalize_plan_slug(name, detected if configured == "auto" else configured)
    )
    readings = {}
    for pool, window, win, minutes in _quota_history_windows(name, accepted):
        # A Claude allowance can carry forward the old counter for routing.
        # The new reading only reports availability and an optional reset.
        used_pct = None if "_history_status_reset_at" in win else win.get("_history_used_pct", win.get("used_pct"))
        reset_at = win.get("_history_status_reset_at", win.get("reset_at"))
        status = win.get("status")
        clock = (win.get("measured_at") if used_pct is not None else None) or win.get("observed_at")
        if not clock or clock == EPOCH_TIMESTAMP or _future_keys(win, now_dt):
            continue
        measured = parse_timestamp(clock)
        readings[pool, window] = QuotaReading(
            pool, window, measured, minutes, used_pct, reset_at,
            source="status_line" if source == "ingest" and win.get("_history_source") == "status_line" else None,
            rate_limited=(status == "rejected") if status in ("rejected", "allowed") else None,
            window_reported=quota_history_label(win.get("_history_window")),
        )
    report_clock = _latest(patch.get("updated_at"), plan_at, _window_time(patch))
    measured = parse_timestamp(report_clock) if report_clock else now_dt
    complete_clock = patch.get("_history_complete_at")
    complete_at = parse_timestamp(complete_clock) if complete_clock else measured
    reported_windows = dict(_patch_windows(patch, include_history=True))
    coverage = QuotaCoverage() if patch.get(COMPLETE_REPORT) else patch.get(_HISTORY_COMPLETE)
    complete = (
        coverage
        and complete_at <= now_dt
        and not any(
            _future_keys(win, now_dt) or win.get("status") == "invalid"
            for win in reported_windows.values()
        )
    )
    if names_plan and not plan_unusable and not any(_quota_history_windows(name, reported_windows)) and (
        parse_timestamp(EPOCH_TIMESTAMP) < measured <= now_dt
    ):
        readings[None, None] = QuotaReading(None, None, measured, present=None)
    availability = accepted.get("availability", {})
    if (name == "codex" or source == "set") and availability.get("status") in ("allowed", "rejected"):
        observed = availability.get("observed_at")
        if observed and observed != EPOCH_TIMESTAMP and not _future_keys(availability, now_dt):
            readings[None, None] = QuotaReading(
                None, None, parse_timestamp(observed), reset_at=availability.get("reset_at"), present=None,
                rate_limited=availability["status"] == "rejected",
            )
    elif source == "set" and ("rate_limited" in patch or "cooldown_until" in patch):
        readings[None, None] = QuotaReading(
            None, None, now_dt, reset_at=state["cooldown_until"], present=None, rate_limited=state["rate_limited"],
        )
    if readings or complete:
        # A live Codex rollout patch contains one event. Its explicit windows
        # remain present even if they were observed before the envelope time.
        if complete_clock and not patch.get("_history_transcript"):
            # A combined transcript can retain windows from before its last full
            # report. Only that report and later evidence describe its current set.
            reported_windows = {
                key: win for key, win in reported_windows.items()
                if win.get("observed_at") and parse_timestamp(win["observed_at"]) >= complete_at
            }
        reported_series = tuple((pool, window) for pool, window, _, _ in _quota_history_windows(name, reported_windows))
        if name == "codex" and "session_5h" in reported_windows and "session_5h" not in accepted:
            # A dated removal refused by the live session clock must not
            # retire a history row, even if a previous history write was lost.
            reported_series += (("shared", "session_5h"),)
        return QuotaReport(
            name, _agent_login_key(name), reported, used, source, min(complete_at if complete else measured, now_dt),
            tuple(readings.values()), coverage if complete else None,
            reported_series=reported_series,
        )


def _take_history_completeness(patch, event, observed):
    if marker := event.get(_HISTORY_COMPLETE):
        known = patch.get("_history_complete_at")
        if not (observed and known and parse_timestamp(observed) < parse_timestamp(known)):
            patch[_HISTORY_COMPLETE] = marker
            patch["_history_complete_at"] = observed


def _take_plan_report(state, plan, reported_at, *, passive=False, probed=False):
    """Take over the plan of a report, unless the state already has a newer one. `passive` also leaves an equal one."""
    from .config import FREE_PLAN, stored_plan

    if plan is None:
        return True
    # A state of an older release has no time for its plan. The plan is then as old as the last evidence.
    known = state.get("plan_reported_at")
    if known is None and (state["detected_plan"] is not None or plan == FREE_PLAN):
        known = state.get("probe", {}).get("succeeded_at") or state["updated_at"]
    if not probed and plan != FREE_PLAN:
        known = _order_time(state, known)
    if known is not None:
        if reported_at is None or parse_timestamp(reported_at) < parse_timestamp(known):
            return False
        if passive and parse_timestamp(reported_at) == parse_timestamp(known):
            return False
    state["detected_plan"], state["plan_reported_at"] = stored_plan(state["detected_plan"], plan), reported_at
    if plan == FREE_PLAN:  # it can come without a window
        state["updated_at"] = _latest(state["updated_at"], reported_at)
    return True


def _take_passive_plan(state, patch):
    """Take over the plan of a session or of another repository. A time without a plan means an unknown name."""
    from .config import FREE_PLAN, OTHER_PLAN

    plan, reported_at = patch.get("detected_plan"), patch.get("plan_reported_at")
    if reported_at is None and plan == FREE_PLAN:
        return False
    if plan is None and reported_at is not None:
        plan = OTHER_PLAN
    return _take_plan_report(state, plan, reported_at or _window_time(patch), passive=True)


def _read_reconciled_store(config, raw_store=None, *, now_dt=None, history, agent=None):
    """Reconcile passive evidence and stage accepted transcript readings."""
    now_dt = now_dt or _now_utc()
    store = _read_raw_store(config) if raw_store is None else deepcopy(raw_store)
    stored_claude = deepcopy(store["agents"]["claude"])
    for name in registered_agents() if agent is None else (agent,):
        ag, cfg = store["agents"][name], config.agents[name]
        if name == "claude":
            patch = _discover_claude_live_patch(now_dt)
            late = [patch.pop("_late", {}), _read_shared_probe_cache(name)]
            patch = _without_replaced(ag, patch, cfg, now_dt)
            cached = _without_future(late[1], now_dt)
            # A cache is fallback data, never a new successful probe.
            if ag["updated_at"] is None and not patch:
                if cached:
                    cached_auth = _validate_auth(cached.get("auth", {}), "cached.claude.auth")
                    local_auth = ag.get("auth") or {}
                    local_fail = ag.get("probe", {}).get("failed_at")
                    cached_success = (cached.get("probe") or {}).get("succeeded_at") or cached.get("updated_at")
                    local_block_time = _order_time(ag, local_auth.get("observed_at") or local_fail)
                    if not local_block_time or (
                        cached_success
                        and not cached_auth.get("status")
                        and parse_timestamp(cached_success) > parse_timestamp(local_block_time)
                    ):
                        for key, win in _patch_windows(cached):
                            _put_window(ag, key, _validate_window(win, f"cached.claude.{key}"))
                        for key in ("updated_at", "source", "rate_limited", "cooldown_until", "probe", "detected_plan", "plan_reported_at", "auth"):
                            if key in cached:
                                ag[key] = deepcopy(cached[key])
                        if "auth" in ag:
                            ag["auth"] = _validate_auth(ag["auth"], "cached.claude.auth")
                        if "availability" not in cached and "probe" not in cached:
                            _migrate_legacy_claude_state(ag)
                    elif cached_auth.get("status") and (
                        not local_block_time
                        or (
                            cached_auth.get("observed_at")
                            and parse_timestamp(cached_auth["observed_at"]) >= parse_timestamp(local_block_time)
                        )
                    ):
                        ag["auth"] = cached_auth
            accepted = {}
            for key, win in _patch_windows(patch, include_history=True):
                previous = _get_window(ag, key)
                if route := win.get("_history_route"):
                    # A probe can retire a transcript line. Only the line ID is
                    # shared with the route. History compares clocks per pool.
                    if win.get("event_id") in _get_window(ag, route).get("superseded_events", ()):
                        continue
                if _accepted_history_window(previous, win):
                    accepted[key] = win
                if not key.startswith("_history_tiers."):
                    _put_window(ag, key, _merge_window(previous, _without_history_fields(win)))
            _reconcile_claude_access(ag)
            if isinstance(patch.get("auth"), dict) and patch["auth"].get("status"):
                t_auth = _validate_auth(patch["auth"], "discovered.claude.auth")
                stored_auth = ag.get("auth") or {}
                superseded = set(stored_auth.get("superseded_events", []))
                probe_succeeded = ag.get("probe", {}).get("succeeded_at")
                valid_clocks = [t for t in (probe_succeeded, ag.get("updated_at")) if t]
                newest_valid = max(valid_clocks, key=parse_timestamp) if valid_clocks else None
                t_obs = t_auth.get("observed_at")
                already_superseded = (
                    (t_auth.get("event_id") is not None and t_auth["event_id"] in superseded)
                    or (newest_valid is not None and t_obs is not None and parse_timestamp(newest_valid) >= parse_timestamp(t_obs))
                    or (stored_auth.get("observed_at") is not None and t_obs is not None and parse_timestamp(t_obs) < parse_timestamp(stored_auth["observed_at"]))
                )
                if not already_superseded:
                    merged_auth = deepcopy(t_auth)
                    if superseded:
                        merged_auth["superseded_events"] = list(
                            dict.fromkeys(list(superseded) + merged_auth.get("superseded_events", []))
                        )[-256:]
                    ag["auth"] = merged_auth
            _take_passive_plan(ag, cached)
            if report := _quota_history_report(config, name, ag, patch, accepted, "transcript", now_dt):
                history.append(report)
            times = [win["observed_at"] for _, win in _patch_windows(ag) if win.get("observed_at")]
            if times:
                ag["updated_at"] = max(times + ([ag["updated_at"]] if ag["updated_at"] else []), key=parse_timestamp)
            if patch and list(_patch_windows(patch)):
                ag["source"] = "discovered" if ag["updated_at"] is None else ag["source"]
            for patch in late:
                _keep_late_limits(name, ag, patch, cfg, now_dt)
            _clear_superseded_scoped_refresh_warning(name, ag)
            continue
        # Passive evidence has its own window clocks and never represents a
        # local probe attempt. Reconcile both sources independently, allowing
        # passive windows to advance only strictly newer local windows.
        live = dict(discover_live_usage_patch(name, now_dt))
        cached = _read_shared_probe_cache(name)
        late = [live.pop("_late", {}), cached, live]
        for patch in (cached, live):
            patch = _without_future(patch, now_dt)
            if name == "codex":
                _migrate_codex_limit(patch)
            patch = _without_replaced(ag, patch, cfg, now_dt)
            accepted = {}
            for key, win in _patch_windows(patch):
                validated = _validate_window(_without_history_fields(win), f"discovered.{name}.{key}")
                previous = _get_window(ag, key)
                prev_obs = previous.get("observed_at")
                new_obs = validated.get("observed_at")
                if not new_obs and (_window_has_evidence(previous) or ag["updated_at"]):
                    continue
                if prev_obs and new_obs and parse_timestamp(new_obs) <= parse_timestamp(prev_obs):
                    continue
                if _accepted_history_window(previous, validated):
                    accepted[key] = win
                _put_window(ag, key, _merge_window(previous, validated))
                if ag["source"] is None:
                    ag["source"] = "discovered"
            if patch and ag["updated_at"] is None:
                if "rate_limited" in patch and not ag["rate_limited"]:
                    ag["rate_limited"] = bool(patch["rate_limited"])
                if "cooldown_until" in patch and ag["cooldown_until"] is None:
                    ag["cooldown_until"] = patch["cooldown_until"]
            plan_accepted = _take_passive_plan(ag, patch)
            if patch.get("_history_transcript"):
                if report := _quota_history_report(
                    config, name, ag, patch, accepted, "transcript", now_dt, plan_accepted=plan_accepted,
                ):
                    history.append(report)
        for patch in late:
            _keep_late_limits(name, ag, patch, cfg, now_dt)
        times = [win["observed_at"] for _, win in _patch_windows(ag) if win.get("observed_at")]
        if times:
            ag["updated_at"] = max(times + ([ag["updated_at"]] if ag["updated_at"] else []), key=parse_timestamp)
        _clear_superseded_scoped_refresh_warning(name, ag)
    recovered = any(
        win.get("superseded_events") != _get_window(stored_claude, key).get("superseded_events")
        for key, win in _patch_windows(store["agents"]["claude"])
    )
    return store, recovered


def _serialize_agent_state(state):
    stored = deepcopy(state)
    reported_at = stored.pop("plan_reported_at")
    if reported_at is not None:
        stored["scope_availability"][PLAN_REPORT] = {
            **_empty_window(), "observed_at": reported_at, "event_id": stored["detected_plan"] or "none",
        }
    seen_until = stored.pop("seen_until")
    if seen_until is not None:
        stored["scope_availability"][SEEN_UNTIL] = {**_empty_window(), "event_id": seen_until}
    return stored


def write_store(config, store):
    validated = _validate_store_payload(store)
    claim(config)
    common_path = config.state_root / "usage.json"
    default_names = []
    for name, state in validated["agents"].items():
        login_path, _ = _agent_usage_paths(config, name)
        if login_path == common_path:
            default_names.append(name)
        else:
            payload = {"format": USAGE_STORE_FORMAT, "agents": {name: _serialize_agent_state(state)}}
            atomic_write(login_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    if default_names:
        common_store = _read_usage_file(common_path) if len(default_names) < len(validated["agents"]) and common_path.exists() else _empty_store()
        for name in default_names:
            common_store["agents"][name] = validated["agents"][name]
        stored = {
            "format": USAGE_STORE_FORMAT,
            "agents": {name: _serialize_agent_state(state) for name, state in common_store["agents"].items()},
        }
        atomic_write(common_path, json.dumps(stored, indent=2, sort_keys=True) + "\n")
    return validated


def _patch_windows(patch, *, include_history=False):
    for key in ("session_5h", "weekly_7d", "availability"):
        if isinstance(patch.get(key), dict):
            yield key, patch[key]
    # Check each original pool against the prior evidence before updating
    # a routing alias that may be shared by several pools in this report.
    if include_history:
        for key, win in patch.get("_history_tiers", {}).items():
            yield "_history_tiers." + key, win
    for container in ("tiers", "scope_availability"):
        for key, win in patch.get(container, {}).items():
            yield container + "." + key, win


def _get_window(state, key):
    if "." in key:
        container, name = key.split(".", 1)
        return state.get(container, {}).get(name, _empty_window())
    return state.get(key, _empty_window())


def _put_window(state, key, win):
    if "." in key:
        container, name = key.split(".", 1)
        state.setdefault(container, {})[name] = win
    else:
        state[key] = win


def _merge_window(previous, incoming):
    """Only newer evidence for this exact quota can supersede its availability."""
    old_time, new_time = previous.get("observed_at"), incoming.get("observed_at")
    ignored = previous.get("superseded_events", [])
    if incoming.get("event_id") in ignored:
        return deepcopy(previous)
    if old_time and new_time and parse_timestamp(new_time) < parse_timestamp(old_time):
        result = deepcopy(previous)
        if incoming.get("event_id") and incoming["event_id"] != previous.get("event_id"):
            # Discovery may visit the newer allowance before the old refusal.
            # Remember that refusal even though its clock already loses here.
            result["superseded_events"] = list(dict.fromkeys(
                ignored + incoming.get("superseded_events", []) + [incoming["event_id"]]
            ))[-256:]
        return result
    result = deepcopy(previous)
    if "status" in incoming:
        result = deepcopy(incoming)
        if (incoming["status"] == "allowed" and incoming.get("used_pct") is None
                and previous.get("status") != "rejected" and previous.get("used_pct") is not None):
            # Ordinary accepted work does not refresh or erase a real counter.
            # Recovery from rejection, by contrast, leaves unknown usage null.
            result["used_pct"] = previous["used_pct"]
            measured_at = previous.get("measured_at") or previous.get("observed_at")
            if measured_at:
                result["measured_at"] = measured_at
            result["reset_at"] = incoming.get("reset_at") or previous.get("reset_at")
    else:
        for key in ("used_pct", "reset_at"):
            if incoming.get(key) is not None:
                result[key] = incoming[key]
        for key in ("observed_at", "measured_at"):
            if incoming.get(key) is not None:
                result[key] = incoming[key]
        if result.get("status") == "invalid" and (
            incoming.get("used_pct") is not None or incoming.get("reset_at") is not None
        ):
            result.pop("error", None)
            result["status"] = "reported"
        elif result.get("status") == "not_started" and (
            incoming.get("reset_at") is not None
            or (incoming.get("used_pct") is not None and float(incoming["used_pct"]) > 0.0)
        ):
            result["status"] = "reported"
        if any(incoming.get(key) is not None for key in ("used_pct", "reset_at", "window_minutes")):
            for key in _HISTORY_WINDOW_FIELDS:
                if key in incoming:
                    result[key] = incoming[key]
                else:
                    result.pop(key, None)
    superseded = list(dict.fromkeys(ignored + incoming.get("superseded_events", [])))
    if previous.get("event_id") and previous.get("event_id") != incoming.get("event_id"):
        superseded.append(previous["event_id"])
    if superseded:
        result["superseded_events"] = list(dict.fromkeys(superseded))[-256:]
    return result


def _reconcile_claude_access(state, probed=None):
    """Supersede account-wide subscription failures with newer quota or allowance evidence.

    `probed` holds the windows of a direct probe. Against an aged failure only they or later evidence count.
    """
    availability = state["availability"]
    probe = state["probe"]
    unscoped = availability.get("status") == "rejected" and not availability.get("error")
    subscription_unavailable = availability.get("status") in ("rejected", "invalid") and availability.get("error")
    failed_at = probe.get("failed_at")
    if not unscoped and not subscription_unavailable and not failed_at:
        return
    valid_at = _claude_access_evidence_time(state)
    if not valid_at and not unscoped:
        return
    refusal_at = availability.get("observed_at")
    probed_at = _claude_access_evidence_time(probed) if probed is not None else None
    if refusal_at == EPOCH_TIMESTAMP and probed_at is None:
        refusal_at = _order_time(state, refusal_at) if probed is None else valid_at
    shared = [_claude_access_evidence_time({key: probed.get(key)}) for key in ("session_5h", "weekly_7d")] if probed else []
    evidence_at = (min(shared, key=parse_timestamp) if shared and all(shared) else None) if unscoped else valid_at
    if (unscoped or subscription_unavailable) and evidence_at and (not refusal_at or parse_timestamp(evidence_at) > parse_timestamp(refusal_at)):
        # Retain the refusal's identity without creating a separate quota freshness obligation.
        recovered = _merge_window(availability, {**_empty_window(), "status": "allowed", "observed_at": evidence_at})
        recovered.pop("status")
        state["availability"] = recovered
    if failed_at and valid_at and parse_timestamp(valid_at) > parse_timestamp(failed_at):
        probe.pop("failed_at")
        probe.pop("error", None)


def _claude_access_evidence_time(patch):
    valid_times = []
    for _, win in _patch_windows(patch):
        status = win.get("status")
        if status == "allowed":
            observed = win.get("observed_at")
        elif status in (None, "reported") and win.get("used_pct") is not None:
            observed = win.get("measured_at") or win.get("observed_at")
        else:
            continue
        if observed and (not win.get("reset_at") or parse_timestamp(observed) < parse_timestamp(win["reset_at"])):
            valid_times.append(observed)
    return max(valid_times, key=parse_timestamp) if valid_times else None


def _window_rejection_reason(agent, group, s5, w7):
    for label, win in (("session", s5), ("weekly", w7)):
        if win.get("status") == "rejected":
            scope = "" if group == "shared" else f" {group}"
            until = f" until {win['reset_at']}" if win["reset_at"] else ""
            return f"{agent}{scope} {label} limit rejected{until}"
    return None


def _rejection_reason(agent, state):
    availability = state.get("availability", {})
    if availability.get("status") in ("rejected", "invalid") and availability.get("error"):
        return availability["error"]
    reason = _window_rejection_reason(agent, "shared", state["session_5h"], state["weekly_7d"])
    if reason:
        return reason
    if availability.get("status") == "rejected":
        until = f" until {availability['reset_at']}" if availability.get("reset_at") else ""
        return f"{agent} access rejected{until}"
    if agent == "claude":
        return _probe_failure_reason(state)
    return None


def _scoped_access_rejection(agent, state, candidate):
    if agent != "claude":
        return None
    model = str(candidate["model"]).lower()
    tokens = [token for token in re.split(r"[-_./:]+", model)
              if len(token) >= 3 and token not in ("claude", "code")]
    keys_to_check = [model, str(candidate.get("tier", "")).lower(), *tokens]
    for scope, win in state.get("scope_availability", {}).items():
        if win.get("status") == "rejected" and any(
            key and (scope == key or scope.startswith(key + "-")) for key in keys_to_check
        ):
            until = f" until {win['reset_at']}" if win["reset_at"] else ""
            return f"{agent} {scope} access rejected{until}"
    return None


def _auth_failure_reason(agent, state):
    auth = state.get("auth")
    if isinstance(auth, dict) and auth.get("status") in ("expired", "logged_out"):
        return auth.get("error") or (
            f"{agent} login expired; run '{agent} auth login' to sign in again"
            if auth.get("status") == "expired"
            else f"{agent} is not logged in; run '{agent} auth login' to authenticate"
        )
    return None


def _access_failure_reason(agent, state):
    """Why the account cannot be used at all: no login, or a plan without a subscription."""
    from .config import FREE_PLAN

    reason = _auth_failure_reason(agent, state)
    if reason is None and state.get("detected_plan") == FREE_PLAN:
        reason = f"free plan, no subscription: {agent} reports the plan '{FREE_PLAN}'"
    return reason


def _format_age_words(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs} second{'s' if secs != 1 else ''} ago"
    if secs < 3600:
        mins = secs // 60
        return f"{mins} minute{'s' if mins != 1 else ''} ago"
    if secs < 86400:
        hours = secs // 3600
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = secs // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


def format_refresh_failure_reason(agent: str, state: dict, now_dt: datetime, refresh_detail: str) -> str:
    """Prefix a failed refresh detail with any stored subscription refusal and its age in plain words."""
    avail = state.get("availability") if isinstance(state, dict) else None
    if isinstance(avail, dict) and avail.get("status") == "rejected":
        reset_at = avail.get("reset_at")
        if reset_at and now_dt >= parse_timestamp(reset_at):
            return refresh_detail
        observed = avail.get("observed_at") or state.get("updated_at")
        age = _format_age_words((now_dt - parse_timestamp(observed)).total_seconds()) if observed else "previously"
        text = avail.get("error") or (f"{agent} access rejected until {reset_at}" if reset_at else f"{agent} access rejected")
        return f"{agent} subscription refused {age}: {text}; {refresh_detail}"
    return refresh_detail


def format_stored_refusal_status_reason(agent: str, state: dict, now_dt: datetime) -> str | None:
    """Return the combined refusal and failed-refresh reason for usage_status when a probe failed."""
    probe_reason = _probe_failure_reason(state)
    if not probe_reason:
        return None
    detail = f"{agent} quota refresh infrastructure incident ({probe_reason}); retry with agr usage probe --agent {agent}"
    return format_refresh_failure_reason(agent, state, now_dt, detail)


def usage_warnings(agent, state, cfg, now_dt):
    if agent == "openhands":
        return []
    probe = state.get("probe", {})
    success = probe.get("succeeded_at")
    data_time = state.get("updated_at")
    references = [value for value in (success, data_time) if value]
    reference = min(references, key=parse_timestamp) if references else None
    stale = reference is None or (now_dt - parse_timestamp(reference)).total_seconds() > cfg["usage_stale_after_seconds"]
    failed = probe.get("failed_at") and (not success or parse_timestamp(probe["failed_at"]) >= parse_timestamp(success))
    warnings = list(probe.get("warnings", []))
    auth_reason = _auth_failure_reason(agent, state)
    if auth_reason and not (failed and auth_reason in str(probe.get("error", ""))):
        warnings.append(auth_reason)
    if stale or failed:
        message = f"{agent} usage snapshot stale since {_date(reference)}" if stale else f"{agent} usage snapshot uncertain"
        if failed:
            message += f"; last probe failed at {probe['failed_at']}: {probe.get('error', 'unknown error')}"
        warnings.append(message)
    return warnings


def visible_agent_state(agent, state, cfg, now_dt):
    result = effective_agent_state(state, now_dt)
    probe = result.get("probe", {})
    success, failure = probe.get("succeeded_at"), probe.get("failed_at")
    if failure and (not success or parse_timestamp(failure) >= parse_timestamp(success)):
        for _, win in _patch_windows(result):
            measured_at = win.get("measured_at") or win.get("observed_at") or result.get("updated_at")
            if measured_at is None or (now_dt - parse_timestamp(measured_at)).total_seconds() > cfg["usage_stale_after_seconds"]:
                if win.get("observed_at") != EPOCH_TIMESTAMP or not _at_limit(win, cfg, now_dt):
                    win["used_pct"] = None
    return result


def _window_has_evidence(win):
    # A reported empty window dates its removal for merging, but supplies
    # neither a counter nor an availability decision to refresh.
    return (
        win.get("used_pct") is not None
        or win.get("status") not in (None, "reported")
        or win.get("reset_at") is not None
    )


def _current_probe_evidence(patch, cfg, now_dt):
    """Operation success alone cannot refresh a cached or empty report."""
    from .config import FREE_PLAN

    reference = patch.get("updated_at") or format_timestamp(now_dt)
    if patch.get("detected_plan") == FREE_PLAN:
        reported_at = patch.get("plan_reported_at") or format_timestamp(now_dt)
        if 0 <= (now_dt - parse_timestamp(reported_at)).total_seconds() <= cfg["usage_stale_after_seconds"]:
            return True
    for _, win in _patch_windows(patch):
        if not _window_has_evidence(win) or win.get("status") == "invalid":
            continue
        if win.get("reset_at") and now_dt >= parse_timestamp(win["reset_at"]):
            continue
        observed = win.get("measured_at") if win.get("used_pct") is not None else None
        observed = observed or win.get("observed_at") or reference
        if 0 <= (now_dt - parse_timestamp(observed)).total_seconds() <= cfg["usage_stale_after_seconds"]:
            return True
    if "rate_limited" in patch or patch.get("cooldown_until"):
        return 0 <= (now_dt - parse_timestamp(reference)).total_seconds() <= cfg["usage_stale_after_seconds"]
    return False


def effective_stale_after_seconds(key, win, cfg, *, is_host=False):
    """Scale freshness down to the low-headroom floor as a usable window nears its cutoff."""
    base = float(cfg["usage_stale_after_seconds"])
    threshold = float(cfg.get("usage_low_headroom_pct", 20.0))
    floor = min(base, float(cfg.get("usage_low_headroom_stale_after_seconds", 60.0)))
    used = win.get("used_pct") if isinstance(win, dict) else None
    if threshold <= 0.0 or used is None:
        return base
    reserve = float(cfg.get("host_reserve_pct", 0.0)) if is_host else 0.0
    if key == "session_5h":
        limit = max(0.0, float(cfg["max_session_used_pct"]) - reserve)
    elif key == "weekly_7d":
        limit = max(0.0, float(cfg["max_weekly_used_pct"]) - reserve)
    elif key.startswith("tiers."):
        win_limit = float(cfg["max_session_used_pct"] if key.endswith("-5h") else cfg["max_weekly_used_pct"])
        limit = min(float(cfg["max_tier_used_pct"]), max(0.0, win_limit - reserve))
    else:
        limit = 100.0
    headroom = limit - float(used)
    if 0.0 < headroom < threshold:
        return floor
    return base


def _window_freshness_issue(key, win, state, cfg, now_dt, *, is_host=False, include_invalid=True):
    """Return a freshness or parse issue for one scope, or None if current and valid."""
    if not _window_has_evidence(win):
        return None
    if win.get("status") == "invalid":
        if include_invalid:
            return win.get("error") or f"{key} failed to parse"
        observed = win.get("observed_at") or state.get("updated_at")
        if observed is None or not 0 <= (now_dt - parse_timestamp(observed)).total_seconds() <= cfg["usage_stale_after_seconds"]:
            return f"{key} evidence stale since {_date(observed)}"
        return None
    if win.get("reset_at") and now_dt >= parse_timestamp(win["reset_at"]):
        return f"{key} evidence expired at {win['reset_at']}"
    if (
        (key.startswith("tiers.") or key.startswith("scope_availability."))
        and win.get("status") == "rejected"
        and win.get("reset_at") is not None
        and now_dt < parse_timestamp(win["reset_at"])
    ):
        # An explicit, unexpired tier/scoped refusal remains authoritative until reset or probe recovery.
        return None
    observed = _window_observed_at(win, state)
    max_age = effective_stale_after_seconds(key, win, cfg, is_host=is_host)
    if observed is None or not 0 <= (now_dt - parse_timestamp(observed)).total_seconds() <= max_age:
        return f"{key} evidence stale since {_date(observed)}"
    return None


def _window_observed_at(win, state):
    """The time that dates a window's evidence: the measurement for a percentage, else its observation."""
    observed = win.get("measured_at") if win.get("used_pct") is not None else None
    return observed or win.get("observed_at") or state.get("updated_at")


def _is_scoped_window(key):
    """Per-model or per-scope windows are optional evidence; the shared pool and availability are not."""
    return key.startswith(("tiers.", "scope_availability."))


def _refresh_attempted_while_stale(key, win, state, cfg, now_dt, *, is_host=False):
    """True when a refresh attempted within one freshness interval began after this window had gone stale.

    That attempt either failed or succeeded without reporting the window, so repeating it on every
    routing call would only repeat the omission. A report that does cover the window advances its own
    clock and never matches here.
    """
    attempted = (state.get("probe") or {}).get("attempted_at")
    if not attempted:
        return False
    interval = float(cfg["usage_stale_after_seconds"])
    attempted_dt = parse_timestamp(attempted)
    if not 0 <= (now_dt - attempted_dt).total_seconds() <= interval:
        return False
    observed = _window_observed_at(win, state)
    if observed is not None and parse_timestamp(observed) > attempted_dt:
        return False
    # Judge the window at the attempt by the routing rule itself, which scales staleness down near a cutoff
    # (`effective_stale_after_seconds`) and keeps an unexpired refusal current.
    return _window_freshness_issue(
        key, win, state, cfg, attempted_dt, is_host=is_host, include_invalid=False
    ) is not None


def _scoped_refresh_warning_prefix(name):
    return f"{name} quota refresh for stale scoped windows failed"


def _clear_superseded_scoped_refresh_warning(name, state):
    """Drop a contained-failure warning once quota evidence newer than that attempt has arrived.

    The attempt time stays: it bounds repeats for a scoped window the newer evidence still omits.
    """
    probe = state.get("probe") or {}
    attempted, updated = probe.get("attempted_at"), state.get("updated_at")
    if attempted and updated and parse_timestamp(updated) > parse_timestamp(attempted):
        prefix = _scoped_refresh_warning_prefix(name)
        if any(warning.startswith(prefix) for warning in probe.get("warnings", [])):
            probe["warnings"] = [warning for warning in probe["warnings"] if not warning.startswith(prefix)]


def _probe_failure_reason(state):
    probe = state.get("probe", {})
    failed, succeeded = probe.get("failed_at"), probe.get("succeeded_at")
    if failed and (not succeeded or parse_timestamp(failed) >= parse_timestamp(succeeded)):
        return f"last probe failed at {failed}: {probe.get('error', 'unknown error')}"
    return None


def _agent_wide_freshness_reason(agent_name, state, cfg, now_dt, *, is_host=False):
    """Return an agent-wide failure reason (auth, probe failure, global block, or zero valid evidence)."""
    failure = _auth_failure_reason(agent_name, state) or _probe_failure_reason(state)
    if failure:
        return failure
    if _access_failure_reason(agent_name, state) and not _fresh_free_plan(state, cfg, now_dt):
        return f"report of the free plan stale since {_date(state.get('plan_reported_at'))}"
    avail = state.get("availability", {})
    avail_issue = _window_freshness_issue("availability", avail, state, cfg, now_dt, is_host=is_host)
    if avail_issue:
        return avail_issue
    found_valid = any(
        _window_has_evidence(win) and win.get("status") != "invalid"
        for _, win in _patch_windows(state)
    )
    if state.get("rate_limited") or state.get("cooldown_until") or not found_valid:
        observed = state.get("updated_at")
        if state.get("cooldown_until") and now_dt >= parse_timestamp(state["cooldown_until"]):
            return "rate-limit evidence expired"
        if observed is None or not 0 <= (now_dt - parse_timestamp(observed)).total_seconds() <= cfg["usage_stale_after_seconds"]:
            return f"quota evidence stale since {_date(observed)}"
        if not found_valid:
            for key, win in _patch_windows(state):
                if win.get("status") == "invalid":
                    return win.get("error") or f"{key} failed to parse"
    return None


def _freshness_reason(state, cfg, now_dt, *, is_host=False, include_invalid=False, scopes="all"):
    """Check each known scope for refresh triggers; a recent sibling never renews its clock.

    `scopes` selects the evidence: `"all"` checks agent-wide state and every window, `"shared"` skips the
    optional scoped windows, and `"scoped"` checks only those, ignoring a window that a refresh attempted
    after it went stale has already failed to refresh.
    """
    if scopes != "scoped":
        wide = _agent_wide_freshness_reason("agent", state, cfg, now_dt, is_host=is_host)
        if wide is not None:
            return wide
    for key, win in _patch_windows(state):
        if scopes != "all" and _is_scoped_window(key) != (scopes == "scoped"):
            continue
        issue = _window_freshness_issue(
            key, win, state, cfg, now_dt, is_host=is_host, include_invalid=include_invalid
        )
        if issue is None or (
            scopes == "scoped" and _refresh_attempted_while_stale(key, win, state, cfg, now_dt, is_host=is_host)
        ):
            continue
        return issue
    return None


def _refresh_trigger(agent_name, state, cfg, now_dt, *, is_host=False):
    """Return `(reason, scoped_only)` for an automatic refresh, or `(None, False)` when none is due.

    Agent-wide state and the shared windows are mandatory evidence. A stale scoped window requires a refresh
    too, but only once per freshness interval, and `scoped_only` is true while another bucket stays fresh: the
    scoped window then excludes only the candidates that consume it.
    """
    if agent_name == "openhands":
        return None, False
    if not _auth_failure_reason(agent_name, state) and _fresh_free_plan(state, cfg, now_dt):
        return None, False
    reason = _freshness_reason(state, cfg, now_dt, is_host=is_host, scopes="shared")
    if reason is not None:
        return reason, False
    reason = _freshness_reason(state, cfg, now_dt, is_host=is_host, scopes="scoped")
    if reason is None:
        return None, False
    return reason, _has_any_fresh_bucket(agent_name, state, cfg, now_dt, is_host=is_host)


def candidate_freshness_reason(agent_name, raw_state, cfg, candidate, now_dt, *, is_host=False):
    """Return a per-bucket freshness or parse exclusion reason for `candidate`, or None if fresh."""
    from .adapters import get_adapter

    if agent_name == "openhands":
        return None
    model_id = str(candidate["model"])
    adapter = get_adapter(agent_name)
    quota_pools = adapter.resolve_quota_pools(model_id, candidate, raw_state)
    primary_group = quota_pools[0][0]

    for grp, p_s5, p_w7 in quota_pools:
        s5_key = "session_5h" if grp == "shared" else f"tiers.{grp}-5h"
        w7_key = "weekly_7d" if grp == "shared" else f"tiers.{grp}-weekly"
        s5_label = "session_5h" if grp == "shared" else f"{grp}-5h"
        w7_label = "weekly_7d" if grp == "shared" else f"{grp}-weekly"
        for win_key, win_label, win in ((s5_key, s5_label, p_s5), (w7_key, w7_label, p_w7)):
            issue = _window_freshness_issue(win_key, win, raw_state, cfg, now_dt, is_host=is_host)
            if issue is not None:
                return f"quota_group '{grp}' ({win_label}): {issue}"

    keys_to_check = [model_id]
    if "tier" in candidate and candidate["tier"] not in keys_to_check:
        keys_to_check.append(candidate["tier"])
    for tok in re.split(r"[-_./:]+", model_id.lower()):
        if (
            len(tok) >= 3
            and tok not in ("gemini", "claude", "gpt", "low", "medium", "high", "xhigh", "max", "standard")
            and tok not in keys_to_check
        ):
            keys_to_check.append(tok)
    tiers = raw_state.get("tiers") or {}
    for key in keys_to_check:
        for tier_key in (key, f"{key}-5h", f"{key}-weekly"):
            tier_win = tiers.get(tier_key)
            if tier_win is None:
                continue
            issue = _window_freshness_issue(
                f"tiers.{tier_key}", tier_win, raw_state, cfg, now_dt, is_host=is_host
            )
            if issue is not None:
                return f"quota_group '{primary_group}' ({tier_key}): {issue}"

    if agent_name == "claude":
        lower_model = model_id.lower()
        tokens = [
            token for token in re.split(r"[-_./:]+", lower_model)
            if len(token) >= 3 and token not in ("claude", "code")
        ]
        scope_keys = [lower_model, str(candidate.get("tier", "")).lower(), *tokens]
        for scope, win in (raw_state.get("scope_availability") or {}).items():
            if any(k and (scope == k or scope.startswith(k + "-")) for k in scope_keys):
                issue = _window_freshness_issue(
                    f"scope_availability.{scope}", win, raw_state, cfg, now_dt, is_host=is_host
                )
                if issue is not None:
                    return f"quota_group '{primary_group}' ({scope}): {issue}"

    return None


def _has_any_fresh_bucket(agent_name, state, cfg, now_dt, *, is_host=False):
    """True when at least one quota group on `agent_name` has valid, fresh evidence across its windows.

    The shared pool counts even when every configured candidate also needs a stale scoped window: those
    candidates are excluded one by one, and the agent itself has current evidence.
    """
    has_any_win = any(_window_has_evidence(win) for _, win in _patch_windows(state))
    if not has_any_win:
        observed = state.get("updated_at")
        return bool(
            observed is not None
            and 0 <= (now_dt - parse_timestamp(observed)).total_seconds() <= cfg["usage_stale_after_seconds"]
        )

    shared = [(key, state[key]) for key in ("session_5h", "weekly_7d") if _window_has_evidence(state[key])]
    if shared and all(
        _window_freshness_issue(key, win, state, cfg, now_dt, is_host=is_host) is None for key, win in shared
    ):
        return True

    from .adapters import get_adapter
    from .discovery import discover_agent_candidates

    surface = "native" if is_host else "cli"
    configured = cfg["native_candidates"] if is_host else cfg["cli_candidates"]
    try:
        cands = list(configured) if configured else list(discover_agent_candidates(agent_name, surface))
    except Exception:
        cands = []

    if agent_name == "agy":
        tiers = state.get("tiers") or {}
        if "gemini-5h" in tiers or "gemini-weekly" in tiers:
            cands.append({"model": "gemini-4-carbon-high", "effort": "high"})
        if "3p-5h" in tiers or "3p-weekly" in tiers:
            cands.append({"model": "claude-opus-5-5-medium", "effort": "medium"})
    elif not cands:
        cands.append({"model": "default", "effort": "medium"})

    adapter = get_adapter(agent_name)
    for cand in cands:
        if candidate_freshness_reason(agent_name, state, cfg, cand, now_dt, is_host=is_host) is not None:
            continue
        pools = adapter.resolve_quota_pools(str(cand["model"]), cand, state)
        if any(
            (_window_has_evidence(p_s5) and p_s5.get("status") != "invalid")
            or (_window_has_evidence(p_w7) and p_w7.get("status") != "invalid")
            for _, p_s5, p_w7 in pools
        ):
            return True
    return False


def _fresh_free_plan(state, cfg, now_dt):
    """Whether a free plan was reported recently. Then no window is needed, and no other probe is due."""
    from .config import FREE_PLAN

    reported_at = state.get("plan_reported_at")
    if state.get("detected_plan") != FREE_PLAN or reported_at is None or state.get("late_until"):
        return False
    # A probe that names no plan does not renew the report, but it is not repeated at once either.
    checked = _latest(reported_at, state.get("probe", {}).get("succeeded_at"))
    return 0 <= (now_dt - parse_timestamp(checked)).total_seconds() <= cfg["usage_stale_after_seconds"]


def _fresh_global_block(state, cfg, now_dt, *, agent_name=None):
    """Current whole-provider denial needs no claim about remaining scopes."""
    if _auth_failure_reason(agent_name or "agent", state):
        return False
    if _access_failure_reason(agent_name or "agent", state):
        return _fresh_free_plan(state, cfg, now_dt)
    tiers = state.get("tiers") or {}
    agy_multi_bucket = agent_name == "agy" and (
        ("3p-5h" in tiers or "3p-weekly" in tiers)
        and ("gemini-5h" in tiers or "gemini-weekly" in tiers)
    )
    for key in ("session_5h", "weekly_7d", "availability"):
        win = state.get(key, {})
        if win.get("reset_at") and now_dt >= parse_timestamp(win["reset_at"]):
            continue
        observed = win.get("observed_at") or state.get("updated_at")
        if win.get("status") == "rejected" and observed and 0 <= (now_dt - parse_timestamp(observed)).total_seconds() <= cfg["usage_stale_after_seconds"]:
            if key != "availability" and agy_multi_bucket:
                continue
            return True
        if key != "availability" and agy_multi_bucket:
            continue
        measured = win.get("measured_at") or win.get("observed_at") or state.get("updated_at")
        if win.get("used_pct") is not None and measured and 0 <= (now_dt - parse_timestamp(measured)).total_seconds() <= cfg["usage_stale_after_seconds"]:
            threshold = cfg.get("max_session_used_pct" if key == "session_5h" else "max_weekly_used_pct")
            if win["used_pct"] >= threshold:
                return True
    return False


def routing_freshness_reason(state, cfg, now_dt, *, agent_name="agent", is_host=False):
    """Return an agent-wide routing freshness failure, or None when at least one bucket is fresh."""
    if agent_name == "openhands":
        return None
    if _fresh_global_block(state, cfg, now_dt, agent_name=agent_name):
        return None
    wide = _agent_wide_freshness_reason(agent_name, state, cfg, now_dt, is_host=is_host)
    if wide is not None:
        return wide
    if agent_name in registered_agents() and _has_any_fresh_bucket(agent_name, state, cfg, now_dt, is_host=is_host):
        return None
    return _freshness_reason(state, cfg, now_dt, is_host=is_host, include_invalid=True)


class PendingUsageRefresh:
    """Keep automatic probe effects local until a configured plan hook admits the route."""

    def __init__(self, config, now_dt=None):
        self.baseline = _read_raw_store(config)
        self.history = []
        self.store, self.dirty = _read_reconciled_store(config, self.baseline, now_dt=now_dt, history=self.history)
        self.reservations = read_reservations(config)
        self.probes = []
        self.cache_agents = set()
        self.targets = []
        self.has_updates = False

    def reload_if_unmodified(self, config, now_dt=None):
        """Adopt what another process wrote while waiting, as long as we hold no updates of our own."""
        if self.has_updates:
            return
        self.baseline = _read_raw_store(config)
        self.history.clear()
        self.store, self.dirty = _read_reconciled_store(config, self.baseline, now_dt=now_dt, history=self.history)
        self.reservations = read_reservations(config)

    def commit_locked(self, config, now_dt):
        from .calibration import record_usage_calibration_snapshot

        # A probe cannot release reservations created after it sampled the provider,
        # or overwrite usage concurrently ingested while the hook was running.
        if _read_raw_store(config) != self.baseline or (self.probes and read_reservations(config) != self.reservations):
            raise AgRouteError("plan: quota state changed during pre_plan admission; retry planning")
        if self.dirty:
            write_store(config, self.store)
            for name, patch in self.probes:
                _release_reservations_for_patch(config, name, patch)
            for name in self.cache_agents:
                _write_shared_probe_cache(name, self.store["agents"][name])
        record_quota_history(config, self.history, now_dt)
        for name in self.targets:
            record_usage_calibration_snapshot(config, name, self.store["agents"][name], now_dt)


@contextmanager
def _usage_update(config, now_dt, pending_refresh, agent, *, probed=False):
    """Reconcile only the target agent for a direct update. A direct probe wins over stored data."""
    with nullcontext() if pending_refresh is not None else _usage_locked(config):
        store = _read_store_locked(config, now_dt, agent=agent) if pending_refresh is None else pending_refresh.store
        if probed:
            _age_future_data(store["agents"][agent], now_dt)
        yield store


def _run_ensure_fresh_usage(config, names, *, host, now, pending_refresh, attempts, failures):
    def current_store():
        return read_store(config, _now_utc(now)) if pending_refresh is None else pending_refresh.store

    store = current_store()
    scoped_only = set()
    while True:
        now_dt = _now_utc(now)
        pending = []
        for name in names:
            cfg, state = config.agents[name], store["agents"][name]
            is_host = name == host
            if not cfg["enabled"] or _fresh_global_block(state, cfg, now_dt, agent_name=name):
                failures.pop(name, None)
                continue
            if attempts[name] == 0:
                reason, only_scoped = _refresh_trigger(name, state, cfg, now_dt, is_host=is_host)
                needs_probe = reason is not None
                if only_scoped:
                    scoped_only.add(name)
            else:
                needs_probe = routing_freshness_reason(state, cfg, now_dt, agent_name=name, is_host=is_host) is not None
            if not needs_probe:
                failures.pop(name, None)
            else:
                pending.append(name)
        if not any(attempts[name] < REFRESH_ATTEMPTS for name in pending):
            for name in pending:
                if name not in failures:
                    reason = routing_freshness_reason(
                        store["agents"][name], config.agents[name], now_dt, agent_name=name, is_host=(name == host)
                    )
                    if reason is None:
                        continue
                    exc = AgRouteError(f"usage probe: refresh budget exhausted with {reason}")
                    _record_probe_failure(config, name, exc, now, pending_refresh=pending_refresh)
                    failures[name] = format_refresh_failure_reason(
                        name,
                        store["agents"][name],
                        now_dt,
                        f"{name} quota refresh infrastructure incident after {REFRESH_ATTEMPTS} attempts: "
                        f"{exc}; retry with agr usage probe --agent {name}",
                    )
            break
        for name in pending:
            if attempts[name] >= REFRESH_ATTEMPTS:
                continue
            attempts[name] += 1
            cfg = config.agents[name]
            # Only the first attempt can be an optional-scope refresh; a later one is owed to a mandatory window.
            contained = name in scoped_only and attempts[name] == 1
            probed = False
            try:
                probe_usage(config, name, now=now, pending_refresh=pending_refresh, contained=contained, host=host)
                probed = True
                store = current_store()
                now_dt = _now_utc(now)
                state = store["agents"][name]
                reason = routing_freshness_reason(state, cfg, now_dt, agent_name=name, is_host=(name == host))
                if reason is not None:
                    raise AgRouteError(f"usage probe: {reason} after partial report")
            except ConfigApprovalError:
                raise
            except AgRouteAuthError as exc:
                _record_probe_failure(config, name, exc, now, pending_refresh=pending_refresh)
                attempts[name] = REFRESH_ATTEMPTS
                failures[name] = f"{name} authentication unavailable: {exc.auth_reason}"
            except AgRouteProbeTimeoutError as exc:
                attempt_count = attempts[name]
                attempts[name] = REFRESH_ATTEMPTS
                if contained and not probed:
                    reason = routing_freshness_reason(
                        current_store()["agents"][name], cfg, _now_utc(now), agent_name=name, is_host=(name == host)
                    )
                    if reason is None:
                        failures.pop(name, None)
                        continue
                _record_probe_failure(config, name, exc, now, pending_refresh=pending_refresh)
                label = "attempt" if attempt_count == 1 else "attempts"
                failures[name] = format_refresh_failure_reason(
                    name,
                    current_store()["agents"][name],
                    _now_utc(now),
                    f"{name} quota refresh infrastructure incident after {attempt_count} {label}: "
                    f"{exc}; retry with agr usage probe --agent {name}",
                )
            except AgRouteError as exc:
                if contained and not probed:
                    # `probe_usage` recorded a scoped failure; the shared windows stay fresh and usable.
                    failures.pop(name, None)
                    continue
                _record_probe_failure(config, name, exc, now, pending_refresh=pending_refresh)
                failures[name] = format_refresh_failure_reason(
                    name,
                    current_store()["agents"][name],
                    _now_utc(now),
                    f"{name} quota refresh infrastructure incident after {REFRESH_ATTEMPTS} attempts: "
                    f"{exc}; retry with agr usage probe --agent {name}",
                )
            else:
                failures.pop(name, None)
        # Another provider's probe may cross this provider's reset or age
        # boundary. Recheck everyone without renewing any attempt budget.
        store = current_store()
    final_store = current_store()
    if pending_refresh is not None:
        pending_refresh.targets = names
    elif (config.state_root / "store.json").exists():
        from .calibration import record_usage_calibration_snapshot

        now_cal = _now_utc(now)
        with _usage_locked(config):
            for name in names:
                record_usage_calibration_snapshot(config, name, final_store["agents"][name], now_cal)
    return final_store, failures


def ensure_fresh_usage(config, targets, *, host=None, now=None, pending_refresh=None):
    """Refresh routing inputs with one retry, isolating per-bucket and infrastructure failures."""
    names = list(dict.fromkeys(targets))
    now_dt = _now_utc(now)
    store = read_store(config, now_dt) if pending_refresh is None else pending_refresh.store
    due = sorted(
        name for name in names
        if config.agents[name]["enabled"]
        and not _fresh_global_block(store["agents"][name], config.agents[name], now_dt, agent_name=name)
        and _refresh_trigger(name, store["agents"][name], config.agents[name], now_dt, is_host=(name == host))[0] is not None
    )
    if not due:
        return _run_ensure_fresh_usage(
            config, names, host=host, now=now, pending_refresh=pending_refresh,
            attempts=dict.fromkeys(names, 0), failures={},
        )
    with _acquire_usage_probe_locks(
        config, due, final_only=True, host=host, now=now, pending_refresh=pending_refresh
    ) as locks:
        if pending_refresh is not None:
            pending_refresh.reload_if_unmodified(config, _now_utc(now))
        attempts = dict.fromkeys(names, 0)
        failures = {}
        reused = set()
        for name in due:
            shared = locks.reused_failure(name)
            if shared is not None:
                attempts[name] = REFRESH_ATTEMPTS
                failures[name] = shared
                reused.add(name)
        token = _IN_REFRESH_LOOP.set(True)
        try:
            final_store, failures = _run_ensure_fresh_usage(
                config, names, host=host, now=now, pending_refresh=pending_refresh,
                attempts=attempts, failures=failures,
            )
        finally:
            _IN_REFRESH_LOOP.reset(token)
        for name in due:
            if name not in reused and locks.is_locked(name):
                failure = failures.get(name)
                # The auth state that the failed check stored tells an auth failure apart from the others.
                auth = _auth_failure_reason(name, final_store["agents"][name]) is not None
                wait = failed_check_wait(now, 1) if failure and not auth else None
                locks.write_result(name, failure, final=True, wait=wait)
        return final_store, failures


def effective_agent_state(agent_state, now_dt, *, project_rejections=True):
    state = deepcopy(agent_state)
    state.setdefault("detected_plan", None)
    for win_key in ("session_5h", "weekly_7d", "availability"):
        win = state.setdefault(win_key, _empty_window())
        if win["reset_at"] is not None and now_dt >= parse_timestamp(win["reset_at"]):
            state[win_key] = _empty_window()
    if state["cooldown_until"] is not None and now_dt >= parse_timestamp(state["cooldown_until"]):
        state["cooldown_until"] = None
        state["rate_limited"] = False
    for container in ("tiers", "scope_availability"):
        state[container] = {
            name: win for name, win in state.get(container, {}).items()
            if win["reset_at"] is None or now_dt < parse_timestamp(win["reset_at"])
        }
    if project_rejections:
        for key in ("session_5h", "weekly_7d", "availability"):
            win = state[key]
            if win.get("status") == "rejected":
                state["rate_limited"] = True
                state["cooldown_until"] = win["reset_at"]
                break
    return state


def evaluate_agent_quota(agent_name, agent_cfg, effective_state, *, is_host=False):
    """Return (eligible: bool, reason: str | None) for the agent as a whole."""
    if not agent_cfg["enabled"]:
        return False, "agent is disabled in configuration"
    if agent_name == "openhands":
        return (False, "OpenHands is CLI only") if is_host else (True, None)
    access_reason = _access_failure_reason(agent_name, effective_state)
    if access_reason:
        return False, access_reason
    rejection = _rejection_reason(agent_name, effective_state)
    if rejection:
        return False, rejection
    if effective_state["rate_limited"]:
        until = effective_state["cooldown_until"]
        suffix = f" until {until}" if until else ""
        return False, f"agent is rate-limited{suffix}"
    if effective_state["cooldown_until"] is not None:
        return False, f"agent is in cooldown until {effective_state['cooldown_until']}"

    reserve = agent_cfg["host_reserve_pct"] if is_host else 0.0
    max_session = max(0.0, agent_cfg["max_session_used_pct"] - reserve)
    max_weekly = max(0.0, agent_cfg["max_weekly_used_pct"] - reserve)

    tiers = effective_state.get("tiers") or {}
    agy_multi_bucket = agent_name == "agy" and (
        ("3p-5h" in tiers or "3p-weekly" in tiers)
        and ("gemini-5h" in tiers or "gemini-weekly" in tiers)
    )
    if not agy_multi_bucket:
        s_used = effective_state["session_5h"]["used_pct"]
        if s_used is not None and s_used >= max_session:
            return (
                False,
                f"session_5h used_pct ({s_used:.1f}%) >= effective limit ({max_session:.1f}%)",
            )
        w_used = effective_state["weekly_7d"]["used_pct"]
        if w_used is not None and w_used >= max_weekly:
            return (
                False,
                f"weekly_7d used_pct ({w_used:.1f}%) >= effective limit ({max_weekly:.1f}%)",
            )
    return True, None


def evaluate_candidate_tier(agent_cfg, effective_state, candidate):
    """Return (eligible: bool, reason: str | None) for a candidate's model/tier window."""
    max_tier = agent_cfg["max_tier_used_pct"]
    keys_to_check = [candidate["model"]]
    if "tier" in candidate and candidate["tier"] not in keys_to_check:
        keys_to_check.append(candidate["tier"])
    model_tokens = [
        tok
        for tok in re.split(r"[-_./:]+", str(candidate["model"]).lower())
        if len(tok) >= 3
        and tok not in ("gemini", "claude", "gpt", "low", "medium", "high", "xhigh", "max", "standard")
    ]
    for tok in model_tokens:
        if tok not in keys_to_check:
            keys_to_check.append(tok)
    tiers = effective_state.get("tiers") or {}
    for key in keys_to_check:
        for tier_key in (key, f"{key}-5h", f"{key}-weekly"):
            tier_win = tiers.get(tier_key)
            if tier_win is None:
                continue
            if tier_win.get("status") == "invalid":
                return False, f"tier '{tier_key}' unusable: {tier_win.get('error') or 'bucket failed to parse'}"
            if tier_win.get("status") == "rejected":
                until = f" until {tier_win['reset_at']}" if tier_win.get("reset_at") else ""
                return False, f"tier '{tier_key}' limit rejected{until}"
            if tier_win.get("used_pct") is not None and tier_win["used_pct"] >= max_tier:
                return (
                    False,
                    f"tier '{tier_key}' used_pct ({tier_win['used_pct']:.1f}%) >= max_tier_used_pct ({max_tier:.1f}%)",
                )
    return True, None


def _reservations_path(config) -> Path:
    return config.state_root / "reservations.json"


def _validate_reservation_entry(raw: dict, where: str) -> dict:
    table(raw, where)
    keys(
        raw,
        ["route_id", "agent", "model", "reserved_credit_usd", "created_at", "pools"],
        ["decision_id", "login_key"],
        where=where,
    )
    route_id = text(raw["route_id"], f"{where}.route_id", max_length=128)
    agent = agent_id(raw["agent"], f"{where}.agent")
    model = text(raw["model"], f"{where}.model", max_length=256)
    amount = number(raw["reserved_credit_usd"], f"{where}.reserved_credit_usd", positive=True)
    created_at = format_timestamp(parse_timestamp(raw["created_at"], f"{where}.created_at"))
    decision_id = raw.get("decision_id")
    if decision_id is not None:
        decision_id = text(decision_id, f"{where}.decision_id", max_length=128)
    login_key = raw.get("login_key")
    if login_key is not None:
        login_key = text(login_key, f"{where}.login_key", label=True, max_length=64)
    pools_raw = raw["pools"]
    if not isinstance(pools_raw, list):
        raise AgRouteError(f"{where}.pools: expected a list")
    pools = []
    for idx, entry in enumerate(pools_raw):
        p_where = f"{where}.pools[{idx}]"
        table(entry, p_where)
        keys(entry, ["pool_group", "window"], ["reset_at"], where=p_where)
        pg = text(entry["pool_group"], f"{p_where}.pool_group", label=True, max_length=64).lower()
        win = text(entry["window"], f"{p_where}.window", label=True, max_length=32)
        if win not in ("session_5h", "weekly_7d"):
            raise AgRouteError(f"{p_where}.window: expected 'session_5h' or 'weekly_7d'")
        reset_at = entry.get("reset_at")
        if reset_at is not None:
            reset_at = format_timestamp(parse_timestamp(reset_at, f"{p_where}.reset_at"))
        pools.append({"pool_group": pg, "window": win, "reset_at": reset_at})
    out = {
        "route_id": route_id,
        "agent": agent,
        "model": model,
        "reserved_credit_usd": round(float(amount), 6),
        "created_at": created_at,
        "pools": pools,
    }
    if decision_id is not None:
        out["decision_id"] = decision_id
    if login_key is not None:
        out["login_key"] = login_key
    return out


def read_reservations(config) -> list[dict]:
    """Read the committed SQLite snapshot, or the legacy JSON baseline."""
    check(config)
    snapshot = read_reservation_snapshot(config.state_root)
    path = config.state_root / "routes.sqlite3" if snapshot is not None else _reservations_path(config)
    if snapshot is None and not path.exists():
        return []
    try:
        raw = parse_json(snapshot if snapshot is not None else read_regular(path))
    except (OSError, ValueError) as exc:
        raise AgRouteError(f"reservations store: invalid JSON at {path}: {exc}") from exc
    table(raw, "reservations store")
    keys(raw, ["format", "reservations"], where="reservations store")
    if raw["format"] != RESERVATIONS_STORE_FORMAT:
        raise AgRouteError(f"reservations store: unsupported format {raw['format']!r}")
    items = raw["reservations"]
    if not isinstance(items, list):
        raise AgRouteError("reservations store.reservations: expected a list")
    return [_validate_reservation_entry(item, f"reservations[{idx}]") for idx, item in enumerate(items)]


def _reservation_payload(reservations: list[dict]) -> bytes:
    normalized = [_validate_reservation_entry(item, f"reservations[{idx}]") for idx, item in enumerate(reservations)]
    return (
        json.dumps({"format": RESERVATIONS_STORE_FORMAT, "reservations": normalized}, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _write_reservations(config, reservations: list[dict]) -> None:
    """Persist an existing snapshot, or the legacy JSON baseline, under `_usage_locked`."""
    payload = _reservation_payload(reservations)
    claim(config)
    if read_reservation_snapshot(config.state_root) is not None:
        append_route_records(config.state_root, [], reservation_snapshot=payload)
    else:
        atomic_write(_reservations_path(config), payload)


def _active_reservations(reservations: list[dict], now_dt) -> list[dict]:
    kept = []
    for entry in reservations:
        created_dt = parse_timestamp(entry["created_at"])
        if (now_dt - created_dt).total_seconds() > RESERVATION_TTL_SECONDS:
            continue
        rem_pools = [
            p for p in entry["pools"]
            if p.get("reset_at") is None or now_dt < parse_timestamp(p["reset_at"])
        ]
        if rem_pools:
            entry = deepcopy(entry)
            entry["pools"] = rem_pools
            kept.append(entry)
    return kept


def prepare_plan_reservation_snapshot_locked(
    config,
    *,
    replaced_route_id: str | None,
    route_id: str,
    decision_id: str,
    agent: str,
    model: str,
    pools: list[dict],
    reserved_credit_usd: float | None,
    created_at: str,
    now_dt,
) -> bytes | None:
    """Prepare the next reservation snapshot for the route transaction."""
    original = read_reservations(config)
    current = [entry for entry in original if entry["route_id"] != replaced_route_id]
    if pools and reserved_credit_usd is not None and reserved_credit_usd > 0.0:
        current = _active_reservations(current, now_dt)
        entry = {
            "route_id": route_id,
            "decision_id": decision_id,
            "agent": agent,
            "model": model,
            "reserved_credit_usd": round(float(reserved_credit_usd), 6),
            "created_at": created_at,
            "pools": deepcopy(pools),
        }
        if (login_key := _agent_login_key(agent)) is not None:
            entry["login_key"] = login_key
        current.append(entry)
    if current != original:
        return _reservation_payload(current)
    return None


def _reservation_matches_login(entry: dict, agent: str) -> bool:
    return entry["agent"] == agent and entry.get("login_key") == _agent_login_key(agent)


def _pool_matches_tier_key(pool_group: str, tier_base: str) -> bool:
    return tier_base == pool_group or tier_base.startswith(pool_group + "-")


def _release_reservations_for_patch(config, agent: str, patch: dict) -> None:
    """Release reservations covered by fresh percentage measurements in `patch` (caller holds `_usage_locked`)."""
    current = read_reservations(config)
    if not any(_reservation_matches_login(entry, agent) for entry in current):
        return
    if patch.get(COMPLETE_REPORT):
        kept = [entry for entry in current if not _reservation_matches_login(entry, agent)]
        if len(kept) != len(current):
            _write_reservations(config, kept)
        return

    released_exact: set[tuple[str, str]] = set()
    released_tier_bases: list[tuple[str, str]] = []
    if isinstance(patch.get("session_5h"), dict) and patch["session_5h"].get("used_pct") is not None:
        released_exact.add(("shared", "session_5h"))
        if agent == "agy":
            released_exact.add(("gemini", "session_5h"))
    if isinstance(patch.get("weekly_7d"), dict) and patch["weekly_7d"].get("used_pct") is not None:
        released_exact.add(("shared", "weekly_7d"))
        if agent == "agy":
            released_exact.add(("gemini", "weekly_7d"))
    for tk, twin in (patch.get("tiers") or {}).items():
        if not isinstance(twin, dict) or twin.get("used_pct") is None:
            continue
        low = str(tk).lower()
        if low.endswith("-5h"):
            released_tier_bases.append((low[:-3], "session_5h"))
        elif low.endswith("-weekly"):
            released_tier_bases.append((low[:-7], "weekly_7d"))
        else:
            released_tier_bases.append((low, "weekly_7d"))

    if not released_exact and not released_tier_bases:
        return

    changed = False
    kept = []
    for entry in current:
        if not _reservation_matches_login(entry, agent):
            kept.append(entry)
            continue
        rem_pools = []
        for p in entry["pools"]:
            key = (p["pool_group"], p["window"])
            hit = key in released_exact or any(
                win == p["window"] and _pool_matches_tier_key(p["pool_group"], base)
                for base, win in released_tier_bases
            )
            if hit:
                changed = True
            else:
                rem_pools.append(p)
        if rem_pools:
            updated_entry = deepcopy(entry)
            updated_entry["pools"] = rem_pools
            kept.append(updated_entry)
        else:
            changed = True
    if changed:
        _write_reservations(config, kept)


def _clear_reservations(config, targets: list[str]) -> None:
    """Drop all reservations for cleared agents (caller holds `_usage_locked`)."""
    current = read_reservations(config)
    target_set = set(targets)
    kept = [
        entry
        for entry in current
        if not (entry["agent"] in target_set and _reservation_matches_login(entry, entry["agent"]))
    ]
    if len(kept) != len(current):
        _write_reservations(config, kept)


def reconcile_reservation_on_close_locked(
    config,
    route_id: str,
    *,
    close_status: str,
    credit_usd: float | None = None,
) -> None:
    """Release or update an in-flight credit reservation when `agr close` closes `route_id`."""
    current = read_reservations(config)
    if not current:
        return
    kept: list[dict] = []
    changed = False
    for entry in current:
        if entry["route_id"] != route_id:
            kept.append(entry)
            continue
        if close_status == "cancelled" or (credit_usd is not None and credit_usd <= 0.0):
            changed = True
            continue
        if credit_usd is not None and credit_usd > 0.0:
            updated = deepcopy(entry)
            updated["reserved_credit_usd"] = round(float(credit_usd), 6)
            kept.append(updated)
            changed = True
            continue
        kept.append(entry)
    if changed:
        _write_reservations(config, kept)


def _uses_top_level_fallback(agent_name: str, pool_group: str) -> bool:
    try:
        return get_adapter(agent_name).uses_top_level_fallback_for_pool(pool_group)
    except AgRouteError:
        return False


def _state_window_for_pool(agent_name: str, effective_state: dict, pool_group: str, window: str) -> dict:
    if pool_group == "shared":
        return effective_state.get(window) or _empty_window()
    tiers = effective_state.get("tiers") or {}
    if window == "session_5h":
        for candidate_key in (f"{pool_group}-5h",):
            if candidate_key in tiers:
                return tiers[candidate_key]
        for tk, twin in tiers.items():
            if tk.endswith("-5h") and _pool_matches_tier_key(pool_group, tk[:-3]):
                return twin
        if _uses_top_level_fallback(agent_name, pool_group):
            return effective_state.get("session_5h") or _empty_window()
        return _empty_window()
    for candidate_key in (f"{pool_group}-weekly", pool_group):
        if candidate_key in tiers:
            return tiers[candidate_key]
    for tk, twin in tiers.items():
        if tk.endswith("-weekly") and _pool_matches_tier_key(pool_group, tk[:-7]):
            return twin
    if _uses_top_level_fallback(agent_name, pool_group):
        return effective_state.get("weekly_7d") or _empty_window()
    return _empty_window()


def active_reserved_credit_by_pool(
    config,
    agent_name: str,
    effective_state: dict,
    now_dt,
    *,
    exclude_route_ids=(),
) -> dict[tuple[str, str], float]:
    """Sum active in-flight credit reservations per `(pool_group, window)` for `agent_name`."""
    excluded_ids = set(exclude_route_ids) if exclude_route_ids else set()
    entries = [
        e
        for e in read_reservations(config)
        if _reservation_matches_login(e, agent_name) and e.get("route_id") not in excluded_ids
    ]
    if not entries:
        return {}
    from .calibration import _load_hh_observations

    obs_by_decision: dict[str, dict] = {}
    hh_candidates = [config.state_root.parent / "howhard", config.capture_root / ".howhard"]
    if not getattr(config, "explicit_state", False):
        hh_candidates.insert(1, config.capture_root / ".git" / "howhard")
    store_db = config.state_root / "routes.sqlite3"
    obs_store_db = store_db if store_db.is_file() else None
    for cand in hh_candidates:
        if cand.is_dir():
            dec_map, _ = _load_hh_observations(cand, obs_store_db)
            obs_by_decision.update(dec_map)
    totals: dict[tuple[str, str], float] = {}
    for entry in entries:
        created_dt = parse_timestamp(entry["created_at"])
        age = (now_dt - created_dt).total_seconds()
        if age < 0 or age > RESERVATION_TTL_SECONDS:
            continue
        decision_id = entry.get("decision_id")
        obs = obs_by_decision.get(decision_id) if decision_id else None
        for p in entry["pools"]:
            if p.get("reset_at") is not None and now_dt >= parse_timestamp(p["reset_at"]):
                continue
            win = _state_window_for_pool(agent_name, effective_state, p["pool_group"], p["window"])
            measured_raw = win.get("measured_at") if win.get("used_pct") is not None else None
            measured_dt = parse_timestamp(measured_raw) if measured_raw else None
            if measured_dt is not None and measured_dt > created_dt:
                continue
            if obs is not None:
                obs_dt = obs.get("observed_dt")
                if measured_dt is not None and obs_dt is not None and obs_dt <= measured_dt:
                    continue
                if obs.get("credit_usd") is not None:
                    amount = max(0.0, float(obs["credit_usd"]))
                elif obs.get("outcome") == "interrupted":
                    amount = 0.0
                else:
                    amount = float(entry["reserved_credit_usd"])
            else:
                amount = float(entry["reserved_credit_usd"])
            if amount > 0.0:
                key = (p["pool_group"], p["window"])
                totals[key] = round(totals.get(key, 0.0) + amount, 6)
    return totals


def resolve_model_quota(
    agent_name,
    agent_cfg,
    effective_state,
    candidate,
    *,
    is_host=False,
    surface="cli",
    calibration_store=None,
    reserved_credit_by_pool=None,
):
    """Resolve effective 5h/7d quota windows and eligibility for a specific model."""
    model_id = str(candidate["model"])
    from .adapters import get_adapter

    try:
        adapter = get_adapter(agent_name)
        quota_pools = adapter.resolve_quota_pools(model_id, candidate, effective_state)
        quota_group, s5, w7 = quota_pools[0]
    except Exception:
        s5 = deepcopy(effective_state["session_5h"])
        w7 = deepcopy(effective_state["weekly_7d"])
        quota_group = "shared"
        quota_pools = [(quota_group, s5, w7)]

    from .calibration import (
        _canonical_pool_group_for_window,
        credit_reserve_usd,
        resolve_calibrated_quota_credit,
    )
    from .config import resolve_plan_credit_sources

    reserve = agent_cfg["host_reserve_pct"] if is_host else 0.0
    reserve_credit = credit_reserve_usd(agent_cfg, is_host=is_host)
    credit_budget, credit_calibration, unknown_ceiling_windows = resolve_calibrated_quota_credit(
        agent_name,
        agent_cfg,
        effective_state,
        quota_group,
        s5,
        w7,
        is_host=is_host,
        reserve_credit_usd=reserve_credit,
        calibration_store=calibration_store,
        quota_pools=quota_pools,
        reserved_credit_by_pool=reserved_credit_by_pool,
    )
    _, preset_credit, manual_credit, _ = resolve_plan_credit_sources(
        agent_name, agent_cfg, effective_state.get("detected_plan")
    )
    reservation_pools: list[dict] = []
    seen_res_keys: set[tuple[str, str]] = set()
    for window, win_idx in (("session_5h", 1), ("weekly_7d", 2)):
        for pool_entry in quota_pools:
            p_group = pool_entry[0]
            win_dict = pool_entry[win_idx]
            canon_group, prior_c, manual_c = _canonical_pool_group_for_window(
                agent_name, p_group, window, preset_credit, manual_credit
            )
            if prior_c is None and manual_c is None:
                continue
            rkey = (canon_group, window)
            if rkey in seen_res_keys:
                continue
            seen_res_keys.add(rkey)
            reservation_pools.append(
                {
                    "pool_group": canon_group,
                    "window": window,
                    "reset_at": win_dict.get("reset_at") if isinstance(win_dict, dict) else None,
                }
            )
    rem_5h = credit_budget.get("session_5h_remaining_credit_usd") if credit_budget else None
    rem_7d = credit_budget.get("weekly_7d_remaining_credit_usd") if credit_budget else None
    # A window without a known credit ceiling keeps only its percentage limits.
    reserve_warnings = [
        f"{agent_name} quota_group '{group}' {window}: no known credit ceiling, so the "
        f"{reserve_credit:.6g} USD credit reserve is not applied (percentage limits only)"
        for group, window in (unknown_ceiling_windows if reserve_credit > 0.0 else ())
    ]

    def _result(eligible, exclusion_reason):
        res = {
            "model": model_id,
            "surface": surface,
            "quota_group": quota_group,
            "session_5h": s5,
            "weekly_7d": w7,
            "eligible": eligible,
            "exclusion_reason": exclusion_reason,
            "credit_reserve_warnings": list(reserve_warnings),
            "reservation_pools": deepcopy(reservation_pools),
        }
        if credit_budget is not None:
            res["credit_budget"] = deepcopy(credit_budget)
        if credit_calibration is not None:
            res["credit_calibration"] = deepcopy(credit_calibration)
            for key in ("monthly_cost_usd", "weekly_cost_usd", "cost_per_credit"):
                res[key] = credit_calibration[key]
        return res

    if not agent_cfg["enabled"]:
        return _result(False, "agent is disabled in configuration")
    if agent_name == "openhands":
        balance = agent_cfg["balance"]
        reason = balance["blocked"]
        result = _result(not reason and not is_host, reason)
        result["quota_group"] = "metered"
        result["meter"] = balance
        result["credit_budget"] = {"available_credit_usd": balance["available_usd"]}
        return result

    access_reason = _access_failure_reason(agent_name, effective_state)
    if access_reason:
        return _result(False, access_reason)

    excluded_groups = agent_cfg.get("exclude_quota_groups", ())
    for grp, _, _ in quota_pools:
        if grp in excluded_groups:
            return _result(False, f"quota_group '{grp}' is excluded in configuration")

    rejection = _rejection_reason(agent_name, effective_state) or _scoped_access_rejection(
        agent_name, effective_state, candidate
    )
    if not rejection:
        for grp, p_s5, p_w7 in quota_pools:
            rejection = _window_rejection_reason(agent_name, grp, p_s5, p_w7)
            if rejection:
                break
    if rejection:
        return _result(False, rejection)

    if effective_state["rate_limited"]:
        until = effective_state["cooldown_until"]
        suffix = f" until {until}" if until else ""
        return _result(False, f"agent is rate-limited{suffix}")
    if effective_state["cooldown_until"] is not None:
        return _result(False, f"agent is in cooldown until {effective_state['cooldown_until']}")

    if credit_budget is not None and credit_budget["available_credit_usd"] <= 0.0:
        exhausted_win = "session_5h" if (rem_5h is not None and rem_5h <= 0.0) else "weekly_7d"
        held_back = credit_calibration[exhausted_win]["reserve_credit_usd"]
        reserved_amt = credit_calibration[exhausted_win].get("reserved_credit_usd", 0.0)
        parts = []
        if held_back > 0.0:
            parts.append(f"{held_back:.6g} USD reserve")
        if reserved_amt > 0.0:
            parts.append(f"{reserved_amt:.6g} USD reserved")
        after_detail = f" after {' and '.join(parts)}" if parts else ""
        return _result(False, f"{exhausted_win} credit_budget exhausted (0 USD remaining{after_detail})")

    max_session = max(0.0, agent_cfg["max_session_used_pct"] - reserve)
    max_weekly = max(0.0, agent_cfg["max_weekly_used_pct"] - reserve)

    for idx, (grp, p_s5, p_w7) in enumerate(quota_pools):
        if p_s5.get("status") == "invalid":
            win_label = "session_5h" if grp == "shared" else f"{grp}-5h"
            return _result(False, f"quota_group '{grp}' ({win_label}): {p_s5.get('error') or 'bucket failed to parse'}")
        if p_w7.get("status") == "invalid":
            win_label = "weekly_7d" if grp == "shared" else f"{grp}-weekly"
            return _result(False, f"quota_group '{grp}' ({win_label}): {p_w7.get('error') or 'bucket failed to parse'}")

    ok_tier, reason_tier = evaluate_candidate_tier(agent_cfg, effective_state, candidate)
    if not ok_tier:
        return _result(False, reason_tier)

    for idx, (grp, p_s5, p_w7) in enumerate(quota_pools):
        prefix = "" if idx == 0 else f"overlapping quota_group '{grp}' "
        if p_s5["used_pct"] is not None and p_s5["used_pct"] >= max_session:
            return _result(
                False,
                f"{prefix}session_5h used_pct ({p_s5['used_pct']:.1f}%) >= effective limit ({max_session:.1f}%)",
            )
        if p_w7["used_pct"] is not None and p_w7["used_pct"] >= max_weekly:
            return _result(
                False,
                f"{prefix}weekly_7d used_pct ({p_w7['used_pct']:.1f}%) >= effective limit ({max_weekly:.1f}%)",
            )

    return _result(True, None)


def _extract_window_minutes(obj, where, *, strict=False):
    raw = obj.get("window_minutes", obj.get("windowDurationMins"))
    if raw is not None:
        try:
            return number(raw, f"{where}.window_minutes", positive=True)
        except AgRouteError:
            if strict:
                raise
    return None


def _history_used_pct(remaining, *, fraction=False):
    # Subtract in decimal units before converting to a float. Subtracting
    # nearly equal floats can lose most of the digits of a small counter.
    return float(100 - Fraction(str(remaining)) * (100 if fraction else 1))


def _extract_window_dict(obj, where, *, strict_duration=False):
    table(obj, where)
    result = {}
    used = obj.get("used_pct", obj.get("used_percent", obj.get("usedPercent", obj.get("percent"))))
    if used is None and "remaining_pct" in obj and obj["remaining_pct"] is not None:
        remaining = percentage(obj["remaining_pct"], f"{where}.remaining_pct")
        used = 100.0 - remaining
        result["_history_used_pct"] = _history_used_pct(remaining)
    elif used is None and "remaining_percent" in obj and obj["remaining_percent"] is not None:
        remaining = percentage(obj["remaining_percent"], f"{where}.remaining_percent")
        used = 100.0 - remaining
        result["_history_used_pct"] = _history_used_pct(remaining)
    elif used is None and "remaining_fraction" in obj and obj["remaining_fraction"] is not None:
        frac = float(obj["remaining_fraction"])
        rem_pct = percentage(frac * 100.0, f"{where}.remaining_fraction")
        used = round(100.0 - rem_pct, 2)
        result["_history_used_pct"] = _history_used_pct(frac, fraction=True)
    elif used is None and "utilization" in obj and obj["utilization"] is not None:
        util = percentage(obj["utilization"], f"{where}.utilization")
        if util == 0:
            used = 0.0
        elif util < 1.0 and isinstance(obj["utilization"], float):
            used = util * 100.0
        elif util == 1.0 and "resetsAt" in obj:
            used = 100.0
        else:
            used = util
    elif used is not None:
        used = percentage(used, f"{where}.used_pct")
    reset_raw = obj.get("reset_at", obj.get("resets_at", obj.get("resetsAt", obj.get("reset_time"))))
    reset_at = format_timestamp(parse_timestamp(reset_raw, f"{where}.reset_at")) if reset_raw is not None else None
    result.update(used_pct=used, reset_at=reset_at)
    if (minutes := _extract_window_minutes(obj, where, strict=strict_duration)) is not None:
        result["window_minutes"] = minutes
    if "window" in obj:
        result["_history_window"] = quota_history_label(obj["window"])
    for key in ("observed_at", "measured_at"):
        if obj.get(key) is not None:
            result[key] = format_timestamp(parse_timestamp(obj[key], f"{where}.{key}"))
    return result


def _codex_weekly_only(limits, weekly):
    """A measured weekly primary and an explicitly empty secondary describe the shared windows."""
    if not isinstance(limits, dict) or weekly.get("used_pct") is None:
        return False
    primary = limits.get("primary")
    return (
        isinstance(primary, dict)
        and primary.get("windowDurationMins") == 10080
        and primary.get("usedPercent") == weekly["used_pct"]
        # A mixed or contradictory report is only a partial update.
        and primary.keys().isdisjoint({
            "window_minutes", "used_pct", "used_percent", "percent",
            "remaining_pct", "remaining_percent", "remaining_fraction", "utilization",
        })
        and "weekly_7d" not in limits
        and "secondary" in limits and limits["secondary"] is None
    )


def _apply_rate_limits_dict(rl_obj, patch, where="rate_limits"):
    table(rl_obj, where)
    changed = False
    raw_plan_type = rl_obj.get("planType", rl_obj.get("plan_type"))
    if isinstance(raw_plan_type, str) and raw_plan_type.strip():
        from .config import FREE_PLAN, newer_plan, reported_plan_slug
        canonical = reported_plan_slug("codex", raw_plan_type)
        if canonical is not None:
            patch["detected_plan"] = newer_plan(patch.get("detected_plan"), canonical)
            patch["_history_plan"] = quota_history_label(raw_plan_type)
            changed = canonical == FREE_PLAN  # evidence also without any quota window
    for slot in ("primary", "secondary", "session_5h", "weekly_7d"):
        if slot in rl_obj and isinstance(rl_obj[slot], dict):
            sub = rl_obj[slot]
            win = _extract_window_dict(sub, f"{where}.{slot}", strict_duration=True)
            win.setdefault("_history_window", slot)
            win_mins = win.get("window_minutes")
            if slot == "session_5h" or (slot == "primary" and (win_mins is None or win_mins <= 360)):
                patch["session_5h"] = win
                changed = True
            elif slot == "weekly_7d" or slot == "secondary" or (win_mins is not None and win_mins > 360):
                patch["weekly_7d"] = win
                changed = True
    # Only an explicit pair of shared slots can attest to a missing window.
    # A complete account-wide RPC map has its own coverage rule.
    if changed and "primary" in rl_obj and "secondary" in rl_obj and _complete_limit_slots(rl_obj, allow_empty=True):
        patch[_HISTORY_COMPLETE] = QuotaCoverage(only=("shared",))
    if "rate_limited" in rl_obj and rl_obj["rate_limited"] is not None:
        patch["rate_limited"] = boolean(rl_obj["rate_limited"], f"{where}.rate_limited")
        changed = True
    if "cooldown_until" in rl_obj and rl_obj["cooldown_until"] is not None:
        patch["cooldown_until"] = format_timestamp(
            parse_timestamp(rl_obj["cooldown_until"], f"{where}.cooldown_until")
        )
        changed = True
    if "tiers" in rl_obj and isinstance(rl_obj["tiers"], dict):
        tiers = patch.setdefault("tiers", {})
        for tier_name, tier_obj in rl_obj["tiers"].items():
            text(tier_name, f"{where}.tiers.{tier_name}", label=True, max_length=64)
            tiers[tier_name] = _extract_window_dict(tier_obj, f"{where}.tiers.{tier_name}")
            changed = True
    return changed


_WINDOW_RAW_KEYS = (
    "used_pct",
    "used_percent",
    "usedPercent",
    "percent",
    "remaining_pct",
    "remaining_percent",
    "remaining_fraction",
    "utilization",
    "reset_at",
    "resets_at",
    "resetsAt",
    "reset_time",
)


def _complete_limit_slots(limits, *, allow_empty=False):
    """Only a recognized plan report can explicitly clear all shared slots."""
    if not isinstance(limits, dict):
        return False
    slots = [limits[key] for key in ("primary", "secondary") if key in limits]
    if not slots or (not allow_empty and all(slot is None for slot in slots)):
        return False
    return all(
        slot is None or isinstance(slot, dict) and any(slot.get(key) is not None for key in _WINDOW_RAW_KEYS)
        for slot in slots
    )


def _normalize_agy_window(win: dict, where: str) -> dict:
    """Translate Antigravity's epoch+100% sentinel to `status='not_started'`, refusing epoch+<100%."""
    if win.get("reset_at") == EPOCH_TIMESTAMP:
        if win.get("used_pct") is not None and abs(float(win["used_pct"])) <= 1e-9:
            out = {"used_pct": 0.0, "reset_at": None, "status": "not_started"}
            for key in ("observed_at", "measured_at", "window_minutes"):
                if key in win:
                    out[key] = win[key]
            return out
        rem_desc = (
            f"{100.0 - float(win['used_pct']):.1f}% remaining"
            if win.get("used_pct") is not None
            else "unknown remaining"
        )
        raise AgRouteError(
            f"{where}: epoch reset_at {EPOCH_TIMESTAMP} with {rem_desc} (<100% remaining) is invalid"
        )
    return win


def _routing_tier(key):
    return re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key) is not None


def _history_tier(patch, pool, window, win, *, route=None):
    """Keep a provider reading before routing aliases collide, and return its routing-only copy."""
    if quota_history_label(pool) is not None:
        tiers = patch.setdefault("_history_tiers", {})
        key = f"{window or ''}.{pool}"
        reading = {**win, "_history_route": route} if route else win
        tiers[key] = _merge_window(tiers[key], reading) if key in tiers else reading
    return {**win, "_history_alias": True}


def _bucket_identity(value):
    if isinstance(value, str):
        for suffix, window in (("-5h", "session_5h"), ("-weekly", "weekly_7d")):
            if value.lower().endswith(suffix):
                return value[:-len(suffix)], window
    return value, None


def _agy_window_slot(window):
    if window in ("5h", "session_5h", "five_hour", "five hour"):
        return "session_5h"
    if window in ("weekly", "7d", "weekly_7d", "7-day"):
        return "weekly_7d"


def _put_agy_group_window(patch: dict, grp_name: str, bid: str, window: str, win: dict) -> None:
    """Write a normalized or invalid Antigravity bucket window into its matching tier slots."""
    tiers = patch.setdefault("tiers", {})
    is_invalid = win.get("status") == "invalid"
    if _routing_tier(bid):
        tiers[bid] = win
    is_3p = bid.startswith("3p-") or "claude" in grp_name or "gpt" in grp_name
    is_argon = "argon" in bid or "argon" in grp_name
    canonical = _agy_window_slot(window)
    win_slots = ("5h",) if canonical == "session_5h" else ("weekly",) if canonical else ("5h", "weekly")
    if is_3p:
        for slot in win_slots:
            tiers[f"3p-{slot}"] = win
    elif is_argon:
        tiers["argon"] = win
        for slot in win_slots:
            tiers[f"argon-{slot}"] = win
    elif "gemini" in grp_name or bid.startswith("gemini-"):
        for slot in win_slots:
            if slot == "5h":
                if not is_invalid:
                    patch["session_5h"] = win
                tiers["gemini-5h"] = win
            else:
                if not is_invalid:
                    patch["weekly_7d"] = win
                tiers["gemini-weekly"] = win
    else:
        # Generic dynamic group token extraction for any future model groups
        for tok in re.split(r"[-_.\s]+", grp_name):
            if len(tok) >= 3 and tok not in ("models", "model", "limit", "weekly", "hour", "five", "and"):
                for slot in win_slots:
                    if _routing_tier(f"{tok}-{slot}"):
                        tiers[f"{tok}-{slot}"] = win
                    if slot == "weekly" and _routing_tier(tok):
                        tiers[tok] = win


def _apply_agy_usage_command(cmd_data: dict, patch: dict, *, successful: bool = False) -> bool:
    """Normalize an Antigravity `/usage` report.

    A successful report in which every group and bucket carries valid quota evidence
    describes the plan's whole quota-window set; it is marked complete so that
    applying it replaces, rather than merges into, the stored windows. Individual
    malformed buckets are recorded as `status = "invalid"` without aborting sibling buckets.
    """
    groups = cmd_data.get("groups")
    if not isinstance(groups, list):
        return False
    changed = False
    saw_valid = False
    complete = successful and bool(groups)
    patch.setdefault("tiers", {})
    for grp in groups:
        if not isinstance(grp, dict):
            complete = False
            continue
        grp_name = str(grp.get("name") or "").strip().lower()
        buckets = grp.get("buckets")
        if not isinstance(buckets, list) or not buckets:
            complete = False
            continue
        for bkt in buckets:
            if not isinstance(bkt, dict):
                complete = False
                err = f"agy.command.data.{grp_name or 'group'}: malformed bucket entry"
                _warn(patch, f"agy bucket skipped: {err}")
                _put_agy_group_window(
                    patch, grp_name, "", "", {"used_pct": None, "reset_at": None, "status": "invalid", "error": err}
                )
                changed = True
                continue
            bid = str(bkt.get("id") or "").strip().lower()
            window = str(bkt.get("window") or "").strip().lower()
            if all(bkt.get(k) is None for k in _WINDOW_RAW_KEYS):
                complete = False
                continue
            where = f"agy.command.data.{bid or grp_name or 'bucket'}"
            try:
                win = _normalize_agy_window(_extract_window_dict(bkt, where), where)
            except (AgRouteError, TypeError, ValueError) as exc:
                complete = False
                _warn(patch, f"agy bucket {bid or grp_name or 'unknown'} skipped: {exc}")
                _put_agy_group_window(
                    patch,
                    grp_name,
                    bid,
                    window,
                    {"used_pct": None, "reset_at": None, "status": "invalid", "error": str(exc)},
                )
                changed = True
                continue
            if win["used_pct"] is None and win["reset_at"] is None and win.get("status") != "not_started":
                complete = False
                continue
            changed = True
            saw_valid = True
            pool, slot = _bucket_identity(bkt.get("id") or grp.get("name"))
            win["_history_window"] = quota_history_label(bkt.get("window"))
            win = _history_tier(patch, pool, _agy_window_slot(window) or slot, win)
            _put_agy_group_window(patch, grp_name, bid, window, win)
    if saw_valid:
        patch.setdefault("rate_limited", False)
        if complete:
            patch[COMPLETE_REPORT] = True
    return changed


_AGY_LIMIT_HEADER_RE = re.compile(
    r"\b(?:Weekly|Five\s+Hour|5h|5-hour|7d|7-day)\s+Limit\s+(?:Remaining|Used)\b",
    re.IGNORECASE,
)
_AGY_USAGE_ROW_RE = re.compile(
    r"^\s*(?P<group>.+?)\s+(?P<window>Weekly|Five\s+Hour|5h|5-hour|7d|7-day)\s+Limit\s+"
    r"(?P<dir>Remaining|Used)\s+(?P<pct>\S+?)\s+(?P<reset>\S+)\s*$",
    re.IGNORECASE,
)


def _apply_agy_usage_response(raw_text: str, patch: dict, *, successful: bool = False) -> bool:
    """Normalize tabular Antigravity `/usage` `response` text with per-row error isolation."""
    if not isinstance(raw_text, str) or not _AGY_LIMIT_HEADER_RE.search(raw_text):
        return False
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return False
    changed = False
    saw_valid = False
    complete = successful
    patch.setdefault("tiers", {})
    for line in lines:
        m = _AGY_USAGE_ROW_RE.match(line)
        if not m:
            complete = False
            lower = line.lower()
            win_tok = (
                "5h"
                if ("five hour" in lower or "5h" in lower or "5-hour" in lower)
                else "weekly"
                if ("weekly" in lower or "7d" in lower or "7-day" in lower)
                else ""
            )
            parts = re.split(r"\s{2,}", lower, maxsplit=1)
            grp_name = parts[0].strip() if parts else lower
            err = f"agy usage row failed to parse: {line}"
            _warn(patch, err)
            _put_agy_group_window(
                patch, grp_name, "", win_tok, {"used_pct": None, "reset_at": None, "status": "invalid", "error": err}
            )
            changed = True
            continue
        grp_name = m.group("group").strip().lower()
        win_raw = re.sub(r"\s+", " ", m.group("window").strip().lower())
        window = "5h" if win_raw in ("five hour", "5h", "5-hour") else "weekly"
        direction = m.group("dir").strip().lower()
        pct_raw = m.group("pct").strip()
        reset_raw = m.group("reset").strip()
        where = f"agy.response.{grp_name}.{window}"
        try:
            if not pct_raw.endswith("%"):
                raise AgRouteError(f"{where}: expected percentage token ending with '%', got {pct_raw!r}")
            pct_val = percentage(float(pct_raw[:-1]), f"{where}.percentage")
            used_pct = round(100.0 - pct_val, 6) if direction == "remaining" else pct_val
            reset_iso = format_timestamp(parse_timestamp(reset_raw, f"{where}.reset_at"))
            win = {"used_pct": used_pct, "reset_at": reset_iso}
            if direction == "remaining":
                win["_history_used_pct"] = _history_used_pct(pct_val)
            win = _normalize_agy_window(win, where)
        except (AgRouteError, TypeError, ValueError) as exc:
            complete = False
            _warn(patch, f"agy usage row skipped: {exc}")
            _put_agy_group_window(
                patch,
                grp_name,
                "",
                window,
                {"used_pct": None, "reset_at": None, "status": "invalid", "error": str(exc)},
            )
            changed = True
            continue
        changed = True
        saw_valid = True
        win["_history_window"] = quota_history_label(m.group("window"))
        win = _history_tier(patch, m.group("group"), _agy_window_slot(window), win)
        _put_agy_group_window(patch, grp_name, "", window, win)
    if saw_valid:
        patch.setdefault("rate_limited", False)
        if complete:
            patch[COMPLETE_REPORT] = True
    return changed


def _claude_scope_label(scope):
    if scope is None or scope == "":
        return None
    if isinstance(scope, dict):
        model = scope.get("model")
        if isinstance(model, dict):
            model = model.get("display_name") or model.get("id") or model.get("name")
        surface = scope.get("surface")
        if isinstance(surface, dict):
            surface = surface.get("display_name") or surface.get("id") or surface.get("name")
        if not isinstance(model, str) or not model.strip():
            raise AgRouteError("claude scope: missing recognized model name")
        if surface is not None and not isinstance(surface, str):
            raise AgRouteError("claude scope: unrecognized surface")
        scope = model + ("-" + surface if surface and surface.strip() else "")
    if not isinstance(scope, str):
        raise AgRouteError("claude scope: expected a model name or structured scope")
    return scope


def _claude_scope(scope):
    label = _claude_scope_label(scope)
    if label is None:
        return None
    slug = re.sub(r"[^a-z0-9_-]+", "-", label.lower()).strip("-_")
    text(slug, "claude scope", label=True, max_length=57)
    return slug


def _claude_window_type(kind, group=""):
    raw_kind = str(kind or "")
    kind, group = raw_kind.lower(), str(group or "").lower()
    if kind in ("session", "five_hour", "session_5h", "5h") or group == "session":
        return "session_5h", None
    if kind in ("weekly_all", "weekly", "seven_day", "weekly_7d", "7d") or group == "weekly":
        return "weekly_7d", None
    for prefix in ("weekly_", "seven_day_", "five_hour_"):
        if kind.startswith(prefix):
            return ("session_5h" if prefix == "five_hour_" else "weekly_7d"), raw_kind[len(prefix):]
    raise AgRouteError(f"claude limit: unrecognized window {kind!r}")


def _claude_put(patch, kind, scope, win, group=""):
    slot, inferred_scope = _claude_window_type(kind, group)
    # Routing recognizes normalized aliases. History retains the provider's label
    # only if the original text itself is a valid label.
    scope_label = _claude_scope_label(scope) or inferred_scope
    win["_history_window"] = quota_history_label(kind if kind is not None else group)
    if scope_label:
        try:
            scope_key = _claude_scope(scope_label)
        except AgRouteError:
            if quota_history_label(scope_label) is None:
                raise
            _history_tier(patch, scope_label, slot, win)
            return  # A valid label can exceed the routing scope limit.
        suffix = "5h" if slot == "session_5h" else "weekly"
        scoped_slot = f"{scope_key}-{suffix}"
        # The scoped routing window owns the transcript events retired by a probe.
        win = _history_tier(patch, scope_label, slot, win, route="tiers." + scoped_slot)
        tiers = patch.setdefault("tiers", {})
        # Keep the legacy bare tier alias while reconciling availability by window.
        for key in (scope_key, scoped_slot):
            tiers[key] = _merge_window(tiers.get(key, _empty_window()), win)
    else:
        patch[slot] = _merge_window(patch.get(slot, _empty_window()), win)


def _claude_evidence(item, timestamp=None, event_id=None):
    win = _extract_window_dict(item, "claude limit")
    status = item.get("status")
    if status in ("rejected", "rate_limited", "exhausted", 429) or item.get("rate_limited") is True:
        win["status"] = "rejected"
    elif status in ("allowed", "accepted"):
        win["status"] = "allowed"
        if win["used_pct"] is None:
            win["_history_status_reset_at"] = win["reset_at"]
    elif win["used_pct"] is not None:
        win["status"] = "reported"
    if timestamp is not None:
        win["observed_at"] = format_timestamp(parse_timestamp(timestamp, "claude event timestamp"))
    if event_id:
        win["event_id"] = event_id
    return win


def _warn(patch, exc):
    patch.setdefault("warnings", []).append(str(exc))


def _apply_claude_usage_report(report, patch, timestamp=None):
    rl = report.get("rate_limits")
    if not isinstance(rl, dict) or not isinstance(rl.get("limits"), list):
        return False
    changed = False
    for index, item in enumerate(rl["limits"]):
        try:
            table(item, f"claude limits[{index}]")
            win = _claude_evidence(item, timestamp)
            if "status" not in win:
                raise AgRouteError(f"claude limits[{index}]: no recognized availability or percentage")
            _claude_put(patch, item.get("kind"), item.get("scope"), win, item.get("group"))
            changed = True
        except (AgRouteError, TypeError, ValueError) as exc:
            _warn(patch, f"claude limits[{index}] skipped: {exc}")
    if changed and not patch.get("warnings"):
        patch[_HISTORY_COMPLETE] = QuotaCoverage()
    return changed


def _apply_claude_event(obj, patch):
    rli = obj.get("rate_limit_info", obj.get("rateLimitInfo", obj))
    if not isinstance(rli, dict):
        _warn(patch, "claude rate-limit event skipped: unrecognized payload")
        return False
    timestamp = obj.get("timestamp", rli.get("timestamp"))
    event_id = hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    changed = False
    entries = []
    kind = rli.get("rate_limit_type", rli.get("rateLimitType", rli.get("window")))
    if kind is not None:
        entries.append((kind, rli))
    elif rli.get("status") in ("rejected", "rate_limited", "exhausted", "allowed", "accepted", 429):
        # Credit/entitlement rejection without a quota window is agent-wide.
        try:
            win = _claude_evidence(rli, timestamp, event_id)
            scope = _claude_scope(rli.get("scope"))
            if scope:
                scoped = patch.setdefault("scope_availability", {})
                scoped[scope] = _merge_window(scoped.get(scope, _empty_window()), win)
            else:
                patch["availability"] = _merge_window(patch.get("availability", _empty_window()), win)
            changed = True
        except (AgRouteError, TypeError, ValueError) as exc:
            _warn(patch, f"claude rate-limit event skipped: {exc}")
    unified = rli.get("unifiedWindows")
    if isinstance(unified, dict):
        entries.extend(unified.items())
    for entry_kind, item in entries:
        try:
            table(item, "claude rate-limit window")
            win = _claude_evidence(item, timestamp, event_id)
            if "status" not in win:
                continue
            _claude_put(patch, entry_kind, item.get("scope", rli.get("scope")), win)
            changed = True
        except (AgRouteError, TypeError, ValueError) as exc:
            _warn(patch, f"claude rate-limit window skipped: {exc}")
    return changed


def _apply_agy_status_line(obj: dict, patch: dict) -> bool:
    """Normalize an Antigravity `statusLine` JSON payload (`plan_tier` and/or `quota`)."""
    raw_plan = obj.get("plan_tier")
    if isinstance(raw_plan, str) and raw_plan.strip():
        from .config import reported_plan_slug
        canonical = reported_plan_slug("agy", raw_plan)
        if canonical is not None:
            patch["detected_plan"] = canonical
            patch["_history_plan"] = quota_history_label(raw_plan)
    quota_obj = obj.get("quota")
    if not isinstance(quota_obj, dict) or not quota_obj:
        return False
    changed = False
    saw_valid = False
    complete = True
    tiers = patch.setdefault("tiers", {})
    for raw_bid, bkt in quota_obj.items():
        bid = str(raw_bid or "").strip().lower()
        if not bid:
            complete = False
            continue
        if not isinstance(bkt, dict):
            complete = False
            err = f"agy.quota.{bid}: malformed bucket entry"
            _warn(patch, f"agy statusLine bucket {bid} skipped: {err}")
            if _routing_tier(bid):
                tiers[bid] = {"used_pct": None, "reset_at": None, "status": "invalid", "error": err}
            changed = True
            continue
        if all(bkt.get(k) is None for k in _WINDOW_RAW_KEYS):
            complete = False
            continue
        try:
            if "remaining_fraction" in bkt and bkt["remaining_fraction"] is not None:
                frac = float(bkt["remaining_fraction"])
                percentage(frac * 100.0, f"agy.quota.{bid}.remaining_fraction")
                used_pct = round((1.0 - frac) * 100.0, 6)
                reset_raw = bkt.get("reset_at", bkt.get("resets_at", bkt.get("resetsAt", bkt.get("reset_time"))))
                reset_at = (
                    format_timestamp(parse_timestamp(reset_raw, f"agy.quota.{bid}.reset_time"))
                    if reset_raw is not None
                    else None
                )
                win = {"used_pct": used_pct, "reset_at": reset_at}
                win["_history_used_pct"] = _history_used_pct(frac, fraction=True)
                if (minutes := _extract_window_minutes(bkt, f"agy.quota.{bid}")) is not None:
                    win["window_minutes"] = minutes
                for key in ("observed_at", "measured_at"):
                    if bkt.get(key) is not None:
                        win[key] = format_timestamp(parse_timestamp(bkt[key], f"agy.quota.{bid}.{key}"))
            else:
                win = _extract_window_dict(bkt, f"agy.quota.{bid}")
            win = _normalize_agy_window(win, f"agy.quota.{bid}")
        except (AgRouteError, TypeError, ValueError) as exc:
            complete = False
            _warn(patch, f"agy statusLine bucket {bid} skipped: {exc}")
            if _routing_tier(bid):
                tiers[bid] = {"used_pct": None, "reset_at": None, "status": "invalid", "error": str(exc)}
            changed = True
            continue
        if win["used_pct"] is None and win["reset_at"] is None and win.get("status") != "not_started":
            complete = False
            continue
        changed = True
        saw_valid = True
        win["_history_source"] = "status_line"
        pool, slot = _bucket_identity(raw_bid)
        win["_history_window"] = quota_history_label(bkt.get("window"))
        win = _history_tier(patch, pool, slot or _agy_window_slot(str(bkt.get("window")).lower()), win)
        if _routing_tier(bid):
            tiers[bid] = win
        if bid == "gemini-5h":
            patch["session_5h"] = win
        elif bid == "gemini-weekly":
            patch["weekly_7d"] = win
        elif "argon" in bid:
            tiers["argon"] = win
            if bid.endswith("-5h"):
                tiers["argon-5h"] = win
            else:
                tiers["argon-weekly"] = win
    if saw_valid:
        patch.setdefault("rate_limited", False)
        if complete:
            patch[COMPLETE_REPORT] = True
    return changed


def _extract_claude_detected_plan(obj: dict) -> str | None:
    """The plan of `claude auth status`. It is free only for a claude.ai login that names no other plan."""
    from .config import FREE_PLAN, OTHER_PLAN, reported_plan_slug

    plans = [reported_plan_slug("claude", obj.get(key)) for key in ("planTier", "subscriptionType")]
    plans = [plan for plan in plans if plan is not None]
    for plan in plans:
        if plan not in (FREE_PLAN, OTHER_PLAN):
            return plan
    method = obj.get("authMethod")
    if isinstance(method, str) and method not in ("claude.ai", "none", ""):
        return OTHER_PLAN
    if OTHER_PLAN in plans:
        return OTHER_PLAN
    return FREE_PLAN if plans and method == "claude.ai" else None


def _claude_plan_report(obj):
    from .config import reported_plan_slug

    detected = _extract_claude_detected_plan(obj)
    if detected is None:
        return {}
    report = {"detected_plan": detected}
    for key in ("planTier", "subscriptionType"):
        value = obj.get(key)
        if reported_plan_slug("claude", value) == detected:
            report["_history_plan"] = quota_history_label(value)
            break
    return report


_AUTH_ERROR_PHRASES = (
    "failed to authenticate",
    "authentication_failed",
    "authentication_error",
    "login reached its time limit",
    "oauth token has expired",
    "not logged in",
    "claude auth login",
    "please run /login",
    "invalid bearer token",
    "invalid api key",
)

_TEXT_EXPIRED_PHRASES = (
    "login: expired",
    "login:expired",
    "expired — log in again",
    "expired - log in again",
    "login reached its time limit",
    "oauth token has expired",
)

_TEXT_AUTH_PHRASES = (
    "not logged in",
    "notloggedin",
    "failed to authenticate",
    "authentication_failed",
    "authentication_error",
    "claude auth login",
    "please run /login",
)

_CLAUDE_NO_RATE_LIMITS = "Claude /usage returned usage_report.rate_limits: null (no subscription quota windows)"
_CLAUDE_BILLING_RE = re.compile(
    r"^(?:(?:api )?error:\s*)?(?:"
    r"claude code can(?:not|['’]t) use your claude subscription|"
    r"(?:a )?payment is past[ -]due|"
    r"(?:your )?(?:claude )?subscription (?:is |has been )?(?:past[ -]due|stopped|inactive|canceled|cancelled|expired)|"
    r"pay or renew at https://claude\.ai/settings/billing"
    r")\b",
    re.IGNORECASE,
)
_CLAUDE_CLI_REFUSAL_RE = re.compile(
    r"^claude code can(?:not|['’]t) use your claude subscription, usually because a payment is past due "
    r"· pay or renew at https://claude\.ai/settings/billing\b",
    re.IGNORECASE,
)
_RATE_LIMIT_PHRASES = (
    "rate limit reached", "rate limit exceeded", "quota exceeded", "usage limit reached",
    "rate_limit_error", "too many requests", "http 429",
)


def _claude_billing_refusal(raw_text: str, *, payment_required=False) -> dict | None:
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if _CLAUDE_BILLING_RE.match(line):
            return {**_empty_window(), "status": "rejected", "error": line[:1024].rstrip()}
    if payment_required:
        return {
            **_empty_window(),
            "status": "rejected",
            "error": "Claude payment required. Check https://claude.ai/settings/billing.",
        }
    return None


def _extract_claude_error_text(obj: dict) -> str:
    parts: list[str] = []
    for key in ("result", "error", "reason", "status_message", "detail"):
        val = obj.get(key)
        if key == "error" and isinstance(val, dict):
            val = val.get("message")
        if isinstance(val, str) and val:
            parts.append(val)
    msg = obj.get("message")
    if isinstance(msg, str) and msg:
        parts.append(msg)
    elif isinstance(msg, dict):
        if isinstance(msg.get("error"), str) and msg["error"]:
            parts.append(msg["error"])
        content = msg.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
    return "\n".join(parts)


def _make_claude_auth_patch(raw_text: str) -> dict:
    lower = raw_text.lower()
    if any(tok in lower for tok in ("expired", "time limit", "again")):
        return {
            "status": "expired",
            "error": "Claude login expired; run 'claude auth login' to sign in again",
        }
    return {
        "status": "logged_out",
        "error": "Claude is not logged in; run 'claude auth login' to authenticate",
    }


def _claude_auth_status_from_obj(obj: dict, *, raw_text: str = "", now_dt=None) -> dict | None:
    if obj.get("loggedIn") is False or obj.get("authMethod") == "none":
        expired = bool(obj.get("loginEnded"))
        if not expired and obj.get("loginExpiresAt") is not None:
            if now_dt is not None:
                try:
                    expired = now_dt >= parse_timestamp(obj["loginExpiresAt"], "loginExpiresAt")
                except AgRouteError:
                    expired = True
            else:
                expired = True
        if not expired and "expired" in (raw_text or json.dumps(obj)).lower():
            expired = True
        if expired:
            return {
                "status": "expired",
                "error": "Claude login expired; run 'claude auth login' to sign in again",
            }
        return {
            "status": "logged_out",
            "error": "Claude is not logged in; run 'claude auth login' to authenticate",
        }
    if obj.get("loggedIn") is True and obj.get("loginExpiresAt") is not None and now_dt is not None:
        try:
            if now_dt >= parse_timestamp(obj["loginExpiresAt"], "loginExpiresAt"):
                return {
                    "status": "expired",
                    "error": "Claude login expired; run 'claude auth login' to sign in again",
                }
        except AgRouteError:
            pass
    return None


def _parse_json_events(raw_text, patch, *, agent=None, now_dt=None, claude_logged_in=False):
    """Return None for plain text and whether recognized evidence was found for JSON."""
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    values = []
    plain_lines = []
    try:
        values.append(json.loads(raw_text))
    except ValueError:
        for line in lines:
            try:
                values.append(json.loads(line))
            except ValueError:
                # Some native logs prefix their JSON records with a log label.
                for start in re.finditer(r"[\[{]", line):
                    try:
                        values.append(json.loads(line[start.start():]))
                        break
                    except ValueError:
                        continue
                else:
                    plain_lines.append(line)
        if not values:
            return None
    parsed_objects = []
    for value in values:
        if isinstance(value, dict):
            parsed_objects.append(value)
        elif isinstance(value, list):
            parsed_objects.extend(item for item in value if isinstance(item, dict))

    return _parse_json_objects(parsed_objects, patch, plain_lines=plain_lines, agent=agent, now_dt=now_dt,
                               claude_logged_in=claude_logged_in)


def _parse_json_objects(parsed_objects, patch, *, plain_lines=(), agent=None, now_dt=None, claude_logged_in=False):
    """Normalize decoded events for both live discovery and historical import."""
    changed = False
    saw_api_key_none = False
    served_by_anthropic_false = False
    saw_usage_local_command = False
    saw_estimated_cost = False
    saw_usage_report = False
    last_observed = None
    has_untimed_null = False
    latest_timed_null = None

    for obj in parsed_objects:
        report = obj.get("usage_report")
        if isinstance(report, dict):
            saw_usage_report = True
        if obj.get("apiKeySource") == "none":
            saw_api_key_none = True
        if obj.get("served_by_anthropic") is False:
            served_by_anthropic_false = True
        lcr = obj.get("local_command_run")
        if (
            obj.get("local_command") == "usage"
            or (isinstance(lcr, dict) and lcr.get("command") == "usage")
            or (obj.get("subtype") == "local_command_run" and obj.get("command") == "usage")
        ):
            saw_usage_local_command = True
        if isinstance(obj.get("result"), str) and "estimated cost:" in obj["result"].lower():
            saw_estimated_cost = True

        event_patch = {}
        recognized = _parse_json_object(obj, event_patch, agent=agent, now_dt=now_dt)
        if agent == "codex":
            _normalize_codex_limit(event_patch)
        if event_patch.get("logged_in") is True and "auth" not in event_patch:
            patch["logged_in"] = True
        changed = recognized or changed
        observed = obj.get("timestamp", obj.get("updated_at"))
        if observed is not None:
            observed = format_timestamp(parse_timestamp(observed, "usage event timestamp"))
            last_observed = observed
        known_at = patch.get("plan_reported_at")
        if (event_patch.get("detected_plan") or "_history_plan" in event_patch) and not (
            observed and known_at and parse_timestamp(observed) < parse_timestamp(known_at)
        ):
            from .config import newer_plan
            if event_patch.get("detected_plan"):
                patch["detected_plan"] = newer_plan(patch.get("detected_plan"), event_patch["detected_plan"])
            patch["plan_reported_at"] = observed
            if "_history_plan" in event_patch:
                patch["_history_plan"] = event_patch["_history_plan"]
            else:
                patch.pop("_history_plan", None)
        if observed is not None:
            if recognized:
                for _, win in _patch_windows(event_patch, include_history=True):
                    win.setdefault("observed_at", observed)
                    if win.get("used_pct") is not None:
                        win.setdefault("measured_at", win["observed_at"])
        if (
            agent == "claude"
            and isinstance(report, dict)
            and "rate_limits" in report
            and report["rate_limits"] is None
        ):
            if observed is None:
                has_untimed_null = True
            else:
                null_time = parse_timestamp(observed)
                if latest_timed_null is None or null_time > latest_timed_null:
                    latest_timed_null = null_time
        for key, win in _patch_windows(event_patch, include_history=True):
            _put_window(patch, key, _merge_window(_get_window(patch, key), win))
        if "auth" in event_patch:
            auth_entry = deepcopy(event_patch["auth"])
            if observed is not None:
                auth_entry.setdefault("observed_at", observed)
            prev_auth = patch.get("auth")
            if (
                not isinstance(prev_auth, dict)
                or not prev_auth.get("observed_at")
                or (
                    auth_entry.get("observed_at")
                    and parse_timestamp(auth_entry["observed_at"]) >= parse_timestamp(prev_auth["observed_at"])
                )
            ):
                patch["auth"] = auth_entry
            patch.pop("logged_in", None)
        elif recognized and isinstance(patch.get("auth"), dict):
            has_valid_evidence = event_patch.get("rate_limited") is False or any(
                win.get("used_pct") is not None or win.get("status") == "allowed"
                for _, win in _patch_windows(event_patch)
            )
            if has_valid_evidence and (
                observed is None
                or not patch["auth"].get("observed_at")
                or parse_timestamp(observed) >= parse_timestamp(patch["auth"]["observed_at"])
            ):
                patch.pop("auth", None)
        if "rate_limited" in event_patch or "cooldown_until" in event_patch:
            # Only the object supplying global availability owns its clock.
            # A later unrelated result cannot renew the earlier observation.
            for key in ("rate_limited", "cooldown_until"):
                if key in event_patch:
                    patch[key] = event_patch[key]
            if observed is not None:
                patch["updated_at"] = observed
            else:
                patch.pop("updated_at", None)
        if event_patch.get("warnings"):
            patch.setdefault("warnings", []).extend(event_patch["warnings"])
        if event_patch.get(COMPLETE_REPORT):
            patch[COMPLETE_REPORT] = True
        _take_history_completeness(patch, event_patch, observed)

    if agent == "claude" and not patch.get("availability", {}).get("error"):
        refusal = _claude_billing_refusal("\n".join(plain_lines))
        if refusal:
            patch["availability"] = refusal
            changed = True
    valid_at = _claude_access_evidence_time(patch) if agent == "claude" else None
    if (
        (has_untimed_null or latest_timed_null is not None)
        and not patch.get("auth")
        and not patch.get("rate_limited")
        and not any(win.get("status") == "rejected" for _, win in _patch_windows(patch))
        and not (
            not has_untimed_null and valid_at and latest_timed_null is not None
            and parse_timestamp(valid_at) > latest_timed_null
        )
    ):
        missing_limits = {**_empty_window(), "status": "invalid", "error": _CLAUDE_NO_RATE_LIMITS}
        if not has_untimed_null and latest_timed_null is not None:
            missing_limits["observed_at"] = format_timestamp(latest_timed_null)
        patch["availability"] = missing_limits
        changed = True

    if (
        not changed
        and not claude_logged_in
        and not saw_usage_report
        and not served_by_anthropic_false
        and saw_api_key_none
        and saw_usage_local_command
        and saw_estimated_cost
    ):
        auth_entry = {
            "status": "logged_out",
            "error": "Claude is not logged in (or login expired); run 'claude auth login' to authenticate",
        }
        if last_observed is not None:
            auth_entry["observed_at"] = last_observed
        patch["auth"] = auth_entry
        changed = True
    return changed


def _add_codex_pool(patch, tiers, raw_pool, lid, limits):
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(raw_pool).strip().lower()).strip("-_") or str(lid).strip().lower()
    for window, suffix in (("session_5h", "-5h"), ("weekly_7d", "-weekly")):
        if window not in limits:
            continue
        win = _history_tier(patch, raw_pool, window, limits[window])
        if not _routing_tier(slug):
            continue
        # The aliases supply routing evidence only. Never truncate a slug
        # to fit a suffix, since that could select a different pool.
        if len(slug + suffix) <= 64:
            tiers[slug + suffix] = win
        if window == "weekly_7d":
            tiers[slug] = win
        else:
            tiers.setdefault(slug, win)


def _parse_json_object(obj, patch, *, agent=None, now_dt=None):
    """Normalize one external event before combining independent observations."""
    changed = False
    effective_now = now_dt
    if effective_now is None and obj.get("timestamp") is not None:
        try:
            effective_now = parse_timestamp(obj["timestamp"], "usage event timestamp")
        except AgRouteError:
            effective_now = None
    auth_obj_patch = _claude_auth_status_from_obj(obj, now_dt=effective_now)
    if auth_obj_patch is not None:
        patch["auth"] = auth_obj_patch
        changed = True
    elif obj.get("loggedIn") is True:
        patch["logged_in"] = True

    if _apply_rate_limits_dict(obj, patch, "usage object"):
        changed = True
    if "rate_limits" in obj and isinstance(obj["rate_limits"], dict):
        if _apply_rate_limits_dict(obj["rate_limits"], patch, "rate_limits"):
            changed = True
    if "rateLimits" in obj and isinstance(obj["rateLimits"], dict):
        if _apply_rate_limits_dict(obj["rateLimits"], patch, "rateLimits"):
            changed = True
    rpc_res = obj.get("result")
    if isinstance(rpc_res, dict):
        allowed = rpc_res.get("ordinaryUsageAllowed")
        limits = rpc_res.get("rateLimits")
        if isinstance(limits, dict):
            if _apply_rate_limits_dict(limits, patch, "result.rateLimits"):
                changed = True
        by_id = rpc_res.get("rateLimitsByLimitId")
        if isinstance(by_id, dict):
            tiers = patch.setdefault("tiers", {})
            paired = set(patch[_HISTORY_COMPLETE].only or ()) if _HISTORY_COMPLETE in patch else set()
            sparse = set()
            for lid, lobj in by_id.items():
                if not isinstance(lobj, dict):
                    continue
                raw_pool = "shared" if lid == "codex" else lobj.get("normalModelSlug") or lobj.get("limitName") or lid
                if pool := quota_history_label(raw_pool):
                    if "primary" in lobj and "secondary" in lobj and _complete_limit_slots(lobj, allow_empty=True):
                        paired.add(pool)
                    else:
                        sparse.add(pool)
                if lid == "codex":
                    if _apply_rate_limits_dict(lobj, patch, "result.rateLimitsByLimitId.codex"):
                        changed = True
                    continue
                sub_patch: dict = {}
                if _apply_rate_limits_dict(lobj, sub_patch, f"result.rateLimitsByLimitId.{lid}"):
                    _add_codex_pool(patch, tiers, raw_pool, lid, sub_patch)
                    changed = True
            # An intact RPC lists all pools, but each pool may still omit a
            # slot. Only an explicit pair can retire a present pool's window.
            if agent == "codex":
                if "codex" in by_id and all(_complete_limit_slots(item) for item in by_id.values()):
                    patch[_HISTORY_COMPLETE] = QuotaCoverage(exclude=tuple(sparse - paired))
                elif paired:
                    patch[_HISTORY_COMPLETE] = QuotaCoverage(only=tuple(paired))
        if agent == "codex" and isinstance(allowed, bool) and isinstance(limits, dict):
            patch["availability"] = _codex_availability(not allowed)
            changed = True
            accounts = [limits]
            if isinstance(by_id, dict) and "codex" in by_id:
                accounts.append(by_id["codex"])
            weekly = patch.get("weekly_7d", {})
            if "session_5h" not in patch and all(_codex_weekly_only(account, weekly) for account in accounts):
                # Date the explicit absence so an older rollout cannot put
                # the retired session back after the account probe.
                patch["session_5h"] = {**_empty_window(), "status": "reported"}
            elif "session_5h" not in patch and any(
                isinstance(account, dict) and isinstance(account.get("primary"), dict) for account in accounts
            ):
                # A weekly primary with ambiguous or conflicting evidence
                # cannot prove a shared omission. Other pools still can.
                if coverage := patch.get(_HISTORY_COMPLETE):
                    patch[_HISTORY_COMPLETE] = QuotaCoverage(coverage.only, (*coverage.exclude, "shared"))
    cmd_obj = obj.get("command")
    handled_agy_cmd = False
    if isinstance(cmd_obj, dict) and cmd_obj.get("name") == "usage" and isinstance(cmd_obj.get("data"), dict):
        if _apply_agy_usage_command(cmd_obj["data"], patch, successful=obj.get("status") == "SUCCESS"):
            changed = True
            handled_agy_cmd = True
    if not handled_agy_cmd and isinstance(obj.get("response"), str) and obj["response"].strip():
        if _apply_agy_usage_response(obj["response"], patch, successful=obj.get("status") == "SUCCESS"):
            changed = True
    if _apply_agy_status_line(obj, patch):
        changed = True
    if agent == "claude":
        patch.update(_claude_plan_report(obj))
    usage_rep = obj.get("usage_report")
    if isinstance(usage_rep, dict):
        if _apply_claude_usage_report(usage_rep, patch, obj.get("timestamp")):
            changed = True
    payload = obj.get("payload")
    if isinstance(payload, dict):
        if "rate_limits" in payload and isinstance(payload["rate_limits"], dict):
            if _apply_rate_limits_dict(payload["rate_limits"], patch, "payload.rate_limits"):
                changed = True
        info = payload.get("info")
        if isinstance(info, dict) and isinstance(info.get("rate_limits"), dict):
            if _apply_rate_limits_dict(info["rate_limits"], patch, "payload.info.rate_limits"):
                changed = True
    if obj.get("type") == "rate_limit_event" or "rate_limit_info" in obj or "rateLimitInfo" in obj:
        if _apply_claude_event(obj, patch):
            changed = True
    event_type = obj.get("type")
    is_error = obj.get("is_error") is True
    message = obj.get("message")
    error_envelope = (
        event_type == "error" or is_error or obj.get("error") or obj.get("isApiErrorMessage") is True
        or obj.get("api_error_status") == 402
        or (isinstance(message, dict) and (message.get("model") == "<synthetic>" or message.get("error")))
    )
    error_text = _extract_claude_error_text(obj)
    if agent == "claude" and (
        error_envelope or (event_type == "assistant" and _CLAUDE_CLI_REFUSAL_RE.match(error_text.strip()))
    ):
        refusal = _claude_billing_refusal(
            error_text,
            payment_required=(obj.get("api_error_status") == 402 or obj.get("error") in ("billing_error", "payment_required")),
        )
        if refusal:
            patch["availability"] = refusal
            return True
    if (
        agent == "claude" and event_type == "result" and obj.get("local_command") == "usage"
        and not is_error and "usage_report" not in obj and isinstance(obj.get("result"), str)
    ):
        changed = _parse_text_usage(obj["result"], patch, agent="claude") or changed
    if event_type == "assistant" and obj.get("error") in (
        "authentication_failed",
        "authentication_error",
        "unauthorized",
    ):
        patch["auth"] = _make_claude_auth_patch(_extract_claude_error_text(obj))
        changed = True
    if event_type == "result" and is_error:
        err_text = error_text.lower()
        if (
            obj.get("api_error_status") == 401
            or obj.get("error") in ("authentication_failed", "authentication_error", "unauthorized")
            or any(phrase in err_text for phrase in _AUTH_ERROR_PHRASES)
        ):
            patch["auth"] = _make_claude_auth_patch(err_text)
            changed = True
        elif (
            obj.get("api_error_status") == 429
            or obj.get("terminal_reason") == "rate_limit"
            or any(phrase in err_text for phrase in _RATE_LIMIT_PHRASES)
            or _HIT_LIMIT_RE.search(err_text)
        ):
            patch["rate_limited"] = True
            changed = True
        elif agent == "claude" and not any(
            win.get("status") == "rejected" for _, win in _patch_windows(patch)
        ):
            raise AgRouteError(f"usage ingest: Claude command failed: {error_text or 'unrecognized terminal error'}")
    if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
        res_obj = obj["result"]
        if res_obj.get("status") == "RATE_LIMITED":
            patch["rate_limited"] = True
            changed = True
    return changed


_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(used|remaining)?", re.IGNORECASE)
_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.+-]+Z?|\d{10}(?:\.\d+)?)",
    re.IGNORECASE,
)
_CLAUDE_LIMIT_RE = re.compile(r"Claude AI usage limit reached\|(\d+)", re.IGNORECASE)
_HIT_LIMIT_RE = re.compile(r"\bhit\s+your\b.{0,40}\blimit\b", re.IGNORECASE)
_TIER_LINE_RE = re.compile(
    r"(?:tier\s+([a-z0-9._+-]+)(?=\s|[:·|])|(?:current\s+week|weekly|limit|quota)\s*\(\s*([a-z0-9._+-]+)\s*\)"
    r"|^\s*([a-z0-9._+-]+)\s*:\s*\d)",
    re.IGNORECASE,
)
_CLAUDE_QUOTA_LINE_RE = re.compile(
    r"^(?:(?:current\s+(?:session|week)|session(?:_5h| limit)|weekly(?:_7d)?|"
    r"5h|5-hour|7d|7-day|primary|secondary|limit|quota)"
    r"(?:\s+(?:limit|usage))?(?:\s*\([^\n)]+\))?|tier\s+[a-z0-9._+-]+|[a-z0-9._+-]+(?=\s*:))"
    r"\s*[:·|]?\s*\d+(?:\.\d+)?\s*%(?:\s*(?:used|remaining)\b|(?=\s*(?:$|\(?resets?\b)))",
    re.IGNORECASE,
)


def _parse_text_usage(raw_text, patch, *, agent=None):
    if agent == "claude" and (refusal := _claude_billing_refusal(raw_text)):
        patch["availability"] = refusal
        return True
    if _apply_agy_usage_response(raw_text, patch, successful=False):
        return True
    changed = False
    claude_match = _CLAUDE_LIMIT_RE.search(raw_text)
    if claude_match:
        epoch = int(claude_match.group(1))
        iso = format_timestamp(parse_timestamp(epoch, "claude usage limit epoch"))
        patch["rate_limited"] = True
        patch["cooldown_until"] = iso
        changed = True

    expired_err = (
        "Claude login expired; run 'claude auth login' to sign in again"
        if agent in (None, "claude")
        else f"{agent} login expired; authenticate and retry"
    )
    logged_out_err = (
        "Claude is not logged in; run 'claude auth login' to authenticate"
        if agent in (None, "claude")
        else f"{agent} is not logged in; authenticate and retry"
    )

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if any(phrase in lower for phrase in _TEXT_EXPIRED_PHRASES):
            patch["auth"] = {
                "status": "expired",
                "error": expired_err,
            }
            changed = True
            continue
        if any(phrase in lower for phrase in _TEXT_AUTH_PHRASES):
            if any(tok in lower for tok in ("expired", "time limit", "again")):
                patch["auth"] = {
                    "status": "expired",
                    "error": expired_err,
                }
            else:
                patch.setdefault(
                    "auth",
                    {
                        "status": "logged_out",
                        "error": logged_out_err,
                    },
                )
            changed = True
            continue
        reset_match = _RESET_RE.search(line)
        reset_iso = (
            format_timestamp(parse_timestamp(reset_match.group(1), "text reset_at"))
            if reset_match
            else None
        )
        if (
            any(phrase in lower for phrase in _RATE_LIMIT_PHRASES)
            or _HIT_LIMIT_RE.search(lower)
        ):
            patch["rate_limited"] = True
            if reset_iso is not None:
                patch["cooldown_until"] = reset_iso
            changed = True

        if agent == "claude" and not _CLAUDE_QUOTA_LINE_RE.match(line):
            continue
        pct_match = _PCT_RE.search(line)
        if not pct_match:
            continue
        val = percentage(float(pct_match.group(1)), "text percentage")
        direction = (pct_match.group(2) or "used").lower()
        used_pct = 100.0 - val if direction == "remaining" else val
        win = {"used_pct": used_pct, "reset_at": reset_iso}
        if direction == "remaining":
            win["_history_used_pct"] = _history_used_pct(val)

        # Check model tier lines first (e.g. "Current week (Opus): 80% used", "tier pro: 75% used", or "pro: 97% used")
        tier_match = _TIER_LINE_RE.search(line)
        if tier_match:
            reported_tier = tier_match.group(1) or tier_match.group(2) or tier_match.group(3)
            tier_token = reported_tier.lower()
            if tier_token and tier_token not in (
                "all",
                "session",
                "session_5h",
                "5h",
                "5-hour",
                "7d",
                "7-day",
                "weekly",
                "weekly_7d",
                "primary",
                "secondary",
                "limit",
                "quota",
            ):
                pool, slot = _bucket_identity(reported_tier)
                if slot is None and ("current week" in lower or "weekly" in lower):
                    slot = "weekly_7d"
                win = _history_tier(patch, pool, slot, win)
                if _routing_tier(tier_token):
                    patch.setdefault("tiers", {})[tier_token] = win
                changed = True
                continue

        if any(tok in lower for tok in ("5h", "5-hour", "current session", "session_5h", "session limit", "primary")):
            patch["session_5h"] = win
            changed = True
        elif any(tok in lower for tok in ("7d", "7-day", "weekly", "current week", "weekly_7d", "secondary")):
            patch["weekly_7d"] = win
            changed = True
    return changed


# The host's own sentence, directly after the labels it is reported under. A quote elsewhere is worker text.
_AGY_THIRD_PARTY_REFUSAL_RE = re.compile(
    r"(?:error:|HTTP 429:)?\s*(?:RESOURCE_EXHAUSTED \(code 429\):)?\s*Third-party quota reached\."
    r"(?:.*?\bResets in (?P<left>(?:\d+(?:\.\d+)?(?:ms|[dhms])\s*)+))?",
    re.IGNORECASE | re.DOTALL,
)
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|[dhms])", re.IGNORECASE)
_DURATION_UNITS = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds", "ms": "milliseconds"}


def _split_agy_third_party_refusal(raw_text, now_dt):
    """Return `((tier, window) or None, other_text)` for the third-party quota refusals in `raw_text`.

    Records are read in order: a later refusal replaces an earlier one and a later successful `result`
    clears it. `other_text` is the input without the refusals, which say nothing about other models.
    """
    try:
        json.loads(raw_text)
        records = [raw_text]
    except ValueError:
        records = raw_text.split("\n")
    refusal, others = None, []
    for record in records:
        error = record.strip()
        try:
            value = json.loads(error.removeprefix("AGY_ERROR:"))
        except ValueError:
            value = None
        if isinstance(value, dict):
            result = value.get("result") if value.get("event") == "result" else None
            status = result.get("status") if isinstance(result, dict) else None
            if status == "SUCCESS":
                refusal = None
            error = result.get("error") if status == "ERROR" else value.get("short_error")
        match = _AGY_THIRD_PARTY_REFUSAL_RE.match(error) if isinstance(error, str) else None
        if match:
            refusal = _agy_third_party_window(match["left"], now_dt)
        else:
            others.append(record)
    return refusal, "\n".join(others)


def _agy_third_party_window(left, now_dt):
    """Return `(tier, window)`. The refusal names no window, so over five hours, or no time, means weekly."""
    window = {**_empty_window(), "status": "rejected"}
    try:
        parts = _DURATION_PART_RE.findall(left or "")
        duration = sum((timedelta(**{_DURATION_UNITS[unit.lower()]: float(n)}) for n, unit in parts), timedelta())
        reset = (now_dt or _now_utc()) + duration
    except OverflowError:  # no date can hold it
        parts = []
    if not parts:
        return "3p-weekly", window
    window["reset_at"] = format_timestamp(reset)
    return ("3p-5h" if duration <= timedelta(hours=5) else "3p-weekly"), window


def parse_native_usage(agent, raw_text, *, tier=None, now=None, claude_logged_in=False):
    agent_id(agent, "agent")
    if tier is not None:
        tier = text(tier, "tier", label=True, max_length=64)
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise AgRouteError("usage ingest: input text is empty")
    now_dt = _now_utc(now) if now is not None else None
    patch = {}
    refusal = None
    if agent == "agy":
        refusal, raw_text = _split_agy_third_party_refusal(raw_text, now_dt)
    recognized = _parse_json_events(raw_text, patch, agent=agent, now_dt=now_dt, claude_logged_in=claude_logged_in)
    if recognized is None:
        recognized = _parse_text_usage(raw_text, patch, agent=agent)
    if refusal:
        refused_tier, window = refusal
        patch.setdefault("tiers", {})[tier or refused_tier] = window
        recognized = True
    if not recognized:
        exc = AgRouteError(f"usage ingest: no recognizable native usage or rate-limit data found for '{agent}'")
        exc.plan_report = patch
        raise exc
    availability = patch.get("availability", {})
    if agent == "claude" and availability.get("status") == "invalid":
        message = f"usage ingest: {availability['error']}"
        raise (AgRouteNoQuotaWindowsError if availability["error"] == _CLAUDE_NO_RATE_LIMITS else AgRouteError)(message)
    if agent == "claude" and availability.get("status") == "rejected" and availability.get("error"):
        patch.pop("rate_limited", None)
        patch.pop("cooldown_until", None)
        return patch
    if tier is not None and not patch.get("auth"):
        rejected_reset = patch.get("cooldown_until")
        scoped_rejected = patch.get("rate_limited") is True
        if not scoped_rejected:
            for slot in ("availability", "weekly_7d", "session_5h"):
                win = patch.get(slot)
                if isinstance(win, dict) and win.get("status") == "rejected":
                    scoped_rejected = True
                    rejected_reset = rejected_reset or win.get("reset_at")
                    if win.get("used_pct") is None:
                        patch.pop(slot, None)
        if scoped_rejected:
            patch.pop("rate_limited", None)
            patch.pop("cooldown_until", None)
            tiers = patch.setdefault("tiers", {})
            tier_win = dict(tiers.get(tier, _empty_window()))
            tier_win["status"] = "rejected"
            tier_win["reset_at"] = rejected_reset or tier_win.get("reset_at")
            tiers[tier] = tier_win
    elif agent == "claude" and patch.get("rate_limited") is True:
        slot = "weekly_7d" if "weekly limit" in raw_text.lower() else "availability"
        win = patch.get(slot, _empty_window())
        win["status"] = "rejected"
        win["reset_at"] = patch.get("cooldown_until") or win["reset_at"]
        patch[slot] = win
        patch.pop("rate_limited", None)
        patch.pop("cooldown_until", None)
    return patch


def apply_usage_patch(config, agent, patch, *, source="ingest", now=None, pending_refresh=None, refresh_tokens=False):
    agent_id(agent, "agent")
    now_dt = _now_utc(now)
    sweep_at = None
    # Only explicit usage commands sweep. TUI probes already have a separate background worker.
    if (source in ("set", "ingest") or refresh_tokens) and any(
        win.get("used_pct") is not None for _, win in _patch_windows(patch)
    ):
        from .calibration import refresh_calibration_tokens

        sweep_at = refresh_calibration_tokens(config, agent, now_dt)
    with _usage_update(config, now_dt, pending_refresh, agent, probed=source == "probe") as store:
        # Retain expired raw scopes as refresh obligations. Evaluation alone
        # clears them; a partial report must not forget an unrefreshed scope.
        current = deepcopy(store["agents"][agent])
        # Freeze genuine legacy clocks before a partial report advances the
        # snapshot timestamp. Old sibling scopes must keep their original age.
        for _, win in _patch_windows(current):
            if _window_has_evidence(win) and current["updated_at"]:
                win.setdefault("observed_at", current["updated_at"])
                if win.get("used_pct") is not None:
                    win.setdefault("measured_at", win["observed_at"])
        if source == "probe":
            # Successful current provider observation can retire already-ended
            # scopes. Unexpired stale scopes still require matching evidence.
            current = effective_agent_state(current, now_dt, project_rejections=False)
        if current["cooldown_until"] and now_dt >= parse_timestamp(current["cooldown_until"]):
            current["rate_limited"], current["cooldown_until"] = False, None
        if patch.get(COMPLETE_REPORT) and source in ("ingest", "probe"):
            # A complete provider report is the agent's whole current quota-window
            # set: windows it omits (e.g. a previous plan's tiers) no longer exist.
            current["tiers"] = {}
            for key in ("session_5h", "weekly_7d"):
                if key not in patch:
                    current[key] = _empty_window()
        if agent == "codex" and ("rate_limited" in patch or "cooldown_until" in patch):
            patch = dict(patch)
            _normalize_codex_limit(patch)
        if source == "ingest":
            patch = _without_replaced(current, patch, config.agents[agent], now_dt)
        accepted = {}
        for key, win in _patch_windows(patch, include_history=True):
            incoming = _validate_window(_without_history_fields(win), key)
            if source in ("ingest", "probe", "set"):
                if incoming.get("used_pct") is not None:
                    if source != "set":
                        incoming.setdefault("status", "reported")
                incoming.setdefault("observed_at", format_timestamp(now_dt))
                if incoming.get("used_pct") is not None:
                    incoming.setdefault("measured_at", incoming["observed_at"])
            previous = _get_window(current, key)
            if _accepted_history_window(previous, incoming):
                accepted[key] = {**incoming, **{k: win[k] for k in _HISTORY_WINDOW_FIELDS if k in win}}
            if not key.startswith("_history_tiers."):
                _put_window(current, key, _merge_window(previous, incoming))
        if agent == "claude":
            probed = {} if source == "probe" else None
            if probed is not None:
                for key, _ in _patch_windows(patch):
                    win = _get_window(current, key)
                    if win.get("reset_at") is None or now_dt < parse_timestamp(win["reset_at"]):
                        _put_window(probed, key, win)
            _reconcile_claude_access(current, probed)
        if "rate_limited" in patch and patch["rate_limited"] is not None:
            current["rate_limited"] = boolean(patch["rate_limited"], "rate_limited")
            if not current["rate_limited"] and "cooldown_until" not in patch:
                current["cooldown_until"] = None
        if "cooldown_until" in patch:
            cd = patch["cooldown_until"]
            current["cooldown_until"] = format_timestamp(parse_timestamp(cd, "cooldown_until")) if cd is not None else None
            if cd is not None and "rate_limited" not in patch:
                current["rate_limited"] = True
        from .config import FREE_PLAN, reported_plan_slug

        reported = reported_plan_slug(agent, patch.get("detected_plan"))
        plan_accepted = True
        if reported is not None:
            seen = patch.get("plan_reported_at") or (_window_time(patch) if source == "ingest" else None)
            seen = min(parse_timestamp(seen), now_dt) if seen else now_dt
            plan_accepted = _take_plan_report(current, reported, format_timestamp(seen), probed=source == "probe")
        elif source == "probe" and current["detected_plan"] == FREE_PLAN and current["plan_reported_at"] is None:
            # The state of an older release: the free plan was known when the state was last updated.
            current["plan_reported_at"] = current["updated_at"] or format_timestamp(now_dt)
        if isinstance(patch.get("auth"), dict) and patch["auth"].get("status"):
            prev_auth = current.get("auth") or {}
            superseded = list(prev_auth.get("superseded_events", []))
            if prev_auth.get("event_id") and prev_auth["event_id"] not in superseded:
                superseded.append(prev_auth["event_id"])
            incoming_auth = dict(patch["auth"])
            incoming_auth.setdefault("observed_at", format_timestamp(now_dt))
            if superseded:
                incoming_auth["superseded_events"] = list(
                    dict.fromkeys(superseded + incoming_auth.get("superseded_events", []))
                )[-256:]
            current["auth"] = _validate_auth(incoming_auth, "auth")
        else:
            has_valid_counters_or_allowed = any(
                win.get("used_pct") is not None or win.get("status") == "allowed"
                for _, win in _patch_windows(patch)
            )
            should_clear_auth = (
                source == "probe"
                or (
                    source in ("ingest", "set")
                    and (
                        has_valid_counters_or_allowed
                        or patch.get("rate_limited") is False
                        or _current_probe_evidence(patch, config.agents[agent], now_dt)
                    )
                )
            )
            if should_clear_auth and source == "ingest" and (current.get("auth") or {}).get("observed_at"):
                patch_times = [
                    win["observed_at"] for _, win in _patch_windows(patch) if win.get("observed_at")
                ]
                if patch.get("updated_at"):
                    patch_times.append(patch["updated_at"])
                if patch.get("plan_reported_at"):
                    patch_times.append(patch["plan_reported_at"])
                if patch_times:
                    newest_patch_ts = max(patch_times, key=parse_timestamp)
                    if parse_timestamp(newest_patch_ts) < parse_timestamp(_order_time(current, current["auth"]["observed_at"])):
                        should_clear_auth = False
            if should_clear_auth:
                prev_auth = current.get("auth") or {}
                superseded = list(prev_auth.get("superseded_events", []))
                if prev_auth.get("event_id"):
                    superseded.append(prev_auth["event_id"])
                superseded.extend(patch.get("_superseded_auth_events", []))
                superseded = list(dict.fromkeys(superseded))[-256:]
                current["auth"] = {"superseded_events": superseded} if superseded else {}
        has_quota_update = bool(list(_patch_windows(patch))) or "rate_limited" in patch or "cooldown_until" in patch
        # Snapshot time describes quota evidence; failures never refresh it.
        if source in ("ingest", "probe", "set"):
            if has_quota_update or "auth" not in patch:
                times = [win["observed_at"] for _, win in _patch_windows(current) if win.get("observed_at")]
                if current["updated_at"]:
                    times.append(current["updated_at"])
                if "rate_limited" in patch or "cooldown_until" in patch:
                    times.append(patch.get("updated_at") or format_timestamp(now_dt))
                current["updated_at"] = max(times, key=parse_timestamp) if times else format_timestamp(now_dt)
        else:
            current["updated_at"] = format_timestamp(now_dt)
        if has_quota_update or "auth" not in patch or current["source"] is None:
            current["source"] = source
        if source == "probe":
            current["probe"].update(attempted_at=format_timestamp(now_dt), succeeded_at=format_timestamp(now_dt),
                                    warnings=patch.get("warnings", []))
            current["probe"].pop("error", None)
            current["probe"].pop("failed_at", None)
            seen_until = _latest(current["seen_until"], current.pop("late_until", None))
            current["seen_until"] = seen_until if seen_until and parse_timestamp(seen_until) > now_dt else None
        _clear_superseded_scoped_refresh_warning(agent, current)
        store["agents"][agent] = current
        history_source = source
        if source == "ingest" and accepted and all(win.get("_history_source") == "status_line" for win in accepted.values()):
            history_source = "status_line"
        history = _quota_history_report(
            config, agent, current, patch, accepted, history_source, now_dt, plan_accepted=plan_accepted,
        )
        if pending_refresh is not None:
            pending_refresh.dirty = True
            pending_refresh.has_updates = True
            pending_refresh.probes.append((agent, patch))
            pending_refresh.cache_agents.add(agent)
            if history is not None:
                pending_refresh.history.append(history)
            return state_for_output(effective_agent_state(current, now_dt))
        write_store(config, store)
        if history is not None:
            record_quota_history(config, (history,), now_dt)
        if source in ("probe", "ingest", "set"):
            _release_reservations_for_patch(config, agent, patch)
            from .calibration import record_usage_calibration_snapshot

            record_usage_calibration_snapshot(config, agent, current, now_dt, sweep_at=sweep_at)
        if source in ("probe", "ingest"):
            _write_shared_probe_cache(agent, current)
        return state_for_output(effective_agent_state(current, now_dt))


def clear_usage(config, agent=None):
    if agent is not None:
        agent_id(agent, "agent")
    with _usage_locked(config):
        store = _read_raw_store(config)
        targets = [agent] if agent is not None else list(registered_agents())
        for name in targets:
            store["agents"][name] = _empty_agent_state()
        write_store(config, store)
        now_dt = _now_utc()
        record_quota_history(config, [
            QuotaReport(name, _agent_login_key(name), None, None, "clear", now_dt) for name in targets
        ], now_dt)
        _clear_reservations(config, targets)
        from .calibration import reset_calibration_snapshots

        reset_calibration_snapshots(config, targets)
        # The shared cache would otherwise repopulate the cleared state on read.
        _clear_shared_probe_cache(targets)
        return state_for_output(store["agents"][agent] if agent is not None else store["agents"])


def _codex_limits_error(error) -> AgRouteError:
    """Only report known reasons. The RPC message can include raw HTTP headers and bodies."""
    code = error.get("code") if isinstance(error, dict) else None
    message = error.get("message") if isinstance(error, dict) else error
    message = message if isinstance(message, str) else ""
    data = error.get("data") if isinstance(error, dict) else None
    data_code = data.get("code") if isinstance(data, dict) else None
    if code == "token_expired" or data_code == "token_expired" or re.search(r"\btoken_expired\b", message, re.I):
        reason = "Codex login expired (token_expired). Login required. Run 'codex login' to sign in again"
        return AgRouteAuthError(f"usage probe: {reason}", auth_reason=reason)

    if type(code) is not int or not -2**31 <= code < 2**31:
        code = None
    status = re.search(r"(?:^|\bHTTP(?: status)?[ :]+|\bstatus(?: code)?[ :]+)([45][0-9]{2})\b", message, re.I)
    number = int(status[1]) if status else code
    if number is not None and 400 <= number < 600:
        reason = f"HTTP {number}"
        with suppress(ValueError):
            reason += " " + HTTPStatus(number).phrase
    else:
        reason = {
            -32700: "parse error", -32600: "invalid request", -32601: "method not found",
            -32602: "invalid params", -32603: "internal error",
        }.get(code, "server error")
        detail = re.search(
            r"\b(?:(?:backend|service|upstream|server|rate limits) (?:unavailable|busy|overloaded)|"
            r"connection (?:refused|reset)|network error|timed out|too many requests)\b", message, re.I | re.ASCII,
        )
        if detail:
            reason = detail[0]
    suffix = f" (RPC {code})" if code is not None else ""
    return AgRouteError(f"usage probe: Codex account/rateLimits/read failed: {reason}{suffix}")


def _codex_renewal_delay(remaining):
    """Reserve at least half the remaining time for the reply."""
    return min(CODEX_RENEWAL_SECONDS, max(0, remaining) / 2)


def _read_codex_limits(proc, request, plan):
    """Read one quota reply, allowing one renewal on this connection within the original deadline."""
    deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
    pending = b""
    expired = retry_at = None
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if now >= deadline:
                raise expired or AgRouteError(f"usage probe: Codex RPC timed out after {PROBE_TIMEOUT_SECONDS} seconds")
            if retry_at is not None and now >= retry_at:
                request = {**request, "id": 3}
                try:
                    proc.stdin.write(json.dumps(request) + "\n")
                    proc.stdin.flush()
                except BrokenPipeError:
                    raise expired from None
                retry_at = None
            if not selector.select((retry_at if retry_at is not None else deadline) - now):
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise expired or AgRouteError("usage probe: Codex RPC ended without a quota response")
            pending += chunk
            if len(pending) > 1024 * 1024:
                raise AgRouteError("usage probe: Codex RPC response exceeded 1 MiB")
            while b"\n" in pending:
                raw_line, pending = pending.split(b"\n", 1)
                line = raw_line.decode("utf-8", errors="replace")
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("method") == "account/updated":
                    params = obj.get("params")
                    if isinstance(params, dict):
                        _apply_rate_limits_dict({"planType": params.get("planType")}, plan)
                    continue
                if retry_at is not None or obj.get("id") != request["id"]:
                    continue
                if obj.get("error") is None:
                    return plan | parse_native_usage("codex", line)
                error = _codex_limits_error(obj["error"])
                if expired or not isinstance(error, AgRouteAuthError):
                    raise error
                expired = error
                # Keep reading notifications. A plan update alone does not prove renewal.
                now = time.monotonic()
                retry_at = now + _codex_renewal_delay(deadline - now)


def _probe_codex_app_server(cwd: Path) -> dict | None:
    if not resolve_executable("codex"):
        return None
    plan = {}
    try:
        with usage_process.Command(
            ["codex", "app-server"],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as cmd:
            proc = cmd.proc
            assert proc.stdin is not None and proc.stdout is not None
            request = {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}}
            messages = (
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "agroute", "version": "0.2.0"}},
                },
                {"jsonrpc": "2.0", "method": "initialized", "params": {}},
                request,
            )
            # A `codex` that has already ended reads nothing. The end of its output then says so.
            try:
                for msg in messages:
                    proc.stdin.write(json.dumps(msg) + "\n")
                    proc.stdin.flush()
            except OSError as exc:
                if not isinstance(exc, BrokenPipeError) and getattr(exc, "winerror", None) not in (109, 232):
                    raise
            patch = _read_codex_limits(proc, request, plan)
            cmd.settle()
            return patch
    except AgRouteError as exc:
        exc.plan_report = plan | (getattr(exc, "plan_report", None) or {})
        raise
    except OSError as exc:
        error = AgRouteError(f"usage probe: Codex RPC failed: {exc}")
        error.plan_report = plan
        raise error from exc


def _builtin_probe_patch(name: str, cwd: Path, *, now=None) -> dict | None:
    from .adapters import get_adapter

    fn = get_adapter(name).probe_usage
    if "now" in inspect.signature(fn).parameters:
        return fn(cwd, now=now)
    return fn(cwd)


def _record_probe_failure(config, name, exc, now, *, pending_refresh=None, contained=False):
    """Persist a failed refresh; `contained` marks one owed only to optional scoped windows.

    A contained failure keeps the attempt time, which bounds repeats to one per freshness interval, and
    warns without the `failed_at` that would make the whole agent's fresh shared windows untrusted.
    """
    from .config import FREE_PLAN

    if usage_process.screen_closed():  # the screen of this check is closed: its end is no failure of the store (#375)
        return
    now_dt = _now_utc(now)
    now_iso = format_timestamp(now_dt)
    with _usage_update(config, now_dt, pending_refresh, name, probed=True) as store:
        ag = store["agents"][name]
        probe = ag.setdefault("probe", {})
        # A login can name its plan although its quota cannot be read.
        was_free = ag["detected_plan"] == FREE_PLAN
        report = getattr(exc, "plan_report", None) or {}
        plan_at = report.get("plan_reported_at") or now_iso
        plan_accepted = _take_plan_report(ag, report.get("detected_plan"), plan_at, probed=True)
        history = None
        if report.get("detected_plan") and plan_accepted:
            plan_patch = {key: report[key] for key in ("detected_plan", "_history_plan") if key in report}
            plan_patch["plan_reported_at"] = plan_at
            history = _quota_history_report(config, name, ag, plan_patch, {}, "probe", now_dt)
        if history is not None and pending_refresh is not None:
            pending_refresh.history.append(history)
        share = isinstance(exc, AgRouteAuthError) or (was_free and ag["detected_plan"] != FREE_PLAN)
        if share and pending_refresh is not None:
            pending_refresh.cache_agents.add(name)
        if contained:
            prefix = _scoped_refresh_warning_prefix(name)
            warning = f"{prefix}: {str(exc)[:512]}; retry with agr usage probe --agent {name}"
            probe.update(attempted_at=now_iso)
            probe["warnings"] = [*(w for w in probe.get("warnings", []) if not w.startswith(prefix)), warning]
            if pending_refresh is not None:
                pending_refresh.dirty = True
                pending_refresh.has_updates = True
            else:
                write_store(config, store)
                if history is not None:
                    record_quota_history(config, (history,), now_dt)
                if share:
                    _write_shared_probe_cache(name, ag)
            return
        probe.update(attempted_at=now_iso, failed_at=now_iso, error=str(exc)[:4096])
        if isinstance(exc, AgRouteAuthError):
            prev_auth = ag.get("auth") or {}
            superseded = list(prev_auth.get("superseded_events", []))
            if prev_auth.get("event_id") and prev_auth["event_id"] not in superseded:
                superseded.append(prev_auth["event_id"])
            auth_entry = {
                "status": exc.auth_status,
                "observed_at": now_iso,
                "error": exc.auth_reason,
            }
            if superseded:
                auth_entry["superseded_events"] = superseded[-256:]
            ag["auth"] = auth_entry
        if pending_refresh is not None:
            pending_refresh.dirty = True
            pending_refresh.has_updates = True
            return
        write_store(config, store)
        if history is not None:
            record_quota_history(config, (history,), now_dt)
        if share:
            _write_shared_probe_cache(name, ag)


def probe_usage(
    config, agent=None, *, now=None, pending_refresh=None, contained=False, host=None, _probe_locked=False,
    refresh_tokens=False,
):
    targets = [agent_id(agent, "agent")] if agent is not None else [
        name for name in registered_agents() if config.agents[name]["enabled"]
    ]
    results = {}
    skip_lock = _probe_locked or _IN_REFRESH_LOOP.get()
    for name in targets:
        if skip_lock:
            _probe_one_agent(
                config, name, results, now=now, pending_refresh=pending_refresh,
                contained=contained, host=host, single_agent=(agent is not None), refresh_tokens=refresh_tokens,
            )
            continue
        with _acquire_usage_probe_locks(config, [name], accept_results=False) as locks:
            failed = None
            try:
                failed = _probe_one_agent(
                    config, name, results, now=now, pending_refresh=pending_refresh,
                    contained=contained, host=host, single_agent=(agent is not None), refresh_tokens=refresh_tokens,
                )
            except AgRouteError as exc:
                failed = exc
                raise
            finally:
                if locks.is_locked(name):
                    counts = failed is not None and not contained and not isinstance(failed, AgRouteAuthError)
                    locks.write_result(name, None, final=True, wait=failed_check_wait(now, 1) if counts else None)
    return results


def _probe_one_agent(
    config, name, results, *, now=None, pending_refresh=None, contained=False, host=None, single_agent=False,
    refresh_tokens=False,
):
    if config.agents[name]["usage_probe_cmd"]:
        require_approval(config, f"agents.{name}.usage_probe_cmd")
    try:
        # Capture already-visible event identities before the current report.
        # Untimestamped old transcript lines cannot regain authority if their
        # file is touched after a plan upgrade.
        observed = _discover_claude_live_patch(_now_utc(now)) if name == "claude" else {}
        cmd = config.agents[name]["usage_probe_cmd"]
        if not cmd:
            patch = _builtin_probe_patch(name, config.capture_root, now=now)
            if not patch:
                raise AgRouteError(f"usage probe: agents.{name}.usage_probe_cmd is not configured and no live telemetry found")
        else:
            try:
                proc = usage_process.run(cmd, cwd=config.capture_root, timeout=PROBE_TIMEOUT_SECONDS)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise AgRouteError(f"usage probe: failed to run probe command for '{name}': {exc}") from exc
            combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
            if proc.returncode != 0 and not combined:
                raise AgRouteError(f"usage probe: command for '{name}' exited with status {proc.returncode} and no output")
            patch = parse_native_usage(name, combined, now=now)
        if patch and isinstance(patch.get("auth"), dict) and patch["auth"].get("status"):
            auth = patch["auth"]
            raise AgRouteAuthError(
                f"usage probe: {auth['error']}",
                auth_status=auth["status"],
                auth_reason=auth["error"],
            )
        if not _current_probe_evidence(patch, config.agents[name], _now_utc(now)):
            exc = AgRouteError(f"usage probe: no current recognized quota or availability evidence for '{name}'")
            exc.plan_report = patch
            raise exc
        if name == "claude":
            for key, win in _patch_windows(patch):
                old = _get_window(observed, key)
                if old.get("event_id") and win.get("event_id") != old["event_id"]:
                    win.setdefault("superseded_events", []).extend(old.get("superseded_events", []) + [old["event_id"]])
            if isinstance(observed.get("auth"), dict):
                obs_auth = observed["auth"]
                superseded_auth = list(obs_auth.get("superseded_events", []))
                if obs_auth.get("event_id"):
                    superseded_auth.append(obs_auth["event_id"])
                if superseded_auth:
                    patch["_superseded_auth_events"] = list(dict.fromkeys(superseded_auth))
        timeout_fallback = patch.pop("_usage_timeout_fallback", None) if isinstance(patch, dict) else None
        results[name] = apply_usage_patch(
            config, name, patch, source="probe", now=now, pending_refresh=pending_refresh, refresh_tokens=refresh_tokens,
        )
        if timeout_fallback:
            effective_host = host if host is not None else config.default_host
            reason = routing_freshness_reason(
                results[name], config.agents[name], _now_utc(now), agent_name=name,
                is_host=(name == effective_host),
            )
            if reason is not None:
                results.pop(name, None)
                raise AgRouteProbeTimeoutError(f"{timeout_fallback}; {reason} after partial report")
    except (AgRouteError, OSError, subprocess.TimeoutExpired) as exc:
        if not isinstance(exc, AgRouteError):
            exc = AgRouteError(f"usage probe: provider '{name}' failed: {exc}")
        _record_probe_failure(
            config, name, exc, now, pending_refresh=pending_refresh,
            contained=contained and not isinstance(exc, AgRouteAuthError),
        )
        if single_agent or config.agents[name]["usage_probe_cmd"]:
            raise exc
        return exc
