"""Behavioral tests for active worker liveness (`routed_count`) and hook safety (#153)."""

from __future__ import annotations

from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import pytest

from agroute import Router
from agroute.cli import main

textual = pytest.importorskip("textual", reason="the TUI dependency is not installed")
from agroute.tui import build_app  # noqa: E402
from textual.widgets import DataTable, Static  # noqa: E402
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
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n'
        '[[agents.agy.native_candidates]]\nmodel = "pro"\neffort = "standard"\n'
        '[[agents.agy.cli_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n\n'
        '[agents.codex]\nplan = "plus-20"\n'
        '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n\n'
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    return repo, hh_dir, state_dir


def _seed_usage(router: Router, now: str = "2026-12-01T00:00:00Z") -> None:
    for agent in ("agy", "codex", "claude"):
        router.usage_set(
            agent,
            session_used_pct=10.0,
            session_reset_at="2026-12-01T05:00:00Z",
            weekly_used_pct=10.0,
            weekly_reset_at="2026-12-07T00:00:00Z",
            now=now,
        )


def _run_hook(monkeypatch, capsys, argv: list[str], payload: object) -> tuple[int, dict]:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    rc = main(["hook", *argv])
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out) if out else {}


def test_agr_exec_records_direct_subprocess_lifecycle_and_resume(tmp_path, monkeypatch, capsys):
    from agroute.route_store import read_route_records

    repo, _, _ = _seed_repo(tmp_path)
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "exec-owner")
    router = Router(repo / "agroute.toml", project=repo, include_user_config=False)
    _seed_usage(router)
    plan = router.plan("agy", {
        "decision_id": "9" * 64,
        "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
    }, prompt="worker task", now="2026-12-01T00:01:00Z")
    rid = plan["route_id"]
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    codex = fake_bin / "codex"
    ready = tmp_path / "ready"
    codex.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\nimport json, sys, time\n"
        f"Path({str(ready)!r}).write_text(json.dumps(sys.argv[1:]))\ntime.sleep(2)\nprint('worker output')\n",
        encoding="utf-8",
    )
    codex.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = str(fake_bin) + os.pathsep + str(Path(sys.executable).parent) + os.pathsep + environment.get("PATH", "")
    proc = subprocess.Popen(plan["invocation"]["argv"], cwd=repo, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        while ready.exists() and router.show_route(rid, all_repos=False)["worker_alive"] is not True and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        # `agr exec` owns the worker's input channel: `codex exec` runs as `codex app-server` (#195).
        worker_argv = plan["invocation"]["worker_argv"]
        assert worker_argv[1] == "exec"
        assert json.loads(ready.read_text()) == ["app-server", "-c", "model_reasoning_effort=high"]
        running = router.show_route(rid, all_repos=False)
        assert running["worker_alive"] is True
        assert router.snapshot(all_repos=False)["routed_count"] == 1
        cli_flags = ["--config", str(repo / "agroute.toml"), "--no-user-config", "--json"]
        assert main(["list", *cli_flags]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert listed["routed_count"] == 1
        assert next(r for r in listed["routes"] if r["route_id"] == rid)["worker_alive"] is True
        assert main(["show", rid, *cli_flags]) == 0
        assert json.loads(capsys.readouterr().out)["worker_alive"] is True
        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, stderr
        assert stdout.strip() == "worker output"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)
    assert router.show_route(rid, all_repos=False)["route_status"] == "done"
    assert router.show_route(rid, all_repos=False)["outcome"] is None
    assert router.snapshot(all_repos=False)["routed_count"] == 0
    events = read_route_records(router.config.state_root)
    assert any(e.get("route_id") == rid and e.get("reason") == "cli_exit" and e.get("exit_code") == 0 for e in events)
    rc, nudge = _run_hook(monkeypatch, capsys, ["stop", "--host", "agy", "--config", str(repo / "agroute.toml"), "--no-user-config"],
                          {"conversationId": "exec-owner", "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"})
    assert rc == 0 and nudge.get("decision") == "continue"

    ready.unlink()
    out = tmp_path / "out" / "stdout"
    err = tmp_path / "out" / "stderr"
    resumed = subprocess.Popen([
        sys.executable, "-m", "agroute", "exec", "--config", str(repo / "agroute.toml"),
        "--no-user-config", rid, "--output-file", str(out), "--stderr-file", str(err),
        "--", sys.executable, "-c", "import time; time.sleep(2); print('turn two'); raise SystemExit(7)",
    ], cwd=repo, env=environment)
    try:
        deadline = time.monotonic() + 5
        while router.snapshot(all_repos=False)["routed_count"] != 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert router.snapshot(all_repos=False)["routed_count"] == 1
        assert resumed.wait(timeout=5) == 7
    finally:
        if resumed.poll() is None:
            resumed.kill()
            resumed.wait(timeout=5)
    assert out.read_text().strip() == "turn two"
    assert err.read_text() == ""
    assert router.snapshot(all_repos=False)["routed_count"] == 0
    events = [e for e in read_route_records(router.config.state_root) if e.get("route_id") == rid]
    assert [e.get("exit_code") for e in events if e.get("reason") == "cli_exit"] == [0, 7]
    monkeypatch.setenv("PATH", environment["PATH"])
    assert main(["exec", rid, "--config", str(repo / "agroute.toml"), "--no-user-config"]) == 0
    events = [e for e in read_route_records(router.config.state_root) if e.get("route_id") == rid]
    assert [e.get("exit_code") for e in events if e.get("reason") == "cli_exit"] == [0, 7, 0]
    count_before = len(events)
    assert main(["exec", rid, "--config", str(repo / "agroute.toml"), "--no-user-config",
                 "--", "missing-agroute-worker-binary"]) == 1
    assert main(["exec", rid, "--config", str(repo / "agroute.toml"), "--no-user-config",
                 "--", "agr", "exec", rid]) == 1
    assert len([e for e in read_route_records(router.config.state_root) if e.get("route_id") == rid]) == count_before
    assert main(["close", rid, "--config", str(repo / "agroute.toml"), "--no-user-config"]) == 0
    capsys.readouterr()
    assert main(["exec", rid, "--config", str(repo / "agroute.toml"), "--no-user-config"]) == 1
    assert main(["exec", "route-unknown", "--config", str(repo / "agroute.toml"), "--no-user-config"]) == 1


def test_native_subagent_post_tool_completion_events(tmp_path, monkeypatch, capsys):
    from agroute.route_store import read_route_records

    repo, _, _ = _seed_repo(tmp_path)
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    def plan(host, model, decision, when):
        return router.plan(host, {
            "decision_id": decision * 64,
            "chosen": {"model": f"{host}/{model}", "effort": "standard" if model == "pro" else "high"},
        }, prompt="native worker", session_id="owner-native", now=when)["route_id"]

    rid_agy = plan("agy", "pro", "a", "2026-12-01T00:01:00Z")
    payload = {
        "conversationId": "owner-native", "workspacePaths": [str(repo)], "cwd": str(repo),
        "toolCall": {"name": "invoke_subagent", "args": {}},
        "toolResult": '{"conversationId": "child-123"}',
    }
    hook_args = ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config"]
    assert _run_hook(monkeypatch, capsys, hook_args, payload)[0] == 0
    assert router.show_route(rid_agy, all_repos=False)["subagent_id"] == "child-123"
    payload["toolCall"] = {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": ["child-123"]}}
    assert _run_hook(monkeypatch, capsys, hook_args, payload)[0] == 0
    assert router.show_route(rid_agy, all_repos=False)["route_status"] == "done"

    rid_codex = plan("codex", "gpt-6.2-sol", "c", "2026-12-01T00:03:00Z")
    _run_hook(monkeypatch, capsys, ["post-tool", "--host", "codex", "--config", str(cfg), "--no-user-config"],
              {"thread_id": "owner-native", "cwd": str(repo), "tool_name": "close_agent", "tool_input": {}})
    assert router.show_route(rid_codex, all_repos=False)["route_status"] == "done"
    events = read_route_records(router.config.state_root)
    assert {(e.get("route_id"), e.get("reason")) for e in events if e.get("reason") in
            ("subagent_kill", "agent_close")} == {
                (rid_agy, "subagent_kill"), (rid_codex, "agent_close")}


def _clear_session_env(monkeypatch, tmp_path: Path | None = None) -> None:
    if tmp_path is not None:
        fake_home = tmp_path / "isolated-home"
        fake_home.mkdir(exist_ok=True)
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
        monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
        monkeypatch.setenv("XDG_STATE_HOME", str(fake_home / ".local" / "state"))
        monkeypatch.setenv("CODEX_HOME", str(fake_home / ".codex"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
    for var in (
        "AGROUTE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_SESSION_ID",
    ):
        monkeypatch.delenv(var, raising=False)


def test_post_tool_never_hijacks_owner_session_on_read_or_inspection_commands(tmp_path, monkeypatch, capsys):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    _clear_session_env(monkeypatch, tmp_path)

    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    # An unowned active route (e.g. planned before session env was present).
    p_unowned = router.plan(
        "agy",
        {
            "decision_id": "1" * 64,
            "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
            "cap_met": True,
            "needs_review": True,
        },
        prompt="Background repair worker",
        now="2026-12-01T00:10:00Z",
    )
    rid = p_unowned["route_id"]
    assert router.show_route(rid, all_repos=False).get("owner_session") is None

    # Another read-only conversation (`conv-reader`) runs `agr list`, `agr show`, and a Python inspection script.
    for cmd_line, stdout_obj in (
        ("agr list --limit 50 --json", {"routes": [{"route_id": rid}]}),
        (f"agr show {rid} --json", {"route_id": rid, "route_status": "review"}),
        (f"python3 -c 'print(\"{rid}\")' # inspect agr plan records", {"stdout": rid}),
    ):
        rc_agy, _ = _run_hook(
            monkeypatch,
            capsys,
            ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config"],
            {
                "conversationId": "conv-reader",
                "workspacePaths": [str(repo)],
                "cwd": str(repo),
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_line}},
                "toolResult": stdout_obj,
            },
        )
        assert rc_agy == 0
        rc_claude, _ = _run_hook(
            monkeypatch,
            capsys,
            ["post-tool", "--host", "claude", "--config", str(cfg), "--no-user-config"],
            {
                "session_id": "conv-reader-claude",
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": cmd_line},
                "tool_response": {"stdout": json.dumps(stdout_obj)},
            },
        )
        assert rc_claude == 0

    # Neither reader conversation hijacked `owner_session`!
    assert router.show_route(rid, all_repos=False).get("owner_session") is None

    # Reader conversation can end its turn (`fullyIdle == True`) without being blocked by `Stop`!
    rc_stop, resp_stop = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config"],
        {
            "conversationId": "conv-reader",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        },
    )
    assert rc_stop == 0 and resp_stop == {}

    # Meanwhile, `agr close <old> --switched-to ...` backfills ONLY the newly created continuation in stdout,
    # never attaching `owner_session` onto an unowned input argument if one was mentioned in `tool_input`.
    p_unowned_2 = router.plan(
        "claude",
        {"decision_id": "2" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        now="2026-12-01T00:11:00Z",
    )
    sw = router.close_route(
        p_unowned_2["route_id"],
        switched_to="claude/claude-opus-5-5",
        effort="high",
        now="2026-12-01T00:12:00Z",
    )
    cont_id = sw["continuation_route_id"]
    assert router.show_route(cont_id, all_repos=False).get("owner_session") is None

    rc_sw, _ = _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "claude", "--config", str(cfg), "--no-user-config"],
        {
            "session_id": "conv-real-owner",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {
                "command": (
                    f"agr close {p_unowned_2['route_id']} --switched-to claude/claude-opus-5-5 "
                    f"# unrelated ref {rid}"
                )
            },
            "tool_response": {"stdout": json.dumps(sw)},
        },
    )
    assert rc_sw == 0
    assert router.show_route(cont_id, all_repos=False)["owner_session"] == {
        "host": "claude",
        "session_id": "conv-real-owner",
    }
    assert router.show_route(rid, all_repos=False).get("owner_session") is None


