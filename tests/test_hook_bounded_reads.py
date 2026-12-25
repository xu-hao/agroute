"""Bounded-read and lazy-import behavioral tests for `agr hook` (#356)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agroute import Router, hooks, route_store, routes
from agroute.cli import main
from agroute.native_claude import ClaudeNativeTracker
from agroute.state import claim


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    # PATH without real codex, claude, or agy binaries
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:/usr/bin:/bin")
    for var in ("AGROUTE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    routes._JSON_CACHE.clear()
    yield
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    routes._JSON_CACHE.clear()


def _seed_repos(tmp_path: Path, session_id: str) -> dict:
    repos = []
    open_routes = []
    for idx in range(5):
        repo = tmp_path / f"repo-{idx}"
        (repo / ".git" / "howhard").mkdir(parents=True)
        router = Router(None, project=repo, include_user_config=False)
        router.usage_set(
            "claude",
            session_used_pct=10.0,
            session_reset_at="2026-12-26T00:00:00Z",
            weekly_used_pct=10.0,
            weekly_reset_at="2026-12-31T00:00:00Z",
            now="2026-12-25T08:00:00Z",
        )
        records = []
        n_routes = 40 if idx == 0 else 20
        n_closed = 37 if idx == 0 else 18
        for r_i in range(n_routes):
            rid = f"route-{idx:02x}{r_i:010x}"
            is_open_target = idx == 0 and r_i >= n_closed
            sess = session_id if is_open_target else f"other-sess-{idx}-{r_i}"
            model = "claude-sonnet-4-6" if (idx == 0 and r_i == n_routes - 1) else "claude-opus-5-5"
            if is_open_target:
                open_routes.append(rid)
            records.append(
                {
                    "format": "agroute-route-v1",
                    "route_id": rid,
                    "created_at": f"2026-12-25T07:{r_i:02d}:00Z",
                    "host_agent": "claude",
                    "target_agent": "claude",
                    "execution_mode": "native",
                    "resolved_target": {"agent": "claude", "model": model, "effort": "high"},
                    "model": model,
                    "qualified_model": f"claude/{model}",
                    "effort": "high",
                    "decision_id": f"{idx:02x}{r_i:062x}",
                    "owner_session": {"host": "claude", "session_id": sess},
                    "invocation": {"tool_name": "Agent", "parameters": {"model": "opus", "prompt": f"task {r_i}"}},
                }
            )
            if r_i < n_closed:
                records.append(
                    {
                        "format": "agroute-route-close-v1",
                        "route_id": rid,
                        "closed_at": f"2026-12-25T07:{r_i:02d}:30Z",
                        "close_status": "done",
                    }
                )
            if r_i == 0 and idx == 0:
                records.append(
                    {
                        "format": "agroute-agent-event-v1",
                        "host": "claude",
                        "agent_id": "launched-ag-0",
                        "owner_session_id": sess,
                        "event": "started",
                        "reason": None,
                        "source": "hook:PostToolUse:Agent",
                        "at": "2026-12-25T07:01:00Z",
                        "route_id": rid,
                        "model": model,
                    }
                )
        route_store.append_route_records(router.config.state_root, records)
        routes.register_repository(router.config)
        repos.append({"capture_root": repo, "state_root": router.config.state_root, "router": router})

    # Seed 20 Claude subagent transcripts for session_id
    sub_dir = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-proj-0" / session_id / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    for i in range(20):
        (sub_dir / f"agent-sub{i:02d}.meta.json").write_text(
            json.dumps({"toolUseId": f"toolu_{i:04d}", "model": "claude-opus-5-5", "finished": True}),
            encoding="utf-8",
        )
        (sub_dir / f"agent-sub{i:02d}.jsonl").write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": f"task {i}"}}) + "\n",
            encoding="utf-8",
        )
    return {"repos": repos, "open_routes": open_routes}


def _instrument_reads(monkeypatch) -> dict:
    counts = {
        "opened_roots": set(),
        "load_repository_routes": 0,
        "read_route_records": 0,
        "read_events_rows": 0,
        "read_summaries_rows": 0,
        "decision_summary_ex": 0,
        "claude_scans": 0,
    }

    orig_connect = route_store._connect

    from contextlib import contextmanager

    @contextmanager
    def count_connect(root, *, writable, repair=True, wait=30):
        counts["opened_roots"].add(str(root))
        with orig_connect(root, writable=writable, repair=repair, wait=wait) as db:
            yield db

    monkeypatch.setattr(route_store, "_connect", count_connect)

    orig_load = routes.load_repository_routes

    def count_load(*a, **kw):
        counts["load_repository_routes"] += 1
        return orig_load(*a, **kw)

    monkeypatch.setattr(routes, "load_repository_routes", count_load)
    monkeypatch.setattr(hooks, "load_repository_routes", count_load, raising=False)

    orig_read_recs = route_store.read_route_records

    def count_read_recs(*a, **kw):
        counts["read_route_records"] += 1
        return orig_read_recs(*a, **kw)

    monkeypatch.setattr(route_store, "read_route_records", count_read_recs)
    monkeypatch.setattr(hooks, "read_route_records", count_read_recs, raising=False)
    monkeypatch.setattr(routes, "read_route_records", count_read_recs)

    orig_read_events = route_store.read_events

    def count_read_events(db, seqs):
        seq_list = list(seqs)
        counts["read_events_rows"] += len(seq_list)
        return orig_read_events(db, seq_list)

    monkeypatch.setattr(route_store, "read_events", count_read_events)
    monkeypatch.setattr(routes, "read_events", count_read_events)

    orig_read_sums = route_store.read_event_summaries

    def count_read_sums(db, seqs):
        seq_list = list(seqs)
        counts["read_summaries_rows"] += len(seq_list)
        return orig_read_sums(db, seq_list)

    monkeypatch.setattr(route_store, "read_event_summaries", count_read_sums)
    monkeypatch.setattr(routes, "read_event_summaries", count_read_sums)

    orig_dec_ex = route_store.decision_summary_ex

    def count_dec_ex(*a, **kw):
        counts["decision_summary_ex"] += 1
        return orig_dec_ex(*a, **kw)

    monkeypatch.setattr(route_store, "decision_summary_ex", count_dec_ex)
    monkeypatch.setattr(routes, "decision_summary_ex", count_dec_ex)

    orig_scan = ClaudeNativeTracker._session_events

    def count_scan(self, session, reads):
        counts["claude_scans"] += 1
        return orig_scan(self, session, reads)

    monkeypatch.setattr(ClaudeNativeTracker, "_session_events", count_scan)
    return counts


def _run_hook(monkeypatch, capsys, cwd: Path, event: str, payload: dict) -> dict:
    monkeypatch.chdir(cwd)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = main(["hook", event, "--host", "claude"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out) if out else {}


def test_token_agent_launch_opens_only_owning_repo_and_skips_full_reads(tmp_path, monkeypatch, capsys):
    session_id = "sess-hook-tok-1"
    seeded = _seed_repos(tmp_path, session_id)
    repo0 = seeded["repos"][0]["capture_root"]
    sr0 = str(seeded["repos"][0]["state_root"])
    tok_bg, tok_fg, _ = seeded["open_routes"]

    # 1. Background launch with route token and model mismatch
    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out_bg = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "post-tool",
        {
            "session_id": session_id,
            "cwd": str(repo0),
            "tool_name": "Agent",
            "tool_input": {
                "model": "opus",
                "prompt": f"worker\nagroute-route: {tok_bg}\n",
                "run_in_background": True,
            },
            "tool_response": {
                "status": "async_launched",
                "agentId": "ag-bg-1",
                "resolvedModel": "claude-sonnet-4-6",
            },
        },
    )
    assert "hookSpecificOutput" in out_bg
    assert tok_bg in out_bg["hookSpecificOutput"]["additionalContext"]
    assert counts["opened_roots"] == {sr0}
    assert counts["load_repository_routes"] == 0
    assert counts["read_route_records"] == 0
    assert counts["decision_summary_ex"] == 0
    assert counts["claude_scans"] == 0
    assert counts["read_events_rows"] + counts["read_summaries_rows"] <= 4

    # 2. Foreground completion with route token
    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out_fg = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "post-tool",
        {
            "session_id": session_id,
            "cwd": str(repo0),
            "tool_name": "Agent",
            "tool_input": {
                "model": "opus",
                "prompt": f"worker\nagroute-route: {tok_fg}\n",
                "run_in_background": False,
            },
            "tool_response": {
                "status": "completed",
                "agentId": "ag-fg-1",
                "resolvedModel": "claude-opus-5-5",
            },
        },
    )
    assert out_fg == {}
    assert counts["opened_roots"] == {sr0}
    assert counts["load_repository_routes"] == 0
    assert counts["read_route_records"] == 0
    assert counts["decision_summary_ex"] == 0
    assert counts["claude_scans"] == 0
    assert counts["read_events_rows"] + counts["read_summaries_rows"] <= 6
    # Verify both records were written (agent event + route-ended)
    recs = route_store.read_route_records(Path(sr0))
    assert any(r.get("format") == "agroute-agent-event-v1" and r.get("agent_id") == "ag-fg-1" and r.get("event") == "ended" for r in recs)
    assert any(r.get("format") == "agroute-route-ended-v1" and r.get("route_id") == tok_fg for r in recs)


def test_agy_token_launch_opens_only_owning_repo_and_skips_unrelated_repos(tmp_path, monkeypatch, capsys):
    session_id = "sess-agy-tok-1"
    seeded = _seed_repos(tmp_path, session_id)
    repo0 = seeded["repos"][0]["capture_root"]
    sr0 = str(seeded["repos"][0]["state_root"])
    tok_sub = "route-009900000001"
    tok_swarm = "route-009900000002"
    route_store.append_route_records(Path(sr0), [
        {
            "format": "agroute-route-v1", "route_id": tok_sub, "created_at": "2026-12-25T08:00:00Z",
            "host_agent": "agy", "target_agent": "agy", "execution_mode": "native",
            "resolved_target": {"agent": "agy", "model": "flash", "effort": "standard"},
            "model": "flash", "qualified_model": "agy/flash", "effort": "standard",
            "decision_id": "a" * 64, "owner_session": {"host": "agy", "session_id": session_id},
            "invocation": {"kind": "native_tool", "tool_name": "invoke_subagent",
                           "parameters": {"Model": "flash", "Prompt": f"p\n\nagroute-route: {tok_sub}"}},
        },
        {
            "format": "agroute-route-v1", "route_id": tok_swarm, "created_at": "2026-12-25T08:01:00Z",
            "host_agent": "agy", "target_agent": "agy", "execution_mode": "native",
            "resolved_target": {"agent": "agy", "model": "gemini-4-carbon-medium", "effort": "medium"},
            "model": "gemini-4-carbon-medium", "qualified_model": "agy/gemini-4-carbon-medium", "effort": "medium",
            "decision_id": "b" * 64, "owner_session": {"host": "agy", "session_id": session_id},
            "invocation": {"kind": "native_tool", "tool_name": "swarm",
                           "parameters": {"action": "add", "name": tok_swarm, "model": "gemini-4-carbon-medium"}},
        },
    ])

    for tool, args, result in (
        (
            "invoke_subagent",
            {"TypeName": "self", "Model": "flash", "Prompt": f"go\n\nagroute-route: {tok_sub}"},
            "Created the following subagent:\n" + json.dumps({"conversationId": "11111111-1111-1111-1111-111111111111"}),
        ),
        (
            "swarm",
            {"action": "add", "name": tok_swarm, "model": "gemini-4-carbon-medium"},
            json.dumps({"status": "added", "name": tok_swarm, "conversation_id": "22222222-2222-2222-2222-222222222222"}),
        ),
    ):
        counts = _instrument_reads(monkeypatch)
        route_store._VERIFIED_STORES.clear()
        routes._STORES.clear()
        monkeypatch.chdir(repo0)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "hookEventName": "PostToolUse", "conversationId": session_id,
            "workspacePaths": [str(repo0)], "cwd": str(repo0), "error": "",
            "toolCall": {"name": tool, "args": args}, "result": result,
        })))
        assert main(["hook", "post-tool", "--host", "agy"]) == 0
        assert capsys.readouterr().out.strip() in ("", "{}")
        assert counts["opened_roots"] == {sr0}
        assert counts["load_repository_routes"] == 0
        assert counts["read_route_records"] == 0
        assert counts["decision_summary_ex"] == 0
        assert counts["read_events_rows"] + counts["read_summaries_rows"] <= 4


def test_agy_kill_opens_only_owning_repo_and_skips_unrelated_repos(tmp_path, monkeypatch, capsys):
    """Issue #399: manage_subagents kill for a launched child in the current repo never opens unrelated stores."""
    session_id = "sess-agy-kill-bound-1"
    child_id = "11111111-1111-1111-1111-111111111122"
    seeded = _seed_repos(tmp_path, session_id)
    repo0 = seeded["repos"][0]["capture_root"]
    sr0 = str(seeded["repos"][0]["state_root"])
    tok_sub = "route-009900000011"
    route_store.append_route_records(Path(sr0), [
        {
            "format": "agroute-route-v1", "route_id": tok_sub, "created_at": "2026-12-25T08:00:00Z",
            "host_agent": "agy", "target_agent": "agy", "execution_mode": "native",
            "resolved_target": {"agent": "agy", "model": "flash", "effort": "standard"},
            "model": "flash", "qualified_model": "agy/flash", "effort": "standard",
            "decision_id": "a" * 64, "owner_session": None,
            "invocation": {"kind": "native_tool", "tool_name": "invoke_subagent",
                           "parameters": {"Model": "flash", "Prompt": f"p\n\nagroute-route: {tok_sub}"}},
        },
        {
            "format": "agroute-agent-event-v1", "host": "agy", "agent_id": child_id,
            "owner_session_id": session_id, "event": "started", "reason": None,
            "source": "hook:PostToolUse:invoke_subagent", "at": "2026-12-25T08:00:05Z",
            "route_id": tok_sub, "model": None,
        },
        {
            "format": "agroute-route-attach-v1", "route_id": tok_sub,
            "attached_at": "2026-12-25T08:00:05Z", "subagent_id": child_id,
        },
    ])

    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    monkeypatch.chdir(repo0)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "hookEventName": "PostToolUse", "conversationId": session_id,
        "workspacePaths": [str(repo0)], "cwd": str(repo0), "error": "",
        "toolCall": {"name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [child_id]}},
    })))
    assert main(["hook", "post-tool", "--host", "agy"]) == 0
    assert capsys.readouterr().out.strip() in ("", "{}")
    assert counts["opened_roots"] == {sr0}
    assert counts["load_repository_routes"] == 0
    assert counts["read_route_records"] == 0
    assert counts["decision_summary_ex"] == 0


