"""Layered configuration loading and strict validation."""

from copy import deepcopy
from dataclasses import dataclass, field
from importlib.resources import files
import os
from pathlib import Path
import re
import sys
import tomllib

from .adapters import CLAUDE_PERMISSION_MODES, get_adapter
from .file_boundary import paths_equal
from .files import atomic_write, expand_path, names_are_utf8, resolve_path, spool_root
from .pricing import RATE_CATEGORIES
from .state import roots, validate_selected_store
from .trust import ConfigApproval, DefaultStore, config_home, covered_settings
from .validation import (
    AgRouteError,
    agent_id,
    boolean,
    effort_id,
    keys,
    number,
    parse_timestamp,
    percentage,
    registered_agents,
    table,
    text,
)

PLAN_PRESETS = {
    name: deepcopy(get_adapter(name).plan_presets)
    for name in ("agy", "claude", "codex")
}

PLAN_ALIASES = {
    name: deepcopy(get_adapter(name).plan_aliases)
    for name in ("agy", "claude", "codex")
}

_DEFAULT_AGENT_SPEC = {
    "enabled": True,
    "max_session_used_pct": 90.0,
    "max_weekly_used_pct": 95.0,
    "max_tier_used_pct": 95.0,
    "host_reserve_pct": 0.0,
    "host_reserve_credit_usd": 0.0,
    "min_remaining_credit_usd": 0.0,
    "usage_probe_cmd": [],
    "usage_stale_after_seconds": 1800,
    "usage_low_headroom_pct": 20.0,
    "usage_low_headroom_stale_after_seconds": 60,
    "native_candidates": [],
    "cli_candidates": [],
    "prices": {},
    "plan": "auto",
    "credit": {},
    "exclude_quota_groups": [],
}


def _agent_plan_presets(agent: str) -> dict[str, dict]:
    try:
        return get_adapter(agent).plan_presets
    except AgRouteError:
        return PLAN_PRESETS.get(agent, {})


def _agent_plan_aliases(agent: str) -> dict[str, str]:
    try:
        return get_adapter(agent).plan_aliases
    except AgRouteError:
        return PLAN_ALIASES.get(agent, {})

_AGENT_KEYS = (
    "enabled",
    "max_session_used_pct",
    "max_weekly_used_pct",
    "max_tier_used_pct",
    "host_reserve_pct",
    "host_reserve_credit_usd",
    "min_remaining_credit_usd",
    "usage_probe_cmd",
    "usage_stale_after_seconds",
    "usage_low_headroom_pct",
    "usage_low_headroom_stale_after_seconds",
    "native_candidates",
    "cli_candidates",
    "prices",
    "plan",
    "credit",
    "exclude_quota_groups",
)
_AGENT_OPTIONAL_KEYS = ("monthly_cost_usd",)
_CLAUDE_KEYS = ("cli_permission_mode", "cli_allowed_tools")
# One Claude tool rule: `Tool` or `Tool(specifier)`, never a flag or several rules in one entry.
# `claude --allowedTools` does not match nested parentheses: any `)` ends the group, and a space or
# comma outside a group ends the rule. So `Edit(./a (b)/**)` is one rule and `Edit(./a (b) c)` is two.
# This is undocumented; it was observed in the rule warnings of Claude Code 2.1.357.
_CLAUDE_TOOL_RULE = re.compile(
    r"[^\s,()-][^\s,()]*"
    r"(?:\([^)\x00-\x1f\x7f]+\)(?:[^\s,(\x00-\x1f\x7f]|\([^)\x00-\x1f\x7f]*\))*(?<=\)))?"
)


def _agent_optional_keys(agent: str) -> tuple[str, ...]:
    if agent == "openhands":
        return ("meter",)
    return _AGENT_OPTIONAL_KEYS + (_CLAUDE_KEYS if agent == "claude" else ())


@dataclass
class Config:
    capture_root: Path
    state_root: Path
    identity_path: Path
    project_identity: str
    config_path: Path | None
    user_config_path: Path | None
    default_host: str
    host_affinity_epsilon: float
    namespace_separator: str
    agents: dict
    explicit_state: bool = False
    include_user_config: bool = True
    profiles: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=lambda: {"pre_plan": [], "pre_plan_timeout_seconds": 10.0})
    # Covered settings of the project or `--config` file, and the default store if it needs a record.
    approval: ConfigApproval | None = None
    # The default store, used by this run or not, where agroute records a store that it creates.
    default_store: DefaultStore | None = None
    state_needs_approval = False  # not a field: True where using `state_root` can need an approval

    def selected_state_root(self) -> Path:
        """The state directory for display. It does not need the approval that using it needs."""
        return self.state_root


class _ProjectStateConfig(Config):
    """A configuration whose state directory comes from the `state_dir` of the project file.

    Every use of `state_root` first needs the user's approval of that file. Until then no command
    looks into that directory or falls back to another store.
    """

    state_needs_approval = True

    @property
    def state_root(self):
        self.approval.require("state_dir")
        if not self._state_checked:
            validate_selected_store(self.capture_root, self._state_root)
            self._state_checked = True
        return self._state_root

    @state_root.setter
    def state_root(self, value):
        self._state_root = value
        self._state_checked = False

    def selected_state_root(self) -> Path:
        return self._state_root


class _DefaultStateConfig(Config):
    """A configuration with the default state directory in a place where files can come with a repository.

    Every use of `state_root` first needs a record that agroute created the store there, or the
    user's approval. An empty place needs neither.
    """

    state_needs_approval = True

    @property
    def state_root(self):
        self.approval.require_store()
        return self._state_root

    @state_root.setter
    def state_root(self, value):
        self._state_root = value

    def selected_state_root(self) -> Path:
        return self._state_root


