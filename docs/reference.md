# Routing and storage contracts

`agroute` connects native agent quota state to `howhard` 6.0.0+
candidate selection and host execution surfaces.

The [technical report](technical-report.md) connects these contracts into one
workflow. The [evaluation guide](evaluation.md) describes how to assess routing
and credit estimates on genuine work.

(candidate-qualification)=
## Candidate qualification, dynamic model discovery, and surface separation

An agent's native delegation tool (used when `target_agent == host_agent`) exposes different
controls from its non-interactive CLI (used when `target_agent != host_agent`). Each agent
supports two distinct candidate surfaces in `agroute.toml`:

- `native_candidates`: candidate `(model, effort)` cells enforceable through the host's
  native delegation tool (`swarm` or `invoke_subagent` in Antigravity, `Agent` in Claude Code,
  or `spawn_agent` in Codex).
- `cli_candidates`: candidate `(model, effort)` cells enforceable through the target's
  non-interactive CLI (`codex exec`, `claude -p`, or `agy -p`).

By default, `agroute` leaves `native_candidates` and `cli_candidates` empty in its packaged
defaults and automatically discovers the currently available models and reasoning efforts
from the locally installed agents at runtime:

- **Codex (`codex`)**: reads `${CODEX_HOME:-~/.codex}/models_cache.json`, keeps visible models
  from the highest available numeric generation in model slugs (opaque unversioned IDs
  are retained), ordered by `priority`, and emits every supported reasoning level
  (`supported_reasoning_levels`).
- **Claude Code (`claude`)**: reads the newest readable catalog in
  `${CLAUDE_CONFIG_DIR:-~/.claude}/cache/model-catalog/*.json` whose selected models carry
  `runtime` (skipping damaged or unreadable files and never taking companion files such as
  `*.badges.json` whose models carry no `runtime`), selects `main` (`quick_select`) models
  (falling back to all catalog models only when none are marked), infers quota tier
  (`opus`, `fable`, `sonnet`, `haiku`), and emits every `runtime.effort_levels` value (`[]`
  emits fixed-effort `effort = null`). When the newest catalog omits `runtime.effort_levels`
  for any selected model, those models fall back to their declared default effort (or
  `medium`); when that happens, or when the directory contains `*.json` files but none is a
  readable catalog with `runtime`, `agr candidates --json`, `agr inventory`, `agr plan`, and
  `agr prices pending` add one entry to `warnings` explaining how to refresh the catalog or
  configure explicit candidates (plain `agr candidates` emits only the candidate array).
- **Antigravity (`agy`)**: queries `agy models` (bounded to 15 seconds, ending its process
  tree on timeout or interruption like a usage command; successful answers are cached in
  `${AGROUTE_SPOOL_DIR:-~/.local/share/agroute}/agy_models_cache.json` for 1 hour, while a
  failed, empty, or timed-out answer is remembered only in memory for 60 seconds so one
  `agr` command waits at most once while the next command and later `agr tui` refreshes try
  again; refreshable once per call via `agr models --refresh`) for both surfaces, retaining
  every listed model. Each listed slug
  names one `(model, effort)` cell, for example `gemini-4-carbon-high` at effort `high`. The
  native `swarm` tool runs any listed slug, so `native_candidates` and `cli_candidates` hold
  the same discovered cells. Antigravity's `invoke_subagent` tool accepts only the abstract
  tiers `inherit`, `flash_lite`, `flash` and `pro`, with no effort control; agroute never
  discovers them, and offers them only when listed explicitly in `native_candidates`.
  Explicit Antigravity `native_candidates` must be either a concrete model slug or one of
  those four tiers.

Inspect discovered or configured models per agent and surface with `agr models [--refresh] [--json]`.
Explicit `[[agents.<name>.native_candidates]]` or `[[agents.<name>.cli_candidates]]` entries in
`agroute.toml` or `~/.config/agroute/config.toml` override runtime discovery for that surface.

(claude-model-versions)=
### Claude model versions: the newest eligible one, and the one the alias launches

Discovered Claude models are narrowed by version when `agr candidates` and `agr plan` evaluate
them. An explicitly configured candidate list is never narrowed: every cell in it is offered as
written. `agr models` still lists every discovered model.

- **Which ids have a version.** Only `claude-<family>-<major>[-<minor>][-<yyyymmdd>]` with family
  `opus`, `sonnet`, `haiku` or `fable`, optionally followed by a context suffix such as `[1m]`.
  Versions compare as numbers (`claude-opus-5-10` is newer than `claude-opus-5-9`; a missing
  minor is `0`; the date is ignored). Any other id is left alone: it is never dropped for a
  newer one and never compared with what a launch reports.
- **Newest eligible version.** On both surfaces, a version is left out when a newer version of
  the same family is eligible, that is, when at least one cell of the newer version passed the
  profile, quota, freshness and price checks. Its `excluded` reason is `a newer version of the
  same model family is eligible: <model>`, and it raises no price request. When the newer
  version is rate limited, out of quota, unpriced under a credit budget, excluded by the
  profile or left without a usable effort, the older one stays. A newer version replaces only
  ids of the same variant: `claude-opus-5-5[1m]` stays beside `claude-opus-5-6`, because that
  newer id is not a long-context cell, and is dropped once `claude-opus-5-6[1m]` is eligible.
- **Native cells follow the alias.** The `Agent` tool takes a family alias, not a version, so a
  native cell is offered only for the version its alias launches. agroute reads that version
  from the documented `ANTHROPIC_DEFAULT_OPUS_MODEL`, `ANTHROPIC_DEFAULT_SONNET_MODEL`,
  `ANTHROPIC_DEFAULT_HAIKU_MODEL` or `ANTHROPIC_DEFAULT_FABLE_MODEL` variable in its own
  environment when it holds an id with a recognized version, else from `provider_alias_targets`
  in the model catalog it already reads (`default`, or the `bedrock`, `vertex` or `foundry`
  entry when `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX` or `CLAUDE_CODE_USE_FOUNDRY`
  is set). Every other discovered version of that family is excluded from the native surface:
  - with `the native launch alias '<family>' launches <model>, not <model>` when the launched
    version is discovered, even when that version is itself ineligible (unpriced under a credit
    budget, out of quota or excluded by the profile). An older version cannot be launched
    natively, so the family then has no native cell;
  - with a reason that also says the launched model `is not a discovered model` when it is not
    in the catalog's list. Nothing of that family is then offered natively, because a route
    would be planned, priced and reserved as one version and run as another. Let Claude Code
    refresh its model catalog (check the list with `agr models`), or name the launched model in
    an explicit `[[agents.claude.native_candidates]]` entry.

  The `claude -p` CLI takes a full model id, so the CLI surface can still offer those versions.
  The alias launches the plain id, so a long-context id of another version is excluded natively
  like any other version.
- **When the launched version cannot be established.** Neither source names the alias with a
  recognized version. Nothing is excluded on that ground. With several discovered versions the
  newest eligible one is offered and a `warnings` entry says the launched version cannot be
  established (if the newest is ineligible, the older one is offered under the same warning). A
  single discovered version is offered as before, without a warning.
