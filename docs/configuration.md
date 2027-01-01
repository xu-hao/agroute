# Configuration

`agroute` layers three configuration sources in order:

1. Packaged defaults (`agroute/data/default_config.toml`).
2. Optional user configuration at `${XDG_CONFIG_HOME:-~/.config}/agroute/config.toml`
   on Linux/macOS or `%APPDATA%\agroute\config.toml` (falling back to
   `<home>\AppData\Roaming\agroute\config.toml`) on Windows
   (or `AGROUTE_USER_CONFIG`; disable with `--no-user-config`).
3. Project `agroute.toml` in the current directory, or `--config PATH`.

## Settings that need your approval

A project file comes with its repository. Three of its settings can run a command as you, so
`agr` uses them only after you approve them once with `agr config trust`:

- `[hooks] pre_plan`
- `[agents.<agent>] usage_probe_cmd`
- `state_dir`, the state directory. `agr exec` runs the worker command stored there. A relative
  value is resolved from the directory of the file. `--state-dir` replaces it, and so does
  a non-empty `AGROUTE_STATE_DIR` when your user configuration sets no `state_dir`. A `state_dir` in your
  user configuration needs no approval; an approved project value replaces it.

The same approval covers a default state directory that may have come with the files: `.agroute` in a
directory outside Git, or `agroute` in a bare repository, unless `agr` created it itself. See
{ref}`the rules for this directory <default-store-approval>`.

Until then, a command that needs one of them stops and names the file, the settings and the
command to run. The same holds for a `--config` file. Your user configuration never needs
approval, and empty commands (`[]`) run nothing and need none. A changed value needs a new
approval. One approval covers all linked worktrees of a repository. See
{ref}`project-config-approval` for the full rule.

Unknown keys, out-of-range percentages, negative or non-finite credit reserves, negative
`host_affinity_epsilon`, bare models containing `/` or `:`, `model_default` effort strings, and
configured candidate `rate_card.model` mismatches are refused before any state is modified.

## Dynamic model discovery

Packaged defaults in `agroute/data/default_config.toml` set `native_candidates = []` and
`cli_candidates = []` for every agent. `agroute` discovers each agent's available models and
supported reasoning efforts dynamically at runtime from its local installation (`agr models`),
so configuration files do not need static model lists as providers release new models and
retire older ones. Discovery retains every current model and supported effort, without
numeric caps; see the {ref}`selection rules <candidate-qualification>`.
Explicit candidate lists override discovery for their respective surface. `candidates`
and `inventory` emit the full eligible inventory; `--include-agents` restricts agents
by policy, and never serves as an automatic size limit.
Named profiles add reusable agent, model, and effort filters while keeping discovery active.

Prices follow the {ref}`rate-card precedence <price-precedence>`:

- A candidate entry may carry either an optional `usd_per_mtok` or a `howhard-rate-card-v1`
  `rate_card`, but not both, and that price wins.
- Otherwise a per-model entry under `[agents.<agent>.prices."<model>"]` applies. It holds
  either `usd_per_mtok` alone or all six rate categories, and works alongside discovery.
  Entries that match no local candidate are allowed at config load (so shared user configs stay
  valid across hosts and surfaces) and emit a routing warning when they match no configured or
  discovered candidate on an enabled agent. See {ref}`per-model user prices <per-model-prices>`.
- Otherwise the non-expired snapshot entry from `agr prices resolve --file <path>`
  (`<state_root>/prices.json`, then the per-user
  {ref}`shared price file <shared-price-file>`) or the built-in catalog prices the cell, whichever took effect
  later (or via a labelled `"alias"` guess; see {ref}`calling-agent price resolution <calling-agent-price-resolution>`).

A configured candidate `rate_card`'s `model` must match the cell's emitted qualified model ID
(`<agent><namespace_separator><model>`, for example `agy/gpt-oss-120b-medium` or
`claude:claude-sonnet-5-5`); `agroute` refuses mismatches at config load with an error naming
`agents.<agent>.<surface>[i].rate_card.model`, before `howhard` can reject the inventory.

(candidate-filter-profiles)=
## Named candidate-filter profiles

Define optional `[profiles.<name>]` tables in user or project configuration, then pass
`--profile <name>` to `agr candidates`, `agr inventory`, and `agr plan`:

```toml
[profiles.review]
include_agents = ["claude", "agy"]
include_models = ["claude/*opus*", "agy/gemini-*"]
exclude_models = ["*experimental*"]
include_efforts = ["high", "fixed"]

[profiles.quick]
exclude_agents = ["claude"]
exclude_efforts = ["max", "xhigh"]
```

Names contain only ASCII letters, digits, `_`, or `-`, with a maximum of 64 characters.
Each profile must specify at least one of these filter keys; unknown keys and wrong types
are rejected at load time:

| Key | List items | Effect |
| --- | --- | --- |
| `include_agents` | Registered agent IDs (`codex`, `claude`, `agy`) | Keep only these agents. |
| `exclude_agents` | Registered agent IDs | Remove these agents before quota refresh. |
| `include_models` | Non-empty trimmed glob strings | Keep cells matching at least one pattern. |
| `exclude_models` | Non-empty trimmed glob strings | Remove matching cells, even if included. |
| `include_efforts` | Valid effort IDs or `"fixed"` | Keep cells with a listed effort. |
| `exclude_efforts` | Valid effort IDs or `"fixed"` | Remove cells with a listed effort, even if included. |

All values are lists of strings, deduplicated in their original order. Omit a key to leave
that dimension unconstrained. An `include_*` list must be non-empty; `exclude_* = []` is
allowed. Effort IDs follow the ordinary `effort_id` validation (letters, digits, `_`, `-`,
at most 64 characters; no `model_default`, `none`, or `null` sentinels).
`"fixed"` selects only cells with `effort = null`, including configured candidates that
omit effort. It does not select a string effort label of `"fixed"`.

Model globs use case-sensitive Python `fnmatchcase` rules (`*`, `?`, and bracket classes).
Patterns without `/` or `:` match the bare model ID. Patterns containing either separator
match both `<agent>/<model>` and `<agent>:<model>`, regardless of `routing.namespace_separator`.
For example, `*opus*`, `claude/*opus*`, and `claude:*opus*` can select the same Claude model.
Includes apply before exclusions, and exclusions win. Filters apply to configured and
discovered cells on the surface selected for the current host.

Layers merge profiles by name (`default -> user -> project`): a later definition replaces
the entire earlier definition of the same profile, preserving profiles with other names.
Packaged defaults contain `profiles = {}`. `agr config show --json` exposes the effective
`profiles` table; `agr config set-plan` preserves profile tables and comments.

Use the same profile when generating candidates and planning the resulting decision:

```sh
agr candidates --host agy --profile review --output candidates.json --json
agr inventory --host agy --profile quick --name quick
agr plan --host agy --profile review --decision decision.json --prompt-file task.txt --json
```

`--include-agents` intersects with the profile's agent filters. Agents removed by either
constraint are never quota-probed. Unknown profiles fail closed and list configured names;
an empty eligible pool fails with structured exclusion details. Planning rechecks the
profile against the chosen cell and every host-affinity alternative. See the
{ref}`profile output contract <profile-filter-contract>` for metadata and diagnostics.

## Plan admission hooks

A user configuration, or a project configuration that you approved, can run a local program
before publishing a plan.
For example, a project can check the proposed route against other assignments in its store.

```toml
[hooks]
pre_plan = ["python3", "scripts/check_assignment.py"]
pre_plan_timeout_seconds = 10.0
```

Each layer overrides individual keys. The packaged command is `[]`, which disables the hook.
Setting `pre_plan = []` in the project disables an inherited user command. The timeout defaults
to 10 seconds and accepts finite numbers greater than zero through 300. The command is an
argument vector of non-empty strings. It runs directly with the caller's environment and
permissions, with the capture root as its working directory. The approval covers the command,
not the code it runs, so review the hook code before you approve it in a new checkout.

`agr config show --json` includes the effective `hooks` table. The hook reads the
{ref}`plan admission payload <pre-plan-contract>` from standard input. Exit zero to admit the
plan, or exit nonzero with a reason on standard error to refuse it.

## Permissions of Claude CLI workers

`cli_permission_mode` and `cli_allowed_tools` under `[agents.claude]` let unattended `claude -p`
workers edit files or run commands. Both are unset by default. `cli_allowed_tools` and the
`bypassPermissions` mode are allowed only in the user configuration: a project `agroute.toml` or
`--config` file that sets either is refused. A project file can still set the other modes for
anyone who runs `agr` in that checkout. Read
{ref}`what each mode allows <claude-cli-permissions>` before you set them.

