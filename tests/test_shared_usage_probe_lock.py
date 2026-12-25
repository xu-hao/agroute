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
    errors = []
    for p, (_out, err) in zip(procs, results):
        assert p.returncode == 1
        assert "claude" in err
        errors.append(err.strip())

    assert len(set(errors)) == 1, f"expected identical failure reason, got {errors}"
    calls = count_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2, f"expected 1 probe_usage (2 claude invocations: /usage + one-turn fallback), got {len(calls)}"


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
    assert len(calls) == 3, f"expected holder (1) + waiter takeover (2) = 3 claude calls after SIGKILL, got {len(calls)}"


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
    assert len(calls) == 4, f"expected 2 probe_usage runs (4 claude calls), got {len(calls)}"
    assert calls[2] >= explicit_called_at, f"explicit probe started before it was called: {calls}"


def test_different_spool_dirs_do_not_share_probe(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    _init_project(project_dir)
    bin_dir = tmp_path / "bin"
    count_file = tmp_path / "claude_calls.txt"
    _write_fake_claude(bin_dir, count_file, sleep_seconds=1.0)

    env1 = _isolated_env(tmp_path / "u1", bin_dir, state_dir=tmp_path / "state1", spool_dir=tmp_path / "spool1")
    env2 = _isolated_env(tmp_path / "u2", bin_dir, state_dir=tmp_path / "state2", spool_dir=tmp_path / "spool2")
    agr_bin = str(Path(sys.executable).parent / "agr")

    p1 = subprocess.Popen([agr_bin, "candidates", "--json"], cwd=project_dir, env=env1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([agr_bin, "candidates", "--json"], cwd=project_dir, env=env2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p1.communicate(timeout=30)
    p2.communicate(timeout=30)

    calls = count_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 4, f"expected separate probes for different spool dirs (4 claude calls), got {len(calls)}"
