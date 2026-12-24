"""Claude quota evidence and probe freshness at public boundaries (issue #21)."""

from datetime import datetime
import json
import os
from pathlib import Path
import sys

import pytest

from conftest import trusted_router

from agroute import AgRouteAuthError, AgRouteError, Router
from agroute.cli import main

RESET = "2026-11-10T21:00:00Z"
T0 = "2026-11-09T12:00:00Z"
T1 = "2026-11-09T12:10:00Z"
T2 = "2026-11-09T12:20:00Z"


def setup(tmp_path, report=None):
    script = tmp_path / "probe.py"
    script.write_text("print(" + repr(json.dumps(report or {})) + ")\n")
    config = tmp_path / "agroute.toml"
    config.write_text(
        "[agents.claude]\nusage_probe_cmd="
        + json.dumps([sys.executable, str(script)])
        + """\nnative_candidates=[
{model="claude-fable-5-2",effort="high",tier="fable"},
{model="claude-opus-5-5",effort="high",tier="opus"}]
"""
    )
    return trusted_router(config, project=tmp_path), script


def usage(limits):
    return {"type": "assistant", "usage_report": {"rate_limits": {"limits": limits}}}


def limit(kind="weekly_all", percent=0, scope=None, **extra):
    return {
        "kind": kind,
        "percent": percent,
        "resets_at": RESET,
        "scope": scope,
        **extra,
    }


def event(status="rejected", scope=None, kind="seven_day", timestamp=T1):
    return {
        "type": "rate_limit_event",
        "timestamp": timestamp,
        "rate_limit_info": {
            "status": status,
            "resetsAt": RESET,
            "rateLimitType": kind,
            "scope": scope,
            "overageStatus": "rejected" if status == "rejected" else "allowed",
            "overageDisabledReason": "org_level_disabled",
            "isUsingOverage": False,
        },
    }


def transcript(value):
    projects = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "owned-fixture"
    projects.mkdir(parents=True, exist_ok=True)
    path = projects / "run.jsonl"
    path.write_text(json.dumps(value) + "\n")
    return path


