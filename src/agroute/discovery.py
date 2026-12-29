"""Automatic local model discovery for Codex, Claude Code, and Antigravity."""

from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import re
import subprocess
import time

from . import usage_process
from .files import atomic_write, expand_path, resolve_path, spool_root
from .process_launch import resolve_executable

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")
_MODEL_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{1,120}$")
_PAREN_EFFORT = re.compile(r"\(([A-Za-z0-9_-]+)\)\s*$")
_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max", "ultra", "standard")

_AGY_CACHE_TTL_SECONDS = 3600.0
_AGY_FAILURE_TTL_SECONDS = 60.0
AGY_MODELS_TIMEOUT_SECONDS = 15.0
_MEM_CACHE: dict[str, tuple[float, list[dict]]] = {}


def _codex_home() -> Path:
    env = os.environ.get("CODEX_HOME")
    if env:
        return resolve_path(expand_path(env, "CODEX_HOME"), "CODEX_HOME", denied_ok=True)
    return resolve_path(Path.home() / ".codex", "Codex home", denied_ok=True)


def _claude_home() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return resolve_path(expand_path(env, "CLAUDE_CONFIG_DIR"), "CLAUDE_CONFIG_DIR", denied_ok=True)
    return resolve_path(Path.home() / ".claude", "Claude home", denied_ok=True)


def _agy_cache_file() -> Path | None:
    if os.environ.get("AGROUTE_DISABLE_SPOOL"):
        return None
    if os.environ.get("AGROUTE_STATE_DIR") and not os.environ.get("AGROUTE_SPOOL_DIR"):
        return None
    return spool_root() / "agy_models_cache.json"


def _ordered_efforts(
    supported: list[str],
    default_effort: str | None = None,
    *,
    supports_effort: bool | None = None,
) -> list[str | None]:
    """Keep every declared effort, with known levels first and extensions in catalog order."""
    if not supported:
        if supports_effort is False:
            return [None]
        return [default_effort or "medium"]
    canonical = ["low", "medium", "high", "xhigh", "max"]
    return list(dict.fromkeys([e for e in canonical if e in supported] + supported))


def _codex_generation(model: dict) -> int | None:
    """Read a numeric generation from the slug, without assuming a model family prefix."""
    match = re.search(r"(?:^|[-_])(\d+)(?:[._-]|$)", model["slug"])
    return int(match.group(1)) if match else None


def discover_codex_candidates(*, codex_home: Path | None = None) -> list[dict]:
    """Discover available Codex models and supported reasoning efforts from models_cache.json."""
    home = codex_home or _codex_home()
    cache_path = home / "models_cache.json"
    if not cache_path.is_file():
        return []
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    raw_models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        return []

    visible = [
        m
        for m in raw_models
        if isinstance(m, dict)
        and isinstance(m.get("slug"), str)
        and m.get("visibility", "list") != "hide"
    ]
    if not visible:
        return []

    visible.sort(key=lambda m: (m.get("priority", 9999), str(m.get("slug", ""))))
    generations = [_codex_generation(m) for m in visible]
    newest = max((g for g in generations if g is not None), default=None)
    # Opaque slugs without a generation cannot be identified as older models.
    selected_models = [m for m, g in zip(visible, generations) if g is None or g == newest]

    candidates: list[dict] = []
    seen: set[tuple[str, str | None]] = set()
    for m in selected_models:
        slug = str(m["slug"]).strip()
        levels_raw = m.get("supported_reasoning_levels")
        supported: list[str] = []
        supports_effort: bool | None = None
        if isinstance(levels_raw, list):
            for entry in levels_raw:
                if isinstance(entry, dict) and isinstance(entry.get("effort"), str):
                    supported.append(entry["effort"])
                elif isinstance(entry, str):
                    supported.append(entry)
            supports_effort = bool(supported)
        default_eff = m.get("default_reasoning_level") if isinstance(m.get("default_reasoning_level"), str) else None
        raw_disp = m.get("display_name")
        disp = raw_disp.strip() if isinstance(raw_disp, str) and raw_disp.strip() else None
        for eff in _ordered_efforts(supported, default_eff, supports_effort=supports_effort):
            pair = (slug, eff)
            if pair not in seen:
                seen.add(pair)
                cell: dict = {"model": slug, "effort": eff}
                if supports_effort is not None:
                    cell["supports_effort"] = supports_effort
                if disp:
                    cell["display_name"] = disp
                candidates.append(cell)
    return candidates