def test_untokenized_agent_launch_skips_closed_and_unrelated_repos(tmp_path, monkeypatch, capsys):
    session_id = "sess-hook-notok-1"
    seeded = _seed_repos(tmp_path, session_id)
    repo0 = seeded["repos"][0]["capture_root"]
    sr0 = str(seeded["repos"][0]["state_root"])
    tok_sonnet = seeded["open_routes"][2]

    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "post-tool",
        {
            "session_id": session_id,
            "cwd": str(repo0),
            "tool_name": "Agent",
            "tool_input": {
                "model": "sonnet",
                "prompt": "do sonnet work without token",
                "run_in_background": False,
            },
            "tool_response": {
                "status": "completed",
                "agentId": "ag-notok-1",
                "resolvedModel": "claude-sonnet-4-6",
            },
        },
    )
    assert out == {}
    assert counts["load_repository_routes"] == 0
    assert counts["read_route_records"] == 0
    assert counts["decision_summary_ex"] == 0
    assert counts["claude_scans"] == 0
    assert counts["read_events_rows"] + counts["read_summaries_rows"] <= 4
    recs = route_store.read_route_records(Path(sr0))
    assert any(r.get("format") == "agroute-route-ended-v1" and r.get("route_id") == tok_sonnet for r in recs)


def test_subagent_start_and_stop_do_not_scan_all_records(tmp_path, monkeypatch, capsys):
    session_id = "sess-hook-sub-1"
    seeded = _seed_repos(tmp_path, session_id)
    repo0 = seeded["repos"][0]["capture_root"]
    sr0 = str(seeded["repos"][0]["state_root"])

    # subagent-start opens only the owning repo
    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out_start = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "subagent-start",
        {"session_id": session_id, "cwd": str(repo0), "agent_id": "sub-new-1", "agent_type": "Explore"},
    )
    assert out_start == {}
    assert counts["opened_roots"] == {sr0}
    assert counts["read_route_records"] == 0
    assert counts["load_repository_routes"] == 0

    # subagent-stop uses indexed lookup instead of reading all route records across 5 repos
    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out_stop = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "subagent-stop",
        {"session_id": session_id, "cwd": str(repo0), "agent_id": "sub-new-1", "agent_type": "Explore"},
    )
    assert out_stop == {}
    assert counts["read_route_records"] == 0
    assert counts["load_repository_routes"] == 0
    recs = route_store.read_route_records(Path(sr0))
    assert any(r.get("format") == "agroute-agent-event-v1" and r.get("agent_id") == "sub-new-1" and r.get("event") == "ended" for r in recs)


