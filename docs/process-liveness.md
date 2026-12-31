# Cross-platform process identity and liveness

The objective is to minimize false-alive verdicts, stolen parent ownership, and leaked OS
handles (`0` false-alive matches on exited handles or PID reuse, `0` leaked process or
snapshot handles, and bounded read-only inspection) across Linux, macOS, and native Windows
using only the Python standard library while keeping the serialized `{pid, start_token,
boot_id}` schema unchanged.

The design trades cross-privilege visibility and unverified fallback guesses for strict
**positive evidence** under minimal read-only handle access. On POSIX, `/proc/<pid>/stat`
is normally world-readable and orphaned children are reparented to PID `1` (`init`/`systemd`).
On Windows, an exited process whose parent still holds an open handle stays visible to
`OpenProcess`, orphaned processes retain the dead parent's numeric `th32ParentProcessID`
forever (making PID recycling along ancestor chains common), and protected or elevated
processes deny `OpenProcess` with `ERROR_ACCESS_DENIED` (`5`). Rather than guessing from a
bare PID or requesting invasive rights such as `PROCESS_VM_READ` (`0x0010`), `liveness.py`
requests only `PROCESS_QUERY_LIMITED_INFORMATION` (`0x1000`, plus `SYNCHRONIZE`
`0x00100000` when granted) and fails closed whenever identity, non-exit status, or parent
chronology cannot be proven.

The mechanism assumes that

1. a process's Windows `CreationTime` from `GetProcessTimes` (in `100`-nanosecond `FILETIME`
   ticks since `1601-01-01T00:00:00Z`) is positive and monotonically non-decreasing along any
   true parent-to-child chain ($\text{parent\_creation\_time} \le \text{child\_creation\_time}$),
2. the Windows kernel signals a process object (`WAIT_OBJECT_0 = 0`) and drops its active
   thread count (`cntThreads = 0`) upon termination even while another process holds a handle,
3. the bias-adjusted kernel boot timestamp (`BootTime - BootTimeBias` modulo $2^{64}$ from
   `NtQuerySystemInformation` class `3`) stays invariant across unprivileged processes during
   one boot and changes on reboot, and
4. every opened process or snapshot handle is non-inheritable and bounded (`CloseHandle` on
   exit, at most `64` ancestry hops, `131,072` snapshot entries, and `1,048,576` bytes for a
   cross-process command line).

## Process identity, boot token, and ABI layout

A **process identity** is the serialized dictionary `{"pid": int, "start_token": str | None,
"boot_id": str | None}`. A bare integer **PID** (process identifier) is only a slot number
that the OS reuses after exit; adding a monotonic creation token and boot token distinguishes
two processes that held the same number at different times.

- **`start_token` (`CreationTime` in `FILETIME` units).** On Windows, `GetProcessTimes`
  returns `CreationTime` as an unsigned `64`-bit integer counting $100$-nanosecond intervals
  since `1601-01-01T00:00:00Z` ($10^7$ ticks per second). For example, `2026-12-29T12:00:00Z`
  is `1,798,545,600` Unix seconds, which adds the epoch offset
  `116,444,736,000,000,000` ($11{,}644{,}473{,}600 \times 10^7$) to yield
  `"134430192000000000"`. Because `start_token` is all digits, existing chronological sorting
  (`int(start_token)`) in worker discovery ranks newer spawns first without extra fields, and
  `process_start_time` recovers Unix epoch seconds as:

  $$t_{\text{unix}} = \frac{\text{CreationTime} - 116{,}444{,}736{,}000{,}000{,}000}{10{,}000{,}000}$$

  Without subtracting `116,444,736,000,000,000`, `process_start_time` would place a `2026`
  process in the year `2395`. Calling `os.sysconf("SC_CLK_TCK")` on Windows fails with
  `AttributeError`, so Win32 entries bypass `/proc` tick arithmetic directly.

