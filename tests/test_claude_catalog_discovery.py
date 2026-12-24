"""Claude model catalog selection, companion badges files, and missing-effort warnings (#339)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import agroute
from agroute import Router
from agroute.cli import main
from agroute.discovery import claude_alias_targets, discover_claude_candidates

NOW = "2026-12-24T12:00:00Z"
FIVE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]


@pytest.fixture(autouse=True)
def isolated_cli_env(tmp_path_factory, monkeypatch):
    """Ensure no real codex/claude/agy binaries or ambient home directory are visible."""
    programs = tmp_path_factory.mktemp("programs")
    for name in ("git", "sh", "true"):
        found = shutil.which(name)
        if found:
            (programs / name).symlink_to(found)
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("PYTHONPATH", str(Path(agroute.__file__).parents[1]))
    for var in (
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_FABLE_MODEL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ):
        monkeypatch.delenv(var, raising=False)


def _catalog_dir() -> Path:
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "cache" / "model-catalog"
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json(path: Path, payload: object, *, mtime_ns: int | None = None) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def _catalog_payload(models: list[dict], *, alias_targets: dict | None = None) -> dict:
    config: dict = {"models": models}
    if alias_targets is not None:
        config["provider_alias_targets"] = alias_targets
    return {"version": 2, "catalog": {"config": config}}


def _four_family_models(*, with_runtime: bool = True, efforts: list[str] | None = FIVE_EFFORTS) -> list[dict]:
    entries = []
    for family, model_id, short in (
        ("opus", "claude-opus-5-6", "Opus"),
        ("fable", "claude-fable-5-2", "Fable"),
        ("sonnet", "claude-sonnet-5-6", "Sonnet"),
        ("haiku", "claude-haiku-5-5", "Haiku"),
    ):
        entry: dict = {"id": model_id, "short_name": short, "section": "main", "quick_select": True}
        if with_runtime:
            runtime: dict = {"family": family}
            if efforts is not None:
                runtime["effort_levels"] = list(efforts)
                if efforts:
                    runtime["default_effort"] = "medium" if "medium" in efforts else efforts[0]
            entry["runtime"] = runtime
        else:
            entry["badges"] = ["recommended"]
        entries.append(entry)
    return entries


def _run_candidates_json(tmp_path: Path, capsys, *, host: str = "claude", include_agents: str | None = "claude"):
    state_dir = tmp_path / "state"
    argv = [
        "candidates",
        "--host",
        host,
        "--no-user-config",
        "--state-dir",
        str(state_dir),
        "--now",
        NOW,
        "--json",
    ]
    if include_agents is not None:
        argv.extend(["--include-agents", include_agents])
    rc = main(argv)
    captured = capsys.readouterr()
    return rc, json.loads(captured.out), captured.err


def _efforts_by_model(candidates: list[dict]) -> dict[str, list[str | None]]:
    grouped: dict[str, list[str | None]] = {}
    for cell in candidates:
        grouped.setdefault(cell["model"], []).append(cell["effort"])
    return grouped


@pytest.mark.parametrize(
    ("catalog_name", "badges_name", "badges_delta_ns"),
    [
        ("prod-cc.json", "prod-cc.badges.json", 1_000_000),
        ("prod-cc.json", "prod-cc.badges.json", -1_000_000),
        ("prod-cc.json", "prod-cc.badges.json", 0),
        ("aaa-cc.json", "zzz-cc.badges.json", 0),
    ],
    ids=["badges-newer", "badges-older", "same-age-default-names", "same-age-badges-sorts-first"],
)
def test_catalog_with_badges_companion_offers_every_effort_level(
    tmp_path, capsys, catalog_name, badges_name, badges_delta_ns
):
    cat_dir = _catalog_dir()
    base_ns = 1_760_000_000_000_000_000
    aliases = {
        "opus": {"default": "claude-opus-5-6"},
        "fable": {"default": "claude-fable-5-2"},
        "sonnet": {"default": "claude-sonnet-5-6"},
        "haiku": {"default": "claude-haiku-5-5"},
    }
    _write_json(
        cat_dir / catalog_name,
        _catalog_payload(_four_family_models(with_runtime=True, efforts=FIVE_EFFORTS), alias_targets=aliases),
        mtime_ns=base_ns,
    )
    _write_json(
        cat_dir / badges_name,
        _catalog_payload(_four_family_models(with_runtime=False)),
        mtime_ns=base_ns + badges_delta_ns,
    )

    rc, payload, _ = _run_candidates_json(tmp_path, capsys)
    assert rc == 0
    assert payload["warnings"] == []
    by_model = _efforts_by_model(payload["candidates"])
    assert by_model == {
        "claude/claude-opus-5-6": FIVE_EFFORTS,
        "claude/claude-fable-5-2": FIVE_EFFORTS,
        "claude/claude-sonnet-5-6": FIVE_EFFORTS,
        "claude/claude-haiku-5-5": FIVE_EFFORTS,
    }
    assert claude_alias_targets() == {
        "opus": "claude-opus-5-6",
        "fable": "claude-fable-5-2",
        "sonnet": "claude-sonnet-5-6",
        "haiku": "claude-haiku-5-5",
    }


@pytest.mark.parametrize("runtime_value", [None, "missing"], ids=["runtime-null", "runtime-absent"])
def test_file_without_runtime_is_never_taken_for_catalog(tmp_path, capsys, runtime_value):
    cat_dir = _catalog_dir()
    models = _four_family_models(with_runtime=False)
    if runtime_value is None:
        for model in models:
            model["runtime"] = None
    _write_json(
        cat_dir / "prod-cc.badges.json",
        _catalog_payload(models, alias_targets={"opus": {"default": "claude-opus-5-6"}}),
    )

    assert discover_claude_candidates() == []
    assert claude_alias_targets() == {}

    # With only Claude included, no model is offered at medium and warnings explains why.
    rc_only, only_payload, _ = _run_candidates_json(tmp_path, capsys, host="claude", include_agents="claude")
    assert rc_only == 1
    assert only_payload["candidates"] == []
    assert len(only_payload["warnings"]) == 1
    warning = only_payload["warnings"][0]
    assert "effort" in warning.lower()
    assert "refresh" in warning.lower() or "agroute.toml" in warning.lower()

    # With other agents enabled, Claude is excluded (never offered as medium) and warned once.
    rc_all, all_payload, _ = _run_candidates_json(tmp_path, capsys, host="codex", include_agents=None)
    assert rc_all == 0
    assert not any(c["agent"] == "claude" for c in all_payload["candidates"])
    assert any(e["agent"] == "claude" for e in all_payload["excluded"])
    assert len(all_payload["warnings"]) == 1


def test_catalog_without_effort_levels_warns_once_and_says_what_to_do(tmp_path, capsys):
    cat_dir = _catalog_dir()
    base_ns = 1_760_000_000_000_000_000
    # Models carry `runtime`, but neither file states `runtime.effort_levels`.
    _write_json(
        cat_dir / "prod-cc.json",
        _catalog_payload(_four_family_models(with_runtime=True, efforts=None)),
        mtime_ns=base_ns,
    )
    _write_json(
        cat_dir / "prod-cc.badges.json",
        _catalog_payload(_four_family_models(with_runtime=False)),
        mtime_ns=base_ns + 1_000_000,
    )

    # 1. `agr candidates` on native surface warns once across all four models.
    rc, payload, _ = _run_candidates_json(tmp_path, capsys, host="claude", include_agents="claude")
    assert rc == 0
    by_model = _efforts_by_model(payload["candidates"])
    assert by_model == {
        "claude/claude-opus-5-6": ["medium"],
        "claude/claude-fable-5-2": ["medium"],
        "claude/claude-sonnet-5-6": ["medium"],
        "claude/claude-haiku-5-5": ["medium"],
    }
    assert len(payload["warnings"]) == 1
    warning = payload["warnings"][0]
    assert len(warning) <= 220
    assert "\n" not in warning
    assert "effort" in warning.lower()
    assert "claude code" in warning.lower() or "agroute.toml" in warning.lower()

    # 2. `agr candidates` on CLI surface warns once.
    rc_cli, payload_cli, _ = _run_candidates_json(tmp_path, capsys, host="codex", include_agents="claude")
    assert rc_cli == 0
    assert payload_cli["warnings"] == [warning]

    # 3. `agr inventory` (TOML) includes the warning once.
    assert main([
        "inventory",
        "--host", "claude",
        "--include-agents", "claude",
        "--no-user-config",
        "--state-dir", str(tmp_path / "state"),
        "--now", NOW,
    ]) == 0
    toml_out = capsys.readouterr().out
    assert toml_out.count(f"# warning: {warning}") == 1

    # 4. `agr plan` and `agr prices pending` include the warning once, even when unmatched prices
    # trigger cross-surface lookup.
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        '[agents.claude.prices]\n'
        '"claude-stale-model" = { input = 1.0, output = 2.0, cache_read = 0.1, '
        'cache_write = 1.25, cache_write_5m = 1.25, cache_write_1h = 2.0 }\n',
        encoding="utf-8",
    )
    router = Router(cfg, project=tmp_path, state_directory=tmp_path / "state-prices", include_user_config=False)
    res_with_prices = router.candidates("claude", include_agents=["claude"], now=NOW)
    assert res_with_prices["warnings"].count(warning) == 1

    pending = router.prices_pending("claude", include_agents=["claude"], now=NOW)
    assert pending["warnings"].count(warning) == 1

    plan = router.plan(
        "claude",
        {"decision_id": "dec-warn-once", "chosen": {"model": "claude/claude-opus-5-6", "effort": "medium"}},
        prompt="Check warning count",
        include_agents=["claude"],
        now=NOW,
    )
    assert plan["warnings"].count(warning) == 1


def test_older_single_file_catalog_gives_same_result_without_warning(tmp_path, capsys):
    cat_dir = _catalog_dir()
    _write_json(
        cat_dir / "legacy.json",
        _catalog_payload(
            [
                {
                    "id": "claude-sonnet-4-6",
                    "display_name": "Claude Sonnet 4.6",
                    "section": "main",
                    "runtime": {
                        "family": "sonnet",
                        "effort_levels": ["max", "low", "high", "medium"],
                        "default_effort": "medium",
                    },
                },
                {
                    "id": "claude-old-3-5",
                    "section": "overflow",
                    "runtime": {"family": "sonnet", "effort_levels": ["medium"]},
                },
            ]
        ),
    )

    cands = discover_claude_candidates()
    assert cands == [
        {
            "model": "claude-sonnet-4-6",
            "effort": eff,
            "supports_effort": True,
            "tier": "sonnet",
            "display_name": "Claude Sonnet 4.6",
        }
        for eff in ("low", "medium", "high", "max")
    ]

    rc, payload, _ = _run_candidates_json(tmp_path, capsys)
    assert rc == 0
    assert payload["warnings"] == []
    assert _efforts_by_model(payload["candidates"]) == {
        "claude/claude-sonnet-4-6": ["low", "medium", "high", "max"],
    }


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        (
            [{"id": "claude-sonnet-5-6", "section": "main", "runtime": {"family": "sonnet", "effort_levels": ["medium"]}}],
            {"claude/claude-sonnet-5-6": ["medium"]},
        ),
        (
            [{"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus", "effort_levels": ["high"]}}],
            {"claude/claude-opus-5-6": ["high"]},
        ),
        (
            [{"id": "claude-haiku-5-5", "section": "main", "runtime": {"family": "haiku", "effort_levels": []}}],
            {"claude/claude-haiku-5-5": [None]},
        ),
        (
            [
                {"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus", "effort_levels": FIVE_EFFORTS}},
                {"id": "claude-sonnet-5-6", "section": "main", "runtime": {"family": "sonnet", "effort_levels": ["high"]}},
                {"id": "claude-haiku-5-5", "section": "main", "runtime": {"family": "haiku", "effort_levels": []}},
            ],
            {
                "claude/claude-opus-5-6": FIVE_EFFORTS,
                "claude/claude-sonnet-5-6": ["high"],
                "claude/claude-haiku-5-5": [None],
            },
        ),
    ],
    ids=["single-medium", "single-high", "no-effort", "mixed-multi-single-and-none"],
)
def test_fixed_effort_and_no_effort_models_are_offered_without_warning(tmp_path, capsys, models, expected):
    cat_dir = _catalog_dir()
    _write_json(cat_dir / "catalog.json", _catalog_payload(models))

    rc, payload, _ = _run_candidates_json(tmp_path, capsys)
    assert rc == 0
    assert payload["warnings"] == []
    assert _efforts_by_model(payload["candidates"]) == expected


def test_newer_catalog_without_efforts_wins_over_older_complete_catalog(tmp_path, capsys):
    cat_dir = _catalog_dir()
    base_ns = 1_760_000_000_000_000_000
    _write_json(
        cat_dir / "older-cc.json",
        _catalog_payload(
            [{"id": "claude-opus-5-5", "section": "main", "runtime": {"family": "opus", "effort_levels": FIVE_EFFORTS}}],
            alias_targets={"opus": {"default": "claude-opus-5-5"}},
        ),
        mtime_ns=base_ns,
    )
    _write_json(
        cat_dir / "newer-cc.json",
        _catalog_payload(
            [{"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus"}}],
            alias_targets={"opus": {"default": "claude-opus-5-6"}},
        ),
        mtime_ns=base_ns + 10_000_000,
    )

    rc, payload, _ = _run_candidates_json(tmp_path, capsys)
    assert rc == 0
    assert _efforts_by_model(payload["candidates"]) == {"claude/claude-opus-5-6": ["medium"]}
    assert claude_alias_targets() == {"opus": "claude-opus-5-6"}
    assert len(payload["warnings"]) == 1
    warning = payload["warnings"][0]
    assert len(warning) <= 220
    assert "\n" not in warning
    assert "effort" in warning.lower()
    assert "claude code" in warning.lower() or "agroute.toml" in warning.lower()


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        (
            [
                {"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus", "effort_levels": FIVE_EFFORTS}},
                {"id": "claude-sonnet-5-6", "section": "main", "runtime": {"family": "sonnet"}},
            ],
            {"claude/claude-opus-5-6": FIVE_EFFORTS, "claude/claude-sonnet-5-6": ["medium"]},
        ),
        (
            [
                {"id": "claude-haiku-5-5", "section": "main", "runtime": {"family": "haiku", "effort_levels": []}},
                {"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus"}},
            ],
            {"claude/claude-haiku-5-5": [None], "claude/claude-opus-5-6": ["medium"]},
        ),
        (
            [
                {"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus", "effort_levels": FIVE_EFFORTS}},
                {"id": "claude-sonnet-5-6", "section": "main"},
            ],
            {"claude/claude-opus-5-6": FIVE_EFFORTS, "claude/claude-sonnet-5-6": ["medium"]},
        ),
    ],
    ids=["multi-and-missing", "no-effort-and-missing", "multi-and-missing-runtime"],
)
def test_partial_missing_effort_levels_warns_truthfully_once(tmp_path, capsys, models, expected):
    cat_dir = _catalog_dir()
    _write_json(cat_dir / "partial-cc.json", _catalog_payload(models))

    rc, payload, _ = _run_candidates_json(tmp_path, capsys)
    assert rc == 0
    assert _efforts_by_model(payload["candidates"]) == expected
    assert len(payload["warnings"]) == 1
    warning = payload["warnings"][0]
    assert len(warning) <= 220
    assert "\n" not in warning
    assert "effort" in warning.lower()
    assert "only the default effort is offered" not in warning.lower()
    assert "states no effort levels" not in warning.lower()
    assert "claude code" in warning.lower() or "agroute.toml" in warning.lower()


def test_no_warning_when_claude_is_excluded_disabled_or_configured(tmp_path, capsys):
    cat_dir = _catalog_dir()
    _write_json(
        cat_dir / "no-efforts-cc.json",
        _catalog_payload(_four_family_models(with_runtime=True, efforts=None)),
    )

    # 1. Excluded via --include-agents.
    rc_incl, payload_incl, _ = _run_candidates_json(tmp_path / "incl", capsys, host="codex", include_agents="codex")
    assert rc_incl == 0
    assert payload_incl["warnings"] == []

    # 2. Excluded via profile.
    proj_profile = tmp_path / "proj-profile"
    proj_profile.mkdir()
    cfg_profile = proj_profile / "agroute.toml"
    cfg_profile.write_text('[profiles.codex_only]\nexclude_agents = ["claude"]\n', encoding="utf-8")
    r_profile = Router(cfg_profile, project=proj_profile, state_directory=proj_profile / "state", include_user_config=False)
    assert r_profile.candidates("codex", include_agents=["codex", "claude"], profile="codex_only", now=NOW)["warnings"] == []

    # 3. Disabled in configuration.
    proj_disabled = tmp_path / "proj-disabled"
    proj_disabled.mkdir()
    cfg_disabled = proj_disabled / "agroute.toml"
    cfg_disabled.write_text("[agents.claude]\nenabled = false\n", encoding="utf-8")
    r_disabled = Router(cfg_disabled, project=proj_disabled, state_directory=proj_disabled / "state", include_user_config=False)
    r_disabled.usage_set("claude", session_used_pct=5.0, weekly_used_pct=10.0, now=NOW)
    assert r_disabled.candidates("codex", include_agents=["codex", "claude"], now=NOW)["warnings"] == []
    assert r_disabled.prices_pending("codex", include_agents=["codex", "claude"], now=NOW)["warnings"] == []

    # 4. Explicit native_candidates and cli_candidates configured.
    proj_cfg = tmp_path / "proj-configured"
    proj_cfg.mkdir()
    cfg_explicit = proj_cfg / "agroute.toml"
    cfg_explicit.write_text(
        '[[agents.claude.native_candidates]]\nmodel = "claude-opus-5-6"\neffort = "high"\n'
        '[[agents.claude.cli_candidates]]\nmodel = "claude-sonnet-5-6"\neffort = "low"\n',
        encoding="utf-8",
    )
    r_explicit = Router(cfg_explicit, project=proj_cfg, state_directory=proj_cfg / "state", include_user_config=False)
    nat_res = r_explicit.candidates("claude", include_agents=["claude"], now=NOW)
    assert nat_res["warnings"] == []
    assert _efforts_by_model(nat_res["candidates"]) == {"claude/claude-opus-5-6": ["high"]}
    assert r_explicit.prices_pending("claude", include_agents=["claude"], now=NOW)["warnings"] == []

    cli_res = r_explicit.candidates("codex", include_agents=["claude"], now=NOW)
    assert cli_res["warnings"] == []
    assert _efforts_by_model(cli_res["candidates"]) == {"claude/claude-sonnet-5-6": ["low"]}
    assert r_explicit.prices_pending("codex", include_agents=["claude"], now=NOW)["warnings"] == []


def test_several_catalogs_newest_wins_and_bad_files_are_skipped(tmp_path, capsys):
    cat_dir = _catalog_dir()
    base_ns = 1_760_000_000_000_000_000

    # 1. Older catalog with 2 efforts vs newer catalog with 5 efforts: newer wins.
    _write_json(
        cat_dir / "older-cc.json",
        _catalog_payload([
            {"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus", "effort_levels": ["low", "high"]}},
        ]),
        mtime_ns=base_ns,
    )
    _write_json(
        cat_dir / "newer-cc.json",
        _catalog_payload([
            {"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus", "effort_levels": FIVE_EFFORTS}},
        ]),
        mtime_ns=base_ns + 10_000_000,
    )
    # Even newer badges companion without `runtime`.
    _write_json(
        cat_dir / "newest-cc.badges.json",
        _catalog_payload([{"id": "claude-opus-5-6", "section": "main"}]),
        mtime_ns=base_ns + 30_000_000,
    )
    # Damaged JSON, wrong root/nested types, broken symlink, and directory named `*.json`.
    damaged = cat_dir / "damaged.json"
    damaged.write_text("{not valid json", encoding="utf-8")
    os.utime(damaged, ns=(base_ns + 40_000_000, base_ns + 40_000_000))
    _write_json(cat_dir / "wrong-shape-list.json", ["not", "a", "dict"], mtime_ns=base_ns + 50_000_000)
    _write_json(cat_dir / "wrong-shape-catalog.json", {"catalog": "not-a-dict"}, mtime_ns=base_ns + 60_000_000)
    (cat_dir / "broken-link.json").symlink_to(cat_dir / "missing-target.json")
    (cat_dir / "subdir.json").mkdir()

    unreadable = cat_dir / "unreadable.json"
    locked = False
    if os.geteuid() != 0:
        _write_json(
            unreadable,
            _catalog_payload([
                {"id": "claude-opus-5-6", "section": "main", "runtime": {"family": "opus", "effort_levels": ["low"]}},
            ]),
            mtime_ns=base_ns + 70_000_000,
        )
        unreadable.chmod(0)
        locked = True
    try:
        rc, payload, _ = _run_candidates_json(tmp_path, capsys)
    finally:
        if locked:
            unreadable.chmod(0o600)

    assert rc == 0
    assert payload["warnings"] == []
    assert _efforts_by_model(payload["candidates"]) == {"claude/claude-opus-5-6": FIVE_EFFORTS}


def test_subprocess_agr_with_isolated_env_uses_catalog_and_warns_when_efforts_absent(tmp_path):
    cat_dir = _catalog_dir()
    base_ns = 1_760_000_000_000_000_000
    state_dir = tmp_path / "sub-state"

    def run_agr(*argv: str):
        return subprocess.run(
            [sys.executable, "-m", "agroute", *argv],
            cwd=tmp_path,
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    # Seed fresh usage so no external CLI probe runs.
    seeded = run_agr(
        "usage", "set",
        "--agent", "claude",
        "--session-used-pct", "5",
        "--session-reset-at", "2026-12-24T17:00:00Z",
        "--weekly-used-pct", "10",
        "--weekly-reset-at", "2026-12-31T00:00:00Z",
        "--state-dir", str(state_dir),
        "--no-user-config",
        "--now", NOW,
        "--json",
    )
    assert seeded.returncode == 0, seeded.stderr

    # 1. Both catalog and newer badges file: all 5 effort levels offered, no warning.
    _write_json(
        cat_dir / "sub-cc.json",
        _catalog_payload(_four_family_models(with_runtime=True, efforts=FIVE_EFFORTS)),
        mtime_ns=base_ns,
    )
    _write_json(
        cat_dir / "sub-cc.badges.json",
        _catalog_payload(_four_family_models(with_runtime=False)),
        mtime_ns=base_ns + 1_000_000,
    )
    res_ok = run_agr(
        "candidates",
        "--host", "claude",
        "--include-agents", "claude",
        "--state-dir", str(state_dir),
        "--no-user-config",
        "--now", NOW,
        "--json",
    )
    assert res_ok.returncode == 0, res_ok.stderr
    payload_ok = json.loads(res_ok.stdout)
    assert payload_ok["warnings"] == []
    assert _efforts_by_model(payload_ok["candidates"])["claude/claude-opus-5-6"] == FIVE_EFFORTS

    # 2. Replace catalog with one lacking effort levels: warns once.
    _write_json(
        cat_dir / "sub-cc.json",
        _catalog_payload(_four_family_models(with_runtime=True, efforts=None)),
        mtime_ns=base_ns + 2_000_000,
    )
    res_warn = run_agr(
        "candidates",
        "--host", "claude",
        "--include-agents", "claude",
        "--state-dir", str(state_dir),
        "--no-user-config",
        "--now", NOW,
        "--json",
    )
    assert res_warn.returncode == 0, res_warn.stderr
    payload_warn = json.loads(res_warn.stdout)
    assert len(payload_warn["warnings"]) == 1
    assert "effort" in payload_warn["warnings"][0].lower()