def test_stop_hook_reads_only_session_open_routes_and_skips_inactive(tmp_path, monkeypatch, capsys):
    session_id = "sess-hook-stop-1"
    seeded = _seed_repos(tmp_path, session_id)
    repo0 = seeded["repos"][0]["capture_root"]

    # 1. stop_hook_active=True skips reading any repositories
    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out_active = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "stop",
        {"session_id": session_id, "cwd": str(repo0), "stop_hook_active": True},
    )
    assert out_active == {}
    assert counts["opened_roots"] == set()
    assert counts["claude_scans"] == 0

    # 2. Session with no open routes reads zero event/summary rows and runs zero tracker scans
    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out_empty = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "stop",
        {"session_id": "sess-no-routes", "cwd": str(repo0), "stop_hook_active": False},
    )
    assert out_empty == {}
    assert counts["load_repository_routes"] == 0
    assert counts["read_route_records"] == 0
    assert counts["read_events_rows"] == 0
    assert counts["read_summaries_rows"] == 0
    assert counts["decision_summary_ex"] == 0
    assert counts["claude_scans"] == 0

    # 3. Session with 3 open routes reads only those 3 routes and scans only that 1 session
    counts = _instrument_reads(monkeypatch)
    route_store._VERIFIED_STORES.clear()
    routes._STORES.clear()
    out_block = _run_hook(
        monkeypatch,
        capsys,
        repo0,
        "stop",
        {"session_id": session_id, "cwd": str(repo0), "stop_hook_active": False},
    )
    assert out_block.get("decision") == "block"
    for rid in seeded["open_routes"]:
        assert rid in out_block["reason"]
    assert counts["load_repository_routes"] == 0
    assert counts["read_route_records"] == 0
    assert counts["decision_summary_ex"] == 0
    assert counts["read_events_rows"] + counts["read_summaries_rows"] <= 12
    assert counts["claude_scans"] == 1


