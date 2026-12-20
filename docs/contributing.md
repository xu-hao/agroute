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
in their own temporary directories, exercise public behavior, and own all state they create.

Update the affected canonical documents, list new documents in the index, and record
user-facing changes in `CHANGELOG.md`. `AGENTS.md` is the canonical instruction source;
`CLAUDE.md` is its relative symlink.

The complete validation command is `scripts/check`. It first builds its own environment
(`.venv-gate`, ignored by git, in neither distribution) from `uv.lock` with `uv sync --locked`,
then runs every step from it: tests, both distributions (built without isolation, so the
locked `setuptools` and `build` are used), wheel and sdist verification in a clean environment,
and Sphinx with warnings treated as errors. Nothing exported by the submitter (`VIRTUAL_ENV`,
virtual-environment `PATH` entries, `PYTHON*`, `PIP_*`, `UV_*`) changes what is tested. Still
read from outside the tree: the Python interpreter (never downloaded by the gate), `uv`, and
uv's package cache and index, which supply only the files the lock names. `uv` must be on
`PATH`. If the environment cannot be built after three attempts the script exits 75 with an
infrastructure message; a lock that does not match exits 1 at once with the command to fix it.
Run it without any activated environment, for example
`agc run --label "agroute gate" --resource cpu=4 --resource memory=4294967296 -- bash scripts/check`. Gate and publish through a single `agc land` request using that
command when a change is ready to land. Never push directly to the target branch or bypass
the coordinator verdict. Documentation-only changes follow the narrower exemption in the
root guardrails. End changed work with the [session handoff](session_handoff_format.md).