def _validate_rate_card(card, where, *, expected_model=None):
    keys(
        card,
        ["format", "source", "version", "effective_at", "provider", "model", "service_tier", "basis", "rates"],
        where=where,
    )
    if card["format"] != "howhard-rate-card-v1" or card["basis"] not in ("estimate", "charge"):
        raise AgRouteError(f"{where}: unsupported format or basis")
    for key in ("source", "version", "provider", "model"):
        text(card[key], f"{where}.{key}")
    if expected_model is not None and card["model"] != expected_model:
        raise AgRouteError(
            f"{where}.model: expected candidate qualified model {expected_model!r}, got {card['model']!r}"
        )
    if card["service_tier"] is not None:
        text(card["service_tier"], f"{where}.service_tier")
    parse_timestamp(card["effective_at"], f"{where}.effective_at")
    rates = table(card["rates"], f"{where}.rates")
    keys(rates, RATE_CATEGORIES, where=f"{where}.rates")
    for category, amount in rates.items():
        if amount is not None:
            number(amount, f"{where}.rates.{category}", nonnegative=True)
    return deepcopy(card)


def _validate_candidate_list(items, where, *, agent, separator="/"):
    if not isinstance(items, list):
        raise AgRouteError(f"{where}: expected a list of candidate tables")
    seen = set()
    validated = []
    for index, raw in enumerate(items):
        entry_where = f"{where}[{index}]"
        keys(
            raw,
            ["model"],
            ["effort", "tier", "usd_per_mtok", "rate_card", "supports_effort"],
            where=entry_where,
        )
        model = text(raw["model"], f"{entry_where}.model", max_length=200)
        if "/" in model or ":" in model:
            raise AgRouteError(
                f"{entry_where}.model: configure bare native model ID '{model}' without agent prefix"
            )
        effort = effort_id(raw.get("effort"), f"{entry_where}.effort")
        if where.endswith("native_candidates"):
            get_adapter(agent).validate_native_candidate(model, f"{entry_where}.model")
        pair = (model, effort)
        if pair in seen:
            raise AgRouteError(f"{entry_where}: duplicate candidate cell ({model!r}, {effort!r})")
        seen.add(pair)
        if "usd_per_mtok" in raw and "rate_card" in raw and raw["usd_per_mtok"] is not None and raw["rate_card"] is not None:
            raise AgRouteError(f"{entry_where}: candidate cannot specify both usd_per_mtok and rate_card")
        cell = {"model": model, "effort": effort}
        if raw.get("tier") is not None:
            cell["tier"] = text(raw["tier"], f"{entry_where}.tier", label=True, max_length=64)
        if "supports_effort" in raw and raw["supports_effort"] is not None:
            supports_effort = boolean(raw["supports_effort"], f"{entry_where}.supports_effort")
            if effort is None and supports_effort:
                raise AgRouteError(f"{entry_where}.supports_effort: cannot be true when effort is null/omitted")
            cell["supports_effort"] = supports_effort
        if raw.get("usd_per_mtok") is not None:
            cell["usd_per_mtok"] = number(raw["usd_per_mtok"], f"{entry_where}.usd_per_mtok", positive=True)
        if raw.get("rate_card") is not None:
            expected_model = f"{agent}{separator}{model}"
            cell["rate_card"] = _validate_rate_card(
                raw["rate_card"],
                f"{entry_where}.rate_card",
                expected_model=expected_model,
            )
        validated.append(cell)
    return validated


def _validate_prices(raw, where):
    """Per-model prices: each entry is `usd_per_mtok` alone or all six rate categories."""
    prices = {}
    for model, entry in table(raw, where).items():
        entry_where = f'{where}."{model}"'
        if "/" in model or ":" in model or not model or model.strip() != model or len(model) > 200:
            raise AgRouteError(f"{entry_where}: configure a bare model ID without agent prefix")
        if not isinstance(entry, dict):
            raise AgRouteError(f"{entry_where}: expected a table")
        if "usd_per_mtok" in entry:
            if len(entry) > 1:
                raise AgRouteError(
                    f"{entry_where}: usd_per_mtok cannot be combined with {sorted(set(entry) - {'usd_per_mtok'})}; "
                    "give usd_per_mtok alone or all six rate categories"
                )
            prices[model] = {"usd_per_mtok": number(entry["usd_per_mtok"], f"{entry_where}.usd_per_mtok", positive=True)}
        else:
            keys(entry, RATE_CATEGORIES, where=entry_where)
            prices[model] = {c: number(entry[c], f"{entry_where}.{c}", nonnegative=True) for c in RATE_CATEGORIES}
    return prices


def normalize_plan_slug(agent: str, raw: str | None) -> str | None:
    """Normalize a preset or provider telemetry plan string to its canonical slug for `agent`."""
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    if not norm:
        return None
    presets = _agent_plan_presets(agent)
    aliases = _agent_plan_aliases(agent)
    if norm in presets:
        return norm
    if norm in aliases:
        return aliases[norm]
    collapsed = re.sub(r"[\s_]+", "-", norm)
    if collapsed in presets:
        return collapsed
    if collapsed in aliases:
        return aliases[collapsed]
    return None


FREE_PLAN = "free"
OTHER_PLAN = "other"  # a report names a plan that is not free and has no preset; it is never stored
_FREE_PLAN_NAMES = frozenset({"free", "free-tier", "free-workspace"})