def test_agr_hook_does_not_import_heavy_cli_or_tui_modules(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git" / "agroute").mkdir(parents=True)
    source_root = Path(__file__).parents[1] / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source_root)
    env["HOME"] = str(tmp_path / "home")
    env["AGROUTE_SPOOL_DIR"] = str(tmp_path / "spool")
    env["CLAUDE_CONFIG_DIR"] = str(tmp_path / "claude")
    env["CODEX_HOME"] = str(tmp_path / "codex")
    env["PATH"] = f"{Path(sys.executable).parent}:/usr/bin:/bin"
    code = (
        "import io, json, sys\n"
        "from agroute.cli import main\n"
        "sys.stdin = io.StringIO(json.dumps({'session_id': 's1', 'cwd': sys.argv[1], 'stop_hook_active': True}))\n"
        "rc = main(['hook', 'stop', '--host', 'claude'])\n"
        "forbidden = {'textual', 'rich', 'agroute.tui', 'agroute.router', 'agroute.discovery', "
        "'agroute.calibration', 'agroute.price_store'}\n"
        "loaded = sorted(forbidden & set(sys.modules))\n"
        "assert rc == 0, rc\n"
        "assert not loaded, f'unexpectedly imported: {loaded}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(repo)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_multi_plan_route_with_different_hosts_matches_per_plan_in_post_tool_and_link(tmp_path, monkeypatch, capsys):
    session_id = "sess-multi-plan-1"
    repo = tmp_path / "repo-multi"
    (repo / ".git" / "howhard").mkdir(parents=True)
    router = Router(None, project=repo, include_user_config=False)
    sr = router.config.state_root
    claim(router.config)
    rid_open = "route-aabbccddeeff"
    rid_tok = "route-112233445566"
    route_store.append_route_records(
        sr,
        [
            # Plan 1 is agy/invoke_subagent; Plan 2 for same route_id is claude/Agent.
            {
                "format": "agroute-route-plan-v1",
                "route_id": rid_open,
                "created_at": "2026-12-25T08:00:00Z",
                "host_agent": "agy",
                "target_agent": "agy",
                "execution_mode": "native",
                "resolved_target": {"agent": "agy", "model": "gemini-3.1-pro", "effort": "high"},
                "model": "gemini-3.1-pro",
                "qualified_model": "agy/gemini-3.1-pro",
                "effort": "high",
                "owner_session": {"host": "agy", "session_id": session_id},
                "invocation": {"kind": "native_tool", "tool_name": "invoke_subagent", "parameters": {"Prompt": "work"}},
            },
            {
                "format": "agroute-route-plan-v1",
                "route_id": rid_open,
                "created_at": "2026-12-25T08:01:00Z",
                "host_agent": "claude",
                "target_agent": "claude",
                "execution_mode": "native",
                "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "owner_session": {"host": "claude", "session_id": "other-sess"},
                "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {"prompt": "work"}},
            },
            # Token test: Plan 1 matches host="claude" (wrong tool & session); Plan 2 has host="codex" (right tool & session).
            {
                "format": "agroute-route-plan-v1",
                "route_id": rid_tok,
                "created_at": "2026-12-25T08:00:00Z",
                "host_agent": "claude",
                "target_agent": "claude",
                "execution_mode": "native",
                "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "owner_session": {"host": "claude", "session_id": "other-sess"},
                "invocation": {"kind": "native_tool", "tool_name": "spawn_agent", "parameters": {}},
            },
            {
                "format": "agroute-route-plan-v1",
                "route_id": rid_tok,
                "created_at": "2026-12-25T08:01:00Z",
                "host_agent": "codex",
                "target_agent": "codex",
                "execution_mode": "native",
                "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
                "model": "gpt-5.4",
                "qualified_model": "codex/gpt-5.4",
                "effort": "high",
                "owner_session": {"host": "codex", "session_id": session_id},
                "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
            },
        ],
    )

    # 1. Untokenized invoke_subagent on host="agy" must still find Plan 1 and attach subagent_id.
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "conversationId": session_id,
                    "workspacePaths": [str(repo)],
                    "toolCall": {"name": "invoke_subagent", "args": {"Prompt": "do it"}},
                    "toolResult": {"conversationId": "11111111-1111-1111-1111-111111111111"},
                }
            )
        ),
    )
    assert main(["hook", "post-tool", "--host", "agy"]) == 0
    capsys.readouterr()
    recs = route_store.read_route_records(sr)
    assert any(
        r.get("format") == "agroute-route-attach-v1"
        and r.get("route_id") == rid_open
        and r.get("subagent_id") == "11111111-1111-1111-1111-111111111111"
        for r in recs
    )

    # 2. Token link_native_launch on host="claude" must NOT link Plan 2 whose host_agent="codex".
    link = hooks.link_native_launch(
        router.config,
        {"cwd": str(repo)},
        host="claude",
        tool="Agent",
        launch_input={"prompt": f"work\nagroute-route: {rid_tok}\n"},
        session_id=session_id,
    )
    assert link == hooks.LaunchLink(None, "none")


