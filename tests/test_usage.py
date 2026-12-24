"""Tests for native quota and rate-limit ingestion, setting, probing, and window expiry (#3)."""

import json
import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router


def test_ingest_codex_jsonl_rate_limits_and_expiry(tmp_path):
    router = Router(project=tmp_path)
    codex_jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th_1"}),
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "rate_limits": {
                                "primary": {
                                    "used_percent": 91.5,
                                    "window_minutes": 300,
                                    "resets_at": 1794163200,  # 2026-11-08T18:40:00Z
                                },
                                "secondary": {
                                    "used_percent": 40.0,
                                    "window_minutes": 10080,
                                    "resets_at": "2026-11-15T00:00:00Z",
                                },
                            }
                        },
                    },
                }
            ),
        ]
    )
    res = router.usage_ingest("codex", codex_jsonl, now="2026-11-08T17:00:00Z")
    assert res["usage"]["session_5h"]["used_pct"] == 91.5
    assert res["usage"]["session_5h"]["reset_at"] == "2026-11-08T18:40:00Z"
    assert res["usage"]["weekly_7d"]["used_pct"] == 40.0

    # Before reset_at: codex is ineligible (91.5% >= 90%)
    before = router.usage_show("codex", now="2026-11-08T18:00:00Z")["agents"]["codex"]
    assert before["eligible_as_target"] is False
    assert "session_5h" in before["target_exclusion_reason"]

    # At/after reset_at: session_5h expires automatically, weekly_7d remains 40% -> eligible!
    after = router.usage_show("codex", now="2026-11-08T18:40:00Z")["agents"]["codex"]
    assert after["session_5h"]["used_pct"] is None
    assert after["weekly_7d"]["used_pct"] == 40.0
    assert after["eligible_as_target"] is True


def test_ingest_claude_usage_text_and_rate_limit_event(tmp_path):
    router = Router(project=tmp_path)
    claude_text = """
Current session: 45% used (resets 2026-11-08T21:00:00Z)
Current week (all models): 72% used (resets 2026-11-14T00:00:00Z)
Current week (Opus): 96% used (resets 2026-11-14T00:00:00Z)
Current week (Sonnet): 50% used (resets 2026-11-14T00:00:00Z)
"""
    res = router.usage_ingest("claude", claude_text, now="2026-11-08T17:00:00Z")
    assert res["usage"]["session_5h"]["used_pct"] == 45.0
    assert res["usage"]["weekly_7d"]["used_pct"] == 72.0
    assert res["usage"]["tiers"]["opus"]["used_pct"] == 96.0
    assert res["usage"]["tiers"]["sonnet"]["used_pct"] == 50.0

    # Ingest Claude Code 2.1+ rate_limit_event with unifiedWindows and camelCase resetsAt
    router.usage_ingest(
        "claude",
        json.dumps(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "allowed",
                    "resetsAt": 1794194400,
                    "rateLimitType": "five_hour",
                    "unifiedWindows": {
                        "five_hour": {"utilization": 0, "resetsAt": 1794194400, "status": "allowed"},
                        "seven_day": {"utilization": 0.25, "resetsAt": 1794344400, "status": "allowed"},
                    },
                },
            }
        ),
        now="2026-11-08T17:00:00Z",
    )
    unified_snap = router.usage_show("claude", now="2026-11-08T18:00:00Z")["agents"]["claude"]
    assert unified_snap["session_5h"]["used_pct"] == 0.0
    assert unified_snap["weekly_7d"]["used_pct"] == 25.0

    # Ingest Claude AI usage limit reached|<epoch>
    router.usage_ingest("claude", "Claude AI usage limit reached|1794166800", now="2026-11-08T17:00:00Z")
    blocked = router.usage_show("claude", now="2026-11-08T18:00:00Z")["agents"]["claude"]
    assert blocked["rate_limited"] is True
    assert blocked["eligible_as_target"] is False

    # After cooldown expires:
    unblocked = router.usage_show("claude", now="2026-11-08T19:45:00Z")["agents"]["claude"]
    assert unblocked["rate_limited"] is False
    assert unblocked["eligible_as_target"] is True


