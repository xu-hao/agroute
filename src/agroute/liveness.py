"""Zero-TTL OS process identity and ancestor-session liveness checks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import ctypes
from datetime import datetime, timedelta
from email.utils import parsedate
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys
from typing import NamedTuple

from .adapters import get_adapter
from .validation import registered_agents


def host_agent_binaries() -> frozenset[str]:
    """Return executable basenames across all registered backend adapters."""
    binaries: set[str] = set()
    for name in registered_agents():
        binary = get_adapter(name).cli_binary
        if binary:
            binaries.add(binary)
    return frozenset(binaries)
_SUPERVISOR_BOUNDARIES = frozenset(
    {
        "systemd",
        "init",
        "launchd",
        "sshd",
        "tmux",
        "tmux: server",
        "screen",
        "gnome-terminal-server",
        "kitty",
        "alacritty",
        "wezterm-gui",
    }
)
_WIN32_SUPERVISOR_BOUNDARIES = _SUPERVISOR_BOUNDARIES | frozenset(
    {
        "wininit",
        "services",
        "smss",
        "csrss",
        "winlogon",
        "svchost",
        "explorer",
        "windowsterminal",
        "openconsole",
        "conhost",
        "mintty",
        "winpty-agent",
        "system",
        "system idle process",
    }
)
_TRANSIENT_WRAPPERS = frozenset(
    {
        "agr",
        "codex-code-mode",
        "env",
        "nice",
        "nohup",
        "npx",
        "pipx",
        "setsid",
        "stdbuf",
        "sudo",
        "timeout",
        "uv",
    }
)
_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish"})
_WIN32_SHELL_NAMES = frozenset({"cmd", "powershell", "pwsh"})
_HOST_INIT_NAMES = frozenset({
    "systemd", "init", "launchd", "openrc-init", "runit", "s6-svscan", "dinit", "shepherd",
})
_WIN32_EXEC_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")
_WIN32_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")
_JS_RUNTIMES = frozenset({"node", "nodejs", "bun", "deno"})
_PYTHON_RUNTIMES = frozenset({"python", "python3", "py", "pythonw"})

# ---------------------------------------------------------------------------
# Win32 process boundary (OpenProcess, GetProcessTimes, CreateToolhelp32Snapshot)
# ---------------------------------------------------------------------------

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x0010_0000
TH32CS_SNAPPROCESS = 0x0000_0002
WAIT_OBJECT_0 = 0x0000_0000
WAIT_TIMEOUT = 0x0000_0102
WAIT_FAILED = 0xFFFF_FFFF
STILL_ACTIVE = 259

ERROR_ACCESS_DENIED = 5
ERROR_INVALID_HANDLE = 6
ERROR_NO_MORE_FILES = 18
ERROR_INVALID_PARAMETER = 87
ERROR_INSUFFICIENT_BUFFER = 122

STATUS_SUCCESS = 0x0000_0000
STATUS_INFO_LENGTH_MISMATCH = 0xC000_0004
STATUS_BUFFER_TOO_SMALL = 0xC000_0023
STATUS_BUFFER_OVERFLOW = 0x8000_0005
PROCESS_COMMAND_LINE_INFORMATION = 60
SYSTEM_TIME_OF_DAY_INFORMATION = 3
MAX_PATH = 260

_WIN32_EPOCH_DIFF_100NS = 116_444_736_000_000_000
_MAX_CMDLINE_BYTES = 1 << 20
_MAX_IMAGE_CHARS = 32768
_MAX_SNAPSHOT_ENTRIES = 131_072
_UINT32_MASK = 0xFFFF_FFFF
_UINT64_MASK = 0xFFFF_FFFF_FFFF_FFFF


class _FileTime(ctypes.Structure):
    """Win32 FILETIME layout (100-nanosecond intervals since 1601-01-01T00:00:00Z)."""

    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class _ProcessEntry32W(ctypes.Structure):
    """Win32 PROCESSENTRY32W layout matching both x86 and x64 ABI alignment."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * MAX_PATH),
    ]


class _UnicodeString(ctypes.Structure):
    """Win32 UNICODE_STRING header returned by ProcessCommandLineInformation."""

    _fields_ = [
        ("Length", ctypes.c_uint16),
        ("MaximumLength", ctypes.c_uint16),
        ("Buffer", ctypes.c_void_p),
    ]


