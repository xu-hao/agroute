"""Cross-platform provider CLI resolution, shim handling, and Win32 Job Object launch boundary.

POSIX keeps ``shutil.which`` and direct ``subprocess.Popen`` semantics unchanged.
On native Windows (``sys.platform == "win32"``) or when an explicit Win32 seam is injected:

- Bare executable names resolve across ``PATH`` and ``PATHEXT`` without implicitly searching
  the current working directory.
- Standard npm ``.cmd`` shims that only forward ``%*`` to ``node <entry>.(js|cjs|mjs)`` unwrap
  directly to ``[node_exe, entry_script, *args]`` so ``CreateProcessW`` delivers spaces, Unicode,
  quotes, empty arguments, shell metacharacters, and newlines verbatim without invoking ``cmd.exe``.
- Arbitrary ``.cmd`` / ``.bat`` shims run through ``%COMSPEC% /d /v:off /s /c`` with strict
  argument quoting and fail closed on characters that ``cmd.exe`` cannot carry safely and
  losslessly (``\\x00``, ``\\r``, ``\\n``, ``"``, ``%``, ``!``) or lines beyond ``8,191`` chars.
- Processes launch inside a Win32 Job Object (created suspended with ``CREATE_SUSPENDED |
  CREATE_NEW_PROCESS_GROUP`` and assigned before resuming threads so no descendant escapes).
  Supervised workers pass ``kill_on_close=True`` (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``);
  usage probes pass ``kill_on_close=False`` so ``settle()`` closes the job without killing
  descendants a settled command intentionally left behind, while ``terminate_tree()`` calls
  ``TerminateJobObject`` to kill the entire tree on timeout, failure, or interruption.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
import ctypes
from dataclasses import dataclass
import errno
import os
import re
import shutil
import subprocess
import sys
import threading
from typing import Any, NamedTuple

from .validation import AgRouteError

if False:  # pragma: no cover - typing only; avoids circular import via adapters -> usage_process -> process_launch
    from . import liveness

# ---------------------------------------------------------------------------
# Win32 constants (Job Objects, process/thread creation, snapshots)
# ---------------------------------------------------------------------------

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x0000_2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

CREATE_SUSPENDED = 0x0000_0004
CREATE_NEW_PROCESS_GROUP = 0x0000_0200
CREATE_NO_WINDOW = 0x0800_0000

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
TH32CS_SNAPTHREAD = 0x0000_0004
THREAD_SUSPEND_RESUME = 0x0002

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
MAX_CMDLINE_CHARS = 32_767
CMD_MAX_CMDLINE_CHARS = 8_191
_MAX_SHIM_BYTES = 65_536
_MAX_THREAD_SNAPSHOT_ENTRIES = 131_072
_MAX_RESUME_ATTEMPTS = 8

_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"
_LAUNCHABLE_PATHEXT = frozenset({".com", ".exe", ".bat", ".cmd"})
_BATCH_SUFFIXES = frozenset({".cmd", ".bat"})
_NATIVE_SUFFIXES = frozenset({".exe", ".com"})
_CMD_UNSAFE_CHARS = frozenset({'\x00', '\r', '\n', '"', '%', '!'})

_NPM_SHIM_TEMPLATE_RE = re.compile(
    r"""^\s*@ECHO\s+off\s*
    GOTO\s+start\s*
    :find_dp0\s*
    SET\s+dp0=%~dp0\s*
    EXIT\s+/b\s*
    :start\s*
    SETLOCAL\s*
    CALL\s+:find_dp0\s*
    IF\s+EXIST\s+"%dp0%[\\/]node\.exe"\s*\(\s*
      SET\s+"_prog=%dp0%[\\/]node\.exe"\s*
    \)\s*ELSE\s*\(\s*
      SET\s+"_prog=node"\s*
      SET\s+PATHEXT=%PATHEXT:;\.JS;=;%\s*
    \)\s*
    endLocal\s*&\s*goto\s+\#_undefined_\#\s+2>NUL\s*\|\|\s*title\s+%COMSPEC%\s*&\s*
    "%_prog%"\s+"%dp0%[\\/](?P<entry>[^"\r\n]+\.(?:js|cjs|mjs))"\s+%\*\s*$""",
    re.IGNORECASE | re.VERBOSE,
)

