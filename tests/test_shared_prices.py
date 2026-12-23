"""Built-in Claude 5.6 prices and looked-up prices shared across repositories (#306)."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from agroute import Router
from agroute.cli import main

NOW = "2026-12-23T12:00:00Z"
NEXT_DAY = "2026-12-24T12:00:01Z"
NEXT_MONTH = "2027-01-22T12:00:01Z"
PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
MODEL = "claude-next-6-0"
PRICED_CELL = '[[agents.agy.cli_candidates]]\nmodel = "mystery-model"\neffort = "high"\n'


def _write_claude_catalog(models):
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "cache/model-catalog/catalog.json"
    entries = [
        {"id": model, "section": "main", "quick_select": True,
         "runtime": {"effort_levels": ["high"], "default_effort": "high"}}
        for model in models
    ]
    path.write_text(json.dumps({"catalog": {"config": {"models": entries}}}), encoding="utf-8")


def _shared_file() -> Path:
    return Path(os.environ["AGROUTE_SPOOL_DIR"]) / "prices.json"


def _repo(tmp_path, name, config_text=None, **router_options) -> Router:
    """A repository with its own default state (`<repo>/.agroute`), like an ordinary checkout."""
    root = tmp_path / name
    root.mkdir(exist_ok=True)
    config = None
    if config_text is not None:
        config = root / "agroute.toml"
        config.write_text(config_text, encoding="utf-8")
    return Router(config, project=root, include_user_config=False, **router_options)


def _priced(base, **times):
    return {
        "status": "priced",
        "provider": "anthropic",
        "source": PRICING_URL,
        "rates": {"input": base, "output": 5 * base, "cache_read": 0.05 * base, "cache_write": 1.25 * base,
                  "cache_write_5m": 1.25 * base, "cache_write_1h": 2 * base},
        **times,
    }


def _unlisted():
    return {"status": "unlisted", "reason": "not on the pricing page", "checked_sources": [PRICING_URL]}


def _claude(router, now=NOW):
    # Quota evidence is not the subject here: state it at `now` so no test waits on a refresh.
    router.usage_set("claude", session_used_pct=50.0, weekly_used_pct=10.0, now=now)
    result = router.candidates("claude", include_agents=["claude"], now=now)
    return {cell["model"].removeprefix("claude/"): cell for cell in result["candidates"]}, result


def _pending_keys(result):
    request = result["price_request"]
    return [row["key"] for row in request["unpriced_models"]] if request else []


def test_claude_5_6_models_are_priced_out_of_the_box_under_a_credit_budget(tmp_path):
    _write_claude_catalog(["claude-opus-5-6", "claude-sonnet-5-6"])
    router = _repo(tmp_path, "repo", '[agents.claude]\nplan = "max-20x"\n')

    cells, result = _claude(router)

    assert result["price_request"] is None
    assert not [row for row in result["excluded"] if "no known price" in row["reason"]]
    expected = {
        "claude-opus-5-6": {"input": 4, "output": 20, "cache_read": 0.20, "cache_write": 5,
                            "cache_write_5m": 5, "cache_write_1h": 8},
        "claude-sonnet-5-6": {"input": 2, "output": 10, "cache_read": 0.10, "cache_write": 2.50,
                              "cache_write_5m": 2.50, "cache_write_1h": 4},
    }
    assert set(cells) == set(expected)
    for model, rates in expected.items():
        card = cells[model]["rate_card"]
        assert card["rates"] == pytest.approx(rates)
        assert (card["provider"], card["source"], card["version"]) == (
            "anthropic", PRICING_URL, "anthropic-list-2026-12-23")
        assert card["effective_at"] == "2026-12-23T00:00:00+00:00"
        assert cells[model]["credit_budget"]["available_credit_usd"] > 0
    assert router.prices_pending("claude", include_agents=["claude"], now=NOW)["price_request"] is None
    assert not _shared_file().exists()


def test_price_resolved_in_one_repository_serves_a_second_until_it_expires(tmp_path, capsys, monkeypatch):
    _write_claude_catalog([MODEL, "claude-internal-0"])
    first = _repo(tmp_path, "first")
    second = _repo(tmp_path, "second")
    assert _pending_keys(_claude(second)[1]) == ["claude-internal-0", MODEL]

    resolutions = tmp_path / "resolutions.json"
    resolutions.write_text(json.dumps({"models": {MODEL: _priced(6.0), "claude-internal-0": _unlisted()}}),
                           encoding="utf-8")
    monkeypatch.chdir(first.config.capture_root)
    assert main(["prices", "resolve", "--file", str(resolutions), "--no-user-config", "--now", NOW, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["path"] == str(first.config.state_root / "prices.json")
    assert report["shared_path"] == str(_shared_file())
    assert report["warnings"] == []
    assert main(["prices", "resolve", "--file", str(resolutions), "--no-user-config", "--now", NOW]) == 0
    assert f"shared with every repository: {_shared_file()}" in capsys.readouterr().out

    # The second repository never looked the model up and saves nothing of its own.
    cells, result = _claude(second)
    assert result["price_request"] is None and result["warnings"] == []
    assert cells[MODEL]["rate_card"]["version"] == f"resolved-{NOW}"
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)
    assert "rate_card" not in cells["claude-internal-0"]
    assert second.prices_pending("claude", include_agents=["claude"], now=NOW)["pending_count"] == 0
    assert not (second.config.state_root / "prices.json").exists()

    # The usual expiry applies to shared entries: one day for unlisted, thirty for priced.
    cells, result = _claude(second, NEXT_DAY)
    assert _pending_keys(result) == ["claude-internal-0"]
    assert result["price_request"]["unpriced_models"][0]["expired_at"] == "2026-12-24T12:00:00Z"
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)
    cells, result = _claude(second, NEXT_MONTH)
    assert _pending_keys(result) == ["claude-internal-0", MODEL]
    assert "rate_card" not in cells[MODEL]


def test_shared_price_is_frozen_on_a_plan_in_another_repository(tmp_path):
    _repo(tmp_path, "first").prices_resolve({"models": {"mystery-model": _priced(7.0)}}, now=NOW)
    second = _repo(tmp_path, "second", PRICED_CELL)

    plan = second.plan(
        "codex", {"decision_id": "a" * 64, "chosen": {"model": "agy/mystery-model", "effort": "high"}}, now=NOW
    )

    assert plan["rate_card"]["version"] == f"resolved-{NOW}"
    assert plan["rate_card"]["rates"]["input"] == pytest.approx(7.0)
    assert not any("price" in warning for warning in plan["warnings"])


def test_precedence_configuration_then_own_unexpired_then_shared_then_builtin(tmp_path):
    _write_claude_catalog([MODEL, "claude-opus-5-5"])
    own = _repo(tmp_path, "own")
    other = _repo(tmp_path, "other")
    third = _repo(tmp_path, "third")
    # `own` saves a one-day price; `other` then saves the usual thirty-day one, which the shared file keeps.
    own.prices_resolve({"models": {MODEL: _priced(7.0, expires_at="2026-12-24T12:00:00Z")}}, now=NOW)
    other.prices_resolve({"models": {MODEL: _priced(6.0), "claude-opus-5-5": _priced(9.0)}}, now=NOW)

    assert _claude(own)[0][MODEL]["rate_card"]["rates"]["input"] == pytest.approx(7.0)
    assert _claude(other)[0][MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)
    cells, _ = _claude(third)
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)
    # A saved price resolved after the built-in card took effect wins over it, shared or not.
    assert cells["claude-opus-5-5"]["rate_card"]["rates"]["input"] == pytest.approx(9.0)
    assert cells["claude-opus-5-5"]["rate_card"]["version"] == f"resolved-{NOW}"

    # Once the repository's own entry expires, the unexpired shared one applies and nothing is requested.
    cells, result = _claude(own, NEXT_DAY)
    assert result["price_request"] is None
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)

    configured = _repo(
        tmp_path, "third",
        f'[agents.claude.prices."{MODEL}"]\ninput = 1.0\noutput = 2.0\ncache_read = 0.1\n'
        "cache_write = 1.0\ncache_write_5m = 1.0\ncache_write_1h = 1.0\n",
    )
    card = _claude(configured)[0][MODEL]["rate_card"]
    assert (card["version"], card["rates"]["input"]) == ("user-config", 1.0)


@pytest.mark.parametrize("isolation", ["state-dir", "AGROUTE_STATE_DIR", "AGROUTE_DISABLE_SPOOL"])
def test_isolated_state_neither_reads_nor_writes_the_shared_file(tmp_path, monkeypatch, isolation):
    _write_claude_catalog([MODEL])
    _repo(tmp_path, "sharing").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    before = _shared_file().read_bytes()
    spool_files = sorted(path.name for path in _shared_file().parent.iterdir())

    options = {}
    if isolation == "state-dir":
        options["state_directory"] = tmp_path / "isolated-state"
    elif isolation == "AGROUTE_STATE_DIR":
        monkeypatch.setenv("AGROUTE_STATE_DIR", str(tmp_path / "isolated-state"))
    else:
        monkeypatch.setenv("AGROUTE_DISABLE_SPOOL", "1")
    isolated = _repo(tmp_path, "isolated", **options)

    cells, result = _claude(isolated)
    assert _pending_keys(result) == [MODEL] and "rate_card" not in cells[MODEL]
    report = isolated.prices_resolve({"models": {"claude-other-0": _priced(3.0)}}, now=NOW)
    assert report["shared_path"] is None and report["warnings"] == []
    assert isolated.prices_show(now=NOW)["shared"] is None
    assert _shared_file().read_bytes() == before
    assert sorted(path.name for path in _shared_file().parent.iterdir()) == spool_files


def test_concurrent_resolves_keep_every_entry_of_every_writer(tmp_path):
    repos = [_repo(tmp_path, f"repo-{index}") for index in range(3)]
    expected, workers = set(), []
    for index in range(6):
        keys = [f"model-{index}-{n}" for n in range(2)]
        expected.update(keys)
        payload = tmp_path / f"payload-{index}.json"
        payload.write_text(json.dumps({"models": {key: _priced(1.0 + index) for key in keys}}), encoding="utf-8")
        workers.append(subprocess.Popen(
            [sys.executable, "-m", "agroute", "prices", "resolve", "--file", str(payload),
             "--no-user-config", "--now", NOW, "--json"],
            cwd=repos[index % 3].config.capture_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ))
    for worker in workers:
        out, err = worker.communicate(timeout=120)
        assert worker.returncode == 0, err
        assert json.loads(out)["warnings"] == []

    assert set(json.loads(_shared_file().read_text(encoding="utf-8"))["models"]) == expected
    for index, repo in enumerate(repos):
        own = json.loads((repo.config.state_root / "prices.json").read_text(encoding="utf-8"))["models"]
        assert set(own) == {key for key in expected if int(key.split("-")[1]) % 3 == index}


def test_shared_save_waits_for_the_shared_lock(tmp_path):
    first = _repo(tmp_path, "first")
    second = _repo(tmp_path, "second")
    first.prices_resolve({"models": {"model-a": _priced(1.0)}}, now=NOW)

    writer = threading.Thread(
        target=second.prices_resolve, args=({"models": {"model-b": _priced(2.0)}},), kwargs={"now": NOW}
    )
    with (_shared_file().parent / "prices.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            writer.start()
            writer.join(timeout=1.0)
            # Another writer is between its read and its replacement: this one must not write yet.
            assert writer.is_alive()
            assert set(json.loads(_shared_file().read_text(encoding="utf-8"))["models"]) == {"model-a"}
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            writer.join(timeout=60)
    assert not writer.is_alive()
    assert set(json.loads(_shared_file().read_text(encoding="utf-8"))["models"]) == {"model-a", "model-b"}


@pytest.mark.parametrize("damage", ["corrupt", "unreadable", "unwritable"])
def test_unusable_shared_file_warns_without_breaking_routing_or_the_repository_save(
    tmp_path, capsys, monkeypatch, damage
):
    if damage != "corrupt" and os.geteuid() == 0:
        pytest.skip("file permissions do not bind a privileged user")
    _write_claude_catalog([MODEL])
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    second = _repo(tmp_path, "second", PRICED_CELL)
    shared, spool = _shared_file(), _shared_file().parent

    def spoil():
        if damage == "corrupt":
            shared.write_text("{corrupt json", encoding="utf-8")
        elif damage == "unreadable":
            shared.chmod(0o000)
        else:
            shared.unlink(missing_ok=True)
            spool.chmod(0o555)

    try:
        spoil()

        # Routing goes on from what the repository itself knows.
        cells, result = _claude(second)
        assert "rate_card" not in cells[MODEL] and _pending_keys(result) == [MODEL]
        pending = second.prices_pending("claude", include_agents=["claude"], now=NOW)
        plan = second.plan(
            "codex", {"decision_id": "a" * 64, "chosen": {"model": "agy/mystery-model", "effort": "high"}}, now=NOW
        )
        assert plan["rate_card"] is None
        if damage == "unwritable":
            assert result["warnings"] == [] and pending["warnings"] == []
        else:
            for warnings in (result["warnings"], pending["warnings"], plan["warnings"]):
                assert [w for w in warnings if "shared prices ignored" in w and str(shared) in w]

        # The repository's own save succeeds and says what happened to the shared file.
        resolutions = tmp_path / "resolutions.json"
        resolutions.write_text(json.dumps({"models": {MODEL: _priced(5.0)}}), encoding="utf-8")
        monkeypatch.chdir(second.config.capture_root)
        capsys.readouterr()
        assert main(["prices", "resolve", "--file", str(resolutions), "--no-user-config", "--now", NOW, "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert len(report["warnings"]) == 1 and str(spool) in report["warnings"][0]
        spoil()
        assert main(["prices", "resolve", "--file", str(resolutions), "--no-user-config", "--now", NOW]) == 0
        # The same warning again, up to the name of the temporary file a failed write names.
        assert f"warning: {report['warnings'][0][:30]}" in capsys.readouterr().out
        cells, result = _claude(second)
        assert result["price_request"] is None
        assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(5.0)
        if damage == "unwritable":
            assert "shared prices not updated" in report["warnings"][0] and not shared.exists()
        else:
            # An unreadable shared file is replaced, as an unreadable repository file is.
            assert "replaced unreadable shared prices" in report["warnings"][0]
            assert set(json.loads(shared.read_text(encoding="utf-8"))["models"]) == {MODEL}
            assert result["warnings"] == []
    finally:
        spool.chmod(0o755)


def test_alias_may_target_a_price_another_repository_resolved(tmp_path):
    _write_claude_catalog(["claude-wrapper-0"])
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    second = _repo(tmp_path, "second")

    second.prices_resolve(
        {"models": {"claude-wrapper-0": {"status": "alias", "alias_of": MODEL, "reason": "wraps the next model"}}},
        now=NOW,
    )

    # The repository's file stays valid on its own: it works after the shared file is gone.
    _shared_file().unlink()
    cells, result = _claude(second)
    assert result["price_request"] is None
    assert cells["claude-wrapper-0"]["rate_card"]["rates"]["input"] == pytest.approx(6.0)
    assert cells["claude-wrapper-0"]["rate_card"]["source"].startswith("guess: wraps the next model; priced as ")


def test_prices_show_lists_the_shared_entries_beside_the_repository_ones(tmp_path, capsys, monkeypatch):
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    second = _repo(tmp_path, "second")
    second.prices_resolve({"models": {"claude-other-0": _priced(3.0, expires_at="2026-12-24T12:00:00Z")}}, now=NOW)

    shown = second.prices_show(now=NEXT_DAY)

    assert set(shown["models"]) == {"claude-other-0"} and shown["models"]["claude-other-0"]["expired"] is True
    assert shown["shared"]["path"] == str(_shared_file()) and shown["shared"]["exists"] is True
    assert set(shown["shared"]["models"]) == {MODEL, "claude-other-0"}
    assert shown["shared"]["models"][MODEL]["active"] is True
    assert shown["shared"]["models"][MODEL]["effective_rates"]["input"] == pytest.approx(6.0)
    assert shown["warnings"] == []
    monkeypatch.chdir(second.config.capture_root)
    assert main(["prices", "show", "--no-user-config", "--now", NEXT_DAY]) == 0
    assert f"shared price snapshot at {_shared_file()} (2 model(s)" in capsys.readouterr().out
