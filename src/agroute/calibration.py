"""Empirical Bayes calibration of 5-hour and weekly quota-credit ceilings.

`agroute` tracks quota snapshots per `(agent, effective_plan, quota_group, window)` across
non-resetting windows. Local token counts provide credit, checked against reconciled executions. Accepted
intervals update bounded sufficient statistics `(s_credit, s_frac)` and estimate the
credit ceiling. Subscription cash cost is maintained separately and allocated across weekly
pools by their calibrated credit ceilings. Explicit manual `[agents.<name>].credit`
overrides remain exact.

Subscription quotas are account-wide, so repositories share one calibration store in the user
spool. An explicit state directory keeps its own isolated store.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import errno
import json
import math
import os
from pathlib import Path
import threading

from .adapters import get_adapter
from .config import resolve_plan_credit_sources, resolve_plan_monthly_cost
from .files import (
    atomic_write, expand_path, locked, parse_json, read_regular, repository_is_open, resolve_path, same_name_in_utf8,
    shared_spool_dir as _shared_spool_dir,
)
from . import observations
from .pricing import RATE_CATEGORIES, resolve_price
from .quota_history import _LOGIN
from .source_reads import appended_rows, file_stamp, kept
from .state import check, claim
from .trust import registered_store_usable
from .validation import (
    AgRouteError,
    agent_id,
    format_timestamp,
    keys,
    number,
    parse_timestamp,
    percentage,
    registered_agents,
    table,
    text,
)


def _pool_alias(agent_name: str, quota_group: str) -> str | None:
    try:
        return get_adapter(agent_name).pool_group_alias(quota_group)
    except AgRouteError:
        return None


def _uses_top_level_fallback(agent_name: str, pool_group: str) -> bool:
    try:
        return get_adapter(agent_name).uses_top_level_fallback_for_pool(pool_group)
    except AgRouteError:
        return False

CALIBRATION_STORE_FORMAT = "agroute-credit-calibration-v2"
LEGACY_CALIBRATION_STORE_FORMAT = "agroute-credit-calibration-v1"
WINDOWS = ("session_5h", "weekly_7d")
PRIOR_STRENGTH_F0 = 0.20
MAX_SAMPLE_WINDOWS_FMAX = 2.0
MIN_DELTA_USED_PCT = 0.25
RESET_JITTER_TOLERANCE_SECONDS = 600.0
OUTLIER_MIN_FACTOR = 0.1
OUTLIER_MAX_FACTOR = 10.0
UNOBSERVED_ROUTE_TTL_SECONDS = 18000.0
_MAX_OUTCOMES_TAIL_BYTES = 4 * 1024 * 1024
_OBSERVED_OUTCOMES = frozenset({"clean", "loud", "silent", "interrupted"})
_STORE_NAME = "credit_calibration.json"
_LOCK_NAME = "credit_calibration.lock"
_UNWRITABLE_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS, errno.EEXIST, errno.ENOTDIR})

# `flock` excludes other open file descriptions, including this process's own, so nested
# acquisitions are tracked here. The `RLock` makes that bookkeeping safe across threads.
_SPOOL_THREAD_LOCK = threading.RLock()
_HELD_SPOOL_LOCKS: set[Path] = set()

_OBS_CACHE: dict[str, tuple[tuple[int, int] | None, tuple[int, int] | None, tuple[dict[str, dict], list[dict]]]] = {}


def calibration_path(config) -> Path:
    spool = _shared_spool_dir(config)
    return (config.state_root if spool is None else spool) / _STORE_NAME


@contextmanager
def _calibration_locked(config):
    """Serialize read-modify-write updates of the shared store across processes (re-entrant).

    A `state_root` store is already serialized by the caller's `_usage_locked`. Take this lock
    after `_usage_locked`, never before: nothing run under it may take a state or identity lock.
    """
    spool = _shared_spool_dir(config)
    if spool is None:
        yield
        return
    with _SPOOL_THREAD_LOCK:
        if spool in _HELD_SPOOL_LOCKS:
            yield
            return
        spool.mkdir(parents=True, exist_ok=True)
        with (spool / _LOCK_NAME).open("a+b") as handle:
            with locked(handle, spool / _LOCK_NAME):
                _HELD_SPOOL_LOCKS.add(spool)
                try:
                    yield
                finally:
                    _HELD_SPOOL_LOCKS.discard(spool)


@contextmanager
def _skip_unwritable_spool(config):
    """Abandon a calibration update, not the usage command, when the spool is not writable.

    Sandboxed hosts can expose the user spool read-only, and its path can name a file (`EEXIST`)
    or lead through one (`ENOTDIR`). Any other error still propagates.
    """
    try:
        yield
    except OSError as exc:
        spool = _shared_spool_dir(config)
        if spool is None or exc.errno not in _UNWRITABLE_ERRNOS or exc.filename is None:
            raise
        failed = Path(exc.filename)
        if not (failed.is_relative_to(spool) or spool.is_relative_to(failed)):
            raise


def make_pool_key(agent: str, plan: str, quota_group: str, window: str) -> str:
    return f"{agent}:{plan}:{quota_group}:{window}"


def _empty_calibration_store() -> dict:
    return {"format": CALIBRATION_STORE_FORMAT, "pools": {}}


def _validate_snapshot_entry(raw: dict, where: str) -> dict:
    table(raw, where)
    keys(raw, ["observed_at", "used_pct", "reset_at"], ["login_key"], where=where)
    login = raw.get("login_key")
    if login is not None and (not isinstance(login, str) or not _LOGIN.fullmatch(login)):
        raise AgRouteError(f"{where}.login_key: invalid login")
    observed_at = format_timestamp(parse_timestamp(raw["observed_at"], f"{where}.observed_at"))
    used_pct = percentage(raw["used_pct"], f"{where}.used_pct")
    reset_at = raw["reset_at"]
    if reset_at is not None:
        reset_at = format_timestamp(parse_timestamp(reset_at, f"{where}.reset_at"))
    return {
        **({"login_key": login} if login else {}),
        "observed_at": observed_at,
        "used_pct": used_pct,
        "reset_at": reset_at,
    }


def _validate_calibration_store(payload: dict, path: Path) -> dict:
    where = f"credit calibration store {path}"
    table(payload, where)
    if payload.get("format") == LEGACY_CALIBRATION_STORE_FORMAT:
        payload = deepcopy(payload)
        payload["format"] = CALIBRATION_STORE_FORMAT
        for entry in (payload.get("pools") or {}).values():
            if "s_cost" in entry and "s_credit" not in entry:
                entry["s_credit"] = entry.pop("s_cost")
    keys(payload, ["format", "pools"], where=where)
    if payload["format"] != CALIBRATION_STORE_FORMAT:
        raise AgRouteError(f"{where}: unsupported format {payload['format']!r}")
    pools_raw = table(payload["pools"], f"{where}.pools")
    pools: dict[str, dict] = {}
    for raw_key, entry in pools_raw.items():
        p_where = f"{where}.pools.{raw_key}"
        table(entry, p_where)
        keys(
            entry,
            ["agent", "plan", "quota_group", "window", "s_credit", "s_frac", "matched_intervals"],
            ["rejected_outliers", "updated_at", "last_snapshot"],
            where=p_where,
        )
        ag = agent_id(entry["agent"], f"{p_where}.agent")
        plan = text(entry["plan"], f"{p_where}.plan", label=True, max_length=64)
        q_group = text(entry["quota_group"], f"{p_where}.quota_group", label=True, max_length=64).lower()
        win = text(entry["window"], f"{p_where}.window", label=True, max_length=32)
        if win not in WINDOWS:
            raise AgRouteError(f"{p_where}.window: expected one of {list(WINDOWS)}, got {win!r}")
        expected_key = make_pool_key(ag, plan, q_group, win)
        if raw_key != expected_key:
            raise AgRouteError(f"{p_where}: pool key {raw_key!r} does not match {expected_key!r}")
        s_credit = number(entry["s_credit"], f"{p_where}.s_credit", nonnegative=True)
        s_frac = number(entry["s_frac"], f"{p_where}.s_frac", nonnegative=True)
        if s_frac > MAX_SAMPLE_WINDOWS_FMAX + 1e-6:
            raise AgRouteError(f"{p_where}.s_frac: exceeds maximum {MAX_SAMPLE_WINDOWS_FMAX}")
        matched = entry["matched_intervals"]
        if isinstance(matched, bool) or not isinstance(matched, int) or matched < 0:
            raise AgRouteError(f"{p_where}.matched_intervals: expected a non-negative integer")
        rejected = entry.get("rejected_outliers", 0)
        if isinstance(rejected, bool) or not isinstance(rejected, int) or rejected < 0:
            raise AgRouteError(f"{p_where}.rejected_outliers: expected a non-negative integer")
        updated_at = entry.get("updated_at")
        if updated_at is not None:
            updated_at = format_timestamp(parse_timestamp(updated_at, f"{p_where}.updated_at"))
        last_snap = entry.get("last_snapshot")
        if last_snap is not None:
            last_snap = _validate_snapshot_entry(last_snap, f"{p_where}.last_snapshot")
        pools[expected_key] = {
            "agent": ag,
            "plan": plan,
            "quota_group": q_group,
            "window": win,
            "s_credit": min(s_credit, 1e12),
            "s_frac": min(s_frac, MAX_SAMPLE_WINDOWS_FMAX),
            "matched_intervals": matched,
            "rejected_outliers": rejected,
            "updated_at": updated_at,
            "last_snapshot": last_snap,
        }
    return {"format": CALIBRATION_STORE_FORMAT, "pools": pools}


def _read_legacy_pools(path: Path) -> dict[str, dict]:
    """Return the individually valid pools of a per-repository store, ignoring damaged evidence."""
    try:
        raw = parse_json(read_regular(path))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("pools"), dict):
        return {}
    pools: dict[str, dict] = {}
    for pkey, entry in raw["pools"].items():
        if not isinstance(entry, dict):
            continue
        try:
            pools.update(_validate_calibration_store({**raw, "pools": {pkey: entry}}, path)["pools"])
        except (AgRouteError, TypeError, ValueError, OverflowError):
            continue
    return pools


def _seed_stats_rank(pool: dict) -> tuple[float, int, datetime]:
    updated_at = pool["updated_at"]
    updated_dt = parse_timestamp(updated_at) if updated_at else datetime.min.replace(tzinfo=timezone.utc)
    return pool["s_frac"], pool["matched_intervals"], updated_dt


def _merge_seed_pool(first: dict, second: dict) -> dict:
    """Keep the best-supported statistics and, independently, the newest snapshot anchor."""
    merged = dict(max(first, second, key=_seed_stats_rank))
    merged["last_snapshot"] = max(
        (pool["last_snapshot"] for pool in (first, second) if pool["last_snapshot"] is not None),
        key=lambda snapshot: parse_timestamp(snapshot["observed_at"]),
        default=None,
    )
    return merged


def _seed_spool_calibration_from_repositories(config) -> dict:
    """Merge the current and registered per-repository stores without modifying any of them."""
    from .routes import _read_cached_json

    state_roots = [str(config.state_root)]
    spool = _shared_spool_dir(config)
    registry = _read_cached_json(spool / "repositories.json") if spool is not None else None
    if registry and isinstance(registry.get("repositories"), list):
        state_roots.extend(
            item["state_root"]
            for item in registry["repositories"]
            if isinstance(item, dict) and isinstance(item.get("state_root"), str)
            and registered_store_usable(str(item.get("capture_root")), item["state_root"])
        )
    store = _empty_calibration_store()
    for state_root in dict.fromkeys(state_roots):
        for pkey, pool in _read_legacy_pools(Path(state_root) / _STORE_NAME).items():
            seeded = store["pools"].get(pkey)
            store["pools"][pkey] = pool if seeded is None else _merge_seed_pool(seeded, pool)
    return store


def read_calibration_store(config) -> dict:
    """Read and validate the calibration store at `calibration_path(config)`.

    A missing shared store is seeded in memory from per-repository stores; the next write
    persists it. A missing `state_root` store is empty.
    """
    shared = _shared_spool_dir(config) is not None
    if not shared:
        check(config)
    path = calibration_path(config)
    if not path.exists():
        return _seed_spool_calibration_from_repositories(config) if shared else _empty_calibration_store()
    try:
        raw = parse_json(read_regular(path))
    except (OSError, ValueError) as exc:
        raise AgRouteError(f"credit calibration store: invalid JSON at {path}: {exc}") from exc
    return _validate_calibration_store(raw, path)


def write_calibration_store(config, store: dict) -> dict:
    """Validate and atomically persist the store at `calibration_path(config)`.

    For a `state_root` store the caller holds `_usage_locked`. A read-modify-write of the
    shared store must hold `_calibration_locked` from the read through this write.
    """
    path = calibration_path(config)
    normalized = _validate_calibration_store(store, path)
    with _calibration_locked(config):
        if _shared_spool_dir(config) is None:
            # The spool is shared by every project, so only a `state_root` store is claimed.
            claim(config)
        atomic_write(path, json.dumps(normalized, indent=2, sort_keys=True) + "\n")
    return normalized


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _read_jsonl_tail(path: Path, *, max_bytes: int | None = None) -> list[dict]:
    if not path.is_file():
        return []
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if max_bytes is not None and size > max_bytes:
                handle.seek(size - max_bytes)
                raw = handle.read()
                nl = raw.find(b"\n")
                raw = raw[nl + 1 :] if nl >= 0 else b""
            else:
                handle.seek(0)
                raw = handle.read()
        text_body = raw.decode("utf-8", errors="replace")
    except OSError:
        return []
    rows: list[dict] = []
    for line in text_body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _extract_observation_credit_usd(obs: dict) -> float | None:
    raw_credit = obs.get("needed_credit_usd", obs.get("credit_usd"))
    if type(raw_credit) in (int, float) and math.isfinite(raw_credit):
        return float(raw_credit)
    # Older execution evidence recorded API list-price usage as cost_usd.
    raw_cost = obs.get("cost_usd")
    if type(raw_cost) in (int, float) and math.isfinite(raw_cost):
        return float(raw_cost)
    eu = obs.get("execution_usage")
    if isinstance(eu, dict):
        prov = eu.get("provenance")
        segs = eu.get("segments")
        if isinstance(prov, dict) and prov.get("completed") is True and isinstance(segs, list) and segs:
            for field in ("billed_cost", "estimated_cost"):
                vals = []
                ok = True
                for seg in segs:
                    c_obj = seg.get(field) if isinstance(seg, dict) else None
                    usd = c_obj.get("usd") if isinstance(c_obj, dict) else None
                    if type(usd) in (int, float) and math.isfinite(usd) and usd >= 0:
                        vals.append(float(usd))
                    else:
                        ok = False
                        break
                if ok and vals:
                    return sum(vals)
    return None


# The fields of a howhard observation that its credit and its place in the calibration are worked out
# from. Only these are kept of a line: none of them is task or note text.
_CREDIT_KEYS = (
    "id", "amends", "decision_id", "outcome", "observed_at", "model", "effort",
    "cost_usd", "credit_usd", "needed_credit_usd",
)
_CREDIT_CORRECTION_KEYS = ("cost_usd", "credit_usd", "needed_credit_usd")


def _usage_fields(usage):
    """What `_extract_observation_credit_usd` reads of an `execution_usage` value."""
    if not isinstance(usage, dict):
        return None if isinstance(usage, list) else usage
    provenance, segments = usage.get("provenance"), usage.get("segments")
    return {
        "provenance": {"completed": True} if isinstance(provenance, dict) and provenance.get("completed") is True else None,
        "segments": [
            {
                field: {"usd": cost.get("usd")} if isinstance(cost := segment[field], dict) else None
                for field in ("billed_cost", "estimated_cost") if field in segment
            } if isinstance(segment, dict) else None
            for segment in segments
        ] if isinstance(segments, list) else None,
    }


def _credit_fields(item: dict) -> dict:
    row = {key: item[key] for key in _CREDIT_KEYS if key in item}
    if "execution_usage" in item:
        row["execution_usage"] = _usage_fields(item["execution_usage"])
    corrections = item.get("measurement_corrections")
    if isinstance(corrections, dict):
        row["measurement_corrections"] = {key: corrections[key] for key in _CREDIT_CORRECTION_KEYS if key in corrections}
        if "execution_usage" in corrections:
            row["measurement_corrections"]["execution_usage"] = _usage_fields(corrections["execution_usage"])
    return row


def _credit_rows(path: Path, *, max_bytes: int | None = None, store_db: Path | None = None) -> list[dict]:
    """The credit fields of each observation in `path`, or in its last `max_bytes` when it is longer.

    A file read whole uses the typed observation index (or `appended_rows` without a store), so only
    appended lines are parsed.
    """
    if not path.is_file():
        return []
    if max_bytes is not None:
        try:
            if path.stat().st_size > max_bytes:
                stamp = file_stamp(path)
                return list(kept(
                    ("hh-credit-tail", str(path)),
                    (stamp, max_bytes) if stamp is not None else None,
                    lambda: [_credit_fields(row) for row in _read_jsonl_tail(path, max_bytes=max_bytes)],
                ))
        except OSError:
            return []
    if store_db is not None:
        return list(observations.file_rows(path, store_db))
    rows, _ = appended_rows(("hh-credit-rows", str(path)), path, _credit_fields)
    return list(rows)


def _load_hh_observations(hh_root: Path, store_db: Path | None = None) -> tuple[dict[str, dict], list[dict]]:
    outcomes_path = hh_root / "outcomes.jsonl"
    pending_path = hh_root / "pending.jsonl"
    sig_out = _stat_sig(outcomes_path)
    sig_pend = _stat_sig(pending_path)
    cache_key = str(hh_root)
    cached = _OBS_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_out and cached[1] == sig_pend:
        return cached[2]

    stamps = tuple(file_stamp(path) if os.path.lexists(path) else ("absent",) for path in (outcomes_path, pending_path))
    result = kept(
        ("hh-observations", cache_key),
        (stamps, _MAX_OUTCOMES_TAIL_BYTES) if None not in stamps else None,
        lambda: _read_hh_observations(outcomes_path, pending_path, store_db=store_db),
    )
    _OBS_CACHE[cache_key] = (sig_out, sig_pend, result)
    return result


def _read_hh_observations(
    outcomes_path: Path, pending_path: Path, *, store_db: Path | None = None
) -> tuple[dict[str, dict], list[dict]]:
    raw_rows = _credit_rows(outcomes_path, max_bytes=_MAX_OUTCOMES_TAIL_BYTES, store_db=store_db)
    raw_rows.extend(_credit_rows(pending_path, store_db=store_db))
    if not raw_rows:
        return {}, []

    by_id: dict[str, dict] = {}
    root_of: dict[str, str] = {}  # each row's id -> the id of the first row of its amends chain
    ordered_ids: list[str] = []
    for item in observations.applied_order(raw_rows):
        obs_id = item.get("id")
        if not isinstance(obs_id, str) or not obs_id:
            continue
        amends = item.get("amends")
        if isinstance(amends, str) and amends:
            root = root_of.get(amends)
            if root is None:
                continue
            prior = by_id[root]
            merged = deepcopy(prior)
            for field in ("outcome", "cause", "note"):
                if field in item:
                    merged[field] = item[field]
            corr = item.get("measurement_corrections")
            if isinstance(corr, dict):
                for m_field in ("tokens", "seconds", "cost_usd", "credit_usd", "needed_credit_usd", "execution_usage"):
                    if m_field in corr:
                        merged[m_field] = deepcopy(corr[m_field])
            else:
                for m_field in ("tokens", "seconds", "cost_usd", "credit_usd", "needed_credit_usd", "execution_usage"):
                    if item.get(m_field) is not None:
                        merged[m_field] = deepcopy(item[m_field])
            by_id[root] = merged
            root_of[obs_id] = root
        else:
            # The rows are kept between reads: copy what is nested in them, as `deepcopy` would.
            entry = {key: deepcopy(value) if isinstance(value, (dict, list)) else value for key, value in item.items()}
            entry["_orig_observed_at"] = item.get("observed_at")
            by_id[obs_id] = entry
            root_of[obs_id] = obs_id
            ordered_ids.append(obs_id)

    from .routes import infer_agent_from_model

    obs_by_decision: dict[str, dict] = {}
    effective_list: list[dict] = []
    seen_root: set[str] = set()
    for root_id in ordered_ids:
        if root_id in seen_root:
            continue
        seen_root.add(root_id)
        final_obs = by_id[root_id]
        if final_obs.get("outcome") not in _OBSERVED_OUTCOMES:
            continue
        obs_at_raw = final_obs.get("_orig_observed_at") or final_obs.get("observed_at")
        if not isinstance(obs_at_raw, str):
            continue
        try:
            obs_dt = parse_timestamp(obs_at_raw, "howhard observed_at")
        except AgRouteError:
            continue
        raw_model = str(final_obs.get("model") or "").strip()
        if not raw_model:
            continue
        exec_agent, bare_model = infer_agent_from_model(raw_model)
        credit_usd = _extract_observation_credit_usd(final_obs)
        normalized_obs = {
            "id": root_id,
            "decision_id": final_obs.get("decision_id") if isinstance(final_obs.get("decision_id"), str) else None,
            "agent": exec_agent,
            "model": bare_model,
            "effort": None if ("effort" in final_obs and final_obs["effort"] is None) else str(final_obs.get("effort") or "standard"),
            "outcome": str(final_obs["outcome"]),
            "observed_dt": obs_dt,
            "observed_at": format_timestamp(obs_dt),
            "credit_usd": credit_usd,
        }
        effective_list.append(normalized_obs)
        if normalized_obs["decision_id"]:
            obs_by_decision[normalized_obs["decision_id"]] = normalized_obs

    return obs_by_decision, effective_list


def _load_routes_file(routes_path: Path) -> list[dict]:
    from .route_store import read_route_records

    raw_rows = read_route_records(routes_path.parent)
    plan_rows: list[dict] = []
    close_by_route: dict[str, dict] = {}
    attach_by_route: dict[str, dict] = {}
    stale_routes: set[str] = set()
    for rec in raw_rows:
        if rec.get("format") == "agroute-route-close-v1":
            rid = rec.get("route_id")
            closed_raw = rec.get("closed_at")
            c_status = rec.get("close_status")
            if isinstance(rid, str) and rid and isinstance(closed_raw, str) and isinstance(c_status, str):
                try:
                    closed_dt = parse_timestamp(closed_raw, "route.closed_at")
                except AgRouteError:
                    continue
                close_by_route[rid] = {
                    "close_status": c_status,
                    "closed_dt": closed_dt,
                    "linked_execution_id": (
                        rec.get("linked_execution_id") if isinstance(rec.get("linked_execution_id"), str) else None
                    ),
                    "credit_usd": (
                        float(rec["credit_usd"])
                        if type(rec.get("credit_usd")) in (int, float)
                        else None
                    ),
                }
            continue
        if rec.get("format") == "agroute-route-attach-v1":
            rid = rec.get("route_id")
            if isinstance(rid, str) and rid:
                op = rec.get("owner_process")
                if isinstance(op, dict):
                    attach_by_route[rid] = op
                stale_routes.discard(rid)
            continue
        if rec.get("format") == "agroute-route-stale-v1":
            rid = rec.get("route_id")
            if isinstance(rid, str) and rid:
                stale_routes.add(rid)
            continue
        plan_rows.append(rec)

    parsed: list[dict] = []
    for rec in plan_rows:
        route_id = rec.get("route_id")
        created_raw = rec.get("created_at")
        if not isinstance(route_id, str) or not route_id or not isinstance(created_raw, str):
            continue
        try:
            created_dt = parse_timestamp(created_raw, "route.created_at")
        except AgRouteError:
            continue
        resolved = rec.get("resolved_target") if isinstance(rec.get("resolved_target"), dict) else {}
        target_agent = str(rec.get("target_agent") or resolved.get("agent") or "")
        model = str(resolved.get("model") or "")
        if target_agent not in registered_agents() or not model:
            continue
        owner_proc = attach_by_route.get(route_id, rec.get("owner_process"))
        entry = {
            "route_id": route_id,
            "decision_id": rec.get("decision_id") if isinstance(rec.get("decision_id"), str) else None,
            "agent": target_agent,
            "model": model,
            "effort": None if ("effort" in resolved and resolved["effort"] is None) else str(resolved.get("effort") or "standard"),
            "created_dt": created_dt,
            "owner_process": owner_proc if isinstance(owner_proc, dict) else None,
            "stale": route_id in stale_routes,
        }
        if route_id in close_by_route:
            entry.update(close_by_route[route_id])
        parsed.append(entry)
    return parsed


def _collect_telemetry_sources(config) -> tuple[dict[str, dict], list[dict], list[dict]]:
    """Collect deduplicated howhard observations and agr plan records for `config`."""
    repos = [
        {
            "capture_root": str(config.capture_root),
            "state_root": str(config.state_root),
        }
    ]
    if not getattr(config, "explicit_state", False):
        from .routes import _read_cached_json, _spool_dir

        spool = _spool_dir()
        if spool is not None:
            reg = _read_cached_json(spool / "repositories.json")
            if reg and isinstance(reg.get("repositories"), list):
                seen_states = {str(config.state_root)}
                for item in reg["repositories"]:
                    if not isinstance(item, dict):
                        continue
                    sr, cr = item.get("state_root"), item.get("capture_root")
                    if not (isinstance(sr, str) and isinstance(cr, str) and same_name_in_utf8(sr + cr)):
                        continue
                    if sr not in seen_states and repository_is_open(cr, sr) and registered_store_usable(cr, sr):
                        seen_states.add(sr)
                        repos.append({"capture_root": cr, "state_root": sr})

    hh_roots: list[Path] = []
    seen_hh: set[str] = set()
    env_hh = os.environ.get("HOWHARD_STATE_DIR")
    if env_hh:
        p = resolve_path(expand_path(env_hh, "HOWHARD_STATE_DIR"), "HOWHARD_STATE_DIR")
        if p.is_dir():
            seen_hh.add(str(p))
            hh_roots.append(p)

    route_files: list[Path] = []
    seen_rf: set[str] = set()
    for repo in repos:
        sr = Path(repo["state_root"])
        cr = Path(repo["capture_root"])
        rf = sr / "routes.sqlite3"
        if str(rf) not in seen_rf and rf.is_file():
            seen_rf.add(str(rf))
            route_files.append(rf)
        candidates = [sr.parent / "howhard", cr / ".howhard"]
        if not getattr(config, "explicit_state", False):
            candidates.insert(1, cr / ".git" / "howhard")
        for cand in candidates:
            if cand.is_dir() and str(resolved := cand.resolve()) not in seen_hh:
                seen_hh.add(str(resolved))
                hh_roots.append(resolved)

    obs_by_decision: dict[str, dict] = {}
    obs_by_id: dict[str, dict] = {}
    for hh_root in hh_roots:
        dec_map, obs_list = _load_hh_observations(hh_root)
        # These dicts live in `_OBS_CACHE`: copy them, because close credit is backfilled below.
        # Both indexes share one copy, so a backfill is visible through either of them.
        for obs in obs_list:
            obs_by_id[obs["id"]] = dict(obs)
        for decision_id, obs in dec_map.items():
            obs_by_decision[decision_id] = obs_by_id[obs["id"]]

    from .route_store import RouteStoreError

    routes_by_id: dict[str, dict] = {}
    for rf in route_files:
        try:
            records = _load_routes_file(rf)
        except RouteStoreError:
            if rf.parent == config.state_root:
                raise
            continue  # another repository, which must not stop this one
        for rec in records:
            routes_by_id[rec["route_id"]] = rec
            if (
                rec.get("closed_dt") is None
                or rec.get("close_status") not in ("done", "switched")
                or rec.get("credit_usd") is None
                or rec["credit_usd"] <= 0.0
            ):
                continue
            # A route with a howhard observation is one execution: its close credit only fills
            # a missing measurement and never becomes a second observation.
            matched_obs = obs_by_decision.get(rec["decision_id"]) if rec.get("decision_id") else None
            if matched_obs is None and rec.get("linked_execution_id") is not None:
                matched_obs = obs_by_id.get(rec["linked_execution_id"])
            if matched_obs is not None:
                if matched_obs.get("credit_usd") is None or matched_obs["credit_usd"] <= 0.0:
                    matched_obs["credit_usd"] = float(rec["credit_usd"])
            elif rec.get("linked_execution_id") is None:
                synth_id = f"close:{rec['route_id']}"
                obs_by_id[synth_id] = {
                    "id": synth_id,
                    "decision_id": None,
                    "agent": rec["agent"],
                    "model": rec["model"],
                    "effort": rec["effort"] if "effort" in rec else "standard",
                    "outcome": rec["close_status"],
                    "observed_dt": rec["closed_dt"],
                    "observed_at": format_timestamp(rec["closed_dt"]),
                    "credit_usd": rec["credit_usd"],
                }

    # A receipt corrected by linked raw feedback is the same execution observed twice. When every
    # route of a decision is linked to another observation, nothing ran as that receipt says:
    # leave it out, after moving its credit to a linked observation that measured none. A route
    # without a link (or linked to the receipt itself) is a run of its own and keeps the receipt.
    routes_by_decision: dict[str, list[dict]] = {}
    for rec in routes_by_id.values():
        if rec.get("decision_id"):
            routes_by_decision.setdefault(rec["decision_id"], []).append(rec)
    superseded: list[dict] = []
    for decision_id, recs in routes_by_decision.items():
        receipt = obs_by_decision.get(decision_id)
        if receipt is None:
            continue
        linked = [obs_by_id.get(rec.get("linked_execution_id") or "") for rec in recs]
        if any(obs is None or obs is receipt for obs in linked):
            continue
        if receipt.get("credit_usd") is not None and receipt["credit_usd"] > 0.0:
            unpriced = [obs for obs in linked if obs.get("credit_usd") is None or obs["credit_usd"] <= 0.0]
            if unpriced:
                unpriced[0]["credit_usd"] = float(receipt["credit_usd"])
        superseded.append(receipt)

    # Stores can reuse a human-readable execution ID, but decision IDs are unique: an execution
    # that lost the ID slot stays an observation, so credit reconciled onto it still counts.
    # It goes first, so indexing the list by ID agrees with `obs_by_id`.
    shadowed = [obs for obs in obs_by_decision.values() if obs_by_id[obs["id"]] is not obs]
    observations = [
        obs for obs in shadowed + list(obs_by_id.values()) if not any(obs is gone for gone in superseded)
    ]
    return obs_by_decision, observations, list(routes_by_id.values())


def _canonical_pool_group_for_window(
    agent_name: str,
    quota_group: str,
    window: str,
    preset_credit: dict,
    manual_credit: dict,
) -> tuple[str, float | None, float | None]:
    """Return `(pool_group, prior_credit_usd, manual_credit_usd)` for a quota window."""
    field = f"{window}_credit_usd"
    p_tiers = preset_credit.get("tiers") or {}
    m_tiers = manual_credit.get("tiers") or {}

    candidate_groups = [quota_group]
    if "-" in quota_group:
        candidate_groups.append(quota_group.split("-", 1)[0])
    alias = _pool_alias(agent_name, quota_group)
    if alias and alias not in candidate_groups:
        candidate_groups.append(alias)

    manual_credit_usd = None
    manual_group = None
    for grp in candidate_groups:
        if grp in m_tiers and field in m_tiers[grp]:
            manual_credit_usd = float(m_tiers[grp][field])
            manual_group = grp
            break
    if manual_credit_usd is None and field in manual_credit:
        manual_credit_usd = float(manual_credit[field])
        manual_group = "shared"

    prior_credit_usd = None
    prior_group = None
    for grp in candidate_groups:
        if grp in p_tiers and field in p_tiers[grp]:
            prior_credit_usd = float(p_tiers[grp][field])
            prior_group = grp
            break
    if prior_credit_usd is None and field in preset_credit:
        prior_credit_usd = float(preset_credit[field])
        prior_group = "shared"

    pool_group = manual_group or prior_group or (alias or quota_group)
    return pool_group, prior_credit_usd, manual_credit_usd


def _model_pool_groups(agent_name: str, model_id: str, agent_state: dict, preset_credit: dict) -> set[str]:
    """Return all pool `quota_group`s on `agent_name` whose quota `model_id` consumes."""
    try:
        adapter = get_adapter(agent_name)
        pools = adapter.resolve_quota_pools(model_id, {"model": model_id}, agent_state)
    except Exception:
        pools = [("shared", {}, {})]

    p_tiers = preset_credit.get("tiers") or {}
    groups: set[str] = set()
    for grp, _, _ in pools:
        groups.add(grp)
        if "-" in grp:
            groups.add(grp.split("-", 1)[0])
        alias = _pool_alias(agent_name, grp)
        if alias and grp not in p_tiers:
            groups.add(alias)
    return groups


def _extract_pool_window(agent_name: str, pool_group: str, window: str, agent_state: dict) -> dict | None:
    """Extract the raw/effective quota window dict `(used_pct, reset_at, observed_at)` for a pool."""
    tiers = agent_state.get("tiers") or {}
    if pool_group == "shared":
        win = agent_state.get(window)
        return win if isinstance(win, dict) and win.get("used_pct") is not None else None

    if window == "session_5h":
        tier_win = tiers.get(f"{pool_group}-5h")
        if isinstance(tier_win, dict) and tier_win.get("used_pct") is not None:
            return tier_win
        if _uses_top_level_fallback(agent_name, pool_group) and not tiers:
            top = agent_state.get("session_5h")
            if isinstance(top, dict) and top.get("used_pct") is not None:
                return top
        return None

    for key in (f"{pool_group}-weekly", pool_group):
        tier_win = tiers.get(key)
        if isinstance(tier_win, dict) and tier_win.get("used_pct") is not None:
            return tier_win
    if _uses_top_level_fallback(agent_name, pool_group) and not tiers:
        top = agent_state.get("weekly_7d")
        if isinstance(top, dict) and top.get("used_pct") is not None:
            return top
    return None


def _iter_preset_pools(preset_credit: dict) -> list[tuple[str, str, float]]:
    """Yield `(pool_group, window, prior_credit_usd)` for each preset pool."""
    pools: list[tuple[str, str, float]] = []
    for win in WINDOWS:
        field = f"{win}_credit_usd"
        if field in preset_credit:
            pools.append(("shared", win, float(preset_credit[field])))
    for grp, spec in sorted((preset_credit.get("tiers") or {}).items()):
        for win in WINDOWS:
            field = f"{win}_credit_usd"
            if field in spec:
                pools.append((grp, win, float(spec[field])))
    return pools


def posterior_ceiling_credit_usd(prior_credit_usd: float, s_credit: float, s_frac: float) -> float:
    """Compute the calibrated quota-credit ceiling from observed API list-price usage."""
    if s_frac <= 0.0:
        return float(prior_credit_usd)
    return round((PRIOR_STRENGTH_F0 * prior_credit_usd + s_credit) / (PRIOR_STRENGTH_F0 + s_frac), 6)


def _calibrated_pool_credit(
    agent_name: str,
    effective_plan: str,
    quota_group: str,
    preset_credit: dict,
    manual_credit: dict,
    calibration_pools: dict,
) -> tuple[str, float | None]:
    pool_group, prior, manual = _canonical_pool_group_for_window(
        agent_name, quota_group, "weekly_7d", preset_credit, manual_credit
    )
    if manual is not None:
        return pool_group, manual
    if prior is None:
        return pool_group, None
    pkey = make_pool_key(agent_name, effective_plan, pool_group, "weekly_7d") if effective_plan else ""
    learned = calibration_pools.get(pkey)
    return pool_group, posterior_ceiling_credit_usd(
        prior,
        float(learned["s_credit"]) if learned else 0.0,
        float(learned["s_frac"]) if learned else 0.0,
    )


def _pool_cost_metadata(
    agent_name: str,
    agent_cfg: dict,
    detected_plan: str | None,
    quota_group: str,
    calibration_pools: dict,
) -> dict:
    """Allocate weekly subscription cost across calibrated weekly credit ceilings."""
    effective_plan, preset_credit, manual_credit, effective_credit = resolve_plan_credit_sources(
        agent_name, agent_cfg, detected_plan
    )
    monthly_cost = resolve_plan_monthly_cost(agent_name, agent_cfg, detected_plan)
    weekly_cost = monthly_cost * 7.0 / 30.0 if monthly_cost is not None else None
    result = {
        "monthly_cost_usd": monthly_cost,
        "weekly_cost_usd": weekly_cost,
        "pool_weekly_cost_usd": None,
        "calibrated_weekly_credit_usd": None,
        "cost_per_credit": 1.0 if monthly_cost is None else 0.0 if monthly_cost == 0.0 else 1.0,
    }
    if monthly_cost is None or monthly_cost == 0.0:
        return result

    groups = set(effective_credit.get("tiers") or {})
    if "weekly_7d_credit_usd" in effective_credit:
        groups.add("shared")
    pool_ceilings: dict[str, float] = {}
    for group in sorted(groups):
        pool_group, credit = _calibrated_pool_credit(
            agent_name, effective_plan, group, preset_credit, manual_credit, calibration_pools
        )
        if credit is not None:
            pool_ceilings[pool_group] = credit
    total_credit = sum(pool_ceilings.values())
    if total_credit <= 0.0:
        return result

    target_group, target_credit = _calibrated_pool_credit(
        agent_name, effective_plan, quota_group, preset_credit, manual_credit, calibration_pools
    )
    if target_credit is None:
        target_credit = pool_ceilings.get(target_group)
    if target_credit is None and len(pool_ceilings) == 1:
        target_group, target_credit = next(iter(pool_ceilings.items()))
    if target_credit is None or target_credit <= 0.0:
        return result

    pool_weekly_cost = weekly_cost * target_credit / total_credit
    result.update(
        pool_weekly_cost_usd=pool_weekly_cost,
        calibrated_weekly_credit_usd=target_credit,
        cost_per_credit=pool_weekly_cost / target_credit,
    )
    return result


def refresh_calibration_tokens(config, agent_name, now_dt):
    """Read transcripts outside the usage and calibration locks once a calibration store exists."""
    if agent_name not in ("codex", "claude"):
        return None
    from .token_ledger import scan_tokens

    with _skip_unwritable_spool(config):
        if calibration_path(config).is_file():
            # Honor the usage command's clock even when replaying a historical reading.
            finished = set()
            for _ in scan_tokens(config, agent=agent_name, now=now_dt, finished=finished):
                pass
            # A failed scan can leave an older "complete" row with the very same --now.
            return now_dt if agent_name in finished else None
    return None


def _local_interval_credit(config, agent, login, state, preset, group, previous, current, sweep_at):
    """Price a whole (previous, current] interval or return None for uncertain coverage."""
    if sweep_at is None:
        return None
    from .token_ledger import read_token_snapshot

    # Snapshot filters apply to slice starts. Include the buckets containing both endpoints.
    progress, slices = read_token_snapshot(
        config, agent=agent, login=login,
        since=int(previous.timestamp() // 600) * 600,
        until=(int(current.timestamp() // 600) + 1) * 600,
    )
    # A concurrent sweep can replace progress between the refresh and this snapshot.
    if progress["status"] != "complete" or parse_timestamp(progress["sweep_at"]) != sweep_at or sweep_at < current:
        return None

    provider = {"codex": "openai", "claude": "anthropic"}[agent]
    credits = []
    for row in slices:
        first, last = parse_timestamp(row["first_at"]), parse_timestamp(row["last_at"])
        if last <= previous or first > current:
            continue
        model = row["model"]
        if not model:
            return None
        if group not in _model_pool_groups(agent, model, state, preset):
            continue
        if first <= previous or last > current:
            # There is no way to split a bucket's counts at a measurement.
            return None
        if row["speed"] not in (None, "standard") or row["service_tier"] not in (None, "standard", "default"):
            return None
        price = resolve_price(model, first)
        if not price or price["provider"] != provider or price != resolve_price(model, last):
            return None
        credits.extend(row[key] * price["rates"][key] for key in RATE_CATEGORIES)
    return math.fsum(credits) / 1_000_000 if credits else None


def record_usage_calibration_snapshot(
    config,
    agent_name: str,
    agent_state: dict,
    now_dt: datetime,
    *, sweep_at: datetime | None = None,
) -> dict | None:
    """Update empirical calibration pools for `agent_name` under `_usage_locked(config)`."""
    with _skip_unwritable_spool(config):
        with _calibration_locked(config):
            return _record_usage_calibration_snapshot_unlocked(config, agent_name, agent_state, now_dt, sweep_at)
    return None


def _record_usage_calibration_snapshot_unlocked(
    config,
    agent_name: str,
    agent_state: dict,
    now_dt: datetime,
    sweep_at: datetime | None,
) -> dict | None:
    """Advance snapshot anchors and match intervals (caller holds `_calibration_locked`)."""
    from .usage import EPOCH_TIMESTAMP, _agent_login_key

    login = _agent_login_key(agent_name)
    agent_cfg = config.agents[agent_name]
    effective_plan, preset_credit, manual_credit, _ = resolve_plan_credit_sources(
        agent_name, agent_cfg, agent_state.get("detected_plan")
    )
    if not effective_plan:
        return None
    preset_pools = _iter_preset_pools(preset_credit)
    if not preset_pools:
        return None

    cal_store = read_calibration_store(config)
    dirty = False
    telemetry_loaded = False
    obs_by_decision: dict[str, dict] = {}
    observations: list[dict] = []
    routes: list[dict] = []

    for pool_group, window, prior_credit_usd in preset_pools:
        _, _, manual_credit_usd = _canonical_pool_group_for_window(
            agent_name, pool_group, window, preset_credit, manual_credit
        )
        if manual_credit_usd is not None:
            # Explicit manual `[agents.<name>].credit` overrides remain exact and uncalibrated.
            continue

        win = _extract_pool_window(agent_name, pool_group, window, agent_state)
        if win is None or win.get("used_pct") is None:
            continue

        obs_iso = (
            win.get("measured_at")
            or win.get("observed_at")
            or agent_state.get("updated_at")
            or format_timestamp(now_dt)
        )
        if obs_iso == EPOCH_TIMESTAMP:  # data from before a clock change has no usable time
            continue
        curr_snap = {
            **({"login_key": login} if login else {}),
            "observed_at": format_timestamp(parse_timestamp(obs_iso, "calibration snapshot observed_at")),
            "used_pct": float(win["used_pct"]),
            "reset_at": (
                format_timestamp(parse_timestamp(win["reset_at"], "calibration snapshot reset_at"))
                if win.get("reset_at") is not None
                else None
            ),
        }

        pkey = make_pool_key(agent_name, effective_plan, pool_group, window)
        pool = cal_store["pools"].get(pkey)
        if pool is None:
            cal_store["pools"][pkey] = {
                "agent": agent_name,
                "plan": effective_plan,
                "quota_group": pool_group,
                "window": window,
                "s_credit": 0.0,
                "s_frac": 0.0,
                "matched_intervals": 0,
                "rejected_outliers": 0,
                "updated_at": curr_snap["observed_at"],
                "last_snapshot": curr_snap,
            }
            dirty = True
            continue

        prev_snap = pool.get("last_snapshot")
        if prev_snap is None or prev_snap.get("login_key") != login:
            pool["last_snapshot"] = curr_snap
            dirty = True
            continue

        t_prev = parse_timestamp(prev_snap["observed_at"])
        t_curr = parse_timestamp(curr_snap["observed_at"])
        if t_curr <= t_prev:
            continue

        # Detect window reset / rollover (tolerating <600s reset_at jitter).
        rolled_over = False
        if curr_snap["used_pct"] < prev_snap["used_pct"] - 1e-6:
            rolled_over = True
        elif prev_snap["reset_at"] is not None and t_curr >= parse_timestamp(prev_snap["reset_at"]):
            rolled_over = True
        elif prev_snap["reset_at"] is not None and curr_snap["reset_at"] is not None:
            drift = abs(
                (parse_timestamp(curr_snap["reset_at"]) - parse_timestamp(prev_snap["reset_at"])).total_seconds()
            )
            if drift >= RESET_JITTER_TOLERANCE_SECONDS:
                rolled_over = True
        elif (prev_snap["reset_at"] is None) != (curr_snap["reset_at"] is None):
            rolled_over = True

        if rolled_over:
            pool["last_snapshot"] = curr_snap
            dirty = True
            continue

        delta_used_pct = curr_snap["used_pct"] - prev_snap["used_pct"]
        if delta_used_pct < MIN_DELTA_USED_PCT:
            # Keep `last_snapshot` anchored at `t_prev` so sub-0.25% steps accumulate cleanly.
            continue

        if not telemetry_loaded:
            obs_by_decision, observations, routes = _collect_telemetry_sources(config)
            obs_by_exec_id = {obs["id"]: obs for obs in observations}
            telemetry_loaded = True

        # `hold_anchor`: an execution is still running at `t_curr`, so keep the anchor at `t_prev`
        # until a later snapshot covers its whole span. `contaminated`: part of an execution's
        # quota falls outside `(t_prev, t_curr]`, so skip the interval but advance the anchor.
        non_cancelled_decisions = {
            r["decision_id"]
            for r in routes
            if r["agent"] == agent_name
            and r.get("decision_id")
            and r.get("close_status") != "cancelled"
            and pool_group in _model_pool_groups(agent_name, r["model"], agent_state, preset_credit)
            and (
                not r.get("linked_execution_id")
                or obs_by_exec_id.get(r["linked_execution_id"]) is None
                or obs_by_exec_id.get(r["linked_execution_id"]) is obs_by_decision.get(r["decision_id"])
            )
        }
        hold_anchor = False
        contaminated = False
        for route in routes:
            if route["agent"] != agent_name:
                continue
            if route.get("close_status") == "cancelled" and route.get("decision_id") in non_cancelled_decisions:
                continue
            if pool_group not in _model_pool_groups(agent_name, route["model"], agent_state, preset_credit):
                continue
            r_created = route["created_dt"]
            if r_created > t_curr:
                continue
            # The linked observation is the route's own run; a receipt it corrects is not counted.
            r_obs = obs_by_exec_id.get(route["linked_execution_id"]) if route.get("linked_execution_id") else None
            if r_obs is None and route["decision_id"]:
                r_obs = obs_by_decision.get(route["decision_id"])
            if r_obs is not None:
                end_dt = r_obs["observed_dt"]
            elif route.get("closed_dt") is not None:
                if route.get("close_status") == "cancelled":
                    continue
                if route.get("credit_usd") is None or route["credit_usd"] <= 0.0:
                    # An unscored, unpriced close leaves its quota unmeasured.
                    if r_created < t_curr and route["closed_dt"] > t_prev:
                        contaminated = True
                    continue
                end_dt = route["closed_dt"]
            else:
                from .liveness import is_process_alive

                owner_proc = route.get("owner_process")
                owner_alive = (
                    False
                    if route.get("stale")
                    else (is_process_alive(owner_proc) if isinstance(owner_proc, dict) else True)
                )
                if owner_alive and (t_curr - r_created).total_seconds() <= UNOBSERVED_ROUTE_TTL_SECONDS:
                    hold_anchor = True
                    break
                # Exited or expired and never observed: contaminate only the interval it overlapped,
                # so an abandoned route never deadlocks later intervals.
                if (t_prev - r_created).total_seconds() < UNOBSERVED_ROUTE_TTL_SECONDS:
                    contaminated = True
                continue
            if r_created < t_curr < end_dt:
                hold_anchor = True
                break
            if r_created < t_prev < end_dt:
                contaminated = True
        if hold_anchor:
            continue

        # Advance `last_snapshot` so `[t_prev, t_curr]` is evaluated at most once.
        pool["last_snapshot"] = curr_snap
        dirty = True
        if contaminated:
            continue

        interval_obs = [
            obs
            for obs in observations
            if obs["agent"] == agent_name
            and t_prev < obs["observed_dt"] <= t_curr
            and pool_group in _model_pool_groups(agent_name, obs["model"], agent_state, preset_credit)
        ]
        if any(obs["credit_usd"] is None or obs["credit_usd"] <= 0.0 for obs in interval_obs):
            continue

        # Reconciled routes are a lower bound on local work, never an additional charge.
        known_credit = sum(obs["credit_usd"] for obs in interval_obs)
        interval_credit_usd = _local_interval_credit(
            config, agent_name, login, agent_state, preset_credit, pool_group, t_prev, t_curr, sweep_at
        )
        if interval_credit_usd is None or round(interval_credit_usd, 9) < round(known_credit, 9):
            continue
        delta_frac = delta_used_pct / 100.0
        implied_ceiling = interval_credit_usd / delta_frac
        if not (OUTLIER_MIN_FACTOR * prior_credit_usd <= implied_ceiling <= OUTLIER_MAX_FACTOR * prior_credit_usd):
            pool["rejected_outliers"] = pool.get("rejected_outliers", 0) + 1
            pool["updated_at"] = curr_snap["observed_at"]
            continue

        s_credit = pool["s_credit"] + interval_credit_usd
        s_frac = pool["s_frac"] + delta_frac
        if s_frac > MAX_SAMPLE_WINDOWS_FMAX:
            decay = MAX_SAMPLE_WINDOWS_FMAX / s_frac
            s_credit *= decay
            s_frac = MAX_SAMPLE_WINDOWS_FMAX

        pool["s_credit"] = round(s_credit, 9)
        pool["s_frac"] = round(s_frac, 9)
        pool["matched_intervals"] = pool["matched_intervals"] + 1
        pool["updated_at"] = curr_snap["observed_at"]

    if dirty:
        return write_calibration_store(config, cal_store)
    return cal_store


def reset_calibration_snapshots(config, agents: list[str]) -> None:
    """Clear `last_snapshot` anchors for cleared agents while retaining learned pool priors."""
    with _skip_unwritable_spool(config):
        with _calibration_locked(config):
            exists = calibration_path(config).exists()
            if not exists and _shared_spool_dir(config) is None:
                return
            cal_store = read_calibration_store(config)
            target_set = set(agents)
            targeted = [pool for pool in cal_store["pools"].values() if pool["agent"] in target_set]
            anchored = [pool for pool in targeted if pool["last_snapshot"] is not None]
            for pool in anchored:
                pool["last_snapshot"] = None
            # Persisting a seed stops a later reseed from restoring what was just cleared.
            if anchored or (targeted and not exists):
                write_calibration_store(config, cal_store)


def credit_reserve_usd(agent_cfg: dict, *, is_host: bool) -> float:
    """Quota credit kept in every window: the routing root's own reserve plus the margin for any root."""
    host_reserve = agent_cfg["host_reserve_credit_usd"] if is_host else 0.0
    return host_reserve + agent_cfg["min_remaining_credit_usd"]


