"""Shared pytest fixtures."""

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import pytest


def trusted_router(*args, **kwargs):
    """A Router whose project file the test's user approved the public way, as `agr config trust` does (#312)."""
    from agroute import Router

    router = Router(*args, **kwargs)
    router.config_trust()
    return router


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path, tmp_path_factory, request):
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

    # A file a test wrote a moment ago is not "just written" to the reads that keep results while a
    # source is unchanged (#282): the tests of that rule set the clock themselves.
    from agroute import source_reads

    monkeypatch.setattr(source_reads, "_clock_ns", lambda: time.time_ns() + 60 * 10**9)

    work_cwd = tmp_path / "cwd"
    work_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(work_cwd)
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("AGROUTE_STATE_DIR", raising=False)
    monkeypatch.delenv("AGROUTE_USER_CONFIG", raising=False)
    # A suite run from inside an agent session must not inherit that session's identity:
    # route ownership reads these before anything a test sets (#170).
    for var in ("AGROUTE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
                "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    # Outside `tmp_path`, which many tests use as the project: an approval file inside the project
    # it approves is refused (#312).
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("APPDATA", str(tmp_path_factory.mktemp("appdata")))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    # `agr exec` control sockets fall back here when the state-root path is too long for AF_UNIX.
    runtime_parent = "/tmp" if os.name != "nt" and os.path.isdir("/tmp") else None
    runtime_dir = tempfile.mkdtemp(prefix="agr-rt-", dir=runtime_parent)
    request.addfinalizer(lambda: shutil.rmtree(runtime_dir, ignore_errors=True))
    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime_dir)
    # Antigravity native-agent tracking reads this runtime state directory; never the real one.
    monkeypatch.setenv("AGROUTE_AGY_STATE_DIR", str(tmp_path / "agy-state"))
    monkeypatch.delenv("AGROUTE_CODEX_STATE_DIR", raising=False)

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        try:
            (home / ".codex").symlink_to(codex_home, target_is_directory=True)
        except OSError:
            pass
    else:
        (home / ".codex").symlink_to(codex_home)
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
    if os.name == "nt":
        try:
            (home / ".claude").symlink_to(claude_home, target_is_directory=True)
        except OSError:
            pass
    else:
        (home / ".claude").symlink_to(claude_home)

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


def _synthetic_proc_locks(monkeypatch, locks_path: Path, pid: int) -> None:
    """Serve a steady multi-chunk procfs-like lock listing at `locks_path` without reading `/proc/locks`."""
    locks_path.write_bytes(b"")
    lines = [
        f"{idx}: FLOCK  ADVISORY  WRITE {pid} fd:01:{9000000 + idx} 0 EOF\n".encode("ascii")
        for idx in range(1, 161)
    ]
    mid = len(lines) // 2
    chunks = (b"".join(lines[:mid]), b"".join(lines[mid:]))
    original_open, original_read, original_close = os.open, os.read, os.close
    streams: dict[int, object] = {}

    def open_hook(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if not kwargs.get("dir_fd") and os.fspath(path) == str(locks_path):
            streams[fd] = iter(chunks)
        return fd

    def read_hook(fd, size):
        stream = streams.get(fd)
        if stream is not None:
            return next(stream, b"")
        return original_read(fd, size)

    def close_hook(fd):
        streams.pop(fd, None)
        return original_close(fd)

    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "read", read_hook)
    monkeypatch.setattr(os, "close", close_hook)


@pytest.fixture
def nondumpable_proc(tmp_path, monkeypatch, request):
    """Expose a same-UID process with inaccessible descriptors and a steady or real lock table."""
    import subprocess
    import sys
    from agroute.proc_locks import read_proc_locks

    def start(targets=(), padding=()):
        proc = tmp_path / "nondumpable-proc"
        proc.mkdir()
        use_real_locks = bool(targets or padding)
        if use_real_locks:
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
        if use_real_locks:
            assert len((proc / "locks").read_bytes()) > 4096
        else:
            _synthetic_proc_locks(monkeypatch, proc / "locks", child.pid)
            snap = read_proc_locks(proc)
            assert snap is not None and not snap.single_atomic_read and snap.is_live_procfs
        return proc

    return start


def write_token_credit(at: str, credit_usd: float, *, agent="codex") -> None:
    """One synthetic local response, at a catalog rate of 10 USD per million output tokens."""
    tokens = round(credit_usd * 100_000)
    usage = {"input_tokens": 0, "output_tokens": tokens}
    if agent == "codex":
        path = Path(os.environ["CODEX_HOME"]) / "sessions" / "calibration.jsonl"
        row = {"timestamp": at, "type": "event_msg", "payload": {
            "type": "token_count", "info": {"model": "gpt-6.1-sol", "last_token_usage": usage},
        }}
    else:
        path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "calibration.jsonl"
        row = {"timestamp": at, "type": "assistant", "message": {
            "id": at, "model": "claude-sonnet-5-5", "usage": usage,
        }}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