class _SystemTimeOfDayInformation(ctypes.Structure):
    """NT SYSTEM_TIMEOFDAY_INFORMATION layout (48 bytes)."""

    _fields_ = [
        ("BootTime", ctypes.c_int64),
        ("CurrentTime", ctypes.c_int64),
        ("TimeZoneBias", ctypes.c_int64),
        ("TimeZoneId", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
        ("BootTimeBias", ctypes.c_uint64),
        ("SleepTimeBias", ctypes.c_uint64),
    ]


class Win32ProcessApi(NamedTuple):
    """Injectable Win32 process inspection entry points."""

    open_process: Callable[[int, int, int], int | None]
    close_handle: Callable[[int], int]
    get_process_times: Callable[..., int]
    wait_for_single_object: Callable[[int, int], int]
    get_exit_code_process: Callable[..., int]
    query_full_process_image_name: Callable[..., int]
    create_toolhelp32_snapshot: Callable[[int, int], int | None]
    process32_first: Callable[..., int]
    process32_next: Callable[..., int]
    get_last_error: Callable[[], int]
    nt_query_information_process: Callable[..., int] | None = None
    nt_query_system_information: Callable[..., int] | None = None


_WIN32_PROCESS_API: Win32ProcessApi | None = None
_DEFAULT_WIN32_PROCESS_API: Win32ProcessApi | None = None
_REAL_WIN32_BOOT_ID: list[str] = []


def _default_win32_process_api() -> Win32ProcessApi:
    global _DEFAULT_WIN32_PROCESS_API
    if _DEFAULT_WIN32_PROCESS_API is not None:
        return _DEFAULT_WIN32_PROCESS_API
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    open_process = kernel32.OpenProcess
    open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    open_process.restype = ctypes.c_void_p

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int

    get_process_times = kernel32.GetProcessTimes
    get_process_times.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    ]
    get_process_times.restype = ctypes.c_int

    wait_for_single_object = kernel32.WaitForSingleObject
    wait_for_single_object.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    wait_for_single_object.restype = ctypes.c_uint32

    get_exit_code_process = kernel32.GetExitCodeProcess
    get_exit_code_process.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    get_exit_code_process.restype = ctypes.c_int

    query_full_process_image_name = kernel32.QueryFullProcessImageNameW
    query_full_process_image_name.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    query_full_process_image_name.restype = ctypes.c_int

    create_toolhelp32_snapshot = kernel32.CreateToolhelp32Snapshot
    create_toolhelp32_snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    create_toolhelp32_snapshot.restype = ctypes.c_void_p

    process32_first = kernel32.Process32FirstW
    process32_first.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
    process32_first.restype = ctypes.c_int

    process32_next = kernel32.Process32NextW
    process32_next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
    process32_next.restype = ctypes.c_int

    nt_query_information_process = None
    nt_query_system_information = None
    try:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    except OSError:
        ntdll = None
    if ntdll is not None:
        nt_info = getattr(ntdll, "NtQueryInformationProcess", None)
        if nt_info is not None:
            nt_info.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            nt_info.restype = ctypes.c_int32
            nt_query_information_process = nt_info
        nt_sys = getattr(ntdll, "NtQuerySystemInformation", None)
        if nt_sys is not None:
            nt_sys.argtypes = [
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            nt_sys.restype = ctypes.c_int32
            nt_query_system_information = nt_sys

    _DEFAULT_WIN32_PROCESS_API = Win32ProcessApi(
        open_process=open_process,
        close_handle=close_handle,
        get_process_times=get_process_times,
        wait_for_single_object=wait_for_single_object,
        get_exit_code_process=get_exit_code_process,
        query_full_process_image_name=query_full_process_image_name,
        create_toolhelp32_snapshot=create_toolhelp32_snapshot,
        process32_first=process32_first,
        process32_next=process32_next,
        get_last_error=ctypes.get_last_error,
        nt_query_information_process=nt_query_information_process,
        nt_query_system_information=nt_query_system_information,
    )
    return _DEFAULT_WIN32_PROCESS_API


def _active_win32_api(win32_api: Win32ProcessApi | None = None) -> Win32ProcessApi | None:
    if win32_api is not None:
        return win32_api
    if _WIN32_PROCESS_API is not None:
        return _WIN32_PROCESS_API
    if sys.platform == "win32":
        return _default_win32_process_api()
    return None


def _use_win32(*, proc_root: Path | None = None, win32_api: Win32ProcessApi | None = None) -> Win32ProcessApi | None:
    if proc_root is not None and win32_api is None and _WIN32_PROCESS_API is None:
        return None
    return _active_win32_api(win32_api)


def _win32_is_valid_handle(handle: object) -> bool:
    invalid = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
    return isinstance(handle, int) and not isinstance(handle, bool) and handle not in (0, -1, invalid)


def _filetime_to_int(ft: _FileTime) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _read_win32_registry_boot_id() -> str | None:
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters",
        ) as prefetch_key:
            boot_num, _ = winreg.QueryValueEx(prefetch_key, "BootId")
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as crypto_key:
            machine_guid, _ = winreg.QueryValueEx(crypto_key, "MachineGuid")
    except OSError:
        return None
    if isinstance(boot_num, int) and not isinstance(boot_num, bool) and isinstance(machine_guid, str) and machine_guid.strip():
        return f"win32-reg-{machine_guid.strip().lower()}-{boot_num}"
    return None


def _read_win32_boot_id(api: Win32ProcessApi, *, allow_cache: bool = False) -> str | None:
    if allow_cache and _REAL_WIN32_BOOT_ID:
        return _REAL_WIN32_BOOT_ID[0]
    boot_id: str | None = None
    nt_sys = api.nt_query_system_information
    if nt_sys is not None:
        info = _SystemTimeOfDayInformation()
        ret_len = ctypes.c_uint32(0)
        status = int(
            nt_sys(
                SYSTEM_TIME_OF_DAY_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
                ctypes.byref(ret_len),
            )
        )
        if (status & _UINT32_MASK) == STATUS_SUCCESS and info.BootTime > 0:
            raw_boot = (int(info.BootTime) - int(info.BootTimeBias)) & _UINT64_MASK
            if raw_boot > 0:
                boot_id = f"win32-boot-{raw_boot}"
    if boot_id is None and sys.platform == "win32" and allow_cache:
        boot_id = _read_win32_registry_boot_id()
    if allow_cache and boot_id:
        _REAL_WIN32_BOOT_ID.append(boot_id)
    return boot_id


