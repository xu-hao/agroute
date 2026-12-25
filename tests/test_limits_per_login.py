from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def _agr_bin() -> str:
    return str(Path(sys.executable).parent / "agr")


def _isolated_env(
    root: Path,
    bin_dir: Path,
    *,
    claude_dir: str | bytes | Path | None = None,
    codex_dir: str | bytes | Path | None = None,
    spool_dir: Path | None = None,
) -> dict[str | bytes, str | bytes]:
    home = root / "home"
    xdg_config = root / "xdg_config"
    xdg_data = root / "xdg_data"
    spool = spool_dir or (root / "spool")
    for p in (home, xdg_config, xdg_data, spool):
        p.mkdir(parents=True, exist_ok=True)
    env: dict = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_DATA_HOME": str(xdg_data),
        "AGROUTE_SPOOL_DIR": str(spool),
    }
    if claude_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = os.fsdecode(claude_dir) if isinstance(claude_dir, (bytes, Path)) else claude_dir
    if codex_dir is not None:
        env["CODEX_HOME"] = os.fsdecode(codex_dir) if isinstance(codex_dir, (bytes, Path)) else codex_dir
    return env


def _init_project(
    project_dir: Path,
    *,
    claude: bool = False,
    codex: bool = False,
    agy: bool = False,
    agent_limits: dict[str, tuple[float, float]] | None = None,
) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=project_dir, check=True)
    limits = agent_limits or {}
    parts = []
    if claude:
        parts.append(
            '[agents.claude]\n'
            'native_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
            'cli_candidates = [{model = "claude-sonnet-4-6", effort = "medium"}]\n'
        )
        if "claude" in limits:
            parts.append(f"max_session_used_pct = {limits['claude'][0]}\nmax_weekly_used_pct = {limits['claude'][1]}\n")
    else:
        parts.append("[agents.claude]\nenabled = false\n")
    if codex:
        parts.append(
            '[agents.codex]\n'
            'native_candidates = [{model = "gpt-6.2-sol", effort = "medium"}]\n'
            'cli_candidates = [{model = "gpt-6.2-sol", effort = "medium"}]\n'
        )
        if "codex" in limits:
            parts.append(f"max_session_used_pct = {limits['codex'][0]}\nmax_weekly_used_pct = {limits['codex'][1]}\n")
    else:
        parts.append("[agents.codex]\nenabled = false\n")
    if agy:
        parts.append(
            '[agents.agy]\n'
            'native_candidates = [{model = "gemini-4-carbon-high", effort = "high"}]\n'
            'cli_candidates = [{model = "gemini-4-carbon-high", effort = "high"}]\n'
        )
        if "agy" in limits:
            parts.append(f"max_session_used_pct = {limits['agy'][0]}\nmax_weekly_used_pct = {limits['agy'][1]}\n")
    else:
        parts.append("[agents.agy]\nenabled = false\n")
    (project_dir / "agroute.toml").write_text("".join(parts), encoding="utf-8")