- **Repeatable `boot_id`.** Computing boot time as `GetSystemTimeAsFileTime() -
  GetTickCount64() * 10,000` in separate processes is **not repeatable**: `GetTickCount64`
  steps on the `15.625 ms` (`156,250`-tick) timer interrupt independently of wall-clock reads,
  shifting the difference across whole-second boundaries (`T` vs `T + 1`). Instead,
  `NtQuerySystemInformation` (`SystemTimeOfDayInformation = 3`, `48` bytes) reads the
  kernel's `BootTime` and `BootTimeBias` directly. Under a clock step $\Delta$, the kernel
  advances both `KeBootTime` and `KeBootTimeBias` by $\Delta$, leaving

  $$\text{raw\_boot} = (\text{BootTime} - \text{BootTimeBias}) \bmod 2^{64}$$

  invariant across processes on the same boot (`"win32-boot-134430186000000000"` for a boot
  `600` seconds before `2026-12-29T12:00:00Z`). On real Windows, if `NtQuerySystemInformation`
  is unavailable, `winreg` falls back to `(MachineGuid, PrefetchParameters\BootId)` only
  when `BootId` exists (never static `MachineGuid` alone, which survives reboots).

Every `ctypes` binding sets explicit `argtypes` and `restype` with `c_void_p` (`8` bytes on
x64, `4` bytes on x86) for `HANDLE` values so `64`-bit handles are never truncated to `32`-bit
`c_int`:

| Structure / API | Host ABI size | Key fields and bound |
| --- | --- | --- |
| `_FileTime` | `8` bytes | `dwLowDateTime` (`uint32`), `dwHighDateTime` (`uint32`) |
| `_SystemTimeOfDayInformation` | `48` bytes | `BootTime` (`int64`), `BootTimeBias` (`uint64`), `SleepTimeBias` (`uint64`) |
| `_UnicodeString` | `16` B (x64) / `8` B (x86) | `Length` (`uint16`), `Buffer` (`c_void_p`); payload capped at `1,048,576` B (`1 MiB`) |
| `_ProcessEntry32W` | `568` B (x64) / `560` B (x86) | `44` B prefix on x64 (`th32DefaultHeapID` `c_size_t` at `+16`) + `260` `WCHAR`s; snapshot capped at `131,072` entries |
| `QueryFullProcessImageNameW` | grows `512` to `32,768` chars | Breaks `MAX_PATH` (`260`) limit while avoiding unbounded allocation |

## Positive liveness and parent-chronology derivation

Start from the smallest case: a parent launches `1` child process `P` (`subprocess.Popen`),
which exits while the parent still holds its `HANDLE`. Even after termination, `OpenProcess`
succeeds on `P`, `GetProcessTimes` still returns `P`'s `CreationTime`, and if `P` exited with
status `259` (`STILL_ACTIVE`), `GetExitCodeProcess` also returns `259` (`STILL_ACTIVE`).
Checking only `OpenProcess` + `GetProcessTimes` + `GetExitCodeProcess != 259` therefore gives
a **false-alive** verdict on exit code `259`.

Two layered checks eliminate both defects:

1. **Primary check (`PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE = 0x00101000`).**
   `WaitForSingleObject(handle, 0)` tests kernel object signaling without blocking: a live
   process returns `WAIT_TIMEOUT` (`258`), while any terminated process returns
   `WAIT_OBJECT_0` (`0`) regardless of exit code (`0`, `1`, or `259`).
2. **Restricted-`SYNCHRONIZE` fallback (`0x1000` only).** If `OpenProcess` fails with
   `ERROR_ACCESS_DENIED` (`5`) when asking for `SYNCHRONIZE`, `liveness` retries with
   `PROCESS_QUERY_LIMITED_INFORMATION` alone, checks `GetExitCodeProcess == 259`, and when it
   equals `259` requires a `CreateToolhelp32Snapshot` entry for `pid` with `cntThreads > 0`.