- **Limits of the alias evidence.** The catalog field is not documented by Claude Code and its
  `staleAt` time is not checked. A variable value without a recognized version (an alias word,
  a provider's own id) counts as no evidence, so the catalog target is used. Gateway and other
  provider selections are not detected, and a variable set only inside the Claude Code session
  and not exported to the process running `agr` is not seen. `CLAUDE_CODE_SUBAGENT_MODEL` is
  not read: by Claude Code's documentation the `model` passed on an `Agent` call ranks above
  it, unless `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` is on, in which case Claude Code ignores the
  passed `model` and runs the subagent on that one model whatever the plan says. The same
  documentation names two exceptions, which still use the parent conversation's model: a fork,
  and a skill running in a subagent with `model: inherit`. The launch report below catches
  what these miss.
- **`agr prices pending`** evaluates no quota, so it applies the narrowing to the discovered
  list itself: it asks for the alias's version only on the native surface, and for the newest
  discovered version of each family and variant. `agr candidates` can additionally ask for an
  older version that it offers because the newer one is ineligible.

`agr candidates --host HOST` evaluates enabled agents, selects `native_candidates` for
`agent == HOST` and `cli_candidates` for `agent != HOST`, filters out quota-blocked agents
and model tiers, and prefixes every bare model ID with `<agent>/` (or `<agent>:` when
`namespace_separator = ":"`). `effort = null` (or omitted `effort` in TOML configuration and
generated `howhard.toml` inventories) represents a fixed-effort model with no selectable reasoning
effort; string `"model_default"`, `"none"`, `"null"`, and empty effort values are refused.
Every candidate cell also carries `agent`, the ID (`codex`, `claude`, or `agy`) of the agent
that would run it, in `candidates` output and in `inventory` JSON and TOML. `howhard` 6.0.0+
stores this label; it is not part of the cell's identity. Earlier `howhard` releases refuse a
cell that has it.
The emitted list is the full eligible inventory with no model-count or cell-count cap.
Efforts appear in canonical order (`low`, `medium`, `high`, `xhigh`, `max`), followed by
additional efforts in their declared order. Models in a catalog carrying `runtime` that omit
`runtime.effort_levels` fall back to the declared default effort (or `medium`), and Claude
discovery adds a `warnings` entry (visible in `agr candidates --json`, `agr inventory`,
`agr plan`, and `agr prices pending`; plain `agr candidates` emits only the candidate array).
Use `--include-agents` to restrict agents by policy.
Quota and per-bucket freshness or parse exclusions remain visible in `excluded` with their
reasons (whole-agent exclusions carry `model = null` and `effort = null`; per-candidate and
per-bucket exclusions name the candidate `model`, `effort`, and `quota_group '<group>'
(<window>): <reason>` when a specific quota bucket is stale, expired, or unparseable). Without `--json`,
`agr candidates` writes the plain JSON candidate array directly to stdout (matching
`--output`) for `howhard --candidates` compatibility; with `--json`, it emits the full
`agroute-candidates-v1` envelope (`candidates`, `excluded`, `price_request`,
`credit_calibration`, and `warnings`). If all routes are
exhausted, `agroute` fails closed with an `AgRouteError` naming each exclusion reason.
With `candidates --json`, the failing command also emits an empty `candidates` list,
structured `excluded` reasons, and `warnings` before exiting with status 1.
Consumer limits are validated by the consumer; agroute never drops cells to fit them.

(profile-filter-contract)=
## Named profiles and routing exclusions

`agr candidates --profile NAME`, `agr inventory --profile NAME`, and
`agr plan --profile NAME` use the effective `[profiles.NAME]` table documented under
{ref}`candidate-filter-profiles`. The corresponding `Router.candidates()`,
`Router.inventory()`, `Router.format_inventory_toml()`, and `Router.plan()` methods accept
`profile: str | None = None`. Omitting it applies no profile constraint. Discovery remains
active, and both configured and discovered cells are filtered on their active surface.

Unknown profiles fail closed before quota refresh, naming the unknown profile and all
configured names (or `none configured`). The starting agent list is `--include-agents` when
provided, otherwise the host followed by other registered agents. The profile's
`include_agents` intersects that list, and `exclude_agents` removes agents from it. Only
remaining agents reach quota refresh. Each profile-excluded agent produces an `excluded`
entry with `agent`, `surface` (`native` for the host, otherwise `cli`), `model = null`,
`effort = null`, and `reason = "agent excluded by profile 'NAME'"`.

For each remaining cell, model includes and exclusions use case-sensitive `fnmatchcase`:
a pattern containing `/` or `:` matches either `<agent>/<model>` or `<agent>:<model>`;
other patterns match the bare model ID. Effort includes and exclusions match exact effort
IDs; `"fixed"` matches only `effort = null`. All specified filters must pass, with exclusions
winning over includes. Filtered cells produce `excluded` entries naming their bare model,
effort, surface, and a reason such as `model excluded by profile 'NAME' (exclude_models)`
or `effort excluded by profile 'NAME' (include_efforts)`. When every agent or cell is
excluded, `AgRouteError.details` carries the usual empty `agroute-candidates-v1` envelope,
including `profile`, `excluded`, and `warnings`; `candidates --json` emits these details
alongside `error` and exits 1.

`agroute-candidates-v1`, inventory JSON, and `agroute-execution-plan-v1` always expose
`profile` as the selected name or `null`. Inventory TOML adds `# profile: NAME` at the start
when selected. Persisted `agroute-route-v1` records include `profile` when selected;
`load_repository_routes`, `agr show --json`, and `agr list --json` expose it as a name or
`null` for older or unconstrained routes. The TUI route detail displays the profile.
Planning admits only profile-eligible cells: an out-of-profile chosen cell is rejected
with its exclusion reason, and an out-of-profile native alternative cannot be selected by
`host_affinity_epsilon`.

`agr close --switched-to` is an offline closure and continuation operation: it does not
re-run `--profile` candidate admission and leaves `profile` unset (`null`) on the unscored
continuation route, while the superseded parent route keeps its original `profile`. Use
`agr plan --profile NAME --replaces ROUTE_ID` when a replacement route needs full profile
admission and `profile` metadata.

(built-in-rate-cards)=
## Rate cards on emitted candidates

`howhard` counts worker money only when every candidate cell carries a price. `candidates`
and `inventory` (JSON and TOML) therefore price every emitted cell they can, with no
configuration needed, using a per-token `howhard-rate-card-v1` `rate_card`. A card has
these fields:

- `format = "howhard-rate-card-v1"`.
- `source`: where the price came from.
- `version`: which catalog, snapshot or guess table supplied it.
- `effective_at`: when the price became effective.
- `provider`: whose price list it is.
- `model`: the emitted provider-qualified cell model, for example `claude/claude-opus-5-5` or
  `agy/gemini-4-argon-high`. It follows `namespace_separator`, because `howhard` rejects a card
  whose `model` differs from its cell's; configured candidate `rate_card.model` values are
  checked against `<agent><namespace_separator><model>` and refused at config load on mismatch.
- `service_tier = "standard"` and `basis = "estimate"`.
- `rates`: all six categories (`input`, `output`, `cache_read`, `cache_write`,
  `cache_write_5m`, `cache_write_1h`) in USD per million tokens.

Effort never changes a price. The per-token price is fixed by the model, and effort enters
`howhard`'s comparison through its per-cell token forecasts.

`agr plan` and `agr close --switched-to` also store the price on the plan and route records;
see {ref}`frozen plan prices <plan-rate-card>`.

(price-precedence)=
### Precedence

For each cell, the first rule that applies sets its price. Higher rules come first:

1. **A price on the configured candidate**: its `usd_per_mtok` or `rate_card` in
   `native_candidates` or `cli_candidates`.
2. **A per-model user price**: `[agents.<agent>.prices."<model>"]`. See
   {ref}`per-model-prices`.
3. **Non-expired saved resolution or the built-in catalog**
   (see {ref}`calling-agent-price-resolution`). The saved entry for a catalog key is the
   repository's own entry in `<state_root>/prices.json` while it is in force, and otherwise an
   entry in force in the {ref}`shared price file <shared-price-file>`:
   - If the saved entry is an active (`resolved_at <= evaluated_at < expires_at`)
     `"unlisted"` entry for the catalog key, the cell stays unpriced and is omitted from
     `price_request` until `expires_at` **unless** the built-in catalog carries an active card
     whose `effective_at >= resolved_at`, in which case the built-in card supersedes the older
     `"unlisted"` entry.
   - If the saved entry is an active `"alias"` entry (`alias_of`), the cell resolves
     to `alias_of`'s card and emits a labelled guess (`source = "guess: <reason>; priced as
     <alias_of> from <version>"`, `version = "agroute-guess-2026-11-12"`).
   - Otherwise the later-effective of an active `"priced"` saved entry
     (`effective_at = resolved_at`) and the built-in catalog card (`effective_at` at the start of
     its active period) wins; on an exact tie, the built-in card wins. Either side applies only
     once its `effective_at` has passed.
4. **Unpriced.** The cell carries neither `usd_per_mtok` nor `rate_card` (and its catalog key is
   included in `price_request` when discovered).

agroute resolves a cell's catalog key by exact rules only:

- **Claude Code and Codex**: the cell's model ID.
- **Antigravity concrete slugs** (both surfaces): the model ID with exactly `-<cell effort>`
  removed from the end, when it ends that way. For example, `gemini-4-argon-high` at `high` resolves to `gemini-4-argon`, and
  `claude-opus-5-5-low` at `low` resolves to the Anthropic `claude-opus-5-5` card.
  `gemini-4-argon-high` at `low` keeps its full ID and is unpriced.
- **Antigravity `invoke_subagent` tiers** (`pro`, `flash`, `flash_lite`, native surface only):
  an exact tier table of
  {ref}`labelled guesses <guessed-rate-cards>`. `inherit` runs the caller's model and stays
  unpriced.

Per-model user prices are keyed by the cell's bare model ID exactly as discovered or
configured, for example `gpt-oss-120b-medium` or `flash`.

### The built-in catalog

The catalog is a hardcoded snapshot of each provider's published list prices. It was
verified against the providers' pricing pages at `2026-11-12T02:18:20Z`, and a release
updates that timestamp whenever the prices are re-checked. A built-in card's `effective_at`
is the later of the verification time and its period's start:

- A price already in force at verification is effective from `2026-11-12T02:18:20Z`.
- A published scheduled change is effective from its own start, at UTC midnight. For
  example, `gemini-4-argon` changes on `2026-12-01T00:00:00Z`.
- A model added at a later check is effective from that check, at UTC midnight:
  `gpt-6.2-*` and `gemini-4-neon` from `2026-11-21T00:00:00Z`, `claude-opus-5-6` and
  `claude-sonnet-5-6` from `2026-12-23T00:00:00Z`.
- No built-in card applies before the verification time.

| Provider | Source (`source`, `version`) | Mapping onto the six categories |
| --- | --- | --- |
| Anthropic | [Claude API pricing](https://platform.claude.com/docs/en/about-claude/pricing), `anthropic-list-2026-11-12` (and `anthropic-list-2026-12-23` for `claude-opus-5-6` and `claude-sonnet-5-6`) | `input` = base input; `output`; `cache_read` = cache hits and refreshes; `cache_write` and `cache_write_5m` = 5-minute cache write; `cache_write_1h` = 1-hour cache write. |
| OpenAI | [OpenAI API pricing](https://developers.openai.com/api/docs/pricing), `openai-list-2026-11-12` (and `openai-list-2026-11-21` for `gpt-6.2-*`) | Standard short-context rows. `cache_read` = cached input. `cache_write`, `cache_write_5m` and `cache_write_1h` all equal the default 30-minute cache write (1.25x input). The optional 12-hour write (2.5x input) is not represented: Codex writes at the default lifetime, and `howhard`'s Codex usage collection records every Codex write as `cache_write`, with zero 5m and 1h tokens. |
| Google | [Google Cloud generative AI pricing](https://cloud.google.com/vertex-ai/generative-ai/pricing) (Global, Standard), `google-cloud-list-2026-11-12` (and `google-cloud-list-2026-11-21` for `gemini-4-neon`) | `cache_read` = cached input (implicit caching). All three write categories equal input, because implicit caching bills writes as ordinary input. The per-hour storage price of explicit caches is excluded. Antigravity overage credits are consumed at Gemini Enterprise (Google Cloud) consumption pricing. For these models, the Global rates equal the Gemini Developer API list prices. |
| Open-weight market estimate (`openai-oss`) | `published open-weight market estimate (gpt-oss-120b)`, `openai-oss-estimate-2026-11-12` | Only for `gpt-oss-120b`, which has no first-party list price. `input`, `output`, and `cache_read` reflect published open-weight token market rates; all three writes equal input. |

Three providers price by prompt length, and the catalog picks one row for each:

| Model | Row used | Excluded alternative | Reason |
| --- | --- | --- | --- |
| `claude-haiku-5-5` | Prompts over 100,000 tokens | Prompts up to 100,000 tokens (0.10 / 0.125 / 0.20 / 0.01 / 0.50) | Agent sessions routinely exceed 100K tokens of context. |
| OpenAI `gpt-6*` | Short context, up to 272K input tokens | Long context: over 272K input tokens costs 2x input and cache rates and 1.5x output for the whole request | The threshold is far above typical agent prompts. OpenAI's gpt-6.1-sol model page also states that usage drawn from a Codex subscription has no long-context surcharge. |
| `gemini-3.1-pro` | Standard context, up to 200,000 input tokens | Prompts over 200,000 input tokens (4 / 18 / 0.40) | Matches the standard Gemini 3.1 Pro rate in Google Cloud's agent pricing table. |

Catalog prices in USD per million tokens:

| Model | `input` | `output` | `cache_read` | `cache_write` / `cache_write_5m` | `cache_write_1h` |
| --- | --- | --- | --- | --- | --- |
| `claude-fable-5-2`, `claude-mythos-5-2` | 8 | 40 | 0.20 | 10 | 16 |
| `claude-fable-5-1`, `claude-mythos-5-1` | 10 | 50 | 0.25 | 12.50 | 20 |
| `claude-fable-5`, `claude-mythos-5` | 10 | 50 | 1 | 12.50 | 20 |
| `claude-opus-5-6` (from 2026-12-23) | 4 | 20 | 0.20 | 5 | 8 |
| `claude-opus-5-5` | 4 | 20 | 0.20 | 5 | 8 |
| `claude-opus-5`, `claude-opus-4-8`, `claude-opus-4-7`, `claude-opus-4-6`, `claude-opus-4-5` | 5 | 25 | 0.50 | 6.25 | 10 |
| `claude-sonnet-5-6` (from 2026-12-23) | 2 | 10 | 0.10 | 2.50 | 4 |
| `claude-sonnet-5-5` | 2 | 10 | 0.10 | 2.50 | 4 |
| `claude-sonnet-5` | 2 | 10 | 0.20 | 2.50 | 4 |
| `claude-sonnet-4-6`, `claude-sonnet-4-5` | 3 | 15 | 0.30 | 3.75 | 6 |
| `claude-haiku-5-5` (over 100K row) | 0.50 | 2.50 | 0.05 | 0.625 | 1 |
| `claude-haiku-4-5`, `claude-haiku-4-5-20251001` | 1 | 5 | 0.10 | 1.25 | 2 |
| `gpt-6.2-astra` (from 2026-11-21) | 8 | 40 | 0.40 | 10 | 10 |
| `gpt-6.2-sol` (from 2026-11-21) | 2 | 10 | 0.10 | 2.50 | 2.50 |
| `gpt-6-astra` | 10 | 50 | 1 | 12.50 | 12.50 |
| `gpt-6-sol` | 2 | 10 | 0.20 | 2.50 | 2.50 |
| `gpt-6.1-sol` | 2 | 10 | 0.10 | 2.50 | 2.50 |
| `gpt-6.1-terra` | 1 | 5 | 0.05 | 1.25 | 1.25 |
| `gpt-6-luna` | 0.10 | 0.50 | 0.01 | 0.125 | 0.125 |
| `gemini-4-neon` (from 2026-11-21) | 3 | 15 | 0.15 | 3 | 3 |
| `gemini-4-carbon`, `gemini-4-argon` until 2026-12-01 | 2 | 10 | 0.10 | 2 | 2 |
| `gemini-4-carbon`, `gemini-4-argon` from 2026-12-01 | 4 | 20 | 0.20 | 4 | 4 |
| `gemini-4-hydrogen` | 1.50 | 7.50 | 0.075 | 1.50 | 1.50 |
| `gemini-3.8-flash`, `gemini-3.7-flash`, `gemini-3.6-flash` until 2027-01-01 | 0.75 | 3.75 | 0.075 | 0.75 | 0.75 |
| `gemini-3.8-flash`, `gemini-3.7-flash`, `gemini-3.6-flash` from 2027-01-01 | 1.50 | 7.50 | 0.15 | 1.50 | 1.50 |
| `gemini-3.5-flash-lite` | 0.30 | 2.50 | 0.03 | 0.30 | 0.30 |
| `gemini-3.1-pro` | 2 | 12 | 0.20 | 2 | 2 |
| `gpt-oss-120b` (`openai-oss` market estimate) | 0.15 | 0.60 | 0.075 | 0.15 | 0.15 |

(guessed-rate-cards)=
### Guessed rate cards: not published prices

Antigravity's native subagent tiers name no concrete model, so no price is published for
them. So that a cross-agent inventory stays fully priced, agroute prices each tier as one
concrete model and labels the card as a guess:

- `basis = "estimate"`;
- `version = "agroute-guess-2026-11-12"`;
- `source` reads `guess: no published price for the Antigravity <tier> tier; priced as
  <model> from <version>`, where `<version>` names the catalog or snapshot that priced the
  model.

| Cell | Priced as | Reasoning |
| --- | --- | --- |
| `agy/pro` | `gemini-4-argon`, including its 2026-12-01 change | Antigravity describes `pro` only as a larger, more capable model. Gemini 4 Argon is the Gemini 4 reasoning model that Antigravity offers on paid plans. |
| `agy/flash` | `gemini-3.8-flash`, including its 2027-01-01 change | `flash` is described as a smaller, faster model. Gemini 3.8 Flash is Antigravity's baseline model. |
| `agy/flash_lite` | `gemini-3.5-flash-lite` | `flash_lite` is described as a very light model. Gemini 3.5 Flash-Lite is the newest Flash-Lite model on Google's pricing page. |

To replace a guess, set a per-model price for the tier, for example
`[agents.agy.prices."pro"]`, as described below.

(per-model-prices)=
### Per-model user prices

Price any model by its bare model ID under `agents.<agent>.prices`, in the user
configuration or a project `agroute.toml`. Discovery stays on. The model need not be in the
built-in catalog, so this is also how you price an unpriced cell.

```toml
# A full per-token card: all six categories, USD per million tokens.
[agents.claude.prices."claude-opus-5-5"]
input = 4.0
output = 20.0
cache_read = 0.20
cache_write = 5.0
cache_write_5m = 5.0
cache_write_1h = 8.0

# Or a legacy blended price on its own.
[agents.agy.prices."flash"]
usd_per_mtok = 0.9
```

Each entry is strict and must take one of two forms:

- `usd_per_mtok` alone, a positive number;
- all six rate categories, each a non-negative number.

agroute refuses a partial, combined, unknown, non-numeric or negative entry at config load
with an error that names the entry. It never merges an entry with a built-in card. Later
configuration layers replace an earlier layer's entry for the same model only. Entries that do
not match a local candidate are accepted at config load so shared user configs stay valid across
hosts and surfaces; during `candidates` and `inventory` collection, any entry under
`[agents.<agent>.prices."<model>"]` that matches no configured or discovered candidate on either
surface (`native` or `cli`) of that enabled agent adds a warning to `warnings` (and a `# warning:`
comment line to TOML inventory output).

A six-rate entry is emitted as a card with these fields:

- `source = "user config"` and `version = "user-config"`;
- `provider` set to the agent ID;
- `basis = "estimate"`;
- `effective_at` set to the evaluation time.

A `usd_per_mtok` entry is emitted as the cell's `usd_per_mtok`. Mixing money bases has a
cost: `howhard` counts worker money only when every cell uses one basis. A `usd_per_mtok`
cell, or a candidate card with another basis such as `charge`, next to `estimate` rate
cards turns the comparison off. Prefer six-rate entries.

(calling-agent-price-resolution)=
### Calling-agent price resolution (`price_request` and `agr prices`)

`agroute` never fetches prices over the network. Instead, whenever model discovery surfaces a
catalog key that has no configured price, no active built-in catalog card, and no active saved
entry in `<state_root>/prices.json` or the {ref}`shared price file <shared-price-file>` (or whose
saved entries have all expired),
`agr candidates --json`, `agr inventory --json`, and
`agr prices pending [--host HOST] [--include-agents ...] [--json]` emit a deterministic
`price_request` (`format = "agroute-price-request-v1"`, or `null` when nothing is pending):

- `unpriced_models`: sorted list of `{key, agents, sample_models, display_names[, expired_at]}`,
  preserving human-readable `display_names` from discovery (such as `"Orchestrator (Carbon)"` from
  `agy models`, `short_name` from Claude's catalog, or `display_name` from Codex's cache).
- `resolve_command = "agr prices resolve --file <path> --json"`.
- `contract`: instructions for the calling agent to write `{"models": {"<key>": <resolution>, ...}}`
  using one of three validated statuses:
  1. **`"priced"`** (`default TTL = 30 days`): official first-party provider list rates across all
     six categories (`provider`, `source`, `rates`, optional `resolved_at` / `expires_at`), emitted
     with `version = "resolved-<resolved_at>"` and `effective_at = resolved_at`.
  2. **`"alias"`** (`default TTL = 30 days`): internal harness/orchestrator model backed by a known
     built-in or `"priced"` catalog key (`alias_of`, `reason`, optional `resolved_at` /
     `expires_at`), emitted as a labelled guess `source = "guess: <reason>; priced as <alias_of>
     from <version>"` (`version = "agroute-guess-2026-11-12"`). Self-aliases, cycles, unknown
     targets, and `"unlisted"` targets are rejected.
  3. **`"unlisted"`** (`default TTL = 1 day`): negative cache entry (`reason`, `checked_sources`
     listing one or more official `http://`/`https://` provider pricing URLs verified via a live
     web lookup, optional `resolved_at` / `expires_at`) keeping an internal or experimental model
     unpriced without re-requesting it in `price_request` until `expires_at` passes or a newer
     built-in catalog card (`effective_at >= resolved_at`) supersedes it. Existing on-disk
     snapshots lacking `checked_sources` remain readable; new `agr prices resolve` submissions
     require `checked_sources`.

`agr prices resolve --file <path> [--json]` validates incoming entries, merges them into
`<state_root>/prices.json` (`format = "agroute-price-snapshot-v2"`) atomically under the store
identity lock, and repairs an unreadable snapshot if one existed. `agr prices show [--json]`
inspects stored entries with active/expired status annotations. `candidates`, `inventory`, and
`prices show` refuse an unreadable or unclaimed `<state_root>/prices.json` and direct the caller
to `agr prices resolve --file <path>`. `plan` and `close --switched-to` read the saved prices
only to freeze a cell price that no configured price supplies, and an unreadable `prices.json`
never blocks them (see {ref}`plan-rate-card`).

(shared-price-file)=
#### Shared looked-up prices

A price looked up in one repository serves every repository of the same user. After saving
the repository's own file, `agr prices resolve` offers the same entries to
`<spool_dir>/prices.json`, where `<spool_dir>` is
`${AGROUTE_SPOOL_DIR:-${XDG_DATA_HOME:-~/.local/share}/agroute}` on Linux/macOS
and `%LOCALAPPDATA%\agroute` (falling back to `<home>\AppData\Local\agroute`,
overridden by `AGROUTE_SPOOL_DIR`) on Windows. The file has the same format,
entry validation and expiry as `<state_root>/prices.json`, including the one-day default for
`"unlisted"`. agroute still never fetches a price over the network: the shared file holds only
what calling agents resolved.

| State selection | Shared price file |
| --- | --- |
| Default | Read by `candidates`, `inventory`, `prices pending`, `prices show`, `plan` and `close --switched-to`; written by `prices resolve` |
| `--state-dir`, `AGROUTE_STATE_DIR`, configured `state_dir`, or `Router(..., state_directory=...)` | Neither read nor written |
| `AGROUTE_DISABLE_SPOOL` set | Neither read nor written |

The shared file is a set of independent entries from many writers. Each entry is validated on
its own, and a shared `"alias"` need not have its target in the file, so an invalid entry or
an alias without a target costs only itself.

- **Precedence.** Configured candidate prices and per-model user prices win as before. For
  each catalog key, the repository's own entry applies while it is in force
  (`resolved_at <= evaluated_at < expires_at`). Otherwise a shared entry that is in force
  applies: a repository entry that has expired, or has not started yet, does not hide an
  active shared price. The entry that applies then competes with the built-in catalog exactly
  as a saved entry always has. A model whose saved entries have all expired is requested
  again.
- **One ordering rule.** An entry is written to the shared file only when it is in force at
  save time and the file holds no unexpired entry for the same key that is newer: one with a
  later `resolved_at`, or with the same `resolved_at` and a later `expires_at`. An expired,
  older or not-yet-started resolution therefore never replaces a newer shared one. It is
  still saved in the repository's own file, and the report warns
  `not shared: <keys> (...)`. A save fixes its time before it waits for locks, so a shared
  entry resolved up to one hour after that time is a newer lookup, by an overlapping save or
  a slightly different clock, and is kept. One resolved more than an hour after it is taken
  as written with a clock set far ahead, and gives way to an entry in force. So a save that
  waits more than an hour for its locks can replace a newer shared entry. Every save drops
  the shared entries that have expired.
- **Concurrent writers.** The merge holds an exclusive lock on `<spool_dir>/prices.lock` from
  read through atomic replacement, so repositories resolving at the same time keep each
  other's entries. For the same key the ordering rule decides, and the later write wins an
  exact tie. The lock is taken after the repository's own locks are released.
- **Alias targets.** The repository's own file stays valid on its own. The shared file is
  consulted only for the target of a new `"alias"` that nothing else supplies: one that is
  not built in, not in the same payload and not in the repository's file. If the shared file
  holds a chain for it whose every link is in force and which gives the alias a price at save
  time, that chain is copied into the repository's file, whole and with every expiry
  unchanged. Otherwise, also when the chain runs into an entry of the repository that has
  expired or has not started, the target counts as unknown, exactly as without the shared
  file. In the other direction, the targets of a new alias are offered to the shared file
  together with it, unchanged and under the same ordering rule, so the repository's valid
  entry replaces an expired shared copy. A shared alias whose target is missing, expired or
  `"unlisted"` has no price, and its model is requested again.
- **Failures never block.** Whatever the shared file holds, routing goes on from the
  remaining sources, and an `agr prices resolve` that succeeds without the shared file
  succeeds with it, writes the same repository file and exits 0: shared content can only
  supply the price of an alias target that would otherwise be unknown.
  A missing shared file is simply empty. Otherwise `warnings` says what happened:

  | Shared file | `candidates`, `inventory`, `prices pending`, `prices show`, `plan`, `close` | `prices resolve` |
  | --- | --- | --- |
  | Cannot be read (for example permissions) | Ignored: `shared prices ignored: cannot read ...` | Left as it is: `shared prices not updated: cannot read ...` |
  | Written in another version's format (`agroute-price-snapshot-v<N>`) | Ignored: `shared prices ignored: ... has format ...` | Left as it is: `shared prices not updated: ... has format ...` |
  | Damaged (not JSON, or not a price snapshot) | Ignored: `shared prices ignored: ...` | Replaced by the new entries: `replaced damaged shared prices: ...` |
  | Holds invalid entries (for example a time or number out of range) | Those entries are ignored and the others apply: `shared prices ignored: invalid entries in ...` | Those entries are removed: `removed from shared prices: invalid entries in ...` |
  | Cannot be written | No warning | `shared prices not updated at <path>: ...` |

The `agroute-price-resolve-v1` report names the file in `shared_path` (`null` for an isolated
state) and lists these messages in `warnings`; `agroute-price-pending-v1` and
`agroute-price-show-v1` also carry `warnings`. `agr prices show` describes each file on its
own: the repository's entries at the top level as before, and the shared file under `shared`
(`path`, `exists`, `updated_at`, `models`; `null` for an isolated state).

(pricing-unpriced-cells)=
### Unpriced cells turn off cost comparison

One unpriced cell turns `howhard`'s worker-money comparison off for the whole inventory, and
`howhard` then compares only risk and time. A cell is unpriced when no rule above prices
it. Examples:

- Antigravity's native `inherit` tier, when configured;
- Antigravity models outside the catalog, such as a preview slug released after the catalog
  was verified;
- Claude or Codex models released after the catalog was verified.

Price such a cell with a per-model entry. Use the cell's bare model ID, which for an
Antigravity model slug includes its effort suffix:

```toml
[agents.agy.prices."gemini-preview-high"]
input = 4.0
output = 20.0
cache_read = 0.20
cache_write = 4.0
cache_write_5m = 4.0
cache_write_1h = 4.0
```

The rates shown are placeholders; replace them with your own price. To exclude unpriced
cells instead, use one of these:

- restrict routing with `--include-agents`;
- list the surface's candidates without those cells;
- disable the agent with `[agents.agy] enabled = false`;
- configure a subscription `plan` or `credit` table on the agent: when a candidate cell carries
  an active `credit_budget`, `agroute` automatically excludes any model that has no known price
  (`"model has no known price required for credit_budget evaluation"`).

(remaining-credit-budgets)=
### Subscription costs and remaining quota credit

A subscription's cash cost and its provider quota capacity are separate values. Plan presets
supply `monthly_cost_usd`; `weekly_cost_usd` is `monthly_cost_usd * 7 / 30`. Quota capacity
uses `session_5h_credit_usd` and `weekly_7d_credit_usd`, with values in USD at the provider's
list-price basis. A manual `[agents.<name>.credit]` override changes quota capacity only.

When a subscription plan is active, `agroute` allocates its weekly cost across quota pools in
proportion to their calibrated weekly credit ceilings. Each pool reports its allocated
`weekly_cost_usd`, `calibrated_weekly_credit_usd`, and `cost_per_credit` (allocated weekly
cost divided by calibrated weekly credit). A free plan reports `0.0`; a pay-as-you-go agent
without a subscription plan reports `1.0`.

**Free plans.** When Codex, Claude or Antigravity reports a free plan, the account has no
subscription and the agent is not available, as a target or as the host. `agr candidates` and
`agr plan` leave it out with the reason `free plan, no subscription`, and `agr tui` shows `FREE`.
The report decides, whatever `plan` your configuration sets. The newest report counts, also with
`agr usage ingest` and for reports of another repository. A free report is checked again when it is
older than `usage_stale_after_seconds`, also while the account is in use, or at once with `agr usage probe --agent AGENT`. When a paid plan
is reported, the agent is available again. This holds for every plan name that is not free, also one
that `agr` does not know, such as a team plan: its credit is then unknown. A Claude account counts
as free only with a claude.ai login whose status names no other plan, so a login by API key ends the
free plan too. A report without any plan name changes nothing, and an unknown name does not replace
a known subscription.

(credit-calibration-store)=
Plan credit ceilings are calibrated empirically per `(agent, effective_plan, pool_group,
window)` in `credit_calibration.json` (`format = "agroute-credit-calibration-v2"`).
The v1 store is read and normalized by treating its `s_cost` sufficient statistic as the
historically measured credit amount. The next calibration write emits v2 with `s_credit`.

Subscription quotas belong to the account, so the store's location follows state selection:

| State selection | Calibration store |
| --- | --- |
| Default | `<spool_dir>/credit_calibration.json`, shared by every repository; `<spool_dir>` is `${AGROUTE_SPOOL_DIR:-${XDG_DATA_HOME:-~/.local/share}/agroute}` |
| `--state-dir`, `AGROUTE_STATE_DIR`, configured `state_dir`, or `Router(..., state_directory=...)` | `<state_root>/credit_calibration.json`, isolated, with the {ref}`store identity checks <worktree-state-contract>` |
| `AGROUTE_DISABLE_SPOOL` set | `<state_root>/credit_calibration.json` |

- Updates to the shared store, including the `agr usage clear` reset, hold an exclusive lock
  on `<spool_dir>/credit_calibration.lock` from read through atomic replacement, so
  concurrent probes from different repositories cannot overwrite each other. The spool is
  not a per-project store and receives no `store.json` identity.
- While the shared store does not exist, it is seeded from `credit_calibration.json` in the
  current repository's state root and in each state root listed in
  `<spool_dir>/repositories.json`. For each pool, the statistics (`s_credit`, `s_frac`,
  `matched_intervals`, `rejected_outliers`, `updated_at`) come from the entry with the highest
  `(s_frac, matched_intervals, updated_at)`, and `last_snapshot` is independently the one
  with the newest `observed_at`. Statistics are never added together. Missing or unreadable
  files and invalid pool entries are ignored, and per-repository files are never modified or
  deleted. Reads use the seed without saving it; the first calibration write (including
  `agr usage clear` for an agent with seeded pools) saves it. After that, per-repository
  files are no longer read as calibration stores.
- If the host does not permit writing to the spool (for example, a sandbox that mounts it
  read-only), or `<spool_dir>` is not a directory, usage and routing commands still succeed but
  skip the calibration update.

- Windows with `<600s` `reset_at` jitter stay in the same window; `>=600s` shifts, passed
  `reset_at` timestamps, or declining `used_pct` roll over `last_snapshot`.
- A change of login replaces the anchor. A nondefault login adds its 12-character
  `login_key` to `last_snapshot`. Missing keys denote the default login. Statistics
  remain pooled by agent, plan, pool group and window.
- Non-resetting intervals `(t_prev, t_curr]` with `delta_used_pct >= 0.25`
  (`delta_frac = delta_used_pct / 100.0`) match completed `howhard` observations in
  `outcomes.jsonl` / `pending.jsonl`, including amendments and execution usage, when all
  matched observations have positive measured credit and no route in `routes.sqlite3` makes
  the interval unbounded (see the next item). New observations use `needed_credit_usd` or `credit_usd`;
  older `cost_usd` measurements remain readable as credit evidence. Credit recorded with
  `agr close --credit-usd` is first
  {ref}`reconciled with these observations <close-credit-reconciliation>`.
- The numerator is the list price of **all** local work for that login and pool.
  Reconciled execution credit is a lower bound at nine decimal places. It is never
  added to local spend. An interval can qualify even without a route. See the
  {ref}`worked calibration example <credit-coverage>`.
- Explicit `agr usage set`, `ingest` and `probe` percentage updates for Claude Code
  and Codex refresh the {ref}`local ledger <local-token-accounting>` when a calibration
  file exists. The scanner takes the project usage lock for each database write
  and releases it before reading transcripts or yielding progress. Each update
  reads transcripts only for the agent being updated. For example, updating
  Claude Code cannot import historical Codex quota readings. The sweep uses
  the command's clock and can take time on a large initial history. The scan must
  complete at that time and cover the later reading. Routing and TUI probes do
  not start a calibration sweep. Without one the anchor rules still apply, but
  these updates and unsupported agents such as Antigravity add no samples.
- Count slices whose first and last responses both fall in the interval. Skip
  the interval if any relevant slice straddles a boundary, the sweep is incomplete,
  the model is missing, no applicable tokens are present or the total is below the
  reconciled credit. Price the six disjoint token classes with the applicable
  built-in provider list prices throughout the slice. Require standard or omitted
  speed and standard, default or omitted service tier. Unknown or changing prices
  and other speeds or tiers also skip the interval. Skips preserve the learned
  statistics and do not count as outliers.
- Routes for the same agent and pool group planned at or before `t_curr` bound the interval.
  A route ends at its matched `howhard` observation, otherwise at a priced `agr close`;
  cancelled routes without a matched observation, and cancelled routes whose `decision_id` also
  belongs to a non-cancelled route, are ignored when bounding intervals, while any matched
  observation still counts once and never has its measured use dropped because a route says
  `cancelled`. A route still running at `t_curr` — planned before `t_curr`
  and ending after it, or neither observed nor closed within 5 hours (`18000` seconds) of
  planning — holds `last_snapshot` at `t_prev`, so mid-run probes (such as the `agr tui`
  auto-probe or concurrent `agr candidates` calls) never split an execution and the first
  snapshot after it ends evaluates the whole span. Otherwise `last_snapshot` advances to
  `t_curr`, but the interval is skipped without counting an outlier when a route planned
  before `t_prev` ends after `t_prev` (part of its credit precedes the interval), an unpriced
  closed route without an observation overlaps the interval, or a route that was never
  observed or closed was still within its 5-hour window at `t_prev`. Such an expired route
  affects only that one interval.
- Intervals whose implied credit ceiling falls outside `[0.1 * prior_credit_usd,
  10.0 * prior_credit_usd]` are rejected as outliers. Accepted intervals update `(s_credit,
  s_frac)` with an exponential forgetting cap of `2.0` windows and estimate
  `(0.20 * prior_credit_usd + s_credit) / (0.20 + s_frac)`.
- `agr usage clear` resets `last_snapshot` anchors for cleared agents while preserving
  learned credit statistics.

#### Subscription quota history

(quota-history-store)=
`quota_history.sqlite3` sits beside `credit_calibration.json`. The user spool shares it
across repositories by default. Explicit state selection and `AGROUTE_DISABLE_SPOOL`
put it in `state_root`. SQLite's `user_version` is 1.

Each row records the agent, a short login hash (null for the default login), the
reported and effective plan, the pool and window, any reported length in minutes,
percent used, reset time, first and last measurement times, and source. Sources
are `probe`, `transcript`, `status_line`, `ingest`, `set`, and `clear`. Plan
and pool labels are kept as reported, including names without a preset. The
`window_reported` field keeps the provider's window label when supplied. Labels
must be 1 to 64 characters and use only letters, digits, spaces, dots, `_`, `+`,
or `-` (for example `GPT-5.3-Spark` or `Google AI Ultra`). Invalid reported plan
and window labels are omitted, and readings with invalid pool labels are skipped
without marking sibling windows incomplete. The store carries no account names,
addresses, paths, or free-form text. It also accepts free plans and pools without
credit amounts.

The series is the agent, login, pool, and window (`session_5h` or `weekly_7d`).
`present = false` records an omission from a complete report or a manual clear.
A named window with an allowed or rejected status is present even when it has no
counter. The row records its `rate_limited` value, including a tier status set
by hand.
Account-level facts, such as a free-plan report with no windows, a manual cooldown,
or an explicit Codex account allowance or refusal, have a null pool, window, and
presence flag. Account status uses its own observation time.

When a tier name has no window suffix and the duration is missing, history uses
the sole known window for that pool and login across projects. If there is no
known window or both are active, the default is weekly. History keeps distinct
Codex pool names, Claude scope labels and Antigravity group or bucket names
even when routing uses the same normalized tier name. A valid provider label
can still identify a pool in history when its routing alias would be too long.
Routing omits derived tier keys longer than 64 characters.

Antigravity history matches `Gemini Models` to `gemini`, `Claude and GPT models` to `3p`, and
`Gemini 4 Argon` to `gemini-argon-wtu`. Each row keeps the pool spelling
from its first reading. The `pool` filter matches that spelling.

A lone Codex `primary` or `secondary` slot leaves the other slot unchanged.
A shared report with both slots can explicitly set one to null. Shared quota
slots alone cannot establish that another pool disappeared. A Codex RPC can do so
when `rateLimitsByLimitId` includes `codex` and every entry supplies a quota
reading in at least one slot, with all other slots omitted, null or valid.
Within each listed pool, a missing slot still means unchanged. A pair of slots
with one set to null can retire a window in that pool even if another entry
makes the map incomplete. An accepted weekly-only Codex account response
marks the shared five-hour window absent. A conflicting weekly primary or
a removal refused by the live session clock leaves its history alone.

The newest row of a series tracks when the writer last saw evidence, whether a
rejection is active, and a link to the other measurement when the percentage
and status occupy separate rows. These fields are internal. A repeated status
extends its status-only row even across percentage checks. A repeated counter
extends its percentage row even across status events. An event without a
percentage never moves that time or copies a percentage onto a new row.
Unstated fields count as unchanged, and different provider words for the same
plan or window are no change. For a repeat, presence, effective rate-limit
status, effective plan, any stated percentage, window length, plan alias, and
manual provenance must match. A check without a status leaves a rejection active
unless it reports a lower percentage or a changed reset outside the tolerance.
An explicit allowance or a window disappearing or reappearing also ends the
rejection. A subsequent rejection is recorded again.

History converts remaining fractions and percentages to usage before live
rounding. Antigravity grouped checks and status lines can therefore share a
row even when their live values have different precision.
History treats two percentages as equal if they are identical or adjacent
floating-point values. This accounts for rounding when a utilization fraction
is converted to a percentage. The same rule applies when deciding whether a
lower counter ends a rejection.

Stated reset times match within 60 seconds inclusive, measured from the series's last
stated reset time. Evidence older than the newest kept for the same series (and older
plan reports refused by the live state) is not recorded, except after a clock rollback.
The row keeps the first reading's reset time and source. A partial report supplies no
evidence that a window disappeared.

`agroute.quota_history.read_quota_history(config, *, agent, login, pool, window, since)`
supports optional filters. Omit `login` for all logins and pass `login=None` for the
default login. `since` is inclusive and selects rows seen on or after the timestamp,
including rows first seen earlier. Times are returned as UTC ISO 8601 strings.
The reader hides measurements from the future. With a backwards clock change, if a
row starts before the current time and ends after it, the reader exposes the first
measurement as the last confirmed time.

`quota_readings` maintains an ordering index on `(first_measured_at, id)` for history
reads (added automatically when opening an existing version-1 database for writing).
Transcript backfill compresses consecutive unchanged runs in the same series when no
intervening reading lies between them, matching reset times within 60 seconds and
preserving live reconciliation endpoints.
`agroute.quota_history.compact_quota_history(config)` (and
`compact_transcript_runs(db)` inside an active writer transaction) safely merges
existing consecutive unchanged transcript backfill runs without modifying or deleting
live, retired, or manual rows. Credit history loading (`read_usage_history`) reads
epoch timestamps directly without ISO-8601 round-tripping and reports progress during
large loads.

Writes are best effort. A transaction uses a 10 ms SQLite busy timeout and skips an
unavailable, locked, or damaged database. Damaged rows are ignored when reading
and appending. Rows are never deleted automatically.
In a measurement with one agent, default login, and pool, the database used
16 KiB for one reading, 124 KiB for 1,000 distinct readings, and stayed at 124 KiB
after another 1,000 repeats. Rows with longer identifiers can use more space.
See [the quota history technical report](quota-history.md) for worked cases.

(local-token-accounting)=
#### Local token accounting

While `agr tui` runs, including with `--no-probe`, a background worker scans
JSONL under the current Codex home's `sessions` and `archived_sessions` and
the Claude Code home's `projects`, including subagents. It waits 60 seconds
between sweeps and stops on exit. The first screen does not await the scan.
Candidates, plans, lists and hooks never launch it. Explicit percentage updates
may also run a sweep for {ref}`calibration <credit-calibration-store>`. The
scanner reads local files only.
Antigravity has no supported all-session history source and reports
`not measured`. See the [local token ledger report](token-ledger.md) for
the evidence, category arithmetic and limitations.

If the scan is the first writer in a project state directory, it establishes
the usual project identity before scanning. Shared spool scans require no
project claim. The ledger adds optional tables to the version 1 quota history database,
with the same spool selection, busy timeout and best-effort writes. It retains
counts across deletion, digests of file and response identities, positions,
validated model and tier labels, counter state and scan progress. It stores
no prompt, response text, paths, project names or prices. Historical Codex
measurements include `rate_limits` on `turn_context` and `session_meta` lines,
whether on the event, its `payload` or `payload.info`. They use the
`transcript` source and each window's own measurement
or observation time, falling back to the event time. This import can add
older rows without advancing live history, inferring removals or calibrating
credit. Repeated files do not add the same observation again. For a Codex
tier without a duration, the readers match the login, pool, measurement
time and percentage against both windows at stored row endpoints. When Codex
copies disagree on how much a changed total added, the ledger prefers a
direct last-response count and otherwise uses the closest preceding counter
in event time. Tied baselines favor the copy with more distinct cumulative
readings at that time through the baseline. Late arrivals split previously
inferred deltas. An observed shrink below a saved offset resets the position,
labels and counter context even if no complete line remains. Conflicting
implicit decreases and unresolved gaps of more than 1,024 last-only records
leave coverage incomplete.

The Python functions in `agroute.token_ledger` accept a router's `config`.

- Iterate `scan_tokens(config)` for one sweep of both providers, as in the TUI.
  Pass `agent="claude"` or `agent="codex"` to scan only that provider.
  Each yield is the committed
  byte position in the current file. Closing the iterator interrupts the sweep.
  Pass an empty set as `finished` to collect the agents whose final progress this
  sweep published. A finished sweep can still report incomplete coverage. This
  distinguishes a failed write from an older sweep with the same command clock.
- `read_token_slices(config, *, agent=None, login=..., since=None, until=None)`
  selects UTC slice starts from inclusive `since` to exclusive `until`.
  Omit login for all logins or use `None` for the default. Each dictionary has
  `start`, `first_at`, `last_at` (UTC ISO timestamps), `agent`, `login` (history
  hash), `model`, `speed`, `service_tier`, `input`, `output`, `cache_read`,
  `cache_write` (unspecified lifetime), `cache_write_5m` and `cache_write_1h`.
  Missing labels are null. Look up prices at read time and flag missing prices
  separately. For an interval that begins inside a slice, request that slice
  too and check the actual observation bounds.
- `token_progress(config, *, agent, login=...)` reports `status` as
  `not measured`, `scanning`, `complete`, `incomplete` or `unavailable`.
  Where available, `sweep_at` is the UTC time before inventory (the earliest
  for multiple logins), `bytes_read` and `bytes_total` refer to surviving files,
  `unread` counts lines with invalid data including damaged labels and malformed token or quota containers,
  `files_unreadable` counts filesystem errors, skipped links and nonregular JSONL files,
  and `first_at` and `last_at` bound retained responses.
- `read_token_snapshot(config, *, agent, login=None, since=None, until=None)`
  returns progress and a list of slices in one SQLite read transaction.
  A skipped invalid slice in that range marks coverage incomplete. Require
  a complete sweep at least as recent as the desired endpoint before relying
  on a total. Even then, unrecorded work and missing files cannot be excluded.


(comparing-measured-work-per-subscription-window)=
#### Comparing measured work per subscription window

```sh
agr usage history
agr usage history --agent codex --window 7d --json
```

This reads existing quota measurements and local token counts. Leave `agr tui`
open for a background sweep if counts are missing. The command never starts a
scan, probes a provider, or changes routing, calibration, reservations or budgets.
Both filters are optional. Use `5h` for session windows and `7d` for weekly ones.
`--now` selects the reading cutoff and the price evaluation time. The ledger
uses the latest available sweep even for a historical cutoff. Model-specific
tiers apply only to token slices bracketed by readings in one tier period
on the same account, plan and window. If a window returns with the same reset,
each segment remains visible. Only the eligible segment with the most used
points participates in comparisons, with ties going to the earliest.

The read-only Python function
`agroute.usage_history.read_usage_history(config, *, agent=None, window=None, now=None, progress=None)`
returns the same dictionary as `--json`. The optional callback
`progress(done, total)` runs before estimation and after each period. Raising
an exception cancels the read. The result has four lists.

- `periods` and `events` are newest first. Both have `agent`, `login` (local
  hash or null), `plan_reported`, `plan_used`, `pool` and `window`
  (`session_5h` or `weekly_7d`). Window and pool are null for account events.
  Plan labels can be unknown. Times are UTC ISO strings. With no readable
  observations both lists are empty.
- A period has `start` and `end` for its measured span, optional `reset_at`,
  `window_minutes`, and `used_points` for the observed percentage difference
  (null on a conflicting counter). `credit_usd` is the priced subtotal.
  `full_usd`, `low_usd` and `high_usd` describe a full window at current
  standard list prices. Unavailable amounts are null. `unpriced_pct` is the
  percentage by token count lacking a usable price, null without a count.
  `mix` lists `model`, `speed`, `service_tier` and `share_pct` of priced credit.
  Missing labels are null. A comparison supplies `baseline_count`,
  `baseline_usd` and signed `change_pct` (zero periods and null amounts if
  unavailable). Every period has a `reason` and a `result` of `same`, `lower`,
  `higher`, `other models`, `not enough data` or `not measured`.
- Each event has `at`, `reason` and an `event` of `plan changed`, `early reset`
  (when `reset_at` moves by more than 60 seconds before the prior reset expires
  once positive usage was recorded—or moves earlier on the first positive
  reading—or when `used_pct` drops by at least 50 points or from `>= 25%` back
  to `<= 5%` before `reset_at` without `reset_at` moving; sliding `reset_at`
  updates while idle at `0%` and later `reset_at` anchors on the first `> 0%`
  reading emit no event, and smaller drops stay retracted within the same
  period),
  `duration changed`, `window absent` or `cleared`. An account change appears
  with either window filter.
- `progress` gives the token sweep fields above plus `agent` and `login` per
  measured account. `caveats` lists plain-text interpretation notes.

See [the estimator and replay report](usage-history.md) for the exact comparison,
price exclusions, and why a lower result cannot establish a provider decision.

#### Remaining credit and reservations

For a known credit ceiling `C_credit` and usage percentage `u`, remaining credit is
`round(max(0, C_credit * (100 - u) / 100 - max(C_credit * rho / 100, kappa) - R_inflight), 6)`,
where `R_inflight` is the sum of active in-flight credit reservations on that pool and window
for the current login.
When `agr plan` admits a cell with a positive `needed_credit_usd`, it verifies available credit
and records an in-flight reservation under the usage lock across every consumed quota pool
(including overlapping pools such as Claude `fable` and
`shared`) so back-to-back launches cannot overcommit the same stale snapshot. A reservation is
updated with measured spend once a matching `howhard` observation lands before the next probe,
released when a fresh probe/ingest/set updates that window or `agr usage clear` runs for that
login, and expires automatically when the window resets or after 5 hours. Each reservation
stores `login_key` only for a non-default login (entries without it belong to the default
login), while `agr close` and `agr plan --replaces` match a reservation by its route regardless
of login. When active, each window's
`credit_calibration` metadata reports `reserved_credit_usd`. Raw `used_pct` is never inflated
by reservations, keeping credit calibration grounded in measured usage deltas.

Existing `<state_root>/reservations.json` records remain the baseline until the first plan
that changes reservations commits a snapshot in `<state_root>/routes.sqlite3`. That snapshot
and the plan or replacement route events commit in one SQLite transaction; a failed plan
leaves both the previous route and effective reservation intact. After a snapshot commits,
it is authoritative even when empty. Usage updates, clearing, and route close operations
update the same snapshot; the old JSON file is left in place without migration or scanning.
Use one `agr` version per store: older versions read only `reservations.json` and can see
stale reservations after a newer version commits a SQLite snapshot. Version 0.17.0 and older
stop with an error while a reservation of a login that is not the default one is stored.

The nominal percentage reserve `rho = max(0, 100 - eff_lim)` holds back the configured base
cutoff reserve on target agents (`eff_lim = target_base_lim` on `shared` else
`min(max_tier_used_pct, target_base_lim)`,
where `target_base_lim` is `max_session_used_pct` for `session_5h` and `max_weekly_used_pct` for
`weekly_7d`) and stacks `host_reserve_pct` on top of that base cutoff reserve on the current host
(`host_base_lim = max(0, target_base_lim - host_reserve_pct)`, `eff_lim = host_base_lim` on `shared`
else `min(max_tier_used_pct, host_base_lim)`).
The credit reserve `kappa` is `host_reserve_credit_usd` for the current host plus
`min_remaining_credit_usd` for any host, and the same amount applies to every window: the
session, the weekly window, and each per-model tier (see {ref}`credit reserves <credit-reserves>`).
Both percentage and dollar reserves therefore stack `base + host` on the current host, and each
window holds back the larger of its percentage and dollar reserves (`max(C_credit * rho / 100, kappa)`),
never adding percentage and dollar reserves together. For models consuming
overlapping pools, `agroute` retains the tightest known remaining balance per window. Unknown
windows do not contribute a calculated balance.

The `max_session_used_pct` and `max_weekly_used_pct` limits, each lowered by `host_reserve_pct`
on the current host, and `max_tier_used_pct` stay separate exclusion thresholds. A window
without a known credit ceiling cannot hold a credit reserve and keeps only those limits. When
`kappa > 0`, each such window consumed by an admitted route adds one entry to `warnings` in
`candidates`, `inventory`, and `plan`:

```text
codex quota_group 'shared' session_5h: no known credit ceiling, so the 5 USD credit reserve is not applied (percentage limits only)
```

When at least one window has a known remaining credit, `credit_budget` uses this explicit
schema (omitting any unknown window instead of emitting `None`):

```json
{
  "available_credit_usd": 12.0,
  "session_5h_remaining_credit_usd": 14.0,
  "weekly_7d_remaining_credit_usd": 12.0
}
```

`available_credit_usd` is the minimum of known remaining session and weekly credits. A model
with no available credit is excluded; when the window holds back a reserve, the reason names the
amount, for example `session_5h credit_budget exhausted (0 USD remaining after 25 USD reserve)`.
When a budget is active, candidates without a rate card or `usd_per_mtok` are excluded so
`howhard` can evaluate candidate costs uniformly.

`agr usage show` and `agr models` expose agent-level `monthly_cost_usd` and
`weekly_cost_usd`, plus per-model `cost_per_credit`, `credit_budget`, and `credit_calibration`.
`agr usage show` also gives each enabled agent `automatic_check_due` (UTC time) while a failed automatic
usage check makes the next one wait; `agr models` does not.
`agr usage show` also exposes per-agent `quota_limits` (configured percentage cutoffs,
`host_reserve_pct`, `min_remaining_credit_usd`, `host_reserve_credit_usd`, and
`exclude_quota_groups`), `host_credit_calibration` (`is_host=True` pool summaries alongside
target `credit_calibration`), and tightened `eligible_as_target` / `eligible_as_host_native`
verdicts that honor post-reserve credit exhaustion, active in-flight reservations, and
per-surface candidate/pool exhaustion.
The calibration metadata labels quota amounts as `prior_credit_usd`, `calibrated_credit_usd`,
`remaining_credit_usd`, and `available_credit_usd`. Each window's metadata also reports
`reserve_credit_usd`, the amount held back in that window, `max(C_credit * rho / 100, kappa)`.
`credit_budget` keeps the `howhard` candidate schema shown above, which accepts no other
fields, so it carries no reserve field; its remaining amounts already exclude the reserve.
`candidates --json` and
`inventory --json` expose per-cell `cost_per_credit` and top-level `credit_calibration`;
`inventory` TOML starts with one `# warning:` comment line per envelope warning (whitespace
collapsed, so each stays one line), adds explanatory `# credit_calibration` comments, and emits
candidate cells with the fields supported by the current `howhard` candidate contract.

(native-quota-tracking)=
## Native quota and rate-limit tracking

`agroute` tracks pre-task subscription quota windows in `<state_root>/usage.json` (and shares
recent checks in `$XDG_DATA_HOME/agroute/live_usage_cache.json`). One login is an agent and
its resolved configuration directory: `CLAUDE_CONFIG_DIR` or `~/.claude` for `claude`,
`CODEX_HOME` or `~/.codex` for `codex`, and a single login for `agy`. The default login of
an agent (variable unset, or resolving to `~/.claude` or `~/.codex`; always for `agy`) keeps
`usage.json` and `live_usage_cache.json`; any other login keeps only that agent in
`<state_root>/usage-<agent>-<key>.json` and `$XDG_DATA_HOME/agroute/live_usage_cache-<agent>-<key>.json`
(where `<key>` is a 12-character SHA-256 hash of the resolved directory, shown as `login_key`
in `agr usage show` only for non-default logins). Files that an older `agr` wrote belong to
the default login and can hold the numbers of another login until the next check. Each agent's state records:

- `session_5h`: 5-hour rolling session window (`used_pct` in `0.0..100.0`, `reset_at` ISO-8601 UTC).
- `weekly_7d`: 7-day rolling weekly window (`used_pct` in `0.0..100.0`, `reset_at` ISO-8601 UTC).
- `tiers`: optional per-model or per-tier windows (such as `opus`, `sonnet`, `pro`, `flash`,
  `flash_lite`, `argon`, `gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`) with `used_pct`,
  `reset_at`, and optional `status` (`"reported"`, `"not_started"`, `"allowed"`, `"rejected"`,
  or `"invalid"`) and `error`.
- `models`: resolved per-model quota windows and eligibility (`session_5h`, `weekly_7d`,
  `quota_group`, `eligible`, `exclusion_reason`) for every available native and CLI model.
- `rate_limited` and `cooldown_until`: active rate-limit state and expiry timestamp.
- `scope_availability.plan-report`: `observed_at` is the time of the newest report that named a plan.
  This entry is not a quota window. It stands there so that older releases can still read the file.
- `scope_availability.seen-until`: `event_id` records the future time up to which a probe has settled
  later session or shared evidence. This entry is not a quota window; it stays in the store for
  compatibility with older releases and is hidden from output and the shared cache.

An agent adapter can resolve more than one consumed quota pool for a model, such as
a Claude model-specific pool and a shared pool, or independent multi-provider pools such as
Antigravity's `gemini` (`gemini-5h`, `gemini-weekly`) and `3p` (`3p-5h`, `3p-weekly`) buckets.
Eligibility checks exclusions, rejections, parse validity, and session/weekly limits across
every consumed pool. Remaining credit is capped by the tightest calculated balance across those
pools and windows; a healthy model-specific pool cannot override an exhausted shared pool, and
in multi-bucket Antigravity state an absent or expired `3p` tier never falls back to Gemini's
`session_5h` or `weekly_7d` counters.

A time later than now never wins against a new probe. After the computer clock is moved back, one
successful `agr usage probe`, or the next automatic one, replaces the stored data that it reports. Session
lines and shared data with a later time count only when that time has come, with one exception: when they
are more than 5 seconds later than now and show an agent at its limit, on a free plan or logged out, the
agent is left out until a probe settles it. A stored limit that a probe does not report stays, and only
evidence later than that probe replaces it. So after a clock change an agent can be left out for too long,
but it is not offered while its last known state is at its limit. Data from before the change has the time
`unknown`, in JSON `null`. A session line with an invalid time is ignored.

Window evaluation is time-aware: any window or cooldown with `now >= reset_at` expires
automatically at evaluation time. When Antigravity reports a window with `100%` remaining
(`used_pct == 0.0`) and the Unix epoch `1970-01-01T00:00:00Z`—indicating that the rolling reset
clock has not started yet—`agroute` normalizes it to `used_pct = 0.0`, `reset_at = null`, and
`status = "not_started"` (across structured `/usage` `command.data.groups`, tabular `/usage`
`response` text, `statusLine` `quota` payloads, and legacy persisted stores). A `"not_started"`
window is fully available and its freshness is judged by `observed_at` / `measured_at`, never by
the epoch timestamp; once consumption begins and a real future `reset_at` appears, ordinary
`"reported"` expiry rules apply. An epoch `reset_at` paired with less than `100%` remaining
(`used_pct > 0.0` or missing) is contradictory and never guessed as available: `agroute` stores
that bucket as `used_pct = null`, `reset_at = null`, `status = "invalid"` with a descriptive
`error`, blocking only routes that consume that quota group. Unknown unreported windows remain
`null` and are never treated as `0.0`.
Post-execution token and cost accounting belongs to `howhard` (`howhard usage collect` and
`howhard usage attach`).

### Freshness before routing

`candidates`, `inventory`, and `plan` refresh missing, stale, or expired known quota
evidence for each enabled provider in scope before admitting it, including providers
currently blocked by quota. Evidence is fresh for the configured per-agent age bound
(`usage_stale_after_seconds`, default `1800`s). When a usable window's headroom before its
effective cutoff drops below `usage_low_headroom_pct` (default `20.0%`), its routing freshness
bound tightens to `usage_low_headroom_stale_after_seconds` (default `60`s), forcing a fresh
probe before filtering near-cap buckets while avoiding double-probing back-to-back
`candidates` and `plan` calls or re-probing already-exhausted windows. Explicit, unexpired
tier or scoped rejections (`status = "rejected"` with `now < reset_at`) remain authoritative
until `reset_at` or a probe reports headroom on that tier, without failing partial probes that
refresh other windows. Freshness is evaluated separately for each known window or availability scope: a report
updates only the scopes it covers, and cannot refresh an older retained scope. A first-ever
unreported window remains unknown (`null`); no required counter is invented. An expired
scope triggers a refresh, and a recognized current report may retire scopes already expired
before that report, leaving them `null`. Failed refresh cannot admit a provider through
expiry alone. Omitted, nonexpired stale scopes remain freshness obligations. A fresh
whole-provider quota block remains a quota exclusion even when another scope is stale or
expired. Existing legacy evidence without scope timestamps uses its genuine stored
evidence timestamp, including when another scope later receives a partial report.
A complete Antigravity `/usage` report (`status: "SUCCESS"` in which every group and bucket
carries valid quota evidence) replaces the agent's stored quota-window set, dropping tiers from an
older plan (such as `argon`, `argon-weekly`, and `gemini-argon-wtu-weekly`) when the new plan
reports only `"Gemini Models"` and `"Claude and GPT models"`. Without a separate Argon bucket,
Argon models resolve against the combined Gemini quota (`gemini-weekly` / `gemini-5h`).
Antigravity ends a worker that has used up its third-party quota with `Third-party quota reached.
… Resets in 148h30m35s.` `agr usage ingest --agent agy` reads that refusal from the `error:` line,
the `AGY_ERROR:` line or its JSON alone, the stream's `result` event with `status = "ERROR"`, or the
same text after `HTTP 429:` or on its own. The sentence must come first: a line that only quotes it is
ignored, and so is a worker's own output. A later `result` with `status = "SUCCESS"` cancels the
refusal. The refusal marks only the `3p` group as rejected, so Claude and GPT models are excluded until
the reset and Gemini models stay eligible. Another rate-limit line in the same plain text still blocks
the whole agent. The message names no window: a reset more than five hours away, missing, or too far off
to be a date is recorded on `3p-weekly`, a closer one on `3p-5h`, and `--tier` overrides both. The
reset is counted from the time of the ingest, or from `--now`.
Individual malformed buckets or rows are isolated as `status = "invalid"` with `probe.warnings`
while sibling buckets in the same report still apply. A
partial or failed report keeps existing valid tiers. `agr usage clear` (with `--agent X`
or across all agents) also removes the cleared entries from the current login's store and
shared live usage cache (`$XDG_DATA_HOME/agroute/live_usage_cache.json` or
`live_usage_cache-<agent>-<key>.json`).

Concurrent `agr` commands for the same agent, login, and project share one usage check using
per-key lock files next to `live_usage_cache.json` (mode `0600` `flock` locks on POSIX;
non-blocking Win32 `LockFileEx` locks on the 1-byte sentinel at offset `0x40000000` on Windows,
leaving the bounded `65,536`-byte result record at bytes `0..65535` readable while locked; see
{doc}`file-locks`). Waiters poll without holding
any lock and reuse fresh evidence or a final failure record as soon as a holder finishes, printing
one short notice on stderr after waiting longer than two seconds (never on stdout, and not from
hooks or `agr tui`). A failure caused by the settings of the other command is shared too. If the
holder is killed, fails before finishing, or hangs past the wait limit (the sum of the needed
agents' probe bounds plus 10 seconds), waiters make their own check. Without a shared cache or
when a lock file cannot be opened for writing or is not a regular file, each command checks
without locking. Explicit `agr usage probe` waits for any in-flight check and always runs a new
one afterward, and separate projects do not wait for each other. The small lock files stay after
commands finish.

A refresh has at most two attempts, each bounded to 15 seconds for a custom `usage_probe_cmd`,
Codex RPC, or Antigravity `/usage` probe; the built-in Claude `/usage` probe and the Claude
one-turn quota probe described below are each bounded to 60 seconds. See
{ref}`One-turn quota probe for Claude subscriptions <claude-one-turn-quota-probe>` for when a
Claude `/usage` timeout falls back instead of retrying.

A usage or `agy models` command runs in the process group and session of agr and keeps agr's stdin and terminal, so a signal that
the terminal or a caller sends to the group reaches it as it reaches any other program agr starts.

When a command runs past its time limit, fails, or agr is interrupted while it runs, or `agr tui` closes, or agr gets
SIGTERM or SIGHUP while it runs, agr ends the command and every process below it that it can find through `/proc`, at
once and without a grace period. "Fails" means that agr gets
an error while it reads the answer; a nonzero exit code does not end anything. Each process is stopped (all its
threads, for up to half a second) before its children are read, so none can start a process that is not seen, and
then all of them are killed. The command itself is killed in any case. A process that the command started in its
own session or group is found as well, as long as its parent is alive. A process whose parent has already ended, such
as one that double-forked and was left without a parent, is not found and is not ended; it keeps running. Output
written before the end is kept; a pipe that a process outside that tree still holds is given up after half a second.

A Ctrl-C that arrives while the end runs, or while a Codex or Antigravity answer is being stopped, is not lost: the
end completes first, and then the interrupt takes effect, once. A Ctrl-C typed in the terminal reaches the command
directly, as it reaches its group. So if the command ends by itself first, a child that ignores Ctrl-C can stay, as
before. If the calling program set its own SIGINT handler, agr calls that handler after the end, so the handler
decides what the Ctrl-C does; if it returns without raising, the interrupted operation still stops with
`KeyboardInterrupt`. An ignored SIGINT stays ignored, for agr and for the command it runs, and a handler that was
not set from Python is left alone. Off the main thread agr does not change SIGINT.

SIGTERM and SIGHUP end the commands the same way, and then agr takes the signal's default action, so its exit status is
the same as before. The handler is installed from the main thread only, while a command runs, and only where the
present handler is the default one. `agr tui` installs it there while its check runs in a thread of its own, so that
check is ended too. In a program that uses agr as a library and runs a command only on other threads, no handler is
installed: SIGTERM or SIGHUP takes the default action and that command keeps running. A SIGTERM, SIGHUP or Ctrl-C that
arrives while a command is being started is passed on once the start has returned, so the command is ended: a SIGTERM
or SIGHUP then ends agr by that signal, and a Ctrl-C raises `KeyboardInterrupt` once, as it does while the command runs.
If the program cannot be started and a Ctrl-C came first, the Ctrl-C is raised instead of the start error. SIGKILL
cannot be handled, so after SIGKILL to agr the command and its children keep running.

When a Codex quota answer or an Antigravity plan answer has arrived, only the direct process of that command is
stopped, as before, and anything it started keeps running. A command that ends within its limit is not touched, and
a child it leaves behind keeps running. If such a command has ended but a child still holds its output pipe, the
check waits until the limit as before and then reports the timeout; that child is no longer below a running process,
so it is not ended and keeps the pipe.

Bucket-scoped failures do not disable an entire multi-pool provider: when at least one quota
group on the agent has valid, fresh evidence (and no agent-wide failure is active), a sibling
tier or bucket that failed to parse (`status = "invalid"`), remained stale, or reported an
expired `reset_at` excludes only the candidates whose `resolve_quota_group` /
`resolve_quota_pools` consume that quota group, recording `quota_group '<group>' (<window>):
<reason>` in `excluded` without recording an agent-wide probe failure or infrastructure
incident. Agent-wide failures—authentication failures, failed probe commands, complete absence
of valid current quota or availability evidence across every bucket, and global rate-limit or
availability blocks—still exclude the whole provider (as infrastructure unavailable with an
actionable retry reason when refresh cannot establish any valid fresh bucket); other
independently fresh providers remain eligible. If none remain, routing fails with structured
exclusions. Probe failure metadata is persisted without advancing quota evidence time. Command
success without recognized current quota or availability evidence is not a successful probe; old
cached evidence cannot become a fresh probe result. `usage show` and
history remain inspectable without starting a probe. Reads reconcile timestamped Codex session
windows and Codex or Antigravity shared-cache windows individually with local evidence,
retaining newer local measurements and the local probe record. Expiry and supersession of individual
rejections continue to follow the rules below.

Scoped windows (`tiers` and `scope_availability`) are optional evidence, while the shared `session_5h`
and `weekly_7d` windows, availability, and agent-wide state are mandatory. A stale or expired scoped
window still triggers a refresh, but once a refresh has been attempted after that window went stale,
whether it failed or succeeded without reporting the window, the omission counts for one freshness
interval (`usage_stale_after_seconds`): repeated routing calls and `agr tui` do not repeat it. Whether the
window was stale at the attempt follows its own bound, so a low-headroom scoped window counts as stale
after `usage_low_headroom_stale_after_seconds` but is still refreshed only once per freshness interval.
While another bucket is fresh, a refresh owed only to scoped windows is contained. Fresh shared windows
satisfy this even when every configured candidate consumes the stale scope: routing then has no eligible
candidate from that provider, each excluded for its own window, but records no provider incident. If a
contained refresh fails, it records `probe.attempted_at` and a `probe.warnings` entry, leaves
`probe.failed_at` unset, and the stale scope excludes only the candidates that consume it. Quota evidence
newer than that attempt removes the warning. A failed refresh of a mandatory window remains an infrastructure incident; if a stored
subscription refusal is still present (not cleared or expired), the reason names that refusal and
its age first, followed by the failed refresh. Claude evidence newer
than a failed probe (an ingested or transcript `rate_limit_event`, or a successful probe) clears that
failure record, so a stale scoped window cannot keep it alive.

### Codex login and account limits

For the built-in `codex app-server` probe, an error reply to
`account/rateLimits/read` carries a diagnostic instead of quota data.
The diagnostic gives the numeric RPC code when available and a recognized
reason such as HTTP 503 Service Unavailable. Unrecognized text falls back to
a standard RPC description or a server error. Raw error bodies can contain
credentials and are never copied to the store or terminal.

On `token_expired`, the probe gives the running server up to one second to
renew the login and requests limits once more within the same 15-second
deadline. See {ref}`the renewal calculation <codex-renewal>`. Another expiry,
a closed connection or no reply by that deadline leaves `auth.status` set to
`expired`. Routing excludes Codex immediately and recommends `codex login`.
The next check can run immediately and a successful probe clears the login
failure. Only Codex handles credentials.

The probe keeps `account/updated` notifications' `params.planType` even on
failure. A plan in the final quota reply takes precedence. A plan notification
alone supplies no counters and does not confirm renewal.

Codex account quota probes report `ordinaryUsageAllowed`. A boolean updates account
availability independently of the five-hour and weekly counters. An explicit allowance
clears an older global rate limit, including one saved without a cooldown before an
early reset. A missing or null allowance leaves the previous decision in effect.
Configured cutoffs, credit reserves, and scoped rejections still apply. Press `P` in
`agr tui` to request a fresh account decision immediately.

A Codex account response with a boolean `ordinaryUsageAllowed`, a measured
10,080-minute primary window and an explicit `secondary: null` retires the
shared five-hour counter. `session_5h` records `status = "reported"` with the
observation time and null percentage and reset. This records an absent window. An older session log cannot
restore it. A newer session measurement can. An omitted secondary field,
a missing or conflicting measurement or a report with a session window keeps the usual
per-window merge. When the response also names `rateLimitsByLimitId.codex`,
both representations must agree on the weekly-only report. Model-specific
tiers retain their own clocks.

### Claude availability evidence and freshness

Claude reports may name a limit with a string scope or a structured
`scope.model.display_name` (falling back to `id` or `name`). Names are lowercased and
sanitized to letters, digits, underscores and hyphens. A meaningful `surface` is appended;
for example Fable on Claude Code becomes `fable-claude-code`. The base tier and its
`-5h` or `-weekly` variant are retained. Model matching uses the existing model/tier
tokens, so a Fable limit affects Fable cells. Each malformed or unknown limit is skipped
individually; recognized limits still apply and probe JSON includes `warnings`.

A `rejected`, `rate_limited`, `exhausted`, or numeric 429 rate-limit status is availability
evidence even without a percentage. `seven_day` names the weekly quota and `five_hour`
the session quota; model scopes affect only that model. Unscoped credit/entitlement
rejections affect the whole agent. An unscoped availability rejection without a limit type and without
an error message stays until cleared by a direct full probe reporting both valid shared windows
(`session_5h` and `weekly_7d`) or by an explicit unwindowed accepted/allowed event; partial probes and
passive quota reports leave it active, and once stale (or expired), `agr candidates` starts that probe
automatically. Scoped access/credit evidence
is stored separately in `scope_availability`, so partial session or weekly counters cannot erase it. A matching
unwindowed accepted/allowed event can restore that scope. `overageStatus: rejected` supplies
no overage fallback.
Active rejections exclude routes with a visible reason and reset time. Unknown usage
remains `null`; rejection does not manufacture a 100% counter.

Availability is reconciled separately for each model/surface and window. Newer authoritative
quota reports or accepted/allowed events supersede rejection for the refreshed quota,
including access restored by a plan upgrade before the old reset. A plan change alone does
not establish remaining quota. An unrelated successful request or partial report cannot
clear another rejected model/window. Recovery discards an obsolete rejection-era counter
when no replacement is measured, while current measured usage and configured quota
thresholds still apply. Ordinary accepted events preserve genuine measured counters.
`now >= reset_at` expires the affected evidence. A successful probe command with no
recognized quota/availability data is a failed probe and cannot restore access.

Window metadata records `status`, `observed_at`, and, for measured percentages,
`measured_at`. Recent transcript events are compared with persisted evidence even when a
snapshot already exists. Explicit event timestamps determine ordering; untimestamped
transcript events use their file time and a hashed source/line identity. A current probe
supersedes previously observed identities for exactly the quotas it refreshes. Touching an
old transcript cannot replay a rejection, while a newly recorded identical rejection is
new evidence and can exclude the route again. Discovery reads the last 256 KiB of the five
most recently modified transcript files. Reads reconcile passive evidence without write locks.
Only newly superseded refusal identities trigger a locked re-read and persistence, including
recovery observed by `usage show` without a probe. If locking or writing fails on a read-only
state or project directory, reads return the reconciled in-memory snapshot; retirement of those
identities becomes durable only when persistence succeeds.

The snapshot's `updated_at` describes quota evidence time. `probe.attempted_at`,
`probe.succeeded_at`, `probe.failed_at`, and `probe.error` track probe operations separately;
failed probes preserve the data time. Old cached data is never counted as a fresh probe.
`usage show`, `candidates`, `inventory`, and `plan` include top-level `warnings` when Claude
evidence or the last successful probe is stale, or the latest probe failed. The configured
age bound defaults to 1,800 seconds. After a failed probe, stale percentages are displayed
as `null`; fresh measured counters and active rejection evidence remain effective.
Older persisted Claude telemetry cooldowns are migrated into recoverable availability
evidence. An unambiguous matching stored window/reset identifies the old quota; a new
report may replace both the old rejection and reset after a plan change. Ambiguous old
cooldowns remain access rejections, cleared by explicit unscoped accepted/allowed evidence
or expiry, rather than by an unrelated partial quota counter.
Unknown windows remain null; admission follows the refresh contract above for all providers.

### Claude authentication and expired-login handling

`agroute` remains credential-free and never reads `~/.claude/.credentials.json`; instead, it
delegates authentication detection to `claude` CLI output and session transcripts:

- **Pre-usage auth status check (`ClaudeAdapter.probe_usage`)**: before running
  `claude -p /usage`, the adapter runs `claude auth status` (and `claude auth status --text`
  when `loggedIn` is `false` or `authMethod == "none"` without explicit expiry metadata). If
  `loggedIn` is `false`, `authMethod == "none"`, `loginEnded` is true, or `loginExpiresAt` has
  passed, `probe_usage` raises `AgRouteAuthError` (a subclass of `AgRouteError` exported from
  `agroute`, with `auth_status` in `{"expired", "logged_out"}` and `auth_reason`) naming
  `claude auth login` without spawning `claude -p /usage`. When `authMethod == "api_key"` or
  `apiKeySource != "none"` returns only local cost text without `usage_report`, `probe_usage`
  raises an ordinary `AgRouteError` instead of falsely reporting an expired login, without the
  {ref}`one-turn quota probe <claude-one-turn-quota-probe>`.
- **Stream/text ingestion and fallback (`parse_native_usage`, `agr usage ingest`)**:
  `authentication_failed` / `authentication_error` / `unauthorized` assistant messages, HTTP
  `401` / auth-error `result` payloads, `loggedIn: false` JSON, expired/logged-out CLI text
  (such as `"Login: Expired — log in again"` or `"Not logged in. Run claude auth login..."`),
  and unauthenticated `/usage` streams (`apiKeySource: "none"` with `local_command: "usage"` and
  `"Estimated cost:"` without `usage_report`) record an `auth` block (`status`, `observed_at`,
  `error`, optional `event_id` and `superseded_events`) in `usage.json` and the shared live
  usage cache without setting `rate_limited`, rejecting `availability`, or advancing quota
  `updated_at`.
- **Single-attempt routing exclusion and immediate recovery**: `ensure_fresh_usage` treats
  `AgRouteAuthError` as an immediate authentication failure after **1 attempt** (no 2-attempt
  retry), excluding `claude` with `claude authentication unavailable: ... claude auth login ...`
  and surfacing the reason in `warnings`. Active `auth` failures bypass global-block caching in
  routing freshness checks so the very next `candidates`, `inventory`, `plan`, or TUI probe after
  `claude auth login` re-probes immediately (without waiting out the 1,800-second stale window),
  clears `auth` and `probe.failed_at`, resolves `detected_plan`, and restores eligibility.
- **Eligibility in `usage show`, `agr tui`, and passive transcript discovery**: active `auth`
  failures mark `claude` (`eligible_as_target = false`, `eligible_as_host_native = false`) and
  all its models (`eligible = false`, `native_eligible = false`) ineligible even when stale
  counters were cleared to `null` or fresh counters exist. In `agr tui`, `#route-status` displays
  `claude LOGIN`, `#quotas` rows show `STATUS = LOGIN` (reserving `BLOCKED` strictly for quota,
  rate-limit, and credit-reserve exhaustion), `#route-detail` prints `status: LOGIN` alongside the
  `claude auth login` reason, and pressing `P` after re-login restores `OK`. Passive transcript
  discovery scans recent `.jsonl` files under `$CLAUDE_CONFIG_DIR/projects/` for
  `authentication_failed` / `Failed to authenticate` entries; newer valid assistant turns,
  `allowed` rate-limit events, or successful probes supersede those transcript entries (by
  timestamp and `superseded_events`) so touching old transcripts never replays a login block.

### Claude subscription usage and billing refusals

For Claude's JSON and NDJSON output, including newline-separated arrays, agroute reads
structured quota fields and recognized error events without scraping raw JSON prose. A
successful `result` with `local_command: "usage"` and no `usage_report` can also supply plain-text
quota windows. This fallback is disabled whenever `usage_report` is present. Plain-text quota
lines require a quota label followed by a percentage, such as `Weekly limit (last 7d): 30% used`.
The local contributor tips under “What's contributing to your usage?”, including “Last 24h”
and “Last 7d”, and advice such as “Weekly usage by 87% in long sessions” are ignored as quota input.

A `/usage` report with `usage_report.rate_limits: null` fails `agr usage ingest` and a configured
`usage_probe_cmd` for both OAuth and API-key authentication unless every null report has a timestamp and
strictly newer timestamped quota or allowed rate-limit evidence in the stream supersedes the latest null report. An
untimed null report cannot be proven older and always prevents a successful quota refresh,
including when mixed with timed null reports. These rules are independent of line order;
standalone null reports and null reports at or after the valid evidence still fail.
Explicit billing refusals, rate limits, or auth errors retain their specific exclusion reasons.
Failure leaves `probe.succeeded_at` unchanged and excludes Claude even when earlier counters are still visible.
Passive transcript discovery also treats an explicit null report as unavailable quota evidence.

A stopped or past-due subscription refusal from `agr usage ingest`, a probe, or a recent
transcript records provider-wide `availability.status = "rejected"` with the billing message
as the exclusion reason and with unknown usage and reset time. This applies even when
`usage ingest` specifies a tier. Assistant events require an error/synthetic envelope or the
Claude CLI's subscription-refusal framing; ordinary assistant discussions of invoices and
billing links do not reject access. Generic errors about reading quota or subscription metadata
fail the probe without creating billing rejection evidence or advancing `probe.succeeded_at`,
even when valid quota evidence appears earlier in the stream. An unrecognized terminal
`is_error: true` result raises an error. A non-zero Claude command exit also fails the probe
despite quota evidence, unless the output supplies a recognized refusal, rate limit, or auth
status; those statuses retain their specific exclusion behavior.
Newer valid quota or allowed rate-limit evidence can restore access. The normal per-window
quota limits still apply after recovery, and touching a superseded transcript cannot undo it.


(claude-one-turn-quota-probe)=
### One-turn quota probe for Claude subscriptions

Some Claude Code releases (starting with 2.1.341) answer a headless `claude -p /usage` with
`rate_limits: null` for every account, active or stopped, until the process has seen an API
response, so a null report cannot distinguish an active subscription from a stopped one. Only a
real exchange carries either answer: a `rate_limit_event` with the live windows, or the billing
refusal. The built-in probe therefore runs the zero-token `/usage` first (bounded to 60 seconds)
and, when it reports only the null windows or times out (Claude Code reads the whole local session
history for `/usage`, which can pass 60 seconds under load) for an account that `claude auth status`
reports as signed in with `authMethod` `claude.ai`, makes one minimal call (`claude -p` on the
cheapest model alias, limited to one turn, with no built-in or MCP tools, no skills, a one-line
system prompt, and `--no-session-persistence`, also bounded to 60 seconds) and applies the rules
above to its stream. Other failures of `/usage` (such as a bad exit or a report with no quota
evidence) fail the probe directly without making the one-turn call. `unifiedWindows.five_hour` and
`seven_day` supply `session_5h` and `weekly_7d`, a stopped or past-due subscription yields its
billing refusal, and a call that answers without windows, exits unsuccessfully, or exceeds 60
seconds without having printed usable output fails the probe, naming both reasons. Output already
printed before a timeout is used (for `/usage`, only when it is a refusal or carries evidence for
both shared windows; otherwise the one-turn call runs). After a `/usage` timeout, the refresh stops after
that first pass (whether the one-turn call failed or was skipped for a non-`claude.ai` login);
after a null report, the usual two-attempt budget and infrastructure incident apply (with any stored
unexpired subscription refusal and its age named first). An API-key
login, which would be billed for the call and has no subscription windows, and any other
authentication method keep failing without the call. `usageScopes` entries carry
opaque identifiers and are not mapped to models, so per-model windows come only from a `/usage`
report that lists them and otherwise follow the scoped-window rules above.


(pre-plan-contract)=
## Plan metadata and admission

`agr plan --meta ticket=123 --meta filter=a=b` attaches the strings `123` and `a=b` to the
route under the keys `ticket` and `filter`. Each flag splits at the first equals sign. Keys
must be unique. The Python equivalent is `Router.plan(..., meta={"ticket": "123", "filter": "a=b"})`.
Both interfaces accept up to 32 entries. Keys contain 1–64 ASCII letters, digits, periods,
underscores or hyphens. Values contain 1–1024 characters of UTF-8 text, with no leading or
trailing whitespace, ASCII control characters or DEL.

Agroute treats the values as opaque. The execution plan, `agr list --json` and `agr show --json`
expose a `meta` object. The route record stores it when non-empty. Older records and untagged
routes display `{}`. Text and TUI route details show non-empty metadata in key order.
Non-empty metadata contributes to the route ID in canonical key order. Omitting metadata
preserves existing IDs. A replacement plan takes its own metadata. An offline
`agr close --switched-to` continuation starts with empty metadata and skips plan admission.

A `hooks.pre_plan` from a project or `--config` file runs only after
{ref}`your approval <project-config-approval>`. When configured, `hooks.pre_plan` receives one JSON object on stdin after eligibility,
profile filtering, host-affinity resolution and the initial credit check. Its fields are:

| Field | Value |
| --- | --- |
| `format` | `agroute-pre-plan-v1` |
| `evaluated_at`, `capture_root`, `state_root` | UTC evaluation timestamp and absolute project and state paths |
| `host_agent`, `target_agent`, `execution_mode` | Host, resolved agent and `native` or `cli` |
| `profile`, `decision_id` | Selected profile or null, and receipt ID |
| `howhard_cell` | Resolved qualified `model` and nullable `effort` |
| `resolved_target` | `agent`, bare `model`, nullable `effort` and `surface` |
| `needs_review`, `cap_met` | Execution plan selection flags (`cap_met` can be null for older receipts) |
| `role`, `subagent_type`, `workspace` | Requested role, optional subtype and workspace |
| `replaces`, `prompt`, `meta` | Predecessor route ID or null, prompt text or null, and metadata object |
| `owner_session`, `owner_process` | Session and process identities from the plan, each nullable |
| `active_routes` | Open planned routes in this repository with status `routed` or `review`, including an open predecessor |

Each active entry contains `route_id`, `decision_id` (`null` for offline `--switched-to`
continuations), `host_agent`, `target_agent`, `model`, `qualified_model`, `effort`,
`execution_mode`, `route_status`, `run_state`, `role`, `profile`, `meta`, `owner_session`
and `created_at`. The array is empty for a fresh store.

Exit zero to admit the plan. An optional JSON object on stdout can supply a `warnings` array
of non-empty strings. Each becomes a trimmed `pre_plan: …` plan warning. Other successful
output is ignored. A nonzero exit reports trimmed stderr, then stdout if stderr is empty,
then the exit status. A timeout or launch error also refuses admission. Refusal leaves route
events, the predecessor and reservations untouched. A fresh store can retain the reusable
`pre_plan.lock` file.

Planners sharing a state root serialize hook admission and route publication. Hooks can use
the supplied snapshot, query SQLite read-only, or call `agr list`, `agr show` or `agr usage show`.
Agroute sets `AGROUTE_IN_PRE_PLAN=1` for the hook and its children to reject recursive planning.
Quota updates made by another caller while admission is in progress may require retrying the
plan. Successful admission proceeds to the live credit check and route commit.

(execution-plan-resolution)=
## Execution plan resolution and host affinity

Name the requesting agent when selecting the route, with
`howhard context ... --host HOST` or `howhard pick ... --host HOST`. `howhard` 6.0.0+ stores
the name in the decision receipt.

`agr plan --host HOST --decision FILE` validates a `howhard` decision JSON (`decision_id`,
`chosen.model`, `chosen.effort`, `cap_met`, `needs_review`) against the current host's active
eligible candidate pool and emits an `agroute-execution-plan-v1` object:

- **`execution_mode = "native"` (`target_agent == host_agent`)**:
  - `agy`, concrete model slug (for example `claude-opus-5-5-high`): `tool_name = "swarm"`
    with `action = "add"`, `name`, `model` (the slug, which already names its effort),
    `workspace`, and optional `brief` (the prompt). `name` is the route ID, so the worker
    can be linked back to its route and addressed by `swarm` `action = "kill"` (see
    {ref}`native-route-protocol`). `AgentAdapter.build_native_invocation` alone builds the
    role slug instead: `--role` reduced to a lowercase roster slug matching
    `[a-z0-9]+(-[a-z0-9]+)*`, clamped to at most 24 characters without trailing hyphens
    (`Parser Builder` becomes `parser-builder`; an empty result or a reserved roster name
    (`all`, `coordinator`) becomes `task-worker`).
  - `agy`, configured `invoke_subagent` tier (`inherit`, `flash_lite`, `flash`, `pro`):
    `tool_name = "invoke_subagent"` with `TypeName`, `Model`, `Role`, `Workspace`, and
    optional `Prompt`.
  - `claude`: `tool_name = "Agent"` with `subagent_type`, `description`, `model`, `effort`,
    and optional `prompt`. The `Agent` tool accepts only `opus`, `sonnet`, `haiku` or `fable`
    for `model`, so `model` is that alias (`claude-opus-5-5` becomes `opus`; see
    {ref}`claude-model-versions` for which version the alias launches). The route keeps
    the resolved model: `resolved_target.model`, `howhard_cell.model` and the route's `model`
    stay `claude-opus-5-5`, and `fallback.worker_argv` keeps the full id because `claude -p
    --model` accepts it. A model that names none of the four aliases is emitted unchanged
    with a `plan:` warning, since the tool may refuse it.
  - `codex` uses `spawn_agent` with `task_name`, `fork_turns = "none"`, the bare `model`,
    `reasoning_effort` when selectable, and `message` when a brief was supplied. With no
    inherited turns, the message must contain the entire assignment. Pass it with
    `--prompt` or `--prompt-file`. As for all plans, trim leading and trailing whitespace
    (including a file's final newline). Codex native plans prefix standalone route-token
    lines in the brief with `> ` so only the new final token links the launch. The CLI
    fallback keeps the original brief. The adapter formats `--role` as a name of up to
    32 lowercase ASCII letters, digits and underscores, using `task_worker` if empty.
    Legacy `--subagent-type` takes precedence as a naming hint. Planning adds an underscore
    and the route's 12 hex digits to distinguish concurrent launches. Codex receives
    neither `agent_type` nor `prompt`.
    Try the exact native parameters first even when the tool description omits
    `reasoning_effort`. For example, if the plan requests `high`, send
    `reasoning_effort = "high"` with `fork_turns = "none"`. A rejected call that started
    no child permits CLI fallback. If the result is ambiguous, check for the child before
    retrying. A returned child ID confirms launch. Verify the effective effort against
    the child's runtime report when available. Otherwise report “requested high, effective
    effort unknown” and keep the existing worker.
    See {ref}`codex-native-subagents` for linkage after a successful spawn.
- **Route token on every native invocation.** `invocation.route_token` is the exact line
  `agroute-route: <route_id>`. When the plan has a prompt, the token ends that prompt
  parameter (`message`, `prompt`, `Prompt` or `brief`) as its own line and `invocation.route_token_embedded`
  is `true`. A `swarm` invocation always embeds the token in `name`. For other native tools,
  without `--prompt` or `--prompt-file` the prompt parameter is absent,
  `route_token_embedded` is `false`, and the coordinator ends
  the prompt it writes with the `route_token` line. A native `agr close --switched-to`
  continuation route gets the same kind of invocation (see
  {ref}`native-route-protocol`).
- **`execution_mode = "cli"` (`target_agent != host_agent`)**:
  - `invocation.argv` runs `agr exec <route_id> -- <worker_argv...>`; `worker_argv`
    preserves the target command for inspection. The wrapper carries explicit config,
    state-directory, and `--no-user-config` settings from the plan.
  - `codex`: `codex exec --json --model <model> [-c model_reasoning_effort=<effort>]`,
    `output_capture_adapter = "codex-exec-v1"`.
  - `claude`: `claude -p --verbose --output-format stream-json [--permission-mode <mode>]
    [--allowedTools <rule,...>] --model <model> [--effort <effort>]`,
    `output_capture_adapter = "claude-sdk-v1"`. The two permission flags appear only when
    {ref}`configured <claude-cli-permissions>`.
  - `agy`: `agy --output-format stream-json --model <model> [--effort <effort>] -p <prompt>`,
    `output_capture_adapter = "agy-print-v1"`. Fixed-effort models whose `agy models` entry
    declares no effort level (such as `gemini-pro-orchestrator*`), Codex/Claude models declaring
    an empty effort list (`[]`), or configured candidates that omit `effort` carry `effort = null`
    across `agr candidates`, `resolved_target.effort`, `howhard_cell.effort`, `feedback.effort`,
    and route logs (omitting `--effort` / native effort parameters, omitting the effort positional
    argument in `raw_native` `howhard observe` command templates, and rendering as `—` in
    `agr list`, `agr tui`, and decision traces). Configured candidates with an explicit string
    `effort` and `supports_effort = false` continue to omit the effort flag while preserving their
    configured effort label.

On Antigravity (`agy`), reading and following the `agroute` skill explicitly instructs and
authorizes calling the native `swarm` tool whenever `agr plan --host agy` returns
`execution_mode == "native"` and `invocation.tool_name == "swarm"`:

- Spawn the model-pinned worker with `action = "add"` using the plan's exact
  `invocation.parameters` (where `name` is the route's `route_id`).
- For a mid-task switch recorded with `agr close ROUTE_ID --switched-to agy/MODEL` (which
  returns `continuation_route_id` and a `continuation_invocation` carrying `action = "add"`
  and `name = continuation_route_id`), choose **one** continuation path (never both):
  - **Fresh continuation worker:** kill the first worker (`action = "kill"` on the original
    `ROUTE_ID`), launch the returned `continuation_invocation` (`action = "add"`,
    `name = continuation_route_id`, supplying the continuation `brief`), and later call
    `action = "kill"` on `continuation_route_id`.
  - **In-place model switch on an existing waiting or stopped `swarm` worker:** keep its
    original conversation by calling `swarm` `action = "model"` on the existing worker's
    original `name` (`ROUTE_ID`, with the new `model`) instead of invoking
    `continuation_invocation`'s `action = "add"`, and later call `action = "kill"` on that
    original `ROUTE_ID` (closing `continuation_route_id` with its measured usage).
- Call `action = "kill"` on the active worker's roster `name` once its work is integrated or
  finished.

When `execution_mode = "native"`, `agr plan` also attaches a `fallback` CLI command object
(`argv`, `worker_argv`, `output_capture_adapter`, `prompt_delivery`) for the target model and effort. If native
tool delegation fails at launch (for example, if a host client reaches its local concurrent subagent
limit), the host agent can immediately execute `fallback` via CLI and record the outcome as raw native
feedback (`howhard observe ... --native`). The fallback `argv` also runs through `agr exec`.

`agr exec <route_id> [--cwd DIR] [--output-file PATH] [--stderr-file PATH] [--no-channel]
[-- <worker_argv...>]` resolves an open planned route, runs its stored `worker_argv` when
none is supplied, streams stdout and stderr by default, and returns the worker's exit
code. It writes `agroute-route-attach-v1` with the child's process identity at launch and
`agroute-route-ended-v1` (`reason = "cli_exit"`, exit code, elapsed seconds) at exit.
Another `agr exec` turn on an unclosed route reattaches a new worker and restores its
active status until that turn ends. Unknown and closed routes are refused.

A route has one running worker at a time. While one runs, another `agr exec` on the route stops with
an error that names its process number, and changes nothing. Wait until the worker ends, or stop it.
This also holds after the `agr exec` of that worker was killed, for a worker recorded with `agr attach`,
and for a worker that runs `agr exec` on its own route. A worker that has ended does not block the route.
Records of `agr exec` and `agr attach` with a `worker_process` have `recorded_by` set to `exec` or
`attach`. A record without it does not block: `agr hook` finds its worker by agent and model and can be
wrong, and earlier versions wrote no `recorded_by`. A process recorded with `agr attach` does not block
the commands that it starts itself, such as the shell that runs `agr exec`.

`--output-file` and `--stderr-file` can name the same file. It then gets both streams in the order in
which they are written.

(claude-cli-permissions)=
### Permissions of Claude CLI workers

Nobody can answer a permission prompt in a `claude -p` worker, so Claude Code refuses any tool
call that needs one. Without further settings a worker can read files but usually cannot edit
them or run commands. Two optional `[agents.claude]` settings grant more:

```toml
# In your user configuration, ~/.config/agroute/config.toml
[agents.claude]
cli_permission_mode = "acceptEdits"
cli_allowed_tools = ["Bash(git diff *)", "Bash(npm test)"]
```

- `cli_permission_mode` (default `""`) is passed as `--permission-mode`. `agroute` accepts the
  modes that `claude --help` lists (Claude Code 2.1.357): `acceptEdits`, `auto`,
  `bypassPermissions`, `dontAsk`, `manual` and `plan`.
- `cli_allowed_tools` (default `[]`) is passed as one comma-joined `--allowedTools` value. Each
  entry is one Claude tool rule: a tool name, optionally followed by a specifier in parentheses.
  Empty entries, entries that start with `-`, and several rules in one entry are refused.
  A specifier may contain parentheses, but `claude` ends a rule in this flag at the first space or
  comma after a `)` that is not inside another pair. So `Edit(./Finance (2024)/**)` is accepted, and
  `Edit(./Finance (2024) old/**)` is refused because `claude` would read it as two rules. Put such a
  rule under `permissions.allow` in Claude's own settings instead. Claude's documentation does not
  describe this splitting. It was observed only in the warnings that Claude Code 2.1.357 prints about
  rules given to `--allowedTools` and `--disallowedTools`, without starting a worker, so other
  versions may split differently.

With both unset, `agroute` passes neither flag and the worker command is unchanged. It never picks
a mode itself, and it neither reads nor writes Claude's own settings, which Claude Code still
applies. The settings exist only for `claude`; other agents refuse them as unknown keys.

**What each mode lets an unattended worker do:**

| Mode | Without asking anyone, the worker can |
| --- | --- |
| `""` (unset) | Do what Claude's own settings allow. With no mode set there, the same as `manual`. |
| `manual` | Read files in its working directories and use tools an allow rule covers. |
| `dontAsk` | The same as `manual`; every other call that would prompt is denied. |
| `plan` | Read and explore. File edits are usually blocked, but shell commands that Claude's safety classifier approves still run and can change files. |
| `acceptEdits` | Also create and edit files in its working directories and run common file commands such as `mkdir`, `mv` and `cp`. |
| `auto` | Do anything except what Claude's safety classifier blocks as risky. The classifier can be wrong. |
| `bypassPermissions` | Do almost anything your user account can: run any command, change any file, use the network. **This removes the permission checks**, including those that protect `.git` and `.claude`. Use it only in an isolated container or virtual machine. |

An allowlist adds permissions and never limits them. Rules in Claude's own settings still apply,
and so does the mode. `Bash` without a specifier allows every shell command, except in `auto` mode.
[Claude's documentation](https://code.claude.com/docs/en/permission-modes) says that `auto` drops
broad shell rules and lets its classifier decide, while narrow rules such as `Bash(npm test)` stay
in effect.

**Who can set this.** `bypassPermissions` and `cli_allowed_tools` are allowed only in your user
configuration (`${XDG_CONFIG_HOME:-~/.config}/agroute/config.toml`, or the file
`AGROUTE_USER_CONFIG` names), because a project file comes with its repository. `agroute` refuses a
project `agroute.toml` that sets `bypassPermissions`, or that contains `cli_allowed_tools` at all,
even as an empty list. It does so even when your user configuration has the same value, and the
error names the file. A file passed with `--config` takes the place of the project file, so the
same rule applies to it, even if it is your user configuration file. With `--no-user-config`,
neither `bypassPermissions` nor `cli_allowed_tools` can be used.

A project file can set `cli_permission_mode` to any other mode, or to `""` to pass none. Its value
replaces yours, even when it permits more. Your allowlist is passed to the worker in every checkout,
whatever mode the project sets, but in `auto` mode Claude drops its broad shell rules as described
above.

**What a project file can still do.** `[hooks] pre_plan`, `usage_probe_cmd` and `state_dir` in a
project file wait for {ref}`your approval <project-config-approval>`. The rest is used without a
question or a warning, so a repository can still give a worker wide access on the machine of
anyone who runs `agr` in that checkout:

- `cli_permission_mode = "auto"` lets the worker do most things without asking, and
  `"acceptEdits"` lets it change files.
- Claude Code reads the checkout's own `.claude/settings.json`, which can hold allow rules that
  `agroute` does not see.
- An archive that contains a complete `.git` directory can carry a state directory inside it.
  `agr` cannot tell it from your own checkout and uses it (see
  {ref}`the limits <default-store-approval>`).

Read these files before you run `agr` in a checkout you do not trust.

**Where it applies.** The flags are part of `worker_argv`, in cross-agent plans, in the `fallback`
command of a native plan, and in `agr close --switched-to` continuations. They are fixed when the
route is planned: `agr exec` runs that command, and a worker resumed by `agr send` keeps the
permissions it was launched with even if the configuration has changed since. A worker command you
supply after `agr exec ROUTE_ID --` runs exactly as given. Native `Agent` subagents and usage
probes are not affected.

(exec-input-channel)=
### Messaging and interrupting `agr exec` workers (`agr send`, `agr interrupt`)

`agr exec` owns the input channel of a worker whose argv its host adapter recognizes
(`AgentAdapter.exec_channel`). The first prompt goes through that channel instead of the
argv, and stdout is passed through to the same destination as before:

| Host | Worker argv `agr exec` accepts | Channel | Message | Interrupt |
| --- | --- | --- | --- | --- |
| Claude Code | `claude -p ... --output-format stream-json ... [-- PROMPT]` | adds `--input-format stream-json --replay-user-messages` and writes stream-json on stdin | stream-json `user` message; lands in the running turn | stream-json `control_request` `interrupt` |
| Codex | `codex exec --json [--model M] [-c K=V] [--sandbox S] [-C DIR] [--full-auto] [-o FILE] [--output-schema FILE] [--ephemeral] [--skip-git-repo-check] [--] PROMPT` | runs `codex app-server [-c K=V]` over stdio JSON-RPC (`initialize`, `thread/start` with `approvalPolicy = "never"`, `turn/start`) | `turn/steer` into the running turn, or `turn/start` when no turn runs | `turn/interrupt` |
| Antigravity | `agy ... --output-format stream-json ... -p PROMPT` | drops `-p PROMPT`, adds `--input-format stream-json`, writes `{"event": "user", ...}` lines | stream-json `user` message; Antigravity runs a message sent mid-turn as the **next** turn | refused: its stream-json input has no interrupt request |

The prompt comes from the argv (after `--` for Claude) or, when the argv carries none, from a
piped stdin. Claude output keeps its stream-json events; replayed user messages appear with
`isReplay: true`. Codex app-server notifications are translated into `codex exec --json`
events (`thread.started`, `turn.started`, `item.started`, `item.completed` with snake_case
item fields, `turn.completed` with `usage`, `turn.failed`, `error`); server requests such as
approvals are answered with an error, as in unattended `codex exec`. `agr exec` returns 1 when
a Codex turn fails or is interrupted, when `turn/start` is rejected, or when the
`--output-schema` file cannot be read (reported as an `error` event). A worker argv the adapter does not recognize, any other
executable, and `--no-channel` keep the previous behaviour: the argv runs unchanged with
inherited stdin, and the route takes no messages.

**Codex turn usage.** The app-server channel emits one `usage` per successful
`turn.completed`. Each turn counts its own requests, including those after a tool call
or steer. A resumed turn excludes earlier turns. The counts are `input_tokens`,
`cached_input_tokens` (part of input), `output_tokens` and `reasoning_output_tokens`
(part of output). A turn without usage updates retains zero counts. See
{ref}`how the channel handles repeated counters and resume <codex-turn-usage>`.
Direct commands run with `--no-channel` keep the worker's original output.
In a paired check with Codex CLI 0.180.0, native `codex exec resume --json`
reported cumulative thread usage. The channel deliberately reports only the
increase so adding successive turns counts each request once.

**Control socket.** While the worker runs, `agr exec` serves an `AF_UNIX` socket at
`<state_root>/exec/<route_id>.sock` (or `$XDG_RUNTIME_DIR/agroute/<hash>/<route_id>.sock`
when that path is too long for `AF_UNIX`); the directory is `0700` and the socket `0600`. `agr send` and
`agr interrupt` compute this path and never connect to the one stored in the file below. When the path
depends on `XDG_RUNTIME_DIR` and the running `agr exec` was started with another value, they stop at once
with an error that names the value to set. They name it only when the recorded process still runs, with
the recorded start time, and you own that directory.
`<state_root>/exec/<route_id>.json` (`agroute-exec-channel-v1`) records the host, the worker
argv, working directory, output files, socket path, the worker's session id once the event
stream reports it, and the `agr exec` process identity. A second `agr exec` on a route whose
socket answers is refused.

**A busy or full state directory.** `agr exec` takes the lock of the state directory before it starts the
worker. If the lock stays busy, the command stops with an error and starts no worker. Once the worker
runs, nothing that goes wrong while `agr exec` stores its state stops the worker or changes the exit code:
`agr exec` prints what it could not store. The route can then stay open; close it with `agr close`.

**Lifecycle.** After the worker's result, `agr exec` closes the input channel once every
message sent has been consumed and the event stream reports no running background task:

- Claude: every sent message has come back as a replayed user message and the latest
  `system`/`background_tasks_changed` event lists no tasks. When a turn ends while a
  background task still runs, `agr exec` waits for the follow-up turn Claude starts once the
  task ends and closes after its result. Verified live with Claude Code 2.1.340 (`haiku`,
  2026-12-09): after a `run_in_background` Bash task ended, `background_tasks_changed` listed no
  tasks and the follow-up `system`/`init` arrived about 10 ms later, followed by its `result`.
  The wait is bounded: if no follow-up turn starts within `CLAUDE_FOLLOWUP_GRACE_S` (default
  30 seconds; `AGROUTE_EXEC_FOLLOWUP_GRACE_S` overrides it) after the tasks reach zero,
  `agr exec` closes the input anyway, so the worker exits and the route still ends.
- Codex: no turn is open and no `turn/start` or `turn/steer` request is pending.
- Antigravity: one `result` has arrived for each message sent.

The input also stays open while an `agr send` or `agr interrupt` request still awaits the
worker's acknowledgement, and the close condition is re-checked once it arrives.

If the worker has already closed its stdin when the first prompt is written (a broken pipe),
`agr exec` drains its output and waits up to `INPUT_DRAIN_GRACE_S` (default 5 seconds;
`AGROUTE_EXEC_DRAIN_GRACE_S` overrides it) for it to exit, then returns the worker's own exit
code. A worker still running after that never received its prompt: `agr exec` terminates it,
records the exit, and fails with the broken-pipe error. Any other error while writing the
first prompt fails `agr exec` at once, and the worker is terminated.

The worker then exits, `agr exec` writes `agroute-route-ended-v1`, and the route becomes `done`
as before. Process identity, attach, and ended records are unchanged.

**`agr send <route_id> MESSAGE`** (`-` reads the message from stdin) delivers a user message
to the route's live `agr exec` and prints `{"route_id", "action": "send", "mode": "live",
"host", "delivery", "protocol"}`. When the route is unclosed but its worker has finished,
`agr send` resumes the recorded session as a new supervised `agr exec` turn
(`agr exec <route_id> --resume`, which reruns the recorded worker argv with `--resume
<session>` for Claude, `--conversation <id>` for Antigravity, or `thread/resume` for Codex,
appends to the recorded output files, and reads the message from stdin) and prints
`"mode": "resumed"` with `session_id` and `exec_pid`. The resumed `agr exec` starts in the
owning project (`capture_root`) against the route's store (`state_root`), while the worker
process itself still runs in its recorded `--cwd` (including when that working directory is
outside the project). Without recorded output files the
resumed turn writes its stream to `<state_root>/exec/<route_id>.resume.log` and its stderr to
`<state_root>/exec/<route_id>.resume.stderr.log`, so the stream stays collectable by
`howhard usage collect`.
If a worker of the route still runs but takes no messages, for example because it is ending or its
`agr exec` was killed, `agr send` waits up to 5 seconds for it to end. Then it stops with an error
and resumes nothing.
`agr send` waits for Codex to accept the message, at most 25 seconds. If Codex refuses it or gives no
answer, the command stops with an error and does not send it again. Without an answer, the worker may
still have the message.

**`agr interrupt <route_id>`** stops the current turn of the route's live `agr exec` worker
and prints the same shape with `"action": "interrupt"`. The worker reports the interrupted
turn as its result; unless a message is queued, the channel then closes and the worker exits.
If a worker refuses a message or an interrupt, the error shows its answer with control characters escaped and at
most 500 characters long.

Both commands (and `agr exec`) enforce store project identity before acting on a route, and
are refused (exit 1) for unknown or closed routes, for routes no `agr exec` has run, for
workers started without an input channel, and, for `agr interrupt`, when no `agr exec` is
live or no turn is running.

An Antigravity native `swarm` worker writes no CLI capture artifact. Its actual token usage is
recorded in the worker's own conversation transcript,
`<appDataDir>/brain/<conversationId>/.system_generated/logs/transcript.jsonl`: every step with
`type = "PLANNER_RESPONSE"` carries `input_tokens`, `cache_read_tokens` and `output_tokens`
for one model generation. After the worker finishes, attach that transcript as
{ref}`priced execution usage <plan-rate-card>` (`agy-transcript-v1`), which keeps the token
categories apart.

When `routing.host_affinity_epsilon > 0.0` and `howhard` chose a cross-agent route, `agr plan`
checks whether an eligible native host route in the decision's scored panel (`candidates`,
`cells`, or `ranking`) has `cap_met != false`, fits within its live
`credit_budget["available_credit_usd"]` under the {ref}`credit check <plan-credit-check>`
when it reports credit, and has expected cost `J_native <= J_chosen + epsilon`.
When that condition holds, `agr plan` selects the native host cell, sets
`host_affinity_applied = true`, and sets `feedback.mode = "raw_native"` so the caller records
`howhard observe ... --native` instead of attaching the unexecuted cross-agent receipt.

For a `howhard-decision-v7`, `howhard-decision-v8`, `howhard-decision-v9`,
`howhard-decision-v10`, or `howhard-decision-v11` panel (whether top-level `cells` from live `howhard context --auto-decide`,
`howhard decide`, or `howhard pick` output, loaded by 64-hex `decision_id` from `howhard`
4.0+ `<howhard_root>/payloads.sqlite3`, or nested under `selection.cells` in a saved
receipt), `agr plan` reads `session_cost_usd` as
cost, `needed_credit_usd` as quota credit, and `cap_met`/`needs_review` from top-level or
`selection`. It does not use `session_cost_usd` as quota credit. Older decision formats without
the explicit split retain their legacy `C_run` compatibility.

(plan-credit-check)=
`howhard-decision-v11` rows can also report `credit_p80_usd`, the 80% point of the quota
credit, while `needed_credit_usd` is its average. `agr plan` reads it from the chosen cell's
panel row, otherwise from `chosen`, and uses it only when it is a finite nonnegative number.
Like `howhard` 6.0.0, `agr plan` rechecks the larger of the two against the live
`credit_budget["available_credit_usd"]`; with only one present, it checks that one. An
over-budget target is refused with the separate `session_5h_remaining_credit_usd` /
`weekly_7d_remaining_credit_usd` breakdown, plus `session_5h_reserve_credit_usd` /
`weekly_7d_reserve_credit_usd` for each window that holds back a reserve and
`session_5h_reserved_credit_usd` / `weekly_7d_reserved_credit_usd` for each window with
in-flight reservations. The message names `credit_p80_usd` when that value is the one
checked because it exceeds `needed_credit_usd` or the average is absent. Host affinity applies
the same check to each native alternative, and after an override the plan reports the native
cell's values.

The 80% point only limits admission. The in-flight reservation holds the average,
`needed_credit_usd`, and holds `credit_p80_usd` only when there is no average. The resolved
execution plan and persisted route record include `session_cost_usd`, `needed_credit_usd`,
`credit_p80_usd`, `cost_per_credit`, and `credit_budget` when available, and
`agr list --json` and `agr show <id> --json` return them. They also carry the
{ref}`frozen cell price <plan-rate-card>`.

(plan-rate-card)=
### Frozen plan prices and usage manifests

Every `agroute-execution-plan-v1` carries the price of its `resolved_target` cell. `agr plan`
computes it offline at `evaluated_at` under the same {ref}`price precedence <price-precedence>`
that `candidates` uses, so it equals the price on that candidate cell at that time. After a
host-affinity override it is the executed native cell's price.

- `rate_card` is always present: a copy of the cell's `howhard-rate-card-v1` object, or `null`
  when the cell has no card.
- `usd_per_mtok` is present only when the cell has a blended price (`rate_card` is then
  `null`).

The route record in `routes.sqlite3` stores whichever of the two is known, and `agr list --json`
and `agr show <id> --json` return it. This price is frozen: later configuration edits,
`prices.json` overwrites or expiry, and scheduled catalog changes do not alter it. Use it for
usage accounting instead of looking the price up after the run. Price state never changes
eligibility. If `prices.json` is unreadable and no configured price applies, the plan still
resolves with `rate_card: null`, and `warnings` gains a
`plan: rate card unavailable for <model>: ...` entry. An unusable
{ref}`shared price file <shared-price-file>` is ignored instead: the price comes from the
remaining sources and `warnings` gains `plan: shared prices ignored: ...`.

To price measured usage, copy the plan's `rate_card` unchanged into the optional `rate_card`
field of a `howhard-usage-manifest-v1`, and set the manifest's `provider` and `service_tier`
to the card's values. Then run `howhard usage collect --manifest FILE` and
`howhard usage attach EXECUTION_ID --manifest FILE --id CORRECTION_ID`. `howhard` prices a
segment only when the card's `provider`, `model`, and `service_tier` all equal the segment's.
The usage manifest has no field for `usd_per_mtok`.

| Usage source | Manifest `adapter` | Segment model, and how to use the card |
| --- | --- | --- |
| `codex exec --json` stream or Codex session | `codex-exec-v1`, `codex-session-v1` | Taken from the manifest: set manifest `model` to `rate_card.model`. |
| `agy --output-format stream-json` CLI stream | `agy-print-v1` | Taken from the manifest: set manifest `model` to `rate_card.model`. |
| Antigravity native `swarm` worker's `transcript.jsonl` | `agy-transcript-v1` | Taken from the manifest: set manifest `model` to `rate_card.model`. |
| Claude SDK result stream or Claude session | `claude-sdk-v1`, `claude-session-v1` | Taken from the artifact as a bare model ID, so `howhard` refuses the provider-qualified card. Collect without it; `claude-sdk-v1` keeps the client's own cost estimate. |

`howhard` 6.0.0+ ships both Antigravity adapters for Antigravity `1.5.18` and refuses other
runtime versions. Both check the conversation and model identity against the manifest; see
`howhard`'s usage reference for baselines and completeness, for example when a stream resumes
an earlier conversation. When no priced usage can
be attached, record the measured tokens with the outcome and give the quota credit (those
tokens at the frozen rates) to
{ref}`agr close --credit-usd <close-credit-reconciliation>`. Leave the credit out when usage
was not measured.

(project-config-approval)=
## Approval of project configuration

A project `agroute.toml` comes with its repository. Three of its settings need your approval
before `agr` uses them:

- `[hooks] pre_plan`, a command that runs on `agr plan`;
- `[agents.<agent>] usage_probe_cmd`, a command that runs on a quota refresh;
- `state_dir`, because `agr exec` and resumed turns run the worker command stored in that
  directory.

The same approval covers a {ref}`default state directory <default-store-approval>` that may have come
with the files.

A file passed with `--config` follows the same rule, even if it is your user configuration file.
Settings loaded from your user configuration never need approval. An empty command
(`pre_plan = []`, `usage_probe_cmd = []`) runs nothing and needs no approval. In a project file it
still switches off a command from your user configuration, as before.

**Approving.** Run `agr config trust` in the directory where you run `agr`, or
`agr config trust --config PATH` with the path you pass to `agr`. It prints the file, the repository, the exact settings and
the default state directory, and records your approval of them. It asks no question. `agr config trust --check` prints the same,
with the commands stored in a state directory that waits, records nothing, and always exits 0 when it can print the object. `agr config untrust` withdraws every approval of that file in that repository, and
your approval of its default state directory.
The three commands print one JSON object:

| Field | Meaning |
| --- | --- |
| `format` | `agroute-config-approval-v1` |
| `status` | `pending` when anything waits, else `approved`, or `not_needed` when nothing needs your approval |
| `config_path` | The file that was read, or `null` without one. The fields `repository`, `config_file`, `run_directory` and `digest` are then absent |
| `repository` | `{"kind": "git", "path": <common Git directory>}` or `{"kind": "directory", "path": <directory>}` |
| `config_file`, `run_directory` | Where the file is and where its commands run: relative to the checkout when inside it, otherwise absolute |
| `settings` | The covered settings and their exact values |
| `digest` | SHA-256 of `format`, `repository`, `config_file`, `run_directory` and `settings`: the value that is recorded |
| `state_directory` | `{"path": <directory>, "status": <status>}` for a {ref}`default state directory <default-store-approval>` that needs a record, otherwise `null`. The status is `absent` (nothing there that can hold a route), `created` (by `agroute`), `approved` (by you) or `pending`. It can also have `approvals_error`, and with `--check` it has `commands` when it is `pending`, and `commands_error` when they cannot all be read. After `--without-review` it has the same `commands_error` |
| `approvals_path` | The approval file |
| `approvals_error` | Present when the approval file cannot be used |
| `removed` | `agr config untrust` only: the number of approvals withdrawn |

The Python API has `Router.config_trust(check=False, store_only=False, without_review=False)` and
`Router.config_untrust(store_only=False)` with the same results.

**Until you approve.** A command that needs one of these settings stops with exit status 1. The
error names the file and the waiting settings with their values. The command to run stands alone
on the last line. Paths and values are shown with control characters escaped, so a value cannot
start a line of its own or pass for the command. The command names the directory or the
`--config` path that this run selected, before symbolic links are resolved, and is quoted for a
shell, so it can be pasted as printed. A path with control characters, one that is not valid UTF-8, or
one with characters that the terminal does not have is printed in the `$'...'` form, which needs bash,
zsh or ksh. For a `Router` built with
both a configuration file and a `project`, which the command line cannot express, the command is
a Python call. It runs with `-P`, so it imports nothing from the directory you paste it in. With
`--json`, standard output also carries the object above under `config_approval`. `agr` never
waits for an answer, never skips the setting, and never uses another state directory in its place.
Commands that do not need the setting keep working:

- `pre_plan` is needed by `agr plan`.
- `usage_probe_cmd` is needed by `agr usage probe` for that agent, by every command that must
  refresh that agent's quota, such as `agr candidates` and `agr plan`, and by `agr tui` unless
  you pass `--no-probe`.
- `state_dir` is needed by every command that reads or writes state. Only `agr paths` and
  `agr config trust`, `untrust` and `set-plan` work without it. `agr paths` reports the
  configured `state_root` and `"config_approval": "pending"`. `agr` does not look into the
  directory before the approval, so a value that cannot be used, such as `state_dir = "."`, is
  still shown by `agr config trust --check` and is refused on first use after the approval.
- The state directory is chosen like this, and a project file never moves you to another one
  without approval:

  | `state_dir` in your user configuration | `state_dir` in the project or `--config` file | `AGROUTE_STATE_DIR` | State directory |
  | --- | --- | --- | --- |
  | no | no | unset | the default store |
  | no | no | set | the variable |
  | no | yes | unset | the project value, after approval |
  | no | yes | set | the variable; no approval needed |
  | yes | no | unset or set | your value; the variable is not used |
  | yes | yes | unset or set | the project value, after approval; the variable is not used |

  An empty `AGROUTE_STATE_DIR` is treated as unset. `--state-dir` wins over all of them and
  needs no approval. "After approval" means that the
  command stops until then. Changed by this rule: a project `state_dir` used to win over
  `AGROUTE_STATE_DIR` in the fourth row, and now the variable wins there. The other rows choose
  the same directory as before.
- A relative `state_dir` in your user configuration starts at the directory this run selected:
  the working directory, the `project` of a `Router`, or the directory of the `--config` path
  as you typed it. When that path has `..` after a symbolic link, the directory is the one that
  holds the file `agr` reads. A project file that is a symbolic link no longer moves it. A relative
  `state_dir` in a project file starts at the directory of that file.
- `agr hook` stays fail-open: for a project that waits for approval it prints `{}`, exits 0 and
  records nothing. A hook or a listing that looks at another repository skips one that waits.

In Python the error is `agroute.ConfigApprovalError`, a subclass of `AgRouteError`.
`Router.tui_probe` runs no unapproved command and raises nothing.

**What one approval covers.** The repository, the place of the file, the directory its commands
run in, and the values of the covered settings. Change any of them and a new approval is needed.
A change to another setting needs none, and neither does a change to a script that a command
calls. Approvals are kept, so going back to an approved value needs no new one.

- In a Git checkout the repository is its common Git directory. All linked worktrees share an
  approval, and a separate clone needs its own. Places inside the checkout are compared relative
  to its top, so a relative command or `state_dir` means the same place in each worktree.
- A directory outside Git is identified by its own path. So is a checkout whose Git metadata
  cannot be verified: a `.git` symbolic link, a submodule, or a `.git` file that the repository
  does not list as a linked worktree. The main checkout of a clone made with
  `--separate-git-dir` is such a case: it has its own approval and does not share it with the
  linked worktrees of that repository, which share one among themselves.
- A `--config` file outside the checkout is identified by its absolute path, with symbolic links
  resolved. The same file used for another project, or from another run directory, needs its own
  approval.

**Where it is stored.** `${XDG_CONFIG_HOME:-~/.config}/agroute/approvals.json`
on Linux/macOS and `%APPDATA%\agroute\approvals.json` (falling back to
`<home>\AppData\Roaming\agroute\approvals.json`) on Windows
(`agroute-config-approvals-v1`), written with mode 600 on POSIX and a protected
owner-only DACL on Windows. `--no-user-config` does not switch it off.
It counts only when it is a regular file (never a symlink or Windows reparse
point) that you own, that other users cannot write (checked via POSIX mode/UID
on Linux/macOS and Win32 security descriptors via `GetSecurityInfo` on Windows),
that parses, and that is not inside the project it approves, also not through a
symbolic link, `XDG_CONFIG_HOME`, or `APPDATA`. The last rule is for settings
only, not for {ref}`state directories <default-store-approval>`.
Otherwise nothing is approved, the error says why, and `agr config trust`
refuses to write over it. You may read the file, and delete entries of repositories that are gone.
A project in a plain subdirectory of a larger Git checkout that also holds your configuration
directory, such as a home directory under Git, meets this rule. The error names two ways out: run
`git init` in the project directory so that it is its own repository, or point `XDG_CONFIG_HOME`
(`APPDATA` on Windows) at a directory outside the checkout. See
[Windows user-data roots and file security](file-security.md) for the full cross-platform contract.

(default-store-approval)=
**A default state directory that came with the files.** `agr exec` and resumed turns run the worker
command stored in the state directory. A repository can ship such a directory in a place that
`agr` selects by default, without any setting. So `agr` uses the default state directory in three
places only when it has a record of it:

- `.agroute` in a directory outside Git, such as an unpacked archive;
- `agroute` in a bare repository, or in another Git directory not named `.git`, when you run `agr`
  inside that directory. A checkout can contain a committed directory with that layout;
- `agroute` in a Git directory not named `.git` that only `GIT_DIR` or `GIT_COMMON_DIR` selects. It can
  be the same committed directory. When Git finds the same directory without these variables, as in
  the hooks of a checkout, no record is needed.

The record is an entry in the approval file. It is made in one of two ways:

- `agr` creates the state directory in a place that had none. It makes the record itself, and you
  never have to do anything.
- You run `agr config trust`. It shows the directory in `state_directory`.

**Reviewing.** `agr config trust --check` lists every worker command stored in a directory that waits,
as `commands` with the route IDs. It runs none of them and records nothing. The error prints this
command too. A command that `agr exec --resume` or `agr send` would run again has `resumed` set to
`true`, and shows its `session_id`, its working directory `cwd` and the files it writes to,
`output_file` and `stderr_file`. `agr exec` reads the commands with the same code. If `--check` cannot
show all of them, `commands_error` says why. This is the case for a damaged record, for a database or
resume file that is a symbolic link, a FIFO or another file that is not regular, for a database with a
part that this version does not create, for one with the unfinished change of a killed command, and for
one that uses write-ahead logging, which cannot be read without writing files beside it. `agr config
trust` then approves nothing and gives the reason. If you know who made the directory, for example an
earlier version of `agr` in your own project, `agr config trust --without-review` approves it all the
same, and still prints the reason in `commands_error`. `--check` changes nothing in the state directory. It exits 0 also when something waits, so a
script has to read `status`.

**Only the state directory.** `agr config trust --store-only` approves the state directory and leaves
the settings of the project file waiting. `agr config untrust --store-only` withdraws only that
approval. `agr config untrust` never withdraws a state directory that `agr` created itself: it stays in
use. Delete the directory if you do not want it. With `--state-dir PATH`, or another setting that selects a
state directory, `--store-only` approves that one for later runs that use it by default. Without
`--store-only`, a selected directory is used and not recorded.

Without a record, every command that needs the state directory stops with the error described
above, in the command line and in Python. The commands that work without a `state_dir` approval
work here too. `agr hook` prints `{}` and exits 0. Lists, hooks and calibration that look at other
repositories skip one without a record. `agr list`, `agr show` and `agr tui`, and
`scripts/migrate-routes.py --all-registered`, then print one line on standard error with the number
of these directories, their paths, and the command that approves each one:
`agr config trust --store-only --state-dir PATH`. It works in every directory whose `agroute.toml` can be read, and approves no settings.
Add `--check` to see the stored commands first. JSON on standard output stays valid. The list of known
repositories is not a record, because only looking at a directory adds it there.

Everything else needs no record and no step: a checkout with its own `.git` directory, its linked
worktrees, a submodule, a clone with a separate Git directory, and a linked worktree of a bare
repository. Git does not deliver files into those places. For a repository that is not the current
one, this holds while its checkout exists: after you remove or move the checkout of a submodule, of a
separate Git directory or of a bare repository, lists skip its state directory and say so.
A state directory that you select with `--state-dir`, `AGROUTE_STATE_DIR` or your user configuration
needs none either, and selecting it does not approve it for later runs without that selection. This
is also true of a relative path. `state_dir = "state"` in your user configuration starts at the
directory this run selected, and `AGROUTE_STATE_DIR=state` at the working directory, so both can
select a directory that came with downloaded files. Use an absolute path there.

- **What the record names.** One state directory: its path, its inode number, the content of
  `store.json`, which has a random identity, and the time when the file system last changed that file
  (its `ctime`). When `store.json` is a symbolic link, the time is that of the link. An archive
  or a copy cannot set this time. So a state directory that was copied, restored from a backup or
  unpacked again needs your approval. So does one after `chmod -R`, `chown -R` or hard links to its
  files, because they change the time too. After you rename or move a project directory, run
  `agr config trust` once: two directories of one download can have files with the same content and
  the same time, and only the path tells them apart. The inode number does so when you move one of them
  to the place of the other. The number of the device is not in the record, because on many ordinary
  systems it can change with every start, and `agr` would then ask again each time. On a file system
  that does not keep inode numbers, such as some network and FUSE file systems, `agr` can ask again
  after a new mount. Use `--state-dir` there.
- **After an upgrade.** A state directory outside Git, or one used inside a bare repository, that an
  earlier version created has no record. It needs `agr config trust` once. Nothing that an earlier
  version left behind proves that it created the directory and did not only read it.
- **Bare repositories.** `agr` cannot tell a bare repository that you made or cloned from one that
  was unpacked or committed, so the same rule holds for all of them. You notice it only for a
  state directory from an earlier version.
- **When no record can be written.** `agr` does not create a state directory in these places when the
  approval file cannot be written, for example in a sandbox. It says so and names `--state-dir`.
  Commands that only read keep working. A state directory with a record only needs a readable file.
  When another process holds `approvals.lock` for more than eight seconds, the command stops with an
  error. Reading the approval file never waits. When files arrive in the place while `agr` creates the
  state directory, `agr` stops and does not record it as its own.
- **An incomplete state directory.** If the first command is killed, the place can hold only identity
  files, lock files or a temporary file. None of them can hold a command, so the next command that
  writes completes the state directory and records it. This is the same when an archive brought
  these files. With anything else in it, a directory without `store.json` cannot be approved. Move it
  away.
- **The home directory.** When you use `agr` in your home directory outside Git, the approval file is
  inside the project. That is accepted for a state directory, not for settings: files that come with
  a project cannot name the right `ctime`, but they could name the right settings. If
  `~/agroute.toml` has settings that need approval, use `agr config trust --store-only`.
- **What it does not cover.** An archive with a complete `.git` directory, or with a `.git` file that
  points into the archive, can carry a state directory. `agr` uses it, because it looks the same as
  a checkout with a state directory from an earlier version. Git itself trusts the configuration
  in such a directory, which can also run commands. A record or an approval also does not follow
  later changes inside the state directory: files that you unpack over an existing one, a
  `git pull` that changes a committed one you approved, or another disk image with the same
  `store.json`, path, inode number and time that you mount in its place, are used. Delete `agroute` in the Git
  directory, or `.agroute`, before you use `agr` in files you do not trust.

**Limits.** The approval records your consent to settings that a repository ships. It is not a
protection against a program that already runs as you, which can write the file itself. `agr`
reads a configuration file once per command: the values it checks or records are the values it
shows and runs.

(worktree-state-contract)=
## Worktree-aware state ownership

`agr paths --json` reports `capture_root`, `state_root`, `identity_path`, `project_identity`,
`config_path`, `user_config_path` and `config_approval` (see
{ref}`project-config-approval`). Git worktrees share `<git-common-dir>/agroute` by default while
capturing the current checkout root. An explicit `--config PATH` still sets the capture
root to the config file's directory; it does not select a state store. That store and
`<git-common-dir>/agroute-project.json`
remain the canonical paths even when the common Git directory is read-only. Existing routes
can still be inspected through `agr list` and `agr show`; `agr paths` also works without a
write. Planning requires a writable selected store and fails with a store-path error and a
`--state-dir` remedy when it cannot persist the route. It never redirects a plan into a
temporary store. A successful plan includes its resolved `state_root` so the caller can
identify the store holding the route.

The files that `agr` reads in a state directory must be regular files, and a command that waits for the lock of a state directory
stops with an error after two minutes (ten for `pre_plan.lock`, which another plan holds while its
hooks run). State, project-identity, price, spool, and route locks use POSIX `flock` on Linux and
macOS and Win32 `LockFileEx`/`UnlockFileEx` on Windows, preserving same-file alias rejection and
read-only project-identity locking when Git metadata becomes read-only (see {doc}`file-locks`).
On Windows, provider CLI resolution (`claude.exe`/`claude.cmd`, `codex`, `agy`), command-shim
argument boundaries, and usage-probe teardown go through `agroute.process_launch` (`PATH`/`PATHEXT`
without implicit CWD lookup, direct `node.exe` unwrapping for standard npm `.cmd` shims,
fail-closed `cmd.exe /d /v:off /s /c` wrapping for arbitrary `.cmd`/`.bat` shims, Win32 Job
Objects, UTF-8 decoding, and dynamic termination signals; see {doc}`process-launch`).
`agr hook` waits at most four seconds for all locks together, then goes on without
what it could not record, because the host stops a hook after ten. The database `routes.sqlite3` holds only the tables
that `agr` and the statistics command of SQLite create. `agr` refuses one with a view, a trigger or any
other addition, because these can change a stored command. A newer version of `agr` can have added a
table; use that version there. When a command was killed while it wrote, the next command undoes the
unfinished change. `agr` never does that in a state directory that waits for your approval.

`agr list`, `agr show` and `agr tui` leave out a state directory of another repository that they cannot
read, and name it with the reason in one line on standard error. Hooks and calibration skip it. In its
own repository it is an error.

Plain folders use local `.agroute`. There, and inside a bare repository, `agr` uses only a store that
it created or that you approved (see {ref}`the record <default-store-approval>`). A previous worktree-local `.agroute` store used with
`--config PATH` can be inspected or selected with `--state-dir <worktree>/.agroute`.
`--state-dir PATH`
(or `AGROUTE_STATE_DIR`) selects an intentional store and enforces `agroute-project-v1` and
`agroute-store-v1` identity checks so another project's store is refused. Without an explicit
store, quota-credit calibration lives in the user spool instead of `state_root`; see the
{ref}`calibration store contract <credit-calibration-store>`.

**Reload after `Router.config_set_plan`.** The call saves the plan in a file and reads the
configuration again. The router keeps the configuration files, project directory and state directory
it was built with, also after a change of the working directory. It uses the new plan only when it
reads the file that the plan was saved in. There are two cases where it does not:

- With `include_user_config=False` the router does not read your user configuration, so a plan saved
  there has no effect on it.
- With `scope="project"` and no `config_path` the plan is saved in `agroute.toml` at the top of the
  checkout. A router built for a subdirectory does not read that file, so the plan has no effect on
  it. Pass `config_path` to choose another file.

**Paths that are not valid UTF-8.** All commands and hooks work in a repository with such a path.
JSON output, the route store and the repository registry keep each byte that is not UTF-8 as an
escape from `\udc80` to `\udcff`. In Python, `os.fsencode` turns the text back into the path.
`agr list`, `agr show` and `agr tui` show such a repository as a shell word, for example
`$'caf\xe9'`. In bash, zsh and ksh you can paste it as the value of `--repo`. The commands that a
`stop` hook prints use the same form, so they run as printed. Error messages, and the invocation
that `agr show` prints as JSON, use the escapes. White space at the start or end of a repository path
is part of the path, also in `--repo`.

**Locales.** Names are always stored as UTF-8. When Python would read file names in another
encoding, for example with `LC_ALL=C` and `PYTHONUTF8=0`, `agr` and `python -m agroute` start
themselves again in the UTF-8 mode of Python. Text output keeps the encoding of the terminal: a
character that it does not have is replaced, for example a long dash by `-`. `agr tui` then draws its
lines with `-`, `|` and `+`, and shows `?` for other characters.

A Python program that uses `agroute.Router` or calls `agroute.cli.main` is never started again. In
such a locale it works as long as the paths that agroute stores are ASCII: the project, state and
shared data directories and the configuration files. Otherwise it gets an `AgRouteError`; start it
with `python -X utf8`. Other registered repositories whose path is not ASCII are left out of its
results there. Their entries in the registry are kept. `scripts/migrate-routes.py --all-registered` names
them, exits 3 and migrates the others; start it with `python -X utf8` too. An approval or a record made in
one locale holds in every other one.

(paths-that-start-with-a-tilde)=
**Paths that start with `~`.** `~` and `~name` stand for a home directory. When `~name` is not a
user, it is the file or directory of that name, if it exists. Otherwise the command stops with an
error that names the setting. `./~name` always means the file or directory. This rule holds for
`--config`, `--state-dir`, `state_dir`, `AGROUTE_USER_CONFIG`, `AGROUTE_STATE_DIR`,
`AGROUTE_SPOOL_DIR`, `AGROUTE_CODEX_STATE_DIR`, `AGROUTE_AGY_STATE_DIR`, `CODEX_HOME`,
`CLAUDE_CONFIG_DIR`, `HOWHARD_STATE_DIR`, `XDG_CONFIG_HOME` and `XDG_DATA_HOME`. In Python, pass text
and not a `Path`, because `Path` drops the `./`. An empty `XDG_CONFIG_HOME` or `XDG_DATA_HOME` counts
as not set.

**Paths that cannot be read.** A configuration file that is not UTF-8, or a configured path that can
never be read, such as a symbolic link that leads back to itself, stops the command with an error
that names the path. So does a missing permission for a file or directory that the command needs.
Hooks then do nothing. When the `.agroute` of a project outside Git links back to itself or to a missing
directory, commands that write fail also with `--state-dir`, because the identity of the project is
stored there; the error names the link. The same holds when `.agroute` is a file.

Two cases are left out without a message: a registered repository without permission, in lists and in
the calibration, and an agent directory from `AGROUTE_CODEX_STATE_DIR` or `AGROUTE_AGY_STATE_DIR`, where
no agents are then found. Lists also leave out a registered repository whose route database is damaged,
or whose `.agroute` is a file or links back to itself, but they name it on standard error with the reason.
They do the same when a missing permission hides whether a state directory has a record, for example when
its `store.json` cannot be read, when Git cannot use the repository, or when `store.json` is not a regular
file or is a broken symbolic link.

**Options for every command.** `--config`, `--state-dir`, `--no-user-config`, `--now` and `--json` have
the same effect before the command, between a command and its subcommand, and after them. If an
option is given twice, the later one counts.

(agent-adapters-and-dynamic-dispatch)=
## Agent adapters and dynamic dispatch

Agent-specific behaviors are decoupled from routing and usage logic through the `AgentAdapter`
interface and dynamic dispatch registry (`agroute.adapters`). Each supported agent (`agy`, `claude`,
`codex`) implements an `AgentAdapter` that encapsulates:

- `name` & `display_name`: canonical identifier and human-readable label.
- `capture_adapter`: CLI stream output capture protocol name (`agy-print-v1`, `claude-sdk-v1`, `codex-exec-v1`).
- `validate_native_candidate`: agent-specific constraints on native subagent model parameters (in Antigravity, a concrete model slug or an `invoke_subagent` tier).
- `discover_candidates`: surface-aware local model discovery (`native` vs `cli`).
- `build_native_invocation`: formats the native tool call directive (`swarm` or `invoke_subagent`, `Agent`, `spawn_agent`). `native_launch_model` and `native_launch_warning` give the model value the launch tool accepts (the Claude `Agent` alias) and flag one it may refuse; `native_prompt_params` and `tag_native_invocation` name the prompt parameter and add the {ref}`route token <native-route-protocol>`; `normalize_model` makes an alias and its full id compare equal.
- `build_cli_invocation`: constructs the non-interactive CLI argv and prompt delivery mechanism. The Claude adapter also takes `permission_mode` and `allowed_tools`, passed only when {ref}`configured <claude-cli-permissions>`.
- `discover_live_usage_patch`: discovers rate-limit telemetry from local session files and probe caches.
- `probe_usage`: performs zero-token or RPC rate-limit probing; Claude adds one minimal call when headless `/usage` reports no windows for a subscription login.
- `resolve_quota_group` & `resolve_quota_pools`: resolves model-specific or multi-provider quota buckets (such as `3p` and `gemini` pools).
- `rate_card_key`: resolves a candidate cell to its exact built-in {ref}`rate-card <built-in-rate-cards>` catalog key, or `None`.
- `native_agent_tracker`: `None` when the host has no deterministic instrumentation for its native agents, or a tracker whose `scan(owner_sessions)` returns `agroute-agent-event-v1` records derived from runtime state. Antigravity, Claude Code, and Codex each return one; see {ref}`claude-native-subagents`, {ref}`antigravity-native-agent-tracking`, and {ref}`codex-native-subagents`.
- Optional default-implemented backend hooks (`plan_presets`, `plan_aliases`, `pool_group_alias`, `uses_top_level_fallback_for_pool`, `default_pool_order`, `cli_binary`, `session_env_vars`, `session_payload_keys`, `matches_cli_worker_argv`, `matches_cli_command`, `matches_host_payload`, `native_completion_tools`, `normalize_model`, `native_launch_model`, `native_launch_warning`, `native_prompt_params`, `tag_native_invocation`, `uses_idle_stop_protocol`, `handles_stop_payload`, `migrate_usage_state`, and `matches_model_hint`) that decouple configuration plans, calibration/TUI pool ordering, OS/session liveness, lifecycle hooks, legacy usage store migration, and bare-model inference from hardcoded agent lists.

New agent integrations or mock adapters can be registered dynamically via `register_adapter(adapter)`
and queried with `get_adapter(name)` (with `registered_agents()` exposing every registered backend across validation, config loading, usage stores, hooks, liveness, TUI, and routing without core edits).

(realtime-route-monitoring)=
## Realtime route monitoring (`tui`, `list`, `show`)

Every `agr plan` resolution appends a record to `<state_root>/routes.sqlite3` and registers
the repository in `${AGROUTE_SPOOL_DIR:-~/.local/share/agroute}/repositories.json`. `agroute`
correlates these records with `.git/howhard/` (`payloads.sqlite3`, `decision-events.jsonl`,
`outcomes.jsonl`, and `pending.jsonl`, including `amends` chains). Automatic receipt linking
uses only `decision_id`; keep howhard's `--id` as a human-readable execution ID.

`agr list` and `agr tui` show one state for each route in the `STATE` column ({ref}`agent-states`)
and the howhard observation in the `OUTCOME` column. The route status (`route_status`, also in
`agr show` and the detail view) belongs to agroute: `routed` and `review` are open (see "Running
state" below for which open routes are actually running); `stale` marks an
unobserved, unclosed route whose owning conversation (`owner_session`) ended or whose
recorded owning OS process (`owner_process`) has exited without a verified live worker;
  `done`, `switched`, and `cancelled` are terminal (a route whose worker execution has
finished via `swarm` `kill`, `manage_subagents` `kill` / `kill_all`,
`close_agent`, `agr exec` CLI exit, or
exited `worker_process` before `howhard observe` or `agr close`, without a verified running
or waiting native agent, also has the status `done` with `OUTCOME = —`, removing finished
workers from `routed_count` while keeping the route open for observation, closure, and credit
calibration). `STATE` marks a route with `needs_review` or `cap_met == false` with `*`, such
as `finished*`, so that the review warning stays after the work ends. Direct `howhard`
decision receipts without an `agr plan` record (`hh-*`) and standalone raw observations
(`obs-*`) have no route status and no state (`—`) and do not count toward `routed_count`. The
`OUTCOME` column belongs to
howhard: `clean`, `loud`, `silent`, or `interrupted`; `—` means no observation. A route
explicitly closed as `done` via `agr close` without an observation displays `unscored`, an agroute marker that does
not create a howhard capability observation. JSON exposes `route_status`, `outcome`,
`outcome_source`, `contradictions`, `owner_session`, `owner_process`, `owner_alive`, `worker_process`, `worker_alive`, and `subagent_id`; linked receipts use
`matched_receipt` and explicitly linked raw observations use `linked_raw`.
`contradictions` lists contradiction kinds on the route row (`["cancelled_and_graded"]` when a
`cancelled` route also carries a `clean`, `loud`, or `silent` observation; `[]` otherwise,
including `cancelled` with `interrupted`), without altering `route_status` or `outcome`.
`agr list` and `agr tui` mark such an outcome with `?` (for example `clean?`, distinct from
`!` on a mismatched receipt), their `STATE` reads `conflict`, `agr list` explains the mark (`outcome?:`) below the table, the
detail pane adds `[contradicts cancelled route]`, and `agr show` / the detail modal name
`Contradictions:` and the complete shell-quoted `agr close` commands (including `--state-dir`
and target directory) that correct it (`--status done` if the route actually ran, or
`--status switched --superseded-by <ROUTE_ID>` if another route replaced it on the same decision).

- `agr tui [--repo NAME] [--agent AGENT] [--current-repo] [--limit N | --all] [--refresh-interval SEC] [--no-probe]`:
  interactive Textual terminal dashboard with two full-height `DataTable` views toggled with `u`
  or `Tab`:
  - **`ROUTES` view (default)**: full-height `#routes` `DataTable` of active and historical model
    routes with `#route-detail` summary pane, `Enter` route detail modal, `d` decision trace, and concise per-agent
    target status (`codex OK|BLOCKED|LOGIN|FREE|OFF · claude ... · agy ...`) in `#route-status`. `h` hides
    history (`stale`, terminal `done`/`switched`/`cancelled`, unplanned `hh-*` receipts, and
    standalone raw rows), except rows that are working or waiting. Filter pickers select repository
    (`p`), target agent (`a`), model (`m`), and state (`s`); a state filter shows its rows also when
    history is hidden. The main footer prioritizes `a` (`agent`) and concise filter labels so `a`
    remains visible at standard 80–120 column widths (`l` applies only in credit history). `?` explains keybindings and states. The `d` trace loads the full linked howhard receipt on demand and shows one
    scrollable graph ordered weakest to strongest by capability. `#rank`, `P_clear` bars, the
    `[fit]` bracket and vertical `┃` marker show the fit band and its reach; a dashed `┊` on
    forecast rows marks the winner's sampled cost. A v7 capability receipt shows the filter's
    stated prior beside the posterior `P_clear`, with `↶ reversal` where higher effort was rated
    lower. v6 and older label `P_clear` as position-derived. Decision v11 also shows each
    forecast row's admission tier; older formats omit it. Forecast rows show expected cost
    (`█`), its spread from
    `cost_sd` (`┣━┫` for a competing option or `├┄┤` for one that dropped out), a sampled
    cost (`●`), and the winner (`★`). When marks project to the same column, the draw
    (`★` or `●`) takes priority, followed by expected cost (`█`) and the dashed guide (`┊`);
    lower-priority point marks move to a nearby free column. The numbers after the plot give
    the recorded values. Refused options appear below the separator with their capability
    bar and recorded admission or credit reason. A winner or eligible fallback competitor
    stays in the race even when its admission tier is `excluded`. Long lines scroll
    horizontally without wrapping. Below the race graph, `d` summarizes the recorded decision
    inputs from the receipt (task type, risk class, host, constants, cost policy, task prompt,
    project context revision/parameters/sections/short description, filter and forecast
    reasoning, memories, evidence candidates, and reused prototype forecast count). `o` toggles
    capability and expected-cost row order; `c` toggles the dedicated wrapped
    `Decision inputs & context` view showing the full task prompt, full project description,
    memories, and evidence runs; `Esc` or `Enter` closes the trace. A route without a linked
    receipt shows a short message.
    The project context shows the short project description that howhard 7.1.0 and later
    record, not the README, manifests, and source heads it captured: a `description: …` line
    under the revision, fingerprint, parameters, and sections lines, wrapped in both views and
    limited to its first six lines in the `d` summary. agroute reads it only from the saved
    receipt. It is `context.project_context.description` when the project has a description
    file; otherwise it is the `Project description:` line that ends the first `experience.search`
    query in `semantic.retrieval`, after the `Project characteristics:` line. A task prompt that
    quotes those markers, or a later model-authored search, never supplies the description.
    A receipt whose derived description is empty shows `description: (empty)` and no captured
    text. Only a receipt from before 7.1.0, which records no description, shows the captured
    project text with its section dividers (six lines in the summary, all of it with `c`).
    There is no toggle for the raw snapshot.
    The top line gives the main numbers for the routes that `agr` planned, such as
    `19 working · 0 waiting · 8 finished · 9 exited`, then `failed`, `killed` and `unknown` when they
    are not zero, then `outside agr: W working · N waiting` when any agent started outside agr works
    or waits, then `! check records (S)` when records contradict each other; the filters follow. `S`
    opens the states screen: every state with its count and meaning, zeros too, then the graded routes
    whose end is not recorded, by grade, then each kind of contradiction with its count, then the
    agents started outside agr. Every route that `agr` planned is counted exactly once there. `Enter`
    on a line shows the agents that it counts. The `s` filter offers the same names, `Cancelled and
    graded` and `Started outside agr`. A state filter such as `Working` selects only routes that `agr`
    planned. A route with several running agents is one row and counts once in its state.
    `running_verified_count` counts agents, so it can differ from the `working` numbers, usually for
    such a route and for a route whose records contradict each other, which is marked. The list shows
    the routes that `agr` planned; the agents started outside agr are listed only under `Started
    outside agr` in the `s` filter or their lines on the states screen, marked `outside agr` in the
    `OUTCOME` column while they work or wait.
    When the terminal is narrow, `#routes` shortens `MODEL` (dropping a leading `claude-`,
    `gemini-`, or `gpt-` prefix first and then cutting the middle, so that the end of a name in
    plain ASCII letters stays visible) and `LABEL` (cut at the end), uses one-unit `AGE` when the
    table width without its vertical scroll bar is below 92 columns (at every width, only days from
    1000 days on, and only whole years of 365 days from 10000 days on, such as `27y` for 10000
    days), and omits optional columns as a whole (`MODE` below 92 usable columns, then `REPO`,
    `AGENT`, `EFFORT`, `LABEL`, `OUTCOME` as needed, always keeping `STATE`, `MODEL`, and `AGE`) so
    every shown header and `STATE`, `OUTCOME`, `EFFORT`, and `AGE` value stays whole; the detail
    pane and `Enter` modal always show the whole model name and label.
    Repository, agent, and model filters apply to the rows that the current list can show (routes
    that `agr` planned, or agents started outside agr when their filter is chosen, including
    repositories and models represented only by unlinked workers). The same unlinked worker seen in
    multiple repository stores appears once and remains visible when either repository is selected.
    `g` opens the selected worker's scrollable
    message log; `r` refreshes it, and it refreshes at the dashboard interval while open. The
    log stays bound to that worker if the table selection, filters, or worker state changes.
    Reading is bounded to the last 4 MiB and 1,000 readable messages, with an omission marker.
    It uses the worker's exact Claude subagent, Codex rollout, or Antigravity conversation
    transcript when present. For `agr exec`, it prefers a local transcript identified by the
    recorded worker session ID, then its recorded `--output-file` stream. It never substitutes
    the coordinator's conversation. Captured streams can omit incoming messages (notably the
    translated Codex stream), and executions without a recorded file or recognizable worker
    transcript explicitly show no transcript. Codex native subagents resolve their child
    rollouts by child thread `agent_id` under `$AGROUTE_CODEX_STATE_DIR` / `$CODEX_HOME` /
    `~/.codex`, and repository snapshots discover spawned Codex threads from open or closed
    routes as well as threads whose effective canonical `cwd` lies within the repository, so
    both routed and unlinked live Codex workers appear as working rows with bound message logs
    even without an open plan.
  - **Reads shared by one refresh (#282).** A refresh over every registered repository reads each
    machine-wide source once, however many repositories there are: Codex's thread table and turn
    history, Antigravity's conversation summaries, the live `claude` processes, `/proc/locks` and
    the process table. Threads and sessions are then grouped by repository. A refresh keeps between
    refreshes only what it can show has not changed: a SQLite database counts as changed when its
    file, its `-wal`, its `-journal` or the change counter in its `-shm` header changed (so a commit
    that reached only the write-ahead log is seen), a transcript, a rollout or another runtime file when its size or one of its times changed (a file whose
    times are less than two clock ticks old, 20 ms, is read again, because a change within the tick it was
    read in could leave them as they are), and a directory listing when its modification time changed more than two
    seconds ago. The howhard log files of a repository (`outcomes.jsonl`, `pending.jsonl` and
    `decision-events.jsonl`) are read as logs that only grow, where a correction is a new line that
    amends an earlier one: a refresh reads the lines added since its last read, after checking that
    the file is the same one (device and inode), is at least as long, and has the same 4 KiB before
    the point where that read ended. A line changed in place before those 4 KiB is therefore not seen
    while the file stays the same file. To have such an edit seen, replace the file (write the new
    content to a new file and rename it over the old one) or make it shorter than it was: either is
    read from its first line; a running `agr tui` keeps what it read in memory until the file is
    replaced or shortened or `agr tui` is restarted. A source that cannot be read is
    read again by the next refresh, and a source or repository that fails hides nothing of the others. The nested values of a snapshot can be shared
    between refreshes, so a consumer must not modify them. The periodic refresh of `agr tui` waits four
    times as long as the previous read took, at most five seconds (so a read that takes 0.4 s leaves the
    read thread idle four fifths of the time), and `r` reads at once.
  - **Bounded list reads and lazy route details (#285).** `agr list` and `agr tui` load only active
    routes (`routed`, `review`, `working`, or any route with a verified running native or wrapped
    worker) plus the newest finished routes they display (`50` for `agr list`, `200` for `agr tui`; `--all` loads
    all finished routes, and active repository, agent, model, or state filters search all history).
    Adding historical finished routes adds no extra route-event, receipt, observation-text, or
    dead-session reads. Top-level `agroute-snapshot-v1` payloads carry `route_count` alongside
    `routed_count`, `observed_count` and `state_counts` so totals cover all history without loading
    every record. The state of a route that a read does not load comes from the indexes and a live
    check of its owning process.
    - Each repository's `<state_root>/routes.sqlite3` keeps compact derived indexes beside the
      untouched `route_events` table (`route_index`, `route_summaries`, `route_index_meta`,
      `decision_index`, and `observation_files`/`observation_rows`). No separate machine-local
      `snapshot-cache/` copy of route records or task text is written.
    - Live running-agent status (`running_verified`, `run_state`, `owner_alive`, `worker_alive`)
      never comes from an index or cache and is checked live on every read. Historical sessions of
      unshown finished routes are checked only for live locks or live `claude` processes, while
      active and shown sessions are scanned in full; if a live native worker belongs to an older
      finished route, that route is pulled into the snapshot automatically.
    - Per-route detail fields load only when one route is opened (`agr show <id>`, or the selected
      row's detail pane and `Enter` modal in `agr tui`). Specifically, `forecasts`, `invocation`,
      `note`, and `task_text` are omitted from the rows of `agr list --json` and loaded on demand
      when inspecting a single route.
  - **Credit history (`c`).** Credit History shares the app's editorial light chrome
    (inverted `#111111` `.subject` top bar, `#ffffff` canvas, `#f7f7f3` `.detail-rule`,
    `#detail-pane` below `── SELECTED READING`, `#e3e3df` `.status` strip, and view-scoped
    native `Footer`). The graph opens on one agent, login, pool and window on the latest day.
    Use ←/→ for individual readings, `Home`/`End` for the first/latest reading, `Page Up` or
    `Page Down` to pan one window earlier or later, `[` or `]` to page the overview strip
    earlier or later by one week-snapped window, and `Enter` to switch between the graph and
    the period log. Zoom in with `+` or out with `-` through 6h, 1d, 3d, 7d, 21d and all
    history; zoom keeps the selected reading, and the top bar shows the zoom and reading
    position even when several readings share a cell. Remaining credit renders as a `2×4`
    Unicode Braille curve under a dotted ceiling (`┄`) with cursor `●`; vertical hairlines
    (`┊`) connect reset (`R`), early reset (`E`), plan change (`P`), and gap (`×`)
    boundaries down to bracket-free X-axis ticks (`R HH:MM`, `E HH:MM`, `P HH:MM`), breaking
    the curve cleanly across boundaries without diagonal interpolation. When local token
    counts are available, a window-aligned Braille `Burn` row sits beneath the main chart and
    a full-width `$/day` minimap (`▁`–`█` with visible-span `$X/d` peak in the left gutter)
    sits above the per-day overview rail (`━` active window, `╵` midnight ticks, `◆` cursor);
    both rows are omitted cleanly when token counts are unavailable (e.g. `agy`). The
    overview adapts to terminal width (`>= 4` columns per day), snapping down to multiples of
    7 days (`1w`, `2w`, `3w`, `4w`, …) when at least 7 days fit, falling back to raw days
    (`< 7d`) on ultra-narrow screens or `All` when total history fits, with `◀`/`▶` overflow
    indicators and automatic cursor follow. `#detail-pane` shows the selected reading's Time,
    Event, Quota left, Ceiling, Rate/Burn comparison, and Day spend. Select a different login
    or period in the log and press `Enter` to graph it. Times are UTC. If the visible history
    has no dollar estimates, the graph uses a percentage scale. The log keeps the selected
    reset event and the graph keeps its pool and window when you return from an account-wide
    plan marker.
    See [work per subscription window](usage-history.md)
    for gaps, reset marks, uncertainty and a worked example. The log shows
    `agr usage history` periods newest first. The native `Footer` lists `a agent` and
    `l limit` in both graph and log views (including compact widths): open `a` to
    choose an agent and `l` to choose a pool and window. Type to narrow either list,
    press `Tab` to move to the choices and use ↑/↓ to move the highlight.
    `Enter` applies the selection and `Esc` keeps the current filter. Account-wide plan changes
    remain visible across window filters. Use ↑/↓ to select a row and ←/→
    to scroll its explanation. Press
    `d` for the full explanation, including login, plan, time span, price
    range, model mix and missing prices. `USED` is the change in percentage
    points during the measurement. `FULL` estimates the list price of a full
    limit. The longest bar represents the largest estimate in the filtered list.
    Narrow screens omit whole columns. Press `r` to count again, `c` for
    routes or `u` for quotas. In a decision trace, `c` still shows context.
    Counting runs in the background on entry and shows progress in periods.
    It reads local history without probing a provider or changing calibration.
    In quotas, `WIN` shows `▼ lower` or `▲ higher` only when the latest result
    for the current login, plan, pool and window supports that direction.
  - **`QUOTAS` view (`u` / `Tab`)**: full-height, cursor-navigable `#quotas` Textual `DataTable`
    with up to 16 columns (`POOL`, `PLAN`, `ROLE`, `STATUS`, `WIN`, `%USED`, `%RSV(nom)`, `%RSV(eff)`,
    `%LEFT`, `$CAP`, `$USED`, `$RSV(nom)`, `$LIVE`, `$RSV(eff)`, `$LEFT`, and `RESETS`; at any width
    where all 16 columns do not fit, optional columns—starting with reserve, `$LIVE`, `$USED`,
    `$CAP`, `PLAN`, `RESETS`, and `$LEFT`—are omitted so every shown header and cell stays whole
    while keeping `POOL`, `ROLE`, `STATUS`, `WIN`, `%USED`, and `%LEFT`, and the selected row's
    `#route-detail` pane shows every omitted value including `plan`, reserves, credit cap/used/left,
    and reset timestamp/countdown) across multi-pool
    quotas (`codex`, `claude/shared`, `claude/fable`, `agy/gemini`, `agy/3p`), where `STATUS`
    distinguishes `OK`, `BLOCKED` (quota, rate-limit, or credit reserve exhausted), `LOGIN` (CLI
    authentication expired or logged out), `FREE` (free plan without a subscription), `EXCLUDED`, and `OFF`. Rows are ordered
    left-to-right across `POOL -> ROLE -> WIN`: by default (`role filter: all`), within each
    pool `#quotas` emits `target` rows (`5h`, then `7d`) followed by `host` rows (`5h`, then
    `7d`) without a `*` suffix on `POOL`; `H` cycles the role filter across `all`, `target`
    (only `target` rows), `host` (only `host` rows), `agy`, `claude`, and `codex` (`host` rows
    for the named host agent and `target` rows for the other two agents, each ordered `5h` then
    `7d` per pool). `%RSV(nom)`
    and `$RSV(nom)` show the configured percentage cutoff reserve (`100% - eff_max_pct`, adding
    `host_reserve_pct` on `host` rows) and configured dollar reserve (`min_remaining_credit_usd`,
    plus `host_reserve_credit_usd` on `host` rows); `$LIVE` shows the window's active in-flight
    `agr plan` reservations (`reserved_credit_usd`, released on the next probe; `—` when none);
    `$RSV(eff)` is `max($CAP * %RSV(nom), $RSV(nom)) + $LIVE` and `%RSV(eff)` is
    `$RSV(eff) / $CAP` capped at 100% (`—` for `$RSV(eff)` and `%RSV(nom)` for `%RSV(eff)` when
    `$CAP` is unknown) so `%LEFT`
    (`max(0%, 100% - %USED - %RSV(eff))`) and `$LEFT` (`max($0, $CAP - $USED - $RSV(eff))`) stay
    consistent across percentage and dollar columns. Highlighting a row updates `#route-detail`
    with a 6-line `[pool_name · role]` summary (subscription cost, `cost_per_credit`, target and
    host-native eligibility and exclusion reasons, explicit nominal-to-effective reserve breakdown
    including additive `base+host` components on `host` rows and a separate `live` amount, 5h/7d calibrated credit
    and resets, and eligible/total pool models), and pressing `Enter` opens the full `Agent Usage &
    Eligibility` per-model breakdown modal.
  Enabled providers with missing, stale, failed, or expired usage are probed off the UI loop
  automatically, with a 60-second cooldown counted from the end of the last check and one
  probe in flight. After a failed automatic check, the next one waits 60 seconds, then twice as long for each
  further failed check in a row, at most 30 minutes. The wait is kept in the usage check lock record of that
  agent and login (`usage_probe_AGENT_LOGIN.lock`), not in `usage.json`. It is dated when the failed check ends, and it
counts only while the store still shows that failure, so a later success (a check, `agr usage ingest` or `agr usage set`)
ends it at once. A successful check writes a record
  without a wait; a change of login (`CLAUDE_CONFIG_DIR`, `CODEX_HOME` or the home directory) uses another lock
  and so starts at once; an auth failure never waits. Any other failed check (`agr usage probe`, `P`,
  `agr candidates`, `agr plan`) counts as one failure, so the next automatic check waits 60 seconds. If no lock
  file can be used, the automatic check runs once a minute as before. The quotas view (`u`) names the next
  automatic check in `#route-status` while one waits, for example `next automatic check: claude 10:01 UTC (P: now)`.
  `P` probes all enabled providers at once, also during a wait; `r` refreshes the screen and starts the automatic
  check only when it is not waiting; `p` remains the repository filter.
  The display refreshes after a probe finishes. `--no-probe` disables these probes.
- `agr list [--all] [--repo NAME] [--agent AGENT] [--model MODEL] [--state STATE] [--limit N] [--json]`:
  scriptable tabular or JSON view of the same route records (default `--limit 50`; `--all` removes
  the row bound). `--state` accepts a state name (`called_off` or `called off`; see
  {ref}`agent-states`), `cancelled_and_graded`, or a route status, outcome or run state
  (`routed`, `review`, `stale`, `done`, `unscored`, `running`, `ended`). A state name selects by
  `state`, so `switched` leaves out a route replaced before it started and `cancelled` one called
  off after it started. A grade name also selects the graded howhard receipts that `agr` did not
  plan. `agr list --json` emits the `agroute-snapshot-v1` envelope
  (including `route_count`) and omits per-route detail fields (`forecasts`, `invocation`, `note`,
  and `task_text`) from `routes` rows; use `agr show <id> --json` for those fields.
- `agr show <id> [--json]`: full route record (including `forecasts`, `invocation`, `note`, and
  `task_text`), owner session and PID state, and decision metadata for a route ID, decision ID,
  execution ID, or unique prefix, resolved directly via the repository indexes without building a
  multi-repository snapshot or scanning unrelated sessions and threads.

(agent-states)=
### Agent states

Every route that `agr` planned has exactly one state, derived from the stored records and a live
check (`state` in `agr list --json`, the `STATE` column of `agr list` and `agr tui`, `State:` in
`agr show`, and the `--state` and `s` filters). An agent started outside agr enters at `working`,
can wait and continue, is marked as started outside agr, and leaves the `Started outside agr` list
when it ends.

![Agent states in agr: Planned leads to Working. Working can wait, be lost from sight (Unknown), or end as Finished, Exited, Failed or Killed. An ended agent is graded Clean, Loud, Silent or Interrupted, or closed as Ungraded, Switched, Abandoned or Called off. A planned agent that never starts is Cancelled, Replaced or Expired. More work returns an ended, graded or closed agent to Working. An agent started outside agr enters at Working.](assets/agent-states.svg)

| State | Meaning |
| --- | --- |
| `planned` | a model was picked, no launch yet |
| `working` | busy now |
| `waiting` | stopped, continues when it gets a message |
| `unknown` | launched, but agr cannot see it |
| `finished` | the agent reported that it is done; no grade yet |
| `exited` | its process ended without an error; no grade yet |
| `failed` | its process ended with an error; no grade yet |
| `killed` | someone stopped it; no grade yet |
| `clean`, `loud`, `silent`, `interrupted` | graded, one state for each grade |
| `ungraded` | closed on purpose without a grade |
| `switched` | the model was changed during the work |
| `abandoned` | it started, and the session that started it is gone without a grade |
| `called_off` | cancelled after it started |
| `cancelled` | cancelled before it started |
| `replaced` | another plan took its place before it started |
| `expired` | it never started, and the session that planned it is gone |

The first rule that applies gives the state of a route:

1. Records that contradict each other give no state. The route is counted apart, by the kind of
   contradiction (`cancelled_and_graded`), and reads `conflict`.
2. `working`: an agent of the route runs, or its wrapped worker process runs. Work wins over a
   grade and over a close: a graded agent that gets more work is `working` until it stops, and
   then returns to its grade. A running worker process also wins over a recorded end of the route.
3. A howhard grade: `clean`, `loud`, `silent` or `interrupted`.
4. A close without a grade: `done` gives `ungraded`; `switched` gives `switched`, or `replaced`
   when no launch is on record; `cancelled` gives `called_off`, or `cancelled` when no launch is
   on record.
5. The session that planned the route is gone (its `SessionEnd` hook ran, or its owning process
   exited): `abandoned`, or `expired` when no launch is on record.
6. `waiting`: the runtime shows that the agent stopped and can continue.
7. An end of the run: `finished` (the agent reported that it is done), `exited` (its process ended
   without an error), `failed`, or `killed` (a `kill`, or a process that a signal stopped). When no
   end says how the run ended, the state is `abandoned` if the runtime says that the agent's session
   is gone, else `exited`. A recorded end comes first; without one, the runtime scan or the exited
   worker process shows it.
8. Otherwise `unknown` when a launch is on record, else `planned`.

A launch is on record when the route has an attached subagent, worker name or worker process, an
end record, or a recorded agent event; "never started" means that there is none. For a route that a
close or the end of its session settled, only stored records count: `agr close`,
`agr plan --replaces` and the `SessionEnd` hook store a link that only the runtime scan shows.
Missing facts are not guessed. A recorded start counts as work only while the session that runs the
agent can still be alive: while the process that hosts it, as the start or else the session's plans
and attaches name it, runs, or while the runtime scan sees the agent run. A wrapped worker works
while its own process runs, whatever was recorded, an end of its route included. A recorded end does
stand against a worker record without a start token, which cannot tell its process apart. Once the
session is gone or the route is graded, a recorded start alone does not show that the agent runs:
only the runtime scan, or a start recorded after the grade, does; a correction of the grade
(`observe --amends`, attached usage) does not grade the run again. A correction may name an earlier
correction: the chain is applied in `howhard`'s order from the first grade, and its last correction
gives the grade, tokens, seconds and cost. A recorded end counts only for the run that it can end, not
for a later start of the same agent. An end record of the route that its own launch hook wrote for one
agent does not end the other agents of the route.
A graded route whose end was never recorded keeps its grade, `agr show` and the detail view say
`end not recorded`, and the states screen counts it apart. When an agent's events name no route, it
belongs to the route whose attach record names it (`subagent_id`), as long as only one route does:
that route follows the agent's `working`, `waiting`, and ended state, and the agent is not listed
outside agr. If two or more routes attach the same agent, neither takes its running or waiting state:
the agent stays in `unrouted_agents` while it works or waits, and an open route without agent events
keeps what its own records show. An agent's end counts for a route only when a stored record (an
agent event or an attach) names the route and that agent; a link that only the runtime scan shows
does not count. A howhard receipt or raw observation that `agr` did not plan has no state.

`agr list --json` also gives `state_counts`, the numbers of the states screen: `states` (every state,
zeros too), `end_not_recorded` (graded routes by grade), `contradictions` (by kind) and
`outside_agr` (`working` and `waiting`). The first three add up to the number of routes that `agr`
planned. Each entry of `unrouted_agents` and `waiting_unrouted_agents` has `state` `working` or
`waiting`.

### Running state: verified and model-reported counts

`routed_count` (routes still `routed` or `review`) is not a count of running agents: a native
route stays open until it is observed or closed. Every route therefore also carries a derived
running state, and snapshots (`agr list --json`, `agr tui`) count running agents separately:

- `run_state`:
  - `running`: continues on its own, also while a background task it started is still open.
  - `waiting`: stopped but resumable, and needs someone else to act: a message to the worker, or an
    observation or `agr close` for the route. The state says nothing about why the worker stopped,
    which no runtime reports. Only an open route (`routed` or `review`) is `waiting`, and only when
    runtime state shows that its native worker finished its turn and can still be messaged. Today that
    is Antigravity ({ref}`antigravity-native-agent-tracking`).
  - `ended`: cannot continue: killed, its owning process gone, or the route settled or stale, and
    in each case no wrapped worker of it still running. A Codex or Claude Code worker that finished
    its turn is also `ended`, because their runtime state does not show that it can be resumed
    ({ref}`why <codex-claude-not-waiting>`).
  - `planned`: no launch linked.
  - `unknown`.
- `run_evidence`: `deterministic` when the state comes from process identity or runtime-emitted
  host instrumentation (`agroute-agent-event-v1` records or adapter tracker scans of runtime state
  linked by `route_id` or by a single route's `subagent_id` attach); `model` when it rests only on
  model-performed steps (no launch recorded, a recorded `subagent_id` or worker name without agent
  events, an `ended` marker, or `agr close`), and `null` only when `run_state` is `unknown`. Linked
  agent events take precedence over `agr close`, and a wrapped worker that still runs over
  `agr close` and over a recorded end of the route.
- `run_source`: the source behind `run_state` (`process`, `hook:<event>[:<tool>]`,
  `state:<what was read>`, `agr close`, `agr attach`, or `hook`).
- `running_verified_count`: live wrapped (`agr exec`) workers, also those of a closed, graded or
  stale route or of a route with a recorded end, plus native agents whose latest event (by `at`,
  `ended` winning a tie) is `started`, including agents that no route links, while their session
  can still be alive ({ref}`agent-states`). A `started` later than an `ended` means the agent
  resumed and counts again. When a hook recorded the end of a route and no end of its agent, an agent
  that started before that end does not count either.
- `running_reported_count`: open routes whose running state is model-reported only.
- `waiting_count`: routes whose `run_state` is `waiting`. A waiting worker is never in a running count,
  and one that no route links is not in `waiting_count`.
- `running_verified`: on every route row, `true` when `running_verified_count` rests on that route:
  a live wrapped worker or a running native agent linked to it, whatever the route's status.
- `unrouted_agents`: the running native agents no route links (`host`, `agent_id`, `source`, `at`,
  `state`); `waiting_unrouted_agents` holds those that wait.

An agent's state is its event with the latest `at`; on equal `at`, `ended` wins. A repeated or
older record therefore never changes the state, and a `started` later than an `ended` means the
agent resumed (for example a message waking an idle worker). An Antigravity scan that confirms
a recorded kill without a runtime timestamp preserves the recorded kill time. Records without
a usable `at` sort oldest. `agr list` shows model-reported activity as `running?` and verified
activity as `running`. The route detail prints `run_state · verified|model-reported · via
<source>`. `agr list --state` also accepts `running` and `ended`, and `agr list` prints the running
and waiting counts and, when any agent started outside agr works or waits, one
`outside agr: W working · N waiting (agr list --json names them)` line below the table. The top line
of `agr tui` counts states of planned routes instead ({ref}`agent-states`): `working` also counts a
graded agent that works again, and agents started outside agr appear as their own two numbers when
present.

(codex-claude-not-waiting)=
**Why Codex and Claude Code workers are not shown as `waiting`.** Nothing `agroute` reads for these
hosts says whether a finished worker can be resumed:

- **Codex:** a worker whose latest turn is `completed` ends on that turn status alone. The writer lock
  (`thread-writer-locks/<id>.lock`) is not consulted for it: a held lock shows only that some Codex
  process holds the thread, which can be an idle daemon tab, not that the coordinator can message it.
- **Claude Code:** a worker ends on `finished: true` in its `meta.json` or on a task notification.
  Both record that the run ended; neither has a field for whether it can be resumed.

The hosts' own descriptions say more, which `agroute` neither reads nor tests. The `close_agent` tool
description in Codex says that completed agents remain open until closed. The Claude Code subagent
documentation says that a finished subagent can be resumed with `SendMessage`, except that some built-in
ones can finish without an ID to resume them with, and that one the user stopped refuses messages.

Their open routes stay `routed` with `run_state = ended` and read `finished` until they are graded.
A worker that is resumed anyway shows as `running` again.

(zero-ttl-process-liveness)=
### Zero-TTL conversation & process liveness (`owner_session`, `agr hook`, `agr attach`, `agr plan --replaces`)

`agroute` never imposes a wall-clock TTL on active route status, and treats `native` and
`cli` routes identically: a route stays `routed` / `review` across multi-step workflows for
hours or days until observed, closed, or ended with its owning conversation or process.
Staying open is not the same as running: see "Running state" above for `run_state` and the
verified and model-reported counts:

- **Consistent `owner_session` capture**: `agr plan` (and `agr close --switched-to`)
  automatically records `owner_session` (`{host, session_id}`) from `--session-id` /
  `AGROUTE_SESSION_ID`, `ANTIGRAVITY_CONVERSATION_ID`, `CODEX_THREAD_ID` /
  `CODEX_SESSION_ID`, or `CLAUDE_SESSION_ID`. Both `native` and `cli` routes share the
  coordinating conversation's lifecycle inside multi-day host daemons (`agy -c`, `codex
  app-server`, long-lived `claude` sessions).
- **Cross-host plugin lifecycle hooks (`hooks.json`, `hooks/hooks.json`, `agr hook`)**:
  `agr hook {session-start,post-tool,stop,session-end,subagent-start,subagent-stop} [--host {agy,claude,codex}]` reads
  hook JSON on `stdin` and always fails open (`{}`) on invalid payloads:
  - `session-start` writes `export AGROUTE_SESSION_ID=<session_id>` to `$CLAUDE_ENV_FILE`
    when set (always using `LF` line endings so Bash sourcing on Windows never keeps a trailing
    `\r`) so subsequent `Bash` commands (`agr plan`) inherit the Claude session ID.
    On Windows, `agr hook` also reconfigures `stdin` to UTF-8 (preserving Unicode paths even
    when `PYTHONUTF8=0`), deduplicates repository paths across drive-letter case, slash
    direction, and `\\?\` prefixes, recognizes `agr.exe`/`agr.cmd` invocations, and renders
    PowerShell Stop-reminder commands (`Push-Location -LiteralPath`, single-quoted literals with
    curly-quote/control escaping, and `; if ($LASTEXITCODE -eq 0) { ... }`). See
    {doc}`native-trackers-and-hooks`.
  - `post-tool` (`run_command|swarm|invoke_subagent|manage_subagents` in Antigravity,
    `Bash|Agent|spawn_agent|close_agent|TaskStop` in Claude Code / Codex) backfills `owner_session` strictly from new route IDs emitted in `agr plan` or
    `agr close --switched-to` outputs (never from `agr list`, `agr show`, or input arguments),
    links a `swarm` `action = "add"` worker when its result says `status = "added"` and a valid non-self `conversation_id` (or when no result field is present) to its route by route-ID token or, failing that,
    by the one open matching route (never the newest; a token that may not be used never falls back to another route; see {ref}`native-route-protocol`), links
    `spawn_agent` to a single token-matched or unique open Codex route via
    `ROUTE_ATTACH_FORMAT` (`subagent_id`), ends `close_agent` strictly by closed `agent_id`
    (or a single unlinked Codex candidate when no open or ended route is linked to that
    agent ID, never newest-wins; see {ref}`codex-native-subagents`), records
    non-close `agroute-route-ended-v1` events on `swarm` `action = "kill"`,
    `manage_subagents` `Action = "kill"` / `"kill_all"`, Codex `close_agent`, synchronous Claude `Agent`
    completion, or raw synchronous CLI worker completion, and attaches
    live background CLI `worker_process` identities (`{pid, start_token, boot_id}`) so
    `routed_count` tracks active workers and resumes cleanly across `codex exec resume` turns.
    Discovery binds only a live worker (matching agent and model) that is a descendant of the
    route's live `owner_process`; a worker from another session is never bound. With no known
    owner, or no descendant, nothing is bound and the hook records the synchronous
    `cli_exit` ended event as before. A route whose worker process runs is no candidate for a plain
    `claude -p`, `codex exec` or `agy -p` command: the hook neither binds the command's process to it
    nor ends it.
    On systems without `/proc` or Win32 process handles, start times stored by earlier versions have no time zone. A process with
    the same number that started within 14 hours of such a time counts as the recorded one, so its route
    can stay open; close it with `agr close`.
    On Windows, worker discovery, attach classification, and liveness checks use `OpenProcess`
    (`PROCESS_QUERY_LIMITED_INFORMATION`), `GetProcessTimes` (`CreationTime` in 100-ns `FILETIME`
    ticks), `WaitForSingleObject` / `GetExitCodeProcess`, `CreateToolhelp32Snapshot`
    (`PROCESSENTRY32W`), `QueryFullProcessImageNameW`, `NtQueryInformationProcess`
    (`ProcessCommandLineInformation`), and bias-adjusted kernel `BootTime` (`boot_id`) rather
    than POSIX `/proc` or `ps` (see {doc}`process-liveness`). Because Windows does not reparent
    orphaned processes and reuses exited parent PIDs, ancestry walks enforce parent
    chronology (`parent_creation_time <= child_creation_time`) and treat inaccessible or
    unproven identities conservatively (`None` / `False`).
    `invoke_subagent` binds its returned `conversationId` as `subagent_id` for targeted kills,
    on the route its `Prompt` token names or the one open matching route; a synchronous
    `Agent` completion or `close_agent` ends a route only when exactly one resolves.
    `agr exec` writes its own exact CLI lifecycle events; the command-string hook remains a
    fallback for direct worker CLI calls.
  - `stop` requires explicit `fullyIdle == true` on Antigravity (ignoring `protojson`-omitted
    `fullyIdle` when background subagents or tasks are still running). On Claude/Codex `Stop` with
    `stop_hook_active == true`, it returns `{}` immediately without opening any route store. When
    `fullyIdle == true` (or on Claude/Codex `Stop` with `stop_hook_active == false`) and unsettled
    routes exist for that conversation across any registered repository (queried via `route_index`
    without reading unrelated history or writing decision caches), `stop` nudges once
    (`{"decision": "continue", ...}` on Antigravity `NO_TOOL_CALL` with
    `not continuationActive` and `executionNum == 0`, `{"decision": "block", ...}` on
    Claude/Codex) so forgotten observations/closures complete cleanly. The reminder lists the
    open routes with whether each has a linked launch and the scoped
    `howhard observe` and `agr close` commands (see {ref}`native-route-protocol`). `stop` changes no
    route, whatever ended the turn (a repeated idle stop, `USER_CANCELED`, `ERROR` or a budget or
    invocation limit): the end of a turn is not the end of the conversation, and a coordinator may
    stop on purpose while a worker runs or waits. Its routes stay open and keep their reservations,
    which expire on their own (after five hours, or when a usage refresh replaces them).
  - `session-end` appends `agroute-route-stale-v1` events and releases unspent reservations
    for any open routes of `session_id` when a session exits or clears. It also records the end
    (`owner_gone`) of the session's native agents that still work or wait, also of those started
    outside agr. A hook names the process that hosts the session on a `started` record when the
    latest plan or attach of the session names no live one.
- **Automatic `owner_process` fallback**: `agr plan` also walks parent PIDs past transient
  shell/launcher wrappers (`sh -c`, `bash -c`, `uv`, Windows `cmd.exe /c`, `powershell.exe
  -Command`, `pwsh.exe -File`, `agr.exe`, `python -m agroute`, etc.) to record `{pid,
  start_token, boot_id}` for hard OS crashes or reboots (`--pid <PID>` overrides). Combined
  command options such as `bash -lc` and `cmd.exe /d /s /c` are transient; interactive
  shells, including `cmd.exe /k`, `pwsh.exe -NoExit`, and POSIX shells using `--rcfile` or
  `--init-file`, remain eligible owners. Windows path parsing handles backslashes, drive
  letters, `.exe`/`.cmd`/`.bat`/`.ps1` shims, and `node.exe ...\codex.js` workers
  case-insensitively, stopping at supervisor boundaries (`WindowsTerminal.exe`,
  `OpenConsole.exe`, `conhost.exe`, `explorer.exe`, `services.exe`, `sshd.exe`, `mintty.exe`,
  `tmux`, `systemd`, etc.). If
  no durable ancestor exists, an ancestor is inaccessible or recycled (`parent_creation_time
  > child_creation_time` on Windows), or the visible Linux process tree indicates a PID
  namespace rather than a host owner, automatic discovery leaves `owner_process` unset
  (see {doc}`process-liveness`). Namespace detection
  compares the caller’s PID with its `NSpid` values and checks visible PID 1 evidence, including
  known host init systems. A nested child viewed through host procfs can still use a visible
  host ancestor. Isolation is not always identifiable from procfs.
- **Explicit rebinding (`agr attach`)** works on open routes. The command
  `agr attach <route_id> [--pid <PID> | --owner-pid <PID>] [--worker-pid <PID>]
  [--session-id <ID>] [--host <AGENT>] [--json]` (`Router.attach_route`) appends one
  `agroute-route-attach-v1` event to `<state_root>/routes.sqlite3` and clears any prior
  `stale` marker.
  - `--worker-pid` binds `worker_process`, retains the existing coordinator identity, and
    clears any prior worker-ended marker. While the coordinator is alive, a worker exit
    makes the route `done` with `outcome = null`. It drops out of `routed_count` and still
    qualifies for the Stop reminder until observed or closed.
  - `--owner-pid` explicitly binds `owner_process`. An owner-only PID rebind clears the old
    worker PID and worker-ended marker. Pair `--worker-pid` with `--owner-pid` or `--pid` to
    bind both processes together.
  - On its own, `--pid` binds the worker if the PID is a recognized CLI worker invocation
    (`codex exec`, `claude -p`, or `agy -p`) or, for a CLI route, a distinct descendant of
    the current live owner. Otherwise it binds the owner.
    An explicit recognized CLI worker PID binds even outside the owner's process tree, because
    the operator named it; hook discovery never does.
  - `--session-id` binds `owner_session`. `--host` selects the session's host agent.
- **Non-terminal `stale` status**: when an unclosed, unobserved route receives an
  `agroute-route-stale-v1` event or its `owner_process` is no longer running, `route_status`
  becomes `"stale"`, except that a deterministically running native agent or a live,
  unended wrapped worker keeps the route open when only its owner process has exited. A
  verified native agent also keeps a route open after an older wrapped worker has exited,
  regardless of owner liveness; a native start newer than a route-ended event reopens it.
  A `waiting` native agent keeps a route open only while the owner process lives. It reopens a
  route that has a route-ended event only when the runtime's own timestamp shows that it stopped after
  that event: a scan time says when the agent was looked at, not that it ran again. A worker relaunched
  after a route-ended event whose row has no runtime timestamp therefore keeps its route open while it
  runs, and the route goes back to `done` when the worker stops. A waiting agent does not keep a route open
  after a wrapped worker that exited with no route-ended event, because that exit has no recorded
  time to compare with.
  Explicit stale events still apply. If a late `howhard` observation or `agr close` arrives afterward, the
  route still transitions to `done` / `switched` / `cancelled`.
- **Atomic supersession (`agr plan --replaces <route_id>`)**: when re-planning inside a
  running session after a launch failure or HTTP 429, `--replaces <route_id>`
  (`Router.plan(..., replaces=...)`) excludes the superseded route's in-flight reservation
  during replacement credit checks and atomically closes the old route as `switched`
  (`superseded_by = <new_route_id>`, `switched_from = <old_route_id>`) while releasing its
  reservation once the new plan succeeds. If the replacement plan is refused, the original
  route and its reservation remain unchanged.

(claude-native-subagents)=
### Claude Code native subagents (`Agent` tool)

Claude Code `Agent` subagents are tracked from runtime-emitted hooks and runtime-written
session state. The only model-written text they read is the route line in the first message of a
subagent (see the table below). Every signal becomes an `agroute-agent-event-v1` record
(`host = "claude"`, `agent_id`, `owner_session_id`, `event` = `started` or `ended`, `reason`
= `completed`, `killed`, `failed` or `owner_gone`, `source`, `at`, `route_id`, `model`) in
the owning repository's `<state_root>/routes.sqlite3`. An event with `route_id` goes to the
repository holding that route (checking the configured and `cwd` repositories first and opening
other registered repositories only when `route_id` is absent there); an event without
`route_id` goes to every registered store that already recorded `started` for `agent_id`, and a
`started` event for an agent that no store knows goes to the hook's configured or `cwd`
repository. Both lookups use `route_index` only (stored plan records, continuations included,
and indexed agent starts); they and the launch-model warning check run
no tracker scan, transcript read or howhard join, so the lookup fits within the hook timeout.
Events are idempotent and carry the time the host state changed in `at`. Agent event records
are never loaded as planned routes. The `Agent` hook no longer ends the newest
route that matches the requested model; routes are linked only through the optional
`agroute-route: route-<12 hex>` token in the launch prompt (`route_id`, a linking aid that
counting never requires).

| Signal | Documented | Event |
| --- | --- | --- |
| `PostToolUse` `Agent`: `tool_response.status` `async_launched` or `completed`, `agentId`, `resolvedModel` | Yes | `started` (`hook:PostToolUse:Agent`), plus `ended`/`completed` for `completed`. `model` is `resolvedModel`. |
| `SubagentStart`: `agent_id`, `agent_type` | Yes | `started` (`hook:SubagentStart`) |
| `SubagentStop`: `agent_id`, `agent_type` | Yes | `ended`/`completed` (`hook:SubagentStop`) for an agent seen launched. |
| `PostToolUse` `TaskStop`: `tool_input.task_id` | Yes (hook); that the task id equals the subagent `agentId` is observed, not documented | `ended`/`killed` (`hook:PostToolUse:TaskStop`) for an agent seen launched. |
| `SubagentStop` for internal side agents (empty `agent_type`) | Yes | Ignored. |
| `SubagentStop` after `TaskStop` | Not documented | Not relied on; `TaskStop` ends the agent. |
| `<projects>/<project>/<session>/subagents/agent-<id>.meta.json` with `toolUseId`, `model`, `finished` | No (measured on Claude Code 2.1.340) | Read by `scan`: `finished: true` is `ended`/`completed` (`state:subagent-meta`, stamped with the file's modified time). |
| First `user` record of `<projects>/<project>/<session>/subagents/agent-<id>.jsonl` (read once per file identity, up to 1 MB) | No (same) | Read by `scan`: links the agent when it names one unquoted `agroute-route: route-<12 hex>` token, the route is known, and its owner session matches. A hook record that names a route takes precedence. |
| The runtime's task-notification record in the parent transcript `<session>.jsonl`, written either as a `user` record (dequeued between turns) with string content, or as an `attachment` record (`attachment.type = "queued_command"`, `commandMode = "task-notification"`, text in `prompt`, absorbed mid-turn), both with `origin = {kind: "task-notification", producer: "session-task"}`; the text holds `<task-id>`, `<tool-use-id>` and `<status>` | No (same) | Read by `scan`: `completed`, `killed` or `failed` ends the agent at the record `timestamp` (`state:task-notification`). Only the envelope header before `<summary>` or `<result>` is parsed, because `<result>` is the subagent's own output. The same text in assistant messages, tool results, queue echoes or other records is ignored. |
| Open handle on `<tasks_root>/<project>/<session>/tasks` (default `$TMPDIR/claude-<uid>`) per live `claude` process, read through `/proc/<pid>/fd` | No (same) | Read by `scan`: a session no live `claude` process holds ends its agents with `ended`/`owner_gone` (`process`). When a live process holds the session, an agent whose newest runtime file (`agent-<id>.meta.json` or `agent-<id>.jsonl` in the same `subagents` directory) was written before that process started also ends with `owner_gone`. A subagent cannot outlive the process that started it, and a killed process records no end. A subagent the live process started or resumed has a newer file and stays running. With several holders, the earliest start counts. |

**The model a launch reports.** A Claude route planned for one version can be launched as
another, because the alias decides. When the agent linked to a native Claude route reports a
model (`resolvedModel`, stored on its agent event), the route shows it as `actual_model` next
to the planned `model`, which never changes; `model_mismatch` is `true` when both ids have a
{ref}`recognized version <claude-model-versions>` and the family or version differs. A launch that
reports the planned version, an alias, an unrecognized id or nothing leaves `model_mismatch`
`false` and everything else as before; `actual_model` is `null` when nothing was reported, as
for every route stored by an earlier release. Both fields are derived when the route is read, in
`agr list --json`, `agr show --json` and the snapshot. On a mismatch:

- the `PostToolUse` hook answers with a `hookSpecificOutput.additionalContext` warning naming
  the route, the planned and the launched model;
- the route gains a `feedback` object (`agr show --json`, `agr list --json`, the snapshot) that
  replaces the plan's: `mode = "raw_native"`, `decision_id = null`, `unexecuted_decision_id`,
  the launched `<agent>/<model>` and the `howhard observe ... --native` and
  `agr close ROUTE_ID --obs` templates. Other routes have no `feedback` field, as before, and
  follow the plan's;
- `agr show` prints `Launched model` (for every route), a `Warning:` line and those commands,
  and the `agr tui` detail pane adds `launched as <model> (not as planned)` to the target;
- the Stop reminder marks the route `launched as <model>, not the planned model` and gives the
  raw native command for the launched model instead of the matched-receipt one.

The plan's receipt describes the planned model, so it should stay unscored. agroute cannot stop
`howhard observe DECISION_ID` from being recorded anyway, so a mismatched route whose outcome
comes from that receipt is flagged instead of shown as a normal result: `outcome_source` is
`mismatched_receipt` (not `matched_receipt`) in `agr show --json`, `agr list --json` and the
snapshot; `agr list` and the `agr tui` table show the outcome with a `!` (`clean!`), and
`agr list` explains the mark; `agr show` and the detail pane say that the outcome scores the
planned model, which did not run. To correct it, record the raw native feedback that
`feedback` gives and link it with `agr close ROUTE_ID --obs EXECUTION_ID`: the route then shows
that observation with `outcome_source = "linked_raw"`. The receipt's observation stays in
`howhard`; agroute does not remove it, and the route's reservation is released as usual.
Quota calibration counts the run once: while every route planned from that decision is linked
to another observation, the receipt's observation is left out, and its measured credit is used
only when the linked observation (and, with several routes, the first of them) carries none. A
route of the same decision that has no link is a run of its own, so the receipt still counts.

The route learns the model when the `PostToolUse` `Agent` hook runs: at launch for a background
agent, and only when the agent returns for a foreground one, whose route ends in the same hook
call whatever model it reports. Without that hook the report is not linked to the route. The
hook reads only a launch that returned `async_launched` or `completed`: a foreground launch that
fails or is interrupted reports no model to it, so that route keeps `actual_model = null` and
is not compared.
Codex and Antigravity routes are not compared and keep `actual_model = null`.

`SubagentStop`, `TaskStop` and `SubagentStart` carry no route token, so their event goes to each candidate repository whose store recorded `started` for that agent id (checked via `route_index` rather than reading all stored events). Only when no store knows the agent does a `started` with no route token go to the hook's configured repository and to the one resolved from `cwd`, which can be two stores when they differ. Hooks ignore `SubagentStop` and `TaskStop` for agent ids never seen launched in the store and
ignore `SubagentStop` with an empty `agent_type`. A Claude subagent seen by several of these
signals counts once. Earlier releases stored `hook:SubagentStart` and `hook:SubagentStop` records
with `host = "agy"`; reading the route store treats those as `host = "claude"`, so the Claude
tracker scan of their owner session can supply a missing end. Antigravity never emits these two
sources. A killed agent never gets `finished` in its
`meta.json`; its end comes from `TaskStop` or the task notification.

`ClaudeAdapter.native_agent_tracker(*, projects_dir=None, tasks_root=None, proc_root=None,
state_root=None)` returns a `ClaudeNativeTracker`; `scan(owner_sessions)` takes session ids (or
`{host, session_id}` mappings) and returns the events above for those sessions' subagents. Paths
default to `${CLAUDE_CONFIG_DIR:-~/.claude}/projects` and `${TMPDIR:-/tmp}/claude-<uid>` on
POSIX (or `%CLAUDE_CODE_TMPDIR%\claude` / `%TEMP%\claude` on Windows, where `/proc/<pid>/fd`
handle inspection is unavailable and active subagents remain `started` rather than emitting
a false `owner_gone`; see {doc}`native-trackers-and-hooks`).
A transcript can reach gigabytes, so `scan` reads each parent transcript one record at a time
(memory follows the largest record, not the file) and resumes from an offset kept with the
notifications found so far. Each transcript has its own file,
`<state_root>/claude-native-tracker/<hash of the transcript path>.json`, so concurrent calls do not
drop each other's offsets. The file also keeps a digest of the last 4 KiB read before the offset.
Before resuming, `scan` reads those bytes and compares them with the digest. If they differ, or the
transcript ends before the offset, the transcript was rewritten, replaced or shortened. `scan` then
drops the saved state and reads from the start. The check reads at most 4 KiB, so an unchanged or
appended transcript still resumes without a whole-file read. A rewrite that leaves those 4 KiB as
they were is not noticed. The offset and its digest are also saved every 256 MiB during a long read,
so a hook stopped by its timeout resumes from there. A save replaces the file in one step and is not
flushed to disk, so it costs a refresh or a hook no disk wait; a state file lost or cut short by a
power failure is not a recognized state, and its transcript is read from the start. `state_root` defaults to
`${AGROUTE_SPOOL_DIR:-${XDG_DATA_HOME:-~/.local/share}/agroute}`, shared by every repository on the
machine, or to `AGROUTE_STATE_DIR` when only that is set; with `AGROUTE_DISABLE_SPOOL` nothing is
kept and each call reads from the start. When `scan` creates a state file, it first removes the
state files of deleted transcripts, and temporary files more than a day old that a killed save left
behind. `scan` consumes complete lines only. `started` events carry
the `meta.json` modified time, so a later scan cannot supersede an earlier `ended`; `owner_gone`
for a session no process holds carries the scan time because the runtime gives none, and for an
agent written before the live process started it carries that process's start time. The start time
is the process's start ticks in `/proc/<pid>/stat` added to the boot time in `/proc/stat`. Unrecognized state yields no event for
that agent: a `meta.json` without a string `toolUseId` (or with a non-boolean `finished`), an
unknown notification status, or a notification outside the runtime's own record. An unreadable
`/proc` (missing, or no permission on its root or a `claude` process's `fd`) gives no
`owner_gone`. Neither does a start time that cannot be read (no boot time, or no tick rate):
the agent stays running. The tracker does not check which `agr` version wrote the state; it checks the
shapes it reads.

(native-route-protocol)=
### Native route protocol: the model-based fallback

A native agent (an `Agent`, `spawn_agent`, `invoke_subagent` or `swarm` launch inside the
coordinating session) is not an `agr exec` process, so `agroute` cannot watch it start or
end. Wherever a host provides deterministic signals (runtime hook events or runtime-written
state), its agents are tracked from those, and their routes show
`run_evidence = deterministic`. For every route that no such signal covers, tracking rests on
steps the model performs. This section is the contract for those steps and for how they fail.

Which steps are which:

| Step | Performed by | Evidence |
| --- | --- | --- |
| Run `agr plan` and read the plan | Model | The route record exists, so `run_state` is at least `planned`. |
| Copy `invocation.parameters` into the host's launch tool unchanged | Model | None: a copied call is indistinguishable from a retyped one. |
| Record the owner session on the route | Deterministic: `agr plan` reads the host session variables, and the `post-tool` hook backfills it from the `agr plan` output | Process or hook. |
| Link a launch to its route | The `post-tool` hook matches deterministically, but its input is model-written: a token the model copied into the launch, or the launch's own tool and model. A link by token is only as good as the copied token, so it is model-reported | `run_evidence = model`. A launch that is not linked leaves `run_state = planned`. |
| Record `howhard observe` or `agr close` | Model | `run_evidence = model`. |
| End of a native agent | Deterministic where the host reports it; otherwise the model, through the observation or close | `run_evidence = model` until then. |

**Launch calls.** The plan's `invocation.parameters` is a call the host tool accepts: the
Claude `Agent` `model` is one of `opus`, `sonnet`, `haiku` or `fable` (the route keeps the full
resolved id), and every native invocation carries the route token described under
{ref}`plan resolution <plan-route-token>`. The coordinator copies `parameters` as given and,
when `route_token_embedded` is `false`, ends its prompt with the `route_token` line.

(plan-route-token)=
**The route token** is `agroute-route: route-<12 hex>`, one line at the end of the prompt (an
Antigravity `swarm` worker is named with the route ID instead). Hooks read it from the launch
tool input. It is a linking aid: counting never requires it, and a launch without it is still
counted wherever a host tracker sees it. Several different tokens in one launch input
contradict each other and name no route.

**Linking a launch to a route** (`agroute.hooks.link_native_launch(config, payload, *, host,
tool, model=None, launch_input=None, session_id=None, include_linked=False)`, returning a
`LaunchLink` with `route_id`, `method`, `candidates`, `state_root` and `capture_root`). The
`post-tool` hook calls it; it only reads the route store via `route_index` (looking up only the
named route and checking the hook's own repositories first when a single route token is given,
and reading only matching open routes for `session_id` otherwise, skipping tracker scans unless
an `ended` record or dead owner/worker process could reopen the route). No host tracker calls it yet: trackers
that read runtime state arrive with the per-host tracking work (#197 for Claude Code, #198 for
Codex and #199 for Antigravity).

1. **By token.** When the launch input names exactly one route, the launch links to it if it is
   open, native on `host`, planned for the same launch tool, and owned by `session_id` (when the
   hook knows no session, only a route that no session owns). `method = "token"`. The matching
   is deterministic, but the token is text the model copied into the launch, so the link is
   model-reported: a token copied from another open route in the same session links to that
   route. A token naming no such route links nothing and does not fall back to step 2.
2. **Else only when exactly one open route matches.** The same owner session, the same
   launch tool, the same model after `AgentAdapter.normalize_model` (so `opus` equals
   `claude-opus-5-5`; a launch that reports no model matches any), and no launch linked to it
   yet (a route with an agent event, a bound subagent or a bound worker name is linked).
   `method = "unique"`.
3. **Never by recency.** When several routes match, `method = "ambiguous"`, `route_id` stays
   `None` and `candidates` lists them; nothing is linked or ended. No match is
   `method = "none"`.

The `post-tool` hook uses it to bind an `invoke_subagent` child, a `swarm` worker name, or a
`spawn_agent` child (`subagent_id`) to their routes, and to end the route a synchronous `Agent`
(Claude Code) call finished (`close_agent` matches by linked `subagent_id` first, then token or
a single unlinked Codex candidate; see {ref}`codex-native-subagents`). A hook that cannot
resolve one route changes nothing.

A synchronous `Agent` call is its own launch and completion, so the hook cannot require an
earlier linked launch. Without a token it ends a route only when the call reports a model and
exactly one open route in the session has that model and launch tool; a call that reports no
model leaves every route open. Even then an unrelated synchronous `Agent` of the same model
ends a planned route that was never launched, so such an end is model-reported. A background `Agent` launch (`run_in_background` or
`tool_response.status == "async_launched"`) is never ended by the hook: it returns before
the agent runs, and tracking it uses the Claude Code tracker. Its route stays open until
the agent finishes and an outcome is recorded. Wrong `completed` records from a launch
without a route token cannot be filtered without guessing by session and timestamp, so
only records linked by `route_id` are filtered.

**Stop reconciliation.** `agr hook stop` (a `block` on Claude Code and Codex when
`stop_hook_active` is false, a `continue` on Antigravity when idle) lists unsettled routes
whose workers are no longer running or whose liveness is unknown. It skips a worker when
the recorded PID is live and both identities have start tokens that agree under the process
liveness rules. These rules accept a legacy local-time `ps` token when it could represent
the current UTC start time. A missing identity or start token, a recycled PID, a
model-reported launch, or a probe that fails or exceeds the hook's wait budget leaves
the route eligible for the reminder. The header and overflow count cover only eligible
routes, with at most eight shown. An empty list produces the usual empty hook response.
Each entry identifies an `agr exec` worker or the native launch link status
and gives a `finished` command to record the outcome in the owning project.
For a receipt-matched route, fill in `howhard observe DECISION_ID <clean|loud|silent|interrupted>
--id <EXECUTION_ID> --json`. Host-affinity overrides, continuations and a Claude route whose
{ref}`launch reported another version <claude-native-subagents>` use the actual
model and effort with `howhard observe <TASK> … --native`, then link the execution
with `agr close ROUTE --obs <EXECUTION_ID>`. For abandoned or never-launched work,
use the printed `agr close ROUTE --status cancelled`. Each command changes to the owning
project, and each close selects the owning route store, so either path works from another checkout.

Failure modes and how they show (`agr list`, `agr tui`, snapshots):

| Failure | What it looks like | What to do |
| --- | --- | --- |
| The model plans but never launches | `run_state = planned`, `run_evidence = model`; the Stop reminder says `no linked launch` | `agr close ROUTE_ID --status cancelled` |
| The agent runs in the background (`run_in_background` or `async_launched`) | The hook records `started` and never `ended`; the route stays open until an outcome is recorded. Without a hook record the route stays `planned`. | `howhard observe` or `agr close` when it finishes |
| The token was copied from another open route | The launch links to that other route, not the planned one | Launch once per route, with that route's own call |
| The launch call was retyped, so the token is gone, and several routes match | The route stays unlinked (`planned`); the launch is not counted against any route | Launch once per route with the plan's call unchanged; close the stray route |
| The launch used a different model than planned | No match by model; the route stays `planned` | Re-plan (`agr plan --replaces ROUTE_ID`) or close the route with `--status cancelled` |
| The token names a route that is closed or another session's | Nothing links; no guess is made | Plan a fresh route for the launch |
| The agent finished but the coordinator never records it | `run_evidence = model`: the route stays open and counts only as model-reported, never as verified running | `howhard observe` or `agr close` |
| The coordinator's session ends first (`session-end`, or its owning process exits) | The route turns `stale`. The end or cancellation of a turn does not do this | A late `howhard observe` or `agr close` still settles it |
| The host rejects the native call (slot limit or HTTP 429) | The route stays `planned` | Use `fallback.argv`, or re-plan with `--replaces`, as the skill describes |

A route resting on these steps is reported as model-reported; displays never present it as
verified.

Coordinators must: copy the plan's `invocation.parameters` unchanged (and the `route_token`
line when `route_token_embedded` is `false`); launch exactly one agent per route; and record
`howhard observe` or `agr close` for every route, including abandoned (`--status cancelled`) and
switched (`--switched-to`) ones. When a `--switched-to` continuation launches a fresh worker,
invoke its returned `continuation_invocation` (also stored as the route's `invocation`),
writing its prompt and ending it with `continuation_invocation.route_token` when
`route_token_embedded` is `false` (for Antigravity `swarm`, `continuation_invocation` carries
`action = "add"` and `name = continuation_route_id`: kill the first worker under the original
`ROUTE_ID`, supply `brief`, and later call `action = "kill"` on `continuation_route_id`). When
instead switching an existing waiting or stopped Antigravity `swarm` worker in place to keep its
conversation, do not invoke `continuation_invocation`'s `action = "add"`; call `swarm`
`action = "model"` on the original worker `name` (`ROUTE_ID`), later call `action = "kill"` on
that original `ROUTE_ID`, and still close `continuation_route_id` with its measured usage.

(antigravity-native-agent-tracking)=
### Antigravity native agent tracking

Antigravity writes deterministic runtime state for its native subagents, so `agroute` tracks
`invoke_subagent` children and `swarm` workers from that state and from runtime hook events.
It never relies on model-authored text for this. Both sources emit `agroute-agent-event-v1`
records (`host = "agy"`, `agent_id` = the child's conversation ID, `owner_session_id` = the
launching conversation).

**Runtime state read.** `AgyAdapter.native_agent_tracker()` returns an `AgyNativeTracker`
that reads the Antigravity CLI state directory (`$AGROUTE_AGY_STATE_DIR`, default
`~/.gemini/antigravity-cli`) read-only. It never takes a lock or writes a file:

| Source | What it gives |
| --- | --- |
| `conversation_summaries.db` (`conversation_summaries` table) | per conversation: `status` (`CASCADE_RUN_STATUS_RUNNING` / `_IDLE`), `not_fully_idle`, `killed`, `parent_conversation_id`, `last_modified_time` |
| `brain/<parent>/.system_generated/subagents/<child>.json` | `state`: `SUBAGENT_STATE_ALIVE` (not killed) or `SUBAGENT_STATE_KILLED`, for `invoke_subagent` children and swarm workers |
| `brain/<coordinator>/.system_generated/swarm/members.json` | swarm roster name → `conversation_id`, `phase`, `killed`, `applied_model` |
| `presence/<root conversation>.lock` | `flock`ed by the live `agy` process that owns the conversation tree and released when it exits. It is inspected read-only through `/proc/locks` and, when needed, per-process `fd` and `fdinfo` entries. |
| `brain/<child>/.system_generated/logs/transcript.jsonl` | the launch prompt and model, plus runtime background-task starts and notifications for fully idle rows |

`scan(owner_sessions)` considers children named by matching summary rows, `subagents/` files,
or the swarm roster. A killed roster entry can establish a child's end when its summary row
is absent. If the summary database is missing, unreadable, or has an unrecognized schema,
the scan returns before reading the roster.

| Child state | Event | `reason` | `source` |
| --- | --- | --- | --- |
| roster `phase = KILLED` / `killed` | `ended` | `killed` | `state:swarm-members` |
| row `killed = 1` | `ended` | `killed` | `state:conversation_summaries` |
| subagent `SUBAGENT_STATE_KILLED` with an otherwise active row | `ended` | `killed` | `state:subagents` |
| row `IDLE` with `not_fully_idle = 0`, `killed = 0`, and no uncompleted runtime background task (finished, or an unkilled swarm worker parked after its turn) | `ended`, with `resumable: true` when the root's presence lock is held and the subagent file does not say killed | `completed` | `state:conversation_summaries` |
| active row with `killed = 0`, while the root's presence lock is held | `started` | — | `state:conversation_summaries` |
| the same, but no process holds the root's presence lock | `ended` | `owner_gone` | `state:presence-lock` |
| no row and no killed roster entry, an unrecognized `status` without a roster or DB kill, an unreadable or oversized task transcript for a fully idle row, or lock ownership cannot be verified for an otherwise-active row | none (state `unknown`) | | |

Summary values for the conversation ID, status, parent ID, and timestamp must be SQLite
`TEXT`. The tracker skips rows with malformed conversation IDs and treats non-`TEXT`
statuses, parent IDs, and timestamps as absent.

The scan resolves evidence in this order: a killed swarm roster member, a DB row with `killed = 1`,
`SUBAGENT_STATE_KILLED` when the DB row is active, an `IDLE` completion, then active-row liveness.
The subagent file alone does not establish a kill when the row is missing or has an unrecognized
status. An active row is `RUNNING`, `IDLE` with `not_fully_idle = 1`, or `IDLE` with
`not_fully_idle = 0` and an uncompleted background task in the child's transcript. For the last
case the tracker matches runtime `GENERIC` / `RUNNING` tool-execution steps to subsequent
`SYSTEM` / `SYSTEM_MESSAGE` task notifications. It reads the task sender from the first runtime
`[Message]` header before `content=`, and checks termination or progress markers only in the
message body. Text in another sender's message cannot close the task by quoting a task sender.
A termination or cancellation closes the task; a progress notification does not. A one-shot
`Timer:` also ends when its firing message arrives, but a recurring task remains active after a
notification. Model responses and user text do not create or close tasks. The task scan ignores
malformed JSON lines and symlinks and examines at most 16 MiB per transcript, plus one byte to detect
truncation; a transcript exceeding that limit or an unreadable transcript leaves the fully idle
row unknown. A missing transcript or an ignored symlink supplies no background-task evidence.

A message can wake a `completed` child while the process that owns its root conversation lives, so
that event carries `resumable: true` and its open route is `waiting`. When the lock is not held, or
its ownership cannot be verified, the field is absent and the route is `ended`. Only a scan sets
`resumable`; it is never stored, because it holds only while the owner lives.

`at` is the row's `last_modified_time`, which the runtime writes. A swarm worker that a later
message wakes therefore reports a newer `started`. The event reducer keeps the record with the latest `at`, and `ended` wins equal-time
ties. Antigravity leaves some rows, `RUNNING` ones included, at Go's zero time
(`0001-01-01 00:00:00`). That value is not a real timestamp, so rows without a usable timestamp
normally report the scan time. A kill observed this way keeps the recorded kill time if the
child's latest persisted event already ended it as killed. With no prior kill, or after a
strictly later start, the scan reports the kill at scan time. A recorded kill also stands against an
unkilled completion that has only the scan time, so such a worker is not `resumable`. A kill with a newer runtime
timestamp uses that timestamp. If an `IDLE` completion has no usable timestamp and its subagent
file says `SUBAGENT_STATE_KILLED`, the scan emits no completion event: using the later scan time
could otherwise replace an explicit kill hook under the latest-`at` rule.

Antigravity and Codex inspect locks read-only on POSIX. On Windows, neither provider's lock
byte range, sharing flags, nor unlink-on-exit behavior has been validated on a live Windows
host and Win32 exposes no public read-only lock table, so lock ownership stays `unknown`
(`None`, never emitting a false `owner_gone` even when the lock file is absent) while explicit
kill, completion, and archive evidence continues to report deterministically. See
{doc}`native-trackers-and-hooks`. On POSIX, a missing lock file establishes that the
owner is gone. A lock found in `/proc/locks` is held. An unreadable, truncated, or oversized
(over 4 MiB) snapshot leaves ownership unknown. If a lock is absent from a single atomic
read, it is unheld. A multi-chunk read can skip entries during lock churn, so both trackers
first check live same-UID processes' regular-file descriptors and `fdinfo`, including files
on shared memory.

If some descriptors are inaccessible or no process could be inspected, the trackers share
up to 20 live `/proc/locks` re-reads per snapshot. The first four are immediate. Each later
attempt waits 2 ms. A lock seen in any pass counts as held. An atomic read or two identical
consecutive reads can confirm absence. When the earlier read has multiple chunks and every
nonfinal chunk ends on a line boundary, the next read can also confirm absence by preserving
every entry seen before the final chunk. The comparison ignores line numbers and requires
each such entry to occur at least as often as in the entire earlier read. Changes confined
to unrelated final-chunk entries therefore need not delay a release.

If no pair stabilizes or a re-read fails or is truncated, unseen locks remain unknown. This fallback
never resolves a multi-chunk miss for a foreign-owned file, a static locks listing, or a
known open lock descriptor with missing or unreadable `fdinfo`. Explicit kill evidence
still takes precedence over unknown lock ownership.

Nested children resolve liveness through their root conversation, because only root
conversations hold presence locks. The database alone cannot show that the owner has exited:
in a live probe, a child row kept `not_fully_idle` set for about 100 s after its owning
process exited. `route_id` comes from an `agroute-route: route-<12 hex>` token in the
child's launch prompt, or from a route ID embedded in the swarm roster name; otherwise it is
`null`. When resolving events for an agent, a refusal (`route_refused`) stops only scan links
(`route_source = "agy"`), never a route link recorded by a hook; when no hook decided (no hook
event, or a multi-child call), a scan link is rejected only when the route's owner session is
known and differs from the agent's session (an unknown owner stays allowed).

**Hook events.** `agr hook post-tool --host agy` appends the same records as they happen.
The hook reads the documented `result` field, and `toolResult` or `tool_response` from older versions.
The `source` is `hook:PostToolUse:<tool>` and `at` is the hook time:

- `invoke_subagent` → `started` for each returned child `conversationId`. If the call
  launched exactly one child, the record and the route link (`subagent_id`) share one launch
  decision (`link_native_launch`: the open route of the same session and tool named by the token,
  or the one open matching route, else `null`); if the launch input named one or more routes
  that `link_native_launch` refused, `started` records those route IDs in `route_refused`
  (only then; untokenized or multi-child calls omit `route_refused`). If several children launch
  in one call, the hook writes `started` with `route_id = null` and no route link.
- `swarm` `action = "add"` with result `status = "added"` and a valid non-self
  `conversation_id` → `started` for the result's `conversation_id` using the result's `model`,
  and both the record and the route link (`worker_name`) take `route_id` from the same launch
  decision (`link_native_launch`), recording refused named tokens in `route_refused` when
  disallowed. When a present result does not say `status = "added"` (including an empty result),
  or has an invalid or self `conversation_id`, nothing is linked or recorded; when no result
  field is present, the hook keeps attaching `worker_name` alone.
- `swarm` `action = "kill"` → `ended` / `killed` for the named worker without a `route_id` on the
  agent event (a recorded `started` event already carries any route link). The worker's
  conversation is resolved from the coordinator's `swarm/members.json`. Only a launched route
  (one with an attached `worker_name` or linked worker agent, never a planned route whose name
  was only in the plan) gets an `agroute-route-ended-v1` record.
- `manage_subagents` `Action = "kill"` → `ended` / `killed` for each listed ID. `"kill_all"`
  does the same for each child in the conversation's `subagents/` directory whose
  `conversation_summaries.db` row belongs to that conversation and shows it is still working
  (`killed = 0` and either `RUNNING`, `IDLE` with `not_fully_idle = 1`, or `IDLE` with an
  uncompleted runtime background task). For rows with
  `killed = 1`, the hook records a kill at hook time unless the latest recorded event in that
  store already ended the child as `killed`. A later runtime `started` event makes the child
  eligible again. A swarm member already marked `killed` / `phase = KILLED` is excluded because the
  roster already records its end. The DB must be readable and have the expected schema.
  Absent rows, finished rows with `killed = 0`, and unrecognized statuses with no killed flag
  produce no hook event. Both `kill` and `kill_all` end launched `invoke_subagent` routes linked
  to the killing session's agents (including routes with no `owner_session`, never another
  session's route or a planned unlaunched route).

Both `invoke_subagent` and `swarm` `add` launch hooks report the initial start of a new
conversation and never revive an agent whose end was already recorded or seen by a runtime scan
(a real new launch or a runtime wake-up still counts as work). Failed tool calls and malformed IDs
record nothing. Records go to the linked route's store when matched (for kills as well as starts),
else to the stores that hold routes owned by the conversation, or to the configured store when
there are none. Agent
events never become routes. Hooks fire inside child conversations with the child's own
`conversationId`. The tracker does not depend on Stop hooks for children, because no Stop
hook for a child was observed directly.

(codex-native-subagents)=
### Codex native subagents (`spawn_agent`)

Codex writes deterministic, zero-TTL runtime state for its spawned subagent threads, so `agroute`
tracks `spawn_agent` children and nested descendants directly from that state without relying on
model-authored text. `CodexAdapter.native_agent_tracker(state_dir=None, *, proc_root=None)` returns
a `CodexNativeTracker` (`agroute.native_codex`) that emits `agroute-agent-event-v1` records
(`host = "codex"`, `agent_id` = child thread ID, `owner_session_id` = parent thread ID,
`model` = `threads.model`).

**Runtime state read.** `CodexNativeTracker` resolves its state directory from explicit `state_dir`,
else `$AGROUTE_CODEX_STATE_DIR`, else `$CODEX_HOME`, else `~/.codex`. It opens SQLite databases
without mutating database or `-wal` files, without copying multi-gigabyte databases into `/tmp`, and
without creating new sidecars in steady-state reads:

- **Clean closed databases** (no active `-wal` or `-journal` sidecar): opened directly with
  `?mode=ro&immutable=1` and pre/post file, inode, size, and SQLite header fingerprint verification
  (retrying up to three attempts on concurrent writes and working in `0o555` directories without
  creating `-wal` or `-shm`).
- **Live WAL databases** (active `-wal` > 0 bytes, no active `-journal`, and an existing regular
  `-shm` file): opened directly in place with `?mode=ro` and `PRAGMA query_only = ON` without
  copying files or mutating the main DB or `-wal` (using SQLite's read-only shared lock fallback
  when all files are `0o444` inside a `0o555` directory). If a live WAL writer checkpoints, closes,
  and unlinks `-wal`/`-shm` in the microsecond window between `_sqlite_state_fingerprint()` and the
  first query statement, SQLite's Unix VFS raises `sqlite3.OperationalError` (triggering the
  bounded retry to `?mode=ro&immutable=1`) when sidecar creation is denied (for instance, in a
  `0o555` directory) or on transient lock/I/O contention; in a writable directory, SQLite's Unix
  VFS may recreate an empty `0`-byte `-wal` and `-shm` before subsequent scans reclassify the
  `0`-byte `-wal` as cleanly closed (`?mode=ro&immutable=1`).
- **Rare unrecovered `-wal` without `-shm` or active rollback `-journal`**: copied into an ephemeral
  temporary directory with pre/post fingerprint verification only when both the database and active
  sidecars are within a 16 MiB cap (`_MAX_SQLITE_SNAPSHOT_COPY_BYTES`); oversized rollback journals
  open directly with `?mode=ro` + `PRAGMA query_only = ON`, and oversized unrecovered `-wal` without
  `-shm` fails closed to unknown (`None`) rather than creating `-shm` or copying gigabytes into `/tmp`.

It discovers matching descendants from `state_<N>.sqlite` before opening `thread_history_<N>.sqlite`
(returning immediately with zero history-DB opens when no descendants match), queries `thread_turns`
filtered to `WHERE thread_id IN (...)` in batches of at most 500 IDs, validates required columns
before querying, refuses symlinks, malformed thread IDs, and rollout paths outside the state
directory, and never creates or unlinks files in the Codex directory directly (outside the narrow
writable-directory WAL-close race where SQLite's Unix VFS may recreate an empty `0`-byte `-wal` and
`-shm` as noted above):

| Source | What it gives |
| --- | --- |
| `state_<N>.sqlite` (`threads` table, highest numeric `<N>`) | every spawned child thread (`id`, `rollout_path`, `source` JSON with `subagent.thread_spawn.parent_thread_id` and `agent_path`, `agent_path`, `cwd`, `model`, `archived`, `created_at`, `updated_at`), excluding non-spawned side-agents (`{"subagent": {"other": "guardian"}}`), plus canonical per-child `cwd` repository scoping |
| `thread_history_<N>.sqlite` (`thread_turns` table, highest numeric `<N>`, queried by matching descendant `thread_id`s in batches of up to 500 and ordered by `rollout_ordinal` / `rowid`) | per-turn lifecycle `status` (`inProgress`, `completed`, `interrupted`, `failed`), `started_at`, and `completed_at` |
| Child `rollout_path` JSONL (`session_meta` + runtime `event_msg` records, read within strict head/tail and per-line byte bounds) | initial launch prompt (`agroute-route: route-<12 hex>` when plaintext, skipping up to 1 MiB of forked parent history before `subagent_history_start_ordinal` within a 512 KiB launch head and 256 KiB per-line cap; any unread/oversized record closes the launch window), plus turn lifecycle fallback (`task_started`, `task_complete`, `turn_aborted`) from a bounded 1 MiB tail window when `thread_history_*.sqlite` is absent or has no row for the child (requiring line 0 to be a readable, non-oversized `session_meta` object with a mapping `payload` and non-negative integer `subagent_history_start_ordinal` when set, refusing fallback if `subagent_history_start_ordinal` cannot be reached within budget, and invalidating prior lifecycle evidence across any unread/oversized record until a subsequent readable lifecycle record re-establishes state) |
| `thread-writer-locks/<child_id>.lock` | `flock`ed by the live Codex process owning that thread and inspected read-only via `/proc/locks` (bounded to 4 MiB, with bare-inode fallback for btrfs subvolumes) plus the descriptor checks and bounded live re-reads described above |

`scan(owner_sessions, *, project_root=None)` discovers spawned children and nested descendants of
`owner_sessions` up to bounded depth (`32`), deduplicated by child thread ID. Repository route loads
pass sessions from both open and closed routes and pass `project_root = capture_root` so spawned
threads whose effective canonical `cwd` (their own `threads.cwd`, or nearest ancestor's `cwd` when
empty) resolves inside `capture_root` are discovered directly, while any descendant whose non-empty
canonical `threads.cwd` resolves outside `capture_root` is excluded even when its parent session is
in `owner_sessions` (unscoped scans and empty-`cwd` workers of explicit owners remain included):

| Child turn & lock state | Event | `reason` | `source` |
| --- | --- | --- | --- |
| latest turn `completed` (`thread_turns` or rollout `task_complete`), even when an idle daemon tab still holds `thread-writer-locks/<id>.lock` | `ended` | `completed` | `state:thread-turns` or `state:codex-rollout` |
| latest turn `interrupted` or rollout `turn_aborted` | `ended` | `killed` | `state:thread-turns` or `state:codex-rollout` |
| latest turn `failed` | `ended` | `failed` | `state:thread-turns` or `state:codex-rollout` |
| open turn (`inProgress` or unmatched `task_started`) with `archived = 1` | `ended` | `killed` | `state:codex-threads` |
| open turn with `archived = 0` and `thread-writer-locks/<id>.lock` held in `/proc/locks` or `<proc_root>/<pid>/fdinfo` | `started` | — | `state:codex-threads` |
| open turn with `archived = 0` and `thread-writer-locks/<id>.lock` missing or reliably confirmed unheld (by an atomic read, same-UID descriptor verification, or stable live re-reads) | `ended` | `owner_gone` | `state:thread-writer-lock` |
| missing/unreadable/symlinked/inconsistent database snapshot, unrecognized schema or turn status, missing/malformed/oversized line-0 `session_meta` or unestablished fork boundary, unread/oversized trailing rollout record or gap without a subsequent readable lifecycle `event_msg`, or inconclusive lock verification after the applicable checks above for an active non-archived open turn whose lock file exists | none (state `unknown`) | | |

`started` carries the latest turn's start timestamp (`started_at` or rollout `task_started`
timestamp, falling back to `updated_at` / `created_at`); untimed fallback observations stamp
`at_kind = "scan"` so observation-time semantics survive JSON serialization. Events from a complete
ordered turn sequence also carry `turn_seq` (`1, 2, ...`), and when a higher-ordinal resumed turn
shares the same 1-second integer timestamp as the preceding turn's end, its `started` timestamp
advances monotonically past that prior end (`+1 µs` per resumed turn). During event reduction, all
sequenced records (`turn_seq >= 1`, timed or untimed) filter first to the highest `turn_seq` so an
older turn never overrides a newer turn; among surviving records, timed records and untimed
(`at_kind = "scan"`) records resolve independently to one timed winner and one scan winner, with an
untimed kill scan confirming an already-killed timed winner at its recorded kill timestamp and
source and otherwise comparing strictly by `(at, ended_wins_ties)`, yielding identical
order-independent verdicts across all event permutations and JSON serialization round-trips while
honoring later same-second kills.
Terminal turn events carry `completed_at` or the rollout event timestamp, falling back to
`threads.updated_at` and then `started_at` (clamped only against an observed turn start, never
against a synthetic `updated_at`). `route_id` is resolved strictly from runtime-written fields, never
model reply text:
first an unambiguous `agroute-route: route-<12 hex>` line in the initial launch user/agent message
of the rollout (before any assistant response, reasoning, or tool call), else `route-<12 hex>` or
the trailing `_<12 hex>` suffix on the leaf segment of `agent_path` (`threads.agent_path` or
`source.subagent.thread_spawn.agent_path`, matching `CodexAdapter.tag_native_invocation` when Codex
encrypts the `spawn_agent` message payload), else `null` (so unlinked live Codex workers appear in
`running_verified_count`, `unrouted_agents`, and the TUI's outside-agr rows).

**Launch calls, hook backstop, and closure.** For a supplied brief, pass the plan's
`invocation.parameters` unchanged to `spawn_agent`. Without a brief, including a native
`--switched-to` continuation, add only `message` to the returned parameters. Use the full
assignment, two newlines, then that invocation's `route_token` on its own final line. Quote prior
token lines with `> `. Use `continuation_invocation` and `continuation_route_id` for a switch.
Older stored invocations with `prompt` remain readable. Re-plan an unlaunched legacy call with
`--replaces` to obtain current parameters.

Because `codex-cli` does not fire `PostToolUse` on `spawn_agent` or `close_agent` and `close_agent`
is optional, `CodexNativeTracker` supplies deterministic `run_state` (`running` / `ended` with
`run_evidence = "deterministic"`) and binds the child thread UUID as `agent_id` for `agr list`,
`agr show`, and TUI message logs (`g`). If `PostToolUse` is delivered (for example via manual hook
piping or updated runtime hooks; `hooks/hooks.json` registers `Bash|Agent|spawn_agent|close_agent`):

- **`spawn_agent` (`agr hook post-tool`)**: attaches `subagent_id` (`agent_id` or `task_name`) via
  `agroute-route-attach-v1` only when a single `agroute-route: route-<12 hex>` token in
  `tool_input` (`prompt` or `message`) or a unique unlinked open Codex route matches.
- **`close_agent` (`agr hook post-tool`)**: matches `id` (`agent_id` / `target` / `subagent_id`)
  against routes carrying a matching `subagent_id`, `agent_id`, stored Codex agent event, stored
  `spawn_agent` attach record, or `agent_path` route suffix (scanning runtime state only when no
  stored link matches), and writes `agroute-route-ended-v1` (`reason = "agent_close"`) on the
  matching open route. If the closed ID matches a route of another session, nothing is written and
  there is no fallback. When the closed ID is a UUID (a Codex thread ID), the hook also records
  that agent's `agroute-agent-event-v1` `ended` event so the route stays open while another agent
  of it runs or waits. A route whose other agent is only attached ends when the closed agent ends.
  When the closed ID is an agent path or task name, only the route end is written; with two agents
  on the route, that ends the route as before. If the closed ID already matches an ended or closed
  route, `close_agent` changes nothing. Only when neither stored links nor the runtime scan match
  that ID does `close_agent` fall back to ending an unlinked open Codex `spawn_agent` route of the
  session, and only when **exactly one** candidate matches, never picking the newest ambiguous
  route.
- **Outcome recording:** coordinators still record the task outcome and measured usage via
  `howhard observe` or `agr close` (enforced once on `Stop` when `stop_hook_active` is false).

### Route storage, migration, and display bounds

`<state_root>/routes.sqlite3` stores the complete route and close-event history in
`route_events`. SQLite uses a 30-second busy timeout (less in a hook) and immediate transactions to
serialize concurrent writers safely; the rollback journal permits read-only readers
without writable WAL sidecars. The database and its `-wal`, `-shm`, and `-journal` sidecars
are recognized store entries; an unclaimed database is refused by identity validation.
If a database was switched to WAL mode without sidecars, readers open it with `?mode=ro&immutable=1`
and verify its change stamp before and after without writing caches or sidecars; if both `-wal` and
`-shm` already exist (for instance while another program holds it open), readers open it with
`?mode=ro` to see current `-wal` data without adding files (SQLite may update read marks inside
`-shm`). A WAL database with only one sidecar or concurrent writes during an immutable read cannot
be read safely without writing and is named as unreadable.

Pre-0.6 stores migrate `plans.jsonl` and `routes.jsonl` offline via standalone
`scripts/migrate-routes.py` (included in the source repository and `.tar.gz` source
distribution, never installed into the Python wheel):

```sh
python scripts/migrate-routes.py --directory /path/to/repo --json
python scripts/migrate-routes.py --all-registered --json
```

With `--all-registered`, the script leaves out six kinds of state directory, migrates all others, and
then exits 3. It names them on standard error, also with `--json`. The first four kinds get one line
each, with the number and the paths. The others get one line for each project or state directory:

- One that waits for {ref}`your approval <default-store-approval>`. Run the command that the line prints.
- One whose last used checkout is gone, or has another project in its place, for example a moved
  checkout with a separate Git directory. Run `agr list` where the checkout is now, or in another
  worktree of it. If no checkout is left, as for a removed submodule, go to the Git directory that
  holds the state directory and run
  `GIT_WORK_TREE=. python /path/to/agroute/scripts/migrate-routes.py` there.
- One whose path is not ASCII, when Python reads file names in another encoding than UTF-8. Start the script
  with `python -X utf8`.
- One that `agr` cannot read: a permission is missing for it, for its project directory or for the Git
  metadata, a file or a link to itself is in its place, its `store.json` is not a regular file or is a broken
  symbolic link, or Git cannot use the repository, for example because of a damaged `.git/config` or `safe.directory`. The line gives the reason.
- One of a project whose `agroute.toml` or identity file cannot be used. Correct the file that the
  line names.
- One that is damaged or that `agr` refuses, for example a `store.json` or database that cannot be read. The
  line gives the reason. Its files are left as they are.

Then run the script again. The other exit statuses are 0 when nothing was left out, 2 for an error,
which stops the script, also one in your user configuration or in a `--config` file, and 130 when it was interrupted.

`scripts/migrate-routes.py` verifies claimed store identity (`store.json`), refuses symlinks
and unclaimed directories without unlinking, imports every JSONL line byte-for-byte into
`route_events` inside an immediate SQLite transaction (deduplicated by source name, line
number, and SHA-256 digest so crash retries are idempotent), verifies pre-commit and
post-commit round-trip preservation, and unlinks unchanged input files only afterward.
Runtime commands and Python APIs have zero awareness of retired `plans.jsonl`, `routes.jsonl`,
or `.howhard/decisions/*.json` files and never perform automatic migration.

The `decision_summaries` table caches lightweight `howhard` 4.0 metadata extracted from
`<howhard_root>/payloads.sqlite3` (`decisions` table, refusing symlinks): a 4,000-character
task excerpt, task/risk classification, review flags, chosen cell costs, and the first eight
forecasts. Cell and forecast entries keep `agent`, `credit_p80_usd`, `tier`, and `pi` when
the receipt's rows have them, and the summary keeps the receipt's `host` when it names one. Missing
summaries are first looked up in `payloads.sqlite3` without holding a write lock, so a read makes
no decision-cache write transaction when no new or upgraded summary would be stored (including
absent receipts, and summary-only or un-inflatable receipts once their fallback summary is stored).
On a writable store, new receipts are stored inside at most one write transaction. A
`zstd`-compressed receipt that inflates is stored and never inflated again; for one that cannot be
inflated, the uncompressed `decisions` summary columns are stored and each new process tries it again. Absent and fallback decisions are
remembered in memory while `payloads.sqlite3` (and the decompressor) is unchanged. A process checks
`route_index` at most once while the store is unchanged, and after its own write only when another
process wrote in between. Raw `decision.semantic` objects are
released immediately and never retained in memory. Read-only cache misses are extracted in memory
without requiring a write.

Beside `route_events` and `decision_summaries`, `<state_root>/routes.sqlite3` maintains small
derived indexes for bounded list reads and direct single-route lookups: `route_index` and
`route_summaries` (protected by `route_index_meta` sequence, row-count, and CRC-32 checks;
`route_index` also holds the facts from which the state of a route that a read does not load is
derived),
`decision_index` (list-only decision metadata without `forecasts` or `task_text`), and
`observation_files` / `observation_rows` (compact observation metadata with `[file, offset,
length]` pointers into `outcomes.jsonl` and `pending.jsonl` instead of copied `task_text` or
`note` strings). Recorded `route_events` rows are never rewritten, shortened, or deleted, so
older releases read and append the store cleanly; missing, behind, or corrupted index tables
rebuild automatically from the authoritative records (or in SQLite `TEMP` tables when the store
is read-only).

The TUI defaults to displaying all active `routed` / `review` rows (plus any working route) and the
newest 200 completed or closed rows, while loading agents started outside agr for their counts and
filter.
`--limit N` changes the completed-history allowance (`0` loads and shows only active rows);
`--all` removes the bound. Repository, agent, model, and state filters search all history
before applying the display limit. The state numbers and the displayed/total row count cover all
history, `agr list --json` also gives `route_count`, `routed_count`, and `observed_count`, and storage retains
every route, observation, and calibration input. `agr list` retains its separate default
limit of 50, and `agr show` searches all history directly through the indexes.

### Explicit route closure

`agr close <route_id>` accepts a full route ID or unique prefix and appends a durable
`agroute-route-close-v1` event to `<state_root>/routes.sqlite3`. Options are
`--status {done,switched,cancelled}`, `--obs EXECUTION_ID`, `--from ROUTE_ID`,
`--superseded-by ROUTE_ID`, `--switched-to MODEL`, `--effort EFFORT` (or `--no-effort` for a
fixed-effort continuation with `effort = null`), `--tokens N`,
`--seconds SEC`, `--credit-usd USD`, `--note TEXT`, and `--json`. Status defaults to `done`,
or `switched` when `--switched-to` or `--superseded-by` is given.

A worker exit and a matched observation can arrive in either order. In a linked worktree
the default howhard journal is in the Git common directory. A route shown as done with
no outcome still accepts an observation or an explicit close.

Use `agr close ROUTE_ID --obs EXECUTION_ID` for an existing matched observation. Its
decision ID must equal the plan's. Add `--howhard-state-dir DIRECTORY` to read an
observation from another store. This copies the observation fields into the close event
so the outcome stays available after the external store goes offline. Local links by
execution ID continue to reflect amendments.

After raw native feedback (host-affinity override or native launch fallback), use
`agr close ROUTE_ID --obs EXECUTION_ID` to attach the standalone observation's outcome and
measurements to the planned route and suppress its duplicate raw row. This leaves the
original howhard decision receipt unscored; `feedback` metadata includes the close step.

For a mid-task model switch, record the first model's interruption in howhard with
`--cause usage_limit`, then run `agr close ROUTE_ID --switched-to AGENT/MODEL --effort high`.
This creates a linked continuation route and returns `continuation_route_id` and
`continuation_invocation`; it does not launch a worker. Launch `continuation_invocation` for a
fresh continuation worker (for Antigravity `swarm`, kill the original `ROUTE_ID` worker first,
launch `action = "add"` with `name = continuation_route_id`, and later kill
`continuation_route_id`), or—when keeping an existing waiting or stopped Antigravity `swarm`
worker's conversation in place—skip `continuation_invocation`'s `action = "add"`, call `swarm`
`action = "model"` on the original `ROUTE_ID`, and later kill that original `ROUTE_ID`. In
either case, use the Stop reminder’s finished command in the owning project. Record the
continuation’s outcome with `howhard observe <TASK> <MODEL> <EFFORT> <OUTCOME> --native
--id <EXECUTION_ID> --text-file <ORIGINAL_TASK_FILE> --project-context <ORIGINAL_CONTEXT_JSON> --json`
(omit the effort for a fixed-effort model), then run `agr close CONTINUATION_ID --obs <EXECUTION_ID>`
against the continuation’s route store.
Alternatively, link separately planned routes with `--from` and `--superseded-by`, or re-plan
with `agr plan --replaces ROUTE_ID`. Abandoned plans whose `decision_id` will not be reused use
`--status cancelled`; `agr plan` (without `--replaces`) refuses to reuse a `decision_id` that
already belongs to a `cancelled` route in the store or (checked before taking the usage lock via a
zero-wait, non-writing read-only probe that skips busy, damaged, missing, or unreadable
stores) another registered store, and inside the usage lock checks only the own store.
`agr close --status cancelled` warns when a graded observation already exists (including a
previously linked raw observation) or a launch is linked.
Closed routes no longer hold calibration as in-flight work; measured close credit may
contribute within cleanly bounded quota intervals. Cancellation releases its reservation.

A continuation route stores its own {ref}`frozen cell price <plan-rate-card>`, resolved
offline at close time: a price on the configured candidate for that model, effort, and surface
(`native` when the target is the route's host, otherwise `cli`), then the per-model user price,
then the saved prices (`prices.json` and the {ref}`shared price file <shared-price-file>`) or
the built-in catalog. Closing never probes usage, discovers models, or
re-runs `--profile` candidate admission: a `--switched-to` continuation route intentionally
leaves `profile` unset (`null`) even when the superseded parent route carried a profile (use
`agr plan --profile NAME --replaces ROUTE_ID` when full profile admission and `profile`
metadata are required on a replacement route). The
continuation's `howhard_cell.model` and `rate_card.model` both follow `namespace_separator`.
An unknown price leaves both `rate_card` and `usd_per_mtok` off the record. If `prices.json`
is unreadable and no configured price applies, the route still closes, and the result lists a
`close: rate card unavailable for <model>: ...` entry in `warnings`.

(close-credit-reconciliation)=
#### Reconciling close credit with `howhard` observations

Calibration counts one execution once when checking the minimum credit the
local ledger must cover. For each route closed as `done` or `switched` with a
positive `--credit-usd`, it looks for the route's `howhard` observation: first the one with the
route's `decision_id`, otherwise the one linked with `--obs`.

| What calibration finds | Credit used |
| --- | --- |
| An observation with no measured credit, or zero | The close credit, filled into that observation. |
| An observation with positive measured credit | `howhard`'s measurement. The close credit is not added. |
| No observation, and the route was closed without `--obs` | The close credit, as a separate `close:<route_id>` observation. |
| No observation, although the route was closed with `--obs` | None. |

This applies to receipt-matched and `--obs`-linked observations alike. The filled value
exists only while calibrating, and `agr` never writes to `howhard`'s files. Cancelled routes
contribute no close credit.

(native-windows-support)=
## Native Windows support and limits

`agroute` (`agr`) runs natively on Windows (`sys.platform == "win32"`, Windows PowerShell 5.1
and PowerShell 7+ / Windows Terminal, without WSL) using Python stdlib `ctypes` for all
Win32 OS primitives. Linux and macOS use their existing state formats, file lock
protocol, and Unix sockets.

### Verified Windows architecture and evidence

Every OS-sensitive seam has both an injectable test boundary exercised on Linux and native
Win32 behavioral verification on GitHub Actions `windows-latest` (Python 3.11 and 3.12):

| Subsystem | Native Windows implementation | Canonical technical doc |
| --- | --- | --- |
| Process file locks | `LockFileEx` / `UnlockFileEx` on the 1-byte sentinel at `0x40000000`, keeping concurrent `64 KiB` probe-record reads unblocked | [Cross-platform file locks](file-locks.md) |
| Process identity & liveness | `OpenProcess` (`PROCESS_QUERY_LIMITED_INFORMATION`), `GetProcessTimes`, `CreateToolhelp32Snapshot`, `QueryFullProcessImageNameW`, bias-adjusted kernel boot time, and monotonic parent creation-time guards | [Cross-platform process identity and liveness](process-liveness.md) |
| User-data roots & security | `%APPDATA%\agroute` (config/approvals) and `%LOCALAPPDATA%\agroute` (shared spool), Win32 `GetSecurityInfo` / owner-only DACL hardening, reparse-point & non-disk handle refusal, and portable SQLite sidecar reads | [Windows user-data roots and file security](file-security.md) |
| Provider CLI launch & probes | `PATH`/`PATHEXT` resolution without implicit CWD lookup or `.ps1` auto-launch, npm `.cmd` unwrapping to `node.exe`, fail-closed `cmd.exe /d /v:off /s /c` quoting, and Win32 Job Object teardown | [Cross-platform provider CLI launch and probe supervision](process-launch.md) |
| `agr exec`, `send`, `interrupt`, `--resume` | `PeekNamedPipe` stdin readiness, owner-verified private Named Pipe (`\\.\pipe\agroute-<hash>-<route_id>`) with `O:<sid>D:P(A;;GA;;;<sid>)` SDDL, Job Object worker containment, and `DETACHED_PROCESS` resume | [Win32 `agr exec` workers and control channel](win32_exec_channel.md) |
| Native-agent trackers & hooks | Read-only SQLite/JSON/transcript inspection with NTFS junction refusal, drive-case/`\\?\` path normalization, UTF-8 hook `stdin`, LF-only `CLAUDE_ENV_FILE`, and PowerShell 5.1/`pwsh`-safe Stop reminders | [Windows native-agent trackers and session hooks](native-trackers-and-hooks.md) |
| Installed wheel, plugins & PowerShell E2E | Clean wheel build & install (`Scripts\agr.exe`), offline plugin manifest/hook validation (`scripts/check-plugins.py --offline`), isolated PowerShell E2E (`scripts/e2e-win32-installed.ps1`), and Sphinx `-W` docs build | [Contributor workflow](contributing.md) |

### Supported limits on native Windows

- **What the Windows checks do not cover.** GitHub Actions runs the end-to-end script in
  PowerShell 7 with a stand-in `claude.cmd` and stand-in provider data. The real Codex,
  Claude Code and Antigravity clients, Windows PowerShell 5.1 and an installed `howhard`
  are not part of these checks.
- **Read-only native lock and handle observers stay `unknown`.** Native Windows exposes no
  unprivileged equivalent of Linux `/proc/locks` or `/proc/<pid>/fd`, and live provider
  Windows lock byte ranges and sharing modes are not assumed. Active Antigravity rows,
  active Claude subagents without a finish record, and non-archived open Codex turns stay
  `unknown` / `started` rather than emitting false `owner_gone` verdicts; explicit kills,
  completions, archives, `agr hook`, and `session-end` still close or transition routes.
- **Non-npm `.cmd`/`.bat` shims.** Standard npm shims unwrap directly to `node.exe` and pass
  full arguments via `CreateProcessW` (up to `32,767` chars). Arbitrary `.cmd`/`.bat` shims
  run via `cmd.exe /d /v:off /s /c` and fail closed on arguments containing `\x00`, `\r`,
  `\n`, `"`, `%`, `!`, or command lines over `8,191` chars; use native `.exe` binaries,
  npm shims, or stdin/channel delivery for arbitrary prompt text.
- **Plugin hooks require `agr.exe` on `PATH`.** `hooks.json` and `hooks/hooks.json` invoke
  bare `agr hook ...` without shell wrappers so one manifest set works across Linux, macOS,
  and Windows.
- **`CLAUDE_ENV_FILE` uses POSIX Bash syntax with LF endings.** Claude Code sources
  `CLAUDE_ENV_FILE` through Bash on Windows, so `agr hook session-start` always writes
  `export` lines with `LF` (`\n`) rather than `CRLF`.
- **FAT32 zero inodes.** On filesystems reporting `st_dev == 0` and `st_ino == 0`,
  `ClaudeNativeTracker` disables inode-keyed route-token caching so distinct transcripts
  never collide.
- **Sdist executable bits built on Windows.** NTFS does not store POSIX `+x` bits on
  non-executable script files (`scripts/check`, `scripts/migrate-routes.py`), so source
  distributions built on Windows record `0644` for those entries; release source archives
  built on Linux keep `0755`, enforced strictly by `scripts/verify-wheel.py` on POSIX.