def test_structured_scope_and_one_bad_entry_do_not_abort_cli_probe(tmp_path, capsys):
    report = usage(
        [
            limit(
                "weekly_fable",
                96,
                {"model": {"display_name": "Fable"}, "surface": None},
            ),
            {"kind": "weekly", "scope": {"unexpected": []}, "percent": 42},
            limit("weekly_all", 14),
        ]
    )
    router, script = setup(tmp_path, report)
    assert (
        main(
            [
                "usage",
                "probe",
                "--agent",
                "claude",
                "--config",
                str(tmp_path / "agroute.toml"),
                "--now",
                T0,
                "--json",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["probed"]["claude"]["tiers"]["fable-weekly"]["used_pct"] == 96
    assert result["probed"]["claude"]["weekly_7d"]["used_pct"] == 14
    assert result["warnings"] and "scope" in " ".join(result["warnings"])
    candidates = router.candidates("claude", now=T0)
    assert "claude/claude-fable-5-2" not in {
        c["model"] for c in candidates["candidates"]
    }
    assert any(c["model"] == "claude/claude-opus-5-5" for c in candidates["candidates"])


def test_surface_scope_is_sanitized_but_matches_only_its_model(tmp_path):
    router, _ = setup(
        tmp_path,
        usage(
            [
                limit(
                    "weekly_fable",
                    99,
                    {"model": {"display_name": "Fable"}, "surface": "Claude Code"},
                )
            ]
        ),
    )
    result = router.usage_probe("claude", now=T0)
    assert "fable-claude-code-weekly" in result["probed"]["claude"]["tiers"]
    result = router.candidates("claude", now=T0)
    assert not any(
        c["model"] == "claude/claude-fable-5-2" for c in result["candidates"]
    )
    assert any(c["model"] == "claude/claude-opus-5-5" for c in result["candidates"])


def test_new_rejected_transcript_overrides_an_old_zero_snapshot_and_expires(tmp_path):
    router, script = setup(tmp_path, usage([limit()]))
    router.usage_probe("claude", now=T0)
    transcript(event())
    snapshot = router.usage_show("claude", now=T2)["agents"]["claude"]
    assert snapshot["rate_limited"] and snapshot["cooldown_until"] == RESET
    assert snapshot["weekly_7d"]["used_pct"] is None
    result = router.candidates("claude", now=T2)
    excluded = [c for c in result["excluded"] if c["agent"] == "claude"]
    assert excluded and "weekly limit rejected until " + RESET in excluded[0]["reason"]
    assert not any(c["model"].startswith("claude/") for c in result["candidates"])
    # Expiry requires a current report before routes are admitted again.
    script.write_text("print(" + repr(json.dumps(usage([limit(resets_at="2026-11-17T21:00:00Z")]))) + ")\n")
    restored = router.candidates("claude", now="2026-11-10T21:00:01Z")
    assert sum(c["model"].startswith("claude/") for c in restored["candidates"]) == 2


def test_scoped_rejection_blocks_only_fable(tmp_path):
    router, _ = setup(tmp_path)
    transcript(event(scope={"model": {"display_name": "fable"}, "surface": None}))
    result = router.candidates("claude", now=T2)
    assert not any(
        c["model"] == "claude/claude-fable-5-2" for c in result["candidates"]
    )
    assert any(c["model"] == "claude/claude-opus-5-5" for c in result["candidates"])
    assert any(
        "fable" in c["reason"] and "rejected" in c["reason"] for c in result["excluded"]
    )


def test_plan_upgrade_current_report_restores_access_before_old_reset(tmp_path):
    router, script = setup(tmp_path, usage([limit(percent=100)]))
    router.usage_probe("claude", now=T0)
    path = transcript(event())
    assert router.usage_show("claude", now=T1)["agents"]["claude"]["rate_limited"]
    script.write_text("print(" + repr(json.dumps(usage([limit(percent=0)]))) + ")\n")
    router.usage_probe("claude", now=T2)
    # A later write to the same transcript does not make its old rejection newer.
    path.write_text(
        path.read_text()
        + json.dumps({"type": "assistant", "message": "unrelated fixture"})
        + "\n"
    )
    restored = router.usage_show("claude", now="2026-11-09T12:21:00Z")["agents"][
        "claude"
    ]
    assert not restored["rate_limited"] and restored["cooldown_until"] is None
    assert restored["weekly_7d"]["used_pct"] == 0
    assert restored["eligible_as_target"]
    assert (
        sum(
            c["model"].startswith("claude/")
            for c in router.candidates("claude", now=T2)["candidates"]
        )
        == 2
    )


def test_accepted_restoration_without_measurements_clears_obsolete_counter(tmp_path):
    router, _ = setup(tmp_path)
    router.usage_ingest("claude", json.dumps(usage([limit(percent=100)])), now=T0)
    router.usage_ingest("claude", json.dumps(event()), now=T1)
    router.usage_ingest("claude", json.dumps(event("allowed", timestamp=T2)), now=T2)
    state = router.usage_show("claude", now=T2)["agents"]["claude"]
    assert not state["rate_limited"] and state["weekly_7d"]["used_pct"] is None
    assert state["eligible_as_target"]


def test_partial_accepted_report_does_not_clear_another_window_or_model(tmp_path):
    router, script = setup(tmp_path)
    router.usage_ingest(
        "claude", json.dumps(event(scope={"model": {"display_name": "fable"}})), now=T1
    )
    script.write_text(
        "print("
        + repr(
            json.dumps(usage([limit("session", 1), limit("weekly_opus", 2, "opus")]))
        )
        + ")\n"
    )
    router.usage_probe("claude", now=T2)
    result = router.candidates("claude", now=T2)
    assert not any(
        c["model"] == "claude/claude-fable-5-2" for c in result["candidates"]
    )
    assert any(c["model"] == "claude/claude-opus-5-5" for c in result["candidates"])


def test_failed_probe_preserves_data_time_and_surfaces_unknown_stale_state(tmp_path):
    router, script = setup(tmp_path, usage([limit()]))
    router.usage_probe("claude", now=T0)
    script.write_text("print('unrecognized output')\nraise SystemExit(1)\n")
    failed = "2026-11-09T12:45:00Z"
    with pytest.raises(AgRouteError):
        router.usage_probe("claude", now=failed)
    result = router.usage_show("claude", now=failed)
    state = result["agents"]["claude"]
    assert state["updated_at"] == T0
    assert (
        state["probe"]["succeeded_at"] == T0 and state["probe"]["failed_at"] == failed
    )
    assert state["weekly_7d"]["used_pct"] is None
    assert any("stale" in w and "failed" in w for w in result["warnings"])
    assert any(
        "failed" in w for w in router.candidates("claude", now=failed)["warnings"]
    )


def test_staleness_bound_is_configurable(tmp_path):
    router, _ = setup(tmp_path, usage([limit()]))
    config = tmp_path / "agroute.toml"
    config.write_text(config.read_text() + "usage_stale_after_seconds=60\n")
    router = Router(config, project=tmp_path)
    router.usage_probe("claude", now=T0)
    assert not router.usage_show("claude", now="2026-11-09T12:00:30Z")["warnings"]
    assert any(
        "stale" in w
        for w in router.usage_show("claude", now="2026-11-09T12:02:00Z")["warnings"]
    )


def test_all_claude_rejected_cli_keeps_json_exclusions(tmp_path, capsys):
    router, _ = setup(tmp_path)
    transcript(event())
    assert (
        main(
            [
                "candidates",
                "--host",
                "claude",
                "--include-agents",
                "claude",
                "--config",
                str(tmp_path / "agroute.toml"),
                "--now",
                T2,
                "--json",
            ]
        )
        == 1
    )
    result = json.loads(capsys.readouterr().out)
    assert result["candidates"] == []
    assert "weekly limit rejected until " + RESET in result["excluded"][0]["reason"]


def test_untimestamped_old_rejection_does_not_replay_but_new_occurrence_does(tmp_path):
    router, _ = setup(tmp_path, usage([limit()]))
    rejected = event()
    rejected.pop("timestamp")
    path = transcript(rejected)
    # Match the fixture's untimestamped event to its intended historical order.
    event_time = datetime.fromisoformat(T1.replace("Z", "+00:00")).timestamp()
    os.utime(path, (event_time, event_time))
    router.usage_probe("claude", now=T2)
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]
    later = "2026-11-09T12:21:00Z"
    later_time = datetime.fromisoformat(later.replace("Z", "+00:00")).timestamp()
    path.write_text(path.read_text() + json.dumps({"type": "assistant"}) + "\n")
    os.utime(path, (later_time, later_time))
    assert router.usage_show("claude", now=later)["agents"]["claude"]["eligible_as_target"]
    path.write_text(path.read_text() + json.dumps(rejected) + "\n")
    os.utime(path, (later_time, later_time))
    assert not router.usage_show("claude", now=later)["agents"]["claude"][
        "eligible_as_target"
    ]


def test_successful_exit_without_quota_evidence_does_not_clear_rejection(tmp_path):
    router, script = setup(tmp_path)
    router.usage_ingest("claude", json.dumps(event()), now=T1)
    script.write_text('print(\'{"type":"result","is_error":false,"result":"OK"}\')\n')
    with pytest.raises(AgRouteError, match="no recognizable"):
        router.usage_probe("claude", now=T2)
    assert not router.usage_show("claude", now=T2)["agents"]["claude"][
        "eligible_as_target"
    ]


def test_recovery_preserves_current_measured_counter_and_policy(tmp_path):
    router, script = setup(tmp_path)
    router.usage_ingest("claude", json.dumps(event()), now=T1)
    script.write_text("print(" + repr(json.dumps(usage([limit(percent=99)]))) + ")\n")
    router.usage_probe("claude", now=T2)
    state = router.usage_show("claude", now=T2)["agents"]["claude"]
    assert not state["rate_limited"] and state["weekly_7d"]["used_pct"] == 99
    assert (
        not state["eligible_as_target"]
        and "effective limit" in state["target_exclusion_reason"]
    )


def test_failed_probe_does_not_erase_fresh_measured_usage(tmp_path):
    router, script = setup(tmp_path, usage([limit(percent=99)]))
    router.usage_probe("claude", now=T0)
    script.write_text("print('unrecognized')\n")
    with pytest.raises(AgRouteError):
        router.usage_probe("claude", now=T1)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert state["weekly_7d"]["used_pct"] == 99 and not state["eligible_as_target"]


def test_accepted_session_does_not_clear_rejected_weekly_same_model(tmp_path):
    router, _ = setup(tmp_path)
    scope = {"model": {"display_name": "fable"}}
    router.usage_ingest("claude", json.dumps(event(scope=scope)), now=T1)
    router.usage_ingest(
        "claude", json.dumps(event("allowed", scope, "five_hour", T2)), now=T2
    )
    result = router.candidates("claude", now=T2)
    assert not any(
        c["model"] == "claude/claude-fable-5-2" for c in result["candidates"]
    )
    assert any(c["model"] == "claude/claude-opus-5-5" for c in result["candidates"])


def test_older_ingested_evidence_does_not_refresh_data_time(tmp_path):
    router, _ = setup(tmp_path, usage([limit()]))
    router.usage_probe("claude", now=T2)
    router.usage_ingest(
        "claude", json.dumps(event(timestamp=T1)), now="2026-11-09T12:25:00Z"
    )
    state = router.usage_show("claude", now="2026-11-09T12:25:00Z")["agents"]["claude"]
    assert state["updated_at"] == T2 and not state["rate_limited"]


def test_scoped_credit_rejection_without_window_excludes_only_that_model(tmp_path):
    router, _ = setup(tmp_path)
    rejected = event(scope={"model": {"display_name": "fable"}}, kind=None)
    rejected["rate_limit_info"]["errorCode"] = "credits_required"
    router.usage_ingest("claude", json.dumps(rejected), now=T1)
    result = router.candidates("claude", now=T2)
    assert not any(
        c["model"] == "claude/claude-fable-5-2" for c in result["candidates"]
    )
    assert any(c["model"] == "claude/claude-opus-5-5" for c in result["candidates"])


def test_camel_case_rejected_event_is_discovered(tmp_path):
    router, _ = setup(tmp_path)
    rejected = event()
    rejected["rateLimitInfo"] = rejected.pop("rate_limit_info")
    transcript(rejected)
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["rate_limited"]


def test_allowed_event_without_rejection_preserves_fresh_measured_counter(tmp_path):
    router, _ = setup(tmp_path)
    router.usage_ingest("claude", json.dumps(usage([limit(percent=99)])), now=T1)
    router.usage_ingest("claude", json.dumps(event("allowed", timestamp=T2)), now=T2)
    state = router.usage_show("claude", now=T2)["agents"]["claude"]
    assert state["weekly_7d"]["used_pct"] == 99 and not state["eligible_as_target"]


def test_terminal_weekly_429_can_be_superseded_by_current_weekly_report(tmp_path):
    router, _ = setup(tmp_path, usage([limit()]))
    router.usage_ingest(
        "claude",
        json.dumps(
            {
                "type": "result",
                "is_error": True,
                "result": "You've hit your weekly limit · resets 9pm (UTC)",
            }
        ),
        now=T1,
    )
    assert router.usage_show("claude", now=T1)["agents"]["claude"]["rate_limited"]
    router.usage_probe("claude", now=T2)
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]


@pytest.mark.parametrize("current_reset", [RESET, "2026-11-16T15:00:00Z"])
def test_legacy_probe_cooldown_and_counter_restore_after_plan_upgrade(
    tmp_path, current_reset
):
    router, _ = setup(tmp_path, usage([limit(resets_at=current_reset)]))
    router.usage_set(
        "claude",
        weekly_used_pct=100,
        weekly_reset_at=RESET,
        rate_limited=True,
        cooldown_until=RESET,
        now=T1,
    )
    path = Path(router.paths()["state_root"]) / "usage.json"
    stored = json.loads(path.read_text())
    legacy = stored["agents"]["claude"]
    legacy["source"] = "probe"
    legacy.pop("probe")
    legacy.pop("availability")
    path.write_text(json.dumps(stored))
    assert router.usage_show("claude", now=T1)["agents"]["claude"]["rate_limited"]
    router.usage_probe("claude", now=T2)
    state = router.usage_show("claude", now=T2)["agents"]["claude"]
    assert not state["rate_limited"] and state["cooldown_until"] is None
    assert state["weekly_7d"]["used_pct"] == 0 and state["eligible_as_target"]
    assert state["weekly_7d"]["reset_at"] == current_reset


def test_legacy_unknown_cooldown_is_not_cleared_by_partial_report(tmp_path):
    router, _ = setup(tmp_path, usage([limit("session", 1)]))
    router.usage_set("claude", rate_limited=True, cooldown_until=RESET, now=T1)
    path = Path(router.paths()["state_root"]) / "usage.json"
    stored = json.loads(path.read_text())
    legacy = stored["agents"]["claude"]
    legacy["source"] = "probe"
    legacy.pop("probe")
    legacy.pop("availability")
    path.write_text(json.dumps(stored))
    router.usage_probe("claude", now=T2)
    assert not router.usage_show("claude", now=T2)["agents"]["claude"][
        "eligible_as_target"
    ]
    router.usage_ingest(
        "claude", json.dumps(event("allowed", kind=None, timestamp=T2)), now=T2
    )
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]


