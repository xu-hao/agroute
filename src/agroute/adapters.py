"""AgentAdapter interface and dynamic dispatch registry for coding agents."""

from __future__ import annotations

import abc
from copy import deepcopy
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from . import usage_process
from .process_launch import resolve_executable
from .route_token import append_route_token, quote_route_tokens, route_token_line
from .validation import AgRouteAuthError, AgRouteError, AgRouteNoQuotaWindowsError, AgRouteProbeTimeoutError


def _resolve_cli(name: str) -> str | None:
    """Resolve a provider CLI binary using PATH/PATHEXT on Windows and shutil.which on POSIX."""
    if sys.platform == "win32":
        return resolve_executable(name, is_win32=True)
    return shutil.which(name)

_CODEX_EXEC_RE = re.compile(r"(?:^|[\s/\"'])codex\s+exec\b")
_CLAUDE_PRINT_RE = re.compile(r"(?:^|[\s/\"'])claude\b[^\n;|&]*(?:\s(?:-p|--print)\b)")
_AGY_PRINT_RE = re.compile(r"(?:^|[\s/\"'])agy\b[^\n;|&]*(?:\s(?:-p|--prompt)\b)")

# The zero-token headless report. Some Claude Code releases (2.1.341+) answer it with `rate_limits: null`
# until the process has seen an API response, while later releases (2.1.353+) return live `rate_limits`
# directly.
CLAUDE_USAGE_ARGV = ["claude", "-p", "/usage", "--output-format", "stream-json", "--verbose", "--no-session-persistence"]
# The smallest real exchange: one turn, no built-in or MCP tools, no skills, no persisted session, the
# cheapest model. Its response carries `rate_limit_event` windows (or the billing refusal) for the account.
# `--max-turns` is accepted but not listed by `claude --help`.
CLAUDE_ONE_TURN_ARGV = [
    "claude", "-p", "ok", "--model", "haiku", "--tools", "", "--system-prompt", "Reply with the single word ok.",
    "--disable-slash-commands", "--strict-mcp-config", "--max-turns", "1",
    "--output-format", "stream-json", "--verbose", "--no-session-persistence",
]
# Headless `claude -p` probes (both `/usage` and the one-turn fallback) start the user's session hooks
# and plugins and wait on remote quota or API responses, routinely taking 16–25+ seconds in normal operation.
CLAUDE_PROBE_TIMEOUT_SECONDS = 60


