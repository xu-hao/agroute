# Windows native-agent trackers and session hooks

The objective is to minimize false `owner_gone` verdicts (`0` unverified exits
when a Windows lock or handle observer is unavailable), unsafe reparse-point or
non-disk file reads (`0` symlink, junction, or pipe reads), and broken hook
command or Unicode rendering while keeping native-agent inspection read-only,
bounded, and stdlib-only across Linux, macOS, and native Windows.

The design trades immediate dead-owner detection on Windows for **positive
evidence** on session exit. On Linux, `/proc/locks`, `/proc/<pid>/fd`, and
`/proc/<pid>/fdinfo` let `agroute` observe another process's advisory `flock`
locks and open directory handles without acquiring a lock or touching the
provider process. Native Windows exposes no public unprivileged read-only
equivalent for either byte-range `LockFileEx` locks or another process's open
directory handles, and none of the three providers' Windows lock byte ranges,
sharing flags, or unlink-on-exit rules have been validated on a live Windows
host installation. Reporting `unknown` (`None`) rather than assuming an absent
observer means exit prevents live agents from being marked `owner_gone`.

This mechanism assumes that

1. provider JSON and SQLite artifacts (`conversation_summaries.db`,
   `state_<N>.sqlite`, `thread_history_<N>.sqlite`, `agent-<id>.meta.json`,
   `swarm/members.json`, and transcripts) remain readable read-only without
   changing provider locks or state,
2. Windows reparse points (both symbolic links and NTFS junctions,
   `IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003`) are untrusted below each tracker's
   state root and must be refused alongside non-disk handles
   (`FILE_TYPE_DISK = 0x0001`),
3. hook payloads delivered on standard input are UTF-8 JSON regardless of the
   console ANSI code page (such as `cp1252`), and
4. Windows Stop-reminder commands target PowerShell (`pwsh` and Windows
   PowerShell 5.1) while plugin hook manifests (`hooks.json`,
   `hooks/hooks.json`) invoke bare `agr hook ...` with no shell syntax.

## Windows evidence sources per tracker

