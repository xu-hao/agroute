"""Built-in Claude /usage and one-turn quota probe behavior (issues #258, #295).

Some Claude Code releases (2.1.341+) answer a zero-turn `/usage` with `rate_limits: null` for every
account, active or stopped, because the headless process has not seen an API response yet, so a real
one-turn call supplies the live five-hour and seven-day windows. Later releases (2.1.353+) return
live `rate_limits` directly from `/usage`, taking ~16–25+ seconds in normal operation. Both built-in
Claude probes share a 60-second bound. These tests drive the public router and CLI boundary with a
fake `claude` binary on PATH.
"""

from datetime import datetime
import json
import os
import subprocess
import sys
from types import MethodType

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router, usage_process
from agroute.adapters import ClaudeAdapter, get_adapter
from agroute.cli import main as cli_main

T0 = "2026-11-09T12:00:00Z"
T1 = "2026-11-09T12:10:00Z"
T_1220 = "2026-11-09T12:20:00Z"
T_1231 = "2026-11-09T12:31:00Z"
T_1233 = "2026-11-09T12:33:00Z"
T_1300 = "2026-11-09T13:00:00Z"
T_1305 = "2026-11-09T13:05:00Z"
RESET_5H = "2026-11-09T16:40:00Z"
RESET_7D = "2026-11-10T21:00:00Z"
SESSION_ID = "00000000-0000-4000-8000-000000000000"
SUBSCRIPTION = {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max", "planTier": "max_20x"}
API_KEY = {"loggedIn": True, "authMethod": "api_key"}
PAST_DUE = (
    "Claude Code can't use your Claude subscription, usually because a payment is past due "
    "\xb7 Pay or renew at https://claude.ai/settings/billing (if you just paid, try again "
    "shortly), or use an Anthropic API key instead"
)
MODELS = ("claude/claude-fable-5-2", "claude/claude-opus-5-5")


def epoch(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def live_usage_stream(weekly_all=14, weekly_fable=22):
    """Anonymized from Claude Code 2.1.353 `claude -p /usage --output-format stream-json --verbose`."""
    return "\n".join(
        json.dumps(line)
        for line in (
            {"type": "system", "subtype": "init", "session_id": SESSION_ID, "apiKeySource": "none",
             "claude_code_version": "2.1.353"},
            {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "local_command": "usage",
             "session_id": SESSION_ID,
             "usage_report": {
                 "session": {"total_cost_usd": 0},
                 "rate_limits": {
                     "limits": [
                         {"kind": "weekly_all", "percent": weekly_all, "resets_at": RESET_7D},
                         {"kind": "weekly_scoped", "percent": weekly_fable, "resets_at": RESET_7D,
                          "scope": {"model": {"display_name": "Fable"}, "surface": None}},
                     ]
                 },
             }},
        )
    )


def null_usage_stream():
    """Anonymized from Claude Code 2.1.347 `claude -p /usage --output-format stream-json --verbose`."""
    tips = "What's contributing to your usage?\nLast 24h \xb7 185 requests \xb7 5 sessions\n  46%  Review a plugin"
    return "\n".join(
        json.dumps(line)
        for line in (
            {"type": "system", "subtype": "init", "session_id": SESSION_ID, "apiKeySource": "none",
             "claude_code_version": "2.1.347"},
            {"type": "assistant", "session_id": SESSION_ID, "timestamp": T0, "local_command_run": {"command": "usage"},
             "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": tips}]},
             "usage_report": {"session": {"total_cost_usd": 0}, "rate_limits": None}},
            {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "local_command": "usage",
             "session_id": SESSION_ID, "result": tips},
        )
    )


