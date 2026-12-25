# Routing, `howhard` selection, and execution plan workflow

## 1. Emit filtered candidates for the current host

Run from the current project directory with `agr` and `howhard` installed:

```sh
agr paths --json
agr models --json
agr candidates --host agy --output /tmp/task-candidates.json --json
```

Unless explicitly overridden in `agroute.toml`, `agroute` automatically discovers the live
available models and reasoning efforts from the installed `codex`, `claude`, and `agy` clients.
`--output` writes the full eligible candidate JSON array consumed by `howhard`'s
`--candidates` flag, while stdout prints the full `agroute-candidates-v1` envelope including
any `excluded` agents or model tiers and their quota exclusion reasons. Every candidate
cell carries an `agent` label (`codex`, `claude`, or `agy`), which `howhard` 6.0.0+ stores and
earlier releases refuse. Routing refreshes
missing, stale, or expired known quota evidence; a provider whose refresh fails after two
bounded attempts is excluded with a retry reason. Inspect or retry the provider before
using it; independently fresh providers remain available.

For Claude models with a recognized version (`claude-<family>-<major>[-<minor>]`), discovery
offers only the newest eligible version of a family, and on the native surface only the version
the `Agent` alias launches; `excluded` gives the reason for each version left out, and
`warnings` says when the launched version cannot be established. An explicitly configured
candidate list is offered as written.

Emitted cells carry a per-token `rate_card` when agroute can price their model. `agroute` is
100% offline for pricing and never fetches rates over the network: prices come from user/project
configuration, the saved prices written via `agr prices resolve --file <path>`
(`<state_root>/prices.json`, then the per-user shared `<spool_dir>/prices.json` that every
repository without an explicit state directory reads), or the built-in catalog. Some cards are labelled guesses, with a `source` starting `guess:`.
Whenever `agr candidates --host HOST --json` (or `agr prices pending --host HOST --json`)
returns a non-null `price_request`, inspect `price_request.unpriced_models` and fulfill
`price_request.contract` once before calling `howhard`:

```sh
# 1. Inspect pending unknown models (if not already read from `candidates --json`)
agr prices pending --host agy --json

# 2. Write resolutions (`"priced"`, `"alias"`, or `"unlisted"` with `checked_sources` after a live web lookup) and persist locally
agr prices resolve --file /tmp/task-price-resolutions.json --json

# 3. Re-emit candidates now that the saved prices are populated
agr candidates --host agy --output /tmp/task-candidates.json --json
```

Note that `agr candidates --host agy` WITHOUT `--json` prints the plain JSON candidate array
directly to stdout (matching `--output`) for `howhard --candidates` compatibility, whereas `--json`
prints the full `agroute-candidates-v1` envelope (`candidates`, `excluded`, `price_request`,
`credit_calibration`, and `warnings`). One unpriced cell turns `howhard`'s cost comparison off for
the whole inventory (or is excluded automatically when `credit_budget` is active). See the
rate-card and calling-agent callback contracts in `docs/reference.md`.

To generate a named `[inventories]` section for `howhard.toml` (`howhard` 6.0.0+ `--inventory`):

```sh
agr inventory --host agy --name router
```

## 2. Select a route with `howhard`

Use the calling-agent workflow of `howhard` 6.0.0+ (`--llm off` is not needed on `context`,
`retrieve`, or `decide`). Pass `--host HOST`, the same value as for `agr candidates --host`, to
`howhard context` or `howhard pick` so the receipt stores the agent that asked for the route.
Pass `--auto-decide --seed 42` to `howhard context` so warm
memory-free prototype routes complete in one step and return `decision_id` directly; otherwise
follow `context`, `retrieve`, and `decide`, evaluating each `baseline_request` in a fresh
stateless context only when non-null (when `baseline_request` is `null`, matched prototypes
already cover that stage's cells, so omit `filter` or `forecasts` and reason only over active
memories):

