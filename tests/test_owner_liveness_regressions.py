"""Owner discovery and route liveness regressions at public boundaries (#233)."""

from pathlib import Path
import json
import os

import pytest

from agroute.cli import main
from agroute.hooks import link_native_launch
from agroute.liveness import capture_process_identity, discover_owner_process
from agroute.route_store import append_route_records
from test_model_route_protocol import env, _hook, _plan


def _proc(proc: Path, pid: int, ppid: int, argv: list[str], nspid: str | None = None):
    directory = proc / str(pid)
    directory.mkdir(parents=True, exist_ok=True)
    name = Path(argv[0]).name.lstrip("-")
    fields = ["S", str(ppid)] + ["0"] * 17 + [str(pid * 10)]
    (directory / "stat").write_text(f"{pid} ({name}) " + " ".join(fields))
    (directory / "comm").write_text(name)
    (directory / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
    if nspid is not None:
        (directory / "status").write_text(f"Name:\t{name}\nNSpid:\t{nspid}\n")


@pytest.mark.parametrize("filename", ["codex.exe", "Codex.cmd", "codex.ps1", r"data\codex", "CODEX"])
def test_linux_file_operand_is_not_a_windows_cli_worker(tmp_path, filename):
    from agroute.liveness import discover_live_cli_worker_process

    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["bash"])
    _proc(proc, 11, 10, ["tail", "-f", filename, "exec"])
    assert discover_live_cli_worker_process("codex", owner_pid=10, proc_root=proc) is None


@pytest.mark.parametrize("argv", [
    ["node", "codex.js", "exec"],
    ["node", "Codex", "exec"],
    ["python3", "agr-script.py", "plan"],
    ["python3", "-m", "agroute", "plan"],
    ["tmux.exe"],
    ["explorer"],
    ["pwsh", "-c", "task"],
    ["agroute", "plan"],
])
def test_posix_owner_names_keep_their_original_meaning(tmp_path, argv):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["bash"])
    _proc(proc, 11, 10, argv)
    _proc(proc, 12, 11, ["agr", "plan"])
    assert discover_owner_process(12, proc_root=proc) == capture_process_identity(11, proc_root=proc)


def test_windows_javascript_agroute_shim_remains_transient():
    from test_win32_liveness import _FakeWin32ProcessEnv

    env = _FakeWin32ProcessEnv()
    env.add_proc(10, 0, "bash.exe", cmd_line="bash.exe", creation_time=134_100_000_000_010_000)
    env.add_proc(11, 10, "node.exe", cmd_line="node.exe -- agroute.js --print", creation_time=134_100_000_000_020_000)
    env.add_proc(12, 11, "agr.exe", cmd_line="agr.exe plan", creation_time=134_100_000_000_030_000)
    assert discover_owner_process(12, win32_api=env.api())["pid"] == 10


def test_posix_custom_adapter_does_not_gain_a_normalized_alias(tmp_path, monkeypatch):
    from agroute.adapters import CodexAdapter, default_registry
    from agroute.liveness import discover_live_cli_worker_process

    class ReviewAdapter(CodexAdapter):
        name = "review"
        cli_binary = "-review"

    monkeypatch.setitem(default_registry._adapters, "review", ReviewAdapter())
    proc = tmp_path / "proc"
    _proc(proc, 10, 1, ["bash"])
    _proc(proc, 11, 10, ["review", "exec"])
    assert discover_live_cli_worker_process("review", owner_pid=10, proc_root=proc) is None


def test_posix_worker_comm_trims_dash_before_label(tmp_path):
    from agroute.liveness import discover_live_cli_worker_process

    proc = tmp_path / "proc"
    _proc(proc, 10, 1, ["bash"])
    _proc(proc, 11, 10, ["alias", "exec"])
    (proc / "11" / "comm").write_text("- codex (x)")
    assert discover_live_cli_worker_process("codex", owner_pid=10, proc_root=proc)["pid"] == 11


def test_posix_worker_can_have_an_unreadable_owner_row(tmp_path):
    from agroute.liveness import discover_live_cli_worker_process

    proc = tmp_path / "proc"
    _proc(proc, 11, 10, ["codex", "exec"])
    assert discover_live_cli_worker_process("codex", owner_pid=10, proc_root=proc)["pid"] == 11


