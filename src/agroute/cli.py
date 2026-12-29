"""Command-line interface for agroute."""

import argparse
import importlib
import json
import os
from pathlib import Path
import sys

from . import __version__
from .files import atomic_write, read_stdin
from .validation import AgRouteError, displayable

_LAZY_ATTRS = {
    "Router": (".router", "Router"),
    "tui": (".tui", None),
}


def __getattr__(name: str):
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr = target
    mod = importlib.import_module(mod_name, __package__)
    value = mod if attr is None else getattr(mod, attr)
    globals()[name] = value
    return value


def _add_common_flags(parser, *, default=argparse.SUPPRESS, flag=argparse.SUPPRESS):
    """Options that every command takes. Only the main parser sets defaults: a command parser would
    replace a value given before the command with its own default."""
    parser.add_argument("--config", default=default, help="Path to agroute.toml configuration file")
    parser.add_argument("--state-dir", default=default, help="Explicit state directory override")
    parser.add_argument(
        "--no-user-config",
        action="store_true",
        default=flag,
        help="Ignore user-level ~/.config/agroute/config.toml",
    )
    parser.add_argument("--now", default=default, help="Evaluation timestamp override (ISO-8601 UTC)")
    parser.add_argument("--json", action="store_true", default=flag, help="Emit structured JSON output")


def _command(argv):
    """The command in `argv`, after any options that every command takes."""
    parser = argparse.ArgumentParser(prog="agr", add_help=False)
    _add_common_flags(parser)
    return next(iter(parser.parse_known_args(argv)[1]), None)


def _read_text(path, command):
    """The text of a file, or of the standard input when `path` is `None`."""
    if path is None:
        return read_stdin(command)
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise AgRouteError(f"{command}: unable to read {path}: {exc}") from exc


