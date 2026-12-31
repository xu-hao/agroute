"""Cross-platform tests for Windows native-agent trackers and hook handling (#443).

Exercises both the injectable Win32 seam on Linux (reparse points, pipe refusal,
unavailable lock/handle observers, drive-case and extended-prefix attribution,
LF env files, PowerShell Stop-reminder rendering, UTF-8 hook stdin) and real
native Windows behavior (Unicode paths, NTFS junctions, live WAL SQLite reads,
subprocess hook invocation, and PowerShell command execution) on `windows-latest`.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Event
import types

import pytest

from agroute import Router
from agroute.cli import main
from agroute import file_boundary as fb
from agroute import hooks
from agroute.files import waiting_at_most
from agroute.liveness import capture_process_identity
from agroute.route_store import append_route_records
from agroute.state import claim
from agroute.native_agy import AgyNativeTracker
from agroute.native_claude import ClaudeNativeTracker, default_tasks_root
from agroute.native_codex import CodexNativeTracker, _RealPaths, _safe_file_within, _sqlite_uri


def _make_fake_win32_api(
    *,
    file_type: int = fb.FILE_TYPE_DISK,
    file_attributes: int = 0,
    file_index: int = 0,
) -> fb.Win32FileApi:
    def get_current_user_sids() -> tuple[str, str]:
        return ("S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1001")

    def get_handle_security(fd: int) -> fb.Win32FileSecurityInfo:
        return fb.Win32FileSecurityInfo(
            owner_sid="S-1-5-21-1-2-3-1001",
            dacl_present=True,
            dacl_is_null=False,
            aces=((fb.ACCESS_ALLOWED_ACE_TYPE, fb.GENERIC_ALL, "S-1-5-21-1-2-3-1001"),),
        )

    def set_path_owner_only_dacl(path_str: str, sid: str) -> None:
        return None

    def get_handle_info(fd: int) -> fb.Win32HandleInfo:
        st = os.fstat(fd)
        return fb.Win32HandleInfo(
            file_type=file_type,
            file_attributes=file_attributes,
            volume_serial=0x11223344,
            file_index=file_index or st.st_ino,
        )

    def check_path_access(path_str: str, desired_access: int, is_dir: bool) -> bool:
        return True

    return fb.Win32FileApi(
        get_current_user_sids=get_current_user_sids,
        get_handle_security=get_handle_security,
        set_path_owner_only_dacl=set_path_owner_only_dacl,
        get_handle_info=get_handle_info,
        check_path_access=check_path_access,
    )


def _enable_win32_seam(monkeypatch, api: fb.Win32FileApi | None = None) -> fb.Win32FileApi:
    effective = _make_fake_win32_api() if api is None else api
    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", "win32")
    monkeypatch.setattr(fb, "_WIN32_FILE_API", effective)
    return effective


def _init_repo(root: Path, name: str = "repo") -> tuple[Path, Path, Path]:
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
        '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n\n'
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    return repo, hh_dir, state_dir


def _seed_usage(router: Router, now: str = "2026-12-20T10:00:00Z") -> None:
    for agent in ("agy", "codex", "claude"):
        router.usage_set(
            agent,
            session_used_pct=15.0,
            session_reset_at="2026-12-20T15:00:00Z",
            weekly_used_pct=10.0,
            weekly_reset_at="2026-12-27T00:00:00Z",
            now=now,
        )


def _write_agy_db(state_dir: Path, rows: list[tuple]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "conversation_summaries.db"
    with sqlite3.connect(db_path) as con:
        con.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, "
            "status TEXT, "
            "parent_conversation_id TEXT, "
            "killed INTEGER, "
            "not_fully_idle INTEGER, "
            "last_modified_time TEXT"
            ")"
        )
        con.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", rows)
    return db_path


def _write_codex_dbs(
    state_dir: Path,
    threads: list[tuple],
    turns: list[tuple] = (),
    *,
    wal: bool = False,
) -> tuple[Path, Path]:
    state_dir.mkdir(parents=True, exist_ok=True)
    state_db = state_dir / "state_1.sqlite"
    con = sqlite3.connect(state_db)
    try:
        if wal:
            con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT, created_at TEXT, updated_at TEXT, "
            "source TEXT, model TEXT, archived INTEGER, agent_path TEXT, cwd TEXT"
            ")"
        )
        con.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", threads)
        con.commit()
    finally:
        con.close()
    hist_db = state_dir / "thread_history_1.sqlite"
    with sqlite3.connect(hist_db) as hcon:
        hcon.execute(
            "CREATE TABLE thread_turns ("
            "thread_id TEXT, rollout_ordinal INTEGER, status TEXT, "
            "started_at TEXT, completed_at TEXT, turn_id TEXT"
            ")"
        )
        hcon.executemany("INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?)", turns)
    return state_db, hist_db


def _make_stat_with_reparse(base: os.stat_result, *, tag: int = 0, attrs: int = fb.FILE_ATTRIBUTE_REPARSE_POINT):
    return types.SimpleNamespace(
        st_mode=base.st_mode,
        st_ino=base.st_ino,
        st_dev=base.st_dev,
        st_size=base.st_size,
        st_mtime=base.st_mtime,
        st_mtime_ns=base.st_mtime_ns,
        st_ctime=base.st_ctime,
        st_ctime_ns=base.st_ctime_ns,
        st_reparse_tag=tag,
        st_file_attributes=attrs,
    )


def _create_junction(link: Path, target: Path) -> None:
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"mklink /J failed: {res.stdout} {res.stderr}"


def _remove_junction(link: Path) -> None:
    if link.exists() or os.path.lexists(link):
        try:
            os.rmdir(link)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Injectable Win32 seam tests (run on Linux and Windows)
# ---------------------------------------------------------------------------


def test_agy_win32_seam_reads_transcript_without_posix_dir_fd_and_keeps_locks_unknown(tmp_path, monkeypatch):
    _enable_win32_seam(monkeypatch)
    state_dir = tmp_path / "agy-café"
    root_id = "conv-root-1"
    active_id = "conv-child-active"
    killed_id = "conv-child-killed"
    idle_id = "conv-child-idle"
    _write_agy_db(
        state_dir,
        [
            (root_id, "CASCADE_RUN_STATUS_RUNNING", "", 0, 1, "2026-12-20 10:00:00Z"),
            (active_id, "CASCADE_RUN_STATUS_RUNNING", root_id, 0, 1, "2026-12-20 10:01:00Z"),
            (killed_id, "CASCADE_RUN_STATUS_IDLE", root_id, 1, 0, "2026-12-20 10:02:00Z"),
            (idle_id, "CASCADE_RUN_STATUS_IDLE", root_id, 0, 0, "2026-12-20 10:03:00Z"),
        ],
    )
    tx = state_dir / "brain" / active_id / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "USER_MESSAGE", "content": "work\n\nagroute-route: route-0123456789ab"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-high"}) + "\n",
        encoding="utf-8",
    )
    real_open = os.open

    with monkeypatch.context() as mp:
        def no_posix_open(path, flags, *args, **kwargs):
            assert kwargs.get("dir_fd") is None, "Win32 transcript read must not use dir_fd"
            assert not (flags & getattr(os, "O_DIRECTORY", 0) and getattr(os, "O_DIRECTORY", 0)), (
                "Win32 transcript read must not use O_DIRECTORY"
            )
            return real_open(path, flags, *args, **kwargs)

        mp.setattr(os, "open", no_posix_open)

        tracker = AgyNativeTracker(state_dir)
        # No presence lock file exists on Windows, yet unavailable lock observer MUST stay unknown (never owner_gone).
        assert tracker.scan_live([([root_id], [root_id], None)]) is None
        assert tracker._owner_alive(root_id, None) is None
        assert tracker._transcript_head(active_id) == ("route-0123456789ab", "gemini-4-carbon-high")
        assert tracker._transcript_bytes("../escape", 1024) == b""

        events = {ev["agent_id"]: ev for ev in tracker.scan([root_id])}
    assert active_id not in events  # active row without lock observer stays unknown
    assert events[killed_id]["event"] == "ended" and events[killed_id]["reason"] == "killed"
    assert events[idle_id]["event"] == "ended" and events[idle_id]["reason"] == "completed"
    assert "resumable" not in events[idle_id]


def test_agy_win32_seam_refuses_reparse_points_pipes_and_reports_unreadable_as_unknown(tmp_path, monkeypatch):
    _enable_win32_seam(monkeypatch)
    state_dir = tmp_path / "agy-sec"
    cid = "conv-reparse-1"
    logs_dir = state_dir / "brain" / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    tx = logs_dir / "transcript.jsonl"
    tx.write_text(json.dumps({"type": "USER_MESSAGE", "content": "agroute-route: route-aaaaaaaaaaaa"}) + "\n", encoding="utf-8")
    sub_dir = state_dir / "brain" / "owner-1" / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True)
    sub_file = sub_dir / f"{cid}.json"
    sub_file.write_text(json.dumps({"conversationId": cid, "state": "SUBAGENT_STATE_ALIVE"}), encoding="utf-8")

    tracker = AgyNativeTracker(state_dir)
    real_lstat = os.lstat

    with monkeypatch.context() as mp:
        def reparse_logs(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if not kwargs.get("dir_fd") and Path(path) == logs_dir:
                return _make_stat_with_reparse(st, tag=fb.IO_REPARSE_TAG_MOUNT_POINT)
            return st

        mp.setattr(os, "lstat", reparse_logs)
        assert tracker._transcript_bytes(cid, 1024) == b""

    with monkeypatch.context() as mp:
        def reparse_sub(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if not kwargs.get("dir_fd") and Path(path) == sub_dir:
                return _make_stat_with_reparse(st, tag=fb.IO_REPARSE_TAG_MOUNT_POINT)
            return st

        mp.setattr(os, "lstat", reparse_sub)
        assert tracker.subagent_states("owner-1") == {}

    _enable_win32_seam(monkeypatch, _make_fake_win32_api(file_type=fb.FILE_TYPE_PIPE))
    assert tracker._transcript_bytes(cid, 1024) == b""
    assert tracker.subagent_states("owner-1") == {}

    _enable_win32_seam(monkeypatch)
    real_fstat = os.fstat
    with monkeypatch.context() as mp:
        def swapped_fstat(fd):
            st = real_fstat(fd)
            return types.SimpleNamespace(
                st_mode=st.st_mode,
                st_ino=st.st_ino + 1,
                st_dev=st.st_dev,
                st_size=st.st_size,
                st_mtime=st.st_mtime,
                st_mtime_ns=st.st_mtime_ns,
                st_ctime=st.st_ctime,
                st_ctime_ns=st.st_ctime_ns,
            )

        mp.setattr(os, "fstat", swapped_fstat)
        assert tracker._transcript_bytes(cid, 1024) == b""

    def denied_open(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Access denied")

    with monkeypatch.context() as mp:
        mp.setattr("agroute.native_agy.open_regular_file", denied_open)
        assert tracker._transcript_bytes(cid, 1024) is None


def test_claude_win32_seam_tasks_root_unknown_liveness_and_reparse_refusal(tmp_path, monkeypatch):
    _enable_win32_seam(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "custom-tmp"))
    monkeypatch.delenv("TMPDIR", raising=False)
    assert default_tasks_root() == tmp_path / "custom-tmp" / "claude"

    monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)
    monkeypatch.delenv("TMP", raising=False)
    win_temp = tmp_path / "win-temp"
    win_temp.mkdir()
    monkeypatch.setenv("TEMP", str(win_temp))
    monkeypatch.setattr("tempfile.tempdir", None)
    assert default_tasks_root() == win_temp / "claude"

    projects = tmp_path / "claude-café" / "projects"
    session = "sess-win-1"
    sub_dir = projects / "proj-a" / session / "subagents"
    sub_dir.mkdir(parents=True)
    (sub_dir / "agent-live1.meta.json").write_text(
        json.dumps({"toolUseId": "tu-live1", "model": "claude-opus-5-5"}), encoding="utf-8"
    )
    (sub_dir / "agent-live1.jsonl").write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "hi\n\nagroute-route: route-bbbbbbbbbbbb"}})
        + "\n",
        encoding="utf-8",
    )
    (sub_dir / "agent-done1.meta.json").write_text(
        json.dumps({"toolUseId": "tu-done1", "model": "claude-sonnet-5-5", "finished": True}), encoding="utf-8"
    )
    (projects / "proj-a" / f"{session}.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-12-20T10:05:00Z",
                "origin": {"kind": "task-notification", "producer": "session-task"},
                "message": {
                    "role": "user",
                    "content": "<task-notification><task-id>note1</task-id><status>killed</status></task-notification>",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sub_dir / "agent-note1.meta.json").write_text(
        json.dumps({"toolUseId": "tu-note1", "model": "claude-sonnet-5-5"}), encoding="utf-8"
    )

    state_root = tmp_path / "spool-café"
    tracker = ClaudeNativeTracker(projects_dir=projects, state_root=state_root)
    assert tracker._live_sessions() is None
    assert tracker.scan_live([([session], [session], None)]) is None

    events = tracker.scan([session])
    by_agent: dict[str, list[dict]] = {}
    for ev in events:
        by_agent.setdefault(ev["agent_id"], []).append(ev)

    # No false owner_gone for live1; finished and task-notification ends remain deterministic.
    assert [e["event"] for e in by_agent["live1"]] == ["started"]
    assert by_agent["live1"][0]["route_id"] == "route-bbbbbbbbbbbb"
    assert {(e["event"], e["reason"]) for e in by_agent["done1"]} == {("started", None), ("ended", "completed")}
    assert {(e["event"], e["reason"]) for e in by_agent["note1"]} == {("started", None), ("ended", "killed")}

    # Reparse point on subagents directory is ignored.
    real_lstat = os.lstat

    with monkeypatch.context() as mp:
        def reparse_sub(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if not kwargs.get("dir_fd") and Path(path) == sub_dir:
                return _make_stat_with_reparse(st, tag=fb.IO_REPARSE_TAG_MOUNT_POINT)
            return st

        mp.setattr(os, "lstat", reparse_sub)
        assert tracker.scan([session]) == []


def test_claude_zero_inode_does_not_poison_route_cache(tmp_path, monkeypatch):
    _enable_win32_seam(monkeypatch)
    projects = tmp_path / "projects"
    session = "sess-fat32"
    sub_dir = projects / "proj" / session / "subagents"
    sub_dir.mkdir(parents=True)
    meta = sub_dir / "agent-z1.meta.json"
    tx = sub_dir / "agent-z1.jsonl"
    meta.write_text(json.dumps({"toolUseId": "tu-z1"}), encoding="utf-8")
    tx.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "agroute-route: route-111111111111"}}) + "\n",
        encoding="utf-8",
    )
    real_stat = Path.stat

    def zero_ino_stat(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        if self == tx:
            return types.SimpleNamespace(
                st_mode=st.st_mode,
                st_dev=0,
                st_ino=0,
                st_size=st.st_size,
                st_mtime=st.st_mtime,
                st_mtime_ns=st.st_mtime_ns,
                st_ctime=st.st_ctime,
                st_ctime_ns=st.st_ctime_ns,
            )
        return st

    monkeypatch.setattr(Path, "stat", zero_ino_stat)
    tracker = ClaudeNativeTracker(projects_dir=projects, state_root=tmp_path / "spool")
    assert tracker.scan([session])[0]["route_id"] == "route-111111111111"

    tx.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "agroute-route: route-222222222222"}}) + "\n",
        encoding="utf-8",
    )
    assert tracker.scan([session])[0]["route_id"] == "route-222222222222"


def test_codex_win32_seam_path_attribution_reparse_and_unknown_lock(tmp_path, monkeypatch):
    _enable_win32_seam(monkeypatch)
    # 1. Extended prefix, drive-case, and slash normalization.
    rp = _RealPaths()
    assert rp.inside(r"c:/Work/Café/sub", Path(r"\\?\C:\work\café"))
    assert rp.inside(r"C:\work\other\..\café\sub", Path(r"C:\work\café"))
    assert not rp.inside(r"C:\work\café\..\other\sub", Path(r"C:\work\café"))
    assert not rp.inside(r"c:\Work\Café-Other\sub", Path(r"C:\work\café"))
    assert _sqlite_uri(tmp_path / "state_1.sqlite", "mode=ro").startswith("file:")

    state_dir = tmp_path / "codex-café"
    sessions_dir = state_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    rollout = sessions_dir / "rollout-open.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "child-open"}}) + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": "go\n\nagroute-route: route-cccccccccccc"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert _safe_file_within(rollout, state_dir)

    real_lstat = os.lstat

    with monkeypatch.context() as mp:
        def reparse_sessions(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if not kwargs.get("dir_fd") and Path(path) == sessions_dir:
                return _make_stat_with_reparse(st, tag=fb.IO_REPARSE_TAG_MOUNT_POINT)
            return st

        mp.setattr(os, "lstat", reparse_sessions)
        assert not _safe_file_within(rollout, state_dir)

    parent_id = "parent-win-1"
    spawn_src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": parent_id, "agent_path": "/root/a_cccccccccccc"}}})
    threads = [
        (parent_id, "", "2026-12-20T10:00:00Z", "2026-12-20T10:00:00Z", "{}", "gpt-6.2-sol", 0, None, str(tmp_path / "repo")),
        ("child-open", str(rollout), "2026-12-20T10:01:00Z", "2026-12-20T10:01:00Z", spawn_src, "gpt-6.2-sol", 0, "/root/a_cccccccccccc", ""),
        ("child-done", "", "2026-12-20T10:01:00Z", "2026-12-20T10:02:00Z", spawn_src, "gpt-6.2-sol", 0, "/root/done", ""),
        ("child-arch", "", "2026-12-20T10:01:00Z", "2026-12-20T10:03:00Z", spawn_src, "gpt-6.2-sol", 1, "/root/arch", ""),
    ]
    turns = [
        ("child-open", 1, "inProgress", "2026-12-20T10:01:00Z", None, "t1"),
        ("child-done", 1, "completed", "2026-12-20T10:01:00Z", "2026-12-20T10:02:00Z", "t2"),
        ("child-arch", 1, "inProgress", "2026-12-20T10:01:00Z", None, "t3"),
    ]
    _write_codex_dbs(state_dir, threads, turns)

    tracker = CodexNativeTracker(state_dir)
    assert tracker.scan_live([([parent_id], [parent_id], None)]) is None
    assert tracker._writer_lock_held("child-open", None) is None

    events = {ev["agent_id"]: ev for ev in tracker.scan([parent_id])}
    assert "child-open" not in events  # unavailable Windows lock observer stays unknown, never owner_gone
    assert events["child-done"]["event"] == "ended" and events["child-done"]["reason"] == "completed"
    assert events["child-arch"]["event"] == "ended" and events["child-arch"]["reason"] == "killed"

    # Sidecar marked as reparse point fails closed to None.
    wal_sidecar = state_dir / "state_1.sqlite-wal"
    wal_sidecar.write_bytes(b"")

    with monkeypatch.context() as mp:
        def reparse_wal(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if not kwargs.get("dir_fd") and Path(path) == wal_sidecar:
                return _make_stat_with_reparse(st, attrs=fb.FILE_ATTRIBUTE_REPARSE_POINT)
            return st

        mp.setattr(os, "lstat", reparse_wal)
        assert tracker._read_threads() is None


def test_hooks_win32_seam_lf_env_powershell_rendering_repo_dedup_and_cmd_matching(tmp_path, monkeypatch):
    _enable_win32_seam(monkeypatch)

    # 1. CLAUDE_ENV_FILE always uses LF (never CRLF) so Bash sourcing gets clean session IDs.
    env_file = tmp_path / "café dir" / "claude.env"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env_file))
    assert hooks._handle_session_start({"session_id": "sess-win-lf"}) == {}
    raw_env = env_file.read_bytes()
    assert raw_env == b"export AGROUTE_SESSION_ID=sess-win-lf\n"
    assert b"\r" not in raw_env

    # 2. Windows agr.exe / agr.cmd / uppercase matching.
    assert hooks._invokes_route_creation(r'C:\Users\Alice\Scripts\agr.exe plan --host agy --json')
    assert hooks._invokes_route_creation(r'"C:\Program Files\agroute\AGR.CMD" plan --host agy')
    assert not hooks._invokes_route_creation(r'"C:\Program Files\agroute\agr.exe" exec route-0123456789ab -- claude')
    assert not hooks._invokes_route_creation(r'C:\Users\Alice\agr\plan.py')

    # 3. Repository deduplication ignores drive-case / slashes / extended prefixes.
    cfg = types.SimpleNamespace(
        state_root=Path(r"C:\Work\Repo\.git\agroute"),
        capture_root=Path(r"C:\Work\Repo"),
        project_identity="repo",
        explicit_state=False,
    )
    monkeypatch.setattr(
        hooks,
        "registered_repositories",
        lambda _cfg: [
            {"capture_root": r"c:/work/repo", "state_root": r"\\?\c:\work\repo\.git\agroute", "repository_id": "repo"}
        ],
    )
    monkeypatch.setattr(hooks, "_readable", lambda _sr: True)
    assert len(hooks._candidate_repositories(cfg, {})) == 1

    # 4. PowerShell quoting and Stop reminder rendering (no Bash && or $'...').
    assert hooks._ps_quote(r"C:\Users\O'Brien\[wt]\$x café") == r"'C:\Users\O''Brien\[wt]\$x café'"
    quoted_special = hooks._ps_quote("Bob\u2019s \u201cDemo\u201d \u201eX\u201f\u0085\u2028\u2029\nc`$d\"")
    for code in (0x2019, 0x201C, 0x201D, 0x201E, 0x201F, 0x0085, 0x2028, 0x2029, 0x000A):
        assert f"$([char]0x{code:04x})" in quoted_special
    assert not any(ch in quoted_special for ch in "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f\u0085\u2028\u2029\n")
    assert "`$" in quoted_special and "``" in quoted_special and '`"' in quoted_special

    route = {
        "route_id": "route-0123456789ab",
        "target_agent": "codex",
        "model": "gpt-6.2-sol",
        "qualified_model": "codex/gpt-6.2-sol",
        "effort": "high",
        "execution_mode": "native",
        "decision_id": None,
    }
    monkeypatch.setattr(hooks, "_resolve_howhard_root", lambda p, s: p / ".git" / "howhard")
    monkeypatch.setattr(hooks, "_observation_root", lambda p, j: j)
    monkeypatch.setattr(hooks, "_linked_route_ids_for", lambda sr, rids, *, exec_routes=None: set())
    proj = Path(r"C:\Work\O'Brien [café]")
    sr = proj / ".git" / "agroute"
    reminder = hooks._stop_reminder([(proj, sr, route)], closing="Done.")
    assert "Push-Location -LiteralPath 'C:\\Work\\O''Brien [café]' -ErrorAction Stop" in reminder
    assert "if ($LASTEXITCODE -eq 0)" in reminder
    assert "&&" not in reminder
    assert "$'" not in reminder

    # 5. CLI hook reconfigures stdin to UTF-8 on Windows.
    seen_reconfigure: list[tuple[tuple, dict]] = []

    class FakeStdin(io.StringIO):
        def reconfigure(self, *args, **kwargs):
            seen_reconfigure.append((args, kwargs))

    monkeypatch.setattr(sys, "stdin", FakeStdin(json.dumps({"session_id": "s-utf8"})))
    rc = main(["hook", "session-start", "--host", "claude", "--no-user-config"])
    assert rc == 0
    assert seen_reconfigure == [((), {"encoding": "utf-8", "errors": "surrogateescape"})]


def test_cli_console_main_skips_execv_restart_on_win32(monkeypatch):
    from agroute import cli

    execv_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(sys, "getfilesystemencoding", lambda: "cp1252")
    monkeypatch.setattr(sys, "executable", "python")
    monkeypatch.setattr(sys, "_xoptions", {})
    monkeypatch.setattr(cli, "_started_as_agr", lambda: True)
    monkeypatch.setattr(cli, "_process_name", lambda *a, **kw: "")
    monkeypatch.setattr(cli, "main", lambda: 0)
    monkeypatch.setattr(os, "execv", lambda *a, **kw: execv_calls.append((a, kw)))

    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "win32")
        assert cli.console_main() == 0
        assert execv_calls == []

    # Positive control: on Linux with a non-UTF-8 filesystem encoding, execv IS attempted.
    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "linux")
        assert cli.console_main() == 0
        assert len(execv_calls) == 1


def test_hooks_posix_rendering_unchanged_and_plugin_manifests_shell_free(tmp_path, monkeypatch):
    import shlex

    monkeypatch.setattr(fb, "_PLATFORM_OVERRIDE", "linux")
    monkeypatch.setattr(fb, "_WIN32_FILE_API", None)
    route = {
        "route_id": "route-0123456789ab",
        "target_agent": "codex",
        "model": "gpt-6.2-sol",
        "qualified_model": "codex/gpt-6.2-sol",
        "effort": "high",
        "execution_mode": "native",
        "decision_id": None,
    }
    monkeypatch.setattr(hooks, "_resolve_howhard_root", lambda p, s: p / ".git" / "howhard")
    monkeypatch.setattr(hooks, "_observation_root", lambda p, j: j)
    monkeypatch.setattr(hooks, "_linked_route_ids_for", lambda sr, rids, *, exec_routes=None: set())
    proj = tmp_path / "my repo"
    sr = proj / ".git" / "agroute"
    reminder = hooks._stop_reminder([(proj, sr, route)], closing="Done.")
    assert f"(cd {shlex.quote(str(proj))} && " in reminder
    assert "Push-Location" not in reminder

    root = Path(__file__).resolve().parents[1]
    agy_hooks = json.loads((root / "hooks.json").read_text(encoding="utf-8"))
    claude_hooks = json.loads((root / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    commands = [
        h["command"]
        for group in agy_hooks["agroute-lifecycle"].values()
        for entry in group
        for h in (entry["hooks"] if "hooks" in entry else [entry])
    ] + [
        h["command"]
        for group in claude_hooks["hooks"].values()
        for entry in group
        for h in entry["hooks"]
    ]
    assert commands
    for cmd in commands:
        assert cmd.startswith("agr hook ")
        assert not any(tok in cmd for tok in ("$", "&&", ";", "/", "'", '"'))


# ---------------------------------------------------------------------------
# Real native Windows tests (executed on windows-latest in CI)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows NTFS and PowerShell")
def test_win32_native_trackers_unicode_wal_and_junctions(tmp_path):
    base = tmp_path / "O'Brien [café-日本語]"
    base.mkdir()

    # 1. Antigravity: SQLite + Unicode transcript + real NTFS junction refused + unknown lock.
    agy_state = base / "agy"
    _write_agy_db(
        agy_state,
        [
            ("root-1", "CASCADE_RUN_STATUS_RUNNING", "", 0, 1, "2026-12-20 10:00:00Z"),
            ("act-1", "CASCADE_RUN_STATUS_RUNNING", "root-1", 0, 1, "2026-12-20 10:01:00Z"),
            ("kill-1", "CASCADE_RUN_STATUS_IDLE", "root-1", 1, 0, "2026-12-20 10:02:00Z"),
        ],
    )
    tx = agy_state / "brain" / "act-1" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(json.dumps({"type": "USER_MESSAGE", "content": "agroute-route: route-dddddddddddd"}) + "\n", encoding="utf-8")

    outside = base / "outside-agy"
    outside.mkdir()
    (outside / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_MESSAGE", "content": "agroute-route: route-eeeeeeeeeeee"}) + "\n", encoding="utf-8"
    )
    junc_logs = agy_state / "brain" / "junc-1" / ".system_generated" / "logs"
    junc_logs.parent.mkdir(parents=True)
    _create_junction(junc_logs, outside)
    try:
        agy_tracker = AgyNativeTracker(agy_state)
        assert agy_tracker._transcript_head("act-1")[0] == "route-dddddddddddd"
        assert agy_tracker._transcript_bytes("junc-1", 1024) == b""
        assert agy_tracker.scan_live([(["root-1"], ["root-1"], None)]) is None
        agy_events = {e["agent_id"]: e for e in agy_tracker.scan(["root-1"])}
        assert "act-1" not in agy_events
        assert agy_events["kill-1"]["reason"] == "killed"
    finally:
        _remove_junction(junc_logs)

    # 2. Claude: Unicode project + meta/transcript + real NTFS junction refused + no false owner_gone.
    claude_projects = base / "claude" / "projects"
    sub_dir = claude_projects / "p1" / "csess" / "subagents"
    sub_dir.mkdir(parents=True)
    (sub_dir / "agent-c1.meta.json").write_text(json.dumps({"toolUseId": "tu-c1"}), encoding="utf-8")
    (sub_dir / "agent-c1.jsonl").write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "agroute-route: route-121212121212"}}) + "\n",
        encoding="utf-8",
    )
    junc_sub = claude_projects / "p1" / "cjunc" / "subagents"
    junc_sub.parent.mkdir(parents=True)
    _create_junction(junc_sub, sub_dir)
    try:
        claude_tracker = ClaudeNativeTracker(projects_dir=claude_projects, state_root=base / "spool")
        assert claude_tracker.scan_live([(["csess"], ["csess"], None)]) is None
        c_events = claude_tracker.scan(["csess"])
        assert len(c_events) == 1 and c_events[0]["event"] == "started"
        assert c_events[0]["route_id"] == "route-121212121212"
        assert claude_tracker.scan(["cjunc"]) == []
    finally:
        _remove_junction(junc_sub)

    # 3. Codex: Live WAL SQLite + drive-case repository attribution + real NTFS junction refused + unknown lock.
    codex_state = base / "codex"
    repo_dir = base / "RepoDir"
    repo_dir.mkdir()
    rollout = codex_state / "sessions" / "r1.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "cx-open"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "agroute-route: route-abababababab"}}) + "\n",
        encoding="utf-8",
    )
    flipped_repo = str(repo_dir).swapcase().replace("\\", "/")
    spawn = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": "cx-parent", "agent_path": "/root/w"}}})
    state_con_db, hist_db = _write_codex_dbs(
        codex_state,
        [
            ("cx-parent", "", "2026-12-20T10:00:00Z", "2026-12-20T10:00:00Z", "{}", "gpt-6.2-sol", 0, None, flipped_repo),
            ("cx-open", str(rollout), "2026-12-20T10:01:00Z", "2026-12-20T10:01:00Z", spawn, "gpt-6.2-sol", 0, "/root/w", ""),
            ("cx-done", "", "2026-12-20T10:01:00Z", "2026-12-20T10:02:00Z", spawn, "gpt-6.2-sol", 0, "/root/d", ""),
        ],
        [
            ("cx-open", 1, "inProgress", "2026-12-20T10:01:00Z", None, "t1"),
            ("cx-done", 1, "completed", "2026-12-20T10:01:00Z", "2026-12-20T10:02:00Z", "t2"),
            ("cx-wal", 1, "inProgress", "2026-12-20T10:01:00Z", None, "t3"),
        ],
        wal=True,
    )
    # Keep a live WAL writer open while scanning, then close cleanly.
    wal_con = sqlite3.connect(state_con_db)
    junc_dir = codex_state / "junc-sessions"
    _create_junction(junc_dir, outside)
    try:
        wal_con.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("cx-wal", "", "2026-12-20T10:01:00Z", "2026-12-20T10:04:00Z", spawn, "gpt-6.2-sol", 1, "/root/w2", ""),
        )
        wal_con.commit()
        assert state_con_db.with_name(state_con_db.name + "-wal").exists()
        codex_tracker = CodexNativeTracker(codex_state)
        assert not _safe_file_within(junc_dir / "transcript.jsonl", codex_state)
        assert codex_tracker.scan_live([(["cx-parent"], ["cx-parent"], repo_dir)]) is None
        cx_events = {e["agent_id"]: e for e in codex_tracker.scan([], project_root=repo_dir)}
        assert "cx-open" not in cx_events
        assert cx_events["cx-done"]["event"] == "ended" and cx_events["cx-done"]["reason"] == "completed"
        assert cx_events["cx-wal"]["event"] == "ended" and cx_events["cx-wal"]["reason"] == "killed"
    finally:
        wal_con.close()
        _remove_junction(junc_dir)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows subprocess and pwsh")
def test_win32_hook_subprocess_unicode_and_pwsh_stop_command(tmp_path, monkeypatch):
    for var in ("AGROUTE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    # Include non-cp1252 Unicode (CJK + Greek), combined PowerShell curly single/double quotes,
    # brackets, spaces, and `$` so cp1252 mojibake or unescaped delimiters cannot pass.
    base = tmp_path / "Bob\u2019s \u201cDemo\u201d [caf\u00e9-\u65e5\u672c\u8a9e-\u03b1\u03b2] $x"
    repo = base / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / ".git" / "howhard").mkdir(parents=True)
    (repo / "agroute.toml").write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n'
        '[[agents.agy.cli_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n\n'
        '[agents.codex]\nplan = "plus-20"\n'
        '[[agents.codex.native_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n\n'
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-opus-5-5"\neffort = "high"\n',
        encoding="utf-8",
    )
    state_dir = repo / ".git" / "agroute"
    outside_cwd = tmp_path / "outside-cwd"
    outside_cwd.mkdir()
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    env = os.environ.copy()
    env["AGROUTE_SPOOL_DIR"] = str(spool)
    env["AGROUTE_SESSION_ID"] = "win-sess-unicode"
    env["CLAUDE_ENV_FILE"] = str(base / "claude.env")
    env["PYTHONUTF8"] = "0"  # prove cli.py forces UTF-8 for hook stdin even without UTF-8 mode

    router = Router(repo / "agroute.toml", project=repo, include_user_config=False)
    _seed_usage(router)
    planned = router.plan(
        "agy",
        {"decision_id": "9" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="win native test",
        session_id="win-sess-unicode",
        now="2026-12-20T10:01:00Z",
    )

    agr_bin = shutil.which("agr")
    assert agr_bin is not None, "agr console script must be installed on windows-latest"

    def run_hook_proc(event: str, host: str, payload: dict, *, use_agr_bin: bool = False) -> dict:
        # Omit --state-dir and --config and run from outside_cwd so repository discovery
        # depends strictly on UTF-8 decoding of payload["cwd"] / payload["workspacePaths"].
        cmd = (
            [agr_bin, "hook", event, "--host", host, "--no-user-config"]
            if use_agr_bin
            else [sys.executable, "-m", "agroute", "hook", event, "--host", host, "--no-user-config"]
        )
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            cwd=outside_cwd,
            env=env,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        return json.loads(proc.stdout.decode("utf-8"))

    # 1. session-start via the real `agr` console script writes LF-only export line under Unicode path.
    assert run_hook_proc("session-start", "claude", {"session_id": "win-sess-unicode", "cwd": str(repo)}, use_agr_bin=True) == {}
    env_bytes = (base / "claude.env").read_bytes()
    assert env_bytes == b"export AGROUTE_SESSION_ID=win-sess-unicode\n"

    # 2. post-tool backfills owner_session via stdin UTF-8 payload["cwd"] with Windows agr.exe syntax.
    unowned = router.plan(
        "agy",
        {"decision_id": "8" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="win backfill",
        now="2026-12-20T10:01:30Z",
    )
    assert unowned.get("owner_session") is None
    assert run_hook_proc(
        "post-tool",
        "agy",
        {
            "conversationId": "win-sess-unicode",
            "cwd": str(repo),
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": r'"C:\Users\Jörg\Scripts\agr.exe" plan --host agy --json'},
            },
            "result": json.dumps({"route_id": unowned["route_id"]}),
        },
        use_agr_bin=True,
    ) == {}
    assert router.show_route(unowned["route_id"], all_repos=False)["owner_session"] == {
        "host": "agy",
        "session_id": "win-sess-unicode",
    }

    stop_out = run_hook_proc(
        "stop",
        "agy",
        {
            "conversationId": "win-sess-unicode",
            "workspacePaths": [str(repo)],
            "cwd": str(outside_cwd),
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
        },
        use_agr_bin=True,
    )
    assert stop_out["decision"] == "continue"
    cancel_line = next(line for line in stop_out["reason"].splitlines() if "abandoned or never launched: " in line)
    cancel_cmd = cancel_line.split("abandoned or never launched: ", 1)[1]
    finished_line = next(line for line in stop_out["reason"].splitlines() if "finished: " in line)
    finished_cmd = finished_line.split("finished: ", 1)[1]
    assert "-ErrorAction Stop" in cancel_cmd
    assert "-ErrorAction Stop" in finished_cmd

    pwsh = shutil.which("pwsh")
    assert pwsh is not None, "pwsh is required on windows-latest"
    shells = [pwsh]
    win_ps = shutil.which("powershell")
    if win_ps is not None:
        shells.append(win_ps)

    for idx, shell in enumerate(shells):
        capture = base / f"captured-{idx}.json"
        probe_script = (
            f"function agr {{ [pscustomobject]@{{ pwd = (Get-Location).Path; argv = $args }} "
            f"| ConvertTo-Json -Compress | Set-Content -LiteralPath {hooks._ps_quote(str(capture))} -Encoding utf8 }}; "
            f"{cancel_cmd}"
        )
        # Keep the harness script path free of `[` / `]` because Windows PowerShell 5.1's
        # `-File` argument loader mishandles brackets; `repo`, `state_dir`, and `capture`
        # all stay inside `base` with brackets, `$`, non-cp1252 Unicode, and smart quotes.
        script_file = tmp_path / f"probe-{idx}.ps1"
        script_file.write_text(probe_script, encoding="utf-8-sig")
        pw_res = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        assert pw_res.returncode == 0, f"{shell}: {pw_res.stdout}\n{pw_res.stderr}"
        captured = json.loads(capture.read_text(encoding="utf-8-sig"))
        assert Path(captured["pwd"]) == repo
        assert captured["argv"] == ["close", planned["route_id"], "--status", "cancelled", "--state-dir", str(state_dir)]

    # Verify the raw-native finished command chaining (`; if ($LASTEXITCODE -eq 0) { ... }`) parses and passes literal args.
    raw_finished = hooks._finished_command(
        {
            "route_id": planned["route_id"],
            "decision_id": None,
            "qualified_model": "agy/gemini-4-carbon-high",
            "effort": "high",
        },
        repo,
        state_dir,
    )
    capture_fin = base / "captured-fin.json"
    fin_script = (
        "function howhard { $global:LASTEXITCODE = 0 }; "
        f"function agr {{ [pscustomobject]@{{ pwd = (Get-Location).Path; argv = $args }} "
        f"| ConvertTo-Json -Compress | Set-Content -LiteralPath {hooks._ps_quote(str(capture_fin))} -Encoding utf8 }}; "
        f"Push-Location -LiteralPath {hooks._ps_quote(str(repo))} -ErrorAction Stop; try {{ {raw_finished} }} finally {{ Pop-Location }}"
    )
    fin_script = fin_script.replace("<TASK>", "t").replace("<clean|loud|silent|interrupted>", "clean").replace("<EXECUTION_ID>", "e1").replace("<ORIGINAL_TASK_FILE>", "f").replace("<ORIGINAL_CONTEXT_JSON>", "c")
    fin_file = tmp_path / "probe-fin.ps1"
    fin_file.write_text(fin_script, encoding="utf-8-sig")
    pw_fin = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(fin_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert pw_fin.returncode == 0, f"{pw_fin.stdout}\n{pw_fin.stderr}"
    captured_fin = json.loads(capture_fin.read_text(encoding="utf-8-sig"))
    assert Path(captured_fin["pwd"]) == repo
    assert captured_fin["argv"] == ["close", planned["route_id"], "--obs", "e1", "--state-dir", str(state_dir), "--json"]

    # 3. session-end marks the route stale cleanly via stdin UTF-8 payload["cwd"].
    assert run_hook_proc("session-end", "agy", {"conversationId": "win-sess-unicode", "cwd": str(repo)}, use_agr_bin=True) == {}
    assert router.show_route(planned["route_id"], all_repos=False)["route_status"] == "stale"


@pytest.fixture
def stop_worker_store(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("PORTULA_", "AGROUTE_", "HOWHARD_", "XDG_")):
            monkeypatch.delenv(key)
    for key in (
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    ):
        directory = tmp_path / key
        directory.mkdir()
        monkeypatch.setenv(key, str(directory))
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True, timeout=10)
    router = Router(None, project=tmp_path, include_user_config=False)
    claim(router.config)
    return router.config.state_root


def _stop_worker_plan(index):
    return {
        "format": "agroute-route-plan-v1",
        "route_id": f"route-{index:012x}",
        "created_at": f"2026-12-25T08:00:{index:02d}Z",
        "host_agent": "claude",
        "target_agent": "claude",
        "execution_mode": "native",
        "resolved_target": {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"},
        "owner_session": {"host": "claude", "session_id": "stop-workers"},
    }


def _stop_worker_attach(route, identity):
    return {
        "format": "agroute-route-attach-v1",
        "route_id": route["route_id"],
        "attached_at": "2026-12-25T08:01:00Z",
        "worker_process": identity,
        "recorded_by": "attach",
    }


@contextmanager
def _stop_worker_child():
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as proc:
        try:
            yield proc
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _stop_worker_identity(proc):
    identity = capture_process_identity(proc.pid)
    if sys.platform == "win32" and not (identity or {}).get("start_token"):
        pytest.skip("Win32 could not read the test child's process creation time")
    assert (identity or {}).get("start_token")
    return identity


def _run_worker_stop(monkeypatch, capsys, host, session="stop-workers"):
    payload = {"session_id": session}
    if host == "agy":
        payload = {"conversationId": session, "fullyIdle": True}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["hook", "stop", "--host", host, "--no-user-config"]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize(("host", "decision"), [("claude", "block"), ("agy", "continue")])
def test_stop_with_live_then_ended_worker(stop_worker_store, monkeypatch, capsys, host, decision):
    route = _stop_worker_plan(1)
    with _stop_worker_child() as proc:
        append_route_records(stop_worker_store, [route, _stop_worker_attach(route, _stop_worker_identity(proc))])
        live_output = _run_worker_stop(monkeypatch, capsys, host)
    ended = json.loads(_run_worker_stop(monkeypatch, capsys, host))
    assert ended["decision"] == decision
    assert route["route_id"] in ended["reason"]
    # Use the host's existing output for no routes as the silence contract.
    assert live_output == _run_worker_stop(monkeypatch, capsys, host, session="no-routes")


def test_stop_mixed_live_and_unsettled_workers_counts_only_listed_routes(stop_worker_store, monkeypatch, capsys):
    live, ended = _stop_worker_plan(11), _stop_worker_plan(10)
    with _stop_worker_child() as proc:
        ended_identity = _stop_worker_identity(proc)
    with _stop_worker_child() as proc:
        append_route_records(stop_worker_store, [live, _stop_worker_attach(live, _stop_worker_identity(proc)), ended, _stop_worker_attach(ended, ended_identity)])
        reason = json.loads(_run_worker_stop(monkeypatch, capsys, "claude"))["reason"]
        assert reason.startswith("1 agroute route(s)")
        assert ended["route_id"] in reason
        assert live["route_id"] not in reason
        append_route_records(stop_worker_store, [_stop_worker_plan(index) for index in range(1, 10)])
        reason = json.loads(_run_worker_stop(monkeypatch, capsys, "claude"))["reason"]
        assert reason.startswith("10 agroute route(s)")
        assert reason.count("\n- route-") == 8
        assert "...and 2 more open route(s)" in reason
        assert live["route_id"] not in reason


@pytest.mark.parametrize("evidence", ["missing", "recycled", "model"])
def test_stop_lists_unverified_workers(stop_worker_store, monkeypatch, capsys, evidence):
    route = _stop_worker_plan(1)
    with _stop_worker_child() as proc:
        if evidence == "missing":
            record = _stop_worker_attach(route, {"pid": proc.pid, "start_token": None})
        elif evidence == "recycled":
            record = _stop_worker_attach(route, {**_stop_worker_identity(proc), "start_token": "1"})
        else:
            record = _stop_worker_attach(route, {})
            del record["worker_process"]
            record["subagent_id"] = "model-reported-worker"
        append_route_records(stop_worker_store, [route, record])
        reason = json.loads(_run_worker_stop(monkeypatch, capsys, "claude"))["reason"]
    assert reason.startswith("1 agroute route(s)")
    assert route["route_id"] in reason


def test_stop_names_exec_on_an_ended_native_plan(stop_worker_store, monkeypatch, capsys):
    route = _stop_worker_plan(1)
    append_route_records(stop_worker_store, [route])
    before = json.loads(_run_worker_stop(monkeypatch, capsys, "claude"))["reason"]
    assert "never launched" in before
    assert main([
        "exec", route["route_id"], "--no-channel", "--no-user-config", "--",
        sys.executable, "-c", "import time; time.sleep(0.1)",
    ]) == 0
    capsys.readouterr()
    reason = json.loads(_run_worker_stop(monkeypatch, capsys, "claude"))["reason"]
    assert route["route_id"] in reason
    assert "agr exec" in reason
    assert "never launched" not in reason


@pytest.mark.parametrize(("stored", "live", "listed"), [
    ("Fri Dec 25 16:00:00 2026", "Fri Dec 25 08:00:00 2026 UTC", False),
    ("Sat Dec 26 08:00:00 2026", "Fri Dec 25 08:00:00 2026 UTC", True),
    ("Fri Dec 25 16:00:00 2026", None, True),
])
def test_stop_with_legacy_ps_worker_identity(stop_worker_store, monkeypatch, capsys, stored, live, listed):
    route = _stop_worker_plan(1)
    with _stop_worker_child() as proc:
        append_route_records(stop_worker_store, [route, _stop_worker_attach(route, {
            "pid": proc.pid,
            "start_token": stored,
        })])

        def capture(pid):
            assert pid == proc.pid
            assert proc.poll() is None
            return {"pid": pid, "start_token": live}

        monkeypatch.setattr(hooks, "capture_process_identity", capture)
        result = json.loads(_run_worker_stop(monkeypatch, capsys, "claude"))
        if listed:
            assert result["decision"] == "block"
            assert route["route_id"] in result["reason"]
        else:
            assert result == {}


@pytest.mark.parametrize("failure", ["unavailable", "timeout"])
def test_stop_lists_worker_when_process_probe_cannot_confirm_identity(
    stop_worker_store, monkeypatch, capsys, failure,
):
    release = Event()
    finished = Event()

    def probe(pid):
        try:
            if failure == "unavailable":
                raise OSError("process lookup unavailable")
            release.wait(5)
            return identity
        finally:
            finished.set()

    with _stop_worker_child() as proc:
        identity = _stop_worker_identity(proc)
        route = _stop_worker_plan(1)
        append_route_records(stop_worker_store, [route, _stop_worker_attach(route, identity)])
        monkeypatch.setattr(hooks, "capture_process_identity", probe)
        try:
            with waiting_at_most(1.0):
                reason = json.loads(_run_worker_stop(monkeypatch, capsys, "claude"))["reason"]
            assert route["route_id"] in reason
        finally:
            release.set()
        assert finished.wait(2)