def test_ingest_agy_tier_and_remaining_percentage(tmp_path):
    router = Router(project=tmp_path)
    agy_text = """
5h limit: 20% remaining (resets at 2026-11-08T20:00:00Z)
pro: 97% used (resets at 2026-11-08T20:00:00Z)
flash: 15% used (resets at 2026-11-08T20:00:00Z)
"""
    res = router.usage_ingest("agy", agy_text, now="2026-11-08T17:00:00Z")
    assert res["usage"]["session_5h"]["used_pct"] == pytest.approx(80.0)
    assert res["usage"]["tiers"]["pro"]["used_pct"] == 97.0
    assert res["usage"]["tiers"]["flash"]["used_pct"] == 15.0


def test_usage_probe_and_unrecognized_input_refusal(tmp_path):
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        """
[agents.codex]
usage_probe_cmd = ["python3", "-c", "print('5h limit: 33% used (resets 2026-11-08T22:00:00Z)')"]
""",
        encoding="utf-8",
    )
    router = trusted_router(cfg, project=tmp_path)
    probed = router.usage_probe("codex", now="2026-11-08T17:00:00Z")
    assert probed["probed"]["codex"]["session_5h"]["used_pct"] == 33.0

    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        router.usage_ingest("codex", "completely unrelated output line")


def test_auto_discovery_from_codex_rollout_sessions(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex-home"
    day_dir = codex_home / "sessions" / "2026" / "11" / "08"
    day_dir.mkdir(parents=True)
    (day_dir / "rollout-1.jsonl").write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 12.5,
                            "window_minutes": 10080,
                            "resets_at": 1794775586,
                        }
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    router = Router(project=tmp_path)
    snap = router.usage_show("codex", now="2026-11-08T22:00:00Z")["agents"]["codex"]
    assert snap["weekly_7d"]["used_pct"] == 12.5
    assert snap["source"] == "discovered"
    assert snap["models"]["gpt-5.4"]["weekly_7d"]["used_pct"] == 12.5
    assert snap["models"]["gpt-5.4"]["eligible"] is True


def test_per_model_quota_from_agy_claude_and_codex_structured_commands(tmp_path):
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        """
[agents.agy]
cli_candidates = [
  { model = "gemini-4-argon-high", effort = "high" },
  { model = "gemini-3.8-flash-low", effort = "low" },
  { model = "claude-opus-5-5-medium", effort = "medium" },
]
""",
        encoding="utf-8",
    )
    router = Router(cfg, project=tmp_path)

    # 1. Antigravity /usage JSON with separate Gemini, 3P (Claude/GPT), and Gemini 4 Argon buckets
    agy_usage_json = json.dumps(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.976,
                                    "reset_time": "2026-11-15T18:07:02Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.938,
                                    "reset_time": "2026-11-08T23:07:02Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 1.0,
                                    "reset_time": "2026-11-15T22:44:42Z",
                                },
                                {
                                    "id": "3p-5h",
                                    "window": "5h",
                                    "remaining_fraction": 1.0,
                                    "reset_time": "2026-11-09T03:44:42Z",
                                },
                            ],
                        },
                        {
                            "name": "Gemini 4 Argon",
                            "buckets": [
                                {
                                    "id": "gemini-argon-wtu-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.03,
                                    "reset_time": "2026-11-15T16:30:26Z",
                                }
                            ],
                        },
                    ]
                },
            },
        }
    )
    router.usage_ingest("agy", agy_usage_json, now="2026-11-08T22:00:00Z")
    agy_snap = router.usage_show("agy", now="2026-11-08T22:05:00Z")["agents"]["agy"]
    assert agy_snap["models"]["gemini-4-argon-high"]["weekly_7d"]["used_pct"] == pytest.approx(97.0)
    assert agy_snap["models"]["gemini-4-argon-high"]["session_5h"]["used_pct"] == pytest.approx(6.2)
    assert agy_snap["models"]["gemini-4-argon-high"]["eligible"] is False
    assert agy_snap["models"]["gemini-3.8-flash-low"]["weekly_7d"]["used_pct"] == pytest.approx(2.4)
    assert agy_snap["models"]["gemini-3.8-flash-low"]["eligible"] is True
    assert agy_snap["models"]["claude-opus-5-5-medium"]["weekly_7d"]["used_pct"] == pytest.approx(0.0)
    assert agy_snap["models"]["claude-opus-5-5-medium"]["session_5h"]["used_pct"] == pytest.approx(0.0)
    assert agy_snap["models"]["claude-opus-5-5-medium"]["eligible"] is True

    # Verify candidates filtering excludes only gemini-4-argon-high while keeping flash and claude-opus-5-5-medium
    cands = router.candidates("codex", now="2026-11-08T22:05:00Z")
    admitted_models = [c["model"] for c in cands["candidates"]]
    assert "agy/gemini-4-argon-high" not in admitted_models
    assert "agy/gemini-3.8-flash-low" in admitted_models
    assert "agy/claude-opus-5-5-medium" in admitted_models

    # 2. Claude /usage structured usage_report
    claude_usage_json = json.dumps(
        {
            "type": "assistant",
            "usage_report": {
                "rate_limits": {
                    "limits": [
                        {
                            "kind": "session",
                            "group": "session",
                            "percent": 2,
                            "resets_at": "2026-11-09T03:20:00Z",
                            "scope": None,
                        },
                        {
                            "kind": "weekly_all",
                            "group": "weekly",
                            "percent": 14,
                            "resets_at": "2026-11-10T21:00:00Z",
                            "scope": None,
                        },
                        {
                            "kind": "weekly_opus",
                            "group": "weekly",
                            "percent": 96,
                            "resets_at": "2026-11-10T21:00:00Z",
                            "scope": "opus",
                        },
                    ]
                }
            },
        }
    )
    router.usage_ingest("claude", claude_usage_json, now="2026-11-08T22:00:00Z")
    claude_snap = router.usage_show("claude", now="2026-11-08T22:05:00Z")["agents"]["claude"]
    assert claude_snap["models"]["claude-opus-4-6"]["weekly_7d"]["used_pct"] == 96.0
    assert claude_snap["models"]["claude-opus-4-6"]["eligible"] is False
    assert claude_snap["models"]["claude-sonnet-4-6"]["weekly_7d"]["used_pct"] == 14.0
    assert claude_snap["models"]["claude-sonnet-4-6"]["eligible"] is True

    # 3. Codex app-server account/rateLimits/read JSON-RPC response
    codex_rpc_json = json.dumps(
        {
            "id": 2,
            "result": {
                "ordinaryUsageAllowed": True,
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": 1794775586},
                    "secondary": None,
                },
                "rateLimitsByLimitId": {
                    "codex": {
                        "limitId": "codex",
                        "primary": {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": 1794775586},
                    }
                },
            },
        }
    )
    router.usage_ingest("codex", codex_rpc_json, now="2026-11-08T22:00:00Z")
    codex_snap = router.usage_show("codex", now="2026-11-08T22:05:00Z")["agents"]["codex"]
    assert codex_snap["models"]["gpt-5.4"]["weekly_7d"]["used_pct"] == 7.0
    assert codex_snap["models"]["gpt-5.4"]["eligible"] is True


