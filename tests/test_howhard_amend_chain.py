"""A correction of a correction counts: each amends chain folds into the first grade of its run (#381)."""

from __future__ import annotations

import json
import os
import resource
import subprocess
import sys

import pytest

from test_agent_states import AFTER_GRADE, GRADE_AT, World

ROOT = "obs-root"
MODEL = "claude/claude-opus-5-5"


@pytest.fixture
def chain(tmp_path, monkeypatch, capsys):
    made = World(tmp_path, monkeypatch, capsys)
    monkeypatch.chdir(made.repo)  # agr keeps its state in the repository of the current directory
    yield made
    made.stop()


def write(world, name, *rows):
    with (world.repo / ".git" / "howhard" / name).open("a", encoding="utf-8") as handle:
        for item in rows:
            handle.write(json.dumps(item) + "\n")


def grade(world, route, **fields):
    """The first grade of the run, as `howhard observe` writes it."""
    return {
        "id": ROOT, "decision_id": world.decisions[route], "model": MODEL, "effort": "high",
        "outcome": "clean", "cause": None, "observed_at": GRADE_AT,
        "tokens": 1000, "seconds": 10.0, "cost_usd": 0.1, **fields,
    }


def amend(rid, amends, outcome, at, **fields):
    """A correction that names the row it amends, with the measurements left to the original."""
    return {
        "id": rid, "amends": amends, "outcome": outcome, "cause": None if outcome == "clean" else "unrecorded",
        "observed_at": at, "tokens": None, "seconds": None, "cost_usd": None, **fields,
    }


def chain_of(outcomes):
    """Corrections of the first grade, each one naming the row before it."""
    rows, parent = [], ROOT
    for number, outcome in enumerate(outcomes, 1):
        rid = f"fix-{number}"
        rows.append(amend(rid, parent, outcome, f"2026-12-01T13:{number:02d}:00+00:00"))
        parent = rid
    return rows


def shown(world, route):
    return json.loads(world.cli("show", route, "--json"))


def state(world, route):
    listed = json.loads(world.cli("list", "--json"))["routes"]
    return next(r["state"] for r in listed if r["route_id"] == route)


@pytest.mark.parametrize("outcomes", [["loud", "silent"], ["loud", "silent", "clean"]], ids=["three", "four"])
def test_the_last_correction_of_a_chain_counts(chain, outcomes):
    route = chain.plan()
    write(chain, "outcomes.jsonl", grade(chain, route), *chain_of(outcomes))
    assert shown(chain, route)["outcome"] == outcomes[-1]
    assert state(chain, route) == outcomes[-1]


def test_a_chain_whose_rows_come_in_another_order_counts(chain):
    route = chain.plan()
    first, second = chain_of(["loud", "silent"])
    write(chain, "outcomes.jsonl", grade(chain, route), second)  # names the first correction, read before it
    write(chain, "pending.jsonl", first)
    assert shown(chain, route)["outcome"] == "silent"
    assert state(chain, route) == "silent"


@pytest.mark.parametrize("outcomes, last", [(["loud", "silent"], "silent"), (["silent", "loud"], "loud")])
def test_the_last_of_two_corrections_of_one_row_counts(chain, outcomes, last):
    route = chain.plan()
    rows = [amend(f"fix-{n}", ROOT, outcome, f"2026-12-01T13:0{n}:00+00:00") for n, outcome in enumerate(outcomes, 1)]
    write(chain, "outcomes.jsonl", grade(chain, route), *rows)
    assert shown(chain, route)["outcome"] == last