def _win32_open_process_readonly(api: Win32ProcessApi, pid: int) -> tuple[int | None, bool]:
    """Open `pid` with minimal read-only query rights; return `(handle, has_synchronize)`."""
    handle = api.open_process(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, 0, pid)
    if _win32_is_valid_handle(handle):
        return int(handle), True
    if int(api.get_last_error()) == ERROR_ACCESS_DENIED:
        handle = api.open_process(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if _win32_is_valid_handle(handle):
            return int(handle), False
    return None, False


def _win32_snapshot_entries(api: Win32ProcessApi) -> dict[int, tuple[int, str, int]] | None:
    """Return `{pid: (ppid, exe_name, cnt_threads)}` from one bounded Toolhelp32 snapshot."""
    snap = api.create_toolhelp32_snapshot(TH32CS_SNAPPROCESS, 0)
    if not _win32_is_valid_handle(snap):
        return None
    entries: dict[int, tuple[int, str, int]] = {}
    try:
        pe = _ProcessEntry32W()
        pe.dwSize = ctypes.sizeof(_ProcessEntry32W)
        if not api.process32_first(int(snap), ctypes.byref(pe)):
            return {} if int(api.get_last_error()) == ERROR_NO_MORE_FILES else None
        count = 0
        while count < _MAX_SNAPSHOT_ENTRIES:
            count += 1
            pid = int(pe.th32ProcessID)
            if pid > 0:
                entries[pid] = (
                    int(pe.th32ParentProcessID),
                    str(pe.szExeFile or "").strip(),
                    int(pe.cntThreads),
                )
            pe.dwSize = ctypes.sizeof(_ProcessEntry32W)
            if not api.process32_next(int(snap), ctypes.byref(pe)):
                break
        return entries
    finally:
        api.close_handle(int(snap))


def _win32_query_image_name(api: Win32ProcessApi, handle: int) -> str:
    size_chars = 512
    while size_chars <= _MAX_IMAGE_CHARS:
        buf = ctypes.create_unicode_buffer(size_chars)
        out_len = ctypes.c_uint32(size_chars)
        if api.query_full_process_image_name(handle, 0, buf, ctypes.byref(out_len)):
            n = int(out_len.value)
            return buf.value[:n] if n > 0 else buf.value
        if int(api.get_last_error()) == ERROR_INSUFFICIENT_BUFFER and size_chars < _MAX_IMAGE_CHARS:
            size_chars = min(size_chars * 2, _MAX_IMAGE_CHARS)
            continue
        return ""
    return ""


def _win32_query_command_line(api: Win32ProcessApi, handle: int) -> str | None:
    nt_proc = api.nt_query_information_process
    if nt_proc is None:
        return None
    needed = ctypes.c_uint32(0)
    status = int(nt_proc(handle, PROCESS_COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(needed))) & _UINT32_MASK
    if status not in (STATUS_SUCCESS, STATUS_INFO_LENGTH_MISMATCH, STATUS_BUFFER_TOO_SMALL, STATUS_BUFFER_OVERFLOW):
        return None
    header_size = ctypes.sizeof(_UnicodeString)
    for _ in range(3):
        buf_size = int(needed.value)
        if buf_size < header_size or buf_size > _MAX_CMDLINE_BYTES:
            return None
        buf = ctypes.create_string_buffer(buf_size)
        needed = ctypes.c_uint32(0)
        status = int(nt_proc(handle, PROCESS_COMMAND_LINE_INFORMATION, buf, buf_size, ctypes.byref(needed))) & _UINT32_MASK
        if status == STATUS_SUCCESS:
            ustr = _UnicodeString.from_buffer_copy(buf.raw[:header_size])
            if ustr.Length == 0 or not ustr.Buffer:
                return ""
            offset = int(ustr.Buffer) - ctypes.addressof(buf)
            if offset < header_size or offset + int(ustr.Length) > len(buf):
                return None
            return buf.raw[offset : offset + int(ustr.Length)].decode("utf-16-le", errors="replace")
        if status not in (STATUS_INFO_LENGTH_MISMATCH, STATUS_BUFFER_TOO_SMALL, STATUS_BUFFER_OVERFLOW):
            return None
    return None


def _split_win32_command_line(cmd_line: str) -> list[str]:
    """Parse a Windows process command line following `CommandLineToArgvW` rules."""
    if not isinstance(cmd_line, str) or not cmd_line:
        return []
    n = len(cmd_line)
    i = 0
    while i < n and cmd_line[i] in (" ", "\t"):
        i += 1
    if i >= n:
        return []

    args: list[str] = []
    # argv[0] uses simpler quoting in CommandLineToArgvW: quotes toggle without backslash escaping.
    arg0: list[str] = []
    in_quotes = False
    while i < n:
        ch = cmd_line[i]
        if ch == '"':
            in_quotes = not in_quotes
            i += 1
            continue
        if ch in (" ", "\t") and not in_quotes:
            break
        arg0.append(ch)
        i += 1
    args.append("".join(arg0))

    while i < n:
        while i < n and cmd_line[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        cur: list[str] = []
        in_quotes = False
        while i < n:
            ch = cmd_line[i]
            if ch in (" ", "\t") and not in_quotes:
                break
            if ch == "\\":
                bs = 0
                while i < n and cmd_line[i] == "\\":
                    bs += 1
                    i += 1
                if i < n and cmd_line[i] == '"':
                    cur.append("\\" * (bs // 2))
                    if bs % 2 == 0:
                        if in_quotes and i + 1 < n and cmd_line[i + 1] == '"':
                            cur.append('"')
                            in_quotes = False
                            i += 2
                        else:
                            in_quotes = not in_quotes
                            i += 1
                    else:
                        cur.append('"')
                        i += 1
                else:
                    cur.append("\\" * bs)
            elif ch == '"':
                if in_quotes and i + 1 < n and cmd_line[i + 1] == '"':
                    cur.append('"')
                    in_quotes = False
                    i += 2
                else:
                    in_quotes = not in_quotes
                    i += 1
            else:
                cur.append(ch)
                i += 1
        args.append("".join(cur))
    return args


def _split_win32_process_argv(cmd_line: str, comm: str = "") -> list[str]:
    """Split a Windows process command line, preserving `cmd.exe /c|/r` inner command quoting."""
    args = _split_win32_command_line(cmd_line)
    if not args:
        return args
    prog = _normalize_binary(comm or args[0], is_win32=True)
    if prog != "cmd":
        return args
    # Locate the first /c or /r switch in the raw command line after argv[0] so inner quotes survive.
    n = len(cmd_line)
    i = 0
    while i < n and cmd_line[i] in (" ", "\t"):
        i += 1
    in_q = False
    while i < n:
        ch = cmd_line[i]
        if ch == '"':
            in_q = not in_q
            i += 1
            continue
        if ch in (" ", "\t") and not in_q:
            break
        i += 1
    prefix: list[str] = [args[0]]
    saw_s = False
    while i < n:
        while i < n and cmd_line[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        if cmd_line[i : i + 2].lower() in ("/c", "/r") and (
            i + 2 == n or cmd_line[i + 2] in (" ", "\t", '"')
        ):
            prefix.append(cmd_line[i : i + 2])
            rest = cmd_line[i + 2 :].lstrip(" \t")
            if saw_s and rest.startswith('"') and rest.endswith('"') and len(rest) >= 2:
                rest = rest[1:-1]
            elif rest.count('"') > 2 and rest.startswith('"') and rest.endswith('"'):
                rest = rest[1:-1]
            return prefix + _split_win32_command_line(rest)
        if cmd_line[i] in ("/", "-"):
            start = i
            while i < n and cmd_line[i] not in (" ", "\t"):
                i += 1
            sw = cmd_line[start:i]
            if sw.lower() == "/s":
                saw_s = True
            prefix.append(sw)
            continue
        break
    return args


def _path_basename(token: str) -> str:
    cleaned = str(token or "").strip()
    if not cleaned:
        return ""
    return PureWindowsPath(cleaned).name


def _win32_inspect_pid(
    api: Win32ProcessApi,
    pid: int,
    *,
    identity_only: bool = False,
    snapshot: dict[int, tuple[int, str, int]] | None = None,
    boot_id: str | None = None,
    allow_boot_cache: bool = False,
) -> dict | None:
    """Inspect one live Windows process read-only via bounded `OpenProcess` + `GetProcessTimes`."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    ppid = 0
    exe_name = ""
    if snapshot is not None:
        snap_row = snapshot.get(pid)
        if snap_row is None or snap_row[2] <= 0:
            return None
        ppid, exe_name, _ = snap_row

    handle, has_sync = _win32_open_process_readonly(api, pid)
    if handle is None:
        return None
    try:
        if has_sync:
            if int(api.wait_for_single_object(handle, 0)) != WAIT_TIMEOUT:
                return None
        else:
            exit_code = ctypes.c_uint32(0)
            if not api.get_exit_code_process(handle, ctypes.byref(exit_code)) or exit_code.value != STILL_ACTIVE:
                return None
            if snapshot is None:
                snapshot = _win32_snapshot_entries(api)
                snap_row = snapshot.get(pid) if snapshot is not None else None
                if snap_row is None or snap_row[2] <= 0:
                    return None
                ppid, exe_name, _ = snap_row

        ct = _FileTime()
        et = _FileTime()
        kt = _FileTime()
        ut = _FileTime()
        if not api.get_process_times(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            return None
        creation_time = _filetime_to_int(ct)
        if creation_time <= 0:
            return None

        resolved_boot = boot_id if boot_id is not None else _read_win32_boot_id(api, allow_cache=allow_boot_cache)
        if identity_only:
            return {
                "pid": pid,
                "ppid": 0,
                "state": "R",
                "start_token": str(creation_time),
                "boot_id": resolved_boot,
                "comm": "",
                "argv": [],
                "platform": "win32",
            }

        if snapshot is None:
            snapshot = _win32_snapshot_entries(api)
            if snapshot is not None:
                snap_row = snapshot.get(pid)
                if snap_row is not None:
                    if snap_row[2] <= 0:
                        return None
                    ppid, exe_name, _ = snap_row

        image_path = _win32_query_image_name(api, handle)
        cmd_line = _win32_query_command_line(api, handle)
        comm = _path_basename(image_path) or exe_name
        argv = _split_win32_process_argv(cmd_line, comm) if cmd_line else []
        return {
            "pid": pid,
            "ppid": ppid,
            "state": "R",
            "start_token": str(creation_time),
            "boot_id": resolved_boot,
            "comm": comm,
            "argv": argv,
            "platform": "win32",
        }
    finally:
        api.close_handle(handle)


def _win32_list_live_entries(api: Win32ProcessApi, *, allow_boot_cache: bool = False) -> dict[int, dict]:
    snapshot = _win32_snapshot_entries(api)
    if snapshot is None:
        return {}
    boot_id = _read_win32_boot_id(api, allow_cache=allow_boot_cache)
    entries: dict[int, dict] = {}
    for pid, (_ppid, _exe, cnt_threads) in snapshot.items():
        if cnt_threads <= 0:
            continue
        entry = _win32_inspect_pid(
            api,
            pid,
            identity_only=False,
            snapshot=snapshot,
            boot_id=boot_id,
            allow_boot_cache=allow_boot_cache,
        )
        if entry is not None:
            entries[pid] = entry
    return entries


_REAL_BOOT_ID: list[str] = []


def _read_boot_id(proc: Path) -> str | None:
    # The machine's own boot id cannot change until it reboots, which ends this process: it is read once.
    real = proc == Path("/proc")
    if real and _REAL_BOOT_ID:
        return _REAL_BOOT_ID[0]
    try:
        val = (proc / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if real and val:
        _REAL_BOOT_ID.append(val)
    return val or None


def _read_boot_time(proc: Path) -> int | None:
    """Return the epoch second the machine booted, from the `btime` line of `<proc>/stat`."""
    try:
        lines = (proc / "stat").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        key, _, value = line.partition(" ")
        if key == "btime":
            try:
                return int(value)
            except ValueError:
                return None
    return None


def process_start_time(entry: dict, *, proc_root: Path | None = None) -> float | None:
    """Return the epoch second a live process started, or `None` when it cannot be read.

    `entry` comes from `_list_live_entries`. On POSIX `/proc`, `start_token` counts clock ticks
    since the machine booted, so the wall-clock time needs the boot time and the tick rate. On
    Windows, `start_token` is a 64-bit `FILETIME` (100-ns intervals since 1601-01-01 UTC).
    """
    token = entry.get("start_token")
    if not isinstance(token, str) or not token.isdigit():
        return None  # the `ps` fallback gives a date, not ticks
    if entry.get("platform") == "win32":
        ft = int(token)
        if ft < _WIN32_EPOCH_DIFF_100NS:
            return None
        return (ft - _WIN32_EPOCH_DIFF_100NS) / 10_000_000
    boot = _read_boot_time(proc_root if proc_root is not None else Path("/proc"))
    try:
        ticks_per_second = os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        return None
    if boot is None or ticks_per_second <= 0:
        return None
    return boot + int(token) / ticks_per_second


def _slurp(path: str) -> bytes:
    """A whole small file, read without the layers of `Path.read_bytes`; `OSError` as it would."""
    fd = os.open(path, os.O_RDONLY)
    try:
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _parse_proc_entry(proc: Path, pid: int, boot_id: str | None, *, identity_only: bool = False) -> dict | None:
    """The `/proc` entry of a live process; `identity_only` leaves out `comm` and `argv` (two files fewer)."""
    pdir = f"{proc}/{pid}"
    try:
        raw_stat = _slurp(f"{pdir}/stat").decode("utf-8", "replace")
    except OSError:
        return None
    close_paren = raw_stat.rfind(")")
    open_paren = raw_stat.find("(")
    if open_paren < 0 or close_paren <= open_paren:
        return None
    comm = raw_stat[open_paren + 1 : close_paren]
    if not identity_only:
        try:
            comm_file = _slurp(f"{pdir}/comm").decode("utf-8", "replace").strip()
            if comm_file:
                comm = comm_file
        except OSError:
            pass
    fields = raw_stat[close_paren + 1 :].split()
    if len(fields) < 20:
        return None
    state = fields[0]
    if state in ("Z", "X"):
        return None
    try:
        ppid = int(fields[1])
        int(fields[19])
    except ValueError:
        return None
    start_token = fields[19]
    argv: list[str] = []
    if not identity_only:
        try:
            raw_cmd = _slurp(f"{pdir}/cmdline")
            if raw_cmd:
                argv = [part.decode("utf-8", "replace") for part in raw_cmd.rstrip(b"\x00").split(b"\x00") if part]
        except OSError:
            argv = []
    return {
        "pid": pid,
        "ppid": ppid,
        "state": state,
        "start_token": start_token,
        "boot_id": boot_id,
        "comm": comm,
        "argv": argv,
    }


_ENGLISH_DATE = re.compile(
    r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2} \d\d:\d\d:\d\d \d{4}", re.ASCII)
_PS_ZONE = " UTC"  # ends every start token from `ps`; earlier versions stored local time without a zone


def _parse_ps_entry(pid: int) -> dict | None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    except (OSError, OverflowError):  # a stored number can be too large for any process
        return None
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ppid=,stat=,lstart=,comm="],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=2,
            check=False,
            env={**os.environ, "TZ": "UTC0", "LC_ALL": "C"},  # the same text wherever it is read
        )
    except (OSError, subprocess.SubprocessError):
        return {"pid": pid, "ppid": 0, "state": "S", "start_token": None, "boot_id": None, "comm": "", "argv": []}
    line = res.stdout.strip()
    if res.returncode != 0 or not line:
        return None
    parts = line.split()
    # `lstart` is 5 tokens (e.g. `Mon Nov 30 22:00:00 2026`), preceded by `ppid` and `stat`.
    if len(parts) < 7:
        return None
    try:
        ppid = int(parts[0])
    except ValueError:
        ppid = 0
    state = parts[1]
    if state.startswith(("Z", "X")):
        return None
    start_token = " ".join(parts[2:7]) + _PS_ZONE
    comm = " ".join(parts[7:]) if len(parts) > 7 else ""
    argv: list[str] = []
    try:
        args_res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=2,
            check=False,
        )
        if args_res.returncode == 0 and args_res.stdout.strip():
            argv = args_res.stdout.strip().split()
    except (OSError, subprocess.SubprocessError):
        argv = []
    return {
        "pid": pid,
        "ppid": ppid,
        "state": state,
        "start_token": start_token,
        "boot_id": None,
        "comm": comm,
        "argv": argv,
    }


def _inspect_pid(
    pid: int,
    *,
    proc_root: Path | None = None,
    identity_only: bool = False,
    win32_api: Win32ProcessApi | None = None,
) -> dict | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    api = _use_win32(proc_root=proc_root, win32_api=win32_api)
    if api is not None:
        return _win32_inspect_pid(
            api,
            pid,
            identity_only=identity_only,
            allow_boot_cache=(win32_api is None and _WIN32_PROCESS_API is None),
        )
    proc = proc_root if proc_root is not None else Path("/proc")
    if proc_root is not None or proc.is_dir():
        boot_id = _read_boot_id(proc)
        return _parse_proc_entry(proc, pid, boot_id, identity_only=identity_only)
    return _parse_ps_entry(pid)


def _to_identity(entry: dict) -> dict:
    return {
        "pid": int(entry["pid"]),
        "start_token": entry.get("start_token"),
        "boot_id": entry.get("boot_id"),
    }


def capture_process_identity(
    pid: int,
    *,
    proc_root: Path | None = None,
    win32_api: Win32ProcessApi | None = None,
) -> dict | None:
    """Capture `{pid, start_token, boot_id}` for a live non-zombie process, or return `None`."""
    entry = _inspect_pid(pid, proc_root=proc_root, identity_only=True, win32_api=win32_api)
    return _to_identity(entry) if entry is not None else None


def _may_be_local_time_of(stored: str, live: str) -> bool:
    """Whether a start token without a zone, of an earlier version, can be the time `live` in some time zone."""
    if stored.endswith(_PS_ZONE) or stored.isdigit():
        return False
    live = live.removesuffix(_PS_ZONE)
    if not (_ENGLISH_DATE.fullmatch(stored) and _ENGLISH_DATE.fullmatch(live)):
        return True  # written in another language, which does not show that the process ended
    try:
        distance = datetime(*parsedate(stored)[:6]) - datetime(*parsedate(live)[:6])
    except ValueError:  # no such day or time
        return True
    return abs(distance) <= timedelta(hours=14)  # no zone is further from UTC


def process_identity_matches(recorded: dict, live: dict) -> bool:
    """Check for conflicting boot or start tokens after capturing the recorded PID."""
    rec_boot = recorded.get("boot_id")
    if isinstance(rec_boot, str) and rec_boot and live.get("boot_id") and rec_boot != live["boot_id"]:
        return False
    rec_start, live_start = recorded.get("start_token"), live.get("start_token")
    if isinstance(rec_start, str) and rec_start and live_start and rec_start != live_start:
        return live_start.endswith(_PS_ZONE) and _may_be_local_time_of(rec_start, live_start)
    return True


def is_process_alive(
    owner_process: dict | None,
    *,
    proc_root: Path | None = None,
    win32_api: Win32ProcessApi | None = None,
) -> bool:
    """Return `True` when `owner_process` is absent (legacy record) or still matches a live process."""
    if owner_process is None or not isinstance(owner_process, dict):
        return True
    pid = owner_process.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    live = capture_process_identity(pid, proc_root=proc_root, win32_api=win32_api)
    return live is not None and process_identity_matches(owner_process, live)


def _normalize_binary(token: str, *, is_win32: bool = False, include_script_suffixes: bool = False) -> str:
    if not is_win32:
        return PurePosixPath(token).name.lstrip("-")
    base = _path_basename(token).lstrip("-")
    if not base:
        return ""
    lower = base.lower()
    for ext in _WIN32_EXEC_SUFFIXES:
        if lower.endswith(ext):
            base = base[: -len(ext)]
            lower = base.lower()
            break
    if include_script_suffixes:
        for ext in _WIN32_SCRIPT_SUFFIXES:
            if lower.endswith(ext):
                base = base[: -len(ext)]
                lower = base.lower()
                break
    return lower


def _binary_base(entry: dict) -> str:
    is_win32 = entry.get("platform") == "win32"
    comm_raw = str(entry.get("comm") or "").strip()
    if " (" in comm_raw and not is_win32:
        comm_raw = comm_raw.split(" (", 1)[0].strip()
    comm = _normalize_binary(comm_raw, is_win32=True) if is_win32 else comm_raw.lstrip("-")
    argv = entry.get("argv") or []
    first = _normalize_binary(str(argv[0]), is_win32=is_win32) if argv else ""
    binaries = host_agent_binaries()
    if is_win32 and first in _JS_RUNTIMES and len(argv) > 1:
        for tok in argv[1:5]:
            tok_s = str(tok)
            if tok_s.startswith("-"):
                continue
            script = _normalize_binary(tok_s, is_win32=True, include_script_suffixes=True)
            if script in binaries or script in _TRANSIENT_WRAPPERS or script == "agroute":
                return script
            break
    if first in binaries or first in _SHELL_NAMES or first in _TRANSIENT_WRAPPERS:
        return first
    if is_win32 and (first in _WIN32_SHELL_NAMES or first == "agroute"):
        return first
    return comm or first


def _is_supervisor_boundary(entry: dict) -> bool:
    comm_raw = str(entry.get("comm") or "").strip()
    argv = entry.get("argv") or []
    if entry.get("platform") == "win32":
        comm = _normalize_binary(comm_raw, is_win32=True)
        arg0 = _normalize_binary(str(argv[0]), is_win32=True) if argv else ""
        return (
            comm_raw.lower() in _WIN32_SUPERVISOR_BOUNDARIES
            or comm in _WIN32_SUPERVISOR_BOUNDARIES
            or arg0 in _WIN32_SUPERVISOR_BOUNDARIES
        )
    # Preserve the original POSIX supervisor matching, including tmux's comm labels.
    arg0 = PurePosixPath(argv[0]).name.lower() if argv else ""
    return comm_raw.lower() in _SUPERVISOR_BOUNDARIES or arg0 in _SUPERVISOR_BOUNDARIES


def _is_daemon_agent(entry: dict) -> bool:
    argv = entry.get("argv") or []
    joined = " ".join(argv)
    return (
        "--managed-daemon" in argv
        or "app-server" in argv
        or ("remote-control" in argv and "serve" in argv)
        or "codex-code-mode" in joined
    )


def _is_python_agr_wrapper(base: str, argv: list[str]) -> bool:
    if base not in _PYTHON_RUNTIMES or len(argv) <= 1:
        return False
    args = iter(argv[1:])
    for tok in args:
        s = str(tok)
        if s in ("-X", "-W"):
            next(args, None)
            continue
        if s == "-m":
            mod = str(next(args, "")).strip().lower()
            return mod == "agroute" or mod.startswith("agroute.")
        if s == "-c" or s.startswith("-c"):
            return False
        if s.startswith("-"):
            continue
        stem = _path_basename(s).lower()
        for ext in (".exe", ".py", ".pyw", ".cmd", ".bat"):
            if stem.endswith(ext):
                stem = stem[: -len(ext)]
                break
        if stem.endswith("-script"):
            stem = stem[: -len("-script")]
        return stem in ("agr", "agroute")
    return False


def _is_win32_shell_transient(base: str, argv: list[str]) -> bool:
    if base == "cmd":
        for tok in argv[1:]:
            low = str(tok).strip().lower()
            if low.startswith(("/k", "-k")):
                return False
            if low.startswith(("/c", "/r")) or low in ("-c", "-r"):
                return True
        return False
    if base in ("powershell", "pwsh"):
        has_noexit = False
        has_noninteractive = False
        has_command_or_file = False
        value_exact = ("-ep", "-if", "-of", "-wd", "-config", "-w")
        value_long = (
            "-executionpolicy", "-inputformat", "-outputformat",
            "-workingdirectory", "-configurationname",
            "-custompipename", "-settingsfile", "-windowstyle", "-version",
        )
        args = iter(argv[1:])
        for tok in args:
            low = str(tok).strip().lower()
            if not low:
                continue
            if low.startswith(("-", "/")):
                flag = "-" + low[1:]
                if "noexit".startswith(flag[1:]) and len(flag) >= 4:
                    has_noexit = True
                    continue
                if "noninteractive".startswith(flag[1:]) and len(flag) >= 5:
                    has_noninteractive = True
                    continue
                if flag in value_exact or any(p.startswith(flag) and len(flag) >= 4 for p in value_long):
                    next(args, None)
                    continue
                if (
                    ("command".startswith(flag[1:]) and len(flag) >= 2)
                    or ("encodedcommand".startswith(flag[1:]) and len(flag) >= 2)
                    or flag == "-ec"
                    or ("file".startswith(flag[1:]) and len(flag) >= 2)
                ):
                    has_command_or_file = True
                    break
                continue
            has_command_or_file = True
            break
        return has_command_or_file and (has_noninteractive or not has_noexit)
    return False


def _is_transient_wrapper(entry: dict) -> bool:
    base = _binary_base(entry)
    if base in _TRANSIENT_WRAPPERS:
        return True
    argv = entry.get("argv") or []
    is_win32 = entry.get("platform") == "win32"
    if is_win32 and (base == "agroute" or _is_python_agr_wrapper(base, argv)):
        return True
    if is_win32 and base in _WIN32_SHELL_NAMES:
        return _is_win32_shell_transient(base, argv)
    if base in _SHELL_NAMES:
        # Options such as -o consume the next argument; after -- an operand is a script.
        args = iter(argv[1:])
        for option in args:
            if option == "--":
                return next(args, None) is not None
            if option == "-" or not option.startswith(("-", "+")):
                return True
            if option.startswith("--"):
                if option in ("--rcfile", "--init-file"):
                    next(args, None)
                continue
            if option.startswith("-") and "c" in option[1:]:
                return True
            if "o" in option[1:] or "O" in option[1:]:
                next(args, None)
    return False


def _namespace_local_processes(proc: Path, start_pid: int) -> bool:
    """Reject local PIDs when procfs identifies a different PID view."""
    try:
        status = (proc / "self" / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        status = ""
    for line in status.splitlines():
        if line.startswith("NSpid:"):
            try:
                pids = [int(value) for value in line.split()[1:]]
            except ValueError:
                break
            if (len(pids) > 1 and pids[0] != os.getpid() == pids[-1]
                    and start_pid in (os.getpid(), os.getppid())):
                return True
            break
    init = _parse_proc_entry(proc, 1, _read_boot_id(proc))
    return init is not None and _binary_base(init).lower() not in _HOST_INIT_NAMES


def _win32_creation_time(entry: dict) -> int | None:
    if entry.get("platform") != "win32":
        return None
    token = entry.get("start_token")
    return int(token) if isinstance(token, str) and token.isdigit() else None


def discover_owner_process(
    start_pid: int | None = None,
    *,
    proc_root: Path | None = None,
    win32_api: Win32ProcessApi | None = None,
) -> dict | None:
    """Walk parent PIDs from `start_pid` to select the owning agent or session process."""
    cur = os.getpid() if start_pid is None else start_pid
    api = _use_win32(proc_root=proc_root, win32_api=win32_api)
    chain: list[dict] = []
    visited: set[int] = set()
    if api is not None:
        allow_cache = win32_api is None and _WIN32_PROCESS_API is None
        snapshot = _win32_snapshot_entries(api)
        boot_id = _read_win32_boot_id(api, allow_cache=allow_cache)
        child_ct: int | None = None
        while isinstance(cur, int) and not isinstance(cur, bool) and cur > 0 and cur not in visited and len(visited) < 64:
            visited.add(cur)
            entry = _win32_inspect_pid(
                api,
                cur,
                identity_only=False,
                snapshot=snapshot,
                boot_id=boot_id,
                allow_boot_cache=allow_cache,
            )
            if entry is None:
                break
            entry_ct = _win32_creation_time(entry)
            if child_ct is not None and entry_ct is not None and entry_ct > child_ct:
                break  # parent PID was recycled after child started
            if _is_supervisor_boundary(entry):
                break
            chain.append(entry)
            child_ct = entry_ct
            cur = int(entry.get("ppid") or 0)
    else:
        while isinstance(cur, int) and cur > 1 and cur not in visited and len(visited) < 64:
            visited.add(cur)
            entry = _inspect_pid(cur, proc_root=proc_root)
            if entry is None:
                break
            if _is_supervisor_boundary(entry):
                break
            chain.append(entry)
            cur = int(entry.get("ppid") or 0)

        proc = proc_root if proc_root is not None else Path("/proc")
        if (proc_root is not None or proc.is_dir()) and _namespace_local_processes(
            proc, os.getpid() if start_pid is None else start_pid
        ):
            return None

    if not chain:
        return capture_process_identity(
            os.getpid() if start_pid is None else start_pid,
            proc_root=proc_root,
            win32_api=win32_api,
        )

    binaries = host_agent_binaries()
    for entry in chain:
        if _binary_base(entry) in binaries and not _is_daemon_agent(entry):
            return _to_identity(entry)

    for entry in chain:
        if not _is_transient_wrapper(entry):
            return _to_identity(entry)

    return None


def discover_owner_session(
    host: str,
    explicit_session_id: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict | None:
    """Resolve `{host, session_id}` for the calling coordinator conversation, if present."""
    if explicit_session_id is not None:
        cleaned = str(explicit_session_id).strip()
        if not cleaned or len(cleaned) > 256 or any(ord(ch) < 32 for ch in cleaned):
            return None
        return {"host": host, "session_id": cleaned}

    environ = os.environ if env is None else env
    candidates: list[tuple[str, str]] = [("AGROUTE_SESSION_ID", host)]
    ordered = registered_agents()
    # Keep built-in precedence (agy, codex, claude) before extra registered adapters.
    priority = [a for a in ("agy", "codex", "claude") if a in ordered] + [
        a for a in ordered if a not in ("agy", "codex", "claude")
    ]
    for name in priority:
        for env_key in get_adapter(name).session_env_vars:
            candidates.append((env_key, name))
    for env_key, inferred_host in candidates:
        raw = environ.get(env_key)
        if not raw:
            continue
        cleaned = raw.strip()
        if cleaned and len(cleaned) <= 256 and not any(ord(ch) < 32 for ch in cleaned):
            return {"host": inferred_host, "session_id": cleaned}
    return None


def _extract_cli_worker_args(entry: dict) -> tuple[str, str | None] | None:
    """Return `(agent, model)` if `entry` is a non-interactive CLI worker invocation, else `None`."""
    if _is_daemon_agent(entry):
        return None
    is_win32 = entry.get("platform") == "win32"
    by_binary = {}
    for name in registered_agents():
        adapter = get_adapter(name)
        if adapter.cli_binary:
            by_binary[adapter.cli_binary] = adapter
            if is_win32:
                norm_cli = _normalize_binary(adapter.cli_binary, is_win32=True)
                by_binary.setdefault(norm_cli, adapter)

    argv = entry.get("argv") or []
    is_js_runtime = bool(argv) and _normalize_binary(str(argv[0]), is_win32=is_win32) in _JS_RUNTIMES
    matched_adapter = None
    rest: list[str] = []
    for idx, token in enumerate(argv[:6 if is_win32 else 4]):
        base = _normalize_binary(
            str(token),
            is_win32=is_win32,
            include_script_suffixes=(is_js_runtime and idx > 0),
        )
        if base in by_binary:
            matched_adapter = by_binary[base]
            rest = list(argv[idx + 1 :])
            break
    if matched_adapter is None:
        comm_raw = str(entry.get("comm") or "").strip()
        if not is_win32:
            comm_raw = comm_raw.lstrip("-")
        if " (" in comm_raw and not is_win32:
            comm_raw = comm_raw.split(" (", 1)[0].strip()
        comm = _normalize_binary(comm_raw, is_win32=True) if is_win32 else comm_raw
        if comm in by_binary:
            matched_adapter = by_binary[comm]
            rest = list(argv[1:])

    if matched_adapter is None or not matched_adapter.matches_cli_worker_argv(rest):
        return None

    model: str | None = None
    for i, tok in enumerate(rest):
        if tok in ("--model", "-m") and i + 1 < len(rest):
            model = rest[i + 1].strip() or None
            break
        if tok.startswith("--model="):
            model = tok.split("=", 1)[1].strip() or None
            break
    return matched_adapter.name, model


def _list_live_entries(
    proc_root: Path | None = None,
    *,
    win32_api: Win32ProcessApi | None = None,
) -> dict[int, dict]:
    api = _use_win32(proc_root=proc_root, win32_api=win32_api)
    if api is not None:
        return _win32_list_live_entries(
            api,
            allow_boot_cache=(win32_api is None and _WIN32_PROCESS_API is None),
        )
    proc = proc_root if proc_root is not None else Path("/proc")
    entries: dict[int, dict] = {}
    if proc_root is not None or proc.is_dir():
        boot_id = _read_boot_id(proc)
        try:
            children = list(proc.iterdir())
        except OSError:
            return {}
        for item in children:
            name = item.name
            if not name.isdigit():
                continue
            pid = int(name)
            if pid <= 0:
                continue
            parsed = _parse_proc_entry(proc, pid, boot_id)
            if parsed is not None:
                entries[pid] = parsed
        return entries

    try:
        res = subprocess.run(
            ["ps", "-eo", "pid="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode != 0:
        return {}
    for tok in res.stdout.split():
        if tok.isdigit():
            pid = int(tok)
            if pid > 0:
                parsed = _parse_ps_entry(pid)
                if parsed is not None:
                    entries[pid] = parsed
    return entries


def _is_descendant_of(
    pid: int,
    ancestor_pid: int,
    inspect: Callable[[int], dict | None],
    *,
    ancestor_identity: dict | None = None,
    require_ancestor_entry: bool = False,
) -> bool:
    cur = pid
    visited: set[int] = set()
    child_ct: int | None = None
    while cur > 0 and cur not in visited and len(visited) < 64:
        if cur == ancestor_pid and not require_ancestor_entry:
            return True
        visited.add(cur)
        entry = inspect(cur)
        if entry is None:
            return False
        entry_ct = _win32_creation_time(entry)
        if child_ct is not None and entry_ct is not None and entry_ct > child_ct:
            return False
        if cur == ancestor_pid:
            if ancestor_identity is not None:
                rec_boot = ancestor_identity.get("boot_id")
                if isinstance(rec_boot, str) and rec_boot and entry.get("boot_id") and rec_boot != entry["boot_id"]:
                    return False
                rec_start = ancestor_identity.get("start_token")
                if isinstance(rec_start, str) and rec_start and entry.get("start_token") and rec_start != entry["start_token"]:
                    return False
            return True
        child_ct = entry_ct
        cur = int(entry.get("ppid") or 0)
    return False


def _win32_cached_inspector(api: Win32ProcessApi, *, allow_cache: bool) -> Callable[[int], dict | None]:
    snapshot = _win32_snapshot_entries(api)
    boot_id = _read_win32_boot_id(api, allow_cache=allow_cache)
    cache: dict[int, dict | None] = {}

    def inspect(pid: int) -> dict | None:
        if pid not in cache:
            cache[pid] = _win32_inspect_pid(
                api,
                pid,
                identity_only=False,
                snapshot=snapshot,
                boot_id=boot_id,
                allow_boot_cache=allow_cache,
            )
        return cache[pid]

    return inspect


def is_same_process(
    identity: dict,
    *,
    proc_root: Path | None = None,
    win32_api: Win32ProcessApi | None = None,
) -> bool:
    """`is_process_alive`, but `False` without a start token: another process may have got the same number."""
    if not isinstance(identity, dict):
        return False
    token = identity.get("start_token")
    return isinstance(token, str) and token != "" and is_process_alive(
        identity, proc_root=proc_root, win32_api=win32_api
    )


def is_this_process_or_ancestor(
    identity: dict,
    *,
    proc_root: Path | None = None,
    win32_api: Win32ProcessApi | None = None,
) -> bool:
    if not isinstance(identity, dict):
        return False
    target_pid = identity.get("pid")
    if isinstance(target_pid, bool) or not isinstance(target_pid, int) or target_pid <= 0:
        return False
    api = _use_win32(proc_root=proc_root, win32_api=win32_api)
    if api is not None:
        inspect = _win32_cached_inspector(api, allow_cache=(win32_api is None and _WIN32_PROCESS_API is None))
        return _is_descendant_of(
            os.getpid(), target_pid, inspect, ancestor_identity=identity, require_ancestor_entry=True
        )
    inspect_posix = (lambda p: _inspect_pid(p, proc_root=proc_root)) if proc_root is not None else _inspect_pid
    return _is_descendant_of(os.getpid(), target_pid, inspect_posix)


def capture_cli_attach_process(
    pid: int,
    *,
    owner_process: dict | None = None,
    proc_root: Path | None = None,
    win32_api: Win32ProcessApi | None = None,
) -> tuple[dict | None, bool]:
    """Capture the identity and classify a legacy attach PID from the same process inspection."""
    api = _use_win32(proc_root=proc_root, win32_api=win32_api)
    if api is not None:
        inspect = _win32_cached_inspector(api, allow_cache=(win32_api is None and _WIN32_PROCESS_API is None))
        entry = inspect(pid)
        if entry is None:
            return None, False
        identity = _to_identity(entry)
        if _extract_cli_worker_args(entry) is not None:
            return identity, True
        if not isinstance(owner_process, dict) or pid == owner_process.get("pid") or not is_process_alive(
            owner_process, proc_root=proc_root, win32_api=win32_api
        ):
            return identity, False
        return identity, _is_descendant_of(
            pid, owner_process["pid"], inspect, ancestor_identity=owner_process, require_ancestor_entry=True
        )

    entry = _inspect_pid(pid, proc_root=proc_root)
    if entry is None:
        return None, False
    identity = _to_identity(entry)
    if _extract_cli_worker_args(entry) is not None:
        return identity, True
    if not isinstance(owner_process, dict) or pid == owner_process.get("pid") or not is_process_alive(
        owner_process, proc_root=proc_root
    ):
        return identity, False
    inspect_posix = (lambda p: _inspect_pid(p, proc_root=proc_root)) if proc_root is not None else _inspect_pid
    return identity, _is_descendant_of(entry["ppid"], owner_process["pid"], inspect_posix)


def discover_live_cli_worker_process(
    target_agent: str,
    model: str | None = None,
    *,
    owner_pid: int | None = None,
    exclude_pids: set[int] | None = None,
    proc_root: Path | None = None,
    win32_api: Win32ProcessApi | None = None,
) -> dict | None:
    """Find a live non-daemon CLI worker for `(target_agent, model)` inside the `owner_pid` process tree.

    Only descendants of `owner_pid` qualify, so another session's worker is never bound. Without a
    known owner nothing is returned.
    """
    if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid <= 0:
        return None
    excluded = exclude_pids or set()
    api = _use_win32(proc_root=proc_root, win32_api=win32_api)
    owner_identity: dict | None = None
    if api is not None:
        owner_entry = _win32_inspect_pid(
            api,
            owner_pid,
            identity_only=True,
            allow_boot_cache=(win32_api is None and _WIN32_PROCESS_API is None),
        )
        if owner_entry is None:
            return None
        owner_identity = _to_identity(owner_entry)
    entries = _list_live_entries(proc_root=proc_root, win32_api=win32_api)
    candidates: list[tuple[int, int, dict]] = []
    for pid, entry in entries.items():
        if pid in excluded:
            continue
        parsed = _extract_cli_worker_args(entry)
        if parsed is None:
            continue
        proc_agent, proc_model = parsed
        if proc_agent != target_agent:
            continue
        if model and proc_model and proc_model != model:
            continue
        if pid == owner_pid or not _is_descendant_of(
            pid, owner_pid, entries.get, ancestor_identity=owner_identity,
            require_ancestor_entry=(entry.get("platform") == "win32"),
        ):
            continue
        raw_start = entry.get("start_token")
        start_rank = int(raw_start) if isinstance(raw_start, str) and raw_start.isdigit() else 0
        candidates.append((start_rank, pid, entry))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return _to_identity(candidates[0][2])
