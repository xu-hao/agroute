"""Offline calling-agent price store (`<state_root>/prices.json`) and `price_request` builder.

`agroute` never fetches prices from the network. When model discovery surfaces a model key
missing from user configuration, the built-in catalog, and non-expired `<state_root>/prices.json`
(or whose `prices.json` entry has expired), `agroute` emits a deterministic `price_request`
payload for the calling agent to fulfill via `agr prices resolve --file <path>`.

A resolution is also saved in the user spool (`<spool_dir>/prices.json`, same format), which
every repository of the user reads, so one lookup serves them all. An explicit state directory
or a disabled spool neither reads nor writes that file.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
import fcntl
import json
from pathlib import Path
import re

from .adapters import get_adapter
from .calibration import _shared_spool_dir
from .files import atomic_write
from .pricing import RATE_CATEGORIES, _CATALOG, cell_price, resolve_price
from .state import check, claim, identity_locked
from .validation import AgRouteError, format_timestamp, keys, number, parse_timestamp, table, text

SNAPSHOT_FORMAT = "agroute-price-snapshot-v2"
REQUEST_FORMAT = "agroute-price-request-v1"
PENDING_FORMAT = "agroute-price-pending-v1"
RESOLVE_REPORT_FORMAT = "agroute-price-resolve-v1"
SHOW_FORMAT = "agroute-price-show-v1"

DEFAULT_PRICED_TTL_DAYS = 30
DEFAULT_ALIAS_TTL_DAYS = 30
DEFAULT_UNLISTED_TTL_DAYS = 1

VALID_STATUSES = ("priced", "alias", "unlisted")

PRICE_REQUEST_CONTRACT = (
    "Resolve every entry in `unpriced_models` and write a JSON object "
    '`{"models": {"<key>": <resolution>, ...}}` to a local file, then run '
    "`agr prices resolve --file <path> --json`. "
    'Before marking any model `"unlisted"`, you MUST perform a live web lookup against official '
    "first-party provider pricing pages; never guess from training data or mark a model "
    '`"unlisted"` when offline. '
    "Each `<resolution>` must use one of three statuses:\n"
    '1. `"priced"`: official first-party provider list pricing in USD per 1M tokens across all six '
    "categories (`input`, `output`, `cache_read`, `cache_write`, `cache_write_5m`, `cache_write_1h`; "
    "for Anthropic set `cache_write` = `cache_write_5m`; for OpenAI set all three cache-write fields "
    "to the 30-minute write rate; for Google or listings without a cache-write fee set all three "
    "cache-write fields equal to `input`): "
    '`{"status": "priced", "provider": "<anthropic|openai|google|...>", "source": "<official URL>", '
    '"rates": {"input": ..., "output": ..., "cache_read": ..., "cache_write": ..., '
    '"cache_write_5m": ..., "cache_write_1h": ...}}` (default TTL: 30 days).\n'
    '2. `"alias"`: internal harness/orchestrator wrapper backed by a known catalog family key '
    '(produces a labelled `guess:` card): '
    '`{"status": "alias", "alias_of": "<catalog_key>", "reason": "<why this maps to alias_of>"}` '
    "(default TTL: 30 days).\n"
    '3. `"unlisted"`: internal/experimental model confirmed absent from official provider pricing '
    "via a live web lookup, with no clear catalog alias (short negative cache so the model stays "
    "unpriced without re-prompting until expiry): "
    '`{"status": "unlisted", "reason": "<why unlisted>", "checked_sources": ["<official URL>", ...]}` '
    "(default TTL: 1 day)."
)


def snapshot_path(config) -> Path:
    return config.state_root / "prices.json"


def shared_snapshot_path(config) -> Path | None:
    """The per-user file every repository reads, or `None` when this state is isolated."""
    spool = _shared_spool_dir(config)
    return None if spool is None else spool / "prices.json"


def _validate_model_key(raw_key: str, where: str) -> str:
    key = text(raw_key, where, max_length=200)
    if "/" in key or ":" in key or key.strip() != key:
        raise AgRouteError(f"{where}: expected bare catalog key without agent prefix, got {raw_key!r}")
    return key


def _validate_checked_sources(raw_sources: object, where: str) -> list[str]:
    if not isinstance(raw_sources, list) or not raw_sources:
        raise AgRouteError(f"{where}: expected a list with at least one checked source URL")
    urls: list[str] = []
    for idx, item in enumerate(raw_sources):
        url = text(item, f"{where}[{idx}]", max_length=512).strip()
        if not (url.startswith("http://") or url.startswith("https://")) or len(url.split("://", 1)[1].strip("/")) == 0:
            raise AgRouteError(f"{where}[{idx}]: expected an http:// or https:// URL, got {url!r}")
        if url not in urls:
            urls.append(url)
    return urls


def _validate_entry(model: str, raw_entry: dict, where: str, *, default_now: datetime | None = None) -> dict:
    table(raw_entry, where)
    status = raw_entry.get("status")
    if status not in VALID_STATUSES:
        raise AgRouteError(f"{where}.status: expected one of {list(VALID_STATUSES)}, got {status!r}")

    optional_time = ["resolved_at", "expires_at"] if default_now is not None else []
    required_time = [] if default_now is not None else ["resolved_at", "expires_at"]

    if status == "priced":
        keys(raw_entry, ["status", "provider", "source", "rates", *required_time], optional_time, where=where)
    elif status == "alias":
        keys(raw_entry, ["status", "alias_of", "reason", *required_time], optional_time, where=where)
    elif default_now is not None:
        keys(raw_entry, ["status", "reason", "checked_sources"], optional_time, where=where)
    else:
        keys(raw_entry, ["status", "reason", *required_time], ["checked_sources"], where=where)

    if raw_entry.get("resolved_at") is not None:
        resolved_dt = parse_timestamp(raw_entry["resolved_at"], f"{where}.resolved_at")
        resolved_iso = format_timestamp(resolved_dt)
    elif default_now is not None:
        resolved_dt = default_now
        resolved_iso = format_timestamp(resolved_dt)
    else:
        raise AgRouteError(f"{where}.resolved_at: required")

    if raw_entry.get("expires_at") is not None:
        expires_dt = parse_timestamp(raw_entry["expires_at"], f"{where}.expires_at")
        expires_iso = format_timestamp(expires_dt)
    elif default_now is not None:
        ttl_days = (
            DEFAULT_UNLISTED_TTL_DAYS
            if status == "unlisted"
            else DEFAULT_ALIAS_TTL_DAYS
            if status == "alias"
            else DEFAULT_PRICED_TTL_DAYS
        )
        expires_dt = resolved_dt + timedelta(days=ttl_days)
        expires_iso = format_timestamp(expires_dt)
    else:
        raise AgRouteError(f"{where}.expires_at: required")

    if expires_dt <= resolved_dt:
        raise AgRouteError(f"{where}.expires_at: must be strictly after resolved_at ({resolved_iso})")

    if status == "priced":
        provider = text(raw_entry["provider"], f"{where}.provider", max_length=64)
        source = text(raw_entry["source"], f"{where}.source", max_length=512)
        rates_raw = table(raw_entry["rates"], f"{where}.rates")
        keys(rates_raw, RATE_CATEGORIES, where=f"{where}.rates")
        rates = {
            cat: number(rates_raw[cat], f"{where}.rates.{cat}", nonnegative=True)
            for cat in RATE_CATEGORIES
        }
        return {
            "status": "priced",
            "provider": provider,
            "source": source,
            "resolved_at": resolved_iso,
            "expires_at": expires_iso,
            "resolved": resolved_dt,
            "expires": expires_dt,
            "rates": rates,
        }

    if status == "alias":
        alias_of = _validate_model_key(raw_entry["alias_of"], f"{where}.alias_of")
        if alias_of == model:
            raise AgRouteError(f"{where}.alias_of: model {model!r} cannot alias itself")
        reason = text(raw_entry["reason"], f"{where}.reason", max_length=512)
        return {
            "status": "alias",
            "alias_of": alias_of,
            "reason": reason,
            "resolved_at": resolved_iso,
            "expires_at": expires_iso,
            "resolved": resolved_dt,
            "expires": expires_dt,
        }

    reason = text(raw_entry["reason"], f"{where}.reason", max_length=512)
    entry = {
        "status": "unlisted",
        "reason": reason,
        "resolved_at": resolved_iso,
        "expires_at": expires_iso,
        "resolved": resolved_dt,
        "expires": expires_dt,
    }
    if "checked_sources" in raw_entry:
        entry["checked_sources"] = _validate_checked_sources(
            raw_entry["checked_sources"],
            f"{where}.checked_sources",
        )
    return entry


def _strip_runtime_fields(entry: dict) -> dict:
    return {k: deepcopy(v) for k, v in entry.items() if k not in ("resolved", "expires")}


def _validate_alias_targets(models: dict[str, dict], where: str) -> None:
    """Verify every alias chain terminates at a known `_CATALOG` or `priced` model without cycles."""
    for start_key, entry in models.items():
        if entry["status"] == "alias":
            _validate_alias_chain(models, start_key, where)


def _validate_alias_chain(models: dict[str, dict], start_key: str, where: str) -> None:
    seen = {start_key}
    cur = models[start_key]["alias_of"]
    while True:
        if cur in seen:
            raise AgRouteError(f"{where}.{start_key}.alias_of: circular alias chain involving {cur!r}")
        seen.add(cur)
        target_entry = models.get(cur)
        if target_entry is not None:
            if target_entry["status"] == "priced":
                break
            if target_entry["status"] == "alias":
                cur = target_entry["alias_of"]
                continue
            builtin_entry = _CATALOG.get(cur)
            if builtin_entry is not None and any(
                period[0] >= target_entry["resolved"] for period in builtin_entry["periods"]
            ):
                break
            raise AgRouteError(
                f"{where}.{start_key}.alias_of: target {cur!r} is marked 'unlisted' and has no price"
            )
        if cur in _CATALOG:
            break
        raise AgRouteError(
            f"{where}.{start_key}.alias_of: unknown target {cur!r} (expected a built-in catalog key or 'priced' entry)"
        )


def _validate_snapshot(raw: dict, path: Path) -> dict:
    where = f"price snapshot {path}"
    table(raw, where)
    keys(raw, ["format", "updated_at", "models"], where=where)
    if raw["format"] != SNAPSHOT_FORMAT:
        raise AgRouteError(f"{where}: unsupported format {raw['format']!r}")
    updated = parse_timestamp(raw["updated_at"], f"{where}.updated_at")
    models_raw = table(raw["models"], f"{where}.models")
    models: dict[str, dict] = {}
    for model_key, entry_raw in models_raw.items():
        key = _validate_model_key(model_key, f"{where}.models.{model_key}")
        models[key] = _validate_entry(key, entry_raw, f"{where}.models.{key}", default_now=None)
    _validate_alias_targets(models, f"{where}.models")
    return {
        "format": SNAPSHOT_FORMAT,
        "updated_at": format_timestamp(updated),
        "updated": updated,
        "models": models,
    }


def read_snapshot(config) -> dict | None:
    """Return the validated price snapshot at `<state_root>/prices.json`, or `None` if absent."""
    check(config)
    path = snapshot_path(config)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise AgRouteError(
            f"price snapshot: invalid JSON at {path}: {exc}; repair with agr prices resolve --file <path>"
        ) from exc
    try:
        return _validate_snapshot(raw, path)
    except AgRouteError as exc:
        raise AgRouteError(f"{exc}; repair with agr prices resolve --file <path>") from exc


# How far after a save's own time a shared entry may be resolved and still count as a newer
# lookup: saves overlap and clocks differ a little. One resolved later than that was written
# with a clock set far ahead, and an entry in force replaces it.
SHARED_CLOCK_ALLOWANCE = timedelta(hours=1)

# The shared file as another version of agroute writes it; anything else unreadable is damage.
_OTHER_FORMAT = re.compile(r"agroute-price-snapshot-v\d{1,9}")


def _in_force(entry: dict, at: datetime) -> bool:
    return entry["resolved"] <= at < entry["expires"]


def _load_shared(path: Path) -> tuple[dict, tuple[str, str] | None]:
    """Return `(snapshot, problem)` for the shared file, whatever it holds.

    Unlike a repository's file, the shared one is a set of independent entries from many
    writers: each is validated on its own and aliases are not followed, so a bad entry or an
    alias without a target costs only itself. `problem` is `None` or `(kind, description)`:
    an `unreadable` file and another version's `format` are left as they are, `damaged`
    content and invalid `entries` are dropped by the next save.
    """
    snapshot = {"exists": True, "updated_at": None, "models": {}}
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return {**snapshot, "exists": False}, None
    except OSError as exc:
        return snapshot, ("unreadable", f"cannot read {path}: {exc}")
    try:
        raw = json.loads(content.decode("utf-8"))
    except Exception as exc:  # any content at all: bad encoding, bad syntax, nesting too deep to parse
        return snapshot, ("damaged", f"{path} is not valid JSON ({type(exc).__name__})")
    declared = raw.get("format") if isinstance(raw, dict) else None
    if declared != SNAPSHOT_FORMAT and isinstance(declared, str) and _OTHER_FORMAT.fullmatch(declared):
        return snapshot, ("format", f"{path} has format {declared!r}, which this version does not read")
    if declared != SNAPSHOT_FORMAT or not isinstance(raw.get("models"), dict):
        return snapshot, ("damaged", f"{path} is not a price snapshot")
    if isinstance(raw.get("updated_at"), str):
        snapshot["updated_at"] = raw["updated_at"]
    invalid = []
    for key, raw_entry in raw["models"].items():
        try:
            _validate_model_key(key, "key")
            snapshot["models"][key] = _validate_entry(key, raw_entry, key, default_now=None)
        except Exception:  # not only validation errors: an out-of-range time or number raises its own
            invalid.append(key[:64])
    if invalid:
        shown = ", ".join(repr(key) for key in sorted(invalid)[:3])
        more = f" and {len(invalid) - 3} more" if len(invalid) > 3 else ""
        return snapshot, ("entries", f"invalid entries in {path}: {shown}{more}")
    return snapshot, None


def _read_shared_snapshot(config) -> tuple[dict | None, str | None]:
    """Return `(snapshot, warning)` for the shared file; `(None, None)` for an isolated state."""
    path = shared_snapshot_path(config)
    if path is None:
        return None, None
    snapshot, problem = _load_shared(path)
    return snapshot, None if problem is None else f"shared prices ignored: {problem[1]}"


def read_effective_snapshot(config, at: datetime) -> tuple[dict | None, str | None]:
    """Return `(snapshot, warning)`: the repository's saved prices over the shared ones at `at`.

    For each model the repository's own entry applies while it is in force; otherwise a shared
    entry that is in force applies. What the shared file cannot offer is ignored with a
    warning; the repository's own file is refused as before.
    """
    own = read_snapshot(config)
    shared, warning = _read_shared_snapshot(config)
    if shared is None or not shared["models"]:
        return own, warning
    models = dict(shared["models"])
    for key, entry in (own["models"] if own is not None else {}).items():
        if key not in models or _in_force(entry, at) or not _in_force(models[key], at):
            models[key] = entry
    return {"models": models}, warning


def planned_cell_price(
    config, agent: str, candidate: dict, surface: str, model: str, at: datetime
) -> tuple[dict, str | None]:
    """Return `(price_fields, warning)` for one planned or continuation cell, fully offline.

    Price state never blocks planning or closing. An unreadable `prices.json` matters only when
    no configured price applies; the cell then stays unpriced and the warning says why. An
    unusable shared file is ignored, and the warning says so.
    """
    user_prices = config.agents[agent]["prices"]
    snapshot, warning = None, None
    if not ("usd_per_mtok" in candidate or "rate_card" in candidate or candidate["model"] in user_prices):
        try:
            snapshot, warning = read_effective_snapshot(config, at)
        except AgRouteError as exc:
            return {}, f"rate card unavailable for {model}: {exc}"
    catalog_key = get_adapter(agent).rate_card_key(candidate["model"], candidate["effort"], surface)
    return cell_price(agent, candidate, user_prices, catalog_key, model, at, snapshot), warning


@contextmanager
def _directory_locked(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "prices.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def _prices_locked(config):
    with identity_locked(config), _directory_locked(config.state_root):
        check(config)
        yield


def _alias_targets(resolutions: dict[str, dict], pool: dict[str, dict]) -> dict[str, dict]:
    """Return the entries of `pool` that the aliases among `resolutions` lead to, unchanged."""
    found: dict[str, dict] = {}
    targets = [entry["alias_of"] for entry in resolutions.values() if entry["status"] == "alias"]
    while targets:
        key = targets.pop()
        if key not in found and key in pool:
            found[key] = pool[key]
            if pool[key]["status"] == "alias":
                targets.append(pool[key]["alias_of"])
    return found


def _borrowed_targets(
    incoming: dict[str, dict], merged: dict[str, dict], shared: dict[str, dict], now_dt: datetime
) -> dict[str, dict]:
    """Return the shared entries to copy so that a new alias has a price in the repository's file.

    `merged` is what the save holds without the shared file. Only a target that nothing else
    supplies is looked up: one that is not built in, not in the payload and not in the
    repository's file. Its shared chain is copied whole, unchanged, or not at all: when the
    alias would not pass the repository's check with it, or would still have no price at
    `now_dt`, the target counts as absent, as it is with the shared file switched off. So a
    save that succeeds without the shared file copies nothing, and shared content can only
    supply a missing price, never refuse a save.
    """
    borrowed: dict[str, dict] = {}
    for start_key, entry in incoming.items():
        chain: dict[str, dict] = {}
        key = entry.get("alias_of")
        while key is not None and not (key in merged or key in _CATALOG or key in chain):
            link = shared.get(key)
            if link is None or not _in_force(link, now_dt):
                break
            chain[key] = link
            key = link.get("alias_of")
        if chain:
            trial = {**chain, **merged}
            try:
                _validate_alias_chain(trial, start_key, "")
            except AgRouteError:
                continue
            # A chain may also run into an entry of the repository that is not in force.
            if resolve_price(entry["alias_of"], now_dt, {"models": trial}) is not None:
                borrowed.update(chain)
    return borrowed


def _serializable(models: dict[str, dict], updated_iso: str) -> dict:
    return {
        "format": SNAPSHOT_FORMAT,
        "updated_at": updated_iso,
        "models": {k: _strip_runtime_fields(v) for k, v in sorted(models.items())},
    }


def _write_snapshot(path: Path, serializable: dict) -> None:
    atomic_write(path, json.dumps(serializable, indent=2, sort_keys=True) + "\n")


def _share_resolutions(path: Path, offered: dict[str, dict], named: list[str], now_dt: datetime) -> list[str]:
    """Merge `offered` into the shared file under its lock; return what to warn about.

    One rule decides every entry: it is shared when it is in force at `now_dt` and the file
    holds no unexpired entry for the model that was resolved later, or at the same time with a
    later expiry. Expired entries leave the file. So an old or expired resolution never
    replaces a newer one, and no entry depends on another: aliases are not followed here.
    `now_dt` was fixed before this save waited for its locks, so a shared entry resolved a
    little after it is a newer lookup by an overlapping save and stays. Only one resolved more
    than `SHARED_CLOCK_ALLOWANCE` after `now_dt`, as a clock set far ahead leaves, gives way.
    A warning lists the `named` keys that the rule kept back.

    The repository's own save is already complete, so nothing that fails here is raised.
    """
    try:
        with _directory_locked(path.parent):
            snapshot, problem = _load_shared(path)
            if problem is not None and problem[0] in ("unreadable", "format"):
                return [f"shared prices not updated: {problem[1]}"]
            models = {key: entry for key, entry in snapshot["models"].items() if now_dt < entry["expires"]}
            for key, entry in offered.items():
                current = models.get(key)
                if _in_force(entry, now_dt) and (
                    current is None
                    or current["resolved"] - now_dt > SHARED_CLOCK_ALLOWANCE
                    or (entry["resolved"], entry["expires"]) >= (current["resolved"], current["expires"])
                ):
                    models[key] = entry
            _write_snapshot(path, _serializable(models, format_timestamp(now_dt)))
    except Exception as exc:
        return [f"shared prices not updated at {path}: {exc}"]
    warnings = []
    if problem is not None:
        done = "replaced damaged shared prices" if problem[0] == "damaged" else "removed from shared prices"
        warnings.append(f"{done}: {problem[1]}")
    kept_back = [key for key in named if models.get(key) is not offered[key]]
    if kept_back:
        warnings.append(
            f"not shared: {', '.join(kept_back)} (not in force at {format_timestamp(now_dt)}, "
            "or the shared file holds a newer resolution)"
        )
    return warnings


def build_price_request(config, now_dt: datetime, pending_by_key: dict[str, dict]) -> dict | None:
    """Build an `agroute-price-request-v1` payload from collected pending model metadata, or None."""
    if not pending_by_key:
        return None
    unpriced_models = []
    for key in sorted(pending_by_key):
        info = pending_by_key[key]
        row = {
            "key": key,
            "agents": sorted(info["agents"]),
            "sample_models": sorted(info["sample_models"]),
            "display_names": list(dict.fromkeys(info["display_names"])),
        }
        if info.get("expired_at") is not None:
            row["expired_at"] = info["expired_at"]
        unpriced_models.append(row)
    return {
        "format": REQUEST_FORMAT,
        "evaluated_at": format_timestamp(now_dt),
        "state_path": str(snapshot_path(config)),
        "resolve_command": "agr prices resolve --file <path> --json",
        "unpriced_models": unpriced_models,
        "contract": PRICE_REQUEST_CONTRACT,
    }


def resolve_prices(config, payload: dict, now_dt: datetime) -> dict:
    """Validate calling-agent price resolutions and persist `<state_root>/prices.json` atomically."""
    where = "price resolution"
    table(payload, where)
    keys(payload, ["models"], ["format"], where=where)
    if "format" in payload and payload["format"] not in ("agroute-price-resolution-v1", SNAPSHOT_FORMAT):
        raise AgRouteError(f"{where}.format: unsupported format {payload['format']!r}")
    models_in = table(payload["models"], f"{where}.models")
    if not models_in:
        raise AgRouteError(f"{where}.models: expected at least one model resolution")

    incoming: dict[str, dict] = {}
    for raw_key, raw_entry in models_in.items():
        key = _validate_model_key(raw_key, f"{where}.models.{raw_key}")
        incoming[key] = _validate_entry(key, raw_entry, f"{where}.models.{key}", default_now=now_dt)

    path = snapshot_path(config)
    shared_path = shared_snapshot_path(config)
    updated_iso = format_timestamp(now_dt)
    shared, _ = _read_shared_snapshot(config)
    with _prices_locked(config):
        try:
            before, previous_error = read_snapshot(config), None
        except AgRouteError as exc:
            before, previous_error = None, str(exc)

        merged_runtime: dict[str, dict] = {}
        if before is not None:
            merged_runtime.update(deepcopy(before["models"]))
        merged_runtime.update(incoming)
        # Each repository file stays valid on its own: an alias target that only the shared file
        # prices is copied in, with its expiry unchanged.
        if shared is not None:
            merged_runtime.update(_borrowed_targets(incoming, merged_runtime, shared["models"], now_dt))
        _validate_alias_targets(merged_runtime, f"{where}.models")

        serializable = _serializable(merged_runtime, updated_iso)
        validated = _validate_snapshot(serializable, path)
        claim(config)
        _write_snapshot(path, serializable)

    # Outside the repository's locks: no writer ever holds both, and this save is already done.
    # The targets of new aliases go along, so that the shared alias has a price elsewhere too.
    warnings = (
        _share_resolutions(
            shared_path, {**_alias_targets(incoming, validated["models"]), **incoming}, sorted(incoming), now_dt
        )
        if shared_path is not None
        else []
    )

    resolved_summaries = {}
    for key in sorted(incoming):
        entry = validated["models"][key]
        effective = resolve_price(key, now_dt, validated)
        resolved_summaries[key] = {
            **_strip_runtime_fields(entry),
            "effective_rates": deepcopy(effective["rates"]) if effective is not None else None,
        }

    return {
        "format": RESOLVE_REPORT_FORMAT,
        "path": str(path),
        "shared_path": str(shared_path) if shared_path is not None else None,
        "updated_at": updated_iso,
        "previous_snapshot_error": previous_error,
        "resolved_models": sorted(incoming),
        "total_models": len(validated["models"]),
        "models": resolved_summaries,
        "warnings": warnings,
    }


def _shown_snapshot(path: Path, snap: dict | None, now_dt: datetime) -> dict:
    if snap is None:
        return {"path": str(path), "exists": False, "updated_at": None, "models": {}}
    models_out = {}
    for key in sorted(snap["models"]):
        entry = snap["models"][key]
        active = _in_force(entry, now_dt)
        expired = now_dt >= entry["expires"]
        eff = resolve_price(key, now_dt, snap) if active else None
        models_out[key] = {
            **_strip_runtime_fields(entry),
            "active": active,
            "expired": expired,
            "effective_rates": deepcopy(eff["rates"]) if eff is not None else None,
        }
    return {"path": str(path), "exists": True, "updated_at": snap["updated_at"], "models": models_out}


def show_prices(config, now_dt: datetime) -> dict:
    """Inspect `<state_root>/prices.json` and the shared file with active/expired status annotations.

    Each file is described on its own; routing lets the repository's entry in force win.
    """
    snap = read_snapshot(config)
    shared_path = shared_snapshot_path(config)
    shared, warning = _read_shared_snapshot(config)
    return {
        "format": SHOW_FORMAT,
        "evaluated_at": format_timestamp(now_dt),
        **_shown_snapshot(snapshot_path(config), snap, now_dt),
        "shared": (
            _shown_snapshot(shared_path, shared if shared["exists"] else None, now_dt)
            if shared_path is not None
            else None
        ),
        "warnings": [warning] if warning is not None else [],
    }


def format_pending_report(report: dict) -> str:
    req = report.get("price_request")
    warnings = [f"warning: {warning}" for warning in report["warnings"]]
    if req is None:
        return "\n".join([f"no unpriced discovered models (state: {report['state_path']})", *warnings]) + "\n"
    lines = [
        f"pending price resolutions: {report['pending_count']} model(s) (state: {report['state_path']})",
        *warnings,
    ]
    for item in req["unpriced_models"]:
        disp = f" [{', '.join(item['display_names'])}]" if item["display_names"] else ""
        exp = f" (expired {item['expired_at']})" if item.get("expired_at") else ""
        lines.append(
            f"  - {item['key']}: agents={','.join(item['agents'])} samples={','.join(item['sample_models'])}{disp}{exp}"
        )
    lines.append(f"resolve with: {req['resolve_command']}")
    return "\n".join(lines) + "\n"


def format_resolve_report(report: dict) -> str:
    lines = [
        f"resolved {len(report['resolved_models'])} model(s) in {report['path']} "
        f"(total stored: {report['total_models']}, updated {report['updated_at']})"
    ]
    for key in report["resolved_models"]:
        entry = report["models"][key]
        status = entry["status"]
        if status == "priced":
            rates = entry["rates"]
            lines.append(
                f"  priced {key}: input={rates['input']} output={rates['output']} "
                f"cache_read={rates['cache_read']} (expires {entry['expires_at']})"
            )
        elif status == "alias":
            lines.append(
                f"  alias {key} -> {entry['alias_of']}: {entry['reason']} (expires {entry['expires_at']})"
            )
        else:
            lines.append(f"  unlisted {key}: {entry['reason']} (expires {entry['expires_at']})")
    if report["previous_snapshot_error"]:
        lines.append(f"replaced unreadable snapshot: {report['previous_snapshot_error']}")
    if report["shared_path"] is not None and not report["warnings"]:
        lines.append(f"shared with every repository: {report['shared_path']}")
    lines.extend(f"warning: {warning}" for warning in report["warnings"])
    return "\n".join(lines) + "\n"


def format_show_report(report: dict) -> str:
    lines = _format_shown_snapshot("price snapshot", report)
    if report["shared"] is not None:
        lines.extend(_format_shown_snapshot("shared price snapshot", report["shared"]))
    lines.extend(f"warning: {warning}" for warning in report["warnings"])
    return "\n".join(lines) + "\n"


def _format_shown_snapshot(label: str, report: dict) -> list[str]:
    if not report["exists"]:
        return [f"no {label} at {report['path']}"]
    lines = [
        f"{label} at {report['path']} ({len(report['models'])} model(s), updated {report['updated_at']})"
    ]
    for key, entry in report["models"].items():
        state_lbl = "expired" if entry["expired"] else ("active" if entry["active"] else "future")
        if entry["status"] == "priced":
            rates = entry["rates"]
            lines.append(
                f"  {key} [{entry['status']}, {state_lbl}]: input={rates['input']} output={rates['output']} "
                f"cache_read={rates['cache_read']} expires={entry['expires_at']}"
            )
        elif entry["status"] == "alias":
            lines.append(
                f"  {key} [alias -> {entry['alias_of']}, {state_lbl}]: {entry['reason']} expires={entry['expires_at']}"
            )
        else:
            lines.append(
                f"  {key} [unlisted, {state_lbl}]: {entry['reason']} expires={entry['expires_at']}"
            )
    return lines
