"""Repository and configuration paths that need care: not valid UTF-8, a leading tilde, dots after a link (#320)."""

import asyncio
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

import agroute
from agroute import Router
from agroute.cli import main

RECEIPT = {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
           "selection": {"cap_met": True, "needs_review": False}}
RAW = os.fsdecode(b"caf\xe9")  # a directory name in Latin-1, which is not valid UTF-8
ESCAPED = RAW.encode("utf-8", "backslashreplace").decode("utf-8")  # a valid name that holds the text of an escape
SHOWN = r"$'caf\xe9'"  # how text output shows RAW
ACCENT = "caf\N{LATIN SMALL LETTER E WITH ACUTE}"
ASCII = {"LC_ALL": "C", "PYTHONUTF8": "0"}  # Python then reads file names as ASCII
QUOTA = "5h limit: 10% used (resets 2099-01-01T00:00:00Z)"


@pytest.fixture(autouse=True)
def own_programs(tmp_path_factory, monkeypatch):
    """A PATH and a home without the real host programs. Returns the directory for stand-ins."""
    programs = tmp_path_factory.mktemp("programs")
    for name in ("git", "sh", "bash", "cat", "true", "printf"):
        (programs / name).symlink_to(shutil.which(name))
    script(programs / "agr", f'exec {shlex.quote(sys.executable)} -m agroute "$@"')
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    source = Path(agroute.__file__).parents[1]
    monkeypatch.setenv("PYTHONPATH", str(source))
    assert not any(shutil.which(name) for name in ("codex", "claude", "agy"))
    return programs


def script(path, body):
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


def agr(cwd, *argv, env=None, **kwargs):
    """Run `agr` as a program of its own."""
    kwargs.setdefault("stdin", subprocess.DEVNULL) if "input" not in kwargs else None
    done = subprocess.run(["agr", *map(str, argv)], cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, **kwargs)
    assert b"Traceback" not in done.stderr, done.stderr.decode("utf-8", "replace")
    return done


def agr_ok(cwd, *argv, **kwargs):
    done = agr(cwd, *argv, **kwargs)
    assert done.returncode == 0, done.stderr
    return done.stdout


def git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True, capture_output=True,
    )


def make_repo(path):
    path.mkdir(parents=True)
    git(path, "init", "-b", "main")
    git(path, "commit", "--allow-empty", "-m", "init")
    return path


def run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def ok(capsys, *argv):
    code, out, err = run(capsys, *argv)
    assert code == 0, (argv, err)
    return out


def plan(capsys, decision, *extra):
    decision.write_text(json.dumps(RECEIPT))
    return json.loads(ok(
        capsys, "plan", "--host", "agy", "--include-agents", "codex", "--pid", str(os.getpid()),
        "--session-id", "s-1", "--decision", str(decision), "--json", *extra,
    ))["route_id"]


def user_config(text):
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def test_commands_work_in_a_repository_whose_path_is_not_utf8(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / RAW)
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")

    paths = json.loads(ok(capsys, "paths"))
    assert paths["capture_root"] == str(repo) and paths["state_root"] == str(repo / ".git" / "agroute")
    for argv in (["usage", "show"], ["config", "show"], ["config", "trust"], ["models"],
                 ["candidates", "--host", "agy", "--include-agents", "codex"], ["list"], ["prices", "show"]):
        ok(capsys, *argv)
    route = plan(capsys, tmp_path / "decision.json")
    assert (repo / ".git" / "agroute" / "routes.sqlite3").is_file()

    listed = json.loads(ok(capsys, "list", "--json"))["routes"]
    assert [(r["route_id"], r["repository"]) for r in listed] == [(route, str(repo))]
    assert [r["route_id"] for r in json.loads(ok(capsys, "list", "--repo", str(repo), "--json"))["routes"]] == [route]
    assert SHOWN in ok(capsys, "list")
    assert f"Repository: $'{tmp_path}" + r"/caf\xe9'" in ok(capsys, "show", route)
    assert json.loads(ok(capsys, "show", route, "--json"))["repository"] == str(repo)
    ok(capsys, "attach", route, "--session-id", "s-1", "--host", "agy")
    ok(capsys, "close", route, "--status", "cancelled")


