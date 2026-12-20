"""Run one snapshot of all repositories; print it with the files opened and the summaries looked up (#282).

Started by `snapshot_world.read_in_new_process` with the environment of the test that built the state.
"""

import json
import os
import sys

OPENED: list[str] = []


def _note(event: str, args: tuple) -> None:
    if event in ("open", "sqlite3.connect") and args and isinstance(args[0], (str, bytes, os.PathLike)):
        OPENED.append(os.fsdecode(args[0]))


sys.addaudithook(_note)

from agroute import Router  # noqa: E402
from agroute.adapters import get_adapter  # noqa: E402

for agent in ("codex", "claude", "agy"):  # never an ambient provider, as in the test process
    get_adapter(agent).probe_usage = lambda cwd: {"session_5h": {"used_pct": 0, "reset_at": None}}
    get_adapter(agent).probe_plan_tier = lambda cwd: None

if os.environ.get("SNAPSHOT_CHILD_CLAUDE_PROC"):  # the fixture's claude processes, not this machine's
    from pathlib import Path

    _claude = get_adapter("claude")
    _real_tracker = _claude.native_agent_tracker
    _claude.native_agent_tracker = lambda **paths: _real_tracker(
        proc_root=Path(os.environ["SNAPSHOT_CHILD_CLAUDE_PROC"]),
        tasks_root=Path(os.environ["SNAPSHOT_CHILD_CLAUDE_TASKS"]), **paths,
    )

if os.environ.get("SNAPSHOT_CHILD_NO_ZSTD"):  # a machine whose zstd cannot read the receipts
    import agroute.route_store as route_store

    route_store._decompress_zstd = lambda _blob: None

SUMMARIES: list[str] = []
import agroute.routes as routes  # noqa: E402

_real_summary = routes.decision_summary


def _noting_summary(root, decision_id, *args, **kwargs):
    SUMMARIES.append(decision_id)
    return _real_summary(root, decision_id, *args, **kwargs)


routes.decision_summary = _noting_summary

config, project, now = sys.argv[1:4]
snapshot = Router(config, project=project, include_user_config=False).snapshot(now=now)
json.dump({"snapshot": snapshot, "opened": OPENED, "summaries": SUMMARIES}, sys.stdout, default=str)