def _display_limit(value):
    try:
        limit = int(value)
        if limit >= 0:
            return limit
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("limit must be a non-negative integer")


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="agr",
        description="Configurable local agent router across Codex, Claude Code, and Antigravity.",
    )
    parser.add_argument("--version", action="version", version=f"agr {__version__}")
    _add_common_flags(parser, default=None, flag=False)

    subparsers = parser.add_subparsers(dest="command")

    # paths
    p_paths = subparsers.add_parser("paths", help="Show resolved capture and state roots")
    _add_common_flags(p_paths)

    # config
    p_config = subparsers.add_parser("config", help="Inspect or update agroute configuration")
    _add_common_flags(p_config)
    config_sub = p_config.add_subparsers(dest="config_command")

    p_c_show = config_sub.add_parser("show", help="Show active merged configuration and plan resolution")
    _add_common_flags(p_c_show)

    p_c_set_plan = config_sub.add_parser(
        "set-plan", help="Set subscription plan preset ('auto', 'none', or preset name) for an agent"
    )
    p_c_set_plan.add_argument("agent", help="Target agent (codex|claude|agy)")
    p_c_set_plan.add_argument("plan", help="Plan name ('auto', 'none'/'', or preset/alias)")
    scope_group = p_c_set_plan.add_mutually_exclusive_group()
    scope_group.add_argument(
        "--user",
        action="store_true",
        help="Write to user config ~/.config/agroute/config.toml (default)",
    )
    scope_group.add_argument(
        "--project",
        action="store_true",
        help="Write to project agroute.toml in the capture root",
    )
    _add_common_flags(p_c_set_plan)

    p_c_trust = config_sub.add_parser(
        "trust",
        help="Approve the project file's command and state_dir settings, and a default state directory that "
        "agr did not create, and show them",
    )
    p_c_trust.add_argument(
        "--check", action="store_true",
        help="Show what is approved or waiting, with the stored commands; record nothing",
    )
    p_c_trust.add_argument(
        "--store-only", action="store_true",
        help="Approve only the default state directory, or the one that --state-dir names",
    )
    p_c_trust.add_argument(
        "--without-review", action="store_true",
        help="Approve a state directory also when agr cannot show all of its stored commands",
    )
    _add_common_flags(p_c_trust)

    p_c_untrust = config_sub.add_parser(
        "untrust", help="Withdraw the approvals recorded for the project file and the default state directory"
    )
    p_c_untrust.add_argument(
        "--store-only", action="store_true", help="Withdraw only the approval of the default state directory"
    )
    _add_common_flags(p_c_untrust)

    # usage
    p_usage = subparsers.add_parser("usage", help="Inspect or update native agent quota and rate-limit state")
    _add_common_flags(p_usage)
    usage_sub = p_usage.add_subparsers(dest="usage_command")

    p_u_history = usage_sub.add_parser("history", help="Compare measured work per subscription window")
    p_u_history.add_argument("--agent", help="Filter by agent")
    p_u_history.add_argument("--window", choices=("5h", "7d"))
    _add_common_flags(p_u_history)

    p_u_show = usage_sub.add_parser("show", help="Show effective quota and eligibility per agent")
    p_u_show.add_argument("--agent", default=None, help="Filter to a single agent (codex|claude|agy)")
    _add_common_flags(p_u_show)

    p_u_set = usage_sub.add_parser("set", help="Explicitly set quota window percentages or cooldowns")
    p_u_set.add_argument("--agent", required=True, help="Target agent (codex|claude|agy)")
    p_u_set.add_argument("--session-used-pct", type=float, default=None, help="5h session used percentage (0-100)")
    p_u_set.add_argument("--session-reset-at", default=None, help="5h session reset timestamp (ISO-8601 or epoch)")
    p_u_set.add_argument("--weekly-used-pct", type=float, default=None, help="7d weekly used percentage (0-100)")
    p_u_set.add_argument("--weekly-reset-at", default=None, help="7d weekly reset timestamp (ISO-8601 or epoch)")
    p_u_set.add_argument("--tier", default=None, help="Model tier name (e.g. opus, sonnet, pro, flash)")
    p_u_set.add_argument("--tier-used-pct", type=float, default=None, help="Tier used percentage (0-100)")
    p_u_set.add_argument("--tier-reset-at", default=None, help="Tier reset timestamp (ISO-8601 or epoch)")
    rl_group = p_u_set.add_mutually_exclusive_group()
    rl_group.add_argument(
        "--rate-limited",
        dest="rate_limited",
        action="store_true",
        default=None,
        help="Mark the agent (or --tier, when given) as rate-limited",
    )
    rl_group.add_argument(
        "--no-rate-limited",
        dest="rate_limited",
        action="store_false",
        help="Clear rate-limit rejection on the agent (or --tier, when given)",
    )
    p_u_set.add_argument(
        "--cooldown-until",
        default=None,
        help="Rate-limit cooldown/reset expiry timestamp (scoped to --tier when given)",
    )
    _add_common_flags(p_u_set)

    p_u_ingest = usage_sub.add_parser("ingest", help="Parse native usage/status output for an agent")
    p_u_ingest.add_argument("--agent", required=True, help="Target agent (codex|claude|agy)")
    p_u_ingest.add_argument(
        "--tier",
        default=None,
        help="Optional model tier to scope a parsed rate-limit refusal (e.g. fable-weekly)",
    )
    p_u_ingest.add_argument("--file", default=None, help="Path to captured native status/event output")
    p_u_ingest.add_argument("--text", default=None, help="Inline native status/event text")
    _add_common_flags(p_u_ingest)

    p_u_probe = usage_sub.add_parser("probe", help="Run configured read-only usage_probe_cmd")
    p_u_probe.add_argument("--agent", default=None, help="Target agent (codex|claude|agy)")
    _add_common_flags(p_u_probe)

    p_u_clear = usage_sub.add_parser("clear", help="Clear stored quota state for an agent or all agents")
    p_u_clear.add_argument("--agent", default=None, help="Target agent (codex|claude|agy)")
    _add_common_flags(p_u_clear)

    # candidates
    p_cands = subparsers.add_parser("candidates", help="Emit filtered howhard-compatible candidates")
    p_cands.add_argument("--host", default=None, help="Current host agent (codex|claude|agy)")
    p_cands.add_argument("--include-agents", default=None, help="Comma-separated subset of agents to consider")
    p_cands.add_argument("--profile", default=None, help="Named candidate-filter profile from configuration")
    p_cands.add_argument("--output", default=None, help="Write the howhard candidate JSON array to this file")
    _add_common_flags(p_cands)

    # prices
    p_prices = subparsers.add_parser("prices", help="Manage calling-agent resolved model price entries")
    _add_common_flags(p_prices)
    prices_sub = p_prices.add_subparsers(dest="prices_command")

    p_p_pending = prices_sub.add_parser(
        "pending", help="Show discovered models awaiting calling-agent price resolution"
    )
    p_p_pending.add_argument("--host", default=None, help="Current host agent (codex|claude|agy)")
    p_p_pending.add_argument("--include-agents", default=None, help="Comma-separated subset of agents to consider")
    _add_common_flags(p_p_pending)

    p_p_resolve = prices_sub.add_parser(
        "resolve",
        help="Validate and store calling-agent model price resolutions in <state_root>/prices.json and the shared file",
    )
    p_p_resolve.add_argument("--file", required=True, help="Path to JSON resolution payload")
    _add_common_flags(p_p_resolve)

    p_p_show = prices_sub.add_parser(
        "show",
        help="Inspect stored calling-agent model price entries in <state_root>/prices.json and the shared file",
    )
    _add_common_flags(p_p_show)

    # inventory
    p_inv = subparsers.add_parser("inventory", help="Emit howhard.toml [inventories] block for howhard 6.0.0+")
    p_inv.add_argument("--host", default=None, help="Current host agent (codex|claude|agy)")
    p_inv.add_argument("--name", default="router", help="Inventory name in howhard.toml (default: router)")
    p_inv.add_argument("--include-agents", default=None, help="Comma-separated subset of agents to consider")
    p_inv.add_argument("--profile", default=None, help="Named candidate-filter profile from configuration")
    p_inv.add_argument("--format", choices=("toml", "json"), default="toml", help="Output format")
    p_inv.add_argument("--output", default=None, help="Write inventory output to this file")
    _add_common_flags(p_inv)

    # plan
    p_plan = subparsers.add_parser(
        "plan", help="Resolve a howhard decision JSON into a native or CLI execution plan"
    )
    p_plan.add_argument("--host", default=None, help="Current host agent (codex|claude|agy)")
    p_plan.add_argument("--decision", required=True, help="Path to howhard decision JSON file")
    p_plan.add_argument("--prompt", default=None, help="Authorized task prompt text")
    p_plan.add_argument("--prompt-file", default=None, help="File containing authorized task prompt text")
    p_plan.add_argument("--role", default="Task Worker", help="Worker role/description for native subagents")
    p_plan.add_argument("--subagent-type", default=None, help="Host-specific subagent type override")
    p_plan.add_argument("--workspace", default="inherit", help="Antigravity subagent workspace mode")
    p_plan.add_argument("--include-agents", default=None, help="Comma-separated subset of agents to consider")
    p_plan.add_argument("--meta", action="append", default=None, metavar="KEY=VALUE",
                        help="Attach opaque route metadata (repeatable, unique keys)")
    p_plan.add_argument("--profile", default=None, help="Named candidate-filter profile from configuration")
    p_plan.add_argument("--pid", type=int, default=None, help="Owning coordinator or worker OS PID override")
    p_plan.add_argument("--session-id", default=None, help="Owning coordinator conversation/session ID override")
    p_plan.add_argument(
        "--replaces",
        default=None,
        help="Active route ID (or unique prefix) superseded atomically by this plan",
    )
    p_plan.add_argument("--output", default=None, help="Write resolved execution plan JSON to this file")
    _add_common_flags(p_plan)

    # attach
    p_attach = subparsers.add_parser(
        "attach", help="Bind a live OS PID and/or conversation session onto an active planned route"
    )
    p_attach.add_argument("route_id", help="Planned route ID (or unique prefix)")
    attach_pid = p_attach.add_mutually_exclusive_group()
    attach_pid.add_argument("--pid", type=int, help="Bind a live PID, detecting CLI workers")
    attach_pid.add_argument("--owner-pid", type=int, help="Explicitly bind a live coordinator PID")
    p_attach.add_argument("--worker-pid", type=int, help="Explicitly bind a live worker PID")
    p_attach.add_argument("--session-id", default=None, help="Conversation/session ID to bind")
    p_attach.add_argument("--host", default=None, help="Host agent label for --session-id")
    _add_common_flags(p_attach)

    # exec
    p_exec = subparsers.add_parser("exec", help="Run a planned CLI worker and record its lifecycle")
    p_exec.add_argument("route_id", help="Open planned route ID (or unique prefix)")
    p_exec.add_argument("--cwd", default=None, help="Worker working directory")
    p_exec.add_argument("--output-file", default=None, help="Write worker stdout to a file")
    p_exec.add_argument("--stderr-file", default=None, help="Write worker stderr to a file")
    p_exec.add_argument("--no-channel", action="store_true",
                        help="Run the worker argv unchanged with inherited stdin (no agr send/interrupt)")
    p_exec.add_argument("--resume", action="store_true",
                        help="Resume the route's recorded worker session with the message read from stdin")
    _add_common_flags(p_exec)

    # send
    p_send = subparsers.add_parser("send", help="Send a message to a route's agr exec worker")
    p_send.add_argument("route_id", help="Open route ID (or unique prefix) run by agr exec")
    p_send.add_argument("message", help="Message text; '-' reads it from stdin")
    _add_common_flags(p_send)

    # interrupt
    p_interrupt = subparsers.add_parser("interrupt", help="Stop the current turn of a route's agr exec worker")
    p_interrupt.add_argument("route_id", help="Open route ID (or unique prefix) run by agr exec")
    _add_common_flags(p_interrupt)

    # hook
    p_hook = subparsers.add_parser(
        "hook", help="Process host lifecycle hook JSON from stdin (fail-open)"
    )
    p_hook.add_argument(
        "hook_event",
        choices=("session-start", "post-tool", "stop", "session-end", "subagent-start", "subagent-stop"),
        help="Lifecycle hook event type",
    )
    p_hook.add_argument("--host", default=None, help="Host agent (agy|claude|codex)")
    _add_common_flags(p_hook)

    # models
    p_models = subparsers.add_parser(
        "models", help="Discover or inspect available native and CLI model candidates per agent"
    )
    p_models.add_argument("--refresh", action="store_true", help="Force re-probing live CLI model catalogs")
    _add_common_flags(p_models)

    # list
    p_list = subparsers.add_parser("list", help="Show active and observed model routes")
    p_list.add_argument("--repo", default=None, help="Filter by repository name or path")
    p_list.add_argument("--agent", default=None, help="Filter by target agent (codex|claude|agy)")
    p_list.add_argument("--model", default=None, help="Filter by bare or provider-qualified model ID")
    p_list.add_argument(
        "--state",
        default=None,
        help="Filter by state (planned|working|waiting|unknown|finished|exited|failed|killed|clean|loud|silent|interrupted|ungraded|switched|abandoned|called_off|cancelled|replaced|expired), by cancelled_and_graded, or by route status, outcome or run state (routed|review|stale|done|unscored|running|ended)",
    )
    shown = p_list.add_mutually_exclusive_group()
    shown.add_argument("--limit", type=int, default=50, help="Maximum routes to display (default: 50)")
    shown.add_argument("--all", dest="limit", action="store_const", const=None, help="Display every recorded route")
    p_list.add_argument("--current-repo", action="store_true", help="Inspect only the current repository")
    _add_common_flags(p_list)

    # show
    p_show = subparsers.add_parser("show", help="Show one model route or decision in detail")
    p_show.add_argument("identifier", help="Route ID, decision ID, or execution ID (or unique prefix)")
    p_show.add_argument("--current-repo", action="store_true", help="Inspect only the current repository")
    _add_common_flags(p_show)

    # close
    p_close = subparsers.add_parser(
        "close",
        help="Close a planned route in routes.sqlite3 (link raw --native observation, record switch, or cancel)",
    )
    p_close.add_argument("route_id", help="Planned route ID (or unique prefix)")
    p_close.add_argument(
        "--status",
        choices=("done", "switched", "cancelled"),
        default=None,
        help="Terminal route status (defaults to 'switched' with --switched-to/--superseded-by, else 'done')",
    )
    p_close.add_argument("--howhard-state-dir", help="Read --obs from this howhard store")
    p_close.add_argument("--obs", default=None, help="Howhard execution ID to link")
    p_close.add_argument("--from", dest="switched_from", default=None, help="Prior route ID this route switched from")
    p_close.add_argument("--superseded-by", default=None, help="Replacement route ID that superseded this route")
    p_close.add_argument(
        "--switched-to",
        default=None,
        help="Target <agent>/<model> (spawns a live routed continuation route when switching without a second agr plan)",
    )
    effort_group = p_close.add_mutually_exclusive_group()
    effort_group.add_argument("--effort", default=None, help="Reasoning effort for --switched-to continuation route")
    effort_group.add_argument("--no-effort", action="store_true", help="Record null effort for a fixed-effort --switched-to continuation route")
    p_close.add_argument("--tokens", type=int, default=None, help="Measured token count on unscored route completion")
    p_close.add_argument("--seconds", type=float, default=None, help="Measured wall-clock seconds on unscored route completion")
    p_close.add_argument("--credit-usd", type=float, default=None, help="Measured quota credit USD consumed on unscored route completion")
    p_close.add_argument("--note", default=None, help="Optional close note")
    _add_common_flags(p_close)

    # tui
    p_tui = subparsers.add_parser("tui", help="Open the realtime model-route terminal view")
    p_tui.add_argument("--refresh-interval", type=float, default=1.0, help="Refresh interval in seconds (default: 1.0)")
    p_tui.add_argument("--no-probe", action="store_true", help="Disable automatic and manual usage probes")
    p_tui.add_argument("--repo", default=None, help="Initial repository filter")
    p_tui.add_argument("--agent", default=None, help="Initial target agent filter (codex|claude|agy)")
    bounds = p_tui.add_mutually_exclusive_group()
    bounds.add_argument("--limit", type=_display_limit, default=200,
                        help="Show all active routes plus N newest completed routes (default: 200)")
    bounds.add_argument("--all", dest="limit", action="store_const", const=None,
                        help="Show all route history without a display cutoff")
    p_tui.add_argument("--current-repo", action="store_true", help="Inspect only the current repository")
    _add_common_flags(p_tui)

    return parser