_NPM_LEGACY_SHIM_RE = re.compile(
    r"""^\s*@?IF\s+EXIST\s+"%~dp0[\\/]node\.exe"\s*\(\s*
      "%~dp0[\\/]node\.exe"\s+"%~dp0[\\/](?P<entry1>[^"\r\n]+\.(?:js|cjs|mjs))"\s+%\*\s*
    \)\s*ELSE\s*\(\s*
      @?SETLOCAL\s*
      @?SET\s+PATHEXT=%PATHEXT:;\.JS;=;%\s*
      node\s+"%~dp0[\\/](?P<entry2>[^"\r\n]+\.(?:js|cjs|mjs))"\s+%\*\s*
    \)\s*$""",
    re.IGNORECASE | re.VERBOSE,
)

_NPM_MINIMAL_SHIM_RE = re.compile(
    r"""^\s*(?:@?ECHO\s+off\s*)?
    @?(?:"%~dp0[\\/]node\.exe"|node(?:\.exe)?)\s+"%~dp0[\\/](?P<entry>[^"\r\n]+\.(?:js|cjs|mjs))"\s+%\*\s*$""",
    re.IGNORECASE | re.VERBOSE,
)


# ---------------------------------------------------------------------------
# Win32 ABI structures (explicit sizes verified on x86 and x64)
# ---------------------------------------------------------------------------


class _IoCounters(ctypes.Structure):
    """Win32 IO_COUNTERS layout (48 bytes on x86 and x64)."""

    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobObjectBasicLimitInformation(ctypes.Structure):
    """Win32 JOBOBJECT_BASIC_LIMIT_INFORMATION (64 B on x64, 48 B on x86)."""

    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    """Win32 JOBOBJECT_EXTENDED_LIMIT_INFORMATION (144 B on x64, 112 B on x86)."""

    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ThreadEntry32(ctypes.Structure):
    """Win32 THREADENTRY32 layout (28 bytes on x86 and x64)."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_int32),
        ("tpDeltaPri", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
    ]


class Win32JobApi(NamedTuple):
    """Injectable Win32 Job Object and thread-resume boundary (stdlib ctypes only)."""

    create_job_object: Callable[[Any, str | None], int | None]
    set_information_job_object: Callable[[int, int, Any, int], bool]
    assign_process_to_job_object: Callable[[int, int], bool]
    terminate_job_object: Callable[[int, int], bool]
    open_process: Callable[[int, bool, int], int | None]
    terminate_process: Callable[[int, int], bool]
    create_toolhelp32_snapshot: Callable[[int, int], int | None]
    thread32_first: Callable[[int, Any], bool]
    thread32_next: Callable[[int, Any], bool]
    open_thread: Callable[[int, bool, int], int | None]
    resume_thread: Callable[[int], int]
    close_handle: Callable[[int], bool]
    get_last_error: Callable[[], int]


_WIN32_JOB_API: Win32JobApi | None = None


def _default_win32_job_api() -> Win32JobApi:
    """Bind kernel32 APIs with explicit 64-bit-safe argtypes and restype."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p

    kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.SetInformationJobObject.restype = ctypes.c_int

    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int

    kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.TerminateJobObject.restype = ctypes.c_int

    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p

    kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.TerminateProcess.restype = ctypes.c_int

    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p

    kernel32.Thread32First.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry32)]
    kernel32.Thread32First.restype = ctypes.c_int

    kernel32.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry32)]
    kernel32.Thread32Next.restype = ctypes.c_int

    kernel32.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenThread.restype = ctypes.c_void_p

    kernel32.ResumeThread.argtypes = [ctypes.c_void_p]
    kernel32.ResumeThread.restype = ctypes.c_uint32

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    return Win32JobApi(
        create_job_object=lambda sa, name: kernel32.CreateJobObjectW(sa, name),
        set_information_job_object=lambda job, cls, info, length: bool(
            kernel32.SetInformationJobObject(job, cls, info, length)
        ),
        assign_process_to_job_object=lambda job, proc: bool(
            kernel32.AssignProcessToJobObject(job, proc)
        ),
        terminate_job_object=lambda job, code: bool(
            kernel32.TerminateJobObject(job, code)
        ),
        open_process=lambda access, inherit, pid: kernel32.OpenProcess(access, int(inherit), pid),
        terminate_process=lambda handle, code: bool(kernel32.TerminateProcess(handle, code)),
        create_toolhelp32_snapshot=lambda flags, pid: kernel32.CreateToolhelp32Snapshot(flags, pid),
        thread32_first=lambda snap, entry: bool(kernel32.Thread32First(snap, entry)),
        thread32_next=lambda snap, entry: bool(kernel32.Thread32Next(snap, entry)),
        open_thread=lambda access, inherit, tid: kernel32.OpenThread(access, int(inherit), tid),
        resume_thread=lambda handle: int(kernel32.ResumeThread(handle)),
        close_handle=lambda handle: bool(kernel32.CloseHandle(handle)),
        get_last_error=ctypes.get_last_error,
    )


