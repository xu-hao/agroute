from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


def _isolated_env(
    tmp_path: Path,
    bin_dir: Path,
    *,
    state_dir: Path | None = None,
    spool_dir: Path | None = None,
    disable_spool: bool = False,
) -> dict[str, str]:
    home = tmp_path / "home"
    xdg_config = tmp_path / "xdg_config"
    xdg_data = tmp_path / "xdg_data"
    codex_home = tmp_path / "codex_home"
    claude_dir = tmp_path / "claude_config"
    dirs = [home, xdg_config, xdg_data, codex_home, claude_dir]
    if spool_dir is None and not disable_spool and state_dir is None:
        spool_dir = tmp_path / "spool"
    if spool_dir is not None:
        dirs.append(spool_dir)
    for p in dirs:
        p.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_DATA_HOME": str(xdg_data),
        "CODEX_HOME": str(codex_home),
        "CLAUDE_CONFIG_DIR": str(claude_dir),
    }
    if spool_dir is not None:
        env["AGROUTE_SPOOL_DIR"] = str(spool_dir)
    if state_dir is not None:
        env["AGROUTE_STATE_DIR"] = str(state_dir)
    if disable_spool:
        env["AGROUTE_DISABLE_SPOOL"] = "1"
    return env


def _agr_bin() -> str:
    return str(Path(sys.executable).parent / "agr")


def _init_project(
    project_dir: Path,
    *,
    git: bool = True,
    extra_toml: str = "",
    claude_candidates: bool = True,
    enable_codex: bool = False,
    enable_agy: bool = False,
) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    if git:
        subprocess.run(["git", "init", "-q"], cwd=project_dir, check=True)
    lines = []
    if claude_candidates:
        lines.append(
            '[agents.claude]\n'
            'native_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
            'cli_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
        )
    if not enable_codex:
        lines.append("[agents.codex]\nenabled = false\n")
    else:
        lines.append(
            '[agents.codex]\n'
            'native_candidates = [{model = "gpt-6.2-sol", effort = "medium"}]\n'
            'cli_candidates = [{model = "gpt-6.2-sol", effort = "medium"}]\n'
        )
    if not enable_agy:
        lines.append("[agents.agy]\nenabled = false\n")
    else:
        lines.append(
            '[agents.agy]\n'
            'native_candidates = [{model = "gemini-4-carbon-high", effort = "high"}]\n'
            'cli_candidates = [{model = "gemini-4-carbon-high", effort = "high"}]\n'
        )
    if extra_toml:
        lines.append(extra_toml.rstrip() + "\n")
    (project_dir / "agroute.toml").write_text("".join(lines), encoding="utf-8")