def _parse_plan_meta(items):
    meta = {}
    for item in items or ():
        key, sep, value = item.partition("=")
        if not sep:
            raise AgRouteError(f"plan: --meta expected 'KEY=VALUE', got {item!r}")
        if key in meta:
            raise AgRouteError(f"plan: duplicate --meta key {key!r}")
        meta[key] = value
    return meta


def _note_waiting_stores(router, args) -> None:
    """Say on standard error which stores of other repositories the list leaves out."""
    if not args.current_repo:
        from .routes import stores_without_record
        from .trust import waiting_stores_note

        router.stores_without_record = stores_without_record(router.config)
        waiting = sorted(path for path, fault in router.stores_without_record.items() if fault is None)
        if waiting:
            print(waiting_stores_note(waiting), file=sys.stderr)


def _note_unreadable_stores(stores) -> None:
    """Say on standard error which stores of other repositories the last list could not read."""
    if stores:
        from .trust import unreadable_stores_note

        print(unreadable_stores_note(stores), file=sys.stderr)


def _parse_include_agents(raw):
    if not raw:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def _encodable(text, encoding):
    """`text` with every character that `encoding` does not have replaced, so printing never fails."""
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        pass
    from . import tui

    plain = "".join(ch if ch.encode(encoding, "ignore") else tui.plain_char(ch) or ch for ch in text)
    return plain.encode(encoding, "backslashreplace").decode(encoding)


