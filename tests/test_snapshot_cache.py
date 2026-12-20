"""What one process derived from unchanged files is there for the next one (#282)."""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import pickle
import shutil
import sqlite3
import subprocess
import sys
import threading
import zlib

import pytest

import agroute
from agroute import Router, native_codex, routes, snapshot_cache, source_reads
from agroute.adapters import get_adapter
from agroute.cli import main
from agroute.liveness import capture_process_identity
from agroute.native_agy import AgyNativeTracker
from agroute.native_claude import default_state_root
from agroute.native_codex import CodexNativeTracker
from agroute.route_store import append_route_records

import snapshot_world
from snapshot_world import (
    AGY_ROOT, CLAUDE_SESSION, CODEX_DONE, CODEX_OWNER, CODEX_RUNNING, NOW, finish, opened, queried,
    read_in_new_process,
)
from test_agy_native_tracker import DEAD_ROOT, AgyState, _seed
from test_claude_native_tracker import OTHER_SESSION, _Runtime
from test_codex_native_tracker import CodexState, _spawn_source
from test_howhard_payloads_sqlite import _insert_howhard_v9_decision

pytestmark = pytest.mark.skipif(not Path("/proc/locks").is_file(), reason="needs Linux /proc/locks")

FILES = ("codex-running", "codex-done", "agy-subagent", "agy-roster", "agy-tasks", "claude-finished", "claude-open")


@pytest.fixture(autouse=True)
def _no_kept_results():
    source_reads.KEPT.clear()
    yield
    source_reads.KEPT.clear()


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "home").mkdir()
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(tmp_path / "codex-runtime"))
    built = snapshot_world.build(tmp_path / "work")
    yield built
    built.close()


def _databases(world) -> list[Path]:
    return [world.codex.state_db, world.codex.history_db, world.agy.db, world.sources["receipts-one"],
            world.sources["receipts-two"]]


def _cache_files(world) -> list[Path]:
    return sorted(world.cache.iterdir())


def _without_cache(world) -> dict:
    """What a process with no cache at all reads: the reference every cached read must equal."""
    shutil.rmtree(world.cache, ignore_errors=True)
    return read_in_new_process(world)["snapshot"]


def _cache_text(world) -> bytes:
    return b"".join(path.read_bytes() for path in _cache_files(world))


def _router_here(world, monkeypatch) -> Router:
    """A router of this process that sees the fixture's claude processes, as the child processes do."""
    claude = get_adapter("claude")
    real_tracker = claude.native_agent_tracker
    monkeypatch.setattr(claude, "native_agent_tracker", lambda **paths: real_tracker(
        proc_root=world.claude_machine.proc, tasks_root=world.claude_machine.tasks, **paths))
    return Router(world.cfg, project=world.repos["one"], include_user_config=False)


# -- a new process starts from what the last one read ----------------------------------------------------


def test_a_new_process_reads_no_unchanged_rollout_receipt_or_task_file(world):
    first = read_in_new_process(world)
    second = read_in_new_process(world)

    # The first process had nothing to start from and read every source; the second read none of them.
    for name in FILES:
        assert opened(first, world.sources[name]), name
        assert not opened(second, world.sources[name]), name
    for database in _databases(world):
        assert queried(first, database), database.name
        assert not queried(second, database), database.name
    assert second["snapshot"] == first["snapshot"]
    assert {route["route_id"] for route in first["snapshot"]["routes"]} >= set(world.routes.values())
    # A route that is over and a decision that was never planned are taken as the first process built
    # them. A route that may still be running is built again from its records, by every process.
    assert set(first["summaries"]) == set(world.decisions.values())
    assert world.decisions["codex"] in second["summaries"]
    assert not {world.decisions["closed"], world.decisions["unplanned"]} & set(second["summaries"])
    # One file of tracker facts and one per repository, readable by their owner only.
    assert len(_cache_files(world)) == 3
    assert all(path.stat().st_mode & 0o077 == 0 for path in [world.cache, *_cache_files(world)])
    # Nothing changed, so the second process wrote nothing.
    stamps = {path: path.stat().st_mtime_ns for path in _cache_files(world)}
    read_in_new_process(world)
    assert {path: path.stat().st_mtime_ns for path in _cache_files(world)} == stamps


def test_the_tracker_facts_hold_no_prompt_or_message_text(world):
    read_in_new_process(world)
    facts = (world.cache / snapshot_cache.FACTS_FILE).read_bytes()
    for text in (b"Run checks", b"Fix the parser", b"Command: run checks", b"work for"):
        assert text not in facts


def _same_size(path: Path, content: bytes) -> None:
    """Replace the content of `path` with as many bytes, leaving its modified time as it was."""
    before = path.stat()
    assert len(content) <= before.st_size
    path.write_bytes(content + b" " * (before.st_size - len(content)))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def _relink_rollout(world):
    path = world.sources["codex-running"]
    _same_size(path, path.read_bytes().replace(world.routes["codex"].encode(), world.routes["agy"].encode()))
    return path, True


def _kill_agy_subagent(world):
    path = world.sources["agy-subagent"]
    body = json.loads(path.read_text(encoding="utf-8"))
    body["state"] = "SUBAGENT_STATE_KILLED"
    body.pop("spawnStepIndex")
    _same_size(path, json.dumps(body, separators=(",", ":")).encode())
    return path, True


def _finish_claude_subagent(world):
    path = world.sources["claude-open"]
    body = json.loads(path.read_text(encoding="utf-8"))
    _same_size(path, json.dumps({**body, "finished": True}).encode())
    return path, True