def test_repositories_with_similar_names_stay_apart(tmp_path, capsys, monkeypatch):
    names = [RAW, ESCAPED, "caf\N{REPLACEMENT CHARACTER}", "caf\N{LATIN SMALL LETTER E WITH ACUTE}",
             os.fsdecode(b"caf\xe8")]
    routes = {}
    for n, name in enumerate(names):
        monkeypatch.chdir(make_repo(tmp_path / "repos" / name))
        routes[str(tmp_path / "repos" / name)] = plan(capsys, tmp_path / "decision.json", "--meta", f"n={n}")
    for repository, route in routes.items():
        monkeypatch.chdir(repository)
        own = json.loads(ok(capsys, "list", "--current-repo", "--json"))["routes"]
        assert [(r["repository"], r["route_id"]) for r in own] == [(repository, route)]
    everywhere = json.loads(ok(capsys, "list", "--json"))["routes"]
    assert {r["repository"]: r["route_id"] for r in everywhere} == routes
    registry = json.loads((Path(os.environ["AGROUTE_SPOOL_DIR"]) / "repositories.json").read_text(encoding="utf-8"))
    assert {entry["capture_root"] for entry in registry["repositories"]} == set(routes)


def test_a_linked_worktree_of_a_repository_that_is_not_utf8_shares_its_approval(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / RAW)
    (repo / "agroute.toml").write_text('[agents.codex]\nusage_probe_cmd = ["true"]\n')
    git(repo, "add", "agroute.toml")
    git(repo, "commit", "-m", "config")
    linked = tmp_path / os.fsdecode(b"linked-\xff")
    git(repo, "worktree", "add", "-b", "other", str(linked))
    monkeypatch.chdir(repo)
    shown = json.loads(ok(capsys, "config", "trust"))
    assert shown["repository"] == {"kind": "git", "path": str(repo / ".git")} and shown["status"] == "approved"
    monkeypatch.chdir(linked)
    assert json.loads(ok(capsys, "paths"))["state_root"] == str(repo / ".git" / "agroute")
    shown = json.loads(ok(capsys, "config", "trust", "--check"))
    assert shown["repository"] == {"kind": "git", "path": str(repo / ".git")} and shown["status"] == "approved"


@pytest.mark.parametrize("name", ["ends with space ", "line\nbreak", "carriage\r"])
def test_a_repository_path_keeps_its_white_space(tmp_path, capsys, monkeypatch, name):
    repo = make_repo(tmp_path / name)
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    assert json.loads(ok(capsys, "paths"))["capture_root"] == str(repo)


