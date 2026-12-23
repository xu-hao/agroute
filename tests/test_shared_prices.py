"""Built-in Claude 5.6 prices and looked-up prices shared across repositories (#306)."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import threading

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router
from agroute.cli import main
from agroute.pricing import GUESS_VERSION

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
    return trusted_router(config, project=root, include_user_config=False, **router_options)


def _priced(base, **times):
    return {
        "status": "priced",
        "provider": "anthropic",
        "source": PRICING_URL,
        "rates": {"input": base, "output": 5 * base, "cache_read": 0.05 * base, "cache_write": 1.25 * base,
                  "cache_write_5m": 1.25 * base, "cache_write_1h": 2 * base},
        **times,
    }


def _stored(base, resolved_at=NOW, expires_at="2027-01-22T12:00:00Z"):
    """A priced entry as a price file holds it, with both times written out."""
    return _priced(base, resolved_at=resolved_at, expires_at=expires_at)


def _write_shared(models, **top_level):
    document = {"format": "agroute-price-snapshot-v2", "updated_at": NOW, "models": models, **top_level}
    _shared_file().write_text(json.dumps(document), encoding="utf-8")


def _shared_models():
    return json.loads(_shared_file().read_text(encoding="utf-8"))["models"]


def _own_models(router):
    return json.loads((router.config.state_root / "prices.json").read_text(encoding="utf-8"))["models"]


def _alias(target):
    return {"status": "alias", "alias_of": target, "reason": "wraps the next model"}


def _plan(router, now=NOW):
    return router.plan(
        "codex", {"decision_id": "a" * 64, "chosen": {"model": "agy/mystery-model", "effort": "high"}}, now=now
    )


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


@pytest.mark.parametrize(
    "isolation", ["state-dir", "configured-state-dir", "AGROUTE_STATE_DIR", "AGROUTE_DISABLE_SPOOL"]
)
def test_isolated_state_neither_reads_nor_writes_the_shared_file(tmp_path, monkeypatch, isolation):
    _write_claude_catalog([MODEL])
    _repo(tmp_path, "sharing").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    before = _shared_file().read_bytes()
    spool_files = sorted(path.name for path in _shared_file().parent.iterdir())

    options = {}
    if isolation == "state-dir":
        options["state_directory"] = tmp_path / "isolated-state"
    elif isolation == "configured-state-dir":
        options["config_text"] = f'state_dir = "{tmp_path / "isolated-state"}"\n'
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
    intact = shared.read_bytes()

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
        elif damage == "unreadable":
            # A file that cannot be read now may be fine later: it is left as it was.
            assert "shared prices not updated" in report["warnings"][0]
            shared.chmod(0o600)
            assert shared.read_bytes() == intact
        else:
            # Damaged content is replaced, as a damaged repository file is.
            assert "replaced damaged shared prices" in report["warnings"][0]
            assert set(_shared_models()) == {MODEL}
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


def _damaged(change):
    document = {"format": "agroute-price-snapshot-v2", "updated_at": NOW, "models": {"mystery-model": _stored(5.0)}}
    change(document)
    return json.dumps(document)


# Valid JSON, or nearly, that makes loading raise something other than a validation error.
DAMAGED = {
    "millisecond-epoch-expiry": _damaged(lambda d: d["models"]["mystery-model"].update(expires_at=1798200000000)),
    "1e300-expiry": _damaged(lambda d: d["models"]["mystery-model"].update(expires_at=1e300)),
    "year-out-of-range": _damaged(
        lambda d: d["models"]["mystery-model"].update(resolved_at="0001-01-01T00:00:00+14:00")
    ),
    "400-digit-rate": _damaged(lambda d: d["models"]["mystery-model"]["rates"].update(input=10**400)),
    "deep-nesting": "[" * 200000,
    "foreign-format": _damaged(lambda d: d.update(format="not-a-price-snapshot")),
    "millisecond-epoch-updated-at": _damaged(lambda d: d.update(updated_at=1798200000000)),
    "1e300-updated-at": _damaged(lambda d: d.update(updated_at=1e300)),
}


@pytest.mark.parametrize("damage", sorted(DAMAGED))
def test_damaged_shared_content_never_breaks_routing_or_saving_and_the_next_resolve_repairs_it(tmp_path, damage):
    _write_claude_catalog([MODEL])
    _shared_file().write_text(DAMAGED[damage], encoding="utf-8")
    second = _repo(tmp_path, "second", PRICED_CELL)
    # Only an entry's own fields decide whether it is usable; the file's update time is not read.
    entry_usable = damage.endswith("updated-at")

    cells, result = _claude(second)
    pending = second.prices_pending("claude", include_agents=["claude"], now=NOW)
    plan = _plan(second)
    assert _pending_keys(result) == [MODEL] == _pending_keys(pending)
    assert (plan["rate_card"] is not None) == entry_usable
    shown = second.prices_show(now=NOW)
    for warnings in (result["warnings"], pending["warnings"], plan["warnings"], shown["warnings"]):
        assert bool([w for w in warnings if "shared prices ignored" in w and str(_shared_file()) in w]) != entry_usable

    report = second.prices_resolve({"models": {MODEL: _priced(5.0)}}, now=NOW)

    assert set(_own_models(second)) == {MODEL}
    assert len(report["warnings"]) == (0 if entry_usable else 1)
    # Repaired: the file is whole again and another repository reads it without a warning.
    repaired = json.loads(_shared_file().read_text(encoding="utf-8"))
    assert (repaired["format"], repaired["updated_at"]) == ("agroute-price-snapshot-v2", NOW)
    assert set(repaired["models"]) == ({MODEL, "mystery-model"} if entry_usable else {MODEL})
    cells, result = _claude(_repo(tmp_path, "third"))
    assert result["warnings"] == [] and result["price_request"] is None
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(5.0)
    assert second.prices_show(now=NOW)["warnings"] == []


def test_one_damaged_entry_does_not_cost_the_other_shared_prices(tmp_path):
    _write_claude_catalog([MODEL])
    _write_shared({MODEL: _stored(6.0), "broken-model": {**_stored(1.0), "expires_at": 1798200000000}})

    cells, result = _claude(_repo(tmp_path, "second"))

    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)
    assert len(result["warnings"]) == 1 and "broken-model" in result["warnings"][0]


def test_shared_alias_without_a_known_target_costs_only_itself(tmp_path):
    _write_claude_catalog([MODEL, "claude-wrapper-0"])
    # Another version of agroute may know a built-in model that this one does not.
    orphan = {**_alias("claude-future-9"), "resolved_at": NOW, "expires_at": "2027-01-22T12:00:00Z"}
    _write_shared({MODEL: _stored(6.0), "claude-wrapper-0": orphan})
    second = _repo(tmp_path, "second")

    cells, result = _claude(second)
    assert result["warnings"] == [] and _pending_keys(result) == ["claude-wrapper-0"]
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)

    report = second.prices_resolve({"models": {"claude-other-0": _priced(2.0)}}, now=NOW)

    assert report["warnings"] == []
    assert set(_shared_models()) == {MODEL, "claude-wrapper-0", "claude-other-0"}
    assert _shared_models()["claude-wrapper-0"] == orphan


def test_unknown_newer_format_is_left_in_place(tmp_path):
    _write_claude_catalog([MODEL])
    _write_shared({MODEL: _stored(6.0)}, format="agroute-price-snapshot-v3", future_field={"kept": True})
    newer = _shared_file().read_bytes()
    second = _repo(tmp_path, "second")

    cells, result = _claude(second)
    assert _pending_keys(result) == [MODEL]
    assert [w for w in result["warnings"] if "shared prices ignored" in w and "agroute-price-snapshot-v3" in w]

    report = second.prices_resolve({"models": {MODEL: _priced(5.0)}}, now=NOW)

    assert _own_models(second)[MODEL]["rates"]["input"] == pytest.approx(5.0)
    assert len(report["warnings"]) == 1 and "shared prices not updated" in report["warnings"][0]
    assert "agroute-price-snapshot-v3" in report["warnings"][0]
    assert _shared_file().read_bytes() == newer


def test_expired_entries_of_another_repository_never_block_sharing(tmp_path):
    first = _repo(tmp_path, "first")
    first.prices_resolve({"models": {MODEL: _priced(6.0), "claude-wrapper-0": _alias(MODEL)}}, now=NOW)

    # Months later every entry above has expired. Another repository finds the model delisted.
    report = _repo(tmp_path, "second").prices_resolve(
        {"models": {MODEL: _unlisted(), "claude-other-0": _priced(2.0)}}, now="2027-03-01T00:00:00Z"
    )

    assert report["warnings"] == []
    shared = _shared_models()
    assert set(shared) == {MODEL, "claude-other-0"} and shared[MODEL]["status"] == "unlisted"


def test_unexpired_alias_of_another_repository_never_blocks_sharing(tmp_path):
    _write_claude_catalog([MODEL, "claude-wrapper-0", "claude-other-0"])
    first = _repo(tmp_path, "first")
    first.prices_resolve({"models": {MODEL: _priced(6.0), "claude-wrapper-0": _alias(MODEL)}}, now=NOW)
    later = "2026-12-23T13:00:00Z"

    report = _repo(tmp_path, "second").prices_resolve(
        {"models": {MODEL: _unlisted(), "claude-other-0": _priced(2.0)}}, now=later
    )

    # Nothing is refused: the newer lookup is shared, and the alias that lost its price is asked for again.
    assert report["warnings"] == []
    shared = _shared_models()
    assert set(shared) == {MODEL, "claude-wrapper-0", "claude-other-0"} and shared[MODEL]["status"] == "unlisted"
    cells, result = _claude(_repo(tmp_path, "third"), later)
    assert result["warnings"] == [] and _pending_keys(result) == ["claude-wrapper-0"]
    assert cells["claude-other-0"]["rate_card"]["rates"]["input"] == pytest.approx(2.0)
    assert "rate_card" not in cells[MODEL] and "rate_card" not in cells["claude-wrapper-0"]
    # The repository that resolved the alias keeps its own unexpired entries.
    cells, result = _claude(first, later)
    assert cells["claude-wrapper-0"]["rate_card"]["rates"]["input"] == pytest.approx(6.0)


@pytest.mark.parametrize(
    "times",
    [
        {"resolved_at": "2026-11-01T00:00:00Z", "expires_at": "2026-12-01T00:00:00Z"},  # already expired
        {"resolved_at": "2026-12-20T00:00:00Z"},  # still valid, but looked up earlier
        {"resolved_at": NOW, "expires_at": "2026-12-30T00:00:00Z"},  # same lookup time, expires sooner
        {"resolved_at": "2026-12-24T00:00:00Z"},  # not in force yet
    ],
    ids=["expired", "older", "same-time-sooner-expiry", "not-yet-in-force"],
)
def test_older_or_expired_resolution_never_replaces_a_newer_shared_one(tmp_path, times):
    _write_claude_catalog([MODEL])
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    newer = _shared_models()[MODEL]
    second = _repo(tmp_path, "second")

    report = second.prices_resolve({"models": {MODEL: _priced(3.0, **times)}}, now=NOW)

    # The repository keeps what it was told; the shared file keeps the newer lookup, and the report says so.
    assert len(report["warnings"]) == 1 and report["warnings"][0].startswith(f"not shared: {MODEL} (")
    assert _own_models(second)[MODEL]["rates"]["input"] == pytest.approx(3.0)
    assert _shared_models()[MODEL] == newer
    cells, result = _claude(_repo(tmp_path, "third"))
    assert result["price_request"] is None
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)


@pytest.mark.parametrize(
    "now, times",
    [
        ("2026-12-24T00:00:00Z", {}),  # looked up later
        (NOW, {"expires_at": "2027-02-01T00:00:00Z"}),  # same lookup time, expires later
    ],
    ids=["newer", "same-time-later-expiry"],
)
def test_newer_resolution_replaces_an_older_shared_one(tmp_path, now, times):
    _write_claude_catalog([MODEL])
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)

    report = _repo(tmp_path, "second").prices_resolve({"models": {MODEL: _priced(3.0, **times)}}, now=now)

    assert report["warnings"] == []
    assert _shared_models()[MODEL]["rates"]["input"] == pytest.approx(3.0)
    cells, _ = _claude(_repo(tmp_path, "third"), now)
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(3.0)


def test_alias_target_is_copied_into_the_repository_with_its_expiry(tmp_path):
    _repo(tmp_path, "first").prices_resolve(
        {"models": {MODEL: _priced(6.0, expires_at="2026-12-25T00:00:00Z")}}, now=NOW
    )
    second = _repo(tmp_path, "second")

    second.prices_resolve({"models": {"claude-wrapper-0": _alias(MODEL)}}, now=NOW)

    assert _own_models(second)[MODEL] == _shared_models()[MODEL]
    assert _own_models(second)[MODEL]["expires_at"] == "2026-12-25T00:00:00Z"


def test_alias_target_that_the_shared_file_no_longer_prices_is_not_copied(tmp_path):
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    second = _repo(tmp_path, "second")

    with pytest.raises(AgRouteError, match=f"unknown target '{MODEL}'"):
        second.prices_resolve({"models": {"claude-wrapper-0": _alias(MODEL)}}, now=NEXT_MONTH)

    assert not (second.config.state_root / "prices.json").exists()


@pytest.mark.parametrize("shared_copy", ["absent", "expired"])
def test_alias_target_is_copied_into_the_shared_file_with_its_expiry(tmp_path, shared_copy):
    _write_claude_catalog(["claude-wrapper-0"])
    second = _repo(tmp_path, "second")
    second.prices_resolve({"models": {MODEL: _priced(6.0, expires_at="2027-01-10T00:00:00Z")}}, now=NOW)
    _shared_file().unlink()
    if shared_copy == "expired":
        _write_shared({MODEL: _stored(9.0, "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")})

    report = second.prices_resolve({"models": {"claude-wrapper-0": _alias(MODEL)}}, now=NOW)

    assert report["warnings"] == []
    assert set(_shared_models()) == {MODEL, "claude-wrapper-0"}
    assert _shared_models()[MODEL] == _own_models(second)[MODEL]
    assert _shared_models()[MODEL]["expires_at"] == "2027-01-10T00:00:00Z"
    cells, result = _claude(_repo(tmp_path, "third"))
    assert result["price_request"] is None
    assert cells["claude-wrapper-0"]["rate_card"]["rates"]["input"] == pytest.approx(6.0)


def test_repository_entry_not_yet_in_force_does_not_hide_an_active_shared_price(tmp_path):
    _write_claude_catalog([MODEL])
    second = _repo(tmp_path, "second")
    second.prices_resolve({"models": {MODEL: _priced(3.0, resolved_at="2026-12-24T00:00:00Z")}}, now=NOW)
    assert not _shared_file().exists() or MODEL not in _shared_models()
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)

    cells, result = _claude(second)
    assert result["price_request"] is None
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)
    # From its own start the repository's entry applies again.
    cells, _ = _claude(second, "2026-12-24T00:00:01Z")
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(3.0)


FAR = "2027-01-22T12:00:00Z"


def _timed(entry, resolved_at=NOW, expires_at=FAR):
    return {**entry, "resolved_at": resolved_at, "expires_at": expires_at}


@pytest.mark.parametrize("target", ["own-entry", "payload-entry", "claude-opus-5-6"])
def test_alias_of_a_target_the_repository_knows_ignores_what_the_shared_file_says_of_it(tmp_path, target):
    # Other repositories shared the target as an alias whose chain has since lost its price.
    _repo(tmp_path, "a").prices_resolve(
        {"models": {"x": _priced(4.0), "u": _alias("x"), target: _alias("u")}}, now="2026-12-23T12:30:00Z"
    )
    _repo(tmp_path, "b").prices_resolve({"models": {"x": _unlisted()}}, now="2026-12-23T13:00:00Z")
    shared_before = _shared_models()
    assert shared_before[target]["alias_of"] == "u" and shared_before["x"]["status"] == "unlisted"
    third = _repo(tmp_path, "c")
    payload = {"w": _alias(target), "unrelated": _priced(2.0)}
    if target == "own-entry":
        third.prices_resolve({"models": {target: _priced(3.0, resolved_at="2026-12-23T12:00:00Z")}}, now=NOW)
    elif target == "payload-entry":
        payload[target] = _priced(3.0, resolved_at="2026-12-23T12:00:00Z")

    report = third.prices_resolve({"models": payload}, now="2026-12-23T14:00:00Z")

    # Saved, and nothing of the shared chain was copied in.
    expected = {"w", "unrelated"} | ({target} if target != "claude-opus-5-6" else set())
    assert set(_own_models(third)) == expected
    rate = 4.0 if target == "claude-opus-5-6" else 3.0
    assert report["models"]["w"]["effective_rates"]["input"] == pytest.approx(rate)


def test_alias_of_a_built_in_model_does_not_copy_a_shared_price_for_it(tmp_path):
    _repo(tmp_path, "a").prices_resolve({"models": {"claude-opus-5-5": _priced(9.0)}}, now=NOW)
    second = _repo(tmp_path, "b")

    second.prices_resolve({"models": {"w": _alias("claude-opus-5-5")}}, now=NOW)

    assert set(_own_models(second)) == {"w"}


def test_shared_chains_are_copied_whole_when_they_end_in_a_price(tmp_path):
    _write_claude_catalog(["w"])
    shared_chain = {
        "x": _priced(4.0),
        "u": {**_alias("x"), "reason": "second step"},
        "t": {**_alias("u"), "reason": "first step"},
        "y": _priced(5.0),
    }
    _repo(tmp_path, "a").prices_resolve({"models": shared_chain}, now=NOW)
    second = _repo(tmp_path, "b")

    # Three aliases in one payload: one needs a shared target of its own, two share a tail.
    payload = {"w": {**_alias("t"), "reason": "new alias"}, "w2": _alias("y"), "w3": _alias("u")}
    report = second.prices_resolve({"models": payload}, now=NOW)

    assert set(_own_models(second)) == {"w", "w2", "w3", "t", "u", "x", "y"}
    assert report["models"]["w3"]["effective_rates"]["input"] == pytest.approx(4.0)
    assert all(_own_models(second)[key] == _shared_models()[key] for key in shared_chain)
    assert report["models"]["w"]["effective_rates"]["input"] == pytest.approx(4.0)
    assert report["models"]["w2"]["effective_rates"]["input"] == pytest.approx(5.0)
    # A chain of guesses is labelled by its first step, as a single alias is.
    _shared_file().unlink()
    cells, _ = _claude(second)
    assert cells["w"]["rate_card"]["rates"]["input"] == pytest.approx(4.0)
    assert cells["w"]["rate_card"]["source"] == f"guess: new alias; priced as t from {GUESS_VERSION}"
    assert cells["w"]["rate_card"]["version"] == GUESS_VERSION


@pytest.mark.parametrize("ending", ["unlisted", "expired", "missing", "circular", "not-yet-in-force"])
def test_shared_chain_that_does_not_end_in_a_price_counts_as_absent(tmp_path, monkeypatch, ending):
    end = {
        "unlisted": {"x": _timed(_unlisted())},
        "expired": {"x": _stored(4.0, "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")},
        "missing": {},
        "circular": {"x": _timed(_alias("t"))},
        "not-yet-in-force": {"x": _stored(4.0, "2026-12-24T00:00:00Z")},
    }[ending]
    _write_shared({"t": _timed(_alias("u")), "u": _timed(_alias("x")), **end})
    payload = {"models": {"w": _alias("t"), "unrelated": _priced(2.0)}}

    with pytest.raises(AgRouteError) as with_shared:
        _repo(tmp_path, "sharing").prices_resolve(payload, now=NOW)
    monkeypatch.setenv("AGROUTE_DISABLE_SPOOL", "1")
    with pytest.raises(AgRouteError) as alone:
        _repo(tmp_path, "alone").prices_resolve(payload, now=NOW)

    # The same refusal as without the shared file: it names only what the caller submitted.
    assert str(with_shared.value) == str(alone.value)
    assert "models.w.alias_of: unknown target 't'" in str(alone.value)


def test_shared_content_never_refuses_or_changes_a_save_that_succeeds_without_it(tmp_path, monkeypatch):
    """Resolve the same payload with the shared file switched off and on, over many shared files."""
    rng = random.Random(306)
    keys = ["claude-opus-5-6", "own-priced", "own-alias", "t", "u", "x"]
    times = {
        "in-force": (NOW, FAR),
        "expired": ("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        "not-yet": ("2026-12-24T00:00:00Z", FAR),
    }

    def shared_entry(key):
        kind = rng.choice(["priced", "priced", "alias", "alias", "unlisted"])
        if kind == "alias":
            entry = _alias(rng.choice([other for other in [*keys, "missing"] if other != key]))
        else:
            entry = _priced(9.0) if kind == "priced" else _unlisted()
        return _timed(entry, *times[rng.choice(["in-force", "in-force", "in-force", "expired", "not-yet"])])

    def resolve(name, payload, shared_models):
        monkeypatch.setenv("AGROUTE_DISABLE_SPOOL", "1")
        _repo(tmp_path, name).prices_resolve(
            {"models": {"own-priced": _priced(3.0), "own-alias": _alias("own-priced")}}, now=NOW
        )
        if shared_models is not None:
            monkeypatch.delenv("AGROUTE_DISABLE_SPOOL")
            _write_shared(shared_models)
        repo = _repo(tmp_path, name)
        try:
            repo.prices_resolve({"models": payload}, now=NOW)
        except AgRouteError as exc:
            return str(exc)
        return _own_models(repo)

    saved = refused = supplied = 0
    for case in range(40):
        shared_models = {key: shared_entry(key) for key in keys if rng.random() < 0.7}
        payload = {"w": _alias(rng.choice([*keys, "missing"])), "unrelated": _priced(2.0)}
        if rng.random() < 0.4:
            payload["t"] = rng.choice([_priced(4.0), _alias("u"), _alias("own-alias")])
        alone = resolve(f"alone-{case}", payload, None)
        with_shared = resolve(f"sharing-{case}", payload, shared_models)
        context = json.dumps({"case": case, "shared": shared_models, "payload": payload}, indent=1)
        if isinstance(alone, dict):
            saved += 1
            assert with_shared == alone, context
        elif isinstance(with_shared, dict):
            # The only difference the shared file may make: it supplies a price for a missing target.
            supplied += 1
            assert set(with_shared) > {"own-priced", "own-alias", *payload}, context
            assert not set(with_shared) & {"claude-opus-5-6", "missing"}, context
        else:
            # Refused either way, and for an alias the caller submitted, never for a shared entry.
            refused += 1
            assert re.match(r"price resolution\.models\.(w|t)\.alias_of: ", with_shared), with_shared + context
    assert saved >= 10 and refused >= 5 and supplied >= 3, (saved, refused, supplied)


@pytest.mark.parametrize(
    "starts", ["2030-01-01T00:00:00Z", "2026-12-23T13:00:01Z"], ids=["years-ahead", "just-over-an-hour-ahead"]
)
def test_entry_in_force_replaces_a_shared_one_that_starts_well_after_the_save(tmp_path, starts):
    _write_claude_catalog([MODEL])
    # Left by a save made with a clock set ahead: no save that overlaps this one wrote it.
    _write_shared({MODEL: _stored(9.0, starts, "2030-01-31T00:00:00Z")})

    report = _repo(tmp_path, "second").prices_resolve({"models": {MODEL: _priced(5.0)}}, now=NOW)

    assert report["warnings"] == []
    assert _shared_models()[MODEL]["rates"]["input"] == pytest.approx(5.0)
    cells, result = _claude(_repo(tmp_path, "third"))
    assert result["price_request"] is None
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(5.0)


@pytest.mark.parametrize("behind", ["2026-12-23T11:55:00Z", "2026-12-23T11:00:00Z"], ids=["five-minutes", "an-hour"])
def test_save_with_a_clock_running_behind_never_replaces_a_newer_shared_resolution(tmp_path, behind):
    _write_claude_catalog([MODEL])
    _repo(tmp_path, "first").prices_resolve({"models": {MODEL: _priced(6.0)}}, now=NOW)
    newer = _shared_models()[MODEL]
    second = _repo(tmp_path, "second")

    # To this save the shared entry has not started yet, but it is the newer lookup.
    report = second.prices_resolve({"models": {MODEL: _priced(3.0)}}, now=behind)

    assert len(report["warnings"]) == 1 and report["warnings"][0].startswith(f"not shared: {MODEL} (")
    assert _own_models(second)[MODEL]["rates"]["input"] == pytest.approx(3.0)
    assert _shared_models()[MODEL] == newer
    cells, _ = _claude(_repo(tmp_path, "third"))
    assert cells[MODEL]["rate_card"]["rates"]["input"] == pytest.approx(6.0)


def test_overlapping_save_never_puts_back_an_older_copy_of_a_target(tmp_path):
    _repo(tmp_path, "first").prices_resolve({"models": {"t": _priced(4.0)}}, now="2026-12-23T11:00:00Z")
    slow = _repo(tmp_path, "slow")
    slow.prices_resolve({"models": {"other": _priced(1.0)}}, now="2026-12-23T11:00:00Z")
    outcome = {}

    def save():
        outcome["report"] = slow.prices_resolve({"models": {"w": _alias("t")}}, now=NOW)

    # The slow save fixes its time, reads the shared target, then waits for its repository's lock.
    writer = threading.Thread(target=save)
    with (slow.config.state_root / "prices.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            writer.start()
            writer.join(timeout=1.0)
            assert writer.is_alive()
            # Meanwhile another repository finds the target delisted, half a minute later.
            _repo(tmp_path, "quick").prices_resolve({"models": {"t": _unlisted()}}, now="2026-12-23T12:00:30Z")
            newer = _shared_models()["t"]
            assert newer["status"] == "unlisted"
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            writer.join(timeout=60)
    assert not writer.is_alive()

    # The slow save keeps its own copy of the target and shares its alias, not the older target.
    assert set(_own_models(slow)) == {"other", "w", "t"} and _own_models(slow)["t"]["status"] == "priced"
    assert _shared_models()["t"] == newer
    assert "w" in _shared_models() and outcome["report"]["warnings"] == []


@pytest.mark.parametrize(
    "own_times",
    [("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"), ("2026-12-24T00:00:00Z", FAR)],
    ids=["expired", "not-yet-started"],
)
def test_shared_chain_through_a_repository_entry_that_gives_no_price_is_not_copied(tmp_path, monkeypatch, own_times):
    resolved_at, expires_at = own_times
    own = {"models": {"u": _priced(3.0, resolved_at=resolved_at, expires_at=expires_at)}}
    payload = {"models": {"w": _alias("t"), "unrelated": _priced(2.0)}}
    sharing = _repo(tmp_path, "sharing")
    sharing.prices_resolve(own, now=NOW)
    _write_shared({"t": _timed(_alias("u"))})

    with pytest.raises(AgRouteError) as with_shared:
        sharing.prices_resolve(payload, now=NOW)
    monkeypatch.setenv("AGROUTE_DISABLE_SPOOL", "1")
    alone = _repo(tmp_path, "alone")
    alone.prices_resolve(own, now=NOW)
    with pytest.raises(AgRouteError) as without:
        alone.prices_resolve(payload, now=NOW)

    assert str(with_shared.value) == str(without.value)
    assert "models.w.alias_of: unknown target 't'" in str(without.value)
    assert set(_own_models(sharing)) == {"u"}


def test_very_long_shared_alias_chain_is_followed_without_a_recursion_limit(tmp_path):
    links = 1200
    chain = {f"link-{n}": _timed(_alias(f"link-{n + 1}")) for n in range(links)}
    _write_shared({"mystery-model": _timed(_alias("link-0")), **chain, f"link-{links}": _stored(7.0)})
    second = _repo(tmp_path, "second", PRICED_CELL)

    plan = _plan(second)
    shown = second.prices_show(now=NOW)

    assert plan["warnings"] == [] and plan["rate_card"]["rates"]["input"] == pytest.approx(7.0)
    assert shown["shared"]["models"]["mystery-model"]["effective_rates"]["input"] == pytest.approx(7.0)
