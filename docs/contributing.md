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
python -m venv .venv
.venv/bin/python -m pip install -e '.[test,docs]'
agc run --label "agroute tests" --resource cpu=1 -- .venv/bin/python -m pytest
```

Use the local AGCoord installation for checks and declare resources. Do not submit nested
coordinator commands from admitted jobs. Tests use synthetic configs and state directories
in their own temporary directories, exercise public behavior, and own all state they create.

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

The complete validation command is `scripts/check`. It runs tests, builds both distributions,
verifies wheel and sdist contents/versions in a clean environment, and builds Sphinx with
warnings treated as errors. Gate and publish through a single `agc land` request using that
command when a change is ready to land. Never push directly to the target branch or bypass
the coordinator verdict. Documentation-only changes follow the narrower exemption in the
root guardrails. End changed work with the [session handoff](session_handoff_format.md).