def test_passive_cache_reconciles_newer_windows_without_replacing_probe(tmp_path, monkeypatch):
    spool = tmp_path / 'spool'
    spool.mkdir()
    monkeypatch.setenv('AGROUTE_SPOOL_DIR', str(spool))
    router = Router(project=tmp_path)
    router.usage_set('agy', session_used_pct=10, weekly_used_pct=30, now='2026-11-09T12:00:00Z')
    cache = {'agents': {'agy': {'updated_at': '2026-11-09T12:10:00Z',
        'session_5h': {'used_pct': 40, 'reset_at': None, 'observed_at': '2026-11-09T12:10:00Z', 'measured_at': '2026-11-09T12:10:00Z'},
        'weekly_7d': {'used_pct': 5, 'reset_at': None, 'observed_at': '2026-11-09T11:00:00Z', 'measured_at': '2026-11-09T11:00:00Z'},
        'probe': {'succeeded_at': '2026-11-09T12:10:00Z'}}}}
    (spool / 'live_usage_cache.json').write_text(json.dumps(cache))
    state = router.usage_show('agy', now='2026-11-09T12:10:00Z')['agents']['agy']
    assert state['session_5h']['used_pct'] == 40
    assert state['weekly_7d']['used_pct'] == 30
    assert state['probe'].get('succeeded_at') is None


def test_codex_session_reconciles_newer_evidence_with_existing_store(tmp_path, monkeypatch):
    home = tmp_path / 'sessions-home'
    sessions = home / 'sessions' / '2026'
    sessions.mkdir(parents=True)
    monkeypatch.setenv('CODEX_HOME', str(home))
    router = Router(project=tmp_path)
    router.usage_set('codex', session_used_pct=10, weekly_used_pct=30, now='2026-11-09T12:00:00Z')
    event = {'timestamp': '2026-11-09T12:10:00Z', 'type': 'event_msg', 'payload': {
        'type': 'token_count', 'rate_limits': {'plan_type': 'pro', 'primary': {'used_percent': 40, 'window_minutes': 300}}}}
    (sessions / 'rollout.jsonl').write_text(json.dumps(event) + '\n')
    state = router.usage_show('codex', now='2026-11-09T12:10:00Z')['agents']['codex']
    assert state['session_5h']['used_pct'] == 40
    assert state['weekly_7d']['used_pct'] == 30
    assert state['detected_plan'] == 'pro-200'
    assert state['probe'].get('succeeded_at') is None