def _is_win32(is_win32: bool | None = None) -> bool:
    if is_win32 is not None:
        return is_win32
    return sys.platform == "win32"


def _active_win32_job_api(win32_api: Win32JobApi | None = None) -> Win32JobApi | None:
    if win32_api is not None:
        return win32_api
    if _WIN32_JOB_API is not None:
        return _WIN32_JOB_API
    if sys.platform == "win32":
        return _default_win32_job_api()
    return None


def _is_valid_handle(handle: object) -> bool:
    return isinstance(handle, int) and not isinstance(handle, bool) and handle not in (0, INVALID_HANDLE_VALUE)


# ---------------------------------------------------------------------------
# Executable resolution and command-shim argument preparation
# ---------------------------------------------------------------------------


def _normalized_win32_suffix(path_text: str) -> str:
    """Return lower-case file suffix after stripping trailing dots/spaces (CVE-2024-43402)."""
    stripped = path_text.rstrip(" .")
    dot = stripped.rfind(".")
    sep = max(stripped.rfind("\\"), stripped.rfind("/"), stripped.rfind(":"))
    if dot <= sep:
        return ""
    return stripped[dot:].lower()


def _parse_pathext(pathext: str | None) -> list[str]:
    raw = pathext if pathext is not None else os.environ.get("PATHEXT")
    if not raw or not raw.strip():
        raw = _DEFAULT_PATHEXT
    seen: set[str] = set()
    ordered: list[str] = []
    for part in raw.split(";"):
        ext = part.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        if ext in _LAUNCHABLE_PATHEXT and ext not in seen:
            seen.add(ext)
            ordered.append(ext)
    return ordered or [".com", ".exe", ".bat", ".cmd"]


def _split_win32_path_env(path_value: str) -> list[str]:
    entries: list[str] = []
    for raw in path_value.split(";"):
        entry = raw.strip()
        if len(entry) >= 2 and entry[0] == '"' and entry[-1] == '"':
            entry = entry[1:-1]
        if entry:
            entries.append(entry)
    return entries


def _has_dir_component(name: str) -> bool:
    if "\\" in name or "/" in name:
        return True
    return len(name) >= 2 and name[0].isalpha() and name[1] == ":"


def _match_dir_entry(directory: str, candidate_name: str) -> str | None:
    """Return path with on-disk filename casing if a regular file matches case-insensitively."""
    target = candidate_name.lower()
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.lower() == target and entry.is_file():
                    return entry.path
        return None
    except OSError:
        direct = os.path.join(directory, candidate_name)
        return direct if os.path.isfile(direct) else None