def test_antigravity_stop_hook_requires_explicit_fully_idle_true_and_honors_execution_num(
    tmp_path, monkeypatch, capsys
):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    _clear_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-busy")

    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    planned = router.plan(
        "agy",
        {"decision_id": "3" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        role="impl-worker",
        now="2026-12-01T00:05:00Z",
    )

    # 1. `protojson` omits `fullyIdle` when `fullyIdle == false` (background tasks/subagents running):
    # `Stop` must treat omitted `fullyIdle` as non-idle and return `{}` without nudging or marking stale!
    rc, resp = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config"],
        {
            "conversationId": "conv-busy",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
        },
    )
    assert rc == 0 and resp == {}
    assert router.show_route(planned["route_id"], all_repos=False)["route_status"] == "routed"

    # 2. When `fullyIdle` is `True` and `executionNum >= 1` (already nudged once this turn, even if
    # `continuationActive` is omitted), `Stop` lets the turn end instead of looping forever, and the route stays open:
    # an idle coordinator is not evidence that its routes are abandoned.
    rc2, resp2 = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:06:00Z"],
        {
            "conversationId": "conv-busy",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "executionNum": 1,
        },
    )
    assert rc2 == 0 and resp2 == {}
    assert router.show_route(planned["route_id"], all_repos=False)["route_status"] == "routed"


