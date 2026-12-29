# Cross-platform provider CLI launch and usage-probe supervision

The objective is to launch provider CLIs (`claude`, `codex`, `agy`) and supervise usage and
model probes reliably on native Windows (`sys.platform == "win32"`) using only the Python
standard library, while keeping Linux and macOS behavior unchanged, keeping logical worker
invocations (`build_cli_invocation`) stable, and maintaining zero leaked OS handles, zero
unintended shell execution, and zero false kills of recycled PIDs.

The design trades universal support for arbitrary Windows batch scripts against strict
argument-boundary safety and two distinct teardown contracts:

1. **Resolution without implicit current-directory lookup.** Bare provider names resolve across
   `PATH` and launchable `PATHEXT` extensions (`.com`, `.exe`, `.bat`, `.cmd`), skipping `.ps1`
   scripts that `CreateProcessW` cannot execute directly and never probing the current working
   directory unless `.` is explicitly on `PATH`.
2. **Direct execution over `cmd.exe` whenever possible.** Native executables (`.exe`, `.com`)
   and standard npm `.cmd` shims that only forward `%*` to `node <entry>.(js|cjs|mjs)` launch
   directly via `CreateProcessW` (`shell=False`), delivering spaces, Unicode, quotes, empty
   arguments, trailing backslashes, `%VAR%`, `!VAR!`, `&|<>^()`, and newlines verbatim up to
   `32,767` UTF-16 characters.
3. **Fail-closed `cmd.exe` wrapping for arbitrary shims.** Non-npm `.cmd`/`.bat` shims run
   under `%COMSPEC% /d /v:off /s /c` with a `8,191`-character cap, disabling AutoRun (`/d`) and
   delayed expansion (`/v:off`), quoting every argument, and refusing characters that
   `cmd.exe` cannot pass safely and losslessly (`\x00`, `\r`, `\n`, `"`, `%`, `!`).
4. **Two Job Object modes matching caller contracts.** Because Windows cannot clear
   `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (`0x00002000`) once applied to a Job Object,
   `agroute.process_launch.launch_process()` separates supervised workers
   (`kill_on_close=True`, exported for the worker supervisor) from usage probes
   (`kill_on_close=False`, preserving the settled-probe contract that stops only the direct
   leader while letting surviving descendants run).

## Executable resolution and shim classification

A **PATHEXT lookup** searches each `PATH` directory in order before advancing to the next
directory, trying launchable extensions in `PATHEXT` order (default `.COM;.EXE;.BAT;.CMD`).
Thus `PATH` precedence beats `PATHEXT` precedence: if `dir1` holds `claude.CMD` and `dir2`
holds `claude.exe`, `dir1\claude.CMD` wins with its exact on-disk casing; if `dir1` holds both
`claude.exe` and `claude.CMD`, `dir1\claude.exe` wins. Quoted `PATH` entries such as
`"C:\Program Files\Claude"` are stripped before probing, and directories named `codex.exe` are
ignored because only regular files match.

Trailing spaces (`0x20`) and dots (`0x2E`) are stripped before classifying a resolved path's
extension, matching Windows path normalization (CVE-2024-43402): `C:\bin\agy.cmd .` and
`C:\bin\agy.bat.` both classify as batch shims rather than native executables.

A **standard npm shim** is a regular `.cmd` file of at most `65,536` bytes matching one of
three narrow templates (modern npm `GOTO start` / `endLocal ... "%_prog%" "%dp0%\<entry>" %*`,
legacy npm `IF EXIST "%~dp0\node.exe"`, or minimal one-line `node "%~dp0\<entry>" %*`) where
`<entry>` ends in `.js`, `.cjs`, or `.mjs`, contains no `..` traversal, and exists on disk.
The unwrapper prefers a sibling `node.exe` beside the shim and otherwise resolves `node`
through the caller's `PATH`/`PATHEXT`. Any shim containing extra setup commands, custom flags,
or environment mutations stays on the `cmd.exe` path instead of being rewritten.

## Argument boundaries and numeric limits

The Win32 `CreateProcessW` API passes one command-line string rather than an `argv` vector.
Native executables parse it with MSVC `CommandLineToArgvW`, whereas `cmd.exe` applies its own
two-pass parser when invoking a batch file that forwards `%*`. That parser differential is
the root cause of BatBadBut (CVE-2024-24576).

| Path | Launcher | Command-line limit | Safe verbatim inputs | Fail-closed inputs |
| --- | --- | --- | --- | --- |
| POSIX | `subprocess.Popen(argv)` | OS `ARG_MAX` | All non-NUL bytes | `\x00` |
| Windows native (`.exe`, `.com`) | `CreateProcessW` via `Popen(list)` | `32,767` chars | Spaces, Unicode, `"`, `""`, trailing `\`, `%`, `!`, `&\|<>^()`, `\r`, `\n` | `\x00`, `> 32,767` chars |
| Windows npm `.cmd` shim | Unwrapped `[node.exe, entry.js, *args]` | `32,767` chars | Same as native | `\x00`, `> 32,767` chars |
| Windows arbitrary `.cmd`/`.bat` | `%COMSPEC% /d /v:off /s /c "..."` | `8,191` chars | Spaces, Unicode, `""`, trailing `\`, `&\|<>^()`, `;`, `,`, `=` | `\x00`, `\r`, `\n`, `"`, `%`, `!`, `> 8,191` chars |
| Windows `.ps1` | Not launched | — | — | Always refused with `AgRouteError` |