def nominal_reserve_pct(
    agent_cfg: dict,
    pool_group: str,
    window: str,
    *,
    is_host: bool = False,
) -> float:
    """Nominal percentage cutoff reserve `max(0.0, 100.0 - eff_lim)` for `(pool_group, window, is_host)`."""
    max_session = float(agent_cfg.get("max_session_used_pct", 90.0))
    max_weekly = float(agent_cfg.get("max_weekly_used_pct", 95.0))
    max_tier = float(agent_cfg.get("max_tier_used_pct", 95.0))
    host_reserve_pct = float(agent_cfg.get("host_reserve_pct", 0.0))

    target_base_lim = max_session if window == "session_5h" else max_weekly
    if is_host:
        host_base_lim = max(0.0, target_base_lim - host_reserve_pct)
        eff_lim = host_base_lim if pool_group == "shared" else min(max_tier, host_base_lim)
    else:
        eff_lim = target_base_lim if pool_group == "shared" else min(max_tier, target_base_lim)
    return max(0.0, 100.0 - eff_lim)


def resolve_calibrated_quota_credit(
    agent_name: str,
    agent_cfg: dict,
    effective_state: dict,
    quota_group: str,
    s5_win: dict,
    w7_win: dict,
    *,
    is_host: bool = False,
    reserve_pct: float | None = None,
    reserve_credit_usd: float = 0.0,
    calibration_store: dict | None = None,
    quota_pools: list[tuple[str, dict, dict]] | None = None,
    reserved_credit_by_pool: dict[tuple[str, str], float] | None = None,
) -> tuple[dict | None, dict | None, list[tuple[str, str]]]:
    """Return `(credit_budget, credit_calibration_meta, unknown_ceiling_windows)` for `(agent_name, quota_group)`.

    Every consumed window with a known credit ceiling holds back the larger of its nominal
    percentage cutoff reserve (or an explicit `reserve_pct` override) of that ceiling and
    `reserve_credit_usd` USD, never their sum.
    `unknown_ceiling_windows` lists the consumed `(pool_group, window)` pairs without a known
    ceiling, where no credit reserve can apply.
    """
    effective_plan, preset_credit, manual_credit, _ = resolve_plan_credit_sources(
        agent_name, agent_cfg, effective_state.get("detected_plan")
    )
    pools = (calibration_store or {}).get("pools") or {}
    cost_meta = _pool_cost_metadata(
        agent_name, agent_cfg, effective_state.get("detected_plan"), quota_group, pools
    )
    consumed_pools = quota_pools if quota_pools else [(quota_group, s5_win, w7_win)]

    windows_meta: dict[str, dict] = {}
    rem_by_win: dict[str, float | None] = {"session_5h": None, "weekly_7d": None}
    unknown_ceiling_windows: list[tuple[str, str]] = []

    for window, win_idx in (("session_5h", 1), ("weekly_7d", 2)):
        best_rem: float | None = None
        best_meta: dict | None = None
        seen_pool_groups: set[str] = set()

        for pool_entry in consumed_pools:
            q_group = pool_entry[0]
            win_dict = pool_entry[win_idx]
            pool_group, prior_credit_usd, manual_credit_usd = _canonical_pool_group_for_window(
                agent_name, q_group, window, preset_credit, manual_credit
            )
            if pool_group in seen_pool_groups:
                continue
            seen_pool_groups.add(pool_group)

            if manual_credit_usd is not None:
                total_credit_usd = manual_credit_usd
                s_frac = 0.0
                matched = 0
                is_manual = True
            elif prior_credit_usd is not None:
                pkey = make_pool_key(agent_name, effective_plan, pool_group, window) if effective_plan else ""
                pool = pools.get(pkey)
                s_credit = float(pool["s_credit"]) if pool else 0.0
                s_frac = float(pool["s_frac"]) if pool else 0.0
                matched = int(pool["matched_intervals"]) if pool else 0
                total_credit_usd = posterior_ceiling_credit_usd(prior_credit_usd, s_credit, s_frac)
                is_manual = False
            else:
                unknown_ceiling_windows.append((pool_group, window))
                continue

            win_reserve_pct = (
                float(reserve_pct)
                if reserve_pct is not None
                else nominal_reserve_pct(agent_cfg, pool_group, window, is_host=is_host)
            )
            # The stricter reserve applies: percentage and credit reserves never add up.
            held_back_usd = max(total_credit_usd * win_reserve_pct / 100.0, reserve_credit_usd)
            reserved_usd = round(
                max(0.0, float((reserved_credit_by_pool or {}).get((pool_group, window), 0.0))), 6
            )
            used_pct = win_dict.get("used_pct") if isinstance(win_dict, dict) else None
            if used_pct is not None:
                # Without any reserve or in-flight reservation this is bit-identical to the unreserved balance.
                remaining_credit_usd = round(
                    max(
                        0.0,
                        (100.0 - float(used_pct)) / 100.0 * total_credit_usd
                        - held_back_usd
                        - reserved_usd,
                    ),
                    6,
                )
            else:
                remaining_credit_usd = None

            meta = {
                "pool_group": pool_group,
                "prior_credit_usd": prior_credit_usd,
                "calibrated_credit_usd": total_credit_usd,
                "effective_sample_windows": round(s_frac, 6),
                "matched_intervals": matched,
                "manual_override": is_manual,
                "used_pct": used_pct,
                "remaining_credit_usd": remaining_credit_usd,
                "reserve_credit_usd": round(held_back_usd, 6),
            }
            if reserved_usd > 0.0:
                meta["reserved_credit_usd"] = reserved_usd
            if window == "weekly_7d":
                meta["weekly_cost_usd"] = cost_meta["pool_weekly_cost_usd"]
                meta["cost_per_credit"] = cost_meta["cost_per_credit"]

            if best_meta is None:
                best_rem = remaining_credit_usd
                best_meta = meta
            elif remaining_credit_usd is not None and (best_rem is None or remaining_credit_usd < best_rem):
                best_rem = remaining_credit_usd
                best_meta = meta

        if best_meta is None:
            continue
        rem_by_win[window] = best_rem
        windows_meta[window] = best_meta

    if not windows_meta:
        return None, {"plan": effective_plan or None, **cost_meta}, unknown_ceiling_windows

    present = [x for x in (rem_by_win["session_5h"], rem_by_win["weekly_7d"]) if x is not None]
    credit_budget = None
    available_credit_usd = min(present) if present else None
    if present:
        credit_budget = {"available_credit_usd": available_credit_usd}
        if rem_by_win["session_5h"] is not None:
            credit_budget["session_5h_remaining_credit_usd"] = rem_by_win["session_5h"]
        if rem_by_win["weekly_7d"] is not None:
            credit_budget["weekly_7d_remaining_credit_usd"] = rem_by_win["weekly_7d"]

    calibration_meta = {
        "plan": effective_plan or None,
        "available_credit_usd": available_credit_usd,
        **cost_meta,
        **windows_meta,
    }
    return credit_budget, calibration_meta, unknown_ceiling_windows


