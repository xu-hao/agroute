# Quickstart

You need Python 3.11+, a POSIX shell (Linux/macOS) or PowerShell (Windows 10/11;
Windows PowerShell 5.1 or PowerShell 7+, no WSL required), Git, and a current Codex,
Claude Code or Antigravity client with native plugin support. Linux and macOS require
`howhard` 7.0.0+ (`7.3.0+` for fixed-effort `effort = null` routes). Windows requires
`howhard` 7.4.0 or later because earlier versions cannot run on Windows.

## Install the backend

Run these commands from the project where you want to use `agroute`.

Linux / macOS:

```sh
python3 -m venv .venv-agroute
. .venv-agroute/bin/activate
python -m pip install "https://github.com/xu-hao/agroute/releases/download/v0.23.0/agroute-0.23.0-py3-none-any.whl" "howhard>=7.0.0"
agr --version
```

Windows (PowerShell):

```powershell
py -3 -m venv .venv-agroute
.\.venv-agroute\Scripts\Activate.ps1
python -m pip install "https://github.com/xu-hao/agroute/releases/download/v0.23.0/agroute-0.23.0-py3-none-any.whl" "howhard>=7.4.0"
agr --version
```

If PowerShell says that running scripts is disabled, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` before `Activate.ps1`, or skip the
activation and call `.\.venv-agroute\Scripts\python.exe` and `.\.venv-agroute\Scripts\agr.exe`
directly.

Expect `agr 0.23.0`. The Python package is available on
[GitHub Releases](https://github.com/xu-hao/agroute/releases/tag/v0.23.0).

Keep this environment active and start your coding agent from the same shell so it
can find `agr` and `howhard`. If an existing GUI session cannot find it, configure
the absolute path to your project's `.venv-agroute/bin/agr` (Linux/macOS) or
`.venv-agroute\Scripts\agr.exe` (Windows); reopening a GUI does
not activate the shell's environment. On Windows, user configuration and project
approvals live under `%APPDATA%\agroute` and shared spool/cache data under
`%LOCALAPPDATA%\agroute`; see {ref}`native Windows support and limits <native-windows-support>`.

## Install the native plugin

The Python package supplies the backend. The native plugin supplies the `agroute`
routing skill. Install the plugin through your agent's own plugin manager.

Codex:

```sh
codex plugin marketplace add xu-hao/agroute
codex plugin add agroute@agroute
```

Claude Code:

```sh
claude plugin marketplace add xu-hao/agroute
claude plugin install agroute@agroute
```

Antigravity:

```sh
agy plugin install https://github.com/xu-hao/agroute
agy plugin list
```

These commands use the user's plugin environment. Claude Code also supports explicit
`--scope project` or `--scope local` for both marketplace addition and installation.
Reopen the agent if the skill is not visible. Backend and plugin updates are separate;
see [native installation and lifecycle](skills.md) for update and scope commands.

## Use agroute on a real task

Give the coordinating agent an authorized task and ask it to use `agroute` and `howhard`
before starting a worker. For example:

> Use agroute and howhard for this task: repair transaction rollback and verify its
> failure boundary. Inspect or refresh live agent quota state, emit eligible
> provider-qualified candidates for this host, obtain an independent baseline and
> consult memory in howhard, resolve the execution plan, execute the work, record the
> actual outcome and measured usage under a stable execution ID, then update memory.
> Report exhausted quotas or unsupported controls.

Explicit skill invocation is `$agroute` or `/skills` in Codex, `/agroute:agroute` in
Claude Code, and `/agroute` in Antigravity. Codex can also activate the skill when the
task matches its description. Installing the plugin does not make every worker start
run it automatically.

For persistent use across tasks, copy this {ref}`coordinating-agent instruction <require-agroute-before-delegation>`
into your project's `AGENTS.md` or `CLAUDE.md`:

```{literalinclude} ../AGENTS.snippet.md
:language: text
```

The agent updates or inspects live quota state (`agr usage`), writes the filtered
full eligible candidate list (`agr candidates --host HOST --output FILE`), calls
`howhard` to choose a provider-qualified `<agent>/<model>` and `effort`, and resolves
the decision into an `agroute-execution-plan-v1` payload (`agr plan --host HOST --decision FILE`):

```sh
agr usage show --json
agr candidates --host agy --output /tmp/task-candidates.json --json
```

Before passing candidates to howhard, inspect the `candidates --json` envelope.
If `price_request` is non-null, follow its resolution contract, apply the response
with `agr prices resolve --file PRICE_RESPONSE.json --json`, and emit candidates
again. The {ref}`price resolution contract <calling-agent-price-resolution>` defines
priced, alias and unlisted responses.

Each candidate carries an `agent` label, which `howhard` 6.0.0+ stores with the cell. Pass
`--host` to `howhard context` or `howhard pick` to name the agent that asks for the route;
use the same value as for `agr candidates --host`.

```sh
howhard context task --text-file /tmp/task.txt --candidates /tmp/task-candidates.json --host agy --auto-decide --seed 42 --json > /tmp/task-context.json
# If decision_id is returned directly, pass /tmp/task-context.json; otherwise complete any non-null baseline_request and reader stages with howhard retrieve/decide:
agr plan --host agy --decision /tmp/task-decision.json --prompt-file /tmp/task.txt --json
```

When `target_agent == host_agent`, `agroute` selects from `native_candidates` and emits
`execution_mode = "native"` with the host's native delegation tool (`swarm` for a
concrete model slug, or `invoke_subagent` for a configured tier, in Antigravity, `Agent` in Claude Code, or `spawn_agent` in Codex). When
`target_agent != host_agent`, `agroute` selects from `cli_candidates` and emits
`execution_mode = "cli"` with the target's non-interactive CLI command (`codex exec`,
`claude -p`, or `agy -p`). Honor `needs_review` before executing or accepting
silent-risk work.

For native Codex, supply the full brief when planning. Pass the returned parameters to
`spawn_agent` unchanged. The child receives `message` and no prior turns. If you omitted
the brief, add `message` ending in the invocation's `route_token` line. After a successful
spawn, {ref}`check the child link <codex-native-subagents>` with `agr show ROUTE_ID --json`.

## Record the outcome and learn

After actual execution, follow the `feedback` block in the resolved plan to record the
outcome in `howhard`. When `feedback.mode == "matched_receipt"`, replace `DECISION_ID`
with the returned receipt, `EXECUTION_ID` with a stable ID for that invocation, and
`OUTCOME` with `clean`, `loud` or `silent`:

```sh
howhard observe DECISION_ID OUTCOME --id EXECUTION_ID --json
howhard evidence EXECUTION_ID --raw --json
howhard memory learn-context EXECUTION_ID --json
```

When `feedback.mode == "raw_native"` (for example, when `host_affinity_epsilon`
selected an eligible native host route within `epsilon` of `howhard`'s cross-agent
choice), record raw native feedback with `howhard observe ... --native` using the
command template in `feedback.command_template` without attaching the unexecuted
cross-agent receipt. See {ref}`execution plan resolution <execution-plan-resolution>`
for the full protocol.

Apply the memory writer response with the exact revision and event key returned by
`howhard memory learn-context`:

```sh
howhard memory learn EXECUTION_ID --file WRITER_RESPONSE.json --expected-revision N --event-key EVENT_KEY --json
```

For cross-agent CLI runs that capture an owned JSONL stream (`codex-exec-v1` or
`claude-sdk-v1`), use `howhard usage collect` and `howhard usage attach` to attach
measured token usage to the recorded execution.

## Inspect project state, discovered models, and realtime routes

```sh
agr paths --json
agr models --json
agr usage show --json
agr candidates --host agy --json
agr inventory --host agy --name router
agr list
agr show <id>
agr tui
```

By default, `agroute` automatically discovers available models and reasoning efforts
from your installed agents (`codex`, `claude`, and `agy`) at runtime (`agr models`,
or `agr models --refresh` to refresh the Antigravity CLI cache). `agr tui`
opens a live terminal dashboard of `agr plan` executions and `howhard` routing
decisions across registered repositories, while `agr list` and `agr show <id>`
provide scriptable CLI access.

Git worktrees share repository state in `<git-common-dir>/agroute` while each task
captures its current checkout. Plain folders use local `.agroute`. One that `agr` did not create
needs {ref}`your approval <default-store-approval>` first. `paths` shows the
resolved locations; the {ref}`worktree state contract <worktree-state-contract>`
explains project identity checks and explicit `--state-dir` selection.