Example quoting for an arbitrary `.cmd` shim:

- Input empty string `""` encodes to `""` so positional argument boundaries do not collapse.
- Input `C:\dir with spaces\` doubles its single trailing backslash to `"C:\dir with spaces\\"`
  so `CommandLineToArgvW` decodes the trailing backslash literally instead of escaping the
  closing double quote.
- Input `a&b|c<d>e^f(g)` wraps as `"a&b|c<d>e^f(g)"`, neutralising `cmd.exe` separators on both
  the outer `/c` pass and the batch script's `%*` expansion.
- With `/s /c "<inner>"`, `cmd.exe` strips only the single outermost quote pair around
  `<inner>`, leaving every quoted argument intact; `launch_process` passes this raw string to
  `Popen(..., executable=comspec)` so Python does not run `list2cmdline` over it and corrupt
  the quotes.

`build_cli_invocation()` on `AgyAdapter`, `ClaudeAdapter`, and `CodexAdapter` always returns
logical commands (`["agy", ...]`, `["claude", ...]`, `["codex", ...]`). Resolution and shim
adaptation occur strictly at the launch boundary.

## Job Object containment and ABI layout

A **Win32 Job Object** is a kernel group handle that tracks a root process and every child
process it spawns. Processes assigned to a job automatically place their own descendants into
that job (unless breakaway flags are granted, which `agroute` never sets).

To prevent the **spawn-before-assign race** — where a fast child spawns a grandchild between
`CreateProcessW` and `AssignProcessToJobObject` — Windows launches pass
`CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED` (`0x00000200 | 0x00000004 = 0x00000204`), assign
the newly opened process handle (`PROCESS_SET_QUOTA | PROCESS_TERMINATE = 0x0101`) to the job,
close the temporary process handle, and then resume suspended thread(s) via
`CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD = 0x00000004)` + `OpenThread(0x0002)` +
`ResumeThread` inside a `finally` block (snapshot walk capped at `131,072` entries, at most
`8` resume attempts per thread).

All `ctypes` bindings declare explicit `argtypes` and `restype` with `c_void_p` (`8` bytes on
x64, `4` bytes on x86) for every `HANDLE`:

| Structure | x64 size | x86 size | Purpose |
| --- | --- | --- | --- |
| `_IoCounters` | `48` B | `48` B | Six `uint64` counters embedded in extended limit info |
| `_JobObjectBasicLimitInformation` | `64` B | `48` B | Holds `LimitFlags` (`0x00002000` for kill-on-close) |
| `_JobObjectExtendedLimitInformation` | `144` B | `112` B | Passed with class `9` to `SetInformationJobObject` |
| `_ThreadEntry32` | `28` B | `28` B | Thread enumeration entry for resuming suspended spawns |

Two lifecycle modes preserve caller contracts:

- **Supervised workers (`kill_on_close=True`, default).** Sets
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (`0x00002000`). If the supervisor exits abruptly
  without calling `terminate_tree()`, the Windows kernel closes the last job handle and
  terminates every process in the job.
- **Usage and model probes (`kill_on_close=False`).** Leaves `LimitFlags = 0`.
  - On **timeout, error, interrupt, or `Screen.close()`**, `LaunchedProcess.terminate_tree()`
    calls `TerminateJobObject(job, 1)` to kill the leader and all owned descendants
    (including those that started a new process group), then closes the job handle and reaps
    the leader. `usage_process.Command.read_after_end()` bounds post-kill pipe draining to
    `READ_AFTER_KILL_SECONDS = 0.5` seconds so a descriptor held outside the job never hangs;
    on exit, `Command.__exit__()` skips closing `stdout`/`stderr` if CPython's reader thread
    (`stdout_thread`/`stderr_thread`) is still alive so `BufferedReader.close()` cannot block
    waiting for pipe EOF.
  - On **successful answer (`cmd.settle()`)**, `stop_leader()` stops only the direct process
    and `close_job()` closes the job handle without `TerminateJobObject`. Because
    `KILL_ON_JOB_CLOSE` was never set, descendants the command intentionally left behind keep
    running — matching the POSIX contract in `usage_process.py`.

If resuming a `CREATE_SUSPENDED` child resumes zero threads while the child is still alive,
`launch_process` terminates the child (and its Job Object if assigned), closes any stdio
pipes and handles, and raises `AgRouteError` instead of leaving a suspended orphan.

If Job Object creation, `SetInformationJobObject`, or `AssignProcessToJobObject` fails (for
example under a restrictive outer job), `launch_process` closes the job handle immediately,
still resumes any suspended thread, and falls back to `terminate_win32_tree_fallback()`. That
fallback uses the upstream identity guarantee from {doc}`process-liveness`
(`liveness.is_same_process()` and monotonic `parent_creation_time <= child_creation_time`
ancestry) and rechecks `is_same_process()` both before and after `OpenProcess(PROCESS_TERMINATE)`
so a recycled PID is never terminated.

## Signals, encodings, and inactive paths

- **Signals.** Windows does not define `signal.SIGHUP`. `usage_process._TERMINATE_SIGNALS`
  builds the set dynamically from available attributes (`SIGTERM`, `SIGHUP`, `SIGBREAK`).
  Re-raising after cleanup uses `signal.raise_signal(signum)` on Windows instead of
  `os.kill(os.getpid(), signum)`, and default `SIGINT` pass-through calls
  `signal.default_int_handler(signum, frame)` to raise `KeyboardInterrupt` cleanly without
  broadcasting `CTRL_C_EVENT` across the console group.
- **Encoding and broken pipes.** `usage_process.run()` and `usage._probe_codex_app_server()`
  both specify `encoding="utf-8", errors="replace"` so Windows locale code pages (such as
  `cp1252`) never fail on non-ASCII output. Codex app-server stdin writes tolerate Windows
  `ERROR_NO_DATA` (`232`) and `ERROR_BROKEN_PIPE` (`109`) alongside `BrokenPipeError`.
- **Inactive paths.**
  - On Linux and macOS, `process_launch.resolve_executable()` delegates to `shutil.which()`,
    `prepare_command_argv()` returns `argv` unchanged, and `usage_process` uses its existing
    `/proc` stop-then-kill teardown and `pty` support.
  - On Windows, `AgyAdapter._probe_plan_report()` stays inactive (`os.name != "posix"`) and
    returns `None` without importing `pty`; `AgyAdapter.probe_usage()` still succeeds and
    reports quota windows without `detected_plan`.
  - `.ps1` scripts are skipped during `PATHEXT` search and refused if passed explicitly.

## Worked scenarios

1. **npm-installed `codex.cmd` carrying a multiline prompt with `%PATH%` and quotes.**
   `resolve_executable("codex")` locates `C:\Users\dev\AppData\Roaming\npm\codex.cmd`.
   `_unwrap_npm_cmd_shim()` matches the npm template, confirms `node_modules\@openai\codex\bin\codex.js`
   exists, finds `node.exe` on `PATH`, and launches `[node.exe, codex.js, "exec", ...]` directly
   with `shell=False`. Every character arrives verbatim without touching `cmd.exe`.
2. **Custom `agy.cmd` shim receiving spaces, Unicode, empty arg, and `&`.**
   The shim does not match an npm template, so `prepare_command_argv()` wraps it with
   `%COMSPEC% /d /v:off /s /c ""...\agy.cmd" "hello world" "café 日本語" "" "a&b""`.
   `cmd.exe` executes no injected command and delivers all four arguments intact. Passing `"`
   or `%PATH%` or `\n` raises `AgRouteError` instead of executing or corrupting input.
