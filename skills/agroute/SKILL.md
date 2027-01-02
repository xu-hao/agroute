---
name: agroute
description: Use agroute to filter multi-agent candidate routes (Codex, Claude Code, Antigravity) by live native usage limits, select a route with howhard, and resolve the decision into a native host delegation call or cross-agent CLI execution plan.
---

# agroute

Use the installed `agr` and `howhard` CLIs or Python APIs directly. The Python package and
module remain `agroute`. This skill is the consumer integration: `agroute` owns native
quota/rate-limit filtering, provider-qualified
candidate emission (`<agent>/<model>`), and execution-plan resolution (`native` vs. `cli`),
while `howhard` owns model/effort selection, execution accounting, and writable semantic memory.
`agr exec` launches CLI workers and records their process and exit events in `routes.sqlite3`.

1. Read the actual task and current project instructions/context. Identify the current host
   agent (`codex`, `claude`, or `agy`) and read [host execution surfaces](references/hosts.md).
2. Inspect native quota state using [native usage tracking](references/usage.md)
   (`agr usage show --json`, `agr usage ingest`, `agr usage set`, or
   `agr usage probe`). Routing automatically refreshes missing, stale, or expired
   known evidence, excludes a provider in one bounded attempt when authentication expires or is
   logged out (for example, prompting `claude auth login`) and recovers immediately once logged
   back in, and excludes other infrastructure probe failures after two bounded attempts.
3. Follow [the routing and decision workflow](references/workflow.md):
   - Run `agr candidates --host HOST --output /tmp/TASK-candidates.json --json` to emit
     the full eligible inventory (`<agent>/<model>`, `<effort>`, and the `agent` label that
     `howhard` 6.0.0+ stores). (Without `--json`,
     `agr candidates` prints the plain JSON candidate array directly for `howhard --candidates`.)
     When `target == host`, `agroute` emits `native_candidates` supported by the host's native
     delegation tool; when `target != host`, `agroute` emits `cli_candidates` supported by the
     target's non-interactive CLI.
   - **Check `price_request` before routing**: If `price_request` in the `candidates --json`
     envelope (or `agr prices pending --host HOST --json`) is non-null, follow its `contract`
     once: perform a **live web lookup** against official first-party provider pricing pages
     (`status = "priced"`), map internal harness/orchestrator wrappers backed by a known catalog
     model (`status = "alias"`), or mark confirmed-absent internal/experimental models
     (`status = "unlisted"` with `checked_sources` listing the official URLs checked — never
     guess from training data or mark `"unlisted"` when offline), write the JSON resolution file,
     run `agr prices resolve --file /tmp/TASK-prices.json --json`, and re-run
     `agr candidates --host HOST --output /tmp/TASK-candidates.json --json`. The resolution is
     saved for this repository and in a per-user shared file, so other repositories of the same
     user do not ask for it again until it expires (an explicit `--state-dir` or
     `AGROUTE_STATE_DIR` stays isolated). Report any `warnings` in the resolve output.
   - When an agent resolves a subscription `plan` (`plan = "auto"` by default from native
     `detected_plan`, or an explicit preset configurable via `agr config set-plan <agent> <plan>`),
     `agroute` keeps the plan's `monthly_cost_usd` / derived `weekly_cost_usd` separate from
     its calibrated quota credits. Candidates carry `cost_per_credit` and a
     `credit_budget.available_credit_usd` with `session_5h_remaining_credit_usd` and
     `weekly_7d_remaining_credit_usd` when known. Calibration follows plan credit ceilings and
     observed quota deltas; current measurements use `needed_credit_usd` or `credit_usd`, while
     older `cost_usd` observations remain readable. Active budgets require priced candidates,
     and `exclude_quota_groups` (such as `["3p"]`) is honored.
   - Pass `--candidates /tmp/TASK-candidates.json --host HOST` to
     `howhard context ... --auto-decide --seed SEED`
     (which completes warm memory-free prototype routes in one step when `decision_id` is returned;
     otherwise follow `context`, `retrieve`, and `decide`, evaluating each `baseline_request` in an
     independent stateless context only when non-null, without needing `--llm off`) or
     `howhard pick ... --host HOST`,
     saving the decision JSON to `/tmp/TASK-decision.json`.
   - Run `agr plan --host HOST --decision /tmp/TASK-decision.json --json` (adding
     `--replaces OLD_ROUTE_ID` when re-planning an aborted or 429-refused route inside the same
     session, or `--session-id ID` / `--pid PID` to override automatic conversation/process
     capture) to resolve the decision into an `agroute-execution-plan-v1` payload (which also verifies that live
     `credit_budget.available_credit_usd` covers the larger of `needed_credit_usd` and
     `credit_p80_usd` when present, including for a host-affinity override). In a
     `howhard-decision-v7`, `v8`, `v9`, `v10`, or `v11` result, read quota credit from
     `needed_credit_usd` (the average, which `agroute` reserves) and `credit_p80_usd` (`v11`'s
     80% point), and read `session_cost_usd` as cost.
   - Attach caller-supplied route tags with repeatable `--meta KEY=VALUE`. A configured
     `[hooks] pre_plan` command checks the resolved plan and open routes before publication.
     Surface a refusal to the caller. Launch the worker only after a successful plan.
     When `agr` stops because a project file or a state directory "needs your approval", show the error to the user.
     The approval is the user's: never run `agr config trust` yourself.