def _append_agy_task(world):
    world.agy.transcript_step(snapshot_world.AGY_TASK, {
        "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
        "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-09T18:11:00Z "
                   f"sender={snapshot_world.AGY_TASK}/task-7 priority=MESSAGE_PRIORITY_HIGH "
                   "content=The command exited with code 0.\n</SYSTEM_MESSAGE>",
    })
    return world.sources["agy-tasks"], True


def _plan_another_route(world):
    hh_root = world.repos["one"] / ".git" / "howhard"
    decision, _ = _insert_howhard_v9_decision(
        hh_root, task_text="A task planned later", created_at="2026-12-13T09:03:00+00:00", giant_bytes=2_000,
    )
    Router(world.cfg, project=world.repos["one"], include_user_config=False).plan(
        "codex", {"decision_id": decision, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="later work", session_id=CODEX_OWNER, now="2026-12-13T09:03:30Z",
    )
    return None, True


def _complete_codex_turn(world):
    with closing(sqlite3.connect(world.codex.history_db)) as con:
        con.execute("UPDATE thread_turns SET status = 'completed', completed_at = 1797120090 WHERE thread_id = ?",
                    (CODEX_RUNNING,))
        con.commit()
    return None, True


@pytest.mark.parametrize("change", [
    _relink_rollout, _kill_agy_subagent, _finish_claude_subagent, _append_agy_task, _plan_another_route,
    _complete_codex_turn,
])
def test_a_source_changed_between_two_processes_is_read_again(world, change):
    first = read_in_new_process(world)

    changed_file, shows = change(world)
    second = read_in_new_process(world)

    if changed_file is not None:
        assert opened(second, changed_file)
    assert (second["snapshot"] != first["snapshot"]) == shows
    assert second["snapshot"] == _without_cache(world)


def test_who_is_alive_is_never_taken_from_the_cache(world):
    first = read_in_new_process(world)["snapshot"]
    assert first["running_verified_count"] >= 2

    # The owners go away. No file changes: only the locks they held are gone.
    world.codex.release_lock(CODEX_RUNNING)
    world.agy.release(AGY_ROOT)
    gone = read_in_new_process(world)

    assert not any(opened(gone, world.sources[name]) for name in FILES)
    assert gone["snapshot"]["running_verified_count"] < first["running_verified_count"]
    assert gone["snapshot"] == _without_cache(world)

    # And back: the cache written while they were gone does not keep them gone.
    read_in_new_process(world)
    world.codex.hold_lock(CODEX_RUNNING)
    world.agy.hold(AGY_ROOT)
    assert read_in_new_process(world)["snapshot"] == first


# -- the cache is disposable -----------------------------------------------------------------------------


def _truncated(path: Path, marker: Path) -> None:
    path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])


def _one_byte_changed(path: Path, marker: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) * 2 // 3] ^= 0x55
    path.write_bytes(bytes(data))


def _another_format(path: Path, marker: Path) -> None:
    data = path.read_bytes()
    path.write_bytes(b"agroute-snapshot-cache-v0 agroute=0.0.0 python=3.0\n" + data[data.index(b"\n") + 1:])


def _another_shape(path: Path, marker: Path) -> None:
    assert snapshot_cache.save(path, {"not": ["what", "a", "process", "saves"], ("codex-rollout",): 1})


def _empty(path: Path, marker: Path) -> None:
    path.write_bytes(b"")


class _RunsACommand:
    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def __reduce__(self):
        return os.system, (f"touch {self.marker}",)


def _naming_a_command(path: Path, marker: Path) -> None:
    payload = pickle.dumps({("codex-rollout", "x"): (1, _RunsACommand(marker))}, protocol=5)
    path.write_bytes(snapshot_cache.magic() + snapshot_cache._FRAME.pack(len(payload), zlib.crc32(payload)) + payload)


@pytest.mark.parametrize("damage", [
    _truncated, _one_byte_changed, _another_format, _another_shape, _empty, _naming_a_command,
])
def test_an_unusable_cache_gives_the_same_result(world, tmp_path, damage):
    expected = read_in_new_process(world)["snapshot"]
    marker = tmp_path / "command-ran"
    for path in _cache_files(world):
        damage(path, marker)

    second = read_in_new_process(world)

    assert second["snapshot"] == expected
    assert not marker.exists()
    assert all(opened(second, world.sources[name]) for name in FILES)  # read again, not guessed
    # The process that found it unusable replaced it: the next one starts from a whole cache again.
    assert all(snapshot_cache.load(path) is not None for path in _cache_files(world))
    third = read_in_new_process(world)
    assert third["snapshot"] == expected
    assert not any(opened(third, world.sources[name]) for name in FILES)


def test_a_cache_file_that_is_a_symlink_is_not_followed(world, tmp_path):
    expected = read_in_new_process(world)["snapshot"]
    facts = world.cache / snapshot_cache.FACTS_FILE
    elsewhere = tmp_path / "elsewhere.bin"
    facts.rename(elsewhere)
    facts.symlink_to(elsewhere)
    assert snapshot_cache.load(facts) is None
    assert read_in_new_process(world)["snapshot"] == expected


