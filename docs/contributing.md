# Contributor workflow

Track every repository change with a descriptive issue, and report its number with a
sentence describing the work. Develop and validate in an issue-specific worktree from
`main`, preserving unrelated changes. Issue #1 specifies the multi-agent router and
`howhard` integration; issues #2–#7 specify its package skeleton, native quota tracking,
candidate emission, execution plan resolution, native plugin manifests, and behavioral
acceptance tests.

```sh
git worktree add -b issue-N-description ../agroute-issue-N main
cd ../agroute-issue-N
uv sync --locked --all-extras
agc run --label "agroute tests" --resource cpu=1 -- .venv/bin/python -m pytest
```

`uv sync` builds `.venv` from `uv.lock`; no activated environment is needed because every
command names `.venv/bin/python`. After changing a dependency in `pyproject.toml`, run `uv lock`
and commit the new `uv.lock` in the same change; the gate refuses a lock that does not match
`pyproject.toml` instead of updating it.

Use the local AGCoord installation for checks and declare resources. Do not submit nested
coordinator commands from admitted jobs. Tests use synthetic configs and state directories
in their own temporary directories, exercise public behavior, and own all state they create. A test that walks the process tree starts from a supervisor-named parent of its own, so its result does not depend on whether pytest runs inside a coding agent.

## Design rules for reading and keeping data

1. **Load only what is shown.** The cost of a list follows what is on screen, not how much
   history exists. A list of 200 routes reads 200 routes, however many were ever recorded, and
   a route's details load when that route is opened. If a count covers all history, ask the
   store for the count instead of loading every record.
2. **Remove work before speeding it up.** When something is slow, first ask whether the work is
   needed at all. Cache only what still has to be done, and only after measuring that the
   reading is the cost.
3. **Index records, do not copy them.** To find records quickly, keep a small index next to the
   originals. A second copy of their content, such as task text, has to be protected, kept
   current and deleted together with the original.

Whether an agent is running is never taken from a cache or an index. It is checked live.

## Documents and checks

Update the affected canonical documents, list new documents in the index, and record
user-facing changes in `CHANGELOG.md`. `AGENTS.md` is the canonical instruction source;
`CLAUDE.md` is its relative symlink.

The complete validation command is `scripts/check`. It first builds its own environment
(`.venv-gate`, ignored by git, in neither distribution) from `uv.lock` with `uv sync --locked`,
then runs every step from it: tests, both distributions (built without isolation, so the
locked `flit_core` and `build` are used), wheel and sdist verification against the Git
index (member types, exact modes, symlink targets, and no stray members) in a clean environment,
offline plugin packaging validation (`scripts/check-plugins.py --offline`),
and Sphinx with warnings treated as errors. Nothing exported by the submitter (`VIRTUAL_ENV`,
virtual-environment `PATH` entries, `PYTHON*`, `PIP_*`, `UV_*`) changes what is tested. Still
read from outside the tree: the Python interpreter (never downloaded by the gate), `uv`, and
uv's package cache and index, which supply only the files the lock names. `uv` is looked
for on `PATH`, then in `$HOME/.local/bin` (where uv's installer puts it); the gate says so if
neither has it. If the environment cannot be built after three attempts the script exits 75 with an
infrastructure message; a lock that does not match exits 1 at once with the command to fix it.
The gate declares only `HOME` in `agcoord.toml` (`[gate] environment`): it is the one name
the gate reads whose value is the same for every submitter, so lands from different worktrees
can batch. `PATH` is not declared; the gate gets the host's gate PATH (`/usr/bin:/bin` today,
which is why `uv` is also looked for in `$HOME/.local/bin`; the lookup can go once the host
sets a gate PATH). Run it without any activated environment, for example
`agc run --label "agroute gate" --no-overflow --resource cpu=4 --resource memory=4294967296 -- bash scripts/check`. Gate and publish through a single `agc land` request using that
command when a change is ready to land. Never push directly to the target branch or bypass
the coordinator verdict. Documentation-only changes follow the narrower exemption in the
root guardrails. End changed work with the [session handoff](session_handoff_format.md).