def reported_plan_slug(agent: str, raw: str | None) -> str | None:
    """The plan that a provider reports: a preset, `FREE_PLAN`, `OTHER_PLAN`, or `None` without a name."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    if re.sub(r"[\s_]+", "-", raw.strip().lower()) in _FREE_PLAN_NAMES:
        return FREE_PLAN
    return normalize_plan_slug(agent, raw) or OTHER_PLAN


def newer_plan(known: str | None, reported: str | None) -> str | None:
    """The plan after a newer report. `OTHER_PLAN` ends a free plan, but a known subscription stays."""
    if reported is None or (reported == OTHER_PLAN and known not in (None, FREE_PLAN)):
        return known
    return reported


def stored_plan(known: str | None, reported: str | None) -> str | None:
    """`newer_plan` for the usage store, which knows no name for `OTHER_PLAN`."""
    plan = newer_plan(known, reported)
    return None if plan == OTHER_PLAN else plan


def _merge_credit_dict(base_credit: dict, override_credit: dict) -> dict:
    effective = deepcopy(base_credit)
    effective.setdefault("tiers", {})
    for ck in ("session_5h_credit_usd", "weekly_7d_credit_usd"):
        if ck in override_credit:
            effective[ck] = override_credit[ck]
    for tk, tv in (override_credit.get("tiers") or {}).items():
        effective["tiers"][tk] = {
            **effective["tiers"].get(tk, {}),
            **deepcopy(tv),
        }
    return effective


def resolve_plan_credit_sources(
    agent_name: str,
    agent_cfg: dict,
    detected_plan: str | None,
) -> tuple[str, dict, dict, dict]:
    """Return `(effective_plan, preset_credit, manual_credit, effective_credit)` for `agent_name`."""
    configured = (agent_cfg.get("plan") or "").strip().lower()
    has_overrides_key = "credit_overrides" in agent_cfg
    raw_credit = deepcopy(agent_cfg.get("credit") or {"tiers": {}})
    raw_credit.setdefault("tiers", {})
    if has_overrides_key:
        manual_credit = deepcopy(agent_cfg.get("credit_overrides") or {"tiers": {}})
        manual_credit.setdefault("tiers", {})
    else:
        manual_credit = deepcopy(raw_credit)

    if configured in ("", "none"):
        return "", {"tiers": {}}, manual_credit, _merge_credit_dict({"tiers": {}}, manual_credit)
    if configured == "auto":
        canonical = normalize_plan_slug(agent_name, detected_plan)
        if canonical is None:
            return "", {"tiers": {}}, manual_credit, _merge_credit_dict({"tiers": {}}, manual_credit)
        preset = deepcopy(_agent_plan_presets(agent_name)[canonical]["credit"])
        preset.setdefault("tiers", {})
        return canonical, preset, manual_credit, _merge_credit_dict(preset, manual_credit)

    canonical = normalize_plan_slug(agent_name, configured) or configured
    preset = deepcopy(_agent_plan_presets(agent_name).get(canonical, {}).get("credit", {"tiers": {}}))
    preset.setdefault("tiers", {})
    if not has_overrides_key:
        # Infer manual overrides when a synthetic dict omitted `credit_overrides`.
        inferred_manual: dict = {"tiers": {}}
        for ck in ("session_5h_credit_usd", "weekly_7d_credit_usd"):
            if ck in raw_credit and raw_credit[ck] != preset.get(ck):
                inferred_manual[ck] = raw_credit[ck]
        for tk, tv in (raw_credit.get("tiers") or {}).items():
            p_tier = (preset.get("tiers") or {}).get(tk, {})
            diff = {k: v for k, v in tv.items() if v != p_tier.get(k)}
            if diff:
                inferred_manual["tiers"][tk] = diff
        manual_credit = inferred_manual
    return canonical, preset, manual_credit, _merge_credit_dict(preset, manual_credit)


def resolve_effective_plan_credit(
    agent_name: str,
    agent_cfg: dict,
    detected_plan: str | None,
) -> tuple[str, dict]:
    """Resolve effective canonical plan slug and merged credit table for an agent."""
    canonical, _, _, merged = resolve_plan_credit_sources(agent_name, agent_cfg, detected_plan)
    return canonical, merged


def resolve_plan_monthly_cost(agent_name: str, agent_cfg: dict, detected_plan: str | None) -> float | None:
    """Resolve subscription cash cost; a missing plan is treated as pay-as-you-go."""
    override = agent_cfg.get("monthly_cost_override")
    if override is not None:
        return float(override)
    configured = (agent_cfg.get("plan") or "").strip().lower()
    raw_plan = detected_plan if configured == "auto" else configured
    canonical = normalize_plan_slug(agent_name, raw_plan)
    if canonical is None:
        return None
    return float(_agent_plan_presets(agent_name)[canonical]["monthly_cost_usd"])


def _validate_plan(raw, where, *, agent):
    if not isinstance(raw, str):
        raise AgRouteError(f"{where}: expected a string")
    norm = raw.strip().lower()
    if norm in ("", "none"):
        return "", {"tiers": {}}
    if norm == "auto":
        return "auto", {"tiers": {}}
    presets = _agent_plan_presets(agent)
    aliases = _agent_plan_aliases(agent)
    canonical = normalize_plan_slug(agent, raw)
    if canonical is None:
        valid = sorted({"auto"} | set(presets) | set(aliases))
        raise AgRouteError(
            f"{where}: unknown plan {raw!r} for agent '{agent}' (expected one of {valid})"
        )
    return canonical, deepcopy(presets[canonical]["credit"])


def _validate_credit(raw, where):
    table(raw, where)
    raw = _normalize_credit_fields(raw, where)
    keys(raw, [], ["session_5h_credit_usd", "weekly_7d_credit_usd", "tiers"], where=where)
    validated = {"tiers": {}}
    if "session_5h_credit_usd" in raw:
        validated["session_5h_credit_usd"] = number(
            raw["session_5h_credit_usd"], f"{where}.session_5h_credit_usd", positive=True
        )
    if "weekly_7d_credit_usd" in raw:
        validated["weekly_7d_credit_usd"] = number(
            raw["weekly_7d_credit_usd"], f"{where}.weekly_7d_credit_usd", positive=True
        )
    if "tiers" in raw:
        tiers_raw = table(raw["tiers"], f"{where}.tiers")
        for group, tier_raw in tiers_raw.items():
            text(group, f"{where}.tiers.{group}", label=True, max_length=64)
            tier_where = f"{where}.tiers.{group}"
            table(tier_raw, tier_where)
            tier_raw = _normalize_credit_fields(tier_raw, tier_where)
            keys(tier_raw, [], ["session_5h_credit_usd", "weekly_7d_credit_usd"], where=tier_where)
            if not tier_raw:
                raise AgRouteError(
                    f"{tier_where}: expected at least one of session_5h_credit_usd or weekly_7d_credit_usd"
                )
            t_entry = {}
            if "session_5h_credit_usd" in tier_raw:
                t_entry["session_5h_credit_usd"] = number(
                    tier_raw["session_5h_credit_usd"], f"{tier_where}.session_5h_credit_usd", positive=True
                )
            if "weekly_7d_credit_usd" in tier_raw:
                t_entry["weekly_7d_credit_usd"] = number(
                    tier_raw["weekly_7d_credit_usd"], f"{tier_where}.weekly_7d_credit_usd", positive=True
                )
            validated["tiers"][group.lower()] = t_entry
    return validated


def _normalize_credit_fields(raw: dict, where: str) -> dict:
    """Treat former quota-only field names as credit aliases at config input boundaries."""
    normalized = deepcopy(raw)
    for old, new in (
        ("session_5h_usd", "session_5h_credit_usd"),
        ("weekly_7d_usd", "weekly_7d_credit_usd"),
    ):
        if old in normalized and new in normalized:
            raise AgRouteError(f"{where}: cannot combine legacy {old} with {new}")
        if old in normalized:
            normalized[new] = normalized.pop(old)
    return normalized


def _validate_exclude_quota_groups(raw, where):
    if not isinstance(raw, list):
        raise AgRouteError(f"{where}: expected a list of quota-group labels")
    return list(
        dict.fromkeys(
            text(item, where, label=True, max_length=64).lower() for item in raw
        )
    )


def _validate_claude_cli_permissions(spec, where):
    """Permissions for `claude -p` workers; `""` and `[]` leave the worker command unchanged."""
    mode = spec.get("cli_permission_mode", "")
    if mode != "" and mode not in CLAUDE_PERMISSION_MODES:
        raise AgRouteError(
            f"{where}.cli_permission_mode: unsupported mode {mode!r} "
            f"(expected one of {list(CLAUDE_PERMISSION_MODES)}, or \"\" to pass none)"
        )
    tools = spec.get("cli_allowed_tools", [])
    if not isinstance(tools, list):
        raise AgRouteError(f"{where}.cli_allowed_tools: expected a list of tool rules")
    for index, rule in enumerate(tools):
        if not isinstance(rule, str) or not _CLAUDE_TOOL_RULE.fullmatch(rule):
            raise AgRouteError(
                f"{where}.cli_allowed_tools[{index}]: expected one tool rule such as "
                f"'Edit', 'Bash(git *)' or 'mcp__server__*', with no space or comma after a ')', got {rule!r}"
            )
    return {"cli_permission_mode": mode, "cli_allowed_tools": list(tools)}


_PROFILE_KEYS = (
    "include_agents", "exclude_agents", "include_models", "exclude_models",
    "include_efforts", "exclude_efforts",
)


def _validate_profiles(raw, where="profiles"):
    profiles = {}
    for name, spec in table(raw, where).items():
        profile_where = f"{where}.{name}"
        text(name, profile_where, label=True, max_length=64)
        keys(spec, [], _PROFILE_KEYS, where=profile_where)
        if not spec:
            raise AgRouteError(f"{profile_where}: expected at least one filter key")
        filters = {}
        for key, items in spec.items():
            key_where = f"{profile_where}.{key}"
            if not isinstance(items, list):
                raise AgRouteError(f"{key_where}: expected a list of strings")
            if key.startswith("include_") and not items:
                raise AgRouteError(f"{key_where}: expected a non-empty list; omit the key for no constraint")
            validated = []
            for index, item in enumerate(items):
                item_where = f"{key_where}[{index}]"
                if key.endswith("_agents"):
                    value = agent_id(item, item_where)
                elif key.endswith("_efforts"):
                    value = effort_id(text(item, item_where), item_where)
                else:
                    value = text(item, item_where, max_length=None)
                validated.append(value)
            filters[key] = list(dict.fromkeys(validated))
        profiles[name] = filters
    return profiles


def _validate_hooks(raw, where):
    keys(raw, [], ["pre_plan", "pre_plan_timeout_seconds"], where=where)
    hooks = {}
    if "pre_plan" in raw:
        argv = raw["pre_plan"]
        if not isinstance(argv, list) or not all(isinstance(arg, str) and arg for arg in argv):
            raise AgRouteError(f"{where}.pre_plan: expected a list of non-empty strings")
        hooks["pre_plan"] = list(argv)
    if "pre_plan_timeout_seconds" in raw:
        hooks["pre_plan_timeout_seconds"] = number(
            raw["pre_plan_timeout_seconds"], f"{where}.pre_plan_timeout_seconds", positive=True, maximum=300.0
        )
    return hooks


def _merge_config(base, override, where):
    table(override, where)
    unknown_top = set(override) - {"routing", "agents", "state_dir", "profiles", "hooks"}
    if unknown_top:
        raise AgRouteError(f"{where}: unknown top-level keys {sorted(unknown_top)}")
    merged = deepcopy(base)
    if "hooks" in override:
        merged["hooks"].update(_validate_hooks(override["hooks"], f"{where}.hooks"))
    if "profiles" in override:
        # A profile replaces its earlier definition as a unit, preserving siblings.
        merged.setdefault("profiles", {}).update(_validate_profiles(override["profiles"], f"{where}.profiles"))
    if "state_dir" in override:
        merged["state_dir"] = text(override["state_dir"], f"{where}.state_dir", max_length=1024)
    if "routing" in override:
        r_override = table(override["routing"], f"{where}.routing")
        unknown_r = set(r_override) - {"default_host", "host_affinity_epsilon", "namespace_separator"}
        if unknown_r:
            raise AgRouteError(f"{where}.routing: unknown keys {sorted(unknown_r)}")
        merged["routing"].update(deepcopy(r_override))
    if "agents" in override:
        a_override = table(override["agents"], f"{where}.agents")
        for name, spec in a_override.items():
            agent_id(name, f"{where}.agents.{name}")
            merged["agents"].setdefault(name, deepcopy(_DEFAULT_AGENT_SPEC))
            table(spec, f"{where}.agents.{name}")
            unknown_a = set(spec) - set(_AGENT_KEYS) - set(_agent_optional_keys(name))
            if unknown_a:
                raise AgRouteError(f"{where}.agents.{name}: unknown keys {sorted(unknown_a)}")
            spec = deepcopy(spec)
            if "prices" in spec:
                # A later layer replaces an earlier layer's entry for the same model only.
                spec["prices"] = {**merged["agents"][name]["prices"],
                                  **table(spec["prices"], f"{where}.agents.{name}.prices")}
            if "credit" in spec:
                credit_where = f"{where}.agents.{name}.credit"
                c_override = _normalize_credit_fields(table(spec["credit"], credit_where), credit_where)
                merged_credit = deepcopy(merged["agents"][name].get("credit", {}))
                for ck, cv in c_override.items():
                    if ck == "tiers":
                        t_override = table(cv, f"{credit_where}.tiers")
                        merged_tiers = deepcopy(merged_credit.get("tiers", {}))
                        for tk, tv in t_override.items():
                            tier_where = f"{credit_where}.tiers.{tk}"
                            t_spec = _normalize_credit_fields(table(tv, tier_where), tier_where)
                            merged_tiers[tk] = {**merged_tiers.get(tk, {}), **deepcopy(t_spec)}
                        merged_credit["tiers"] = merged_tiers
                    else:
                        merged_credit[ck] = deepcopy(cv)
                spec["credit"] = merged_credit
            merged["agents"][name].update(spec)
    return merged


def _validate_merged(raw):
    routing = table(raw.get("routing"), "routing")
    keys(routing, ["default_host", "host_affinity_epsilon", "namespace_separator"], where="routing")
    default_host = agent_id(routing["default_host"], "routing.default_host")
    epsilon = number(routing["host_affinity_epsilon"], "routing.host_affinity_epsilon", nonnegative=True)
    separator = text(routing["namespace_separator"], "routing.namespace_separator", max_length=1)
    if separator not in ("/", ":"):
        raise AgRouteError("routing.namespace_separator: expected '/' or ':'")

    agents_raw = table(raw.get("agents"), "agents")
    valid_agents = registered_agents()
    keys(agents_raw, valid_agents, where="agents")
    agents = {}
    for name in valid_agents:
        where = f"agents.{name}"
        spec = table(agents_raw[name], where)
        keys(spec, _AGENT_KEYS, _agent_optional_keys(name), where=where)
        enabled = boolean(spec["enabled"], f"{where}.enabled")
        max_session = percentage(spec["max_session_used_pct"], f"{where}.max_session_used_pct")
        max_weekly = percentage(spec["max_weekly_used_pct"], f"{where}.max_weekly_used_pct")
        max_tier = percentage(spec["max_tier_used_pct"], f"{where}.max_tier_used_pct")
        reserve = percentage(spec["host_reserve_pct"], f"{where}.host_reserve_pct")
        if reserve > max_session or reserve > max_weekly:
            raise AgRouteError(f"{where}.host_reserve_pct: cannot exceed max_session_used_pct or max_weekly_used_pct")
        host_reserve_credit = number(
            spec["host_reserve_credit_usd"], f"{where}.host_reserve_credit_usd", nonnegative=True
        )
        min_remaining_credit = number(
            spec["min_remaining_credit_usd"], f"{where}.min_remaining_credit_usd", nonnegative=True
        )
        probe_cmd = spec["usage_probe_cmd"]
        if not isinstance(probe_cmd, list) or any(not isinstance(arg, str) or not arg for arg in probe_cmd):
            raise AgRouteError(f"{where}.usage_probe_cmd: expected a list of non-empty strings")
        native_cands = _validate_candidate_list(
            spec["native_candidates"], f"{where}.native_candidates", agent=name, separator=separator
        )
        cli_cands = _validate_candidate_list(
            spec["cli_candidates"], f"{where}.cli_candidates", agent=name, separator=separator
        )
        plan_id, preset_credit = _validate_plan(spec["plan"], f"{where}.plan", agent=name)
        monthly_override = (
            number(spec["monthly_cost_usd"], f"{where}.monthly_cost_usd", nonnegative=True)
            if "monthly_cost_usd" in spec
            else None
        )
        presets = _agent_plan_presets(name)
        preset_cost = (
            float(presets[plan_id]["monthly_cost_usd"])
            if plan_id in presets
            else None
        )
        monthly_cost = monthly_override if monthly_override is not None else preset_cost
        override_credit = _validate_credit(spec["credit"], f"{where}.credit")
        effective_credit = deepcopy(preset_credit)
        for ck in ("session_5h_credit_usd", "weekly_7d_credit_usd"):
            if ck in override_credit:
                effective_credit[ck] = override_credit[ck]
        for tk, tv in override_credit.get("tiers", {}).items():
            effective_credit.setdefault("tiers", {})[tk] = {
                **effective_credit.get("tiers", {}).get(tk, {}),
                **tv,
            }
        exclude_quota_groups = _validate_exclude_quota_groups(
            spec["exclude_quota_groups"], f"{where}.exclude_quota_groups"
        )
        agents[name] = {
            "enabled": enabled,
            "max_session_used_pct": max_session,
            "max_weekly_used_pct": max_weekly,
            "max_tier_used_pct": max_tier,
            "host_reserve_pct": reserve,
            "host_reserve_credit_usd": host_reserve_credit,
            "min_remaining_credit_usd": min_remaining_credit,
            "usage_probe_cmd": list(probe_cmd),
            "usage_stale_after_seconds": number(spec["usage_stale_after_seconds"], f"{where}.usage_stale_after_seconds", positive=True),
            "usage_low_headroom_pct": percentage(spec["usage_low_headroom_pct"], f"{where}.usage_low_headroom_pct"),
            "usage_low_headroom_stale_after_seconds": number(
                spec["usage_low_headroom_stale_after_seconds"],
                f"{where}.usage_low_headroom_stale_after_seconds",
                nonnegative=True,
            ),
            "native_candidates": native_cands,
            "cli_candidates": cli_cands,
            "prices": _validate_prices(spec["prices"], f"{where}.prices"),
            "plan": plan_id,
            "monthly_cost_usd": monthly_cost,
            "weekly_cost_usd": monthly_cost * 7.0 / 30.0 if monthly_cost is not None else None,
            "monthly_cost_override": monthly_override,
            "credit": effective_credit,
            "credit_overrides": deepcopy(override_credit),
            "exclude_quota_groups": exclude_quota_groups,
        }
        if name == "openhands":
            from .meter import configure
            configure(agents[name], spec.get("meter"))
        if name == "claude":
            agents[name].update(_validate_claude_cli_permissions(spec, where))
    return default_host, epsilon, separator, agents


def _read_toml(path, where):
    try:
        return tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise AgRouteError(f"{where}: unable to read {path}: {exc}") from exc
    except (ValueError, RecursionError) as exc:  # also bytes that are not UTF-8
        raise AgRouteError(f"{where}: invalid TOML in {path}: {exc}") from exc


def _load_default_config_dict() -> dict:
    default_bytes = files("agroute").joinpath("data/default_config.toml").read_text(encoding="utf-8")
    merged = tomllib.loads(default_bytes)
    for name in registered_agents():
        merged.setdefault("agents", {}).setdefault(name, deepcopy(_DEFAULT_AGENT_SPEC))
    merged["agents"]["openhands"]["enabled"] = False
    return merged


def load_config(path=None, *, project=None, state_directory=None, include_user_config=True, user_config_file=None):
    """Read the configuration. `user_config_file` replaces the place where the user configuration is looked up."""
    merged = _load_default_config_dict()

    user_cfg_path = None
    if include_user_config:
        candidate = user_config_file or resolve_user_config_path()
        if candidate.is_file():
            user_cfg_path = candidate
        elif os.environ.get("AGROUTE_USER_CONFIG"):
            raise AgRouteError(f"user config: file not found at {candidate}")
        if user_cfg_path is not None:
            merged = _merge_config(merged, _read_toml(user_cfg_path, "user config"), "user config")
    user_state = "state_dir" in merged

    explicit = path is not None
    base_dir = resolve_path(project if project is not None else ".", "project", denied_ok=True)
    # The directory this run selected, before a symbolic link of the project file is followed.
    selected = config_path = None
    if explicit:
        path = expand_path(path, "config")
        config_path = resolve_path(path, "config")
        selected = Path(os.path.abspath(path))
        # Shortening `link/../file` drops the link and can name another directory than the one that
        # is read. Resolve the directory then, and keep the name of the file, which can be a link.
        try:
            shortened = selected.parent.resolve()
        except RuntimeError:  # a link that leads back to itself
            shortened = None
        if shortened is None or not paths_equal(shortened, path.parent.resolve()):
            selected = path.parent.resolve() / path.name
    selected_dir = selected.parent if explicit and project is None else base_dir
    override = {}
    if explicit:
        if not config_path.is_file():
            raise AgRouteError(f"config: file not found at {config_path}")
        if project is None:
            base_dir = config_path.parent
    else:
        local_candidate = resolve_path(base_dir / "agroute.toml", "config")
        if local_candidate.is_file():
            config_path = local_candidate
    if config_path is not None:
        override = _read_toml(config_path, "config")
        merged = _merge_config(merged, override, "config")
        # This file can come with a repository, which must not switch off a worker's permission checks
        # or replace the user's allowlist, not even with an empty one.
        local_worker = override.get("agents", {}).get("openhands", {})
        if set(local_worker) - {"enabled"} or local_worker.get("enabled"):
            raise AgRouteError("agents.openhands: enable paid workers and configure prices only in user config")
        claude = override.get("agents", {}).get("claude", {})
        user_only = None
        if claude.get("cli_permission_mode") == "bypassPermissions":
            user_only = "cli_permission_mode 'bypassPermissions'"
        elif "cli_allowed_tools" in claude:
            user_only = "cli_allowed_tools"
        if user_only is not None:
            layer = "a file passed with --config, which follows the project rule" if explicit else "a project file"
            user_path = user_config_file or resolve_user_config_path()
            if not include_user_config:
                remedy = (
                    f"It is allowed only in your user configuration ({user_path}), "
                    "and no user configuration was loaded here"
                )
            elif paths_equal(config_path, user_path):
                remedy = "This is your user configuration file: " + (
                    "run agr without --config" if explicit else "keep it apart from the project file"
                ) + " to use the setting"
            else:
                remedy = f"It is allowed only in your user configuration ({user_path})"
            raise AgRouteError(f"{config_path}: agents.claude.{user_only} is not allowed in {layer}. {remedy}")

    default_host, epsilon, separator, agents = _validate_merged(merged)

    # `--state-dir` first. A `state_dir` from the project or `--config` file comes next, and is
    # used only after approval. It never moves the user to another store without one: it yields
    # to `AGROUTE_STATE_DIR` only when the user configuration sets no `state_dir`, because with one
    # the variable is not used at all. Then the user configuration, then the variable.
    cfg_state_dir = state_directory
    project_state = (
        cfg_state_dir is None
        and "state_dir" in override
        and (user_state or not os.environ.get("AGROUTE_STATE_DIR"))
    )
    if cfg_state_dir is None and (project_state or (user_state and "state_dir" not in override)):
        # The user's relative value starts at the directory this run selected, the project's at
        # the directory of its file. A project file must not choose where the user's value points.
        anchor = config_path.parent if project_state else selected_dir
        source = config_path if project_state else user_cfg_path
        setting = f"{source}: state_dir"
        cfg_state_dir = resolve_path(anchor / expand_path(merged["state_dir"], setting, base=anchor), setting)

    capture_root, state_root, identity_path, project_identity, default = roots(
        base_dir,
        explicit=explicit and project is None,
        state_directory=cfg_state_dir,
        validate=not project_state,  # checked on first use, after the approval
    )
    explicit_state = bool(cfg_state_dir is not None or os.environ.get("AGROUTE_STATE_DIR"))
    if not names_are_utf8():
        shared = not explicit_state and not os.environ.get("AGROUTE_DISABLE_SPOOL")
        _require_ascii_names(
            capture_root, state_root, identity_path, config_path, user_cfg_path, spool_root() if shared else None
        )
    default_path, delivered, guarded = default
    default_store = DefaultStore(default_path) if delivered else None
    needs_record = guarded and not explicit_state
    return (_ProjectStateConfig if project_state else _DefaultStateConfig if needs_record else Config)(
        capture_root=capture_root,
        state_root=state_root,
        identity_path=identity_path,
        project_identity=project_identity,
        config_path=config_path,
        user_config_path=user_cfg_path,
        default_host=default_host,
        host_affinity_epsilon=epsilon,
        namespace_separator=separator,
        agents=agents,
        hooks=_validate_hooks(merged["hooks"], "hooks"),
        profiles=_validate_profiles(merged.get("profiles", {})),
        explicit_state=explicit_state,
        include_user_config=include_user_config,
        approval=ConfigApproval(
            config_path, capture_root, covered_settings(override),
            selection=(
                base_dir, selected, base_dir if project is not None else None,
            ),
            store=default_store if needs_record else None,
            named_store=DefaultStore(state_root) if state_directory is not None else None,
            unused=(DefaultStore(default_path), state_root) if guarded and explicit_state else None,
            user_config=include_user_config,
        ),
        default_store=default_store,
    )


def resolve_user_config_path() -> Path:
    env_user = os.environ.get("AGROUTE_USER_CONFIG")
    if env_user:
        return resolve_path(expand_path(env_user, "AGROUTE_USER_CONFIG"), "AGROUTE_USER_CONFIG")
    return resolve_path(config_home() / "agroute" / "config.toml", "user config")


def resolve_config_selection(
    config_path=None,
    *,
    project=None,
    include_user_config: bool = True,
) -> dict:
    """Resolve absolute project, config, and user-config paths for CLI commands and `Router`."""
    if config_path is not None and not expand_path(config_path, "config").is_absolute():
        resolve_path(".", "config", denied_ok=True)
    selection = {
        "path": None if config_path is None else expand_path(config_path, "config").absolute(),
        "project": (
            None
            if project is None and config_path is not None
            else resolve_path(project or ".", "project", denied_ok=True)
        ),
    }
    try:
        selection["user_config_file"] = resolve_user_config_path()
    except AgRouteError:
        if include_user_config:
            raise
    return selection


def load_cli_config(
    config_path=None,
    *,
    project=None,
    state_directory=None,
    include_user_config: bool = True,
):
    """Load configuration with the same path resolution as `Router`, without importing `router`."""
    return load_config(
        **resolve_config_selection(config_path, project=project, include_user_config=include_user_config),
        state_directory=state_directory,
        include_user_config=include_user_config,
    )


def _require_ascii_names(*paths) -> None:
    """Stop where Python would store and compare a path under another name than in a UTF-8 locale."""
    for path in paths:
        if path is not None and not str(path).isascii():
            raise AgRouteError(
                f"Python reads file names as {sys.getfilesystemencoding()} here, but agroute stores them as UTF-8, "
                f"and this path is not ASCII: {path}. Start Python with -X utf8 or use a UTF-8 locale"
            )


def _scan_toml_string(source: str, pos: int) -> int:
    """Advance past a TOML basic or literal (single-line or multiline) string starting at `pos`."""
    n = len(source)
    if source.startswith('"""', pos):
        pos += 3
        while pos < n:
            ch = source[pos]
            if ch == "\\":
                pos += 2
                continue
            if ch == '"':
                end = pos
                while end < n and source[end] == '"':
                    end += 1
                if end - pos >= 3:
                    return pos + min(end - pos, 5)
                pos = end
                continue
            pos += 1
        return n
    if source.startswith("'''", pos):
        pos += 3
        while pos < n:
            if source[pos] == "'":
                end = pos
                while end < n and source[end] == "'":
                    end += 1
                if end - pos >= 3:
                    return pos + min(end - pos, 5)
                pos = end
                continue
            pos += 1
        return n
    quote = source[pos]
    pos += 1
    while pos < n:
        ch = source[pos]
        if quote == '"' and ch == "\\":
            pos += 2
            continue
        if ch == quote:
            return pos + 1
        if ch in ("\n", "\r"):
            return pos
        pos += 1
    return n