def test_a_chain_that_changes_tokens_seconds_and_cost_takes_the_last_values(chain):
    route = chain.plan()
    fix_1 = amend("fix-1", ROOT, "loud", "2026-12-01T13:01:00+00:00", measurement_corrections={
        "tokens": 2000, "seconds": 20.0, "cost_usd": 0.2,
    })
    fix_2 = amend("fix-2", "fix-1", "silent", "2026-12-01T13:02:00+00:00", measurement_corrections={
        "tokens": 3000, "seconds": 30.0, "cost_usd": 0.3,
    })
    write(chain, "outcomes.jsonl", grade(chain, route), fix_1, fix_2)
    run = shown(chain, route)
    assert (run["outcome"], run["tokens"], run["seconds"], run["cost_usd"]) == ("silent", 3000, 30.0, 0.3)


def test_a_correction_read_later_gives_what_reading_the_whole_file_gives(chain):
    route = chain.plan()
    write(chain, "outcomes.jsonl", grade(chain, route))
    assert shown(chain, route)["outcome"] == "clean"
    write(chain, "outcomes.jsonl", *chain_of(["loud"]))
    assert shown(chain, route)["outcome"] == "loud"
    write(chain, "pending.jsonl", *chain_of(["loud", "silent"])[1:])  # fix-2 names fix-1, which is already read
    assert shown(chain, route)["outcome"] == "silent"


def test_a_chain_keeps_the_time_of_the_first_grade(chain):
    route = chain.plan()
    write(chain, "outcomes.jsonl", grade(chain, route))
    chain.close(route, "done")
    chain.record(chain.event(route, "again-1", "started", at=AFTER_GRADE))  # after the grade, before the corrections
    assert state(chain, route) == "working"
    write(chain, "pending.jsonl", *chain_of(["loud", "silent"]))
    assert state(chain, route) == "working"
    chain.record(chain.event(route, "again-1", "ended", reason="completed", at="2026-12-01T17:00:00Z"))
    assert state(chain, route) == "silent"


LOOP_ENV = "AGROUTE_381_LOOP_CASE"
LOOP_SECONDS = 90  # one second on an idle machine
LOOP_BYTES = 3 << 30
# Each loop names its rows in a chain that comes back to the first row.
LOOPS = {
    "itself": [("loop-a", "loop-a")],
    "two": [("loop-a", "loop-b"), ("loop-b", "loop-a")],
    "three": [("loop-a", "loop-b"), ("loop-b", "loop-c"), ("loop-c", "loop-a")],
}


def _limit_memory():
    resource.setrlimit(resource.RLIMIT_AS, (LOOP_BYTES, LOOP_BYTES))


@pytest.mark.parametrize("loop", list(LOOPS.values()), ids=list(LOOPS))
def test_a_loop_of_amendments_is_still_read(request, chain, loop):
    if os.environ.get(LOOP_ENV) != request.node.callspec.id:
        # A loop that is never cut would fill the memory: the case runs in a child that stops in seconds.
        try:
            done = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:warnings",
                 "-c", str(request.config.inipath), "--rootdir", str(request.config.rootpath),
                 f"{request.node.path}::{request.node.name}"],
                env={**os.environ, LOOP_ENV: request.node.callspec.id},
                cwd=str(request.config.invocation_params.dir),
                capture_output=True, text=True, timeout=LOOP_SECONDS, preexec_fn=_limit_memory,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"the loop case did not finish in {LOOP_SECONDS} seconds")
        assert done.returncode == 0, (done.stdout + done.stderr)[-4000:]
        return
    route = chain.plan()
    rows = [
        amend(rid, parent, "loud" if number % 2 else "silent", f"2026-12-01T13:{number:02d}:00+00:00")
        for number, (rid, parent) in enumerate(loop, 1)
    ]
    write(chain, "outcomes.jsonl", grade(chain, route), *rows)
    assert shown(chain, route)["outcome"] == "clean"
    assert state(chain, route) == "clean"


def test_an_amendment_of_an_unknown_row_is_still_read(chain):
    route = chain.plan()
    unknown = amend("fix-1", "no-such-row", "silent", "2026-12-01T13:01:00+00:00")
    write(chain, "outcomes.jsonl", grade(chain, route), unknown)
    assert shown(chain, route)["outcome"] == "clean"
    assert state(chain, route) == "clean"
