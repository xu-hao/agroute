# Technical report

## Abstract

agroute connects coding-agent availability to task-specific model selection. It
discovers or accepts configured model/effort candidates, filters them using native
usage evidence and policy, attaches price and credit metadata, and passes the
eligible inventory to howhard. It then resolves howhard's selection into a native
delegation directive or non-interactive CLI plan for the current host.

The design separates availability, task suitability and execution. agroute owns
quota filtering and plan resolution; howhard owns task forecasts, model/effort
selection, execution accounting and semantic learning; the host performs the work.
agroute's adaptive credit component estimates dollar-equivalent quota capacity
from observed consumption using prior shrinkage. Those estimates support
scheduling decisions and require evaluation against later observations.

## 1 Two different routing questions

A model can be a good fit for a task while its subscription pool is exhausted.
Another model can be available through a CLI but lack the same controls in the
current host's native delegation tool. agroute represents these distinctions
before asking howhard to choose a model and reasoning effort.

Let a route be {math}`r=(a,m,e,s)`: agent, model, effort and execution surface.
For the current host {math}`h`, the surface is native when {math}`a=h` and CLI
when {math}`a\ne h`. The task-specific choice is made over the eligible routes,
using model identities qualified with the agent namespace.

| Question | Owner | Evidence or output |
| --- | --- | --- |
| Which controls are represented as available? | agroute discovery/configuration | Native and CLI model/effort inventories |
| Which routes pass current usage policy? | agroute | Quota evidence, exclusions and optional credit budgets |
| Which route suits this task? | howhard | Task/project forecasts, cost/risk comparison and learned experience |
| How can this host invoke the route? | agroute | Native tool parameters or CLI arguments |
| What actually ran and happened? | Host and howhard | Execution identity, outcome and measured usage |

Discovery and usage evidence describe available routes; they do not establish
that a candidate will complete the task correctly. Conversely, a model's forecast
does not reserve subscription capacity.

## 2 Routing pipeline

```text
Current host + configured/discovered model surfaces
                        |
Refresh scoped usage evidence and check consumed quota pools
                        |
Attach price provenance and estimated remaining credit
                        |
Emit full eligible provider-qualified inventory
                        |
howhard reads task/project, forecasts and selects a model/effort
                        |
agroute rechecks live eligibility and resolves an execution plan
                        |
Host launches native delegation or the returned CLI command
                        |
howhard records actual outcome and measured execution usage
                        |
Later quota snapshots can update agroute's credit calibration
```

`agr candidates --json` returns both the eligible inventory and the reasons
other routes were excluded. It also carries price-resolution requests and
calibration metadata. Without `--json`, the command emits the plain candidate
array accepted by howhard. The inventory is not truncated to an arbitrary count.

The package does not launch workers. It can run bounded usage probes while
refreshing availability, but a returned execution plan still requires the host
to invoke the worker. The [quickstart](quickstart.md) covers the calling workflow;
the {ref}`candidate contract <candidate-qualification>` specifies the envelope.

## 3 Host surfaces and model identity

Each agent has separate `native_candidates` and `cli_candidates` surfaces.
Explicit configuration can pin either surface; otherwise discovery uses the
locally installed agent's catalog or model command. This keeps the inventory
connected to the controls available through the selected execution surface.

Provider qualification preserves identity across agents. For example, a model
available through Antigravity is represented as `agy/<model>`, while a model
through Claude Code is `claude/<model>`. These routes can have different quota
pools and invocation controls even when they refer to a related underlying model.
agroute does not merge them into one interchangeable execution identity.

The adapter layer maps candidates to quota pools and invocation controls. Codex
native plans name `spawn_agent`, Claude Code plans name `Agent`, and Antigravity
plans use `swarm` for concrete model slugs or `invoke_subagent` for explicitly
configured abstract tiers. Cross-agent routes use the target's CLI.

The {ref}`surface contract <candidate-qualification>` and
{ref}`adapter interface <agent-adapters-and-dynamic-dispatch>` define discovery
and dispatch. The calling host remains responsible for honoring the returned
controls and reporting launch failures or substitutions.