def _scan_toml_key_path(source: str, pos: int) -> tuple[tuple[str, ...] | None, int]:
    """Scan a TOML dotted key starting at `pos` and return `(decoded_path, end_pos)`."""
    n = len(source)
    start = pos
    while pos < n:
        while pos < n and source[pos] in (" ", "\t"):
            pos += 1
        if pos >= n:
            break
        ch = source[pos]
        if ch in ('"', "'"):
            if source.startswith('"""', pos) or source.startswith("'''", pos):
                return None, pos
            pos = _scan_toml_string(source, pos)
        elif ch.isascii() and (ch.isalnum() or ch in ("_", "-")):
            while pos < n and source[pos].isascii() and (source[pos].isalnum() or source[pos] in ("_", "-")):
                pos += 1
        else:
            return None, pos
        while pos < n and source[pos] in (" ", "\t"):
            pos += 1
        if pos < n and source[pos] == ".":
            pos += 1
            continue
        break
    raw_key = source[start:pos].strip()
    if not raw_key:
        return None, pos
    try:
        parsed = tomllib.loads(f"{raw_key} = 0")
    except tomllib.TOMLDecodeError:
        return None, pos
    parts: list[str] = []
    cur: object = parsed
    while isinstance(cur, dict) and len(cur) == 1:
        key_part, cur = next(iter(cur.items()))
        parts.append(key_part)
    return (tuple(parts), pos) if parts else (None, pos)