def test_scoped_credit_rejection_survives_partial_quota_counter(tmp_path):
    scope = {"model": {"display_name": "fable"}}
    router, script = setup(tmp_path, usage([limit("weekly_fable", 0, scope)]))
    router.usage_ingest("claude", json.dumps(event(scope=scope, kind=None)), now=T1)
    router.usage_probe("claude", now=T2)
    result = router.candidates("claude", now=T2)
    assert not any(
        c["model"] == "claude/claude-fable-5-2" for c in result["candidates"]
    )
    assert any(c["model"] == "claude/claude-opus-5-5" for c in result["candidates"])
    restored_at = "2026-11-09T12:25:00Z"
    router.usage_ingest(
        "claude",
        json.dumps(event("allowed", scope, None, restored_at)),
        now=restored_at,
    )
    assert any(
        c["model"] == "claude/claude-fable-5-2"
        for c in router.candidates("claude", now=restored_at)["candidates"]
    )


def test_unscoped_credit_rejection_survives_partial_quota_counter(tmp_path):
    router, _ = setup(tmp_path, usage([limit(percent=0)]))
    router.usage_ingest("claude", json.dumps(event(kind=None)), now=T1)
    router.usage_probe("claude", now=T2)
    assert not router.usage_show("claude", now=T2)["agents"]["claude"][
        "eligible_as_target"
    ]
    restored_at = "2026-11-09T12:25:00Z"
    router.usage_ingest(
        "claude",
        json.dumps(event("allowed", kind=None, timestamp=restored_at)),
        now=restored_at,
    )
    assert router.usage_show("claude", now=restored_at)["agents"]["claude"][
        "eligible_as_target"
    ]


# ---------------------------------------------------------------------------
# Stopped / past-due Claude subscriptions (issue #213)
# ---------------------------------------------------------------------------

# Anonymized from Claude Code 2.1.341 `claude -p /usage --output-format stream-json --verbose`
# on a stopped (past-due) subscription: exit 0, `rate_limits: null`, local contributor tips.
USAGE_TIPS = (
    "What's contributing to your usage?\n"
    "Last 24h \u00b7 10017 requests \u00b7 46 sessions\n"
    "  72%  Start fresh when you switch tasks \u00b7 run /clear\n"
    "Last 7d \u00b7 30727 requests \u00b7 71 sessions\n"
    "  87%  Review sessions active over many hours\n"
)
SESSION_ID = "00000000-0000-4000-8000-000000000000"
PAST_DUE = (
    "Claude Code can't use your Claude subscription, usually because a payment is past due "
    "\u00b7 Pay or renew at https://claude.ai/settings/billing (if you just paid, try again "
    "shortly), or use an Anthropic API key instead"
)


def stopped_usage_stream():
    return "\n".join(
        json.dumps(line)
        for line in (
            {
                "type": "system",
                "subtype": "init",
                "session_id": SESSION_ID,
                "apiKeySource": "none",
                "claude_code_version": "2.1.341",
            },
            {
                "type": "system",
                "subtype": "local_command_run",
                "command": "usage",
                "session_id": SESSION_ID,
                "local_command_source": USAGE_TIPS,
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "local_command": "usage",
                "session_id": SESSION_ID,
                "result": USAGE_TIPS,
                "usage_report": {
                    "session": {"requests": 0, "total_cost_usd": 0.0},
                    "rate_limits": None,
                },
            },
        )
    )


def past_due_assistant():
    return {
        "type": "assistant",
        "session_id": SESSION_ID,
        "message": {
            "id": "msg_00000000",
            "role": "assistant",
            "model": "<synthetic>",
            "content": [{"type": "text", "text": PAST_DUE}],
        },
    }


def past_due_result():
    return {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "num_turns": 1,
        "session_id": SESSION_ID,
        "result": PAST_DUE,
    }


