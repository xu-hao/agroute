"""Cross-platform provider CLI resolution, shim handling, and Win32 Job Object launch tests (#441).

Exercises:
1. Injectable Win32 resolution, npm/cmd shim preparation, Job Object launch/teardown,
   upstream #439 identity verification, Windows signal handling, and encoding on Linux and macOS.
2. Real native Win32 subprocess, cmd.exe shim, Job Object kill-on-close, settled-probe
   survivor, and bounded-pipe behavior on `windows-latest`.
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agroute import AgRouteError, adapters, discovery, liveness, process_launch, usage, usage_process
from agroute.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, get_adapter
from agroute.process_launch import (
    CMD_MAX_CMDLINE_CHARS,
    CREATE_NEW_PROCESS_GROUP,
    CREATE_SUSPENDED,
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    LaunchedProcess,
    MAX_CMDLINE_CHARS,
    PROCESS_SET_QUOTA,
    PROCESS_TERMINATE,
    TH32CS_SNAPTHREAD,
    THREAD_SUSPEND_RESUME,
    Win32JobApi,
    _IoCounters,
    _JobObjectBasicLimitInformation,
    _JobObjectExtendedLimitInformation,
    _ThreadEntry32,
    launch_process,
    prepare_command_argv,
    resolve_executable,
    terminate_win32_tree_fallback,
)


# ---------------------------------------------------------------------------
# Helpers for injectable Win32 seams
# ---------------------------------------------------------------------------


class _FakeJobApi:
    """In-memory Win32 Job Object & thread-resume API tracking every handle and call."""

    def __init__(
        self,
        *,
        job_handle: int | None = 0x1000_0000_0010,
        set_info_ok: bool = True,
        assign_ok: bool = True,
        open_proc_handle: int | None = 0x1000_0000_0020,
        snap_handle: int | None = 0x1000_0000_0030,
        thread_handle: int | None = 0x1000_0000_0040,
        threads: list[tuple[int, int]] | None = None,
        resume_counts: list[int] | None = None,
        last_error: int = 0,
    ) -> None:
        self.job_handle = job_handle
        self.set_info_ok = set_info_ok
        self.assign_ok = assign_ok
        self.open_proc_handle = open_proc_handle
        self.snap_handle = snap_handle
        self.thread_handle = thread_handle
        self.threads = threads if threads is not None else [(777, 1234)]
        self.resume_counts = list(resume_counts) if resume_counts is not None else [1]
        self.last_error = last_error

        self.set_info_calls: list[tuple[int, int, int, int]] = []
        self.assign_calls: list[tuple[int, int]] = []
        self.terminate_job_calls: list[tuple[int, int]] = []
        self.terminate_proc_calls: list[tuple[int, int]] = []
        self.open_proc_calls: list[tuple[int, bool, int]] = []
        self.resumed_threads: list[int] = []
        self.closed_handles: list[int] = []
        self.open_handles: set[int] = set()
        self._iter_idx = 0

    def _track_open(self, handle: int | None) -> int | None:
        if isinstance(handle, int) and handle not in (0, process_launch.INVALID_HANDLE_VALUE):
            self.open_handles.add(handle)
        return handle

    def _track_close(self, handle: int) -> bool:
        self.closed_handles.append(handle)
        self.open_handles.discard(handle)
        return True

    def api(self) -> Win32JobApi:
        def create_job(_sa, _name):
            return self._track_open(self.job_handle)

        def set_info(job, info_cls, info_ptr, length):
            raw = ctypes.cast(info_ptr, ctypes.POINTER(_JobObjectExtendedLimitInformation)).contents
            self.set_info_calls.append((job, info_cls, raw.BasicLimitInformation.LimitFlags, length))
            return self.set_info_ok

        def assign(job, proc):
            self.assign_calls.append((job, proc))
            return self.assign_ok

        def terminate_job(job, code):
            self.terminate_job_calls.append((job, code))
            return True

        def open_proc(access, inherit, pid):
            self.open_proc_calls.append((access, inherit, pid))
            return self._track_open(self.open_proc_handle)

        def terminate_proc(handle, code):
            self.terminate_proc_calls.append((handle, code))
            return True

        def snap(_flags, _pid):
            self._iter_idx = 0
            return self._track_open(self.snap_handle)

        def _fill_thread(entry_ptr) -> bool:
            if self._iter_idx >= len(self.threads):
                return False
            tid, owner_pid = self.threads[self._iter_idx]
            self._iter_idx += 1
            entry = ctypes.cast(entry_ptr, ctypes.POINTER(_ThreadEntry32)).contents
            entry.th32ThreadID = tid
            entry.th32OwnerProcessID = owner_pid
            return True

        def open_thread(_access, _inherit, _tid):
            return self._track_open(self.thread_handle)

        def resume_thread(handle):
            self.resumed_threads.append(handle)
            if self.resume_counts:
                return self.resume_counts.pop(0)
            return 1

        return Win32JobApi(
            create_job_object=create_job,
            set_information_job_object=set_info,
            assign_process_to_job_object=assign,
            terminate_job_object=terminate_job,
            open_process=open_proc,
            terminate_process=terminate_proc,
            create_toolhelp32_snapshot=snap,
            thread32_first=lambda _s, e: _fill_thread(e),
            thread32_next=lambda _s, e: _fill_thread(e),
            open_thread=open_thread,
            resume_thread=resume_thread,
            close_handle=self._track_close,
            get_last_error=lambda: self.last_error,
        )


class _FakeProc:
    def __init__(self, pid: int = 1234, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.terminated = 0
        self.killed = 0
        self.waits: list[float | None] = []
        self.stdin = None
        self.stdout = None
        self.stderr = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        self.returncode = 1

    def kill(self) -> None:
        self.killed += 1
        self.returncode = 1

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def _write_npm_shim(path: Path, entry_rel: str, *, style: str = "modern") -> Path:
    if style == "modern":
        body = (
            "@ECHO off\r\n"
            "GOTO start\r\n"
            ":find_dp0\r\n"
            "SET dp0=%~dp0\r\n"
            "EXIT /b\r\n"
            ":start\r\n"
            "SETLOCAL\r\n"
            "CALL :find_dp0\r\n"
            'IF EXIST "%dp0%\\node.exe" (\r\n'
            '  SET "_prog=%dp0%\\node.exe"\r\n'
            ") ELSE (\r\n"
            '  SET "_prog=node"\r\n'
            "  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n"
            ")\r\n"
            f'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\{entry_rel}" %*\r\n'
        )
    elif style == "legacy":
        body = (
            '@IF EXIST "%~dp0\\node.exe" (\r\n'
            f'  "%~dp0\\node.exe"  "%~dp0\\{entry_rel}" %*\r\n'
            ") ELSE (\r\n"
            "  @SETLOCAL\r\n"
            "  @SET PATHEXT=%PATHEXT:;.JS;=;%\r\n"
            f'  node  "%~dp0\\{entry_rel}" %*\r\n'
            ")\r\n"
        )
    else:
        body = f'@echo off\r\n"%~dp0\\node.exe" "%~dp0\\{entry_rel}" %*\r\n'
    path.write_bytes(body.encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# 1. ABI struct sizes
# ---------------------------------------------------------------------------


def test_win32_job_abi_struct_sizes() -> None:
    is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
    assert ctypes.sizeof(_IoCounters) == 48
    assert ctypes.sizeof(_ThreadEntry32) == 28
    if is_64:
        assert ctypes.sizeof(_JobObjectBasicLimitInformation) == 64
        assert ctypes.sizeof(_JobObjectExtendedLimitInformation) == 144
    else:
        assert ctypes.sizeof(_JobObjectBasicLimitInformation) == 48
        assert ctypes.sizeof(_JobObjectExtendedLimitInformation) == 112


# ---------------------------------------------------------------------------
# 2. Executable resolution (PATH + PATHEXT, no CWD hijack)
# ---------------------------------------------------------------------------


def test_resolve_executable_respects_path_and_pathext_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dir1 = tmp_path / "first"
    dir2 = tmp_path / "second"
    cwd_dir = tmp_path / "repo"
    for d in (dir1, dir2, cwd_dir):
        d.mkdir()
    # CWD decoy must never be returned unless explicitly listed on PATH.
    (cwd_dir / "claude.cmd").write_text("@echo decoy\n", encoding="utf-8")
    monkeypatch.chdir(cwd_dir)

    assert resolve_executable("claude", path=f"{dir1};{dir2}", pathext=".EXE;.CMD", is_win32=True) is None

    # PATH directory order beats PATHEXT order.
    first_cmd = dir1 / "claude.CMD"
    second_exe = dir2 / "claude.exe"
    first_cmd.write_text("@echo off\n", encoding="utf-8")
    second_exe.write_text("exe", encoding="utf-8")
    assert resolve_executable("claude", path=f'"{dir1}";"{dir2}"', pathext=".EXE;.CMD", is_win32=True) == str(first_cmd)

    # Within one directory, PATHEXT order picks .exe before .cmd.
    first_exe = dir1 / "claude.exe"
    first_exe.write_text("exe", encoding="utf-8")
    assert resolve_executable("claude", path=str(dir1), pathext=".EXE;.CMD", is_win32=True) == str(first_exe)

    # Skip .ps1 scripts and directories named like executables.
    ps_dir = tmp_path / "ps_only"
    ps_dir.mkdir()
    (ps_dir / "codex.ps1").write_text("Write-Host hi\n", encoding="utf-8")
    (ps_dir / "codex.exe").mkdir()
    assert resolve_executable("codex", path=str(ps_dir), pathext=".PS1;.EXE;.CMD", is_win32=True) is None

    # Default PATHEXT when unset/empty finds .bat / .cmd.
    bat_dir = tmp_path / "bat_only"
    bat_dir.mkdir()
    agy_bat = bat_dir / "agy.bat"
    agy_bat.write_text("@echo off\n", encoding="utf-8")
    assert resolve_executable("agy", path=str(bat_dir), pathext="", is_win32=True) == str(agy_bat)

    # Explicit directory path does not search PATH.
    assert resolve_executable(str(agy_bat), path=str(ps_dir), pathext=".EXE", is_win32=True) == str(agy_bat)


def test_resolve_executable_posix_delegates_to_shutil_which(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(shutil, "which", lambda name, path=None: (calls.append((name, path)), "/fake/" + name)[1])
    assert resolve_executable("agy", path="/bin", is_win32=False) == "/fake/agy"
    assert calls == [("agy", "/bin")]


# ---------------------------------------------------------------------------
# 3. Argument preparation for native executables, npm shims, and .cmd/.bat shims
# ---------------------------------------------------------------------------


def test_prepare_command_argv_posix_is_unchanged() -> None:
    argv = ["codex", "exec", "--", "line1\nline2", 'quote "x"', "100%", ""]
    prepared = prepare_command_argv(argv, is_win32=False)
    assert prepared.kind == "posix"
    assert prepared.executable is None
    assert prepared.args == argv


def test_prepare_command_argv_rejects_empty_and_nul() -> None:
    with pytest.raises(AgRouteError, match="empty argv"):
        prepare_command_argv([], is_win32=False)
    with pytest.raises(AgRouteError, match="NUL"):
        prepare_command_argv(["claude", "bad\x00arg"], is_win32=False)
    with pytest.raises(AgRouteError, match="NUL"):
        prepare_command_argv(["claude", "bad\x00arg"], is_win32=True)


def test_prepare_command_argv_missing_binary_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        prepare_command_argv(["missing-cli"], path=str(tmp_path), pathext=".EXE;.CMD", is_win32=True)


def test_prepare_command_argv_native_exe_preserves_all_characters(tmp_path: Path) -> None:
    exe = tmp_path / "claude.exe"
    exe.write_text("exe", encoding="utf-8")
    specials = [
        "hello world",
        "café 日本語 🚀",
        'say "hi"',
        "",
        "C:\\dir with spaces\\",
        "%PATH%",
        "!VAR!",
        "a&b|c<d>e^f(g)",
        "line1\r\nline2",
    ]
    prepared = prepare_command_argv(["claude", *specials], path=str(tmp_path), pathext=".EXE", is_win32=True)
    assert prepared.kind == "native"
    assert prepared.executable == str(exe)
    assert prepared.args == [str(exe), *specials]

    with pytest.raises(AgRouteError, match=str(MAX_CMDLINE_CHARS)):
        prepare_command_argv(["claude", "x" * (MAX_CMDLINE_CHARS + 10)], path=str(tmp_path), pathext=".EXE", is_win32=True)


@pytest.mark.parametrize("style", ["modern", "legacy", "minimal"])
def test_prepare_command_argv_unwraps_standard_npm_cmd_shims(tmp_path: Path, style: str) -> None:
    shim_dir = tmp_path / "npm bin"
    entry = shim_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("console.log('ok');\n", encoding="utf-8")
    local_node = shim_dir / "node.exe"
    local_node.write_text("node", encoding="utf-8")
    shim = _write_npm_shim(shim_dir / "codex.cmd", r"node_modules\@openai\codex\bin\codex.js", style=style)

    args = ["exec", "--", 'a "b" & %PATH% !X!\nline2', "café", ""]
    prepared = prepare_command_argv(["codex", *args], path=str(shim_dir), pathext=".CMD;.EXE", is_win32=True)
    assert prepared.kind == "npm_shim"
    assert prepared.executable == str(local_node)
    assert prepared.resolved_path == str(shim)
    assert prepared.args == [str(local_node), str(entry), *args]


def test_prepare_command_argv_npm_shim_falls_back_to_path_node_and_refuses_custom(tmp_path: Path) -> None:
    shim_dir = tmp_path / "npm"
    node_dir = tmp_path / "nodejs"
    entry = shim_dir / "node_modules" / "pkg" / "cli.js"
    entry.parent.mkdir(parents=True)
    node_dir.mkdir()
    entry.write_text("console.log('ok');\n", encoding="utf-8")
    path_node = node_dir / "node.exe"
    path_node.write_text("node", encoding="utf-8")
    _write_npm_shim(shim_dir / "claude.cmd", r"node_modules\pkg\cli.js", style="modern")

    prepared = prepare_command_argv(
        ["claude", "-p", "/usage"],
        path=f"{shim_dir};{node_dir}",
        pathext=".CMD;.EXE",
        is_win32=True,
    )
    assert prepared.kind == "npm_shim"
    assert prepared.executable == str(path_node)

    # Custom shim with extra command must NOT be unwrapped.
    custom = shim_dir / "custom.cmd"
    custom.write_text(
        "@echo off\r\n"
        "SET EXTRA=1\r\n"
        '"%~dp0\\node.exe" "%~dp0\\node_modules\\pkg\\cli.js" %*\r\n',
        encoding="utf-8",
    )
    custom_prepared = prepare_command_argv(
        ["custom", "hello world"],
        path=str(shim_dir),
        pathext=".CMD",
        env={"COMSPEC": r"C:\Windows\System32\cmd.exe"},
        is_win32=True,
    )
    assert custom_prepared.kind == "cmd_shim"
    assert custom_prepared.executable == r"C:\Windows\System32\cmd.exe"


def test_prepare_command_argv_cmd_shim_quotes_safe_and_rejects_unsafe(tmp_path: Path) -> None:
    shim = tmp_path / "my shim" / "agy.cmd"
    shim.parent.mkdir()
    shim.write_text("@echo off\r\necho %*\r\n", encoding="utf-8")
    env = {"COMSPEC": r"C:\Windows\System32\cmd.exe"}

    prepared = prepare_command_argv(
        ["agy", "hello world", "café 日本語", "", "C:\\dir\\", "a&b|c<d>e^f(g)"],
        path=str(shim.parent),
        pathext=".CMD",
        env=env,
        is_win32=True,
    )
    assert prepared.kind == "cmd_shim"
    assert isinstance(prepared.args, str)
    assert prepared.args.startswith(r'"C:\Windows\System32\cmd.exe" /d /v:off /s /c "')
    assert '""' in prepared.args
    assert '"C:\\dir\\\\"' in prepared.args
    assert '"a&b|c<d>e^f(g)"' in prepared.args
    assert '"café 日本語"' in prepared.args

    for bad in ("a\nb", "a\rb", 'say "hi"', "%PATH%", "!DELAYED!"):
        with pytest.raises(AgRouteError, match="cannot be passed safely"):
            prepare_command_argv(["agy", bad], path=str(shim.parent), pathext=".CMD", env=env, is_win32=True)

    with pytest.raises(AgRouteError, match=str(CMD_MAX_CMDLINE_CHARS)):
        prepare_command_argv(
            ["agy", "x" * (CMD_MAX_CMDLINE_CHARS + 1)],
            path=str(shim.parent),
            pathext=".CMD",
            env=env,
            is_win32=True,
        )

    # CVE-2024-43402: trailing dots/spaces still classify as batch shim.
    assert process_launch._normalized_win32_suffix(r"C:\bin\agy.cmd .") == ".cmd"
    assert process_launch._normalized_win32_suffix(r"C:\bin\agy.bat.") == ".bat"

    # Explicit .ps1 path fails closed.
    ps1 = tmp_path / "script.ps1"
    ps1.write_text("Write-Host ok\n", encoding="utf-8")
    with pytest.raises(AgRouteError, match="PowerShell"):
        prepare_command_argv([str(ps1)], is_win32=True)


# ---------------------------------------------------------------------------
# 4. Injectable Job Object launch, teardown, settle, and fallback safety
# ---------------------------------------------------------------------------


def test_launch_process_kill_on_close_true_sets_flag_and_resumes_suspended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = tmp_path / "claude.exe"
    exe.write_text("exe", encoding="utf-8")
    fake_api = _FakeJobApi()
    seen_popen: dict = {}

    def fake_popen(args, **kwargs):
        seen_popen["args"] = args
        seen_popen["kwargs"] = kwargs
        return _FakeProc(pid=1234)

    monkeypatch.setattr(liveness, "capture_process_identity", lambda pid, win32_api=None: {"pid": pid, "start_token": "100", "boot_id": "b1"})
    launched = launch_process(
        ["claude", "-p", "/usage"],
        env={"PATH": str(tmp_path), "PATHEXT": ".EXE"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        close_fds=True,
        kill_on_close=True,
        win32_api=fake_api.api(),
        process_api=object(),  # triggers capture_process_identity path on Linux
        is_win32=True,
        popen=fake_popen,
    )

    assert launched.has_job is True
    assert fake_api.set_info_calls == [
        (fake_api.job_handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, ctypes.sizeof(_JobObjectExtendedLimitInformation))
    ]
    assert seen_popen["kwargs"]["creationflags"] == (CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED)
    assert seen_popen["kwargs"]["close_fds"] is False  # redirected pipes on Windows
    assert fake_api.open_proc_calls == [(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, 1234)]
    assert fake_api.assign_calls == [(fake_api.job_handle, fake_api.open_proc_handle)]
    assert fake_api.resumed_threads == [fake_api.thread_handle]
    # Process, snapshot, and thread handles were all closed; only job handle stays open.
    assert fake_api.open_handles == {fake_api.job_handle}

    # Terminate is idempotent and closes the job handle once.
    launched.terminate_tree()
    launched.terminate_tree()
    assert fake_api.terminate_job_calls == [(fake_api.job_handle, 1)]
    assert fake_api.open_handles == set()
    assert fake_api.closed_handles.count(fake_api.job_handle) == 1


def test_launch_process_kill_on_close_false_settle_does_not_terminate_job(tmp_path: Path) -> None:
    exe = tmp_path / "agy.exe"
    exe.write_text("exe", encoding="utf-8")
    fake_api = _FakeJobApi()
    fake_proc = _FakeProc(pid=1234)

    launched = launch_process(
        ["agy", "models"],
        env={"PATH": str(tmp_path), "PATHEXT": ".EXE"},
        kill_on_close=False,
        win32_api=fake_api.api(),
        is_win32=True,
        popen=lambda args, **kw: fake_proc,
    )
    assert fake_api.set_info_calls == []
    assert launched.has_job is True

    launched.settle(wait=1.5)
    assert fake_proc.terminated == 1
    assert fake_api.terminate_job_calls == []
    assert fake_api.open_handles == set()
    assert launched.has_job is False


def test_launch_process_cleans_job_on_popen_error_and_resumes_on_assign_failure(tmp_path: Path) -> None:
    exe = tmp_path / "codex.exe"
    exe.write_text("exe", encoding="utf-8")

    # Popen failure closes job handle.
    api1 = _FakeJobApi()
    with pytest.raises(OSError, match="boom"):
        launch_process(
            ["codex"],
            env={"PATH": str(tmp_path), "PATHEXT": ".EXE"},
            win32_api=api1.api(),
            is_win32=True,
            popen=lambda *a, **kw: (_ for _ in ()).throw(OSError("boom")),
        )
    assert api1.open_handles == set()
    assert api1.closed_handles == [api1.job_handle]

    # Assign failure closes job handle AND still resumes suspended threads.
    api2 = _FakeJobApi(assign_ok=False)
    launched = launch_process(
        ["codex"],
        env={"PATH": str(tmp_path), "PATHEXT": ".EXE"},
        win32_api=api2.api(),
        is_win32=True,
        popen=lambda *a, **kw: _FakeProc(pid=1234),
    )
    assert launched.has_job is False
    assert api2.resumed_threads == [api2.thread_handle]
    assert api2.open_handles == set()

    # SetInformationJobObject failure closes job handle and does not suspend launch.
    api3 = _FakeJobApi(set_info_ok=False)
    seen_flags: list[int] = []
    launched3 = launch_process(
        ["codex"],
        env={"PATH": str(tmp_path), "PATHEXT": ".EXE"},
        kill_on_close=True,
        win32_api=api3.api(),
        is_win32=True,
        popen=lambda *a, **kw: (seen_flags.append(kw["creationflags"]), _FakeProc(pid=1234))[1],
    )
    assert launched3.has_job is False
    assert seen_flags == [CREATE_NEW_PROCESS_GROUP]
    assert api3.open_handles == set()

    # Zero resumed threads on a live CREATE_SUSPENDED child terminates it, closes pipes & job, and raises.
    closed_streams: list[str] = []

    class _Stream:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            closed_streams.append(self.name)

    stuck_proc = _FakeProc(pid=1234)
    stuck_proc.stdin = _Stream("stdin")
    stuck_proc.stdout = _Stream("stdout")
    stuck_proc.stderr = _Stream("stderr")
    api4 = _FakeJobApi(threads=[])
    with pytest.raises(AgRouteError, match="failed to resume suspended"):
        launch_process(
            ["codex"],
            env={"PATH": str(tmp_path), "PATHEXT": ".EXE"},
            kill_on_close=True,
            win32_api=api4.api(),
            is_win32=True,
            popen=lambda *a, **kw: stuck_proc,
        )
    assert api4.terminate_job_calls == [(api4.job_handle, 1)]
    assert api4.open_handles == set()
    assert stuck_proc.killed == 1
    assert closed_streams == ["stdin", "stdout", "stderr"]


def test_usage_process_exit_skips_closing_pipe_with_live_reader_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[str] = []

    class _Stream:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            closed.append(self.name)

    class _AliveThread:
        def is_alive(self) -> bool:
            return True

    class _DeadThread:
        def is_alive(self) -> bool:
            return False

    fake_proc = _FakeProc(pid=5678)
    fake_proc.stdin = _Stream("stdin")
    fake_proc.stdout = _Stream("stdout")
    fake_proc.stderr = _Stream("stderr")
    fake_proc.stdout_thread = _AliveThread()
    fake_proc.stderr_thread = _DeadThread()

    launched = LaunchedProcess(
        fake_proc,
        prepared=prepare_command_argv(["echo", "ok"], is_win32=False),
        kill_on_close=False,
    )
    monkeypatch.setattr(process_launch, "launch_process", lambda *a, **kw: launched)
    monkeypatch.setattr(usage_process, "end_tree", lambda proc: None)

    with usage_process.Command(["echo", "ok"]):
        pass
    assert closed == ["stdin", "stderr"]


def test_fallback_teardown_rechecks_upstream_identity_before_terminating(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_api = _FakeJobApi(open_proc_handle=0x9001)
    root_ident = {"pid": 100, "start_token": "1000", "boot_id": "b1"}
    desc_ok = {"pid": 200, "start_token": "1100", "boot_id": "b1"}
    desc_recycled = {"pid": 300, "start_token": "1200", "boot_id": "b1"}

    alive_tokens = {100: "1000", 200: "1100", 300: "9999"}  # PID 300 was reused!
    monkeypatch.setattr(
        liveness,
        "is_same_process",
        lambda ident, win32_api=None: alive_tokens.get(ident["pid"]) == ident.get("start_token"),
    )
    monkeypatch.setattr(
        process_launch,
        "_win32_descendant_identities",
        lambda ident, win32_api=None: [desc_ok, desc_recycled],
    )
    proc = _FakeProc(pid=100)
    terminate_win32_tree_fallback(proc, root_ident, job_api=fake_api.api())

    # Only PID 200 (verified same process) was opened and terminated; recycled PID 300 was untouched.
    assert fake_api.open_proc_calls == [(PROCESS_TERMINATE, False, 200)]
    assert fake_api.terminate_proc_calls == [(0x9001, 1)]
    assert fake_api.open_handles == set()
    assert proc.killed == 1


# ---------------------------------------------------------------------------
# 5. Adapter, discovery, usage, and signal wiring
# ---------------------------------------------------------------------------


def test_logical_cli_invocations_remain_stable() -> None:
    assert get_adapter("agy").build_cli_invocation("gemini-3-pro", "high", prompt="hi")["argv"] == [
        "agy", "--output-format", "stream-json", "--model", "gemini-3-pro", "--effort", "high", "-p", "hi",
    ]
    assert get_adapter("claude").build_cli_invocation("claude-sonnet-4-6", "medium", prompt="hi")["argv"] == [
        "claude", "-p", "--verbose", "--output-format", "stream-json", "--model", "claude-sonnet-4-6", "--effort", "medium", "--", "hi",
    ]
    assert get_adapter("codex").build_cli_invocation("gpt-5.4", "low", prompt="hi")["argv"] == [
        "codex", "exec", "--json", "--model", "gpt-5.4", "-c", "model_reasoning_effort=low", "--", "hi",
    ]


def test_agy_plan_probe_is_inactive_off_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "name", "nt")
    adapter = AgyAdapter()
    assert adapter._probe_plan_report(tmp_path) is None
    assert adapter.probe_plan_tier(tmp_path) is None


def test_codex_app_server_uses_utf8_and_tolerates_win32_broken_pipe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class _Stdin:
        def write(self, _data: str) -> None:
            err = OSError("pipe closing")
            err.winerror = 232  # ERROR_NO_DATA
            raise err

        def flush(self) -> None:
            pass

    class _FakeCmd:
        def __init__(self, argv, **kwargs) -> None:
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            self.proc = SimpleNamespace(stdin=_Stdin(), stdout=iter([]), returncode=0)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def settle(self) -> None:
            captured["settled"] = True

    monkeypatch.setattr(usage, "resolve_executable", lambda name: r"C:\bin\codex.cmd" if name == "codex" else None)
    monkeypatch.setattr(usage.usage_process, "Command", _FakeCmd)
    monkeypatch.setattr(usage, "_read_codex_limits", lambda proc, req, plan: {"session_5h": {"used_pct": 12}})

    patch = usage._probe_codex_app_server(tmp_path)
    assert patch == {"session_5h": {"used_pct": 12}}
    assert captured["argv"] == ["codex", "app-server"]
    assert captured["kwargs"]["text"] is True
    assert captured["kwargs"]["encoding"] == "utf-8"
    assert captured["kwargs"]["errors"] == "replace"
    assert captured["settled"] is True


def test_discovery_uses_resolve_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(discovery, "resolve_executable", lambda name: (seen.append(name), None)[1])
    assert discovery.discover_agy_cli_candidates(refresh=True) == []
    assert seen == ["agy"]


def test_usage_process_terminate_signals_and_win32_sigint_pass_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate Windows where SIGHUP is absent and SIGBREAK is present.
    assert signal.SIGTERM in usage_process._TERMINATE_SIGNALS
    monkeypatch.setattr(usage_process, "_TERMINATE_SIGNALS", (signal.SIGTERM,))
    with usage_process.terminate_guard():
        pass

    called: list[tuple[int, object]] = []
    monkeypatch.setattr(usage_process.sys, "platform", "win32")
    monkeypatch.setattr(signal, "default_int_handler", lambda sig, frame: called.append((sig, frame)))
    usage_process._pass_on(signal.SIG_DFL, signal.SIGINT, "frame-obj")
    assert called == [(signal.SIGINT, "frame-obj")]


# ---------------------------------------------------------------------------
# 6. Native Windows behavioral tests (executed on windows-latest CI)
# ---------------------------------------------------------------------------


def _win32_wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not liveness.is_process_alive({"pid": pid}):
            return True
        time.sleep(0.05)
    return not liveness.is_process_alive({"pid": pid})


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows")
def test_native_win32_resolve_and_exe_argument_roundtrip(tmp_path: Path) -> None:
    dump_script = tmp_path / "dump.py"
    dump_script.write_text(
        "import json, sys\n"
        "sys.stdout.buffer.write(json.dumps(sys.argv[1:], ensure_ascii=False).encode('utf-8'))\n",
        encoding="utf-8",
    )
    specials = [
        "hello world",
        "café 日本語",
        'say "quoted"',
        "",
        "C:\\dir with spaces\\",
        "%PATH%",
        "!DELAYED!",
        "a&b|c<d>e^f(g)",
        "line1\nline2",
    ]
    res = usage_process.run([sys.executable, str(dump_script), *specials], cwd=tmp_path, timeout=10)
    assert res.returncode == 0
    assert json.loads(res.stdout) == specials


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows")
def test_native_win32_cmd_shim_roundtrip_and_no_injection(tmp_path: Path) -> None:
    marker = tmp_path / "injected.txt"
    dump_script = tmp_path / "dump.py"
    dump_script.write_text(
        "import json, sys\n"
        "sys.stdout.buffer.write(json.dumps(sys.argv[1:], ensure_ascii=False).encode('utf-8'))\n",
        encoding="utf-8",
    )
    shim_dir = tmp_path / "shim dir"
    shim_dir.mkdir()
    shim = shim_dir / "probe.cmd"
    shim.write_text(f'@echo off\r\n"{sys.executable}" "{dump_script}" %*\r\n', encoding="utf-8")

    safe_args = [
        "hello world",
        "café 日本語",
        "",
        "C:\\dir with spaces\\",
        f"a&echo pwned>{marker}&b|c<d>e^f(g)",
    ]
    old_path = os.environ.get("PATH", "")
    old_pathext = os.environ.get("PATHEXT", "")
    try:
        os.environ["PATH"] = f"{shim_dir};{old_path}"
        os.environ["PATHEXT"] = ".CMD;.EXE"
        assert resolve_executable("probe") == str(shim)
        res = usage_process.run(["probe", *safe_args], cwd=tmp_path, timeout=10)
        assert res.returncode == 0
        assert not marker.exists()
        assert json.loads(res.stdout) == safe_args

        for bad in ("a\nb", 'a"b', "%PATH%", "!X!"):
            with pytest.raises(AgRouteError, match="cannot be passed safely"):
                usage_process.run(["probe", bad], cwd=tmp_path, timeout=10)
    finally:
        os.environ["PATH"] = old_path
        os.environ["PATHEXT"] = old_pathext


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows")
def test_native_win32_npm_shim_unwrap_roundtrip(tmp_path: Path) -> None:
    if not resolve_executable("node"):
        pytest.skip("node.exe not installed on runner")
    shim_dir = tmp_path / "npm bin"
    entry = shim_dir / "node_modules" / "demo" / "cli.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("process.stdout.write(JSON.stringify(process.argv.slice(2)));\n", encoding="utf-8")
    _write_npm_shim(shim_dir / "demo.cmd", r"node_modules\demo\cli.js", style="modern")

    args = ["hello world", "café 日本語", 'say "hi"', "", "%PATH%", "!VAR!", "a&b|c<d>e^f(g)", "line1\nline2"]
    old_path = os.environ.get("PATH", "")
    try:
        os.environ["PATH"] = f"{shim_dir};{old_path}"
        prepared = prepare_command_argv(["demo", *args])
        assert prepared.kind == "npm_shim"
        res = usage_process.run(["demo", *args], cwd=tmp_path, timeout=10)
        assert res.returncode == 0
        assert json.loads(res.stdout) == args
    finally:
        os.environ["PATH"] = old_path


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows")
def test_native_win32_timeout_kills_job_descendants_and_bounds_pipes(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
        "stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(gc.pid))\n"
        "sys.stdout.buffer.write('partial-café\\n'.encode('utf-8'))\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        usage_process.run([sys.executable, str(script)], cwd=tmp_path, timeout=1.0, stdin=subprocess.DEVNULL)
    elapsed = time.monotonic() - start
    assert elapsed < 6.0
    gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _win32_wait_dead(gc_pid, timeout=5.0)
    out = exc_info.value.output or ""
    assert "partial-café" in (out.decode("utf-8", "replace") if isinstance(out, bytes) else out)


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows")
def test_native_win32_settled_probe_leaves_descendant_alive(tmp_path: Path) -> None:
    pid_file = tmp_path / "bg.pid"
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "bg = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(bg.pid))\n"
        "print('answered', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    bg_pid: int | None = None
    try:
        with usage_process.Command(
            [sys.executable, str(script)],
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as cmd:
            assert cmd.proc is not None and cmd.proc.stdout is not None
            assert cmd.proc.stdout.readline().strip() == "answered"
            bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
            cmd.settle(wait=2.0)
        assert _win32_wait_dead(cmd.proc.pid, timeout=5.0)
        assert liveness.is_process_alive({"pid": bg_pid}) is True
    finally:
        if bg_pid is not None:
            subprocess.run(["taskkill", "/F", "/PID", str(bg_pid)], capture_output=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows")
def test_native_win32_supervisor_kill_on_close_reaps_on_abnormal_exit(tmp_path: Path) -> None:
    pid_file = tmp_path / "worker_gc.pid"
    supervisor = tmp_path / "supervisor.py"
    child = tmp_path / "child.py"
    child.write_text(
        "import subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(gc.pid))\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    supervisor.write_text(
        "import os, sys, time\n"
        "from agroute.process_launch import launch_process\n"
        f"launched = launch_process([sys.executable, {str(child)!r}], kill_on_close=True)\n"
        f"deadline = time.monotonic() + 10\n"
        f"while not os.path.exists({str(pid_file)!r}) and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "assert launched.has_job\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    gc_pid: int | None = None
    try:
        res = subprocess.run([sys.executable, str(supervisor)], cwd=tmp_path, capture_output=True, text=True, timeout=15)
        assert res.returncode == 0, res.stderr
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _win32_wait_dead(gc_pid, timeout=5.0)
    finally:
        if gc_pid is not None and liveness.is_process_alive({"pid": gc_pid}):
            subprocess.run(["taskkill", "/F", "/PID", str(gc_pid)], capture_output=True)