def _write_fake_claude(
    bin_dir: Path,
    count_file: Path,
    *,
    mode: str = "success",
    sleep_seconds: float = 0.0,
    marker_file: Path | None = None,
    session_pct: float = 0.11,
    weekly_pct: float = 0.22,
    script_body: str | None = None,
) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "claude"
    if script_body is not None:
        script.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
        script.chmod(0o755)
        return script
    marker = (
        f"open({str(marker_file)!r}, 'w', encoding='utf-8').write('1\\n')\n"
        if marker_file is not None
        else ""
    )
    if mode == "auth_expired":
        auth_marker = f"    {marker}" if marker else ""
        action = (
            "if argv[:2] == ['auth', 'status']:\n"
            f"    with open({str(count_file)!r}, 'a', encoding='utf-8') as f:\n"
            "        f.write(f'{time.monotonic():.6f}\\n')\n"
            f"{auth_marker}"
            "    if '--text' in argv:\n"
            "        print('Login expired')\n"
            "    else:\n"
            f"        time.sleep({sleep_seconds})\n"
            "        print(json.dumps({'loggedIn': False, 'authMethod': 'claude.ai'}))\n"
            "    sys.exit(0)\n"
        )
    else:
        action = (
            "if argv[:2] == ['auth', 'status']:\n"
            "    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'subscriptionType': 'pro'}))\n"
            "    sys.exit(0)\n"
        )
    if mode == "fail":
        outcome = "sys.stderr.write('simulated probe failure\\n')\nsys.exit(1)\n"
    elif mode == "timeout":
        outcome = "time.sleep(120)\n"
    else:
        outcome = (
            "now = datetime.now(timezone.utc)\n"
            "s5 = (now + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')\n"
            "w7 = (now + timedelta(days=3)).isoformat().replace('+00:00', 'Z')\n"
            f"print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'allowed', 'rateLimitType': 'five_hour', 'utilization': {session_pct}, 'resetsAt': s5}}}}))\n"
            f"print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'allowed', 'rateLimitType': 'seven_day', 'utilization': {weekly_pct}, 'resetsAt': w7}}}}))\n"
        )
    body = (
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "from datetime import datetime, timedelta, timezone\n"
        "argv = sys.argv[1:]\n"
        f"{action}"
        f"with open({str(count_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{time.monotonic():.6f}\\n')\n"
        f"{marker}"
        f"time.sleep({sleep_seconds})\n"
        f"{outcome}"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _write_fake_codex(bin_dir: Path, count_file: Path, *, sleep_seconds: float = 0.0, marker_file: Path | None = None) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "codex"
    marker = (
        f"open({str(marker_file)!r}, 'w', encoding='utf-8').write('1\\n')\n"
        if marker_file is not None
        else ""
    )
    body = (
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "from datetime import datetime, timedelta, timezone\n"
        "if sys.argv[1:2] != ['app-server']:\n"
        "    sys.exit(1)\n"
        f"with open({str(count_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{time.monotonic():.6f}\\n')\n"
        f"{marker}"
        f"time.sleep({sleep_seconds})\n"
        "now = datetime.now(timezone.utc)\n"
        "r5 = int((now + timedelta(hours=3)).timestamp())\n"
        "r7 = int((now + timedelta(days=3)).timestamp())\n"
        "for line in sys.stdin:\n"
        "    try:\n"
        "        msg = json.loads(line)\n"
        "    except ValueError:\n"
        "        continue\n"
        "    if msg.get('id') == 2:\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {'rateLimits': {'planType': 'pro', 'primary': {'usedPercent': 15, 'windowDurationMins': 300, 'resetsAt': r5}, 'secondary': {'usedPercent': 25, 'windowDurationMins': 10080, 'resetsAt': r7}}}}), flush=True)\n"
        "        break\n"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _write_fake_agy(bin_dir: Path, count_file: Path, *, sleep_seconds: float = 0.0) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "agy"
    body = (
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "from datetime import datetime, timedelta, timezone\n"
        "if '/usage' not in sys.argv:\n"
        "    sys.exit(0)\n"
        f"with open({str(count_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{time.monotonic():.6f}\\n')\n"
        f"time.sleep({sleep_seconds})\n"
        "now = datetime.now(timezone.utc)\n"
        "r5 = (now + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')\n"
        "r7 = (now + timedelta(days=3)).isoformat().replace('+00:00', 'Z')\n"
        "print(json.dumps({'session_5h': {'used_pct': 12, 'reset_at': r5}, 'weekly_7d': {'used_pct': 22, 'reset_at': r7}}))\n"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _normalize_output(text: str) -> str:
    # Strip dynamic timestamps/uuids only for apples-to-apples comparison with a single command.
    text = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "<TS>", text)
    return text


def _count_lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


@pytest.mark.parametrize("mode", ["success", "fail", "auth_expired"])
def test_four_concurrent_candidates_match_single_command(tmp_path: Path, mode: str) -> None:
    single_dir = tmp_path / "single"
    quad_dir = tmp_path / "quad"
    _init_project(single_dir / "proj")
    _init_project(quad_dir / "proj")

    single_calls = single_dir / "calls.txt"
    quad_calls = quad_dir / "calls.txt"
    _write_fake_claude(single_dir / "bin", single_calls, mode=mode, sleep_seconds=0.1)
    _write_fake_claude(quad_dir / "bin", quad_calls, mode=mode, sleep_seconds=3.0)
    single_env = _isolated_env(single_dir, single_dir / "bin")
    quad_env = _isolated_env(quad_dir, quad_dir / "bin")

    solo = subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=single_dir / "proj", env=single_env, capture_output=True, text=True, timeout=60,
    )
    procs = [
        subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--json"],
            cwd=quad_dir / "proj", env=quad_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(4)
    ]
    results = [(p.communicate(timeout=60), p.returncode) for p in procs]

    expected_calls = _count_lines(single_calls)
    actual_calls = _count_lines(quad_calls)
    assert expected_calls > 0, f"{mode}: single command did not record any calls"
    assert actual_calls == expected_calls, f"{mode}: expected {expected_calls} call(s), got {actual_calls}"
    for (out, err), rc in results:
        assert rc == solo.returncode, f"{mode}: rc {rc} != {solo.returncode}, err={err}"
        if rc == 0:
            assert json.loads(out)["candidates"] == json.loads(solo.stdout)["candidates"]
        else:
            wait_lines = [line for line in err.splitlines() if "waiting for another" in line]
            assert len(wait_lines) <= 1, f"expected at most 1 wait notice, got {err!r}"
            cleaned_err = "\n".join(line for line in err.splitlines() if "waiting for another" not in line) + ("\n" if err.endswith("\n") else "")
            assert _normalize_output(cleaned_err) == _normalize_output(solo.stderr)


def test_four_concurrent_optional_tier_failure_matches_single_command(tmp_path: Path) -> None:
    now_dt = datetime.now(timezone.utc)
    fresh = now_dt.isoformat().replace("+00:00", "Z")
    stale = (now_dt - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    r5 = (now_dt + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    r7 = (now_dt + timedelta(days=3)).isoformat().replace("+00:00", "Z")
    expired = (now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    def seed(proj: Path, env: dict[str, str]) -> None:
        code = (
            "from pathlib import Path\n"
            "from agroute.config import load_config\n"
            "from agroute import usage as u\n"
            f"cfg = load_config(project=Path({str(proj)!r}))\n"
            "with u._usage_locked(cfg):\n"
            "    s = u._read_raw_store(cfg)\n"
            "    ag = s['agents']['claude']\n"
            f"    ag['session_5h'] = {{'used_pct': 10.0, 'reset_at': {r5!r}, 'observed_at': {fresh!r}, 'measured_at': {fresh!r}}}\n"
            f"    ag['weekly_7d'] = {{'used_pct': 20.0, 'reset_at': {r7!r}, 'observed_at': {fresh!r}, 'measured_at': {fresh!r}}}\n"
            f"    ag['tiers']['fable-5h'] = {{'used_pct': 5.0, 'reset_at': {expired!r}, 'observed_at': {stale!r}, 'measured_at': {stale!r}}}\n"
            f"    ag['updated_at'] = {fresh!r}\n"
            "    ag['source'] = 'probe'\n"
            "    u.write_store(cfg, s)\n"
        )
        subprocess.run([sys.executable, "-c", code], cwd=proj, env=env, check=True)

    single_dir = tmp_path / "single"
    quad_dir = tmp_path / "quad"
    _init_project(single_dir / "proj")
    _init_project(quad_dir / "proj")
    single_calls = single_dir / "calls.txt"
    quad_calls = quad_dir / "calls.txt"
    _write_fake_claude(single_dir / "bin", single_calls, mode="fail", sleep_seconds=0.1)
    _write_fake_claude(quad_dir / "bin", quad_calls, mode="fail", sleep_seconds=3.0)
    single_env = _isolated_env(single_dir, single_dir / "bin")
    quad_env = _isolated_env(quad_dir, quad_dir / "bin")
    seed(single_dir / "proj", single_env)
    seed(quad_dir / "proj", quad_env)

    solo = subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=single_dir / "proj", env=single_env, capture_output=True, text=True, timeout=60,
    )
    procs = [
        subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--json"],
            cwd=quad_dir / "proj", env=quad_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(4)
    ]
    results = [(p.communicate(timeout=60), p.returncode) for p in procs]

    assert solo.returncode == 0
    assert _count_lines(quad_calls) == _count_lines(single_calls)
    for (out, err), rc in results:
        assert rc == 0, f"expected rc=0, got {rc}: {err}"
        assert json.loads(out)["candidates"] == json.loads(solo.stdout)["candidates"]


@pytest.mark.parametrize("kind", ["state_dir_no_spool", "disable_spool"])
def test_no_shared_cache_writes_no_lock_and_recovers_after_kill(tmp_path: Path, kind: str) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    marker = tmp_path / "started.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=1.2, marker_file=marker)
    state_dir = (tmp_path / "state") if kind == "state_dir_no_spool" else None
    env = _isolated_env(
        tmp_path, tmp_path / "bin",
        state_dir=state_dir,
        disable_spool=(kind == "disable_spool"),
    )

    p1 = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    p2 = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    _o1, e1 = p1.communicate(timeout=60)
    _o2, e2 = p2.communicate(timeout=60)
    assert p1.returncode == 0, f"p1 failed: {e1}"
    assert p2.returncode == 0, f"p2 failed: {e2}"
    assert _count_lines(calls) == 2

    check_dir = state_dir if state_dir is not None else proj / ".git" / "agroute"
    assert not list(check_dir.glob("usage_probe_*.lock"))

    # SIGKILL on a fresh store must not leave a lock file blocking later commands.
    fresh_dir = tmp_path / "fresh"
    fresh_proj = fresh_dir / "proj"
    _init_project(fresh_proj)
    fresh_marker = fresh_dir / "started.txt"
    _write_fake_claude(fresh_dir / "bin", fresh_dir / "calls.txt", sleep_seconds=5.0, marker_file=fresh_marker)
    fresh_state = (fresh_dir / "state") if kind == "state_dir_no_spool" else None
    fresh_env = _isolated_env(
        fresh_dir, fresh_dir / "bin",
        state_dir=fresh_state,
        disable_spool=(kind == "disable_spool"),
    )
    victim = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=fresh_proj, env=fresh_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    dl = time.monotonic() + 60.0
    while not fresh_marker.exists():
        assert time.monotonic() < dl
        time.sleep(0.05)
    os.kill(victim.pid, signal.SIGKILL)
    victim.wait(timeout=60)
    _write_fake_claude(fresh_dir / "bin", fresh_dir / "calls.txt", sleep_seconds=0.0)
    nxt = subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=fresh_proj, env=fresh_env, capture_output=True, text=True, timeout=60,
    )
    assert nxt.returncode == 0, f"command after SIGKILL failed: {nxt.stderr}"


def test_project_outside_git_shares_one_probe(tmp_path: Path) -> None:
    proj = tmp_path / "plain_dir"
    _init_project(proj, git=False)
    calls = tmp_path / "calls.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=1.2)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    procs = [
        subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--json"],
            cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(3)
    ]
    for p in procs:
        _out, err = p.communicate(timeout=60)
        assert p.returncode == 0, f"outside-git command failed: {err}"
    assert _count_lines(calls) == 1


def test_unapproved_usage_probe_cmd_fails_for_all_waiters(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    marker = tmp_path / "custom_ran.txt"
    script = tmp_path / "probe.py"
    script.write_text(f"open({str(marker)!r}, 'w').write('ran\\n')\n", encoding="utf-8")
    _init_project(
        proj,
        extra_toml=f'usage_probe_cmd = [{sys.executable!r}, {str(script)!r}]\n',
        claude_candidates=False,
    )
    (proj / "agroute.toml").write_text(
        f'[agents.claude]\nnative_candidates = [{{model = "claude-sonnet-4-6", effort = "medium"}}]\n'
        f'usage_probe_cmd = [{sys.executable!r}, {str(script)!r}]\n'
        "[agents.codex]\nenabled = false\n[agents.agy]\nenabled = false\n",
        encoding="utf-8",
    )
    env = _isolated_env(tmp_path, tmp_path / "bin")
    procs = [
        subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--json"],
            cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    for p in procs:
        _out, err = p.communicate(timeout=60)
        assert p.returncode == 1
        assert "approv" in err.lower(), f"expected approval error, got: {err}"
    assert not marker.exists()


@pytest.mark.parametrize("how", ["sigkill", "sigstop"])
def test_holder_interrupted_in_second_attempt_lets_waiter_succeed(tmp_path: Path, how: str) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    att1_marker = tmp_path / "att1.txt"
    att2_marker = tmp_path / "att2.txt"
    # Attempt 1 pauses briefly so waiter starts before attempt 1 records failed_at;
    # attempt 2 sleeps so we interrupt holder before it finishes its loop.
    script_body = (
        "import json, sys, time\n"
        "from datetime import datetime, timedelta, timezone\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "if argv[:2] == ['auth', 'status']:\n"
        "    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'subscriptionType': 'pro'}))\n"
        "    sys.exit(0)\n"
        f"cf = Path({str(calls)!r})\n"
        "with cf.open('a', encoding='utf-8') as f:\n"
        "    f.write(f'{time.monotonic():.6f}\\n')\n"
        "n = len(cf.read_text(encoding='utf-8').splitlines())\n"
        "if n == 1:\n"
        f"    Path({str(att1_marker)!r}).write_text('started\\n', encoding='utf-8')\n"
        "    time.sleep(0.8)\n"
        "    sys.stderr.write('attempt 1 failure\\n')\n"
        "    sys.exit(1)\n"
        "if n == 2:\n"
        f"    Path({str(att2_marker)!r}).write_text('started\\n', encoding='utf-8')\n"
        "    time.sleep(10.0)\n"
        "    sys.exit(1)\n"
        "now = datetime.now(timezone.utc)\n"
        "s5 = (now + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')\n"
        "w7 = (now + timedelta(days=3)).isoformat().replace('+00:00', 'Z')\n"
        "print(json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed', 'rateLimitType': 'five_hour', 'utilization': 0.1, 'resetsAt': s5}}))\n"
        "print(json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed', 'rateLimitType': 'seven_day', 'utilization': 0.2, 'resetsAt': w7}}))\n"
    )
    _write_fake_claude(tmp_path / "bin", calls, script_body=script_body)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    holder = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        dl = time.monotonic() + 60.0
        while not att1_marker.exists():
            assert time.monotonic() < dl, "holder did not reach attempt 1"
            time.sleep(0.05)

        if how == "sigkill":
            waiter = subprocess.Popen(
                [_agr_bin(), "candidates", "--host", "claude", "--json"],
                cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            dl = time.monotonic() + 60.0
            while not att2_marker.exists():
                assert time.monotonic() < dl, "holder did not reach attempt 2"
                time.sleep(0.05)
            time.sleep(0.1)
            os.kill(holder.pid, signal.SIGKILL)
            holder.wait(timeout=60)
            w_out, w_err = waiter.communicate(timeout=60)
            assert waiter.returncode == 0, f"waiter failed after holder SIGKILL: {w_err}"
            assert json.loads(w_out)["candidates"]
        else:
            waiter_code = (
                "from pathlib import Path\n"
                "from agroute import usage as u\n"
                "from agroute.router import Router\n"
                "u._probe_wait_seconds = lambda _cfg, _name: 1.5\n"
                "u.PROBE_WAIT_BUFFER_SECONDS = 0.0\n"
                f"res = Router(project=Path({str(proj)!r})).candidates(host='claude')\n"
                "assert res['candidates'], res\n"
            )
            waiter = subprocess.Popen(
                [sys.executable, "-c", waiter_code],
                cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            dl = time.monotonic() + 60.0
            while not att2_marker.exists():
                assert time.monotonic() < dl, "holder did not reach attempt 2"
                time.sleep(0.05)
            os.kill(holder.pid, signal.SIGSTOP)
            _w_out, w_err = waiter.communicate(timeout=60)
            assert waiter.returncode == 0, f"waiter failed after holder SIGSTOP: {w_err}"
    finally:
        if holder.poll() is None:
            os.kill(holder.pid, signal.SIGCONT)
            os.kill(holder.pid, signal.SIGKILL)
            holder.wait(timeout=60)


@pytest.mark.parametrize("boundary", ["age", "reset"])
def test_agent_crossing_boundary_during_wait_is_still_checked(tmp_path: Path, boundary: str) -> None:
    proj = tmp_path / "proj"
    _init_project(proj, enable_codex=True, extra_toml="")
    if boundary == "age":
        (proj / "agroute.toml").write_text(
            '[agents.claude]\nnative_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
            "[agents.codex]\nusage_stale_after_seconds = 1\n"
            'cli_candidates = [{model = "gpt-6.2-sol", effort = "medium"}]\n'
            "[agents.agy]\nenabled = false\n",
            encoding="utf-8",
        )
    claude_calls = tmp_path / "claude_calls.txt"
    codex_calls = tmp_path / "codex_calls.txt"
    marker = tmp_path / "claude_started.txt"
    _write_fake_claude(tmp_path / "bin", claude_calls, sleep_seconds=2.2, marker_file=marker)
    _write_fake_codex(tmp_path / "bin", codex_calls, sleep_seconds=0.0)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    # Seed codex so it is fresh right when waiter starts, then crosses age/reset while waiter waits for claude.
    now_dt = datetime.now(timezone.utc)
    obs = now_dt.isoformat().replace("+00:00", "Z")
    r5 = (now_dt + timedelta(seconds=1.2 if boundary == "reset" else 3600)).isoformat().replace("+00:00", "Z")
    r7 = (now_dt + timedelta(days=3)).isoformat().replace("+00:00", "Z")
    seed_code = (
        "from pathlib import Path\n"
        "from agroute.config import load_config\n"
        "from agroute import usage as u\n"
        f"cfg = load_config(project=Path({str(proj)!r}))\n"
        "with u._usage_locked(cfg):\n"
        "    s = u._read_raw_store(cfg)\n"
        "    ag = s['agents']['codex']\n"
        f"    ag['session_5h'] = {{'used_pct': 40.0, 'reset_at': {r5!r}, 'observed_at': {obs!r}, 'measured_at': {obs!r}}}\n"
        f"    ag['weekly_7d'] = {{'used_pct': 20.0, 'reset_at': {r7!r}, 'observed_at': {obs!r}, 'measured_at': {obs!r}}}\n"
        f"    ag['updated_at'] = {obs!r}\n"
        "    ag['source'] = 'probe'\n"
        "    u.write_store(cfg, s)\n"
    )
    subprocess.run([sys.executable, "-c", seed_code], cwd=proj, env=env, check=True)

    holder = subprocess.Popen(
        [_agr_bin(), "usage", "probe", "--agent", "claude"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    dl = time.monotonic() + 60.0
    while not marker.exists():
        assert time.monotonic() < dl
        time.sleep(0.05)

    waiter = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    holder.communicate(timeout=60)
    w_out, w_err = waiter.communicate(timeout=60)
    assert waiter.returncode == 0, f"waiter failed: {w_err}"
    assert _count_lines(claude_calls) == 1
    assert _count_lines(codex_calls) == 1, f"codex crossed {boundary} during wait but was not checked!"
    cands = [c["agent"] for c in json.loads(w_out)["candidates"]]
    assert "codex" in cands and "claude" in cands


def test_different_agent_sets_do_not_deadlock(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj, enable_codex=True, enable_agy=True)
    claude_calls = tmp_path / "claude_calls.txt"
    codex_calls = tmp_path / "codex_calls.txt"
    agy_calls = tmp_path / "agy_calls.txt"
    _write_fake_claude(tmp_path / "bin", claude_calls, sleep_seconds=0.8)
    _write_fake_codex(tmp_path / "bin", codex_calls, sleep_seconds=0.8)
    _write_fake_agy(tmp_path / "bin", agy_calls, sleep_seconds=0.8)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    p1 = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--include-agents", "claude,codex", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    p2 = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "codex", "--include-agents", "codex,agy", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    p3 = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "agy", "--include-agents", "agy,claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    for p in (p1, p2, p3):
        _out, err = p.communicate(timeout=60)
        assert p.returncode == 0, f"command failed: {err}"
    assert _count_lines(claude_calls) == 1
    assert _count_lines(codex_calls) == 1
    assert _count_lines(agy_calls) == 1


def test_three_projects_with_hanging_probe_do_not_block_each_other(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    # Fake custom probe sleeps 5.0s and runs twice; if 3 different logins serialized they would take >= 30s.
    probe = tmp_path / "slow.py"
    probe.write_text(
        f"import sys, time\nopen({str(calls)!r}, 'a').write('1\\n')\ntime.sleep(5.0)\nsys.exit(1)\n",
        encoding="utf-8",
    )
    shared_spool = tmp_path / "spool"
    base_env = _isolated_env(tmp_path, bin_dir, spool_dir=shared_spool)
    projects = []
    envs = []
    for i in range(3):
        p = tmp_path / f"proj_{i}"
        _init_project(p)
        (p / "agroute.toml").write_text(
            f'[agents.claude]\nnative_candidates = [{{model = "claude-sonnet-4-6", effort = "medium"}}]\n'
            f'usage_probe_cmd = [{sys.executable!r}, {str(probe)!r}]\n'
            "[agents.codex]\nenabled = false\n[agents.agy]\nenabled = false\n",
            encoding="utf-8",
        )
        env = dict(base_env)
        login_dir = tmp_path / f"claude_{i}"
        login_dir.mkdir()
        env["CLAUDE_CONFIG_DIR"] = str(login_dir)
        subprocess.run(
            [
                sys.executable, "-c",
                f"from pathlib import Path; from agroute import Router; Router(project=Path({str(p)!r})).config_trust()",
            ],
            cwd=p, env=env, check=True,
        )
        projects.append(p)
        envs.append(env)

    t0 = time.monotonic()
    procs = [
        subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--json"],
            cwd=p, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for p, env in zip(projects, envs)
    ]
    for p in procs:
        p.communicate(timeout=60)
    elapsed = time.monotonic() - t0
    assert _count_lines(calls) == 6, f"expected 3 logins x 2 attempts = 6 calls, got {_count_lines(calls)}"
    assert elapsed < 25.0, f"different logins appeared to serialize: took {elapsed:.2f}s"

    # Three projects with the same login share one failing check (2 attempts, not 6).
    calls.unlink()
    shared_procs = [
        subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--json"],
            cwd=p, env=base_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for p in projects
    ]
    for p in shared_procs:
        p.communicate(timeout=60)
        assert p.returncode == 1
    assert _count_lines(calls) == 2, f"expected 1 shared holder x 2 attempts = 2 calls, got {_count_lines(calls)}"


def test_candidates_then_plan_with_pre_plan_hook_shares_one_probe(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    hook = tmp_path / "hook.py"
    hook.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    _init_project(proj)
    (proj / "agroute.toml").write_text(
        f"[hooks]\npre_plan = [{sys.executable!r}, {str(hook)!r}]\n"
        '[agents.claude]\nnative_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
        "[agents.codex]\nenabled = false\n[agents.agy]\nenabled = false\n",
        encoding="utf-8",
    )
    calls = tmp_path / "calls.txt"
    marker = tmp_path / "started.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=1.2, marker_file=marker)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    subprocess.run(
        [sys.executable, "-c", f"from pathlib import Path; from agroute import Router; Router(project=Path({str(proj)!r})).config_trust()"],
        cwd=proj, env=env, check=True,
    )
    dec = tmp_path / "decision.json"
    dec.write_text(json.dumps({
        "format": "howhard-routing-decision-v1",
        "decision_id": "d-cand-first",
        "chosen": {"agent": "claude", "model": "claude/claude-sonnet-4-6", "effort": "medium", "surface": "native", "cell": "claude/claude-sonnet-4-6/medium"},
        "needs_review": False,
    }), encoding="utf-8")

    cand = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    dl = time.monotonic() + 60.0
    while not marker.exists():
        assert time.monotonic() < dl
        time.sleep(0.05)
    plan = subprocess.Popen(
        [_agr_bin(), "plan", "--host", "claude", "--decision", str(dec), "--prompt", "hi", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    _co, ce = cand.communicate(timeout=60)
    _po, pe = plan.communicate(timeout=60)
    assert cand.returncode == 0, ce
    assert plan.returncode == 0, pe
    assert _count_lines(calls) == 1


@pytest.mark.parametrize("kind", ["fifo_0644", "fifo_0444", "symlink_target", "symlink_dangling"])
def test_non_regular_lock_paths_do_not_hang_or_follow(tmp_path: Path, kind: str) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=0.05)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    code = (
        "from pathlib import Path\n"
        "from agroute.config import load_config\n"
        "from agroute.usage import _usage_probe_lock_path\n"
        f"print(_usage_probe_lock_path(load_config(project=Path({str(proj)!r})), 'claude'))\n"
    )
    lock_path = Path(subprocess.check_output([sys.executable, "-c", code], cwd=proj, env=env, text=True).strip())
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "target.txt"
    if kind == "fifo_0644":
        os.mkfifo(lock_path)
        os.chmod(lock_path, 0o644)
    elif kind == "fifo_0444":
        os.mkfifo(lock_path)
        os.chmod(lock_path, 0o444)
    elif kind == "symlink_target":
        target.write_text("preserve\n", encoding="utf-8")
        lock_path.symlink_to(target)
    else:
        lock_path.symlink_to(target)

    proc = subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"{kind} failed: {proc.stderr}"
    assert json.loads(proc.stdout)["candidates"]
    if kind == "symlink_target":
        assert target.read_text(encoding="utf-8") == "preserve\n"
    elif kind == "symlink_dangling":
        assert not target.exists()


def test_unreadable_data_dir_allows_usage_probe_unlocked(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=0.05)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    env.pop("AGROUTE_SPOOL_DIR", None)
    xdg_data = Path(env["XDG_DATA_HOME"]) / "agroute"
    xdg_data.mkdir(parents=True, exist_ok=True)
    os.chmod(xdg_data, 0o000)
    try:
        proc = subprocess.run(
            [_agr_bin(), "usage", "probe", "--agent", "claude", "--json"],
            cwd=proj, env=env, capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, f"usage probe failed with unreadable data dir: {proc.stderr}"
        assert _count_lines(calls) == 1
    finally:
        os.chmod(xdg_data, 0o700)


def test_tui_probe_manual_false_shares_success_and_failure(tmp_path: Path, monkeypatch) -> None:
    from agroute import usage as usage_mod
    from agroute.router import Router
    from agroute.validation import AgRouteError

    proj = tmp_path / "proj"
    _init_project(proj)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    for should_fail in (False, True):
        calls = []

        def fake_probe(config, agent=None, *, now=None, pending_refresh=None, contained=False, host=None, _probe_locked=False):
            calls.append(agent)
            time.sleep(0.3)
            if should_fail:
                exc = AgRouteError("simulated tui failure")
                usage_mod._record_probe_failure(config, agent, exc, now, pending_refresh=pending_refresh)
                raise exc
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
        Router(project=proj).usage_clear("claude")
        t1 = threading.Thread(target=lambda: Router(project=proj).tui_probe(manual=False))
        t2 = threading.Thread(target=lambda: Router(project=proj).tui_probe(manual=False))
        t1.start()
        time.sleep(0.05)
        t2.start()
        t1.join(timeout=60)
        t2.join(timeout=60)
        assert len(calls) == 1, f"should_fail={should_fail}: expected 1 call, got {calls}"


def test_tui_failure_final_false_does_not_skip_ensure_fresh_usage(tmp_path: Path, monkeypatch) -> None:
    from agroute import usage as usage_mod
    from agroute.adapters import get_adapter
    from agroute.config import load_config
    from agroute.router import Router
    from agroute.validation import AgRouteError

    proj = tmp_path / "proj"
    _init_project(proj)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg = load_config(project=proj)

    calls = []

    def fake_probe(cwd, now=None):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            time.sleep(0.3)
            raise AgRouteError("transient tui failure")
        return {
            "session_5h": {"used_pct": 10.0, "reset_at": "2099-01-01T00:00:00Z"},
            "weekly_7d": {"used_pct": 20.0, "reset_at": "2099-01-02T00:00:00Z"},
        }

    monkeypatch.setattr(get_adapter("claude"), "probe_usage", fake_probe)
    out = {}
    t1 = threading.Thread(target=lambda: Router(project=proj).tui_probe(manual=False))
    t2 = threading.Thread(target=lambda: out.setdefault("res", usage_mod.ensure_fresh_usage(cfg, ["claude"], host="claude")))
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)
    assert len(calls) == 2, f"expected ensure_fresh_usage to retry after tui non-final failure, got {calls}"
    assert out["res"][1] == {}


def test_explicit_usage_probe_runs_after_in_flight_and_writes_no_failure(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    finished = tmp_path / "finished.txt"
    marker = tmp_path / "started.txt"
    script_body = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "if argv[:2] == ['auth', 'status']:\n"
        "    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'subscriptionType': 'pro'}))\n"
        "    sys.exit(0)\n"
        f"cf = Path({str(calls)!r})\n"
        f"ff = Path({str(finished)!r})\n"
        "with cf.open('a', encoding='utf-8') as f:\n"
        "    f.write(f'{time.monotonic():.6f}\\n')\n"
        "n = len(cf.read_text(encoding='utf-8').splitlines())\n"
        f"Path({str(marker)!r}).write_text('1\\n', encoding='utf-8')\n"
        "time.sleep(1.0)\n"
        "if n <= 2:\n"
        "    if n == 2:\n"
        "        ff.write_text(f'{time.monotonic():.6f}\\n', encoding='utf-8')\n"
        "    sys.stderr.write('simulated failure\\n')\n"
        "    sys.exit(1)\n"
        "sys.stderr.write('explicit failure\\n')\n"
        "sys.exit(1)\n"
    )
    _write_fake_claude(tmp_path / "bin", calls, script_body=script_body)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    p1 = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    dl = time.monotonic() + 60.0
    while not marker.exists():
        assert time.monotonic() < dl
        time.sleep(0.05)

    called_at = time.monotonic()
    explicit = subprocess.Popen(
        [_agr_bin(), "usage", "probe", "--agent", "claude"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    p1.communicate(timeout=60)
    explicit.communicate(timeout=60)
    stamps = [float(x) for x in calls.read_text(encoding="utf-8").splitlines()]
    assert len(stamps) == 3, f"expected candidates (2 calls) + explicit probe (1 call) = 3, got {stamps}"
    assert stamps[2] >= called_at
    assert stamps[2] >= float(finished.read_text(encoding="utf-8").strip()), "explicit probe started before holder finished"


def test_different_claude_logins_do_not_share_lock_or_values(tmp_path: Path) -> None:
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    _init_project(repo1)
    _init_project(repo2)
    calls = tmp_path / "calls.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=0.0, session_pct=0.11, weekly_pct=0.11)

    shared_spool = tmp_path / "spool"
    env1 = _isolated_env(tmp_path / "u1", tmp_path / "bin", state_dir=tmp_path / "state1", spool_dir=shared_spool)
    env2 = _isolated_env(tmp_path / "u2", tmp_path / "bin", state_dir=tmp_path / "state2", spool_dir=shared_spool)
    env2["XDG_DATA_HOME"] = env1["XDG_DATA_HOME"]

    earlier = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    subprocess.run(
        [_agr_bin(), "usage", "set", "--agent", "claude", "--session-used-pct", "88", "--weekly-used-pct", "88", "--now", earlier],
        cwd=repo2, env=env2, check=True, capture_output=True, timeout=60,
    )
    subprocess.run(
        [_agr_bin(), "usage", "probe", "--agent", "claude", "--json"],
        cwd=repo1, env=env1, check=True, capture_output=True, timeout=60,
    )
    shown = subprocess.run(
        [_agr_bin(), "usage", "show", "--agent", "claude", "--json"],
        cwd=repo2, env=env2, check=True, capture_output=True, text=True, timeout=60,
    )
    cl = json.loads(shown.stdout)["agents"]["claude"]
    assert cl["session_5h"]["used_pct"] == 88.0
    assert cl["weekly_7d"]["used_pct"] == 88.0

    # Concurrent Claude logins on the same project/spool do not share a check.
    conc_claude = tmp_path / "conc_claude"
    _init_project(conc_claude)
    cc_calls = tmp_path / "cc_calls.txt"
    cc_spool = tmp_path / "cc_spool"
    _write_fake_claude(tmp_path / "cc_bin", cc_calls, sleep_seconds=1.5)
    cc_env1 = _isolated_env(tmp_path / "cc1", tmp_path / "cc_bin", state_dir=tmp_path / "cc_state", spool_dir=cc_spool)
    cc_env2 = _isolated_env(tmp_path / "cc2", tmp_path / "cc_bin", state_dir=tmp_path / "cc_state", spool_dir=cc_spool)
    cc_env2["XDG_DATA_HOME"] = cc_env1["XDG_DATA_HOME"]
    p1 = subprocess.Popen([_agr_bin(), "candidates", "--host", "claude", "--json"], cwd=conc_claude, env=cc_env1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([_agr_bin(), "candidates", "--host", "claude", "--json"], cwd=conc_claude, env=cc_env2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p1.communicate(timeout=60)
    p2.communicate(timeout=60)
    assert _count_lines(cc_calls) == 2, f"expected 2 concurrent claude checks for different logins, got {_count_lines(cc_calls)}"

    # Concurrent CODEX_HOME folders on the same project/spool do not share a check.
    conc_codex = tmp_path / "conc_codex"
    _init_project(conc_codex, claude_candidates=False, enable_codex=True)
    cx_calls = tmp_path / "cx_calls.txt"
    cx_spool = tmp_path / "cx_spool"
    _write_fake_codex(tmp_path / "cx_bin", cx_calls, sleep_seconds=1.5)
    cx_env1 = _isolated_env(tmp_path / "cx1", tmp_path / "cx_bin", state_dir=tmp_path / "cx_state", spool_dir=cx_spool)
    cx_env2 = _isolated_env(tmp_path / "cx2", tmp_path / "cx_bin", state_dir=tmp_path / "cx_state", spool_dir=cx_spool)
    cx_env2["XDG_DATA_HOME"] = cx_env1["XDG_DATA_HOME"]
    p1 = subprocess.Popen([_agr_bin(), "candidates", "--host", "codex", "--json"], cwd=conc_codex, env=cx_env1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([_agr_bin(), "candidates", "--host", "codex", "--json"], cwd=conc_codex, env=cx_env2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p1.communicate(timeout=60)
    p2.communicate(timeout=60)
    assert _count_lines(cx_calls) == 2, f"expected 2 concurrent codex checks for different CODEX_HOME, got {_count_lines(cx_calls)}"


def test_sigint_while_waiting_ends_immediately_and_wait_notice_on_stderr(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    marker = tmp_path / "started.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=6.0, marker_file=marker)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    holder = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    dl = time.monotonic() + 60.0
    while not marker.exists():
        assert time.monotonic() < dl
        time.sleep(0.05)

    waiter = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    holder.communicate(timeout=60)
    w_out, w_err = waiter.communicate(timeout=60)
    assert waiter.returncode == 0, w_err
    assert json.loads(w_out)["candidates"]
    assert sum("waiting" in line.lower() for line in w_err.splitlines()) == 1

    # Now verify SIGINT ends a waiting command immediately once it is actually waiting.
    marker.unlink(missing_ok=True)
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=20.0, marker_file=marker)
    subprocess.run([_agr_bin(), "usage", "clear", "--agent", "claude"], cwd=proj, env=env, check=True, capture_output=True)
    holder2 = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        dl = time.monotonic() + 60.0
        while not marker.exists():
            assert time.monotonic() < dl
            time.sleep(0.05)
        waiter_code = (
            "import signal\n"
            "signal.signal(signal.SIGINT, signal.default_int_handler)  # a caller can hand it down ignored\n"
            "from agroute import cli, usage as u\n"
            "u.PROBE_WAIT_NOTICE_SECONDS = 0.1\n"
            "raise SystemExit(cli.main(['candidates', '--host', 'claude', '--json']))\n"
        )
        waiter2 = subprocess.Popen(
            [sys.executable, "-c", waiter_code],
            cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        assert waiter2.stderr is not None
        notice_deadline = time.monotonic() + 60.0
        saw_waiting = False
        while time.monotonic() < notice_deadline:
            line = waiter2.stderr.readline()
            if "waiting for another" in line.lower():
                saw_waiting = True
                break
            if not line and waiter2.poll() is not None:
                break
        assert saw_waiting, "waiter did not print waiting notice before SIGINT"
        t0 = time.monotonic()
        os.kill(waiter2.pid, signal.SIGINT)
        waiter2.wait(timeout=60)
        assert time.monotonic() - t0 < 15.0
        assert waiter2.returncode != 0
        assert holder2.poll() is None, "holder should still be running long after waiter exited"
    finally:
        os.kill(holder2.pid, signal.SIGKILL)
        holder2.wait(timeout=60)


def test_two_due_agents_share_second_agent_failure(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj, enable_codex=True)
    claude_calls = tmp_path / "claude_calls.txt"
    codex_calls = tmp_path / "codex_calls.txt"
    _write_fake_claude(tmp_path / "bin", claude_calls, sleep_seconds=3.0)
    # Fake codex always fails after a short delay (2 attempts per holder).
    codex_script = tmp_path / "bin" / "codex"
    codex_script.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        f"open({str(codex_calls)!r}, 'a', encoding='utf-8').write(f'{{time.monotonic():.6f}}\\n')\n"
        "time.sleep(3.0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    codex_script.chmod(0o755)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    t0 = time.monotonic()
    procs = [
        subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--json"],
            cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(4)
    ]
    results = [(p.communicate(timeout=60), p.returncode) for p in procs]
    elapsed = time.monotonic() - t0

    assert _count_lines(claude_calls) == 1, f"expected 1 claude call, got {_count_lines(claude_calls)}"
    assert _count_lines(codex_calls) == 2, f"expected 2 codex calls (1 holder x 2 attempts), got {_count_lines(codex_calls)}"
    assert elapsed < 60.0, f"waiters did not share second agent's failure: elapsed={elapsed:.2f}s"
    for (out, err), rc in results:
        assert rc == 0, err
        payload = json.loads(out)
        assert [c["agent"] for c in payload["candidates"]] == ["claude"]
        assert any(e["agent"] == "codex" for e in payload["excluded"])


def test_waiter_takes_first_tui_timeout_even_when_tui_reacquires_lock(tmp_path: Path, monkeypatch) -> None:
    from agroute import usage as usage_mod
    from agroute.adapters import get_adapter
    from agroute.router import Router
    from agroute.validation import AgRouteProbeTimeoutError

    proj = tmp_path / "proj"
    _init_project(proj)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    stop_tui = threading.Event()
    tui_checks = []
    tui_started = threading.Event()
    first_done = threading.Event()

    def slow_timeout_probe(cwd, now=None):
        n = len(tui_checks) + 1
        tui_checks.append(n)
        tui_started.set()
        time.sleep(3.0 if n == 1 else 2.0)
        if n == 1:
            first_done.set()
        raise AgRouteProbeTimeoutError(f"usage probe: claude /usage timed out (call {n})")

    monkeypatch.setattr(get_adapter("claude"), "probe_usage", slow_timeout_probe)

    def tui_loop():
        while not stop_tui.is_set() and len(tui_checks) < 4:
            Router(project=proj).tui_probe(manual=False)

    t_tui = threading.Thread(target=tui_loop, daemon=True)
    t_tui.start()
    assert tui_started.wait(timeout=60)

    # Hold the command inside a real Router.candidates call while tui loops and immediately re-acquires the lock.
    t0 = time.monotonic()
    res_err = []
    try:
        Router(project=proj).candidates(host="claude")
    except Exception as exc:
        res_err.append(str(exc))
    elapsed = time.monotonic() - t0
    stop_tui.set()
    t_tui.join(timeout=60)

    assert res_err, "expected candidates to fail with the first TUI timeout"
    assert "call 1" in res_err[0], f"waiter did not take the first TUI result: {res_err[0]}"
    assert elapsed < 60.0, f"waiter waited past the first TUI result: {elapsed:.2f}s (tui_checks={len(tui_checks)})"


def test_old_failure_in_lock_record_is_not_reused_by_later_command(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    _write_fake_claude(tmp_path / "bin", calls, mode="fail", sleep_seconds=0.05)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    r1 = subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, capture_output=True, text=True, timeout=60,
    )
    assert r1.returncode == 1
    assert _count_lines(calls) == 2

    # A second command started after the first ended must NOT reuse the old lock failure.
    r2 = subprocess.run(
        [_agr_bin(), "candidates", "--host", "claude", "--json"],
        cwd=proj, env=env, capture_output=True, text=True, timeout=60,
    )
    assert r2.returncode == 1
    assert _count_lines(calls) == 4, f"expected later command to run its own check, got {_count_lines(calls)}"


def test_no_wait_notice_from_hook_or_tui(tmp_path: Path, monkeypatch, capsys) -> None:
    import fcntl
    from agroute import usage as usage_mod
    from agroute.config import load_config
    from agroute.router import Router

    proj = tmp_path / "proj"
    _init_project(proj)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg = load_config(project=proj)
    lock_path = usage_mod._usage_probe_lock_path(cfg, "claude")
    assert lock_path is not None
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    holder = subprocess.Popen(
        [
            sys.executable, "-c",
            f"import fcntl, time; f=open({str(lock_path)!r}, 'a+b'); fcntl.flock(f, fcntl.LOCK_EX); time.sleep(2.6)",
        ]
    )
    try:
        time.sleep(0.2)
        monkeypatch.setenv("AGROUTE_IN_PRE_PLAN", "1")
        with usage_mod._acquire_usage_probe_locks(cfg, ["claude"]):
            pass
        assert capsys.readouterr().err == ""
    finally:
        holder.terminate()
        holder.wait(timeout=60)

    holder2 = subprocess.Popen(
        [
            sys.executable, "-c",
            f"import fcntl, time; f=open({str(lock_path)!r}, 'a+b'); fcntl.flock(f, fcntl.LOCK_EX); time.sleep(2.6)",
        ]
    )
    try:
        time.sleep(0.2)
        monkeypatch.delenv("AGROUTE_IN_PRE_PLAN", raising=False)
        Router(project=proj).tui_probe(manual=False)
        assert capsys.readouterr().err == ""
    finally:
        holder2.terminate()
        holder2.wait(timeout=60)


def test_lock_file_mode_0600_readonly_skipped_and_deep_json_ignored(tmp_path: Path, monkeypatch) -> None:
    import stat
    from agroute import usage as usage_mod
    from agroute.config import load_config

    proj = tmp_path / "proj"
    _init_project(proj)
    env = _isolated_env(tmp_path, tmp_path / "bin")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg = load_config(project=proj)
    lock_path = usage_mod._usage_probe_lock_path(cfg, "claude")
    assert lock_path is not None

    with usage_mod._acquire_usage_probe_locks(cfg, ["claude"]) as locks:
        assert locks.is_locked("claude")
    mode = stat.S_IMODE(lock_path.stat().st_mode)
    assert mode == 0o600, f"expected 0600 lock file mode, got {oct(mode)}"

    # Deeply nested JSON counts as unreadable (far deeper than json.loads allows).
    deep = "[" * 100000
    lock_path.write_text(deep, encoding="utf-8")
    with lock_path.open("rb") as fh:
        assert usage_mod._read_lock_record(fh) == {}

    # Read-only lock file cannot be opened for writing -> do not lock at all.
    lock_path.chmod(0o444)
    try:
        with usage_mod._acquire_usage_probe_locks(cfg, ["claude"]) as locks:
            assert not locks.is_locked("claude")
    finally:
        lock_path.chmod(0o600)


def test_explicit_probe_gets_lock_during_tui_pause(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj)
    calls = tmp_path / "calls.txt"
    started = tmp_path / "started.txt"
    _write_fake_claude(tmp_path / "bin", calls, sleep_seconds=1.2, marker_file=started)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    # Process mimicking post-fix agr tui: run one automatic check, pause afterward, then check again.
    tui_code = (
        "import time\n"
        "from pathlib import Path\n"
        "from agroute.router import Router\n"
        f"r = Router(project=Path({str(proj)!r}))\n"
        "r.tui_probe(manual=False)\n"
        "time.sleep(2.0)\n"
    )
    tui_proc = subprocess.Popen(
        [sys.executable, "-c", tui_code],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    dl = time.monotonic() + 60.0
    while not started.exists():
        assert time.monotonic() < dl
        time.sleep(0.05)

    t0 = time.monotonic()
    explicit = subprocess.run(
        [_agr_bin(), "usage", "probe", "--agent", "claude", "--json"],
        cwd=proj, env=env, capture_output=True, text=True, timeout=60,
    )
    elapsed = time.monotonic() - t0
    tui_proc.communicate(timeout=60)
    assert explicit.returncode == 0, explicit.stderr
    assert _count_lines(calls) == 2, f"expected 2 calls (tui + explicit probe), got {_count_lines(calls)}"
    assert elapsed < 60.0, f"explicit probe waited past tui's first check: {elapsed:.2f}s"


def test_claude_only_command_does_not_wait_on_busy_codex(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj, enable_codex=True)
    claude_calls = tmp_path / "claude_calls.txt"
    codex_calls = tmp_path / "codex_calls.txt"
    codex_started = tmp_path / "codex_started.txt"
    _write_fake_claude(tmp_path / "bin", claude_calls, sleep_seconds=0.1)
    _write_fake_codex(tmp_path / "bin", codex_calls, sleep_seconds=20.0, marker_file=codex_started)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    # While codex is busy, a dual-agent waiter must NOT hold claude's lock while waiting on codex,
    # so a claude-only command finishes right away.
    codex_holder = subprocess.Popen(
        [_agr_bin(), "usage", "probe", "--agent", "codex"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        dl = time.monotonic() + 60.0
        while not codex_started.exists():
            assert time.monotonic() < dl
            time.sleep(0.05)
        dual = subprocess.Popen(
            [_agr_bin(), "candidates", "--host", "claude", "--include-agents", "claude,codex", "--json"],
            cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.5)
        t0 = time.monotonic()
        solo_claude = subprocess.run(
            [_agr_bin(), "candidates", "--host", "claude", "--include-agents", "claude", "--json"],
            cwd=proj, env=env, capture_output=True, text=True, timeout=60,
        )
        elapsed = time.monotonic() - t0
        assert solo_claude.returncode == 0, solo_claude.stderr
        assert elapsed < 15.0, f"claude-only command blocked on busy codex: {elapsed:.2f}s"
        assert codex_holder.poll() is None, "codex holder should still be running"
        dual.kill()
        dual.wait(timeout=60)
    finally:
        codex_holder.kill()
        codex_holder.wait(timeout=60)


def test_waiter_drops_fresh_agent_while_other_agent_is_busy(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _init_project(proj, enable_codex=True)
    claude_calls = tmp_path / "claude_calls.txt"
    codex_calls = tmp_path / "codex_calls.txt"
    claude_started = tmp_path / "claude_started.txt"
    codex_started = tmp_path / "codex_started.txt"
    _write_fake_claude(tmp_path / "bin", claude_calls, sleep_seconds=1.0, marker_file=claude_started)
    _write_fake_codex(tmp_path / "bin", codex_calls, sleep_seconds=3.0, marker_file=codex_started)
    env = _isolated_env(tmp_path, tmp_path / "bin")

    code_paths = (
        "from pathlib import Path\n"
        "from agroute.config import load_config\n"
        "from agroute.usage import _usage_probe_lock_path\n"
        f"cfg = load_config(project=Path({str(proj)!r}))\n"
        "print(_usage_probe_lock_path(cfg, 'claude'))\n"
    )
    claude_lock = Path(subprocess.check_output([sys.executable, "-c", code_paths], cwd=proj, env=env, text=True).strip())

    h_claude = subprocess.Popen(
        [_agr_bin(), "usage", "probe", "--agent", "claude"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    h_codex = subprocess.Popen(
        [_agr_bin(), "usage", "probe", "--agent", "codex"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    dl = time.monotonic() + 60.0
    while not (claude_started.exists() and codex_started.exists()):
        assert time.monotonic() < dl
        time.sleep(0.05)

    waiter = subprocess.Popen(
        [_agr_bin(), "candidates", "--host", "claude", "--include-agents", "claude,codex", "--json"],
        cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    # Wait for h_claude to finish, then immediately hold claude's lock for 15s (without writing a new record).
    h_claude.communicate(timeout=60)
    re_locker = subprocess.Popen(
        [
            sys.executable, "-c",
            f"import fcntl, time; f=open({str(claude_lock)!r}, 'r+b'); fcntl.flock(f, fcntl.LOCK_EX); time.sleep(60.0)",
        ]
    )
    try:
        h_codex.communicate(timeout=60)
        t0 = time.monotonic()
        w_out, w_err = waiter.communicate(timeout=60)
        elapsed = time.monotonic() - t0
        assert waiter.returncode == 0, w_err
        assert elapsed < 40.0, f"waiter did not drop claude after seeing success record: {elapsed:.2f}s"
        assert _count_lines(claude_calls) == 1
        assert _count_lines(codex_calls) == 1
        payload = json.loads(w_out)
        cands = {c["agent"] for c in payload["candidates"]}
        assert cands, f"expected eligible candidates, got {payload}"
        assert not any(e["agent"] == "claude" for e in payload.get("excluded", [])), payload.get("excluded")
        assert not any(e["agent"] == "codex" for e in payload.get("excluded", [])), payload.get("excluded")
    finally:
        re_locker.terminate()
        re_locker.wait(timeout=60)