## 4 Quota evidence and overlapping pools

### Freshness belongs to each scope

Usage evidence can describe session, weekly, model/tier and availability scopes.
A newer partial report refreshes only the scopes it actually covers. It cannot
make an older retained scope fresh merely by advancing a provider-level timestamp.
Unknown percentages remain unknown, rather than becoming zero consumption.

Consider a Codex session measured at 57% at 12:00. At 12:31 the reading is
1,860 seconds old, beyond the default 1,800-second freshness bound. A partial
weekly update still leaves that session due for refresh. A Codex account reply
with an explicit allowance, a 10,080-minute primary at 2% and a null secondary
tells us which shared windows exist. The week spans 7 × 24 × 60 minutes.
Recording the session's absence at 12:31 keeps a replay of the 12:00 reading
from excluding the account. On a first probe the same observation protects
against older logs discovered later. A newer five-hour reading restores that
constraint. An account denial or a weekly cutoff still excludes the route.
Run `python -m pytest tests/test_auto_quota_refresh.py -k codex` to check these cases.

Routing refreshes missing evidence and known stale or expired scopes with bounded
attempts. Unstarted Antigravity windows reported with `100%` remaining and the epoch
sentinel (`1970-01-01T00:00:00Z`) are normalized to `status = "not_started"` with
`reset_at = null` so their freshness follows observation time until first use assigns
a real reset deadline, whereas an epoch sentinel paired with `< 100%` remaining is
marked `status = "invalid"`. A command exiting successfully is insufficient if it
yields no recognized current quota or availability evidence. When a provider exposes
independent quota buckets (such as Antigravity's `gemini` and `3p` pools), a parse
error, staleness, or past reset on one bucket excludes only routes consuming that
quota group while sibling buckets with fresh evidence remain eligible; agent-wide
failures (authentication errors, failed commands, complete lack of valid evidence,
and global rate-limit blocks) exclude the affected provider as a whole while
independently fresh providers can remain eligible.
Quota expiry alone cannot establish a successful refresh.

This makes quota time part of the routing input. The same candidate inventory
can produce a different eligible set after a new report, rejection, plan change
or reset. The {ref}`quota contract <native-quota-tracking>` defines freshness,
partial reports, expiry and rejection supersession.

(codex-renewal)=
### Giving Codex time to renew a login

The goal is to minimize unnecessary login prompts per expired-token check while
keeping the existing 15-second response deadline. Waiting costs up to one second
before a second limits request. Three assumptions explain that choice.

1. The app server can renew a token while it stays alive. Stopping it after
   the first error can interrupt renewal.
2. Renewal can finish quickly. One second is a heuristic. A slower renewal
   can still leave the second request with an expired token.
3. A limits reply identifies its request. A plan notification can arrive at
   any time and tells us nothing about whether a request succeeded.

A probe sends request 2. Only an explicit `token_expired` starts the wait.
The probe splits the remaining seconds in half so the next reply has at least
as much time as the wait. It caps the wait at one second to avoid spending
half a full deadline just waiting. With 15 seconds left the smaller of
1 and 7.5 is 1. At 2 seconds both choices give 1. With 1 second left the
wait falls to 0.5. At zero the probe ends without another request. The
deadline uses elapsed time, so a busy machine can miss the chance to retry.

| Replies and notifications | Limits requests in this probe | Result |
| --- | --- | --- |
| First check, valid limits | 2 | Use the counters immediately |
| HTTP 503 | 2 | Report service unavailability without a login prompt |
| Expiry, plan `plus`, weekly usage 2% | 2 then 3 | Use the weekly reading and the new plan |
| Expiry, plan `plus`, expiry again | 2 then 3 | Keep the plan and require login |
| Expiry, then only a late reply to 2 | 2 then 3 | Ignore the old reply and require login at the deadline |
| First check after login, valid limits | 2 | Clear the login failure immediately |

The numbers in the middle column are request IDs. Request 3 runs on the same
connection. A plan update alone cannot admit a route. A persistent expiry
ends the routing attempt and the next check can try again, even one second
later. An intermittent login can therefore alternate between success and
failure. There is no estimate based on earlier failures. Run
`python -m pytest tests/test_codex_auth_expiry.py` to verify the examples
against a fake app server and the delay calculation.

### Every consumed pool matters

An adapter can identify multiple pools consumed by one model. A route may need
both a model-specific allowance and a shared allowance. Eligibility applies
configured exclusions, scoped rejections and session/weekly percentage limits
across every consumed pool. An exhausted shared pool still blocks a route whose
model-specific counter looks healthy.

If {math}`Q(r)` is the set of consumed pools, the pool checks have the form:

```{math}
\operatorname{passes\_pools}(r)
=\bigwedge_{q\in Q(r)}\operatorname{passes}(q).
```

Provider availability and candidate controls are additional requirements. Known
counters are evaluated against the configured limits; missing counters are
retained as unknown. Policy can also hold back headroom in every window: a
percentage of the current host's capacity for its coordinating session, or a
fixed amount of credit where the window's ceiling is known, whichever is larger
(section 5).

## 5 Prices and remaining credit

### Price provenance

agroute attaches a price to every candidate it can price, retaining its source and
basis. Explicit candidate prices take precedence over per-model user prices.
Then the active resolved price store and dated built-in catalog apply according
to their precedence rules. Alias estimates and unlisted models remain identifiable.

The runtime does not fetch price lists from the network. An unresolved discovered
model creates a `price_request` for the calling agent, which can supply official
rates, identify an alias, or record that a model is unlisted. The response is
validated and stored locally with expiry before candidates are emitted again. The same
validated entries are kept in a per-user file, so a lookup made in one repository serves
the user's other repositories.

A rate card describes token-price estimates. It is not evidence of the user's
subscription invoice or a native provider's exact credit-consumption formula.
Unknown prices remain unknown. howhard can exclude worker money from its
comparison when candidate prices are missing or their bases are incompatible.
When credit-budget evaluation is active, agroute excludes unpriced candidates
that cannot be evaluated against that budget.

See {ref}`rate cards <built-in-rate-cards>`,
{ref}`price precedence <price-precedence>` and
{ref}`calling-agent price resolution <calling-agent-price-resolution>` for the
current contract and catalog provenance.

### Dollar-equivalent capacity

Plan presets supply initial dollar-equivalent pool ceilings. These are scheduling
model inputs, not cash balances. Automatic plan detection or explicit configuration
selects a preset; manual credit overrides take precedence over learned estimates.

For a consumed pool {math}`q` and window {math}`w`, let {math}`C_{q,w}` be its
effective ceiling, {math}`u_{q,w}` its known used percentage, {math}`\rho`
the host reserve percentage, applied only to the current host, and {math}`\kappa`
the credit reserve: the host's own credit reserve when the agent is the current
host, plus a margin that applies for any host. The window holds back the larger
of the two reserves, and remaining credit is:

```{math}
B_{q,w}=\max\left(0,\;C_{q,w}\frac{100-u_{q,w}}{100}-\max\left(\frac{\rho\,C_{q,w}}{100},\kappa\right)\right).
```

The candidate's `available_credit_usd` is the minimum of the calculated quota-credit
balances across consumed pools and session/weekly windows. Terms with unknown inputs cannot
supply a calculated balance. Percentage eligibility caps are checked separately;
the budget equation is not a replacement for those caps.

For illustration, if one consumed pool has 10 estimated dollars left and another
has 4, the route's budget is 4. A forecast requiring 5 does not fit. Adding the
balances would incorrectly treat overlapping constraints as separate capacity.

A percentage reserve scales with its window, while the work a host needs in order
to keep going does not. Five percent of a 75-dollar model tier is 3.75 dollars,
less than one worker may spend, but five percent of a 900-dollar weekly window is
45 dollars. {math}`\kappa` is therefore a fixed amount, applied to every window
with a known ceiling, including each per-model tier. The percentage and credit
reserves describe the same headroom, so the stricter one applies, never their
sum. A tier with a 75-dollar ceiling at 60% used holds 30 dollars; a 5-dollar
margin leaves 25 for workers of any host. When the agent is itself the host, a
20-dollar host reserve raises {math}`\kappa` to 25 dollars, which is larger than
a 5% percentage reserve of 3.75 dollars, and leaves 5. A window without a known
ceiling cannot express {math}`\kappa` as credit. It keeps only its percentage
limits, and routing reports a warning instead of excluding the provider.

These are forecast-based scheduling checks. Reserves hold back capacity only from
agroute's own routing decisions: they do not reserve capacity against other
sessions, guarantee that a task finishes before a provider limit, or cover every
possible retry. The {ref}`credit contract <remaining-credit-budgets>` defines the
emitted fields and policy behavior.

(credit-coverage)=
## 6 Empirical credit calibration

### What the estimate should predict

The objective is to minimize error in the estimated list-price credit, in USD,
that would consume one full quota window. The coverage check trades sample
count and explicit update time for less downward bias from missing sessions.
The estimator assumes that

1. the login's local history captures the account activity behind a reading,
2. the token counts have a known price and can be assigned to one interval,
3. changes in used percentage are proportional to spend within a window.

The estimate is keyed by agent, effective plan, pool group and window. Because subscription quotas are shared by all of an account's repositories,
calibration state is by default one store in the user spool, updated under a cross-process
lock; an explicitly selected state directory keeps an isolated store. The
{ref}`calibration store contract <credit-calibration-store>` defines location, locking and
seeding from earlier per-repository stores. Subscription cash cost is reported separately and
is not used as the credit budget.

### From one session to the whole interval

Consider Claude Code on Max 20x. Between 12:00 and 12:10 UTC, weekly usage
rises from 10% to 10.25%. That is 0.25 percentage points, or 0.0025 of a
window. A planned Sonnet 4.6 session produces 50,000 output tokens. At 15 USD
per million, its credit is 50,000 × 15 / 1,000,000 = 0.75 USD. Another session
outside `agr` produces 100,000 more, worth 1.50 USD. Both contribute to the
same reading. Divide the total credit by the consumed fraction to get the
**implied ceiling**, the number of USD that would consume the whole window
at that rate.

| Evidence used | Credit (USD) | Implied ceiling (USD) | Estimate with prior (USD) |
| --- | ---: | ---: | ---: |
| Planned session alone | 0.75 | 300 | 892.592593 |
| Both local sessions | 2.25 | 900 | 900 |

The **prior** is the preset starting estimate, here 900 USD. Giving it the
weight of 0.20 windows gives (0.20 × 900 + 2.25) / (0.20 + 0.0025) = 900.
The planned session already appears in the [ledger](token-ledger.md). Its
reconciled credit is a lower bound, so a local total below 0.75 would skip the
interval. Adding the close to the ledger would charge that session twice.

An explicit percentage update scans only the selected agent's transcripts.
For example, a Claude Code update leaves Codex token counts and historical
quota readings untouched. The TUI background worker still scans both providers.

For each relevant slice, multiply each token class by its built-in price per
million, sum and divide by one million. A Fable 5.2 example has 100,000 fresh
inputs, 10,000 outputs, 100,000 cached reads and 60,000 cache writes. Of those
writes, 20,000 last five minutes and 30,000 last an hour, leaving 10,000
unspecified. The six contributions in USD are 0.80 + 0.40 + 0.02 + 0.10 +
0.20 + 0.48 = 2.00. With 1.00 of Sonnet work in the same interval the shared
pool sees 3.00 and the Fable pool sees 2.00.

### When to skip or wait

The first reading sets an **anchor**, the earlier boundary of the interval.
A rise below 0.25 percentage points holds the anchor so small steps accumulate.
Each relevant route must lie wholly inside the interval and every matched
observation must have positive credit. An interval with only local, unrouted
work can qualify.
While an execution is still running at the later snapshot, the earlier boundary is held,
so periodic probes during a run do not split it; the first snapshot after the run ends
evaluates the whole span. An execution that began before the earlier snapshot is only
partly inside the interval, so that interval is skipped rather than attributing all of its
credit to the remaining quota increase. An unmeasured overlap, or a route that was never
completed and was still within its 5-hour allowance at the earlier snapshot, also skips the
interval. Reset changes, declining usage and missing measurements prevent an inappropriate
interval update. Apart from held boundaries, each interval boundary is advanced so the
interval is not reused and an abandoned route cannot block later intervals.

The snapshot query includes the ten-minute buckets containing both endpoints.
It examines actual response times because a bucket can include work on either
side of a reading. Here are three successive decisions on a Codex session pool.

| Readings (UTC) | Response times within candidate buckets | Decision |
| --- | --- | --- |
| 12:02 to 12:08 | 12:02 and 12:03 together | Skip. The earlier endpoint is excluded and these counts cannot be split. |
| 12:08 to 12:10 | Previous bucket ends at 12:03. A new bucket starts at 12:10. | Count the 1.50 USD at the included right endpoint. |
| 12:10 to 12:15 | 12:10 and 12:11 together | Skip. Preserve the previous match. |

A scan and a quota reading write to the same SQLite database. A writer
waits only 10 ms for SQLite. If a sweep holds a transaction for 300 ms,
a concurrent reading could lose both its session and weekly records.
Explicit scans therefore take the same project usage lock as the reading
before each write transaction. They release it between batches, so walking
files and parsing transcripts leave the project available. The background
scanner and other projects still use SQLite's bounded wait independently,
so these sources of contention can still leave gaps.

A single unread line can hide spend at any time and invalidate a whole sweep.
For example, suppose a scan finds 100,000 output tokens for a planned
Codex response and a symbolic link to a second transcript. The scanner
leaves the link alone. The first response covers the planned 1 USD, but
the second session's cost is unknown, so calibration skips the interval.
A malformed speed or service tier also leaves the price uncertain.
A fresh complete sweep can qualify the next clean interval. Persistent unread
history can prevent learning indefinitely. Deleted histories, off-machine use,
late appends and login directories shared by different accounts can still
escape the check. A change in the login key starts a new anchor but earlier
statistics remain pooled. The list-price approximation ignores custom route
prices. It skips unsupported providers, models without a known built-in price
and nonstandard speed or tier. Repeated noisy percentages may pass the minimum
increase and outlier checks even when the proportionality assumption fails.

Run `python -m pytest tests/test_credit_calibration.py` through the
[contributor checks](contributing.md) to reproduce these examples.

(prior-shrinkage-estimator)=
### Prior shrinkage estimator

Let {math}`C_0` be a preset credit ceiling, {math}`S_c` accumulated measured quota
credit from accepted calibration intervals and {math}`S_f` their consumed quota fraction.
The implementation's empirical Bayes calibration uses fixed prior strength
{math}`F_0=0.20`:

```{math}
\widehat C=\frac{F_0 C_0+S_c}{F_0+S_f}.
```

With no accepted evidence it retains the preset. For {math}`S_f>0`, the same
expression is a weighted average of the preset and the observed quota-credit ceiling:

```{math}
\widehat C=
\frac{F_0}{F_0+S_f}C_0+
\frac{S_f}{F_0+S_f}\frac{S_c}{S_f}.
```

Intervals whose implied ceiling falls outside 0.1 to 10 times the prior are
rejected as outliers. When accumulated fraction exceeds two windows, both cost
and fraction statistics are rescaled together to cap the fraction at two.
Older evidence consequently receives less influence as new intervals arrive.
Explicit manual credit overrides remain exact and are not calibrated.

The result is a shrinkage point estimate with reported support statistics. The
implementation does not compute posterior intervals for pool ceilings. A large
support count does not establish that quota consumption is linear or that all
background use was captured. The {ref}`credit contract <remaining-credit-budgets>`
defines the parameters and stored metadata; the [evaluation guide](evaluation.md)
describes how to assess estimates prospectively.

## 7 Planning and execution feedback

### Recheck before launch

Selection and execution can be separated in time. `agr plan` reconstructs
the current eligible inventory and validates the selected qualified model and
effort against it. When live credit and the decision's required invocation credit
are both available, it rejects a requirement exceeding that live balance. It does
not manufacture a missing requirement estimate.

An optional host-affinity policy can prefer an eligible native host route from
the decision's scored panel when its score is within an absolute tolerance:

```{math}
J_{\mathrm{native}}\leq J_{\mathrm{chosen}}+\epsilon_{\mathrm{host}}.
```

The tolerance is in score units, not a percentage. This preference does not create
a new howhard receipt for the substituted invocation. `needs_review` remains an
instruction for the caller to honor. The
{ref}`execution-plan contract <execution-plan-resolution>` specifies candidate
checks, available score fields and the emitted invocation parameters.

### Feedback follows the actual invocation

| Execution | Feedback path |
| --- | --- |
| The selected route executes as matched to its receipt | Follow `matched_receipt` and record the observed result against that receipt |
| Host affinity chooses a different native route | Follow `raw_native`; retain the actual model and effort |
| Native launch fails and the caller uses the supplied CLI fallback | Record raw native feedback for the execution that actually ran |
| A plan is created but no worker runs | Retain the plan; do not invent an outcome or usage measurement |

The host invokes native tools or runs the emitted `agr exec` CLI wrapper, which launches
the target worker. `agr exec` records process attachment and exit events in `routes.sqlite3`;
native completion hooks write to the same store. howhard records the outcome, measured
usage and memory updates.
Unknown measurements stay unknown. agroute's route history provides planning
provenance and does not replace howhard's execution evidence.

(codex-turn-usage)=
### Counting Codex tokens per turn

The objective is zero error in each token count for one successful turn. The
{ref}`app-server channel <exec-input-channel>` keeps a running counter for each
field. This costs a few integers per thread and turn and avoids rereading session logs.
It assumes the following.

1. The thread starts at zero or resumes with a first update describing a new request.
2. Each cumulative counter rises or stays level. Notifications arrive in turn order.
3. If the server supplies only request counts, each update describes a separate request.

A turn can call a tool and then ask the model what to do with its result. That gives
two requests. In a `thread/tokenUsage/updated` notification, `tokenUsage.last` describes
the latest request and `tokenUsage.total` counts the thread so far. For each field,
charge the increase since the highest total seen. The example uses input tokens.

| Turn | Last request | Thread total | Added to turn | Turn so far |
| --- | ---: | ---: | ---: | ---: |
| First | 7 | 7 | 7 | 7 |
| Same update again | 7 | 7 | 0 | 7 |
| First, after tool result | 4 | 11 | 4 | 11 |
| Second | 8 | 19 | 8 | 8 |
| Second, another equal request | 8 | 27 | 8 | 16 |

Taking only the last request loses the first 7 inputs. Adding every notification
counts those 7 twice. Copying the final thread total into the second turn charges the
first turn's 11 inputs again. With a fresh process resuming the thread, the first
observed total is 19. Only the latest 8 belong to the new request. Store 19 as the
baseline for the next increase, which adds another 8. The same arithmetic gives
2 and 8 cached inputs, 5 and 12 outputs, and 1 and 4 reasoning outputs. Cached inputs and
reasoning outputs already belong to their respective input or output totals.

A missing intermediate update is recoverable when a later total spans it. A missing
final update can leave an undercount. A resumed process cannot infer work missed
before its first new request or distinguish an old request replayed under the new
turn ID. A decreasing counter adds nothing until it exceeds its previous high.
For example, when the input total goes from 7 to 4 to 6 to 11, the two lower
readings add nothing. The last update adds 11 − 7 = 4, bringing the turn to 11.
Without totals, the channel adds each available `last` count and cannot identify
duplicates. A failed or interrupted turn emits no successful completion.

**Native comparison (2026-12-29 UTC).** With codex-cli 0.180.0, we ran
`codex exec --json` and then `codex exec resume --json` in a new process on the
same thread. Each turn made one shell call and produced two counter updates.
In both runs, native `turn.completed.usage` matched the final session
`token_count` totals. Each triple below gives input, cached input and output tokens.

| Run | Native usage and session total | Last request | Increase attributable to this turn |
| --- | --- | --- | --- |
| Fresh | 23555, 21083, 51 | 11813, 11739, 5 | 23555, 21083, 51 |
| Resumed | 48662, 45408, 102 | 12589, 12515, 5 | 25107, 24325, 51 |

On resume the channel deliberately differs from the observed native value.
Charging 48662 inputs would bill the first 23555 twice. The new work is
48662 − 23555 = 25107 inputs. In the synthetic app-server replay, the first
resumed update reports 36073 cumulative inputs. The channel charges the latest
12518 and uses 36073 as its baseline. The next update adds 48662 − 36073 = 12589.
The replay reconstructs the two requests from the measured counters. It cannot
establish how other CLI versions or different notification sequences behave.

**Historical measurements.** Before the fix for #423, multi-request turns captured
through this channel since #195 lost every request except the last. The old stream
alone cannot recover those counts. The fix leaves stored howhard observations and
calibration statistics intact. For an accepted interval, undercounted credit lowers
the numerator of the {ref}`credit estimate <prior-shrinkage-estimator>` at the same
quota use. New measurements can reduce that bias over time. Correcting a historical
observation requires independent evidence for the same turns and does not replay
an already accepted interval. Clearing usage does not erase learned statistics.

Reproduce the examples and synthetic replay with
`python -m pytest tests/test_exec_send_interrupt.py -k 'codex_turn_usage or codex_send_resumes'`.

## 8 State and observability

Git worktrees share repository state under the common Git directory while each
operation captures its current checkout. Plain folders use local `.agroute`.
Explicit state selection enforces project/store identity checks. This lets parallel
worktrees share availability and history without making a sibling checkout a
required application dependency.

The [quota history store](quota-history.md) keeps accepted limit readings and window changes for later inspection.

| State | Purpose |
| --- | --- |
| `usage.json` | Native usage, reset and availability evidence |
| `prices.json` | Validated local price resolutions and expiry |
| `credit_calibration.json` | Pool snapshots and calibration statistics (in the user spool unless state is explicitly selected) |
| `routes.sqlite3` | Authoritative route, worker attachment, completion, and closure history plus compact route, decision, and observation indexes |
| howhard's own store | Decisions, execution outcomes, accounting and semantic memory |

`agr list`, `agr show` and `agr tui` combine route and howhard evidence
for inspection. Active route counts include only admitted `agr plan` routes (and
switched continuations) whose worker execution is still in flight and whose owning
conversation (`owner_session`) and OS process (`owner_process`) remain active; workers
terminated via `swarm` `kill` or `manage_subagents` `kill_all` or exited CLI
`worker_process` executions leave `routed_count` (`route_status` `done` with `OUTCOME = —`;
`STATE` says how the run ended) while awaiting `howhard` observation, unplanned `howhard` receipts carry no active route
status, and unclosed routes whose owning conversation ends via the host's session-end hook
or whose owning process exits render as `stale` without imposing a wall-clock TTL on
long runs. A planned or pending record is not proof of completed execution.
The {ref}`state contract <worktree-state-contract>` and
{ref}`monitoring contract <realtime-route-monitoring>` define ownership and display.

## 9 Evidence needed for the user benefit

The intended benefit is making useful task progress across available coding-agent
capacity. Demonstrating that benefit requires more than counting eligible routes
or inspecting plausible plans. Evaluate whether plans execute with the requested
controls, whether live quota changes are handled correctly, whether budget estimates
predict subsequent consumption, and whether total cost and completion time improve.

Include usage refresh, routing, howhard inference, learning, execution and rework
in the relevant cost and latency measures. Alternative-route outcomes require actual
executions or a prospective comparison; they cannot be inferred from unrun plans.
The [evaluation guide](evaluation.md) separates implementation checks, credit
estimation and policy-value evidence.