def _started_as_agr():
    """Whether this process was started as the `agr` script or as `python -m agroute`, so that it can start again."""
    program, arguments = Path(sys.argv[0]), sys.argv[1:]
    started = sys.orig_argv[:len(sys.orig_argv) - len(arguments)]
    if len(started) < 2 or [*started, *arguments] != sys.orig_argv:
        return False
    if program == Path(__file__).with_name("__main__.py"):
        return started[-1].endswith("agroute")
    return program.name == "agr" and started[-1] == sys.argv[0]


def _process_name(name=None):
    """The name of this process, as `liveness` reads it, or after setting it to `name`. Linux only."""
    try:
        with open("/proc/self/comm", "r+b", buffering=0) as handle:
            if name is not None:
                handle.write(os.fsencode(name))
            return os.fsdecode(handle.read()).removesuffix("\n")
    except OSError:
        return ""


def console_main():
    """The `agr` program. Another program calls `main`, which never replaces the running process.

    Where the locale gives Python another encoding for file names, start again with UTF-8. The same
    path would otherwise be read, stored and compared under a second name. The output keeps the
    encoding of the terminal, and the process keeps its name.
    """
    restarted = sys._xoptions.get("agroute_restart")
    if isinstance(restarted, str):
        encoding, _, name = restarted.partition(",")
        for stream in filter(None, (sys.stdout, sys.stderr)):
            stream.reconfigure(encoding=encoding, errors="backslashreplace")
        _process_name(name)
    elif sys.platform != "win32" and sys.getfilesystemencoding().lower() != "utf-8" and sys.executable and _started_as_agr():
        encoding = next((s.encoding for s in (sys.stdout, sys.stderr) if s is not None), "ascii")
        options = ["-X", "utf8", "-X", f"agroute_restart={encoding},{_process_name()}"]
        try:
            os.execv(sys.executable, [sys.executable, *options, *sys.orig_argv[1:]])
        except OSError:
            pass  # names that are not ASCII then stop with a clear error
    return main()