@pytest.mark.parametrize("options", [["-c"], ["-lc"], ["-cl"], ["-elc"], ["-eucl"], ["--login", "-c"], ["-o", "pipefail", "-lc"], ["-eu", "-o", "pipefail", "-c"], ["+o", "pipefail", "-c"]])
def test_command_shell_bundles_select_managed_daemon(tmp_path, options):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["codex", "app-server", "--managed-daemon"])
    _proc(proc, 11, 10, ["/bin/bash", *options, "agr plan && jq ."])
    _proc(proc, 12, 11, ["agr", "plan"])
    assert discover_owner_process(12, proc_root=proc) == capture_process_identity(10, proc_root=proc)


@pytest.mark.parametrize("argv", [["bash"], ["-bash"], ["bash", "-l"], ["bash", "-i"], ["bash", "--login"], ["bash", "+o", "pipefail"], ["zsh"]])
def test_interactive_shells_remain_owners(tmp_path, argv):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, argv)
    _proc(proc, 11, 10, ["agr", "plan"])
    assert discover_owner_process(11, proc_root=proc) == capture_process_identity(10, proc_root=proc)


def test_all_transient_processes_have_no_owner(tmp_path):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["bash", "-c", "agr plan"])
    _proc(proc, 11, 10, ["agr", "plan"])
    assert discover_owner_process(11, proc_root=proc) is None
    assert capture_process_identity(11, proc_root=proc)["pid"] == 11


@pytest.mark.parametrize("pid1,nspid", [(["sandbox-init"], "11")])
def test_namespace_local_owner_is_not_recorded(tmp_path, pid1, nspid):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, pid1)
    _proc(proc, 10, 1, ["bash", "-l"])
    _proc(proc, 11, 10, ["agr", "plan"], nspid=nspid)
    assert discover_owner_process(11, proc_root=proc) is None
    assert capture_process_identity(10, proc_root=proc)["pid"] == 10


@pytest.mark.parametrize("namespace", [False, True])
def test_post_tool_spawn_links_route_planned_under_shell(env, tmp_path, monkeypatch, capsys, namespace):
    from agroute import router as router_module
    from agroute import routes

    router, repo, cfg = env
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["sandbox-init"] if namespace else ["systemd"])
    _proc(proc, 10, 1, ["codex", "app-server", "--managed-daemon"])
    _proc(proc, 11, 10, ["/bin/bash", "-lc", "agr plan && jq ."])
    _proc(proc, 12, 11, ["agr", "plan"])
    monkeypatch.setattr(router_module, "discover_owner_process", lambda pid: discover_owner_process(pid, proc_root=proc))
    monkeypatch.setattr(routes, "is_process_alive", lambda identity: identity["pid"] == 10)
    plan = router.plan("codex", {"decision_id": "1" * 64,
        "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="do the work", session_id="coordinator-session", caller_pid=11,
        now="2026-12-01T00:01:00Z")
    assert plan.get("owner_process") == (None if namespace else capture_process_identity(10, proc_root=proc))
    params = plan["invocation"]["parameters"]
    _hook(monkeypatch, capsys, cfg, "post-tool", "codex", {
        "session_id": "coordinator-session", "cwd": str(repo), "tool_name": "spawn_agent",
        "tool_input": params, "tool_response": {"agent_id": "child-1"},
    })
    shown = router.show_route(plan["route_id"], all_repos=False)
    assert shown["subagent_id"] == "child-1"
    assert shown["route_status"] == "routed"


@pytest.mark.parametrize("worker", ["native", "native_with_dead_worker", "wrapped"])
@pytest.mark.parametrize("needs_review", [False, True])
def test_dead_owner_does_not_override_live_worker(env, monkeypatch, worker, needs_review):
    from agroute import routes

    router, _, _ = env
    plan = router.plan("codex", {"decision_id": "a" * 64,
        "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
        "needs_review": needs_review, "cap_met": True}, prompt="do the work",
        session_id="coordinator-session", now="2026-12-01T00:01:00Z")
    rid = plan["route_id"]
    # Preserve a real PID but use a mismatching start token to model a dead owner.
    dead = {"pid": os.getpid(), "start_token": "not-the-start-token", "boot_id": None}
    records = [{"format": "agroute-route-attach-v1", "route_id": rid, "owner_process": dead}]
    if worker == "native_with_dead_worker":
        records.append({"format": "agroute-route-attach-v1", "route_id": rid, "worker_process": dead})
    if worker == "wrapped":
        records.append({"format": "agroute-route-attach-v1", "route_id": rid,
                        "worker_process": capture_process_identity(os.getpid())})
    append_route_records(router.config.state_root, records)
    if worker.startswith("native"):
        monkeypatch.setattr(routes, "_batch_tracker_events", lambda requests, reads=None: [[{
            "format": "agroute-agent-event-v1", "host": "codex", "agent_id": "child",
            "route_id": rid, "event": "started", "source": "tracker:test", "at": "2026-12-01T01:00:00Z",
        }] for _ in requests])
    shown = router.show_route(rid, all_repos=False)
    assert shown["owner_alive"] is False
    assert shown["route_status"] == ("review" if needs_review else "routed")
    assert shown["run_state"] == "running"
    router.close_route(rid, status="cancelled", now="2026-12-01T02:00:00Z")
    assert router.show_route(rid, all_repos=False)["route_status"] == "cancelled"


@pytest.mark.parametrize("argv", [["bash", "--", "-c"], ["bash", "script.sh"]])
def test_shell_script_operands_are_not_owners(tmp_path, argv):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["codex", "app-server", "--managed-daemon"])
    _proc(proc, 11, 10, argv)
    _proc(proc, 12, 11, ["agr", "plan"])
    assert discover_owner_process(12, proc_root=proc) == capture_process_identity(10, proc_root=proc)


