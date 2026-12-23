"""Opt-in permission mode and tool allowlist for `claude -p` CLI workers (#308)."""

import json

import pytest

from agroute import Router
from agroute.cli import main
from agroute.config import load_config
from agroute.route_store import read_route_records
from agroute.validation import AgRouteError

NOW = "2026-12-01T00:00:00Z"
MODEL = "claude-opus-5-5"
HEAD = ["claude", "-p", "--verbose", "--output-format", "stream-json"]
TAIL = ["--model", MODEL, "--effort", "high", "--", "do the task"]
CELLS = "".join(
    f'[[agents.claude.{surface}_candidates]]\nmodel = "{MODEL}"\neffort = "high"\n'
    for surface in ("cli", "native")
)


def _config(tmp_path, claude="", *, extra=""):
    path = tmp_path / "agroute.toml"
    path.write_text(f'[agents.claude]\nplan = "max-20x"\n{claude}\n{CELLS}{extra}', encoding="utf-8")
    return path


def _user_config(tmp_path, monkeypatch, claude):
    path = tmp_path / "user.toml"
    path.write_text(f"[agents.claude]\n{claude}", encoding="utf-8")
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(path))
    return path


def _plan(router, host, *, prompt="do the task", decision="a"):
    return router.plan(host, {
        "decision_id": decision * 64,
        "chosen": {"model": f"claude/{MODEL}", "effort": "high"},
    }, prompt=prompt, now=NOW)


def _worker_argv(tmp_path, monkeypatch, host, *, user="", project=""):
    _user_config(tmp_path, monkeypatch, user)
    plan = _plan(Router(_config(tmp_path, project), project=tmp_path), host)
    command = plan["fallback"] if host == "claude" else plan["invocation"]
    # `agr exec` receives exactly the worker argv the plan reports.
    assert command["argv"][command["argv"].index("--") + 1:] == command["worker_argv"]
    return command["worker_argv"]


@pytest.mark.parametrize("user", ["", 'cli_permission_mode = ""\ncli_allowed_tools = []\n'])
@pytest.mark.parametrize("host", ["agy", "claude"])
def test_unset_permissions_leave_the_worker_argv_unchanged(tmp_path, monkeypatch, host, user):
    assert _worker_argv(tmp_path, monkeypatch, host, user=user) == [*HEAD, *TAIL]


@pytest.mark.parametrize("mode", ["acceptEdits", "auto", "dontAsk", "manual", "plan"])
@pytest.mark.parametrize("host", ["agy", "claude"])
@pytest.mark.parametrize("layer", ["user", "project"])
def test_permission_mode_reaches_cli_workers_and_the_native_fallback(tmp_path, monkeypatch, layer, host, mode):
    argv = _worker_argv(tmp_path, monkeypatch, host, **{layer: f'cli_permission_mode = "{mode}"\n'})
    assert argv == [*HEAD, "--permission-mode", mode, *TAIL]


@pytest.mark.parametrize("host", ["agy", "claude"])
def test_user_configuration_may_bypass_permissions(tmp_path, monkeypatch, host):
    user = 'cli_permission_mode = "bypassPermissions"\n'
    # A project file that does not set the key leaves the user's value in effect; any other mode replaces it.
    assert _worker_argv(tmp_path, monkeypatch, host, user=user) == [
        *HEAD, "--permission-mode", "bypassPermissions", *TAIL,
    ]
    assert _worker_argv(tmp_path, monkeypatch, host, user=user, project='cli_permission_mode = "manual"\n') == [
        *HEAD, "--permission-mode", "manual", *TAIL,
    ]


