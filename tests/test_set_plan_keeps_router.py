"""Router.config_set_plan changes only the plan, not the project the router was built for (#321)."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from agroute import Router

PROBE_CONFIG = f'[agents.codex]\nusage_probe_cmd = {json.dumps([sys.executable, "probe.py"])}\n'
PROBE = (
    "from pathlib import Path\n"
    "Path('probe-ran').write_text('ran')\n"
    "print('5h limit: 10% used (resets 2099-01-01T00:00:00Z)')\n"
)


@pytest.fixture
def checkout(tmp_path, tmp_path_factory, monkeypatch):
    """A checkout with configuration files in a subdirectory, as the working directory."""
    programs = tmp_path_factory.mktemp("programs")  # no host program can start
    (programs / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    top = tmp_path / "checkout"
    for directory in (top / "sub", top / "separate"):
        directory.mkdir(parents=True)
        (directory / "probe.py").write_text(PROBE)
    (top / "probe.py").write_text(PROBE)
    (top / "sub" / "a.toml").write_text(PROBE_CONFIG + '[agents.agy]\nplan = "none"\n')
    (top / "sub" / "agroute.toml").write_text(PROBE_CONFIG)
    (top / "sub" / "stored.toml").write_text('state_dir = "stored"\n')
    subprocess.run(["git", "init", "-q", str(top)], check=True, capture_output=True)
    monkeypatch.chdir(top)
    return top


def user_file():
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "agroute" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[routing]\ndefault_host = "codex"\n')


def everything(router):
    """All that a router holds, without the plan settings of codex."""
    config = router.config
    values = {
        name: value for name, value in vars(config).items() if name not in ("agents", "approval", "_state_checked")
    }
    values["type"] = type(config).__name__
    values["paths"] = router.paths()
    values["agents"] = deepcopy(config.agents)
    for key in ("plan", "credit", "credit_overrides", "monthly_cost_usd", "weekly_cost_usd"):
        values["agents"]["codex"].pop(key)
    if config.approval is not None:
        values["approval"] = (config.approval.report(), config.approval.selection)
    return values


CASES = {
    "file": dict(config_path="sub/a.toml"),
    "file and project": dict(config_path="sub/a.toml", project="separate"),
    "project file in a subdirectory": dict(project="sub"),
    "no arguments": dict(),
    "state directory": dict(config_path="sub/a.toml", state_directory="given"),
    "project state directory": dict(config_path="sub/stored.toml"),
}


@pytest.mark.parametrize("environment", [False, True], ids=["no variable", "AGROUTE_STATE_DIR"])
@pytest.mark.parametrize("include_user_config", [True, False], ids=["user", "no user"])
@pytest.mark.parametrize("case", CASES)
def test_set_plan_changes_only_the_plan(checkout, tmp_path, monkeypatch, case, include_user_config, environment):
    user_file()
    if environment:
        monkeypatch.setenv("AGROUTE_STATE_DIR", str(tmp_path / "from-env"))
    router = Router(**CASES[case], include_user_config=include_user_config)
    before, old_plan = everything(router), router.config.agents["codex"]["plan"]
    assert router.config_set_plan("codex", "pro-200")["plan"] == "pro-200"
    assert everything(router) == before
    # A router that leaves the user configuration out does not read the plan saved there.
    assert router.config.agents["codex"]["plan"] == ("pro-200" if include_user_config else old_plan)


def test_set_plan_in_the_file_of_the_router_changes_its_plan(checkout):
    router = Router("sub/a.toml", include_user_config=False)
    before = everything(router)
    router.config_set_plan("codex", "pro-200", scope="project", config_path="sub/a.toml")
    assert router.config.agents["codex"]["plan"] == "pro-200" and everything(router) == before


def test_set_plan_reads_a_project_file_that_it_creates(checkout):
    router = Router(include_user_config=False)
    router.config_set_plan("codex", "pro-200", scope="project")
    assert router.config.agents["codex"]["plan"] == "pro-200"
    assert router.config.config_path == checkout / "agroute.toml"


@pytest.mark.parametrize("project", [None, "separate"])
def test_set_plan_keeps_the_approval_and_the_directory_commands_run_in(checkout, project):
    router = Router("sub/a.toml", project=project, include_user_config=False)
    router.config_trust()
    router.config_set_plan("codex", "auto")
    assert router.config_trust(check=True)["status"] == "approved"
    router.usage_probe("codex")
    where = router.config.capture_root
    assert [path.parent for path in checkout.rglob("probe-ran")] == [where]


def test_set_plan_keeps_the_directories_after_the_working_directory_changes(checkout, monkeypatch):
    (checkout / "ln").symlink_to(checkout / "separate")
    (checkout / "agroute.toml").write_text("")
    user_file()
    routers = [Router("sub/a.toml"), Router(), Router(project="sub"), Router(state_directory="given"),
               Router("ln/../agroute.toml")]
    before = [everything(router) for router in routers]
    monkeypatch.chdir(checkout.parent)
    for router in routers:
        router.config_set_plan("codex", "pro-200")
    assert [everything(router) for router in routers] == before


@pytest.mark.parametrize("variable", ["AGROUTE_USER_CONFIG", "XDG_CONFIG_HOME"])
def test_set_plan_keeps_the_user_file_and_the_approval_after_the_working_directory_changes(
    checkout, monkeypatch, variable
):
    """Both files are found through a relative path here."""
    (checkout / "a" / "agroute").mkdir(parents=True)
    other = checkout.parent / "other"
    (other / "a" / "agroute").mkdir(parents=True)
    name = "a/agroute/config.toml"
    (checkout / name).write_text('[routing]\ndefault_host = "codex"\n')
    (other / name).write_text('[routing]\ndefault_host = "claude"\n')
    subprocess.run(["git", "init", "-q", str(checkout / "sub")], check=True, capture_output=True)
    monkeypatch.setenv(variable, name if variable == "AGROUTE_USER_CONFIG" else "a")
    router = Router("sub/a.toml")
    router.config_trust()
    before = everything(router)
    monkeypatch.chdir(other)
    result = router.config_set_plan("codex", "pro-200")
    assert result["config_path"] == str(checkout / name)
    assert 'default_host = "claude"\n' == (other / name).read_text().split("\n", 1)[1]
    assert router.config.agents["codex"]["plan"] == "pro-200"
    assert everything(router) == before and router.config.approval.report()["status"] == "approved"


def test_a_project_plan_of_a_router_in_a_subdirectory_is_saved_at_the_top_and_not_used(checkout):
    (checkout / "sub" / "agroute.toml").unlink()
    router = Router(project="sub", include_user_config=False)
    before, old_plan = everything(router), router.config.agents["codex"]["plan"]
    result = router.config_set_plan("codex", "pro-200", scope="project")
    assert result["config_path"] == str(checkout / "agroute.toml")
    assert 'plan = "pro-200"' in (checkout / "agroute.toml").read_text()
    assert everything(router) == before and router.config.agents["codex"]["plan"] == old_plan
    # A router for the top of the checkout reads the file.
    assert Router(project=checkout, include_user_config=False).config.agents["codex"]["plan"] == "pro-200"