def test_daemon_precedes_ancestor_service_manager(tmp_path):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["supervisord"])
    _proc(proc, 11, 10, ["codex", "app-server", "--managed-daemon"])
    _proc(proc, 12, 11, ["bash", "-lc", "agr plan"])
    _proc(proc, 13, 12, ["agr", "plan"])
    assert discover_owner_process(13, proc_root=proc) == capture_process_identity(11, proc_root=proc)


@pytest.mark.parametrize("init,expected", [("sandbox-init", None), ("openrc-init", 11)])
def test_pid_one_evidence_survives_supervisor_boundary(tmp_path, init, expected):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, [init])
    _proc(proc, 10, 1, ["tmux"])
    _proc(proc, 11, 10, ["codex"] if expected else ["bash", "-l"])
    _proc(proc, 12, 11, ["agr", "plan"])
    assert discover_owner_process(12, proc_root=proc) == (
        None if expected is None else capture_process_identity(expected, proc_root=proc)
    )


def test_nested_caller_local_pid_does_not_bind_host_pid(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 11, 1, ["unrelated-host-process"])
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "status").write_text("Name:\tagr\nNSpid:\t1002\t12\n")
    monkeypatch.setattr("agroute.liveness.os.getpid", lambda: 12)
    monkeypatch.setattr("agroute.liveness.os.getppid", lambda: 11)
    assert discover_owner_process(11, proc_root=proc) is None


def test_host_procfs_keeps_visible_host_daemon_for_nested_child(tmp_path):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 900, 1, ["codex", "app-server", "--managed-daemon"], "900")
    _proc(proc, 1001, 900, ["bash", "-lc", "agr plan"], "1001 11")
    assert discover_owner_process(1001, proc_root=proc) == capture_process_identity(900, proc_root=proc)