def test_a_cache_written_by_other_agroute_source_is_not_read(world, tmp_path):
    def code(name: str, added: str = "") -> dict[str, str]:
        """A copy of the agroute that runs these tests, with the same version and maybe one more line."""
        root = tmp_path / name
        shutil.copytree(Path(agroute.__file__).parent, root / "agroute", ignore=shutil.ignore_patterns("__pycache__"))
        if added:
            with (root / "agroute" / "validation.py").open("a", encoding="utf-8") as handle:
                handle.write(added)
        return {"PYTHONPATH": os.pathsep.join(filter(None, [str(root), os.environ.get("PYTHONPATH")]))}

    def read(env: dict[str, str]) -> dict:
        result = read_in_new_process(world, env=env)
        copy = env["PYTHONPATH"].split(os.pathsep)[0]
        assert any(entry.startswith(copy) for entry in result["opened"])  # the process ran that copy
        return result

    def read_again(result: dict) -> bool:
        return all(opened(result, world.sources[name]) for name in FILES)

    def read_nothing(result: dict) -> bool:
        return not any(opened(result, world.sources[name]) for name in FILES)

    first = read_in_new_process(world)
    # The same source installed somewhere else is the same code: it starts from the cache.
    assert read_nothing(read(code("same")))
    # One more line in one module, under the same version number, is other code: it reads everything.
    changed = code("changed", "\n# a development build: the same version, another source\n")
    other = read(changed)
    assert read_again(other)
    assert other["snapshot"] == first["snapshot"]
    # It left its own cache, which it reads, and which the first code in turn does not.
    assert read_nothing(read(changed))
    assert read_again(read_in_new_process(world))


@pytest.mark.parametrize("what, mode", [("file", 0o620), ("file", 0o602), ("directory", 0o720), ("directory", 0o702)])
def test_a_cache_someone_else_could_have_written_is_not_read(tmp_path, what, mode):
    path = tmp_path / "cache" / "facts.bin"
    assert snapshot_cache.save(path, {"value": 1})
    assert snapshot_cache.load(path) == {"value": 1}

    os.chmod(path if what == "file" else path.parent, mode)

    assert snapshot_cache.load(path) is None
    if what == "directory":  # and nothing is saved where others can write
        before = {entry.name: entry.read_bytes() for entry in path.parent.iterdir()}
        assert snapshot_cache.save(path, {"value": 2}) is False
        assert {entry.name: entry.read_bytes() for entry in path.parent.iterdir()} == before
    else:  # a save replaces the file with one only its owner can write
        assert snapshot_cache.save(path, {"value": 2})
        assert path.stat().st_mode & 0o077 == 0
        assert snapshot_cache.load(path) == {"value": 2}


def test_a_cache_of_another_user_is_neither_read_nor_written(tmp_path, monkeypatch):
    path = tmp_path / "cache" / "facts.bin"
    assert snapshot_cache.save(path, {"value": 1})
    before = path.read_bytes()

    someone_else = os.geteuid() + 1
    monkeypatch.setattr(os, "geteuid", lambda: someone_else)

    assert snapshot_cache.load(path) is None
    assert snapshot_cache.save(path, {"value": 2}) is False
    assert [entry.name for entry in path.parent.iterdir()] == ["facts.bin"] and path.read_bytes() == before


def test_a_cache_directory_others_can_write_is_left_alone_by_a_snapshot(world):
    expected = read_in_new_process(world)["snapshot"]
    os.chmod(world.cache, 0o777)
    before = _tree(world.cache)

    second = read_in_new_process(world)

    assert second["snapshot"] == expected
    assert all(opened(second, world.sources[name]) for name in FILES)  # read again, not taken from there
    assert _tree(world.cache) == before


def test_two_processes_writing_at_once_both_leave_a_valid_cache(world):
    children = [read_in_new_process(world, wait=False) for _ in range(3)]
    results = [finish(child) for child in children]

    assert all(result["snapshot"] == results[0]["snapshot"] for result in results)
    assert len(_cache_files(world)) == 3
    assert all(snapshot_cache.load(path) is not None for path in _cache_files(world))
    after = read_in_new_process(world)
    assert after["snapshot"] == results[0]["snapshot"]
    assert not any(opened(after, world.sources[name]) for name in FILES)


def test_a_reader_never_sees_a_file_half_written(tmp_path):
    path = tmp_path / "cache" / "facts.bin"
    values = [{"writer": n, "rows": [n] * 20_000} for n in range(4)]
    assert snapshot_cache.save(path, values[0])
    stop = threading.Event()

    def write(value):
        while not stop.is_set():
            assert snapshot_cache.save(path, value)

    writers = [threading.Thread(target=write, args=(value,)) for value in values]
    for writer in writers:
        writer.start()
    try:
        seen = [snapshot_cache.load(path) for _ in range(300)]
    finally:
        stop.set()
        for writer in writers:
            writer.join()
    assert all(value in values for value in seen)
    assert [entry.name for entry in path.parent.iterdir()] == ["facts.bin"]


def test_entries_of_deleted_sources_and_unregistered_repositories_are_removed(world):
    read_in_new_process(world)
    facts = world.cache / snapshot_cache.FACTS_FILE

    def names(path: Path) -> bool:
        return any(str(path) in map(str, key) for key in snapshot_cache.load(facts))

    gone = [world.sources["codex-done"], world.sources["agy-subagent"], world.sources["claude-finished"]]
    assert all(names(path) for path in gone)
    assert len(_cache_files(world)) == 3

    with closing(sqlite3.connect(world.codex.state_db)) as con:
        con.execute("DELETE FROM threads WHERE id = ?", (CODEX_DONE,))
        con.commit()
    for path in gone[:2]:
        path.unlink()
    shutil.rmtree(world.repos["two"])  # the repository of the Claude session: no longer registered
    after = read_in_new_process(world)

    assert not any(names(path) for path in gone)
    assert len(_cache_files(world)) == 2
    assert after["snapshot"] == _without_cache(world)


