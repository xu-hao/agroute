"""Configuration that cannot be read, and options before the command (#324, #325)."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import agroute
from agroute import calibration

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


def agr(cwd, *argv, **env):
    done = subprocess.run(
        [sys.executable, "-m", "agroute", *map(str, argv)], cwd=cwd, env={**os.environ, **env},
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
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


def test_a_state_directory_that_links_to_itself_gives_a_clear_error(project):
    (project / ".agroute").symlink_to(".agroute")
    assert agr(project, "list").returncode == 1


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
    from agroute import discovery, usage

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
    # Only the program's own command decides: this message is for `send`.
    done = agr(project, "send", "route-0123456789ab", "--", "exec")
    assert done.returncode == 1 and "usage:" not in done.stderr