def _infer_claude_tier(model_entry: dict) -> str | None:
    runtime = model_entry.get("runtime")
    if isinstance(runtime, dict):
        family = runtime.get("family")
        if isinstance(family, str) and family.strip():
            return family.strip().lower()
    short_name = model_entry.get("short_name")
    if isinstance(short_name, str) and short_name.strip():
        first = short_name.strip().split()[0].lower()
        if first.isalpha():
            return first
    model_id = str(model_entry.get("id") or "").strip().lower()
    parts = [p for p in model_id.split("-") if p.isalpha() and p != "claude"]
    return parts[0] if parts else None


_CLAUDE_NO_EFFORTS_WARNING = (
    "claude: the model catalog states no effort levels, so only the default effort is offered; "
    "run Claude Code to refresh the catalog or configure Claude candidates in agroute.toml"
)
_CLAUDE_PARTIAL_EFFORTS_WARNING = (
    "claude: the model catalog omits effort levels for some models, so they fall back to the default effort; "
    "run Claude Code to refresh the catalog or configure Claude candidates in agroute.toml"
)
_CLAUDE_NO_CATALOG_WARNING = (
    "claude: no model catalog states effort levels; "
    "run Claude Code to refresh the catalog or configure Claude candidates in agroute.toml"
)


def _select_claude_models(raw_models: list[dict]) -> list[dict]:
    main_models = [m for m in raw_models if m.get("section") == "main" or m.get("quick_select") is True]
    return main_models or raw_models


def _claude_effort_levels(model: dict) -> tuple[list[str], bool | None]:
    """Return `(supported, supports_effort)`; `supports_effort is None` when effort levels are unstated."""
    runtime = model.get("runtime")
    if not isinstance(runtime, dict):
        return [], None
    levels_raw = runtime.get("effort_levels")
    if not isinstance(levels_raw, list):
        return [], None
    supported = [e.strip() for e in levels_raw if isinstance(e, str) and e.strip()]
    if levels_raw and not supported:
        return [], None
    return supported, bool(supported)


def _claude_catalog(claude_home: Path | None = None) -> tuple[list[dict], dict, str | None]:
    """The models, `config`, and any warning from the newest Claude Code model catalog.

    Files whose selected models carry no `runtime` (such as companion `.badges.json` files) are
    never taken for the catalog. Damaged or unreadable files are skipped. The newest readable
    catalog whose selected models carry `runtime` wins; if any selected model omits
    `runtime.effort_levels`, a warning is returned.
    """
    home = claude_home or _claude_home()
    catalog_dir = home / "cache" / "model-catalog"
    try:
        if not catalog_dir.is_dir():
            return [], {}, None
        raw_paths = list(catalog_dir.glob("*.json"))
    except OSError:
        return [], {}, None
    if not raw_paths:
        return [], {}, None

    dated: list[tuple[int, Path]] = []
    for path in raw_paths:
        try:
            st = path.stat()
        except OSError:
            continue
        dated.append((st.st_mtime_ns, path))
    dated.sort(key=lambda item: (item[0], item[1].name), reverse=True)

    for _, path in dated:
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        catalog = data.get("catalog")
        config = catalog.get("config") if isinstance(catalog, dict) else None
        models = config.get("models") if isinstance(config, dict) else None
        if not isinstance(models, list) or not models:
            continue
        raw_models = [
            m for m in models
            if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()
        ]
        if not raw_models:
            continue
        selected = _select_claude_models(raw_models)
        if not any(isinstance(m.get("runtime"), dict) for m in selected):
            continue
        missing = [_claude_effort_levels(m)[1] is None for m in selected]
        if all(missing):
            warning = _CLAUDE_NO_EFFORTS_WARNING
        elif any(missing):
            warning = _CLAUDE_PARTIAL_EFFORTS_WARNING
        else:
            warning = None
        return raw_models, config, warning

    return [], {}, _CLAUDE_NO_CATALOG_WARNING