```sh
howhard context task --text-file /tmp/task.txt --candidates /tmp/task-candidates.json --host agy --auto-decide --seed 42 --json > /tmp/task-context.json
# If /tmp/task-context.json already contains "decision_id", use it directly as /tmp/task-decision.json.
# Otherwise complete retrieval, Stage 1 filter, and Stage 2 forecast (evaluating baseline_request independently only when non-null):
howhard retrieve REQUEST_ID --file /tmp/retrieval-queries.json --json
howhard decide FILTER_REQUEST_ID --file /tmp/filter.json --json
howhard decide FORECAST_REQUEST_ID --file /tmp/forecasts.json --seed 42 --json > /tmp/task-decision.json
```

Or use `howhard pick` (which completes warm memory-free prototype routes directly or uses a
configured provider adapter otherwise). `howhard` 6.0.0+ produces a `howhard-decision-v11`
receipt; `agr plan` also reads `howhard-decision-v7`, `v8`, `v9`, and `v10`:

```sh
howhard pick task --text-file /tmp/task.txt --candidates /tmp/task-candidates.json --host agy --seed 42 --json > /tmp/task-decision.json
```

## 3. Resolve the `howhard` decision into an execution plan

```sh
agr plan --host agy --decision /tmp/task-decision.json --prompt-file /tmp/task.txt --output /tmp/task-plan.json --json
```

Use `agr paths --json` to confirm the selected `state_root` before planning. Git worktrees
resolve to the same `<git-common-dir>/agroute` store even when Git metadata is read-only.
`--config PATH` sets the capture root but does not select a different store. To use an
existing worktree-local `.agroute` store, pass `--state-dir <worktree>/.agroute` explicitly.
If that store cannot be written, `agr plan` fails without a plan or route; make it writable
or deliberately select a writable store with `--state-dir PATH` (or `AGROUTE_STATE_DIR`).
Do not launch a worker until planning succeeds. The successful plan includes the resolved
`state_root` alongside its route ID.
Use repeatable `--meta KEY=VALUE` for opaque tags such as `--meta ticket=123`. A scored
replacement takes its own tags and an offline switched continuation starts with empty metadata.
A configured `[hooks] pre_plan` command reads an `agroute-pre-plan-v1` JSON object on stdin,
including the resolved target, prompt, metadata, owners and active repository routes. Exit
zero admits the route and an optional JSON `warnings` array on stdout adds plan warnings.
Nonzero exit, timeout or launch failure refuses the route before reserving credit or closing
its predecessor. Surface the diagnostic and resolve the refusal before launching.

A project `agroute.toml` or `--config` file that sets `[hooks] pre_plan`, `usage_probe_cmd` or
`state_dir` is used only after the user approved it with `agr config trust`. Until then `agr`
stops with an error that names the file and the settings. Show it to the user and wait. Do not
run `agr config trust` yourself, and do not work around it with `--state-dir` or another config.
The same holds when `agr` has no record that it created the default state directory, outside Git or
inside a bare repository. `agr config trust --check` lists the stored commands without running them.

Current `agr` keeps committed plan reservations in `routes.sqlite3` alongside route events,
using existing `reservations.json` records until the first committed snapshot. Use one `agr`
version per store; older versions may read stale reservations from the legacy JSON file.

`agr plan` rechecks live `credit_budget.available_credit_usd` against the larger of
`needed_credit_usd` (average quota credit) and `credit_p80_usd` (its 80% point, in
`howhard-decision-v11` rows), and names `credit_p80_usd` in the refusal when that bound is the
one checked because it is larger or the average is absent. A host-affinity override applies the
same check to the native cell. The reservation holds `needed_credit_usd`, or `credit_p80_usd`
only when there is no average.

The returned `agroute-execution-plan-v1` object includes:

- `execution_mode`: `"native"` when `target_agent == host_agent`, or `"cli"` when `target_agent != host_agent`.
- `invocation`:
  - For `"native"`: `{"kind": "native_tool", "tool_name": "...", "parameters": {...},
    "route_token": "agroute-route: ROUTE_ID", "route_token_embedded": true}`. The token is already
    in the prompt (or `swarm` `name`) when `route_token_embedded` is `true`; otherwise end the
    prompt you write with the `route_token` line. The Claude `Agent` `model` is an alias.
  - For `"cli"`: `{"kind": "cli_command", "argv": ["agr", "exec", ...],
    "worker_argv": [...], "output_capture_adapter": "..."}`. `agr exec` records the worker
    attachment and exit in `routes.sqlite3` and returns its exit code.