3. **Timed-out probe with detached grandchild holding stdout.**
   `usage_process.run()` launches with `kill_on_close=False` inside a Job Object. After
   `timeout`, `terminate_tree()` calls `TerminateJobObject(job, 1)`, terminating both leader
   and detached grandchild even if the grandchild called `CREATE_NEW_PROCESS_GROUP`. Pipe
   draining finishes within `READ_AFTER_KILL_SECONDS` (`0.5` s) and `TimeoutExpired` carries
   the partial UTF-8 output.
4. **Settled probe that leaves a background helper running.**
   `cmd.settle()` terminates only the leader and closes the job handle. Because `LimitFlags`
   is `0`, the background helper keeps running.
5. **Fallback teardown with PID recycling.**
   When no Job Object handle is held, `terminate_win32_tree_fallback()` finds descendants
   `{pid: 200, start_token: "1100"}` and `{pid: 300, start_token: "1200"}`. Before acting on
   PID `300`, `liveness.is_same_process()` sees live `start_token == "9999"` and skips it.

## Honest limits

- **Uncatchable parent termination during usage probes.** Because `usage_process.Command`
  uses `kill_on_close=False` to preserve the `settle()` contract (and Windows cannot clear
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` once set), killing `agr` itself with uncatchable
  `TerminateProcess` during a probe can leave descendants running — matching `SIGKILL` of
  `agr` on POSIX. Supervised workers launched with `kill_on_close=True` avoid this limit.
- **Arbitrary `.cmd`/`.bat` character limits.** Non-npm batch shims cannot safely and
  losslessly carry `\r`, `\n`, `"`, `%`, or `!` or lines longer than `8,191` chars through
  `cmd.exe`; those inputs fail closed with `AgRouteError`.
- **Nested Job Object restrictions.** If a host container denies Job Object creation or
  assignment, teardown degrades to the `liveness`-verified snapshot walk, which cannot catch
  a grandchild that exits its parent chain before enumeration finishes.
- **Antigravity plan tier on Windows.** Because `agy`'s status-line plan probe requires a
  POSIX PTY, `probe_plan_tier()` returns `None` on native Windows; quota readings still work.
- **Real Win32 execution in CI.** Linux runs exercise the full injectable `Win32JobApi`,
  resolution, shim, signal, and identity-fallback suite; real `CreateProcessW`, `cmd.exe`,
  and Job Object kernel behavior are verified on the `windows-latest` GitHub Actions job.
