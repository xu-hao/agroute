"""Shared pytest fixtures."""

import json
import os
import shutil
import tempfile
import time
import pytest


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path, request):
    """Prevent ambient user configuration, state, or live host model caches from leaking into tests."""
    from agroute.adapters import get_adapter

    # Routing tests outside the refresh contract use a synthetic provider response;
    # refresh tests supply their own doubles and must never call an ambient backend.
    def synthetic_probe(cwd):
        return {"session_5h": {"used_pct": 0, "reset_at": None}}

    def unexpected_probe(cwd):
        raise AssertionError("test did not install a provider double")

    probe = unexpected_probe if request.path.name == "test_auto_quota_refresh.py" else synthetic_probe
    for agent in ("codex", "claude", "agy"):
        monkeypatch.setattr(get_adapter(agent), "probe_usage", probe)
        monkeypatch.setattr(get_adapter(agent), "probe_plan_tier", lambda cwd: None)

    work_cwd = tmp_path / "cwd"
    work_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(work_cwd)
    monkeypatch.delenv("AGROUTE_STATE_DIR", raising=False)
    monkeypatch.delenv("AGROUTE_USER_CONFIG", raising=False)
    # A suite run from inside an agent session must not inherit that session's identity:
    # route ownership reads these before anything a test sets (#170).
    for var in ("AGROUTE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
                "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    # `agr exec` control sockets fall back here when the state-root path is too long for AF_UNIX.
    runtime_dir = tempfile.mkdtemp(prefix="agr-rt-", dir="/tmp")
    request.addfinalizer(lambda: shutil.rmtree(runtime_dir, ignore_errors=True))
    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime_dir)
    # Antigravity native-agent tracking reads this runtime state directory; never the real one.
    monkeypatch.setenv("AGROUTE_AGY_STATE_DIR", str(tmp_path / "agy-state"))
    monkeypatch.delenv("AGROUTE_CODEX_STATE_DIR", raising=False)

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.4",
                        "visibility": "list",
                        "priority": 1,
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                    },
                    {
                        "slug": "gpt-5.4-mini",
                        "visibility": "list",
                        "priority": 2,
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    claude_home = tmp_path / "claude-home"
    catalog_dir = claude_home / "cache" / "model-catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    (catalog_dir / "catalog.json").write_text(
        json.dumps(
            {
                "version": 2,
                "catalog": {
                    "config": {
                        "models": [
                            {
                                "id": "claude-opus-4-6",
                                "short_name": "Opus",
                                "section": "main",
                                "quick_select": True,
                                "runtime": {
                                    "effort_levels": ["high"],
                                    "default_effort": "high",
                                },
                            },
                            {
                                "id": "claude-sonnet-4-6",
                                "short_name": "Sonnet",
                                "section": "main",
                                "quick_select": True,
                                "runtime": {
                                    "effort_levels": ["medium", "high"],
                                    "default_effort": "medium",
                                },
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))

    spool_dir = tmp_path / "agroute-spool"
    spool_dir.mkdir(parents=True, exist_ok=True)
    (spool_dir / "agy_models_cache.json").write_text(
        json.dumps(
            {
                "format": "agroute-agy-models-cache-v1",
                "fetched_at": time.time(),
                "candidates": [
                    {"model": "gemini-2.5-pro", "effort": "high", "tier": "pro"},
                    {"model": "gemini-2.5-flash", "effort": "medium", "tier": "flash"},
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool_dir))


@pytest.fixture
def scoped_self_proc(tmp_path):
    """Observe kernel locks and this test process without depending on other processes."""
    proc = tmp_path / "scoped-self-proc"
    proc.mkdir()
    (proc / "locks").symlink_to("/proc/locks")
    (proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")
    return proc


def write_howhard_payload_decision(
    hh_root,
    decision_id: str,
    document: dict,
    *,
    created_at: str = "2026-11-21T00:00:00+00:00",
) -> None:
    """Write a canonical howhard 4.0 receipt row into `<hh_root>/payloads.sqlite3`."""
    from pathlib import Path
    import sqlite3
    import zstandard as zstd

    hh_path = Path(hh_root)
    hh_path.mkdir(parents=True, exist_ok=True)
    db_path = hh_path / "payloads.sqlite3"
    raw = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    compressed = zstd.ZstdCompressor(level=3).compress(raw)
    chosen = document.get("chosen") if isinstance(document.get("chosen"), dict) else None
    ctx = document.get("context") if isinstance(document.get("context"), dict) else {}
    proj = ctx.get("project_context") if isinstance(ctx.get("project_context"), dict) else {}
    sel = document.get("selection") if isinstance(document.get("selection"), dict) else {}
    cap_met = sel.get("cap_met") if isinstance(sel.get("cap_met"), bool) else document.get("cap_met")
    needs_review = sel.get("needs_review") if isinstance(sel.get("needs_review"), bool) else document.get("needs_review")
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, payload BLOB NOT NULL)")
        db.execute(
            """CREATE TABLE IF NOT EXISTS decisions (
                decision_id TEXT PRIMARY KEY,
                payload BLOB NOT NULL,
                created_at TEXT NOT NULL,
                chosen TEXT,
                context_summary TEXT,
                selection TEXT,
                task_type TEXT,
                risk_class TEXT,
                cap_met INTEGER,
                needs_review INTEGER
            )"""
        )
        db.execute(
            "INSERT OR REPLACE INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                decision_id,
                compressed,
                created_at,
                json.dumps(chosen, sort_keys=True, separators=(",", ":")) if chosen is not None else None,
                json.dumps(
                    {"task_text": ctx.get("task_text"), "project_fingerprint": proj.get("fingerprint")},
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                json.dumps(
                    {k: sel[k] for k in ("objective", "retry_policy", "on_cap_unmet") if k in sel},
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                document.get("task_type") if isinstance(document.get("task_type"), str) else None,
                document.get("risk_class") if isinstance(document.get("risk_class"), str) else None,
                int(cap_met) if isinstance(cap_met, bool) else None,
                int(needs_review) if isinstance(needs_review, bool) else None,
            ),
        )


@pytest.fixture
def nondumpable_proc(tmp_path, request):
    """Expose real kernel locks and a same-UID process with inaccessible descriptors."""
    import subprocess
    import sys
    from pathlib import Path

    def start(targets=(), padding=()):
        proc = tmp_path / "nondumpable-proc"
        proc.mkdir()
        (proc / "locks").symlink_to("/proc/locks")
        (proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")
        # Keep targets and subsequent padding on one CPU's lock list so removing
        # the padding mid-read skips targets in the kernel's seq_file iterator.
        script = """
import ctypes, fcntl, os, sys
os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
targets = [open(path, 'wb') for path in sys.argv[2:]]
for file in targets:
    fcntl.flock(file, fcntl.LOCK_EX)
for fd in sys.argv[1].split():
    fcntl.flock(int(fd), fcntl.LOCK_EX)
assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0
print('ready', flush=True)
sys.stdin.read()
"""
        if not padding:
            targets = [*targets, *(tmp_path / f"pad-{i}" for i in range(100))]
        child = subprocess.Popen(
            [sys.executable, "-c", script, " ".join(map(str, padding)), *targets],
            pass_fds=padding, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

        def stop():
            with child:
                child.kill()

        request.addfinalizer(stop)
        assert child.stdout.readline() == b"ready\n"
        pid = proc / str(child.pid)
        pid.symlink_to(f"/proc/{child.pid}")
        assert pid.stat().st_uid == os.geteuid()
        try:
            os.readlink(pid / "fd" / "0")
        except PermissionError:
            pass
        else:
            pytest.skip("privileged reader can inspect non-dumpable processes")
        assert len((proc / "locks").read_bytes()) > 4096
        return proc

    return start


@pytest.fixture
def scan_released_lock(monkeypatch, tmp_path):
    """Check actual kernel bytes so ambient churn cannot masquerade as a stable scan."""
    import fcntl

    def scan(tracker, owner, child, *, churn=False):
        original_open, original_read = os.open, os.read
        passes = []
        locks_fd = None

        def open_hook(path, flags, *args, **kwargs):
            nonlocal locks_fd
            if path != tracker.proc_root / "locks":
                return original_open(path, flags, *args, **kwargs)
            if churn:
                fcntl.flock(toggle, fcntl.LOCK_UN if len(passes) % 2 else fcntl.LOCK_EX)
            passes.append(bytearray())
            locks_fd = original_open(path, flags, *args, **kwargs)
            return locks_fd

        def read_hook(fd, size):
            nonlocal locks_fd
            chunk = original_read(fd, size)
            if fd == locks_fd:
                passes[-1].extend(chunk)
                if not chunk:
                    locks_fd = None
            return chunk

        with (tmp_path / "toggle").open("wb") as toggle, monkeypatch.context() as patch:
            patch.setattr(os, "open", open_hook)
            patch.setattr(os, "read", read_hook)
            for _ in range(10):
                passes.clear()
                events = list(tracker.scan([owner]))
                assert 2 <= len(passes) <= 4
                assert all(len(data) > 4096 for data in passes)
                assert all(a != b for a, b in zip(passes[:-2], passes[1:-1]))
                if passes[-2] == passes[-1]:
                    assert not churn
                    return events
                # All four passes changed. This scan must be unknown even when
                # the churn came from the host. Seek a stable pair in a fresh scan.
                assert len(passes) == 4
                assert all(event["agent_id"] != child for event in events)
                if churn:
                    return events
        pytest.fail("no consecutive stable kernel snapshots in ten scans")

    return scan