def resolve_executable(
    name: str,
    *,
    path: str | None = None,
    pathext: str | None = None,
    is_win32: bool | None = None,
) -> str | None:
    """Resolve a provider CLI name to an executable path.

    On POSIX, delegates directly to ``shutil.which``.
    On Windows (or ``is_win32=True``), searches ``PATH`` using launchable ``PATHEXT``
    extensions (``.com``, ``.exe``, ``.bat``, ``.cmd``) in order, skipping implicit CWD
    lookup and skipping ``.ps1`` scripts that ``CreateProcessW`` cannot launch directly.
    """
    if not name:
        return None
    if not _is_win32(is_win32):
        return shutil.which(name, path=path)

    extensions = _parse_pathext(pathext)
    suffix = _normalized_win32_suffix(name)

    def _candidates_for(directory: str, leaf: str) -> str | None:
        if suffix in _LAUNCHABLE_PATHEXT:
            return _match_dir_entry(directory, leaf)
        for ext in extensions:
            found = _match_dir_entry(directory, leaf + ext)
            if found is not None:
                return found
        return None

    if _has_dir_component(name):
        # Preserve explicit directory paths without searching PATH.
        head, tail = os.path.split(name)
        if not head:
            head = "."
        if not tail:
            return None
        return _candidates_for(head, tail)

    raw_path = path if path is not None else os.environ.get("PATH", "")
    if not raw_path:
        return None
    for directory in _split_win32_path_env(raw_path):
        found = _candidates_for(directory, name)
        if found is not None:
            return found
    return None


def _resolve_comspec(env: Mapping[str, str] | None = None, *, path: str | None = None) -> str:
    source = env if env is not None else os.environ
    for key in ("COMSPEC", "ComSpec"):
        value = source.get(key)
        if value and value.strip():
            return value.strip()
    found = resolve_executable("cmd.exe", path=path, is_win32=True)
    if found is not None:
        return found
    system_root = source.get("SystemRoot") or source.get("SYSTEMROOT")
    if system_root:
        candidate = os.path.join(system_root, "System32", "cmd.exe")
        if os.path.isfile(candidate):
            return candidate
    return "cmd.exe"


def _unwrap_npm_cmd_shim(
    shim_path: str,
    *,
    path: str | None = None,
    pathext: str | None = None,
) -> tuple[str, str] | None:
    """If ``shim_path`` is a standard npm JS shim, return ``(node_exe, script_js)``."""
    try:
        st = os.stat(shim_path)
        if st.st_size > _MAX_SHIM_BYTES:
            return None
        with open(shim_path, "rb") as handle:
            raw = handle.read(_MAX_SHIM_BYTES + 1)
        if len(raw) > _MAX_SHIM_BYTES:
            return None
        text = raw.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None

    text_norm = text.replace("\r\n", "\n").replace("\r", "\n")
    entry_rel: str | None = None
    match = _NPM_SHIM_TEMPLATE_RE.match(text_norm)
    if match:
        entry_rel = match.group("entry")
    else:
        match = _NPM_LEGACY_SHIM_RE.match(text_norm)
        if match and match.group("entry1").lower() == match.group("entry2").lower():
            entry_rel = match.group("entry1")
        else:
            match = _NPM_MINIMAL_SHIM_RE.match(text_norm)
            if match:
                entry_rel = match.group("entry")
    if not entry_rel:
        return None

    shim_dir = os.path.dirname(shim_path)
    # Normalize Windows-style separators cleanly even when running injectable tests on Linux.
    rel_parts = [p for p in re.split(r"[\\/]+", entry_rel) if p and p != "."]
    if not rel_parts or any(p == ".." for p in rel_parts):
        return None
    script_path = os.path.join(shim_dir, *rel_parts)
    if not os.path.isfile(script_path):
        return None

    local_node = _match_dir_entry(shim_dir, "node.exe")
    if local_node is not None:
        return local_node, script_path
    path_node = resolve_executable("node", path=path, pathext=pathext, is_win32=True)
    if path_node is not None:
        return path_node, script_path
    return None


