"""Unit tests for the AgentAdapter interface, dynamic dispatch, and registry (#15)."""

from pathlib import Path
import pytest

from agroute import AgRouteError, Router, get_adapter, list_adapters, register_adapter
from agroute.adapters import (
    AgentAdapter,
    AgyAdapter,
    ClaudeAdapter,
    CodexAdapter,
    default_registry,
)


def test_default_adapters_registered():
    names = list_adapters()
    assert "agy" in names
    assert "claude" in names
    assert "codex" in names

    assert isinstance(get_adapter("agy"), AgyAdapter)
    assert isinstance(get_adapter("claude"), ClaudeAdapter)
    assert isinstance(get_adapter("codex"), CodexAdapter)

    with pytest.raises(AgRouteError, match="unsupported agent 'unknown'"):
        get_adapter("unknown")


def test_adapter_properties():
    agy = get_adapter("agy")
    claude = get_adapter("claude")
    codex = get_adapter("codex")

    assert agy.name == "agy"
    assert agy.display_name == "Antigravity"
    assert agy.capture_adapter == "agy-print-v1"

    assert claude.name == "claude"
    assert claude.display_name == "Claude Code"
    assert claude.capture_adapter == "claude-sdk-v1"

    assert codex.name == "codex"
    assert codex.display_name == "Codex"
    assert codex.capture_adapter == "codex-exec-v1"


def test_validate_native_candidate():
    agy = get_adapter("agy")
    claude = get_adapter("claude")
    codex = get_adapter("codex")

    # Agy accepts the invoke_subagent tier enum and concrete `agy models` slugs (swarm tool)
    for valid in ("inherit", "flash_lite", "flash", "pro", "gemini-custom", "claude-opus-5-5-high"):
        agy.validate_native_candidate(valid, "where")

    with pytest.raises(AgRouteError, match="Antigravity native model must be a concrete"):
        agy.validate_native_candidate("Gemini Custom", "where")

    # Claude and Codex allow arbitrary bare model strings
    claude.validate_native_candidate("custom-claude", "where")
    codex.validate_native_candidate("custom-codex", "where")


def test_build_native_and_cli_invocation_dispatch():
    agy = get_adapter("agy")
    claude = get_adapter("claude")
    codex = get_adapter("codex")

    # Native invocations
    nat_agy = agy.build_native_invocation("pro", "standard", prompt="do stuff", role="Worker")
    assert nat_agy["kind"] == "native_tool"
    assert nat_agy["tool_name"] == "invoke_subagent"
    assert nat_agy["parameters"]["Prompt"] == "do stuff"
    assert nat_agy["parameters"]["TypeName"] == "self"

    nat_claude = claude.build_native_invocation("claude-sonnet-4-6", "high", prompt="review", role="Reviewer")
    assert nat_claude["kind"] == "native_tool"
    assert nat_claude["tool_name"] == "Agent"
    assert nat_claude["parameters"]["prompt"] == "review"
    assert nat_claude["parameters"]["description"] == "Reviewer"

    nat_codex = codex.build_native_invocation("gpt-5.4", "medium", prompt="build", subagent_type="coder")
    assert nat_codex["kind"] == "native_tool"
    assert nat_codex["tool_name"] == "spawn_agent"
    assert nat_codex["parameters"] == {
        "task_name": "coder", "message": "build", "fork_turns": "none",
        "model": "gpt-5.4", "reasoning_effort": "medium",
    }

    # CLI invocations
    cli_agy = agy.build_cli_invocation("gemini-2.5-pro", "high", prompt="audit")
    assert cli_agy["argv"] == [
        "agy",
        "--output-format",
        "stream-json",
        "--model",
        "gemini-2.5-pro",
        "--effort",
        "high",
        "-p",
        "audit",
    ]
    assert cli_agy["prompt_delivery"] == "argv"
    assert cli_agy["capture_adapter"] == "agy-print-v1"

    cli_agy_fixed = agy.build_cli_invocation("gemini-pro-orchestrator", None, prompt="audit")
    assert cli_agy_fixed["argv"] == [
        "agy",
        "--output-format",
        "stream-json",
        "--model",
        "gemini-pro-orchestrator",
        "-p",
        "audit",
    ]

    cli_claude = claude.build_cli_invocation("claude-opus-4-6", "medium", prompt="refactor")
    assert cli_claude["argv"] == [
        "claude",
        "-p",
        "--verbose",
        "--output-format",
        "stream-json",
        "--model",
        "claude-opus-4-6",
        "--effort",
        "medium",
        "--",
        "refactor",
    ]
    assert cli_claude["capture_adapter"] == "claude-sdk-v1"
    assert claude.build_cli_invocation("claude-opus-4-6", None, prompt="refactor")["argv"] == [
        "claude", "-p", "--verbose", "--output-format", "stream-json", "--model", "claude-opus-4-6", "--", "refactor",
    ]
    assert "effort" not in claude.build_native_invocation("claude-opus-4-6", None, prompt="refactor")["parameters"]

    cli_codex = codex.build_cli_invocation("gpt-5.4", "high", prompt="test")
    assert cli_codex["argv"] == [
        "codex",
        "exec",
        "--json",
        "--model",
        "gpt-5.4",
        "-c",
        "model_reasoning_effort=high",
        "--",
        "test",
    ]
    assert cli_codex["capture_adapter"] == "codex-exec-v1"
    assert codex.build_cli_invocation("gpt-5.4", None, prompt="test")["argv"] == [
        "codex", "exec", "--json", "--model", "gpt-5.4", "--", "test",
    ]
    assert "reasoning_effort" not in codex.build_native_invocation("gpt-5.4", None, prompt="test")["parameters"]