def test_cli_plan_uses_parent_and_explicit_pid_in_namespace(env, tmp_path, monkeypatch, capsys):
    from agroute import router as router_module

    router, _, cfg = env
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["sandbox-init"])
    _proc(proc, 10, 1, ["bash", "-l"])
    _proc(proc, 11, 10, ["bash", "-lc", "agr plan"])
    monkeypatch.setattr(router_module.os, "getppid", lambda: 11)
    calls = []
    def discover(pid):
        calls.append(pid)
        return discover_owner_process(pid, proc_root=proc)
    monkeypatch.setattr(router_module, "discover_owner_process", discover)
    monkeypatch.setattr(router_module, "capture_process_identity", lambda pid: capture_process_identity(pid, proc_root=proc))
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({"decision_id": "b" * 64,
        "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}}))
    args = ["plan", "--host", "codex", "--decision", str(decision), "--prompt", "work",
            "--config", str(cfg), "--no-user-config", "--json", "--now", "2026-12-01T00:01:00Z"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out).get("owner_process") is None
    assert calls == [11]
    assert main([*args, "--pid", "10"]) == 0
    assert json.loads(capsys.readouterr().out)["owner_process"] == capture_process_identity(10, proc_root=proc)
    assert calls == [11]


@pytest.mark.parametrize("owner", ["absent", "live", "dead"])
def test_running_native_with_expired_worker_is_open_for_any_owner(env, monkeypatch, owner):
    from agroute import router as router_module
    from agroute import routes

    router, _, _ = env
    if owner == "absent":
        monkeypatch.setattr(router_module, "discover_owner_process", lambda pid: None)
    plan = _plan(router, "codex", "gpt-6.2-sol", "high", 1)
    rid = plan["route_id"]
    dead = {"pid": os.getpid(), "start_token": "expired", "boot_id": None}
    records = []
    if owner == "dead":
        records.append({"format": "agroute-route-attach-v1", "route_id": rid, "owner_process": dead})
    elif owner == "live":
        records.append({"format": "agroute-route-attach-v1", "route_id": rid,
                        "owner_process": capture_process_identity(os.getpid())})
    records.append({"format": "agroute-route-attach-v1", "route_id": rid, "worker_process": dead})
    append_route_records(router.config.state_root, records)
    monkeypatch.setattr(routes, "_batch_tracker_events", lambda requests, reads=None: [[{
        "format": "agroute-agent-event-v1", "host": "codex", "agent_id": "child",
        "route_id": rid, "event": "started", "source": "tracker:test", "at": "2026-12-01T01:00:00Z",
    }] for _ in requests])
    shown = router.show_route(rid, all_repos=False)
    assert (shown["route_status"], shown["run_state"]) == ("routed", "running")


@pytest.mark.parametrize("start,open_route", [
    ("2026-12-01T01:00:00Z", True),
    ("2026-12-01T00:30:00Z", False),
    ("2026-12-01T00:20:00Z", False),
])
def test_newer_native_start_reopens_ended_route_and_links(env, start, open_route):
    router, repo, _ = env
    plan = _plan(router, "codex", "gpt-6.2-sol", "high", 1)
    rid = plan["route_id"]
    dead = {"pid": os.getpid(), "start_token": "expired", "boot_id": None}
    append_route_records(router.config.state_root, [
        {"format": "agroute-route-attach-v1", "route_id": rid, "owner_process": dead},
        {"format": "agroute-route-ended-v1", "route_id": rid, "ended_at": "2026-12-01T00:30:00Z"},
        {"format": "agroute-agent-event-v1", "host": "codex", "agent_id": "child",
         "route_id": rid, "event": "started", "source": "tracker:test", "at": start},
    ])
    shown = router.show_route(rid, all_repos=False)
    assert (shown["route_status"], shown["run_state"]) == (
        ("routed", "running") if open_route else ("stale", "ended")
    )
    link = link_native_launch(router.config, {"cwd": str(repo)}, host="codex", tool="spawn_agent",
                              session_id="coordinator-session", launch_input=plan["invocation"]["parameters"])
    assert link.route_id == (rid if open_route else None)


def test_two_native_agents_count_with_expired_worker(env, monkeypatch):
    from agroute import routes

    router, _, _ = env
    plan = _plan(router, "codex", "gpt-6.2-sol", "high", 1)
    rid = plan["route_id"]
    dead = {"pid": os.getpid(), "start_token": "expired", "boot_id": None}
    append_route_records(router.config.state_root, [
        {"format": "agroute-route-attach-v1", "route_id": rid, "owner_process": dead, "worker_process": dead},
    ])
    monkeypatch.setattr(routes, "_batch_tracker_events", lambda requests, reads=None: [[{
        "format": "agroute-agent-event-v1", "host": "codex", "agent_id": f"child-{n}",
        "route_id": rid, "event": "started", "source": "tracker:test", "at": "2026-12-01T01:00:00Z",
    } for n in (1, 2)] for _ in requests])
    snapshot = router.snapshot(all_repos=False, now="2026-12-01T01:30:00Z")
    assert snapshot["running_verified_count"] == 2


@pytest.mark.parametrize("options,expected", [
    (["--rcfile", "/dev/null", "-i"], 11),
    (["--init-file", "/tmp/rc"], 11),
    (["-O", "globstar", "-i"], 11),
    (["+O", "globstar", "-i"], 11),
    (["--rcfile", "/dev/null", "-c", "agr plan"], 10),
    (["--init-file", "/dev/null", "-lc", "agr plan"], 10),
    (["-O", "globstar", "-c", "agr plan"], 10),
])
def test_shell_options_with_arguments_preserve_owner_selection(tmp_path, options, expected):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["codex", "app-server", "--managed-daemon"])
    _proc(proc, 11, 10, ["bash", *options])
    _proc(proc, 12, 11, ["agr", "plan"])
    assert discover_owner_process(12, proc_root=proc) == capture_process_identity(expected, proc_root=proc)