def one_turn_stream(five_hour=0.11, seven_day=0.01, timestamp=None):
    """Anonymized from a Claude Code 2.1.347 one-turn `stream-json` call: unified windows, opaque scopes."""
    info = {
        "status": "allowed",
        "resetsAt": epoch(RESET_5H),
        "rateLimitType": "five_hour",
        "overageStatus": "rejected",
        "overageDisabledReason": "org_level_disabled",
        "isUsingOverage": False,
        "unifiedWindows": {
            "five_hour": {"utilization": five_hour, "resetsAt": epoch(RESET_5H), "status": "allowed"},
            "seven_day": {"utilization": seven_day, "resetsAt": epoch(RESET_7D), "status": "allowed"},
        },
        "usageScopes": {"others": {"264d05e766ec": {"utilization": 0, "resets_at": epoch(RESET_7D), "at_limit": False}}},
    }
    return "\n".join(
        json.dumps(line)
        for line in (
            {"type": "system", "subtype": "init", "session_id": SESSION_ID, "apiKeySource": "none",
             "claude_code_version": "2.1.347"},
            {"type": "assistant", "session_id": SESSION_ID,
             "message": {"role": "assistant", "model": "claude-haiku-5-0", "content": [{"type": "text", "text": "ok"}]}},
            {"type": "rate_limit_event", "rate_limit_info": info, "session_id": SESSION_ID,
             **({"timestamp": timestamp} if timestamp else {})},
            {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": "ok",
             "session_id": SESSION_ID},
        )
    )


def answer_without_rate_limit_event():
    return "\n".join(
        json.dumps(line)
        for line in (
            {"type": "system", "subtype": "init", "session_id": SESSION_ID, "apiKeySource": "none"},
            {"type": "assistant", "session_id": SESSION_ID,
             "message": {"role": "assistant", "model": "claude-haiku-5-0", "content": [{"type": "text", "text": "ok"}]}},
            {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": "ok"},
        )
    )


def past_due_stream():
    return "\n".join(
        json.dumps(line)
        for line in (
            {"type": "system", "subtype": "init", "session_id": SESSION_ID, "apiKeySource": "none"},
            {"type": "assistant", "session_id": SESSION_ID,
             "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": PAST_DUE}]}},
            {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "result": PAST_DUE},
        )
    )


class FakeClaude:
    """A `claude` double on PATH that records every invocation."""

    def __init__(self, tmp_path, monkeypatch, *, auth=SUBSCRIPTION, usage=None, canary=None, canary_exit=0,
                 auth_exit=0):
        self.dir = tmp_path / "fake-claude-bin"
        self.dir.mkdir()
        script = self.dir / "claude"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            "here = pathlib.Path(__file__).resolve().parent\n"
            "args = sys.argv[1:]\n"
            "with (here / 'calls.jsonl').open('a') as log:\n"
            "    log.write(json.dumps(args) + '\\n')\n"
            "if args[:2] == ['auth', 'status']:\n"
            "    sys.stdout.write((here / 'auth.json').read_text())\n"
            f"    sys.exit({auth_exit})\n"
            "if '-p' in args and '/usage' in args:\n"
            "    sys.stdout.write((here / 'usage.out').read_text())\n"
            "    sys.exit(0)\n"
            "if '-p' in args:\n"
            "    sys.stdout.write((here / 'canary.out').read_text())\n"
            "    sys.exit(int((here / 'canary.exit').read_text()))\n"
            "sys.exit(2)\n"
        )
        script.chmod(0o755)
        (self.dir / "auth.json").write_text(auth if isinstance(auth, str) else json.dumps(auth))
        (self.dir / "usage.out").write_text(null_usage_stream() if usage is None else usage)
        self.set_canary(one_turn_stream() if canary is None else canary, canary_exit)
        monkeypatch.setenv("PATH", str(self.dir) + os.pathsep + os.environ["PATH"])
        adapter = get_adapter("claude")
        monkeypatch.setattr(adapter, "probe_usage", MethodType(ClaudeAdapter.probe_usage, adapter))

    def set_canary(self, stdout, exit_code=0):
        (self.dir / "canary.out").write_text(stdout)
        (self.dir / "canary.exit").write_text(str(exit_code))

    def calls(self):
        path = self.dir / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def usage_calls(self):
        return [argv for argv in self.calls() if "/usage" in argv]

    def one_turn_calls(self):
        return [argv for argv in self.calls() if "-p" in argv and "/usage" not in argv]


def config(tmp_path, models=("claude-fable-5-2", "claude-opus-5-5")):
    path = tmp_path / "agroute.toml"
    cells = "".join(f'  {{ model = "{model}", effort = "high", usd_per_mtok = 10.0 }},\n' for model in models)
    path.write_text(f'[agents.claude]\nplan = "max-20x"\nnative_candidates = [\n{cells}]\n', encoding="utf-8")
    return path


def candidate_models(result):
    return {candidate["model"] for candidate in result["candidates"]}