def _quote_cmd_shim_arg(arg: str, *, label: str = "argument") -> str:
    """Quote one argument for ``cmd.exe /d /v:off /s /c``, failing closed on unsafe characters."""
    for ch in arg:
        if ch in _CMD_UNSAFE_CHARS:
            raise AgRouteError(
                f"command launch: {label} contains character {ch!r}, which cannot be passed safely "
                "through a Windows .cmd/.bat shim via cmd.exe; use a native executable, an npm shim "
                "resolved to node.exe, or stdin delivery"
            )
    if not arg:
        return '""'
    # Double trailing backslashes so they do not escape the closing double quote under CommandLineToArgvW.
    stripped = arg.rstrip("\\")
    trailing = len(arg) - len(stripped)
    escaped_trailing = "\\" * (trailing * 2)
    return f'"{stripped}{escaped_trailing}"'


def _build_cmd_shim_command_line(
    comspec: str,
    shim_path: str,
    args: Sequence[str],
) -> str:
    """Build a raw ``cmd.exe /d /v:off /s /c "..."`` command line for Windows ``Popen``."""
    quoted_comspec = _quote_cmd_shim_arg(comspec, label="COMSPEC")
    quoted_shim = _quote_cmd_shim_arg(shim_path, label="shim path")
    quoted_args = [_quote_cmd_shim_arg(arg, label=f"argument {i}") for i, arg in enumerate(args, start=1)]
    inner = " ".join([quoted_shim, *quoted_args])
    cmdline = f'{quoted_comspec} /d /v:off /s /c "{inner}"'
    if len(cmdline) > CMD_MAX_CMDLINE_CHARS:
        raise AgRouteError(
            f"command launch: Windows cmd.exe command line length ({len(cmdline)} chars) exceeds "
            f"the {CMD_MAX_CMDLINE_CHARS}-char limit; use a native executable or stdin delivery"
        )
    return cmdline


@dataclass(frozen=True)
class PreparedCommand:
    """Resolved launch target ready for ``subprocess.Popen``."""

    args: list[str] | str
    executable: str | None
    kind: str  # "posix" | "native" | "npm_shim" | "cmd_shim"
    resolved_path: str | None = None


def prepare_command_argv(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    path: str | None = None,
    pathext: str | None = None,
    is_win32: bool | None = None,
) -> PreparedCommand:
    """Resolve and validate ``argv`` for launching on POSIX or native Windows."""
    if not argv:
        raise AgRouteError("command launch: empty argv")
    tokens = [os.fspath(item) if isinstance(item, os.PathLike) else str(item) for item in argv]
    for idx, token in enumerate(tokens):
        if "\x00" in token:
            raise AgRouteError(f"command launch: argument {idx} contains NUL byte")

    if not _is_win32(is_win32):
        return PreparedCommand(args=tokens, executable=None, kind="posix", resolved_path=None)

    source_env = env if env is not None else os.environ
    effective_path = path if path is not None else source_env.get("PATH")
    effective_pathext = pathext if pathext is not None else source_env.get("PATHEXT")

    if _normalized_win32_suffix(tokens[0]) == ".ps1":
        if _has_dir_component(tokens[0]) and os.path.isfile(tokens[0]):
            raise AgRouteError(
                f"command launch: '{tokens[0]}' is a PowerShell script and cannot be executed directly "
                "without a PowerShell host"
            )

    resolved = resolve_executable(
        tokens[0],
        path=effective_path,
        pathext=effective_pathext,
        is_win32=True,
    )
    if resolved is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), tokens[0])

    suffix = _normalized_win32_suffix(resolved)
    if suffix in _BATCH_SUFFIXES:
        unwrapped = _unwrap_npm_cmd_shim(resolved, path=effective_path, pathext=effective_pathext)
        if unwrapped is not None:
            node_exe, script_path = unwrapped
            native_argv = [node_exe, script_path, *tokens[1:]]
            cmdline = subprocess.list2cmdline(native_argv)
            if len(cmdline) > MAX_CMDLINE_CHARS:
                raise AgRouteError(
                    f"command launch: Windows command line length ({len(cmdline)} chars) exceeds "
                    f"the {MAX_CMDLINE_CHARS}-char CreateProcessW limit"
                )
            return PreparedCommand(
                args=native_argv,
                executable=node_exe,
                kind="npm_shim",
                resolved_path=resolved,
            )
        comspec = _resolve_comspec(source_env, path=effective_path)
        cmdline = _build_cmd_shim_command_line(comspec, resolved, tokens[1:])
        return PreparedCommand(
            args=cmdline,
            executable=comspec,
            kind="cmd_shim",
            resolved_path=resolved,
        )

    if suffix not in _NATIVE_SUFFIXES and suffix == ".ps1":
        raise AgRouteError(
            f"command launch: '{resolved}' is a PowerShell script and cannot be executed directly "
            "without a PowerShell host"
        )

    native_argv = [resolved, *tokens[1:]]
    cmdline = subprocess.list2cmdline(native_argv)
    if len(cmdline) > MAX_CMDLINE_CHARS:
        raise AgRouteError(
            f"command launch: Windows command line length ({len(cmdline)} chars) exceeds "
            f"the {MAX_CMDLINE_CHARS}-char CreateProcessW limit"
        )
    return PreparedCommand(
        args=native_argv,
        executable=resolved,
        kind="native",
        resolved_path=resolved,
    )


