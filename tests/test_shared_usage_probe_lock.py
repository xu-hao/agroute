from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _isolated_env(
    tmp_path: Path,
    bin_dir: Path,
    *,
    state_dir: Path | None = None,
    spool_dir: Path | None = None,
) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    xdg_config = tmp_path / "xdg_config"
    xdg_data = tmp_path / "xdg_data"
    spool = spool_dir or (tmp_path / "spool")
    codex_home = tmp_path / "codex_home"
    claude_dir = tmp_path / "claude_config"
    for p in (xdg_config, xdg_data, spool, codex_home, claude_dir):
        p.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_DATA_HOME": str(xdg_data),
        "AGROUTE_SPOOL_DIR": str(spool),
        "CODEX_HOME": str(codex_home),
        "CLAUDE_CONFIG_DIR": str(claude_dir),
    }
    if state_dir is not None:
        env["AGROUTE_STATE_DIR"] = str(state_dir)
    return env


def _write_fake_claude(bin_dir: Path, count_file: Path, *, sleep_seconds: float = 2.0, marker_file: Path | None = None) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "claude"
    marker_code = (
        f"open({str(marker_file)!r}, 'w', encoding='utf-8').write('started\\n')\n"
        if marker_file is not None
        else ""
    )
    body = (
        f"#!{sys.executable}\n"
        "import sys, time\n"
        f"with open({str(count_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{time.monotonic():.6f}\\n')\n"
        f"{marker_code}"
        f"time.sleep({sleep_seconds})\n"
        "sys.stderr.write('simulated probe failure\\n')\n"
        "sys.exit(1)\n"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)


def _init_project(project_dir: Path, *, claude_candidates: bool = False) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=project_dir, check=True)
    claude_section = (
        '[agents.claude]\nnative_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
        if claude_candidates
        else ""
    )
    (project_dir / "agroute.toml").write_text(
        f"{claude_section}[agents.codex]\nenabled = false\n[agents.agy]\nenabled = false\n",
        encoding="utf-8",
    )


