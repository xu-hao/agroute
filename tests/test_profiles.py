"""Named candidate profiles at configuration, routing, CLI, and storage boundaries."""

import json
import tomllib

import pytest

from agroute import AgRouteError, Router, load_config
from agroute.adapters import get_adapter
from agroute.cli import main
from agroute.route_store import read_route_records
from agroute.tui import _modal_detail

NOW = "2026-12-15T12:00:00Z"
FILTER_KEYS = [
    "include_agents", "exclude_agents", "include_models", "exclude_models",
    "include_efforts", "exclude_efforts",
]


def profile_router(tmp_path, filters, extra=""):
    config = tmp_path / "agroute.toml"
    config.write_text(f"[profiles.focus]\n{filters}\n{extra}", encoding="utf-8")
    return Router(config, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)


def cli_flags(tmp_path):
    return ["--config", str(tmp_path / "agroute.toml"), "--state-dir", str(tmp_path / "state"),
            "--no-user-config", "--now", NOW]


def decision(model="codex/gpt-5.4", effort="high"):
    return {"decision_id": "a" * 64, "chosen": {"model": model, "effort": effort}}


def test_default_profiles_and_nullable_envelopes(tmp_path, capsys):
    router = Router(project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    assert router.config.profiles == {}
    assert router.config_show()["profiles"] == {}
    assert main(["config", "show", "--no-user-config", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["profiles"] == {}
    assert router.candidates("agy", now=NOW)["profile"] is None
    assert router.inventory("agy", now=NOW)["profile"] is None
    assert "# profile:" not in router.format_inventory_toml("agy", now=NOW)
    plan = router.plan("agy", decision(), now=NOW)
    assert plan["profile"] is None
    record = next(r for r in read_route_records(router.config.state_root) if r.get("route_id") == plan["route_id"])
    assert "profile" not in record
    row = router.show_route(plan["route_id"], now=NOW)
    assert row["profile"] is None
    assert "Profile: —" in _modal_detail(row)


@pytest.mark.parametrize("name,diagnostic", [
    ("", "non-empty trimmed string"),
    ("bad.name", "names must contain only"),
    ("bad name", "names must contain only"),
    ("bad/name", "names must contain only"),
    ("é", "names must contain only"),
    ("a" * 65, "maximum length 64"),
])
def test_invalid_profile_names(tmp_path, name, diagnostic):
    config = tmp_path / "agroute.toml"
    config.write_text(f"[profiles.{json.dumps(name)}]\nexclude_agents = []\n")
    with pytest.raises(AgRouteError, match=diagnostic):
        load_config(config, include_user_config=False)


@pytest.mark.parametrize("body,diagnostic", [
    ("profiles = []", "expected a table/object"),
    ("profiles = false", "expected a table/object"),
    ("[profiles]\nfocus = []", "expected a table/object"),
    ("[profiles]\nfocus = 1", "expected a table/object"),
    ("[profiles.focus]", "expected at least one filter key"),
    ("[profiles.focus]\nunknown_filter = []", "unknown keys \\['unknown_filter'\\]"),
])
def test_invalid_profile_tables(tmp_path, body, diagnostic):
    config = tmp_path / "agroute.toml"
    config.write_text(body)
    with pytest.raises(AgRouteError, match=diagnostic):
        load_config(config, include_user_config=False)


@pytest.mark.parametrize("key", FILTER_KEYS)
@pytest.mark.parametrize("value", ['"high"', "true", "1", "{}", "[1]", "[false]", '[""]', '[" high "]'])
def test_profile_filter_types_and_trimmed_items(tmp_path, key, value):
    with pytest.raises(AgRouteError, match=f"profiles.focus.{key}"):
        profile_router(tmp_path, f"{key} = {value}")


@pytest.mark.parametrize("key", ["include_agents", "include_models", "include_efforts"])
def test_empty_include_lists_refused(tmp_path, key):
    with pytest.raises(AgRouteError, match="non-empty list"):
        profile_router(tmp_path, f"{key} = []")


@pytest.mark.parametrize("key", ["include_agents", "exclude_agents"])
@pytest.mark.parametrize("agent", ["unknown", "Codex", "bad/agent"])
def test_invalid_profile_agents(tmp_path, key, agent):
    with pytest.raises(AgRouteError, match=key):
        profile_router(tmp_path, f'{key} = ["{agent}"]')


@pytest.mark.parametrize("key", ["include_efforts", "exclude_efforts"])
@pytest.mark.parametrize("effort", ["none", "null", "model_default", "bad/effort", "bad:effort"])
def test_invalid_profile_efforts(tmp_path, key, effort):
    with pytest.raises(AgRouteError, match=key):
        profile_router(tmp_path, f'{key} = ["{effort}"]')


def test_valid_names_deduplication_and_empty_exclusions(tmp_path, capsys):
    config = tmp_path / "agroute.toml"
    config.write_text('''[profiles.Build_2-fast]
include_agents = ["codex", "agy", "codex"]
exclude_agents = ["claude", "claude"]
include_models = ["*", "gpt-*", "*"]
exclude_models = []
include_efforts = ["fixed", "custom", "high", "fixed"]
exclude_efforts = []
''')
    expected = {"Build_2-fast": {
        "include_agents": ["codex", "agy"], "exclude_agents": ["claude"],
        "include_models": ["*", "gpt-*"], "exclude_models": [],
        "include_efforts": ["fixed", "custom", "high"], "exclude_efforts": [],
    }}
    assert load_config(config, include_user_config=False).profiles == expected
    assert main(["config", "show", *cli_flags(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["profiles"] == expected


def test_profile_layers_replace_whole_definitions_and_preserve_siblings(tmp_path, monkeypatch):
    import agroute.config as config_module

    defaults = config_module._load_default_config_dict()
    defaults["profiles"] = {"base": {"exclude_agents": []}, "focus": {"include_efforts": ["low"]}}
    monkeypatch.setattr(config_module, "_load_default_config_dict", lambda: defaults)
    user = tmp_path / "user.toml"
    user.write_text('''[profiles.focus]
include_agents = ["claude"]
exclude_models = ["*sonnet*"]
[profiles.user]
include_efforts = ["high"]
''')
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user))
    config = tmp_path / "agroute.toml"
    config.write_text('[profiles.focus]\ninclude_models = ["*opus*"]\n'
                      '[profiles.project]\nexclude_efforts = ["low"]\n')
    profiles = load_config(config).profiles
    assert profiles == {
        "base": {"exclude_agents": []}, "focus": {"include_models": ["*opus*"]},
        "user": {"include_efforts": ["high"]}, "project": {"exclude_efforts": ["low"]},
    }
    assert "user" not in load_config(config, include_user_config=False).profiles


def test_invalid_earlier_profile_is_not_hidden_by_later_layer(tmp_path, monkeypatch):
    user = tmp_path / "user.toml"
    user.write_text('[profiles.focus]\ninclude_models = []\n')
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user))
    config = tmp_path / "agroute.toml"
    config.write_text('[profiles.focus]\ninclude_models = ["*"]\n')
    with pytest.raises(AgRouteError, match="user config.profiles.focus"):
        load_config(config)


@pytest.mark.parametrize("scope", ["user", "project"])
@pytest.mark.parametrize("agent_header", ["", '[agents.codex]\nplan = "plus-20" # plan comment\n'])
def test_set_plan_preserves_profile_tables_and_comments(tmp_path, monkeypatch, capsys, scope, agent_header):
    target = tmp_path / ("user.toml" if scope == "user" else "agroute.toml")
    content = (agent_header + '# profile comment\n[profiles.focus]\ninclude_models = ["gpt-*"]\n'
               '[profiles.fixed]\ninclude_efforts = ["fixed"]\n')
    target.write_text(content)
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(target if scope == "user" else tmp_path / "unused.toml"))
    if scope == "project":
        (tmp_path / "unused.toml").write_text("")
    assert main(["config", "set-plan", "codex", "pro-200", "--config", str(target),
                 "--state-dir", str(tmp_path / "state"), f"--{scope}", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["plan"] == "pro-200"
    updated = target.read_text()
    assert '# profile comment\n[profiles.focus]\ninclude_models = ["gpt-*"]\n' in updated
    assert tomllib.loads(updated)["profiles"] == tomllib.loads(content)["profiles"]
    cfg = load_config(target, state_directory=tmp_path / "state")
    assert cfg.agents["codex"]["plan"] == "pro-200"
    assert cfg.profiles == tomllib.loads(content)["profiles"]


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("separator", ["/", ":"])
@pytest.mark.parametrize("pattern", ["*opus*", "claude/*opus*", "claude:*opus*", "claude-?pus-[4]-6"])
def test_model_globs_across_discovered_and_configured_candidates(tmp_path, configured, separator, pattern):
    extra = f'[routing]\nnamespace_separator = "{separator}"\n'
    if configured:
        extra += '''[agents.claude]
cli_candidates = [{ model = "claude-opus-4-6", effort = "high" },
                  { model = "claude-sonnet-4-6", effort = "high" }]
'''
    router = profile_router(tmp_path, f'include_models = ["{pattern}"]', extra)
    result = router.candidates("agy", profile="focus", now=NOW)
    assert result["profile"] == "focus"
    assert [(c["model"], c["effort"]) for c in result["candidates"]] == [
        (f"claude{separator}claude-opus-4-6", "high")]
    assert result["excluded"]
    assert all("model excluded by profile 'focus' (include_models)" == e["reason"] for e in result["excluded"])
    assert all(e["model"] is not None and e["surface"] == ("native" if e["agent"] == "agy" else "cli")
               for e in result["excluded"])


@pytest.mark.parametrize("exclude", ["*sonnet*", "claude/*sonnet*", "claude:*sonnet*"])
def test_model_exclusions_win_over_inclusions(tmp_path, exclude):
    router = profile_router(tmp_path, f'include_models = ["claude-*"]\nexclude_models = ["{exclude}"]')
    result = router.candidates("agy", profile="focus", now=NOW)
    assert {c["model"] for c in result["candidates"]} == {"claude/claude-opus-4-6"}
    sonnet = [e for e in result["excluded"] if e["model"] == "claude-sonnet-4-6"]
    assert len(sonnet) == 2
    assert all("exclude_models" in e["reason"] for e in sonnet)


def test_globs_are_case_sensitive(tmp_path):
    router = profile_router(tmp_path, 'include_models = ["*OPUS*"]')
    with pytest.raises(AgRouteError, match="profile 'focus'") as caught:
        router.candidates("agy", profile="focus", now=NOW)
    assert caught.value.details["profile"] == "focus"
    assert caught.value.details["candidates"] == []


@pytest.mark.parametrize("filters,expected", [
    ('include_efforts = ["fixed"]', {None}),
    ('exclude_efforts = ["fixed"]', {"high", "medium", "fixed"}),
    ('include_efforts = ["fixed", "high"]\nexclude_efforts = ["high"]', {None}),
    ('include_efforts = ["high", "medium"]\nexclude_efforts = ["medium"]', {"high"}),
])
def test_effort_selectors_and_exclusion_precedence(tmp_path, filters, expected):
    router = profile_router(tmp_path, 'include_agents = ["agy"]\n' + filters, '''[agents.agy]
native_candidates = [{ model = "gemini-fixed" },
                     { model = "gemini-flex", effort = "high" },
                     { model = "gemini-flex", effort = "medium" },
                     { model = "gemini-labeled", effort = "fixed" }]
''')
    result = router.candidates("agy", profile="focus", now=NOW)
    assert {c["effort"] for c in result["candidates"]} == expected
    cell_exclusions = [e for e in result["excluded"] if e["model"] is not None]
    assert len(cell_exclusions) == 4 - len(expected)
    assert all("effort excluded by profile 'focus'" in e["reason"] for e in cell_exclusions)


@pytest.mark.parametrize("filters", ['include_agents = ["codex", "claude"]\nexclude_agents = ["claude"]',
                                    'exclude_agents = ["agy", "claude"]'])
def test_agent_filters_run_before_usage_refresh_and_discovery(tmp_path, monkeypatch, filters):
    import agroute.router as router_module

    router = profile_router(tmp_path, filters)
    refresh_agents = []
    original_refresh = router_module.ensure_fresh_usage

    def refresh(config, agents, **kwargs):
        refresh_agents.append(list(agents))
        return original_refresh(config, agents, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("profile-excluded agent was probed or discovered")

    monkeypatch.setattr(router_module, "ensure_fresh_usage", refresh)
    for agent in ("claude", "agy"):
        monkeypatch.setattr(get_adapter(agent), "probe_usage", forbidden)
        monkeypatch.setattr(get_adapter(agent), "discover_candidates", forbidden)
    result = router.candidates("agy", profile="focus", now=NOW)
    assert refresh_agents == [["codex"]]
    assert {c["agent"] for c in result["candidates"]} == {"codex"}
    assert result["excluded"] == [
        {"agent": "agy", "surface": "native", "model": None, "effort": None,
         "reason": "agent excluded by profile 'focus'"},
        {"agent": "claude", "surface": "cli", "model": None, "effort": None,
         "reason": "agent excluded by profile 'focus'"},
    ]


def test_include_agents_intersects_profile_without_probing_omitted_agents(tmp_path, monkeypatch, capsys):
    profile_router(tmp_path, 'include_agents = ["codex", "agy"]')
    probed = []
    for agent in ("codex", "claude", "agy"):
        def probe(cwd, agent=agent):
            probed.append(agent)
            return {"session_5h": {"used_pct": 0, "reset_at": None}}
        monkeypatch.setattr(get_adapter(agent), "probe_usage", probe)
    assert main(["candidates", *cli_flags(tmp_path), "--host", "agy", "--include-agents", "codex,claude",
                 "--profile", "focus", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert probed == ["codex"]
    assert {c["agent"] for c in result["candidates"]} == {"codex"}
    assert [e["agent"] for e in result["excluded"]] == ["claude"]


@pytest.mark.parametrize("filters,include", [
    ('include_agents = ["codex"]', "agy,claude"),
    ('include_agents = ["agy"]\nexclude_agents = ["agy"]', "agy"),
    ('exclude_agents = ["codex", "claude", "agy"]', None),
    ('include_models = ["no-model-matches"]', None),
    ('exclude_models = ["*"]', None),
    ('include_efforts = ["custom"]', None),
    ('exclude_efforts = ["low", "medium", "high"]', None),
])
def test_all_filtered_candidates_fail_closed_with_json_details(tmp_path, monkeypatch, capsys, filters, include):
    router = profile_router(tmp_path, filters)
    if "agents" in filters:
        import agroute.router as router_module
        monkeypatch.setattr(router_module, "ensure_fresh_usage", lambda *a, **kw: pytest.fail("zero agents refreshed"))
        monkeypatch.setattr(router_module, "read_effective_snapshot", lambda *a: pytest.fail("zero agents read prices"))
        monkeypatch.setattr(router_module, "read_calibration_store", lambda *a: pytest.fail("zero agents read calibration"))
    with pytest.raises(AgRouteError, match="no eligible candidate routes") as caught:
        router.candidates("agy", include_agents=include.split(",") if include else None, profile="focus", now=NOW)
    details = caught.value.details
    assert details["format"] == "agroute-candidates-v1"
    assert details["host_agent"] == "agy"
    assert details["profile"] == "focus"
    assert details["candidates"] == []
    assert details["excluded"]
    assert isinstance(details["warnings"], list)
    assert all("profile 'focus'" in e["reason"] for e in details["excluded"])
    args = ["candidates", *cli_flags(tmp_path), "--host", "agy", "--profile", "focus", "--json"]
    if include:
        args += ["--include-agents", include]
    assert main(args) == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert {k: v for k, v in payload.items() if k != "error"} == details
    assert "no eligible candidate routes" in payload["error"]
    assert "profile 'focus'" in captured.err


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("operation", ["candidates", "inventory", "format_inventory_toml", "plan"])
def test_unknown_profile_fails_before_refresh_or_state_write(tmp_path, monkeypatch, configured, operation):
    import agroute.router as router_module

    router = profile_router(tmp_path, 'exclude_agents = []') if configured else Router(
        project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    monkeypatch.setattr(router_module, "ensure_fresh_usage", lambda *a, **kw: pytest.fail("unknown profile refreshed"))
    monkeypatch.setattr(router_module, "require_writable_store", lambda *a: pytest.fail("unknown profile wrote state"))
    kwargs = {"decision": decision()} if operation == "plan" else {}
    with pytest.raises(AgRouteError, match="unknown profile 'missing'") as caught:
        getattr(router, operation)("agy", profile="missing", now=NOW, **kwargs)
    assert ("configured profiles: focus" if configured else "none configured") in str(caught.value)
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("command", ["candidates", "inventory", "plan"])
def test_cli_unknown_profile_reports_configured_names(tmp_path, capsys, command):
    profile_router(tmp_path, 'exclude_agents = []', '[profiles.other]\nexclude_models = []\n')
    args = [command, *cli_flags(tmp_path), "--profile", "missing", "--json"]
    if command == "plan":
        receipt = tmp_path / "decision.json"
        receipt.write_text(json.dumps(decision()))
        args += ["--decision", str(receipt)]
    assert main(args) == 1
    captured = capsys.readouterr()
    assert "unknown profile 'missing'" in captured.err
    assert "focus, other" in captured.err


def test_inventory_and_candidates_cli_output_and_api(tmp_path, capsys):
    router = profile_router(tmp_path, 'include_agents = ["codex"]\ninclude_efforts = ["high"]')
    flags = [*cli_flags(tmp_path), "--host", "agy", "--profile", "focus"]
    output = tmp_path / "candidates.json"
    assert main(["candidates", *flags, "--output", str(output), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    cells = payload["candidates"]
    assert [(c["model"], c["effort"]) for c in cells] == [("codex/gpt-5.4", "high")]
    assert payload["profile"] == "focus"
    assert json.loads(output.read_text()) == cells
    assert main(["candidates", *flags]) == 0
    assert json.loads(capsys.readouterr().out) == cells
    for format_flags in (["--json"], ["--format", "json"]):
        assert main(["inventory", *flags, "--name", "workers", *format_flags, "--output", str(output)]) == 0
        inventory = json.loads(capsys.readouterr().out)
        assert inventory["profile"] == "focus"
        assert inventory["inventories"] == {"workers": cells}
        assert inventory["excluded"] == payload["excluded"]
        assert json.loads(output.read_text()) == inventory
    assert main(["inventory", *flags, "--name", "workers", "--output", str(output)]) == 0
    rendered = capsys.readouterr().out
    assert rendered.startswith("# profile: focus\n")
    assert tomllib.loads(rendered)["inventories"]["workers"] == cells
    assert output.read_text() == rendered
    assert router.inventory("agy", profile="focus", name="workers", now=NOW) == inventory
    assert router.format_inventory_toml("agy", profile="focus", name="workers", now=NOW) == rendered


@pytest.mark.parametrize("filters,chosen", [
    ('include_agents = ["agy"]', decision()),
    ('exclude_agents = ["codex"]', decision()),
    ('include_models = ["claude-*"]', decision()),
    ('exclude_models = ["codex/*"]', decision()),
    ('include_efforts = ["medium"]', decision()),
    ('exclude_efforts = ["high"]', decision()),
])
def test_plan_rejects_out_of_profile_chosen_cell_without_recording_route(tmp_path, filters, chosen):
    router = profile_router(tmp_path, filters)
    with pytest.raises(AgRouteError, match="not an eligible route.*profile 'focus'"):
        router.plan("agy", chosen, profile="focus", prompt="Review a parser", now=NOW)
    assert read_route_records(router.config.state_root) == []


@pytest.mark.parametrize("filters", [
    'include_agents = ["codex"]', 'exclude_agents = ["agy"]',
    'include_models = ["gpt-*"]', 'exclude_models = ["agy/*"]',
    'include_efforts = ["high"]', 'exclude_efforts = ["medium"]',
])
def test_profile_blocks_out_of_profile_host_affinity_alternative(tmp_path, filters):
    router = profile_router(tmp_path, filters, '[routing]\nhost_affinity_epsilon = 0.5\n')
    receipt = decision()
    receipt["candidates"] = [
        {**receipt["chosen"], "J": 2.0, "cap_met": True},
        {"model": "agy/gemini-2.5-flash", "effort": "medium", "J": 2.1, "cap_met": True},
    ]
    control = router.plan("agy", receipt, now=NOW)
    assert control["host_affinity_applied"] is True
    plan = router.plan("agy", receipt, profile="focus", now=NOW)
    assert plan["profile"] == "focus"
    assert plan["host_affinity_applied"] is False
    assert plan["target_agent"] == "codex"
    assert plan["howhard_cell"] == receipt["chosen"]


def test_profile_allows_eligible_host_affinity_alternative(tmp_path):
    router = profile_router(tmp_path, 'include_efforts = ["medium", "high"]',
                            '[routing]\nhost_affinity_epsilon = 0.5\n')
    receipt = decision()
    receipt["candidates"] = [{**receipt["chosen"], "J": 2.0},
                             {"model": "agy/gemini-2.5-flash", "effort": "medium", "J": 2.1}]
    plan = router.plan("agy", receipt, profile="focus", now=NOW)
    assert plan["profile"] == "focus"
    assert plan["host_affinity_applied"] is True
    assert plan["target_agent"] == "agy"


@pytest.mark.parametrize("host,chosen", [("agy", decision()), ("codex", decision()),
                                        ("agy", decision("agy/gemini-2.5-pro"))])
def test_plan_cli_persists_profile_in_show_list_and_tui(tmp_path, capsys, host, chosen):
    router = profile_router(tmp_path, 'include_efforts = ["high"]')
    receipt = tmp_path / "decision.json"
    receipt.write_text(json.dumps(chosen))
    flags = cli_flags(tmp_path)
    assert main(["plan", *flags, "--host", host, "--decision", str(receipt), "--profile", "focus",
                 "--include-agents", chosen["chosen"]["model"].split("/")[0],
                 "--prompt", "Review a parser", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["format"] == "agroute-execution-plan-v1"
    assert plan["profile"] == "focus"
    assert plan["howhard_cell"] == chosen["chosen"]
    records = read_route_records(router.config.state_root)
    record = next(r for r in records if r.get("format") == "agroute-route-v1")
    assert record["profile"] == "focus"
    assert main(["show", plan["route_id"], *flags, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["profile"] == "focus"
    assert main(["list", *flags, "--current-repo", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["routes"]
    assert len(rows) == 1
    assert rows[0]["profile"] == "focus"
    assert "Profile: focus" in _modal_detail(rows[0])


def test_plan_cli_rejects_profile_mismatch(tmp_path, capsys):
    router = profile_router(tmp_path, 'exclude_efforts = ["high"]')
    receipt = tmp_path / "decision.json"
    receipt.write_text(json.dumps(decision()))
    assert main(["plan", *cli_flags(tmp_path), "--host", "agy", "--decision", str(receipt),
                 "--profile", "focus", "--json"]) == 1
    assert "effort excluded by profile 'focus' (exclude_efforts)" in capsys.readouterr().err
    assert read_route_records(router.config.state_root) == []


@pytest.mark.parametrize("configured", [False, True])
def test_fixed_effort_profile_plan_and_inventory(tmp_path, monkeypatch, configured):
    extra = ('[agents.agy]\nnative_candidates = [{ model = "gemini-fixed" },\n'
             ' { model = "gemini-flex", effort = "high" }]\n') if configured else ""
    if not configured:
        monkeypatch.setattr(get_adapter("agy"), "discover_candidates", lambda surface, **kwargs: [
            {"model": "gemini-fixed", "effort": None, "supports_effort": False},
            {"model": "gemini-flex", "effort": "high"},
        ])
    router = profile_router(tmp_path, 'include_agents = ["agy"]\ninclude_efforts = ["fixed"]',
                            extra)
    inv = router.inventory("agy", profile="focus", now=NOW)
    assert [(c["model"], c["effort"]) for c in inv["inventories"]["router"]] == [("agy/gemini-fixed", None)]
    rendered = router.format_inventory_toml("agy", profile="focus", now=NOW)
    assert rendered.startswith("# profile: focus\n")
    assert "effort" not in tomllib.loads(rendered)["inventories"]["router"][0]
    plan = router.plan("agy", decision("agy/gemini-fixed", None), profile="focus", now=NOW)
    assert plan["howhard_cell"] == {"model": "agy/gemini-fixed", "effort": None}
    assert plan["invocation"]["parameters"]["model"] == "gemini-fixed"
    assert router.show_route(plan["route_id"], now=NOW)["profile"] == "focus"
    with pytest.raises(AgRouteError, match="effort excluded by profile 'focus'"):
        router.plan("agy", decision("agy/gemini-flex", "high"), profile="focus", now=NOW)


@pytest.mark.parametrize("second_profile", ["second", "first"])
def test_plan_replaces_at_same_timestamp_mints_distinct_route_ids(tmp_path, capsys, second_profile):
    router = profile_router(
        tmp_path,
        'include_agents = ["codex"]',
        '[profiles.first]\ninclude_agents = ["codex"]\ninclude_efforts = ["high"]\n'
        '[profiles.second]\ninclude_agents = ["codex"]\ninclude_models = ["gpt-*"]\n',
    )
    receipt = tmp_path / "decision.json"
    receipt.write_text(json.dumps(decision()), encoding="utf-8")
    flags = [*cli_flags(tmp_path), "--host", "agy", "--decision", str(receipt), "--json"]

    assert main(["plan", *flags, "--profile", "first"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert main(["plan", *flags, "--profile", second_profile, "--replaces", first["route_id"]]) == 0
    second = json.loads(capsys.readouterr().out)
    assert main(["plan", *flags, "--profile", "first", "--replaces", second["route_id"]]) == 0
    third = json.loads(capsys.readouterr().out)

    assert len({first["route_id"], second["route_id"], third["route_id"]}) == 3
    assert second["switched_from"] == first["route_id"]
    assert third["switched_from"] == second["route_id"]

    for expected_id, expected_profile, expected_status, expected_superseded_by in (
        (first["route_id"], "first", "switched", second["route_id"]),
        (second["route_id"], second_profile, "switched", third["route_id"]),
        (third["route_id"], "first", "routed", None),
    ):
        assert main(["show", expected_id, *cli_flags(tmp_path), "--json"]) == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["route_id"] == expected_id
        assert shown["profile"] == expected_profile
        assert shown["route_status"] == expected_status
        assert shown["superseded_by"] == expected_superseded_by

    assert router.show_route(first["route_id"], now=NOW)["route_id"] == first["route_id"]
    assert router.show_route(second["route_id"], now=NOW)["route_id"] == second["route_id"]
    assert router.show_route(third["route_id"], now=NOW)["route_id"] == third["route_id"]


def test_distinct_profiles_at_same_timestamp_mint_distinct_route_ids(tmp_path):
    router = profile_router(
        tmp_path,
        'include_agents = ["codex"]',
        '[profiles.p1]\ninclude_agents = ["codex"]\n'
        '[profiles.p2]\ninclude_models = ["gpt-*"]\n',
    )
    unconstrained = router.plan("agy", decision(), now=NOW)
    p1 = router.plan("agy", decision(), profile="p1", now=NOW)
    p2 = router.plan("agy", decision(), profile="p2", now=NOW)

    assert len({unconstrained["route_id"], p1["route_id"], p2["route_id"]}) == 3
    assert router.show_route(unconstrained["route_id"], now=NOW)["profile"] is None
    assert router.show_route(p1["route_id"], now=NOW)["profile"] == "p1"
    assert router.show_route(p2["route_id"], now=NOW)["profile"] == "p2"


def test_switched_to_continuation_keeps_parent_profile_and_leaves_child_unprofiled(tmp_path):
    router = profile_router(tmp_path, 'include_agents = ["codex"]')
    parent = router.plan("agy", decision(), profile="focus", now=NOW)
    closed = router.close_route(
        parent["route_id"],
        switched_to="codex/gpt-5.4",
        effort="high",
        now="2026-12-15T12:05:00Z",
    )
    assert router.show_route(parent["route_id"], now=NOW)["profile"] == "focus"
    assert router.show_route(closed["continuation_route_id"], now=NOW)["profile"] is None


@pytest.mark.parametrize("quotes", ['"""', "'''"])
@pytest.mark.parametrize(
    "existing_codex",
    [
        "",
        '[agents.codex]\nenabled = true\n',
        '[agents.codex]\nplan = "plus-20" # keep comment\n',
        '[agents.codex.credit]\nsession_5h_credit_usd = 50.0\n',
    ],
)
def test_set_plan_ignores_table_headers_inside_multiline_toml_strings(
    tmp_path, capsys, quotes, existing_codex
):
    config = tmp_path / "agroute.toml"
    fake_block = (
        f"[profiles.focus]\n"
        f"include_models = [{quotes}\n"
        f"abc\n"
        f"[agents.codex]\n"
        f'plan = "plus-20"\n'
        f"xyz{quotes}]\n\n"
    )
    original_text = fake_block + existing_codex
    config.write_text(original_text, encoding="utf-8")
    expected = tomllib.loads(original_text)
    expected_profiles = expected["profiles"]

    assert (
        main(
            [
                "config",
                "set-plan",
                "codex",
                "pro-200",
                "--config",
                str(config),
                "--state-dir",
                str(tmp_path / "state"),
                "--project",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["plan"] == "pro-200"

    updated_text = config.read_text(encoding="utf-8")
    parsed = tomllib.loads(updated_text)
    assert parsed["profiles"] == expected_profiles
    assert parsed["agents"]["codex"]["plan"] == "pro-200"
    if "# keep comment" in existing_codex:
        assert 'plan = "pro-200" # keep comment' in updated_text
    if "[agents.codex.credit]" in existing_codex:
        assert parsed["agents"]["codex"]["credit"] == expected["agents"]["codex"]["credit"]

    cfg = load_config(config, state_directory=tmp_path / "state", include_user_config=False)
    assert cfg.profiles == expected_profiles
    assert cfg.agents["codex"]["plan"] == "pro-200"


def test_set_plan_handles_escaped_quotes_extra_closing_quotes_and_multiline_keys(tmp_path, capsys):
    config = tmp_path / "agroute.toml"
    original_text = (
        '[profiles.escaped]\n'
        'include_models = ["""\n'
        'escaped \\"\\"\\"\n'
        '[agents.codex]\n'
        'plan = "plus-20"\n'
        'trailing""""]\n\n'
        '[agents."codex"]\n'
        'usage_probe_cmd = ["""\n'
        'plan = "not-a-plan-key"\n'
        '"""]\n'
    )
    config.write_text(original_text, encoding="utf-8")
    expected = tomllib.loads(original_text)

    assert (
        main(
            [
                "config",
                "set-plan",
                "codex",
                "pro-200",
                "--config",
                str(config),
                "--state-dir",
                str(tmp_path / "state"),
                "--project",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["profiles"] == expected["profiles"]
    assert parsed["agents"]["codex"]["usage_probe_cmd"] == expected["agents"]["codex"]["usage_probe_cmd"]
    assert parsed["agents"]["codex"]["plan"] == "pro-200"

