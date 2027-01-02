# Changelog

## Unreleased

- **Redesign Credit History view and Braille graph in `agr tui` (#477).** Credit History now
  uses the shared `frame.py` editorial light shell (inverted `.subject` bar, `#ffffff` canvas,
  `── SELECTED READING` `.detail-rule`, `#detail-pane`, `.status` strip, and view-scoped native
  `Footer` keeping `a agent` and `l limit` visible across 48–120 columns). `credit_graph.py`
  renders `2×4` Unicode Braille curves under a dotted ceiling (`┄`) with cursor `●`, a
  window-aligned `Burn` row (omitted cleanly when local token counts are unavailable), vertical
  boundary hairlines (`┊`) connecting down to bracket-free X-axis event ticks (`E HH:MM`,
  `R HH:MM`, `P HH:MM`), and a full-width, width-adaptive week-snapped per-day overview scrubber
  (`1w`, `2w`, `3w`, …, raw `< 7d` fallback, or `All`) with aligned `$/day` minimap (`$X/d`
  peak in the left gutter), `◀`/`▶` overflow indicators, `[` / `]` overview paging, and
  `←/→` / `PgUp/PgDn` / `Home/End` auto-follow.
- The shared skill now directs Codex to try the planned native launch with
  `reasoning_effort` even when the tool listing omits it, and to verify the launch
  outcome before using CLI fallback (#482).
- **Detect counter-only early resets and suppress idle sliding reset noise (#475).**
  Credit history now splits the period, emits an `early reset` (`E`) marker, and
  breaks the remaining-credit trace instead of drawing a gradual upward ramp when
  `used_pct` resets before `reset_at` without `reset_at` moving (a drop of at least
  50 percentage points, or from at least 25% used back to 5% or less), while
  preserving genuine minor counter retractions in place and keeping pre- and
  post-reset periods independent in baseline comparisons. Sliding `reset_at`
  updates while a window remains idle at 0% used (including across multi-window
  idle spans and when `reset_at` anchors forward on first positive usage) no
  longer emit spurious `E` events.
- **Compress unchanged transcript readings in quota history (#474).** Transcript
  backfill now run-length compresses consecutive unchanged readings in the same series
  while preserving live reconciliation and 60-second reset jitter tolerance. The
  history store adds a `(first_measured_at, id)` index automatically on write open,
  and `agroute.quota_history.compact_quota_history(config)` compacts existing
  unchanged transcript backfill runs safely. `read_usage_history()` reads epoch
  timestamps directly without ISO-8601 round-tripping and reports progress during
  large loads.
- **Show agent and limit filter keys in the TUI bottom bar (#476).** `agr tui` now
  shows `a agent` and `l limit` in the credit history key bar across both graph and log
  views (including compact widths), and prioritizes `a agent` alongside concise key
  labels in the main routes/quotas footer so `a` stays visible at 80–120 columns while
  keeping `l` scoped to credit history.

## 0.23.0 — 2027-01-01

- **OpenHands CLI workers (#470).** Opt into DeepSeek on Fireworks with a rolling
  USD limit, task reservations and token-based settlement. Credits graphs show
  estimated available dollars as individual charges expire.

## 0.22.0 — 2027-01-01

- **Credit history stays responsive on dense series (#466).** Press `c` in
  `agr tui` to open the latest day. Use `+` and `-` to zoom from six hours
  to all history, Page Up and Page Down to pan and End for the latest
  reading. The overview tracks the visible window and the reading number
  changes even when several observations share a cell.

## 0.21.1 — 2026-12-31

- **The Stop hook no longer reminds about workers that still run (#462).** At the end of a
  turn it leaves out each route whose recorded worker process is verifiably alive, on every
  host. If no other route is open, the turn ends without a reminder. A route is still listed
  when its worker has ended without an outcome or when agroute cannot tell whether it lives.
  For a native plan that `agr exec` ran, the reminder now says so and no longer says "never
  launched". Nothing else changes from 0.21.0, and the state formats are the same.

## 0.21.0 — 2026-12-31

Press `c` in `agr tui` to graph saved credit readings and compare priced intervals.
Native Windows support covers PowerShell installation, routing, CLI workers, and session
hooks without WSL. It requires `howhard` 7.4.0 or later. Provider liveness stays unknown
where Windows lock and handle evidence is unavailable, and non-npm `.cmd` and `.bat`
shims restrict some arguments. See the [Windows support limits](https://agroute.readthedocs.io/en/latest/reference.html#supported-limits-on-native-windows).

On Linux, 0.20.0 and 0.21.0 can alternate or run concurrently against the same
state without a format migration. Both versions use the same file locks and Unix
socket protocol. These details differ in 0.21.0 on Linux and macOS:

- An empty `AGROUTE_STATE_DIR` is treated as unset.
- An established project reuses its identity lock read-only if opening it for writing is
  denied. If that lock does not exist and cannot be created, it uses `project.lock` in the
  state directory, as it already did for a read-only Git directory.
- `agr exec` tries again to save the worker's session after a failed save, up to three times
  while output arrives and once at its end.
- If a state file cannot be written and the removal of the temporary file fails too, the
  first error is reported.

- **End-to-end native Windows packaging, PowerShell workflow verification, and documentation (#444).**
  Added the `Operating System :: Microsoft :: Windows` classifier to `pyproject.toml`, made
  `scripts/verify-wheel.py` portable on native Windows (`Scripts\python.exe` /
  `Scripts\agr.exe`, isolated `USERPROFILE`/`APPDATA`/`LOCALAPPDATA`/`TEMP`, `.cmd` provider
  shims, and deterministic SQLite connection closure without weakening POSIX archive checks),
  and added offline plugin manifest, marketplace, skill, and portable-hook validation to
  `scripts/check-plugins.py` (`--offline`, wired into both `scripts/check` on Linux and the
  `windows-latest` CI job, with Windows `.cmd`/`.bat` support for native validator calls).
  Added `scripts/e2e-win32-installed.ps1` and `tests/test_win32_e2e_and_packaging.py` to
  exercise the installed `agr.exe` wheel end-to-end in isolated state across `agr usage`,
  `candidates`, `plan`, `exec`, `send` (live Win32 Named Pipe and detached `--resume`),
  `close` (with supported `howhard` observation receipts), `list`, `show`, and all session
  hooks on `windows-latest` alongside Sphinx `-W` builds. Windows `.exe`/`.cmd`/`.bat`
  adapter recognition and Job Object handle cleanup in `routes.py`, with the POSIX-only
  `XDG_RUNTIME_DIR` fallback in `exec_channel.py` kept off Windows. Updated `README.md`,
  `docs/quickstart.md`, `docs/contributing.md`, `docs/skills.md`, and `docs/reference.md`
  with Windows PowerShell install instructions, verification evidence, and supported limits.
- Support `agr exec`, `agr send`, `agr interrupt`, and `--resume` on native Windows using `process_launch.launch_process`, Win32 pipe readiness (`PeekNamedPipe`), and a private owner-verified Named Pipe control endpoint. The first failed session save warns immediately and only once; three event-driven retries spaced by 1, 5 and 30 seconds and a final EOF attempt can recover it. State-file replacement and removal tolerate WinError 5 or 32 with a shared 985 ms retry-sleep allowance per lock hold; ordinary work and nested-lock waits do not spend it. The original error survives even if immediate temporary-file cleanup also fails (#457). A busy control name is reported as a timeout rather than as an ended worker, and `agr send` reports the message to a resumed `agr exec` as not confirmed when its last readiness ping ends with an error, for example a timeout (#460).
- **Windows native-agent trackers and session hook handling (#443).**
  `AgyNativeTracker`, `ClaudeNativeTracker`, and `CodexNativeTracker` now run
  read-only on native Windows without POSIX `dir_fd`/`O_DIRECTORY`/`O_NOFOLLOW`,
  `/proc`, or `os.getuid()` assumptions: reads refuse NTFS junctions and non-disk
  handles through `file_boundary`, preserve repository attribution across
  drive-letter case, slash direction, and `\\?\` extended prefixes, resolve
  Claude's Windows task root under `CLAUDE_CODE_TMPDIR` / `%TEMP%`, and keep
  unvalidated Windows lock/handle observers `unknown` (`None`) instead of
  emitting false `owner_gone` verdicts while still reporting explicit kills,
  completions, and archives. `agr hook` now forces UTF-8 `stdin` on Windows,
  writes `LF`-only `CLAUDE_ENV_FILE` exports, recognizes `agr.exe`/`agr.cmd`
  route-creation commands, deduplicates Windows repository paths, and renders
  PowerShell-safe Stop-reminder commands (written for PowerShell 5.1 and
  `pwsh`; only `pwsh` is tested). GitHub Actions runs native Windows tracker, junction, WAL SQLite,
  hook subprocess, and `pwsh` checks on `windows-latest`.

- **Native Windows provider CLI launcher and usage-probe supervision (#441).** Added
  stdlib-only `agroute.process_launch` providing Windows `PATH`/`PATHEXT` executable
  resolution (without implicit CWD lookup or `.ps1` auto-launch), direct `node.exe`
  unwrapping for standard npm `.cmd` shims, fail-closed `cmd.exe /d /v:off /s /c`
  quoting for arbitrary `.cmd`/`.bat` shims (rejecting `\x00`, `\r`, `\n`, `"`, `%`,
  `!`, and lines over `8,191` chars), and suspended-launch Win32 Job Object containment
  (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` for supervised workers, `kill_on_close=False`
  with `TerminateJobObject` on timeout/interrupt for usage probes so settled probes
  preserve surviving descendants). Wired Windows resolution into `adapters.py`,
  `discovery.py`, `usage.py`, and `usage_process.py`; fixed Windows `SIGHUP` absence,
  `SIGINT` pass-through, UTF-8 pipe encoding and `ERROR_NO_DATA` handling in the Codex
  app-server probe, and added native Win32 behavioral tests on `windows-latest` while
  keeping POSIX behavior and logical `build_cli_invocation` formats unchanged.

- **Native Windows process identity, liveness, and ancestry (#439).** Process
  identity, liveness, owner discovery, attach classification, and CLI worker discovery
  in `agroute.liveness` now support native Windows via stdlib `ctypes` (`OpenProcess`
  with read-only `PROCESS_QUERY_LIMITED_INFORMATION`, `GetProcessTimes`,
  `WaitForSingleObject`/`GetExitCodeProcess`, `CreateToolhelp32Snapshot`,
  `QueryFullProcessImageNameW`, `NtQueryInformationProcess`, and bias-adjusted kernel
  `BootTime`), preserving the `{pid, start_token, boot_id}` schema and Linux/macOS
  behavior, with executable normalization scoped to each process entry. Ancestry walks enforce monotonic parent creation times to reject recycled
  parent PIDs, handle Windows executables/shims/shells (`cmd.exe /c`, `pwsh.exe`,
  `.exe`/`.cmd`/`.bat`/`.ps1`, `node.exe ...\codex.js`), fail closed on exited or
  inaccessible processes, and run real native Win32 tests in the `windows-latest`
  CI job alongside an injectable Linux seam.

- **Windows user-data roots and file/trust security boundary (#440).** On Windows,
  user configuration and approvals now resolve under `%APPDATA%\agroute` (falling
  back to `<home>\AppData\Roaming\agroute`) while the shared spool and local data
  resolve under `%LOCALAPPDATA%\agroute` (falling back to `<home>\AppData\Local\agroute`),
  preserving explicit overrides, repository and linked-worktree identity, and
  case/prefix-safe path comparisons. A new stdlib-only `agroute.file_boundary`
  layer provides Win32 `ctypes` security-descriptor ownership and DACL checks,
  protected owner-only DACL hardening on private atomic writes, opened-handle type
  and reparse-point validation, real NTFS ACL access probes, portable positional
  reads for SQLite database and sidecar files, and no-follow directory traversal
  for `trust.py`, `files.py`, `state.py`, `source_reads.py`, and `token_ledger.py`.
  GitHub Actions runs the native Windows roots and security tests on `windows-latest`.

- **Native Windows file locks and Windows lock CI (#438).** State, identity, spool,
  and usage-probe lock acquisition now goes through a cross-platform API in
  `agroute.proc_locks` backed by POSIX `flock` on Linux and macOS and stdlib `ctypes`
  `LockFileEx`/`UnlockFileEx` on Windows. On Windows, locks guard a 1-byte sentinel at
  `0x40000000` (`1 GiB`) so waiting processes can still read the bounded `64 KiB`
  usage-probe result record while another process holds the lock, read-only project
  metadata locks remain usable, regular-file and link checks stay enforced, and
  ordinary contention (`ERROR_LOCK_VIOLATION`) is kept separate from access and I/O
  failures. GitHub Actions now runs the native Windows lock tests on `windows-latest`.

- **Graph credit history in `agr tui` (#436).** Press `c` to compare remaining
  credit, daily work and quota used per USD 10. Inspect readings with ←/→,
  press `End` for the latest reading or `Enter` to switch to the log and back.
  Gaps in the dollar traces show where an interval could not be priced.

## 0.20.0 — 2026-12-29

- **Inspect credit history in `agr tui` (#419).** Press `c` to compare periods,
  filter by agent and limit, and scroll the evidence with ←/→.
  The pickers and help use black text on white. An underline marks the selected option.
  Quotas mark the latest measured increases and decreases.

- **Compare measured work per subscription window (#418).** `agr usage history`
  shows local work at list prices, its rounding range and changes from comparable
  periods. It lists plan changes, missing windows and early resets. A returning
  window counts only once per reported reset in comparisons. Antigravity table labels
  and their matching bucket IDs share a history. The report
  supports `--agent`, `--window 5h|7d` and `--json`. It leaves routing, budgets
  and credit calibration unchanged.

- **Credit calibration includes work outside `agr` (#420).** Explicit usage updates
  compare the change in an account's quota with the list price of all local Claude
  Code or Codex work in the interval. Each update scans only the selected agent's
  transcripts. Concurrent explicit updates in one project coordinate database
  writes to preserve quota history. Incomplete coverage and unsupported agents
  leave earlier estimates intact. Routing starts no token scans.

- **Local token counts survive transcript deletion (#417).** While `agr tui` is open,
  a background scan counts Claude Code and Codex work in ten-minute slices, including
  work outside `agr`. It resumes from saved offsets, reports unread lines and imports
  earlier Codex quota readings with each window’s own timestamp, including
  readings on turn and session context lines. A longer
  transcript corrects provisional counts from a fork even when a reset shares
  a timestamp with the previous total. Restored counts keep model, speed and
  tier labels from deleted forks. A detected shrink restarts the file
  even when it is temporarily empty. Late Codex responses split
  previously inferred counts even across one conflicting reading. Concurrent
  scans preserve unread lines. Skipped links
  and damaged labels or containers mark coverage incomplete. A damaged counter
  leaves independent counts on the same line intact. Archived copies retain
  the original quota window even when later readings change the available windows.
  Claude fragments with zero tokens preserve the time and labels of a later
  count without extending measured coverage on their own.
  Antigravity remains unmeasured.
- **Codex gets a chance to renew an expired login (#421).** The quota check asks
  the same app server once more, keeps plan updates and recommends `codex login`
  if the token stays expired. The next successful check clears the login warning.
  Other server errors now show a safe reason.

- **`agr exec` counts all requests in a Codex turn (#423).** Since #195 the app-server
  channel reported just the last request. Multi-request turns recorded from those streams
  cost more than their recorded usage suggests. Earlier howhard measurements stay unchanged,
  and credit limits learned from them can remain too low. The fix applies to new streams.

## 0.19.0 — 2026-12-28

- **`agr` keeps a history of subscription limits (#416).** Changes to a reading, its reset time,
  its window, its rejection status, or the plan stay in a small local store with readable provider
  names. Repeated counters and status events update their own timestamps in either order,
  and manual changes are marked separately. Codex account refusals and allowances have their own
  timestamps, and a complete quota check records pools that disappear or return. Codex, Claude
  and Antigravity pools keep their distinct names even when they share a routing key.
  Antigravity tables and status lines share readings across known group names and bucket IDs.
  Equivalent fractions and percentages share a reading despite rounding noise.
- **Codex can route again after a switch to weekly-only limits (#424).** An explicit
  weekly-only account response now retires the old five-hour reading, including
  when a session log supplies it again after a refresh.

## 0.18.1 — 2026-12-26

- **Agents started outside `agr` have their own numbers (#411).** The top line of `agr tui` counted them as
  working and waiting, so a few open Antigravity sessions could show hundreds of waiting agents. The main
  numbers and the list now show only the agents that `agr` planned, and `outside agr: 0 working · 276 waiting`
  follows when there are others. Open them with `s` or `S`. `agr list` prints one such line, not one for each agent.

## 0.18.0 — 2026-12-26

- **Each login keeps its own reserved credit (#407).** With two logins of one agent in one project, a plan's
  reserved credit now counts only for that login, and a new reading or `agr usage clear` of another login leaves it in place.
- **An agent of Claude Code keeps its route when the session is elsewhere (#401).** An agent that had ended and
  got more work while its session was in another repository still read `finished`. Its route now reads
  `working`.
- **Each login has its own usage limits (#378).** With two logins of one agent (another `CLAUDE_CONFIG_DIR` or
  `CODEX_HOME`), `agr` mixed their limits, and the numbers of one login decided for the other. Each login now
  keeps its own numbers, and `agr usage show` marks a login that is not the default one (`login_key`).
- **An agent that only its launch links to a route counts on that route (#396).** `agr` listed such an agent
  as started outside agr, while its route showed `unknown`. The route now shows whether the agent works,
  waits or has ended, and the agent is counted once.
- **`agr` no longer drops its own locks (#398).** When `agr tui` and other commands with several threads
  checked whether a store had changed, they could lose the lock of a write in progress. A second program
  could then write at the same time and damage the store. The check now leaves the lock in place.
- **Antigravity agents keep their right state after an end or a kill (#399).** A finished agent could read
  `working` again when the report of its start came late, a kill ended routes whose agent had never
  started, and the route of a killed agent could stay open when it named no session. All three now
  show what really happened.
- **Fast lists of large route stores (#365).** With 3,000 routes the first `agr list --all` took about three
  minutes and each later one about half a minute; both now take about three seconds, with the same output.
  Several `agr list` and `agr tui` at once no longer stop each other with `database is locked`: reading writes
  only when there is something new to store.
- **Each Antigravity agent counts on the right route (#385).** An agent started without a route token was
  listed as started outside agr while its route stayed `planned`, and an agent could end up on a cancelled
  or graded route or on one of another session. A launch now belongs to one route or, when none fits, is
  listed as started outside agr, and a launch that failed is not counted.
- **Whole columns in `agr tui` on narrow screens (#382).** At 80 columns `agr tui` cut column names,
  effort names and ages, and the quotas view lost its right side. Every column that is shown is now
  whole: model names and labels get shorter, ages use one unit (`10m`, `23h`, `364d`), and less
  important columns are left out. The detail pane and `Enter` still show everything.
- **Closing one Codex agent ends only that agent (#374).** When Codex closed one of several agents of a
  route, `agr` could stop counting the others as working, or end a different route. Now the route
  stays open while another of its agents works, and an agent of another session is left alone.
- **The last correction of a grade counts (#381).** When a grade was corrected twice, `agr` showed the
  first correction. Now the last one counts for the grade, tokens, seconds and cost in `agr list`,
  `agr show`, `agr tui` and the calibration.
- **One state for every agent, and a states screen (#353).** Every route that `agr` planned now has exactly
  one of 19 states, such as `working`, `finished`, `clean`, `abandoned` or `expired`, and is counted once.
  Records that contradict each other read `conflict` and are counted apart.
  - The top line of `agr tui` shows `working · waiting · finished · exited`, then `failed`, `killed`,
    `unknown` and `! check records` when there are any. `S` opens a screen with every state, its count and
    its meaning. The reference has a diagram of all states ("Agent states").
  - `agr list` and `agr tui` show a `STATE` column in place of `ROUTE`. Agents started outside agr are
    listed while they work or wait. The **Working** filter replaces **Active agents**.
  - `agr list --state` with the name of a state selects by that state, so a graded agent that works again is
    listed under `working`. `running`, `ended`, `done` and `routed` still work, but can select other routes
    than before. `agr list --json` adds `state`, `end_not_recorded`, `state_counts` and
    `waiting_unrouted_agents`.
  - An agent no longer counts as running when its session is gone or its end is recorded, and one that still
    runs is no longer shown as ended because of a close, a grade, a second launch or another agent command.
- **No state or outcome word is cut in 80 columns (#367).** `agr list` cut `cancelled` to `cancelle`
  and `agr tui` cut `interrupted!` to `interru…`; both now show every word whole with its mark.
- **Wait after a failed automatic usage check in `agr tui` (#362).**
  After an automatic check fails, `agr tui` waits 60 seconds, then twice as long for each further failure in a row,
  up to 30 minutes, instead of retrying every minute. A success or a change of login ends the wait, and `P`,
  `agr candidates`, `agr plan` and `agr usage probe` check at once. The quotas view (`u`) shows when the next
  automatic check is due. A login that has expired is still checked every minute.
- **End a usage check when `agr tui` closes or agr is told to stop (#375).** Closing the screen (`q`,
  Ctrl-Q or an error) ends the usage check that it started, with the programs of that check, and
  stores no failure for it. SIGTERM and SIGHUP do the same for every `agr` command, and so does a
  Ctrl-C while the check is just starting. Before, the check went on in the background until
  its time limit. A program that has detached itself from the check keeps running, and nothing can be
  ended after SIGKILL.
- **Share one usage check across concurrent `agr` processes (#361).**
  Concurrent `agr` commands for the same agent, login, and project now share one usage check and
  reuse its final result or failure reason.
  After waiting longer than two seconds, `agr` prints one short line on stderr (never on stdout,
  and not from hooks or `agr tui`).
  If the other command is killed, hangs past the wait limit, or no lock file can be used, the
  waiter checks for itself, and explicit `agr usage probe` always runs a new check after any
  in-flight one finishes.
  `agr tui` now counts its 60-second automatic check interval from the end of the last check so
  a slow check cannot starve waiting commands.
- **Start a hanging or failing `agy models` once per command, not up to four times (#388).**
  `agr models --refresh` waited 60 seconds for a hanging `agy models`, and `agr candidates`,
  `agr plan` and `agr inventory` 30 seconds; now each waits 15 seconds at most. A failed answer is
  remembered for 60 seconds in memory only, so the next command tries again.
- **Do not refuse a route store whose journal disappears while agr checks it (#386).**
  A command could stop with "routes.sqlite3-journal is not a regular file" when another agr command
  finished a write at the same moment. agr now looks at each file of the store once.
- **End the programs that a timed-out `agy models` command started (#376).**
  When `agy models` runs past its 15 seconds or agr is interrupted, agr ends it together with every
  program that it started, as it does for usage checks.
- **End the programs that a timed-out usage check started (#359).** A usage command (the built-in
  codex, Antigravity and Claude probes, the Claude login checks, and a custom `usage_probe_cmd`) runs in
  agr's own process group and session with agr's stdin and terminal, as before. When it runs past its time
  limit, fails (agr gets an error while it reads the answer; a nonzero exit code does not count), or agr is
  interrupted while it runs, agr ends the command and every process below it that it finds through `/proc`,
  at once and without a grace period. The command itself is always ended. A Ctrl-C during the end is kept and
  takes effect once the end is complete. A Ctrl-C typed in the terminal reaches the command directly, so if the
  command ends first, a child that ignores Ctrl-C can stay, as before. A command that answered is stopped with
  its direct process only, and a command that ends in time is not touched.
- **Read WAL-mode route stores without creating sidecar files (#368).**
  Read-only commands now read cleanly closed WAL-mode route stores and live WAL stores that have
  both `-wal` and `-shm` without adding sidecars or writing cached indexes. WAL stores with only
  one sidecar or concurrent writes during a sidecar-free read are reported as unreadable rather than
  creating files or showing stale data.
- **Read Antigravity `PostToolUse` tool output from `result` (#379).**
  `agr hook post-tool` now reads the documented `result` field (as well as legacy `toolResult` and
  `tool_response`) through one shared helper across `invoke_subagent` and `swarm`, extracting
  launched conversation IDs only from structured JSON objects rather than arbitrary text.
- **Keep `agr hook` within the 10-second host hook timeout (#356).**
  `agr hook` now loads configuration without importing the TUI or planning/routing modules, checks
  the repository registry before taking `repositories.lock`, opens only the hook's own repositories
  when a Claude `Agent` token matches locally or on `SubagentStart`, checks `SubagentStop`/
  `TaskStop` launch state and Stop-reminder link status via `route_index` instead of reading all
  stored events, reads only matching open or token-named routes without decision-summary writes in
  `link_native_launch`, `_launch_model_warning`, and `stop`, and returns early on `stop_hook_active`.
- **Name a stale subscription refusal together with the failed refresh (#360).**
  When a stored subscription refusal becomes stale and the next refresh fails with a time-out or
  bad exit, `agr candidates`, `agr candidates --json`, `agr usage show`, `agr plan`, and `agr tui`
  now name the last known refusal with its age in plain words first, followed by the failed
  refresh. Refusals cleared by a later successful check, a login change, or `agr usage clear`, as
  well as past rate-limit resets, are not named.
- **Link Claude subagents from the first transcript message when no hook record exists (#351).**
  `ClaudeNativeTracker` now reads the first `user` record of `agent-<id>.jsonl` (up to 1 MB, cached
  by file identity) and links the agent when it names one unquoted route token for a known route
  owned by the same session.
- **Flag cancelled routes that carry a graded observation and block reusing a cancelled route's decision (#352).**
  `agr plan` without `--replaces` now refuses to reuse a `decision_id` from a `cancelled` route
  (checking other registered stores read-only without waiting before taking the usage lock, and
  checking only the own store under the lock), while `agr close --status cancelled` warns when a
  graded observation or linked launch already exists.
  Existing `cancelled` routes with a graded observation keep their `route_status` and `outcome`,
  expose `"cancelled_and_graded"` in `contradictions`, show `?` (`clean?`) in `agr list` and
  `agr tui` (distinct from `!` on mismatched receipts), and display complete shell-quoted
  `agr close` correction commands in `agr show`, `agr tui`, and error messages.
  Quota calibration also ignores a cancelled route when bounding intervals if a non-cancelled
  route shares its `decision_id`, counting each observation once.
- **Do not record a background Claude `Agent` launch as completed at start (#350).**
  The `PostToolUse` `Agent` hook now checks `tool_response.status` as well as `run_in_background`,
  so `async_launched` never writes an `agroute-route-ended-v1` record. Route readers ignore
  previously stored `completed` ended records whose matching `hook:PostToolUse:Agent` event at the
  same timestamp has only `started`, keeping valid synchronous, `cli_exit`, and kill records intact.
- **Fall back to the one-turn quota probe when Claude `/usage` times out (#349).**
  Claude Code reads the whole local session history for `/usage`, so it can pass its 60-second limit
  when the machine is busy. For a `claude.ai` login, `agr` now runs the one-turn quota probe once
  after a `/usage` timeout to supply the shared windows; if that call fails too, the refresh stops
  after one pass and names both reasons. API-key and other logins still fail without the call.

## 0.17.0 — 2026-12-25

- **Keep the last known limit after a clock change until a probe has run (#345).**
  After the computer clock was moved back, an older or current passive report could clear a limit,
  free plan, failed login, or refusal from a future session or transcript when no probe had run in
  the store yet. That aged state now holds against passive evidence until a probe has run, and
  after a probe attempt only newer evidence or a successful probe replaces it.
- **Offer all Claude effort levels when a badges file sits beside the model catalog (#339).**
  `agr candidates` could offer every Claude model at `medium` only after Claude Code wrote a
  companion `.badges.json` file alongside the catalog. `agr` now skips damaged or unreadable
  files and ignores files without model runtime data, always reading the newest readable catalog.
  When that catalog omits effort levels for any model, or no catalog carries runtime data,
  `agr candidates --json`, `agr inventory`, `agr plan`, and `agr prices pending` warn once
  instead of falling back silently.
- **Clear a Claude rejection without a limit type, and keep internal probe times out of the shared
  cache (#341).** When Claude rejects access without naming a limit window or an error message, only a
  full probe or an explicit allowed event clears it, and `agr` starts that probe automatically once the
  state is stale. Future data without a limit, free plan, or failed login no longer triggers an extra
  probe on a fresh free plan, and `agr usage clear` and the shared cache no longer include internal
  timestamps from clock-change checks.
- **Give the right reason for a broken `store.json` or Git configuration (#340).** `agr list` now reports
  when Git cannot use a bare repository without a record instead of saying that it has no record, and the
  line now tells which `git -C ... status` command shows why. Outside Git, lists and
  `scripts/migrate-routes.py --all-registered` now report when `store.json` links to a missing file or to
  itself; the migration also reports such a link when a store's checkout is gone. The migration no longer
  reports a Git error for a healthy state directory outside Git whose `.agroute` links to a directory named
  `agroute`.
- **Clearer errors around state directories (#327).** `agr send` and `agr interrupt` waited or said that
  there is no live worker when the worker was started with another `XDG_RUNTIME_DIR`. They now stop at
  once and name the value to set. `agr exec` and `agr send` no longer end with a traceback for a stored
  route ID that is not text. `agr config trust --without-review` also prints why the stored commands could
  not be shown, and `--check` no longer prints a negative number of unreadable records while another
  process writes. Lists no longer name a project outside Git whose `.agroute` has no permission. When
  that directory links back to itself or to a missing directory, or is a file, a command that has to
  write now names it, also with `--state-dir`. When `agr` cannot read a state directory of another
  project or its Git metadata, lists give the reason, and no longer advise to approve or delete it.
  `scripts/migrate-routes.py --all-registered` stopped at a state directory or project without
  permission. It now names it, migrates the others and exits 3. It also does so when `store.json` is not
  a regular file, which it left out without a message, and when Git cannot use the repository, for which
  it said that the checkout is gone. Lists no longer end with a traceback for a registered path that no
  file can have. A `Router` for a project below a closed directory raises `AgRouteError`, not
  `PermissionError`. The credit calibration also uses the state directory of a repository whose last used
  checkout is gone, such as a removed worktree, as the lists do.
- **Escape worker text in errors and wait for a worker that is ending (#335).** `agr interrupt`
  printed the error of a worker as it was, with control characters and at any length. `agr interrupt`
  and `agr send` now escape such text and show at most 500 characters. `agr send` waits up to 5 seconds
  for a worker that is ending before it refuses. Without `/proc`, an old start time in another language
  could make a running process look ended.
  When Codex refused a message, `agr send` reported success and the message was lost. It now waits for
  the answer and reports the refusal, or that no answer came.
- **Run only one worker on a route (#328).** Several `agr exec` commands started at once on one route
  all ran the worker. Now one runs it. The others stop with an error that names the process number of
  the running worker, and leave its output files alone. If `agr exec` was killed and its worker still
  runs, the route can be run again when that worker has ended. A worker that an earlier version started,
  or that only `agr hook` found, does not block the route.
  `agr send` names such a worker too. With the same file for `--output-file` and
  `--stderr-file`, one stream overwrote the other; the file now gets both. On systems without `/proc`,
  a running process looked ended when `agr` ran with another time zone.
- **Do not offer an agent on a free plan (#329).** After a paid subscription ended, `agr` ignored the
  report of a free plan and kept the last paid one, so Codex still showed `pro-100` and `OK`, and
  `agr candidates` still offered it with the credit of that plan. A report of a free plan now
  replaces the stored plan. `agr candidates` and `agr plan` leave the agent out with the reason
  `free plan, no subscription`, and `agr tui` shows `FREE`. This holds for Codex, Claude and
  Antigravity, whatever `plan` your configuration sets. When another plan is reported, also
  one that `agr` does not know, such as a team plan, the agent is available again. A report without
  any plan name changes nothing, and neither does a report that is older than the last one.
- **Let a new probe win over quota data from the future (#333).** When the clock of the computer was
  moved back, stored quota data still counted as newer than a new probe. `agr candidates` left the
  agent out as an infrastructure incident, with two probes for each call, and an earlier plan stayed.
  Now one successful probe makes the agent available again. Session lines and shared data with a
  later time count only when that time has come, but a limit, a free plan or a failed login that they
  show leaves the agent out until a probe settles it. A limit that the probe does not report stays,
  and older session lines do not replace it. The time of such data is shown as `unknown`, in JSON as
  `null`. An entry of the shared usage cache or a session line with an invalid time is now ignored. Such
  an entry or Claude line made `agr usage show` fail.
- **Honor options given before the command (#325).** `agr --state-dir DIR list` ignored the option
  without a message and used the default store; the same held for `--config`, `--no-user-config`,
  `--now` and `--json`, and between `agr config` or `agr usage` and their subcommands. These options
  now have the same effect in every place. If one is given twice, the later one counts.
- **Report files and directories that cannot be read (#324).** `agr` ended with a traceback for a
  configuration, prompt or usage file that is not valid UTF-8, for a configuration, state, shared or
  client directory whose symbolic link leads back to itself, and for a directory without permission.
  It now stops with an error that names the path. Hooks still never fail. A registered repository
  without permission is left out without a message and no longer stops commands in the others.
  `agr exec` starts no worker when it cannot write to the state directory, and returns the exit code of
  the worker when the directory becomes closed later. A project `agroute.toml` that links to itself was ignored
  without a message and is now an error.
- **Handle repository paths that are not UTF-8 and paths that start with a tilde (#320).**
  `agr` ended with a traceback in a Git repository whose path is not valid UTF-8. Commands, hooks,
  quota probes and `agr models --refresh` now work there. JSON output and stored records keep such
  a path exactly, as escapes. `agr list`, `agr show` and `agr tui` show it as a shell word, such as
  `$'caf\xe9'`, and the commands of the `stop` hook run as printed.
  White space at the end of a repository path is no longer dropped, also for `--repo`, for running
  Codex agents and for the directory a hook reports.
  A setting such as `--config`, `--state-dir`, `state_dir` or `CODEX_HOME` whose value starts with
  `~name` ended with a traceback when no user has that name. It now means the file or directory of
  that name, or the command stops with an error that names the setting. `./~name` is never a home
  directory. `~` is now also expanded in `XDG_CONFIG_HOME` for the user configuration, in
  `XDG_DATA_HOME`, and in `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `AGROUTE_CODEX_STATE_DIR` and
  `AGROUTE_AGY_STATE_DIR` for agent tracking.
  With an empty `XDG_CONFIG_HOME`, `agr` read `agroute/config.toml` in the working directory, so a
  file of a repository, as your user configuration, without an approval. With an empty
  `XDG_DATA_HOME` it wrote its shared data to `agroute/` in the working directory. An empty value now
  counts as not set.
  `agr config set-plan` and `agr config trust` stop with a clear error when they cannot write their
  file, for example because `XDG_CONFIG_HOME` names a file.
  In a locale without UTF-8, the same repository was stored under a second name, and `agr list` and
  `agr show` ended with a traceback. `agr` now always reads file names as UTF-8, and prints only
  characters that the terminal has. `agr tui` draws its lines with `-`, `|` and `+` on such a
  terminal. A Python program that uses `agroute.Router` gets an error when Python itself reads file
  names in another encoding and a path to store is not ASCII; start Python with `-X utf8`.
  With `--config link/../agroute.toml`, where that file is itself a symbolic link, a relative
  `state_dir` in your user configuration now starts at the directory that holds the selected file,
  not at the directory of the link's target.

- **Keep the project directory of a `Router` after `config_set_plan` (#321).** After
  `Router("sub/a.toml").config_set_plan(...)` the router ran commands at the top of the checkout
  instead of in `sub`, and the project configuration needed a new approval. The router now keeps
  its configuration files, project directory, state directory and approval, also when the working
  directory changes. A router built with `include_user_config=False` no longer starts to read the
  user configuration. It therefore does not use a plan that the call saves there. With
  `scope="project"`, a router built for a subdirectory without its own `agroute.toml` saves the
  plan at the top of the checkout, as before, but no longer starts to read that file, so the plan
  does not apply to that router.

- **Ask once before a project configuration runs a command or chooses the state directory (#312).**
  A project `agroute.toml` comes with its repository, and `agr` used all of it without asking.
  Three settings now need your approval: `[hooks] pre_plan`, `[agents.<agent>] usage_probe_cmd`,
  and `state_dir` (`agr exec` runs the worker command stored in that directory). Run
  `agr config trust` in the checkout. It prints the file, the repository and the exact settings,
  and records the approval in `${XDG_CONFIG_HOME:-~/.config}/agroute/approvals.json`.
  `agr config trust --check` only shows them, and `agr config untrust` withdraws the approval.
  Until then, a command that needs one of these settings stops with an error that names the file,
  the settings and the command to run. It never prompts, never skips the setting and never uses
  another state directory. Other commands keep working, and `agr hook` stays fail-open. One
  approval covers all linked worktrees of a repository; a separate clone, a changed value, or the
  same file used from another place needs its own. A `--config` file follows the same rule. Your
  user configuration and empty commands (`[]`) need no approval. The Python API raises
  `agroute.ConfigApprovalError` and adds `Router.config_trust()` and `Router.config_untrust()`;
  `agr paths` adds `config_approval`.
  **After upgrading**, every checkout whose project file sets one of these settings needs
  `agr config trust` once; there is no exception for existing checkouts. Until then `agr plan`
  (with `pre_plan`), quota refreshes (with `usage_probe_cmd`), or every command that uses state
  (with `state_dir`) stop there. Also changed: when your user configuration sets no `state_dir`,
  `AGROUTE_STATE_DIR` now replaces a `state_dir` from the project or `--config` file. Before,
  that value won over the variable. When your user configuration sets one, nothing changes: the
  variable is not used, and a project value replaces yours, now only after approval. A relative
  `state_dir` in your user configuration is resolved from the directory you selected, no longer
  from the target of a symbolic link named `agroute.toml`, and for `Router(config, project=P)`
  from `P`, no longer from the directory of the configuration file. The approval is a
  record of consent, not a protection against a program that already runs as you.

- **Do not run stored routes from a state directory that came with the files (#317).**
  `agr exec` and resumed turns run the worker command stored in the state directory. An unpacked
  archive with a `.agroute` directory, or a committed directory laid out as a bare Git repository,
  could bring such a state directory in the default place, and `agr` used it. Now `agr` uses a
  state directory outside Git, or inside a bare repository, only when it created it or you approved
  it with `agr config trust`. When `agr` creates one, it records that in the approval file, and you
  do nothing. Until you approve, commands that need the state directory stop with the error of #312,
  `agr hook` stays fail-open, and lists and hooks in other repositories skip it.
  `agr config trust` shows the directory in the new field `state_directory`. The error can name
  `--no-user-config` in the command to run. Checkouts with their own `.git` directory, linked
  worktrees, submodules, clones with a separate Git directory, and state directories you select
  yourself need no step. `GIT_DIR` and `GIT_COMMON_DIR` do not make a committed Git directory
  trusted.
  `agr config trust --check` lists the stored worker commands of a state directory that waits, also
  those of resumed turns with the files they write to, and says when it cannot show all of them. Then
  `agr config trust` refuses, unless you add `--without-review`.
  `--store-only` approves or withdraws only the state directory, also one that `--state-dir` names. Lists and
  `scripts/migrate-routes.py --all-registered` print one line on standard error that names the state
  directories they leave out; the script then exits 3. The script also no longer stops at a registered
  checkout that was moved or removed, at a project with a broken `agroute.toml`, or at a damaged state
  directory: it names it, exits 3 and migrates the others.
  `agr config trust` and `untrust` print a clear error, not a traceback,
  when the approval file cannot be written, and no longer wait without limit for its lock.
  **After upgrading**, a state directory that an earlier version created outside Git, or inside a
  bare repository, needs `agr config trust` once, because nothing proves who created it. A copied
  or restored one needs it too, and so does one in a renamed or moved directory. Also changed: `agr` creates
  no state directory in these places when it cannot write the approval file, for example in a
  sandbox; use `--state-dir` there. An archive with a complete `.git` directory can still carry a
  state directory that `agr` uses. See the limits in the reference.

- **No endless waits and no hidden changes in a state directory (#317).** `agr` refuses a route
  database with a view, a trigger or another part that it did not create, and a route ID that is not a
  plain file name. A file of a state directory that is not a regular file, two lock files that are the same file,
  a lock that another process keeps, and JSON that is nested too deeply give an error or are skipped.
  Before, they made commands hang or stop with a traceback. A `codex` that ends at once while `agr`
  reads its quota gives the error "ended without a quota response", no longer sometimes "Broken pipe".

- **Damaged stores and busy locks stop less (#317).** `agr list`, `agr show` and `agr tui` leave out
  another repository whose route database is damaged, and name it. One without permission is left
  out without a message (#324). `agr exec` never stops a worker, or
  changes its exit code, because it could not store something. `agr hook` waits at most four seconds for
  locks. `agr send` uses only the socket path that it computes, and a stored route is found only under its
  own route ID.

- **Prefer the newest Claude model version, and record the version a native launch runs (#307).**
  The Claude Code `Agent` tool takes a family alias (`opus`, `sonnet`, `haiku`, `fable`), not a
  version, so a route planned for `claude-opus-5-5` could run as `claude-opus-5-6` and still be
  recorded and scored as 5.5. Three changes, for discovered Claude models only (an explicitly
  configured candidate list is offered as written, and Codex and Antigravity are unchanged):
  a version is no longer offered when a newer version of the same family is eligible, on either
  surface, and stays when the newer one is unavailable, unpriced or out of quota; a native cell is
  offered only for the version its alias launches, read from the documented
  `ANTHROPIC_DEFAULT_<FAMILY>_MODEL` variables or the model catalog's alias targets, and a
  `warnings` entry says when that cannot be established instead of assuming it; and when a launch
  reports another version than planned, the route keeps the planned `model`, shows the launched
  one as `actual_model` with `model_mismatch = true` (`agr list --json`, `agr show`), the launch
  hook warns, and `agr show` and the `Stop` reminder give raw native feedback commands for the
  launched model instead of the matched receipt (also as a `feedback` object on that route).
  An outcome recorded with the plan's receipt on such a route is flagged
  (`outcome_source = "mismatched_receipt"`, `clean!` in `agr list` and the TUI) until raw feedback
  is linked; quota calibration then counts that run once, leaving the corrected receipt's
  observation out. Versions compare as numbers, ids without a recognized version are left alone, and a
  long-context `[1m]` id is replaced only by a newer `[1m]` id. `agr prices pending` asks for the
  same narrowed set. Routes stored earlier load unchanged with `actual_model = null`.
  Visible on a Claude host: the family has no native cell when the alias's version is not
  eligible or not discovered, for example when a profile excludes the newer version, when it is
  unpriced under a credit budget, or when the alias is pinned to a version the catalog does not
  list. The older version is then offered on the CLI surface only; an explicit
  `native_candidates` list restores it.

- **Do not fail when the spool path is not a directory (#313).** When `AGROUTE_SPOOL_DIR` named a
  regular file, or a path below one, commands that refresh usage ended with an unhandled
  `FileExistsError` or `NotADirectoryError`. The calibration update is now skipped, as it already
  was for a read-only spool, and the file is left untouched.

- **Keep routes open when a coordinator goes idle, and show resumable workers as `waiting` (#305).**
  The `stop` hook still reminds once, but no longer marks routes `stale` or releases their
  reservations, whatever ended the turn (repeated idle stop, cancellation, error or limit). Only
  `session-end` or an exited owner process makes a route `stale`. The new `run_state` value `waiting`
  marks an open route whose Antigravity worker finished its turn while its owning process is alive:
  it is stopped but resumable, and needs a message or an outcome. Such a worker was shown as
  `ended`, like a killed one. `agr list` shows it in the `RUN` column, with `--state waiting` and in a
  `waiting: N` line; `agroute-snapshot-v1` adds `waiting_count`; `agr tui` adds `N waiting` to the
  headline, a `waiting` filter and help for the run states, and the `ROUTE` cell of a waiting route
  reads `waiting` (`rev/wait` for a `review` route). `need outcome` now counts the open routes
  that are neither running nor waiting. Codex and Claude Code workers that finished their turn stay
  `ended`, because nothing agroute reads for them shows that they can be resumed. `stale` markers
  already stored are unchanged; `agr attach` clears one.

- **Let Claude CLI workers edit files and run commands when you opt in (#308).** Nobody can answer a
  permission prompt in a `claude -p` worker, so its edits and commands were refused unless you
  loosened Claude's own settings. Two new `[agents.claude]` settings apply to these workers only:
  `cli_permission_mode` (`acceptEdits`, `auto`, `bypassPermissions`, `dontAsk`, `manual` or `plan`)
  and `cli_allowed_tools` (a list of tool rules such as `"Bash(git diff *)"`). `agr plan` adds them to
  the worker command as `--permission-mode` and `--allowedTools`, including the `claude` fallback
  command of a native plan, and a resumed worker keeps the permissions it was launched with. Both
  are unset by default, which leaves the command unchanged. `bypassPermissions` removes Claude's
  permission checks, and an allowlist such as `["Bash"]` permits every shell command (except in
  `auto` mode, where Claude's documentation says broad shell rules are dropped and its classifier
  decides), so `bypassPermissions` and `cli_allowed_tools` are allowed only in your user
  configuration: agroute refuses a project `agroute.toml` or `--config` file that sets either. A
  project file can still set the other modes for everyone who runs `agr` in that checkout. Read
  "Permissions of Claude CLI workers" in the reference before you use these settings.

- Price `claude-opus-5-6` and `claude-sonnet-5-6` in the built-in catalog
  (`anthropic-list-2026-12-23`, effective `2026-12-23T00:00:00Z`), so both are emitted as priced
  candidates under an active credit budget without a `price_request`. `agr prices resolve` now
  also saves its resolutions in a per-user shared file
  (`${AGROUTE_SPOOL_DIR:-${XDG_DATA_HOME:-~/.local/share}/agroute}/prices.json`, same format,
  validation and expiry), which every repository of the user reads: one lookup serves them all.
  Configured prices still win, a repository's own entry in force wins over the shared one, and
  expired entries are requested again. Writers merge under `<spool_dir>/prices.lock`: the shared
  file keeps the newest resolution of each model (later `resolved_at`, then later `expires_at`),
  drops expired entries, and treats every entry on its own. A missing, unreadable, damaged or
  unwritable shared file never blocks routing or the repository's own save and is reported in
  `warnings`; the next resolve replaces damaged content, and leaves alone a file it cannot read
  or one in another version's format. An explicit state directory (`--state-dir`,
  `AGROUTE_STATE_DIR`, configured `state_dir`) or `AGROUTE_DISABLE_SPOOL` neither reads nor
  writes it. The resolve report gains `shared_path` and `warnings`, the pending and show reports
  `warnings`, and `agr prices show` a `shared` section (#306).

## 0.16.0 — 2026-12-21

- Stop and clear the TUI cursor-rest detail timer on unmount and route `RouterApp`'s main-screen widget queries through the mounted base screen (`screen_stack[0]`), preventing `NoMatches` crashes when deferred timers, background snapshot refreshes, error updates, or resize callbacks fire while a modal screen is open or during teardown (#303).

- **Bound `agr list` and `agr tui` reads to shown routes, load route details on demand, and resolve `agr show` directly (#285).**
  `agr list` (default 50) and `agr tui` (default 200) now load only active routes (`routed`, `review`,
  or routes with a verified running worker) plus the newest finished routes they display, so adding
  thousands of older finished routes adds zero extra route-event, receipt, observation-text, or
  dead-session reads. Per-route detail fields — `forecasts`, `invocation`, `note`, and `task_text` —
  leave the rows of `agr list --json` (and `Router.list_routes()` / `Router.snapshot()` list reads)
  and load only when a route is opened via `agr show <id>` or in `agr tui`'s detail pane and `Enter`
  modal; `agroute-snapshot-v1` adds top-level `route_count` covering all history. `agr show <id>`
  now locates and loads its target route directly through compact SQLite indexes (`route_index`,
  `route_summaries`, `route_index_meta`, `decision_index`, and `observation_files`/`observation_rows`
  beside untouched `route_events` in `<state_root>/routes.sqlite3`, rebuilt automatically or in
  `TEMP` tables on read-only stores) without building a multi-repository snapshot or scanning
  unrelated transcripts and Codex threads. Live running-agent status is always checked live, the
  `#282` `snapshot-cache/` directory and module are removed, and Textual loads lazily only when
  `agr tui` runs.

- Declare `.agcoord/overflow.json` and `.agcoord/Dockerfile` (non-root `runner` uid 1000, locked `test` and `docs` extras, `uv`, `git`, and `/workspace/src` `.pth`/`agr` shim on `PATH`), allow overflow for `[run]` in `agcoord.toml` (keeping `[gate]` local), and document host-bound checks that require `--no-overflow` (#296).

- Resume finished `agr exec` workers from the owning project and route store when the worker's
  recorded `--cwd` lies outside the project (such as a scratch directory or another repository),
  while still running the resumed worker process in its recorded `--cwd`. Resolve explicit
  `--config` paths and preserve `--no-user-config` on resume, and validate store project
  identity before `agr exec`, `agr send`, and `agr interrupt` act on a route (#290).

- Bound the built-in Claude `/usage` quota probe to 60 seconds (`CLAUDE_PROBE_TIMEOUT_SECONDS`),
  matching the Claude one-turn fallback instead of timing out at 15 seconds when headless
  `claude -p /usage` takes 16–25+ seconds in normal operation. Unrelated probe timeouts (Codex RPC,
  Antigravity `/usage`, and custom `usage_probe_cmd`) remain bounded to 15 seconds, and timeout
  failures keep the bounded two-attempt infrastructure-incident and recovery contract (#295).

- Build the sdist and wheel with flit_core. Every file has mode 0644, or 0755 for an executable script, whatever the umask. The release check verifies each archive member's real type and exact 0644/0755 mode against the Git index (including top-level sdist directories), checks symlink targets against indexed blobs, refuses special types and type mismatches, and rejects untracked members outside the sdist's top-level `PKG-INFO` and the wheel's top-level `agroute-<version>.dist-info/` directory. The sdist no longer contains MANIFEST.in, setup.cfg, or egg-info, and the wheel no longer contains top_level.txt.

- Reconcile CLI worker exits with matched outcomes in linked worktrees. Stop reminders address the owning route store. `agr close --obs` can link receipt-matched observations and read an explicitly selected howhard store (#291).

## 0.15.3 — 2026-12-20

- **Make `agr list` and `agr tui` fast over all repositories (#282).** A refresh over 97 registered
  repositories took about 15 s because machine-wide sources (Codex's thread table and turn history,
  Antigravity's summaries, the live `claude` processes, `/proc/locks`) were read once per repository.
  A refresh now reads each source once and groups the results by repository, keeps what it can show
  has not changed (SQLite databases are compared by file, `-wal`, `-journal` and `-shm` header, so a
  write that reached only the write-ahead log is still seen), and reads route events and howhard
  receipts incrementally. Antigravity and Claude sessions are scanned in one pass for all repositories, as
  Codex threads are. What a refresh derived from unchanged files is also saved in a machine-local
  snapshot cache (`snapshot-cache/` in the agroute data directory, not written with
  `AGROUTE_DISABLE_SPOOL`), so a new `agr` process no longer reads every rollout, receipt and task
  file again: on the same machine the first read of a new process went from several seconds to well
  under one, and a refresh takes about half the time it did. The cache works like git's index (an
  entry is used only while its source's change stamp is identical), holds no liveness (who is running
  is evaluated by every process on every refresh), keeps prompt and message text out of the tracker
  facts, and is disposable: a missing or damaged file, or one written by other agroute code (each
  file names a digest of agroute's source, so a development build with the same version reads none
  of it), only makes one read slower. A cache file is read only when it and its directory belong to
  the user and nobody else can write them, and what it held of a deleted route store or howhard
  directory is dropped when the cache is next saved. A file changed within the clock tick it was
  read in is read again. The howhard log files are read as logs that only grow; the reference says
  what an in-place edit of an earlier line needs to be seen. The output is unchanged. The
  periodic refresh of `agr tui` now waits four times as long as the last read took (at most five
  seconds), so it no longer keeps a core busy.
- **Read Claude session transcripts one record at a time and resume between calls (#273, #278).**
  Every `agr list`, `agr show`, `agr tui` refresh and hook that covered a Claude session loaded its
  whole transcript into memory twice, so a 6.4 GB transcript cost one call about 13 GB. Memory now
  follows the largest record. The read offset, which the commands never saved, is kept per transcript
  in the machine-local data directory and shared by every repository, so later calls read only what
  was appended. The offset is saved with a digest of the last 4 KiB read before it. If a transcript
  was rewritten or replaced, those bytes no longer match, so it is read again from the start instead
  of from the middle of content that was never read. Temporary files that a killed save leaves in
  that directory are removed once they are a day old.
- **Stop counting subagents of a killed Claude session as running, and make Active agents match the
  running count (#275).** A killed `claude` process records no end for its subagents. Once the session
  was resumed, a new process held it and the dead subagents counted as running again, so `agr tui`
  showed 11 running while **Active agents** listed 5. A subagent last written before the live process
  started now ends with `owner_gone`. One the live process started or resumed keeps running, and so does
  one whose process start time cannot be read. **Active agents** now lists exactly what the header
  counts, including a running agent whose route is `done`, `switched` or `cancelled`; a route with
  several running agents is one row. Route rows carry a new `running_verified` field for this.
- **Recognize Antigravity's third-party quota refusal in `agr usage ingest` (#270).** `Third-party quota
  reached. … Resets in 148h30m35s.` was refused as unrecognized, and behind an `HTTP 429:` prefix it
  blocked all of Antigravity without a reset time. It now excludes only the Claude and GPT models, until
  the reset it names.
- Write a resumed `agr exec` worker's stderr to `<route_id>.resume.stderr.log`, so `<route_id>.resume.log`
  holds only the stream and `howhard usage collect` can read it (#270).

## 0.15.2 — 2026-12-16

- Count each Claude subagent once and link tokened launches to their routes (#264).
  `SubagentStart` and `SubagentStop` records now carry `host = "claude"`, so `SubagentStop`
  ends an agent even without a `PostToolUse` `Agent` record, and records stored as `agy` by
  earlier releases are read as Claude's. The `agroute-route:` token lookup reads stored route
  records only, so it no longer outlives the hook timeout on hosts with many registered
  repositories.

## 0.15.1 — 2026-12-16

- **Fix Claude quota refresh when headless `/usage` reports no windows (#258).** Claude Code 2.1.341 and
  later answer a zero-turn `claude -p /usage` with `usage_report.rate_limits: null` for every account, so
  `agr usage probe --agent claude` failed and `agr candidates` reported a quota refresh infrastructure
  incident for an active subscription. For a `claude.ai` login the built-in probe now follows the null
  report with one minimal, tool-free, non-persisted `haiku` call and reads `session_5h` and `weekly_7d`
  from its `rate_limit_event`; a stopped or past-due subscription still surfaces its billing refusal, and
  API-key logins never make the call. A stale per-model window such as `fable-weekly` no longer forces a
  refresh on every routing call or terminal-dashboard tick: once a refresh attempted after the window went
  stale has not reported it, the omission counts for one freshness interval, and a failed refresh owed only to
  such windows warns instead of recording the agent-wide probe failure that made fresh shared windows
  untrusted. This also holds for a low-headroom per-model window, which goes stale after 60 seconds, and when
  every configured candidate needs the stale window; newer quota evidence removes the warning. A failed refresh of a shared window remains an infrastructure incident.

## 0.15.0 — 2026-12-15

- Show the short project description instead of the captured README in the `agr tui` decision
  trace (#259). The `d` summary and the `c` Decision inputs view now print a
  `description: …` line under the project context metadata, read from
  `context.project_context.description` or from the `Project description:` line that ends the
  first `experience.search` query in `semantic.retrieval` (howhard 7.1.0 and later; a task
  prompt quoting the markers cannot supply it). An empty derived description prints
  `description: (empty)`. Only receipts from before 7.1.0, which record no description, still
  show the captured project text.

- Add repeatable `agr plan --meta KEY=VALUE` tags and configurable `[hooks] pre_plan`
  admission. Hooks receive the resolved plan and open repository routes before a plan can
  reserve credit or replace its predecessor. Route details expose the recorded tags (#255).

- Add named candidate-filter profiles (`[profiles.<name>]`) and `--profile` on `candidates`,
  `inventory`, and `plan`, with agent filtering before quota probes, model/effort filtering,
  profile-aware host affinity, and profile metadata on inventories, plans, and routes (#254).
  Clarify that following the `agroute` skill explicitly authorizes Antigravity native `swarm`
  launch, continuation or in-place model switch, and cleanup for the resolved plan.

## 0.14.1 — 2026-12-14

- **Avoid copying multi-gigabyte Codex SQLite databases into `/tmp` during native subagent scans (#247).**
  `CodexNativeTracker` now reads live WAL-mode `state_<N>.sqlite` and `thread_history_<N>.sqlite`
  databases directly in place via `?mode=ro` and `PRAGMA query_only = ON` whenever `-shm` exists
  (retrying cleanly to `?mode=ro&immutable=1` if a closing writer checkpoints and removes sidecars
  mid-open, and reading with zero bytes modified even under `0o444` files inside a `0o555`
  directory), caps the temporary snapshot-copy fallback to 16 MiB (`_MAX_SQLITE_SNAPSHOT_COPY_BYTES`)
  for small unrecovered `-wal` without `-shm` or rollback `-journal` sidecars (opening oversized
  rollback journals directly in read-only mode and failing closed to unknown for oversized
  unrecovered `-wal` without `-shm`), skips opening `thread_history_<N>.sqlite` altogether when
  `state_<N>.sqlite` has no matching descendants, and queries `thread_turns` filtered by
  `WHERE thread_id IN (...)` in batches of at most 500 descendant thread IDs.

## 0.14.0 — 2026-12-13

- Prevent false Antigravity `owner_gone` events when concurrent lock churn makes a multi-chunk
  `/proc/locks` read skip a held presence lock (#240). Both native trackers now share read-only
  descriptor and `fdinfo` verification. When same-UID processes hide their descriptors, up to
  20 live re-reads can recover skipped locks or confirm a release even if unrelated entries
  in the final chunk change. Earlier entries must retain their counts across consecutive reads.
  Unresolved ownership stays unknown, and explicit kills still take precedence.

- **Track Codex native subagents deterministically from runtime state (#235).**
  `CodexAdapter.native_agent_tracker()` now returns `CodexNativeTracker`, combining
  `state_<N>.sqlite` (`threads`, ignoring guardian side-agents and discovering nested
  descendants), `thread_history_<N>.sqlite` (`thread_turns` with child rollout `event_msg`
  fallback), and read-only `/proc/locks` checks on `thread-writer-locks/<id>.lock` to classify
  live `inProgress` workers (`started`), crashed orphans (`owner_gone`), completed idle daemon
  tabs (`completed`), interrupted/aborted or archived open turns (`killed`), and failed turns
  (`failed`), including multi-turn wakeups. Routes link from plaintext launch tokens or the
  `_<12hex>` suffix on `agent_path` when Codex encrypts `spawn_agent` messages, unlinked live
  workers appear in `running_verified_count`, `unrouted_agents`, and TUI `Active agents`, and
  `read_agent_messages()` resolves Codex child rollouts by child thread `agent_id`.

- Fix owner discovery through combined shell command flags and managed daemons, while
  preserving interactive shells with rc-file options. Avoid recording transient or detectable
  namespace-local owners, and keep routes open when verified native agents or live workers
  outlive their owner or a native agent resumes after a worker ends (#233).

- **Keep Antigravity children active while background tasks run (#234).** Fully idle database
  rows now use runtime task launches and completion notifications before reporting a child as
  completed. Only the runtime message header identifies the task sender, so quoted task IDs in
  other messages cannot end it. Presence-lock liveness and explicit kills still take precedence,
  and `manage_subagents kill_all` includes children waiting on an uncompleted task.

## 0.13.0 — 2026-12-12

- Keep each Git project's canonical route store and identity path stable when Git metadata is
  read-only (#224). `--config` alone keeps the Git store while a previous worktree-local
  `.agroute` can be selected with `--state-dir`. `agr paths`, `agr list`, and `agr show`
  can inspect existing state;
  planning refuses an unwritable selected store with a path and `--state-dir` remedy instead
  of writing a hidden temporary store. Route and credit reservation snapshots now commit
  together in SQLite, using existing JSON records as the baseline and leaving them in place;
  older versions can read stale JSON reservations if mixed against the same store. Successful
  plans now include `state_root`.

- **Launch Codex native workers directly from the plan (#225).** `spawn_agent` now
  gets a distinct task name, the selected model and effort with `fork_turns = "none"`,
  and the complete brief in `message` with a single active route token. Older plans
  and hook payloads remain readable.

## 0.12.0 — 2026-12-11

- **Inspect active workers in the terminal dashboard (#219).** The `s` state picker gains
  Active agents for running routed and detected unlinked native workers, with existing scope
  filters. `g` opens a live, worker-bound message log from exact local transcripts or recorded
  `agr exec` output. Missing transcripts are explicit; Codex native worker discovery and input
  messages absent from captured Codex output remain source-format limitations.

## 0.11.0 — 2026-12-10

- **Fix Claude quota routing when a subscription stops (#213).** Local usage-contributor tips
  and arbitrary JSON prose no longer produce quota percentages, including newline-separated
  arrays. Genuine wrapped `/usage` text and weekly-limit lines remain supported. Null rate
  limits fail the probe unless all null reports are timestamped and newer quota evidence
  supersedes the latest one, independently of line order. Billing
  refusals exclude Claude without treating ordinary assistant prose or generic metadata errors
  as billing evidence. Generic terminal errors and failed commands cannot refresh quota from
  earlier counters. Passive recovery survives touching an unchanged refusal transcript, while
  usage reads work on read-only state and project directories with recovery retained in memory
  when it cannot be persisted.

- **Fix Antigravity native tracker edge cases (#209).** Summary reads now contain unreadable-path
  errors, skip rows with invalid UTF-8 or malformed boolean flags, and keep healthy sibling rows.
  SQLite BLOB values cannot replace matching TEXT IDs or supply a status, parent ID, or timestamp.
  Scans apply kill evidence in order (killed swarm roster, DB `killed = 1`, then
  `SUBAGENT_STATE_KILLED` only for an active DB row), complete `IDLE` rows only when
  `not_fully_idle = 0` and `killed = 0`, and emit no event for a missing row or an unrecognized
  status without explicit roster/DB kill evidence. A zero or unusable timestamp on an `IDLE` child
  marked `SUBAGENT_STATE_KILLED` no longer creates a later scan-time completion that can replace an
  explicit kill hook. Repeated scans of an untimed kill preserve the recorded kill time. After
  a later start, the next untimed kill ends the child at scan time. `manage_subagents kill_all`
  records active children and preserves the existing kill time for children with `killed = 1` whose
  latest event is `ended` / `killed`. It skips swarm members already marked killed in the roster.

- **Flush `agr exec` output on drain timeout (#212).** Supervisor shutdown joins the reader
  thread before closing the output file, preserving buffered output and leaving no reader
  thread running after the failed first-prompt drain.

- **Track Claude Code native subagents from runtime hooks and session state (#197).** `agr hook`
  gains `subagent-start` and `subagent-stop`, and `hooks/hooks.json` registers `SubagentStart`,
  `SubagentStop` and `PostToolUse` `TaskStop`. `Agent`, `SubagentStart`, `SubagentStop` and
  `TaskStop` now append `agroute-agent-event-v1` records (started, completed, killed) instead of
  ending the newest route that matches the requested model, which never matched. A new
  `ClaudeAdapter.native_agent_tracker()` backstops missed hooks on read from `meta.json`
  `finished`, runtime task notifications and the live-process owner check, reading transcripts
  incrementally. See "Claude Code native subagents" in the reference.

- **Classify Codex native subagents (`spawn_agent`) and fix `close_agent` route ending (#198).**
  Probed local `codex-cli 0.174.0` state and confirmed Codex provides no deterministic subagent
  lifecycle instrumentation (runtime hooks do not dispatch `SubagentStart`/`SubagentStop` or
  `spawn_agent`/`close_agent`, `thread_spawn_edges.status` remains `open`, and abruptly exited
  child rollouts can lack completion markers). `CodexAdapter.native_agent_tracker()` returns `None`
  so Codex native routes stay on the model-based protocol without emitting `agroute-agent-event-v1`
  records, `agr hook post-tool` links `spawn_agent` (`subagent_id` via `agroute-route-attach-v1`
  only on an exact route token or unique open match), `close_agent` ends only the linked route or a
  single unlinked candidate (never the newest ambiguous route), `hooks/hooks.json` adds
  `spawn_agent` to its `PostToolUse` matcher, and `docs/reference.md` documents the findings and
  failure modes.
- **Make the model-based route protocol for native agents robust and documented (#200).**
  `agr plan` now emits native launch calls the host tool accepts: the Claude Code `Agent`
  `model` is `opus`, `sonnet`, `haiku` or `fable` (the route keeps the resolved model, and an
  unmappable model plans with a warning), and adapters normalize alias and full id for
  comparison (`normalize_model`). Every native invocation carries the route token
  `agroute-route: route-<id>` (`invocation.route_token`, ending the prompt; an Antigravity
  `swarm` worker is named with the route ID), and `agr close --switched-to` continuation routes
  now carry a stored invocation, returned as `continuation_invocation`. The new
  `agroute.hooks.link_native_launch` helper links a launch to a route by token, else only when
  exactly one open route matches the owner session, host tool and normalized model, and never by
  newest route; the `post-tool` hook uses it for `invoke_subagent`, `swarm` and synchronous
  `Agent` / `close_agent` completion instead of picking the newest route. The `Stop` reminder
  lists the coordinator's open routes, marks those with no linked launch, and gives the exact
  `howhard observe` or `agr close` commands. `docs/reference.md` documents which steps are
  model-performed, each failure mode and how it shows, and what coordinators must do; the
  `agroute` skill instructs coordinators accordingly.
  Token links are documented as model-reported (the token is text the model copies): a token
  links only a route planned for the same launch tool and, when the hook knows no session, only a
  route no session owns; a synchronous `Agent` call with neither token nor model leaves its route
  open; the Stop reminder names background `Agent` launches (tracked by #197) as a reason for
  `no linked launch`; and the route loader skips `agroute-agent-event-v1` records.
- **Message and interrupt running `agr exec` workers (#195).** `agr exec` now owns the input
  channel of Claude Code, Codex, and Antigravity workers: Claude runs with stream-json input,
  Codex runs on `codex app-server` (its notifications translated back into `codex exec --json`
  events), and Antigravity runs with stream-json input. New `agr send ROUTE MESSAGE` delivers a
  message to the running worker through an owner-only control socket, or resumes a finished
  worker's session as a new supervised turn; new `agr interrupt ROUTE` stops the current turn
  (Claude and Codex). `agr exec` closes the worker's input once its result arrives with nothing
  queued and no background task running, so the route still ends as `done`. `--no-channel` keeps
  the previous pass-through behaviour. Worker argv for Codex changes from `codex exec` to
  `codex app-server`.
- **Show verified and model-reported running counts separately (#196).** Routes gain
  `run_state`, `run_evidence` and `run_source`; snapshots and `agr list --json` gain
  `running_verified_count`, `running_reported_count` and `unrouted_agents` (from
  `agroute-agent-event-v1` records and adapter tracker scans, with `routed_count` unchanged).
  `agr list` adds a `RUN` column, a counts line and unrouted agents, `--state` accepts
  `run_state` values, and `agr tui` shows `N routed · V running · M reported · K need outcome` with
  the run state, evidence and source in the route detail and its modal. An agent's state is its
  latest event by `at` (`ended` wins a tie), so a later `started` means it resumed.
- **Track Antigravity native subagents from runtime state (#199).** `invoke_subagent`
  children and `swarm` workers are now classified from state the Antigravity runtime writes:
  conversation status and `not_fully_idle` in `conversation_summaries.db`, subagent and
  swarm-roster kill state, and the owning process's presence lock. A finished or parked worker
  reads as `ended` (`completed`). A killed one reads as `ended` (`killed`). A worker whose
  `agy` process has exited reads as `ended` (`owner_gone`). Before this change, all of these
  stayed open until `swarm kill`. `AgyAdapter.native_agent_tracker()` exposes the scan, and
  `agr hook post-tool --host agy` appends `agroute-agent-event-v1` records for
  `invoke_subagent`, `swarm add` / `kill`, and `manage_subagents kill` / `kill_all`. See
  "Antigravity native agent tracking" in `docs/reference.md`.
- **Scope CLI worker discovery to the owner's process tree (#207).** The `post-tool` hook no
  longer binds another session's live `codex exec` / `claude -p` / `agy -p` process to a route;
  only descendants of the route's live `owner_process` qualify, and with none the route ends
  as `cli_exit`. The related tests now read an injected process root instead of the host's
  real process table.

- Bump the package, native plugin manifests, and quickstart installation pointers to `0.11.0` (#217).

## 0.10.0 — 2026-12-07

- **Accept and emit `null` effort for fixed-effort models (#186).** Discovered fixed-effort
  models (such as `agy` `gemini-pro-orchestrator*` presets and Codex/Claude models declaring an
  empty effort list) and TOML-configured candidates that omit `effort` now carry `effort = null`
  across `agr candidates`, `agr inventory` (with `effort` omitted in TOML), `agr plan`
  (`resolved_target`, `howhard_cell`, `feedback`, and 3-arg `raw_native` `howhard observe`
  templates), route logs, `agr close --switched-to` (preserving `null` or via `--no-effort`),
  `agr list`, `agr tui`, and `decision_trace` (rendered as `—`). Legacy cached `agy` model
  entries for fixed-effort slugs automatically normalize to `effort = null`.
- **Show decision inputs, task text, and project context in `agr tui` decision trace (#187).**
  `build_decision_trace()` now extracts recorded task metadata (`task_type`, `risk_class`, `host`,
  `project`, `seed`), `context.task_text`, `context.project_context` (revision, fingerprint,
  parameters, `\x0c` section names, and text), `selection.constants`, `cost_policy`,
  `capability.reason`, `semantic.reason`, `semantic.memories`, `semantic.evidence_candidates`,
  and `semantic.stored_forecasts`. `render_decision_trace()` appends a compact `decision inputs`
  summary below the capability/cost race graph, and pressing `c` inside the `d` Decision Trace
  modal toggles the full wrapped `Decision inputs & context` view (`render_decision_inputs()`).
- Bump the package, native plugin manifests, and quickstart installation pointers to `0.10.0` (#190).

## 0.9.1 — 2026-12-06

- Read the expected package version directly from `src/agroute/__init__.py` in
  `scripts/verify-wheel.py` instead of `importlib.metadata`, and remove the unused
  `_HOST_AGENT_BINARIES` constant in `src/agroute/liveness.py` (#182).
- Bump the package, native plugin manifests, and quickstart installation pointers to `0.9.1` (#184).

## 0.9.0 — 2026-12-06

- Complete the `AgentAdapter` backend abstraction across validation, config/plan presets,
  calibration and TUI pool ordering/filters, OS/session liveness, lifecycle hooks, usage
  store loading/migration, and bare-model inference so registering a new backend via
  `register_adapter()` works end to end without editing core modules; also auto-detect
  `supports_effort = false` in Codex and Claude model discovery when catalogs explicitly
  declare an empty effort list (#178).

- Omit `--effort` in `agy` CLI invocations and native fallbacks for fixed-effort models
  whose `agy models` entry declares no effort level (such as `gemini-pro-orchestrator*`)
  or whose candidate configuration sets `supports_effort = false` (#176).

- Bump the package, native plugin manifests, and quickstart installation pointers to `0.9.0` (#180).

## 0.8.0 — 2026-12-04

- Add `d` decision trace in `agr tui` (#168), showing the capability fit band,
  stated or position-derived `P_clear`, forecast cost race, refusal reasons, and
  `o` to toggle capability and cost order.

- **Require `howhard` 7.0.0 (#167).** The install instructions now name `howhard>=7.0.0`,
  whose capability filter answers with a stated `P_clear` for every cell instead of an order
  with two cut points; 6.0.x refuses that answer and 7.0.0 refuses the old one. agroute's own
  code does not read the filter answer, so routing is unchanged; the test fixtures that answer
  the filter now state probabilities, and the tests that run a real `howhard` engine require
  7.0.0.

- Bump the package, native plugin manifests, and quickstart installation pointers to `0.8.0` (#173).

## 0.7.4 — 2026-12-02

- Restore Codex routing and TUI eligibility when an account quota probe explicitly allows
  ordinary usage after an early reset. An older undated rejection no longer sticks (#163).

## 0.7.3 — 2026-12-01

- Run planned CLI commands and native fallbacks through `agr exec`, which records exact
  worker attachment, exit code, and elapsed time in `routes.sqlite3`, supports resumed
  turns, and returns the child's exit status (#159). Native lifecycle hooks now record
  Antigravity `invoke_subagent` child IDs and targeted kills, synchronous Claude `Agent`
  completion, and Codex `close_agent` completion in the same store.

- Bind CLI worker PIDs separately from their coordinator with `agr attach --worker-pid`
  and recognize worker PIDs passed by existing `--pid` callers (#157). Worker exit now
  leaves the live coordinator's route `done` and eligible for a Stop reminder until settled.

- Bump the package, native plugin manifests, and quickstart installation pointers to `0.7.3` (#161).

## 0.7.2 — 2026-12-01

- Keep `N routed` (`routed_count`) aligned with live active delegated workers and prevent
  `agr hook` from hijacking unrelated conversations (#153):
  - Extend Antigravity `hooks.json` `PostToolUse` to match `run_command|swarm|manage_subagents`.
    When a native `swarm` worker is killed (`action = "kill"`), `manage_subagents` runs
    `Action = "kill_all"`, or a synchronous CLI worker (`codex exec`, `claude -p`, `agy -p`)
    exits, `agr hook post-tool` appends a non-close `agroute-route-ended-v1` event (and rebinds
    custom `swarm` `action = "add"` roster names from default `"task-worker"`). When a CLI worker
    command is backgrounded and still running at `PostToolUse` time, `agr hook post-tool` records
    the worker's kernel-verified `worker_process` (`{pid, start_token, boot_id}`, surfaced in
    `agr list --json`, `agr show`, and `agr tui`) so `routed_count` drops automatically as soon as
    the worker exits and rises again if a `codex exec resume` turn starts on the same open route.
  - Routes whose worker has finished without an observation or explicit `agr close` now report
    `route_status = "done"` (`done*` when `needs_review` or `cap_met == false`) with
    `outcome = null` (`OUTCOME = —`), removing finished workers from `routed_count` while still
    holding credit calibration anchors and participating in `Stop` / `SessionEnd` unobserved-route
    checks until `howhard observe` or `agr close` lands.
  - Scope `agr hook post-tool` `owner_session` backfilling strictly to new route IDs emitted in
    the output of `agr plan` or `agr close --switched-to` (excluding input argument IDs), so
    read-only `agr list`, `agr show`, or inspection commands in another conversation never claim
    unowned routes.
  - Require explicit `fullyIdle: true` and treat `executionNum > 0` alongside `continuationActive`
    as an already-nudged turn in Antigravity `agr hook stop`, matching `protojson` `omitempty`
    encoding when background tasks or subagents are still running.
- Bump the package, native plugin manifests, and quickstart installation pointers to `0.7.2` (#155).

## 0.7.1 — 2026-12-01

- Track conversation-scoped `owner_session` (`{host, session_id}`) consistently across both
  `native` and `cli` routes and bundle cross-host plugin lifecycle hooks (`hooks.json` for
  Antigravity and `hooks/hooks.json` for Claude Code and Codex) so abandoned or canceled
  conversations inside multi-day host daemons (`agy -c`, `codex app-server`, long-lived `claude`
  sessions) transition cleanly to `ROUTE = stale` without a wall-clock TTL (#149):
  - `agr plan` (and `agr close --switched-to`) automatically captures `owner_session` from
    `--session-id` / `AGROUTE_SESSION_ID`, `ANTIGRAVITY_CONVERSATION_ID`, `CODEX_THREAD_ID` /
    `CODEX_SESSION_ID`, or `CLAUDE_SESSION_ID`, and `agr tui` / `agr show` display `Owner session`
    alongside `Owner PID`.
  - Added fail-open `agr hook {session-start,post-tool,stop,session-end} [--host
    {agy,claude,codex}]`: exports `AGROUTE_SESSION_ID` via `$CLAUDE_ENV_FILE` on `SessionStart`,
    backfills `owner_session` on `PostToolUse`, ignores Antigravity `Stop` events while
    `fullyIdle == false` (background subagents/tasks running), nudges once on normal completion with
    open routes across any registered repository, and records non-terminal `agroute-route-stale-v1`
    events (releasing unspent credit reservations) on `USER_CANCELED`, `ERROR`, repeated idle stop,
    or `SessionEnd`.

- Keep `N routed` in `agr tui` and `agr list` accurate without imposing a wall-clock TTL on
  long-running agents (#147):
  - Unplanned `howhard` decision receipts without an `agr plan` record (`hh-*`) now carry
    `route_status = null` (`ROUTE = —`, `execution_mode = "direct"`) and no longer increment
    `routed_count`; observed standalone `howhard` runs remain visible in history.
  - `agr plan` automatically captures kernel-verified `{pid, start_token, boot_id}` metadata
    (`owner_process`) for the owning coordinator or session process (walking past transient
    shell/launcher wrappers, checking `/proc/<pid>/stat` start-time ticks + `boot_id` on Linux
    with `ps` fallback on POSIX, and treating zombie processes as exited). `--pid <PID>` overrides
    capture at plan time, and `agr attach <route_id> --pid <PID> [--json]` (`Router.attach_route`)
    rebinds an active route to a dedicated worker or runner PID. Unclosed, unobserved routes stay
    `routed` / `review` indefinitely while `owner_process` is alive and transition to `ROUTE =
    stale` at read time once it exits (still upgrading to `done` if observed or closed later).
  - `agr plan --replaces <route_id>` (`Router.plan(..., replaces=...)`) hands off the replaced
    route's in-flight credit reservation during replacement checks and atomically closes the old
    route as `switched` (`superseded_by = <new_route_id>`) when the replacement plan succeeds.

- Keep Antigravity routes available when a quota window has not started yet (`100%` remaining
  with `1970-01-01T00:00:00Z`), normalizing unstarted buckets across `/usage` JSON commands,
  `/usage` tabular `response` text, `statusLine` `quota` payloads, and persisted stores to
  `used_pct = 0.0`, `reset_at = null`, and `status = "not_started"` (judged fresh by observation
  time until first use sets a real `reset_at`, while marking epoch resets below `100%` remaining
  as `"invalid"`). Isolate unparseable, stale, or expired quota buckets to candidates whose
  `resolve_quota_group` / `resolve_quota_pools` consume that `quota_group`—recording the
  per-bucket reason in `excluded` without raising an agent-wide probe failure or infrastructure
  incident when another bucket on the provider is fresh—while keeping agent-wide exclusions for
  authentication failures, command failures, missing evidence, and global rate limits (#141).
- Ship a short, trigger-only root `AGENTS.snippet.md` to paste into a consumer `AGENTS.md` or
  `CLAUDE.md`, replacing the numbered list of `agr` and `howhard` commands. Commands and flags
  stay in the `agroute` skill, so consumer instructions no longer need editing when they change.
  The installation guide and quickstart include the file verbatim and the README links to it.
  The source distribution and the strict Antigravity validation payload include it, and the
  `test` extra now requires `setuptools>=77` so tests can build the sdist without network
  access (#139).
- Bump the package, native plugin manifests, and quickstart installation pointers to `0.7.1` (#151).

## 0.7.0 — 2026-11-27

- Align with `howhard` 6.0.0, which routing now requires (#135). Every candidate cell from
  `agr candidates` and `agr inventory` carries an `agent` label; earlier `howhard` releases
  refuse it. `agr plan` recognizes `howhard-decision-v11` and, like `howhard`, checks live
  available credit against the larger of `needed_credit_usd` and `credit_p80_usd`, both for the
  chosen cell and for a host-affinity override, naming `credit_p80_usd` in the refusal when it
  is the bound. A plan that passed on its average credit alone can now be refused. The
  reservation still holds the average, or `credit_p80_usd` when there is no average. Execution
  plans, route records, `agr list --json` and `agr show --json` include `credit_p80_usd`;
  receipt summaries also keep `agent`, `tier`, `pi` and `host`. Documented routing commands
  pass `--host` to `howhard context` / `howhard pick`, and the `agy-print-v1` and
  `agy-transcript-v1` usage collectors ship in `howhard` 6.0.0 for Antigravity 1.5.18.
- Fix credit calibration across route boundaries. A usage probe taken while a routed execution
  is still running (such as the `agr tui` auto-probe or a concurrent `agr candidates` call) now
  keeps the calibration anchor at the previous snapshot instead of advancing it and discarding
  the run's quota increase; the first snapshot after the run ends calibrates the whole span.
  An execution that began before the anchor snapshot no longer has all of its credit
  attributed to the later part of its quota increase, which inflated the calibrated ceiling or
  caused false outlier rejections; that interval is skipped. A route that is never observed or
  closed skips only the interval it overlapped, so it cannot block later intervals (#130).
- Share quota-credit calibration across repositories: unless a state directory is explicitly
  selected, `credit_calibration.json` now lives in the user spool
  (`${AGROUTE_SPOOL_DIR:-${XDG_DATA_HOME:-~/.local/share}/agroute}`) with updates serialized by
  `credit_calibration.lock`, so quota snapshots and observations from different repositories
  calibrate the same account-wide pools. Until that file exists, it is seeded from existing
  per-repository stores, which are left unchanged. `--state-dir` / `AGROUTE_STATE_DIR` stores
  stay isolated, and a spool that cannot be written skips calibration updates without failing
  usage commands (#129).
- Emit the resolved target cell's price on `agroute-execution-plan-v1` as `rate_card` (the
  `howhard-rate-card-v1` object, or `null`) plus `usd_per_mtok` for blended prices, and freeze it
  on the `routes.sqlite3` route record returned by `agr list --json` and `agr show --json`, so
  usage manifests no longer depend on a price lookup after the run. `agr close --switched-to`
  prices the continuation route offline in the same way, and its `howhard_cell.model` now follows
  `namespace_separator`. An unreadable `prices.json` never blocks planning or closing; the cell
  stays unpriced with a warning (#128).
- Reconcile `agr close --credit-usd` with the route's `howhard` observation (matched by
  `decision_id` or `--obs`) during credit calibration. The close credit now fills a missing or
  zero measurement instead of being ignored with `--obs`, or added beside a receipt-matched
  observation as a duplicate `close:<route_id>` entry that either blocked the interval or counted
  the execution twice. A positive `howhard` measurement is kept (#128).
- Document pricing `howhard usage collect` / `howhard usage attach` manifests with the plan's
  frozen `rate_card`, including the `agy-print-v1` and `agy-transcript-v1` collectors tracked in
  `xu-hao/howhard#156` (#128).
- Bump the package, native plugin manifests, and quickstart installation pointers to `0.7.0` (#136).

## 0.6.9 — 2026-11-25

- Split active in-flight `agr plan` reservations out of the `agr tui` `#quotas` `$RSV(nom)` column
  into a new `$LIVE` column (`—` when none), so `$RSV(nom)` shows only the configured dollar
  reserve, and compute `%RSV(eff)` as `$RSV(eff) / $CAP` so live reservations are no longer
  dropped from `%RSV(eff)` and `%LEFT` when the percentage cutoff reserve dominates. The detail pane
  lists nominal and live reserves separately (`nominal 10% / $5.00 · live $3.00 -> effective 13% /
  $13.00`) (#123).
- Bump the package and native plugin manifests to `0.6.9` (#125).

## 0.6.8 — 2026-11-24

- Support `howhard` 5.0.0 by recognizing `howhard-decision-v10` receipts alongside `v7`, `v8`, and
  `v9` in `_CREDIT_COST_SPLIT_FORMATS` (`router.plan()`), updating the `agroute` skill, workflow
  reference, quickstart, and canonical documentation for `howhard context --auto-decide` warm
  prototype routing and conditional `baseline_request` evaluation (`--llm off` no longer required on
  `context`/`retrieve`/`decide`), guarding `rich.text.Text` alongside `textual` in `agroute.tui` so
  non-TUI CLI entry points and `--no-deps` wheel verification succeed without `rich`, synchronizing
  `AGENTS.md`, and bumping the package and native plugin manifests to `0.6.8` (#121).

- Stack `host_reserve_pct` on top of the base percentage cutoff reserve (`100% - eff_lim`) in
  calibrated credit budgets (`resolve_calibrated_quota_credit`, `build_agent_calibration_summary`,
  and `resolve_model_quota`) and align `agr tui` `_calibration_for_view` across both `target` and
  `host` roles so `credit_budget`, `reserve_credit_usd`, `available_credit_usd`, `$RSV(eff)`, and
  `$LEFT` hold back `base` on `target` and `base + host` on `host` consistently with dollar credit
  reserves. Issue #115 tracks calibrated percentage reserve stacking.

## 0.6.7 (2026-11-23)

- Detect ChatGPT Pro 100 from Codex `prolite` quota reports and show `pro-100` in the
  quota dashboard. Issue #118 tracks Pro 100 detection and its subscription preset.

## 0.6.6 (2026-11-23)

- Release agroute 0.6.6 with synchronized package, plugin, and quickstart installation
  versions. Issue #116 tracks the release metadata, distribution validation, PyPI publication,
  and GitHub release.

- Reserve `BLOCKED` (`bold red`) and the `lim` badge in `agr tui` strictly for quota,
  rate-limit, and credit-reserve exhaustion, displaying `LOGIN` (`bold dark_orange`) in
  `#route-status`, `#quotas` `STATUS`, and `#route-detail` (and `<agent> login` in quota
  badges) when CLI authentication is expired or logged out. Issue #113 tracks separating TUI
  login status from quota blocks.

## 0.6.5 (2026-11-23)

- Release agroute 0.6.5 with synchronized package and plugin versions. Issue #111 tracks
  the release metadata, distribution validation, and GitHub release.

- Detect expired and logged-out Claude CLI authentication (`AgRouteAuthError`) via
  `claude auth status`, stream-json/text `usage ingest`, unauthenticated `/usage` output, and
  passive `$CLAUDE_CONFIG_DIR/projects/*.jsonl` transcript discovery without reading credential
  files; stop routing refresh for auth errors after 1 attempt with an actionable
  `claude auth login` exclusion reason, mark `claude` and all its models ineligible in
  `Router.usage_show()` and `BLOCKED` in `agr tui`, supersede old transcript auth events after
  valid turns or successful probes, and recover immediately on the next routing call or TUI
  probe once logged back in without waiting out the 30-minute staleness window. Issue #107
  tracks expired and logged-out Claude authentication handling.

## 0.6.4 (2026-11-22)

- Release agroute 0.6.4 with synchronized package, plugin, and quickstart installation
  versions. Issue #105 tracks the release metadata, distribution validation, PyPI publication,
  and GitHub release.

- Order rows in the `agr tui` `QUOTAS` `DataTable` (`#quotas`) left-to-right across
  `POOL -> ROLE -> WIN` so that under `role filter: all` each pool groups its `target` rows
  (`5h`, then `7d`) before its `host` rows (`5h`, then `7d`) while preserving all 15 columns
  and single-role filter ordering. Issue #103 tracks the `QUOTAS` table row ordering.

## 0.6.3 (2026-11-22)

- Release agroute 0.6.3 with synchronized package and plugin versions. Issue #101 tracks
  the release metadata, distribution validation, PyPI publication, and GitHub release.

- Expand the `agr tui` `QUOTAS` `DataTable` (`#quotas`) to 15 columns (`POOL`, `PLAN`, `ROLE`,
  `STATUS`, `WIN`, `%USED`, `%RSV(nom)`, `%RSV(eff)`, `%LEFT`, `$CAP`, `$USED`, `$RSV(nom)`,
  `$RSV(eff)`, `$LEFT`, `RESETS`), showing both `target` and `host` `ROLE` rows by default
  (`role filter: all`, cycled via `H` across `all`, `target`, `host`, `agy`, `claude`, and
  `codex`), reconciling nominal percentage and dollar reserves (plus active `+$live` in-flight
  reservations) into effective `%RSV(eff)` / `$RSV(eff)` and `%LEFT` / `$LEFT`, and detailing
  additive `host` reserve components in `#route-detail`. Issue #99 tracks the `ROLE` rows and
  nominal-versus-effective reserve columns in `agr tui`.

## 0.6.2 (2026-11-22)

- Release agroute 0.6.2 with synchronized package and plugin versions. Issue #97 tracks
  the release metadata, distribution validation, PyPI publication, and GitHub release.

- Replace the inline `#quota-strip` header and text-dump `u` usage modal in `agr tui` with a
  dedicated, cursor-navigable Textual `DataTable` Quotas view (`#quotas`, toggled with `u` or
  `Tab`) featuring auto-sized columns (`POOL`, `PLAN`, `STATUS`, `WIN`, `%USED`, `%RSV`, `%LEFT`,
  `$CAP`, `$USED`, `$RSV`, `$LEFT`, `RESETS`), Rich-styled status cells, a 6-line pool/agent
  detail summary in `#route-detail`, `Enter` for the full per-model `Agent Usage & Eligibility`
  breakdown modal, `H` host-perspective cycling, and concise per-agent status summaries in
  `#route-status` while restoring full vertical height to `#routes`. Issue #95 tracks the
  dedicated `DataTable` Quotas view.

## 0.6.1 (2026-11-22)

- Release agroute 0.6.1 with synchronized package and plugin versions. Issue #92 tracks
  the release metadata, distribution validation, and GitHub release.

- Tighten `agr usage show` (`Router.usage_show()`) so `eligible_as_target`,
  `target_exclusion_reason`, `eligible_as_host_native`, and `host_native_exclusion_reason`
  honor post-reserve credit exhaustion (`min_remaining_credit_usd`, `host_reserve_credit_usd`,
  `host_reserve_pct`), active in-flight reservations, and per-surface candidate/pool exhaustion,
  expose per-agent `quota_limits` and `host_credit_calibration`, and replace single-line TUI
  status-bar quota badges with a host-aware multi-pool quota ledger (`#quota-strip`, cycleable
  via `H`) showing percentage and credit `USED` / `RSV` / `LEFT` alongside window reset
  countdowns. Issue #89 tracks post-reserve `usage_show` eligibility and the TUI quota ledger.

## 0.6.0 (2026-11-21)

- Release agroute 0.6.0 with synchronized package and plugin versions. Issue #76 tracks
  the release metadata, distribution validation, PyPI publication, and GitHub release.

- Remove automatic runtime migration and all legacy `plans.jsonl`, `routes.jsonl`, and
  `.howhard/decisions/*.json` awareness from `src/agroute/`, read `howhard` 4.0
  `<howhard_root>/payloads.sqlite3` (`zstd`-compressed `decisions.payload` blobs and indexed
  `decisions` summary columns) exclusively at runtime, accept 64-hex `decision_id` arguments
  on `agr plan --decision`, add `zstandard>=0.23` to runtime dependencies, and provide
  standalone offline `scripts/migrate-routes.py` (in the repository and source distribution,
  excluded from the wheel) to migrate and unlink verified pre-0.6 JSONL route stores under
  store identity and lock checks. Issue #86 tracks offline migration and `howhard` 4.0
  `payloads.sqlite3` integration.

- Store route and close events in `routes.sqlite3`, persist small decision summaries across
  processes instead of retaining large howhard semantic receipts in RAM, and limit the TUI to
  all active routes plus 200 completed rows by default (`--limit N`, `--all`), with complete
  counts, history, lookups, and calibration retained. Issue #83 tracks SQLite route storage,
  the decision-summary cache, and the UI-only cutoff.

- Separate agroute `ROUTE` lifecycle from howhard `OUTCOME` in monitoring, preserve review
  warnings as `done*`, and add `agr close` for raw-observation linking, cancellation, and
  unscored completion. Model switches can create linked continuation routes using
  `--switched-to`; closed routes reconcile quota credit and reservations. Issue #82 tracks
  route lifecycle, explicit closure, and independent howhard outcome attribution.

- Tighten routing quota freshness automatically when a usable window has less than
  `usage_low_headroom_pct` (default `20%`) remaining before its cutoff (down to
  `usage_low_headroom_stale_after_seconds`, default `60`s), record atomic in-flight credit
  reservations in `<state_root>/reservations.json` across consumed quota pools on `agr plan`
  (updated by measured `howhard` observations and released on fresh probes/clears/resets),
  and support tier-scoped host 429 refusals via `agr usage set --tier ... --rate-limited` and
  `agr usage ingest [--tier ...] --text ...` without poisoning partial probes for other
  windows. Issue #66 tracks headroom-scaled freshness, in-flight reservations, and host 429
  ingestion.

- Harden `"unlisted"` calling-agent price caching and expand the built-in rate catalog: shorten
  the default `"unlisted"` negative-cache TTL from 7 days to 1 day, require a live web lookup
  and non-empty `checked_sources` (`http://`/`https://` URLs) on new `"unlisted"` resolutions
  in `agr prices resolve` (while keeping legacy on-disk snapshots readable), let newer built-in
  catalog cards (`effective_at >= resolved_at`) supersede older `"unlisted"` entries in
  `resolve_price` and `needs_price_resolution`, and add verified built-in rates (effective
  `2026-11-21T00:00:00+00:00`) for `gemini-4-neon`, `gpt-6.2-astra`, and `gpt-6.2-sol`. Issue
  #73 tracks the unlisted-pricing safeguards and built-in catalog additions.

- Read `selection.cells`, `selection.cap_met`, and `selection.needs_review` (and fall back to
  `semantic.worlds.llm` when `selection.cells` is absent) from saved `howhard` decision
  receipts across `routes.py`, `router.plan()`, and `tui.py`, formatting `P_clean`/`P_loud`/
  `P_silent` mean panels and surfacing review state and selection costs in `agr tui` and
  `agr show`. Issue #77 tracks saved `howhard` receipt selection correlation.

- Validate configured candidate `rate_card.model` values at config load against the cell's
  emitted qualified model ID (`<agent><namespace_separator><model>`), refusing mismatches with a
  named `agents.<agent>.<surface>[i].rate_card.model` error, and emit a routing warning in
  `warnings` (and `# warning:` lines in TOML inventory output) when `[agents.<agent>.prices."<model>"]`
  matches no configured or discovered candidate on either surface of that enabled agent. Issue #32
  tracks these remaining price-catalog follow-ups (Items 2, 5, and 6 shipped in `v0.3.1`, and Item 1
  was superseded by offline calling-agent price resolution in #41).

- Support `howhard` 3.4's `interrupted` outcome and `howhard-decision-v8`/`v9` receipts across
  route correlation (`routes.py`), credit calibration (`calibration.py`), execution planning
  (`router.py`), CLI filtering (`agr list --state interrupted`), TUI styling/details/help
  (`tui.py`, including failure/interruption `cause`), and agent skills. Also correlate flushed
  `howhard` observations from `outcomes.jsonl` alongside `pending.jsonl` (including cross-file
  `amends` chains). Issue #74 tracks `howhard` 3.4 outcome, receipt, and flushed-log integration.

- Show estimated quota credit alongside percentages in `agr tui`: status-bar agent badges
  display compact 5h/7d remaining credit estimates when calibrated, and the `u` Usage &
  Eligibility modal shows estimated used/ceiling/remaining (and reserve) credit on agent
  5h/7d lines, a per-pool `Estimated credit pools` summary, and per-window remaining credit
  on per-model quota lines. Issue #71 tracks estimated credit display in the TUI.

## 0.5.2 (2026-11-18)

- Release agroute 0.5.2 with synchronized package and plugin versions. Issue #69 tracks
  the release metadata, distribution validation, PyPI publication, and GitHub release.
- Keep a fixed amount of quota credit in every window with per-agent `host_reserve_credit_usd`,
  applied while the agent is the routing root, and `min_remaining_credit_usd`, applied for any
  root; both default to `0.0`. Each window holds back the larger of the percentage reserve and
  the credit reserve, never their sum, and `credit_calibration` reports that amount as
  `reserve_credit_usd`. Exclusion reasons and plan refusals name the amount held back; the
  ` after N USD reserve` suffix also appears for existing configurations that set only
  `host_reserve_pct`, so the text of those exclusion reasons changes. A window without a known
  credit ceiling keeps its percentage limits with a warning, and `agr inventory` TOML output
  carries each warning as a `# warning:` comment line. Issue #67 tracks credit-denominated
  reserves.

## 0.5.1 (2026-11-17)

- Release agroute 0.5.1 with synchronized package and plugin versions. Issue #64 tracks
  the release metadata, distribution validation, PyPI publication, and GitHub release.
- Reconcile newer passive Codex and Antigravity usage windows and refresh stale TUI
  usage in the background, with a manual `P` probe. Issue #62 tracks live usage refresh.

## 0.5.0 (2026-11-14)

- Release agroute 0.5.0 with synchronized package and plugin versions. Issue #60 tracks the
  release metadata, distribution validation, PyPI publication, and GitHub release.
- **Breaking:** Rename the installed console command from `agroute` to `agr`, while keeping
  the Python package/module and native plugin/skill name `agroute`. Issue #58 tracks the
  command rename and its compatibility boundaries.
- Separate metered quota feasibility (`credit_budget` and `needed_credit_usd`) from full
  session-cost comparison (`session_cost_usd`) in `howhard-decision-v7` receipts supported by
  howhard 3.2+. Issue #50 tracks this cost-versus-credit contract across configuration, routing,
  calibration, user interfaces, and documentation.
- Add routing and usage guides, a technical report, a real-work evaluation guide, and the
  initial two-color geometric branching mark. Issue #48 tracks that documentation and mark work.
- Extend the mark to two levels with a geometric black-and-white branching route. Issue #52
  tracks the two-level mark.
- Restore the routing logo's three first-level branches and split only the middle branch into
  three more. Issue #54 tracks that logo revision.
- Remove the routing logo's center dot while preserving its branches and endpoint dots. Issue
  #56 tracks that logo revision.

## 0.4.0 — 2026-11-13

- Enforce all overlapping quota pools generically via `AgentAdapter.resolve_quota_pools`
  (returning primary plus overlapping `shared` pool on `ClaudeAdapter`), enforcing
  `exclude_quota_groups`, window rejections, and session/weekly usage caps across every
  consumed pool in `resolve_model_quota` and capping `credit_budget` to the tightest
  `remaining_usd` across all consumed pools in `resolve_calibrated_quota_credit` (#43).
- Replace third-party network price snapshots with a 100% offline calling-agent pricing
  callback (`price_request` in `candidates --json`, `inventory --json`, and
  `agroute prices pending`, fulfilled via `agroute prices resolve --file <path>` and inspected
  via `agroute prices show` in `<state_root>/prices.json` `agroute-price-snapshot-v2` with
  `"priced"` [30d TTL], `"alias"` [30d TTL], and `"unlisted"` [7d TTL]), preserve model
  `display_name` during discovery, emit a plain JSON candidate list on `agroute candidates`
  without `--json` for `howhard --candidates`, add built-in `gemini-4-hydrogen`
  (`$1.50 / $7.50 / $0.075` per 1M tokens) and `openai-oss` `gpt-oss-120b` pricing, and clamp
  Antigravity `swarm` worker `name` slugs to at most 24 characters without trailing hyphens (#41).
- Calibrate 5-hour (`session_5h`) and weekly (`weekly_7d`) subscription credit-pool ceilings
  empirically per `(agent, effective_plan, pool_group, window)` in
  `<state_root>/credit_calibration.json` by matching non-resetting quota intervals
  (`delta_used_pct >= 0.25`, `<600s` `reset_at` jitter tolerance) against completed `howhard`
  observations (`cost_usd > 0`, no straddling in-flight routes) using empirical Bayes shrinkage
  (`F0 = 0.20`, `[0.1 * C_prior, 10.0 * C_prior]` outlier filter, `F_max = 2.0` forgetting cap)
  while keeping explicit `[agents.<name>].credit` overrides exact and surfacing calibration
  metadata in `usage show`, `candidates`, and `inventory` (#41).
- Auto-detect native subscription plans (`plan = "auto"` default across `agy`, `claude`, and
  `codex`), expand `agy` presets with `"ultra-100"`, `"plus-8"`, and `"free"`, persist
  `detected_plan` in `usage.json` and the shared probe cache (from Antigravity `statusLine`
  `plan_tier`, Claude `claude auth status` `planTier` / `subscriptionType`, and Codex
  `rateLimits.planType`), expose `detected_plan` and `effective_plan` in `usage show` and
  `models`, and add `agroute config show` and `agroute config set-plan <agent> <plan> [--user | --project]` (#39).
- Add subscription plan presets (`plan = "pro-20" | "ultra-200"` on `agy`,
  `"pro-20" | "max-5x" | "max-20x"` on `claude`, and `"plus-20" | "pro-200"` on `codex`,
  with aliases), optional `[agents.<name>.credit]` overrides, and `exclude_quota_groups`
  (such as `["3p"]`) to `[agents.<name>]` configuration (#37).
- Compute remaining schedulable credit across both 5-hour (`session_5h`) and weekly
  (`weekly_7d`) quota windows (`available_usd = min(rem_5h, rem_7d)` after `host_reserve_pct`),
  attach `credit_budget` to `resolve_model_quota`, `usage show`, `models`, `candidates`, and
  `inventory`, exclude exhausted (`available_usd <= 0`) or unpriced models when `credit_budget`
  is active, and verify `needed_credit_usd <= available_usd` against live quota state in
  `agroute plan` (#37).

## 0.3.1 — 2026-11-12

- Delegate Antigravity native routes through the `swarm` tool at the selected model and
  effort (#33). With `--host agy`, `candidates` now offers every `agy models` cell natively
  (for example `agy/claude-opus-5-5-high` at `high`) instead of the abstract `agy/pro`,
  `agy/flash` and `agy/flash_lite` tiers, and `plan` emits
  `swarm{action: "add", name, model, workspace, brief}` for a concrete slug. A tier listed
  explicitly in `native_candidates` still plans `invoke_subagent`, which has no effort
  control. Explicit Antigravity `native_candidates` may now be concrete model slugs.
- Replace an Antigravity agent's stored quota-window set when a complete `/usage` report
  arrives (`status: "SUCCESS"` with quota evidence on every group and bucket), dropping
  removed plan tiers such as `argon`, `argon-weekly`, and `gemini-argon-wtu-weekly` across a
  plan change so Argon models resolve against the combined Gemini quota (`gemini-weekly` /
  `gemini-5h`) when no separate Argon bucket is reported, while partial or failed reports
  preserve existing valid tiers (#35).
- Clear the shared live usage cache (`$XDG_DATA_HOME/agroute/live_usage_cache.json`) for the
  cleared agent(s) on `agroute usage clear [--agent X]` so cleared tiers cannot repopulate on
  subsequent reads (#35).
- Add built-in catalog rate cards for `gemini-4-carbon` (#33) and for `claude-opus-4-5`,
  `claude-sonnet-4-5`, `gemini-3.7-flash`, `gemini-3.6-flash`, and `gemini-3.1-pro` (#35),
  verified against official Anthropic and Google Cloud pricing.
- Document how to read a native `swarm` worker's actual token usage from its conversation
  transcript (#33).

## 0.3.0 — 2026-11-12

- Price emitted candidates without configuration (#30). `candidates` and `inventory` attach
  a per-token `howhard-rate-card-v1` `rate_card` to every cell they can price, so `howhard`
  can compare worker cost across agents.
  - **Built-in catalog.** A hardcoded catalog of Anthropic, OpenAI and Google list prices,
    verified at 2026-11-12T02:18:20Z and cited to each provider's pricing page. It covers
    Claude models, Codex `gpt-6*` models and Antigravity CLI models. An Antigravity model
    resolves by stripping exactly its `-<effort>` suffix, and `claude-*` through Antigravity
    reuses the Anthropic card. Published scheduled price changes take effect on their dates.
  - **Guesses and third-party rates.** Antigravity's native tiers carry labelled guesses:
    a `source` starting `guess:` and `version = "agroute-guess-2026-11-12"`. `gpt-oss-120b`
    uses OpenRouter's third-party listed rate.
- Add per-model user prices, `[agents.<agent>.prices."<model>"]`, alongside discovery (#30).
  An entry is `usd_per_mtok` alone or all six rates; agroute refuses partial, unknown or
  negative entries at config load. Precedence, highest first:
  1. a candidate's own price;
  2. a per-model price;
  3. the later-effective of the refreshed snapshot and the built-in card, with the built-in
     card winning a tie;
  4. unpriced.
- Add `agroute prices refresh` (#30). It fetches OpenRouter's model listing through an
  explicit ID map and applies the built-in category rules. It writes an atomic snapshot to
  the state directory and reports per-model drift. It makes three bounded attempts and then
  fails clearly, keeping the previous snapshot. Routing never fetches.
- `agroute inventory` TOML output keeps a cell's `rate_card` instead of dropping it (#30).

## 0.2.3 — 2026-11-10

- Refresh missing, stale, and expired known quota evidence before routing, with bounded
  attempts and provider-specific failure exclusions. Partial reports cannot refresh other
  scopes; unreported windows stay unknown (#25).

## 0.2.2 — 2026-11-09

- Fix structured Claude model/surface scopes and skip malformed limit entries with
  warnings while applying recognized entries. Honor scoped and shared rejected limits,
  including events without percentages, with visible exclusion/reset reasons (#21).
- Reconcile newer quota/accepted evidence so restored plan access works before an old
  reset, preserve genuine measured counters, and distinguish old transcript replay from
  a new identical rejection. Expose probe failure times and configurable Claude usage
  staleness warnings; unknown percentages remain null (#21).

## 0.2.1 — 2026-11-09

- Emit every supported effort for every current model, in canonical effort order, and
  remove numeric model and inventory caps. Claude main/quick-select models, visible
  newest-generation Codex models, and all Antigravity CLI models remain eligible,
  subject to existing quota filters and explicit surface overrides. Low/max cells
  can now be resolved by `plan`; quota exclusions retain their reasons (#19).

## 0.2.0 — 2026-11-09

- Provide pre-rendered non-interactive CLI fallback in `agroute plan` execution plans and skill
  instructions (`skills/agroute/SKILL.md`) for immediate recovery when native subagent delegation
  fails at launch due to client concurrency or slot limits, with raw native attribution (#17).
- Refactor agent-specific candidate discovery, tool invocation planning, live quota telemetry
  discovery, zero-token probing, and quota bucket resolution into an extensible `AgentAdapter`
  interface with dynamic dispatch via `AgentRegistry` (`agroute.adapters`, `get_adapter`,
  `register_adapter`), replacing procedural branching across router, discovery, and usage modules (#15).
- Discover available models and supported reasoning efforts dynamically at runtime from locally
  installed agents (`~/.codex/models_cache.json` for Codex, `~/.claude/cache/model-catalog/`
  for Claude Code, and `agy models` for Antigravity) instead of shipping hardcoded model lists
  in `default_config.toml`, and expose `agroute models [--refresh] [--json]` (`Router.models()`) (#11).
- Add `agroute tui`, `agroute list`, and `agroute show <id>` to inspect realtime and historical
  model routes across repositories, correlating `<state_root>/routes.jsonl` with `.git/howhard/`
  decisions and outcomes alongside live agent quota and eligibility state (#13).
- Resolve per-model quota windows (`session_5h`, `weekly_7d`, `quota_group`, `eligible`, and
  `exclusion_reason` under `agents.<name>.models` in `agroute usage show`, `agroute models`,
  `agroute candidates`, and `agroute tui`) using zero-token built-in probes (`agy --output-format
  json -p /usage`, `claude -p /usage --output-format stream-json --verbose`, and `codex app-server`
  `account/rateLimits/read`), local session log discovery, `-p <prompt>` argument ordering for
  `agy`, and a writable sandbox state-root fallback when `.git/` is mounted read-only.

## 0.1.0 — 2026-11-08

- Build `agroute` (`agroute` CLI, Python `Router` API, and native plugin manifests for
  Codex, Claude Code, and Antigravity) to route delegated tasks across local coding agents
  within live usage limits.
- Track per-agent (`codex`, `claude`, `agy`) quota windows (`session_5h`, `weekly_7d`, and
  model-tier limits) and rate-limit cooldowns from native command and event-stream outputs
  (`agroute usage show|set|ingest|probe|clear`) with automatic reset-window expiration.
- Emit `howhard` 2.1+-compatible candidate lists (`agroute candidates`) and named
  `[inventories]` (`agroute inventory`) with provider-qualified `<agent>/<model>` identities,
  separating `native_candidates` (when `target == host`) from `cli_candidates` (when
  `target != host`).
- Resolve `howhard` decision receipts (`agroute plan`) into deterministic
  `agroute-execution-plan-v1` payloads (`invoke_subagent`, `Agent`, or `spawn_agent` when
  `target == host`; `codex exec`, `claude -p`, or `agy -p` when `target != host`), with
  configurable `host_affinity_epsilon` and explicit `howhard observe` feedback guidance.