def build_agent_calibration_summary(
    agent_name: str,
    agent_cfg: dict,
    effective_state: dict,
    *,
    is_host: bool = False,
    calibration_store: dict | None = None,
    reserved_credit_by_pool: dict[tuple[str, str], float] | None = None,
) -> dict[str, dict]:
    """Build per-`quota_group` calibration summary for `agent_name`."""
    _, preset_credit, manual_credit, _ = resolve_plan_credit_sources(
        agent_name, agent_cfg, effective_state.get("detected_plan")
    )
    reserve_credit = credit_reserve_usd(agent_cfg, is_host=is_host)

    groups: list[str] = []
    if any(k in preset_credit for k in ("session_5h_credit_usd", "weekly_7d_credit_usd")) or any(
        k in manual_credit for k in ("session_5h_credit_usd", "weekly_7d_credit_usd")
    ):
        groups.append("shared")
    for grp in sorted(set(preset_credit.get("tiers") or {}) | set(manual_credit.get("tiers") or {})):
        if grp not in groups:
            groups.append(grp)

    out: dict[str, dict] = {}
    tiers = effective_state.get("tiers") or {}
    for grp in groups:
        if grp == "shared":
            s5 = effective_state.get("session_5h") or {"used_pct": None, "reset_at": None}
            w7 = effective_state.get("weekly_7d") or {"used_pct": None, "reset_at": None}
        else:
            s5 = tiers.get(f"{grp}-5h") or (
                effective_state.get("session_5h")
                if _uses_top_level_fallback(agent_name, grp) and not tiers
                else {"used_pct": None, "reset_at": None}
            )
            w7 = (
                tiers.get(f"{grp}-weekly")
                or tiers.get(grp)
                or (
                    effective_state.get("weekly_7d")
                    if _uses_top_level_fallback(agent_name, grp) and not tiers
                    else {"used_pct": None, "reset_at": None}
                )
            )
        _, meta, _ = resolve_calibrated_quota_credit(
            agent_name,
            agent_cfg,
            effective_state,
            grp,
            s5,
            w7,
            is_host=is_host,
            reserve_credit_usd=reserve_credit,
            calibration_store=calibration_store,
            reserved_credit_by_pool=reserved_credit_by_pool,
        )
        if meta is not None:
            out[grp] = meta
    return out