- `fallback`: when `execution_mode == "native"`, provides the pre-rendered non-interactive CLI command
  object (`argv`, `worker_argv`, `output_capture_adapter`, `prompt_delivery`) for the target model and effort so the
  host agent can recover immediately if native delegation fails at launch (e.g. subagent slot exhaustion);
  `null` when `execution_mode == "cli"`.
- `needed_credit_usd` and `credit_p80_usd`: the resolved target cell's quota credit and its
  80% point, each present when the decision reports it.
- `rate_card`: the resolved target cell's `howhard-rate-card-v1` object, frozen at planning
  time, or `null` when it has none. `usd_per_mtok` is present instead when the cell has a blended
  price. The route record keeps both (`agr show ROUTE_ID --json`). Price usage from this copy,
  never from a lookup made after the run. An unreadable `prices.json` can leave it `null` with a
  `plan: rate card unavailable ...` warning.
- `host_affinity_applied`: `true` if `routing.host_affinity_epsilon > 0.0` overrode a cross-agent
  choice in favor of an admissible native host cell within `epsilon` of the chosen cell's
  objective `J`.
- `feedback`: exact `howhard observe` template (`mode: "matched_receipt"` when the chosen cell
  is preserved, or `mode: "raw_native"` when `host_affinity_applied` is `true`). When a native
  Claude launch reported another model version than planned, `agr show ROUTE_ID --json` has
  `model_mismatch = true`, the launched `actual_model` beside the planned `model`, and a
  `raw_native` `feedback` for the launched model that replaces the plan's.

## 4. Execute and record outcome in `howhard`

On Antigravity (`agy`), reading and following the `agroute` skill explicitly instructs and
authorizes invoking native `swarm` whenever `agr plan --host agy` resolves
`execution_mode == "native"` with `invocation.tool_name == "swarm"`. Spawn the model-pinned
worker with `action = "add"` using the plan's exact `invocation.parameters` (`name = ROUTE_ID`),
and call `action = "kill"` on the active worker name once its work is integrated or finished.
For a `--switched-to` continuation, choose **one** path: either kill the first worker
(`ROUTE_ID`) and launch `continuation_invocation` (`action = "add"`,
`name = continuation_route_id`, later killing `continuation_route_id`) for a fresh worker, or
call `action = "model"` on the existing waiting/stopped worker's original `name` (`ROUTE_ID`,
without calling `continuation_invocation`'s `action = "add"`, later killing `ROUTE_ID`) to
switch its model in place while keeping its conversation.

Execute the native tool or CLI command in `invocation`. For native Codex, pass
`invocation.parameters` to `spawn_agent`. Keep `task_name`,
`fork_turns = "none"`, `model` and any `reasoning_effort`. With no inherited turns, supply
the complete assignment via `--prompt-file` or `--prompt` when planning. Trim outer
whitespace first, including any final newline in the file. The resulting
`message` already ends with one active token. If `route_token_embedded` is false, including
on a `continuation_invocation`, add only `message` with the full brief, two newlines and
that invocation's `route_token` line. Quote older token lines with `> `. Re-plan unlaunched
legacy `prompt` calls with `--replaces`.

After a successful Codex spawn, use `agr show ROUTE_ID --json` to check `subagent_id`.
If still `planned` with no child, report the known launch once to
`agr hook post-tool --host codex` via JSON on stdin in the same project, configuration
and state directory as the plan. Include the launch `cwd`, coordinator `session_id`,
`tool_name = "spawn_agent"`, actual `tool_input` with the exact message and token, and
actual `tool_response` containing the returned `task_name` path or legacy `agent_id`.
Never invent the response, report a failed or uncertain call, or launch twice. Recheck
`agr show` for the returned child and `run_state = "running"`. Evidence remains
model-reported and the route still needs an outcome.