def test_resolve_quota_group_specializations():
    agy = get_adapter("agy")
    claude = get_adapter("claude")

    effective_state = {
        "session_5h": {"used_pct": 10.0, "reset_at": None},
        "weekly_7d": {"used_pct": 20.0, "reset_at": None},
        "tiers": {
            "3p-5h": {"used_pct": 55.0, "reset_at": None},
            "gemini-5h": {"used_pct": 45.0, "reset_at": None},
            "argon": {"used_pct": 80.0, "reset_at": None},
        },
    }

    # 1. agy with 3p model routes to 3p bucket when no specific tier override exists
    group, s5, _ = agy.resolve_quota_group("claude-sonnet-4-6", {}, effective_state)
    assert group == "3p"
    assert s5["used_pct"] == 55.0

    # 2. agy with gemini model routes to gemini bucket
    group, s5, _ = agy.resolve_quota_group("gemini-2.5-flash", {}, effective_state)
    assert group == "gemini"
    assert s5["used_pct"] == 45.0

    # 3. agy with bare "pro" falls back to argon bucket when pro is absent
    group, _, w7 = agy.resolve_quota_group("pro", {}, effective_state)
    assert group == "argon"
    assert w7["used_pct"] == 80.0

    # 4. specific tier override takes precedence when present
    state_with_specific = {
        "session_5h": {"used_pct": 10.0, "reset_at": None},
        "weekly_7d": {"used_pct": 20.0, "reset_at": None},
        "tiers": {
            "3p-5h": {"used_pct": 55.0, "reset_at": None},
            "opus-5h": {"used_pct": 75.0, "reset_at": None},
        },
    }
    group_spec, s5_spec, _ = agy.resolve_quota_group("claude-opus-4-6", {}, state_with_specific)
    assert group_spec == "opus"
    assert s5_spec["used_pct"] == 75.0

    group_claude, s5_claude, _ = claude.resolve_quota_group("claude-opus-4-6", {}, state_with_specific)
    assert group_claude == "opus"
    assert s5_claude["used_pct"] == 75.0


def test_custom_agent_adapter_registration(tmp_path):
    class CustomAgentAdapter(AgentAdapter):
        @property
        def name(self) -> str:
            return "custom_bot"

        @property
        def display_name(self) -> str:
            return "Custom Bot"

        @property
        def capture_adapter(self) -> str:
            return "custom-bot-v1"

        def discover_candidates(self, surface: str, *, refresh: bool = False, **kwargs) -> list[dict]:
            return [{"model": "bot-fast", "effort": "low"}]

        def build_native_invocation(self, model: str, effort: str, *, prompt=None, **kwargs) -> dict:
            return {"kind": "native_tool", "tool_name": "custom_call", "parameters": {"prompt": prompt}}

        def build_cli_invocation(self, model: str, effort: str | None, *, prompt=None) -> dict:
            return {
                "argv": ["bot", "run", "--model", model, prompt or ""],
                "prompt_delivery": "argv",
                "capture_adapter": self.capture_adapter,
            }

        def discover_live_usage_patch(self) -> dict:
            return {}

        def probe_usage(self, cwd: Path) -> dict | None:
            return {"rate_limited": False}

    custom = CustomAgentAdapter()
    register_adapter(custom)
    try:
        assert "custom_bot" in list_adapters()
        adapter = get_adapter("custom_bot")
        assert adapter is custom

        cands = adapter.discover_candidates("cli")
        assert cands == [{"model": "bot-fast", "effort": "low"}]

        cli_plan = adapter.build_cli_invocation("bot-fast", "low", prompt="hello")
        assert cli_plan["argv"] == ["bot", "run", "--model", "bot-fast", "hello"]
    finally:
        default_registry.unregister("custom_bot")
    assert "custom_bot" not in list_adapters()


