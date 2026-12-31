"""Cross-platform tests for Windows packaging, plugin checks, and end-to-end CLI workflow (#444)."""

from __future__ import annotations

import importlib.util
import errno
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import tarfile
import time
import zipfile

import pytest

from agroute import Router, exec_channel, routes
from agroute.cli import main

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"


WINDOWS_HOWHARD_FLOOR = (7, 4, 0)


def _howhard_floor_meets_windows_minimum(requirement: str) -> bool:
    """Whether a `howhard>=X[.Y[.Z]]` requirement admits only versions at or above 7.4.0."""
    match = re.fullmatch(r"howhard>=(\d+(?:\.\d+){0,2})", requirement)
    if match is None:
        return False
    parts = tuple(int(part) for part in match.group(1).split("."))
    return parts + (0,) * (3 - len(parts)) >= WINDOWS_HOWHARD_FLOOR


def test_powershell_install_requires_windows_compatible_howhard() -> None:
    for name in ("README.md", "docs/quickstart.md"):
        markdown = (ROOT / name).read_text(encoding="utf-8")
        powershell = re.findall(r"^```powershell\n(.*?)^```", markdown, re.MULTILINE | re.DOTALL)
        installs = [
            shlex.split(line)
            for block in powershell
            for line in block.splitlines()
            if line.startswith("python -m pip install ") and "agroute" in line
        ]
        assert installs, f"{name} has no PowerShell install command for agroute"
        for command in installs:
            floors = [token for token in command if token.startswith("howhard")]
            assert floors and all(_howhard_floor_meets_windows_minimum(token) for token in floors), (name, floors)


@pytest.mark.parametrize("requirement,accepted", [
    ("howhard>=7.4.0", True),
    ("howhard>=7.4", True),
    ("howhard>=7.4.1", True),
    ("howhard>=7.5.0", True),
    ("howhard>=8", True),
    ("howhard>=7.3.9", False),
    ("howhard>=7.3", False),
    ("howhard>=7.0.0", False),
    ("howhard", False),
    ("howhard==7.4.0", False),
])
def test_windows_howhard_floor_accepts_7_4_0_and_later_only(requirement, accepted) -> None:
    assert _howhard_floor_meets_windows_minimum(requirement) is accepted


@pytest.fixture
def session_record_route(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git" / "howhard").mkdir(parents=True)
    cfg = repo / "agroute.toml"
    cfg.write_text('[agents.claude]\nplan = "max_20x"\n')
    router = Router(cfg, project=repo, include_user_config=False)
    router.usage_set("claude", session_used_pct=0, weekly_used_pct=0,
                     session_reset_at="2099-01-02T00:00:00Z", weekly_reset_at="2099-01-08T00:00:00Z",
                     now="2099-01-01T00:00:00Z")
    plan = router.plan("claude", {
        "decision_id": "a" * 64,
        "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"},
    }, prompt="task", now="2099-01-01T00:01:00Z")
    return router, plan


@pytest.mark.parametrize("event_count", [1, 2])
def test_exec_retries_a_session_record_that_temporarily_cannot_be_written(session_record_route, monkeypatch, event_count):
    router, plan = session_record_route
    write = exec_channel.write_channel_meta
    attempts = []

    def temporarily_locked(*args):
        attempts.append(args[-1]["session_id"])
        if len(attempts) == 1:
            raise PermissionError("session record temporarily held by a reader")
        return write(*args)

    monkeypatch.setattr(exec_channel, "write_channel_meta", temporarily_locked)
    monkeypatch.setattr(routes, "_exec_adapter_host", lambda argv: "claude")
    program = (
        "import json,sys; input(); "
        "print(json.dumps({'type':'system','subtype':'init','session_id':'resume-me'})); "
        + ("print(json.dumps({'type':'result','session_id':'resume-me','result':'done'})); " if event_count == 2 else "")
        + "sys.stdout.flush()"
    )
    assert routes.exec_plan_route(router.config, plan["route_id"], [
        sys.executable, "-c", program, "-p", "--output-format", "stream-json", "--", "task",
    ], stdout=io.BytesIO(), stderr=subprocess.DEVNULL) == 0
    meta = exec_channel.load_channel_meta(router.config.state_root, plan["route_id"])
    assert exec_channel.resume_target(meta)["session_id"] == "resume-me"
    assert attempts == ["resume-me", "resume-me"]