def test_null_usage_report_falls_back_to_one_turn_probe_for_a_subscription(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch)
    router = Router(config(tmp_path), project=tmp_path)
    state = router.usage_probe("claude", now=T0)["probed"]["claude"]
    assert state["session_5h"]["used_pct"] == 11.0 and state["session_5h"]["reset_at"] == RESET_5H
    assert state["weekly_7d"]["used_pct"] == 1.0 and state["weekly_7d"]["reset_at"] == RESET_7D
    assert state["probe"]["succeeded_at"] == T0 and "failed_at" not in state["probe"]
    assert len(fake.usage_calls()) == 1 and len(fake.one_turn_calls()) == 1
    one_turn = fake.one_turn_calls()[0]
    # A routing probe must stay a small, persistence-free, tool-free call on the cheapest model.
    assert one_turn[one_turn.index("--model") + 1] == "haiku"
    assert "--no-session-persistence" in one_turn
    assert one_turn[one_turn.index("--tools") + 1] == ""
    assert one_turn[one_turn.index("--output-format") + 1] == "stream-json"
    # No skills, no MCP servers (`--tools ""` covers only built-in tools), and never a second turn.
    assert "--disable-slash-commands" in one_turn
    assert "--strict-mcp-config" in one_turn and "--mcp-config" not in one_turn
    assert one_turn[one_turn.index("--max-turns") + 1] == "1"
    result = router.candidates("claude", include_agents=["claude"], now=T0)
    assert candidate_models(result) == set(MODELS)
    assert len(fake.one_turn_calls()) == 1