def install_fake_claude(tmp_path, monkeypatch, auth_status, usage_stdout, *, usage_stderr="", exit_code=0):
    """Put a fake `claude` CLI on PATH and restore the real built-in adapter probe."""
    from types import MethodType

    from agroute.adapters import ClaudeAdapter, get_adapter

    bindir = tmp_path / "fake-bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['auth', 'status']:\n"
        f"    sys.stdout.write({json.dumps(auth_status)!r})\n"
        "    sys.exit(0)\n"
        "if '-p' in args and '/usage' in args:\n"
        f"    sys.stdout.write({usage_stdout!r})\n"
        f"    sys.stderr.write({usage_stderr!r})\n"
        f"    sys.exit({exit_code})\n"
        "sys.exit(2)\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    adapter = get_adapter("claude")
    monkeypatch.setattr(adapter, "probe_usage", MethodType(ClaudeAdapter.probe_usage, adapter))


def test_null_rate_limits_with_usage_tips_is_not_scraped_into_a_weekly_window(tmp_path):
    router, _ = setup(tmp_path)
    with pytest.raises(AgRouteError, match="rate_limits"):
        router.usage_ingest("claude", stopped_usage_stream(), now=T0)
    state = router.usage_show("claude", now=T0)["agents"]["claude"]
    assert state["weekly_7d"]["used_pct"] is None
    assert state["updated_at"] is None


def test_configured_probe_with_null_rate_limits_fails_and_excludes_claude(tmp_path):
    router, script = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_probe("claude", now=T0)
    script.write_text("print(" + repr(stopped_usage_stream()) + ")\n")
    with pytest.raises(AgRouteError, match="rate_limits"):
        router.usage_probe("claude", now=T1)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert state["probe"]["succeeded_at"] == T0 and state["probe"]["failed_at"] == T1
    assert state["updated_at"] == T0 and state["weekly_7d"]["used_pct"] == 14
    assert not state["eligible_as_target"]
    with pytest.raises(AgRouteError) as exc_info:
        router.candidates("claude", include_agents=["claude"], now=T2)
    assert not exc_info.value.details["candidates"]
    reason = next(e["reason"] for e in exc_info.value.details["excluded"] if e["agent"] == "claude")
    assert "rate_limits" in reason
    restored_at = "2026-11-09T12:25:00Z"
    router.usage_ingest("claude", json.dumps(usage([limit(percent=15)])), now=restored_at)
    restored = router.usage_show("claude", now=restored_at)["agents"]["claude"]
    assert restored["eligible_as_target"] and restored["probe"]["succeeded_at"] == T0


@pytest.mark.parametrize(
    ("auth_status", "message"),
    [
        ({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}, "subscription"),
        ({"loggedIn": True, "authMethod": "api_key"}, "api key"),
    ],
)
def test_builtin_probe_with_null_rate_limits_fails_for_oauth_and_api_key(
    tmp_path, monkeypatch, auth_status, message
):
    install_fake_claude(tmp_path, monkeypatch, auth_status, stopped_usage_stream() + "\n")
    router = Router(project=tmp_path)
    with pytest.raises(AgRouteError) as exc_info:
        router.usage_probe("claude", now=T0)
    assert not isinstance(exc_info.value, AgRouteAuthError)
    assert message in str(exc_info.value).lower()
    state = router.usage_show("claude", now=T0)["agents"]["claude"]
    assert state["probe"].get("succeeded_at") is None and state["probe"]["failed_at"] == T0
    assert state["weekly_7d"]["used_pct"] is None
    assert not state["eligible_as_target"]


def test_builtin_probe_with_only_local_cost_does_not_mistake_oauth_for_logged_out(tmp_path, monkeypatch):
    stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "apiKeySource": "none"}),
            json.dumps({"type": "result", "local_command": "usage", "result": "Estimated cost: $0.0000"}),
        ]
    )
    install_fake_claude(tmp_path, monkeypatch, {"loggedIn": True, "authMethod": "claude.ai"}, stdout)
    with pytest.raises(AgRouteError, match="no recognizable native usage") as exc_info:
        Router(project=tmp_path).usage_probe("claude", now=T0)
    assert not isinstance(exc_info.value, AgRouteAuthError)


@pytest.mark.parametrize(
    "refusal",
    [
        PAST_DUE,
        json.dumps(past_due_result()),
        json.dumps(past_due_assistant()),
        "\n".join(
            json.dumps(line)
            for line in (
                {"type": "system", "subtype": "init", "session_id": SESSION_ID, "apiKeySource": "none"},
                past_due_assistant(),
                past_due_result(),
            )
        ),
    ],
    ids=["text", "result-json", "assistant-json", "stream-json"],
)
def test_past_due_subscription_refusal_excludes_claude_until_current_report(tmp_path, refusal):
    router, _ = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_probe("claude", now=T0)
    ingested = router.usage_ingest("claude", refusal, now=T1)["usage"]
    assert ingested["availability"]["status"] == "rejected"
    assert ingested["availability"]["used_pct"] is None
    assert ingested["availability"]["reset_at"] is None
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert not state["eligible_as_target"] and not state["eligible_as_host_native"]
    assert "past due" in state["target_exclusion_reason"]
    assert "claude.ai/settings/billing" in state["target_exclusion_reason"]
    with pytest.raises(AgRouteError) as exc_info:
        router.candidates("claude", include_agents=["claude"], now=T1)
    assert not exc_info.value.details["candidates"]
    assert any(
        e["agent"] == "claude" and "past due" in e["reason"] for e in exc_info.value.details["excluded"]
    )
    # A current subscription quota report proves access was restored.
    router.usage_probe("claude", now=T2)
    restored = router.usage_show("claude", now=T2)["agents"]["claude"]
    assert restored["eligible_as_target"] and restored["availability"].get("status") != "rejected"
    assert sum(
        c["model"].startswith("claude/")
        for c in router.candidates("claude", include_agents=["claude"], now=T2)["candidates"]
    ) == 2