def claude_alias_targets(*, claude_home: Path | None = None, provider: str | None = None) -> dict[str, str]:
    """The model id each Claude Code alias launches, as the model catalog states it.

    Read from `provider_alias_targets` (`{alias: {"default": id, "per_provider": {provider: id}}}`):
    the entry for `provider` when given and listed, else `default`. An alias the catalog does not
    state, or states in another shape, is absent.
    """
    targets = _claude_catalog(claude_home)[1].get("provider_alias_targets")
    out: dict[str, str] = {}
    for alias, entry in (targets.items() if isinstance(targets, dict) else ()):
        if not isinstance(alias, str) or not isinstance(entry, dict):
            continue
        per_provider = entry.get("per_provider")
        target = per_provider.get(provider) if provider and isinstance(per_provider, dict) else None
        if not isinstance(target, str) or not target.strip():
            target = entry.get("default")
        if isinstance(target, str) and target.strip():
            out[alias.strip().lower()] = target.strip()
    return out


def discover_claude_candidates(
    *,
    claude_home: Path | None = None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """Discover available Claude Code models and effort levels from ~/.claude/cache/model-catalog/."""
    raw_models, _, warning = _claude_catalog(claude_home)
    if warning and warnings is not None and warning not in warnings:
        warnings.append(warning)
    if not raw_models:
        return []

    selected_models = _select_claude_models(raw_models)

    candidates: list[dict] = []
    seen: set[tuple[str, str | None]] = set()
    for m in selected_models:
        model_id = str(m["id"]).strip()
        runtime = m.get("runtime") if isinstance(m.get("runtime"), dict) else {}
        supported, supports_effort = _claude_effort_levels(m)
        raw_default = runtime.get("default_effort")
        default_eff = raw_default.strip() if isinstance(raw_default, str) and raw_default.strip() else "medium"
        tier = _infer_claude_tier(m)
        raw_disp = m.get("display_name") or m.get("name") or m.get("short_name")
        disp = raw_disp.strip() if isinstance(raw_disp, str) and raw_disp.strip() else None
        efforts = _ordered_efforts(supported, default_eff, supports_effort=supports_effort)
        for eff in efforts:
            pair = (model_id, eff)
            if pair not in seen:
                seen.add(pair)
                cell: dict = {"model": model_id, "effort": eff}
                if supports_effort is not None:
                    cell["supports_effort"] = supports_effort
                if tier:
                    cell["tier"] = tier
                if disp:
                    cell["display_name"] = disp
                candidates.append(cell)
    return candidates


def _agy_effort_from_entry(slug: str, display: str) -> tuple[str | None, bool]:
    """Return `(effort, supports_effort)` inferred from an `agy models` slug and display label."""
    paren = _PAREN_EFFORT.search(display or "")
    if paren and paren.group(1).lower() in _EFFORT_SUFFIXES:
        return paren.group(1).lower(), True
    for suffix in _EFFORT_SUFFIXES:
        if slug.endswith(f"-{suffix}"):
            return suffix, True
    return None, False


def parse_agy_models_output(raw_text: str) -> list[dict]:
    """Parse `agy models` output into candidate cells without assuming static model prefixes."""
    cleaned = _ANSI_ESCAPE.sub("\n", raw_text or "")
    entries: list[tuple[str, str]] = []
    seen_slugs: set[str] = set()
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("fetching "):
            continue
        parts = stripped.split(None, 1)
        if not parts:
            continue
        first = parts[0].strip()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if _MODEL_SLUG.match(first) and ("-" in first or "." in first):
            if first not in seen_slugs:
                seen_slugs.add(first)
                entries.append((first, rest))

    candidates: list[dict] = []
    seen: set[tuple[str, str | None]] = set()
    for slug, display in entries:
        effort, supports_effort = _agy_effort_from_entry(slug, display)
        lower_slug = slug.lower()
        slug_parts = set(re.split(r"[-.]", lower_slug))
        if "flash_lite" in lower_slug or ("flash" in slug_parts and "lite" in slug_parts) or "lite" in slug_parts:
            tier = "flash_lite"
        elif "flash" in slug_parts:
            tier = "flash"
        else:
            tier = "pro"
        pair = (slug, effort)
        if pair not in seen:
            seen.add(pair)
            cell: dict = {"model": slug, "effort": effort, "tier": tier, "supports_effort": supports_effort}
            if display:
                cell["display_name"] = display
            candidates.append(cell)
    return candidates


def _normalize_agy_cached_candidates(candidates: list[dict]) -> list[dict]:
    normalized: list[dict] = []
    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        cell = deepcopy(raw)
        if (
            isinstance(cell.get("model"), str)
            and isinstance(cell.get("display_name"), str)
            and cell["display_name"].strip()
        ):
            effort, supports_effort = _agy_effort_from_entry(cell["model"], cell["display_name"])
            if not isinstance(cell.get("supports_effort"), bool):
                cell["supports_effort"] = supports_effort
            if cell["supports_effort"] is False and not supports_effort:
                cell["effort"] = effort
        elif cell.get("supports_effort") is False:
            cell["effort"] = None
        normalized.append(cell)
    return normalized


def discover_agy_cli_candidates(*, refresh: bool = False, timeout: float | None = None) -> list[dict]:
    """Discover available Antigravity CLI models via `agy models` with local caching."""
    effective_timeout = AGY_MODELS_TIMEOUT_SECONDS if timeout is None else timeout
    now = time.time()
    cache_file = _agy_cache_file()
    mem_key = str(cache_file or "agy_cli")
    if not refresh and mem_key in _MEM_CACHE:
        ts, cached_list = _MEM_CACHE[mem_key]
        if cached_list:
            if now - ts < _AGY_CACHE_TTL_SECONDS:
                return deepcopy(cached_list)
        elif 0 <= now - ts < _AGY_FAILURE_TTL_SECONDS:
            return []

    if not refresh and cache_file is not None and os.path.isfile(cache_file):
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8", errors="replace"))
            if (
                isinstance(data, dict)
                and isinstance(data.get("fetched_at"), (int, float))
                and now - float(data["fetched_at"]) < _AGY_CACHE_TTL_SECONDS
                and isinstance(data.get("candidates"), list)
                and data["candidates"]
            ):
                normalized = _normalize_agy_cached_candidates(data["candidates"])
                if normalized:
                    _MEM_CACHE[mem_key] = (float(data["fetched_at"]), normalized)
                    return deepcopy(normalized)
        except (OSError, ValueError):
            pass

    if resolve_executable("agy") is None:
        return []
    try:
        proc = usage_process.run(
            ["agy", "models"],
            cwd=None,
            timeout=effective_timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        _MEM_CACHE[mem_key] = (time.time(), [])
        return []
    if proc.returncode != 0:
        _MEM_CACHE[mem_key] = (time.time(), [])
        return []
    candidates = parse_agy_models_output((proc.stdout or "") + "\n" + (proc.stderr or ""))
    if candidates:
        _MEM_CACHE[mem_key] = (now, deepcopy(candidates))
        if cache_file is not None:
            try:
                atomic_write(
                    cache_file,
                    json.dumps(
                        {
                            "format": "agroute-agy-models-cache-v1",
                            "fetched_at": now,
                            "candidates": candidates,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                )
            except OSError:
                pass
    else:
        _MEM_CACHE[mem_key] = (time.time(), [])
    return candidates


def discover_agent_candidates(
    agent: str,
    surface: str,
    *,
    refresh: bool = False,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """Return dynamically discovered candidates for (agent, surface)."""
    from .adapters import get_adapter

    try:
        adapter = get_adapter(agent)
    except Exception:
        return []
    return adapter.discover_candidates(
        surface,
        refresh=refresh,
        codex_home=codex_home,
        claude_home=claude_home,
        warnings=warnings,
    )
