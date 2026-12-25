"""Behavioral tests for zero-TTL PID liveness, unplanned `hh-*` exclusion, `agr attach`, and `agr plan --replaces` (#147)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agroute import AgRouteError, Router
from agroute.cli import main
from conftest import write_howhard_payload_decision

textual = pytest.importorskip("textual", reason="the TUI dependency is not installed")
from agroute.tui import build_app  # noqa: E402
from textual.widgets import DataTable, OptionList, Static  # noqa: E402
from tui_helpers import settle  # noqa: E402


def _seed_repo(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    repo = tmp_path / "repo"
    git_dir = repo / ".git"
    hh_dir = git_dir / "howhard"
    hh_dir.mkdir(parents=True)
    state_dir = git_dir / "agroute"
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir(parents=True)
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nplan = "ultra-200"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-carbon-high"\neffort = "high"\n'
        '[[agents.agy.native_candidates]]\nmodel = "gemini-4-argon-high"\neffort = "high"\n\n'
        '[agents.codex]\nplan = "plus-20"\n'
        "[agents.codex.credit]\nsession_5h_credit_usd = 10.0\nweekly_7d_credit_usd = 50.0\n"
        '[[agents.codex.cli_candidates]]\nmodel = "gpt-6.2-sol"\neffort = "high"\n',
        encoding="utf-8",
    )
    return repo, hh_dir, state_dir, spool_dir


def _append_jsonl(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")


@pytest.mark.asyncio
async def test_unplanned_howhard_receipts_do_not_inflate_routed_count(tmp_path, monkeypatch):
    repo, hh_dir, state_dir, spool_dir = _seed_repo(tmp_path)
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool_dir))
    router = Router(repo / "agroute.toml", project=repo, state_directory=state_dir, include_user_config=False)
    now0 = "2026-11-30T10:00:00Z"
    for agent in ("agy", "codex"):
        router.usage_set(
            agent,
            session_used_pct=10.0,
            session_reset_at="2026-11-30T15:00:00Z",
            weekly_used_pct=20.0,
            weekly_reset_at="2026-12-06T00:00:00Z",
            now=now0,
        )

    dec_unplanned = "1" * 64
    write_howhard_payload_decision(
        hh_dir,
        dec_unplanned,
        {
            "decision_id": dec_unplanned,
            "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
            "context": {"task_text": "Abandoned howhard draft never passed to agr plan"},
            "selection": {"cap_met": False, "needs_review": True},
        },
        created_at="2026-11-30T10:01:00+00:00",
    )

    dec_observed = "2" * 64
    write_howhard_payload_decision(
        hh_dir,
        dec_observed,
        {
            "decision_id": dec_observed,
            "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"},
            "context": {"task_text": "Direct standalone howhard run"},
            "selection": {"cap_met": True, "needs_review": False},
        },
        created_at="2026-11-30T10:02:00+00:00",
    )
    _append_jsonl(
        hh_dir / "outcomes.jsonl",
        {
            "id": "standalone-hh-clean",
            "decision_id": dec_observed,
            "model": "agy/gemini-4-carbon-high",
            "effort": "high",
            "outcome": "clean",
            "tokens": 8000,
            "seconds": 25.0,
            "observed_at": "2026-11-30T10:03:00+00:00",
        },
    )

    dec_planned = "3" * 64
    planned = router.plan(
        "agy",
        {
            "decision_id": dec_planned,
            "chosen": {"model": "agy/gemini-4-argon-high", "effort": "high"},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="Actual planned active route",
        now="2026-11-30T10:04:00Z",
    )

    snap = router.snapshot(all_repos=False, now="2026-11-30T10:05:00Z")
    assert snap["routed_count"] == 1
    assert snap["observed_count"] == 2
    by_id = {r["route_id"]: r for r in snap["routes"]}

    r_unplanned = by_id[f"hh-{dec_unplanned[:12]}"]
    assert r_unplanned["route_status"] is None
    assert r_unplanned["outcome"] is None

    r_observed = by_id[f"hh-{dec_observed[:12]}"]
    assert r_observed["route_status"] is None
    assert r_observed["outcome"] == "clean"

    r_planned = by_id[planned["route_id"]]
    assert r_planned["route_status"] == "routed"

    app = build_app(lambda: snap, refresh_interval=60.0)
    async with app.run_test(size=(130, 28)) as pilot:
        await settle(app, pilot)
        # Unplanned receipts have no state and are not counted: one route is planned.
        assert "0 working · 0 waiting · 0 finished · 0 exited" in str(app.query_one("#route-subject", Static).render())
        assert snap["state_counts"]["states"]["planned"] == sum(snap["state_counts"]["states"].values()) == 1
        table = app.query_one("#routes", DataTable)
        assert table.row_count == 3
        assert table.get_row(f"hh-{dec_unplanned[:12]}")[0].plain == "—"
        assert table.get_row(f"hh-{dec_observed[:12]}")[0].plain == "—"
        assert table.get_row(planned["route_id"])[0].plain == "planned"

        # Pressing `h` hides inactive/observed history, leaving only the 1 genuinely routed entry.
        await pilot.press("h")
        await pilot.pause()
        assert table.row_count == 1
        assert table.get_row(planned["route_id"])[0].plain == "planned"


def test_real_subprocess_pid_liveness_has_no_ttl_and_recovers_on_late_observation(tmp_path, monkeypatch):
    repo, hh_dir, state_dir, spool_dir = _seed_repo(tmp_path)
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool_dir))
    router = Router(repo / "agroute.toml", project=repo, state_directory=state_dir, include_user_config=False)
    router.usage_set(
        "agy",
        session_used_pct=10.0,
        session_reset_at="2026-12-10T00:00:00Z",
        weekly_used_pct=15.0,
        weekly_reset_at="2026-12-10T00:00:00Z",
        now="2026-11-30T00:00:00Z",
    )

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        dec_id = "4" * 64
        plan = router.plan(
            "agy",
            {
                "decision_id": dec_id,
                "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"},
                "cap_met": True,
                "needs_review": False,
            },
            prompt="Multi-day agent task",
            pid=sleeper.pid,
            now="2026-11-30T00:01:00Z",
        )
        assert plan["owner_process"]["pid"] == sleeper.pid
        assert plan["owner_process"]["start_token"]

        # 72 hours later, while the owning PID is still alive, there is NO TTL: still `routed`!
        snap_alive = router.snapshot(all_repos=False, now="2026-12-03T00:01:00Z")
        assert snap_alive["routed_count"] == 1
        assert snap_alive["routes"][0]["route_status"] == "routed"

        # Terminate and reap the owning process without recording observation or close.
        sleeper.terminate()
        sleeper.wait(timeout=5)
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)

    # Immediately (even 5 seconds after creation), dead PID transitions to `stale` and drops from `routed_count`.
    snap_dead = router.snapshot(all_repos=False, now="2026-11-30T00:01:05Z")
    assert snap_dead["routed_count"] == 0
    assert snap_dead["observed_count"] == 1
    assert snap_dead["routes"][0]["route_status"] == "stale"
    assert snap_dead["routes"][0]["status"] == "stale"
    assert snap_dead["routes"][0]["outcome"] is None

    stale_only = router.list_routes(state="stale", all_repos=False, now="2026-11-30T00:01:05Z")
    assert [r["route_id"] for r in stale_only["routes"]] == [plan["route_id"]]

    # If a late `howhard` observation arrives afterward, it cleanly upgrades from `stale` to `done` / `clean`.
    _append_jsonl(
        hh_dir / "pending.jsonl",
        {
            "id": "late-obs-1",
            "decision_id": dec_id,
            "model": "agy/gemini-4-carbon-high",
            "effort": "high",
            "outcome": "clean",
            "tokens": 50000,
            "seconds": 3600.0,
            "observed_at": "2026-11-30T01:01:00+00:00",
        },
    )
    snap_recovered = router.snapshot(all_repos=False, now="2026-11-30T01:02:00Z")
    assert snap_recovered["routed_count"] == 0
    assert snap_recovered["routes"][0]["route_status"] == "done"
    assert snap_recovered["routes"][0]["outcome"] == "clean"


def test_zombie_process_and_synthetic_proc_pid_reuse_and_ancestor_discovery(tmp_path):
    from agroute.liveness import capture_process_identity, discover_owner_process, is_process_alive

    # 1. Real un-reaped zombie process on POSIX must be treated as NOT alive.
    zombie = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
    try:
        identity = {"pid": zombie.pid, "start_token": None, "boot_id": None}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and is_process_alive(identity):
            time.sleep(0.02)
        assert not is_process_alive(identity)
    finally:
        zombie.wait(timeout=5)

    # 2. Synthetic `/proc` tree covering spaces/parens in comm, PID reuse, reboot, and ancestor selection.
    proc = tmp_path / "proc"
    (proc / "sys" / "kernel" / "random").mkdir(parents=True)
    (proc / "sys" / "kernel" / "random" / "boot_id").write_text("boot-alpha\n", encoding="utf-8")

    def write_proc(pid: int, ppid: int, state: str, start: int, comm: str, argv: list[str]) -> None:
        pdir = proc / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00")
        # 22nd field overall (index 19 after `) `) is starttime.
        after_comm = [state, str(ppid)] + ["0"] * 17 + [str(start), "0", "0"]
        (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(after_comm) + "\n", encoding="utf-8")

    write_proc(1, 0, "S", 1, "systemd", ["/sbin/init"])
    write_proc(100, 1, "S", 500, "tmux: server", ["tmux"])
    write_proc(200, 100, "S", 1000, "bash", ["-bash"])
    write_proc(300, 200, "S", 2000, "agy (main)", ["agy"])
    write_proc(400, 300, "S", 3000, "bash", ["bash", "-c", "agr plan ..."])
    write_proc(401, 400, "R", 3005, "agr", ["agr", "plan"])

    # Ancestor walk from CLI parent (400) skips `bash -c` and picks `agy (main)` (300).
    owner = discover_owner_process(400, proc_root=proc)
    assert owner == {"pid": 300, "start_token": "2000", "boot_id": "boot-alpha"}
    assert is_process_alive(owner, proc_root=proc)

    # Ancestor walk without an agent session (e.g. human terminal: 500 `bash -c` -> 200 `-bash` -> 100 `tmux: server`)
    # skips `bash -c` and stops at interactive `-bash` (200) rather than `tmux: server`.
    write_proc(500, 200, "S", 4000, "bash", ["bash", "-c", "agr plan ..."])
    term_owner = discover_owner_process(500, proc_root=proc)
    assert term_owner == {"pid": 200, "start_token": "1000", "boot_id": "boot-alpha"}

    # PID reuse (same PID 300, new starttime 9999) -> dead!
    write_proc(300, 1, "S", 9999, "unrelated", ["sleep", "100"])
    assert not is_process_alive(owner, proc_root=proc)

    # Restore starttime 2000, but change boot_id -> dead!
    write_proc(300, 200, "S", 2000, "agy (main)", ["agy"])
    assert capture_process_identity(300, proc_root=proc) == owner
    (proc / "sys" / "kernel" / "random" / "boot_id").write_text("boot-beta\n", encoding="utf-8")
    assert not is_process_alive(owner, proc_root=proc)


def test_agr_attach_rebinds_owner_pid_and_validates_errors(tmp_path, capsys, monkeypatch):
    repo, _, state_dir, spool_dir = _seed_repo(tmp_path)
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool_dir))
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)
    router.usage_set(
        "codex",
        session_used_pct=10.0,
        session_reset_at="2026-11-30T15:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-06T00:00:00Z",
        now="2026-11-30T10:00:00Z",
    )

    plan = router.plan(
        "agy",
        {
            "decision_id": "5" * 64,
            "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high"},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="CLI worker task",
        now="2026-11-30T10:01:00Z",
    )
    rid = plan["route_id"]

    coordinator = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        rc = main(
            [
                "attach",
                rid[:10],
                "--owner-pid",
                str(coordinator.pid),
                "--config",
                str(cfg),
                "--state-dir",
                str(state_dir),
                "--no-user-config",
                "--now",
                "2026-11-30T10:01:02Z",
                "--json",
            ]
        )
        assert rc == 0
        attached = json.loads(capsys.readouterr().out)
        assert attached["route_id"] == rid
        assert attached["owner_process"]["pid"] == coordinator.pid

        assert router.show_route(rid, all_repos=False)["route_status"] == "routed"

        coordinator.terminate()
        coordinator.wait(timeout=5)
        dead_pid = coordinator.pid
    finally:
        if coordinator.poll() is None:
            coordinator.kill()
            coordinator.wait(timeout=5)

    # The newly attached coordinator exited, making the route stale.
    shown = router.show_route(rid, all_repos=False)
    assert shown["route_status"] == "stale"
    assert shown["owner_process"]["pid"] == dead_pid

    # Attaching a dead PID is refused.
    with pytest.raises(AgRouteError, match="not a running process"):
        router.attach_route(rid, dead_pid)

    # Closing the route succeeds, and attaching to an already-closed route is refused.
    router.close_route(rid, status="cancelled", now="2026-11-30T10:02:00Z")
    with pytest.raises(AgRouteError, match="already closed"):
        router.attach_route(rid, os.getpid())


@pytest.mark.asyncio
async def test_agr_plan_replaces_is_atomic_hands_off_credit_and_tui_supports_stale(tmp_path, capsys, monkeypatch):
    repo, _, state_dir, spool_dir = _seed_repo(tmp_path)
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool_dir))
    cfg = repo / "agroute.toml"
    router = Router(cfg, project=repo, state_directory=state_dir, include_user_config=False)
    # 40% used of 10 USD session ceiling minus default 10% nominal reserve (1.0 USD) -> 5.0 USD available credit.
    router.usage_set(
        "codex",
        session_used_pct=40.0,
        session_reset_at="2026-11-30T15:00:00Z",
        weekly_used_pct=10.0,
        weekly_reset_at="2026-12-06T00:00:00Z",
        now="2026-11-30T10:00:00Z",
    )
    router.usage_set(
        "agy",
        session_used_pct=5.0,
        session_reset_at="2026-11-30T15:00:00Z",
        weekly_used_pct=5.0,
        weekly_reset_at="2026-12-06T00:00:00Z",
        now="2026-11-30T10:00:00Z",
    )

    # `plan1` reserves all 5.0 USD of remaining credit, leaving 0 USD for unrelated routes (`codex` excluded).
    plan1 = router.plan(
        "agy",
        {
            "format": "howhard-decision-v11",
            "decision_id": "6" * 64,
            "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high", "needed_credit_usd": 5.0},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="Initial plan that hits launch error",
        now="2026-11-30T10:01:00Z",
    )
    mid_res = router.candidates("agy", now="2026-11-30T10:01:05Z")
    assert not any(c["model"].startswith("codex/") for c in mid_res["candidates"])

    # 1. Over-budget replacement (`7.5 > 5.0`) fails atomically WITHOUT closing `plan1` or dropping its reservation!
    with pytest.raises(AgRouteError, match="exceeding remaining credit"):
        router.plan(
            "agy",
            {
                "format": "howhard-decision-v11",
                "decision_id": "7" * 64,
                "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high", "needed_credit_usd": 7.5},
                "cap_met": True,
                "needs_review": False,
            },
            replaces=plan1["route_id"],
            now="2026-11-30T10:01:10Z",
        )
    assert router.show_route(plan1["route_id"], all_repos=False)["route_status"] == "routed"
    still_res = router.candidates("agy", now="2026-11-30T10:01:12Z")
    assert not any(c["model"].startswith("codex/") for c in still_res["candidates"])

    # 2. Replacement needing 4.5 USD succeeds via CLI `--replaces` (since `plan1`'s 5.0 USD is handed off, 4.5 <= 5.0)!
    dec2_file = tmp_path / "dec2.json"
    dec2_file.write_text(
        json.dumps(
            {
                "format": "howhard-decision-v11",
                "decision_id": "8" * 64,
                "chosen": {"model": "codex/gpt-6.2-sol", "effort": "high", "needed_credit_usd": 4.5},
                "cap_met": True,
                "needs_review": False,
            }
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert (
        main(
            [
                "plan",
                "--host",
                "agy",
                "--decision",
                str(dec2_file),
                "--replaces",
                plan1["route_id"][:10],
                "--prompt",
                "Replacement plan",
                "--config",
                str(cfg),
                "--state-dir",
                str(state_dir),
                "--no-user-config",
                "--now",
                "2026-11-30T10:01:20Z",
                "--json",
            ]
        )
        == 0
    )
    plan2 = json.loads(capsys.readouterr().out)
    assert plan2["switched_from"] == plan1["route_id"]

    r1 = router.show_route(plan1["route_id"], all_repos=False)
    r2 = router.show_route(plan2["route_id"], all_repos=False)
    assert r1["route_status"] == "switched"
    assert r1["superseded_by"] == plan2["route_id"]
    assert r2["route_status"] == "routed"
    assert r2["switched_from"] == plan1["route_id"]

    # Remaining credit is now 5.0 - 4.5 = 0.5 USD.
    cands_after = router.candidates("agy", include_agents=["codex"], now="2026-11-30T10:01:25Z")["candidates"]
    assert cands_after[0]["credit_budget"]["available_credit_usd"] == pytest.approx(0.5)

    # Re-replacing an already-switched route is refused.
    with pytest.raises(AgRouteError, match="already closed"):
        router.plan(
            "agy",
            {
                "decision_id": "9" * 64,
                "chosen": {"model": "agy/gemini-4-carbon-high", "effort": "high"},
            },
            replaces=plan1["route_id"],
            now="2026-11-30T10:01:30Z",
        )

    # Create one exited route so TUI exercises `routed`, `switched`, and `stale` together.
    short_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        plan_stale = router.plan(
            "agy",
            {
                "decision_id": "a" * 64,
                "chosen": {"model": "agy/gemini-4-argon-high", "effort": "high"},
            },
            pid=short_proc.pid,
            prompt="Crashed coordinator task",
            now="2026-11-30T10:01:40Z",
        )
        short_proc.terminate()
        short_proc.wait(timeout=5)
    finally:
        if short_proc.poll() is None:
            short_proc.kill()
            short_proc.wait(timeout=5)

    snap = router.snapshot(all_repos=False, now="2026-11-30T10:02:00Z")
    assert snap["routed_count"] == 1
    assert snap["observed_count"] == 2

    app = build_app(lambda: snap, refresh_interval=60.0)
    async with app.run_test(size=(130, 28)) as pilot:
        await settle(app, pilot)
        assert "0 working · 0 waiting · 0 finished · 0 exited" in str(app.query_one("#route-subject", Static).render())
        table = app.query_one("#routes", DataTable)
        # The stale route was never launched, so it expired.
        assert table.get_row(plan_stale["route_id"])[0].plain == "expired"

        # Open state filter `s` and verify `Expired` is offered as a filter option.
        await pilot.press("s")
        await pilot.pause()
        options = app.screen.query_one(OptionList)
        prompts = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
        assert "Expired" in prompts and "Abandoned" in prompts
        await pilot.press("escape")
        await pilot.pause()

        # Open `?` help modal and verify `expired` and the `stale` route status are documented.
        await pilot.press("question_mark")
        await pilot.pause()
        help_text = "\n".join(str(s.render()) for s in app.screen.query(Static))
        assert "expired" in help_text and "stale" in help_text