# ---------------------------------------------------------------------------
# Win32 Job Object creation, suspended launch, resume, and teardown
# ---------------------------------------------------------------------------


def _create_job(api: Win32JobApi, *, kill_on_close: bool) -> int | None:
    job = api.create_job_object(None, None)
    if not _is_valid_handle(job):
        return None
    if kill_on_close:
        info = _JobObjectExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = api.set_information_job_object(
            job,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            with suppress(OSError):
                api.close_handle(job)
            return None
    return job


def _resume_process_threads(api: Win32JobApi, pid: int) -> int:
    """Resume suspended thread(s) belonging to ``pid`` with bounded handle cleanup.

    Returns the number of threads resumed.
    """
    snap = api.create_toolhelp32_snapshot(TH32CS_SNAPTHREAD, 0)
    if not _is_valid_handle(snap):
        return 0
    resumed = 0
    try:
        entry = _ThreadEntry32()
        entry.dwSize = ctypes.sizeof(_ThreadEntry32)
        if not api.thread32_first(snap, ctypes.byref(entry)):
            return 0
        seen = 0
        while seen < _MAX_THREAD_SNAPSHOT_ENTRIES:
            seen += 1
            if entry.dwSize >= ctypes.sizeof(_ThreadEntry32) and entry.th32OwnerProcessID == pid:
                hthread = api.open_thread(THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if _is_valid_handle(hthread):
                    try:
                        did_resume = False
                        for _ in range(_MAX_RESUME_ATTEMPTS):
                            prev = api.resume_thread(hthread)
                            if prev == 0xFFFF_FFFF:
                                break
                            did_resume = True
                            if prev <= 1:
                                break
                        if did_resume:
                            resumed += 1
                    finally:
                        api.close_handle(hthread)
            entry.dwSize = ctypes.sizeof(_ThreadEntry32)
            if not api.thread32_next(snap, ctypes.byref(entry)):
                break
    finally:
        api.close_handle(snap)
    return resumed


def _win32_descendant_identities(
    root_identity: dict,
    *,
    win32_api: Any | None = None,
) -> list[dict]:
    """Return live verified descendants of ``root_identity`` using #439 monotonic creation times."""
    from . import liveness

    root_pid = root_identity.get("pid")
    if isinstance(root_pid, bool) or not isinstance(root_pid, int) or root_pid <= 0:
        return []
    entries = liveness._list_live_entries(win32_api=win32_api)
    if not entries:
        return []
    found: list[dict] = []
    for pid, entry in entries.items():
        if pid == root_pid:
            continue
        if liveness._is_descendant_of(pid, root_pid, entries.get, ancestor_identity=root_identity):
            found.append(liveness._to_identity(entry))
    # Terminate deepest descendants first to limit orphan races during fallback teardown.
    found.sort(key=lambda ident: int(ident["start_token"]) if str(ident.get("start_token", "")).isdigit() else 0, reverse=True)
    return found


def terminate_win32_tree_fallback(
    proc: subprocess.Popen,
    identity: dict | None,
    *,
    wait: float = 2.0,
    job_api: Win32JobApi | None = None,
    process_api: Any | None = None,
) -> None:
    """Terminate a process and its verified descendants when no Job Object handle is held.

    Always rechecks upstream process identity (``liveness.is_same_process``) before terminating
    any PID so a recycled PID is never touched.
    """
    from . import liveness

    api = _active_win32_job_api(job_api)
    if api is not None and isinstance(identity, dict) and liveness.is_same_process(identity, win32_api=process_api):
        descendants = _win32_descendant_identities(identity, win32_api=process_api)
        for desc in descendants:
            if not liveness.is_same_process(desc, win32_api=process_api):
                continue
            handle = api.open_process(PROCESS_TERMINATE, False, desc["pid"])
            if _is_valid_handle(handle):
                try:
                    # Recheck identity after opening handle before terminating.
                    if liveness.is_same_process(desc, win32_api=process_api):
                        api.terminate_process(handle, 1)
                finally:
                    api.close_handle(handle)
    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=wait)


class LaunchedProcess:
    """Shared launch and teardown handle exported for usage probes and the #442 worker supervisor."""

    def __init__(
        self,
        proc: subprocess.Popen,
        *,
        prepared: PreparedCommand,
        job_handle: int | None = None,
        kill_on_close: bool = True,
        identity: dict | None = None,
        win32_api: Win32JobApi | None = None,
        process_api: Any | None = None,
    ) -> None:
        self.proc = proc
        self.prepared = prepared
        self.kill_on_close = kill_on_close
        self.identity = identity
        self._job_handle = job_handle
        self._win32_api = win32_api
        self._process_api = process_api
        self._terminated = False
        self._lock = threading.RLock()

    @property
    def has_job(self) -> bool:
        with self._lock:
            return _is_valid_handle(self._job_handle)

    def terminate_tree(self, wait: float = 2.0) -> None:
        """Terminate the launched process and all owned descendants, then reap the leader."""
        with self._lock:
            if self._terminated:
                job = None
                already_terminated = True
            else:
                self._terminated = True
                job = self._job_handle
                self._job_handle = None
                already_terminated = False
        if already_terminated:
            if self.proc.poll() is None:
                with suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=wait)
            return
        if _is_valid_handle(job) and self._win32_api is not None:
            try:
                self._win32_api.terminate_job_object(job, 1)
            finally:
                self._win32_api.close_handle(job)
            with suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=wait)
            return
        if self._win32_api is not None:
            terminate_win32_tree_fallback(
                self.proc,
                self.identity,
                wait=wait,
                job_api=self._win32_api,
                process_api=self._process_api,
            )
            return
        if self.proc.poll() is None:
            with suppress(OSError):
                self.proc.kill()
        with suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=wait)

    def settle(self, wait: float = 2.0) -> None:
        """Stop only the direct process and release the Job Object handle.

        When launched with ``kill_on_close=False`` (as ``usage_process.Command`` does),
        descendants that outlived the direct process keep running.
        """
        try:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=wait)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=wait)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        finally:
            self.close_job()

    def close_job(self) -> None:
        """Close the Job Object handle once, idempotently."""
        with self._lock:
            job = self._job_handle
            self._job_handle = None
        if _is_valid_handle(job) and self._win32_api is not None:
            self._win32_api.close_handle(job)