# What the cache of a repository holds of its route store, and of its howhard directory.
_STORE_TEXT = {"one": [b"work for codex"], "two": [b"work for claude"]}
_HOWHARD_TEXT = {"one": [b"Observed in one", b"Task of the closed route"], "two": [b"Observed in two", b"A decision nobody planned"]}


def _observe(world) -> None:
    """An outcome nobody planned, with its task text, in the howhard log of each repository."""
    for name, repo in world.repos.items():
        with (repo / ".git" / "howhard" / "outcomes.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "id": f"execution-{name}", "outcome": "passed", "observed_at": "2026-12-13T09:08:00Z",
                "task_text": f"Observed in {name}", "model": "codex/gpt-5.4", "effort": "high",
            }) + "\n")


def _delete(world, repo: str, what: str) -> list[bytes]:
    """Delete the route store, the howhard directory or both of a repository; the text that went with them."""
    gone: list[bytes] = []
    if what in ("store", "both"):
        for path in (world.repos[repo] / ".agroute").glob("routes.sqlite3*"):
            path.unlink()
        gone += _STORE_TEXT[repo]
    if what in ("howhard", "both"):
        shutil.rmtree(world.repos[repo] / ".git" / "howhard")
        gone += _HOWHARD_TEXT[repo]
    return gone


@pytest.mark.parametrize("repo, what", [
    ("two", "store"), ("two", "howhard"), ("two", "both"), ("one", "howhard"), ("one", "both"),
])
def test_what_was_read_from_a_deleted_store_or_howhard_directory_leaves_the_cache(world, repo, what):
    _observe(world)
    read_in_new_process(world)
    assert all(text in _cache_text(world) for text in _STORE_TEXT[repo] + _HOWHARD_TEXT[repo])

    gone = _delete(world, repo, what)  # the repository itself stays, and stays registered
    after = read_in_new_process(world)

    assert not [text for text in gone if text in _cache_text(world)]
    if (repo, what) == ("two", "both"):
        assert len(_cache_files(world)) == 2  # nothing is left to keep of it
    # The next processes start from a cache without it and do not write it again. (The first of them may
    # find the empty route store the one before made for its receipt summaries; then nothing changes.)
    assert read_in_new_process(world)["snapshot"] == after["snapshot"]
    tree = _tree(world.cache)
    assert read_in_new_process(world)["snapshot"] == after["snapshot"]
    assert _tree(world.cache) == tree
    assert not [text for text in gone if text in _cache_text(world)]
    assert after["snapshot"] == _without_cache(world)


def test_a_store_deleted_under_a_running_process_is_not_saved_by_it(world, monkeypatch):
    _observe(world)
    router = _router_here(world, monkeypatch)
    router.snapshot(now=NOW)
    routes.flush_snapshot_cache()  # as when the process ends
    assert all(text in _cache_text(world) for text in _STORE_TEXT["two"] + _HOWHARD_TEXT["two"])
    assert len(_cache_files(world)) == 3

    gone = _delete(world, "two", "both")
    router.snapshot(now=NOW)
    routes.flush_snapshot_cache()

    assert not [text for text in gone if text in _cache_text(world)]
    assert len(_cache_files(world)) == 2


@pytest.mark.parametrize("replaced", [False, True])
def test_the_rows_of_a_deleted_howhard_log_leave_the_cache_when_nothing_else_changed(world, replaced):
    world.sources["receipts-two"].unlink()  # the second repository has a howhard log and no receipts
    _observe(world)
    read_in_new_process(world)
    assert b"Observed in two" in _cache_text(world)

    shutil.rmtree(world.repos["two"] / ".git" / "howhard")
    if replaced:  # another, empty howhard directory is found in its place
        (world.repos["two"] / ".howhard").mkdir()
    after = read_in_new_process(world)

    assert b"Observed in two" not in _cache_text(world)
    assert after["snapshot"] == _without_cache(world)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory whatever its mode")
@pytest.mark.parametrize("unreadable", [".agroute", ".git"])
def test_a_store_that_cannot_be_read_for_a_moment_keeps_its_cache(world, unreadable):
    # A finished route in the second repository, so its cache holds an entry built from its records.
    Router(world.repos["two"] / "agroute.toml", project=world.repos["two"], include_user_config=False).close_route(
        world.routes["claude"], status="done", now="2026-12-13T09:05:00Z")
    _observe(world)
    first = read_in_new_process(world)
    saved = {path: path.read_bytes() for path in _cache_files(world)}
    directory = world.repos["two"] / unreadable  # of the route store, or of the howhard directory
    mode = directory.stat().st_mode & 0o777

    os.chmod(directory, 0)
    try:
        # Whether or not this process can show the other repositories: it is not told that anything is gone.
        read_in_new_process(world, wait=False).communicate(timeout=120)
    finally:
        os.chmod(directory, mode)

    assert {path: path.read_bytes() for path in _cache_files(world)} == saved
    after = read_in_new_process(world)
    assert after["snapshot"] == first["snapshot"]
    assert not any(opened(after, world.sources[name]) for name in FILES)
    assert world.decisions["claude"] not in after["summaries"]