def test_four_concurrent_candidates_run_one_claude_probe_and_share_failure(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=2.0)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    agr_bin = str(Path(sys.executable).parent / "agr")

    procs = [
        subprocess.Popen(
            [agr_bin, "candidates", "--json"],
            cwd=project_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    results = [p.communicate(timeout=30) for p in procs]
    for p, (_out, err) in zip(procs, results):
        assert p.returncode == 1
        assert "no recognizable native usage or rate-limit data found for 'claude'" in err
    calls = count_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 4, f"expected 1 holder (2 attempts x 2 claude calls), got {len(calls)}"


# Protects rule: a process killed (SIGKILL) during a check does not block waiting commands.
def test_killed_holder_releases_lock_for_waiter(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    marker_file = tmp_path / "started.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=5.0, marker_file=marker_file)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    agr_bin = str(Path(sys.executable).parent / "agr")

    holder = subprocess.Popen(
        [agr_bin, "candidates", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 15.0
    while not marker_file.exists():
        assert time.monotonic() < deadline, "holder did not start fake claude in time"
        time.sleep(0.05)

    waiter = subprocess.Popen(
        [agr_bin, "candidates", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.2)
    os.kill(holder.pid, signal.SIGKILL)
    holder.wait(timeout=10)

    _out, err = waiter.communicate(timeout=30)
    assert waiter.returncode == 1
    assert "claude" in err
    calls = count_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 5, f"expected holder (1) + waiter takeover (4) = 5 claude calls after SIGKILL, got {len(calls)}"


# Protects rule: explicit `agr usage probe` waits for any in-flight check and runs a new one started after it was called.
def test_explicit_usage_probe_runs_after_in_flight_probe(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    marker_file = tmp_path / "started.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=1.5, marker_file=marker_file)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    agr_bin = str(Path(sys.executable).parent / "agr")

    first = subprocess.Popen(
        [agr_bin, "candidates", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 15.0
    while not marker_file.exists():
        assert time.monotonic() < deadline, "first process did not start fake claude in time"
        time.sleep(0.05)

    explicit_called_at = time.monotonic()
    explicit = subprocess.Popen(
        [agr_bin, "usage", "probe", "--agent", "claude"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    first.communicate(timeout=30)
    explicit.communicate(timeout=30)

    calls = [float(line) for line in count_file.read_text(encoding="utf-8").splitlines()]
    assert len(calls) >= 4, f"expected explicit probe to run its own check, got {len(calls)}"
    assert calls[2] >= explicit_called_at, f"explicit probe started before it was called: {calls}"


# Protects rule: different CLAUDE_CONFIG_DIR logins sharing a spool do not serialize on the same lock.
def test_different_claude_config_dirs_same_spool_do_not_share_lock(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=1.0)

    shared_spool = tmp_path / "shared_spool"
    env1 = _isolated_env(tmp_path / "u1", bin_dir, state_dir=tmp_path / "state1", spool_dir=shared_spool)
    env2 = _isolated_env(tmp_path / "u2", bin_dir, state_dir=tmp_path / "state2", spool_dir=shared_spool)
    env2["XDG_DATA_HOME"] = env1["XDG_DATA_HOME"]
    agr_bin = str(Path(sys.executable).parent / "agr")

    p1 = subprocess.Popen([agr_bin, "candidates", "--json"], cwd=project_dir, env=env1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([agr_bin, "candidates", "--json"], cwd=project_dir, env=env2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p1.communicate(timeout=30)
    p2.communicate(timeout=30)

    calls = count_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 8, f"expected separate probes for different CLAUDE_CONFIG_DIRs with same spool (8 claude calls), got {len(calls)}"


def test_four_concurrent_plan_without_pre_plan_hook_share_one_probe(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=2.0)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    agr_bin = str(Path(sys.executable).parent / "agr")

    decision_file = tmp_path / "decision.json"
    decision_file.write_text('{"decision_id": "d1", "agent": "claude", "model": "claude-sonnet-4-6"}\n', encoding="utf-8")

    procs = [
        subprocess.Popen(
            [agr_bin, "plan", "--decision", str(decision_file), "--prompt", "test", "--json"],
            cwd=project_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    for p in procs:
        _out, err = p.communicate(timeout=30)
        assert p.returncode == 1
        assert "claude" in err

    calls = count_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 4, f"expected 1 holder (4 claude calls) across 4 concurrent agr plan, got {len(calls)}"


def test_hanging_holder_wait_timeout_takes_over_without_recording_lock_failure(tmp_path: Path, monkeypatch) -> None:
    from agroute import usage as usage_mod

    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=0.1)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(usage_mod, "_probe_wait_seconds", lambda _cfg, _name: 0.1)

    from agroute.config import load_config
    cfg = load_config(project=project_dir)
    lock_path = usage_mod._usage_probe_lock_path(cfg, "claude")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Hold the lock in another process for 1.0s while waiter's limit is 0.1s.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import fcntl, time; f=open({str(lock_path)!r}, 'a+b'); fcntl.flock(f, fcntl.LOCK_EX); time.sleep(1.0)",
        ]
    )
    try:
        time.sleep(0.15)
        usage_mod.ensure_fresh_usage(cfg, ["claude"])
        store = usage_mod.read_store(cfg)
        err = (store["agents"]["claude"].get("probe") or {}).get("error") or ""
        assert "another process holds" not in err, f"lock timeout should not be recorded as probe failure: {err!r}"
    finally:
        holder.terminate()
        holder.wait(timeout=5)


# Protects rule: Ctrl-C (SIGINT) ends a waiting command immediately instead of waiting for the lock timeout.
def test_sigint_while_waiting_ends_immediately(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    marker_file = tmp_path / "started.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=10.0, marker_file=marker_file)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    agr_bin = str(Path(sys.executable).parent / "agr")

    holder = subprocess.Popen(
        [agr_bin, "candidates", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not marker_file.exists():
            assert time.monotonic() < deadline
            time.sleep(0.05)

        waiter = subprocess.Popen(
            [agr_bin, "candidates", "--json"],
            cwd=project_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.2)
        t0 = time.monotonic()
        os.kill(waiter.pid, signal.SIGINT)
        waiter.wait(timeout=5)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"expected SIGINT to end waiter at once, took {elapsed:.2f}s"
        assert waiter.returncode != 0
    finally:
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait(timeout=5)


def test_tui_probe_manual_false_rechecks_after_lock(tmp_path: Path, monkeypatch) -> None:
    import threading
    from agroute import usage as usage_mod
    from agroute.config import load_config
    from agroute.router import Router

    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=0.1)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    cfg = load_config(project=project_dir)
    probe_calls = []

    def fake_probe(config, agent=None, *, now=None, pending_refresh=None, contained=False, host=None, _probe_locked=False):
        probe_calls.append(agent)
        time.sleep(0.3)
        now_iso = usage_mod.format_timestamp(usage_mod._now_utc(now))
        with usage_mod._usage_update(config, usage_mod._now_utc(now), pending_refresh, probed=agent) as store:
            ag = store["agents"][agent]
            ag["session_5h"] = {"used_pct": 10.0, "reset_at": "2099-01-01T00:00:00Z", "observed_at": now_iso}
            ag["weekly_7d"] = {"used_pct": 20.0, "reset_at": "2099-01-02T00:00:00Z", "observed_at": now_iso}
            ag["updated_at"] = now_iso
            ag["source"] = "probe"
            usage_mod.write_store(config, store)
        return {agent: ag}

    monkeypatch.setattr("agroute.router.probe_usage", fake_probe)

    t1 = threading.Thread(target=lambda: Router(project=project_dir).tui_probe(manual=False))
    t2 = threading.Thread(target=lambda: Router(project=project_dir).tui_probe(manual=False))
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(probe_calls) == 1, f"expected second tui_probe(manual=False) to skip after first succeeded, got {probe_calls}"


def _write_success_fake_claude(
    bin_dir: Path,
    count_file: Path,
    *,
    sleep_seconds: float = 0.0,
    marker_file: Path | None = None,
    session_pct: float = 0.1,
    weekly_pct: float = 0.2,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "claude"
    marker_code = (
        f"open({str(marker_file)!r}, 'w', encoding='utf-8').write('started\\n')\n"
        if marker_file is not None
        else ""
    )
    body = (
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "from datetime import datetime, timedelta, timezone\n"
        "argv = sys.argv[1:]\n"
        "if argv[:2] == ['auth', 'status']:\n"
        "    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'subscriptionType': 'pro'}))\n"
        "    sys.exit(0)\n"
        f"with open({str(count_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{time.monotonic():.6f}\\n')\n"
        f"{marker_code}"
        f"time.sleep({sleep_seconds})\n"
        "now = datetime.now(timezone.utc)\n"
        "s5 = (now + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')\n"
        "w7 = (now + timedelta(days=3)).isoformat().replace('+00:00', 'Z')\n"
        f"print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'allowed', 'rateLimitType': 'five_hour', 'utilization': {session_pct}, 'resetsAt': s5}}}}))\n"
        f"print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'allowed', 'rateLimitType': 'seven_day', 'utilization': {weekly_pct}, 'resetsAt': w7}}}}))\n"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)


def test_stale_optional_scoped_window_does_not_loop_and_shares_attempt(tmp_path: Path, monkeypatch) -> None:
    import threading
    from agroute import usage as usage_mod
    from agroute.adapters import get_adapter
    from agroute.config import load_config

    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    cfg = load_config(project=project_dir)
    fresh = "2026-11-09T12:00:00Z"
    stale_tier = "2026-11-09T10:00:00Z"
    with usage_mod._usage_locked(cfg):
        store = usage_mod._read_raw_store(cfg)
        ag = store["agents"]["claude"]
        ag["session_5h"] = {"used_pct": 10.0, "reset_at": "2026-11-09T17:00:00Z", "observed_at": fresh, "measured_at": fresh}
        ag["weekly_7d"] = {"used_pct": 20.0, "reset_at": "2026-11-15T17:00:00Z", "observed_at": fresh, "measured_at": fresh}
        ag["tiers"]["fable-5h"] = {"used_pct": 5.0, "reset_at": "2026-11-09T11:00:00Z", "observed_at": stale_tier, "measured_at": stale_tier}
        ag["updated_at"] = fresh
        ag["source"] = "probe"
        usage_mod.write_store(cfg, store)

    calls = []
    calls_lock = threading.Lock()

    def slow_partial_probe(cwd, now=None):
        with calls_lock:
            calls.append(1)
        time.sleep(0.2)
        return {
            "session_5h": {"used_pct": 12.0, "reset_at": "2026-11-09T17:00:00Z"},
            "weekly_7d": {"used_pct": 22.0, "reset_at": "2026-11-15T17:00:00Z"},
        }

    monkeypatch.setattr(get_adapter("claude"), "probe_usage", slow_partial_probe)

    errors = []

    def run_one():
        try:
            usage_mod.ensure_fresh_usage(cfg, ["claude"], host="claude", now=fresh)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    t1 = threading.Thread(target=run_one, daemon=True)
    t2 = threading.Thread(target=run_one, daemon=True)
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive(), "ensure_fresh_usage hung on stale optional scoped window"
    assert not errors, f"unexpected errors: {errors}"
    assert len(calls) == 1, f"expected 1 shared refresh for stale optional tier, got {len(calls)}"


def test_candidates_then_plan_with_pre_plan_hook_shares_one_probe(tmp_path: Path) -> None:
    import json

    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=project_dir, check=True)
    hook_script = tmp_path / "hook.py"
    hook_script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    (project_dir / "agroute.toml").write_text(
        "[hooks]\n"
        f"pre_plan = [{sys.executable!r}, {str(hook_script)!r}]\n"
        "[agents.claude]\n"
        'native_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
        "[agents.codex]\nenabled = false\n"
        "[agents.agy]\nenabled = false\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    marker_file = tmp_path / "started.txt"
    _write_success_fake_claude(bin_dir, count_file, sleep_seconds=1.2, marker_file=marker_file)

    state_dir = tmp_path / "state"
    env = _isolated_env(tmp_path, bin_dir, state_dir=state_dir)
    agr_bin = str(Path(sys.executable).parent / "agr")
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from agroute import Router; "
                f"Router(project={str(project_dir)!r}, state_directory={str(state_dir)!r}, include_user_config=False).config_trust()"
            ),
        ],
        cwd=project_dir,
        env=env,
        check=True,
    )
    decision_file = tmp_path / "decision.json"
    decision_file.write_text(
        json.dumps(
            {
                "format": "howhard-routing-decision-v1",
                "decision_id": "d-cand-first",
                "chosen": {
                    "agent": "claude",
                    "model": "claude/claude-sonnet-4-6",
                    "effort": "medium",
                    "surface": "native",
                    "cell": "claude/claude-sonnet-4-6/medium",
                },
                "needs_review": False,
            }
        ),
        encoding="utf-8",
    )

    cand = subprocess.Popen(
        [agr_bin, "candidates", "--host", "claude", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    while not marker_file.exists():
        assert time.monotonic() < deadline, "candidates did not start fake claude in time"
        time.sleep(0.05)

    plan = subprocess.Popen(
        [agr_bin, "plan", "--host", "claude", "--decision", str(decision_file), "--prompt", "hi", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _cand_out, cand_err = cand.communicate(timeout=30)
    _plan_out, plan_err = plan.communicate(timeout=30)

    assert cand.returncode == 0, f"candidates failed: {cand_err}"
    assert plan.returncode == 0, f"plan failed: {plan_err}"
    calls = count_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1, f"expected plan to reuse candidates' stored probe result, got {len(calls)} calls"


def test_fifo_lock_file_does_not_hang_and_runs_unlocked(tmp_path: Path, monkeypatch) -> None:
    import json
    from agroute import usage as usage_mod
    from agroute.config import load_config

    for mode in (0o644, 0o444):
        case_dir = tmp_path / f"fifo_{mode:o}"
        project_dir = case_dir / "project"
        _init_project(project_dir, claude_candidates=True)
        bin_dir = case_dir / "bin"
        count_file = case_dir / "claude_calls.txt"
        _write_success_fake_claude(bin_dir, count_file, sleep_seconds=0.05)

        state_dir = case_dir / "state"
        env = _isolated_env(case_dir, bin_dir, state_dir=state_dir)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        cfg = load_config(project=project_dir)
        lock_path = usage_mod._usage_probe_lock_path(cfg, "claude")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(lock_path)
        os.chmod(lock_path, mode)

        agr_bin = str(Path(sys.executable).parent / "agr")
        proc = subprocess.run(
            [agr_bin, "candidates", "--host", "claude", "--json"],
            cwd=project_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert proc.returncode == 0, f"FIFO mode {mode:o} failed: {proc.stderr}"
        payload = json.loads(proc.stdout)
        assert payload["candidates"]


def test_unsupported_flock_runs_check_without_crashing(tmp_path: Path, monkeypatch) -> None:
    import errno
    import fcntl
    from agroute import usage as usage_mod
    from agroute.adapters import get_adapter
    from agroute.config import load_config

    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    cfg = load_config(project=project_dir)
    probe_lock = usage_mod._usage_probe_lock_path(cfg, "claude")
    real_flock = fcntl.flock
    probe_lock_attempts = []

    def no_flock_on_probe_lock(handle, op):
        if Path(os.readlink(f"/proc/self/fd/{handle.fileno()}")) == probe_lock:
            probe_lock_attempts.append(op)
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")
        return real_flock(handle, op)

    monkeypatch.setattr(fcntl, "flock", no_flock_on_probe_lock)
    called = []
    monkeypatch.setattr(
        get_adapter("claude"),
        "probe_usage",
        lambda cwd, now=None: (
            called.append(1)
            or {
                "session_5h": {"used_pct": 10.0, "reset_at": "2099-01-01T00:00:00Z"},
                "weekly_7d": {"used_pct": 20.0, "reset_at": "2099-01-02T00:00:00Z"},
            }
        ),
    )
    usage_mod.ensure_fresh_usage(cfg, ["claude"], host="claude")
    assert probe_lock_attempts, "expected flock to be attempted on the usage probe lock"
    assert len(called) == 1


def test_tui_probe_manual_false_shares_failure_across_waiters(tmp_path: Path, monkeypatch) -> None:
    import threading
    from agroute import usage as usage_mod
    from agroute.config import load_config
    from agroute.router import Router
    from agroute.validation import AgRouteError

    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    load_config(project=project_dir)
    probe_calls = []

    def failing_probe(config, agent=None, *, now=None, pending_refresh=None, contained=False, host=None, _probe_locked=False):
        probe_calls.append(agent)
        time.sleep(0.3)
        exc = AgRouteError("simulated tui probe failure")
        usage_mod._record_probe_failure(config, agent, exc, now, pending_refresh=pending_refresh)
        raise exc

    monkeypatch.setattr("agroute.router.probe_usage", failing_probe)

    t1 = threading.Thread(target=lambda: Router(project=project_dir).tui_probe(manual=False))
    t2 = threading.Thread(target=lambda: Router(project=project_dir).tui_probe(manual=False))
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(probe_calls) == 1, f"expected second tui_probe(manual=False) to reuse failure, got {probe_calls}"


def test_waiter_does_not_claim_two_attempts_after_single_timeout_attempt(tmp_path: Path, monkeypatch) -> None:
    import threading
    from agroute import usage as usage_mod
    from agroute.adapters import get_adapter
    from agroute.config import load_config
    from agroute.validation import AgRouteProbeTimeoutError

    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    cfg = load_config(project=project_dir)
    # Seed a stale subscription refusal so we also verify PR #369 refusal naming in waiter.
    stale_obs = "2026-11-09T10:00:00Z"
    now_iso = "2026-11-09T12:00:00Z"
    with usage_mod._usage_locked(cfg):
        store = usage_mod._read_raw_store(cfg)
        ag = store["agents"]["claude"]
        ag["availability"] = {
            "status": "rejected",
            "used_pct": None,
            "reset_at": "2026-11-10T12:00:00Z",
            "observed_at": stale_obs,
            "error": "billing past due",
        }
        ag["updated_at"] = stale_obs
        ag["source"] = "ingest"
        usage_mod.write_store(cfg, store)

    calls = []

    def timeout_once(cwd, now=None):
        calls.append(1)
        time.sleep(0.25)
        raise AgRouteProbeTimeoutError("usage probe: claude /usage timed out after 0.2 seconds")

    monkeypatch.setattr(get_adapter("claude"), "probe_usage", timeout_once)
    results = {}

    errors = []

    def run_one(idx):
        try:
            _, failures = usage_mod.ensure_fresh_usage(cfg, ["claude"], host="claude", now=now_iso)
            results[idx] = failures.get("claude", "")
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run_one, args=(0,))
    t2 = threading.Thread(target=run_one, args=(1,))
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors, f"unexpected errors: {errors}"
    assert len(calls) == 1
    assert set(results) == {0, 1}
    for idx, msg in results.items():
        assert "after 2 attempts" not in msg, f"caller {idx} falsely claimed 2 attempts: {msg}"
        assert "subscription refused 2 hours ago" in msg, f"caller {idx} missed stored refusal: {msg}"
        assert "timed out after 0.2 seconds" in msg, f"caller {idx} missed timeout detail: {msg}"


# Protects rule: local Claude numbers for one login are never replaced by another login's check via live_usage_cache.json (#378).
def test_shared_cache_does_not_overwrite_other_claude_login_local_store(tmp_path: Path) -> None:
    import json
    from datetime import datetime, timedelta, timezone

    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    _init_project(repo1, claude_candidates=True)
    _init_project(repo2, claude_candidates=True)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    _write_success_fake_claude(bin_dir, count_file, sleep_seconds=0.0, session_pct=0.11, weekly_pct=0.11)

    shared_spool = tmp_path / "spool"
    env1 = _isolated_env(tmp_path / "u1", bin_dir, state_dir=tmp_path / "state1", spool_dir=shared_spool)
    env2 = _isolated_env(tmp_path / "u2", bin_dir, state_dir=tmp_path / "state2", spool_dir=shared_spool)
    env2["XDG_DATA_HOME"] = env1["XDG_DATA_HOME"]
    agr_bin = str(Path(sys.executable).parent / "agr")

    earlier = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    seeded = subprocess.run(
        [
            agr_bin, "usage", "set", "--agent", "claude",
            "--session-used-pct", "88", "--weekly-used-pct", "88",
            "--now", earlier,
        ],
        cwd=repo2,
        env=env2,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert seeded.returncode == 0, f"failed to seed login 2 store: {seeded.stderr}"

    probed = subprocess.run(
        [agr_bin, "usage", "probe", "--agent", "claude", "--json"],
        cwd=repo1,
        env=env1,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert probed.returncode == 0, f"login 1 probe failed: {probed.stderr}"

    shown = subprocess.run(
        [agr_bin, "usage", "show", "--agent", "claude", "--json"],
        cwd=repo2,
        env=env2,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert shown.returncode == 0, f"login 2 usage show failed: {shown.stderr}"
    claude_state = json.loads(shown.stdout)["agents"]["claude"]
    assert claude_state["session_5h"]["used_pct"] == 88.0, (
        f"login 2 saw login 1's shared cache value: {claude_state['session_5h']}"
    )
    assert claude_state["weekly_7d"]["used_pct"] == 88.0, (
        f"login 2 saw login 1's shared cache value: {claude_state['weekly_7d']}"
    )


def test_probe_wait_seconds_matches_real_agent_limits(tmp_path: Path, monkeypatch) -> None:
    from agroute import usage as usage_mod
    from agroute.config import load_config

    project_dir = tmp_path / "project"
    _init_project(project_dir)
    env = _isolated_env(tmp_path, tmp_path / "bin", state_dir=tmp_path / "state")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg = load_config(project=project_dir)

    assert usage_mod._probe_wait_seconds(cfg, "claude") == 2 * (2 * 60 + 3 * 5)
    assert usage_mod._probe_wait_seconds(cfg, "agy") == 2 * (15 + 6 + 3)
    assert usage_mod._probe_wait_seconds(cfg, "codex") == 2 * (15 + 4)

    (project_dir / "agroute.toml").write_text(
        '[agents.codex]\nusage_probe_cmd = ["echo", "ok"]\n',
        encoding="utf-8",
    )
    custom_cfg = load_config(project=project_dir)
    assert usage_mod._probe_wait_seconds(custom_cfg, "codex") == 2 * 15


def test_wait_notice_printed_once_on_stderr_after_two_seconds(tmp_path: Path, monkeypatch, capsys) -> None:
    import json
    from agroute import usage as usage_mod
    from agroute.config import load_config

    project_dir = tmp_path / "project"
    _init_project(project_dir, claude_candidates=True)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    marker_file = tmp_path / "started.txt"
    _write_success_fake_claude(bin_dir, count_file, sleep_seconds=2.8, marker_file=marker_file)

    env = _isolated_env(tmp_path, bin_dir, state_dir=tmp_path / "state")
    agr_bin = str(Path(sys.executable).parent / "agr")

    first = subprocess.Popen(
        [agr_bin, "candidates", "--host", "claude", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    while not marker_file.exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)

    waiter = subprocess.Popen(
        [agr_bin, "candidates", "--host", "claude", "--json"],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    first.communicate(timeout=30)
    w_out, w_err = waiter.communicate(timeout=30)
    assert waiter.returncode == 0, f"waiter failed: {w_err}"
    assert json.loads(w_out)["candidates"], "stdout must stay clean JSON"
    notice_lines = [line for line in w_err.splitlines() if "waiting" in line.lower()]
    assert len(notice_lines) == 1, f"expected exactly one stderr waiting notice, got {w_err!r}"

    # Hooks (AGROUTE_IN_PRE_PLAN=1) and tui_probe suppress the stderr waiting notice.
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg = load_config(project=project_dir)
    lock_path = usage_mod._usage_probe_lock_path(cfg, "claude")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import fcntl, time; f=open({str(lock_path)!r}, 'a+b'); fcntl.flock(f, fcntl.LOCK_EX); time.sleep(2.4)",
        ]
    )
    try:
        time.sleep(0.15)
        monkeypatch.setenv("AGROUTE_IN_PRE_PLAN", "1")
        with usage_mod._usage_probe_locked(cfg, "claude"):
            pass
        assert capsys.readouterr().err == ""
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    # tui_probe suppresses the stderr waiting notice even outside pre_plan.
    holder2 = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import fcntl, time; f=open({str(lock_path)!r}, 'a+b'); fcntl.flock(f, fcntl.LOCK_EX); time.sleep(2.4)",
        ]
    )
    try:
        time.sleep(0.15)
        monkeypatch.delenv("AGROUTE_IN_PRE_PLAN", raising=False)
        from agroute.router import Router
        Router(project=project_dir).tui_probe(manual=False)
        assert capsys.readouterr().err == ""
    finally:
        holder2.terminate()
        holder2.wait(timeout=5)