def test_equal_timestamp_shared_cache_does_not_override_local_usage_set(tmp_path, monkeypatch):
    spool = tmp_path / 'spool'
    spool.mkdir()
    monkeypatch.setenv('AGROUTE_SPOOL_DIR', str(spool))
    router = Router(project=tmp_path)
    cache = {'agents': {'agy': {
        'updated_at': '2026-11-09T12:00:00Z',
        'session_5h': {'used_pct': 0, 'reset_at': None, 'observed_at': '2026-11-09T12:00:00Z', 'measured_at': '2026-11-09T12:00:00Z'},
    }}}
    (spool / 'live_usage_cache.json').write_text(json.dumps(cache))
    router.usage_set('agy', session_used_pct=82, now='2026-11-09T12:00:00Z')
    state = router.usage_show('agy', now='2026-11-09T12:01:00Z')['agents']['agy']
    assert state['session_5h']['used_pct'] == 82.0


# Claude Code 2.1.341 `/usage` "What's contributing to your usage?" tips are local
# usage-contributor statistics, not subscription quota windows (#213).
CLAUDE_USAGE_TIP_LINES = [
    "What's contributing to your usage?",
    "Last 24h \u00b7 10017 requests \u00b7 46 sessions",
    "  72%  Start fresh when you switch tasks \u00b7 run /clear",
    "Last 7d \u00b7 30727 requests \u00b7 71 sessions",
    "  87%  Review sessions active over many hours",
]


@pytest.mark.parametrize(
    "usage_text",
    ["\n".join(CLAUDE_USAGE_TIP_LINES), " ".join(CLAUDE_USAGE_TIP_LINES), "  87% of weekly usage from long sessions"],
    ids=["multi-line", "flattened", "isolated-tip"],
)
def test_claude_usage_contributor_tips_are_not_quota_windows(tmp_path, usage_text):
    router = Router(project=tmp_path)
    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        router.usage_ingest("claude", usage_text, now="2026-11-08T17:00:00Z")
    state = router.usage_show("claude", now="2026-11-08T17:00:00Z")["agents"]["claude"]
    assert state["weekly_7d"]["used_pct"] is None and state["session_5h"]["used_pct"] is None


def test_claude_usage_text_with_contributor_tips_keeps_only_real_windows(tmp_path):
    router = Router(project=tmp_path)
    text = "\n".join(
        [
            "Current session: 45% used (resets 2026-11-08T21:00:00Z)",
            "",
            *CLAUDE_USAGE_TIP_LINES,
            "Current week (all models): 30% used (resets 2026-11-14T00:00:00Z)",
            "Last 7d \u00b7 30727 requests \u00b7 71 sessions \u00b7 87% of weekly usage from long sessions",
            "  87% of weekly usage from long sessions",
        ]
    )
    res = router.usage_ingest("claude", text, now="2026-11-08T17:00:00Z")["usage"]
    assert res["session_5h"]["used_pct"] == 45.0
    assert res["weekly_7d"]["used_pct"] == 30.0
    assert not res["tiers"]


@pytest.mark.parametrize("stream", [False, True], ids=["json", "ndjson"])
def test_claude_json_prose_without_quota_evidence_is_not_scraped(tmp_path, stream):
    event = json.dumps({"type": "result", "is_error": False, "result": "Try to reduce your weekly usage by 25%."})
    raw = json.dumps({"type": "system", "subtype": "init"}) + "\n" + event if stream else event
    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        Router(project=tmp_path).usage_ingest("claude", raw, now="2026-11-08T17:00:00Z")