def test_package_dir_hides_internal_helpers_and_hook_import_failure_fails_open(tmp_path):
    import agroute

    names = set(dir(agroute))
    assert set(agroute.__all__) <= names
    assert "_EXPORTS" not in names
    assert "import_module" not in names
    assert "TYPE_CHECKING" not in names

    repo = tmp_path / "repo-imp"
    (repo / ".git" / "agroute").mkdir(parents=True)
    source_root = Path(__file__).parents[1] / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source_root)
    env["HOME"] = str(tmp_path / "home")
    env["AGROUTE_SPOOL_DIR"] = str(tmp_path / "spool")
    env["CLAUDE_CONFIG_DIR"] = str(tmp_path / "claude")
    env["CODEX_HOME"] = str(tmp_path / "codex")
    env["PATH"] = f"{Path(sys.executable).parent}:/usr/bin:/bin"
    code = (
        "import io, sys\n"
        "sys.modules['agroute.hooks'] = None\n"
        "from agroute.cli import main\n"
        "sys.stdin = io.StringIO('{}')\n"
        "sys.exit(main(['hook', 'stop', '--host', 'claude']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {}


def test_live_bound_worker_pids_uses_latest_attach_per_route(tmp_path, monkeypatch):
    repo = tmp_path / "repo-pids"
    (repo / ".git" / "howhard").mkdir(parents=True)
    router = Router(None, project=repo, include_user_config=False)
    sr = router.config.state_root
    route_store.append_route_records(
        sr,
        [
            {
                "format": "agroute-route-attach-v1",
                "route_id": "route-000000000001",
                "attached_at": "2026-12-25T08:00:00Z",
                "worker_process": {"pid": 11111, "boot_id": "b1", "start_token": "11111:1"},
            },
            {
                "format": "agroute-route-attach-v1",
                "route_id": "route-000000000001",
                "attached_at": "2026-12-25T08:01:00Z",
                "worker_process": {"pid": 22222, "boot_id": "b1", "start_token": "22222:1"},
            },
            {
                "format": "agroute-route-attach-v1",
                "route_id": "route-000000000002",
                "attached_at": "2026-12-25T08:00:00Z",
                "worker_process": {"pid": 33333, "boot_id": "b1", "start_token": "33333:1"},
            },
            {
                "format": "agroute-route-attach-v1",
                "route_id": "route-000000000002",
                "attached_at": "2026-12-25T08:01:00Z",
                "owner_process": {"pid": 44444, "boot_id": "b1", "start_token": "44444:1"},
            },
        ],
    )
    monkeypatch.setattr(routes, "is_process_alive", lambda proc: True)
    assert routes.live_bound_worker_pids(sr) == {22222}


def test_load_hook_routes_matches_load_repository_routes_for_hook_fields(tmp_path):
    repo = tmp_path / "repo-mix"
    (repo / ".git" / "howhard").mkdir(parents=True)
    router = Router(None, project=repo, include_user_config=False)
    sr = router.config.state_root
    sid = "sess-mix-1"
    other = "sess-mix-other"
    (repo / ".git" / "howhard" / "outcomes.jsonl").write_text(
        json.dumps(
            {
                "id": "obs-graded-1",
                "decision_id": "d" * 64,
                "outcome": "clean",
                "observed_at": "2026-12-25T08:05:00Z",
                "model": "claude/claude-opus-5-5",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    records = [
        # 1. Multi-plan route_id with different hosts, sessions, tools, models
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000001",
            "created_at": "2026-12-25T08:00:00Z",
            "host_agent": "agy",
            "target_agent": "agy",
            "execution_mode": "native",
            "resolved_target": {"agent": "agy", "model": "gemini-3.1-pro", "effort": "high"},
            "model": "gemini-3.1-pro",
            "qualified_model": "agy/gemini-3.1-pro",
            "effort": "high",
            "owner_session": {"host": "agy", "session_id": sid},
            "invocation": {"kind": "native_tool", "tool_name": "invoke_subagent", "parameters": {"Prompt": "p1"}},
        },
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000001",
            "created_at": "2026-12-25T08:00:05Z",
            "host_agent": "claude",
            "target_agent": "claude",
            "execution_mode": "native",
            "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "model": "claude-opus-5-5",
            "qualified_model": "claude/claude-opus-5-5",
            "effort": "high",
            "owner_session": {"host": "claude", "session_id": other},
            "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {"prompt": "p2"}},
        },
        # 2. Unowned route later attached to sid + subagent_id + cli worker
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000002",
            "created_at": "2026-12-25T08:01:00Z",
            "host_agent": "codex",
            "target_agent": "codex",
            "execution_mode": "native",
            "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
            "model": "gpt-5.4",
            "qualified_model": "codex/gpt-5.4",
            "effort": "high",
            "needs_review": True,
            "invocation": {"kind": "native_tool", "tool_name": "spawn_agent", "parameters": {}},
        },
        {
            "format": "agroute-route-attach-v1",
            "route_id": "route-aaaa00000002",
            "attached_at": "2026-12-25T08:01:10Z",
            "owner_session": {"host": "codex", "session_id": sid},
            "subagent_id": "codex-sub-1",
        },
        # 3. Wrong async ended record (#350) that must stay open
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000003",
            "created_at": "2026-12-25T08:02:00Z",
            "host_agent": "claude",
            "target_agent": "claude",
            "execution_mode": "native",
            "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "model": "claude-opus-5-5",
            "qualified_model": "claude/claude-opus-5-5",
            "effort": "high",
            "owner_session": {"host": "claude", "session_id": sid},
            "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
        },
        {
            "format": "agroute-agent-event-v1",
            "host": "claude",
            "agent_id": "ag-async-3",
            "owner_session_id": sid,
            "event": "started",
            "reason": None,
            "source": "hook:PostToolUse:Agent",
            "at": "2026-12-25T08:02:05Z",
            "route_id": "route-aaaa00000003",
            "model": "claude-sonnet-4-6",
        },
        {
            "format": "agroute-route-ended-v1",
            "route_id": "route-aaaa00000003",
            "ended_at": "2026-12-25T08:02:05Z",
            "reason": "completed",
        },
        # 4. Closed, stale, and graded routes
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000004",
            "created_at": "2026-12-25T08:03:00Z",
            "host_agent": "claude",
            "target_agent": "codex",
            "execution_mode": "cli",
            "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high"},
            "model": "gpt-5.4",
            "qualified_model": "codex/gpt-5.4",
            "effort": "high",
            "owner_session": {"host": "claude", "session_id": sid},
            "invocation": {"kind": "cli", "tool_name": "cli_exec", "parameters": {}},
        },
        {
            "format": "agroute-route-close-v1",
            "route_id": "route-aaaa00000004",
            "closed_at": "2026-12-25T08:03:30Z",
            "close_status": "done",
        },
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000005",
            "created_at": "2026-12-25T08:04:00Z",
            "host_agent": "claude",
            "target_agent": "claude",
            "execution_mode": "native",
            "decision_id": "d" * 64,
            "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "model": "claude-opus-5-5",
            "qualified_model": "claude/claude-opus-5-5",
            "effort": "high",
            "owner_session": {"host": "claude", "session_id": sid},
            "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
        },
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000006",
            "created_at": "2026-12-25T08:05:00Z",
            "host_agent": "agy",
            "target_agent": "agy",
            "execution_mode": "native",
            "resolved_target": {"agent": "agy", "model": "gemini-3.1-pro", "effort": "high"},
            "model": "gemini-3.1-pro",
            "qualified_model": "agy/gemini-3.1-pro",
            "effort": "high",
            "owner_session": {"host": "agy", "session_id": sid},
            "invocation": {"kind": "native_tool", "tool_name": "swarm", "parameters": {"name": "w6"}},
        },
        {
            "format": "agroute-route-stale-v1",
            "route_id": "route-aaaa00000006",
            "stale_at": "2026-12-25T08:05:10Z",
            "session_id": sid,
            "reason": "session_end",
        },
        # 5. First-message link: valid (plan owned by sid)
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000007",
            "created_at": "2026-12-25T08:06:00Z",
            "host_agent": "claude",
            "target_agent": "claude",
            "execution_mode": "native",
            "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "model": "claude-opus-5-5",
            "qualified_model": "claude/claude-opus-5-5",
            "effort": "high",
            "owner_session": {"host": "claude", "session_id": sid},
            "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
        },
        {
            "format": "agroute-agent-event-v1",
            "host": "claude",
            "agent_id": "ag-fm-valid",
            "owner_session_id": sid,
            "event": "started",
            "reason": None,
            "source": "state:subagent-meta",
            "at": "2026-12-25T08:06:05Z",
            "route_id": "route-aaaa00000007",
            "route_source": "first_message",
        },
        # 6. First-message link: unknown route (must be unlinked)
        {
            "format": "agroute-agent-event-v1",
            "host": "claude",
            "agent_id": "ag-fm-unknown",
            "owner_session_id": sid,
            "event": "started",
            "reason": None,
            "source": "state:subagent-meta",
            "at": "2026-12-25T08:06:10Z",
            "route_id": "route-ffffffffffff",
            "route_source": "first_message",
        },
        # 7. First-message link: wrong session (agent in other naming sid's route)
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000008",
            "created_at": "2026-12-25T08:07:00Z",
            "host_agent": "claude",
            "target_agent": "claude",
            "execution_mode": "native",
            "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "model": "claude-opus-5-5",
            "qualified_model": "claude/claude-opus-5-5",
            "effort": "high",
            "owner_session": {"host": "claude", "session_id": sid},
            "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
        },
        {
            "format": "agroute-agent-event-v1",
            "host": "claude",
            "agent_id": "ag-fm-wrong-sess",
            "owner_session_id": other,
            "event": "started",
            "reason": None,
            "source": "state:subagent-meta",
            "at": "2026-12-25T08:07:05Z",
            "route_id": "route-aaaa00000008",
            "route_source": "first_message",
        },
        # 8. First-message link: unowned route attached to another session (`other`) while agent runs in `sid` (must reject)
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa00000009",
            "created_at": "2026-12-25T08:08:00Z",
            "host_agent": "claude",
            "target_agent": "claude",
            "execution_mode": "native",
            "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "model": "claude-opus-5-5",
            "qualified_model": "claude/claude-opus-5-5",
            "effort": "high",
            "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
        },
        {
            "format": "agroute-route-attach-v1",
            "route_id": "route-aaaa00000009",
            "attached_at": "2026-12-25T08:08:02Z",
            "owner_session": {"host": "claude", "session_id": other},
        },
        {
            "format": "agroute-agent-event-v1",
            "host": "claude",
            "agent_id": "ag-fm-attached-other",
            "owner_session_id": sid,
            "event": "started",
            "reason": None,
            "source": "state:subagent-meta",
            "at": "2026-12-25T08:08:05Z",
            "route_id": "route-aaaa00000009",
            "route_source": "first_message",
        },
        # 9. First-message link: planned in `sid`, later attached to `other` while agent runs in `sid` (must survive)
        {
            "format": "agroute-route-plan-v1",
            "route_id": "route-aaaa0000000a",
            "created_at": "2026-12-25T08:09:00Z",
            "host_agent": "claude",
            "target_agent": "claude",
            "execution_mode": "native",
            "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "model": "claude-opus-5-5",
            "qualified_model": "claude/claude-opus-5-5",
            "effort": "high",
            "owner_session": {"host": "claude", "session_id": sid},
            "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
        },
        {
            "format": "agroute-route-attach-v1",
            "route_id": "route-aaaa0000000a",
            "attached_at": "2026-12-25T08:09:02Z",
            "owner_session": {"host": "claude", "session_id": other},
        },
        {
            "format": "agroute-agent-event-v1",
            "host": "claude",
            "agent_id": "ag-fm-plan-then-attached",
            "owner_session_id": sid,
            "event": "started",
            "reason": None,
            "source": "state:subagent-meta",
            "at": "2026-12-25T08:09:05Z",
            "route_id": "route-aaaa0000000a",
            "route_source": "first_message",
        },
    ]
    route_store.append_route_records(sr, records)

    hook_fields = (
        "route_id", "route_status", "outcome", "execution_mode", "host_agent", "target_agent",
        "model", "qualified_model", "actual_model", "model_mismatch", "effort", "decision_id",
        "host_affinity_applied", "owner_session", "owner_process", "worker_process", "worker_alive",
        "worker_name", "subagent_id", "agent_id", "invocation", "created_at",
    )
    full_routes = [
        r for r in routes.load_repository_routes(repo, sr, "repo-mix")
        if r.get("route_status") is not None
    ]
    by_rid = {r["route_id"]: r for r in full_routes if r["route_id"] != "route-aaaa00000001"}
    assert by_rid["route-aaaa00000007"]["agent_id"] == "ag-fm-valid"
    assert by_rid["route-aaaa00000008"]["agent_id"] is None
    assert by_rid["route-aaaa00000009"]["agent_id"] is None
    assert by_rid["route-aaaa0000000a"]["agent_id"] == "ag-fm-plan-then-attached"

    def project(rows):
        return sorted(
            ({k: r.get(k) for k in hook_fields} for r in rows),
            key=lambda r: (r["route_id"], r["host_agent"], r["created_at"]),
        )

    for host_f in (None, "agy", "claude", "codex"):
        for sess_f in (None, sid, other):
            for open_only in (True, False):
                for route_ids in (
                    None,
                    (
                        "route-aaaa00000001",
                        "route-aaaa00000003",
                        "route-aaaa00000007",
                        "route-aaaa00000008",
                        "route-aaaa00000009",
                        "route-aaaa0000000a",
                    ),
                ):
                    got = routes.load_hook_routes(
                        repo,
                        sr,
                        "repo-mix",
                        route_ids=route_ids,
                        session_id=sess_f,
                        host=host_f,
                        open_only=open_only,
                        detail=True,
                    )
                    expected = [
                        r for r in full_routes
                        if (route_ids is None or r["route_id"] in route_ids)
                        and (host_f is None or r["host_agent"] == host_f)
                        and (sess_f is None or (r.get("owner_session") or {}).get("session_id") == sess_f)
                        and (not open_only or (r["route_status"] in ("routed", "review") or (r["route_status"] == "done" and r["outcome"] is None)))
                    ]
                    assert project(got) == project(expected), (host_f, sess_f, open_only, route_ids)