| Tracker | Artifact | Windows source / path | Observer status |
| --- | --- | --- | --- |
| Antigravity (`native_agy.py`) | Conversation summaries | `%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db` (or `$AGROUTE_AGY_STATE_DIR`) | Active (read-only SQLite URI `?mode=ro`, reparse-point check, extended-prefix stripping) |
| Antigravity (`native_agy.py`) | Subagent & swarm state | `brain\<parent>\.system_generated\subagents\*.json`, `swarm\members.json` | Active (`iter_dir_nofollow` + `open_regular_file(..., follow_symlinks=False)`) |
| Antigravity (`native_agy.py`) | Transcript head & background tasks | `brain\<child>\.system_generated\logs\transcript.jsonl` | Active (component-wise `lstat` reparse refusal + `open_regular_file`, capped at `1 MiB` head and `16 MiB + 1` task scan) |
| Antigravity (`native_agy.py`) | Root presence lock | `presence\<root>.lock` | **Unavailable (`None` / unknown)** — Go backend uses platform locking (`LockFileEx` on Windows); byte range, sharing flags, and unlink-on-exit are unvalidated and Win32 has no `/proc/locks` |
| Claude Code (`native_claude.py`) | Subagent metadata & transcripts | `%USERPROFILE%\.claude\projects` (or `$CLAUDE_CONFIG_DIR`) | Active (`open_regular_file`, zero-inode cache guard for FAT32, incremental `4 KiB`-fingerprinted notification scan) |
| Claude Code (`native_claude.py`) | Task directory root | `%CLAUDE_CODE_TMPDIR%\claude` or `%TEMP%\claude` (never `claude-0`) | Resolved without `os.getuid()` |
| Claude Code (`native_claude.py`) | Open `tasks` directory handle | `<tasks_root>\<project>\<session>\tasks` | **Unavailable (`None` / unknown)** — Win32 has no `/proc/<pid>/fd` and no safe unprivileged handle enumeration API |
| Codex (`native_codex.py`) | Thread & turn SQLite stores | `%USERPROFILE%\.codex\state_<N>.sqlite`, `thread_history_<N>.sqlite` (or `$AGROUTE_CODEX_STATE_DIR` / `$CODEX_HOME`) | Active (zero-write SQLite reader via `file_boundary.pread_fd`, immediate Win32 handle close, sidecar reparse refusal) |
| Codex (`native_codex.py`) | Child rollout JSONL | Validated `rollout_path` inside `state_dir` | Active (case/slash/`\\?\`-normalized containment, reparse refusal, `open_regular_file`, bounded head/tail reads) |
| Codex (`native_codex.py`) | Writer lock | `thread-writer-locks\<child_id>.lock` | **Unavailable (`None` / unknown)** — Rust backend uses `LockFileEx`; exact byte range, sharing flags, and unlink-on-exit are unvalidated and Win32 has no `/proc/locks` |

## Replacing POSIX file, path, and hook assumptions

- **Anchored transcript reads without `dir_fd`.** On POSIX, `AgyNativeTracker`
  walks `brain/<id>/.system_generated/logs/transcript.jsonl` using
  `O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK` and `dir_fd`. Windows lacks those
  flags and `dir_fd`, so `_transcript_bytes_win32` validates each component
  with `os.lstat` and `is_reparse_point` before opening `transcript.jsonl` with
  `file_boundary.open_regular_file(..., follow_symlinks=False, expected_stat=st)`.
  That call verifies `GetFileType == FILE_TYPE_DISK`, non-directory and
  non-reparse attributes, and file-identity equality (`st_dev`/`st_ino` or
  Win32 `nFileIndex`). Missing, reparse, and non-disk entries return `b""`
  (no evidence); access or sharing errors (`EACCES`, `ERROR_SHARING_VIOLATION`)
  return `None` (unknown).
- **Missing lock files on Windows vs. POSIX.** `proc_locks.lock_held(path, None)`
  returns `False` when `path` is missing on POSIX because a vanished lock file
  proves the owning process exited. On Windows, neither `AgyNativeTracker` nor
  `CodexNativeTracker` calls `lock_held` when no lock observer is available:
  returning `None` prevents a missing or differently placed lock file from
  producing a false `owner_gone` event. Passing an explicit `proc_root`
  preserves the Linux observer seam for tests.
- **Repository attribution and extended prefixes.** `_safe_file_within`,
  `_rollout_stamp`, `_RealPaths.inside`, and hook repository deduplication
  (`_own_repository_entries`, `_candidate_repositories`, `_owning_repositories`,
  `_record_claude_agent_events`, `_repo_config_for`, and
  `_append_records_by_state_root`) normalize drive-letter case, `/` vs `\`
  separators, and `\\?\` / `\\?\UNC\` extended prefixes via `file_boundary` so
  a single repository never splits into two stores or loses Codex `cwd`
  attribution. `_sqlite_ro_uri` and `_sqlite_uri` strip standard extended
  prefixes before calling `Path.as_uri()`.
- **Hook stdin, env file, and PowerShell rendering.**
  - `cli.py` reconfigures `sys.stdin` with `encoding="utf-8",
    errors="surrogateescape"` on Windows before reading hook JSON, preventing
    `cp1252` mojibake on Unicode paths even when `PYTHONUTF8=0`. It also skips
    the `os.execv` UTF-8 restart on Windows so stdin/stdout pipes never detach.
  - `hooks._handle_session_start` opens `CLAUDE_ENV_FILE` with `newline="\n"` so
    Windows writes `LF` rather than `CRLF`; a trailing `\r` would corrupt
    `AGROUTE_SESSION_ID` when Bash sources the file.
  - On Windows, `_finished_command` and `_stop_reminder` emit PowerShell
    commands compatible with both Windows PowerShell 5.1 and `pwsh`:
    `Push-Location -LiteralPath '<dir>' -ErrorAction Stop; try { ... } finally { Pop-Location }`
    (avoiding wildcard expansion on `[` and `]` and short-circuiting if `<dir>`
    is missing or inaccessible) and
    `; if ($LASTEXITCODE -eq 0) { ... }` (avoiding `&&`, which PowerShell 5.1
    rejects). Normal printable arguments use single quotes with `''` escaping;
    control characters (`< 0x20`, `0x7F`), PowerShell typographic single and
    double quote delimiters (`\u2018`–`\u201b`, `\u201c`–`\u201f`), and Unicode
    line separators (`\u0085`, `\u2028`, `\u2029`) switch to double quotes with
    `` ` ``, `"`, and `$` escaped and `$([char]0xNNNN)` substitutions.
  - Windows route-creation detection (`_WIN_AGR_BIN_RE`, `_WIN_AGR_EXEC_RE`)
    recognizes `\` separators, `.exe`/`.cmd`/`.bat` suffixes, quoted binaries,
    and case-insensitive executable names.
  - Plugin manifests (`hooks.json`, `hooks/hooks.json`) remain unchanged bare
    `agr hook ...` invocations containing no shell syntax.

## Worked scenarios

| Scenario | Observable result on Windows | Why |
| --- | --- | --- |
| Antigravity active row, missing `presence\<root>.lock` | No event (`unknown`); `scan_live` returns `None` | Lock observer is unavailable; must **not** emit `owner_gone` |
| Antigravity `killed = 1` or `swarm/members.json` `killed = true` | `ended` / `killed` | Explicit kill evidence does not depend on presence locks |
| Antigravity `IDLE` row, `not_fully_idle = 0`, no open task | `ended` / `completed`, no `resumable` field | Completed state is deterministic; resumability needs a live lock proof |
| Claude active `agent-<id>.meta.json` (no `finished`, no notification) | `started` only; `scan_live` returns `None` | No `/proc/<pid>/fd` observer; must **not** emit `owner_gone` |
| Claude `finished: true` or runtime `task-notification` | `started` + `ended` (`completed`/`killed`/`failed`) | Deterministic artifact/transcript evidence |
| Codex non-archived `inProgress` turn, missing writer lock | No event (`unknown`); `scan_live` returns `None` | Lock observer is unavailable; must **not** emit `owner_gone` |
| Codex `completed`, `interrupted`, `failed`, or `archived = 1` turn | Deterministic `ended` event | Turn/archive state does not depend on writer locks |
| NTFS junction at `logs\`, `subagents\`, `sessions\`, or `-wal` sidecar | Empty read / `None` (refused) | `is_reparse_point` rejects `IO_REPARSE_TAG_MOUNT_POINT` |
| `PYTHONUTF8=0` hook JSON containing `Bob’s “Demo” [café-日本語-αβ] $x` | Exact UTF-8 path discovered from `payload["cwd"]`/`workspacePaths` (outside `cwd`, no `--state-dir`/`--config`); valid `pwsh` and `powershell.exe` Stop command | `cli.py` forces UTF-8 stdin and `_ps_quote` escapes all PowerShell delimiters |
| Cold start (empty/missing state dir or DB) | `[]` (no events), hooks fail open (`{}`) | No fabricated state |

## Honest limits and safeguards

- **No unprivileged Win32 lock or handle table.** Active Antigravity rows,
  active Claude subagents without a finish record, and non-archived open Codex
  turns stay `unknown` / `started` until an explicit kill, completion,
  archive, hook event, or `session-end` hook arrives. Safeguard: explicit hook
  transitions and `session-end` still close routes cleanly, and returning
  `None` prevents false `owner_gone` exits.
- **Unvalidated provider lock contracts.** Even if a future Windows tool
  exposes lock ownership, provider byte offsets, share flags, and unlink rules
  must be measured against live Windows builds before enabling an observer.
- **FAT32 zero inodes.** When `st_dev == 0` and `st_ino == 0`,
  `ClaudeNativeTracker` passes `None` as the cache key so distinct transcripts
  never collide, trading away route-token memoization on FAT32.
- **`CLAUDE_ENV_FILE` format.** Claude Code sources `CLAUDE_ENV_FILE` with
  Bash even on Windows, so `session-start` writes POSIX `export` lines with
  `LF` endings rather than PowerShell syntax.
- **CLI hook installation requirement.** `hooks.json` and `hooks/hooks.json`
  rely on `agr` (`agr.exe` on Windows) being on `PATH`; no tool-specific
  `PowerShell` matcher is added until host hook payloads are observed.
- **Cross-agent CLI command matching.** Windows `.exe`/`.cmd` matching inside
  `Adapter.matches_cli_command` belongs to the launcher boundary rather than
  `hooks.py`.

## Verification

Run the focused cross-platform suite (injectable Win32 seam on Linux, real
NTFS junctions, WAL SQLite, UTF-8 hook subprocesses, and `pwsh` execution on
`windows-latest`):

```text
python -m pytest tests/test_win32_native_and_hooks.py
```
