"""A small machine with all three hosts, read by snapshots in separate processes (#282).

`build` lays the state out below the directories the environment names, so a child process started
with the same environment reads the same machine. `read_in_new_process` runs one snapshot in a new
process and reports the snapshot and every file that process opened.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import sys

from agroute import Router

from test_agy_native_tracker import (
    IDLE, ROOT as AGY_ROOT, RUNNING as AGY_RUNNING, AgyState, _seed, _task_launch,
)
from test_claude_native_tracker import BOOT, PROJECT, SESSION as CLAUDE_SESSION, _Runtime
from test_codex_native_tracker import CodexState, _spawn_source
from test_howhard_payloads_sqlite import _insert_howhard_v9_decision

NOW = "2026-12-13T10:00:00Z"
AGY_TASK = "22222222-0000-4000-8000-00000000000b"
CODEX_OWNER = "01a261aa-ec4a-7082-a793-000000000001"
CODEX_RUNNING = "01a26cec-077c-7051-a082-0000000000a1"
CODEX_DONE = "01a26cec-077c-7051-a082-0000000000a2"
CHILD = Path(__file__).with_name("snapshot_child.py")

CONFIG = """
[routing]
default_host = "codex"
[agents.codex]
native_candidates = [{ model = "gpt-5.4", effort = "high" }]
cli_candidates = [{ model = "gpt-5.4", effort = "high" }]
"""


@dataclass
class World:
    base: Path
    cfg: Path
    repos: dict[str, Path]
    routes: dict[str, str]
    decisions: dict[str, str]
    codex: CodexState
    agy: AgyState
    claude_projects: Path
    claude_machine: _Runtime
    spool: Path
    sources: dict[str, Path] = field(default_factory=dict)

    @property
    def cache(self) -> Path:
        return self.spool / "snapshot-cache"

    def claude_meta(self, agent_id: str, *, finished: bool, pad: int = 0) -> Path:
        sub = self.claude_projects / PROJECT / CLAUDE_SESSION / "subagents"
        sub.mkdir(parents=True, exist_ok=True)
        path = sub / f"agent-{agent_id}.meta.json"
        body = {"toolUseId": f"toolu_{agent_id}", "description": "w", "model": "opus", "requestShape": "background"}
        if finished:
            body["finished"] = True
        path.write_text(json.dumps(body) + " " * pad, encoding="utf-8")
        return path

    def codex_rollout(self, route_id: str) -> list[dict]:
        return [{
            "type": "response_item",
            "payload": {"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": f"Run checks\n\nagroute-route: {route_id}"}]},
        }]

    def claude_env(self) -> dict[str, str]:
        """What makes a child read the fixture's claude processes instead of this machine's."""
        return {"SNAPSHOT_CHILD_CLAUDE_PROC": str(self.claude_machine.proc),
                "SNAPSHOT_CHILD_CLAUDE_TASKS": str(self.claude_machine.tasks)}

    def close(self) -> None:
        self.codex.close()
        self.agy.close()


def _router(repo: Path) -> Router:
    (repo / ".git" / "howhard").mkdir(parents=True, exist_ok=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(CONFIG, encoding="utf-8")
    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set("codex", session_used_pct=10.0, weekly_used_pct=10.0, now="2026-12-13T09:00:00Z")
    return router


def build(base: Path) -> World:
    """Two repositories, a route owned by a session of each host, and each host's runtime state."""
    repos = {name: base / name for name in ("one", "two")}
    routers = {name: _router(repo) for name, repo in repos.items()}
    routes: dict[str, str] = {}
    decisions: dict[str, str] = {}
    for n, (name, host, session, key) in enumerate((
        ("one", "codex", CODEX_OWNER, "codex"), ("one", "agy", AGY_ROOT, "agy"),
        ("two", "claude", CLAUDE_SESSION, "claude"), ("one", "codex", CODEX_OWNER, "closed"),
    )):
        decision, _ = _insert_howhard_v9_decision(
            repos[name] / ".git" / "howhard", task_text=f"Task of the {key} route",
            created_at=f"2026-12-13T09:0{n}:00+00:00", giant_bytes=2_000,
        )
        decisions[key] = decision
        routes[key] = routers[name].plan(
            host, {"decision_id": decision, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
            prompt=f"work for {host}", session_id=session, now=f"2026-12-13T09:0{n}:30Z",
        )["route_id"]
    # One route is over, and one decision was never planned: neither can change any more.
    routers["one"].close_route(routes["closed"], status="done", now="2026-12-13T09:05:00Z")
    decisions["unplanned"], _ = _insert_howhard_v9_decision(
        repos["two"] / ".git" / "howhard", task_text="A decision nobody planned",
        created_at="2026-12-13T09:06:00+00:00", giant_bytes=2_000,
    )

    world = World(
        base=base, cfg=repos["one"] / "agroute.toml", repos=repos, routes=routes, decisions=decisions,
        codex=CodexState(Path(os.environ["AGROUTE_CODEX_STATE_DIR"])),
        agy=AgyState(Path(os.environ["AGROUTE_AGY_STATE_DIR"])),
        claude_projects=Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects",
        claude_machine=_Runtime(base),
        spool=Path(os.environ["AGROUTE_SPOOL_DIR"]),
    )
    codex = world.codex
    codex.add_thread(CODEX_OWNER, source="cli", cwd=repos["one"])
    codex.hold_lock(CODEX_OWNER)
    world.sources["codex-running"] = codex.add_thread(
        CODEX_RUNNING, source=_spawn_source(CODEX_OWNER), cwd=repos["one"],
        rollout_records=world.codex_rollout(routes["codex"]),
    )
    codex.add_turn(CODEX_RUNNING, status="inProgress", started_at=1797120020)
    codex.hold_lock(CODEX_RUNNING)
    world.sources["codex-done"] = codex.add_thread(
        CODEX_DONE, source=_spawn_source(CODEX_OWNER), cwd=repos["one"], rollout_records=world.codex_rollout("route-0123456789ab"),
    )
    codex.add_turn(CODEX_DONE, status="completed", started_at=1797120020, completed_at=1797120050)

    _seed(world.agy)
    system = world.agy.system(AGY_ROOT)
    world.sources["agy-subagent"] = system / "subagents" / f"{AGY_RUNNING}.json"
    world.sources["agy-roster"] = system / "swarm" / "members.json"
    # An idle child with a background command still running: its transcript says whether it ended.
    world.agy.conversation(AGY_TASK, status=IDLE, parent=AGY_ROOT)
    world.agy.subagent(AGY_ROOT, AGY_TASK)
    _task_launch(world.agy, child=AGY_TASK)
    world.sources["agy-tasks"] = world.agy.system(AGY_TASK) / "logs" / "transcript.jsonl"

    # A live claude process holds the session, in a process table of the fixture's own.
    world.claude_machine.boot()
    world.claude_machine.claude_process(4242, CLAUDE_SESSION, started=BOOT + 500)
    world.sources["claude-finished"] = world.claude_meta("done", finished=True)
    world.sources["claude-open"] = world.claude_meta("open", finished=False, pad=32)
    for name, repo in repos.items():
        world.sources[f"receipts-{name}"] = repo / ".git" / "howhard" / "payloads.sqlite3"
    return world


def read_in_new_process(world: World, *, env: dict[str, str] | None = None, wait: bool = True):
    """One snapshot of all repositories in a new process.

    `{"snapshot": ..., "opened": [files], "summaries": [decisions whose receipt summary was looked up]}`.
    """
    child = subprocess.Popen(
        [sys.executable, str(CHILD), str(world.cfg), str(world.repos["one"]), NOW],
        env={**os.environ, **world.claude_env(), **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return finish(child) if wait else child


def finish(child: subprocess.Popen) -> dict:
    out, err = child.communicate(timeout=120)
    assert child.returncode == 0, err
    return json.loads(out)


def opened(result: dict, path: Path) -> bool:
    """Whether the process behind `result` opened the file at `path`, by its path or one directory at a time."""
    entries = result["opened"]
    if any(entry in (str(path), os.path.realpath(path)) for entry in entries):
        return True
    steps = list(path.parts[-4:])
    return any(entries[at:at + len(steps)] == steps for at in range(len(entries)))


def queried(result: dict, database: Path) -> bool:
    """Whether the process behind `result` opened `database` as a SQLite database, not just its header."""
    return any(entry.startswith("file:") and str(database) in entry for entry in result["opened"])