def _emit(payload, *, as_json=True):
    if isinstance(payload, str) and not as_json:
        payload = _encodable(displayable(payload), getattr(sys.stdout, "encoding", None) or "utf-8")
        sys.stdout.write(payload if payload.endswith("\n") else payload + "\n")
    else:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=False) + "\n")


def main(argv=None):
    parser = _build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    worker_argv = None
    if "exec" in raw_argv and "--" in raw_argv:
        marker = raw_argv.index("--")
        if _command(raw_argv[:marker]) == "exec":
            worker_argv = raw_argv[marker + 1:]
            raw_argv = raw_argv[:marker]
    args = parser.parse_args(raw_argv)
    if not args.command:
        parser.print_help(sys.stderr)
        return 2

    try:
        if args.command == "hook":
            if hasattr(sys.stdin, "reconfigure"):
                from .file_boundary import is_windows

                if is_windows():
                    # Host hook payloads are UTF-8 JSON; avoid cp1252 mojibake on Unicode Windows paths.
                    sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape")
                else:
                    sys.stdin.reconfigure(errors="surrogateescape")  # a payload can hold a path that is not UTF-8
            raw_in = sys.stdin.read()
            try:
                from .config import load_cli_config
                from .hooks import run_hook

                cfg = load_cli_config(
                    args.config,
                    state_directory=args.state_dir,
                    include_user_config=not args.no_user_config,
                )
                out = run_hook(cfg, args.hook_event, raw_in, host=args.host, now=args.now)
            except Exception:
                out = {}
            _emit(out, as_json=True)
            return 0

        tui = globals().get("tui") or __getattr__("tui")
        from .config import set_agent_plan_in_config
        from .price_store import format_pending_report, format_resolve_report, format_show_report
        Router = globals().get("Router") or __getattr__("Router")
        from .trust import require_approval, shown_path

        if args.command == "config" and args.config_command == "set-plan":
            scope = "project" if args.project else "user"
            project_root = None
            if scope == "project" and args.config is None:
                project_root = Router(
                    None,
                    state_directory=args.state_dir,
                    include_user_config=not args.no_user_config,
                ).config.capture_root
            res = set_agent_plan_in_config(
                args.agent,
                args.plan,
                config_path=args.config,
                project=project_root,
                scope=scope,
            )
            _emit(res, as_json=True)
            return 0

        router = Router(
            args.config,
            state_directory=args.state_dir,
            include_user_config=not args.no_user_config,
        )

        if args.command == "exec":
            return router.exec_route(
                args.route_id, worker_argv, cwd=args.cwd,
                output_file=args.output_file, stderr_file=args.stderr_file, now=args.now,
                no_channel=args.no_channel, resume=args.resume,
            )

        if args.command == "send":
            message = _read_text(None, "send") if args.message == "-" else args.message
            exec_args = (
                ["--config", str(router.config.config_path)]
                if args.config and router.config.config_path is not None
                else []
            ) + (["--no-user-config"] if args.no_user_config else [])
            _emit(router.send_route(args.route_id, message, exec_args=exec_args), as_json=True)
            return 0

        if args.command == "interrupt":
            _emit(router.interrupt_route(args.route_id), as_json=True)
            return 0

        if args.command == "config":
            sub = args.config_command or "show"
            if sub == "show":
                _emit(router.config_show(now=args.now), as_json=True)
                return 0
            if sub == "trust":
                _emit(router.config_trust(
                    check=args.check, store_only=args.store_only, without_review=args.without_review,
                ), as_json=True)
                return 0
            if sub == "untrust":
                _emit(router.config_untrust(store_only=args.store_only), as_json=True)
                return 0

        if args.command == "paths":
            _emit(router.paths(), as_json=True)
            return 0

        if args.command == "usage":
            sub = args.usage_command or "show"
            if sub == "history":
                from .usage_history import format_usage_history, read_usage_history

                report = read_usage_history(router.config, agent=args.agent, window=args.window, now=args.now)
                _emit(report if args.json else format_usage_history(report), as_json=args.json)
                return 0
            if sub == "show":
                _emit(router.usage_show(getattr(args, "agent", None), now=args.now), as_json=True)
                return 0
            if sub == "set":
                res = router.usage_set(
                    args.agent,
                    session_used_pct=args.session_used_pct,
                    session_reset_at=args.session_reset_at,
                    weekly_used_pct=args.weekly_used_pct,
                    weekly_reset_at=args.weekly_reset_at,
                    rate_limited=args.rate_limited,
                    cooldown_until=args.cooldown_until,
                    tier=args.tier,
                    tier_used_pct=args.tier_used_pct,
                    tier_reset_at=args.tier_reset_at,
                    now=args.now,
                )
                _emit(res, as_json=True)
                return 0
            if sub == "ingest":
                if args.file and args.text:
                    raise AgRouteError("usage ingest: specify either --file or --text, not both")
                if args.file:
                    raw_text = _read_text(args.file, "usage ingest")
                elif args.text is not None:
                    raw_text = args.text
                else:
                    raw_text = _read_text(None, "usage ingest")
                res = router.usage_ingest(args.agent, raw_text, tier=args.tier, now=args.now)
                _emit(res, as_json=True)
                return 0
            if sub == "probe":
                res = router.usage_probe(args.agent, now=args.now)
                _emit(res, as_json=True)
                return 0
            if sub == "clear":
                res = router.usage_clear(args.agent)
                _emit(res, as_json=True)
                return 0

        if args.command == "candidates":
            include = _parse_include_agents(args.include_agents)
            res = router.candidates(args.host, include_agents=include, profile=args.profile, now=args.now)
            if args.output:
                atomic_write(args.output, json.dumps(res["candidates"], indent=2) + "\n")
            _emit(res if args.json else res["candidates"], as_json=True)
            return 0

        if args.command == "prices":
            if args.prices_command == "pending":
                include = _parse_include_agents(args.include_agents)
                report = router.prices_pending(args.host, include_agents=include, now=args.now)
                _emit(report if args.json else format_pending_report(report), as_json=args.json)
                return 0
            if args.prices_command == "resolve":
                try:
                    payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
                except (OSError, ValueError, UnicodeError) as exc:
                    raise AgRouteError(f"prices resolve: invalid JSON file {args.file}: {exc}") from exc
                report = router.prices_resolve(payload, now=args.now)
                _emit(report if args.json else format_resolve_report(report), as_json=args.json)
                return 0
            if args.prices_command == "show":
                report = router.prices_show(now=args.now)
                _emit(report if args.json else format_show_report(report), as_json=args.json)
                return 0
            raise AgRouteError("prices: expected one of 'pending', 'resolve', or 'show'")

        if args.command == "inventory":
            include = _parse_include_agents(args.include_agents)
            if args.format == "toml" and not args.json:
                rendered = router.format_inventory_toml(
                    args.host, name=args.name, include_agents=include, profile=args.profile, now=args.now
                )
                if args.output:
                    atomic_write(args.output, rendered)
                _emit(rendered, as_json=False)
            else:
                res = router.inventory(
                    args.host, name=args.name, include_agents=include, profile=args.profile, now=args.now
                )
                if args.output:
                    atomic_write(args.output, json.dumps(res, indent=2) + "\n")
                _emit(res, as_json=True)
            return 0

        if args.command == "plan":
            if args.prompt is not None and args.prompt_file is not None:
                raise AgRouteError("plan: specify either --prompt or --prompt-file, not both")
            prompt = args.prompt
            if args.prompt_file is not None:
                prompt = _read_text(args.prompt_file, "plan")
            dec_arg = str(args.decision).strip()
            dec_path = Path(args.decision)
            decision_obj = None
            if not os.path.exists(dec_path) and len(dec_arg) == 64 and all(ch in "0123456789abcdef" for ch in dec_arg):
                from .route_store import load_howhard_decision_document
                from .routes import _resolve_howhard_root

                hh_root = _resolve_howhard_root(router.config.capture_root, router.config.state_root)
                if hh_root is not None:
                    decision_obj = load_howhard_decision_document(hh_root, dec_arg)
            if decision_obj is None:
                try:
                    decision_obj = json.loads(dec_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, UnicodeError) as exc:
                    raise AgRouteError(f"plan: invalid decision JSON file {args.decision}: {exc}") from exc
            include = _parse_include_agents(args.include_agents)
            plan_obj = router.plan(
                args.host,
                decision_obj,
                prompt=prompt,
                role=args.role,
                subagent_type=args.subagent_type,
                workspace=args.workspace,
                include_agents=include,
                profile=args.profile,
                meta=_parse_plan_meta(args.meta),
                pid=args.pid,
                caller_pid=os.getppid(),
                session_id=args.session_id,
                replaces=args.replaces,
                now=args.now,
            )
            if args.output:
                atomic_write(args.output, json.dumps(plan_obj, indent=2) + "\n")
            _emit(plan_obj, as_json=True)
            return 0

        if args.command == "attach":
            attached = router.attach_route(
                args.route_id,
                args.pid,
                owner_pid=args.owner_pid,
                worker_pid=args.worker_pid,
                session_id=args.session_id,
                host=args.host,
                now=args.now,
            )
            if args.json:
                _emit(attached, as_json=True)
            else:
                parts = []
                if "owner_process" in attached:
                    parts.append(f"pid {attached['owner_process']['pid']}")
                if "worker_process" in attached:
                    parts.append(f"worker pid {attached['worker_process']['pid']}")
                if "owner_session" in attached:
                    parts.append(f"session {attached['owner_session']['host']}:{attached['owner_session']['session_id']}")
                _emit(f"attached {' and '.join(parts)} to {attached['route_id']}", as_json=False)
            return 0

        if args.command == "models":
            _emit(router.models(refresh=args.refresh, now=args.now), as_json=True)
            return 0

        if args.command == "list":
            _note_waiting_stores(router, args)
            res = router.list_routes(
                all_repos=not args.current_repo,
                repo=args.repo,
                agent=args.agent,
                model=args.model,
                state=args.state,
                limit=args.limit,
                now=args.now,
            )
            _note_unreadable_stores(router.unreadable_stores)
            if args.json:
                _emit(res, as_json=True)
            else:
                routes = res["routes"]
                unrouted = res.get("unrouted_agents") or []
                lines = []
                if routes:
                    lines.append(
                        f"{'STATE':<12} {'OUTCOME':<13} {'MODE':<6} {'REPO':<12} {'AGENT':<11} {'MODEL':<22} {'EFFORT':<7} {'RUN':<8} {'ID':<18} LABEL"
                    )
                    for r in routes:
                        repo_lbl = shown_path(tui._repository_label(r["repository"]))[:12]
                        ag_lbl = tui._agent_label(r)[:11]
                        out_lbl = tui._outcome_cell_label(r, 13)
                        eff_lbl = tui._effort_label(r["effort"])[:7]
                        lines.append(
                            f"{tui._row_state_label(r):<12} {out_lbl:<13} {r['execution_mode']:<6} {repo_lbl:<12} {ag_lbl:<11} "
                            f"{r['model'][:22]:<22} {eff_lbl:<7} {tui._run_label(r):<8} {r['route_id']:<18} {r['label'][:44]}"
                        )
                else:
                    lines.append("no model routes recorded")
                waiting_unrouted = res.get("waiting_unrouted_agents") or []
                if routes or unrouted or waiting_unrouted:
                    lines.append(
                        f"running: {res.get('running_verified_count', 0)} verified, "
                        f"{res.get('running_reported_count', 0)} model-reported (running? = model-reported)"
                    )
                    lines.append(
                        f"waiting: {res.get('waiting_count', 0)} (stopped but resumable: needs a message or an outcome)"
                    )
                if any(r.get("outcome_source") == "mismatched_receipt" for r in routes):
                    lines.append(
                        "outcome!: recorded with the plan's receipt for a model that did not run "
                        "(agr show ROUTE_ID says how to correct it with raw native feedback)"
                    )
                if any("cancelled_and_graded" in (r.get("contradictions") or ()) for r in routes):
                    show_cmd = (
                        f"agr show ROUTE_ID --state-dir {tui.shell_quote(str(router.config.state_root))}"
                        if router.config.explicit_state
                        else "agr show ROUTE_ID"
                    )
                    lines.append(
                        f"outcome?: cancelled route whose decision has a graded outcome "
                        f"({show_cmd} says how to correct it)"
                    )
                if any(tui._row_state_label(r).endswith("*") for r in routes):
                    lines.append("state*: the route needs review")
                if unrouted or waiting_unrouted:
                    lines.append(
                        f"outside agr: {len(unrouted)} working · {len(waiting_unrouted)} waiting "
                        "(agr list --json names them)"
                    )
                _emit("\n".join(lines), as_json=False)
            return 0

        if args.command == "close":
            closed = router.close_route(
                args.route_id,
                status=args.status,
                obs=args.obs,
                howhard_state_dir=args.howhard_state_dir,
                switched_from=args.switched_from,
                superseded_by=args.superseded_by,
                switched_to=args.switched_to,
                effort=args.effort,
                no_effort=args.no_effort,
                tokens=args.tokens,
                seconds=args.seconds,
                credit_usd=args.credit_usd,
                note=args.note,
                now=args.now,
            )
            if args.json:
                _emit(closed, as_json=True)
            else:
                cont = f" -> spawned {closed['continuation_route_id']}" if closed.get("continuation_route_id") else ""
                linked = f" (linked obs {closed['linked_execution_id']})" if closed.get("linked_execution_id") else ""
                warned = "".join(f"\nwarning: {w}" for w in closed.get("warnings", []))
                _emit(
                    f"closed {closed['route_id']} as {closed['close_status']}{linked}{cont}{warned}",
                    as_json=False,
                )
            return 0

        if args.command == "show":
            _note_waiting_stores(router, args)
            try:
                route = router.show_route(
                    args.identifier,
                    all_repos=not args.current_repo,
                    now=args.now,
                )
            finally:
                _note_unreadable_stores(router.unreadable_stores)
            if args.json:
                _emit(route, as_json=True)
            else:
                _emit(tui._modal_detail(route), as_json=False)
            return 0

        if args.command == "tui":
            # The screen would hide a waiting approval, so stop before it opens.
            router.config.state_root
            _note_waiting_stores(router, args)
            if not args.no_probe:
                for name, spec in router.config.agents.items():
                    if spec["enabled"] and spec["usage_probe_cmd"]:
                        require_approval(router.config, f"agents.{name}.usage_probe_cmd")

            def load_trace_receipt(row):
                from .route_store import load_howhard_decision_document
                from .routes import _resolve_howhard_root, registered_repositories

                decision_id = row.get("decision_id")
                if not isinstance(decision_id, str):
                    return None
                config = Router(
                    args.config, state_directory=args.state_dir,
                    include_user_config=not args.no_user_config,
                ).config
                repos = [{
                    "capture_root": str(config.capture_root), "state_root": str(config.state_root),
                }]
                if not args.current_repo:
                    repos.extend(registered_repositories(config))
                seen_stores = set()
                for repo in repos:
                    hh_root = _resolve_howhard_root(Path(repo["capture_root"]), Path(repo["state_root"]))
                    if hh_root is None or hh_root in seen_stores:
                        continue
                    seen_stores.add(hh_root)
                    document = load_howhard_decision_document(hh_root, decision_id)
                    if document is not None:
                        return document
                return None

            def router_now():
                return Router(
                    args.config,
                    state_directory=args.state_dir,
                    include_user_config=not args.no_user_config,
                )

            unreadable = {}

            def snapshot_now():
                nonlocal unreadable
                latest = router_now()
                result = latest.snapshot(all_repos=not args.current_repo, now=args.now, limit=args.limit)
                unreadable = latest.unreadable_stores
                return result

            from .usage_history import read_usage_history

            code = tui.run(
                snapshot_now,
                token_config=router.config,
                credit_factory=lambda progress: read_usage_history(router.config, now=args.now, progress=progress, graph=True),
                history_factory=lambda: router_now().snapshot(all_repos=not args.current_repo, now=args.now, limit=None),
                detail_loader=lambda row: router_now().show_route(
                    row["route_id"], all_repos=not args.current_repo, now=args.now
                ),
                refresh_interval=args.refresh_interval,
                probe_factory=None if args.no_probe else lambda manual: router_now().tui_probe(manual, now=args.now),
                limit=args.limit,
                initial_repository_filter=args.repo,
                initial_agent_filter=args.agent,
                decision_loader=load_trace_receipt,
            )
            _note_unreadable_stores(unreadable)  # the screen hides what is printed before it closes
            return code

    except (AgRouteError, PermissionError) as exc:
        if getattr(args, "json", False) and hasattr(exc, "details"):
            _emit({**exc.details, "error": str(exc)}, as_json=True)
        print(f"agroute: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