def test_cli_probe_reports_windows_from_the_one_turn_probe(tmp_path, monkeypatch, capsys):
    FakeClaude(tmp_path, monkeypatch)
    assert cli_main(["usage", "probe", "--agent", "claude", "--config", str(config(tmp_path)), "--now", T0,
                     "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["probed"]["claude"]["session_5h"]["used_pct"] == 11.0


def test_one_turn_probe_clears_an_older_failed_probe_and_stale_refusal(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, canary=PAST_DUE, canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    router.usage_probe("claude", now=T0)
    assert not router.usage_show("claude", now=T0)["agents"]["claude"]["eligible_as_target"]
    fake.set_canary(one_turn_stream())
    router.usage_probe("claude", now=T1)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert state["eligible_as_target"] and state["availability"].get("status") != "rejected"
    assert "failed_at" not in state["probe"] and state["probe"]["succeeded_at"] == T1


def test_stopped_subscription_still_excludes_claude_without_windows(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, canary=past_due_stream(), canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    state = router.usage_probe("claude", now=T0)["probed"]["claude"]
    assert state["availability"]["status"] == "rejected" and state["availability"]["error"] == PAST_DUE
    assert state["session_5h"]["used_pct"] is None
    assert not router.usage_show("claude", now=T0)["agents"]["claude"]["eligible_as_target"]
    with pytest.raises(AgRouteError, match="past due"):
        router.candidates("claude", include_agents=["claude"], now=T0)
    assert len(fake.one_turn_calls()) == 1


def test_a_model_answer_without_rate_limit_windows_is_not_a_successful_probe(tmp_path, monkeypatch):
    FakeClaude(tmp_path, monkeypatch, canary=answer_without_rate_limit_event())
    router = Router(config(tmp_path), project=tmp_path)
    with pytest.raises(AgRouteError, match="subscription quota windows"):
        router.usage_probe("claude", now=T0)
    state = router.usage_show("claude", now=T0)["agents"]["claude"]
    assert state["probe"].get("succeeded_at") is None and state["probe"]["failed_at"] == T0
    assert state["session_5h"]["used_pct"] is None and not state["eligible_as_target"]


def test_api_key_authentication_never_spends_a_one_turn_probe(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, auth=API_KEY)
    router = Router(config(tmp_path), project=tmp_path)
    with pytest.raises(AgRouteError, match="API key"):
        router.usage_probe("claude", now=T0)
    assert len(fake.usage_calls()) == 1 and not fake.one_turn_calls()
    state = router.usage_show("claude", now=T0)["agents"]["claude"]
    assert state["probe"]["failed_at"] == T0 and not state["eligible_as_target"]


@pytest.mark.parametrize(
    ("auth", "auth_exit"),
    [
        ({"loggedIn": True, "authMethod": "oauth_token"}, 0),
        ({"loggedIn": True, "authMethod": "unknown"}, 0),
        ({"loggedIn": True}, 0),
        ("auth status crashed", 1),
        ("", 1),
    ],
    ids=["oauth-token", "unknown", "missing-method", "unreadable-status", "silent-failure"],
)
def test_only_a_confirmed_subscription_login_spends_a_one_turn_probe(tmp_path, monkeypatch, auth, auth_exit):
    fake = FakeClaude(tmp_path, monkeypatch, auth=auth, auth_exit=auth_exit)
    router = Router(config(tmp_path), project=tmp_path)
    with pytest.raises(AgRouteError):
        router.usage_probe("claude", now=T0)
    with pytest.raises(AgRouteError):
        router.candidates("claude", include_agents=["claude"], now=T0)
    assert fake.usage_calls() and not fake.one_turn_calls()


def test_one_turn_probe_is_bounded_to_sixty_seconds(tmp_path, monkeypatch):
    FakeClaude(tmp_path, monkeypatch)
    real_run, bounds = usage_process.run, []

    def recording_run(argv, *args, **kwargs):
        if argv[0] == "claude" and "-p" in argv:
            bounds.append(("/usage" in argv, kwargs.get("timeout")))
            if "/usage" not in argv:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(usage_process, "run", recording_run)
    router = Router(config(tmp_path), project=tmp_path)
    with pytest.raises(AgRouteError, match="one-turn quota probe failed.*timed out after 60 seconds"):
        router.usage_probe("claude", now=T0)
    assert bounds == [(True, 60), (False, 60)]


def test_builtin_usage_probe_is_bounded_to_sixty_seconds_and_recovers(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, usage=live_usage_stream())
    real_run, bounds, should_timeout = usage_process.run, [], [True]

    def recording_run(argv, *args, **kwargs):
        if argv[0] == "claude" and "-p" in argv:
            bounds.append(("/usage" in argv, kwargs.get("timeout")))
            if should_timeout[0]:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(usage_process, "run", recording_run)
    router = Router(config(tmp_path), project=tmp_path)

    with pytest.raises(AgRouteError) as exc_info:
        router.candidates("claude", include_agents=["claude"], now=T0)
    assert bounds == [(True, 60), (False, 60)]
    assert exc_info.value.details["candidates"] == []
    reason = next(e["reason"] for e in exc_info.value.details["excluded"] if e["agent"] == "claude")
    assert "incident" in reason and "retry" in reason and "timed out after 60 seconds" in reason
    assert "one-turn quota probe failed" in reason
    failed = router.usage_show("claude", now=T0)["agents"]["claude"]
    assert failed["probe"]["failed_at"] == T0 and "timed out after 60 seconds" in failed["probe"]["error"]
    assert failed["updated_at"] is None and not failed["eligible_as_target"]

    should_timeout[0] = False
    result = router.candidates("claude", include_agents=["claude"], now=T1)
    assert bounds == [(True, 60), (False, 60), (True, 60)]
    assert not fake.one_turn_calls()
    assert candidate_models(result) == set(MODELS)
    recovered = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert recovered["weekly_7d"]["used_pct"] == 14.0
    assert recovered["tiers"]["fable-weekly"]["used_pct"] == 22.0
    assert recovered["probe"]["succeeded_at"] == T1 and "failed_at" not in recovered["probe"]
    assert recovered["eligible_as_target"]


def test_cli_builtin_usage_probe_timeout_and_recovery(tmp_path, monkeypatch, capsys):
    fake = FakeClaude(tmp_path, monkeypatch, usage=live_usage_stream())
    cfg = config(tmp_path)
    real_run, bounds, should_timeout = usage_process.run, [], [True]

    def recording_run(argv, *args, **kwargs):
        if argv[0] == "claude" and "-p" in argv:
            bounds.append(("/usage" in argv, kwargs.get("timeout")))
            if should_timeout[0]:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(usage_process, "run", recording_run)
    rc = cli_main(["usage", "probe", "--agent", "claude", "--config", str(cfg), "--now", T0, "--json"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "timed out after 60 seconds" in captured.err
    assert "one-turn quota probe failed" in captured.err
    assert bounds == [(True, 60), (False, 60)]
    failed = Router(cfg, project=tmp_path).usage_show("claude", now=T0)["agents"]["claude"]
    assert failed["probe"]["failed_at"] == T0 and not failed["eligible_as_target"]

    should_timeout[0] = False
    rc = cli_main(["usage", "probe", "--agent", "claude", "--config", str(cfg), "--now", T1, "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["probed"]["claude"]["weekly_7d"]["used_pct"] == 14.0
    assert out["probed"]["claude"]["tiers"]["fable-weekly"]["used_pct"] == 22.0
    assert "failed_at" not in out["probed"]["claude"]["probe"]
    assert bounds == [(True, 60), (False, 60), (True, 60)]


def test_custom_claude_usage_probe_cmd_keeps_fifteen_second_bound(tmp_path, monkeypatch):
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        '[agents.claude]\n'
        'usage_probe_cmd = ["fixture-claude-probe"]\n'
        'native_candidates = [{ model = "claude-opus-5-5", effort = "high", usd_per_mtok = 10.0 }]\n',
        encoding="utf-8",
    )
    router = trusted_router(cfg, project=tmp_path)
    real_run, calls = usage_process.run, []

    def recording_run(argv, *args, **kwargs):
        if argv == ["fixture-claude-probe"]:
            calls.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(usage_process, "run", recording_run)
    with pytest.raises(AgRouteError) as exc_info:
        router.candidates("claude", include_agents=["claude"], now=T0)
    assert calls == [15, 15]
    reason = next(e["reason"] for e in exc_info.value.details["excluded"] if e["agent"] == "claude")
    assert "timed out after 15 seconds" in reason


def test_failed_one_turn_probe_is_a_bounded_incident_then_recovers(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, canary="connection reset", canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    with pytest.raises(AgRouteError) as exc_info:
        router.candidates("claude", include_agents=["claude"], now=T0)
    reason = next(e["reason"] for e in exc_info.value.details["excluded"] if e["agent"] == "claude")
    assert "incident" in reason and "retry" in reason
    assert len(fake.one_turn_calls()) == 2  # the two-attempt refresh budget, never an unbounded loop
    state = router.usage_show("claude", now=T0)["agents"]["claude"]
    assert state["probe"]["failed_at"] == T0 and state["updated_at"] is None
    fake.set_canary(one_turn_stream())
    assert candidate_models(router.candidates("claude", include_agents=["claude"], now=T0)) == set(MODELS)


def seed_fresh_shared_windows_and_stale_fable(router):
    router.usage_set("claude", tier="fable-weekly", tier_used_pct=40.0, tier_reset_at=RESET_7D, now=T0)
    router.usage_set("claude", session_used_pct=20.0, session_reset_at=RESET_5H,
                     weekly_used_pct=20.0, weekly_reset_at=RESET_7D, now=T_1220)


def excluded_reason(result, model):
    return next(e["reason"] for e in result["excluded"] if e["model"] == model)


def test_stale_scoped_window_triggers_one_refresh_not_one_per_call(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch)
    router = Router(config(tmp_path), project=tmp_path)
    seed_fresh_shared_windows_and_stale_fable(router)
    first = router.candidates("claude", include_agents=["claude"], now=T_1231)
    assert len(fake.one_turn_calls()) == 1
    assert candidate_models(first) == {"claude/claude-opus-5-5"}
    assert "fable-weekly" in excluded_reason(first, "claude-fable-5-2")
    # The probe cannot report Fable windows, so its omission is remembered for one freshness interval.
    again = router.candidates("claude", include_agents=["claude"], now=T_1233)
    assert len(fake.one_turn_calls()) == 1 and len(fake.usage_calls()) == 1
    assert candidate_models(again) == {"claude/claude-opus-5-5"}
    # The memory is bounded: a later stale scope earns another attempt.
    router.usage_set("claude", session_used_pct=21.0, session_reset_at=RESET_5H,
                     weekly_used_pct=21.0, weekly_reset_at=RESET_7D, now=T_1300)
    router.candidates("claude", include_agents=["claude"], now=T_1305)
    assert len(fake.one_turn_calls()) == 2


def test_failed_refresh_of_only_a_scoped_window_does_not_invalidate_fresh_shared_windows(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, canary="connection reset", canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    with pytest.raises(AgRouteError):
        router.usage_probe("claude", now=T0)
    # Fresh evidence ingested after the failure supersedes it for the shared pool.
    router.usage_ingest("claude", one_turn_stream(0.2, 0.2), now=T_1220)
    router.usage_set("claude", tier="fable-weekly", tier_used_pct=40.0, tier_reset_at=RESET_7D, now=T0)
    calls_before = len(fake.one_turn_calls())
    result = router.candidates("claude", include_agents=["claude"], now=T_1231)
    assert candidate_models(result) == {"claude/claude-opus-5-5"}
    assert "fable-weekly" in excluded_reason(result, "claude-fable-5-2")
    assert len(fake.one_turn_calls()) == calls_before + 1
    assert any("agr usage probe --agent claude" in warning for warning in result["warnings"])
    state = router.usage_show("claude", now=T_1231)["agents"]["claude"]
    assert "failed_at" not in state["probe"] and state["eligible_as_target"]
    router.candidates("claude", include_agents=["claude"], now=T_1233)
    assert len(fake.one_turn_calls()) == calls_before + 1


def test_failed_refresh_of_a_shared_window_is_still_an_incident(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, canary="connection reset", canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    router.usage_set("claude", session_used_pct=20.0, session_reset_at=RESET_5H,
                     weekly_used_pct=20.0, weekly_reset_at=RESET_7D, now=T0)
    router.usage_set("claude", tier="fable-weekly", tier_used_pct=40.0, tier_reset_at=RESET_7D, now=T0)
    with pytest.raises(AgRouteError) as exc_info:
        router.candidates("claude", include_agents=["claude"], now=T_1231)
    assert "incident" in next(e["reason"] for e in exc_info.value.details["excluded"] if e["agent"] == "claude")
    assert len(fake.one_turn_calls()) == 2


def test_expired_scoped_window_whose_refresh_fails_is_not_retried_every_call(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, canary="connection reset", canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    router.usage_set("claude", tier="fable-weekly", tier_used_pct=40.0, tier_reset_at=T1, now=T0)
    router.usage_set("claude", session_used_pct=20.0, session_reset_at=RESET_5H,
                     weekly_used_pct=20.0, weekly_reset_at=RESET_7D, now=T_1220)
    result = router.candidates("claude", include_agents=["claude"], now=T_1231)
    assert candidate_models(result) == {"claude/claude-opus-5-5"}
    assert "expired" in excluded_reason(result, "claude-fable-5-2")
    assert len(fake.one_turn_calls()) == 1
    router.candidates("claude", include_agents=["claude"], now=T_1233)
    assert len(fake.one_turn_calls()) == 1


def test_terminal_dashboard_refresh_does_not_repeat_an_unreported_scoped_window(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch)
    router = Router(config(tmp_path), project=tmp_path)
    seed_fresh_shared_windows_and_stale_fable(router)
    router.tui_probe(now=T_1231)
    assert len(fake.one_turn_calls()) == 1
    router.tui_probe(now=T_1233)
    assert len(fake.one_turn_calls()) == 1
    router.tui_probe(manual=True, now=T_1233)
    assert len(fake.one_turn_calls()) == 2


def test_terminal_dashboard_failure_owed_only_to_a_scoped_window_is_contained(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch, canary="connection reset", canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    seed_fresh_shared_windows_and_stale_fable(router)
    router.tui_probe(now=T_1231)
    assert len(fake.one_turn_calls()) == 1
    state = router.usage_show("claude", now=T_1231)["agents"]["claude"]
    assert "failed_at" not in state["probe"] and state["eligible_as_target"]
    router.tui_probe(manual=True, now=T_1233)
    assert router.usage_show("claude", now=T_1233)["agents"]["claude"]["probe"]["failed_at"] == T_1233


ONE_TURN_OUTCOMES = pytest.mark.parametrize("canary", [None, "connection reset"], ids=["succeeding", "failing"])


def fake_with_outcome(tmp_path, monkeypatch, canary):
    return FakeClaude(tmp_path, monkeypatch, canary=canary, canary_exit=0 if canary is None else 1)


def refresh_through(router, boundary, now):
    if boundary == "dashboard":
        router.tui_probe(now=now)
        return None
    return router.candidates("claude", include_agents=["claude"], now=now)


@pytest.mark.parametrize("boundary", ["routing", "dashboard"])
@ONE_TURN_OUTCOMES
def test_low_headroom_scoped_window_triggers_one_refresh_per_freshness_interval(
    tmp_path, monkeypatch, canary, boundary
):
    fake = fake_with_outcome(tmp_path, monkeypatch, canary)
    router = Router(config(tmp_path), project=tmp_path)
    # 90% against the 95% cutoff: this window goes stale after 60 seconds, not after 30 minutes.
    router.usage_set("claude", tier="fable-weekly", tier_used_pct=90.0, tier_reset_at=RESET_7D, now=T0)
    router.usage_set("claude", session_used_pct=20.0, session_reset_at=RESET_5H,
                     weekly_used_pct=20.0, weekly_reset_at=RESET_7D, now=T0)
    counts = []
    for minute in range(2, 8):
        result = refresh_through(router, boundary, f"2026-11-09T12:0{minute}:00Z")
        counts.append(len(fake.one_turn_calls()))
        if result is not None:
            assert candidate_models(result) == {"claude/claude-opus-5-5"}
            assert "fable-weekly" in excluded_reason(result, "claude-fable-5-2")
    assert counts == [1] * 6
    assert "failed_at" not in router.usage_show("claude", now=T1)["agents"]["claude"]["probe"]
    # The omission counts for one base freshness interval, then earns another attempt.
    router.usage_set("claude", session_used_pct=21.0, session_reset_at=RESET_5H,
                     weekly_used_pct=21.0, weekly_reset_at=RESET_7D, now=T_1231)
    refresh_through(router, boundary, T_1233)
    assert len(fake.one_turn_calls()) == 2


def test_refresh_attempted_before_a_low_headroom_window_went_stale_does_not_count(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch)
    router = Router(config(tmp_path), project=tmp_path)
    router.usage_set("claude", tier="fable-weekly", tier_used_pct=90.0, tier_reset_at=RESET_7D, now=T0)
    router.usage_probe("claude", now="2026-11-09T12:00:30Z")
    assert len(fake.one_turn_calls()) == 1
    router.candidates("claude", include_agents=["claude"], now="2026-11-09T12:02:00Z")
    assert len(fake.one_turn_calls()) == 2


def test_refresh_attempted_during_an_authoritative_scoped_refusal_does_not_delay_its_recovery(tmp_path, monkeypatch):
    fake = FakeClaude(tmp_path, monkeypatch)
    router = Router(config(tmp_path), project=tmp_path)
    router.usage_set("claude", tier="fable-weekly", rate_limited=True, cooldown_until="2026-11-09T12:40:00Z", now=T0)
    router.usage_probe("claude", now="2026-11-09T12:35:00Z")
    before = router.candidates("claude", include_agents=["claude"], now="2026-11-09T12:36:00Z")
    assert candidate_models(before) == {"claude/claude-opus-5-5"} and len(fake.one_turn_calls()) == 1
    # The refusal was current evidence at 12:35, so its expiry at 12:40 is a new refresh obligation.
    after = router.candidates("claude", include_agents=["claude"], now="2026-11-09T12:41:00Z")
    assert len(fake.one_turn_calls()) == 2 and candidate_models(after) == set(MODELS)


@ONE_TURN_OUTCOMES
def test_refresh_is_contained_when_every_candidate_depends_on_the_stale_scoped_window(tmp_path, monkeypatch, canary):
    fake = fake_with_outcome(tmp_path, monkeypatch, canary)
    router = Router(config(tmp_path, models=("claude-fable-5-2",)), project=tmp_path)
    seed_fresh_shared_windows_and_stale_fable(router)
    for now in (T_1231, "2026-11-09T12:32:00Z", T_1233):
        with pytest.raises(AgRouteError) as exc_info:
            router.candidates("claude", include_agents=["claude"], now=now)
        # The only candidate stays excluded for its own window, not through an agent-wide incident.
        reason = excluded_reason(exc_info.value.details, "claude-fable-5-2")
        assert "fable-weekly" in reason and "stale" in reason and "incident" not in reason
        assert len(fake.one_turn_calls()) == 1
        probe = router.usage_show("claude", now=now)["agents"]["claude"]["probe"]
        assert "failed_at" not in probe and probe["attempted_at"] == T_1231
        assert any("stale scoped windows" in warning for warning in probe["warnings"]) == (canary is not None)
    router.tui_probe(now=T_1233)
    assert len(fake.one_turn_calls()) == 1
    router.usage_set("claude", session_used_pct=21.0, session_reset_at=RESET_5H,
                     weekly_used_pct=21.0, weekly_reset_at=RESET_7D, now=T_1300)
    with pytest.raises(AgRouteError):
        router.candidates("claude", include_agents=["claude"], now=T_1305)
    assert len(fake.one_turn_calls()) == 2


def test_refreshed_shared_windows_satisfy_the_refresh_when_every_candidate_needs_an_unreported_scope(
    tmp_path, monkeypatch
):
    fake = FakeClaude(tmp_path, monkeypatch)
    router = Router(config(tmp_path, models=("claude-fable-5-2",)), project=tmp_path)
    # Both kinds of evidence are stale, so the first refresh is owed to the mandatory shared windows.
    router.usage_set("claude", tier="fable-weekly", tier_used_pct=40.0, tier_reset_at=RESET_7D, now=T0)
    router.usage_set("claude", session_used_pct=20.0, session_reset_at=RESET_5H,
                     weekly_used_pct=20.0, weekly_reset_at=RESET_7D, now=T0)
    for now in (T_1231, "2026-11-09T12:32:00Z", T_1233):
        with pytest.raises(AgRouteError) as exc_info:
            router.candidates("claude", include_agents=["claude"], now=now)
        assert "fable-weekly" in excluded_reason(exc_info.value.details, "claude-fable-5-2")
        assert len(fake.one_turn_calls()) == 1
        probe = router.usage_show("claude", now=now)["agents"]["claude"]["probe"]
        assert "failed_at" not in probe and probe["succeeded_at"] == T_1231


@ONE_TURN_OUTCOMES
def test_stale_scope_availability_is_optional_evidence(tmp_path, monkeypatch, canary):
    fake = fake_with_outcome(tmp_path, monkeypatch, canary)
    router = Router(config(tmp_path), project=tmp_path)
    allowed = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "scope": "fable"}}
    router.usage_ingest("claude", json.dumps(allowed), now=T0)
    router.usage_set("claude", session_used_pct=20.0, session_reset_at=RESET_5H,
                     weekly_used_pct=20.0, weekly_reset_at=RESET_7D, now=T_1220)
    assert "fable" in router.usage_show("claude", now=T_1220)["agents"]["claude"]["scope_availability"]
    for now in (T_1231, T_1233):
        result = router.candidates("claude", include_agents=["claude"], now=now)
        assert candidate_models(result) == {"claude/claude-opus-5-5"}
        assert "scope_availability.fable" in excluded_reason(result, "claude-fable-5-2")
        assert len(fake.one_turn_calls()) == 1
        assert any("stale scoped windows" in warning for warning in result["warnings"]) == (canary is not None)
        assert "failed_at" not in router.usage_show("claude", now=now)["agents"]["claude"]["probe"]


@pytest.mark.parametrize("source", ["ingest", "transcript"])
def test_newer_evidence_clears_a_contained_refresh_warning(tmp_path, monkeypatch, source):
    fake = FakeClaude(tmp_path, monkeypatch, canary="connection reset", canary_exit=1)
    router = Router(config(tmp_path), project=tmp_path)
    seed_fresh_shared_windows_and_stale_fable(router)

    def scoped_warnings(now):
        result = router.candidates("claude", include_agents=["claude"], now=now)
        return [warning for warning in result["warnings"] if "stale scoped windows" in warning]

    assert len(scoped_warnings(T_1231)) == 1
    router.usage_ingest("claude", one_turn_stream(timestamp="2026-11-09T12:25:00Z"), now=T_1231)
    assert len(scoped_warnings(T_1231)) == 1  # evidence older than the failed attempt says nothing about it
    newer = one_turn_stream(timestamp="2026-11-09T12:32:00Z")
    if source == "ingest":
        router.usage_ingest("claude", newer, now=T_1233)
    else:
        transcript = tmp_path / "claude-home" / "projects" / "sample" / "session.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(newer + "\n")
    assert scoped_warnings(T_1233) == []
    # Clearing the warning does not forget the attempt, so the stale scope still earns no second call.
    assert len(fake.one_turn_calls()) == 1