def launch_process(
    argv: Sequence[str],
    *,
    kill_on_close: bool = True,
    win32_api: Win32JobApi | None = None,
    process_api: Any | None = None,
    is_win32: bool | None = None,
    popen: Callable[..., subprocess.Popen] | None = None,
    **popen_kwargs: Any,
) -> LaunchedProcess:
    """Resolve and spawn a provider command, wrapping it in a Win32 Job Object on Windows.

    Parameters
    ----------
    argv:
        Logical command tokens (e.g. ``["codex", "exec", ...]``). Never mutated.
    kill_on_close:
        When ``True`` (the default for supervised workers), sets
        ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` so the kernel tears down the entire
        tree if the supervisor exits abnormally. Pass ``False`` for commands whose
        settled path must leave surviving descendants running.
    win32_api, process_api, is_win32, popen:
        Injectable boundaries enabling full Linux unit tests of the Win32 path.
    """
    use_win32 = _is_win32(is_win32)
    env = popen_kwargs.get("env")
    prepared = prepare_command_argv(argv, env=env, is_win32=use_win32)

    popen_fn = popen if popen is not None else subprocess.Popen
    if not use_win32:
        proc = popen_fn(prepared.args, **popen_kwargs)
        return LaunchedProcess(proc, prepared=prepared, kill_on_close=kill_on_close)

    api = _active_win32_job_api(win32_api)
    kwargs = dict(popen_kwargs)
    if prepared.executable is not None:
        kwargs.setdefault("executable", prepared.executable)
    # On Windows, close_fds=True raises ValueError when standard handles are redirected.
    if kwargs.get("close_fds") is True and any(
        kwargs.get(stream) is not None for stream in ("stdin", "stdout", "stderr")
    ):
        kwargs["close_fds"] = False

    base_flags = int(kwargs.get("creationflags", 0)) | CREATE_NEW_PROCESS_GROUP
    job: int | None = None
    suspended = False
    if api is not None:
        job = _create_job(api, kill_on_close=kill_on_close)
        if _is_valid_handle(job):
            base_flags |= CREATE_SUSPENDED
            suspended = True
    kwargs["creationflags"] = base_flags

    try:
        proc = popen_fn(prepared.args, **kwargs)
    except BaseException:
        if api is not None and _is_valid_handle(job):
            api.close_handle(job)
        raise

    assigned_job: int | None = None
    assign_exc: BaseException | None = None
    resumed = 0
    try:
        if api is not None and _is_valid_handle(job):
            proc_handle = api.open_process(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, proc.pid)
            owns_proc_handle = _is_valid_handle(proc_handle)
            if not owns_proc_handle:
                raw_handle = getattr(proc, "_handle", None)
                proc_handle = int(raw_handle) if _is_valid_handle(raw_handle) else None
            try:
                if _is_valid_handle(proc_handle) and api.assign_process_to_job_object(job, proc_handle):
                    assigned_job = job
                else:
                    api.close_handle(job)
            except BaseException as exc:
                assign_exc = exc
                api.close_handle(job)
                raise
            finally:
                if owns_proc_handle:
                    api.close_handle(proc_handle)
    finally:
        if api is not None and suspended:
            resumed = _resume_process_threads(api, proc.pid)
        if assign_exc is not None:
            with suppress(OSError):
                proc.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    with suppress(OSError, ValueError):
                        stream.close()

    if api is not None and suspended and resumed == 0 and proc.poll() is None:
        if _is_valid_handle(assigned_job):
            try:
                api.terminate_job_object(assigned_job, 1)
            finally:
                api.close_handle(assigned_job)
        with suppress(OSError):
            proc.kill()
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with suppress(OSError, ValueError):
                    stream.close()
        raise AgRouteError(
            f"command launch: failed to resume suspended Windows process {proc.pid}; terminated"
        )

    identity: dict | None = None
    if process_api is not None or sys.platform == "win32":
        from . import liveness

        identity = liveness.capture_process_identity(proc.pid, win32_api=process_api)

    return LaunchedProcess(
        proc,
        prepared=prepared,
        job_handle=assigned_job,
        kill_on_close=kill_on_close,
        identity=identity,
        win32_api=api,
        process_api=process_api,
    )


__all__ = [
    "CMD_MAX_CMDLINE_CHARS",
    "CREATE_NEW_PROCESS_GROUP",
    "CREATE_NO_WINDOW",
    "CREATE_SUSPENDED",
    "JOB_OBJECT_EXTENDED_LIMIT_INFORMATION",
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "MAX_CMDLINE_CHARS",
    "PROCESS_SET_QUOTA",
    "PROCESS_TERMINATE",
    "THREAD_SUSPEND_RESUME",
    "TH32CS_SNAPTHREAD",
    "LaunchedProcess",
    "PreparedCommand",
    "Win32JobApi",
    "launch_process",
    "prepare_command_argv",
    "resolve_executable",
    "terminate_win32_tree_fallback",
]