def _scan_toml_value(source: str, pos: int) -> tuple[int, int]:
    """Scan one TOML value starting at `pos` and return `(val_start, val_end)`."""
    n = len(source)
    while pos < n and source[pos] in (" ", "\t"):
        pos += 1
    start = pos
    if pos >= n:
        return start, start
    ch = source[pos]
    if ch in ('"', "'"):
        return start, _scan_toml_string(source, pos)
    if ch in ("[", "{"):
        depth = 0
        while pos < n:
            c = source[pos]
            if c in ('"', "'"):
                pos = _scan_toml_string(source, pos)
                continue
            if c == "#":
                while pos < n and source[pos] != "\n":
                    pos += 1
                continue
            if c in ("[", "{"):
                depth += 1
            elif c in ("]", "}"):
                depth -= 1
                if depth == 0:
                    return start, pos + 1
            pos += 1
        return start, n
    while pos < n and source[pos] not in ("\n", "\r", "#"):
        pos += 1
    end = pos
    while end > start and source[end - 1] in (" ", "\t"):
        end -= 1
    return start, end


def _scan_toml_structure(
    source: str,
) -> tuple[list[tuple[int, int, tuple[str, ...], bool]], list[tuple[tuple[str, ...], int, int]]]:
    """Scan top-level TOML table headers and assignments across real string/comment/container boundaries."""
    n = len(source)
    pos = 0
    sections: list[tuple[int, int, tuple[str, ...], bool]] = []
    assignments: list[tuple[tuple[str, ...], int, int]] = []
    current_path: tuple[str, ...] = ()
    current_is_array = False

    def skip_rest_of_line(idx: int) -> int:
        while idx < n and source[idx] != "\n":
            idx += 1
        return idx + 1 if idx < n else n

    while pos < n:
        line_start = pos
        while pos < n and source[pos] in (" ", "\t"):
            pos += 1
        if pos >= n:
            break
        ch = source[pos]
        if ch in ("\n", "\r", "#"):
            pos = skip_rest_of_line(pos)
            continue
        if ch == "[":
            is_array = source.startswith("[[", pos)
            pos += 2 if is_array else 1
            path, pos = _scan_toml_key_path(source, pos)
            while pos < n and source[pos] in (" ", "\t"):
                pos += 1
            closing = "]]" if is_array else "]"
            if path is not None and source.startswith(closing, pos):
                pos += len(closing)
                while pos < n and source[pos] in (" ", "\t"):
                    pos += 1
                if pos >= n or source[pos] in ("\n", "\r", "#"):
                    line_end = skip_rest_of_line(pos)
                    sections.append((line_start, line_end, path, is_array))
                    current_path = path
                    current_is_array = is_array
                    pos = line_end
                    continue
            pos = skip_rest_of_line(pos)
            continue

        key_path, pos = _scan_toml_key_path(source, pos)
        while pos < n and source[pos] in (" ", "\t"):
            pos += 1
        if key_path is not None and pos < n and source[pos] == "=":
            val_start, val_end = _scan_toml_value(source, pos + 1)
            if not current_is_array:
                assignments.append((current_path + key_path, val_start, val_end))
            pos = skip_rest_of_line(val_end)
            continue
        pos = skip_rest_of_line(pos)
    return sections, assignments