@pytest.mark.parametrize("project, refused", [
    ('cli_permission_mode = "bypassPermissions"\n', "cli_permission_mode 'bypassPermissions'"),
    ('cli_allowed_tools = ["Bash"]\n', "cli_allowed_tools"),
    ('cli_permission_mode = "manual"\ncli_allowed_tools = ["Read"]\n', "cli_allowed_tools"),
    # An empty list would replace the user's list.
    ("cli_allowed_tools = []\n", "cli_allowed_tools"),
], ids=["bypass", "allowlist", "mode-and-allowlist", "empty-allowlist"])
@pytest.mark.parametrize("same_in_user_file", [False, True])
@pytest.mark.parametrize("explicit", [False, True], ids=["project-file", "config-flag"])
def test_project_configuration_may_not_set_user_only_permissions(
    tmp_path, monkeypatch, capsys, explicit, same_in_user_file, project, refused
):
    user = _user_config(tmp_path, monkeypatch, project if same_in_user_file else "")
    cfg = _config(tmp_path, project)
    monkeypatch.chdir(tmp_path)
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({"decision_id": "a" * 64, "chosen": {"model": f"claude/{MODEL}", "effort": "high"}}),
                        encoding="utf-8")
    flags = ["--config", str(cfg)] if explicit else []
    for command in (["config", "show", "--json"], ["plan", "--host", "agy", "--decision", str(decision), "--json"]):
        assert main([*command, *flags]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        layer = "a file passed with --config, which follows the project rule" if explicit else "a project file"
        assert f"{cfg}: agents.claude.{refused} is not allowed in {layer}. " in captured.err
        assert captured.err.endswith(f"It is allowed only in your user configuration ({user})\n")


USER_ONLY = ['cli_permission_mode = "bypassPermissions"', "cli_allowed_tools = []"]


@pytest.mark.parametrize("setting", USER_ONLY)
def test_user_file_passed_with_config_is_refused_with_a_way_out(tmp_path, monkeypatch, capsys, setting):
    user = _user_config(tmp_path, monkeypatch, setting + "\n")
    assert main(["config", "show", "--json"]) == 0
    capsys.readouterr()
    assert main(["config", "show", "--json", "--config", str(user)]) == 1
    err = capsys.readouterr().err
    assert "is not allowed in a file passed with --config, which follows the project rule. " in err
    assert "This is your user configuration file: run agr without --config to use the setting" in err
    assert "allowed only in" not in err

    # The same file can also be found as the project file.
    cfg = _config(tmp_path, setting + "\n")
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(cfg))
    monkeypatch.chdir(tmp_path)
    assert main(["config", "show", "--json"]) == 1
    assert capsys.readouterr().err.endswith(
        "is not allowed in a project file. This is your user configuration file: "
        "keep it apart from the project file to use the setting\n"
    )


