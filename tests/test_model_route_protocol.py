"""Model-based route protocol for native agents: launchable plans, route tokens, linking, reminders (#200)."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
import re

import pytest

from agroute import AgRouteError, Router
from agroute.adapters import get_adapter
from agroute.cli import main
from agroute.hooks import link_native_launch
from agroute.route_store import append_route_records, read_route_records

TOKEN_RE = re.compile(r"^agroute-route: (route-[0-9a-f]{12})$", re.M)
CLAUDE_ALIASES = {"opus", "sonnet", "haiku", "fable"}
SESSION = "coordinator-session"


def _repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / ".git" / "howhard").mkdir(parents=True)
    (repo / "agroute.toml").write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n'
        '[[agents.agy.native_candidates]]\nmodel = "pro"\neffort = "standard"\n'
        '[[agents.agy.cli_candidates]]\nmodel = "gemini-4-carbon-medium"\neffort = "medium"\n\n'
        '[agents.codex]\nplan = "plus-20"\n'
        '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n\n'
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-sonnet-5-5"\neffort = "high"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    return repo


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "spool"))
    (tmp_path / "spool").mkdir()
    repo = _repo(tmp_path)
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, include_user_config=False)
    for agent in ("agy", "codex", "claude"):
        router.usage_set(
            agent,
            session_used_pct=10.0,
            session_reset_at="2026-12-01T05:00:00Z",
            weekly_used_pct=10.0,
            weekly_reset_at="2026-12-07T00:00:00Z",
            now="2026-12-01T00:00:00Z",
        )
    router.counter = 0
    return router, repo, cfg


def _plan(router, host, model, effort, minute, *, prompt="do the work", role="Task Worker", session=SESSION):
    router.counter += 1
    return router.plan(
        host,
        {
            "decision_id": f"{router.counter:064x}",
            "chosen": {"model": f"{host}/{model}", "effort": effort},
            "cap_met": True,
            "needs_review": False,
        },
        prompt=prompt,
        role=role,
        session_id=session,
        now=f"2026-12-01T00:{minute:02d}:00Z",
    )


def _hook(monkeypatch, capsys, cfg, event, host, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    argv = ["hook", event, "--host", host, "--config", str(cfg), "--no-user-config",
            "--now", "2026-12-01T01:00:00Z"]
    assert main(argv) == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out) if out else {}


def _claude_payload(repo, tool_input, tool_name="Agent"):
    return {"session_id": SESSION, "cwd": str(repo), "tool_name": tool_name, "tool_input": tool_input}


def _status(router, route_id):
    return router.show_route(route_id, all_repos=False, now="2026-12-01T01:30:00Z")["route_status"]


# --- Launchable invocations -------------------------------------------------------------------


def test_claude_plan_emits_an_alias_the_agent_tool_accepts_and_keeps_the_resolved_model(env):
    router, _, _ = env
    plan = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    params = plan["invocation"]["parameters"]
    assert params["model"] in CLAUDE_ALIASES
    assert params["model"] == "opus"
    assert plan["resolved_target"]["model"] == "claude-opus-5-5"
    assert plan["howhard_cell"]["model"] == "claude/claude-opus-5-5"
    # The recorded route keeps the resolved model, not the alias.
    assert router.show_route(plan["route_id"], all_repos=False)["model"] == "claude-opus-5-5"
    # The CLI fallback is not the Agent tool, so it keeps the full model id.
    assert "claude-opus-5-5" in plan["fallback"]["worker_argv"]


def test_claude_plan_over_the_cli_emits_the_alias(env, capsys, tmp_path):
    router, repo, cfg = env
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({
        "decision_id": "d" * 64,
        "chosen": {"model": "claude/claude-sonnet-5-5", "effort": "high"},
        "cap_met": True,
        "needs_review": False,
    }), encoding="utf-8")
    rc = main(["plan", "--host", "claude", "--decision", str(decision), "--prompt", "review it",
               "--config", str(cfg), "--no-user-config", "--session-id", SESSION,
               "--now", "2026-12-01T00:05:00Z", "--json"])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["invocation"]["parameters"]["model"] == "sonnet"
    assert plan["resolved_target"]["model"] == "claude-sonnet-5-5"


def test_adapters_normalize_alias_and_full_model_id_for_comparison():
    claude = get_adapter("claude")
    assert claude.normalize_model("opus") == claude.normalize_model("claude-opus-5-5")
    assert claude.normalize_model("claude/claude-opus-5-5") == claude.normalize_model("OPUS")
    assert claude.normalize_model("sonnet") != claude.normalize_model("claude-opus-5-5")
    assert claude.native_launch_model("claude-haiku-4-5") == "haiku"
    # Antigravity and Codex model ids are compared as given.
    assert get_adapter("codex").normalize_model("gpt-6.2-sol") == "gpt-6.2-sol"
    assert get_adapter("agy").normalize_model("flash") == "flash"
    assert get_adapter("agy").native_launch_model("gemini-4-carbon-medium") == "gemini-4-carbon-medium"


# --- Route token -------------------------------------------------------------------------------


def _report_codex_spawn(env, monkeypatch, capsys, route_id, params):
    router, repo, cfg = env
    child = f"/root/{params['task_name']}"
    before = router.show_route(route_id, all_repos=False)
    assert before["subagent_id"] is None and before["run_state"] == "planned"
    _hook(monkeypatch, capsys, cfg, "post-tool", "codex", {
        "session_id": SESSION, "cwd": str(repo), "tool_name": "spawn_agent",
        "tool_input": params, "tool_response": {"task_name": child},
    })
    assert main(["show", route_id, "--config", str(cfg), "--no-user-config", "--current-repo", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["subagent_id"] == child
    assert (shown["run_state"], shown["run_evidence"]) == ("running", "model")


def test_codex_plan_launches_and_links_same_model_routes(env, monkeypatch, capsys):
    router, _, _ = env
    brief = "Inspect the following module.\n" + "α" * 4500 + "\nKeep the final constraint."
    plans = [_plan(router, "codex", "gpt-6.2-sol", "high", n, prompt=brief, role="Review / Tests!")
             for n in (1, 2)]
    names = set()
    for plan in plans:
        route_id = plan["route_id"]
        inv = plan["invocation"]
        assert inv["tool_name"] == "spawn_agent" and inv["route_token_embedded"] is True
        params = inv["parameters"]
        name = params["task_name"]
        assert name == "review_tests_" + route_id.removeprefix("route-")
        assert name not in names
        names.add(name)
        assert params == {
            "task_name": name, "message": f"{brief}\n\nagroute-route: {route_id}",
            "model": "gpt-6.2-sol", "reasoning_effort": "high", "fork_turns": "none",
        }
        assert plan["fallback"]["worker_argv"][-2:] == ["--", brief]
        assert router.show_route(route_id, all_repos=False)["invocation"] == inv
        _report_codex_spawn(env, monkeypatch, capsys, route_id, params)


@pytest.mark.parametrize("role,stem", [("!!!", "task_worker"), ("X" * 128, "x" * 32)])
def test_codex_task_name_keeps_route_suffix_for_unusable_or_long_roles(env, role, stem):
    router, _, _ = env
    plan = _plan(router, "codex", "gpt-6.2-sol", "high", 1, role=role)
    assert plan["invocation"]["parameters"]["task_name"] == stem + "_" + plan["route_id"].removeprefix("route-")


def test_codex_plan_file_keeps_brief_and_quotes_old_token(env, tmp_path, capsys, monkeypatch):
    router, _, cfg = env
    prior = _plan(router, "codex", "gpt-6.2-sol", "high", 1)
    old_token = prior["invocation"]["route_token"]
    brief = tmp_path / "task.txt"
    brief.write_text(f"Review this prior launch\n{old_token}\n  Keep these spaces.", encoding="utf-8")
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({
        "decision_id": "d" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
    }), encoding="utf-8")
    assert main(["plan", "--host", "codex", "--decision", str(decision), "--prompt-file", str(brief),
                 "--role", "ignored", "--subagent-type", "Code Reviewer", "--session-id", SESSION,
                 "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:05:00Z", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    params = plan["invocation"]["parameters"]
    assert params["task_name"].startswith("code_reviewer_") and "agent_type" not in params
    assert params["message"].startswith(brief.read_text(encoding="utf-8").replace(old_token, "> " + old_token))
    assert TOKEN_RE.findall(params["message"]) == [plan["route_id"]]
    _report_codex_spawn(env, monkeypatch, capsys, plan["route_id"], params)
    assert router.show_route(prior["route_id"], all_repos=False)["subagent_id"] is None


def test_codex_promptless_plan_and_continuation_link_with_coordinator_message(env, monkeypatch, capsys):
    router, _, _ = env
    first = _plan(router, "codex", "gpt-6.2-sol", "high", 1, prompt=None)
    _plan(router, "codex", "gpt-6.2-sol", "high", 2)
    names = set()

    def launch(route_id, inv, expected):
        assert inv["route_token_embedded"] is False
        assert inv["route_token"] == f"agroute-route: {route_id}"
        params = inv["parameters"]
        name = params["task_name"]
        assert re.fullmatch("[a-z0-9_]+", name) and name not in names
        names.add(name)
        assert params == {"task_name": name, "fork_turns": "none", **expected}
        assert router.show_route(route_id, all_repos=False)["invocation"] == inv
        message = "Complete the remaining work.\n\n" + inv["route_token"]
        _report_codex_spawn(env, monkeypatch, capsys, route_id, {**params, "message": message})

    launch(first["route_id"], first["invocation"], {"model": "gpt-6.2-sol", "reasoning_effort": "high"})
    switched = router.close_route(first["route_id"], switched_to="codex/fixed", no_effort=True,
                                  now="2026-12-01T00:10:00Z")
    launch(switched["continuation_route_id"], switched["continuation_invocation"], {"model": "fixed"})


@pytest.mark.parametrize("host,target", [
    ("claude", "claude/claude-opus-5-5"),
    ("codex", "codex/gpt-6.2-sol"),
    ("claude", "codex/gpt-6.2-sol"),
])
def test_other_native_and_cli_prompt_validation_stays_strict(env, host, target):
    router, _, _ = env
    with pytest.raises(AgRouteError, match="prompt: expected a non-empty trimmed string"):
        router.plan(host, {"decision_id": "a" * 64, "chosen": {"model": target, "effort": "high"}},
                    prompt="Do work.\n", now="2026-12-01T00:02:00Z")


@pytest.mark.parametrize("field", ["prompt", "message", "both"])
def test_stored_codex_invocation_without_excerpt_displays_and_links(env, monkeypatch, capsys, field):
    router, repo, cfg = env
    route_id = "route-123456abcdef"
    brief = f"Check the module\n\nagroute-route: {route_id}"
    params = {"model": "gpt-6.2-sol"}
    if field in ("prompt", "both"):
        params.update(agent_type="worker", prompt=brief if field == "prompt" else "Legacy text")
    if field in ("message", "both"):
        params.update(task_name="review", fork_turns="none", message=brief)
    invocation = {"kind": "native_tool", "tool_name": "spawn_agent", "parameters": params}
    append_route_records(router.config.state_root, [{
        "format": "agroute-route-v1", "route_id": route_id, "created_at": "2026-12-01T00:02:00Z",
        "host_agent": "codex", "target_agent": "codex", "execution_mode": "native",
        "owner_session": {"host": "codex", "session_id": SESSION}, "invocation": invocation,
        "resolved_target": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high"},
    }])
    shown = router.show_route(route_id, all_repos=False)
    assert shown["label"] == "Check the module" and shown["invocation"] == invocation
    _hook(monkeypatch, capsys, cfg, "post-tool", "codex", {
        "session_id": SESSION, "cwd": str(repo), "tool_name": "spawn_agent",
        "tool_input": params, "tool_response": {"agent_id": "old-child"},
    })
    assert router.show_route(route_id, all_repos=False)["subagent_id"] == "old-child"


def test_every_native_invocation_carries_the_route_token(env):
    router, _, _ = env
    claude = _plan(router, "claude", "claude-opus-5-5", "high", 1, prompt="audit the module")
    codex = _plan(router, "codex", "gpt-6.2-sol", "high", 2, prompt="fix the test")
    sub = _plan(router, "agy", "pro", "standard", 3, prompt="survey the repo")
    swarm = _plan(router, "agy", "gemini-4-carbon-medium", "medium", 4, prompt="write the docs")

    for plan, key in ((claude, "prompt"), (codex, "message"), (sub, "Prompt"), (swarm, "brief")):
        invocation = plan["invocation"]
        line = f"agroute-route: {plan['route_id']}"
        assert invocation["route_token"] == line
        text = invocation["parameters"][key]
        assert TOKEN_RE.findall(text) == [plan["route_id"]]
        assert text.rstrip().endswith(line)
        assert invocation["route_token_embedded"] is True
    assert claude["invocation"]["parameters"]["prompt"].startswith("audit the module")
    # An Antigravity swarm worker's roster name is the route id itself.
    assert swarm["invocation"]["parameters"]["name"] == swarm["route_id"]


def test_invocation_without_a_prompt_still_reports_the_token_to_append(env):
    router, _, _ = env
    claude = _plan(router, "claude", "claude-opus-5-5", "high", 1, prompt=None)
    invocation = claude["invocation"]
    assert "prompt" not in invocation["parameters"]
    assert invocation["route_token"] == f"agroute-route: {claude['route_id']}"
    assert invocation["route_token_embedded"] is False
    swarm = _plan(router, "agy", "gemini-4-carbon-medium", "medium", 2, prompt=None)
    assert swarm["invocation"]["route_token_embedded"] is True
    assert swarm["invocation"]["parameters"]["name"] == swarm["route_id"]


def test_switched_continuation_routes_carry_an_invocation_with_a_token(env, capsys):
    router, _, cfg = env
    first = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    rc = main(["close", first["route_id"], "--switched-to", "claude/claude-sonnet-5-5", "--effort", "high",
               "--config", str(cfg), "--no-user-config", "--now", "2026-12-01T00:10:00Z", "--json"])
    assert rc == 0
    closed = json.loads(capsys.readouterr().out)
    cont_id = closed["continuation_route_id"]
    invocation = closed["continuation_invocation"]
    assert invocation["kind"] == "native_tool" and invocation["tool_name"] == "Agent"
    assert invocation["parameters"]["model"] == "sonnet"
    assert invocation["route_token"] == f"agroute-route: {cont_id}"
    assert invocation["route_token_embedded"] is False  # the coordinator writes the continuation prompt
    stored = router.show_route(cont_id, all_repos=False)
    assert stored["invocation"] == invocation

    swarm = _plan(router, "agy", "gemini-4-carbon-medium", "medium", 2)
    cli_cont = router.close_route(swarm["route_id"], switched_to="codex/gpt-6.2-sol", effort="high",
                                  now="2026-12-01T00:11:00Z")
    cli_invocation = cli_cont["continuation_invocation"]
    assert cli_invocation["kind"] == "cli_command"
    assert cli_invocation["argv"][:2] == ["agr", "exec"] and cli_cont["continuation_route_id"] in cli_invocation["argv"]

    swarm2 = _plan(router, "agy", "pro", "standard", 3)
    sw_cont = router.close_route(swarm2["route_id"], switched_to="agy/gemini-4-carbon-medium", effort="medium",
                                 now="2026-12-01T00:12:00Z")
    sw_invocation = sw_cont["continuation_invocation"]
    assert sw_invocation["tool_name"] == "swarm"
    assert sw_invocation["parameters"]["name"] == sw_cont["continuation_route_id"]


# --- Linking helper ----------------------------------------------------------------------------


def _link(router, repo, **kwargs):
    kwargs.setdefault("host", "claude")
    kwargs.setdefault("tool", "Agent")
    return link_native_launch(
        router.config, {"session_id": SESSION, "cwd": str(repo)}, session_id=SESSION, **kwargs
    )


def test_link_by_token_picks_the_tokened_route_not_the_newest(env):
    router, repo, _ = env
    older = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    newer = _plan(router, "claude", "claude-opus-5-5", "high", 2)
    link = _link(router, repo, model="opus", launch_input=older["invocation"]["parameters"])
    assert (link.route_id, link.method) == (older["route_id"], "token")
    assert link.route_id != newer["route_id"]


def test_link_without_token_requires_exactly_one_matching_open_route(env):
    router, repo, _ = env
    only = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    _plan(router, "claude", "claude-sonnet-5-5", "high", 2)
    other_session = _plan(router, "claude", "claude-opus-5-5", "high", 3, session="another-session")
    link = _link(router, repo, model="opus", launch_input={"prompt": "no token here"})
    assert (link.route_id, link.method) == (only["route_id"], "unique")
    assert other_session["route_id"] not in link.candidates
    # The alias and the full id name the same model.
    assert _link(router, repo, model="claude-opus-5-5").route_id == only["route_id"]
    # A different host tool never matches.
    assert _link(router, repo, model="opus", host="codex", tool="spawn_agent").route_id is None


def test_ambiguous_launch_stays_unlinked_and_lists_candidates(env):
    router, repo, _ = env
    a = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    b = _plan(router, "claude", "claude-opus-5-5", "high", 2)
    link = _link(router, repo, model="opus", launch_input={"prompt": "no token"})
    assert link.route_id is None and link.method == "ambiguous"
    assert set(link.candidates) == {a["route_id"], b["route_id"]}


def test_unresolvable_token_never_falls_back_to_a_guess(env):
    router, repo, _ = env
    _plan(router, "claude", "claude-opus-5-5", "high", 1)
    link = _link(router, repo, model="opus", launch_input={"prompt": "x\nagroute-route: route-ffffffffffff"})
    assert link.route_id is None and link.method == "none"
    # Two different tokens in one launch are contradictory.
    two = _link(router, repo, model="opus",
                launch_input={"prompt": "agroute-route: route-aaaaaaaaaaaa\nagroute-route: route-bbbbbbbbbbbb"})
    assert two.route_id is None


def test_already_linked_routes_are_not_matched_again(env):
    router, repo, cfg = env
    first = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    second = _plan(router, "claude", "claude-opus-5-5", "high", 2)
    append_route_records(router.config.state_root, [{
        "format": "agroute-agent-event-v1", "host": "claude", "agent_id": "agent-1",
        "owner_session_id": SESSION, "event": "started", "reason": None,
        "source": "hook:PostToolUse:Agent", "at": "2026-12-01T00:03:00Z",
        "route_id": first["route_id"], "model": "opus",
    }])
    link = _link(router, repo, model="opus", launch_input={"prompt": "no token"})
    assert (link.route_id, link.method) == (second["route_id"], "unique")


# --- Hooks use the linking helper --------------------------------------------------------------


def test_agent_completion_ends_the_route_matched_by_alias(env, monkeypatch, capsys):
    router, repo, cfg = env
    rid = _plan(router, "claude", "claude-opus-5-5", "high", 1)["route_id"]
    _hook(monkeypatch, capsys, cfg, "post-tool", "claude",
          _claude_payload(repo, {"model": "opus", "prompt": "unrelated"}))
    assert _status(router, rid) == "done"


def test_agent_completion_with_token_ends_that_route_not_the_newest(env, monkeypatch, capsys):
    router, repo, cfg = env
    older = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    newer = _plan(router, "claude", "claude-opus-5-5", "high", 2)
    _hook(monkeypatch, capsys, cfg, "post-tool", "claude",
          _claude_payload(repo, older["invocation"]["parameters"]))
    assert _status(router, older["route_id"]) == "done"
    assert _status(router, newer["route_id"]) == "routed"


def test_agent_completion_ambiguity_leaves_every_route_open(env, monkeypatch, capsys):
    router, repo, cfg = env
    a = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    b = _plan(router, "claude", "claude-opus-5-5", "high", 2)
    _hook(monkeypatch, capsys, cfg, "post-tool", "claude", _claude_payload(repo, {"model": "opus", "prompt": "p"}))
    assert _status(router, a["route_id"]) == "routed"
    assert _status(router, b["route_id"]) == "routed"


def test_invoke_subagent_attaches_the_tokened_route_not_the_newest(env, monkeypatch, capsys):
    router, repo, cfg = env
    older = _plan(router, "agy", "pro", "standard", 1)
    newer = _plan(router, "agy", "pro", "standard", 2)
    payload = {
        "conversationId": SESSION, "workspacePaths": [str(repo)], "cwd": str(repo),
        "toolCall": {"name": "invoke_subagent", "args": older["invocation"]["parameters"]},
        "toolResult": '{"conversationId": "child-1"}',
    }
    _hook(monkeypatch, capsys, cfg, "post-tool", "agy", payload)
    assert router.show_route(older["route_id"], all_repos=False)["subagent_id"] == "child-1"
    assert router.show_route(newer["route_id"], all_repos=False)["subagent_id"] is None


def test_invoke_subagent_ambiguity_attaches_nothing(env, monkeypatch, capsys):
    router, repo, cfg = env
    a = _plan(router, "agy", "pro", "standard", 1)
    b = _plan(router, "agy", "pro", "standard", 2)
    payload = {
        "conversationId": SESSION, "workspacePaths": [str(repo)], "cwd": str(repo),
        "toolCall": {"name": "invoke_subagent", "args": {"Model": "pro", "Prompt": "no token"}},
        "toolResult": '{"conversationId": "child-1"}',
    }
    _hook(monkeypatch, capsys, cfg, "post-tool", "agy", payload)
    assert router.show_route(a["route_id"], all_repos=False)["subagent_id"] is None
    assert router.show_route(b["route_id"], all_repos=False)["subagent_id"] is None


def test_swarm_add_with_route_named_worker_links_by_name(env, monkeypatch, capsys):
    router, repo, cfg = env
    older = _plan(router, "agy", "gemini-4-carbon-medium", "medium", 1)
    newer = _plan(router, "agy", "gemini-4-carbon-medium", "medium", 2)
    payload = {
        "conversationId": SESSION, "workspacePaths": [str(repo)], "cwd": str(repo),
        "toolCall": {"name": "swarm", "args": older["invocation"]["parameters"]},
    }
    _hook(monkeypatch, capsys, cfg, "post-tool", "agy", payload)
    payload["toolCall"] = {"name": "swarm", "args": {"action": "kill", "name": older["route_id"]}}
    _hook(monkeypatch, capsys, cfg, "post-tool", "agy", payload)
    assert _status(router, older["route_id"]) == "done"
    assert _status(router, newer["route_id"]) == "routed"


# --- Stop reconciliation -----------------------------------------------------------------------


def test_stop_reminder_lists_open_routes_flags_unlinked_launches_and_gives_commands(env, monkeypatch, capsys):
    router, repo, cfg = env
    linked = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    unlinked = _plan(router, "claude", "claude-sonnet-5-5", "high", 2)
    append_route_records(router.config.state_root, [{
        "format": "agroute-agent-event-v1", "host": "claude", "agent_id": "agent-1",
        "owner_session_id": SESSION, "event": "started", "reason": None,
        "source": "hook:PostToolUse:Agent", "at": "2026-12-01T00:03:00Z",
        "route_id": linked["route_id"], "model": "opus",
    }])
    response = _hook(monkeypatch, capsys, cfg, "stop", "claude",
                     {"session_id": SESSION, "cwd": str(repo), "stop_hook_active": False})
    assert response["decision"] == "block"
    reason = response["reason"]
    for route in (linked, unlinked):
        assert route["route_id"] in reason
        assert f"howhard observe {route['decision_id']} <clean|loud|silent|interrupted>" in reason
        assert f"agr close {route['route_id']} --status cancelled" in reason
    lines = {line for line in reason.splitlines() if linked["route_id"] in line or unlinked["route_id"] in line}
    unlinked_line = next(line for line in lines if unlinked["route_id"] in line and "no linked launch" in line)
    assert "agroute-route" in reason
    assert not any(linked["route_id"] in line and "no linked launch" in line for line in lines)
    assert unlinked_line


def test_stop_reminder_on_antigravity_uses_the_same_reconciliation(env, monkeypatch, capsys):
    router, repo, cfg = env
    plan = _plan(router, "agy", "pro", "standard", 1)
    response = _hook(monkeypatch, capsys, cfg, "stop", "agy", {
        "conversationId": SESSION, "workspacePaths": [str(repo)], "cwd": str(repo),
        "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
    })
    assert response["decision"] == "continue"
    assert plan["route_id"] in response["reason"]
    assert "no linked launch" in response["reason"]
    assert f"agr close {plan['route_id']} --status cancelled" in response["reason"]


def test_stop_reminder_names_the_close_command_for_a_raw_native_route(env, monkeypatch, capsys):
    router, repo, cfg = env
    first = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    cont = router.close_route(first["route_id"], switched_to="claude/claude-sonnet-5-5", effort="high",
                              now="2026-12-01T00:10:00Z")["continuation_route_id"]
    response = _hook(monkeypatch, capsys, cfg, "stop", "claude",
                     {"session_id": SESSION, "cwd": str(repo), "stop_hook_active": False})
    reason = response["reason"]
    assert cont in reason
    assert "howhard observe <TASK> claude/claude-sonnet-5-5 high" in reason
    assert f"agr close {cont} --obs <EXECUTION_ID>" in reason


def test_stop_reminder_bounds_a_long_route_list(env, monkeypatch, capsys):
    router, repo, cfg = env
    ids = [_plan(router, "claude", "claude-opus-5-5", "high", minute)["route_id"] for minute in range(1, 13)]
    response = _hook(monkeypatch, capsys, cfg, "stop", "claude",
                     {"session_id": SESSION, "cwd": str(repo), "stop_hook_active": False})
    reason = response["reason"]
    assert sum(rid in reason for rid in ids) == 8
    assert "4 more" in reason
    assert reason.count("\n") < 40


# --- Review findings on the first head (#200) --------------------------------------------------


def test_agent_event_records_are_not_loaded_as_route_plans(env):
    router, repo, _ = env
    plan = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    append_route_records(router.config.state_root, [{
        "format": "agroute-agent-event-v1", "host": "claude", "agent_id": "agent-1",
        "owner_session_id": SESSION, "event": "started", "reason": None,
        "source": "hook:PostToolUse:Agent", "at": "2026-12-01T00:03:00Z",
        "route_id": "route-ffffffffffff", "model": "opus",
    }])
    routes = router.list_routes(all_repos=False, now="2026-12-01T01:30:00Z")
    ids = {route["route_id"] for route in routes["routes"]} if isinstance(routes, dict) else {
        route["route_id"] for route in routes
    }
    assert ids == {plan["route_id"]}


def test_a_token_links_only_to_a_route_planned_for_the_launch_tool(env):
    router, repo, _ = env
    swarm = _plan(router, "agy", "gemini-4-carbon-medium", "medium", 1)
    sub = _plan(router, "agy", "pro", "standard", 2)
    assert swarm["invocation"]["tool_name"] == "swarm"
    assert sub["invocation"]["tool_name"] == "invoke_subagent"
    wrong = _link(router, repo, host="agy", tool="invoke_subagent",
                  launch_input={"Prompt": f"go\n\nagroute-route: {swarm['route_id']}"})
    assert wrong.route_id is None and wrong.method == "none"
    right = _link(router, repo, host="agy", tool="swarm", launch_input=swarm["invocation"]["parameters"])
    assert (right.route_id, right.method) == (swarm["route_id"], "token")


def test_a_token_with_an_unknown_session_never_links_a_route_owned_by_a_known_session(env):
    router, repo, _ = env
    owned = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    unowned = _plan(router, "claude", "claude-opus-5-5", "high", 2, session=None)
    link = link_native_launch(router.config, {"cwd": str(repo)}, host="claude", tool="Agent", session_id=None,
                              launch_input=owned["invocation"]["parameters"])
    assert link.route_id is None
    # A route that no session owns may still be linked by its token.
    free = link_native_launch(router.config, {"cwd": str(repo)}, host="claude", tool="Agent", session_id=None,
                              launch_input=unowned["invocation"]["parameters"])
    assert free.route_id == unowned["route_id"]


def test_synchronous_agent_without_a_model_leaves_a_unique_open_route_open(env, monkeypatch, capsys):
    router, repo, cfg = env
    rid = _plan(router, "claude", "claude-opus-5-5", "high", 1)["route_id"]
    _hook(monkeypatch, capsys, cfg, "post-tool", "claude", _claude_payload(repo, {"prompt": "unrelated"}))
    assert _status(router, rid) == "routed"


def test_stop_reminder_does_not_blame_the_model_for_a_background_agent(env, monkeypatch, capsys):
    router, repo, cfg = env
    plan = _plan(router, "claude", "claude-opus-5-5", "high", 1)
    _hook(monkeypatch, capsys, cfg, "post-tool", "claude",
          _claude_payload(repo, {**plan["invocation"]["parameters"], "run_in_background": True}))
    response = _hook(monkeypatch, capsys, cfg, "stop", "claude",
                     {"session_id": SESSION, "cwd": str(repo), "stop_hook_active": False})
    line = next(line for line in response["reason"].splitlines() if plan["route_id"] in line)
    assert "no linked launch" in line
    assert "background" in line


def test_claude_adapter_warns_for_a_model_the_agent_tool_cannot_take(env):
    router, _, _ = env
    claude = get_adapter("claude")
    assert claude.native_launch_warning("claude-opus-5-5") is None
    for model in ("gpt-5", "claude-mythic-1"):
        warning = claude.native_launch_warning(model)
        assert warning is not None and model in warning and "opus" in warning
    # The default adapter hook never warns.
    assert get_adapter("codex").native_launch_warning("gpt-6.2-sol") is None


@pytest.fixture
def separate_store(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    common = tmp_path / "git-common"
    (repo / ".git").rename(common)
    subprocess.run(["git", "init", "-q", "--separate-git-dir", str(common), str(repo)], check=True)
    state = tmp_path / "route store"
    monkeypatch.setenv("AGROUTE_STATE_DIR", str(state))
    cfg = repo / "agroute.toml"
    router = Router(cfg, include_user_config=False)
    return repo, common / "howhard", cfg, router


def _cli_plan(router, review=False, decision_id="1" * 64):
    return router.plan("claude", {
        "decision_id": decision_id, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
        "needs_review": review, "cap_met": not review,
    }, prompt="test worker", session_id=SESSION)


def _record(store, plan):
    store.mkdir(exist_ok=True)
    (store / "pending.jsonl").write_text(json.dumps({
        "id": "worker-run", "decision_id": plan["decision_id"], "seconds": 3, "outcome": "clean",
    }) + "\n")


@pytest.mark.parametrize("order", ["exit-first", "observe-first", "link-existing", "link-external"])
def test_cli_worker_observation_order(separate_store, tmp_path, monkeypatch, capsys, order):
    repo, store, cfg, router = separate_store
    plan = _cli_plan(router)
    rid = plan["route_id"]
    flags = ["--config", str(cfg), "--no-user-config"]
    if order == "observe-first":
        _record(store, plan)
    assert main(["exec", rid, *flags, "--no-channel", "--", "true"]) == 0
    capsys.readouterr()
    if order != "observe-first":
        assert main(["show", rid, *flags, "--json"]) == 0
        ended = json.loads(capsys.readouterr().out)
        assert ended["route_status"] == "done" and ended["outcome"] is None
        if order == "link-external":
            store = tmp_path / "external"
        _record(store, plan)
    if order.startswith("link"):
        extra = ["--howhard-state-dir", str(store)] if order == "link-external" else []
        assert main(["close", rid, "--obs", "worker-run", *extra, *flags]) == 0
        capsys.readouterr()
        if order == "link-external":
            (store / "pending.jsonl").unlink()
    assert main(["show", rid, *flags, "--json"]) == 0
    row = json.loads(capsys.readouterr().out)
    reminder = _hook(monkeypatch, capsys, cfg, "stop", "claude", {"session_id": SESSION, "cwd": str(repo)})
    assert (row["execution_id"], row["outcome"], reminder) == ("worker-run", "clean", {})


@pytest.mark.parametrize("state", ["routed", "review", "done", "continuation", "host-affinity"])
@pytest.mark.parametrize("action", ["finished", "abandoned or never launched"])
def test_stop_commands_run_from_other_project(separate_store, tmp_path, monkeypatch, capsys, state, action):
    from howhard import decisions, native, payload_store
    from howhard.config import load_config
    from howhard.state import claim

    repo, journal, cfg, router = separate_store
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(repo)
    hh = load_config()
    claim(hh)
    receipt = json.loads((Path(__file__).parent / "fixtures/howhard-receipts/decision-v11-capability-v6.json").read_text())
    native.register(hh, receipt["native_candidates"])
    receipt["project_identity"] = hh.project_identity
    decision_id = decisions.digest(receipt)
    payload_store.put(hh, "decisions", decision_id, decisions.canonical(receipt))
    if state == "host-affinity":
        with cfg.open("a") as config:
            config.write("\n[routing]\nhost_affinity_epsilon = 0.05\n")
        router = Router(cfg, include_user_config=False)
        chosen = {"model": "codex/gpt-6.2-sol", "effort": "high"}
        plan = router.plan("claude", {
            "decision_id": decision_id, "chosen": chosen, "cap_met": True,
            "candidates": [
                {**chosen, "cap_met": True, "J": 1.0},
                {"model": "claude/claude-opus-5-5", "effort": "high", "cap_met": True, "J": 1.02},
            ],
        }, prompt="test worker", session_id=SESSION)
        assert plan["host_affinity_applied"]
    else:
        plan = _cli_plan(router, state == "review", decision_id)
    rid = plan["route_id"]
    if state == "continuation":
        rid = router.close_route(rid, switched_to="codex/gpt-6.2-sol", effort="high")["continuation_route_id"]
    if state == "done":
        assert main(["exec", rid, "--config", str(cfg), "--no-channel", "--", "true"]) == 0
        capsys.readouterr()
    assert router.show_route(rid)["route_status"] == ("routed" if state in ("continuation", "host-affinity") else state)
    response = _hook(monkeypatch, capsys, cfg, "stop", "claude", {"session_id": SESSION, "cwd": str(repo)})
    # `agr exec` ran the route of state "done", so its reminder does not offer "never launched" (#462).
    label = "abandoned" if state == "done" and action != "finished" else action
    line = next(s.strip() for s in response["reason"].splitlines() if s.strip().startswith(label + ":"))
    command = line.split(": ", 1)[1]
    monkeypatch.delenv("AGROUTE_STATE_DIR")
    # Execute the command against the package under test, even outside an activated venv.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cli = bindir / "agr"
    cli.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m agroute "$@"\n')
    cli.chmod(0o755)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    other = tmp_path / "other checkout"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    if action == "finished":
        assert "howhard observe " in command
        task = tmp_path / "task"
        task.write_text(receipt["context"]["task_text"])
        context = tmp_path / "context.json"
        context.write_text(json.dumps(receipt["context"]["project_context"]))
        for token, value in {
            "<clean|loud|silent|interrupted>": "clean", "<EXECUTION_ID>": "worker-run",
            "<TASK>": "task", "<ORIGINAL_TASK_FILE>": str(task), "<ORIGINAL_CONTEXT_JSON>": str(context),
        }.items():
            command = command.replace(token, shlex.quote(value))
    subprocess.run(command, shell=True, check=True, cwd=other)
    final = router.show_route(rid, all_repos=False)
    assert final["route_status"] == ("done" if action == "finished" else "cancelled")
    if action == "finished":
        assert (final["outcome"], final["execution_id"]) == ("clean", "worker-run")
        observation = json.loads((journal / "pending.jsonl").read_text())
        assert observation["id"] == "worker-run"
        assert observation.get("decision_id") == (None if state in ("continuation", "host-affinity") else decision_id)
    assert _hook(monkeypatch, capsys, cfg, "stop", "claude", {"session_id": SESSION, "cwd": str(repo)}) == {}

def test_explicit_link_rejects_a_different_decision(separate_store, capsys):
    _, store, cfg, router = separate_store
    plan = _cli_plan(router)
    _record(store, {"decision_id": "2" * 64})
    assert main(["close", plan["route_id"], "--config", str(cfg), "--obs", "worker-run"]) == 1
    assert "belongs to another decision" in capsys.readouterr().err
    assert router.show_route(plan["route_id"])["route_status"] == "routed"


def test_stop_omits_worker_closed_with_note(separate_store, monkeypatch, capsys):
    repo, _, cfg, router = separate_store
    rid = _cli_plan(router)["route_id"]
    flags = ["--config", str(cfg), "--no-user-config"]
    assert main(["exec", rid, *flags, "--no-channel", "--", "true"]) == 0
    assert main(["close", rid, *flags, "--status", "done", "--note", "Measured separately"]) == 0
    capsys.readouterr()
    assert _hook(monkeypatch, capsys, cfg, "stop", "claude", {"session_id": SESSION, "cwd": str(repo)}) == {}