def _load_script(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_persistent_session_storage_failure_warns_once_like_v020(session_record_route, monkeypatch, capsys):
    router, plan = session_record_route

    def full(*args):
        raise OSError(errno.ENOSPC, "session store full")

    monkeypatch.setattr(exec_channel, "write_channel_meta", full)
    monkeypatch.setattr(routes, "_exec_adapter_host", lambda argv: "claude")
    program = (
        "import json,sys; input(); "
        "[print(json.dumps({'type':'system','subtype':'init','session_id':'pending'})) for _ in range(21)]; "
        "sys.exit(23)"
    )
    assert routes.exec_plan_route(router.config, plan["route_id"], [
        sys.executable, "-c", program, "-p", "--output-format", "stream-json", "--", "task",
    ], stdout=io.BytesIO(), stderr=subprocess.DEVNULL) == 23
    assert capsys.readouterr().err == (
        f"agroute: exec: route {plan['route_id']} goes on, but its state was not stored: "
        "[Errno 28] session store full\n"
    )


def test_exec_publication_retries_after_slow_identity_capture(session_record_route, monkeypatch, capsys):
    from types import SimpleNamespace
    from agroute import files

    router, plan = session_record_route
    clock, refusals = [0.0], []
    monkeypatch.setattr(files, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    monkeypatch.setattr(files, "is_windows", lambda: True)
    real_capture, real_replace = routes.capture_process_identity, os.replace
    record, _ = exec_channel.channel_paths(router.config.state_root, plan["route_id"])

    def slow_capture(pid):
        identity = real_capture(pid)
        clock[0] += 1.5
        return identity

    def brief_refusal(source, target):
        if Path(target) == record and Path(source).suffix == ".new" and not refusals:
            refusals.append(clock[0])
            error = PermissionError(errno.EACCES, "brief reader at publication")
            error.winerror = 32
            raise error
        return real_replace(source, target)

    monkeypatch.setattr(routes, "capture_process_identity", slow_capture)
    monkeypatch.setattr(os, "replace", brief_refusal)
    assert routes.exec_plan_route(router.config, plan["route_id"], [sys.executable, "-c", "pass"],
                                 no_channel=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    assert exec_channel.load_channel_meta(router.config.state_root, plan["route_id"]) is not None
    assert len(refusals) == 1 and refusals[0] >= 1.5
    assert capsys.readouterr().err == ""


def test_session_warning_is_immediate_and_not_repeated(session_record_route, tmp_path, monkeypatch, capsys):
    router, plan = session_record_route
    recorded = threading.Event()
    finish = tmp_path / "finish"
    real_start, real_wait = exec_channel.ExecSupervisor.start, exec_channel.ExecSupervisor.wait

    def full(*args):
        raise OSError(errno.ENOSPC, "session store full")

    def start(supervisor):
        callback = supervisor.on_session

        def record(session):
            try:
                return callback(session)
            finally:
                recorded.set()

        supervisor.on_session = record
        return real_start(supervisor)

    def wait(supervisor):
        try:
            assert recorded.wait(timeout=5)
            assert capsys.readouterr().err == (
                f"agroute: exec: route {plan['route_id']} goes on, but its state was not stored: "
                "[Errno 28] session store full\n"
            )
        finally:
            finish.write_text("finish")
        return real_wait(supervisor)

    monkeypatch.setattr(exec_channel, "write_channel_meta", full)
    monkeypatch.setattr(exec_channel.ExecSupervisor, "start", start)
    monkeypatch.setattr(exec_channel.ExecSupervisor, "wait", wait)
    monkeypatch.setattr(routes, "_exec_adapter_host", lambda argv: "claude")
    program = (
        "import json,sys,time\nfrom pathlib import Path\ninput()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'pending'}),flush=True)\n"
        f"while not Path({str(finish)!r}).exists(): time.sleep(0.01)\n"
        "raise SystemExit(23)\n"
    )
    assert routes.exec_plan_route(router.config, plan["route_id"], [
        sys.executable, "-c", program, "-p", "--output-format", "stream-json", "--", "task",
    ], stdout=io.BytesIO(), stderr=subprocess.DEVNULL) == 23
    assert capsys.readouterr().err == ""


def _write_tar(archive: Path, entries: list[tuple[str, int, bytes, str, bytes]]) -> None:
    with tarfile.open(archive, "w:gz") as output:
        for name, mode, tar_type, linkname, data in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            info.type = tar_type
            info.linkname = linkname
            if tar_type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                info.size = len(data)
                output.addfile(info, io.BytesIO(data))
            else:
                output.addfile(info)


def _write_zip(archive: Path, entries: list[tuple[str, int, int, bytes]]) -> None:
    with zipfile.ZipFile(archive, "w") as output:
        for name, file_type, mode, data in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = (file_type | mode) << 16
            if file_type == stat.S_IFDIR:
                info.external_attr |= 0x10
            output.writestr(info, data)


def test_verify_wheel_win32_helpers_and_mode_boundary(tmp_path: Path) -> None:
    verify = _load_script("agroute_verify_wheel_444", "scripts/verify-wheel.py")
    version = verify.read_checkout_version(ROOT)

    # Venv path selection for Windows vs POSIX.
    w_py, w_agr, w_forbid = verify.venv_paths(tmp_path / "venv", platform="win32")
    assert w_py == tmp_path / "venv" / "Scripts" / "python.exe"
    assert w_agr == tmp_path / "venv" / "Scripts" / "agr.exe"
    assert tmp_path / "venv" / "Scripts" / "agroute.exe" in w_forbid

    p_py, p_agr, p_forbid = verify.venv_paths(tmp_path / "venv", platform="linux")
    assert p_py == tmp_path / "venv" / "bin" / "python"
    assert p_agr == tmp_path / "venv" / "bin" / "agr"
    assert p_forbid == (tmp_path / "venv" / "bin" / "agroute",)

    # Isolated environment clears host overrides and redirects both POSIX and Windows roots.
    cfg_home = tmp_path / "cfg"
    cfg_home.mkdir()
    base_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": "/host/leak",
        "VIRTUAL_ENV": "/host/venv",
        "AGROUTE_STATE_DIR": "/host/state",
        "AGROUTE_USER_CONFIG": "/host/config.toml",
        "AGROUTE_AGY_STATE_DIR": "/host/agy",
        "AGROUTE_CODEX_STATE_DIR": "/host/codex",
        "XDG_RUNTIME_DIR": "/host/run",
        "CLAUDE_CODE_TMPDIR": "/host/claude-tmp",
    }
    iso = verify.isolated_environment(
        base_env,
        cfg_home,
        codex_home=tmp_path / "codex",
        claude_home=tmp_path / "claude",
        spool_dir=tmp_path / "spool",
    )
    for cleared in (
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "AGROUTE_STATE_DIR",
        "AGROUTE_USER_CONFIG",
        "AGROUTE_AGY_STATE_DIR",
        "AGROUTE_CODEX_STATE_DIR",
        "XDG_RUNTIME_DIR",
        "CLAUDE_CODE_TMPDIR",
    ):
        assert cleared not in iso
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "XDG_CONFIG_HOME"):
        assert Path(iso[key]).is_dir()
        assert str(cfg_home) in iso[key]

    # Dummy provider generation on Windows produces a .cmd shim + Python worker script.
    dummy_bin = tmp_path / "dummy-win"
    shim = verify.write_dummy_provider(dummy_bin, "claude", w_py, "hello win", platform="win32")
    assert shim == dummy_bin / "claude.cmd"
    assert shim.is_file()
    assert (dummy_bin / "claude_worker.py").is_file()
    assert "claude_worker.py" in shim.read_text(encoding="utf-8")

    # check_modes on win32 allows 0644 for 100755 sdist scripts without weakening POSIX or other checks.
    sdist_ok = tmp_path / "win-sdist.tar.gz"
    _write_tar(
        sdist_ok,
        [
            (f"agroute-{version}/", 0o755, tarfile.DIRTYPE, "", b""),
            (f"agroute-{version}/scripts/check", 0o644, tarfile.REGTYPE, "", b"#!/usr/bin/env bash\n"),
            (f"agroute-{version}/AGENTS.md", 0o644, tarfile.REGTYPE, "", b"doc\n"),
        ],
    )
    verify.check_modes(sdist_ok, root=ROOT, platform="win32")
    with pytest.raises(AssertionError, match=r"scripts/check \(file, 0644; expected file 0755\)"):
        verify.check_modes(sdist_ok, root=ROOT, platform="linux")

    # Win32 mode check still refuses 0600, untracked files, and wheel mode violations.
    sdist_bad = tmp_path / "win-sdist-bad.tar.gz"
    _write_tar(sdist_bad, [(f"agroute-{version}/scripts/check", 0o600, tarfile.REGTYPE, "", b"x")])
    with pytest.raises(AssertionError, match=r"scripts/check \(file, 0600; expected file 0644 or 0755\)"):
        verify.check_modes(sdist_bad, root=ROOT, platform="win32")

    wheel_bad = tmp_path / "win-wheel-bad.whl"
    _write_zip(wheel_bad, [("agroute/__init__.py", stat.S_IFREG, 0o600, b"x")])
    with pytest.raises(AssertionError, match=r"agroute/__init__\.py \(file, 0600; expected file 0644\)"):
        verify.check_modes(wheel_bad, root=ROOT, platform="win32")


def test_check_plugins_offline_and_portable_native_command(tmp_path: Path) -> None:
    check_plugins = _load_script("agroute_check_plugins_444", "scripts/check-plugins.py")

    # Real checkout passes offline validation cleanly.
    summary = check_plugins.validate_offline(ROOT)
    assert summary["version"] == check_plugins.read_checkout_version(ROOT)
    assert summary["agy_hooks"] >= 2
    assert summary["claude_hooks"] >= 6

    # Copy plugin files to a temp tree and verify tampered hook shell syntax or version fails.
    fake_repo = tmp_path / "repo"
    (fake_repo / "src" / "agroute").mkdir(parents=True)
    shutil.copy(ROOT / "src" / "agroute" / "__init__.py", fake_repo / "src" / "agroute" / "__init__.py")
    for rel in ("plugin.json", "hooks.json", "AGENTS.snippet.md"):
        shutil.copy(ROOT / rel, fake_repo / rel)
    for rel_dir in (".claude-plugin", ".antigravity-plugin", ".agents", "hooks", "skills"):
        shutil.copytree(ROOT / rel_dir, fake_repo / rel_dir)

    assert check_plugins.validate_offline(fake_repo)["version"] == summary["version"]

    # Shell metacharacter in hooks.json is rejected.
    agy_hooks_path = fake_repo / "hooks.json"
    orig_hooks = agy_hooks_path.read_text(encoding="utf-8")
    tampered = json.loads(orig_hooks)
    tampered["agroute-lifecycle"]["Stop"][0]["command"] = "agr hook stop --host agy && echo bad"
    agy_hooks_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(AssertionError, match="shell syntax"):
        check_plugins.validate_offline(fake_repo)
    agy_hooks_path.write_text(orig_hooks, encoding="utf-8")

    # Version mismatch in manifest is rejected.
    manifest_path = fake_repo / ".antigravity-plugin" / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "0.0.0-mismatch"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(AssertionError, match="expected version"):
        check_plugins.validate_offline(fake_repo)

    # Windows command builder resolves .cmd shims through COMSPEC /d /v:off /s /c.
    fake_win_bin = tmp_path / "win-bin"
    fake_win_bin.mkdir()
    (fake_win_bin / "claude.cmd").write_text("@echo off\r\n", encoding="utf-8")
    win_env = {
        "PATH": str(fake_win_bin),
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
    }
    args, exe = check_plugins.build_native_command(
        ("claude", "plugin", "validate", str(ROOT), "--strict"),
        platform="win32",
        env=win_env,
    )
    assert exe == r"C:\Windows\System32\cmd.exe"
    assert isinstance(args, str) and "/d /v:off /s /c" in args and "claude.cmd" in args

    with pytest.raises(FileNotFoundError, match="--offline"):
        check_plugins.build_native_command(
            ("agy", "plugin", "validate", str(ROOT)),
            platform="win32",
            env=win_env,
        )


def test_routes_and_exec_channel_win32_seam_helpers(tmp_path: Path) -> None:
    # _exec_adapter_host recognizes Windows .cmd/.exe/.bat shims case-insensitively on win32.
    assert routes._exec_adapter_host([r"C:\Tools\CLAUDE.CMD", "-p"], is_win32=True) == "claude"
    assert routes._exec_adapter_host([r"C:\Tools\codex.exe", "exec"], is_win32=True) == "codex"
    assert routes._exec_adapter_host([r"D:\bin\agy.bat", "-p"], is_win32=True) == "agy"
    assert routes._exec_adapter_host(["claude", "-p"], is_win32=False) == "claude"
    assert routes._exec_adapter_host(["claude.cmd", "-p"], is_win32=False) is None

    # _other_runtime is a safe no-op on Windows (does not depend on os.geteuid or XDG_RUNTIME_DIR).
    meta = {
        "socket": r"\\.\pipe\agroute-other-route-1",
        "exec_process": {"pid": os.getpid(), "start_token": "tok", "boot_id": "boot"},
    }
    assert exec_channel._other_runtime(tmp_path, "route-1", meta, None, is_win32=True) is None

    # Windows CRT raises OSError(EINVAL) when writing to a closed child stdin pipe;
    # ExecSupervisor must classify it as WorkerInputBroken so fast-exiting workers drain cleanly.
    import errno
    import types

    class _MinChannel:
        def bind(self, fn):
            self._write = fn

    class _BrokenStdin:
        def write(self, data):
            raise OSError(errno.EINVAL, "Invalid argument")

        def flush(self):
            pass

    proc = types.SimpleNamespace(stdin=_BrokenStdin())
    sup_win = exec_channel.ExecSupervisor(_MinChannel(), proc, io.BytesIO(), None, is_win32=True, win32_api=object())
    with pytest.raises(exec_channel.WorkerInputBroken):
        sup_win._write_input(b"hi\n")
    sup_posix = exec_channel.ExecSupervisor(_MinChannel(), proc, io.BytesIO(), None, is_win32=False)
    with pytest.raises(exec_channel.AgRouteError) as exc_info:
        sup_posix._write_input(b"hi\n")
    assert not isinstance(exc_info.value, exec_channel.WorkerInputBroken)


def test_check_plugins_cli_offline_exits_zero() -> None:
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check-plugins.py"), "--offline"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "offline; no installs" in res.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows end-to-end CLI workflow test")
def test_native_win32_cli_e2e_usage_plan_exec_send_close_list_hooks(tmp_path: Path, monkeypatch) -> None:
    """Exercise the complete native Windows CLI workflow in isolated state with a .cmd worker shim."""
    repo = tmp_path / "repo"
    (repo / ".git" / "howhard").mkdir(parents=True)
    appdata = tmp_path / "appdata"
    local_appdata = tmp_path / "localappdata"
    spool = tmp_path / "spool"
    fake_bin = tmp_path / "fake-bin"
    for d in (appdata, local_appdata, spool, fake_bin):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    monkeypatch.delenv("AGROUTE_STATE_DIR", raising=False)
    monkeypatch.delenv("AGROUTE_USER_CONFIG", raising=False)

    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n\n'
        '[agents.claude]\nplan = "max_20x"\n'
        '[[agents.claude.native_candidates]]\nmodel = "claude-sonnet-4-6"\neffort = "high"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-sonnet-4-6"\neffort = "high"\n',
        encoding="utf-8",
    )

    # Create a real Windows claude.cmd shim wrapping tests/fixtures/fake_host_worker.py.
    runner = fake_bin / "claude_runner.py"
    runner.write_text(
        f"import sys\nsys.path.insert(0, {str(FIXTURES)!r})\n"
        "import fake_host_worker\nraise SystemExit(fake_host_worker.main('claude'))\n",
        encoding="utf-8",
    )
    (fake_bin / "claude.cmd").write_text(
        f'@echo off\r\n"{sys.executable}" "{runner}" %*\r\n',
        encoding="utf-8",
    )
    fake_log = tmp_path / "worker.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(fake_log))
    monkeypatch.setenv("FAKE_STEPS", "20")
    monkeypatch.setenv("FAKE_STEP_S", "0.2")
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    router = Router(cfg, project=repo, include_user_config=False)
    for agent in ("agy", "claude", "codex"):
        router.usage_set(
            agent,
            session_used_pct=10.0,
            session_reset_at="2099-01-01T05:00:00Z",
            weekly_used_pct=10.0,
            weekly_reset_at="2099-01-07T00:00:00Z",
            now="2099-01-01T00:00:00Z",
        )

    plan_cli = router.plan(
        "agy",
        {
            "decision_id": "a" * 64,
            "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="pytest win32 e2e",
        now="2099-01-01T00:01:00Z",
    )
    route_id = plan_cli["route_id"]

    env = os.environ.copy()
    proc = subprocess.Popen(
        [sys.executable, "-m", "agroute", "exec", route_id, "--config", str(cfg), "--no-user-config"],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    resumed_pid = None
    try:
        meta_path, pipe_path = exec_channel.channel_paths(router.config.state_root, route_id)
        assert str(pipe_path).startswith(r"\\.\pipe\agroute-")
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            assert proc.poll() is None, f"agr exec exited early: {proc.stderr.read().decode('utf-8', 'replace')}"
            if meta_path.is_file() and fake_log.is_file() and '"turn_started"' in fake_log.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for Win32 agr exec worker turn start")

        live = router.send_route(route_id, "pytest win32 live steer", exec_args=["--config", str(cfg), "--no-user-config"])
        assert live["mode"] == "live" and live["delivery"] == "stdin" and live["protocol"] == "claude-stream-json"
        proc.wait(timeout=20)
        assert proc.returncode == 0

        meta = exec_channel.load_channel_meta(router.config.state_root, route_id)
        assert meta and meta.get("session_id"), proc.stderr.read().decode("utf-8", "replace")

        # Resume after exit with fast step timing.
        monkeypatch.setenv("FAKE_STEPS", "1")
        monkeypatch.setenv("FAKE_STEP_S", "0.05")
        resumed = router.send_route(
            route_id, "pytest win32 resumed turn", exec_args=["--config", str(cfg), "--no-user-config"]
        )
        assert resumed["mode"] == "resumed"
        resumed_pid = resumed["exec_pid"]
        resume_deadline = time.monotonic() + 20.0
        while time.monotonic() < resume_deadline:
            log_text = fake_log.read_text(encoding="utf-8")
            if "pytest win32 resumed turn" in log_text and not exec_channel.is_process_alive({"pid": resumed_pid}):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for resumed Win32 worker turn")

        # Close with supported howhard observation receipt and verify list + show.
        obs_id = "pytest-win32-obs"
        (repo / ".git" / "howhard" / "pending.jsonl").write_text(
            json.dumps(
                {
                    "id": obs_id,
                    "decision_id": None,
                    "observed_at": "2099-01-01T00:05:00+00:00",
                    "outcome": "clean",
                    "model": "claude/claude-sonnet-4-6",
                    "effort": "high",
                    "tokens": 5000,
                    "seconds": 2.0,
                    "cost_usd": 0.02,
                    "credit_usd": 0.20,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        closed = router.close_route(route_id, obs=obs_id, now="2099-01-01T00:06:00Z")
        assert closed["close_status"] == "done" and closed["linked_execution_id"] == obs_id
        shown = router.show_route(route_id, all_repos=False, now="2099-01-01T00:06:30Z")
        assert shown["route_status"] == "done" and shown["outcome"] == "clean"
        assert shown["worker_process"]["start_token"] and shown["worker_process"]["boot_id"]
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if resumed_pid is not None:
            subprocess.run(
                ["taskkill", "/PID", str(resumed_pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )


def test_readme_links_and_pictures_are_absolute_for_the_pypi_page() -> None:
    # PyPI renders README.md on its own page, where relative paths do not resolve.
    markdown = (ROOT / "README.md").read_text(encoding="utf-8")
    targets = re.findall(r"\]\(([^)\s]+)\)", markdown) + re.findall(r'src="([^"]+)"', markdown)
    assert len(targets) >= 3
    assert [target for target in targets if not target.startswith("https://")] == []