def test_a_stop_hook_prints_a_command_for_a_repository_that_is_not_utf8(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / RAW)
    monkeypatch.chdir(repo)
    route = plan(capsys, tmp_path / "decision.json")
    payload = {"conversationId": "s-1", "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    reason = json.loads(ok(capsys, "hook", "stop", "--host", "agy"))["reason"]
    reason.encode("utf-8")  # a host can pass it on without changing the path
    line = next(line for line in reason.splitlines() if "abandoned or never launched:" in line)

    done = subprocess.run(["bash", "-c", line.split(": ", 1)[1]], cwd=tmp_path, capture_output=True)
    assert done.returncode == 0, done.stderr
    monkeypatch.chdir(repo)
    assert json.loads(ok(capsys, "list", "--current-repo", "--state", "cancelled", "--json"))["routes"][0]["route_id"] == route


def test_a_hook_reads_a_payload_that_holds_the_raw_path(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / RAW)
    monkeypatch.chdir(repo)
    route = plan(capsys, tmp_path / "decision.json")
    shutil.rmtree(os.environ["AGROUTE_SPOOL_DIR"])  # the payload alone names the repository
    payload = b'{"conversationId": "s-1", "fullyIdle": true, "cwd": "' + os.fsencode(repo) + b'"}'
    assert route in json.loads(agr_ok(tmp_path, "hook", "stop", "--host", "agy", input=payload))["reason"]


def test_exec_runs_in_a_long_state_directory_that_is_not_utf8(tmp_path, capsys, monkeypatch):
    # Longer than a socket path can be, so the socket name is a digest of the directory.
    repo = make_repo(tmp_path / ("long-" * 20 + RAW))
    monkeypatch.chdir(repo)
    route = plan(capsys, tmp_path / "decision.json")
    ok(capsys, "exec", route, "--", sys.executable, "-c", "open('ran', 'w').close()")
    assert (repo / "ran").exists()


def test_the_terminal_view_shows_a_repository_whose_path_is_not_utf8(tmp_path, capsys, monkeypatch):
    from agroute import tui

    assert tui._load_textual()
    repo = make_repo(tmp_path / RAW)
    monkeypatch.chdir(repo)
    plan(capsys, tmp_path / "decision.json")
    row = Router().snapshot()["routes"][0]
    for text in (tui._detail_text(row), tui._modal_detail(row)):
        assert r"caf\xe9'" in text
        text.encode("utf-8")

    apps = []
    monkeypatch.setattr(tui.App, "run", lambda self, *args, **kwargs: apps.append(self))
    main(["tui", "--no-probe", "--repo", str(repo)])

    async def look():
        async with apps[0].run_test(size=(220, 40)) as pilot:
            app = pilot.app
            for _ in range(100):
                table = app.query(tui.DataTable).first()
                if table.row_count:
                    break
                await pilot.pause(0.05)
            cells = [cell.plain for cell in table.get_row_at(0)]
            header = str(app.query_one("#route-subject").render())
            await pilot.press("p")
            await pilot.pause()
            options = app.screen.query_one(tui.OptionList)
            choices = [str(options.get_option_at_index(n).prompt) for n in range(options.option_count)]
            return cells, header, choices

    cells, header, choices = asyncio.run(look())
    assert SHOWN in cells and SHOWN in header
    assert any(SHOWN in choice and str(tmp_path) in choice for choice in choices)
    for text in (*cells, header, *choices):
        text.encode("utf-8")


def test_a_config_name_that_starts_with_a_tilde_is_a_file_name(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    name = "~agroute-no-such-user"
    for argv in (["paths"], ["config", "set-plan", "codex", "auto"], ["config", "set-plan", "codex", "auto", "--project"]):
        code, _, err = run(capsys, *argv, "--config", name)
        assert code == 1 and name in err and "home directory" in err, argv
    assert list(project.iterdir()) == []

    (project / name).write_text('[routing]\ndefault_host = "codex"\n')
    assert json.loads(ok(capsys, "paths", "--config", name))["config_path"] == str(project / name)
    ok(capsys, "config", "set-plan", "codex", "pro-200", "--config", name)
    assert 'plan = "pro-200"' in (project / name).read_text()

    # A tilde that names a home directory still means that directory.
    home = tmp_path / "home"
    home.mkdir()
    (home / "a.toml").write_text("")
    monkeypatch.setenv("HOME", str(home))
    assert json.loads(ok(capsys, "paths", "--config", "~/a.toml"))["config_path"] == str(home / "a.toml")


@pytest.mark.parametrize("decoy_is_the_same_file", [False, True])
def test_a_relative_user_state_dir_starts_beside_the_selected_file_after_a_link_and_dots(
    tmp_path, capsys, monkeypatch, decoy_is_the_same_file
):
    user_config('state_dir = "my-state"\n')
    other = tmp_path / "other"
    (other / "d").mkdir(parents=True)
    (other / "conf").mkdir()
    (other / "conf" / "real.toml").write_text('[agents.codex]\nusage_probe_cmd = ["true"]\n')
    (other / "agroute.toml").symlink_to("conf/real.toml")
    here = tmp_path / "here"
    here.mkdir()
    (here / "ln").symlink_to(other / "d")
    if decoy_is_the_same_file:  # the shortened path names the same file from another directory
        (here / "agroute.toml").symlink_to(other / "conf" / "real.toml")
    monkeypatch.chdir(here)

    paths = json.loads(ok(capsys, "paths", "--config", "ln/../agroute.toml"))
    assert paths["config_path"] == str(other / "conf" / "real.toml")
    assert paths["state_root"] == str(other / "my-state")
    code, _, err = run(capsys, "usage", "probe", "--agent", "codex", "--config", "ln/../agroute.toml")
    assert code == 1 and err.strip().splitlines()[-1] == f"agr config trust --config {other / 'agroute.toml'}"
    ok(capsys, "config", "trust", "--config", str(other / "agroute.toml"))
    assert json.loads(ok(capsys, "config", "trust", "--check", "--config", "ln/../agroute.toml"))["status"] == "approved"


@pytest.mark.parametrize("command", ["paths", "set-plan"])
def test_a_config_path_with_a_dot_and_a_slash_is_never_a_home_directory(tmp_path, capsys, monkeypatch, command):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "~root").write_text('[routing]\ndefault_host = "codex"\n')  # root is a user everywhere
    argv = ["paths"] if command == "paths" else ["config", "set-plan", "codex", "pro-200"]
    shown = json.loads(ok(capsys, *argv, "--config", "./~root"))
    assert shown["config_path"] == str(tmp_path / "~root")
    assert Router("./~root", include_user_config=False).config.default_host == "codex"


NOBODY = "~agroute-no-such-user"


@pytest.mark.parametrize("setting", [
    "--state-dir", "AGROUTE_STATE_DIR", "AGROUTE_USER_CONFIG", "AGROUTE_SPOOL_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME", "user state_dir", "project state_dir",
])
def test_a_setting_that_starts_with_a_tilde_and_no_user_is_a_name_or_a_clear_error(tmp_path, setting):
    project = tmp_path / "project"
    project.mkdir()
    probe = f'[agents.codex]\nusage_probe_cmd = {json.dumps(["printf", QUOTA.replace("%", "%%")])}\n'
    config = user_config(probe)
    env, argv, name = {}, [], setting
    if setting == "--state-dir":
        argv = ["--state-dir", NOBODY]
    elif setting == "user state_dir":
        config.write_text(f'state_dir = "{NOBODY}"\n' + probe)
        name = "state_dir"
    elif setting == "project state_dir":
        (project / "agroute.toml").write_text(f'state_dir = "{NOBODY}"\n')
        name = "state_dir"
    else:
        env = {setting: NOBODY}
    command = ["candidates", "--host", "agy", "--include-agents", "codex,claude"]
    commands = [command, ["config", "trust"]] if name == "state_dir" else [command]
    for words in commands:
        done = agr(project, *words, *argv, env=env)
        assert done.returncode == 1, (words, done.stdout)
        assert name in done.stderr.decode() and NOBODY in done.stderr.decode()
    assert not (project / NOBODY).exists()

    # The file or directory of that name is used when it exists.
    if setting == "AGROUTE_USER_CONFIG":
        (project / NOBODY).write_text(probe)
    else:
        (project / NOBODY).mkdir()
        if setting == "CODEX_HOME":
            shutil.copy(Path(os.environ["CODEX_HOME"]) / "models_cache.json", project / NOBODY)
        if setting == "XDG_CONFIG_HOME":
            shutil.copytree(config.parent, project / NOBODY / "agroute")
    if setting == "project state_dir":
        agr_ok(project, "config", "trust")
    agr_ok(project, "candidates", "--host", "agy", "--include-agents", "codex", *argv, env=env)
    shown = json.loads(agr_ok(project, "paths", *argv, env=env))
    if "state" in setting.lower():
        assert shown["state_root"] == str(project / NOBODY)
        assert (project / NOBODY / "store.json").is_file()


@pytest.mark.parametrize("env", [{}, ASCII], ids=["", "ASCII locale"])
def test_probes_accept_output_that_is_not_utf8(tmp_path, own_programs, env):
    """A program that prints the directory it runs in, as host programs may."""
    repo = make_repo(tmp_path / RAW)
    config = user_config(f'[agents.codex]\nusage_probe_cmd = ["sh", "-c", "pwd; echo \'{QUOTA}\'"]\n')
    agr_ok(repo, "usage", "probe", "--agent", "codex", env=env)
    agr_ok(repo, "candidates", "--host", "agy", "--include-agents", "codex", env=env)
    (tmp_path / "decision.json").write_text(json.dumps(RECEIPT))
    agr_ok(repo, "plan", "--host", "agy", "--include-agents", "codex", "--decision", tmp_path / "decision.json", env=env)

    config.write_text("")
    script(own_programs / "claude", "pwd; pwd >&2; exit 1")
    script(own_programs / "agy", "pwd; pwd >&2; exit 1")
    script(own_programs / "codex", "pwd; echo '{}'")
    for agent in ("claude", "agy", "codex"):
        done = agr(repo, "usage", "probe", "--agent", agent, env=env)
        assert done.returncode == 1 and b"usage" in done.stderr
    script(own_programs / "agy", "pwd; echo 'gemini-3-pro (High)'")
    agr_ok(repo, "models", "--refresh", env=env)
    script(own_programs / "claude", 'case "$*" in *--text) pwd; echo Login: expired;; *) echo \'{"loggedIn": false}\';; esac')
    assert b"Claude login expired" in agr(repo, "usage", "probe", "--agent", "claude", env=env).stderr


def test_the_plan_and_process_lookups_accept_output_that_is_not_utf8(tmp_path, own_programs):
    from agroute import liveness
    from agroute.adapters import get_adapter

    repo = make_repo(tmp_path / RAW)
    script(own_programs / "claude", "pwd; echo '{\"loggedIn\": true, \"subscriptionType\": \"pro\"}'")
    adapter = get_adapter("claude")
    assert type(adapter).probe_plan_tier(adapter, repo) == "pro-20"
    invalid = "printf 'caf\\351\\n'"
    script(own_programs / "ps", f'case "$*" in *args=*) {invalid};; *) printf "1 S Mon Nov 30 22:00:00 2026 "; {invalid};; esac')
    entry = liveness._parse_ps_entry(os.getpid())
    assert entry["ppid"] == 1 and entry["comm"].startswith("caf") and entry["argv"][0].startswith("caf")


@pytest.mark.parametrize("name", ["r ", RAW])
def test_a_codex_agent_belongs_to_the_exact_directory_it_runs_in(tmp_path, monkeypatch, name):
    from agroute.native_codex import CodexNativeTracker
    from test_codex_native_tracker import CodexState, _spawn_source

    owner, child = "01a261aa-ec4a-7082-a793-000000000001", "01a26cec-077c-7051-a082-0000000000a1"
    repo, sibling = make_repo(tmp_path / "w" / name), make_repo(tmp_path / "w" / name.strip().replace(RAW, "caf"))
    state = CodexState(tmp_path / "codex-state")
    monkeypatch.setenv("AGROUTE_CODEX_STATE_DIR", str(tmp_path / "codex-state"))
    now = int(time.time())
    try:
        # Codex may store a directory that is not UTF-8 as raw bytes.
        cwd = str(repo) if name == "r " else str(tmp_path / "w" / "placeholder")
        state.add_thread(owner, source="cli", cwd=cwd, created_at=now - 60, updated_at=now)
        state.add_thread(child, source=_spawn_source(owner), cwd=cwd, created_at=now - 50, updated_at=now)
        if name == RAW:
            for path in (tmp_path / "codex-state").glob("state_*.sqlite"):
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE threads SET cwd = CAST(? AS TEXT)", (os.fsencode(repo),))
                db.close()
        state.add_turn(child, status="inProgress", started_at=now - 50)
        state.hold_lock(owner)
        state.hold_lock(child)

        def agents(where):
            return [a["agent_id"] for a in json.loads(agr_ok(where, "list", "--current-repo", "--json"))["unrouted_agents"]]

        assert agents(repo) == [child]
        assert agents(sibling) == []
        tracker = CodexNativeTracker()  # without a known owner, the directory alone selects the agents
        assert [e["agent_id"] for e in tracker.scan([], project_root=repo)] == [child]
        assert tracker.scan([], project_root=sibling) == []
    finally:
        state.close()


@pytest.mark.parametrize("key", ["cwd", "workspacePaths"])
def test_a_stop_hook_takes_the_directory_as_given(tmp_path, capsys, monkeypatch, key):
    routes = {}
    for name in ("r ", "r"):
        monkeypatch.chdir(make_repo(tmp_path / "w" / name))
        routes[name] = plan(capsys, tmp_path / "decision.json", "--meta", f"n={len(name)}")
    shutil.rmtree(os.environ["AGROUTE_SPOOL_DIR"])  # the payload alone names the repository
    where = str(tmp_path / "w" / "r ")
    payload = {"conversationId": "s-1", "fullyIdle": True, key: where if key == "cwd" else [where]}
    reason = json.loads(agr_ok(tmp_path, "hook", "stop", "--host", "agy", input=json.dumps(payload).encode()))["reason"]
    assert routes["r "] in reason and routes["r"] not in reason


def test_the_finished_command_of_a_stop_hook_names_the_repository(tmp_path, capsys, monkeypatch, own_programs):
    from agroute.hooks import _finished_command

    repo = make_repo(tmp_path / RAW)
    monkeypatch.chdir(repo)
    (repo / ".git" / "howhard").mkdir()
    plan(capsys, tmp_path / "decision.json")
    payload = {"conversationId": "s-1", "fullyIdle": True, "cwd": str(repo)}
    reason = json.loads(agr_ok(tmp_path, "hook", "stop", "--host", "agy", input=json.dumps(payload).encode()))["reason"]
    printed = next(line for line in reason.splitlines() if "finished: " in line).split("finished: ", 1)[1]
    # A route that howhard did not decide ends with `agr close`, which names the state directory too.
    route = {"route_id": "route-0123456789ab", "decision_id": None, "qualified_model": "codex/m", "effort": None}
    unmatched = f"(cd / && {_finished_command(route, repo, repo / '.git' / 'agroute')})"
    record = f"printf '%s\\n' \"$PWD\" \"$@\" >> {shlex.quote(str(tmp_path / 'ran'))}"
    script(own_programs / "howhard", record)
    script(own_programs / "agr", record)
    for command in (printed, unmatched):
        for word in ("<clean|loud|silent|interrupted>", "<EXECUTION_ID>", "<TASK>", "<ORIGINAL_TASK_FILE>",
                     "<ORIGINAL_CONTEXT_JSON>"):
            command = command.replace(word, "x")
        assert subprocess.run(["bash", "-c", command], cwd=tmp_path).returncode == 0
    ran = (tmp_path / "ran").read_bytes().split(b"\n")
    assert ran[0] == os.fsencode(repo)
    assert ran.count(os.fsencode(repo / ".git" / "howhard")) == 2
    assert ran.count(os.fsencode(repo / ".git" / "agroute")) == 1


@pytest.mark.parametrize("first, second", [({}, ASCII), (ASCII, {})], ids=["ASCII second", "ASCII first"])
def test_a_path_has_one_stored_form_in_every_locale(tmp_path, first, second):
    user_config(f'[agents.codex]\nusage_probe_cmd = {json.dumps(["printf", QUOTA.replace("%", "%%")])}\n')
    repo = make_repo(tmp_path / ACCENT)
    (repo / "agroute.toml").write_text('[hooks]\npre_plan = ["true"]\n')
    (tmp_path / "decision.json").write_text(json.dumps(RECEIPT))
    agr_ok(repo, "config", "trust", env=first)
    route = json.loads(agr_ok(repo, "plan", "--host", "agy", "--include-agents", "codex", "--decision",
                              tmp_path / "decision.json", "--json", env=first))["route_id"]
    for env in (second, first):
        assert json.loads(agr_ok(repo, "paths", env=env))["capture_root"] == str(repo)
        assert json.loads(agr_ok(repo, "config", "trust", "--check", env=env))["status"] == "approved"
        listed = json.loads(agr_ok(repo, "list", "--json", env=env))["routes"]
        assert [(r["route_id"], r["repository"]) for r in listed] == [(route, str(repo))]
        assert json.loads(agr_ok(repo, "show", route, "--json", env=env))["repository"] == str(repo)
    registry = json.loads((Path(os.environ["AGROUTE_SPOOL_DIR"]) / "repositories.json").read_text(encoding="utf-8"))
    assert [entry["capture_root"] for entry in registry["repositories"]] == [str(repo)]


def test_a_python_program_that_reads_names_in_another_encoding_stops_before_it_stores_them(tmp_path):
    repo = make_repo(tmp_path / ACCENT)
    code = "from agroute import AgRouteError, Router\ntry:\n    Router()\nexcept AgRouteError as exc:\n    print(exc)\n"
    done = subprocess.run([sys.executable, "-c", code], cwd=repo, env={**os.environ, **ASCII}, capture_output=True)
    assert done.returncode == 0 and b"-X utf8" in done.stdout, done.stderr
    assert not (repo / ".git" / "agroute").exists()


@pytest.mark.parametrize("env", [ASCII, {"PYTHONIOENCODING": "ascii"}], ids=["ASCII locale", "ASCII output"])
def test_text_output_uses_only_characters_the_terminal_has(tmp_path, capsys, monkeypatch, env):
    repo = make_repo(tmp_path / "plain")
    monkeypatch.chdir(repo)
    route = plan(capsys, tmp_path / "decision.json")
    for argv in (["list"], ["show", route], ["prices", "show"], ["--help"]):
        assert agr_ok(repo, *argv, env=env).isascii()
    assert b"Execution ID: -" in agr_ok(repo, "show", route, env=env)
    assert "Execution ID: \N{EM DASH}" in agr_ok(repo, "show", route, env={"PYTHONIOENCODING": "utf-8"}).decode()


def test_a_repository_filter_takes_white_space_at_the_end_as_given(tmp_path, capsys, monkeypatch):
    from agroute import tui

    for name in ("r ", "r"):
        monkeypatch.chdir(make_repo(tmp_path / name))
        plan(capsys, tmp_path / "decision.json", "--meta", f"n={len(name)}")
    rows = Router().snapshot()["routes"]
    for name in ("r ", "r"):
        for value in (name, str(tmp_path / name)):
            listed = json.loads(ok(capsys, "list", "--repo", value, "--json"))["routes"]
            assert [r["repository"] for r in listed] == [str(tmp_path / name)]
            assert [r["repository"] for r in rows if tui._matches_repository(r, value)] == [str(tmp_path / name)]
    code, _, err = run(capsys, "list", "--repo", " ")
    assert code == 1 and "repo" in err


def test_an_invalid_byte_and_the_text_of_its_escape_look_different(tmp_path, capsys, monkeypatch):
    shown = []
    for name in (RAW, ESCAPED):
        monkeypatch.chdir(make_repo(tmp_path / name))
        route = plan(capsys, tmp_path / "decision.json", "--meta", f"n={len(name)}")
        table = ok(capsys, "list", "--current-repo").splitlines()[1]
        detail = next(line for line in ok(capsys, "show", route).splitlines() if line.startswith("Repository"))
        shown.append((table.split()[3], detail.split(" (")[0]))
    assert shown[0] == (SHOWN, "Repository: $'" + str(tmp_path) + r"/caf\xe9'")
    assert shown[1] == (ESCAPED, f"Repository: {tmp_path / ESCAPED}")
