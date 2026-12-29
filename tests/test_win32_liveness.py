"""Cross-platform Win32 process identity, liveness, and ancestry tests.

Keep this module free of Unix-only imports so it runs unmodified on native Windows CI.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agroute import liveness
from agroute.validation import AgRouteError


# ---------------------------------------------------------------------------
# In-memory Win32 process simulator for Linux + cross-platform seam tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeProc:
    pid: int
    ppid: int
    exe_name: str
    image_path: str
    cmd_line: str
    creation_time: int
    exit_time: int = 0
    exited: bool = False
    exit_code: int = liveness.STILL_ACTIVE
    cnt_threads: int = 1
    inaccessible: bool = False
    synchronize_denied: bool = False
    fail_get_times: bool = False
    reap_on_exit: bool = False


class _FakeWin32ProcessEnv:
    """Stateful simulator of OpenProcess, GetProcessTimes, WaitForSingleObject,
    GetExitCodeProcess, QueryFullProcessImageNameW, CreateToolhelp32Snapshot,
    NtQueryInformationProcess(ProcessCommandLineInformation), and
    NtQuerySystemInformation(SystemTimeOfDayInformation).
    """

    def __init__(self, *, boot_time: int = 134_000_000_000_000_000, boot_time_bias: int = 0) -> None:
        self.boot_time = boot_time
        self.boot_time_bias = boot_time_bias
        self.procs: dict[int, _FakeProc] = {}
        self.open_handles: dict[int, tuple[str, object]] = {}
        self._next_handle = 0x1000
        self._last_error = 0
        self.open_count = 0
        self.close_count = 0
        self.requested_accesses: list[int] = []
        self.inherit_flags: list[bool] = []
        self.snapshot_count = 0
        self.forced_snapshot_error: int | None = None
        self.forced_nt_cmdline_status: int | None = None
        self.forced_nt_cmdline_size: int | None = None
        self.corrupt_cmdline_offset: bool = False
        self.extra_snapshot_entries: int = 0

    def add_proc(
        self,
        pid: int,
        ppid: int,
        exe_name: str,
        *,
        image_path: str | None = None,
        cmd_line: str | None = None,
        creation_time: int = 134_100_000_000_000_000,
        exited: bool = False,
        exit_code: int = liveness.STILL_ACTIVE,
        cnt_threads: int = 1,
        inaccessible: bool = False,
        synchronize_denied: bool = False,
        fail_get_times: bool = False,
        reap_on_exit: bool = False,
    ) -> _FakeProc:
        proc = _FakeProc(
            pid=pid,
            ppid=ppid,
            exe_name=exe_name,
            image_path=image_path if image_path is not None else f"C:\\Tools\\{exe_name}",
            cmd_line=cmd_line if cmd_line is not None else f"\"C:\\Tools\\{exe_name}\"",
            creation_time=creation_time,
            exited=exited,
            exit_code=exit_code,
            cnt_threads=0 if exited else cnt_threads,
            inaccessible=inaccessible,
            synchronize_denied=synchronize_denied,
            fail_get_times=fail_get_times,
            reap_on_exit=reap_on_exit,
        )
        self.procs[pid] = proc
        return proc

    def get_last_error(self) -> int:
        return self._last_error

    def open_process(self, desired_access: int, inherit_handle: int, pid: int) -> int | None:
        self.requested_accesses.append(int(desired_access))
        self.inherit_flags.append(bool(inherit_handle))
        proc = self.procs.get(pid)
        if proc is None or (proc.exited and proc.reap_on_exit):
            self._last_error = liveness.ERROR_INVALID_PARAMETER
            return None
        if proc.inaccessible:
            self._last_error = liveness.ERROR_ACCESS_DENIED
            return None
        if proc.synchronize_denied and (desired_access & liveness.SYNCHRONIZE):
            self._last_error = liveness.ERROR_ACCESS_DENIED
            return None
        handle = self._next_handle
        self._next_handle += 4
        self.open_count += 1
        self.open_handles[handle] = ("proc", (pid, desired_access))
        self._last_error = 0
        return handle

    def close_handle(self, handle: int) -> int:
        if handle in self.open_handles:
            del self.open_handles[handle]
            self.close_count += 1
            self._last_error = 0
            return 1
        self._last_error = liveness.ERROR_INVALID_HANDLE
        return 0

    def _proc_for(self, handle: int) -> tuple[_FakeProc, int] | None:
        item = self.open_handles.get(handle)
        if item is None or item[0] != "proc":
            self._last_error = liveness.ERROR_INVALID_HANDLE
            return None
        pid, access = item[1]
        proc = self.procs.get(pid)
        if proc is None:
            self._last_error = liveness.ERROR_INVALID_HANDLE
            return None
        return proc, access

    def get_process_times(self, handle: int, creation_ptr, exit_ptr, kernel_ptr, user_ptr) -> int:
        found = self._proc_for(handle)
        if found is None:
            return 0
        proc, _ = found
        if proc.fail_get_times:
            self._last_error = liveness.ERROR_ACCESS_DENIED
            return 0
        ct = proc.creation_time
        creation_ptr._obj.dwLowDateTime = ct & 0xFFFF_FFFF
        creation_ptr._obj.dwHighDateTime = (ct >> 32) & 0xFFFF_FFFF
        et = proc.exit_time if proc.exited else 0
        exit_ptr._obj.dwLowDateTime = et & 0xFFFF_FFFF
        exit_ptr._obj.dwHighDateTime = (et >> 32) & 0xFFFF_FFFF
        kernel_ptr._obj.dwLowDateTime = 0
        kernel_ptr._obj.dwHighDateTime = 0
        user_ptr._obj.dwLowDateTime = 0
        user_ptr._obj.dwHighDateTime = 0
        self._last_error = 0
        return 1

    def wait_for_single_object(self, handle: int, milliseconds: int) -> int:
        found = self._proc_for(handle)
        if found is None:
            return liveness.WAIT_FAILED
        proc, access = found
        if not (access & liveness.SYNCHRONIZE):
            self._last_error = liveness.ERROR_ACCESS_DENIED
            return liveness.WAIT_FAILED
        return liveness.WAIT_OBJECT_0 if proc.exited else liveness.WAIT_TIMEOUT

    def get_exit_code_process(self, handle: int, exit_code_ptr) -> int:
        found = self._proc_for(handle)
        if found is None:
            return 0
        proc, _ = found
        exit_code_ptr._obj.value = proc.exit_code if proc.exited else liveness.STILL_ACTIVE
        self._last_error = 0
        return 1

    def query_full_process_image_name(self, handle: int, flags: int, buf, size_ptr) -> int:
        found = self._proc_for(handle)
        if found is None:
            return 0
        proc, _ = found
        cap = int(size_ptr._obj.value)
        path = proc.image_path
        if len(path) + 1 > cap:
            self._last_error = liveness.ERROR_INSUFFICIENT_BUFFER
            return 0
        buf.value = path
        size_ptr._obj.value = len(path)
        self._last_error = 0
        return 1

    def create_toolhelp32_snapshot(self, flags: int, pid: int) -> int:
        self.snapshot_count += 1
        if self.forced_snapshot_error is not None:
            self._last_error = self.forced_snapshot_error
            return (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
        rows = [
            p for p in self.procs.values()
            if not (p.exited and p.reap_on_exit)
        ]
        if self.extra_snapshot_entries:
            base = 900_000
            for idx in range(self.extra_snapshot_entries):
                rows.append(_FakeProc(base + idx, 1, "spam.exe", "C:\\spam.exe", "spam.exe", 1))
        handle = self._next_handle
        self._next_handle += 4
        self.open_count += 1
        self.open_handles[handle] = ("snap", [rows, 0])
        self._last_error = 0
        return handle

    def _fill_pe(self, entry_ptr, proc: _FakeProc) -> None:
        pe = entry_ptr._obj
        assert pe.dwSize == ctypes.sizeof(liveness._ProcessEntry32W)
        pe.th32ProcessID = proc.pid
        pe.th32ParentProcessID = proc.ppid
        pe.cntThreads = proc.cnt_threads
        pe.szExeFile = proc.exe_name[: liveness.MAX_PATH - 1]

    def process32_first(self, handle: int, entry_ptr) -> int:
        item = self.open_handles.get(handle)
        if item is None or item[0] != "snap":
            self._last_error = liveness.ERROR_INVALID_HANDLE
            return 0
        rows, _ = item[1]
        if not rows:
            self._last_error = liveness.ERROR_NO_MORE_FILES
            return 0
        self._fill_pe(entry_ptr, rows[0])
        item[1][1] = 1
        self._last_error = 0
        return 1

    def process32_next(self, handle: int, entry_ptr) -> int:
        item = self.open_handles.get(handle)
        if item is None or item[0] != "snap":
            self._last_error = liveness.ERROR_INVALID_HANDLE
            return 0
        rows, idx = item[1]
        if idx >= len(rows):
            self._last_error = liveness.ERROR_NO_MORE_FILES
            return 0
        self._fill_pe(entry_ptr, rows[idx])
        item[1][1] = idx + 1
        self._last_error = 0
        return 1

    def nt_query_information_process(self, handle: int, info_class: int, buf, buf_len: int, ret_len_ptr) -> int:
        assert info_class == liveness.PROCESS_COMMAND_LINE_INFORMATION
        found = self._proc_for(handle)
        if found is None:
            return -1073741816  # STATUS_INVALID_HANDLE (0xC0000008)
        if self.forced_nt_cmdline_status is not None:
            if self.forced_nt_cmdline_size is not None:
                ret_len_ptr._obj.value = self.forced_nt_cmdline_size
            return ctypes.c_int32(self.forced_nt_cmdline_status).value
        proc, _ = found
        encoded = proc.cmd_line.encode("utf-16-le")
        header_size = ctypes.sizeof(liveness._UnicodeString)
        needed = header_size + len(encoded) + 2
        ret_len_ptr._obj.value = needed
        if buf is None or buf_len < needed:
            return ctypes.c_int32(liveness.STATUS_INFO_LENGTH_MISMATCH).value
        base_addr = ctypes.addressof(buf)
        ustr = liveness._UnicodeString(
            Length=len(encoded),
            MaximumLength=len(encoded) + 2,
            Buffer=base_addr + (0 if self.corrupt_cmdline_offset else header_size),
        )
        ctypes.memmove(base_addr, ctypes.byref(ustr), header_size)
        if encoded:
            ctypes.memmove(base_addr + header_size, encoded, len(encoded))
        return liveness.STATUS_SUCCESS

    def nt_query_system_information(self, info_class: int, buf, buf_len: int, ret_len_ptr) -> int:
        assert info_class == liveness.SYSTEM_TIME_OF_DAY_INFORMATION
        if self.boot_time <= 0:
            return ctypes.c_int32(0xC0000001).value
        size = ctypes.sizeof(liveness._SystemTimeOfDayInformation)
        assert buf_len == size
        info = liveness._SystemTimeOfDayInformation(
            BootTime=self.boot_time,
            CurrentTime=self.boot_time + 10_000_000,
            TimeZoneBias=0,
            TimeZoneId=0,
            Reserved=0,
            BootTimeBias=self.boot_time_bias,
            SleepTimeBias=0,
        )
        ctypes.memmove(buf, ctypes.byref(info), size)
        ret_len_ptr._obj.value = size
        return liveness.STATUS_SUCCESS

    def api(self) -> liveness.Win32ProcessApi:
        return liveness.Win32ProcessApi(
            open_process=self.open_process,
            close_handle=self.close_handle,
            get_process_times=self.get_process_times,
            wait_for_single_object=self.wait_for_single_object,
            get_exit_code_process=self.get_exit_code_process,
            query_full_process_image_name=self.query_full_process_image_name,
            create_toolhelp32_snapshot=self.create_toolhelp32_snapshot,
            process32_first=self.process32_first,
            process32_next=self.process32_next,
            get_last_error=self.get_last_error,
            nt_query_information_process=self.nt_query_information_process,
            nt_query_system_information=self.nt_query_system_information,
        )


# ---------------------------------------------------------------------------
# 1. Injectable Win32 ctypes seam tests (exercised on Linux and Windows)
# ---------------------------------------------------------------------------


def test_win32_seam_ctypes_struct_abi_and_read_only_handle_bounds() -> None:
    assert ctypes.sizeof(liveness._FileTime) == 8
    assert ctypes.sizeof(liveness._SystemTimeOfDayInformation) == 48
    assert liveness._ProcessEntry32W.th32DefaultHeapID.offset == (
        16 if ctypes.sizeof(ctypes.c_void_p) == 8 else 12
    )
    assert liveness._UnicodeString.Buffer.offset == (
        8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 4
    )

    env = _FakeWin32ProcessEnv()
    long_path = "C:\\" + ("very_long_segment\\" * 40) + "codex.exe"
    env.add_proc(100, 1, "pwsh.exe", image_path="C:\\Program Files\\PowerShell\\7\\pwsh.exe", cmd_line="pwsh.exe -NoLogo")
    env.add_proc(200, 100, "codex.exe", image_path=long_path, cmd_line=f"\"{long_path}\" exec --model gpt-6.2-sol")
    env.add_proc(300, 200, "broken.exe", fail_get_times=True)
    api = env.api()

    ident = liveness.capture_process_identity(200, win32_api=api)
    assert ident is not None and ident["pid"] == 200
    assert liveness.capture_process_identity(300, win32_api=api) is None

    # Every OpenProcess request is strictly read-only and non-inheritable.
    allowed_masks = {
        liveness.PROCESS_QUERY_LIMITED_INFORMATION,
        liveness.PROCESS_QUERY_LIMITED_INFORMATION | liveness.SYNCHRONIZE,
    }
    assert set(env.requested_accesses) <= allowed_masks
    assert not any(env.inherit_flags)
    assert env.open_handles == {}
    assert env.open_count == env.close_count

    # _list_live_entries handles long image paths (>512 chars), corrupt/oversized cmdlines, and failed snapshots cleanly.
    entries = liveness._list_live_entries(win32_api=api)
    assert 200 in entries and 300 not in entries
    assert entries[200]["argv"][0] == long_path
    assert env.open_handles == {} and env.open_count == env.close_count

    env.forced_nt_cmdline_status = liveness.STATUS_INFO_LENGTH_MISMATCH
    env.forced_nt_cmdline_size = liveness._MAX_CMDLINE_BYTES + 4096
    entries_oversize = liveness._list_live_entries(win32_api=api)
    assert entries_oversize[200]["argv"] == []
    assert env.open_handles == {}

    env.forced_nt_cmdline_status = None
    env.forced_nt_cmdline_size = None
    env.corrupt_cmdline_offset = True
    entries_corrupt = liveness._list_live_entries(win32_api=api)
    assert entries_corrupt[200]["argv"] == []
    assert env.open_handles == {}
    env.corrupt_cmdline_offset = False

    env.forced_snapshot_error = liveness.ERROR_ACCESS_DENIED
    assert liveness._list_live_entries(win32_api=api) == {}
    assert env.open_handles == {} and env.open_count == env.close_count


def test_win32_seam_repeatable_boot_id_and_process_start_token() -> None:
    # 2026-12-29T12:00:00Z = 1798545600 Unix s -> (1798545600 + 11644473600) * 10^7 = 134430192000000000
    unix_ts = 1_798_545_600
    creation_ft = (unix_ts + 11_644_473_600) * 10_000_000
    env = _FakeWin32ProcessEnv(boot_time=creation_ft - 600_000_000, boot_time_bias=0)
    env.add_proc(200, 100, "codex.exe", creation_time=creation_ft)
    api = env.api()

    id1 = liveness.capture_process_identity(200, win32_api=api)
    id2 = liveness.capture_process_identity(200, win32_api=api)
    assert id1 == id2
    assert id1 == {
        "pid": 200,
        "start_token": str(creation_ft),
        "boot_id": f"win32-boot-{creation_ft - 600_000_000}",
    }
    assert liveness.is_process_alive(id1, win32_api=api)
    assert liveness.is_same_process(id1, win32_api=api)

    # Equal clock step added to both BootTime and BootTimeBias keeps boot_id invariant.
    env.boot_time += 36_000_000_000
    env.boot_time_bias += 36_000_000_000
    assert liveness.capture_process_identity(200, win32_api=api) == id1
    assert liveness.is_process_alive(id1, win32_api=api)

    # A reboot (different BootTime) invalidates the recorded identity.
    env.boot_time += 50_000_000_000
    assert not liveness.is_process_alive(id1, win32_api=api)

    # process_start_time converts Win32 FILETIME without os.sysconf.
    entries = liveness._list_live_entries(win32_api=api)
    assert liveness.process_start_time(entries[200]) == pytest.approx(float(unix_ts))


def test_win32_seam_child_exit_pid_reuse_and_inaccessible_or_missing() -> None:
    env = _FakeWin32ProcessEnv()
    env.add_proc(100, 1, "pwsh.exe", creation_time=134_100_000_000_000_000)
    child = env.add_proc(200, 100, "python.exe", creation_time=134_100_000_100_000_000)
    # Restricted process where SYNCHRONIZE is denied (WaitForSingleObject cannot be used).
    restricted = env.add_proc(
        300,
        100,
        "worker.exe",
        creation_time=134_100_000_200_000_000,
        synchronize_denied=True,
    )
    env.add_proc(400, 4, "protected.exe", inaccessible=True)
    api = env.api()

    child_id = liveness.capture_process_identity(200, win32_api=api)
    restricted_id = liveness.capture_process_identity(300, win32_api=api)
    assert child_id is not None and restricted_id is not None
    assert liveness.is_process_alive(child_id, win32_api=api)
    assert liveness.is_process_alive(restricted_id, win32_api=api)

    # 1. Child exits with STILL_ACTIVE (259) while handle is still open (reap_on_exit=False).
    child.exited = True
    child.exit_code = liveness.STILL_ACTIVE
    child.cnt_threads = 0
    assert liveness.capture_process_identity(200, win32_api=api) is None
    assert not liveness.is_process_alive(child_id, win32_api=api)
    assert not liveness.is_same_process(child_id, win32_api=api)

    # 2. Restricted child exits with normal exit code, then with 259 + cnt_threads == 0.
    restricted.exited = True
    restricted.exit_code = 0
    assert liveness.capture_process_identity(300, win32_api=api) is None
    assert not liveness.is_process_alive(restricted_id, win32_api=api)

    restricted.exit_code = liveness.STILL_ACTIVE
    restricted.cnt_threads = 0
    assert liveness.capture_process_identity(300, win32_api=api) is None
    assert not liveness.is_process_alive(restricted_id, win32_api=api)

    # 3. PID reuse: PID 200 is reassigned to a newer process with a later CreationTime.
    env.add_proc(200, 100, "unrelated.exe", creation_time=134_100_000_500_000_000)
    assert not liveness.is_process_alive(child_id, win32_api=api)
    assert not liveness.is_same_process(child_id, win32_api=api)

    # 4. Missing and inaccessible processes yield None / False.
    assert liveness.capture_process_identity(400, win32_api=api) is None
    assert liveness.capture_process_identity(999_999, win32_api=api) is None
    assert not liveness.is_process_alive({"pid": 400, "start_token": "123", "boot_id": child_id["boot_id"]}, win32_api=api)
    assert not liveness.is_process_alive({"pid": 999_999, "start_token": "123", "boot_id": child_id["boot_id"]}, win32_api=api)
    assert liveness.is_process_alive(None, win32_api=api) is True
    assert env.open_handles == {} and env.open_count == env.close_count


def test_win32_seam_dead_and_recycled_parent_entries(monkeypatch) -> None:
    env = _FakeWin32ProcessEnv()
    # 1. Dead parent PID (800 is absent): cmd.exe /c -> agr.exe leaves owner unset.
    env.add_proc(100, 800, "cmd.exe", cmd_line='cmd.exe /c "agr plan"', creation_time=134_100_000_100_000_000)
    env.add_proc(101, 100, "agr.exe", cmd_line="agr.exe plan", creation_time=134_100_000_200_000_000)
    api = env.api()
    assert liveness.discover_owner_process(101, win32_api=api) is None

    # 2. Recycled parent PID: PID 800 was reused AFTER child 100 started (creation_time 900 > 100).
    env.add_proc(800, 1, "codex.exe", cmd_line="codex.exe", creation_time=134_100_000_900_000_000)
    assert liveness.discover_owner_process(101, win32_api=api) is None

    # Also verify worker discovery refuses a worker whose parent chain goes through a recycled PID!
    env.add_proc(
        102,
        100,
        "codex.exe",
        cmd_line="codex.exe exec --model gpt-6.2-sol -- fix",
        creation_time=134_100_000_950_000_000,
    )
    # 800 started at 900, 100 started at 100 -> 100 cannot be a child of 800!
    assert liveness.discover_live_cli_worker_process(
        "codex", "gpt-6.2-sol", owner_pid=800, win32_api=api
    ) is None

    # Even direct child 103 whose ppid points to recycled owner 800 (103 started at 500 < 900) is refused!
    env.add_proc(
        103,
        800,
        "codex.exe",
        cmd_line="codex.exe exec --model gpt-6.2-sol -- old-orphan",
        creation_time=134_100_000_500_000_000,
    )
    assert liveness.discover_live_cli_worker_process(
        "codex", "gpt-6.2-sol", owner_pid=800, win32_api=api
    ) is None

    # And capture_cli_attach_process rejects an older orphan whose ppid collides with a recycled owner_pid.
    env.add_proc(
        104,
        800,
        "python.exe",
        cmd_line="python.exe custom_worker.py",
        creation_time=134_100_000_500_000_000,
    )
    recycled_owner_id = liveness.capture_process_identity(800, win32_api=api)
    attach_id, is_worker = liveness.capture_cli_attach_process(
        104, owner_process=recycled_owner_id, win32_api=api
    )
    assert attach_id is not None and attach_id["pid"] == 104
    assert is_worker is False

    # And is_this_process_or_ancestor rejects a recycled ancestor PID.
    monkeypatch.setattr(liveness.os, "getpid", lambda: 101)
    assert not liveness.is_this_process_or_ancestor(recycled_owner_id, win32_api=api)

    # 3. Inaccessible parent above transient wrappers -> returns None; above interactive pwsh -> returns pwsh.
    env.add_proc(700, 4, "elevated.exe", inaccessible=True, creation_time=134_100_000_010_000_000)
    env.add_proc(701, 700, "cmd.exe", cmd_line="cmd.exe /c agr plan", creation_time=134_100_000_020_000_000)
    env.add_proc(702, 701, "agr.exe", cmd_line="agr.exe plan", creation_time=134_100_000_030_000_000)
    assert liveness.discover_owner_process(702, win32_api=api) is None

    env.add_proc(710, 700, "pwsh.exe", cmd_line="pwsh.exe -NoLogo", creation_time=134_100_000_025_000_000)
    env.add_proc(711, 710, "cmd.exe", cmd_line="cmd.exe /c agr plan", creation_time=134_100_000_030_000_000)
    env.add_proc(712, 711, "python.exe", cmd_line="python.exe -m agroute plan", creation_time=134_100_000_040_000_000)
    owner_710 = liveness.discover_owner_process(712, win32_api=api)
    assert owner_710 is not None and owner_710["pid"] == 710
    assert env.open_handles == {}


def test_win32_seam_windows_agent_wrapper_naming_and_command_line_parsing() -> None:
    # Windows CommandLineToArgvW parsing cases (backslashes, quotes, spaces, Unicode).
    assert liveness._split_win32_command_line("") == []
    assert liveness._split_win32_command_line(
        '"C:\\Program Files\\Claude Code\\Claude.exe" -p --model "claude-opus-4-6" -- "fix \\"quote\\" in C:\\Jöhn Dœ\\\\"'
    ) == [
        "C:\\Program Files\\Claude Code\\Claude.exe",
        "-p",
        "--model",
        "claude-opus-4-6",
        "--",
        'fix "quote" in C:\\Jöhn Dœ\\',
    ]
    assert liveness._split_win32_command_line('"C:\\My App\\" -p') == ["C:\\My App\\", "-p"]
    assert liveness._split_win32_command_line('codex.exe exec -- "" "a""b" c\\\\\\"') == [
        "codex.exe",
        "exec",
        "--",
        "",
        'a"b c\\"',
    ]
    # Tested both cmd.exe /d /s /c and nested cmd.exe /s /c ""C:\win bin\codex.cmd" ... "fix bug"" forms.
    assert liveness._split_win32_process_argv(
        'cmd.exe /s /c ""C:\\win bin\\codex.cmd" exec --model gpt-6.2-sol -- "fix bug""',
        "cmd.exe",
    ) == [
        "cmd.exe",
        "/s",
        "/c",
        "C:\\win bin\\codex.cmd",
        "exec",
        "--model",
        "gpt-6.2-sol",
        "--",
        "fix bug",
    ]
    assert liveness._split_win32_process_argv(
        'cmd.exe /c "C:\\win bin\\codex.cmd"',
        "cmd.exe",
    ) == [
        "cmd.exe",
        "/c",
        "C:\\win bin\\codex.cmd",
    ]

    env = _FakeWin32ProcessEnv()
    t = 134_100_000_000_000_000
    # Supervisor boundary WindowsTerminal.exe -> interactive pwsh -> transient wrappers -> agr.exe
    env.add_proc(10, 4, "explorer.exe", image_path="C:\\Windows\\explorer.exe", creation_time=t + 1)
    env.add_proc(20, 10, "WindowsTerminal.exe", image_path="C:\\Program Files\\WindowsApps\\WT\\WindowsTerminal.exe", creation_time=t + 2)
    env.add_proc(30, 20, "pwsh.exe", image_path="C:\\Program Files\\PowerShell\\7\\pwsh.exe", cmd_line='"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -NoLogo -NoProfile', creation_time=t + 3)
    env.add_proc(40, 30, "powershell.exe", image_path="C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe", cmd_line='powershell.exe -NoProfile -Command "agr plan"', creation_time=t + 4)
    env.add_proc(50, 40, "cmd.exe", image_path="C:\\Windows\\System32\\cmd.exe", cmd_line='cmd.exe /d /s /c "agr plan"', creation_time=t + 5)
    env.add_proc(60, 50, "agr.exe", image_path="C:\\Python312\\Scripts\\agr.exe", cmd_line="C:\\Python312\\Scripts\\agr.exe plan", creation_time=t + 6)
    env.add_proc(70, 60, "python.exe", image_path="C:\\Python312\\python.exe", cmd_line="C:\\Python312\\python.exe C:\\Python312\\Scripts\\agr-script.py plan", creation_time=t + 7)
    api = env.api()

    owner = liveness.discover_owner_process(70, win32_api=api)
    assert owner is not None and owner["pid"] == 30  # interactive pwsh.exe, NOT WindowsTerminal, powershell -Command, cmd /c, agr.exe, or python agr-script!

    # Interactive cmd /k and pwsh -NoExit remain eligible owners.
    env.add_proc(80, 20, "cmd.exe", cmd_line="cmd.exe /K echo ready", creation_time=t + 8)
    env.add_proc(81, 80, "cmd.exe", cmd_line="cmd.exe /R agr plan", creation_time=t + 9)
    assert liveness.discover_owner_process(81, win32_api=api)["pid"] == 80

    env.add_proc(90, 20, "pwsh.exe", cmd_line='pwsh.exe -NoExit -Command "Set-Location C:\\repo"', creation_time=t + 10)
    env.add_proc(91, 90, "pwsh.exe", cmd_line='pwsh.exe -File "C:\\repo\\run.ps1"', creation_time=t + 11)
    assert liveness.discover_owner_process(91, win32_api=api)["pid"] == 90

    # Host agent binary (Claude.EXE / Codex.cmd / AGY.exe) beats interactive shell; daemons do not win pass 1.
    env.add_proc(100, 30, "Claude.EXE", image_path="C:\\Users\\Jöhn Dœ\\.local\\bin\\Claude.EXE", cmd_line='"C:\\Users\\Jöhn Dœ\\.local\\bin\\Claude.EXE"', creation_time=t + 12)
    env.add_proc(101, 100, "cmd.exe", cmd_line="cmd.exe /c agr plan", creation_time=t + 13)
    assert liveness.discover_owner_process(101, win32_api=api)["pid"] == 100

    env.add_proc(110, 30, "codex.exe", cmd_line="codex.exe app-server --managed-daemon", creation_time=t + 14)
    env.add_proc(111, 110, "cmd.exe", cmd_line="cmd.exe /c agr plan", creation_time=t + 15)
    assert liveness.discover_owner_process(111, win32_api=api)["pid"] == 110

    # If only supervisor + transient wrappers exist, return None.
    env.add_proc(120, 20, "pwsh.exe", cmd_line="pwsh.exe -EncodedCommand ZQBjAGgAbwA=", creation_time=t + 16)
    env.add_proc(121, 120, "uv.exe", image_path="C:\\Tools\\uv.exe", cmd_line="uv.exe run agr plan", creation_time=t + 17)
    assert liveness.discover_owner_process(121, win32_api=api) is None

    # `-ep Bypass` (interactive) vs `-e ...` (`-EncodedCommand`, transient).
    env.add_proc(122, 20, "pwsh.exe", cmd_line="pwsh.exe -ep Bypass", creation_time=t + 18)
    env.add_proc(123, 122, "pwsh.exe", cmd_line="pwsh.exe -e ZQBjAGgAbwA=", creation_time=t + 19)
    assert liveness.discover_owner_process(123, win32_api=api)["pid"] == 122

    # Worker discovery across Windows .exe, .cmd shim, and node.exe ...\codex.js wrappers.
    env.add_proc(
        200,
        30,
        "cmd.exe",
        image_path="C:\\Windows\\System32\\cmd.exe",
        cmd_line='C:\\Windows\\System32\\cmd.exe /d /s /c "C:\\Users\\Jöhn Dœ\\AppData\\Roaming\\npm\\codex.cmd" exec --model gpt-6.2-sol -- fix',
        creation_time=t + 20,
    )
    env.add_proc(
        201,
        200,
        "node.exe",
        image_path="C:\\Program Files\\nodejs\\node.exe",
        cmd_line='"C:\\Program Files\\nodejs\\node.exe" "C:\\Users\\Jöhn Dœ\\AppData\\Roaming\\npm\\node_modules\\@openai\\codex\\bin\\codex.js" exec --model gpt-6.2-sol -- fix',
        creation_time=t + 21,
    )
    env.add_proc(
        202,
        30,
        "Claude.exe",
        image_path="C:\\Program Files\\Claude\\Claude.exe",
        cmd_line='"C:\\Program Files\\Claude\\Claude.exe" -p --model claude-opus-4-6 -- audit',
        creation_time=t + 22,
    )
    env.add_proc(
        203,
        30,
        "agy.exe",
        image_path="\\\\?\\C:\\Tools\\AGY.EXE",
        cmd_line='"\\\\?\\C:\\Tools\\AGY.EXE" --output-format stream-json --model gemini-4-pro -p inspect',
        creation_time=t + 23,
    )
    # Foreign session's worker under another owner (pid 80) must never bind to owner 30.
    env.add_proc(
        204,
        80,
        "codex.exe",
        cmd_line="codex.exe exec --model gpt-6.2-sol -- foreign",
        creation_time=t + 99,
    )

    found_codex = liveness.discover_live_cli_worker_process("codex", "gpt-6.2-sol", owner_pid=30, win32_api=api)
    assert found_codex is not None and found_codex["pid"] == 201
    found_claude = liveness.discover_live_cli_worker_process("claude", "claude-opus-4-6", owner_pid=30, win32_api=api)
    assert found_claude is not None and found_claude["pid"] == 202
    found_agy = liveness.discover_live_cli_worker_process("agy", "gemini-4-pro", owner_pid=30, win32_api=api)
    assert found_agy is not None and found_agy["pid"] == 203
    assert liveness.discover_live_cli_worker_process("codex", "gpt-6.2-sol", owner_pid=30, exclude_pids={200, 201}, win32_api=api) is None
    assert env.open_handles == {}


@pytest.mark.skipif(
    sys.platform == "win32" or not (hasattr(os, "pread") and hasattr(os, "geteuid")),
    reason="full Router/exec_channel integration exercises POSIX store helpers until #440 lands",
)
def test_win32_seam_unproven_identity_affects_route_ownership(tmp_path: Path, monkeypatch) -> None:
    from agroute import Router, exec_channel

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    state_dir = repo / ".git" / "agroute"
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n'
        '[agents.codex]\nplan = "plus-20"\n'
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n',
        encoding="utf-8",
    )
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)
    router.usage_set(
        "agy",
        session_used_pct=10.0,
        session_reset_at="2026-12-30T05:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-31T00:00:00Z",
        now="2026-12-29T12:00:00Z",
    )
    router.usage_set(
        "codex",
        session_used_pct=10.0,
        session_reset_at="2026-12-30T05:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-31T00:00:00Z",
        now="2026-12-29T12:00:00Z",
    )

    env = _FakeWin32ProcessEnv()
    t = 134_100_000_000_000_000
    env.add_proc(100, 4, "elevated.exe", inaccessible=True, creation_time=t + 1)
    env.add_proc(101, 100, "cmd.exe", cmd_line="cmd.exe /c agr plan", creation_time=t + 2)
    owner = env.add_proc(200, 20, "pwsh.exe", cmd_line="pwsh.exe -NoLogo", creation_time=t + 3)
    env.add_proc(201, 200, "cmd.exe", cmd_line="cmd.exe /c agr plan", creation_time=t + 4)
    monkeypatch.setattr(liveness, "_WIN32_PROCESS_API", env.api())

    # 1. Unproven owner (inaccessible parent above cmd /c) leaves owner_process unset and owner_alive None.
    unproven_plan = router.plan(
        "agy",
        {"decision_id": "1" * 64, "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"}},
        prompt="Unproven owner task",
        caller_pid=101,
        now="2026-12-29T12:01:00Z",
    )
    assert unproven_plan.get("owner_process") is None
    shown_unproven = router.show_route(unproven_plan["route_id"], all_repos=False)
    assert shown_unproven["owner_alive"] is None
    assert shown_unproven["route_status"] == "routed"
    assert liveness.discover_live_cli_worker_process("codex", "gpt-6.2-sol", owner_pid=None) is None

    # 2. Explicit --pid or attach refuses inaccessible or missing PIDs.
    with pytest.raises(AgRouteError, match="not a running process"):
        router.plan(
            "agy",
            {"decision_id": "2" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
            pid=100,
            now="2026-12-29T12:02:00Z",
        )
    with pytest.raises(AgRouteError, match="not a running process"):
        router.attach_route(unproven_plan["route_id"], 999_999)

    # 3. Proven owner transitions to stale when process exits (even before reap) or becomes inaccessible.
    proven_plan = router.plan(
        "agy",
        {"decision_id": "3" * 64, "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"}},
        prompt="Proven owner task",
        caller_pid=201,
        now="2026-12-29T12:03:00Z",
    )
    assert proven_plan["owner_process"]["pid"] == 200
    assert router.show_route(proven_plan["route_id"], all_repos=False)["route_status"] == "routed"

    owner.exited = True
    owner.exit_code = liveness.STILL_ACTIVE
    shown_dead = router.show_route(proven_plan["route_id"], all_repos=False)
    assert shown_dead["owner_alive"] is False
    assert shown_dead["route_status"] == "stale"

    # 4. Unproven identity without start_token fails is_same_process and exec_channel._other_runtime.
    assert not liveness.is_same_process({"pid": 201, "start_token": None, "boot_id": None})
    assert exec_channel._other_runtime(
        state_dir,
        proven_plan["route_id"],
        {"socket": str(tmp_path / "rt" / "agroute" / "x" / "r.sock"), "exec_process": {"pid": 201, "start_token": None, "boot_id": None}},
        None,
    ) is None


def test_win32_technical_report_numbers_match_implementation() -> None:
    """Recompute every numeric example and table figure in docs/process-liveness.md."""
    assert liveness._WIN32_EPOCH_DIFF_100NS == 116_444_736_000_000_000
    assert ctypes.sizeof(liveness._FileTime) == 8
    assert ctypes.sizeof(liveness._SystemTimeOfDayInformation) == 48
    assert liveness._ProcessEntry32W.szExeFile.offset == (44 if ctypes.sizeof(ctypes.c_void_p) == 8 else 40)
    assert liveness.MAX_PATH == 260
    assert liveness._MAX_CMDLINE_BYTES == 1_048_576
    assert liveness._MAX_IMAGE_CHARS == 32_768
    assert liveness._MAX_SNAPSHOT_ENTRIES == 131_072
    assert liveness.PROCESS_QUERY_LIMITED_INFORMATION == 0x1000
    assert liveness.SYNCHRONIZE == 0x0010_0000
    assert liveness.WAIT_TIMEOUT == 0x0000_0102 == 258
    assert liveness.WAIT_OBJECT_0 == 0
    assert liveness.STILL_ACTIVE == 259

    boot_ft = (1_798_545_000 + 11_644_473_600) * 10_000_000
    proc_ft = (1_798_545_600 + 11_644_473_600) * 10_000_000
    assert boot_ft == 134_430_186_000_000_000
    assert proc_ft == 134_430_192_000_000_000
    assert liveness.process_start_time({"platform": "win32", "start_token": str(proc_ft)}) == 1_798_545_600.0

    env = _FakeWin32ProcessEnv(boot_time=boot_ft, boot_time_bias=0)
    env.add_proc(200, 100, "codex.exe", creation_time=proc_ft)
    ident = liveness.capture_process_identity(200, win32_api=env.api())
    assert ident == {
        "pid": 200,
        "start_token": "134430192000000000",
        "boot_id": "win32-boot-134430186000000000",
    }
    env.boot_time += 36_000_000_000
    env.boot_time_bias += 36_000_000_000
    assert liveness.capture_process_identity(200, win32_api=env.api()) == ident


# ---------------------------------------------------------------------------
# 2. Real native Win32 behavioral tests (verified on windows-latest CI)
# ---------------------------------------------------------------------------


def _stop_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=15)
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


@pytest.mark.skipif(sys.platform != "win32", reason="exercises real Win32 process APIs on native Windows")
def test_windows_native_argtypes_restype_and_handle_cleanup() -> None:
    assert liveness._WIN32_PROCESS_API is None
    api = liveness._active_win32_api(None)
    assert api is not None
    assert api.open_process.restype is ctypes.c_void_p
    assert api.create_toolhelp32_snapshot.restype is ctypes.c_void_p
    assert api.close_handle.argtypes == [ctypes.c_void_p]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_handle_count = kernel32.GetProcessHandleCount
    get_handle_count.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    get_handle_count.restype = ctypes.c_int
    get_current_process = kernel32.GetCurrentProcess
    get_current_process.argtypes = []
    get_current_process.restype = ctypes.c_void_p

    # Warm up lazy default API / boot_id cache before counting handles.
    assert liveness.capture_process_identity(os.getpid()) is not None
    assert liveness._list_live_entries()

    before = ctypes.c_uint32(0)
    after = ctypes.c_uint32(0)
    assert get_handle_count(get_current_process(), ctypes.byref(before))
    for _ in range(10):
        assert liveness.capture_process_identity(os.getpid()) is not None
        assert liveness.capture_process_identity(999_999_999) is None
        liveness._list_live_entries()
    assert get_handle_count(get_current_process(), ctypes.byref(after))
    assert after.value <= before.value


@pytest.mark.skipif(sys.platform != "win32", reason="exercises real Win32 process APIs on native Windows")
def test_windows_native_self_child_identity_and_exit_before_wait() -> None:
    self_id1 = liveness.capture_process_identity(os.getpid())
    self_id2 = liveness.capture_process_identity(os.getpid())
    assert self_id1 is not None and self_id1 == self_id2
    assert isinstance(self_id1["boot_id"], str) and self_id1["boot_id"]
    assert isinstance(self_id1["start_token"], str) and self_id1["start_token"].isdigit()
    assert liveness.is_process_alive(self_id1)
    assert liveness.is_same_process(self_id1)
    assert liveness.is_this_process_or_ancestor(self_id1)

    # Child confirms identical repeatable boot_id and sees self_id1 as ancestor.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, os; from agroute.liveness import capture_process_identity, is_this_process_or_ancestor; "
                f"print(json.dumps({{'me': capture_process_identity(os.getpid()), 'anc': is_this_process_or_ancestor({self_id1!r})}}))"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    child_report = json.loads(probe.stdout.strip())
    assert child_report["me"]["boot_id"] == self_id1["boot_id"]
    assert child_report["anc"] is True

    # Live child identity -> exits with STILL_ACTIVE (259) BEFORE wait() -> must immediately report dead!
    exiting = subprocess.Popen(
        [sys.executable, "-c", "import sys; print('go', flush=True); sys.stdin.read(); sys.exit(259)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert exiting.stdout is not None and exiting.stdin is not None
        assert exiting.stdout.readline().strip() == "go"
        cid = liveness.capture_process_identity(exiting.pid)
        assert cid is not None and cid["boot_id"] == self_id1["boot_id"]
        assert liveness.is_process_alive(cid)
        assert liveness.is_same_process(cid)

        entries = liveness._list_live_entries()
        assert exiting.pid in entries
        started = liveness.process_start_time(entries[exiting.pid])
        assert started is not None and abs(time.time() - started) < 60.0

        # Trigger exit WITHOUT calling exiting.wait(): Popen still holds an open HANDLE to exiting!
        exiting.stdin.close()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and exiting.poll() is None:
            time.sleep(0.02)
        assert exiting.poll() == 259
        assert liveness.capture_process_identity(exiting.pid) is None
        assert not liveness.is_process_alive(cid)
        assert not liveness.is_same_process(cid)
    finally:
        _stop_proc(exiting)

    # After wait() closes Popen's handle, still dead.
    assert liveness.capture_process_identity(exiting.pid) is None
    assert not liveness.is_process_alive(cid)


@pytest.mark.skipif(sys.platform != "win32", reason="exercises real Win32 process APIs on native Windows")
def test_windows_native_missing_and_system_processes() -> None:
    for bad_pid in (0, -1, True, 999_999_999):
        assert liveness.capture_process_identity(bad_pid) is None
        assert not liveness.is_process_alive({"pid": bad_pid, "start_token": "1", "boot_id": "x"})

    # PID 4 (System) is normally inaccessible without SeDebugPrivilege; if denied, must yield None / False.
    sys_ident = liveness.capture_process_identity(4)
    if sys_ident is None:
        assert not liveness.is_process_alive({"pid": 4, "start_token": "1", "boot_id": "x"})


@pytest.mark.skipif(sys.platform != "win32", reason="exercises real Win32 process APIs on native Windows")
def test_windows_native_real_wrapper_ancestry_and_cli_worker_binding(tmp_path: Path) -> None:
    # Build a real Windows .cmd shim (`codex.cmd`) that spawns python sleeping.
    bin_dir = tmp_path / "win bin"
    bin_dir.mkdir()
    codex_cmd = bin_dir / "codex.cmd"
    codex_cmd.write_text(
        f'@echo off\r\n"{sys.executable}" -c "import sys, time; print(\'ready\', flush=True); sys.stdin.read()"\r\n',
        encoding="utf-8",
    )

    # Parent owner process spawns `cmd.exe /s /c ""...\win bin\codex.cmd" exec --model gpt-6.2-sol -- "fix bug""`.
    owner_script = (
        "import json, subprocess, sys\n"
        "inner = subprocess.list2cmdline([sys.argv[1], 'exec', '--model', 'gpt-6.2-sol', '--', 'fix bug'])\n"
        "p = subprocess.Popen(f'cmd.exe /s /c \"{inner}\"', stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)\n"
        "line = p.stdout.readline().strip()\n"
        "print(json.dumps({'line': line, 'worker_pid': p.pid}), flush=True)\n"
        "sys.stdin.read()\n"
        "if p.stdin is not None:\n"
        "    p.stdin.close()\n"
        "try:\n"
        "    p.wait(timeout=5)\n"
        "except subprocess.TimeoutExpired:\n"
        "    p.kill()\n"
        "    p.wait(timeout=10)\n"
    )
    owner = subprocess.Popen(
        [sys.executable, "-c", owner_script, str(codex_cmd)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert owner.stdout is not None and owner.stdin is not None
        info = json.loads(owner.stdout.readline())
        assert info["line"] == "ready"

        found = liveness.discover_live_cli_worker_process("codex", "gpt-6.2-sol", owner_pid=owner.pid)
        assert found is not None
        assert found["pid"] == info["worker_pid"]
        assert liveness.is_process_alive(found)

        attached, is_worker = liveness.capture_cli_attach_process(
            found["pid"], owner_process=liveness.capture_process_identity(owner.pid)
        )
        assert attached == found and is_worker is True

        # Unrelated owner must never bind another process tree's worker.
        assert liveness.discover_live_cli_worker_process("codex", "gpt-6.2-sol", owner_pid=unrelated.pid) is None
    finally:
        _stop_proc(owner)
        _stop_proc(unrelated)

    # Child running under `cmd.exe /c` skips the transient cmd wrapper when discovering owner from ppid.
    wrapper_probe = subprocess.run(
        [
            "cmd.exe",
            "/c",
            sys.executable,
            "-c",
            (
                "import json, os; from agroute.liveness import discover_owner_process; "
                "print(json.dumps({'ppid': os.getppid(), 'owner': discover_owner_process(os.getppid())}))"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    probe_out = json.loads(wrapper_probe.stdout.strip())
    discovered = probe_out["owner"]
    assert discovered is not None and discovered["pid"] != probe_out["ppid"]
    outer_entries = liveness._list_live_entries()
    has_outer_agent = any(
        liveness._binary_base(e) in liveness.host_agent_binaries() and not liveness._is_daemon_agent(e)
        for e in outer_entries.values()
        if liveness._is_descendant_of(os.getpid(), e["pid"], outer_entries.get)
    )
    if not has_outer_agent:
        assert discovered["pid"] == os.getpid()


@pytest.mark.skipif(sys.platform != "win32", reason="compares _split_win32_command_line with shell32.CommandLineToArgvW")
def test_windows_native_command_line_split_matches_commandlinetoargvw() -> None:
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    cmd_to_argv = shell32.CommandLineToArgvW
    cmd_to_argv.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    cmd_to_argv.restype = ctypes.POINTER(ctypes.c_wchar_p)
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    samples = [
        '"C:\\Program Files\\Claude\\Claude.exe" -p --model claude-opus-4-6',
        '"C:\\Users\\Jöhn Dœ\\codex.cmd" exec "arg with \\"quotes\\" and C:\\\\dir\\\\"',
        'codex.exe exec -- "" "a""b" c\\\\\\"',
        '"C:\\My App\\" -p --flag',
    ]
    for sample in samples:
        argc = ctypes.c_int(0)
        ptr = cmd_to_argv(sample, ctypes.byref(argc))
        assert ptr
        try:
            win_argv = [ptr[i] for i in range(argc.value)]
        finally:
            local_free(ptr)
        assert liveness._split_win32_command_line(sample) == win_argv