@pytest.mark.parametrize("layout", ["arrays", "mixed", "scalars"])
def test_claude_ndjson_arrays_and_scalars_never_fall_back_to_text(tmp_path, layout):
    prose = {"type": "result", "result": "Try to reduce weekly usage by 25%."}
    first = [{"type": "system"}]
    second = [prose] if layout == "arrays" else prose
    if layout == "scalars":
        first, second = "No report", "Try to reduce weekly usage by 25%."
    raw = json.dumps(first) + "\n" + json.dumps(second)
    router = Router(project=tmp_path)
    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        router.usage_ingest("claude", raw, now="2026-11-08T17:00:00Z")
    state = router.usage_show("claude", now="2026-11-08T17:00:00Z")["agents"]["claude"]
    assert state["weekly_7d"]["used_pct"] is None and state["updated_at"] is None


@pytest.mark.parametrize("prefix", ["", "[info] "])
def test_claude_ndjson_arrays_preserve_structured_quota_evidence(tmp_path, prefix):
    report = {"type": "result", "usage_report": {"rate_limits": {"limits": [
        {"kind": "weekly_all", "percent": 30, "resets_at": "2026-11-14T00:00:00Z"},
    ]}}}
    raw = prefix + json.dumps([{"type": "system"}]) + "\n" + prefix + json.dumps([report])
    applied = Router(project=tmp_path).usage_ingest("claude", raw, now="2026-11-08T17:00:00Z")["usage"]
    assert applied["weekly_7d"]["used_pct"] == 30
    assert applied["weekly_7d"]["reset_at"] == "2026-11-14T00:00:00Z"


def test_claude_wrapped_usage_text_without_report_preserves_real_windows(tmp_path):
    result = {
        "type": "result", "local_command": "usage", "is_error": False,
        "result": "Current session: 45% used\n" + "\n".join(CLAUDE_USAGE_TIP_LINES),
    }
    applied = Router(project=tmp_path).usage_ingest("claude", json.dumps(result), now="2026-11-08T17:00:00Z")["usage"]
    assert applied["session_5h"]["used_pct"] == 45
    assert applied["weekly_7d"]["used_pct"] is None


@pytest.mark.parametrize("kind", ["arbitrary-result", "null-report", "contributor-tips"])
def test_claude_wrapped_text_requires_usage_command_and_no_null_report(tmp_path, kind):
    result = {"type": "result", "local_command": "usage", "is_error": False, "result": "Current session: 45% used"}
    if kind == "arbitrary-result":
        result.pop("local_command")
    elif kind == "null-report":
        result["usage_report"] = {"rate_limits": None}
    else:
        result["result"] = "\n".join(CLAUDE_USAGE_TIP_LINES)
    with pytest.raises(AgRouteError):
        Router(project=tmp_path).usage_ingest("claude", json.dumps(result), now="2026-11-08T17:00:00Z")


def test_claude_generic_error_does_not_ingest_as_availability(tmp_path):
    failure = {"type": "result", "is_error": True, "result": "Unable to read subscription quota metadata."}
    router = Router(project=tmp_path)
    with pytest.raises(AgRouteError):
        router.usage_ingest("claude", json.dumps(failure), now="2026-11-08T17:00:00Z")
    state = router.usage_show("claude", now="2026-11-08T17:00:00Z")["agents"]["claude"]
    assert state["availability"].get("status") != "rejected" and state["updated_at"] is None


@pytest.mark.parametrize("after_tips", [False, True])
def test_claude_weekly_limit_with_last_7d_is_a_real_quota_line(tmp_path, after_tips):
    text = "Weekly limit (last 7d): 30% used"
    if after_tips:
        text = "\n".join(CLAUDE_USAGE_TIP_LINES) + "\n" + text
    applied = Router(project=tmp_path).usage_ingest("claude", text, now="2026-11-08T17:00:00Z")["usage"]
    assert applied["weekly_7d"]["used_pct"] == 30
    assert not applied["tiers"]


@pytest.mark.parametrize("with_heading", [False, True])
def test_claude_weekly_percentage_advice_is_not_quota(tmp_path, with_heading):
    text = "Weekly usage by 87% in long sessions"
    if with_heading:
        text = "What's contributing to your usage?\nLast 7d \u00b7 10 requests\n" + text
    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        Router(project=tmp_path).usage_ingest("claude", text, now="2026-11-08T17:00:00Z")


@pytest.mark.parametrize("layout", ["array", "ndjson"])
def test_claude_quota_before_generic_terminal_error_is_not_a_valid_patch(layout):
    from agroute.usage import parse_native_usage

    events = [
        {"type": "result", "usage_report": {"rate_limits": {"limits": [
            {"kind": "weekly_all", "percent": 14},
        ]}}},
        {"type": "result", "is_error": True, "result": "Unable to read subscription quota metadata."},
    ]
    raw = json.dumps(events) if layout == "array" else "\n".join(map(json.dumps, events))
    with pytest.raises(AgRouteError, match="Unable to read subscription quota metadata"):
        parse_native_usage("claude", raw)