If the host refuses or terminates the worker with an HTTP 429 / usage-limit error, immediately report it to
`agroute` (`agr usage set --agent AGENT --tier TIER --rate-limited --cooldown-until RESET_AT`
or `agr usage ingest --agent AGENT [--tier TIER] --text "HTTP 429: ..."`) before re-running
`agr candidates` for a fallback route. Then record the actual
outcome in `howhard` (`clean`, `loud`, `silent`, or `interrupted` with `--cause usage_limit` /
`provider_error` / `host_error` / `cancelled` / `unrecorded` for operational interruptions rather
than `loud` model failures):

```sh
howhard observe DECISION_ID clean --id EXECUTION_ID --json
howhard memory learn-context EXECUTION_ID --json
```

When the run leaves an owned JSONL artifact, collect and attach measured token usage through
`howhard usage collect` and `howhard usage attach` as documented in `howhard`:

- Codex CLI stream: `codex-exec-v1`.
- Claude Code CLI stream: `claude-sdk-v1`.
- Antigravity CLI stream (`agy --output-format stream-json`): `agy-print-v1`.
- Antigravity native `swarm` worker (`invocation.tool_name == "swarm"`): `agy-transcript-v1`.
  It writes no CLI artifact; the source is the worker's own conversation transcript,
  `<appDataDir>/brain/<conversationId>/.system_generated/logs/transcript.jsonl`, read after
  the worker finishes.