def _write_claude_subagent(projects_root: Path, repo: Path, session_id: str, agent_id: str, prompt_text: str) -> None:
    slug = str(repo.resolve()).replace("/", "-")
    sub_dir = projects_root / slug / session_id / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / f"agent-{agent_id}.meta.json").write_text(
        json.dumps({"toolUseId": f"toolu_{agent_id}", "model": "claude-opus-5-5"}),
        encoding="utf-8",
    )
    (sub_dir / f"agent-{agent_id}.jsonl").write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": prompt_text}}) + "\n",
        encoding="utf-8",
    )


def test_first_message_validation_applies_to_all_three_readers(tmp_path, monkeypatch):
    repo = tmp_path / "repo-val3"
    (repo / ".git" / "howhard").mkdir(parents=True)
    sid_a = "sess-val-a"
    sid_b = "sess-val-b"
    router = Router(None, project=repo, include_user_config=False)
    sr = router.config.state_root
    claim(router.config)

    r_ok = "route-bbbb00000001"
    r_wrong = "route-bbbb00000002"
    route_store.append_route_records(
        sr,
        [
            {
                "format": "agroute-route-plan-v1",
                "route_id": r_ok,
                "created_at": "2026-12-25T08:00:00Z",
                "host_agent": "claude",
                "target_agent": "claude",
                "execution_mode": "native",
                "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "owner_session": {"host": "claude", "session_id": sid_a},
                "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
            },
            {
                "format": "agroute-route-plan-v1",
                "route_id": r_wrong,
                "created_at": "2026-12-25T08:01:00Z",
                "host_agent": "claude",
                "target_agent": "claude",
                "execution_mode": "native",
                "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "owner_session": {"host": "claude", "session_id": sid_b},
                "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
            },
        ],
    )
    projects_root = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects"
    _write_claude_subagent(projects_root, repo, sid_a, "ag-val-ok", f"task\n\nagroute-route: {r_ok}")
    _write_claude_subagent(projects_root, repo, sid_a, "ag-val-wrong", f"task\n\nagroute-route: {r_wrong}")
    monkeypatch.setattr(ClaudeNativeTracker, "_live_sessions", lambda self: {sid_a: time.time() - 60, sid_b: time.time() - 60})

    # 1. load_repository_routes
    full = {r["route_id"]: r for r in routes.load_repository_routes(repo, sr, "repo-val3")}
    assert full[r_ok]["run_state"] == "running"
    assert full[r_ok]["agent_id"] == "ag-val-ok"
    assert full[r_wrong]["run_state"] == "planned"
    assert full[r_wrong]["agent_id"] is None

    # 2. build_snapshot (_Repository.build)
    snap = routes.build_snapshot(router, all_repos=False, limit=10)
    by_snap = {r["route_id"]: r for r in snap["routes"]}
    assert by_snap[r_ok]["run_state"] == "running"
    assert by_snap[r_ok]["agent_id"] == "ag-val-ok"
    assert by_snap[r_wrong]["run_state"] == "planned"
    assert by_snap[r_wrong]["agent_id"] is None
    assert [a["agent_id"] for a in snap["unrouted_agents"]] == ["ag-val-wrong"]

    # 3. load_hook_routes
    hook_rows = {
        r["route_id"]: r
        for r in routes.load_hook_routes(repo, sr, "repo-val3", route_ids=(r_ok, r_wrong), host="claude", detail=True)
    }
    assert hook_rows[r_ok]["run_state"] == "running"
    assert hook_rows[r_ok]["agent_id"] == "ag-val-ok"
    assert hook_rows[r_wrong]["run_state"] == "planned"
    assert hook_rows[r_wrong]["agent_id"] is None