class AgentAdapter(abc.ABC):
    """Abstract interface defining agent-specific discovery, invocation, and quota behavior."""

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """The canonical identifier for the agent (e.g. 'agy', 'claude', 'codex')."""
        ...

    @property
    @abc.abstractmethod
    def display_name(self) -> str:
        """Human-readable display name for the agent."""
        ...

    @property
    @abc.abstractmethod
    def capture_adapter(self) -> str:
        """Identifier of the CLI output capture adapter for this agent."""
        ...

    def validate_native_candidate(self, model: str, where: str) -> None:
        """Validate agent-specific constraints on native candidate model IDs."""
        pass

    @abc.abstractmethod
    def discover_candidates(
        self,
        surface: str,
        *,
        refresh: bool = False,
        **kwargs: Any,
    ) -> list[dict]:
        """Discover available model candidate cells on the given surface ('native' or 'cli')."""
        ...

    @abc.abstractmethod
    def build_native_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
        role: str = "Task Worker",
        subagent_type: str | None = None,
        workspace: str = "inherit",
    ) -> dict:
        """Build the host agent's native tool invocation directive."""
        ...

    @abc.abstractmethod
    def build_cli_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
    ) -> dict:
        """Build the non-interactive CLI invocation command and delivery mode."""
        ...

    @abc.abstractmethod
    def discover_live_usage_patch(self) -> dict:
        """Discover live usage/rate-limit patch from local session/log files or probe cache.

        With an optional `now` parameter it can leave out what is dated later than that time.
        """
        ...

    @abc.abstractmethod
    def probe_usage(self, cwd: Path) -> dict | None:
        """Probe live usage through the agent's own report command or app server.

        These cost no tokens, except that Claude follows a report without windows with one minimal model
        call for a `claude.ai` subscription login.
        """
        ...

    def probe_plan_tier(self, cwd: Path) -> str | None:
        """Probe live subscription plan tier when not already included in usage probe output."""
        return None

    def rate_card_key(self, model: str, effort: str | None, surface: str) -> str | None:
        """Exact built-in rate-card catalog key for a candidate cell; the model ID by default."""
        return model

    def resolve_quota_group(
        self,
        model_id: str,
        candidate: dict,
        effective_state: dict,
    ) -> tuple[str, dict, dict]:
        """Default quota group and tier resolution for standard models."""
        lower_id = model_id.lower()
        tokens = [tok for tok in re.split(r"[-_./:]+", lower_id) if tok]
        tiers = effective_state.get("tiers") or {}

        s5 = deepcopy(effective_state["session_5h"])
        w7 = deepcopy(effective_state["weekly_7d"])
        quota_group = "shared"

        specific_keys = [lower_id]
        if "tier" in candidate and str(candidate["tier"]).lower() not in specific_keys:
            specific_keys.append(str(candidate["tier"]).lower())
        for tok in tokens:
            if (
                len(tok) >= 3
                and tok not in ("gemini", "claude", "gpt", "low", "medium", "high", "xhigh", "max", "standard")
                and tok not in specific_keys
            ):
                specific_keys.append(tok)

        for key in specific_keys:
            if f"{key}-5h" in tiers:
                s5 = deepcopy(tiers[f"{key}-5h"])
                quota_group = key
            if f"{key}-weekly" in tiers:
                w7 = deepcopy(tiers[f"{key}-weekly"])
                quota_group = key
            elif key in tiers:
                w7 = deepcopy(tiers[key])
                quota_group = key

        return quota_group, s5, w7

    def resolve_quota_pools(
        self,
        model_id: str,
        candidate: dict,
        effective_state: dict,
    ) -> list[tuple[str, dict, dict]]:
        """Return all `(quota_group, session_5h, weekly_7d)` pools consumed by `model_id` (primary first)."""
        primary_group, s5, w7 = self.resolve_quota_group(model_id, candidate, effective_state)
        return [(primary_group, s5, w7)]

    @property
    def cli_binary(self) -> str | None:
        """Executable basename used for process/liveness detection, if this backend has a CLI."""
        return None

    @property
    def session_env_vars(self) -> tuple[str, ...]:
        """Host environment variables identifying an owner conversation/session."""
        return ()

    @property
    def session_payload_keys(self) -> tuple[str, ...]:
        """Hook payload keys identifying an owner conversation/session for this backend."""
        return ()

    @property
    def plan_presets(self) -> dict[str, dict]:
        """Subscription plan presets `{slug: {monthly_cost_usd, credit}}` for this backend."""
        return {}

    @property
    def plan_aliases(self) -> dict[str, str]:
        """Case-insensitive aliases mapping telemetry/user labels to canonical `plan_presets` slugs."""
        return {}

    def pool_group_alias(self, quota_group: str) -> str | None:
        """Return a canonical parent pool group alias for `quota_group`, if any."""
        return None

    def uses_top_level_fallback_for_pool(self, pool_group: str) -> bool:
        """Whether `pool_group` may fall back to top-level `session_5h`/`weekly_7d` windows."""
        return False

    def default_pool_order(self) -> list[str]:
        """Preferred display/priority order of quota pool groups in TUI views."""
        return ["shared"]

    def matches_cli_worker_argv(self, rest: list[str]) -> bool:
        """Return True when argv tokens after `cli_binary` represent a non-interactive CLI worker."""
        return bool(rest)

    def matches_cli_command(self, command_str: str) -> bool:
        """Return True when a shell command string invokes a non-interactive CLI worker for this backend."""
        return False

    def matches_host_payload(self, payload: dict) -> bool:
        """Return True when a lifecycle hook payload uniquely identifies this backend as host."""
        return False

    def native_completion_tools(self) -> dict[str, tuple[str, str]]:
        """Map post-tool completion tool names to `(expected_launch_tool, ended_reason)`."""
        return {}

    def normalize_model(self, model: str) -> str:
        """Canonical form for comparing a route's resolved model with a model a launch reports.

        The default compares ids case-insensitively. A host whose launch tool accepts only
        aliases overrides this so an alias and its full id compare equal.
        """
        return str(model).strip().lower()

    def model_version(self, model: str) -> tuple[str, tuple[int, ...]] | None:
        """`(family, version)` of a model id whose version can be ordered within its family.

        `None` (the default) for an id the host does not recognize: such a model is never
        dropped for a newer one and never compared with what a launch reports.
        """
        return None

    def model_variant(self, model: str) -> str:
        """What sets a model apart from others of its version, such as a context suffix; `""` for none.

        A newer version replaces an older one only within the same variant.
        """
        return ""

    def native_launch_target(self, family: str) -> str | None:
        """A model id with a recognized version that the native launch tool starts for `family`.

        `None` when that is not established.
        """
        return None

    def launch_model_mismatch(self, planned: str, reported: str) -> bool | None:
        """Whether a native launch reported another version than planned; `None` when not compared."""
        return None

    def native_launch_model(self, model: str) -> str:
        """The model value this host's native launch tool accepts for the resolved `model`."""
        return model

    def native_launch_warning(self, model: str) -> str | None:
        """Explain why the native launch tool may not accept `model`, or `None` when it does."""
        return None

    def native_prompt_params(self) -> dict[str, str]:
        """Map each native launch tool name to its parameter that carries the worker prompt."""
        return {}

    def tag_native_invocation(self, invocation: dict, route_id: str) -> dict:
        """Add the route token to a native launch invocation (see `route_token`).

        The token ends the prompt parameter when the invocation has one. Otherwise the
        invocation reports the exact line for the coordinator to end its own prompt with
        (`route_token_embedded` is `False`).
        """
        params = invocation.get("parameters")
        if not isinstance(params, dict):
            return invocation
        key = self.native_prompt_params().get(str(invocation.get("tool_name")))
        embedded = False
        if key is not None and isinstance(params.get(key), str):
            params[key] = append_route_token(params[key], route_id)
            embedded = True
        invocation["route_token"] = route_token_line(route_id)
        invocation["route_token_embedded"] = embedded
        return invocation

    def native_agent_tracker(self) -> Any | None:
        """A tracker whose `scan(owner_sessions)` returns agent events from runtime state, or `None`.

        `None` means the host offers no deterministic instrumentation for its native agents.
        """
        return None

    @property
    def uses_idle_stop_protocol(self) -> bool:
        """Whether this host's Stop hook uses `fullyIdle`/`terminationReason` idle signaling."""
        return False

    def handles_stop_payload(self, payload: dict) -> bool:
        """Return True when a Stop hook payload uses this backend's stop protocol."""
        return False

    def migrate_usage_state(self, state: dict, raw: dict) -> None:
        """Run optional backward-compatibility migrations on a loaded usage store agent state."""
        pass

    def matches_model_hint(self, model: str) -> bool:
        """Return True when an unqualified model ID should default to this backend."""
        return False

    def exec_channel(self, argv: list[str], *, prompt: str | None = None,
                     resume_session: str | None = None) -> tuple[Any, str | None]:
        """Return `(channel, None)` when `agr exec` can own this worker's input, else `(None, reason)`.

        `prompt` replaces the prompt carried in `argv`; `resume_session` resumes that host session.
        """
        return None, f"{self.display_name} workers have no agr exec input channel"


# Claude Code `Agent` tool `model` enum: the only values the tool accepts.
CLAUDE_AGENT_MODELS = ("opus", "sonnet", "haiku", "fable")
# `claude-<family>-<major>[-<minor>][-<yyyymmdd>]`, with an optional context suffix such as `[1m]`:
# the only ids whose version is compared.
_CLAUDE_VERSION_RE = re.compile(
    rf"^claude-({'|'.join(CLAUDE_AGENT_MODELS)})-(\d{{1,2}})(?:-(\d{{1,2}}))?(?:-\d{{8}})?(?:\[[a-z0-9]+\])?$"
)
# Variables that select a third-party provider, and its name in the catalog's alias targets.
_CLAUDE_VARIANT_RE = re.compile(r"\[([a-z0-9]+)\]$")
_CLAUDE_PROVIDER_ENV = (
    ("CLAUDE_CODE_USE_BEDROCK", "bedrock"),
    ("CLAUDE_CODE_USE_VERTEX", "vertex"),
    ("CLAUDE_CODE_USE_FOUNDRY", "foundry"),
)
# `claude --permission-mode` choices, as listed by `claude --help` (Claude Code 2.1.357).
CLAUDE_PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "dontAsk", "manual", "plan")
# Antigravity `invoke_subagent` model enum: abstract tiers that name no concrete model.
AGY_SUBAGENT_TIERS = ("inherit", "flash_lite", "flash", "pro")
# Roster names the Antigravity swarm reserves for addressing.
_SWARM_RESERVED_NAMES = frozenset({"all", "coordinator"})
_SWARM_DEFAULT_NAME = "task-worker"
_SWARM_MAX_NAME_LEN = 24


def _swarm_worker_name(role: str) -> str:
    """A short lowercase roster slug (`[a-z0-9]+(-[a-z0-9]+)*`, <=24 chars) for a swarm worker role."""
    name = "-".join(re.findall(r"[a-z0-9]+", role.lower()))[:_SWARM_MAX_NAME_LEN].strip("-")
    if not name or name in _SWARM_RESERVED_NAMES:
        return _SWARM_DEFAULT_NAME
    return name