def test_cli_ingest_of_past_due_refusal_text_succeeds(tmp_path, capsys):
    setup(tmp_path)
    assert (
        main(
            [
                "usage",
                "ingest",
                "--agent",
                "claude",
                "--text",
                PAST_DUE,
                "--config",
                str(tmp_path / "agroute.toml"),
                "--now",
                T1,
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["usage"]["availability"]["status"] == "rejected"
    assert "past due" in out["usage"]["availability"]["error"]


@pytest.mark.parametrize("structured", [True, False], ids=["result", "stderr-after-init"])
def test_builtin_probe_records_billing_refusal(tmp_path, monkeypatch, structured):
    auth = {"loggedIn": True, "authMethod": "claude.ai"}
    init = json.dumps({"type": "system", "subtype": "init", "apiKeySource": "none"})
    stdout = "\n".join([init, json.dumps(past_due_result())]) if structured else init
    stderr = "" if structured else PAST_DUE
    install_fake_claude(tmp_path, monkeypatch, auth, stdout, usage_stderr=stderr, exit_code=1)
    router = Router(project=tmp_path)
    state = router.usage_probe("claude", now=T1)["probed"]["claude"]
    assert state["availability"]["status"] == "rejected"
    assert state["availability"]["error"] == PAST_DUE
    assert not router.usage_show("claude", now=T1)["agents"]["claude"]["eligible_as_target"]


def test_past_due_refusal_does_not_survive_as_a_scoped_tier_rejection(tmp_path):
    router, _ = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_probe("claude", now=T0)
    router.usage_ingest("claude", PAST_DUE, tier="fable-weekly", now=T1)
    with pytest.raises(AgRouteError, match="past due"):
        router.candidates("claude", include_agents=["claude"], now=T1)
    assert not router.usage_show("claude", now=T1)["agents"]["claude"]["tiers"]


def test_partial_report_before_refusal_does_not_restore_access(tmp_path):
    router, _ = setup(tmp_path)
    router.usage_ingest("claude", PAST_DUE, now=T1)
    older = dict(usage([limit(percent=14)]), timestamp=T0)
    router.usage_ingest("claude", json.dumps(older), now=T2)
    assert not router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]
    router.usage_ingest("claude", json.dumps(usage([limit(percent=14)])), now=T2)
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]


@pytest.mark.parametrize("structured", [past_due_assistant, past_due_result], ids=["assistant", "result"])
def test_transcript_past_due_refusal_overrides_fresh_windows_and_probe_restores(tmp_path, structured):
    router, _ = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_probe("claude", now=T0)
    path = transcript(structured())
    event_time = datetime.fromisoformat(T1).timestamp()
    os.utime(path, (event_time, event_time))
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert not state["eligible_as_target"]
    assert "past due" in state["target_exclusion_reason"]
    router.usage_probe("claude", now=T2)
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]
    # Touching the old transcript cannot replay the superseded refusal.
    path.write_text(path.read_text() + json.dumps({"type": "assistant", "message": "fixture"}) + "\n")
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]


def test_transcript_null_rate_limits_blocks_old_windows_until_fresh_report(tmp_path):
    router, _ = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_probe("claude", now=T0)
    null_report = json.loads(stopped_usage_stream().splitlines()[-1])
    path = transcript(dict(null_report, timestamp=T1))
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert not state["eligible_as_target"] and "rate_limits" in state["target_exclusion_reason"]
    assert state["weekly_7d"]["used_pct"] == 14
    recovered = dict(usage([limit(percent=15)]), timestamp=T2)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(recovered) + "\n")
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]


def test_ordinary_assistant_billing_explanation_cannot_disable_fresh_quota(tmp_path):
    router, _ = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_probe("claude", now=T0)
    explanation = {
        "type": "assistant",
        "timestamp": T1,
        "message": {
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": (
                "Payment is past due when an invoice is unpaid after its deadline. "
                "Update it from https://claude.ai/settings/billing."
            )}],
        },
    }
    transcript(explanation)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert state["eligible_as_target"] and state["eligible_as_host_native"]
    assert state["weekly_7d"]["used_pct"] == 14
    assert state["availability"].get("status") != "rejected"
    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        router.usage_ingest("claude", json.dumps(explanation), now=T1)


@pytest.mark.parametrize("marker", ["isApiErrorMessage", "error", "synthetic", "is_error"])
def test_assistant_error_envelopes_still_recognize_billing_refusals(tmp_path, marker):
    refusal = past_due_assistant()
    refusal["message"]["model"] = "claude-sonnet-4-6"
    refusal["message"]["content"][0]["text"] = "Payment is past due. Please renew your subscription."
    if marker == "synthetic":
        refusal["message"]["model"] = "<synthetic>"
    else:
        refusal[marker] = "billing_error" if marker == "error" else True
    router, _ = setup(tmp_path)
    state = router.usage_ingest("claude", json.dumps(refusal), now=T1)["usage"]
    assert state["availability"]["status"] == "rejected"
    assert "past due" in state["availability"]["error"]


@pytest.mark.parametrize("auth_method", ["claude.ai", "api_key"])
def test_builtin_probe_generic_subscription_error_preserves_previous_success(tmp_path, monkeypatch, auth_method):
    auth = {"loggedIn": True, "authMethod": auth_method}
    install_fake_claude(tmp_path, monkeypatch, auth, json.dumps(usage([limit(percent=14)])))
    router = Router(project=tmp_path)
    router.usage_probe("claude", now=T0)
    failure = {"type": "result", "is_error": True, "result": "Unable to read subscription quota metadata."}
    install_fake_claude(tmp_path, monkeypatch, auth, json.dumps(failure), exit_code=1)
    with pytest.raises(AgRouteError) as exc_info:
        router.usage_probe("claude", now=T1)
    assert not isinstance(exc_info.value, AgRouteAuthError)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert state["probe"]["succeeded_at"] == T0 and state["probe"]["failed_at"] == T1
    assert state["weekly_7d"]["used_pct"] == 14 and state["updated_at"] == T0
    assert state["availability"].get("status") != "rejected"
    assert not state["eligible_as_target"]


@pytest.mark.parametrize("recovery_kind", ["quota", "allowed"])
@pytest.mark.parametrize("reverse_lines", [False, True], ids=["chronological", "reverse"])
def test_newer_evidence_in_stream_supersedes_null_report(tmp_path, recovery_kind, reverse_lines):
    missing = {"type": "result", "timestamp": T0, "usage_report": {"rate_limits": None}}
    recovery = dict(usage([limit(percent=14)]), timestamp=T1) if recovery_kind == "quota" else event("allowed")
    events = [missing, recovery]
    if reverse_lines:
        events.reverse()
    router, _ = setup(tmp_path)
    applied = router.usage_ingest("claude", "\n".join(map(json.dumps, events)), now=T2)["usage"]
    assert applied["availability"].get("status") != "invalid"
    assert applied["weekly_7d"]["observed_at"] == T1
    assert applied["weekly_7d"]["used_pct"] == (14 if recovery_kind == "quota" else None)
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]


@pytest.mark.parametrize("valid_at", [T0, T1], ids=["older-quota", "equal-time-quota"])
@pytest.mark.parametrize("reverse_lines", [False, True], ids=["chronological", "reverse"])
def test_null_report_not_superseded_by_older_or_equal_quota(tmp_path, valid_at, reverse_lines):
    events = [
        dict(usage([limit(percent=14)]), timestamp=valid_at),
        {"type": "result", "timestamp": T1, "usage_report": {"rate_limits": None}},
    ]
    if reverse_lines:
        events.reverse()
    router, _ = setup(tmp_path)
    with pytest.raises(AgRouteError, match="rate_limits: null"):
        router.usage_ingest("claude", "\n".join(map(json.dumps, events)), now=T2)