def test_files_left_by_a_killed_writer_are_removed_once_they_are_old(world):
    read_in_new_process(world)
    old, new = world.cache / ".tmp-old", world.cache / ".tmp-new"
    for path in (old, new):
        path.write_bytes(b"half a file")
    os.utime(old, (1_000_000_000, 1_000_000_000))
    _complete_codex_turn(world)[0]  # something to save, so the process looks at its cache directory

    read_in_new_process(world)

    assert not old.exists() and new.exists()


def _tree(root: Path) -> dict[str, int]:
    return {str(path.relative_to(root)): path.stat().st_mtime_ns for path in sorted(root.rglob("*"))}


def test_nothing_is_written_with_the_spool_disabled(world, tmp_path):
    before = _tree(world.spool)
    result = read_in_new_process(world, env={"AGROUTE_DISABLE_SPOOL": "1"})

    assert result["snapshot"]["routes"]
    assert _tree(world.spool) == before
    assert not list(tmp_path.rglob(snapshot_cache.CACHE_DIR))


@pytest.mark.parametrize("env", [
    {"AGROUTE_SPOOL_DIR": "spool"},
    {"AGROUTE_SPOOL_DIR": "spool", "AGROUTE_STATE_DIR": "state"},
    {"AGROUTE_SPOOL_DIR": "", "AGROUTE_STATE_DIR": "state"},
    {"AGROUTE_SPOOL_DIR": "spool", "AGROUTE_DISABLE_SPOOL": "1"},
])
def test_the_cache_lives_where_the_claude_tracker_keeps_its_state(tmp_path, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, str(tmp_path / value) if value in ("spool", "state") else value)
    root = default_state_root()
    assert routes._snapshot_cache_dir() == (root / "snapshot-cache" if root is not None else None)
    if "AGROUTE_DISABLE_SPOOL" in env:
        assert root is None
    elif env["AGROUTE_SPOOL_DIR"]:
        assert tmp_path / "spool" in root.parents or root == tmp_path / "spool"
    else:
        assert root == tmp_path / "state"


def test_a_hook_neither_reads_nor_writes_the_cache(world, monkeypatch, capsys):
    def hook():
        payload = {"session_id": CLAUDE_SESSION, "cwd": str(world.repos["two"]), "agent_id": "open", "agent_type": "w"}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert main(["hook", "subagent-stop", "--host", "claude", "--config", str(world.repos["two"] / "agroute.toml"),
                     "--no-user-config"]) == 0
        capsys.readouterr()

    looked_at: list[Path] = []
    real_load = snapshot_cache.load
    monkeypatch.setattr(snapshot_cache, "load", lambda path: looked_at.append(path) or real_load(path))
    hook()
    assert not world.cache.exists()

    read_in_new_process(world)
    before = _tree(world.cache)
    hook()
    assert _tree(world.cache) == before
    assert looked_at == []


# -- two caching mistakes of the first round -------------------------------------------------------------


def test_a_summary_read_without_the_receipt_is_not_kept_as_the_final_one(world):
    def forecasts(result) -> list[int]:
        found = {r.get("decision_id"): len(r["forecasts"]) for r in result["snapshot"]["routes"]}
        return [found[world.decisions[name]] for name in ("closed", "unplanned", "codex")]

    # A process that cannot decompress the receipt shows the summary columns, in two processes running.
    assert forecasts(read_in_new_process(world, env={"SNAPSHOT_CHILD_NO_ZSTD": "1"})) == [0, 0, 0]
    assert forecasts(read_in_new_process(world, env={"SNAPSHOT_CHILD_NO_ZSTD": "1"})) == [0, 0, 0]
    # One that can reads the receipt, whatever the others saved.
    whole = read_in_new_process(world)
    assert forecasts(whole) == [8, 8, 8]
    assert whole["snapshot"] == _without_cache(world)


def test_a_summary_read_without_the_receipt_is_read_again_by_the_same_process(world, monkeypatch):
    import agroute.route_store as route_store

    router = Router(world.cfg, project=world.repos["one"], include_user_config=False)

    def forecasts() -> list[int]:
        found = {r.get("decision_id"): len(r["forecasts"]) for r in router.snapshot(now=NOW)["routes"]}
        return [found[world.decisions[name]] for name in ("closed", "unplanned", "codex")]

    with monkeypatch.context() as patch:
        patch.setattr(route_store, "_decompress_zstd", lambda _blob: None)
        assert forecasts() == [0, 0, 0]
        assert forecasts() == [0, 0, 0]
    assert forecasts() == [8, 8, 8]


def _outcome(read):
    try:
        return read()
    except Exception as exc:  # the comparison is of what a caller gets, whichever it is
        return type(exc)


def test_the_size_limit_of_a_database_copy_is_part_of_what_a_kept_read_stands_for(tmp_path, monkeypatch):
    state = CodexState(tmp_path / "codex")
    writer = None
    try:
        state.add_thread(CODEX_OWNER, source="cli", cwd=tmp_path)
        # A write-ahead log left without its index is read from a copy, and only below the size limit.
        writer = sqlite3.connect(state.state_db)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model, reasoning_effort, archived, cwd) "
            "VALUES (?, ?, 1797120000, 1797120060, ?, 'gpt-5.4', 'high', 0, ?)",
            (CODEX_RUNNING, str(state.write_rollout(CODEX_RUNNING, [])), _spawn_source(CODEX_OWNER), str(tmp_path)),
        )
        writer.commit()
        state.add_turn(CODEX_RUNNING, status="completed", started_at=1797120020, completed_at=1797120030)
        now = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)

        def scan():
            Path(f"{state.state_db}-shm").unlink(missing_ok=True)
            return _outcome(lambda: _facts(CodexNativeTracker(state.root).scan(
                [CODEX_OWNER], now=now, reads=source_reads.SourceReads())))

        def unkept():
            source_reads.KEPT.clear()
            return scan()

        within = unkept()
        assert within and within == scan()
        # The database is the same; only the limit it is read under changed.
        monkeypatch.setattr(native_codex, "_MAX_SQLITE_SNAPSHOT_COPY_BYTES", 1)
        over = scan()
        assert over != within
        assert over == unkept()
        monkeypatch.undo()
        assert scan() == within
    finally:
        if writer is not None:
            writer.close()
        state.close()


