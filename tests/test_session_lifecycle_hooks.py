"""Behavioral tests for conversation-scoped `owner_session` and cross-host plugin lifecycle hooks (#149)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from agroute import Router
from agroute.cli import main

textual = pytest.importorskip("textual", reason="the TUI dependency is not installed")
from agroute.tui import build_app  # noqa: E402
from textual.widgets import Static  # noqa: E402
from tui_helpers import settle  # noqa: E402


def _seed_repo(root: Path, name: str = "repo") -> tuple[Path, Path, Path]:
    repo = root / name
    git_dir = repo / ".git"
    hh_dir = git_dir / "howhard"
    hh_dir.mkdir(parents=True)
    state_dir = git_dir / "agroute"
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n'
        '[[agents.agy.cli_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n\n'
        '[agents.codex]\nplan = "plus-20"\n'
        "[agents.codex.credit]\nsession_5h_credit_usd = 10.0\nweekly_7d_credit_usd = 50.0\n"
        '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n\n'
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    return repo, hh_dir, state_dir


def _seed_usage(router: Router, now: str = "2026-11-30T10:00:00Z") -> None:
    for agent in ("agy", "codex", "claude"):
        router.usage_set(
            agent,
            session_used_pct=40.0 if agent == "codex" else 10.0,
            session_reset_at="2026-11-30T15:00:00Z",
            weekly_used_pct=10.0,
            weekly_reset_at="2026-12-06T00:00:00Z",
            now=now,
        )


def _run_hook(monkeypatch, capsys, argv: list[str], payload: object) -> tuple[int, dict]:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    rc = main(["hook", *argv])
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out) if out else {}


@pytest.mark.asyncio
async def test_owner_session_captured_consistently_across_native_and_cli_routes_and_continuations(
    tmp_path, monkeypatch
):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    for var in ("AGROUTE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)

    repo, _, state_dir = _seed_repo(tmp_path)
    router = Router(repo / "agroute.toml", project=repo, state_directory=state_dir, include_user_config=False)
    _seed_usage(router)

    # 1. Antigravity conversation env var applies consistently to BOTH native and CLI routes!
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-agy-alpha")
    p_native = router.plan(
        "agy",
        {"decision_id": "1" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="Native swarm worker",
        now="2026-11-30T10:01:00Z",
    )
    p_cli = router.plan(
        "agy",
        {"decision_id": "2" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="Cross-agent CLI worker",
        now="2026-11-30T10:01:05Z",
    )
    assert p_native["execution_mode"] == "native"
    assert p_cli["execution_mode"] == "cli"
    assert p_native["owner_session"] == {"host": "agy", "session_id": "conv-agy-alpha"}
    assert p_cli["owner_session"] == {"host": "agy", "session_id": "conv-agy-alpha"}

    # Switched continuation inherits `owner_session`.
    sw = router.close_route(
        p_native["route_id"],
        switched_to="agy/gemini-4-carbon-high",
        effort="high",
        now="2026-11-30T10:02:00Z",
    )
    r_cont = router.show_route(sw["continuation_route_id"], all_repos=False)
    assert r_cont["owner_session"] == {"host": "agy", "session_id": "conv-agy-alpha"}

    # 2. Codex `CODEX_THREAD_ID` and explicit `session_id` override.
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-codex-99")
    p_codex = router.plan(
        "codex",
        {"decision_id": "3" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        now="2026-11-30T10:03:00Z",
    )
    assert p_codex["owner_session"] == {"host": "codex", "session_id": "thread-codex-99"}

    p_override = router.plan(
        "claude",
        {"decision_id": "4" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        session_id="explicit-session-7",
        now="2026-11-30T10:03:05Z",
    )
    assert p_override["owner_session"] == {"host": "claude", "session_id": "explicit-session-7"}

    # 3. TUI `#route-detail` and modal render `session:` / `Owner session:`.
    snap = router.snapshot(all_repos=False, now="2026-11-30T10:04:00Z")
    app = build_app(lambda: snap, refresh_interval=60.0)
    async with app.run_test(size=(140, 28)) as pilot:
        await settle(app, pilot)
        detail = str(app.query_one("#route-detail", Static).render())
        assert "session: claude:explicit-session-7" in detail
        await pilot.press("enter")
        await pilot.pause()
        modal_txt = "\n".join(str(s.render()) for s in app.screen.query(Static))
        assert "Owner session: claude:explicit-session-7" in modal_txt


def test_antigravity_stop_hook_isolates_conversations_inside_one_long_running_host(tmp_path, monkeypatch, capsys):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    for var in ("AGROUTE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)

    repo, hh_dir, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    # Conversation A plans both a native route and a CLI route (reserving 4.0 of 5.0 USD credit).
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-A")
    r_a_native = router.plan(
        "agy",
        {"decision_id": "a" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="Conv A native worker",
        now="2026-11-30T10:01:00Z",
    )
    r_a_cli = router.plan(
        "agy",
        {
            "format": "howhard-decision-v11",
            "decision_id": "b" * 64,
            "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high", "needed_credit_usd": 4.0},
        },
        prompt="Conv A CLI worker",
        now="2026-11-30T10:01:05Z",
    )

    # Conversation B (inside the SAME long-running `os.getpid()` host!) plans its own route.
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-B")
    r_b = router.plan(
        "agy",
        {"decision_id": "c" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="Conv B ongoing worker",
        now="2026-11-30T10:01:10Z",
    )

    assert router.snapshot(all_repos=False)["routed_count"] == 3
    assert (
        router.candidates("agy", include_agents=["codex"], now="2026-11-30T10:01:15Z")["candidates"][0][
            "credit_budget"
        ]["available_credit_usd"]
        == pytest.approx(1.0)
    )

    # 1. While background subagents/tasks are running (`fullyIdle == False`), Stop hook is a no-op!
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config"],
        {
            "conversationId": "conv-A",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
            "continuationActive": False,
        },
    )
    assert rc == 0 and resp == {}
    assert router.snapshot(all_repos=False)["routed_count"] == 3

    # 2. Normal completion (`NO_TOOL_CALL`, `fullyIdle == True`, `continuationActive == False`):
    # nudges Conv A once (`decision == "continue"`) without touching Conv B!
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config"],
        {
            "conversationId": "conv-A",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    assert rc == 0
    assert resp["decision"] == "continue"
    assert r_a_native["route_id"] in resp["reason"]
    assert r_a_cli["route_id"] in resp["reason"]
    assert r_b["route_id"] not in resp["reason"]
    assert router.snapshot(all_repos=False)["routed_count"] == 3

    # 3. User cancellation (`USER_CANCELED`, `fullyIdle == True`) ends a turn, not the conversation:
    # Conv A's routes stay open and keep their 4.0 USD credit reservation.
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-11-30T10:02:00Z"],
        {
            "conversationId": "conv-A",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "USER_CANCELED",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    assert rc == 0 and resp == {}
    assert router.snapshot(all_repos=False, now="2026-11-30T10:02:02Z")["routed_count"] == 3
    assert (
        router.candidates("agy", include_agents=["codex"], now="2026-11-30T10:02:02Z")["candidates"][0][
            "credit_budget"
        ]["available_credit_usd"]
        == pytest.approx(1.0)
    )

    # Ending the conversation marks Conv A's routes `stale` AND releases the unspent reservation,
    # while Conv B stays `routed`!
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["session-end", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-11-30T10:02:03Z"],
        {"conversationId": "conv-A", "workspacePaths": [str(repo)], "cwd": str(repo)},
    )
    assert rc == 0 and resp == {}

    snap = router.snapshot(all_repos=False, now="2026-11-30T10:02:05Z")
    assert snap["routed_count"] == 1
    by_id = {r["route_id"]: r for r in snap["routes"]}
    assert by_id[r_a_native["route_id"]]["route_status"] == "stale"
    assert by_id[r_a_cli["route_id"]]["route_status"] == "stale"
    assert by_id[r_b["route_id"]]["route_status"] == "routed"

    # Conv A's 4.0 USD reservation was released!
    assert (
        router.candidates("agy", include_agents=["codex"], now="2026-11-30T10:02:05Z")["candidates"][0][
            "credit_budget"
        ]["available_credit_usd"]
        == pytest.approx(5.0)
    )

    # 4. If Conv A is resumed later and records `howhard observe`, `stale` cleanly upgrades to `done` / `clean`!
    (hh_dir / "outcomes.jsonl").write_text(
        json.dumps(
            {
                "id": "conv-a-resumed-obs",
                "decision_id": "a" * 64,
                "model": "agy/gemini-4-carbon-high",
                "effort": "high",
                "outcome": "clean",
                "observed_at": "2026-11-30T10:10:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert router.show_route(r_a_native["route_id"], all_repos=False)["route_status"] == "done"
    assert router.show_route(r_a_native["route_id"], all_repos=False)["outcome"] == "clean"


def test_claude_hooks_env_export_post_tool_backfill_multi_repo_stop_and_fail_open(tmp_path, monkeypatch, capsys):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    for var in ("AGROUTE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)

    repo1, _, _ = _seed_repo(tmp_path, "repo-one")
    repo2, _, _ = _seed_repo(tmp_path, "repo-two")
    router1 = Router(repo1 / "agroute.toml", project=repo1, include_user_config=False)
    router2 = Router(repo2 / "agroute.toml", project=repo2, include_user_config=False)
    _seed_usage(router1)
    _seed_usage(router2)

    # 1. `session-start` writes `AGROUTE_SESSION_ID` into `$CLAUDE_ENV_FILE`.
    env_file = tmp_path / "claude.env"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env_file))
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["session-start", "--host", "claude", "--no-user-config"],
        {"session_id": "claude-sess-77", "cwd": str(repo1)},
    )
    assert rc == 0 and resp == {}
    assert "AGROUTE_SESSION_ID=claude-sess-77" in env_file.read_text(encoding="utf-8")

    # 2. Route planned in an already-open session before `SessionStart` gets backfilled by `post-tool`!
    p1 = router1.plan(
        "claude",
        {"decision_id": "d" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        now="2026-11-30T10:01:00Z",
    )
    assert p1.get("owner_session") is None

    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "claude", "--config", str(repo1 / "agroute.toml"), "--no-user-config"],
        {
            "session_id": "claude-sess-77",
            "cwd": str(repo1),
            "tool_name": "Bash",
            "tool_input": {"command": "agr plan --host claude --decision /tmp/d.json --json"},
            "tool_response": {"stdout": json.dumps({"route_id": p1["route_id"]})},
        },
    )
    assert rc == 0 and resp == {}
    assert router1.show_route(p1["route_id"], all_repos=False)["owner_session"] == {
        "host": "claude",
        "session_id": "claude-sess-77",
    }

    # 3. Same Claude session also plans a route in `repo2` with `AGROUTE_SESSION_ID` set.
    monkeypatch.setenv("AGROUTE_SESSION_ID", "claude-sess-77")
    p2 = router2.plan(
        "claude",
        {"decision_id": "e" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        now="2026-11-30T10:02:00Z",
    )
    assert router1.snapshot(all_repos=True)["routed_count"] == 2

    # 4. `stop` with `stop_hook_active=False` blocks once, naming open routes from BOTH repositories!
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "claude", "--config", str(repo1 / "agroute.toml"), "--no-user-config"],
        {"session_id": "claude-sess-77", "stop_hook_active": False, "cwd": str(repo1)},
    )
    assert rc == 0
    assert resp["decision"] == "block"
    assert p1["route_id"] in resp["reason"]
    assert p2["route_id"] in resp["reason"]

    # 5. `session-end` marks open routes across BOTH repositories `stale`!
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["session-end", "--host", "claude", "--config", str(repo1 / "agroute.toml"), "--no-user-config"],
        {"session_id": "claude-sess-77", "reason": "prompt_input_exit", "cwd": str(repo1)},
    )
    assert rc == 0 and resp == {}
    snap_all = router1.snapshot(all_repos=True)
    assert snap_all["routed_count"] == 0
    by_id = {r["route_id"]: r for r in snap_all["routes"]}
    assert by_id[p1["route_id"]]["route_status"] == "stale"
    assert by_id[p2["route_id"]]["route_status"] == "stale"

    # 6. Malformed stdin on any hook fails open (`rc == 0`, `{}`).
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--no-user-config"],
        "not-valid-json{{{",
    )
    assert rc == 0 and resp == {}
