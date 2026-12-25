"""A hanging or failing `agy models` runs at most once per `agr` command (#388)."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from agroute import Router, discovery
from agroute.cli import main as cli_main

FAKE_AGY = """\
import os
import sys
import time

if sys.argv[1:2] == ["models"]:
    with open(os.environ["AGR388_STARTS"], "a", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\\n")
    mode = os.environ.get("AGR388_MODE", "nonzero")
    if mode == "hang":
        time.sleep(300)
    elif mode == "answer":
        print("gemini-4-carbon-high Gemini 4 Carbon (High)", flush=True)
        sys.exit(0)
    elif mode == "empty":
        sys.exit(0)
    sys.exit(1)
sys.exit(1)
"""


def _reap_recorded(starts_file: Path) -> None:
    if not starts_file.exists():
        return
    for text in starts_file.read_text(encoding="utf-8").split():
        if text.isdigit():
            try:
                os.kill(int(text), signal.SIGKILL)
            except OSError:
                pass


def _starts(starts_file: Path) -> list[int]:
    if not starts_file.exists():
        return []
    return [int(text) for text in starts_file.read_text(encoding="utf-8").split() if text.isdigit()]


def _clear_agy_cache() -> None:
    discovery._MEM_CACHE.clear()
    spool_dir = os.environ.get("AGROUTE_SPOOL_DIR")
    if spool_dir:
        (Path(spool_dir) / "agy_models_cache.json").unlink(missing_ok=True)


def _setup_repo(request, tmp_path: Path, monkeypatch, mode: str):
    """Prepare an isolated git repo, fake `agy` on a clean PATH, and fresh usage state."""
    repo = tmp_path / "repo"
    bindir = tmp_path / "bin"
    home = tmp_path / "home"
    starts_file = tmp_path / "agy_models_starts"
    for directory in (repo, bindir, home):
        directory.mkdir(parents=True, exist_ok=True)

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.chdir(repo)

    fake_agy = bindir / "agy"
    fake_agy.write_text(f"#!{sys.executable}\n{FAKE_AGY}", encoding="utf-8")
    fake_agy.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGR388_STARTS", str(starts_file))
    monkeypatch.setenv("AGR388_MODE", mode)
    monkeypatch.setattr(discovery, "AGY_MODELS_TIMEOUT_SECONDS", 0.5)
    request.addfinalizer(lambda: _reap_recorded(starts_file))

    _clear_agy_cache()

    router = Router(project=repo)
    router.usage_set("codex", session_used_pct=10, weekly_used_pct=10)
    router.usage_set("claude", session_used_pct=10, weekly_used_pct=10)
    router.usage_set("agy", tier="gemini-5h", tier_used_pct=10)

    decision_file = tmp_path / "decision.json"
    decision_file.write_text(
        json.dumps(
            {
                "decision_id": "issue-388-decision",
                "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"},
            }
        ),
        encoding="utf-8",
    )
    return repo, starts_file, decision_file


def _clean_subprocess_env(starts_file: Path, mode: str) -> dict[str, str]:
    keys = (
        "PATH",
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "AGROUTE_SPOOL_DIR",
        "AGROUTE_AGY_STATE_DIR",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    )
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env["AGR388_STARTS"] = str(starts_file)
    env["AGR388_MODE"] = mode
    return env


def _run_agr_subprocess(repo: Path, env: dict[str, str], argv: list[str], *, timeout_seconds: float | None = None):
    if timeout_seconds is None:
        cmd = [sys.executable, "-m", "agroute", *argv]
    else:
        bootstrap = (
            "import sys; from agroute import discovery; from agroute.cli import main; "
            f"discovery.AGY_MODELS_TIMEOUT_SECONDS = {timeout_seconds!r}; "
            "raise SystemExit(main(sys.argv[1:]))"
        )
        cmd = [sys.executable, "-c", bootstrap, *argv]
    return subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("mode", ["hang", "nonzero"])
@pytest.mark.parametrize("command", ["models_refresh", "candidates", "plan", "inventory"])
def test_failing_or_hanging_agy_models_runs_once_per_command(request, tmp_path, monkeypatch, capsys, mode, command):
    _, starts_file, decision_file = _setup_repo(request, tmp_path, monkeypatch, mode)
    cache_file = Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json"

    argv_map = {
        "models_refresh": ["models", "--refresh"],
        "candidates": ["candidates", "--host", "claude", "--json"],
        "plan": ["plan", "--host", "claude", "--decision", str(decision_file), "--prompt", "check"],
        "inventory": ["inventory", "--host", "claude"],
    }
    rc = cli_main(argv_map[command])
    out = capsys.readouterr().out

    assert rc == 0
    assert len(_starts(starts_file)) == 1
    assert not cache_file.exists()

    if command == "candidates":
        payload = json.loads(out)
        assert any(
            entry["agent"] == "agy" and entry["reason"] == "no cli_candidates discovered or configured for 'agy'"
            for entry in payload["excluded"]
        )
    elif command == "inventory":
        assert "claude/claude-sonnet-4-6" in out


@pytest.mark.parametrize("mode", ["hang", "nonzero"])
def test_next_command_tries_again_because_failure_is_not_cached_on_disk(request, tmp_path, monkeypatch, mode):
    repo, starts_file, _ = _setup_repo(request, tmp_path, monkeypatch, mode)
    cache_file = Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json"
    timeout_override = 0.5 if mode == "hang" else None

    first = _run_agr_subprocess(
        repo, _clean_subprocess_env(starts_file, mode), ["candidates", "--host", "claude", "--json"],
        timeout_seconds=timeout_override,
    )
    assert first.returncode == 0, first.stderr
    assert len(_starts(starts_file)) == 1
    assert not cache_file.exists()

    second = _run_agr_subprocess(
        repo, _clean_subprocess_env(starts_file, mode), ["candidates", "--host", "claude", "--json"],
        timeout_seconds=timeout_override,
    )
    assert second.returncode == 0, second.stderr
    assert len(_starts(starts_file)) == 2
    assert not cache_file.exists()

    third = _run_agr_subprocess(
        repo, _clean_subprocess_env(starts_file, "answer"), ["candidates", "--host", "claude", "--json"],
    )
    assert third.returncode == 0, third.stderr
    assert len(_starts(starts_file)) == 3
    assert cache_file.is_file()
    payload = json.loads(third.stdout)
    assert any(cell["agent"] == "agy" and cell["model"] == "agy/gemini-4-carbon-high" for cell in payload["candidates"])


def test_tui_style_later_refresh_in_same_process_retries_after_failure_ttl(request, tmp_path, monkeypatch):
    repo, starts_file, _ = _setup_repo(request, tmp_path, monkeypatch, "nonzero")
    cache_file = Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json"
    now = [10_000.0]
    monkeypatch.setattr(discovery.time, "time", lambda: now[0])

    router = Router(project=repo)
    snap1 = router.snapshot(all_repos=False)
    assert snap1["agents"]["agy"]["models"] == {}
    assert len(_starts(starts_file)) == 1
    assert not cache_file.exists()

    # Within the failure window, periodic TUI refreshes reuse the in-memory failure.
    now[0] += 30.0
    router.snapshot(all_repos=False)
    assert len(_starts(starts_file)) == 1

    # Once the failure window expires, a later refresh tries again.
    now[0] += 31.0
    router.snapshot(all_repos=False)
    assert len(_starts(starts_file)) == 2
    assert not cache_file.exists()

    # When `agy models` recovers after the next window, the refresh caches and serves it.
    now[0] += 61.0
    monkeypatch.setenv("AGR388_MODE", "answer")
    snap4 = router.snapshot(all_repos=False)
    assert len(_starts(starts_file)) == 3
    assert cache_file.is_file()
    assert "gemini-4-carbon-high" in snap4["agents"]["agy"]["models"]


def test_explicit_refresh_after_recent_failure_runs_once_not_per_caller(request, tmp_path, monkeypatch, capsys):
    repo, starts_file, _ = _setup_repo(request, tmp_path, monkeypatch, "nonzero")
    now = [10_000.0]
    monkeypatch.setattr(discovery.time, "time", lambda: now[0])

    assert cli_main(["candidates", "--host", "claude", "--json"]) == 0
    capsys.readouterr()
    assert len(_starts(starts_file)) == 1

    # Still within the failure TTL: explicit `--refresh` tries once, not per surface/caller.
    now[0] += 5.0
    assert cli_main(["models", "--refresh"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["agents"]["agy"]["native_candidates"] == []
    assert out["agents"]["agy"]["cli_candidates"] == []
    assert len(_starts(starts_file)) == 2

    # When native_candidates is configured explicitly, cli_candidates still refreshes once.
    cfg = repo / "agroute.toml"
    cfg.write_text(
        '[agents.agy]\nnative_candidates = [{ model = "pro", effort = "high" }]\n',
        encoding="utf-8",
    )
    now[0] += 5.0
    assert cli_main(["models", "--refresh", "--config", str(cfg)]) == 0
    capsys.readouterr()
    assert len(_starts(starts_file)) == 3


def test_good_answer_keeps_cache_file_age_and_preserves_existing_cache_on_failed_refresh(
    request, tmp_path, monkeypatch, capsys
):
    _, starts_file, _ = _setup_repo(request, tmp_path, monkeypatch, "answer")
    cache_file = Path(os.environ["AGROUTE_SPOOL_DIR"]) / "agy_models_cache.json"
    now = [10_000.0]
    monkeypatch.setattr(discovery.time, "time", lambda: now[0])

    assert cli_main(["models", "--refresh"]) == 0
    models_out = json.loads(capsys.readouterr().out)
    assert len(_starts(starts_file)) == 1
    assert [c["model"] for c in models_out["agents"]["agy"]["native_candidates"]] == ["gemini-4-carbon-high"]
    assert [c["model"] for c in models_out["agents"]["agy"]["cli_candidates"]] == ["gemini-4-carbon-high"]
    cached_doc = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached_doc["format"] == "agroute-agy-models-cache-v1"
    assert cached_doc["fetched_at"] == 10_000.0

    # Within the 1-hour cache TTL, `candidates` reuses the cache without re-running `agy models`.
    now[0] += 600.0
    assert cli_main(["candidates", "--host", "claude", "--json"]) == 0
    cands_out = json.loads(capsys.readouterr().out)
    assert len(_starts(starts_file)) == 1
    assert any(cell["model"] == "agy/gemini-4-carbon-high" for cell in cands_out["candidates"])

    # A failing `--refresh` runs once, returns empty consistently, and does not clobber the cache file.
    monkeypatch.setenv("AGR388_MODE", "nonzero")
    now[0] += 10.0
    assert cli_main(["models", "--refresh"]) == 0
    failed_out = json.loads(capsys.readouterr().out)
    assert len(_starts(starts_file)) == 2
    assert failed_out["agents"]["agy"]["native_candidates"] == []
    assert failed_out["agents"]["agy"]["cli_candidates"] == []
    assert json.loads(cache_file.read_text(encoding="utf-8")) == cached_doc

    # After the 1-hour cache TTL expires, a new process (cleared memory cache) refreshes from `agy models`.
    discovery._MEM_CACHE.clear()
    monkeypatch.setenv("AGR388_MODE", "answer")
    now[0] = 10_000.0 + 3601.0
    assert cli_main(["candidates", "--host", "claude", "--json"]) == 0
    capsys.readouterr()
    assert len(_starts(starts_file)) == 3