# -- one grouped pass per host equals one scan per repository --------------------------------------------


def _facts(events: list[dict]) -> list[tuple]:
    return sorted((e["agent_id"], e["event"], e["reason"], e["source"], e["route_id"], e["model"], str(e["at"]))
                  for e in events)


def test_one_antigravity_pass_gives_each_repository_what_its_own_scan_gives(tmp_path, monkeypatch):
    state = AgyState(Path(os.environ["AGROUTE_AGY_STATE_DIR"]))
    try:
        _seed(state)
        now = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)
        requests = [([AGY_ROOT], tmp_path), ([DEAD_ROOT], None), ([AGY_ROOT, DEAD_ROOT], tmp_path), ([], None)]

        grouped = AgyNativeTracker(state.root).scan_many(requests, now=now, reads=source_reads.SourceReads())

        alone = [AgyNativeTracker(state.root).scan(owners, now=now) for owners, _ in requests]
        assert [_facts(events) for events in grouped] == [_facts(events) for events in alone]
        assert grouped[0] and grouped[2] and not grouped[3]
        assert not {id(e) for e in grouped[0]} & {id(e) for e in grouped[2]}  # an event each, not one shared

        # An owner that cannot be read hides nothing of the others; asked for alone, the failure is raised.
        real = AgyNativeTracker._owner_events

        def fails_for_one(self, owner, *args, **kwargs):
            if owner == DEAD_ROOT:
                raise OSError("unreadable")
            return real(self, owner, *args, **kwargs)

        monkeypatch.setattr(AgyNativeTracker, "_owner_events", fails_for_one)
        partial = AgyNativeTracker(state.root).scan_many(requests, now=now, reads=source_reads.SourceReads())
        assert [_facts(events) for events in partial] == [_facts(alone[0]), [], [], []]
        with pytest.raises(OSError):
            AgyNativeTracker(state.root).scan([DEAD_ROOT], now=now)
    finally:
        state.close()


def test_one_claude_pass_gives_each_repository_what_its_own_scan_gives(tmp_path):
    def machine(name: str) -> _Runtime:
        runtime = _Runtime(tmp_path / name)
        runtime.boot()
        runtime.claude_process(4242, CLAUDE_SESSION, started=snapshot_world_epoch())
        runtime.meta("done", finished=True)
        runtime.meta("open")
        runtime.meta("other", session=OTHER_SESSION)
        runtime.notify("open", "completed")
        return runtime

    requests = [([CLAUDE_SESSION], tmp_path), ([OTHER_SESSION], None), ([CLAUDE_SESSION, OTHER_SESSION], None), ([], None)]

    grouped = machine("grouped").tracker().scan_many(requests, reads=source_reads.SourceReads())

    runtime = machine("alone")
    alone = [runtime.tracker().scan(owners) for owners, _ in requests]

    def facts(events):
        return sorted((e["agent_id"], e["event"], e["reason"], e["source"]) for e in events)

    assert [facts(events) for events in grouped] == [facts(events) for events in alone]
    assert grouped[0] and grouped[1] and not grouped[3]
    assert not {id(e) for e in grouped[0]} & {id(e) for e in grouped[2]}


def snapshot_world_epoch() -> float:
    return 1_700_000_500.0


# -- what is kept between refreshes equals reading everything again --------------------------------------


def _agent_event(agent_id, event, at, *, host="claude", source="hook:SubagentStart", route_id=None, seq=None):
    record = {
        "format": "agroute-agent-event-v1", "host": host, "agent_id": agent_id, "owner_session_id": "s1",
        "event": event, "reason": "completed" if event == "ended" else None, "source": source, "at": at,
        "route_id": route_id, "model": "opus",
    }
    if seq is not None:
        record["turn_seq"] = seq
    return record


def test_agent_states_folded_once_equal_folding_every_record_again():
    events = [
        _agent_event("a", "started", "2026-12-01T10:00:00Z", route_id="route-1"),
        {"format": "agroute-route-v1", "route_id": "route-1"},
        _agent_event("b", "started", "2026-12-01T10:00:01Z", host="codex", source="state:codex-threads", seq=1),
        _agent_event("a", "ended", "2026-12-01T10:00:02Z"),
        _agent_event("c", "started", "2026-12-01T10:00:03Z", source="state:subagent-meta"),
        _agent_event("b", "ended", "2026-12-01T10:00:04Z", host="codex", source="state:codex-threads", seq=1),
        _agent_event("a", "started", "2026-12-01T10:00:05Z", route_id="route-2"),
        _agent_event("b", "started", "2026-12-01T10:00:06Z", host="codex", source="state:codex-threads", seq=2),
        _agent_event("c", "ended", "2026-12-01T10:00:03Z", source="state:subagent-meta"),
        _agent_event("d", "ended", "2026-12-01T10:00:07Z", host="agy", source="state:agy"),
    ]
    whole = routes._agent_events_by_agent(events)
    for cut in range(len(events) + 1):
        stored, tracked = events[:cut], events[cut:]
        kept_copy = deepcopy(stored)
        for _ in range(2):  # the second call starts from the fold the first one kept
            found = routes._agent_states(f"store-{cut}", stored, tracked)
            assert found == whole
            assert list(found) == list(whole)
        # What the trackers reported once is not left in what is kept of the stored records.
        assert routes._agent_states(f"store-{cut}", stored, []) == routes._agent_events_by_agent(stored)
        assert routes._agent_states(f"store-{cut}", stored, tracked[::-1]) == routes._agent_events_by_agent(stored + tracked[::-1])
        assert stored == kept_copy