class AgyAdapter(AgentAdapter):
    """Adapter for Google Antigravity (agy)."""

    @property
    def name(self) -> str:
        return "agy"

    @property
    def display_name(self) -> str:
        return "Antigravity"

    @property
    def capture_adapter(self) -> str:
        return "agy-print-v1"

    @property
    def cli_binary(self) -> str:
        return "agy"

    @property
    def session_env_vars(self) -> tuple[str, ...]:
        return ("ANTIGRAVITY_CONVERSATION_ID",)

    @property
    def session_payload_keys(self) -> tuple[str, ...]:
        return ("conversationId",)

    @property
    def plan_presets(self) -> dict[str, dict]:
        return {
            "free": {
                "monthly_cost_usd": 0.0,
                "credit": {"tiers": {"gemini": {"session_5h_credit_usd": 3.0, "weekly_7d_credit_usd": 10.0}}},
            },
            "plus-8": {
                "monthly_cost_usd": 8.0,
                "credit": {"tiers": {"gemini": {"session_5h_credit_usd": 12.0, "weekly_7d_credit_usd": 50.0}}},
            },
            "pro-20": {
                "monthly_cost_usd": 20.0,
                "credit": {
                    "tiers": {
                        "gemini": {"session_5h_credit_usd": 32.0, "weekly_7d_credit_usd": 135.0},
                        "3p": {"session_5h_credit_usd": 5.0, "weekly_7d_credit_usd": 10.0},
                    },
                },
            },
            "ultra-100": {
                "monthly_cost_usd": 100.0,
                "credit": {
                    "tiers": {
                        "gemini": {"session_5h_credit_usd": 80.0, "weekly_7d_credit_usd": 337.5},
                        "3p": {"session_5h_credit_usd": 12.5, "weekly_7d_credit_usd": 25.0},
                    },
                },
            },
            "ultra-200": {
                "monthly_cost_usd": 200.0,
                "credit": {
                    "tiers": {
                        "gemini": {"session_5h_credit_usd": 320.0, "weekly_7d_credit_usd": 1350.0},
                        "3p": {"session_5h_credit_usd": 25.0, "weekly_7d_credit_usd": 50.0},
                    },
                },
            },
        }

    @property
    def plan_aliases(self) -> dict[str, str]:
        return {
            "free": "free",
            "google-ai-free": "free",
            "google ai free": "free",
            "plus": "plus-8",
            "google-ai-plus": "plus-8",
            "google ai plus": "plus-8",
            "pro": "pro-20",
            "google-ai-pro": "pro-20",
            "google ai pro": "pro-20",
            "ultra": "ultra-200",
            "google-ai-ultra": "ultra-200",
            "google ai ultra": "ultra-200",
        }

    def pool_group_alias(self, quota_group: str) -> str | None:
        return "gemini" if quota_group in ("argon", "carbon", "hydrogen") else None

    def uses_top_level_fallback_for_pool(self, pool_group: str) -> bool:
        return pool_group == "gemini"

    def default_pool_order(self) -> list[str]:
        return ["shared", "gemini", "3p"]

    def matches_cli_worker_argv(self, rest: list[str]) -> bool:
        return (
            bool(rest)
            and rest[0] not in ("models", "plugin", "remote-control")
            and ("-p" in rest or "--prompt" in rest)
            and "/usage" not in rest
        )

    def matches_cli_command(self, command_str: str) -> bool:
        return bool(_AGY_PRINT_RE.search(command_str)) and "/usage" not in command_str

    def matches_host_payload(self, payload: dict) -> bool:
        return any(k in payload for k in ("conversationId", "fullyIdle", "executionNum", "terminationReason"))

    @property
    def uses_idle_stop_protocol(self) -> bool:
        return True

    def handles_stop_payload(self, payload: dict) -> bool:
        return any(k in payload for k in ("fullyIdle", "executionNum", "terminationReason", "continuationActive"))

    def native_agent_tracker(self) -> Any:
        from .native_agy import AgyNativeTracker
        return AgyNativeTracker()

    def migrate_usage_state(self, state: dict, raw: dict) -> None:
        from .usage import _migrate_legacy_agy_epoch_windows
        _migrate_legacy_agy_epoch_windows(state)

    def matches_model_hint(self, model: str) -> bool:
        lower = model.lower()
        return lower.startswith("gemini-") or lower in ("pro", "flash", "flash_lite", "inherit")

    def validate_native_candidate(self, model: str, where: str) -> None:
        from .discovery import _MODEL_SLUG
        if model not in AGY_SUBAGENT_TIERS and not _MODEL_SLUG.match(model):
            raise AgRouteError(
                f"{where}: Antigravity native model must be a concrete `agy models` slug "
                "or one of inherit, flash_lite, flash, pro"
            )

    def discover_candidates(
        self,
        surface: str,
        *,
        refresh: bool = False,
        **kwargs: Any,
    ) -> list[dict]:
        # The native `swarm` tool accepts every concrete `agy models` slug, so both
        # surfaces offer the same discovered (model, effort) cells.
        from .discovery import discover_agy_cli_candidates
        return discover_agy_cli_candidates(refresh=refresh)

    def rate_card_key(self, model: str, effort: str | None, surface: str) -> str | None:
        if surface == "native" and model in AGY_SUBAGENT_TIERS:
            # Subagent tiers name no concrete model; the catalog keys their labelled guesses.
            return f"agy:{model}"
        if effort is None:
            return model
        # CLI model IDs carry the effort as a suffix; strip exactly the cell's own effort.
        suffix = f"-{effort}"
        return model[: -len(suffix)] if model.endswith(suffix) else model

    def native_prompt_params(self) -> dict[str, str]:
        return {"invoke_subagent": "Prompt", "swarm": "brief"}

    def tag_native_invocation(self, invocation: dict, route_id: str) -> dict:
        super().tag_native_invocation(invocation, route_id)
        params = invocation.get("parameters")
        if invocation.get("tool_name") == "swarm" and isinstance(params, dict):
            # The roster name is the route id: a `swarm` call has no other field a hook can read
            # back, and `swarm kill` addresses the worker by this name.
            params["name"] = route_id
            invocation["route_token_embedded"] = True
        return invocation

    def build_native_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
        role: str = "Task Worker",
        subagent_type: str | None = None,
        workspace: str = "inherit",
    ) -> dict:
        if model in AGY_SUBAGENT_TIERS:
            # `invoke_subagent` accepts only its tier enum and has no effort control.
            params: dict[str, Any] = {
                "TypeName": subagent_type or "self",
                "Model": model,
                "Role": role,
                "Workspace": workspace,
            }
            if prompt is not None:
                params["Prompt"] = prompt
            return {
                "kind": "native_tool",
                "tool_name": "invoke_subagent",
                "parameters": params,
            }
        # A concrete slug already names its effort; the `swarm` tool runs it as given.
        params = {
            "action": "add",
            "name": _swarm_worker_name(role),
            "model": model,
            "workspace": workspace,
        }
        if prompt is not None:
            params["brief"] = prompt
        return {
            "kind": "native_tool",
            "tool_name": "swarm",
            "parameters": params,
        }

    def build_cli_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
    ) -> dict:
        argv = [
            "agy",
            "--output-format",
            "stream-json",
            "--model",
            model,
        ]
        if effort is not None:
            argv.extend(["--effort", effort])
        argv.append("-p")
        if prompt is not None:
            argv.append(prompt)
        return {
            "argv": argv,
            "prompt_delivery": "argv" if prompt is not None else "append_arg_or_stdin",
            "capture_adapter": self.capture_adapter,
        }

    def exec_channel(self, argv, *, prompt=None, resume_session=None):
        from .exec_channel import AgyChannel, build_channel

        return build_channel(AgyChannel, argv, prompt=prompt, resume_session=resume_session)

    def discover_live_usage_patch(self) -> dict:
        from .usage import _read_shared_probe_cache
        return _read_shared_probe_cache(self.name)

    def probe_plan_tier(self, cwd: Path) -> str | None:
        report = self._probe_plan_report(cwd)
        return report["detected_plan"] if report is not None else None

    def _probe_plan_report(self, cwd: Path) -> dict | None:
        import json
        import os
        import selectors
        import shlex
        import sys
        import tempfile
        import time

        if os.name != "posix" or not _resolve_cli("agy"):
            return None
        try:
            import pty
        except ImportError:
            return None

        from .config import reported_plan_slug
        from .quota_history import quota_history_label

        def _extract_plan(lines: list[str]) -> dict | None:
            for line in lines:
                brace = line.find("{")
                if brace < 0:
                    continue
                try:
                    obj = json.loads(line[brace:].strip())
                except ValueError:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("plan_tier"), str) and obj["plan_tier"].strip():
                    canonical = reported_plan_slug("agy", obj["plan_tier"])
                    if canonical is not None:
                        return {"detected_plan": canonical, "_history_plan": quota_history_label(obj["plan_tier"])}
            return None

        try:
            with tempfile.TemporaryDirectory() as tmp:
                out_file = Path(tmp) / "statusline.jsonl"
                helper_path = Path(tmp) / "helper.py"
                helper_path.write_text(
                    "import sys\n"
                    "data = sys.stdin.read()\n"
                    f"with open({str(out_file)!r}, 'a', encoding='utf-8') as out:\n"
                    "    out.write(data + '\\n')\n"
                    "print('ok')\n",
                    encoding="utf-8",
                )
                settings = json.dumps(
                    {
                        "statusLine": {
                            "type": "command",
                            "command": f"{shlex.quote(sys.executable)} {shlex.quote(str(helper_path))}",
                            "enabled": True,
                        }
                    }
                )
                master_fd: int | None = None
                slave_fd: int | None = None
                try:
                    master_fd, slave_fd = pty.openpty()
                    with usage_process.Command(
                        ["agy", "--settings", settings],
                        cwd=cwd,
                        stdin=slave_fd,
                        stdout=slave_fd,
                        stderr=slave_fd,
                        close_fds=True,
                    ) as cmd:
                        os.close(slave_fd)
                        slave_fd = None

                        deadline = time.monotonic() + 6.0
                        pty_buf = b""
                        with selectors.DefaultSelector() as sel:
                            sel.register(master_fd, selectors.EVENT_READ)
                            while time.monotonic() < deadline:
                                if sel.select(0.1):
                                    try:
                                        chunk = os.read(master_fd, 4096)
                                    except OSError:
                                        break
                                    if not chunk:
                                        break
                                    pty_buf += chunk
                                    found = _extract_plan(pty_buf.decode("utf-8", errors="replace").splitlines())
                                    if found is not None:
                                        cmd.settle(wait=1.5)
                                        return found
                                if out_file.is_file():
                                    try:
                                        lines = out_file.read_text(encoding="utf-8", errors="replace").splitlines()
                                    except OSError:
                                        lines = []
                                    found = _extract_plan(lines)
                                    if found is not None:
                                        cmd.settle(wait=1.5)
                                        return found
                                if cmd.proc.poll() is not None and not out_file.is_file():
                                    break
                finally:
                    if master_fd is not None:
                        try:
                            os.write(master_fd, b"\x04\x04")
                        except OSError:
                            pass
                        try:
                            os.close(master_fd)
                        except OSError:
                            pass
                    if slave_fd is not None:
                        try:
                            os.close(slave_fd)
                        except OSError:
                            pass
        except Exception:
            return None
        return None

    def probe_usage(self, cwd: Path) -> dict | None:
        if _resolve_cli("agy"):
            try:
                from .usage import PROBE_TIMEOUT_SECONDS

                proc = usage_process.run(
                    ["agy", "--output-format", "json", "-p", "/usage"], cwd=cwd, timeout=PROBE_TIMEOUT_SECONDS,
                )
                combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
                if combined:
                    from .usage import parse_native_usage
                    patch = parse_native_usage("agy", combined)
                    if patch and patch.get("detected_plan") is None:
                        plan_report = self._probe_plan_report(cwd)
                        if plan_report is not None:
                            patch.update(plan_report)
                    return patch
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise AgRouteError(f"usage probe: Antigravity command failed: {exc}") from exc
            raise AgRouteError("usage probe: Antigravity command returned no quota evidence")
        return None

    def resolve_quota_group(
        self,
        model_id: str,
        candidate: dict,
        effective_state: dict,
    ) -> tuple[str, dict, dict]:
        lower_id = model_id.lower()
        tokens = [tok for tok in re.split(r"[-_./:]+", lower_id) if tok]
        tiers = effective_state.get("tiers") or {}

        s5 = deepcopy(effective_state["session_5h"])
        w7 = deepcopy(effective_state["weekly_7d"])
        quota_group = "shared"
        has_multi_bucket = any(
            k in tiers for k in ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")
        )

        # Multi-provider buckets hosted inside Antigravity (e.g. Claude / GPT-OSS vs Gemini)
        if any(t in ("claude", "gpt", "opus", "sonnet", "haiku", "oss") for t in tokens):
            quota_group = "3p"
            if "3p-5h" in tiers:
                s5 = deepcopy(tiers["3p-5h"])
            elif has_multi_bucket:
                s5 = {"used_pct": None, "reset_at": None}
            if "3p-weekly" in tiers:
                w7 = deepcopy(tiers["3p-weekly"])
            elif has_multi_bucket:
                w7 = {"used_pct": None, "reset_at": None}
        elif any(t in ("gemini", "flash", "flash_lite", "pro", "argon", "carbon", "hydrogen") for t in tokens):
            quota_group = "gemini"
            if "gemini-5h" in tiers:
                s5 = deepcopy(tiers["gemini-5h"])
            elif has_multi_bucket and ("3p-5h" in tiers or "3p-weekly" in tiers) and "gemini-weekly" not in tiers:
                s5 = {"used_pct": None, "reset_at": None}
            if "gemini-weekly" in tiers:
                w7 = deepcopy(tiers["gemini-weekly"])
            elif has_multi_bucket and ("3p-5h" in tiers or "3p-weekly" in tiers) and "gemini-5h" not in tiers:
                w7 = {"used_pct": None, "reset_at": None}

        # Specific model or family overrides (e.g. argon, opus, sonnet, pro, flash)
        specific_keys = [lower_id]
        if "tier" in candidate and str(candidate["tier"]).lower() not in specific_keys:
            specific_keys.append(str(candidate["tier"]).lower())
        for tok in tokens:
            if (
                len(tok) >= 3
                and tok not in ("gemini", "claude", "gpt", "low", "medium", "high", "xhigh", "max", "standard")
                and tok not in specific_keys
            ):
                specific_keys.append(tok)

        for key in specific_keys:
            if f"{key}-5h" in tiers:
                s5 = deepcopy(tiers[f"{key}-5h"])
                quota_group = key
            if f"{key}-weekly" in tiers:
                w7 = deepcopy(tiers[f"{key}-weekly"])
                quota_group = key
            elif key in tiers:
                w7 = deepcopy(tiers[key])
                quota_group = key

        if lower_id == "pro" and "pro" not in tiers and "argon" in tiers:
            w7 = deepcopy(tiers["argon"])
            quota_group = "argon"

        return quota_group, s5, w7