@pytest.mark.parametrize("recovery_kind", ["quota", "allowed", "unwindowed-allowed-first"])
def test_passive_recovery_survives_touching_unchanged_billing_transcript(tmp_path, recovery_kind):
    router, _ = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_probe("claude", now=T0)
    refusal_path = transcript(past_due_assistant())
    refusal_time = datetime.fromisoformat(T1).timestamp()
    os.utime(refusal_path, (refusal_time, refusal_time))
    recovery = (
        dict(usage([limit(percent=15)]), timestamp=T2) if recovery_kind == "quota"
        else event("allowed", kind=None if recovery_kind == "unwindowed-allowed-first" else "seven_day", timestamp=T2)
    )
    recovery_path = refusal_path.with_name("recovered.jsonl")
    recovery_path.write_text(json.dumps(recovery) + "\n")
    recovery_time = datetime.fromisoformat(T0 if recovery_kind == "unwindowed-allowed-first" else T2).timestamp()
    os.utime(recovery_path, (recovery_time, recovery_time))
    assert router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]

    touched_at = "2026-11-09T12:25:00Z"
    touched_time = datetime.fromisoformat(touched_at).timestamp()
    os.utime(refusal_path, (touched_time, touched_time))
    router = Router(tmp_path / "agroute.toml", project=tmp_path)
    recovered = router.usage_show("claude", now=touched_at)["agents"]["claude"]
    assert recovered["eligible_as_target"] and recovered["eligible_as_host_native"]
    assert recovered["availability"].get("status") != "rejected"
    assert recovered["weekly_7d"]["used_pct"] == (15 if recovery_kind == "quota" else 14)

    # Identical text at a new source offset is a new refusal, not a touched old one.
    with refusal_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(past_due_assistant()) + "\n")
    os.utime(refusal_path, (touched_time, touched_time))
    blocked = router.usage_show("claude", now=touched_at)["agents"]["claude"]
    assert not blocked["eligible_as_target"] and "past due" in blocked["target_exclusion_reason"]


@pytest.mark.parametrize("source", ["ingest", "probe"])
def test_applied_recovery_is_returned_and_persisted_before_passive_reconciliation(tmp_path, source):
    router, _ = setup(tmp_path, usage([limit(percent=14)]))
    router.usage_ingest("claude", PAST_DUE, now=T1)
    if source == "probe":
        applied = router.usage_probe("claude", now=T2)["probed"]["claude"]
    else:
        applied = router.usage_ingest("claude", json.dumps(usage([limit(percent=14)])), now=T2)["usage"]
    stored = json.loads((Path(router.paths()["state_root"]) / "usage.json").read_text())["agents"]["claude"]
    for state in (applied, stored):
        assert state["availability"].get("status") != "rejected"
        assert not state["availability"].get("error")
        assert not state["rate_limited"]
        assert state["weekly_7d"]["used_pct"] == 14


@pytest.mark.parametrize("exit_code", [0, 1])
def test_builtin_probe_quota_then_generic_terminal_error_fails(tmp_path, monkeypatch, exit_code):
    auth = {"loggedIn": True, "authMethod": "claude.ai"}
    install_fake_claude(tmp_path, monkeypatch, auth, json.dumps(usage([limit(percent=14)])))
    router = Router(project=tmp_path)
    router.usage_probe("claude", now=T0)
    failure = {"type": "result", "is_error": True, "result": "Unable to read subscription quota metadata."}
    stream = "\n".join(map(json.dumps, [usage([limit(percent=15)]), failure]))
    install_fake_claude(tmp_path, monkeypatch, auth, stream, exit_code=exit_code)
    with pytest.raises(AgRouteError, match="Unable to read subscription quota metadata"):
        router.usage_probe("claude", now=T1)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert state["probe"]["succeeded_at"] == T0 and state["probe"]["failed_at"] == T1
    assert state["weekly_7d"]["used_pct"] == 14 and state["updated_at"] == T0
    assert state["availability"].get("status") != "rejected"
    assert not state["eligible_as_target"]


def test_builtin_probe_nonzero_exit_with_quota_only_fails(tmp_path, monkeypatch):
    auth = {"loggedIn": True, "authMethod": "claude.ai"}
    report = json.dumps(usage([limit(percent=14)]))
    install_fake_claude(tmp_path, monkeypatch, auth, report)
    router = Router(project=tmp_path)
    router.usage_probe("claude", now=T0)
    install_fake_claude(tmp_path, monkeypatch, auth, report, exit_code=1)
    with pytest.raises(AgRouteError, match="command failed"):
        router.usage_probe("claude", now=T1)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert state["probe"]["succeeded_at"] == T0 and state["probe"]["failed_at"] == T1
    assert not state["eligible_as_target"]


@pytest.mark.parametrize("refusal_kind", ["billing", "rate-limit", "auth"])
def test_builtin_probe_nonzero_exit_retains_recognized_refusal(tmp_path, monkeypatch, refusal_kind):
    refusal = past_due_result() if refusal_kind == "billing" else {
        "type": "result", "is_error": True,
        "result": "Rate limit exceeded" if refusal_kind == "rate-limit" else "Authentication failed",
        "api_error_status": 429 if refusal_kind == "rate-limit" else 401,
    }
    stream = "\n".join(map(json.dumps, [usage([limit(percent=14)]), refusal]))
    install_fake_claude(tmp_path, monkeypatch, {"loggedIn": True, "authMethod": "claude.ai"}, stream, exit_code=1)
    router = Router(project=tmp_path)
    if refusal_kind == "auth":
        with pytest.raises(AgRouteAuthError):
            router.usage_probe("claude", now=T1)
    else:
        router.usage_probe("claude", now=T1)
    state = router.usage_show("claude", now=T1)["agents"]["claude"]
    assert not state["eligible_as_target"]
    if refusal_kind == "billing":
        assert state["availability"]["status"] == "rejected"
    elif refusal_kind == "rate-limit":
        assert state["rate_limited"]
    else:
        assert state["auth"]["status"]


@pytest.mark.parametrize("order", [(0, 1, 2), (1, 0, 2), (2, 1, 0), (2, 0, 1), (0, 2, 1), (1, 2, 0)])
@pytest.mark.parametrize("recovery_kind", ["quota", "allowed"])
def test_untimed_null_report_cannot_be_superseded_in_any_stream_order(tmp_path, order, recovery_kind):
    events = [
        {"type": "result", "timestamp": T0, "usage_report": {"rate_limits": None}},
        {"type": "result", "usage_report": {"rate_limits": None}},
        dict(usage([limit(percent=14)]), timestamp=T1) if recovery_kind == "quota" else event("allowed"),
    ]
    router, _ = setup(tmp_path)
    with pytest.raises(AgRouteError, match="rate_limits: null"):
        router.usage_ingest("claude", "\n".join(json.dumps(events[i]) for i in order), now=T2)