def _update_agent_plan_toml_text(existing_text: str, agent: str, canonical_plan: str) -> str:
    if not existing_text.strip():
        return f'[agents.{agent}]\nplan = "{canonical_plan}"\n'

    target_path = ("agents", agent)
    target_plan_path = ("agents", agent, "plan")
    sections, assignments = _scan_toml_structure(existing_text)

    for full_path, val_start, val_end in assignments:
        if full_path == target_plan_path:
            updated = f'{existing_text[:val_start]}"{canonical_plan}"{existing_text[val_end:]}'
            return updated if updated.endswith("\n") else updated + "\n"

    for _, line_end, path, is_array in sections:
        if not is_array and path == target_path:
            prefix = existing_text[:line_end]
            sep = "" if prefix.endswith("\n") else "\n"
            updated = f'{prefix}{sep}plan = "{canonical_plan}"\n{existing_text[line_end:]}'
            return updated if updated.endswith("\n") else updated + "\n"

    for line_start, _, path, _ in sections:
        if len(path) > len(target_path) and path[: len(target_path)] == target_path:
            insert_block = f'[agents.{agent}]\nplan = "{canonical_plan}"\n\n'
            updated = f"{existing_text[:line_start]}{insert_block}{existing_text[line_start:]}"
            return updated if updated.endswith("\n") else updated + "\n"

    body = existing_text if existing_text.endswith("\n") else existing_text + "\n"
    body_lines = body.splitlines()
    if body_lines and body_lines[-1].strip() != "":
        body += "\n"
    return f'{body}[agents.{agent}]\nplan = "{canonical_plan}"\n'