@pytest.mark.parametrize("readonly", ["state", "project"])
@pytest.mark.parametrize("boundary", ["read_store", "usage_show", "cli"])
@pytest.mark.parametrize("recovery", [False, True], ids=["ordinary-read", "passive-recovery"])
def test_usage_reads_succeed_with_readonly_directories(tmp_path, monkeypatch, capsys, readonly, boundary, recovery):
    from pathlib import Path

    from agroute.cli import main
    from agroute.usage import apply_usage_patch, read_store

    project = tmp_path / "project"
    project.mkdir()
    state_dir = tmp_path / "state"
    router = Router(project=project, state_directory=state_dir)
    router.usage_set("claude", weekly_used_pct=14, now="2026-11-09T12:00:00Z")
    if recovery:
        apply_usage_patch(router.config, "claude", {"availability": {
            "used_pct": None, "reset_at": None,
            "status": "rejected", "error": "Payment is past due", "event_id": "old-refusal",
            "observed_at": "2026-11-09T12:10:00Z",
        }}, now="2026-11-09T12:10:00Z")
        monkeypatch.setattr("agroute.usage._discover_claude_live_patch", lambda now=None: {"weekly_7d": {
            "used_pct": 15, "reset_at": None,
            "observed_at": "2026-11-09T12:20:00Z", "measured_at": "2026-11-09T12:20:00Z",
        }})
    original_store = (state_dir / "usage.json").read_bytes()
    directory = state_dir if readonly == "state" else project
    paths = [directory, *directory.rglob("*")]
    modes = {p: p.stat().st_mode & 0o777 for p in paths}
    denied = []
    original_open = Path.open

    def readonly_open(path, mode="r", *args, **kwargs):
        # Enforce the same permissions even when the test runner has root privileges.
        if path.is_relative_to(directory) and any(flag in mode for flag in "wax+"):
            denied.append(path)
            raise PermissionError("read-only test directory")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", readonly_open)
    monkeypatch.chdir(project)
    try:
        for path in paths:
            path.chmod(0o555 if path.is_dir() else 0o444)
        if boundary == "read_store":
            snapshot = read_store(router.config)["agents"]["claude"]
        elif boundary == "usage_show":
            snapshot = router.usage_show("claude", now="2026-11-09T12:20:00Z")["agents"]["claude"]
        else:
            assert main(["usage", "show", "--agent", "claude", "--state-dir", str(state_dir),
                         "--now", "2026-11-09T12:20:00Z", "--json"]) == 0
            snapshot = json.loads(capsys.readouterr().out)["agents"]["claude"]
        assert snapshot["weekly_7d"]["used_pct"] == (15 if recovery else 14)
        assert snapshot["availability"].get("status") != "rejected"
        if recovery:
            assert "old-refusal" in snapshot["availability"]["superseded_events"]
        else:
            assert not denied, "an ordinary read must never attempt a write lock"
        assert (state_dir / "usage.json").read_bytes() == original_store
    finally:
        for path in paths:
            path.chmod(modes[path])


@pytest.mark.parametrize("error_type", [OSError, PermissionError])
def test_passive_recovery_write_failure_returns_in_memory_snapshot(tmp_path, monkeypatch, error_type):
    from agroute.usage import apply_usage_patch, read_store

    router = Router(project=tmp_path)
    apply_usage_patch(router.config, "claude", {"availability": {
        "used_pct": None, "reset_at": None, "status": "rejected", "error": "Payment is past due",
        "event_id": "old-refusal", "observed_at": "2026-11-09T12:10:00Z",
    }}, now="2026-11-09T12:10:00Z")
    monkeypatch.setattr("agroute.usage._discover_claude_live_patch", lambda now=None: {"weekly_7d": {
        "used_pct": 15, "reset_at": None, "observed_at": "2026-11-09T12:20:00Z",
    }})

    def fail_write(*args, **kwargs):
        raise error_type("cannot persist recovery")

    monkeypatch.setattr("agroute.usage.atomic_write", fail_write)
    state = read_store(router.config)["agents"]["claude"]
    assert state["weekly_7d"]["used_pct"] == 15
    assert state["availability"].get("status") != "rejected"
    assert "old-refusal" in state["availability"]["superseded_events"]