def _write_fake_claude(
    bin_dir: Path,
    calls_log: Path,
    pct_by_dir: dict[str, float] | None = None,
    *,
    default_pct: float = 11.0,
    sleep_seconds: float = 0.0,
    fail: bool = False,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "claude"
    pct_map_repr = repr(pct_by_dir or {})
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from datetime import datetime, timedelta, timezone\n"
        "from pathlib import Path\n"
        f"pct_map = {pct_map_repr}\n"
        "args = sys.argv[1:]\n"
        "cfg_dir = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(os.path.expanduser('~'), '.claude')\n"
        "try:\n"
        "    resolved = os.path.realpath(cfg_dir)\n"
        "except OSError:\n"
        "    resolved = cfg_dir\n"
        "if args[:2] == ['auth', 'status']:\n"
        "    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'subscriptionType': 'max'}))\n"
        "    sys.exit(0)\n"
        f"with open({str(calls_log)!r}, 'ab') as f:\n"
        "    f.write(os.fsencode(cfg_dir) + b'\\n')\n"
        "if os.environ.get('TEST_READY_FILE'):\n"
        "    Path(os.environ['TEST_READY_FILE']).write_text('ready', encoding='utf-8')\n"
        "if os.environ.get('TEST_WAIT_FILE'):\n"
        "    dl = time.monotonic() + 20.0\n"
        "    while not Path(os.environ['TEST_WAIT_FILE']).exists():\n"
        "        if time.monotonic() > dl:\n"
        "            sys.exit(1)\n"
        "        time.sleep(0.02)\n"
        f"if {sleep_seconds!r} > 0:\n"
        f"    time.sleep({sleep_seconds!r})\n"
        f"if {fail!r}:\n"
        "    sys.stderr.write('simulated claude failure\\n')\n"
        "    sys.exit(1)\n"
        f"pct = pct_map.get(resolved, pct_map.get(cfg_dir, {default_pct!r}))\n"
        "reset = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')\n"
        "payload = {\n"
        "    'type': 'result',\n"
        "    'usage_report': {\n"
        "        'rate_limits': {\n"
        "            'limits': [\n"
        "                {'kind': 'session', 'percent': pct, 'resets_at': reset},\n"
        "                {'kind': 'weekly_all', 'percent': pct, 'resets_at': reset},\n"
        "            ]\n"
        "        }\n"
        "    },\n"
        "}\n"
        "print(json.dumps(payload))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


def _write_fake_codex(
    bin_dir: Path,
    calls_log: Path,
    pct_by_dir: dict[str, float] | None = None,
    *,
    default_pct: float = 15.0,
    sleep_seconds: float = 0.0,
    fail: bool = False,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "codex"
    pct_map_repr = repr(pct_by_dir or {})
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        f"pct_map = {pct_map_repr}\n"
        "cfg_dir = os.environ.get('CODEX_HOME') or os.path.join(os.path.expanduser('~'), '.codex')\n"
        "try:\n"
        "    resolved = os.path.realpath(cfg_dir)\n"
        "except OSError:\n"
        "    resolved = cfg_dir\n"
        "if sys.argv[1:2] == ['app-server']:\n"
        "    for line in sys.stdin:\n"
        "        msg = json.loads(line)\n"
        "        if msg.get('id') == 2:\n"
        f"            with open({str(calls_log)!r}, 'a', encoding='utf-8') as f:\n"
        "                f.write(cfg_dir + '\\n')\n"
        "            if os.environ.get('TEST_READY_FILE'):\n"
        "                Path(os.environ['TEST_READY_FILE']).write_text('ready', encoding='utf-8')\n"
        "            if os.environ.get('TEST_WAIT_FILE'):\n"
        "                dl = time.monotonic() + 20.0\n"
        "                while not Path(os.environ['TEST_WAIT_FILE']).exists():\n"
        "                    if time.monotonic() > dl:\n"
        "                        sys.exit(1)\n"
        "                    time.sleep(0.02)\n"
        f"            if {sleep_seconds!r} > 0:\n"
        f"                time.sleep({sleep_seconds!r})\n"
        f"            if {fail!r}:\n"
        "                sys.stderr.write('simulated codex failure\\n')\n"
        "                sys.exit(1)\n"
        f"            pct = pct_map.get(resolved, pct_map.get(cfg_dir, {default_pct!r}))\n"
        "            reset_ts = int(time.time()) + 3600\n"
        "            resp = {\n"
        "                'id': 2,\n"
        "                'result': {\n"
        "                    'rateLimits': {\n"
        "                        'planType': 'pro',\n"
        "                        'ordinaryUsageAllowed': True,\n"
        "                        'primary': {'usedPercent': pct, 'windowDurationMins': 300, 'resetsAt': reset_ts},\n"
        "                        'secondary': {'usedPercent': pct, 'windowDurationMins': 10080, 'resetsAt': reset_ts + 86400},\n"
        "                    }\n"
        "                },\n"
        "            }\n"
        "            print(json.dumps(resp), flush=True)\n"
        "            sys.exit(0)\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


def _run_agr(cwd: Path, env: dict, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_agr_bin(), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _run_tui_for_env(project: Path, env: dict) -> dict:
    tests_dir = str(Path(__file__).resolve().parent)
    code = (
        "import asyncio, json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {tests_dir!r})\n"
        "from tui_helpers import settle\n"
        "from agroute import Router\n"
        "from agroute.tui import build_app\n"
        f"router = Router(project=Path({str(project)!r}))\n"
        "app = build_app(lambda: router.snapshot(all_repos=False), probe_factory=lambda manual: router.tui_probe(manual))\n"
        "async def run():\n"
        "    async with app.run_test(size=(120, 40)) as pilot:\n"
        "        await settle(app, pilot)\n"
        "        app.action_probe()\n"
        "        await app.workers.wait_for_complete()\n"
        "        await settle(app, pilot)\n"
        "        return app._snapshot\n"
        "snap = asyncio.run(run())\n"
        "print(json.dumps(snap))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("shared_state", [True, False], ids=["shared_state", "separate_state"])
@pytest.mark.parametrize(
    ("agent", "pct1", "pct2", "env_var"),
    [
        ("claude", 11.0, 88.0, "CLAUDE_CONFIG_DIR"),
        ("codex", 15.0, 77.0, "CODEX_HOME"),
    ],
)
def test_two_logins_keep_separate_limits_for_candidates_plan_show_and_tui(
    tmp_path: Path,
    shared_state: bool,
    agent: str,
    pct1: float,
    pct2: float,
    env_var: str,
) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    home_root = tmp_path / "root"
    login2_dir = tmp_path / f"{agent}_login2"
    login2_dir.mkdir(parents=True)
    pct_by_dir = {str(login2_dir.resolve()): pct2}

    if agent == "claude":
        _write_fake_claude(bin_dir, calls, pct_by_dir, default_pct=pct1)
        _write_fake_codex(bin_dir, tmp_path / "unused_codex.txt", default_pct=5.0)
    else:
        _write_fake_codex(bin_dir, calls, pct_by_dir, default_pct=pct1)
        _write_fake_claude(bin_dir, tmp_path / "unused_claude.txt", default_pct=5.0)

    proj1 = tmp_path / "proj1"
    proj2 = proj1 if shared_state else (tmp_path / "proj2")
    limits = {agent: (70.0, 70.0)}
    _init_project(proj1, claude=(agent == "claude"), codex=(agent == "codex"), agent_limits=limits)
    if not shared_state:
        _init_project(proj2, claude=(agent == "claude"), codex=(agent == "codex"), agent_limits=limits)

    env1 = _isolated_env(home_root, bin_dir, spool_dir=spool)
    env2 = _isolated_env(
        home_root,
        bin_dir,
        spool_dir=spool,
        claude_dir=(login2_dir if agent == "claude" else None),
        codex_dir=(login2_dir if agent == "codex" else None),
    )

    # Login 1 (default): gets pct1 and is eligible.
    c1 = _run_agr(proj1, env1, "candidates", "--host", agent, "--json")
    assert c1.returncode == 0, c1.stderr
    assert json.loads(c1.stdout)["candidates"]
    s1 = json.loads(_run_agr(proj1, env1, "usage", "show", "--agent", agent, "--json").stdout)["agents"][agent]
    assert s1["session_5h"]["used_pct"] == pct1
    assert "login_key" not in s1

    # Login 2 (non-default): must probe on its own, see pct2, and be excluded for candidates/plan.
    c2 = _run_agr(proj2, env2, "candidates", "--host", agent, "--json")
    assert c2.returncode == 1
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 2
    s2 = json.loads(_run_agr(proj2, env2, "usage", "show", "--agent", agent, "--json").stdout)["agents"][agent]
    assert s2["session_5h"]["used_pct"] == pct2
    assert isinstance(s2.get("login_key"), str) and len(s2["login_key"]) == 12
    assert str(login2_dir) not in json.dumps(s2)

    # Switching back to login 1 still shows pct1 without re-probing.
    s1_again = json.loads(_run_agr(proj1, env1, "usage", "show", "--agent", agent, "--json").stdout)["agents"][agent]
    assert s1_again["session_5h"]["used_pct"] == pct1
    assert "login_key" not in s1_again

    # Verify per-login files exist with only that agent and no path leaks.
    key = s2["login_key"]
    state2 = Path(json.loads(_run_agr(proj2, env2, "paths").stdout)["state_root"])
    login_store = state2 / f"usage-{agent}-{key}.json"
    login_cache = spool / f"live_usage_cache-{agent}-{key}.json"
    assert login_store.is_file() and login_cache.is_file()
    store_data = json.loads(login_store.read_text(encoding="utf-8"))
    cache_data = json.loads(login_cache.read_text(encoding="utf-8"))
    assert list(store_data["agents"]) == [agent]
    assert list(cache_data["agents"]) == [agent]
    assert str(login2_dir) not in login_store.read_text(encoding="utf-8")
    assert str(login2_dir) not in login_cache.read_text(encoding="utf-8")

    # agr plan respects each login's own limits.
    dec1 = tmp_path / "dec1.json"
    dec1.write_text(json.dumps({
        "format": "howhard-routing-decision-v1",
        "decision_id": f"d-{agent}-1-{shared_state}",
        "chosen": {
            "agent": agent,
            "model": f"{agent}/{'claude-sonnet-4-6' if agent == 'claude' else 'gpt-6.2-sol'}",
            "effort": "medium",
            "surface": "native",
            "cell": f"{agent}/{'claude-sonnet-4-6' if agent == 'claude' else 'gpt-6.2-sol'}/medium",
        },
        "needs_review": False,
    }), encoding="utf-8")
    p1 = _run_agr(proj1, env1, "plan", "--host", agent, "--decision", str(dec1), "--prompt", "hi", "--json")
    assert p1.returncode == 0, p1.stderr
    p2 = _run_agr(proj2, env2, "plan", "--host", agent, "--decision", str(dec1), "--prompt", "hi", "--json")
    assert p2.returncode == 1

    # agr tui shows each login's own percentage when switched back and forth.
    if shared_state:
        snap1 = _run_tui_for_env(proj1, env1)
        assert snap1["agents"][agent]["session_5h"]["used_pct"] == pct1
        snap2 = _run_tui_for_env(proj2, env2)
        assert snap2["agents"][agent]["session_5h"]["used_pct"] == pct2


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_two_concurrent_logins_do_not_wait_for_each_other(tmp_path: Path, agent: str) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    proj = tmp_path / "proj"
    _init_project(proj, claude=(agent == "claude"), codex=(agent == "codex"))
    login2 = tmp_path / f"{agent}_2"
    login2.mkdir()
    if agent == "claude":
        _write_fake_claude(bin_dir, calls)
    else:
        _write_fake_codex(bin_dir, calls)
    ready1 = tmp_path / "ready_1"
    ready2 = tmp_path / "ready_2"
    env1 = {**_isolated_env(tmp_path / "r", bin_dir, spool_dir=spool), "TEST_READY_FILE": str(ready1), "TEST_WAIT_FILE": str(ready2)}
    env2 = {
        **_isolated_env(
            tmp_path / "r",
            bin_dir,
            spool_dir=spool,
            claude_dir=(login2 if agent == "claude" else None),
            codex_dir=(login2 if agent == "codex" else None),
        ),
        "TEST_READY_FILE": str(ready2),
        "TEST_WAIT_FILE": str(ready1),
    }

    p1 = subprocess.Popen([_agr_bin(), "candidates", "--host", agent, "--json"], cwd=proj, env=env1, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([_agr_bin(), "candidates", "--host", agent, "--json"], cwd=proj, env=env2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    o1, e1 = p1.communicate(timeout=60)
    o2, e2 = p2.communicate(timeout=60)
    assert p1.returncode == 0, e1
    assert p2.returncode == 0, e2
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 2


def test_separate_projects_do_not_share_check_or_failure(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    proj1 = tmp_path / "proj1"
    proj2 = tmp_path / "proj2"
    _init_project(proj1, claude=True)
    _init_project(proj2, claude=True)
    _write_fake_claude(bin_dir, calls, fail=True)
    login_dir = tmp_path / "claude_custom"
    login_dir.mkdir()
    env = _isolated_env(tmp_path / "r", bin_dir, spool_dir=spool, claude_dir=login_dir)

    p1 = subprocess.Popen([_agr_bin(), "candidates", "--host", "claude", "--json"], cwd=proj1, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([_agr_bin(), "candidates", "--host", "claude", "--json"], cwd=proj2, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p1.communicate(timeout=60)
    p2.communicate(timeout=60)
    assert p1.returncode == 1 and p2.returncode == 1
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 4


def test_manual_limit_of_login1_is_not_used_for_login2(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    proj = tmp_path / "proj"
    _init_project(proj, claude=True)
    _write_fake_claude(bin_dir, calls, default_pct=14.0)
    login2 = tmp_path / "claude2"
    login2.mkdir()
    env1 = _isolated_env(tmp_path / "r", bin_dir, spool_dir=spool)
    env2 = _isolated_env(tmp_path / "r", bin_dir, spool_dir=spool, claude_dir=login2)

    assert _run_agr(proj, env1, "usage", "set", "--agent", "claude", "--session-used-pct", "95", "--rate-limited").returncode == 0
    c2 = _run_agr(proj, env2, "candidates", "--host", "claude", "--json")
    assert c2.returncode == 0, c2.stderr
    assert json.loads(_run_agr(proj, env2, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]["session_5h"]["used_pct"] == 14.0
    assert json.loads(_run_agr(proj, env1, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]["rate_limited"] is True

    # usage clear on login 1 leaves login 2 intact.
    assert _run_agr(proj, env1, "usage", "clear", "--agent", "claude").returncode == 0
    assert json.loads(_run_agr(proj, env2, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]["session_5h"]["used_pct"] == 14.0

    # usage ingest on login 1 leaves login 2 intact.
    ingest_payload = json.dumps({
        "type": "result",
        "usage_report": {"rate_limits": {"limits": [{"kind": "session", "percent": 66.0}]}},
    })
    assert _run_agr(proj, env1, "usage", "ingest", "--agent", "claude", "--text", ingest_payload).returncode == 0
    assert json.loads(_run_agr(proj, env1, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]["session_5h"]["used_pct"] == 66.0
    assert json.loads(_run_agr(proj, env2, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]["session_5h"]["used_pct"] == 14.0


def test_claude_config_dir_symlink_missing_and_non_utf8(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    proj = tmp_path / "proj"
    _init_project(proj, claude=True)
    _write_fake_claude(bin_dir, calls, default_pct=19.0)

    root = tmp_path / "r"
    env_default = _isolated_env(root, bin_dir, spool_dir=spool)
    default_claude = Path(env_default["HOME"]) / ".claude"
    default_claude.mkdir(parents=True, exist_ok=True)
    link_to_default = tmp_path / "link_claude"
    link_to_default.symlink_to(default_claude)
    env_link = _isolated_env(root, bin_dir, spool_dir=spool, claude_dir=link_to_default)

    # 1. Symlink to ~/.claude uses default files and shares data with unset CLAUDE_CONFIG_DIR.
    assert _run_agr(proj, env_link, "usage", "set", "--agent", "claude", "--session-used-pct", "25").returncode == 0
    shown_def = json.loads(_run_agr(proj, env_default, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]
    assert shown_def["session_5h"]["used_pct"] == 25.0
    assert "login_key" not in shown_def
    state_root = Path(json.loads(_run_agr(proj, env_default, "paths").stdout)["state_root"])
    assert (state_root / "usage.json").is_file()
    assert not list(state_root.glob("usage-claude-*.json"))

    # 2. Non-existent directory works and gets its own login files.
    missing_dir = tmp_path / "never_created_claude"
    env_missing = _isolated_env(root, bin_dir, spool_dir=spool, claude_dir=missing_dir)
    assert _run_agr(proj, env_missing, "candidates", "--host", "claude", "--json").returncode == 0
    shown_missing = json.loads(_run_agr(proj, env_missing, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]
    assert shown_missing["session_5h"]["used_pct"] == 19.0
    assert (state_root / f"usage-claude-{shown_missing['login_key']}.json").is_file()

    # 3. Non-UTF-8 directory name works cleanly.
    non_utf8 = os.fsencode(tmp_path) + b"/claude-\xff\xfe"
    env_non_utf8 = _isolated_env(root, bin_dir, spool_dir=spool, claude_dir=non_utf8)
    assert _run_agr(proj, env_non_utf8, "candidates", "--host", "claude", "--json").returncode == 0
    shown_non_utf8 = json.loads(_run_agr(proj, env_non_utf8, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]
    key_u = shown_non_utf8["login_key"]
    assert key_u != shown_missing["login_key"]
    assert (state_root / f"usage-claude-{key_u}.json").is_file()
    assert (spool / f"live_usage_cache-claude-{key_u}.json").is_file()


@pytest.mark.parametrize("fault", ["damaged", "unreadable", "dangling_symlink", "symlink_to_bad"])
def test_faulty_login_file_behaves_like_usage_json(tmp_path: Path, fault: str) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    _write_fake_claude(bin_dir, calls, default_pct=12.0)

    def setup_and_corrupt(is_default: bool) -> tuple[Path, dict, subprocess.CompletedProcess[str]]:
        tag = "def" if is_default else "alt"
        proj = tmp_path / f"proj_{tag}"
        _init_project(proj, claude=True)
        login_dir = None if is_default else (tmp_path / f"cfg_{tag}")
        if login_dir:
            login_dir.mkdir()
        env = _isolated_env(tmp_path / f"r_{tag}", bin_dir, spool_dir=spool, claude_dir=login_dir)
        assert _run_agr(proj, env, "usage", "set", "--agent", "claude", "--session-used-pct", "10").returncode == 0
        state_root = Path(json.loads(_run_agr(proj, env, "paths").stdout)["state_root"])
        shown = json.loads(_run_agr(proj, env, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]
        target = state_root / ("usage.json" if is_default else f"usage-claude-{shown['login_key']}.json")
        if fault == "damaged":
            target.write_text("{bad json", encoding="utf-8")
        elif fault == "unreadable":
            target.chmod(0o000)
        elif fault == "dangling_symlink":
            target.unlink()
            target.symlink_to(tmp_path / f"missing_{tag}.json")
        else:
            bad = tmp_path / f"bad_target_{tag}.json"
            bad.write_text("{bad json", encoding="utf-8")
            target.unlink()
            target.symlink_to(bad)
        res = _run_agr(proj, env, "usage", "show", "--agent", "claude", "--json")
        if fault == "unreadable" and target.exists():
            target.chmod(0o644)
        return target, env, res

    _, _, def_res = setup_and_corrupt(True)
    _, _, alt_res = setup_and_corrupt(False)
    assert alt_res.returncode == def_res.returncode
    if def_res.returncode != 0:
        assert "usage store" in alt_res.stderr and "usage store" in def_res.stderr


@pytest.mark.parametrize("fault", ["damaged", "unreadable", "dangling_symlink"])
def test_faulty_login_cache_behaves_like_live_usage_cache(tmp_path: Path, fault: str) -> None:
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    _write_fake_claude(bin_dir, calls, default_pct=16.0)

    def run_with_fault(is_default: bool) -> dict:
        tag = "def" if is_default else "alt"
        proj = tmp_path / f"proj_{tag}"
        _init_project(proj, claude=True)
        login_dir = None if is_default else (tmp_path / f"cfg_{tag}")
        if login_dir:
            login_dir.mkdir()
        env = _isolated_env(tmp_path / f"r_{tag}", bin_dir, spool_dir=spool, claude_dir=login_dir)
        shown = json.loads(_run_agr(proj, env, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]
        cache_file = spool / ("live_usage_cache.json" if is_default else f"live_usage_cache-claude-{shown['login_key']}.json")
        if fault == "damaged":
            cache_file.write_text("{bad json", encoding="utf-8")
        elif fault == "unreadable":
            cache_file.write_text("{}", encoding="utf-8")
            cache_file.chmod(0o000)
        else:
            cache_file.symlink_to(tmp_path / f"missing_cache_{tag}.json")
        res = _run_agr(proj, env, "candidates", "--host", "claude", "--json")
        if fault == "unreadable" and cache_file.exists():
            cache_file.chmod(0o644)
        assert res.returncode == 0, res.stderr
        return json.loads(_run_agr(proj, env, "usage", "show", "--agent", "claude", "--json").stdout)["agents"]["claude"]

    def_state = run_with_fault(True)
    alt_state = run_with_fault(False)
    assert def_state["session_5h"]["used_pct"] == 16.0
    assert alt_state["session_5h"]["used_pct"] == 16.0


def test_symlink_loop_default_dir_and_missing_home_without_passwd(tmp_path: Path, monkeypatch) -> None:
    import pwd
    from agroute.config import load_config
    from agroute.usage import _agent_login_key, _usage_probe_lock_path

    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.txt"
    spool = tmp_path / "spool"
    proj = tmp_path / "proj"
    _init_project(proj, claude=True)
    _write_fake_claude(bin_dir, calls, default_pct=19.0)
    root = tmp_path / "r"
    env = _isolated_env(root, bin_dir, spool_dir=spool)
    loop_default = Path(env["HOME"]) / ".claude"
    loop_default.symlink_to(loop_default)
    other = tmp_path / "other_claude"
    other.mkdir()
    env_other = {**env, "CLAUDE_CONFIG_DIR": str(other)}

    # Symlink loop at ~/.claude must not fail when CLAUDE_CONFIG_DIR is set.
    shown_loop = _run_agr(proj, env_other, "usage", "show", "--agent", "claude", "--json")
    assert shown_loop.returncode == 0, shown_loop.stderr
    assert json.loads(shown_loop.stdout)["agents"]["claude"]["login_key"]
    assert _run_agr(proj, env_other, "usage", "set", "--agent", "claude", "--session-used-pct", "33").returncode == 0
    assert _run_agr(proj, env_other, "candidates", "--host", "claude", "--json").returncode == 0

    # Missing HOME and missing passwd entry must not raise RuntimeError.
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(spool))
    def no_passwd(_uid):
        raise KeyError("no passwd")
    monkeypatch.setattr(pwd, "getpwuid", no_passwd)
    assert isinstance(_agent_login_key("claude"), str)
    cfg = load_config(project=proj)
    assert _usage_probe_lock_path(cfg, "claude") is not None


@pytest.mark.parametrize("filename", ["usage-claude-0123456789ab.json", "usage-codex-0123456789ab.json"])
def test_validate_store_refuses_unclaimed_login_usage_files(tmp_path: Path, filename: str) -> None:
    from agroute import AgRouteError
    from agroute.state import validate_store

    store = tmp_path / "store"
    store.mkdir()
    (store / filename).write_text('{"format":"agroute-usage-store-v1","agents":{}}', encoding="utf-8")
    with pytest.raises(AgRouteError, match="refusing unclaimed store"):
        validate_store(store)
    (store / "usage.lock").write_bytes(b"")
    with pytest.raises(AgRouteError, match="refusing unclaimed store"):
        validate_store(store)
    (store / "store.json").write_text('{"format":"agroute-store-v1","project":"' + "0" * 32 + '"}', encoding="utf-8")
    validate_store(store)


FIXED_T0 = "2026-11-21T10:00:00Z"
FIXED_T1 = "2026-11-21T10:02:00Z"
FIXED_T2 = "2026-11-21T10:04:00Z"
FIXED_T3 = "2026-11-21T10:06:00Z"
FIXED_RESET_5H = "2026-11-21T15:00:00Z"
FIXED_RESET_7D = "2026-11-25T00:00:00Z"


def _write_fixed_credit_fakes(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    claude_script = bin_dir / "claude"
    claude_script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if sys.argv[1:3] == ['auth', 'status']:\n"
        "    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'subscriptionType': 'max'}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({\n"
        "    'type': 'result',\n"
        "    'usage_report': {\n"
        "        'rate_limits': {\n"
        "            'limits': [\n"
        f"                {{'kind': 'session', 'percent': 10.0, 'resets_at': {FIXED_RESET_5H!r}}},\n"
        f"                {{'kind': 'weekly_all', 'percent': 10.0, 'resets_at': {FIXED_RESET_7D!r}}},\n"
        f"                {{'kind': 'weekly_fable', 'percent': 75.0, 'resets_at': {FIXED_RESET_7D!r}}},\n"
        "            ]\n"
        "        }\n"
        "    },\n"
        "}))\n",
        encoding="utf-8",
    )
    claude_script.chmod(0o755)

    codex_script = bin_dir / "codex"
    codex_script.write_text(
        f"#!{sys.executable}\n"
        "from datetime import datetime\n"
        "import json, sys\n"
        f"reset_5h = int(datetime.fromisoformat({FIXED_RESET_5H.replace('Z', '+00:00')!r}).timestamp())\n"
        f"reset_7d = int(datetime.fromisoformat({FIXED_RESET_7D.replace('Z', '+00:00')!r}).timestamp())\n"
        "if sys.argv[1:2] == ['app-server']:\n"
        "    for line in sys.stdin:\n"
        "        msg = json.loads(line)\n"
        "        if msg.get('id') == 2:\n"
        "            print(json.dumps({\n"
        "                'id': 2,\n"
        "                'result': {\n"
        "                    'rateLimits': {\n"
        "                        'planType': 'plus',\n"
        "                        'ordinaryUsageAllowed': True,\n"
        "                        'primary': {'usedPercent': 15.0, 'windowDurationMins': 300, 'resetsAt': reset_5h},\n"
        "                        'secondary': {'usedPercent': 15.0, 'windowDurationMins': 10080, 'resetsAt': reset_7d},\n"
        "                    }\n"
        "                },\n"
        "            }), flush=True)\n"
        "            sys.exit(0)\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    codex_script.chmod(0o755)


def _setup_credit_login_project(tmp_path: Path, agent: str) -> tuple[Path, dict, dict, str, str]:
    bin_dir = tmp_path / "bin"
    _write_fixed_credit_fakes(bin_dir)
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    if agent == "claude":
        cfg_text = (
            "[agents.claude]\n"
            'plan = "max-5x"\n'
            'native_candidates = [{model = "claude-fable-5-2", effort = "high"}]\n'
            'cli_candidates = [{model = "claude-fable-5-2", effort = "high"}]\n'
            "[agents.codex]\nenabled = false\n"
            "[agents.agy]\nenabled = false\n"
        )
        qualified_model, effort = "claude/claude-fable-5-2", "high"
    else:
        cfg_text = (
            "[agents.codex]\n"
            'plan = "plus-20"\n'
            'native_candidates = [{model = "gpt-6.2-sol", effort = "medium"}]\n'
            'cli_candidates = [{model = "gpt-6.2-sol", effort = "medium"}]\n'
            "[agents.claude]\nenabled = false\n"
            "[agents.agy]\nenabled = false\n"
        )
        qualified_model, effort = "codex/gpt-6.2-sol", "medium"
    (proj / "agroute.toml").write_text(cfg_text, encoding="utf-8")

    root = tmp_path / "root"
    spool = tmp_path / "spool"
    home = root / "home"
    default_claude = home / ".claude"
    default_codex = home / ".codex"
    login2_dir = tmp_path / f"{agent}_login2"
    for p in (default_claude, default_codex, login2_dir):
        p.mkdir(parents=True, exist_ok=True)

    env1 = _isolated_env(
        root,
        bin_dir,
        spool_dir=spool,
        claude_dir=default_claude,
        codex_dir=default_codex,
    )
    env2 = _isolated_env(
        root,
        bin_dir,
        spool_dir=spool,
        claude_dir=(login2_dir if agent == "claude" else default_claude),
        codex_dir=(login2_dir if agent == "codex" else default_codex),
    )
    return proj, env1, env2, qualified_model, effort


def _write_credit_decision(
    tmp_path: Path,
    name: str,
    decision_id: str,
    qualified_model: str,
    effort: str,
    needed_credit_usd: float,
) -> Path:
    path = tmp_path / f"{name}.json"
    path.write_text(
        json.dumps(
            {
                "format": "howhard-decision-v9",
                "decision_id": decision_id,
                "chosen": {"model": qualified_model, "effort": effort},
                "selection": {
                    "cap_met": True,
                    "needs_review": False,
                    "cells": [
                        {
                            "model": qualified_model,
                            "effort": effort,
                            "J": 2.0,
                            "needed_credit_usd": needed_credit_usd,
                            "session_cost_usd": round(needed_credit_usd * 0.2, 6),
                            "cost_per_credit": 0.2,
                            "admissible": True,
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _available_credit(proj: Path, env: dict, agent: str, qualified_model: str, now: str) -> float:
    res = _run_agr(proj, env, "candidates", "--host", agent, "--now", now, "--json")
    assert res.returncode == 0, res.stderr
    cands = {c["model"]: c for c in json.loads(res.stdout)["candidates"]}
    avail = cands[qualified_model]["credit_budget"]["available_credit_usd"]
    shown = _run_agr(proj, env, "usage", "show", "--agent", agent, "--now", now, "--json")
    assert shown.returncode == 0, shown.stderr
    bare_model = qualified_model.split("/", 1)[1]
    shown_avail = json.loads(shown.stdout)["agents"][agent]["models"][bare_model]["credit_budget"]["available_credit_usd"]
    assert shown_avail == pytest.approx(avail)
    return avail


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_plan_of_login1_leaves_credit_of_login2_unchanged(tmp_path: Path, agent: str) -> None:
    from agroute.route_store import read_reservation_snapshot

    proj, env1, env2, qualified_model, effort = _setup_credit_login_project(tmp_path, agent)
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)

    dec1 = _write_credit_decision(tmp_path, "dec1", f"dec-{agent}-l1", qualified_model, effort, 10.0)
    p1 = _run_agr(proj, env1, "plan", "--host", agent, "--decision", str(dec1), "--prompt", "worker 1", "--now", FIXED_T0, "--json")
    assert p1.returncode == 0, p1.stderr

    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(5.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)

    # Login 2 can still reserve 10 USD of its own 15 USD without affecting login 1's 5 USD.
    dec2 = _write_credit_decision(tmp_path, "dec2", f"dec-{agent}-l2", qualified_model, effort, 10.0)
    p2 = _run_agr(proj, env2, "plan", "--host", agent, "--decision", str(dec2), "--prompt", "worker 2", "--now", FIXED_T0, "--json")
    assert p2.returncode == 0, p2.stderr
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(5.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T0) == pytest.approx(5.0)

    login2_key = json.loads(_run_agr(proj, env2, "usage", "show", "--agent", agent, "--now", FIXED_T0, "--json").stdout)["agents"][agent]["login_key"]
    state_root = Path(json.loads(_run_agr(proj, env1, "paths").stdout)["state_root"])
    snap = json.loads(read_reservation_snapshot(state_root).decode("utf-8"))["reservations"]
    by_dec = {entry["decision_id"]: entry for entry in snap}
    assert "login_key" not in by_dec[f"dec-{agent}-l1"]
    assert by_dec[f"dec-{agent}-l2"]["login_key"] == login2_key


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_new_reading_and_clear_of_login2_keep_reservation_of_login1(tmp_path: Path, agent: str) -> None:
    proj, env1, env2, qualified_model, effort = _setup_credit_login_project(tmp_path, agent)
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)

    dec1 = _write_credit_decision(tmp_path, "dec1", f"dec-keep-{agent}-1", qualified_model, effort, 10.0)
    assert _run_agr(proj, env1, "plan", "--host", agent, "--decision", str(dec1), "--prompt", "w1", "--now", FIXED_T0, "--json").returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(5.0)

    # New probe reading on login 2 must not release login 1's reservation.
    assert _run_agr(proj, env2, "usage", "probe", "--agent", agent, "--now", FIXED_T1, "--json").returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T1) == pytest.approx(5.0)

    # Ingested reading on login 2 must not release login 1's reservation either.
    if agent == "claude":
        ingest_text = json.dumps({
            "type": "result",
            "usage_report": {
                "rate_limits": {
                    "limits": [
                        {"kind": "session", "percent": 10.0, "resets_at": FIXED_RESET_5H},
                        {"kind": "weekly_all", "percent": 10.0, "resets_at": FIXED_RESET_7D},
                        {"kind": "weekly_fable", "percent": 75.0, "resets_at": FIXED_RESET_7D},
                    ]
                }
            },
        })
    else:
        ingest_text = json.dumps({
            "rate_limits": {
                "session_5h": {"used_pct": 15.0, "reset_at": FIXED_RESET_5H},
                "weekly_7d": {"used_pct": 15.0, "reset_at": FIXED_RESET_7D},
            }
        })
    assert _run_agr(proj, env2, "usage", "ingest", "--agent", agent, "--text", ingest_text, "--now", FIXED_T1, "--json").returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T1) == pytest.approx(5.0)

    # `agr usage clear` on login 2 (targeted and all-agents) must keep login 1's reservation.
    assert _run_agr(proj, env2, "usage", "clear", "--agent", agent).returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T2) == pytest.approx(5.0)
    assert _run_agr(proj, env2, "usage", "clear").returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T2) == pytest.approx(5.0)

    # Reserve 6 USD on login 2, then probe login 1: login 1's reservation releases while login 2's stays.
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T2) == pytest.approx(15.0)
    dec2 = _write_credit_decision(tmp_path, "dec2", f"dec-keep-{agent}-2", qualified_model, effort, 6.0)
    assert _run_agr(proj, env2, "plan", "--host", agent, "--decision", str(dec2), "--prompt", "w2", "--now", FIXED_T2, "--json").returncode == 0
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T2) == pytest.approx(9.0)

    assert _run_agr(proj, env1, "usage", "probe", "--agent", agent, "--now", FIXED_T3, "--json").returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T3) == pytest.approx(15.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T3) == pytest.approx(9.0)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_close_from_other_login_releases_route_reservation(tmp_path: Path, agent: str) -> None:
    proj, env1, env2, qualified_model, effort = _setup_credit_login_project(tmp_path, agent)
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)

    dec1 = _write_credit_decision(tmp_path, "dec1", f"dec-close-{agent}-1", qualified_model, effort, 10.0)
    p1 = _run_agr(proj, env1, "plan", "--host", agent, "--decision", str(dec1), "--prompt", "w1", "--now", FIXED_T0, "--json")
    assert p1.returncode == 0, p1.stderr
    route1 = json.loads(p1.stdout)["route_id"]
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(5.0)

    c_from_2 = _run_agr(proj, env2, "close", route1, "--status", "cancelled", "--now", FIXED_T1, "--json")
    assert c_from_2.returncode == 0, c_from_2.stderr
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T1) == pytest.approx(15.0)

    dec2 = _write_credit_decision(tmp_path, "dec2", f"dec-close-{agent}-2", qualified_model, effort, 10.0)
    p2 = _run_agr(proj, env2, "plan", "--host", agent, "--decision", str(dec2), "--prompt", "w2", "--now", FIXED_T1, "--json")
    assert p2.returncode == 0, p2.stderr
    route2 = json.loads(p2.stdout)["route_id"]
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T1) == pytest.approx(5.0)

    c_from_1 = _run_agr(proj, env1, "close", route2, "--status", "cancelled", "--now", FIXED_T2, "--json")
    assert c_from_1.returncode == 0, c_from_1.stderr
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T2) == pytest.approx(15.0)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_reservation_without_login_key_belongs_to_default_login(tmp_path: Path, agent: str) -> None:
    proj, env1, env2, qualified_model, _ = _setup_credit_login_project(tmp_path, agent)
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)

    state_root = Path(json.loads(_run_agr(proj, env1, "paths").stdout)["state_root"])
    bare_model = qualified_model.split("/", 1)[1]
    pools = (
        [
            {"pool_group": "shared", "window": "session_5h", "reset_at": FIXED_RESET_5H},
            {"pool_group": "fable", "window": "weekly_7d", "reset_at": FIXED_RESET_7D},
            {"pool_group": "shared", "window": "weekly_7d", "reset_at": FIXED_RESET_7D},
        ]
        if agent == "claude"
        else [
            {"pool_group": "shared", "window": "session_5h", "reset_at": FIXED_RESET_5H},
            {"pool_group": "shared", "window": "weekly_7d", "reset_at": FIXED_RESET_7D},
        ]
    )
    (state_root / "reservations.json").write_text(
        json.dumps(
            {
                "format": "agroute-reservations-v1",
                "reservations": [
                    {
                        "route_id": f"route-legacy-{agent}",
                        "decision_id": f"dec-legacy-{agent}",
                        "agent": agent,
                        "model": bare_model,
                        "reserved_credit_usd": 10.0,
                        "created_at": FIXED_T1,
                        "pools": pools,
                    }
                ],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T1) == pytest.approx(5.0)
    assert _available_credit(proj, env2, agent, qualified_model, FIXED_T1) == pytest.approx(15.0)

    # Clearing login 2 leaves the keyless reservation for the default login; probing login 1 releases it.
    assert _run_agr(proj, env2, "usage", "clear", "--agent", agent).returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T1) == pytest.approx(5.0)
    assert _run_agr(proj, env1, "usage", "probe", "--agent", agent, "--now", FIXED_T2, "--json").returncode == 0
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T2) == pytest.approx(15.0)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_stored_reservation_of_default_login_has_no_login_key(tmp_path: Path, agent: str) -> None:
    from agroute.route_store import read_reservation_snapshot

    proj, env1, _, qualified_model, effort = _setup_credit_login_project(tmp_path, agent)
    assert _available_credit(proj, env1, agent, qualified_model, FIXED_T0) == pytest.approx(15.0)

    dec = _write_credit_decision(tmp_path, "dec_def", f"dec-def-{agent}", qualified_model, effort, 10.0)
    p = _run_agr(proj, env1, "plan", "--host", agent, "--decision", str(dec), "--prompt", "default worker", "--now", FIXED_T0, "--json")
    assert p.returncode == 0, p.stderr

    state_root = Path(json.loads(_run_agr(proj, env1, "paths").stdout)["state_root"])
    raw_bytes = read_reservation_snapshot(state_root)
    assert raw_bytes is not None
    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert len(parsed["reservations"]) == 1
    entry = parsed["reservations"][0]
    assert "login_key" not in entry
    assert set(entry) == {"route_id", "decision_id", "agent", "model", "reserved_credit_usd", "created_at", "pools"}