def test_unscoped_rejection_without_error_is_cleared_by_full_probe_or_accepted_turn(tmp_path):
    # 1. A full probe reporting both shared windows clears an unscoped rejection without error,
    #    unless the probe itself still reports a rejection.
    router, script = setup(tmp_path, usage([limit("session", 5), limit("weekly_all", 10)]))
    router.usage_ingest("claude", json.dumps(event(kind=None, timestamp=T1)), now=T1)
    assert not router.usage_show("claude", now=T1)["agents"]["claude"]["eligible_as_target"]
    still_rejected = "\n".join([
        json.dumps(usage([limit("session", 5), limit("weekly_all", 10)])),
        json.dumps(event(kind=None, timestamp=T2)),
    ])
    script.write_text("print(" + repr(still_rejected) + ")\n")
    router.usage_probe("claude", now=T2)
    assert not router.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]

    recovered_at = "2026-11-09T12:25:00Z"
    script.write_text("print(" + repr(json.dumps(usage([limit("session", 5), limit("weekly_all", 10)]))) + ")\n")
    router.usage_probe("claude", now=recovered_at)
    state = router.usage_show("claude", now=recovered_at)["agents"]["claude"]
    assert state["eligible_as_target"] and state["availability"].get("status") != "rejected"

    # 2. A newer accepted turn in a transcript clears both transcript and stored rejections without error,
    #    while an older turn or synthetic error turn leaves the rejection intact.
    older_turn = {
        "type": "assistant", "timestamp": T0,
        "message": {"role": "assistant", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "old"}]},
    }
    synthetic_turn = {
        "type": "assistant", "timestamp": T2, "isApiErrorMessage": True,
        "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "err"}]},
    }
    accepted_turn = {
        "type": "assistant", "timestamp": recovered_at,
        "message": {"role": "assistant", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "ok"}]},
    }

    (tmp_path / "r2").mkdir()
    router2, _ = setup(tmp_path / "r2", usage([limit("session", 5), limit("weekly_all", 10)]))
    path = transcript(event(kind=None, timestamp=T1))
    path.write_text(path.read_text() + json.dumps(older_turn) + "\n" + json.dumps(synthetic_turn) + "\n")
    assert not router2.usage_show("claude", now=T2)["agents"]["claude"]["eligible_as_target"]
    path.write_text(path.read_text() + json.dumps(accepted_turn) + "\n")
    assert router2.usage_show("claude", now=recovered_at)["agents"]["claude"]["eligible_as_target"]
    # Touching the transcript after clearing must not replay the old rejection.
    path.write_text(path.read_text() + json.dumps({"type": "assistant", "message": "fixture"}) + "\n")
    assert router2.usage_show("claude", now=recovered_at)["agents"]["claude"]["eligible_as_target"]

    # Stored rejection via ingest cleared by a later accepted turn in a transcript.
    (tmp_path / "r3").mkdir()
    router3, _ = setup(tmp_path / "r3", usage([limit("session", 5), limit("weekly_all", 10)]))
    path.unlink()
    router3.usage_ingest("claude", json.dumps(event(kind=None, timestamp=T1)), now=T1)
    assert not router3.usage_show("claude", now=T1)["agents"]["claude"]["eligible_as_target"]
    transcript(accepted_turn)
    assert router3.usage_show("claude", now=recovered_at)["agents"]["claude"]["eligible_as_target"]


def test_stored_rejection_recovers_after_later_accepted_turn_in_same_transcript(tmp_path):
    later = "2026-11-09T12:25:00Z"
    turn = {
        "type": "assistant",
        "timestamp": later,
        "message": {"role": "assistant", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "ok"}]},
    }

    # Case 9: stored rejection originated from the same transcript that later gets an accepted turn.
    (tmp_path / "r1").mkdir()
    router1, _ = setup(tmp_path / "r1", usage([limit("weekly_all", 10)]))
    path = transcript(event(kind=None, timestamp=T0))
    t0_ts = datetime.fromisoformat(T0).timestamp()
    os.utime(path, (t0_ts, t0_ts))
    router1.usage_probe("claude", now=T1)
    assert not router1.usage_show("claude", now=T1)["agents"]["claude"]["eligible_as_target"]
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(turn) + "\n")
    t2_ts = datetime.fromisoformat(later).timestamp()
    os.utime(path, (t2_ts, t2_ts))
    recovered1 = router1.usage_show("claude", now=later)["agents"]["claude"]
    assert recovered1["eligible_as_target"] and recovered1["availability"].get("status") != "rejected"

    # Case 10: stored rejection at T1 while the same transcript has an older rejection (T0) and later turn (T2).
    (tmp_path / "r2").mkdir()
    router2, _ = setup(tmp_path / "r2", usage([limit("weekly_all", 10)]))
    path.unlink()
    router2.usage_ingest("claude", json.dumps(event(kind=None, timestamp=T1)), now=T1)
    path = transcript(event(kind=None, timestamp=T0))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(turn) + "\n")
    os.utime(path, (t2_ts, t2_ts))
    recovered2 = router2.usage_show("claude", now=later)["agents"]["claude"]
    assert recovered2["eligible_as_target"] and recovered2["availability"].get("status") != "rejected"


def test_accepted_turn_does_not_clear_error_refusal_or_null_rate_limits(tmp_path):
    later = "2026-11-09T12:25:00Z"
    turn = {
        "type": "assistant",
        "timestamp": later,
        "message": {"role": "assistant", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "ok"}]},
    }
    t1_ts = datetime.fromisoformat(T1).timestamp()
    t2_ts = datetime.fromisoformat(later).timestamp()

    # 1. Billing refusal in transcript followed by a later accepted turn stays rejected.
    (tmp_path / "r1").mkdir()
    router1, _ = setup(tmp_path / "r1")
    billing_transcript = dict(past_due_assistant(), timestamp=T1)
    path = transcript(billing_transcript)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(turn) + "\n")
    os.utime(path, (t2_ts, t2_ts))
    s1 = router1.usage_show("claude", now=later)["agents"]["claude"]
    assert not s1["eligible_as_target"] and s1["availability"]["status"] == "rejected"

    # 2. Stored billing refusal stays rejected across a later accepted turn in transcript.
    (tmp_path / "r2").mkdir()
    router2, _ = setup(tmp_path / "r2")
    path.unlink()
    router2.usage_ingest("claude", PAST_DUE, now=T1)
    path = transcript(turn)
    os.utime(path, (t2_ts, t2_ts))
    s2 = router2.usage_show("claude", now=later)["agents"]["claude"]
    assert not s2["eligible_as_target"] and s2["availability"]["status"] == "rejected"

    # 3. Billing refusal + later accepted turn in a single usage_ingest stream stays rejected.
    (tmp_path / "r3").mkdir()
    router3, _ = setup(tmp_path / "r3")
    path.unlink()
    router3.usage_ingest("claude", json.dumps(billing_transcript) + "\n" + json.dumps(turn), now=later)
    s3 = router3.usage_show("claude", now=later)["agents"]["claude"]
    assert not s3["eligible_as_target"] and s3["availability"]["status"] == "rejected"

    # 4. rate_limits: null (status invalid) followed by a later accepted turn stays invalid.
    (tmp_path / "r4").mkdir()
    router4, _ = setup(tmp_path / "r4")
    null_report = {**json.loads(stopped_usage_stream().splitlines()[-1]), "timestamp": T1}
    path = transcript(null_report)
    os.utime(path, (t1_ts, t1_ts))
    assert router4.usage_show("claude", now=T1)["agents"]["claude"]["availability"]["status"] == "invalid"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(turn) + "\n")
    os.utime(path, (t2_ts, t2_ts))
    s4 = router4.usage_show("claude", now=later)["agents"]["claude"]
    assert not s4["eligible_as_target"] and s4["availability"]["status"] == "invalid"


