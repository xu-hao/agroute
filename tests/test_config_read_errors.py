"""Configuration that cannot be read, and options before the command (#324, #325)."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import agroute
from agroute import calibration, config, discovery, exec_channel, files, trust, usage
from agroute.cli import main

BAD = b"# caf\xe9\n"  # Latin-1, which is not valid UTF-8


@pytest.fixture(autouse=True)
def own_programs(tmp_path_factory, monkeypatch):
    """A PATH without the real host programs, and a home of its own."""
    programs = tmp_path_factory.mktemp("programs")
    for name in ("git", "sh", "true"):
        (programs / name).symlink_to(shutil.which(name))
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("PYTHONPATH", str(Path(agroute.__file__).parents[1]))
    for name in ("AGROUTE_STATE_DIR", "AGROUTE_USER_CONFIG"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return path


def agr(cwd, *argv, stdin=subprocess.DEVNULL, **env):
    done = subprocess.run(
        [sys.executable, "-m", "agroute", *map(str, argv)], cwd=cwd, env={**os.environ, **env},
        stdin=stdin, capture_output=True, text=True,
    )
    assert "Traceback" not in done.stderr, done.stderr
    return done


@pytest.mark.parametrize("argv", [["paths"], ["list"], ["config", "trust"], ["config", "set-plan", "claude", "auto"]])
@pytest.mark.parametrize("place", ["user", "--config", "project"])
def test_a_configuration_file_that_is_not_utf8_gives_a_clear_error(tmp_path, project, argv, place):
    file = {"user": tmp_path / "config/agroute/config.toml", "--config": tmp_path / "other.toml",
            "project": project / "agroute.toml"}[place]
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(BAD)
    if place == "project" and argv[1:2] == ["set-plan"]:
        argv = [*argv, "--project"]
    done = agr(project, *argv, *(["--config", file] if place == "--config" else []), XDG_CONFIG_HOME=str(tmp_path / "config"))
    assert done.returncode == 1
    assert f"unable to read {file}" in done.stderr
    assert file.read_bytes() == BAD


@pytest.mark.parametrize("argv", [
    ["paths"], ["config", "trust"], ["config", "trust", "--check"], ["config", "untrust"],
    ["config", "set-plan", "claude", "auto"],
])
def test_a_configuration_directory_that_links_to_itself_gives_a_clear_error(tmp_path, project, argv):
    (tmp_path / "loop").symlink_to("loop")
    done = agr(project, *argv, XDG_CONFIG_HOME=str(tmp_path / "loop"))
    assert done.returncode == 1
    assert f"unable to read {tmp_path / 'loop'}" in done.stderr


@pytest.mark.parametrize("name", [
    "AGROUTE_USER_CONFIG", "AGROUTE_STATE_DIR", "AGROUTE_SPOOL_DIR", "XDG_DATA_HOME",
    "--config", "--state-dir", "state_dir",
])
def test_every_setting_that_links_to_itself_gives_a_clear_error(tmp_path, project, name):
    loop = tmp_path / "loop"
    loop.symlink_to("loop")
    env = {name: str(loop)} if name.isupper() else {}
    if name == "XDG_DATA_HOME":
        env["AGROUTE_SPOOL_DIR"] = ""
    if name == "state_dir":
        (tmp_path / "config/agroute").mkdir(parents=True)
        (tmp_path / "config/agroute/config.toml").write_text(f"state_dir = {json.dumps(str(loop))}\n")
        env["XDG_CONFIG_HOME"] = str(tmp_path / "config")
    done = agr(project, "list", *([name, loop] if name.startswith("--") else []), **env)
    assert done.returncode == 1
    assert name.lstrip("-") in done.stderr or name == "XDG_DATA_HOME"
    assert str(loop) in done.stderr


@pytest.mark.parametrize("argv", [
    ["paths"], ["config", "trust"], ["config", "set-plan", "claude", "auto", "--project"],
])
def test_a_project_file_that_links_to_itself_is_not_ignored(project, argv):
    (project / "agroute.toml").symlink_to("agroute.toml")
    done = agr(project, *argv)
    assert done.returncode == 1 and f"unable to read {project / 'agroute.toml'}" in done.stderr


@pytest.mark.parametrize("option", ["--config", "--state-dir"])
def test_a_loop_behind_dots_and_a_missing_directory_gives_a_clear_error(tmp_path, project, option):
    (tmp_path / "loop").symlink_to("loop")
    done = agr(project, "paths", option, f"{tmp_path}/missing/../loop")
    assert done.returncode == 1 and "unable to read" in done.stderr


def test_a_long_chain_of_links_still_works(tmp_path, project):
    (tmp_path / "link0").mkdir()
    for n in range(1, 46):
        (tmp_path / f"link{n}").symlink_to(f"link{n - 1}")
    done = agr(project, "paths", "--state-dir", tmp_path / "link45")
    assert json.loads(done.stdout)["state_root"] == str(tmp_path / "link0")


def test_a_config_file_is_read_although_its_shortened_path_is_a_loop(tmp_path, project):
    (tmp_path / "a/b").mkdir(parents=True)
    (tmp_path / "a/dir").mkdir()
    (tmp_path / "a/dir/x.toml").write_text("")
    (tmp_path / "link").symlink_to("a/b")
    (tmp_path / "dir").symlink_to("dir")
    done = agr(project, "paths", "--config", f"{tmp_path}/link/../dir/x.toml")
    assert json.loads(done.stdout)["config_path"] == str(tmp_path / "a/dir/x.toml"), done.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
@pytest.mark.parametrize("name", ["user", "--config", "--state-dir", "AGROUTE_SPOOL_DIR", "CLAUDE_CONFIG_DIR"])
def test_a_directory_without_permission_gives_a_clear_error(tmp_path, project, name):
    closed = tmp_path / "closed"
    closed.mkdir(mode=0)
    try:
        argv = [name, closed / "x"] if name.startswith("--") else []
        env = {"XDG_CONFIG_HOME": str(closed)} if name == "user" else {name: str(closed / "x")} if name.isupper() else {}
        done = agr(project, "list", *argv, **env)
        assert done.returncode == 1 and str(closed) in done.stderr
        assert agr(project, "hook", "stop", "--host", "claude", *argv, **env).returncode == 0
    finally:
        closed.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
@pytest.mark.parametrize("closed", [".", "other", "other/.git"])
def test_a_registered_repository_without_permission_stops_no_other(tmp_path, project, closed):
    other, closed = tmp_path / "closed/other", tmp_path / "closed" / closed
    other.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    for path in (other, project):
        assert agr(path, "list").returncode == 0  # registers the repository
    registry = json.loads((Path(os.environ["AGROUTE_SPOOL_DIR"]) / "repositories.json").read_text())
    assert len(registry["repositories"]) == 2
    config = agroute.Router(project=project).config
    closed.chmod(0)
    try:
        assert agr(project, "list").returncode == 0
        assert "unknown route" in agr(project, "show", "route-0123456789ab").stderr
        calibration._collect_telemetry_sources(config)
    finally:
        closed.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_a_closed_shared_or_client_directory_stops_only_what_needs_it(tmp_path, project, monkeypatch):
    closed = tmp_path / "closed"
    closed.mkdir(mode=0)
    try:
        for name in ("AGROUTE_SPOOL_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            monkeypatch.setenv(name, str(closed / "x"))
        assert agr(project, "config", "trust").returncode == 0
        monkeypatch.setenv("XDG_CONFIG_HOME", str(closed))
        assert files.spool_root() == discovery._codex_home() == discovery._claude_home() == closed / "x"
        assert trust.approvals_path() == closed / "agroute/approvals.json"
        assert usage._read_shared_probe_cache("codex") == {}
        assert discovery.discover_agy_cli_candidates() == []
        for name in ("AGROUTE_SPOOL_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_DATA_HOME"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(closed))
        assert files.spool_root() == closed / ".local/share/agroute"
        assert (discovery._codex_home(), discovery._claude_home()) == (closed / ".codex", closed / ".claude")
    finally:
        closed.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_a_linked_worktree_of_a_closed_repository_stops_no_other(tmp_path, project):
    main_checkout, linked = tmp_path / "main", tmp_path / "linked"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(main_checkout)]
    subprocess.run(["git", "init", "-q", str(main_checkout)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", str(linked)], check=True)
    (main_checkout / ".git/howhard").mkdir()
    for path in (linked, project):
        assert agr(path, "list").returncode == 0  # registers the repository
    config = agroute.Router(project=project).config
    for closed in (main_checkout / ".git", main_checkout):
        closed.chmod(0)
        try:
            assert agr(project, "list").returncode == 0
            calibration._collect_telemetry_sources(config)
        finally:
            closed.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_a_repository_is_left_out_for_each_place_that_is_closed(tmp_path):
    checkout, store = tmp_path / "checkout", tmp_path / "data/agroute"
    folders = [checkout, checkout / ".git", checkout / ".git/howhard", checkout / ".howhard", store, store.parent / "howhard"]
    for folder in folders:
        folder.mkdir(parents=True)
    journals = [folder / name for folder in folders if folder.name.endswith("howhard") for name in ("outcomes.jsonl", "pending.jsonl")]
    for name in (store / "routes.sqlite3", *journals):
        name.touch()
    assert files.repository_is_open(checkout, store)
    for place in (*folders, store / "routes.sqlite3", *journals):
        mode = place.stat().st_mode
        place.chmod(0)
        try:
            assert not files.repository_is_open(checkout, store), place
        finally:
            place.chmod(mode)
    shutil.rmtree(checkout)
    assert files.repository_is_open(checkout, store)  # its store remains
    shutil.rmtree(store)
    assert not files.repository_is_open(checkout, store)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_an_absolute_configuration_works_below_a_closed_directory(tmp_path):
    (tmp_path / "shut/wd").mkdir(parents=True)
    (tmp_path / "agroute.toml").touch()
    code = ("import os, sys\nfrom agroute.cli import main\nos.chdir('shut/wd')\nos.chmod(sys.argv[1], 0)\n"
            "sys.exit(main(sys.argv[2:]))")
    try:
        done = subprocess.run(
            [sys.executable, "-c", code, tmp_path / "shut", "--config", tmp_path / "agroute.toml", "list"],
            cwd=tmp_path, capture_output=True, text=True,
        )
        assert done.returncode == 0, done.stderr
    finally:
        (tmp_path / "shut").chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_a_router_below_a_closed_directory_reads_what_it_can_and_names_what_it_cannot(tmp_path, monkeypatch):
    work = tmp_path / "shut/wd"
    work.mkdir(parents=True)
    (tmp_path / "agroute.toml").touch()
    monkeypatch.chdir(work)
    (tmp_path / "shut").chmod(0)
    try:
        router = agroute.Router("../../agroute.toml", include_user_config=False)
        assert router.paths()["config_path"] == str(tmp_path / "agroute.toml")
        with pytest.raises(agroute.AgRouteError, match=f"unable to read {work / 'agroute.toml'}: "):
            agroute.Router(include_user_config=False)
    finally:
        (tmp_path / "shut").chmod(0o700)


@pytest.mark.parametrize("options", [[], ["--state-dir", "../store"]], ids=["default", "--state-dir"])
def test_a_project_directory_that_links_to_nothing_is_named(tmp_path, project, options):
    link = project / ".agroute"
    link.symlink_to("missing")
    write = ["usage", "set", "--agent", "codex", "--session-used-pct", "5", *options]
    done = agr(project, *write)
    assert done.returncode == 1 and f"state: {link} is a symbolic link to a missing directory" in done.stderr
    assert "--state-dir" not in done.stderr and link.is_symlink()
    assert agr(project, "list", *options).returncode == 0
    (project / "missing").mkdir()  # as the error says
    assert agr(project, *write).returncode == 0


def test_a_file_in_the_place_of_the_project_directory_is_named_with_another_state_directory(tmp_path, project):
    (project / ".agroute").touch()
    done = agr(project, "usage", "set", "--agent", "codex", "--session-used-pct", "5", "--state-dir", tmp_path / "store")
    assert done.returncode == 1 and f"state: {project / '.agroute'} is not a directory" in done.stderr
    assert "--state-dir" not in done.stderr


@pytest.mark.parametrize("what", ["link", "file"])
def test_a_list_says_what_is_wrong_with_a_registered_state_directory(tmp_path, project, what):
    other = tmp_path / "other"
    other.mkdir()
    assert agr(other, "usage", "set", "--agent", "codex", "--session-used-pct", "5").returncode == 0
    assert agr(other, "list").returncode == 0  # registers the project
    place = other / ".agroute"
    shutil.rmtree(place)
    place.symlink_to(place) if what == "link" else place.touch()
    done = agr(project, "list")
    assert done.returncode == 0 and "Delete" not in done.stderr and "approve" not in done.stderr
    [line] = done.stderr.splitlines()
    reason = f"{place}: Too many levels of symbolic links" if what == "link" else f"{place} is not a directory"
    assert "1 state directory not shown" in line and reason in line
    assert agr(project, "list", "--current-repo").stderr == ""


def test_set_plan_changes_the_target_of_a_linked_project_file(tmp_path, project):
    target = tmp_path / "shared.toml"
    target.write_text("# shared\n")
    (project / "agroute.toml").symlink_to(target)
    assert agr(project, "config", "set-plan", "codex", "pro-200", "--project").returncode == 0
    assert (project / "agroute.toml").readlink() == target
    assert target.read_text().startswith("# shared\n") and 'plan = "pro-200"' in target.read_text()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_a_router_for_a_project_below_a_closed_directory_gives_a_clear_error(tmp_path):
    work = tmp_path / "shut/wd"
    work.mkdir(parents=True)
    (tmp_path / "x.toml").touch()
    (tmp_path / "shut").chmod(0)
    try:
        with pytest.raises(agroute.AgRouteError, match=f"state: unable to read {work / '.agroute/project.json'}: "):
            agroute.Router(tmp_path / "x.toml", project=work, state_directory=tmp_path / "s", include_user_config=False)
    finally:
        (tmp_path / "shut").chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_a_closed_state_directory_outside_git_is_left_out_without_a_message(tmp_path, project):
    other = tmp_path / "other"
    other.mkdir()
    assert agr(other, "usage", "set", "--agent", "codex", "--session-used-pct", "5").returncode == 0
    assert agr(other, "list").returncode == 0  # registers the project
    registry = json.loads((Path(os.environ["AGROUTE_SPOOL_DIR"]) / "repositories.json").read_text())
    assert str(other / ".agroute") in [entry["state_root"] for entry in registry["repositories"]]
    (other / ".agroute").chmod(0)
    try:
        done = agr(project, "list")
        assert done.returncode == 0 and done.stderr == ""
    finally:
        (other / ".agroute").chmod(0o700)


def test_standard_input_is_utf8_in_every_locale():
    text = io.TextIOWrapper(io.BytesIO("café".encode()), encoding="ascii", errors="surrogateescape")
    assert files.read_stdin("send", text) == "café"
    for bad in (io.TextIOWrapper(io.BytesIO(BAD), encoding="ascii", errors="surrogateescape"), io.StringIO(chr(0xD800))):
        with pytest.raises(agroute.AgRouteError, match="send: unable to read the standard input"):
            files.read_stdin("send", bad)

    class Broken(io.StringIO):
        def read(self, *args):
            raise OSError("broken")

    with pytest.raises(agroute.AgRouteError, match="broken"):
        files.read_stdin("send", Broken())


def test_a_working_directory_that_is_gone_gives_a_clear_error(tmp_path, project):
    code = ("import os, sys\nfrom agroute.cli import main\nos.mkdir('gone')\nos.chdir('gone')\nos.rmdir('../gone')\n"
            "sys.exit(main(sys.argv[1:]))")
    for argv in (["paths"], ["paths", "--config", "x.toml"], ["config", "set-plan", "codex", "auto", "--project"], ["config", "set-plan", "codex", "auto", "--config", "x.toml"]):
        done = subprocess.run(
            [sys.executable, "-c", code, *argv], cwd=tmp_path, capture_output=True, text=True,
            env={**os.environ, "AGROUTE_STATE_DIR": str(tmp_path / "store")},
        )
        assert done.returncode == 1 and "unable to read" in done.stderr and "Traceback" not in done.stderr


def test_the_approval_file_and_set_plan_name_a_path_that_links_to_itself(tmp_path, monkeypatch):
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "agroute.toml").symlink_to("agroute.toml")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "loop"))
    with pytest.raises(agroute.AgRouteError, match="config approval: unable to read"):
        trust.approvals_path()
    with pytest.raises(agroute.AgRouteError, match=f"project: unable to read {tmp_path / 'loop'}: "):
        config.load_config(project=tmp_path / "loop", include_user_config=False)
    for options in ({"config_path": tmp_path / "loop"}, {"config_path": tmp_path / "loop", "scope": "project"},
                    {"project": tmp_path, "scope": "project"}, {"project": tmp_path / "loop", "scope": "project"}):
        with pytest.raises(agroute.AgRouteError, match="config set-plan: unable to read"):
            config.set_agent_plan_in_config("codex", "auto", **options)


@pytest.mark.parametrize("value", ["a" * 300, "a\0b"], ids=["too long", "null character"])
def test_an_impossible_state_directory_gives_a_clear_error(tmp_path, project, value):
    (tmp_path / "user.toml").write_text(f"state_dir = {json.dumps(value)}\n")
    done = agr(project, "paths", AGROUTE_USER_CONFIG=str(tmp_path / "user.toml"))
    assert done.returncode == 1 and "state_dir: unable to read" in done.stderr


@pytest.mark.parametrize("name", ["CODEX_HOME", "CLAUDE_CONFIG_DIR", ".codex", ".claude"])
def test_a_client_directory_that_links_to_itself_gives_a_clear_error(tmp_path, monkeypatch, name):
    (tmp_path / name).symlink_to(name)
    for variable in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    if name.isupper():
        monkeypatch.setenv(name, str(tmp_path / name))
    read = discovery._codex_home if "codex" in name.lower() else discovery._claude_home
    with pytest.raises(agroute.AgRouteError, match="unable to read"):
        read()


def test_text_that_is_not_utf8_gives_a_clear_error(tmp_path, project):
    (tmp_path / "text").write_bytes(BAD)
    decision = tmp_path / "decision.json"
    decision.write_text("{}")
    for argv in (["usage", "ingest", "--agent", "codex", "--file", tmp_path / "text"],
                 ["plan", "--host", "claude", "--decision", decision, "--prompt-file", tmp_path / "text"]):
        done = agr(project, *argv)
        assert done.returncode == 1 and f"unable to read {tmp_path / 'text'}" in done.stderr
    for argv in (["usage", "ingest", "--agent", "codex"], ["send", "route-0123456789ab", "-"]):
        for errors in ("strict", "surrogateescape"):
            with open(tmp_path / "text", "rb") as text:
                done = agr(project, *argv, stdin=text, PYTHONUTF8="1", PYTHONIOENCODING=f"utf-8:{errors}")
            assert done.returncode == 1 and "unable to read the standard input" in done.stderr
    done = agr(project, "plan", "--host", "claude", "--decision", "x" * 5000)
    assert done.returncode == 1 and "invalid decision JSON file" in done.stderr
    code = "import sys\nsys.stdin = None\nfrom agroute.cli import main\nsys.exit(main(['usage', 'ingest', '--agent', 'codex']))"
    done = subprocess.run([sys.executable, "-c", code], cwd=project, capture_output=True, text=True)
    assert done.returncode == 1 and "the standard input is closed" in done.stderr


@pytest.mark.parametrize("key", ["cwd", "output_file", "stderr_file"])
def test_a_worker_path_that_links_to_itself_gives_a_clear_error(tmp_path, key):
    (tmp_path / "loop").symlink_to("loop")
    paths = {"cwd": None, "output_file": None, "stderr_file": None, key: str(tmp_path / "loop")}
    with pytest.raises(agroute.AgRouteError, match=f"--{key.replace('_', '-')}: unable to read"):
        exec_channel.new_channel_meta(
            "route-0123456789ab", "claude", ["true"], **paths, socket_path=None, steerable=False, reason=None,
            session_id=None,
        )


@pytest.mark.parametrize("argv", [["list"], ["paths"]])
@pytest.mark.parametrize("place", [".agroute", ".git/agroute"])
def test_a_state_directory_that_links_to_itself_gives_a_clear_error(project, place, argv):
    if place.startswith(".git"):
        subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / place).symlink_to("agroute" if place.startswith(".git") else place)
    done = agr(project, *argv)
    assert done.returncode == 1 and f"state: unable to read {project / place}: " in done.stderr


def test_a_project_directory_that_links_to_itself_is_named_with_another_state_directory(tmp_path, project):
    (project / ".agroute").symlink_to(".agroute")
    done = agr(project, "usage", "set", "--agent", "codex", "--session-used-pct", "5", "--state-dir", tmp_path / "store")
    assert done.returncode == 1 and f"state: unable to read {project / '.agroute'}: " in done.stderr
    assert "--state-dir" not in done.stderr
    assert agr(project, "list", "--state-dir", tmp_path / "store").returncode == 0  # reading needs no identity
    (project / ".agroute").unlink()
    (project / ".agroute").touch()
    assert agr(project, "list", "--state-dir", tmp_path / "store").returncode == 0


def test_calibration_reports_its_own_setting_and_skips_a_project_link_that_leads_to_itself(project, monkeypatch):
    (project / ".howhard").symlink_to(".howhard")
    config = agroute.Router(project=project).config
    calibration._collect_telemetry_sources(config)
    monkeypatch.setenv("HOWHARD_STATE_DIR", str(project / ".howhard"))
    with pytest.raises(agroute.AgRouteError, match="HOWHARD_STATE_DIR: unable to read"):
        calibration._collect_telemetry_sources(config)


def test_a_hook_goes_on_without_a_readable_configuration(tmp_path, project):
    (project / "agroute.toml").write_bytes(BAD)
    (tmp_path / "loop").symlink_to("loop")
    for env in ({}, {"XDG_CONFIG_HOME": str(tmp_path / "loop")}):
        done = agr(project, "hook", "stop", "--host", "claude", **env)
        assert done.returncode == 0 and json.loads(done.stdout) == {}


def test_an_explicit_store_alone_uses_no_shared_cache(tmp_path, monkeypatch):
    readers = [discovery._agy_cache_file, usage._live_usage_cache_file]
    monkeypatch.setenv("AGROUTE_SPOOL_DIR", str(tmp_path / "shared"))
    monkeypatch.setenv("AGROUTE_STATE_DIR", str(tmp_path / "store"))
    assert all(read().parent == tmp_path / "shared" for read in readers)
    monkeypatch.delenv("AGROUTE_SPOOL_DIR")
    assert all(read() is None for read in readers)


def test_options_before_the_command_have_an_effect(tmp_path, project):
    store, other = tmp_path / "store", tmp_path / "other"
    assert json.loads(agr(project, "--state-dir", store, "paths").stdout)["state_root"] == str(store)
    assert json.loads(agr(project, "--state-dir", store, "paths", "--state-dir", other).stdout)["state_root"] == str(other)
    assert json.loads(agr(project, "paths", "--state-dir", other).stdout)["state_root"] == str(other)

    missing = tmp_path / "missing.toml"
    assert agr(project, "--config", missing, "paths").returncode == 1
    assert agr(project, "config", "--config", missing, "show").returncode == 1
    # The same options between a command and its subcommand.
    user = tmp_path / "between.toml"
    user.write_text("")
    shown = json.loads(agr(project, "config", "--no-user-config", "show", AGROUTE_USER_CONFIG=str(user)).stdout)
    assert shown["user_config_path"] is None
    agr(project, "usage", "--state-dir", store, "set", "--agent", "codex", "--session-used-pct", "1")
    assert (store / "usage.json").exists()
    assert json.loads(agr(project, "usage", "--json", "show").stdout)
    assert "nonsense" in agr(project, "usage", "--now", "nonsense", "show").stderr

    user = tmp_path / "user.toml"
    user.write_text("")
    env = {"AGROUTE_USER_CONFIG": str(user)}
    assert json.loads(agr(project, "paths", **env).stdout)["user_config_path"] == str(user)
    assert json.loads(agr(project, "--no-user-config", "paths", **env).stdout)["user_config_path"] is None

    assert isinstance(json.loads(agr(project, "--json", "list").stdout), dict)
    assert not agr(project, "list").stdout.startswith("{")
    assert "nonsense" in agr(project, "--now", "nonsense", "usage", "show").stderr


def test_options_before_exec_leave_the_worker_command_alone(tmp_path, project):
    store = tmp_path / "store"
    for argv in (["--state-dir", store, "exec", "route-0123456789ab"], ["exec", "route-0123456789ab", "--state-dir", store]):
        done = agr(project, *argv, "--", "true", "--json", "exec")
        assert done.returncode == 1
        assert "route-0123456789ab" in done.stderr and "usage:" not in done.stderr
    # Only the program's own command decides: `exec` is a route and a message here.
    for argv in (["send", "exec", "--", "--json"], ["send", "route-0123456789ab", "--", "exec"]):
        done = agr(project, *argv)
        assert done.returncode == 1 and "usage:" not in done.stderr


def test_exec_passes_the_worker_command_on_unchanged(tmp_path, project, monkeypatch):
    calls = []
    monkeypatch.chdir(project)
    monkeypatch.setattr(agroute.Router, "exec_route", lambda self, *args, **kwargs: calls.append((str(self.config.state_root), args)) or 0)
    worker = ["codex", "--json", "--state-dir", "x", "--", "exec"]
    for argv in (["--state-dir", str(tmp_path / "s"), "exec", "r"], [f"--state-dir={tmp_path / 's'}", "--json", "exec", "r"],
                 ["exec", "r", "--state-dir", str(tmp_path / "s")]):
        assert main([*argv, "--", *worker]) == 0
    assert calls == [(str(tmp_path / "s"), ("r", worker))] * 3