For a parent walk along `(c_0, c_1, ..., c_k)` from child `c_0` (`os.getpid()` or `start_pid`)
through `th32ParentProcessID`:

- If any ancestor `c_i` is absent from the snapshot, exited, or inaccessible (`ERROR_ACCESS_DENIED`),
  the chain terminates before `c_i`.
- Because Windows does **not** reparent orphaned processes to PID `1`, an orphan `c` started at
  $t_c$ keeps its dead parent's numeric PID `p`. If Windows later reuses `p` for an unrelated
  process started at $t_p > t_c$, naive PPID walking jumps to that unrelated process. Requiring

  $$t_{\text{parent}} \le t_{\text{child}}$$

  at every hop rejects recycled parents in `discover_owner_process`,
  `discover_live_cli_worker_process`, `capture_cli_attach_process`, and
  `is_this_process_or_ancestor` (which checks the `cur == ancestor_pid` node itself too, not
  only intermediate hops).

## Worked scenarios and inactive cases

Each scenario below is reproduced by `tests/test_win32_liveness.py` against `agroute.liveness`:

| Scenario | Inputs and state | Observed decision |
| --- | --- | --- |
| Live self / child | `BootTime = 134430186000000000`, `CreationTime = 134430192000000000` | `capture_process_identity` returns `{"pid": P, "start_token": "134430192000000000", "boot_id": "win32-boot-134430186000000000"}`; `is_process_alive` and `is_same_process` return `True` |
| Clock step $\Delta = +3600\text{ s}$ | `BootTime` and `BootTimeBias` both `+36,000,000,000` | `raw_boot` stays `134430186000000000`; `boot_id` and `is_process_alive` stay unchanged |
| Child exits before `wait()` (`259`) | `Popen` handle held; `exit_code = 259`, `WaitForSingleObject -> 0` | `capture_process_identity -> None`; `is_process_alive -> False`; `is_same_process -> False` |
| PID reuse or reboot | Same `pid`, newer `CreationTime` or changed `BootTime` | `is_process_alive -> False`; `is_same_process -> False`; route transitions to `stale` |
| Inaccessible / missing PID | `OpenProcess -> ERROR_ACCESS_DENIED (5)` or `ERROR_INVALID_PARAMETER (87)` | `capture_process_identity -> None`; `agr plan --pid` and `agr attach` raise `AgRouteError`; chain stops before unproven parent |
| Recycled parent entry | Child `CreationTime = ...100`, parent PID reused at `...900 > ...100` | Walk stops (`900 > 100`); `discover_owner_process -> None` (if below transient); worker/attach ancestry checks return `False` |
| Unproven route owner | `discover_owner_process -> None` at `agr plan` | `owner_process` stays unset; `show_route` reports `owner_alive = None`, `route_status = "routed"` (not `stale`); `discover_live_cli_worker_process(owner_pid=None)` returns `None` |
| Windows wrapper & shim tree | `WindowsTerminal.exe` -> `pwsh.exe -NoLogo` -> `cmd.exe /d /s /c` -> `agr.exe` -> `python.exe agr-script.py` | Stops before `WindowsTerminal.exe`; skips `python agr-script`, `agr.exe`, `cmd /c`; binds interactive `pwsh.exe`; `node.exe ...\codex.js exec --model gpt-6.2-sol` binds `codex` worker |

The Win32 mechanism stays **inactive** when any of these holds:

- **Linux and macOS hosts (`sys.platform != "win32"`)** with no injected `win32_api` and
  `_WIN32_PROCESS_API is None`: `/proc` and `ps` paths run unchanged.
- **Explicit `proc_root` fixture calls** (when `win32_api is None` and `_WIN32_PROCESS_API is
  None`): synthetic `/proc` tests execute the `/proc` parser on every platform.