### Native Windows CI verification

GitHub Actions runs a native `windows-latest` matrix (Python 3.11 and 3.12) alongside the
Linux gate. Its platform-specific test selection is kept explicit in
`.github/workflows/test.yml`:

- Native Win32 seam and packaging tests (`tests/test_proc_locks.py`,
  `tests/test_win32_liveness.py`, `tests/test_win32_roots_and_trust.py`,
  `tests/test_win32_process_launch.py`, `tests/test_win32_exec_channel.py`,
  `tests/test_win32_native_and_hooks.py`, and `tests/test_win32_e2e_and_packaging.py`).
- Distribution build (`python -m build --no-isolation`) and isolated installed-wheel check
  (`python scripts/verify-wheel.py`, resolving `Scripts\python.exe` / `Scripts\agr.exe` and
  isolating `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, and `TEMP`).
- Offline plugin manifest, skill, and portable hook validation
  (`python scripts/check-plugins.py --offline`).
- End-to-end installed PowerShell session (`scripts/e2e-win32-installed.ps1`) exercising
  `agr usage`, `candidates`, `plan`, `exec`, `send` (live Win32 Named Pipe and detached
  `--resume`), `close`, `list`, `show`, and all session hooks through `agr.exe` in isolated
  state with local provider shims and supported `howhard` receipts.
- Sphinx documentation build with warnings treated as errors
  (`python -m sphinx -W --keep-going -b html docs docs/_build/html`).

### Overflow runs and host-bound checks

This repository declares `.agcoord/overflow.json` and `.agcoord/Dockerfile` so portable
`agc run` checks can overflow to remote pools without a host virtual environment or
workstation paths. The Dockerfile uses `"context": "."`, copies only `pyproject.toml` and
`uv.lock`, runs as non-root `runner` (`uid 1000`), and installs `git`, `uv`, and the locked
`test` and `docs` extras into `/opt/agroute-venv` on `PATH` (with `/workspace` as the
working directory). A `.pth` file and `/opt/agroute-venv/bin/agr` shim resolve
`/workspace/src` out of the box, so plain portable pytest commands work without setup:

```sh
agc run --label "agroute tests" -- python -m pytest -q --ignore=tests/test_archive_modes.py
```

If a command needs `agroute` distribution metadata (for example, `importlib.metadata` or
Sphinx `docs/conf.py`), run an offline editable install first (`/opt/agroute-venv` is owned
by `runner`), and write build outputs under `/tmp` because the copied `/workspace` source
layer is read-only to non-root users:

```sh
agc run --label "agroute docs" -- bash -c \
  'uv pip install --python /opt/agroute-venv/bin/python --offline --no-deps --no-build-isolation -e . && python -m sphinx -W --keep-going -b html -d /tmp/agroute-docs/doctrees docs /tmp/agroute-docs/html'
```

Because the source layer omits `.git`, ignored files, and host state, `[run]` permits
overflow while `[gate]` keeps `no_overflow = true`. Pass `--no-overflow` for checks that
require `.git` history, host virtual environments, or live host CLI state:

- `bash scripts/check` (runs `scripts/verify-wheel.py` against the Git index and builds
  `.venv-gate` via `uv sync`).
- `tests/test_archive_modes.py` (clones the checkout with `git clone --local`).
- Container PID-namespace-bound liveness tests
  (`tests/test_active_worker_liveness_and_hook_safety.py::test_cli_worker_background_pid_and_sync_exit_update_routed_count_and_support_resume`
  and `tests/test_e2e_route_tracking.py::test_real_bash_lc_plan_keeps_daemon_owner_and_codex_hook`),
  because `liveness._namespace_local_processes` intentionally rejects PIDs when running in an
  isolated PID namespace whose PID 1 is not a host init process.
- Any live host CLI probe or check that inspects host tool installations outside the
  container.