4. Inspect `execution_mode`, `needs_review`, `invocation`, `fallback`, and `rate_card` (the
   target cell's price frozen at planning time, or `null`; `usd_per_mtok` appears for a blended
   price) in the returned plan:
   - Honor `needs_review` before delegating or accepting silent-risk work.
   - When `execution_mode == "native"` (`target_agent == host_agent`), invoke the host's own
     native delegation tool (`swarm` or `invoke_subagent` in Antigravity, as named by
     `invocation.tool_name`; `Agent` in Claude Code; or `spawn_agent` in Codex) using the exact
     `invocation.parameters`. Launch exactly one agent per route, and do not retype or
     rewrite the call: its `model` is already the alias the tool accepts (Claude `Agent`:
     `opus`, `sonnet`, `haiku` or `fable`; the alias, not the plan, decides the version, so
     `agroute` offers a native Claude cell only for the version its alias launches and a
     candidates `warnings` entry says when it cannot establish that) and its prompt (or, for `swarm`, its `name`) carries
     the route token `agroute-route: ROUTE_ID` that links the launch to its route (a copied token
     is model-reported: one copied from another route links to that route). When
     `invocation.route_token_embedded` is `false` (no brief was supplied), end the prompt you
     write with the `invocation.route_token` line.
     - On Antigravity (`agy`), reading and following this `agroute` skill explicitly
       instructs and authorizes calling native `swarm` whenever `agr plan --host agy`
       resolves `execution_mode == "native"` with `invocation.tool_name == "swarm"`:
       call `action = "add"` using the plan's exact `invocation.parameters` (`name = ROUTE_ID`)
       to spawn the model-pinned worker, and `action = "kill"` on the active worker name once
       its work is integrated or finished. For a `--switched-to` continuation, choose **one**
       path: either kill the first worker (`ROUTE_ID`) and launch the returned
       `continuation_invocation` (`action = "add"`, `name = continuation_route_id`, later
       killing `continuation_route_id`) for a fresh continuation worker, or call
       `action = "model"` on the existing waiting/stopped worker's original `name` (`ROUTE_ID`,
       without calling `continuation_invocation`'s `action = "add"`, later killing `ROUTE_ID`)
       to switch its model in place while keeping its conversation.
     - **Codex: try the native call first.** Pass `invocation.parameters` to `spawn_agent`
       exactly as planned, including `fork_turns = "none"`, `model` and, when supplied,
       `reasoning_effort`. A tool listing can omit `reasoning_effort`. Even then, send it.
       Use `fallback.argv` only after a launch error confirms no child started. If the result
       is unclear, check the child and route before retrying. Compare the child's reported
       model and effort with the plan when available. If effort is unreported, record it as
       requested and unverified. Never launch a second worker to verify effort.
       Supply the full trimmed brief with
       `agr plan --prompt-file FILE` because `fork_turns = "none"` passes no history and
       allows explicit model and effort. If `message` is absent, including on continuations,
       add it with the complete brief and that invocation's token once at the end.
       After success, check `agr show ROUTE_ID --json`. If still planned and unlinked,
       [report the actual launch](references/workflow.md#4-execute-and-record-outcome-in-howhard)
       in the same state and verify the returned child. Never spawn again to fix a missing link.
     - Hooks cannot see most native agents finish, so you are the record of it. Every route
       needs a `howhard observe` or `agr close` (use `--status cancelled` only for a route that
       never ran and whose decision will not be reused; never cancel a running worker or cancel
       before re-planning with the same decision—use `agr plan --replaces ROUTE_ID` instead). The
       `Stop` hook lists your open routes, marks any with
       `no linked launch`, and prints the exact commands; follow them for finished and abandoned
       work. It reminds once and never closes or marks a route, so you may end your turn while a
       worker still has work to do. `run_state = waiting` means the worker stopped but a message can
       resume it: message it, or record its outcome. The failure modes
       (`run_state = planned`, `run_evidence = model`) are in the "Native route protocol"
       section of the `agroute` reference documentation.
     - **Native launch failure / host 429 recovery**: If native delegation fails at launch
       (for example, host subagent concurrency or slot limit reached), execute the
       non-interactive CLI command in `fallback.argv` instead. If a worker is refused or
       terminated with a host HTTP 429 / usage-limit error, immediately report the refusal to
       `agroute` so that tier (or agent) is excluded before re-running `agr candidates`
       (`agr usage set --agent AGENT --tier TIER --rate-limited --cooldown-until RESET_AT` or
       `agr usage ingest --agent AGENT [--tier TIER] --text "HTTP 429: ..."`), and record the
       execution as `howhard observe ... interrupted --cause usage_limit`. When re-planning on the
       open route, pass `--replaces OLD_ROUTE_ID` without cancelling it first; if a failed launch
       was already closed with `--status cancelled`, create a fresh `howhard` decision and plan a
       new route without `--replaces`. When recording feedback after fallback execution, record
       raw native feedback (`howhard observe ... --native`) without attaching the unexecuted
       receipt.
   - When `execution_mode == "cli"` (`target_agent != host_agent`), run `invocation.argv`
     (`agr exec ROUTE_ID -- <worker_argv...>`). Capture output in a task-owned file if needed;
     `agr exec` binds the worker PID and records its exit automatically. While the worker runs,
     `agr send ROUTE_ID "MESSAGE"` steers it and `agr interrupt ROUTE_ID` stops its current turn
     (Antigravity workers take messages but no interrupt). After it finishes, `agr send` on the
     still-open route resumes its session as a new turn. A Claude worker whose edits or commands
     are refused (`permission_denials` in its result) needs the opt-in
     [permission settings](references/hosts.md#permissions-of-claude-cli-workers). Report that to
     the user; never add permission flags or widen the configuration yourself.
5. After actual execution, record feedback in `howhard` following `feedback` in the resolved plan:
   - When `feedback.mode == "matched_receipt"`, record `howhard observe DECISION_ID OUTCOME --id EXECUTION_ID --json`.
     Record usage-limit, provider/host error, or cancellation aborts as `interrupted --cause usage_limit`
     (or `provider_error`, `host_error`, `cancelled`, `unrecorded`), never as `loud` model failures.
   - When `feedback.mode == "raw_native"` (for example, when `host_affinity_epsilon` selected a
     native host route over `howhard`'s cross-agent choice) or if a different known route ran,
     including a Claude launch that reported another model version than planned (the launch
     hook warns, `agr show ROUTE_ID --json` then has `model_mismatch = true`, the launched
     `actual_model` and a `raw_native` `feedback` for it, and the `Stop` hook prints the same
     command; never use the plan's matched receipt for that route: an outcome recorded with it
     shows as `outcome_source = "mismatched_receipt"` until the raw observation is linked),
     record raw native feedback with `howhard observe ... --native` without attaching the
     unexecuted receipt. Then run `agr close ROUTE_ID --obs EXECUTION_ID` to link the raw
     observation and remove the duplicate dashboard row, preserving a human-readable execution ID.
   - Attach measured execution usage via `howhard usage collect` / `howhard usage attach`,
     putting the plan's frozen `rate_card` in the `howhard-usage-manifest-v1` as the
     [workflow](references/workflow.md#4-execute-and-record-outcome-in-howhard) describes:
     `codex-exec-v1` and `claude-sdk-v1` for those CLI streams (the Claude adapters refuse the
     provider-qualified card), `agy-print-v1` for `agy` CLI streams, and `agy-transcript-v1`
     for Antigravity `swarm` `transcript.jsonl` files. `howhard` 6.0.0+ ships both `agy`
     adapters for Antigravity `1.5.18`; if it cannot collect an artifact, follow the workflow's
     fallback. Then complete `howhard memory learn-context` / `howhard memory learn`.
   - When `howhard` has no priced measurement, pass measured quota credit to
     `agr close ROUTE_ID --credit-usd USD` (with `--obs EXECUTION_ID` for raw feedback).
     Calibration counts the execution once: close credit fills a missing or zero `howhard`
     credit, and a positive `howhard` measurement wins.

6. Keep route lifecycle separate from howhard outcome: `route_status` is `routed` / `review` across
   both `native` and `cli` modes while the worker execution, owning conversation (`owner_session`), and
   owning process remain active (dropping out of `routed_count` to `done` with `OUTCOME=—` once a
   `swarm` worker is killed or a CLI `worker_process` exits before scoring, or turning `stale` with
   no wall-clock TTL via the plugin `SessionEnd` hook or coordinator exit if abandoned), then
   `done` / `switched` / `cancelled`. `agr list` and `agr tui` show one state per route (`STATE`,
   such as `working`, `finished` or `abandoned`), where `*` keeps a plan review warning, and
   unplanned `howhard` receipts display `—`. For a mid-task
   model switch, score only the first model's interruption (`--cause usage_limit`), use
   `agr close ROUTE_ID --switched-to AGENT/MODEL --effort EFFORT` to create an unscored
   continuation (offline; does not re-run `--profile` admission and leaves `profile` unset),
   then either launch a fresh continuation worker with `continuation_invocation` (for `swarm`,
   after killing `ROUTE_ID`, using `action = "add"` with `name = continuation_route_id` and
   later killing `continuation_route_id`; for other native tools, write its prompt ending with
   its `route_token` line) or, for an existing waiting/stopped Antigravity `swarm` worker,
   switch it in place with `swarm` `action = "model"` on the original `ROUTE_ID` (skipping
   `continuation_invocation`'s `action = "add"` and later killing `ROUTE_ID`). Close its
   returned `continuation_route_id`
   with measured `--tokens`, `--seconds`, and `--credit-usd` after completion. The continuation remains howhard-unscored
   (`OUTCOME=unscored` on `done`). Use `agr plan [--profile NAME] --replaces ROUTE_ID` (or `agr close` with
   `--from` / `--superseded-by`) when superseding a route, or `--status cancelled` only to abandon a
   plan that never ran and whose `decision_id` will not be reused (`agr plan` refuses to reuse a
   cancelled route's decision; in another repository, create a fresh `howhard` decision instead).