@pytest.mark.parametrize("setting", USER_ONLY)
@pytest.mark.parametrize("explicit", [False, True], ids=["project-file", "config-flag"])
def test_refusal_without_user_configuration_says_it_was_not_loaded(tmp_path, monkeypatch, capsys, explicit, setting):
    user = _user_config(tmp_path, monkeypatch, "")
    cfg = _config(tmp_path, setting + "\n")
    monkeypatch.chdir(tmp_path)
    flags = ["--config", str(cfg)] if explicit else []
    assert main(["config", "show", "--json", "--no-user-config", *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"{cfg}: agents.claude.cli_" in captured.err
    assert f"only in your user configuration ({user}), and no user configuration was loaded here" in captured.err


@pytest.mark.parametrize("text", [
    '[agents.claude]\ncli_permission_mode = "bypassPermissions"\n',
    'agents = {claude = {cli_permission_mode = "bypassPermissions"}}\n',
    "agents.claude.cli_permission_mode = 'bypassPermissions'\n",
    '["agents".\'claude\']\n"cli_permission_mode" = """bypassPermissions"""\n',
    'agents = {claude = {cli_allowed_tools = ["Bash"]}}\n',
    "agents.claude.cli_allowed_tools = []\n",
    '[agents]\n"claude".\'cli_allowed_tools\' = ["Bash"]\n',
])
@pytest.mark.parametrize("include_user_config", [False, True])
def test_load_config_refuses_every_toml_spelling_and_a_symlinked_project_file(
    tmp_path, monkeypatch, include_user_config, text
):
    _user_config(tmp_path, monkeypatch, "")
    target = tmp_path / "elsewhere.toml"
    target.write_text(text, encoding="utf-8")
    (tmp_path / "agroute.toml").symlink_to(target)
    for path in (None, tmp_path / "agroute.toml"):
        with pytest.raises(AgRouteError) as refused:
            load_config(path, project=tmp_path, include_user_config=include_user_config)
        assert str(refused.value).startswith(f"{target}: agents.claude.cli_")
        assert " is not allowed in a " in str(refused.value)
        # Internal callers skip the user configuration too, when nobody passed the flag.
        assert "--no-user-config" not in str(refused.value)


@pytest.mark.parametrize("host", ["agy", "claude"])
def test_allowlist_is_one_value_between_flags(tmp_path, monkeypatch, host):
    tools = 'cli_allowed_tools = ["Edit", "Bash(npm run test, x *)", "mcp__srv__*"]\n'
    allow = ["--allowedTools", "Edit,Bash(npm run test, x *),mcp__srv__*"]
    assert _worker_argv(tmp_path, monkeypatch, host, user=tools) == [*HEAD, *allow, *TAIL]
    # The project's mode and the user's allowlist apply together.
    assert _worker_argv(tmp_path, monkeypatch, host, user=tools, project='cli_permission_mode = "dontAsk"\n') == [
        *HEAD, "--permission-mode", "dontAsk", *allow, *TAIL,
    ]


def test_prompt_appended_to_a_plan_without_one_is_not_read_as_an_allowed_tool(tmp_path, monkeypatch):
    _user_config(tmp_path, monkeypatch, 'cli_allowed_tools = ["Edit"]\n')
    argv = _plan(Router(_config(tmp_path), project=tmp_path), "agy", prompt=None)["invocation"]["worker_argv"]
    # `--allowedTools` takes every value up to the next flag, so it must not come last.
    assert argv == [*HEAD, "--allowedTools", "Edit", *TAIL[:-2]]


def test_switched_to_continuation_gets_the_configured_permissions(tmp_path, monkeypatch):
    _user_config(tmp_path, monkeypatch, 'cli_permission_mode = "acceptEdits"\ncli_allowed_tools = ["Bash(git *)"]\n')
    router = Router(_config(tmp_path), project=tmp_path)
    expected = [*HEAD, "--permission-mode", "acceptEdits", "--allowedTools", "Bash(git *)", *TAIL[:-2]]
    for host, key, decision in (("agy", "invocation", "a"), ("claude", "fallback", "b")):
        route_id = _plan(router, host, decision=decision)["route_id"]
        closed = router.close_route(route_id, switched_to=f"claude/{MODEL}", effort="high", now=NOW)
        records = [r for r in read_route_records(router.config.state_root)
                   if r["route_id"] == closed["continuation_route_id"] and r.get(key)]
        assert [r[key]["worker_argv"] for r in records] == [expected]


def test_project_file_replaces_or_clears_the_user_mode_and_keeps_the_user_allowlist(tmp_path, monkeypatch):
    user = 'cli_permission_mode = "auto"\ncli_allowed_tools = ["Edit", "Write"]\n'
    allow = ["--allowedTools", "Edit,Write"]
    for project, mode in (
        ("", ["--permission-mode", "auto"]),
        ('cli_permission_mode = "plan"\n', ["--permission-mode", "plan"]),
        ('cli_permission_mode = ""\n', []),
    ):
        argv = _worker_argv(tmp_path, monkeypatch, "agy", user=user, project=project)
        assert argv == [*HEAD, *mode, *allow, *TAIL]


@pytest.mark.parametrize("setting, where", [
    ('cli_permission_mode = "yolo"', "cli_permission_mode"),
    ('cli_permission_mode = "BypassPermissions"', "cli_permission_mode"),
    ('cli_permission_mode = "--dangerously-skip-permissions"', "cli_permission_mode"),
    ("cli_permission_mode = true", "cli_permission_mode"),
    ('cli_permission_mode = ["auto"]', "cli_permission_mode"),
    ('cli_allowed_tools = "Edit"', "cli_allowed_tools"),
    ("cli_allowed_tools = [1]", "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Edit", ""]', "cli_allowed_tools[1]"),
    ('cli_allowed_tools = ["  "]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["--"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["-p"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["--dangerously-skip-permissions"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = [" --model"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Edit,Bash"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Edit --model"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Bash(git *"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Bash(git\\nstatus)"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Bash(a),Bash(b)"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Read(x) Bash(y)"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Edit(a) --some-flag (b)"]', "cli_allowed_tools[0]"),
    ('cli_allowed_tools = ["Edit(a)b"]', "cli_allowed_tools[0]"),
    # Claude reads this as `Edit(./Finance (2024)` and `old/**)`.
    ('cli_allowed_tools = ["Edit(./Finance (2024) old/**)"]', "cli_allowed_tools[0]"),
])
def test_invalid_permissions_are_refused(tmp_path, monkeypatch, capsys, setting, where):
    _user_config(tmp_path, monkeypatch, setting + "\n")
    assert main(["config", "show", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"agents.claude.{where}: " in captured.err


@pytest.mark.parametrize("rule", [
    "Edit(./Finance (2024)/**)",
    "Edit(./(app)/(sign in, up)/**)",
    'Bash(grep "(" *)',
    'Bash(echo ")")',
])
def test_one_rule_may_contain_parentheses(tmp_path, monkeypatch, rule):
    argv = _worker_argv(tmp_path, monkeypatch, "agy", user=f"cli_allowed_tools = ['{rule}', 'Read']\n")
    assert argv == [*HEAD, "--allowedTools", f"{rule},Read", *TAIL]


@pytest.mark.parametrize("agent", ["agy", "codex"])
def test_other_agents_refuse_the_claude_settings(tmp_path, capsys, agent):
    cfg = _config(tmp_path, 'cli_permission_mode = "auto"\n',
                  extra=f'[agents.{agent}]\ncli_permission_mode = "auto"\n')
    assert main(["config", "show", "--json", "--config", str(cfg), "--no-user-config"]) == 1
    assert f"agents.{agent}: unknown keys ['cli_permission_mode']" in capsys.readouterr().err


def test_config_show_reports_the_effective_permissions(tmp_path, monkeypatch, capsys):
    _user_config(tmp_path, monkeypatch, 'cli_allowed_tools = ["Edit"]\n')
    cfg = _config(tmp_path, 'cli_permission_mode = "auto"\n')
    assert main(["config", "show", "--json", "--config", str(cfg)]) == 0
    claude = json.loads(capsys.readouterr().out)["agents"]["claude"]
    assert (claude["cli_permission_mode"], claude["cli_allowed_tools"]) == ("auto", ["Edit"])