## Local OpenHands workers on Fireworks

OpenHands is a paid CLI target, disabled by default. Install the OpenHands CLI
and supply `FIREWORKS_API_KEY` to `agr exec` through the environment. Headless
execution automatically approves tool calls in the selected workspace. Enable
the worker only in your **user configuration**. A project can disable it.

The following example uses illustrative USD rates per million tokens. Replace
them with your account's input, cached input and output rates. The limit,
window and per-task hold are all required.

```toml
[agents.openhands]
enabled = true

[agents.openhands.meter]
cap_usd = 10
window_seconds = 86400
reserve_usd = 2
input = 2
cache_read = 0.50
output = 8
```

Use `agr models` and `agr candidates --host codex` to inspect
`openhands/deepseek-v4p1-flash`. Select the cell with no effort override and
supply the task via `agr plan --prompt` or `--prompt-file`. Run the planned
command with `agr exec ROUTE_ID`. The worker uses the Fireworks inference
endpoint and a temporary home. Only the final answer goes to standard output.
Failures return nonzero. A second launch requires another plan.

Inspect the meter via `agr usage show --agent openhands --json` or open Credits
in `agr tui`. Each state directory accounts for its own reservations and
estimated charges. All jobs sharing one limit must use the same store and
configuration. Closing an unlaunched plan releases its hold. A launched job
without readable usage keeps its hold. An individual job can exceed its
reservation. See the [rolling allowance calculation](quota-history.md#a-rolling-dollar-limit-for-openhands).

## Example `agroute.toml`

```toml
[routing]
default_host = "agy"
host_affinity_epsilon = 0.0
namespace_separator = "/"

[agents.agy]
enabled = true
plan = "ultra-200"
exclude_quota_groups = ["3p"]
max_session_used_pct = 90.0
max_weekly_used_pct = 95.0
max_tier_used_pct = 95.0
host_reserve_pct = 5.0
host_reserve_credit_usd = 20.0
min_remaining_credit_usd = 5.0
usage_stale_after_seconds = 1800
usage_probe_cmd = []

[agents.codex]
enabled = true
plan = "pro-200"
max_session_used_pct = 90.0
max_weekly_used_pct = 95.0
max_tier_used_pct = 95.0
host_reserve_pct = 0.0
host_reserve_credit_usd = 0.0
min_remaining_credit_usd = 0.0
usage_stale_after_seconds = 1800
usage_probe_cmd = []

[agents.claude]
enabled = true
plan = "max-20x"
usage_stale_after_seconds = 1800
max_session_used_pct = 90.0
max_weekly_used_pct = 95.0
max_tier_used_pct = 95.0
host_reserve_pct = 0.0
host_reserve_credit_usd = 0.0
min_remaining_credit_usd = 0.0
usage_probe_cmd = []
```

`agents.<name>.usage_stale_after_seconds` is a positive number of seconds (default
`1800`) for each provider. `usage_low_headroom_pct` (default `20.0`) and
`usage_low_headroom_stale_after_seconds` (default `60`) tighten freshness automatically
when an eligible window's usable headroom before its effective cutoff falls below
`usage_low_headroom_pct`, so routing re-probes near-cap buckets sooner without double-probing
back-to-back `candidates` and `plan` calls or spamming already-exhausted windows. Before
routing, known stale or expired scopes and missing evidence trigger a bounded refresh; a
failed refresh excludes that provider with a retry reason. Unknown unreported windows stay
`null`. See the {ref}`quota freshness contract <native-quota-tracking>` for partial reports,
retries, and offline inspection.

(subscription-plan-presets)=
## Subscription plan presets, cost overrides, credit ceilings, and quota-group exclusions

Each `[agents.<name>]` section accepts a `plan` selector, a subscription cash cost, and
independent quota-credit ceilings:

- `plan = "auto"` (packaged default) resolves credit and cost from the provider's detected
  plan. `""` or `"none"` disables preset lookup, leaving any explicit `credit` override in
  place. An explicit preset or alias selects the corresponding packaged subscription.
  When the provider itself reports a free plan, the agent is not offered, whatever `plan` says.
  Without such a report, a configured `plan = "free"` for `agy` only sets the credit ceilings.
- `monthly_cost_usd` optionally overrides the preset's monthly subscription cost. When the
  plan has a known cost, `weekly_cost_usd` is derived as
  `monthly_cost_usd * 7 / 30`.
- `credit = {}` optionally overrides quota credit ceilings. Its `session_5h_credit_usd` and
  `weekly_7d_credit_usd` values, including values under
  `tiers.<quota_group>.{session_5h_credit_usd, weekly_7d_credit_usd}`, are list-price
  credit ceilings in USD. Manual credit overrides remain exact and are not recalibrated.

Packaged plans keep cash cost separate from quota credit:

| Agent | Plan | Aliases | Monthly cost | Credit ceilings |
| --- | --- | --- | ---: | --- |
| `agy` | `free` | `google-ai-free`, `google ai free` | $0 | `gemini`: $3 session / $10 weekly |
| `agy` | `plus-8` | `plus`, `google-ai-plus`, `google ai plus` | $8 | `gemini`: $12 / $50 |
| `agy` | `pro-20` | `pro`, `google-ai-pro`, `google ai pro` | $20 | `gemini`: $32 / $135; `3p`: $5 / $10 |
| `agy` | `ultra-100` | — | $100 | `gemini`: $80 / $337.50; `3p`: $12.50 / $25 |
| `agy` | `ultra-200` | `ultra`, `google-ai-ultra`, `google ai ultra` | $200 | `gemini`: $320 / $1,350; `3p`: $25 / $50 |
| `claude` | `pro-20` | `pro`, `claude-pro` | $20 | shared: $18 / $45 |
| `claude` | `max-5x` | `max_5x`, `claude-max-5x` | $100 | shared: $90 / $225; `fable` weekly: $75 |
| `claude` | `max-20x` | `max_20x`, `claude-max-20x` | $200 | shared: $360 / $900; `fable` weekly: $300 |
| `codex` | `plus-20` | `plus`, `chatgpt-plus` | $20 | shared: $20 / $50 |
| `codex` | `pro-100` | `prolite` | $100 | shared: $100 / $250 |
| `codex` | `pro-200` | `pro`, `chatgpt-pro` | $200 | shared: $200 / $500 |
| `codex` | `pro-500` | `promax` | $500 | shared: $500 / $1,250 |

The credit column lists `session_5h_credit_usd` / `weekly_7d_credit_usd` unless it names a
single weekly tier ceiling. Credit ceilings are capacity estimates, not subscription charges.
For multi-tier plans, weekly subscription cost is allocated across quota pools in proportion
to their calibrated weekly credit ceilings; each pool exposes its `cost_per_credit`. A free
plan has `cost_per_credit = 0.0`; pay-as-you-go without a subscription plan uses `1.0`.

Configuration layers (`default -> user -> project`) replace an earlier `plan`, apply an
explicit `monthly_cost_usd` override, and deep-merge `credit` overrides over the selected
preset. The former `session_5h_usd` / `weekly_7d_usd` names remain accepted as input aliases
for credit overrides; normalized configuration and emitted credit fields use the explicit
`*_credit_usd` names.

Inspect or persist `[agents.<agent>].plan` from the CLI while preserving existing TOML comments,
keys, and subtables:

```sh
agr config show --json
agr config set-plan agy ultra-100 --json
agr config set-plan claude max-20x --project --json
agr config set-plan codex promax --json
```

- `exclude_quota_groups = []`: list of quota-group labels (for example `["3p"]` under
  `[agents.agy]`) to exclude while keeping dynamic model discovery active for remaining groups.
  See {ref}`remaining credit budgets <remaining-credit-budgets>`.
- Omitting `effort` on a configured `native_candidates` / `cli_candidates` entry records
  `effort = null` (since TOML has no `null` literal) and omits CLI/native effort flags; setting
  `supports_effort = true` with an omitted `effort` is refused. Discovered fixed-effort models
  (Antigravity `agy models` entries with no effort level such as `gemini-pro-orchestrator*`, or
  Codex/Claude catalog entries with an empty effort list) automatically emit `effort = null` and
  `supports_effort = false`. Optional `supports_effort = false` on a configured candidate that
  keeps an explicit string `effort` continues to omit CLI/native effort flags while retaining that
  label.

(credit-reserves)=
## Credit reserves

`max_session_used_pct`, `max_weekly_used_pct`, `max_tier_used_pct` and `host_reserve_pct` are
percentages, so the headroom they leave grows and shrinks with each window. Five percent of a
75 USD model tier is 3.75 USD, less than one worker may spend, while five percent of a 900 USD
weekly window is 45 USD. Two per-agent options keep at least a fixed amount of quota credit, in
USD at the provider's list-price basis, in every window with a known credit ceiling: the 5-hour
session, the weekly window and each per-model tier.

| Option | Default | Applies when | Keeps |
| --- | ---: | --- | --- |
| `host_reserve_credit_usd` | `0.0` | the agent is the routing root (`--host`) | credit for the root's own work |
| `min_remaining_credit_usd` | `0.0` | any root routes to the agent | a safety margin |

```toml
[agents.claude]
plan = "max-20x"
max_session_used_pct = 90.0
max_weekly_used_pct = 95.0
host_reserve_pct = 5.0
host_reserve_credit_usd = 25.0
min_remaining_credit_usd = 10.0
```

Both dollar and percentage reserves stack the routing root's host reserve on top of the target
base reserve (`base + host`), while reconciling percentage against dollar reserves per window by
taking the stricter of the two rather than adding percentage and dollar reserves together:

- **While another agent routes to Claude (`target`)**: the nominal dollar reserve is `10 USD`
  (`min_remaining_credit_usd`), and the nominal percentage cutoff reserve `100% - eff_lim` is
  `10%` on the 360 USD session (`36 USD`) and `5%` on the 900 USD week (`45 USD`). Each window
  holds back the larger reserve: `36 USD` on the session and `45 USD` on the week (whereas on a
  smaller plan such as `plus-20` with a 20 USD session and 50 USD week, a `10 USD` dollar reserve
  exceeds `10% = 2 USD` and `5% = 2.50 USD` and holds back `10 USD` in both windows).
- **While Claude is the routing root (`--host claude`)**: the nominal dollar reserve stacks to
  `10 + 25 = 35 USD`, and `host_reserve_pct` lowers `target_base_lim` by `5%` before applying
  `max_tier_used_pct`, stacking the nominal percentage reserve to `15%` (`10% + 5%`) on the
  360 USD session (`54 USD`) and `10%` (`5% + 5%`) on the 900 USD week (`90 USD`). Each window
  holds back `max(pct_rsv_nom * ceiling, usd_rsv_nom)`: `54 USD` on the session and `90 USD` on
  the week, matching `$RSV(eff)` and `$LEFT` in `agr tui`.

Each credit reserve value is a non-negative finite number. The `max_session_used_pct`,
`max_weekly_used_pct` (each lowered by `host_reserve_pct` on the routing root) and
`max_tier_used_pct` limits also stay active as percentage exclusion thresholds, including on
windows whose credit ceiling is unknown.

`credit_calibration` reports the amount held back in each window as `reserve_credit_usd`.
`credit_budget` keeps only the fields `howhard` accepts, and its remaining amounts already
exclude the reserve.

A window whose credit ceiling is unknown, because no plan preset or `credit` override covers it,
cannot hold a credit reserve. It keeps only its percentage limits, and `candidates`, `inventory`
and `plan` add a warning naming the agent, quota group and window; configure a `plan` or
`credit` ceiling to apply the reserve there. See
{ref}`remaining credit budgets <remaining-credit-budgets>` for the formula and the reported
fields.

(howhard-inventories)=
## Generating `[inventories]` for `howhard.toml`

`howhard` accepts explicitly named `[inventories]` in `howhard.toml` selected via
`howhard ... --inventory NAME` or Python `inventory="NAME"`. Generated cells carry an `agent`
label, which needs `howhard` 6.0.0+. Generate a filtered inventory
table for the current host with:

```sh
agr inventory --host agy --name router
```

The output begins with one `# warning:` comment line for each routing warning, such as a stale
provider or a window that cannot hold a credit reserve, so the warnings stay visible in
`howhard.toml`.

When availability changes dynamically with live usage windows, pass the fresh candidate list
from `agr candidates --host HOST --output FILE` to `howhard ... --candidates FILE`.
