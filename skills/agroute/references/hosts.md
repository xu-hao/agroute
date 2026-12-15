# Host execution surfaces: native delegation vs. cross-agent CLI

`agroute` separates an agent's **native delegation tool** (used when `target_agent == host_agent`)
from its **non-interactive CLI** (used when `target_agent != host_agent`). Configure
`native_candidates` and `cli_candidates` per agent in `agroute.toml` to match the controls each
surface actually enforces.

| Agent ID | Invoke skill | Native host delegation (`target == host`) | Cross-agent CLI (`target != host`) |
| --- | --- | --- | --- |
| `codex` | `$agroute` or `/skills` | `spawn_agent` with `task_name`, `message`, `fork_turns = "none"`, `model` and selectable `reasoning_effort` | `codex exec --json --model <MODEL> -c model_reasoning_effort=<EFFORT> -- "<PROMPT>"` |
| `claude` | `/agroute:agroute` or `/agroute` | Tool: `Agent` with `subagent_type`, `description`, `model` (`opus`, `sonnet`, `haiku` or `fable`), `effort` | `claude -p --verbose --output-format stream-json --model <MODEL> --effort <EFFORT> -- "<PROMPT>"` |
| `agy` | `/agroute` | Tool: `swarm` with `action = "add"`, `name`, `model` (concrete `agy models` slug such as `gemini-4-carbon-high`), `workspace`, `brief`; or, for a configured tier, `invoke_subagent` with `TypeName`, `Model` (`inherit\|flash_lite\|flash\|pro`), `Role`, `Workspace` | `agy -p --output-format stream-json --model <MODEL> --effort <EFFORT> -- "<PROMPT>"` |

On Antigravity (`agy`), reading and following the `agroute` skill explicitly instructs and
authorizes calling native `swarm` whenever `agr plan --host agy` resolves
`execution_mode == "native"` with `invocation.tool_name == "swarm"`. Use `action = "add"`
with the plan's exact `invocation.parameters` to spawn the model-pinned worker,
`action = "model"` for an in-place switch on a planned `--switched-to` continuation,
and `action = "kill"` once the worker's work is integrated or finished.

## Provider-qualified identities for `howhard`

`howhard` evaluates `(model, effort)` cells and treats provider-qualified model IDs as
opaque identities. `agr candidates` prefixes every bare model ID with its agent ID:

- `agy/gemini-4-carbon-high` (`effort = "high"`) for `agy` on either surface: the native
  `swarm` tool and `agy -p` both run every slug listed by `agy models`
- `agy/pro` (`effort = "standard"`) only when that `invoke_subagent` tier is configured in
  `native_candidates`
- `codex/gpt-5.4` (`effort = "high"`)
- `claude/claude-sonnet-4-6` (`effort = "high"`)

`agr plan` verifies the qualified cell against the current host's active eligible pool,
strips the `<agent>/` prefix for `invocation.parameters` or `invocation.worker_argv` (the
target CLI command wrapped by `invocation.argv` as `agr exec`), and retains
the exact `<agent>/<model>` string in `howhard_cell` and `feedback` so `howhard observe`
matches the decision receipt.