Build the `howhard-usage-manifest-v1` with the plan's frozen `rate_card`. Copy the card
unchanged into the manifest's `rate_card`, and set `provider` and `service_tier` to the card's
values. `howhard` prices a segment only when all of `provider`, `model`, and `service_tier`
match. For the Codex and Antigravity adapters, set the manifest `model` to `rate_card.model`.
The Claude adapters take a bare model ID from the artifact and refuse the provider-qualified
card, so collect without it (`claude-sdk-v1` keeps the client's cost estimate). When the plan's
`rate_card` is `null`, omit the manifest field.

`howhard` 6.0.0+ ships `agy-print-v1` and `agy-transcript-v1` for Antigravity `1.5.18`; set the
manifest's `host_version` to the version that wrote the artifact. Attach the artifact instead of
collapsing its categories into a scalar `--tokens`. If `howhard` cannot collect it, for example
from another Antigravity version, sum
`input_tokens`, `cache_read_tokens` and `output_tokens` over the transcript's
`PLANNER_RESPONSE` steps, record that total with the outcome, and give the quota credit (each
category at the frozen rates) to `agr close ROUTE_ID --credit-usd`. Never estimate unmeasured
usage or credit.

There is no model-count or cell-count cap. Every current model and supported effort is
emitted after quota filtering. Use `--include-agents` to restrict agents by policy. A
consumer with a smaller supported inventory must report its own validation error;
agroute never truncates the inventory to satisfy it.

## 5. Close raw-feedback, switched, or abandoned routes

`agr list` and `agr tui` show one state per route (`STATE`) separately from howhard's `OUTCOME`.
Receipt observations match automatically by `decision_id`. Keep `EXECUTION_ID` readable;
for raw native feedback after a fallback or host-affinity override, explicitly link it:

```sh
agr close ROUTE_ID --obs EXECUTION_ID --json
```

This suppresses the duplicate standalone raw row and sets `outcome_source=linked_raw`;
it does not score the unexecuted howhard receipt. For a mid-task model switch,
record Model 1 as interrupted with `--cause usage_limit`, then create a continuation:

```sh
agr close ROUTE_ID --switched-to agy/gemini-4-argon-high --effort high --json
agr close CONTINUATION_ROUTE_ID --tokens 19000 --seconds 180 --credit-usd 1.4 --json
```

Either launch a fresh continuation worker from the returned `continuation_invocation` (for
Antigravity `swarm`, kill `ROUTE_ID` first, launch `action = "add"` with
`name = continuation_route_id`, and later kill `continuation_route_id`) or, when keeping an
existing waiting/stopped Antigravity `swarm` worker's conversation in place, skip
`continuation_invocation`'s `action = "add"`, call `swarm` `action = "model"` on the original
`ROUTE_ID`, and later kill that original `ROUTE_ID`. Use the returned `continuation_route_id`
for the second command after Model 2 finishes. The first route is `switched`; the continuation
is `done` with `OUTCOME=unscored`. Because `agr close --switched-to` is offline, it does not
re-run `--profile` candidate admission and leaves `profile` unset (`null`) on the continuation
route (use `agr plan --profile NAME --replaces OLD_ROUTE_ID` when full profile admission and
`profile` metadata are required on a replacement route).
The continuation record freezes Model 2's offline `rate_card` or `usd_per_mtok` when known,
without probing usage; read it with `agr show CONTINUATION_ROUTE_ID --json`.
Do not attribute the whole task's capability outcome to Model 2. When re-planning after a
launch failure or HTTP 429 inside a running session, pass `--replaces OLD_ROUTE_ID` to the
replacement `agr plan` call to close the old route as `switched` and hand off its credit
reservation atomically (or link separately planned routes with `--from ROUTE_ID` and
`--superseded-by ROUTE_ID`). Both `native` and `cli` routes automatically record `owner_session`
(`ANTIGRAVITY_CONVERSATION_ID`, `CODEX_THREAD_ID`, `CLAUDE_SESSION_ID` / `AGROUTE_SESSION_ID`)
plus `owner_process`. A native launch links to its route by the route token
(`agroute-route: ROUTE_ID`, or the route ID as the `swarm` worker name) or by the one open route
that matches its owner session, tool and model; an ambiguous launch is left unlinked and the
`Stop` reminder lists it with the exact `howhard observe` / `agr close` commands. `PostToolUse` tracks `swarm` `kill`, `invoke_subagent` child IDs,
`manage_subagents` `kill` / `kill_all`, synchronous Claude `Agent` completion, and Codex
`close_agent`. `agr exec` records CLI worker attachment and exit; direct CLI calls retain
hook fallback tracking. Finished workers leave `routed_count` immediately (`route_status=done`,
`OUTCOME=—`) until scored. The bundled plugin `Stop` hook (`agr hook`) nudges once on normal
completion with unsettled routes and changes no route; `SessionEnd` or the exit of the owning
process marks a conversation's open routes `route_status=stale` (state `abandoned` or `expired`)
without any wall-clock TTL. An Antigravity
worker that finished its turn keeps its route open with `run_state = waiting` (`agr list --state
waiting`) while its owning process lives: send it a message, or record its outcome. Unplanned `howhard` receipts have no state (`—`).
Use `agr attach ROUTE_ID --worker-pid PID` to bind a dedicated CLI worker while keeping the
coordinator identity. Use `--owner-pid PID` to rebind the coordinator explicitly and
`--session-id ID` to rebind the conversation.
`agr close ROUTE_ID --status cancelled --note "Declined after review"` abandons an unlaunched
plan whose `decision_id` will not be reused. Never cancel a running worker or cancel a route and
re-plan with the same decision (`agr plan` refuses to reuse a cancelled route's decision, and
`--replaces` only accepts an open route; pass `agr plan --replaces ROUTE_ID` while the failed
route is still open, or if it was already cancelled create a fresh `howhard` decision and plan
without `--replaces`). `--status` otherwise defaults to `done`, or `switched` with `--switched-to` /
`--superseded-by`. Closure also accepts `--note`, `--tokens`, `--seconds`, and `--credit-usd`.

On a `done` or `switched` route, pass measured quota credit with `--credit-usd` whenever
`howhard` has no priced measurement, including with `--obs` for raw native feedback:

```sh
agr close ROUTE_ID --obs EXECUTION_ID --credit-usd 1.4 --json
```

Calibration matches the close to the observation with the route's `decision_id`, otherwise
the `--obs` one, and counts the execution once. The close credit fills a missing or zero
`howhard` credit. A positive `howhard` measurement wins. A separate `close:<route_id>`
observation exists only for a route with neither a matching observation nor `--obs`.

Completed review-flagged plans keep `*` on their state. Closed routes stop blocking calibration
intervals; cancellation releases its credit reservation. The TUI's `h` hides terminal
routes and observed raw rows; `s` filters by state, `S` lists every state with its count, and
`?` explains both.