- **POSIX process entries**, even on a Windows test host: executable case folding,
  Windows path separators, executable/script suffix removal, JavaScript shim discovery,
  Python `agr` wrappers, and Windows shell/supervisor rules require the entry's
  `platform = "win32"`. A Linux child `tail -f codex.exe exec` is a file reader,
  not a Codex worker. POSIX worker matching retains its first-four-token limit;
  Windows matching inspects six tokens for shim prefixes. The existing POSIX
  supervisor-name comparison remains case-insensitive. POSIX worker lookup uses the
  adapter's literal executable name; process-name fallback removes leading dashes
  before trimming a parenthesized label. A POSIX parent PID matching the known owner
  is sufficient even when that parent's snapshot row is unreadable; Windows requires
  the ancestor row and identity checks. See
  `tests/test_owner_liveness_regressions.py` and `tests/test_win32_liveness.py`.
- **Legacy `owner_process = None`**: `is_process_alive(None)` returns `True` so pre-liveness
  route records stay valid.
- **PID-only identity (`start_token` missing or empty)**: `is_same_process` returns `False`
  and `exec_channel._other_runtime` refuses it rather than trusting an unverified PID.
- **Daemon agents (`--managed-daemon`, `app-server`, `remote-control serve`, `codex-code-mode`)**:
  ignored during Pass-1 host-binary selection and worker-CLI matching.
- **Missing or empty `owner_pid`**: `discover_live_cli_worker_process` returns `None` without
  taking a snapshot.

## Limits and safeguards

- **Cross-privilege `ERROR_ACCESS_DENIED`.** Without `SeDebugPrivilege` (never requested),
  `OpenProcess` fails on elevated, PPL/protected, kernel (`System` PID `4`), and other-user
  processes. Safeguard: minimal `PROCESS_QUERY_LIMITED_INFORMATION` access and fail-closed
  `None` / `False` instead of guessing from a snapshot-only PID. Worst case: a non-elevated
  tool launched by an elevated parent records `owner_process = None` and cannot auto-bind CLI
  workers under that elevated parent.
- **Cross-process command line availability and mutability.** `ProcessCommandLineInformation`
  (`60`) requires Windows 8.1+ and can be denied on restricted targets; a running process can
  also overwrite its own PEB command-line string after launch. Safeguards: allocation capped at
  `1,048,576` bytes (`_MAX_CMDLINE_BYTES`), self-relative `UNICODE_STRING` bounds check before
  decoding UTF-16LE, `QueryFullProcessImageNameW` (up to `32,768` chars) + `szExeFile`
  (`MAX_PATH = 260`) for binary identity, and fail-closed `argv = []` when unreadable (so no
  process is misclassified as a transient shell or CLI worker without positive `argv` proof).
- **Backward wall-clock jumps and sleep bias.** `GetProcessTimes` `CreationTime` reflects
  UTC system time at spawn. If an administrator or NTP steps system time backward between parent
  start and child start, $t_{\text{parent}} > t_{\text{child}}$ can falsely reject a true
  parent (failing safe to unproven rather than attaching the wrong owner). `BootTime -
  BootTimeBias` handles `KeSetSystemTime` adjustments, while sleep/hibernate transitions on some
  firmware configurations shift `BootTime` vs `SleepTimeBias`; in that case `boot_id`
  mismatch causes `is_process_alive` to report `False` (marking routes `stale` rather than
  leaking dead routes; late `howhard` observations still recover them).
- **Snapshot point-in-time races and bounds.** Between `CreateToolhelp32Snapshot` and
  `OpenProcess`, a short-lived process can exit or spawn. Safeguards: requiring both snapshot
  membership (`cntThreads > 0`) and live `OpenProcess` + `WaitForSingleObject` /
  `GetProcessTimes`, capping snapshot iteration at `131,072` entries and ancestor walks at `64`
  hops, and closing every handle unconditionally in `finally`.

Run `python -m pytest -ra tests/test_win32_liveness.py` to recompute every table entry and
verify both the injectable Win32 `ctypes` seam and the native Windows backend. The
[routing reference](reference.md#zero-ttl-process-liveness)
summarizes the caller-visible ownership contracts.
