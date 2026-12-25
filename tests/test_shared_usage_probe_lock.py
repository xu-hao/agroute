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


def _init_project(project_dir: Path) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=project_dir, check=True)
    (project_dir / "agroute.toml").write_text(
        '[agents.codex]\nenabled = false\n[agents.agy]\nenabled = false\n',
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