def test_ended_route_reopened_by_first_message_under_build_snapshot_limit_1(tmp_path, monkeypatch):
    repo = tmp_path / "repo-reopen-limit"
    (repo / ".git" / "howhard").mkdir(parents=True)
    sid = "sess-reopen-1"
    router = Router(None, project=repo, include_user_config=False)
    sr = router.config.state_root
    claim(router.config)

    r_ended = "route-cccc00000001"
    route_store.append_route_records(
        sr,
        [
            # Older ended (reopenable) route omitted by limit=1
            {
                "format": "agroute-route-plan-v1",
                "route_id": r_ended,
                "created_at": "2026-12-25T08:00:00Z",
                "host_agent": "claude",
                "target_agent": "claude",
                "execution_mode": "native",
                "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "owner_session": {"host": "claude", "session_id": sid},
                "invocation": {"kind": "native_tool", "tool_name": "Agent", "parameters": {}},
            },
            {
                "format": "agroute-route-ended-v1",
                "route_id": r_ended,
                "ended_at": "2026-12-25T08:00:10Z",
                "reason": "cli_exit",
            },
            # Two newer closed routes so limit=1 does not select r_ended initially
            {
                "format": "agroute-route-plan-v1",
                "route_id": "route-cccc00000002",
                "created_at": "2026-12-25T08:01:00Z",
                "host_agent": "claude",
                "target_agent": "claude",
                "execution_mode": "native",
                "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "owner_session": {"host": "claude", "session_id": sid},
            },
            {
                "format": "agroute-route-close-v1",
                "route_id": "route-cccc00000002",
                "closed_at": "2026-12-25T08:01:10Z",
                "close_status": "done",
            },
            {
                "format": "agroute-route-plan-v1",
                "route_id": "route-cccc00000003",
                "created_at": "2026-12-25T08:02:00Z",
                "host_agent": "claude",
                "target_agent": "claude",
                "execution_mode": "native",
                "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "owner_session": {"host": "claude", "session_id": sid},
            },
            {
                "format": "agroute-route-close-v1",
                "route_id": "route-cccc00000003",
                "closed_at": "2026-12-25T08:02:10Z",
                "close_status": "done",
            },
        ],
    )
    projects_root = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects"
    _write_claude_subagent(projects_root, repo, sid, "ag-reopen-fm", f"resume\n\nagroute-route: {r_ended}")
    monkeypatch.setattr(ClaudeNativeTracker, "_live_sessions", lambda self: {sid: time.time() - 60})

    snap = routes.build_snapshot(router, all_repos=False, limit=1)
    by_rid = {r["route_id"]: r for r in snap["routes"]}
    assert r_ended in by_rid
    assert by_rid[r_ended]["route_status"] == "routed"
    assert by_rid[r_ended]["run_state"] == "running"
    assert by_rid[r_ended]["agent_id"] == "ag-reopen-fm"
    assert snap["unrouted_agents"] == []