def test_accepted_turn_recovery_requires_own_strictly_later_ordinary_turn(tmp_path):
    later = "2026-11-09T12:25:00Z"
    t1_ts = datetime.fromisoformat(T1).timestamp()
    t2_ts = datetime.fromisoformat(later).timestamp()

    def base_turn(**overrides):
        turn = {
            "type": "assistant",
            "timestamp": later,
            "message": {"role": "assistant", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "ok"}]},
        }
        for key, value in overrides.items():
            if value is None:
                turn.pop(key, None)
            else:
                turn[key] = value
        return turn

    # 1. Same-second turn does not clear (same file, separate file, stored, or ingest).
    (tmp_path / "r1").mkdir()
    router1, _ = setup(tmp_path / "r1")
    path = transcript(event(kind=None, timestamp=T1))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(base_turn(timestamp=T1)) + "\n")
    os.utime(path, (t1_ts, t1_ts))
    assert not router1.usage_show("claude", now=T1)["agents"]["claude"]["eligible_as_target"]

    other_path = path.with_name("other.jsonl")
    other_path.write_text(json.dumps(base_turn(timestamp=T1)) + "\n")
    os.utime(other_path, (t1_ts, t1_ts))
    assert not router1.usage_show("claude", now=T1)["agents"]["claude"]["eligible_as_target"]

    (tmp_path / "r1_ingest").mkdir()
    router1b, _ = setup(tmp_path / "r1_ingest")
    path.unlink()
    other_path.unlink()
    router1b.usage_ingest(
        "claude", json.dumps(event(kind=None, timestamp=T1)) + "\n" + json.dumps(base_turn(timestamp=T1)), now=T1
    )
    assert not router1b.usage_show("claude", now=T1)["agents"]["claude"]["eligible_as_target"]

    # 2. Untimed turns never clear (against timed or untimed rejections), nor does a stored rejection without observed_at.
    (tmp_path / "r2").mkdir()
    router2, _ = setup(tmp_path / "r2")
    untimed_rej = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": RESET}}
    path = transcript(untimed_rej)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(base_turn(timestamp=None)) + "\n")
    os.utime(path, (t1_ts, t1_ts))
    assert not router2.usage_show("claude", now=later)["agents"]["claude"]["eligible_as_target"]

    (tmp_path / "r2b").mkdir()
    router2b, _ = setup(tmp_path / "r2b")
    path.unlink()
    router2b.usage_ingest("claude", json.dumps(event(kind=None, timestamp=T1)), now=T1)
    state_file = Path(router2b.paths()["state_root"]) / "usage.json"
    raw = json.loads(state_file.read_text())
    raw["agents"]["claude"]["availability"]["observed_at"] = None
    state_file.write_text(json.dumps(raw))
    path = transcript(base_turn(timestamp=later))
    os.utime(path, (t2_ts, t2_ts))
    assert not router2b.usage_show("claude", now=later)["agents"]["claude"]["eligible_as_target"]

    # 3. Single-window allowed event, subagent file, sidechain turn, parent_tool_use_id, and stop_reason error do not clear.
    for idx, setup_case in enumerate([
        lambda root: (root / "run.jsonl").write_text(
            json.dumps(event(kind=None, timestamp=T1)) + "\n"
            + json.dumps(event("allowed", kind="five_hour", timestamp=later)) + "\n"
        ),
        lambda root: (
            (root / "run.jsonl").write_text(json.dumps(event(kind=None, timestamp=T1)) + "\n"),
            (root / "sess" / "subagents").mkdir(parents=True, exist_ok=True),
            (root / "sess" / "subagents" / "agent-1.jsonl").write_text(json.dumps(base_turn()) + "\n"),
        ),
        lambda root: (root / "run.jsonl").write_text(
            json.dumps(event(kind=None, timestamp=T1)) + "\n" + json.dumps(base_turn(isSidechain=True)) + "\n"
        ),
        lambda root: (root / "run.jsonl").write_text(
            json.dumps(event(kind=None, timestamp=T1)) + "\n" + json.dumps(base_turn(parent_tool_use_id="toolu_1")) + "\n"
        ),
        lambda root: (root / "run.jsonl").write_text(
            json.dumps(event(kind=None, timestamp=T1))
            + "\n"
            + json.dumps({
                "type": "assistant",
                "timestamp": later,
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "stop_reason": "error",
                    "content": [{"type": "text", "text": "failed"}],
                },
            })
            + "\n"
        ),
    ]):
        sub_proj = tmp_path / f"case_{idx}"
        sub_proj.mkdir()
        path.unlink(missing_ok=True)
        for leftover in Path(os.environ["CLAUDE_CONFIG_DIR"]).rglob("*.jsonl"):
            leftover.unlink()
        router_c, _ = setup(sub_proj)
        projects_root = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "owned-fixture"
        projects_root.mkdir(parents=True, exist_ok=True)
        setup_case(projects_root)
        assert not router_c.usage_show("claude", now=later)["agents"]["claude"]["eligible_as_target"], f"case {idx} cleared"

    # 4. An ordinary accepted turn in another session of the same account DOES clear.
    for leftover in Path(os.environ["CLAUDE_CONFIG_DIR"]).rglob("*.jsonl"):
        leftover.unlink()
    (tmp_path / "r_other").mkdir()
    router_other, _ = setup(tmp_path / "r_other")
    p1 = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "proj-a" / "s1.jsonl"
    p2 = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "proj-b" / "s2.jsonl"
    p1.parent.mkdir(parents=True, exist_ok=True)
    p2.parent.mkdir(parents=True, exist_ok=True)
    p1.write_text(json.dumps(event(kind=None, timestamp=T1)) + "\n")
    p2.write_text(json.dumps({
        "type": "assistant",
        "timestamp": later,
        "message": {"role": "assistant", "model": "claude-haiku-4-5-20251001", "content": [{"type": "text", "text": "hi"}]},
    }) + "\n")
    assert router_other.usage_show("claude", now=later)["agents"]["claude"]["eligible_as_target"]


@pytest.mark.parametrize("kind", ["rejection", "login"])
def test_probe_usage_uses_given_now_for_claude_transcripts(tmp_path, kind):
    reset = "2026-12-01T17:00:00Z"
    router, _ = setup(tmp_path, usage([
        limit("session", 5, resets_at=reset),
        limit("weekly_all", 10, resets_at=reset),
    ]))
    future_ts = "2026-12-01T12:01:03Z"
    entry = event(kind="five_hour", timestamp=future_ts) if kind == "rejection" else {
        "timestamp": future_ts, "type": "assistant", "error": "authentication_failed",
        "isApiErrorMessage": True,
        "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Failed to authenticate. API Error: 401"}]},
    }
    if kind == "rejection":
        entry["rate_limit_info"]["resetsAt"] = reset
    path = transcript(entry)
    t_future = datetime.fromisoformat("2026-12-01T12:01:03+00:00").timestamp()
    os.utime(path, (t_future, t_future))
    router.usage_probe("claude", now="2026-12-01T12:01:00Z")
    assert router.usage_show("claude", now="2026-12-01T12:01:00Z")["agents"]["claude"]["eligible_as_target"] is True
    assert router.usage_show("claude", now=future_ts)["agents"]["claude"]["eligible_as_target"] is False