def test_fourth_backend_plugs_in_across_core_modules_without_core_edits(tmp_path):
    from agroute import Router
    from agroute.adapters import AgentAdapter, default_registry, register_adapter
    from agroute.calibration import _canonical_pool_group_for_window
    from agroute.config import load_config, set_agent_plan_in_config
    from agroute.discovery import discover_claude_candidates, discover_codex_candidates
    from agroute.hooks import _extract_session_id, _infer_host, _parse_cli_worker_command
    from agroute.liveness import _binary_base, discover_owner_session, host_agent_binaries
    from agroute.routes import infer_agent_from_model
    from agroute.tui import _ordered_pool_entries, role_filter_cycle
    from agroute.usage import USAGE_STORE_FORMAT, _empty_agent_state, _validate_store_payload
    from agroute.validation import agent_id

    migrated_calls = []

    class FourthBackendAdapter(AgentAdapter):
        @property
        def name(self) -> str:
            return "custombot"

        @property
        def display_name(self) -> str:
            return "CustomBot"

        @property
        def capture_adapter(self) -> str:
            return "custombot-cli-v1"

        @property
        def cli_binary(self) -> str | None:
            return "custombot"

        @property
        def session_env_vars(self) -> tuple[str, ...]:
            return ("CUSTOMBOT_SESSION_ID",)

        @property
        def session_payload_keys(self) -> tuple[str, ...]:
            return ("custombotSessionId",)

        @property
        def plan_presets(self) -> dict[str, dict]:
            return {
                "starter-10": {
                    "monthly_cost_usd": 10.0,
                    "credit": {
                        "session_5h_credit_usd": 15.0,
                        "weekly_7d_credit_usd": 40.0,
                        "tiers": {"alpha_pool": {"session_5h_credit_usd": 8.0, "weekly_7d_credit_usd": 20.0}},
                    },
                }
            }

        @property
        def plan_aliases(self) -> dict[str, str]:
            return {"starter": "starter-10"}

        def pool_group_alias(self, quota_group: str) -> str | None:
            return "alpha_pool" if quota_group == "alpha" else None

        def default_pool_order(self) -> list[str]:
            return ["shared", "alpha_pool"]

        def matches_cli_command(self, command_str: str) -> bool:
            return "custombot run" in command_str

        def matches_host_payload(self, payload: dict) -> bool:
            return "custombotSessionId" in payload

        def matches_model_hint(self, model: str) -> bool:
            return model.lower().startswith("cb-")

        def migrate_usage_state(self, state: dict, raw: dict) -> None:
            migrated_calls.append(raw.get("source"))

        def discover_candidates(self, surface: str, *, refresh: bool = False, **kwargs) -> list[dict]:
            return [
                {"model": "cb-fixed", "effort": "medium", "tier": "alpha", "supports_effort": False},
                {"model": "cb-flex", "effort": "high", "tier": "alpha", "supports_effort": True},
            ]

        def build_native_invocation(self, model: str, effort: str | None, *, prompt=None, role="Task Worker", subagent_type=None, workspace="inherit") -> dict:
            params = {"model": model, "role": role}
            if effort is not None:
                params["effort"] = effort
            if prompt is not None:
                params["prompt"] = prompt
            return {"kind": "native_tool", "tool_name": "spawn_custombot", "parameters": params}

        def build_cli_invocation(self, model: str, effort: str | None, *, prompt=None) -> dict:
            argv = ["custombot", "run", "--model", model]
            if effort is not None:
                argv.extend(["--effort", effort])
            if prompt is not None:
                argv.extend(["-p", prompt])
            return {"argv": argv, "prompt_delivery": "argv" if prompt else "append_arg_or_stdin", "capture_adapter": self.capture_adapter}

        def discover_live_usage_patch(self) -> dict:
            return {}

        def probe_usage(self, cwd) -> dict | None:
            return {
                "session_5h": {"used_pct": 12.0, "reset_at": "2026-12-06T17:00:00Z"},
                "weekly_7d": {"used_pct": 20.0, "reset_at": "2026-12-13T12:00:00Z"},
                "rate_limited": False,
            }

    register_adapter(FourthBackendAdapter())
    try:
        assert agent_id("custombot") == "custombot"
        assert "custombot" in host_agent_binaries()
        assert _binary_base({"comm": "node", "argv": ["/usr/local/bin/custombot", "--interactive"]}) == "custombot"
        assert "custombot" in role_filter_cycle()
        assert infer_agent_from_model("cb-fixed") == ("custombot", "cb-fixed")
        assert _parse_cli_worker_command("custombot run --model cb-fixed -p hello") == ("custombot", "cb-fixed")
        assert _infer_host(None, {"custombotSessionId": "s1"}) == "custombot"
        assert _extract_session_id({"custombotSessionId": "s1"}) == "s1"
        assert discover_owner_session("custombot", env={"CUSTOMBOT_SESSION_ID": "cb-sess-1"}) == {
            "host": "custombot",
            "session_id": "cb-sess-1",
        }

        plan_cfg_path = tmp_path / "plan-only.toml"
        set_res = set_agent_plan_in_config("codex", "pro-200", config_path=plan_cfg_path, scope="project")
        assert set_res["plan"] == "pro-200"

        cfg_path = tmp_path / "agroute.toml"
        cfg_path.write_text(
            '[agents.codex]\nenabled = false\n'
            '[agents.claude]\nenabled = false\n'
            '[agents.agy]\nnative_candidates = [{ model = "pro", effort = "high" }]\n'
            '[agents.custombot]\nplan = "starter"\n',
            encoding="utf-8",
        )
        cfg = load_config(cfg_path, project=tmp_path, include_user_config=False)
        assert cfg.agents["custombot"]["plan"] == "starter-10"
        assert cfg.agents["custombot"]["monthly_cost_usd"] == pytest.approx(10.0)

        # Legacy 3-agent usage store loads cleanly with a 4th backend registered and runs migrate_usage_state.
        legacy_store = {
            "format": USAGE_STORE_FORMAT,
            "agents": {k: _empty_agent_state() for k in ("codex", "claude", "agy")},
        }
        validated = _validate_store_payload(legacy_store)
        assert "custombot" in validated["agents"]
        assert len(migrated_calls) == 1

        # Pool alias + ordering delegate to the adapter.
        pool_group, prior, _ = _canonical_pool_group_for_window(
            "custombot", "alpha", "session_5h",
            cfg.agents["custombot"]["credit"], {},
        )
        assert pool_group == "alpha_pool" and prior == pytest.approx(8.0)
        ordered = _ordered_pool_entries("custombot", {"other": {}, "alpha_pool": {}, "shared": {}})
        assert [k for k, _ in ordered] == ["shared", "alpha_pool", "other"]

        # End-to-end Router.plan works for native + fixed-effort CLI fallback + cross-agent CLI.
        now = "2026-12-06T12:00:00Z"
        router = Router(cfg_path, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
        router.usage_set("agy", session_used_pct=10.0, weekly_used_pct=10.0, now=now)
        native_fixed = router.plan(
            "custombot",
            {"decision_id": "dec-cb-1", "chosen": {"model": "custombot/cb-fixed", "effort": "medium"}, "cap_met": True, "needs_review": False},
            prompt="check",
            now=now,
        )
        assert native_fixed["invocation"]["tool_name"] == "spawn_custombot"
        assert "effort" not in native_fixed["invocation"]["parameters"]
        assert native_fixed["fallback"]["worker_argv"] == ["custombot", "run", "--model", "cb-fixed", "-p", "check"]
        assert native_fixed["resolved_target"]["effort"] == "medium"

        cross_flex = router.plan(
            "agy",
            {"decision_id": "dec-cb-2", "chosen": {"model": "custombot/cb-flex", "effort": "high"}, "cap_met": True, "needs_review": False},
            prompt="check",
            now=now,
        )
        assert cross_flex["invocation"]["worker_argv"] == ["custombot", "run", "--model", "cb-flex", "--effort", "high", "-p", "check"]
    finally:
        default_registry.unregister("custombot")

    # Codex and Claude discovery also auto-detect supports_effort=False when catalogs declare empty effort lists.
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir()
    (codex_dir / "models_cache.json").write_text(
        '{"models": [{"slug": "gpt-fixed", "supported_reasoning_levels": [], "default_reasoning_level": "medium"},'
        ' {"slug": "gpt-flex", "supported_reasoning_levels": [{"effort": "high"}]}]}',
        encoding="utf-8",
    )
    codex_by_model = {c["model"]: c for c in discover_codex_candidates(codex_home=codex_dir)}
    assert codex_by_model["gpt-fixed"]["supports_effort"] is False
    assert codex_by_model["gpt-flex"]["supports_effort"] is True

    claude_dir = tmp_path / "claude_home"
    (claude_dir / "cache" / "model-catalog").mkdir(parents=True)
    (claude_dir / "cache" / "model-catalog" / "catalog.json").write_text(
        '{"catalog": {"config": {"models": ['
        '{"id": "claude-fixed-1", "runtime": {"effort_levels": [], "default_effort": "medium"}},'
        ' {"id": "claude-flex-1", "runtime": {"effort_levels": ["high"]}}'
        ']}}}',
        encoding="utf-8",
    )
    claude_by_model = {c["model"]: c for c in discover_claude_candidates(claude_home=claude_dir)}
    assert claude_by_model["claude-fixed-1"]["supports_effort"] is False
    assert claude_by_model["claude-flex-1"]["supports_effort"] is True
