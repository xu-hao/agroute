"""Behavioral tests for unstarted Antigravity quota windows and per-bucket failure isolation (#141)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router
from agroute.cli import main as cli_main
from agroute.quota_history import read_quota_history

NOW = "2026-11-29T10:06:49Z"
LATER_FRESH = "2026-11-29T10:15:00Z"
AFTER_3P_USE = "2026-11-29T10:20:00Z"
REAL_3P_5H_RESET = "2026-11-29T15:20:00Z"
REAL_3P_WEEK_RESET = "2026-12-06T10:20:00Z"
AFTER_REAL_3P_5H_RESET = "2026-11-29T15:25:00Z"
PAST_REAL_RESET = "2026-11-29T09:00:00Z"

AGY_USAGE_RESPONSE = """\
Gemini Models          Weekly Limit Remaining     45%   2026-12-03T08:19:22Z
Gemini Models          Five Hour Limit Remaining  98%   2026-11-29T14:26:14Z
Claude and GPT models  Weekly Limit Remaining    100%   1970-01-01T00:00:00Z
Claude and GPT models  Five Hour Limit Remaining 100%   1970-01-01T00:00:00Z
"""


def _agy_command_envelope(
    *,
    response_text: str = AGY_USAGE_RESPONSE,
    gemini_weekly: dict | None = None,
    gemini_5h: dict | None = None,
    third_party_weekly: object = None,
    third_party_5h: object = None,
    include_command: bool = True,
) -> str:
    payload: dict = {
        "conversation_id": "",
        "status": "SUCCESS",
        "response": response_text,
    }
    if include_command:
        g_weekly = gemini_weekly or {
            "id": "gemini-weekly",
            "name": "Weekly Limit Remaining",
            "window": "weekly",
            "remaining_fraction": 0.45,
            "reset_time": "2026-12-03T08:19:22Z",
        }
        g_5h = gemini_5h or {
            "id": "gemini-5h",
            "name": "Five Hour Limit Remaining",
            "window": "5h",
            "remaining_fraction": 0.98,
            "reset_time": "2026-11-29T14:26:14Z",
        }
        tp_weekly = (
            {
                "id": "3p-weekly",
                "name": "Weekly Limit Remaining",
                "window": "weekly",
                "remaining_fraction": 1.0,
                "reset_time": "1970-01-01T00:00:00Z",
            }
            if third_party_weekly is None
            else third_party_weekly
        )
        tp_5h = (
            {
                "id": "3p-5h",
                "name": "Five Hour Limit Remaining",
                "window": "5h",
                "remaining_fraction": 1.0,
                "reset_time": "1970-01-01T00:00:00Z",
            }
            if third_party_5h is None
            else third_party_5h
        )
        payload["command"] = {
            "name": "usage",
            "data": {
                "description": "plan quotas",
                "groups": [
                    {"name": "Gemini Models", "buckets": [g_weekly, g_5h]},
                    {"name": "Claude and GPT models", "buckets": [tp_weekly, tp_5h]},
                ],
            },
        }
    return json.dumps(payload)


@pytest.mark.parametrize("table_first", [True, False])
def test_agy_history_matches_display_names_to_bucket_ids(tmp_path: Path, table_first: bool):
    router = Router(project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    table = _agy_command_envelope(include_command=False)
    groups = json.loads(_agy_command_envelope())["command"]["data"]["groups"]
    quota = {
        bucket["id"]: {key: bucket[key] for key in ("remaining_fraction", "reset_time")}
        for group in groups for bucket in group["buckets"]
    }
    status = json.dumps({"quota": quota})
    for minute in range(6):
        payload = table if (minute % 2 == 0) == table_first else status
        router.usage_ingest("agy", payload, now=f"2026-11-29T10:0{minute}:00Z")

    rows = read_quota_history(router.config, agent="agy", now=NOW)
    pools = ("Gemini Models", "Claude and GPT models") if table_first else ("gemini", "3p")
    assert len(rows) == 4
    assert {(r["pool"], r["window"]) for r in rows} == {
        (pool, window) for pool in pools for window in ("session_5h", "weekly_7d")
    }
    assert all(r["present"] and r["last_measured_at"] == "2026-11-29T10:05:00Z" for r in rows)


def test_agy_history_only_matches_known_argon_pair(tmp_path: Path):
    router = Router(project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    table = _agy_command_envelope(response_text=(
        f"Gemini 4 Argon Weekly Limit Used 60% {REAL_3P_WEEK_RESET}\n"
        f"Gemini 4 Argon Preview Weekly Limit Used 65% {REAL_3P_WEEK_RESET}"
    ), include_command=False)
    quota = {
        "gemini-argon-wtu-weekly": {"used_pct": 60, "reset_time": REAL_3P_WEEK_RESET},
        "Gemini 4 Argon Preview-weekly": {"used_pct": 65, "reset_time": REAL_3P_WEEK_RESET},
    }
    router.usage_ingest("agy", table, now=NOW)
    router.usage_ingest("agy", json.dumps({"quota": quota}), now=LATER_FRESH)
    quota["gemini-argon-wtu-weekly"]["used_pct"] = 61
    router.usage_ingest("agy", json.dumps({"quota": quota}), now=AFTER_3P_USE)
    rows = read_quota_history(router.config, agent="agy", now=AFTER_3P_USE)
    assert [(r["pool"], r["used_pct"], r["last_measured_at"]) for r in rows] == [
        ("Gemini 4 Argon", 60, LATER_FRESH),
        ("Gemini 4 Argon Preview", 65, AFTER_3P_USE),
        ("gemini-argon-wtu", 61, AFTER_3P_USE),
    ]


def _setup_agy_probe_fixture(tmp_path: Path, initial_output: str, *, exit_code: int = 0):
    output_file = tmp_path / "agy-probe-output.txt"
    exit_file = tmp_path / "agy-probe-exit.txt"
    calls_file = tmp_path / "agy-probe-calls.txt"
    output_file.write_text(initial_output, encoding="utf-8")
    exit_file.write_text(str(exit_code), encoding="utf-8")
    calls_file.write_text("0", encoding="utf-8")

    probe_script = tmp_path / "fake_agy_probe.py"
    probe_script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        f"calls = Path({str(calls_file)!r})\n"
        "calls.write_text(str(int(calls.read_text()) + 1), encoding='utf-8')\n"
        f"out = Path({str(output_file)!r}).read_text(encoding='utf-8')\n"
        "if out:\n"
        "    sys.stdout.write(out)\n"
        f"sys.exit(int(Path({str(exit_file)!r}).read_text(encoding='utf-8')))\n",
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        "[agents.agy]\n"
        f"usage_probe_cmd = {json.dumps([sys.executable, str(probe_script)])}\n"
        "native_candidates = [\n"
        '  { model = "gemini-4-carbon-high", effort = "high" },\n'
        '  { model = "gemini-3.8-flash-low", effort = "low" },\n'
        '  { model = "claude-opus-5-5-medium", effort = "medium" },\n'
        '  { model = "gpt-oss-120b-medium", effort = "medium" },\n'
        "]\n"
        "cli_candidates = [\n"
        '  { model = "gemini-4-carbon-high", effort = "high" },\n'
        '  { model = "gemini-3.8-flash-low", effort = "low" },\n'
        '  { model = "claude-opus-5-5-medium", effort = "medium" },\n'
        '  { model = "gpt-oss-120b-medium", effort = "medium" },\n'
        "]\n",
        encoding="utf-8",
    )
    router = trusted_router(cfg, project=tmp_path, state_directory=state_dir, include_user_config=False)
    return router, cfg, state_dir, output_file, exit_file, calls_file


@pytest.mark.parametrize("include_command", [True, False], ids=["json-command-and-response", "json-response-text-only"])
def test_unstarted_epoch_tiers_keep_gemini_and_3p_routes_eligible_without_incident(
    tmp_path: Path, capsys, include_command: bool
):
    fixture_payload = _agy_command_envelope(include_command=include_command)
    router, cfg, state_dir, output_file, _, calls_file = _setup_agy_probe_fixture(tmp_path, fixture_payload)

    rc = cli_main(
        [
            "candidates",
            "--host",
            "agy",
            "--include-agents",
            "agy",
            "--config",
            str(cfg),
            "--state-dir",
            str(state_dir),
            "--no-user-config",
            "--now",
            NOW,
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    envelope = json.loads(out)
    admitted = {c["model"] for c in envelope["candidates"]}
    assert admitted == {
        "agy/gemini-4-carbon-high",
        "agy/gemini-3.8-flash-low",
        "agy/claude-opus-5-5-medium",
        "agy/gpt-oss-120b-medium",
    }
    assert envelope["excluded"] == []
    assert not any("incident" in w or "failed" in w for w in envelope["warnings"])
    assert int(calls_file.read_text(encoding="utf-8")) == 1

    shown = router.usage_show("agy", now=LATER_FRESH)["agents"]["agy"]
    assert shown["probe"].get("succeeded_at") == NOW
    assert shown["probe"].get("failed_at") is None
    assert shown["tiers"]["gemini-weekly"]["used_pct"] == pytest.approx(55.0)
    assert shown["tiers"]["gemini-5h"]["used_pct"] == pytest.approx(2.0)

    for tier_key in ("3p-5h", "3p-weekly"):
        tier_win = shown["tiers"][tier_key]
        assert tier_win["used_pct"] == pytest.approx(0.0)
        assert tier_win["reset_at"] is None
        assert tier_win["status"] == "not_started"
        assert tier_win["observed_at"] == NOW

    # Still fresh at LATER_FRESH (+8m < 1800s): judged by observation time, so no re-probe needed.
    res_cached = router.candidates("agy", include_agents=["agy"], now=LATER_FRESH)
    assert len(res_cached["candidates"]) == 4
    assert int(calls_file.read_text(encoding="utf-8")) == 1

    # Once first use starts the 3p window with a real reset_at, ordinary reporting & expiry apply.
    started_response = (
        "Gemini Models          Weekly Limit Remaining     45%   2026-12-03T08:19:22Z\n"
        "Gemini Models          Five Hour Limit Remaining  98%   2026-11-29T14:26:14Z\n"
        f"Claude and GPT models  Weekly Limit Remaining     95%   {REAL_3P_WEEK_RESET}\n"
        f"Claude and GPT models  Five Hour Limit Remaining   2%   {REAL_3P_5H_RESET}\n"
    )
    output_file.write_text(
        _agy_command_envelope(
            response_text=started_response,
            third_party_weekly={
                "id": "3p-weekly",
                "window": "weekly",
                "remaining_fraction": 0.95,
                "reset_time": REAL_3P_WEEK_RESET,
            },
            third_party_5h={
                "id": "3p-5h",
                "window": "5h",
                "remaining_fraction": 0.02,
                "reset_time": REAL_3P_5H_RESET,
            },
            include_command=include_command,
        ),
        encoding="utf-8",
    )
    router.usage_probe("agy", now=AFTER_3P_USE)
    after_use = router.usage_show("agy", now=AFTER_3P_USE)["agents"]["agy"]
    assert after_use["tiers"]["3p-5h"]["status"] == "reported"
    assert after_use["tiers"]["3p-5h"]["reset_at"] == REAL_3P_5H_RESET
    assert after_use["tiers"]["3p-5h"]["used_pct"] == pytest.approx(98.0)

    cands_blocked_3p = router.candidates("agy", include_agents=["agy"], now=AFTER_3P_USE)
    assert {c["model"] for c in cands_blocked_3p["candidates"]} == {
        "agy/gemini-4-carbon-high",
        "agy/gemini-3.8-flash-low",
    }

    # At/after REAL_3P_5H_RESET, usage_show expires 3p-5h automatically via ordinary expiry rules.
    expired_view = router.usage_show("agy", now=AFTER_REAL_3P_5H_RESET)["agents"]["agy"]
    assert "3p-5h" not in expired_view["tiers"]


@pytest.mark.parametrize(
    "scenario",
    ["malformed-response-rows", "malformed-command-buckets", "epoch-below-100-remaining"],
)
def test_unusable_3p_bucket_excludes_only_3p_routes_without_agent_incident(
    tmp_path: Path, capsys, scenario: str
):
    if scenario == "malformed-response-rows":
        bad_response = (
            "Gemini Models          Weekly Limit Remaining     45%   2026-12-03T08:19:22Z\n"
            "Gemini Models          Five Hour Limit Remaining  98%   2026-11-29T14:26:14Z\n"
            "Claude and GPT models  Weekly Limit Remaining    ???   not-a-timestamp\n"
            "Claude and GPT models  Five Hour Limit Remaining CORRUPT_ROW\n"
        )
        payload = _agy_command_envelope(response_text=bad_response, include_command=False)
    elif scenario == "malformed-command-buckets":
        payload = _agy_command_envelope(
            third_party_weekly={
                "id": "3p-weekly",
                "window": "weekly",
                "remaining_fraction": "not-a-float",
                "reset_time": "not-a-timestamp",
            },
            third_party_5h={
                "id": "3p-5h",
                "window": "5h",
                "remaining_fraction": 2.5,
                "reset_time": "1970-01-01T00:00:00Z",
            },
            include_command=True,
        )
    else:
        inconsistent_response = (
            "Gemini Models          Weekly Limit Remaining     45%   2026-12-03T08:19:22Z\n"
            "Gemini Models          Five Hour Limit Remaining  98%   2026-11-29T14:26:14Z\n"
            "Claude and GPT models  Weekly Limit Remaining     80%   1970-01-01T00:00:00Z\n"
            "Claude and GPT models  Five Hour Limit Remaining  80%   1970-01-01T00:00:00Z\n"
        )
        payload = _agy_command_envelope(
            response_text=inconsistent_response,
            third_party_weekly={
                "id": "3p-weekly",
                "window": "weekly",
                "remaining_fraction": 0.80,
                "reset_time": "1970-01-01T00:00:00Z",
            },
            third_party_5h={
                "id": "3p-5h",
                "window": "5h",
                "remaining_fraction": 0.80,
                "reset_time": "1970-01-01T00:00:00Z",
            },
            include_command=True,
        )

    router, cfg, state_dir, _, _, calls_file = _setup_agy_probe_fixture(tmp_path, payload)

    rc = cli_main(
        [
            "candidates",
            "--host",
            "agy",
            "--include-agents",
            "agy",
            "--config",
            str(cfg),
            "--state-dir",
            str(state_dir),
            "--no-user-config",
            "--now",
            NOW,
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    envelope = json.loads(out)

    admitted = {c["model"] for c in envelope["candidates"]}
    assert admitted == {
        "agy/gemini-4-carbon-high",
        "agy/gemini-3.8-flash-low",
    }

    excluded_by_model = {e["model"]: e["reason"] for e in envelope["excluded"]}
    assert set(excluded_by_model) == {"claude-opus-5-5-medium", "gpt-oss-120b-medium"}
    for reason in excluded_by_model.values():
        assert "3p" in reason
        assert "incident" not in reason

    assert not any("infrastructure incident" in w for w in envelope["warnings"])
    assert int(calls_file.read_text(encoding="utf-8")) == 1

    shown = router.usage_show("agy", now=NOW)["agents"]["agy"]
    assert shown["probe"].get("succeeded_at") == NOW
    assert shown["probe"].get("failed_at") is None
    assert shown["eligible_as_target"] is True
    assert shown["models"]["gemini-4-carbon-high"]["eligible"] is True
    assert shown["models"]["claude-opus-5-5-medium"]["eligible"] is False
    assert "3p" in (shown["models"]["claude-opus-5-5-medium"]["exclusion_reason"] or "")


def test_real_past_reset_expires_only_its_bucket_while_auth_and_command_failures_exclude_whole_agent(
    tmp_path: Path, monkeypatch
):
    # 1. A real (non-epoch) past reset_at on 3p—even with 100% remaining—is NOT "not_started":
    #    it expires its own 3p bucket while keeping fresh Gemini routes eligible.
    past_3p_response = (
        "Gemini Models          Weekly Limit Remaining     45%   2026-12-03T08:19:22Z\n"
        "Gemini Models          Five Hour Limit Remaining  98%   2026-11-29T14:26:14Z\n"
        f"Claude and GPT models  Weekly Limit Remaining    100%   {PAST_REAL_RESET}\n"
        f"Claude and GPT models  Five Hour Limit Remaining 100%   {PAST_REAL_RESET}\n"
    )
    past_3p_payload = _agy_command_envelope(
        response_text=past_3p_response,
        third_party_weekly={
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": PAST_REAL_RESET,
        },
        third_party_5h={
            "id": "3p-5h",
            "window": "5h",
            "remaining_fraction": 1.0,
            "reset_time": PAST_REAL_RESET,
        },
    )
    router, _, _, output_file, exit_file, _ = _setup_agy_probe_fixture(tmp_path, past_3p_payload)

    res_past_3p = router.candidates("agy", include_agents=["agy"], now=NOW)
    assert {c["model"] for c in res_past_3p["candidates"]} == {
        "agy/gemini-4-carbon-high",
        "agy/gemini-3.8-flash-low",
    }
    excluded_past = {e["model"]: e["reason"] for e in res_past_3p["excluded"]}
    assert set(excluded_past) == {"claude-opus-5-5-medium", "gpt-oss-120b-medium"}
    for reason in excluded_past.values():
        assert "3p" in reason and "expired" in reason and PAST_REAL_RESET in reason
    assert not any("infrastructure incident" in w for w in res_past_3p["warnings"])

    # 2. A stale 3p bucket (omitted by a later partial report after staleness window) blocks only 3p.
    router.usage_clear("agy")
    router.usage_set(
        "agy",
        tier="3p-5h",
        tier_used_pct=10.0,
        tier_reset_at="2026-11-29T14:00:00Z",
        now="2026-11-29T09:00:00Z",
    )
    router.usage_set(
        "agy",
        tier="3p-weekly",
        tier_used_pct=10.0,
        tier_reset_at="2026-12-03T08:19:22Z",
        now="2026-11-29T09:00:00Z",
    )
    partial_gemini_only = json.dumps(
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
                                    "remaining_fraction": 0.45,
                                    "reset_time": "2026-12-03T08:19:22Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.98,
                                    "reset_time": "2026-11-29T14:26:14Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [{"id": "3p-weekly", "window": "weekly"}],
                        },
                    ]
                },
            },
        }
    )
    output_file.write_text(partial_gemini_only, encoding="utf-8")
    res_stale_3p = router.candidates("agy", include_agents=["agy"], now=NOW)
    assert {c["model"] for c in res_stale_3p["candidates"]} == {
        "agy/gemini-4-carbon-high",
        "agy/gemini-3.8-flash-low",
    }
    excluded_stale = {e["model"]: e["reason"] for e in res_stale_3p["excluded"]}
    assert set(excluded_stale) == {"claude-opus-5-5-medium", "gpt-oss-120b-medium"}
    for reason in excluded_stale.values():
        assert "3p" in reason and "stale" in reason

    # 3. Command failure (non-zero exit with no output) excludes the whole agent.
    router.usage_clear("agy")
    output_file.write_text("", encoding="utf-8")
    exit_file.write_text("1", encoding="utf-8")
    with pytest.raises(AgRouteError) as exc_cmd:
        router.candidates("agy", include_agents=["agy"], now=NOW)
    assert exc_cmd.value.details["candidates"] == []
    assert exc_cmd.value.details["excluded"][0]["agent"] == "agy"
    assert exc_cmd.value.details["excluded"][0]["model"] is None
    assert "exited with status 1" in exc_cmd.value.details["excluded"][0]["reason"]

    # 4. Authentication failure excludes the whole agent in a single attempt.
    router.usage_clear("agy")
    output_file.write_text("Not logged in. Please run /login", encoding="utf-8")
    exit_file.write_text("0", encoding="utf-8")
    with pytest.raises(AgRouteError) as exc_auth:
        router.candidates("agy", include_agents=["agy"], now=NOW)
    assert exc_auth.value.details["candidates"] == []
    assert exc_auth.value.details["excluded"][0]["agent"] == "agy"
    assert exc_auth.value.details["excluded"][0]["model"] is None
    assert "authentication unavailable" in exc_auth.value.details["excluded"][0]["reason"]


# -- #270: the third-party quota refusal an Antigravity worker ends with ----------------------

THIRD_PARTY_REFUSAL = (
    "Third-party quota reached. Please switch to Gemini models or upgrade your subscription to "
    "increase your limits. Resets in 148h30m35s."
)
REFUSAL_RESET = "2026-12-05T14:37:24Z"  # NOW + 148h30m35s
GEMINI = {"agy/gemini-4-carbon-high", "agy/gemini-3.8-flash-low"}
THIRD_PARTY = {"agy/claude-opus-5-5-medium", "agy/gpt-oss-120b-medium"}


def _refusal_event(status: str = "ERROR", error: str = THIRD_PARTY_REFUSAL) -> str:
    return json.dumps({"event": "result", "result": {"status": status, "error": error}})


def _models(router, now: str) -> set[str]:
    return {c["model"] for c in router.candidates("claude", include_agents=["agy"], now=now)["candidates"]}


@pytest.mark.parametrize(
    "reported",
    [
        f"error: {THIRD_PARTY_REFUSAL}",
        "AGY_ERROR: " + json.dumps({"short_error": f"RESOURCE_EXHAUSTED (code 429): {THIRD_PARTY_REFUSAL}"}),
        _refusal_event(),
        f"HTTP 429: {THIRD_PARTY_REFUSAL}",
        "\n".join([json.dumps({"event": "init"}), f"error: {THIRD_PARTY_REFUSAL}", _refusal_event()]),
        f"RESOURCE_EXHAUSTED (code 429): {THIRD_PARTY_REFUSAL}",
        json.dumps({"short_error": f"RESOURCE_EXHAUSTED (code 429): {THIRD_PARTY_REFUSAL}"}, indent=2),
        _refusal_event(status="SUCCESS", error="") + "\n" + _refusal_event(),
    ],
    ids=[
        "error-line", "agy-error-json", "stream-result", "http-429-text", "interleaved-log",
        "bare-short-error", "error-json-without-prefix", "refusal-after-a-success",
    ],
)
def test_third_party_refusal_blocks_only_third_party_models_until_the_reset(tmp_path, capsys, reported):
    router, cfg, state_dir, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    assert _models(router, NOW) == GEMINI | THIRD_PARTY
    capsys.readouterr()
    assert cli_main([
        "usage", "ingest", "--agent", "agy", "--text", reported, "--config", str(cfg),
        "--state-dir", str(state_dir), "--no-user-config", "--now", NOW, "--json",
    ]) == 0
    usage = json.loads(capsys.readouterr().out)["usage"]
    assert usage["tiers"]["3p-weekly"]["status"] == "rejected"
    assert usage["tiers"]["3p-weekly"]["reset_at"] == REFUSAL_RESET
    assert usage["rate_limited"] is False
    assert _models(router, "2026-11-29T10:07:00Z") == GEMINI
    assert THIRD_PARTY <= _models(router, "2026-12-05T14:40:00Z")


def test_third_party_refusal_with_a_short_reset_marks_the_five_hour_window(tmp_path):
    router, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    router.usage_probe("agy", now=NOW)
    text = "error: Third-party quota reached. Resets in 42m5s."
    tiers = router.usage_ingest("agy", text, now=NOW)["usage"]["tiers"]
    assert (tiers["3p-5h"]["status"], tiers["3p-5h"]["reset_at"]) == ("rejected", "2026-11-29T10:48:54Z")
    assert tiers["3p-weekly"].get("status") != "rejected"


def test_third_party_refusal_honors_an_explicit_tier(tmp_path):
    router, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    router.usage_probe("agy", now=NOW)
    tiers = router.usage_ingest("agy", _refusal_event(), tier="opus", now=NOW)["usage"]["tiers"]
    assert (tiers["opus"]["status"], tiers["opus"]["reset_at"]) == ("rejected", REFUSAL_RESET)
    assert tiers["3p-weekly"].get("status") != "rejected"


@pytest.mark.parametrize(
    "quoted",
    [
        json.dumps({"event": "message", "message": {"role": "assistant", "content": THIRD_PARTY_REFUSAL}}),
        _refusal_event(status="SUCCESS"),
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": THIRD_PARTY_REFUSAL}}),
        f'error: the test failed because the log says "{THIRD_PARTY_REFUSAL}"',
        "Third-party quota reached is the message the parser must match. Resets in 3h.",
        _refusal_event(error=f'the log says "{THIRD_PARTY_REFUSAL}"'),
    ],
)
def test_refusal_text_in_worker_output_is_not_a_refusal(tmp_path, quoted):
    router, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    with pytest.raises(AgRouteError, match="no recognizable native usage"):
        router.usage_ingest("agy", quoted, now=NOW)


def test_general_rate_limit_beside_a_third_party_refusal_still_blocks_the_agent(tmp_path):
    router, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    router.usage_probe("agy", now=NOW)
    text = f"HTTP 429: Gemini quota exceeded resets 2026-11-29T12:00:00Z\nHTTP 429: {THIRD_PARTY_REFUSAL}"
    usage = router.usage_ingest("agy", text, now=NOW)["usage"]
    assert (usage["rate_limited"], usage["cooldown_until"]) == (True, "2026-11-29T12:00:00Z")
    assert usage["tiers"]["3p-weekly"]["reset_at"] == REFUSAL_RESET
    with pytest.raises(AgRouteError):
        _models(router, "2026-11-29T10:07:00Z")


@pytest.mark.parametrize("refusal", [_refusal_event(), f"HTTP 429: {THIRD_PARTY_REFUSAL}"])
def test_later_successful_turn_supersedes_a_third_party_refusal(tmp_path, refusal):
    router, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    router.usage_probe("agy", now=NOW)
    quota = json.dumps({"rate_limits": {"rate_limited": False}})
    router.usage_ingest("agy", "\n".join([refusal, _refusal_event("SUCCESS", ""), quota]), now=NOW)
    assert _models(router, NOW) == GEMINI | THIRD_PARTY


@pytest.mark.parametrize(
    ("left", "tier", "reset_at"),
    [
        ("148h 30m 35s", "3p-weekly", REFUSAL_RESET),
        ("6d4h30m35s", "3p-weekly", REFUSAL_RESET),
        ("12.5s", "3p-5h", "2026-11-29T10:07:01.500000Z"),
        ("500ms", "3p-5h", "2026-11-29T10:06:49.500000Z"),
        ("99999999999h", "3p-weekly", None),
        ("99999999h", "3p-weekly", None),
        ("9" * 5000 + "s", "3p-weekly", None),
    ],
    ids=["spaces", "days", "fraction", "milliseconds", "too-long", "past-the-last-date", "too-many-digits"],
)
def test_third_party_refusal_reads_the_time_left(tmp_path, left, tier, reset_at):
    router, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    tiers = router.usage_ingest("agy", f"error: Third-party quota reached. Resets in {left}.", now=NOW)["usage"]["tiers"]
    assert {name: (win["status"], win["reset_at"]) for name, win in tiers.items()} == {tier: ("rejected", reset_at)}


def test_third_party_refusal_with_no_time_left_does_not_keep_models_blocked(tmp_path):
    router, *_ = _setup_agy_probe_fixture(tmp_path, _agy_command_envelope())
    router.usage_probe("agy", now=NOW)
    router.usage_ingest("agy", "error: Third-party quota reached. Resets in 0s.", now="2026-11-29T10:07:00Z")
    assert _models(router, "2026-11-29T10:08:00Z") == GEMINI | THIRD_PARTY