@pytest.mark.asyncio
async def test_swarm_kill_and_subagent_kill_all_drop_routed_count_immediately_while_holding_calibration(
    tmp_path, monkeypatch, capsys
):
    # Verify root Antigravity `hooks.json` matches `run_command`, `swarm`, and `manage_subagents`.
    hooks_manifest = json.loads(
        (Path(__file__).resolve().parents[1] / "hooks.json").read_text(encoding="utf-8")
    )
    post_matchers = [
        entry["matcher"]
        for entry in hooks_manifest["agroute-lifecycle"]["PostToolUse"]
        if isinstance(entry, dict) and "matcher" in entry
    ]
    for tool in ("run_command", "swarm", "manage_subagents"):
        assert any(re.fullmatch(m, tool) for m in post_matchers), f"hooks.json PostToolUse must match {tool}"

    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    _clear_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-swarm-coord")

    repo, hh_dir, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set(
        "agy",
        tier="gemini-5h",
        tier_used_pct=10.0,
        tier_reset_at="2026-12-01T05:00:00Z",
        now="2026-12-01T00:00:00Z",
    )
    router.usage_set(
        "agy",
        tier="gemini-weekly",
        tier_used_pct=10.0,
        tier_reset_at="2026-12-07T00:00:00Z",
        now="2026-12-01T00:00:00Z",
    )

    # Plan 1: active swarm worker named after its route, renamed at `swarm add` time to `impl-alpha`.
    r_alpha = router.plan(
        "agy",
        {"decision_id": "a" * 64, "chosen": {"model": "agy/gemini-4-carbon-medium", "effort": "medium"}},
        prompt="Implement alpha",
        now="2026-12-01T00:01:00Z",
    )
    assert r_alpha["invocation"]["parameters"]["name"] == r_alpha["route_id"]
    _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:01:02Z"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {
                "name": "swarm",
                "args": {"action": "add", "name": "impl-alpha", "model": "gemini-4-carbon-medium"},
            },
        },
    )

    # Plan 2: swarm reviewer `rev-beta` (`needs_review=True`).
    r_beta = router.plan(
        "agy",
        {
            "format": "howhard-decision-v11",
            "decision_id": "b" * 64,
            "chosen": {
                "model": "agy/gemini-4-carbon-medium",
                "effort": "medium",
                "needed_credit_usd": 4.0,
            },
            "cap_met": True,
            "needs_review": True,
        },
        role="rev-beta",
        prompt="Review beta",
        now="2026-12-01T00:02:00Z",
    )
    _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:02:02Z"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {
                "name": "swarm",
                "args": {
                    "action": "add",
                    "name": r_beta["invocation"]["parameters"]["name"],
                    "model": "gemini-4-carbon-medium",
                },
            },
        },
    )

    # Plan 3: `invoke_subagent` worker (`pro` tier).
    r_sub = router.plan(
        "agy",
        {"decision_id": "c" * 64, "chosen": {"model": "agy/pro", "effort": "standard"}},
        role="Subagent Researcher",
        prompt="Survey codebase",
        now="2026-12-01T00:03:00Z",
    )
    assert r_sub["invocation"]["tool_name"] == "invoke_subagent"
    _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:03:02Z"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "self",
                    "Model": "pro",
                    "Prompt": f"Survey codebase\n\nagroute-route: {r_sub['route_id']}",
                },
            },
            "result": "Created the following subagent:\n" + json.dumps({
                "conversationId": "22222222-0000-4000-8000-000000000099",
            }),
        },
    )

    assert router.snapshot(all_repos=False, now="2026-12-01T00:04:00Z")["routed_count"] == 3

    # Coordinator permanently kills `rev-beta` (named by its route ID) via `swarm` `action="kill"`.
    rc_kill, _ = _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:10:00Z"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {
                "name": "swarm",
                "args": {"action": "kill", "name": r_beta["invocation"]["parameters"]["name"]},
            },
        },
    )
    assert rc_kill == 0

    snap_after_kill = router.snapshot(all_repos=False, now="2026-12-01T00:10:05Z")
    assert snap_after_kill["routed_count"] == 2
    by_id = {r["route_id"]: r for r in snap_after_kill["routes"]}
    assert by_id[r_beta["route_id"]]["route_status"] == "done"
    assert by_id[r_beta["route_id"]]["outcome"] is None

    # The TUI immediately shows `rev-beta` as killed (`*` keeps its review mark), and hides it on `h`.
    app = build_app(lambda: snap_after_kill, refresh_interval=60.0)
    async with app.run_test(size=(130, 28)) as pilot:
        await settle(app, pilot)
        assert "1 working · 0 waiting · 0 finished · 0 exited · 1 killed · 1 unknown" in str(
            app.query_one("#route-subject", Static).render())
        table = app.query_one("#routes", DataTable)
        assert table.get_row(r_beta["route_id"])[0].plain == "killed*"
        assert table.get_row(r_beta["route_id"])[1].plain == "—"
        await pilot.press("h")
        await pilot.pause()
        assert table.row_count == 2

    # Mid-turn usage probe before `howhard observe` STILL holds `last_snapshot` at `00:00:00Z`!
    router.usage_set(
        "agy",
        tier="gemini-5h",
        tier_used_pct=15.0,
        tier_reset_at="2026-12-01T05:00:00Z",
        now="2026-12-01T00:11:00Z",
    )
    cal_mid = json.loads((spool / "credit_calibration.json").read_text(encoding="utf-8"))
    assert cal_mid["pools"]["agy:ultra-200:gemini:session_5h"]["last_snapshot"]["observed_at"] == "2026-12-01T00:00:00Z"

    # Coordinator kills `impl-alpha` (bound via `swarm add` roster rename) and `kill_all` subagents.
    _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:12:00Z"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {"name": "swarm", "args": {"action": "kill", "name": "impl-alpha"}},
        },
    )
    _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:12:05Z"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {"name": "manage_subagents", "args": {"Action": "kill_all"}},
        },
    )
    assert router.snapshot(all_repos=False, now="2026-12-01T00:12:10Z")["routed_count"] == 0

    # Even though `routed_count == 0`, none of the 3 finished workers have been observed or `agr close`d yet,
    # so `Stop` on `fullyIdle == True` still reminds the coordinator once to record outcomes!
    rc_nudge, resp_nudge = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    assert rc_nudge == 0 and resp_nudge["decision"] == "continue"
    assert r_beta["route_id"] in resp_nudge["reason"]

    # `agr close` and `howhard observe` still work seamlessly on ended routes (`close_rec` was not synthesized).
    router.close_route(r_alpha["route_id"], credit_usd=2.0, now="2026-12-01T00:13:00Z")
    router.close_route(r_sub["route_id"], status="cancelled", now="2026-12-01T00:13:05Z")
    (hh_dir / "outcomes.jsonl").write_text(
        json.dumps(
            {
                "id": "rev-beta-obs",
                "decision_id": "b" * 64,
                "model": "agy/gemini-4-carbon-medium",
                "effort": "medium",
                "outcome": "clean",
                "needed_credit_usd": 4.0,
                "observed_at": "2026-12-01T00:14:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Now `Stop` allows clean termination (`{}`), and the probe releases the held anchor.
    # Antigravity has no all-session coverage, so it cannot learn a new interval.
    rc_done, resp_done = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config"],
        {
            "conversationId": "conv-swarm-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    assert rc_done == 0 and resp_done == {}

    router.usage_set(
        "agy",
        tier="gemini-5h",
        tier_used_pct=16.0,
        tier_reset_at="2026-12-01T05:00:00Z",
        now="2026-12-01T00:15:00Z",
    )
    cal_done = json.loads((spool / "credit_calibration.json").read_text(encoding="utf-8"))
    pool_after = cal_done["pools"]["agy:ultra-200:gemini:session_5h"]
    assert pool_after["matched_intervals"] == 0
    assert pool_after["last_snapshot"]["observed_at"] == "2026-12-01T00:15:00Z"


def _write_fake_proc_entry(proc: Path, pid: int, ppid: int, argv: list[str], start_token: str = "1000") -> None:
    pdir = proc / str(pid)
    pdir.mkdir(parents=True)
    comm = Path(argv[0]).name
    fields = ["S", str(ppid)] + ["0"] * 17 + [start_token] + ["0"] * 3
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields), encoding="utf-8")
    (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")


def _wait_for_command_line(process: subprocess.Popen, timeout: float = 30) -> None:
    """Wait until `/proc` shows the started program: just after `Popen` the command line can still be empty."""
    if not Path("/proc").is_dir():
        return
    expected = [os.fsencode(arg) for arg in process.args]
    deadline = time.monotonic() + timeout
    while True:
        shown = (Path("/proc") / str(process.pid) / "cmdline").read_bytes().split(b"\0")[:-1]
        if shown[-len(expected):] == expected:  # the interpreter of a script comes first
            return
        assert process.poll() is None, f"{process.args} exited with {process.returncode} before its command line showed"
        assert time.monotonic() < deadline, (
            f"the command line of pid {process.pid} is {shown} after {timeout} s, expected {expected}"
        )
        time.sleep(0.01)


def _clone_real_proc_entry(proc: Path, worker: subprocess.Popen) -> None:
    """Copy a real child worker and its ancestors into the fake root, so the owner tree is intact."""
    _wait_for_command_line(worker)
    boot = proc / "sys" / "kernel" / "random"
    boot.mkdir(parents=True, exist_ok=True)
    (boot / "boot_id").write_bytes(Path("/proc/sys/kernel/random/boot_id").read_bytes())
    cur = worker.pid
    while cur > 1 and not (proc / str(cur)).exists():
        pdir = proc / str(cur)
        pdir.mkdir(parents=True)
        for name in ("stat", "comm", "cmdline"):
            (pdir / name).write_bytes((Path("/proc") / str(cur) / name).read_bytes())
        raw = (pdir / "stat").read_text(encoding="utf-8", errors="replace")
        cur = int(raw[raw.rfind(")") + 1 :].split()[1])


def _use_fake_proc_root(monkeypatch, proc: Path) -> None:
    """Make the hook's CLI worker discovery read `proc` instead of the host's real process table."""
    from agroute import hooks

    real = hooks.discover_live_cli_worker_process

    def scoped(*args, **kwargs):
        return real(*args, proc_root=proc, **kwargs)

    monkeypatch.setattr(hooks, "discover_live_cli_worker_process", scoped)


def test_cli_worker_background_pid_and_sync_exit_update_routed_count_and_support_resume(
    tmp_path, monkeypatch, capsys
):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    _clear_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-cli-coord")

    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router, now="2026-12-01T00:59:00Z")

    r_codex = router.plan(
        "agy",
        {
            "decision_id": "d" * 64,
            "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
            "cap_met": True,
            "needs_review": True,
        },
        prompt="Fix parser bug",
        now="2026-12-01T01:00:00Z",
    )
    r_claude = router.plan(
        "agy",
        {"decision_id": "e" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        prompt="Audit invariants",
        now="2026-12-01T01:00:05Z",
    )
    assert router.snapshot(all_repos=False, now="2026-12-01T01:00:10Z")["routed_count"] == 2

    # Create a self-contained executable named `codex` so `/proc/<pid>/cmdline` matches a real background CLI worker.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_codex = fake_bin / "codex"
    fake_codex.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n", encoding="utf-8")
    fake_codex.chmod(0o755)
    proc = tmp_path / "fake-proc"
    proc.mkdir()
    _use_fake_proc_root(monkeypatch, proc)

    worker1 = subprocess.Popen(
        [str(fake_codex), "exec", "--json", "--model", "gpt-6.2-sol", "-c", "model_reasoning_effort=high", "Fix bug"]
    )
    try:
        _clone_real_proc_entry(proc, worker1)
        # 1. Backgrounded `codex exec`: `PostToolUse` fires while `worker1` is alive -> binds `worker_process`!
        rc1, _ = _run_hook(
            monkeypatch,
            capsys,
            ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T01:00:15Z"],
            {
                "conversationId": "conv-cli-coord",
                "workspacePaths": [str(repo)],
                "cwd": str(repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            f"{fake_codex} exec --json --model gpt-6.2-sol -c model_reasoning_effort=high 'Fix bug'"
                        )
                    },
                },
            },
        )
        assert rc1 == 0
        shown_running = router.show_route(r_codex["route_id"], all_repos=False)
        assert shown_running["route_status"] == "review"
        assert shown_running["worker_process"]["pid"] == worker1.pid
        assert shown_running["worker_alive"] is True
        assert router.snapshot(all_repos=False, now="2026-12-01T01:00:20Z")["routed_count"] == 2

        # Terminate `worker1` while the coordinator (`os.getpid()`) stays alive!
        worker1.terminate()
        worker1.wait(timeout=5)
    finally:
        if worker1.poll() is None:
            worker1.kill()
            worker1.wait(timeout=5)

    # Immediately at read time (no hook needed!), `r_codex` transitions to `done` (`outcome=None`) and drops from `routed_count`!
    shown_exited = router.show_route(r_codex["route_id"], all_repos=False)
    assert shown_exited["route_status"] == "done"
    assert shown_exited["outcome"] is None
    assert shown_exited["worker_alive"] is False
    assert router.snapshot(all_repos=False, now="2026-12-01T01:05:00Z")["routed_count"] == 1

    # 2. Multi-turn `codex exec resume` on the same open route: while Turn 2 runs, `routed_count` rises back to 2!
    worker2 = subprocess.Popen(
        [str(fake_codex), "exec", "resume", "--json", "--model", "gpt-6.2-sol", "thread-1", "Follow-up"]
    )
    try:
        shutil.rmtree(proc / str(worker1.pid))
        _clone_real_proc_entry(proc, worker2)
        _run_hook(
            monkeypatch,
            capsys,
            ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T01:06:00Z"],
            {
                "conversationId": "conv-cli-coord",
                "workspacePaths": [str(repo)],
                "cwd": str(repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": f"{fake_codex} exec resume --json --model gpt-6.2-sol thread-1 'Follow-up'"
                    },
                },
            },
        )
        assert router.show_route(r_codex["route_id"], all_repos=False)["route_status"] == "review"
        assert router.snapshot(all_repos=False, now="2026-12-01T01:06:05Z")["routed_count"] == 2
        worker2.terminate()
        worker2.wait(timeout=5)
    finally:
        if worker2.poll() is None:
            worker2.kill()
            worker2.wait(timeout=5)

    assert router.snapshot(all_repos=False, now="2026-12-01T01:07:00Z")["routed_count"] == 1

    shutil.rmtree(proc / str(worker2.pid))
    # 3. Synchronous `claude -p` worker that already exited before `PostToolUse` fires -> immediately `done` (`routed_count == 0`)!
    rc_sync, _ = _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T01:08:00Z"],
        {
            "conversationId": "conv-cli-coord",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": "claude -p --verbose --output-format stream-json --model claude-opus-5-5 --effort high 'Audit'"
                },
            },
        },
    )
    assert rc_sync == 0
    assert router.show_route(r_claude["route_id"], all_repos=False)["route_status"] == "done"
    assert router.show_route(r_claude["route_id"], all_repos=False)["outcome"] is None
    assert router.snapshot(all_repos=False, now="2026-12-01T01:08:05Z")["routed_count"] == 0


