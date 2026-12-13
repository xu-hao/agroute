"""Owner discovery and route liveness regressions at public boundaries (#233)."""

from pathlib import Path
import os

import pytest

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


@pytest.mark.parametrize("options", [["-c"], ["-lc"], ["-cl"], ["-elc"], ["-euoc"], ["--login", "-c"]])
def test_command_shell_bundles_select_managed_daemon(tmp_path, options):
    proc = tmp_path / "proc"
    _proc(proc, 1, 0, ["systemd"])
    _proc(proc, 10, 1, ["codex", "app-server", "--managed-daemon"])
    _proc(proc, 11, 10, ["/bin/bash", *options, "agr plan && jq ."])
    _proc(proc, 12, 11, ["agr", "plan"])
    assert discover_owner_process(12, proc_root=proc) == capture_process_identity(10, proc_root=proc)


@pytest.mark.parametrize("argv", [["bash"], ["-bash"], ["bash", "-l"], ["bash", "--login"], ["zsh"], ["bash", "--", "-c"]])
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


@pytest.mark.parametrize("pid1,nspid", [(["sandbox-init"], "11"), (["systemd"], "1001 11")])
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
    monkeypatch.setattr(router_module, "discover_owner_process", lambda pid: discover_owner_process(12, proc_root=proc))
    monkeypatch.setattr(routes, "is_process_alive", lambda identity: identity["pid"] == 10)
    plan = _plan(router, "codex", "gpt-6.2-sol", "high", 1)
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
        monkeypatch.setattr(routes, "_tracker_events", lambda sessions: [{
            "format": "agroute-agent-event-v1", "host": "codex", "agent_id": "child",
            "route_id": rid, "event": "started", "source": "tracker:test", "at": "2026-12-01T01:00:00Z",
        }])
    shown = router.show_route(rid, all_repos=False)
    assert shown["owner_alive"] is False
    assert shown["route_status"] == ("review" if needs_review else "routed")
    assert shown["run_state"] == "running"
    router.close_route(rid, status="cancelled", now="2026-12-01T02:00:00Z")
    assert router.show_route(rid, all_repos=False)["route_status"] == "cancelled"