class ClaudeAdapter(AgentAdapter):
    """Adapter for Claude Code (claude)."""

    @property
    def name(self) -> str:
        return "claude"

    @property
    def display_name(self) -> str:
        return "Claude Code"

    @property
    def capture_adapter(self) -> str:
        return "claude-sdk-v1"

    def native_completion_tools(self) -> dict[str, tuple[str, str]]:
        return {"Agent": ("Agent", "completed")}

    @property
    def cli_binary(self) -> str:
        return "claude"

    @property
    def session_env_vars(self) -> tuple[str, ...]:
        return ("CLAUDE_SESSION_ID",)

    @property
    def session_payload_keys(self) -> tuple[str, ...]:
        return ("session_id", "sessionId")

    @property
    def plan_presets(self) -> dict[str, dict]:
        return {
            "pro-20": {
                "monthly_cost_usd": 20.0,
                "credit": {"session_5h_credit_usd": 18.0, "weekly_7d_credit_usd": 45.0, "tiers": {}},
            },
            "max-5x": {
                "monthly_cost_usd": 100.0,
                "credit": {
                    "session_5h_credit_usd": 90.0,
                    "weekly_7d_credit_usd": 225.0,
                    "tiers": {"fable": {"weekly_7d_credit_usd": 75.0}},
                },
            },
            "max-20x": {
                "monthly_cost_usd": 200.0,
                "credit": {
                    "session_5h_credit_usd": 360.0,
                    "weekly_7d_credit_usd": 900.0,
                    "tiers": {"fable": {"weekly_7d_credit_usd": 300.0}},
                },
            },
        }

    @property
    def plan_aliases(self) -> dict[str, str]:
        return {
            "pro": "pro-20",
            "claude-pro": "pro-20",
            "max_5x": "max-5x",
            "claude-max-5x": "max-5x",
            "max_20x": "max-20x",
            "claude-max-20x": "max-20x",
        }

    def matches_cli_worker_argv(self, rest: list[str]) -> bool:
        return (
            bool(rest)
            and rest[0] not in ("auth", "plugin")
            and ("-p" in rest or "--print" in rest)
            and "/usage" not in rest
        )

    def matches_cli_command(self, command_str: str) -> bool:
        return bool(_CLAUDE_PRINT_RE.search(command_str)) and "/usage" not in command_str

    def native_agent_tracker(self, **paths):
        """Track `Agent` subagents from runtime state; `paths` override projects, tasks, `/proc` and state roots."""
        from .native_claude import ClaudeNativeTracker

        return ClaudeNativeTracker(**paths)

    def native_prompt_params(self) -> dict[str, str]:
        return {"Agent": "prompt"}

    def _agent_alias(self, model: str) -> str | None:
        for token in re.split(r"[^a-z0-9]+", str(model).lower()):
            if token in CLAUDE_AGENT_MODELS:
                return token
        return None

    def normalize_model(self, model: str) -> str:
        return self._agent_alias(model) or super().normalize_model(model)

    def native_launch_model(self, model: str) -> str:
        return self._agent_alias(model) or model

    def model_version(self, model: str) -> tuple[str, tuple[int, ...]] | None:
        match = _CLAUDE_VERSION_RE.match(str(model).strip().lower())
        if match is None:
            return None
        return match.group(1), (int(match.group(2)), int(match.group(3) or 0))

    def model_variant(self, model: str) -> str:
        match = _CLAUDE_VARIANT_RE.search(str(model).strip().lower())
        return match.group(1) if match else ""

    def native_launch_target(self, family: str) -> str | None:
        # Claude Code documents both: the variable pins the alias, the provider changes its target.
        # A value with no recognized version (an alias word, a provider id) is no evidence.
        pinned = os.environ.get(f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL", "").strip()
        if pinned and self.model_version(pinned) is not None:
            return pinned
        provider = next(
            (
                key
                for var, key in _CLAUDE_PROVIDER_ENV
                if os.environ.get(var, "").strip().lower() not in ("", "0", "false", "no", "off")
            ),
            None,
        )
        from .discovery import claude_alias_targets

        target = claude_alias_targets(provider=provider).get(family)
        return target if target and self.model_version(target) is not None else None

    def launch_model_mismatch(self, planned: str, reported: str) -> bool | None:
        planned_version, reported_version = self.model_version(planned), self.model_version(reported)
        return planned_version is not None and reported_version is not None and planned_version != reported_version

    def native_launch_warning(self, model: str) -> str | None:
        if self._agent_alias(model) is not None:
            return None
        return (
            f"the Claude Code Agent tool accepts only {', '.join(CLAUDE_AGENT_MODELS)} for `model`, "
            f"and '{model}' names none of them; the launch call keeps '{model}' and may be refused"
        )

    def migrate_usage_state(self, state: dict, raw: dict) -> None:
        if "availability" not in raw and "probe" not in raw:
            from .usage import _migrate_legacy_claude_state
            _migrate_legacy_claude_state(state)

    def matches_model_hint(self, model: str) -> bool:
        lower = model.lower()
        return lower.startswith("claude-") or lower in ("opus", "sonnet", "haiku", "fable")

    def discover_candidates(
        self,
        surface: str,
        *,
        refresh: bool = False,
        **kwargs: Any,
    ) -> list[dict]:
        from .discovery import discover_claude_candidates
        return discover_claude_candidates(
            claude_home=kwargs.get("claude_home"),
            warnings=kwargs.get("warnings"),
        )

    def build_native_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
        role: str = "Task Worker",
        subagent_type: str | None = None,
        workspace: str = "inherit",
    ) -> dict:
        params: dict[str, Any] = {
            "subagent_type": subagent_type or "general-purpose",
            "description": role,
            "model": self.native_launch_model(model),
        }
        if effort is not None:
            params["effort"] = effort
        if prompt is not None:
            params["prompt"] = prompt
        return {
            "kind": "native_tool",
            "tool_name": "Agent",
            "parameters": params,
        }

    def build_cli_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
        permission_mode: str | None = None,
        allowed_tools: list[str] | None = None,
    ) -> dict:
        argv = ["claude", "-p", "--verbose", "--output-format", "stream-json"]
        if permission_mode:
            argv.extend(["--permission-mode", permission_mode])
        if allowed_tools:
            # The flag takes every value up to the next flag, so `--model` must follow it:
            # a prompt appended to this argv would otherwise be read as another tool.
            argv.extend(["--allowedTools", ",".join(allowed_tools)])
        argv.extend(["--model", model])
        if effort is not None:
            argv.extend(["--effort", effort])
        if prompt is not None:
            argv.extend(["--", prompt])
        return {
            "argv": argv,
            "prompt_delivery": "argv" if prompt is not None else "append_arg_or_stdin",
            "capture_adapter": self.capture_adapter,
        }

    def exec_channel(self, argv, *, prompt=None, resume_session=None):
        from .exec_channel import ClaudeChannel, build_channel

        return build_channel(ClaudeChannel, argv, prompt=prompt, resume_session=resume_session)

    def discover_live_usage_patch(self, now=None) -> dict:
        from .usage import _discover_claude_live_patch, _read_shared_probe_cache
        patch = _discover_claude_live_patch(now)
        if patch:
            return patch
        return _read_shared_probe_cache(self.name)

    def resolve_quota_group(self, model_id, candidate, effective_state):
        group, s5, w7 = super().resolve_quota_group(model_id, candidate, effective_state)
        # Claude Code reports may qualify the model's bucket by surface.
        tokens = [token for token in re.split(r"[-_./:]+", model_id.lower())
                  if token not in ("claude", "code") and len(token) >= 3]
        tokens.append(str(candidate.get("tier", "")).lower())
        if group == "shared" and any(token in ("fable", "mythos") for token in tokens):
            group = "fable"
        for key, win in effective_state.get("tiers", {}).items():
            if any(token and key.startswith(token + "-") for token in tokens):
                if key.endswith("-5h"):
                    s5, group = deepcopy(win), key[:-3]
                elif key.endswith("-weekly"):
                    w7, group = deepcopy(win), key[:-7]
        return group, s5, w7

    def resolve_quota_pools(
        self,
        model_id: str,
        candidate: dict,
        effective_state: dict,
    ) -> list[tuple[str, dict, dict]]:
        """Return primary plus overlapping `shared` pool for tier-specific Claude models."""
        primary_group, s5, w7 = self.resolve_quota_group(model_id, candidate, effective_state)
        pools = [(primary_group, s5, w7)]
        if primary_group != "shared":
            pools.append((
                "shared",
                deepcopy(effective_state["session_5h"]),
                deepcopy(effective_state["weekly_7d"]),
            ))
        return pools

    def probe_plan_tier(self, cwd: Path) -> str | None:
        if not _resolve_cli("claude"):
            return None
        try:
            proc = usage_process.run(["claude", "auth", "status"], cwd=cwd, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        if not combined:
            return None
        import json
        from .usage import _extract_claude_detected_plan

        for candidate in [combined, *combined.splitlines()]:
            brace = candidate.find("{")
            if brace < 0:
                continue
            try:
                obj = json.loads(candidate[brace:].strip())
            except ValueError:
                continue
            if isinstance(obj, dict):
                detected = _extract_claude_detected_plan(obj)
                if detected is not None:
                    return detected
        return None

    def _probe_auth_status(self, cwd: Path, *, now_dt=None) -> dict | None:
        if not _resolve_cli("claude"):
            return None
        try:
            proc = usage_process.run(["claude", "auth", "status"], cwd=cwd, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        if not combined:
            return None
        import json
        from .usage import _claude_auth_status_from_obj, _claude_plan_report

        obj = None
        for candidate in [combined, *combined.splitlines()]:
            brace = candidate.find("{")
            if brace < 0:
                continue
            try:
                parsed = json.loads(candidate[brace:].strip())
            except ValueError:
                continue
            if isinstance(parsed, dict):
                obj = parsed
                break
        if obj is None:
            return None
        if "loggedIn" not in obj and obj.get("authMethod") != "none":
            return None

        check_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
        auth_patch = _claude_auth_status_from_obj(obj, raw_text=combined, now_dt=check_now)
        if auth_patch is not None:
            status = auth_patch["status"]
            error = auth_patch["error"]
            if status == "logged_out":
                try:
                    text_proc = usage_process.run(["claude", "auth", "status", "--text"], cwd=cwd, timeout=5)
                    text_out = "\n".join(
                        part for part in (text_proc.stdout, text_proc.stderr) if part
                    ).lower()
                    if "expired" in text_out:
                        status = "expired"
                        error = "Claude login expired; run 'claude auth login' to sign in again"
                except (OSError, subprocess.TimeoutExpired):
                    pass
            return {
                "logged_in": False,
                "status": status,
                "error": error,
            }

        if obj.get("loggedIn") is True:
            return {
                "logged_in": True,
                "auth_method": obj.get("authMethod"),
                **_claude_plan_report(obj),
            }
        return None

    def probe_usage(self, cwd: Path, *, now=None) -> dict | None:
        if not _resolve_cli("claude"):
            raise AgRouteError("usage probe: Claude CLI is not installed")
        from .config import FREE_PLAN
        from .usage import _now_utc

        now_dt = _now_utc(now) if now is not None else None
        auth_info = self._probe_auth_status(cwd, now_dt=now_dt)
        if auth_info is not None and auth_info.get("logged_in") is False:
            raise AgRouteAuthError(
                f"usage probe: {auth_info['error']}",
                auth_status=auth_info["status"],
                auth_reason=auth_info["error"],
            )
        plan_report = {
            key: auth_info[key] for key in ("detected_plan", "_history_plan") if auth_info is not None and key in auth_info
        }
        if plan_report.get("detected_plan") == FREE_PLAN:
            return plan_report
        try:
            return self._probe_quota(cwd, now, auth_info)
        except AgRouteError as exc:
            exc.plan_report = plan_report or None
            raise

    def _probe_quota(self, cwd: Path, now, auth_info) -> dict:
        """The quota windows and the plan of a login that can have a subscription."""
        from .usage import _CLAUDE_NO_RATE_LIMITS

        try:
            patch = self._run_quota_command(
                CLAUDE_USAGE_ARGV, cwd, CLAUDE_PROBE_TIMEOUT_SECONDS, now, auth_info
            )
        except (AgRouteNoQuotaWindowsError, AgRouteProbeTimeoutError) as fallback:
            # A zero-turn headless /usage reports null windows for every account, and on large session
            # histories it can also time out scanning transcripts. For a claude.ai subscription login,
            # one minimal exchange returns live rate_limit_event windows (or the billing refusal).
            # A key-billed account has no subscription windows and must never be charged for the call.
            if auth_info is None or auth_info.get("auth_method") != "claude.ai":
                raise
            try:
                patch = self._run_quota_command(
                    CLAUDE_ONE_TURN_ARGV, cwd, CLAUDE_PROBE_TIMEOUT_SECONDS, now, auth_info
                )
                if isinstance(fallback, AgRouteProbeTimeoutError) and isinstance(patch, dict):
                    patch["_usage_timeout_fallback"] = str(fallback)
            except AgRouteAuthError:
                raise
            except AgRouteError as one_turn:
                if isinstance(fallback, AgRouteProbeTimeoutError):
                    raise AgRouteProbeTimeoutError(
                        f"{fallback}; one-turn quota probe failed: {one_turn}"
                    ) from fallback
                raise AgRouteError(f"usage probe: {_CLAUDE_NO_RATE_LIMITS}; one-turn quota probe failed: {one_turn}") from fallback
        if patch.get("detected_plan") is None:
            detected = self.probe_plan_tier(cwd)
            if detected is None and auth_info is not None:
                detected = auth_info.get("detected_plan")
            if detected is not None:
                patch["detected_plan"] = detected
                if auth_info is not None and auth_info.get("detected_plan") == detected and "_history_plan" in auth_info:
                    patch.setdefault("_history_plan", auth_info["_history_plan"])
        return patch

    def _run_quota_command(self, argv, cwd: Path, timeout: float, now, auth_info) -> dict:
        """Run one Claude command and return its recognized quota or availability evidence."""
        from .usage import _patch_windows, _window_has_evidence, parse_native_usage

        try:
            proc = usage_process.run(argv, cwd=cwd, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            combined = "\n".join(part for part in (stdout, stderr) if part).strip()
            if combined:
                logged_in = auth_info is not None and auth_info.get("logged_in") is True
                try:
                    patch = parse_native_usage("claude", combined, now=now, claude_logged_in=logged_in)
                except AgRouteError:
                    pass
                else:
                    if isinstance(patch.get("auth"), dict) and patch["auth"].get("status"):
                        auth = patch["auth"]
                        raise AgRouteAuthError(
                            f"usage probe: {auth['error']}",
                            auth_status=auth["status"],
                            auth_reason=auth["error"],
                        ) from exc
                    has_shared = all(
                        isinstance(patch.get(k), dict) and patch[k].get("status") != "invalid" and _window_has_evidence(patch[k])
                        for k in ("session_5h", "weekly_7d")
                    )
                    is_refusal = (
                        patch.get("rate_limited") is True
                        or any(
                            isinstance(patch.get(k), dict) and patch[k].get("status") == "rejected"
                            for k in ("session_5h", "weekly_7d")
                        )
                        or bool(patch.get("cooldown_until"))
                    )
                    is_usage = argv is CLAUDE_USAGE_ARGV or "/usage" in argv
                    if is_refusal or (has_shared if is_usage else any(
                        win.get("status") != "invalid" and _window_has_evidence(win) for _, win in _patch_windows(patch)
                    )):
                        return patch
            label = "claude /usage" if (argv is CLAUDE_USAGE_ARGV or "/usage" in argv) else "one-turn call"
            raise AgRouteProbeTimeoutError(f"usage probe: {label} timed out after {timeout:g} seconds") from exc
        except OSError as exc:
            raise AgRouteError(f"usage probe: Claude command failed: {exc}") from exc
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        logged_in = auth_info is not None and auth_info.get("logged_in") is True
        # Cached transcripts are useful evidence, but cannot turn a failed
        # current probe into a fresh successful availability report.
        try:
            patch = parse_native_usage("claude", combined, now=now, claude_logged_in=logged_in)
            if proc.returncode != 0 and not (
                patch.get("auth", {}).get("status")
                or patch.get("rate_limited") is True
                or any(win.get("status") == "rejected" for _, win in _patch_windows(patch))
            ):
                raise AgRouteError(f"usage probe: Claude command failed (exit {proc.returncode})")
            if not (
                patch.get("auth")
                or "rate_limited" in patch
                or patch.get("cooldown_until")
                or any(win.get("status") != "invalid" and _window_has_evidence(win) for _, win in _patch_windows(patch))
            ):
                raise AgRouteError("usage probe: Claude returned no subscription quota windows or availability status")
        except AgRouteError as exc:
            if logged_in and auth_info.get("auth_method") == "api_key":
                raise AgRouteError(
                    f"usage probe: Claude CLI is authenticated with an API key. {exc}"
                ) from exc
            raise
        if isinstance(patch.get("auth"), dict) and patch["auth"].get("status"):
            auth = patch["auth"]
            raise AgRouteAuthError(
                f"usage probe: {auth['error']}",
                auth_status=auth["status"],
                auth_reason=auth["error"],
            )
        return patch


class CodexAdapter(AgentAdapter):
    """Adapter for OpenAI Codex CLI (codex)."""

    @property
    def name(self) -> str:
        return "codex"

    @property
    def display_name(self) -> str:
        return "Codex"

    @property
    def capture_adapter(self) -> str:
        return "codex-exec-v1"

    @property
    def cli_binary(self) -> str:
        return "codex"

    @property
    def session_env_vars(self) -> tuple[str, ...]:
        return ("CODEX_THREAD_ID", "CODEX_SESSION_ID")

    @property
    def session_payload_keys(self) -> tuple[str, ...]:
        return ("thread_id", "threadId")

    @property
    def plan_presets(self) -> dict[str, dict]:
        return {
            "plus-20": {
                "monthly_cost_usd": 20.0,
                "credit": {"session_5h_credit_usd": 20.0, "weekly_7d_credit_usd": 50.0, "tiers": {}},
            },
            "pro-100": {
                "monthly_cost_usd": 100.0,
                "credit": {"session_5h_credit_usd": 100.0, "weekly_7d_credit_usd": 250.0, "tiers": {}},
            },
            "pro-200": {
                "monthly_cost_usd": 200.0,
                "credit": {"session_5h_credit_usd": 200.0, "weekly_7d_credit_usd": 500.0, "tiers": {}},
            },
            "pro-500": {
                "monthly_cost_usd": 500.0,
                "credit": {"session_5h_credit_usd": 500.0, "weekly_7d_credit_usd": 1250.0, "tiers": {}},
            },
        }

    @property
    def plan_aliases(self) -> dict[str, str]:
        return {
            "plus": "plus-20",
            "chatgpt-plus": "plus-20",
            "prolite": "pro-100",
            "pro": "pro-200",
            "promax": "pro-500",
            "chatgpt-pro": "pro-200",
        }

    def matches_cli_worker_argv(self, rest: list[str]) -> bool:
        return bool(rest) and rest[0] == "exec"

    def matches_cli_command(self, command_str: str) -> bool:
        return bool(_CODEX_EXEC_RE.search(command_str))

    def matches_host_payload(self, payload: dict) -> bool:
        return "thread_id" in payload or "threadId" in payload

    def native_completion_tools(self) -> dict[str, tuple[str, str]]:
        return {"close_agent": ("spawn_agent", "agent_close")}

    def native_prompt_params(self) -> dict[str, str]:
        return {"spawn_agent": "message"}

    def tag_native_invocation(self, invocation: dict, route_id: str) -> dict:
        # Concurrent workers can share a role. Only the message carries a linkable token.
        if invocation.get("tool_name") == "spawn_agent":
            params = invocation["parameters"]
            params["task_name"] += "_" + route_id.removeprefix("route-")
        return super().tag_native_invocation(invocation, route_id)

    def native_agent_tracker(self, state_dir: Path | None = None, **paths: Any) -> Any:
        """Track `spawn_agent` subagents from Codex SQLite state, turn status, rollouts, and writer locks."""
        from .native_codex import CodexNativeTracker

        return CodexNativeTracker(state_dir, **paths)

    def migrate_usage_state(self, state: dict, raw: dict) -> None:
        from .usage import _migrate_codex_limit
        _migrate_codex_limit(state)

    def discover_candidates(
        self,
        surface: str,
        *,
        refresh: bool = False,
        **kwargs: Any,
    ) -> list[dict]:
        from .discovery import discover_codex_candidates
        return discover_codex_candidates(codex_home=kwargs.get("codex_home"))

    def build_native_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
        role: str = "Task Worker",
        subagent_type: str | None = None,
        workspace: str = "inherit",
    ) -> dict:
        # Codex accepts a task name, but no agent_type. Keep legacy overrides as naming hints.
        stem = "_".join(re.findall(r"[a-z0-9]+", (subagent_type or role).lower()))
        params: dict[str, Any] = {
            "task_name": stem[:32].rstrip("_") or "task_worker",
            "fork_turns": "none",
            "model": model,
        }
        if effort is not None:
            params["reasoning_effort"] = effort
        if prompt is not None:
            params["message"] = quote_route_tokens(prompt)
        return {
            "kind": "native_tool",
            "tool_name": "spawn_agent",
            "parameters": params,
        }

    def build_cli_invocation(
        self,
        model: str,
        effort: str | None,
        *,
        prompt: str | None = None,
    ) -> dict:
        argv = [
            "codex",
            "exec",
            "--json",
            "--model",
            model,
        ]
        if effort is not None:
            argv.extend(["-c", f"model_reasoning_effort={effort}"])
        if prompt is not None:
            argv.extend(["--", prompt])
        return {
            "argv": argv,
            "prompt_delivery": "argv_after_double_dash" if prompt is not None else "append_arg_or_stdin",
            "capture_adapter": self.capture_adapter,
        }

    def exec_channel(self, argv, *, prompt=None, resume_session=None):
        from .exec_channel import CodexChannel, build_channel

        return build_channel(CodexChannel, argv, prompt=prompt, resume_session=resume_session)

    def discover_live_usage_patch(self, now=None) -> dict:
        from .usage import _discover_codex_live_patch, _read_shared_probe_cache
        patch = _discover_codex_live_patch(now)
        if patch:
            return patch
        return _read_shared_probe_cache(self.name)

    def probe_usage(self, cwd: Path) -> dict | None:
        from .usage import _probe_codex_app_server
        rpc_patch = _probe_codex_app_server(cwd)
        if rpc_patch:
            return rpc_patch
        return None


class OpenHandsAdapter(AgentAdapter):
    """Local CLI-only Fireworks worker."""

    name = "openhands"
    display_name = "OpenHands"
    cli_binary = "openhands"
    capture_adapter = "openhands-json"
    model = "deepseek-v4p1-flash"

    def discover_candidates(self, surface, **kwargs):
        return []

    def build_native_invocation(self, *args, **kwargs):
        raise AgRouteError("OpenHands supports CLI workers only")

    def build_cli_invocation(self, model, effort, *, prompt=None):
        if model != self.model or effort is not None:
            raise AgRouteError("OpenHands requires DeepSeek V4.1 Flash with no effort override")
        argv = ["openhands", "--headless", "--override-with-envs", "--json", "-t"]
        if prompt is not None:
            argv.append(prompt)
        return {"argv": argv, "prompt_delivery": "argv" if prompt else "append_arg",
                "capture_adapter": self.capture_adapter}

    def discover_live_usage_patch(self, now=None):
        return {}

    def probe_usage(self, cwd, **kwargs):
        return None


class AgentRegistry:
    """Registry of AgentAdapter instances supporting lookup and registration."""

    def __init__(self) -> None:
        self._adapters: dict[str, AgentAdapter] = {}

    def register(self, adapter: AgentAdapter) -> None:
        """Register an adapter under its adapter.name."""
        self._adapters[adapter.name] = adapter

    def unregister(self, name: str) -> AgentAdapter | None:
        """Unregister an adapter by name (useful for test fixtures)."""
        return self._adapters.pop(name, None)

    def get(self, name: str) -> AgentAdapter:
        """Retrieve an adapter by agent name, raising AgRouteError if unknown."""
        adapter = self._adapters.get(name)
        if adapter is None:
            valid = ", ".join(repr(k) for k in sorted(self._adapters.keys()))
            raise AgRouteError(f"unsupported agent '{name}' (expected one of [{valid}])")
        return adapter

    def list(self) -> list[str]:
        """Return a sorted list of registered agent names."""
        return sorted(self._adapters.keys())

    def __contains__(self, name: str) -> bool:
        return name in self._adapters


default_registry = AgentRegistry()
default_registry.register(AgyAdapter())
default_registry.register(ClaudeAdapter())
default_registry.register(CodexAdapter())
default_registry.register(OpenHandsAdapter())


def get_adapter(name: str) -> AgentAdapter:
    """Retrieve the registered AgentAdapter for name."""
    return default_registry.get(name)


def register_adapter(adapter: AgentAdapter) -> None:
    """Register an AgentAdapter into the default registry."""
    default_registry.register(adapter)


def list_adapters() -> list[str]:
    """Return the list of registered agent names."""
    return default_registry.list()