def set_agent_plan_in_config(
    agent: str,
    raw_plan: str,
    *,
    config_path: str | Path | None = None,
    project: str | Path | None = None,
    scope: str = "user",
) -> dict:
    """Validate and persist `[agents.<agent>].plan` in user or project TOML configuration."""
    agent = agent_id(agent, "agent")
    if scope not in ("user", "project"):
        raise AgRouteError(f"config set-plan: unsupported scope {scope!r} (expected 'user' or 'project')")
    canonical_plan, _ = _validate_plan(raw_plan, f"agents.{agent}.plan", agent=agent)

    if scope == "project":
        if config_path is not None:
            target_path = resolve_path(expand_path(config_path, "config set-plan"), "config set-plan")
        else:
            target_path = resolve_path(Path(project if project is not None else ".") / "agroute.toml", "config set-plan")
    else:
        if config_path is not None:
            target_path = resolve_path(expand_path(config_path, "config set-plan"), "config set-plan")
        else:
            target_path = resolve_user_config_path()

    try:
        existing_text = target_path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        existing_text = ""
    except (OSError, UnicodeError) as exc:
        raise AgRouteError(f"config set-plan: unable to read {target_path}: {exc}") from exc

    new_text = _update_agent_plan_toml_text(existing_text, agent, canonical_plan)
    try:
        parsed = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise AgRouteError(f"config set-plan: invalid TOML in {target_path}: {exc}") from exc

    merged = _merge_config(_load_default_config_dict(), parsed, str(target_path))
    _, _, _, validated_agents = _validate_merged(merged)

    try:
        atomic_write(target_path, new_text)
    except OSError as exc:
        raise AgRouteError(f"config set-plan: unable to write {target_path}: {exc}") from exc
    return {
        "agent": agent,
        "plan": canonical_plan,
        "scope": scope,
        "config_path": str(target_path),
        "credit": deepcopy(validated_agents[agent]["credit"]),
    }