@contextmanager
def _sleeping_process(*argv):
    with subprocess.Popen(argv) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


@pytest.fixture
def attach_route_setup(tmp_path, monkeypatch):
    _clear_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    repo, _, _ = _seed_repo(tmp_path)
    monkeypatch.chdir(repo)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router)

    def plan(owner_pid):
        return router.plan(
            "agy",
            {
                "decision_id": "f" * 64,
                "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high", "needed_credit_usd": 1.0},
                "needs_review": True,
            },
            pid=owner_pid,
            session_id="conv-attach",
            now="2026-12-01T00:10:00Z",
        )["route_id"]

    return router, cfg, plan


def test_explicit_worker_attach_keeps_exited_worker_unsettled(attach_route_setup, monkeypatch, capsys):
    from agroute.route_store import append_route_records, read_route_records
    from agroute.usage import read_reservations

    router, cfg, plan = attach_route_setup
    rid = plan(os.getpid())
    original_owner = router.show_route(rid, all_repos=False)["owner_process"]
    reservations = read_reservations(router.config)
    assert any(entry["route_id"] == rid for entry in reservations)

    # Seed both historical markers, as if a previous worker and conversation had ended.
    append_route_records(
        router.config.state_root,
        [{"format": f"agroute-route-{marker}-v1", "route_id": rid} for marker in ("ended", "stale")],
    )
    assert router.show_route(rid, all_repos=False)["route_status"] == "stale"

    with _sleeping_process(sys.executable, "-c", "import time; time.sleep(60)") as worker:
        rc = main([
            "attach", rid, "--worker-pid", str(worker.pid), "--json",
            "--config", str(cfg), "--no-user-config",
        ])
        assert rc == 0
        attached = json.loads(capsys.readouterr().out)
        assert attached["format"] == "agroute-route-attach-v1"
        assert attached["worker_process"]["pid"] == worker.pid
        assert "owner_process" not in attached
        assert attached in read_route_records(router.config.state_root)

        running = router.show_route(rid, all_repos=False)
        assert running["route_status"] == "review"
        assert running["owner_process"] == original_owner
        assert running["owner_alive"] is True
        assert running["worker_alive"] is True
        assert router.snapshot(all_repos=False)["routed_count"] == 1

    exited = router.show_route(rid, all_repos=False)
    assert exited["route_status"] == "done"
    assert exited["outcome"] is None
    assert exited["owner_alive"] is True
    assert exited["worker_alive"] is False
    assert router.snapshot(all_repos=False)["routed_count"] == 0

    rc, response = _run_hook(
        monkeypatch,
        capsys,
        ["stop", "--host", "agy", "--config", str(cfg), "--no-user-config"],
        {"conversationId": "conv-attach", "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
    )
    assert rc == 0
    assert response["decision"] == "continue"
    assert rid in response["reason"]
    assert read_reservations(router.config) == reservations


@pytest.mark.parametrize("invocation", [("codex", "exec"), ("claude", "-p"), ("agy", "-p")])
def test_legacy_pid_recognizes_cli_worker_outside_owner_tree(attach_route_setup, tmp_path, capsys, invocation):
    router, cfg, plan = attach_route_setup
    binary, subcommand = invocation
    fake_cli = tmp_path / binary
    fake_cli.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n", encoding="utf-8")
    fake_cli.chmod(0o755)
    with (
        _sleeping_process(sys.executable, "-c", "import time; time.sleep(60)") as owner,
        _sleeping_process(str(fake_cli), subcommand, "test task") as worker,
    ):
        rid = plan(owner.pid)
        _wait_for_command_line(worker)  # `attach --pid` tells a worker by its command line
        rc = main(["attach", rid, "--pid", str(worker.pid), "--config", str(cfg), "--no-user-config"])
        assert rc == 0
        assert capsys.readouterr().out.strip() == f"attached worker pid {worker.pid} to {rid}"
        assert router.show_route(rid, all_repos=False)["owner_process"]["pid"] == owner.pid

    assert router.show_route(rid, all_repos=False)["route_status"] == "stale"
    rebound = router.attach_route(rid, os.getpid())
    assert rebound["owner_process"]["pid"] == os.getpid()
    resumed = router.show_route(rid, all_repos=False)
    assert resumed["route_status"] == "review"
    assert resumed["worker_process"] is None


def test_legacy_pid_uses_latest_owner_to_classify_cli_descendant(attach_route_setup):
    router, _, plan = attach_route_setup
    with _sleeping_process(sys.executable, "-c", "import time; time.sleep(60)") as old_owner:
        rid = plan(old_owner.pid)
        # An ancestor of the live owner is a coordinator rebind, not a worker.
        rebound = router.attach_route(rid, os.getpid())
        assert rebound["owner_process"]["pid"] == os.getpid()

        with _sleeping_process(sys.executable, "-c", "import time; time.sleep(60)") as worker:
            attached = router.attach_route(rid, worker.pid)
            assert attached["worker_process"]["pid"] == worker.pid
            shown = router.show_route(rid, all_repos=False)
            assert shown["owner_process"] == rebound["owner_process"]
            assert shown["worker_process"] == attached["worker_process"]


def test_attach_both_pids_and_force_owner_rebind(attach_route_setup, capsys):
    router, cfg, plan = attach_route_setup
    rid = plan(os.getpid())
    cli = ["attach", rid, "--config", str(cfg), "--no-user-config"]
    sleeper = (sys.executable, "-c", "import time; time.sleep(60)")
    with _sleeping_process(*sleeper) as owner, _sleeping_process(*sleeper) as worker:
        rc = main([*cli, "--pid", str(owner.pid), "--worker-pid", str(worker.pid), "--json"])
        assert rc == 0
        attached = json.loads(capsys.readouterr().out)
        assert attached["owner_process"]["pid"] == owner.pid
        assert attached["worker_process"]["pid"] == worker.pid
        shown = router.show_route(rid, all_repos=False)
        assert shown["owner_process"] == attached["owner_process"]
        assert shown["worker_process"] == attached["worker_process"]
        assert shown["owner_alive"] is True and shown["worker_alive"] is True
        worker.terminate()
        worker.wait(timeout=5)
        assert router.show_route(rid, all_repos=False)["route_status"] == "done"

        router.attach_route(rid, pid=os.getpid())
        assert router.show_route(rid, all_repos=False)["worker_process"] is None
        with _sleeping_process(*sleeper) as coordinator:
            router.attach_route(rid, worker_pid=owner.pid)
            assert main([*cli, "--owner-pid", str(coordinator.pid)]) == 0
            assert capsys.readouterr().out.strip() == f"attached pid {coordinator.pid} to {rid}"
            shown = router.show_route(rid, all_repos=False)
            assert shown["owner_process"]["pid"] == coordinator.pid
            assert shown["worker_process"] is None
            assert shown["route_status"] == "review"


def test_cli_hook_does_not_bind_unrelated_live_worker_outside_owner_tree(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    _clear_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-scope")
    repo, _, _ = _seed_repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    _seed_usage(router, now="2026-12-01T00:59:00Z")
    route = router.plan(
        "agy",
        {"decision_id": "f" * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"}},
        prompt="Audit invariants",
        now="2026-12-01T01:00:00Z",
    )
    proc = tmp_path / "fake-proc"
    proc.mkdir()
    _write_fake_proc_entry(proc, 424242, 1, ["claude", "-p", "--model", "claude-opus-5-5", "Other"], "777")
    _use_fake_proc_root(monkeypatch, proc)

    rc, _ = _run_hook(
        monkeypatch,
        capsys,
        ["post-tool", "--host", "agy", "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T01:08:00Z"],
        {
            "conversationId": "conv-scope",
            "workspacePaths": [str(repo)],
            "cwd": str(repo),
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "claude -p --output-format stream-json --model claude-opus-5-5 'Audit'"},
            },
        },
    )
    assert rc == 0
    shown = router.show_route(route["route_id"], all_repos=False)
    assert shown["worker_process"] is None
    assert shown["route_status"] == "done"
    assert router.snapshot(all_repos=False, now="2026-12-01T01:08:05Z")["routed_count"] == 0


@pytest.mark.parametrize("other_route", [False, True], ids=["only-route", "other-route"])
@pytest.mark.parametrize("background", [False, True], ids=["foreground", "background"])
def test_a_plain_cli_command_leaves_the_route_of_a_running_worker_alone(
    tmp_path, monkeypatch, capsys, background, other_route
):
    """The session of a wrapped worker runs a `claude -p` command of its own while that worker works (#353)."""
    from agroute.route_store import read_route_records

    _clear_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "coordinator")
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    repo, _, _ = _seed_repo(tmp_path)
    monkeypatch.chdir(repo)
    flags = ["--config", str(repo / "agroute.toml"), "--no-user-config"]
    router = Router(repo / "agroute.toml", project=repo, include_user_config=False)
    _seed_usage(router)

    def plan(digit: str) -> str:
        return router.plan("agy", {
            "decision_id": digit * 64, "chosen": {"model": "claude/claude-opus-5-5", "effort": "high"},
        }, prompt="worker task", now=f"2026-12-01T00:0{digit}:00Z")["route_id"]

    def agr(*argv: str) -> dict:
        assert main([*argv, *flags, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    other = plan("1") if other_route else None
    wrapped = plan("2")  # the newer route: without its worker, a plain command would go to it
    claude = tmp_path / "claude"
    claude.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n", encoding="utf-8")
    claude.chmod(0o755)
    proc = tmp_path / "fake-proc"
    proc.mkdir()
    _use_fake_proc_root(monkeypatch, proc)
    with _sleeping_process(sys.executable, "-c", "import time; time.sleep(60)") as worker, _sleeping_process(
        str(claude), "-p", "Summarize the log"
    ) as plain:
        owner = ["--owner-pid", str(os.getpid())]  # an ancestor of the plain command, as discovery asks
        agr("attach", wrapped, "--worker-pid", str(worker.pid), *owner)
        if other:
            agr("attach", other, *owner)
        if background:
            _clone_real_proc_entry(proc, plain)  # the hook finds its process
        else:
            plain.kill()  # a foreground command has ended when its hook runs
            plain.wait(timeout=5)
        recorded = read_route_records(router.config.state_root)
        rc, _ = _run_hook(monkeypatch, capsys, ["post-tool", "--host", "agy", *flags], {
            "conversationId": "coordinator", "workspacePaths": [str(repo)], "cwd": str(repo),
            "toolCall": {"name": "run_command", "args": {
                "CommandLine": "claude -p 'Summarize the log'", "IsDaemon": background,
            }},
        })
        assert rc == 0
        written = read_route_records(router.config.state_root)[len(recorded):]
        if other is None:
            assert written == []
        elif background:
            assert [(r["route_id"], r["worker_process"]["pid"]) for r in written] == [(other, plain.pid)]
        else:
            assert [(r["route_id"], r["reason"]) for r in written] == [(other, "cli_exit")]
        listed = agr("list")
        assert listed["running_verified_count"] == (2 if other and background else 1)
        shown = agr("show", wrapped)
        assert (shown["state"], shown["worker_process"]["pid"]) == ("working", worker.pid)