def test_a_file_read_in_the_clock_tick_it_was_written_in_is_read_again(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_text("one", encoding="utf-8")
    written = max(path.stat().st_mtime_ns, path.stat().st_ctime_ns)
    reads: list[str] = []

    def read() -> str:
        reads.append(path.read_text(encoding="utf-8"))
        return reads[-1]

    def state() -> str:
        return source_reads.kept(("test-state", str(path)), source_reads.file_stamp(path), read)

    # Another write in the same tick would leave the size and times as they are: such a read is not kept.
    monkeypatch.setattr(source_reads, "_clock_ns", lambda: written)
    assert [state(), state()] == ["one", "one"] and len(reads) == 2
    monkeypatch.setattr(source_reads, "_clock_ns", lambda: written + 5_000_000)
    assert state() == "one" and len(reads) == 3
    # Once the file's times are behind the clock, an unchanged stamp means an unchanged file.
    monkeypatch.setattr(source_reads, "_clock_ns", lambda: written + 1_000_000_000)
    assert [state(), state(), state()] == ["one"] * 3 and len(reads) == 4


def test_an_appended_file_is_read_from_where_the_last_read_ended(tmp_path, monkeypatch):
    path = tmp_path / "rows.jsonl"
    parsed: list[dict] = []

    def fields(row: dict) -> dict:
        parsed.append(row)
        return {"n": row["n"]}

    def read() -> list[dict]:
        rows, _ = source_reads.appended_rows(("test-rows", str(path)), path, fields)
        assert rows == [{"n": json.loads(line)["n"]} for line in path.read_text().splitlines() if line.endswith("}")]
        return rows

    def write(rows: list[int], mode: str = "a", whole: bool = True) -> None:
        with path.open(mode, encoding="utf-8") as handle:
            handle.write("".join(json.dumps({"n": n, "pad": "x" * 10}) + "\n" for n in rows)[: None if whole else -4])

    assert source_reads.appended_rows(("test-rows", str(path)), path, fields) == ([], False)
    write([1, 2, 3])
    assert len(read()) == 3 and len(parsed) == 3
    read()
    assert len(parsed) == 3  # unchanged: not opened again
    write([4, 5])
    assert len(read()) == 5 and len(parsed) == 5  # only the two new lines
    write([6], whole=False)  # a line still being written is not kept as read
    assert len(read()) == 5
    with path.open("a", encoding="utf-8") as handle:
        handle.write('x"}\n')
    assert [row["n"] for row in read()] == [1, 2, 3, 4, 5, 6]
    del parsed[:]
    size = path.stat().st_size
    monkeypatch.setattr(source_reads, "_clock_ns", lambda: path.stat().st_mtime_ns)  # rewritten at once
    assert len(read()) == 6
    del parsed[:]
    write([7, 8, 9, 1, 2, 3], mode="w")  # rewritten to the same length: read whole
    assert path.stat().st_size == size
    assert [row["n"] for row in read()] == [7, 8, 9, 1, 2, 3] and len(parsed) == 6
    write([4], mode="w")  # shorter: read whole
    assert [row["n"] for row in read()] == [4]
    path.unlink()
    assert source_reads.appended_rows(("test-rows", str(path)), path, fields)[0] == []


def test_an_earlier_line_changed_in_a_log_is_seen_once_the_file_is_replaced(tmp_path):
    path = tmp_path / "outcomes.jsonl"

    def lines(first: str, count: int) -> str:
        outcomes = [first] + ["failed"] * (count - 1)
        return "".join(json.dumps({"id": n, "outcome": outcome, "pad": "x" * 2000}) + "\n" for n, outcome in enumerate(outcomes))

    def read() -> list[str]:
        rows, _ = source_reads.appended_rows(("test-rows", str(path)), path, lambda row: row["outcome"])
        return rows

    path.write_text(lines("failed", 10), encoding="utf-8")
    assert read() == ["failed"] * 10
    # The log is read as one that only grows. A new file in its place is read from its first line.
    replacement = tmp_path / "outcomes.jsonl.new"
    replacement.write_text(lines("passed", 11), encoding="utf-8")
    replacement.replace(path)
    assert read() == ["passed"] + ["failed"] * 10


@pytest.mark.parametrize("dies", ["owner", "worker"])
def test_a_process_that_died_between_two_refreshes_is_seen_by_the_second(world, monkeypatch, dies):
    router = _router_here(world, monkeypatch)
    decision, _ = _insert_howhard_v9_decision(
        world.repos["one"] / ".git" / "howhard", task_text="A task with a process",
        created_at="2026-12-13T09:07:00+00:00", giant_bytes=2_000,
    )
    route_id = router.plan(
        "codex", {"decision_id": decision, "chosen": {"model": "codex/gpt-5.4", "effort": "high"}},
        prompt="work of a process", session_id="a-session-no-tracker-knows", now="2026-12-13T09:07:30Z",
    )["route_id"]
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        attach = {"format": "agroute-route-attach-v1", "route_id": route_id}
        dying = capture_process_identity(process.pid)
        append_route_records(router.config.state_root, [
            {**attach, "owner_process": dying, "worker_name": "worker"},
        ] if dies == "owner" else [
            {**attach, "owner_process": capture_process_identity(os.getpid())}, {**attach, "worker_process": dying},
        ])
        other = "worker" if dies == "owner" else "owner"

        first = router.show_route(route_id, now=NOW)
        assert first[f"{dies}_alive"] is True
        assert first["run_state"] == "running"

        process.kill()
        process.wait()
        # Nothing the route was read from changed: no record, no file. Only the process is gone.
        second = router.show_route(route_id, now=NOW)
        assert second[f"{dies}_alive"] is False
        assert second["run_state"] == "ended"
        assert second[f"{other}_alive"] == first[f"{other}_alive"]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_a_route_changed_by_its_reader_is_as_it_was_read_in_the_next_snapshot(world, monkeypatch):
    """The nested values of a route are shared between refreshes; the route itself is the reader's own."""
    router = _router_here(world, monkeypatch)

    def change(snapshot: dict) -> None:
        for route in snapshot["routes"]:
            route["label"] = "changed by the reader"
            route["added by the reader"] = True
            del route["status"]

    first = router.snapshot(now=NOW)
    as_read = deepcopy(first)
    # A route with stored records and a decision nobody planned: both kinds of entry a refresh keeps.
    assert {world.decisions["closed"], world.decisions["unplanned"]} <= {r.get("decision_id") for r in as_read["routes"]}
    change(first)  # the routes this refresh built

    second = router.snapshot(now=NOW)
    assert second == as_read
    change(second)  # the routes this refresh kept from the first

    assert router.snapshot(now=NOW) == as_read


def test_a_new_turn_reads_only_the_turns_of_its_own_thread(tmp_path, monkeypatch):
    state = CodexState(tmp_path / "codex")
    try:
        state.add_thread(CODEX_OWNER, source="cli", cwd=tmp_path)
        children = [f"01a26cec-077c-7051-a082-0000000000b{n}" for n in range(4)]
        for child in children:
            state.add_thread(child, source=_spawn_source(CODEX_OWNER), cwd=tmp_path)
            state.add_turn(child, status="completed", started_at=1797120020, completed_at=1797120030)
        read: list[set[bytes]] = []
        real = CodexNativeTracker._turns_from_rows
        monkeypatch.setattr(CodexNativeTracker, "_turns_from_rows", staticmethod(
            lambda rows: read.append({row[1] for row in rows}) or real(rows)
        ))
        now = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)

        def scan():
            return _facts(CodexNativeTracker(state.root).scan([CODEX_OWNER], now=now, reads=source_reads.SourceReads()))

        first = scan()
        assert len(first) == 4 and len(read) == 4
        del read[:]
        state.add_turn(children[2], turn_id="turn-2", ordinal=2, status="interrupted",
                       started_at=1797120040, completed_at=1797120050)
        second = scan()
        assert read == [{children[2].encode()}]
        assert second != first
        source_reads.KEPT.clear()
        assert scan() == second
    finally:
        state.close()


# -- nothing that shows a snapshot changes it ------------------------------------------------------------


def test_showing_a_snapshot_leaves_it_as_it_was_read(world, monkeypatch, capsys):
    pytest.importorskip("textual")
    import asyncio
    from agroute.tui import build_app

    handed_out: list[tuple[dict, dict]] = []
    real = routes.build_snapshot

    def noting(*args, **kwargs):
        snapshot = real(*args, **kwargs)
        handed_out.append((snapshot, deepcopy(snapshot)))
        return snapshot

    import agroute.router as router_module

    monkeypatch.setattr(router_module, "build_snapshot", noting)
    claude = get_adapter("claude")
    real_tracker = claude.native_agent_tracker
    monkeypatch.setattr(claude, "native_agent_tracker", lambda **paths: real_tracker(
        proc_root=world.claude_machine.proc, tasks_root=world.claude_machine.tasks, **paths))
    common = ["--config", str(world.cfg), "--no-user-config", "--now", NOW]
    for command in (["list"], ["list", "--json"], ["list", "--state", "running", "--limit", "1"],
                    ["show", world.routes["codex"]], ["show", world.routes["agy"], "--json"]):
        assert main([*command, *common]) == 0
    capsys.readouterr()
    router = Router(world.cfg, project=world.repos["one"], include_user_config=False)
    assert router.list_routes(agent="codex", now=NOW)["routes"]
    assert router.show_route(world.routes["claude"], now=NOW)

    async def use_the_screen():
        app = build_app(lambda: router.snapshot(now=NOW), refresh_interval=3600, probe_factory=None)
        async with app.run_test(size=(200, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            for key in ("down", "enter", "escape", "h", "h", "u", "H", "down", "enter", "escape", "u", "tab", "tab",
                        "d", "escape", "r"):
                await pilot.press(key)
                await pilot.pause()
            await app.workers.wait_for_complete()

    asyncio.run(use_the_screen())

    assert len(handed_out) >= 9
    for snapshot, as_read in handed_out:
        assert snapshot == as_read
    # What the screen and the commands were handed is what a process that kept nothing reads.
    assert handed_out[-1][0] == _without_cache(world)
