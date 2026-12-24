"""The approval of a default state directory at paths and in locales that need care (#317 together with #320)."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from agroute import ConfigApprovalError, Router
from test_path_edge_cases import (  # own_programs: no test can start the real codex, claude or agy
    ACCENT, ASCII, RAW, agr, agr_ok, git, make_repo, own_programs, python, script,
)
from test_shipped_route_store import (
    MIGRATE_SCRIPT, approvals_file, forget_repositories, plan_route, register, resumable,
)

USAGE_SET = ["usage", "set", "--agent", "codex", "--session-used-pct", "5"]
UTF8 = {"PYTHONUTF8": "1"}
NAMES = {"not-utf8": RAW, "accent": ACCENT, "space-at-the-end": "ends with space ", "line-ends": "two\nlines\n",
         "quote-and-raw": "it's " + RAW}
names = pytest.mark.parametrize("name", NAMES.values(), ids=NAMES)
locales = pytest.mark.parametrize("env, other", [(UTF8, ASCII), (ASCII, UTF8)], ids=["utf8-first", "ascii-first"])


@pytest.fixture
def marker(tmp_path, own_programs):
    """The file that the stored worker command, a harmless stand-in for codex, creates when it runs."""
    path = tmp_path / "worker-ran"
    script(own_programs / "codex", f"echo ran > '{path}'")
    return path


def shipped(tmp_path, name, layout="archive"):
    """A project with this name that came with a state directory. Returns (project, store, route)."""
    if layout == "archive":
        (tmp_path / "origin").mkdir()
        route = plan_route(tmp_path / "origin")
        project = tmp_path / "unpacked" / name
        shutil.copytree(tmp_path / "origin", project)
        store = project / ".agroute"
    else:
        origin = make_repo(tmp_path / "origin")
        git(tmp_path, "init", "--bare", str(origin / name))
        route = plan_route(origin / name)
        for part in ("refs/heads", "objects/info", "objects/pack"):
            (origin / name / part / "keep").write_text("")
        git(origin, "add", "-f", ".")
        git(origin, "commit", "-m", "x")
        git(tmp_path, "clone", str(origin), str(tmp_path / "unpacked"))
        project = tmp_path / "unpacked" / name
        store = project / "agroute"
    forget_repositories()
    approvals_file().unlink()
    return project, store, route


def paste(tmp_path, command, env):
    """Run a printed command, given as bytes, in a shell that starts in another directory."""
    done = subprocess.run(["bash", "-c", command], cwd=tmp_path, env={**os.environ, **env}, capture_output=True)
    assert b"Traceback" not in done.stderr, done.stderr
    return done


def entries():
    return json.loads(approvals_file().read_text())["approvals"] if approvals_file().exists() else []


@names
@locales
@pytest.mark.parametrize("layout", ["archive", "bare", "GIT_DIR"])
def test_a_shipped_store_waits_and_one_approval_holds_in_every_locale(tmp_path, marker, name, env, other, layout):
    project, store, route = shipped(tmp_path, name, layout)
    where, variable = project, {}
    if layout == "GIT_DIR":
        where, variable = project.parent, {"GIT_DIR": os.fsencode(project)}
    for run_env in (env, other):
        done = agr(where, "exec", route, "--no-channel", env={**run_env, **variable})
        assert done.returncode == 1 and b"needs your approval" in done.stderr and not marker.exists()
    done = agr(where, "exec", route, "--no-channel", env={**env, **variable})
    lines = done.stderr.splitlines()
    review, approve = lines[-3], lines[-1]
    assert review.startswith(b"cd ") and approve.startswith(b"cd ")
    if env is ASCII:
        assert done.stderr.isascii()
    # The commands work in a shell without the variable, and with the other locale.
    for run_env in (env, other):
        done = paste(tmp_path, review, run_env)
        shown = json.loads(done.stdout)["state_directory"]
        assert done.returncode == 0 and done.stdout.isascii(), done.stderr
        assert shown["path"] == str(store) and shown["status"] == "pending"
        assert [entry["route_id"] for entry in shown["commands"]] == [route]
    done = paste(tmp_path, approve, env)
    assert done.returncode == 0, done.stderr
    assert [entry["state_directory"] for entry in entries()] == [str(store)]
    for run_env in (env, other):
        agr(where, "exec", route, "--no-channel", env={**run_env, **variable})
        assert marker.exists()
        marker.unlink()
    assert json.loads(agr_ok(where, "config", "trust", env={**other, **variable}))["status"] == "approved"
    assert len(entries()) == 1
    assert json.loads(agr_ok(where, "config", "untrust", env={**other, **variable}))["removed"] == 1
    assert agr(where, "exec", route, "--no-channel", env={**env, **variable}).returncode == 1 and not marker.exists()


@names
@locales
def test_a_created_store_has_one_record_in_every_locale(tmp_path, name, env, other):
    project = tmp_path / name
    project.mkdir()
    agr_ok(project, *USAGE_SET, env=env)
    [entry] = entries()
    assert entry["created"] and entry["state_directory"] == str(project / ".agroute")
    subject = {key: value for key, value in entry.items() if key not in ("digest", "approved_at", "created")}
    canonical = json.dumps(subject, sort_keys=True, separators=(",", ":"))
    assert entry["digest"] == hashlib.sha256(canonical.encode()).hexdigest() and approvals_file().read_bytes().isascii()
    for run_env in (other, env):
        agr_ok(project, *USAGE_SET, env=run_env)
        checked = json.loads(agr_ok(project, "config", "trust", "--check", env=run_env))
        assert checked["state_directory"]["status"] == "created"
    assert entries() == [entry]


@names
def test_a_record_for_settings_of_the_earlier_version_keeps_its_identity(tmp_path, name):
    project, store, _ = shipped(tmp_path, name)
    (project / "agroute.toml").write_text('[agents.codex]\nusage_probe_cmd = ["true"]\n')
    subject = {
        "format": "agroute-config-approval-v1",
        "repository": {"kind": "directory", "path": str(project)},
        "config_file": "agroute.toml",
        "run_directory": ".",
        "settings": {"agents.codex.usage_probe_cmd": ["true"]},
    }
    canonical = json.dumps(subject, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    old = {**subject, "digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest(), "approved_at": "2026-12-20T00:00:00Z"}
    approvals_file().parent.mkdir(parents=True, exist_ok=True)
    approvals_file().write_text(json.dumps({"format": "agroute-config-approvals-v1", "approvals": [old]}))
    approvals_file().chmod(0o600)
    for env in (UTF8, ASCII):
        # Only the state directory waits.
        done = agr(project, "list", env=env)
        assert done.returncode == 1 and b"usage_probe_cmd" not in done.stderr
        shown = json.loads(agr_ok(project, "config", "trust", env=env))
        assert shown["status"] == "approved" and shown["digest"] == old["digest"]
        assert entries()[0] == old and [entry.get("state_directory") for entry in entries()[1:]] == [str(store)]
        agr_ok(project, "config", "untrust", "--store-only", env=env)
        assert entries() == [old]


@names
@locales
def test_lists_and_the_migration_name_a_waiting_store(tmp_path, name, env, other):
    project, store, route = shipped(tmp_path, name)
    (store / "plans.jsonl").write_text('{"event":"plan","route_id":"route-1"}\n')
    register(project, store)
    elsewhere = make_repo(tmp_path / "elsewhere")
    done = agr(elsewhere, "list", "--json", env=env)
    assert done.returncode == 0 and json.loads(done.stdout)["routes"] == []
    [note] = done.stderr.splitlines()
    assert b"1 state directory not shown" in note and json.dumps(str(store)).encode() in note
    command = note.split(b"`")[1]

    def migrate(run_env, *options):
        return subprocess.run(
            [sys.executable, *options, str(MIGRATE_SCRIPT), "--all-registered", "--no-user-config"],
            cwd=elsewhere, env={**os.environ, **run_env}, capture_output=True,
        )

    done = migrate(env, "-X", "utf8")
    assert done.returncode == 3 and b"1 state directory not migrated" in done.stderr, done.stderr
    assert paste(tmp_path, command, other).returncode == 0
    for run_env in (env, other):
        done = agr(elsewhere, "list", "--json", env=run_env)
        assert done.returncode == 0 and done.stderr == b"" and route.encode() in done.stdout
    if not name.isascii():
        done = migrate(ASCII)
        assert done.returncode == 3 and b"python -X utf8" in done.stderr and (store / "plans.jsonl").exists()
    done = migrate(env, "-X", "utf8")
    assert done.returncode == 0 and b"Migrated" in done.stdout, done.stderr
    assert not (store / "plans.jsonl").exists()


def test_a_python_program_in_another_encoding_names_no_waiting_store_that_its_lists_leave_out(tmp_path):
    project, store, _ = shipped(tmp_path, RAW)
    register(project, store)
    elsewhere = make_repo(tmp_path / "elsewhere")
    code = "from agroute import Router\nfrom agroute.routes import stores_without_record\nprint(ascii([*stores_without_record(Router().config)]))"
    assert python(elsewhere, code).strip() == "[]"
    assert python(elsewhere, code, env=UTF8).strip() == ascii([str(store)])


def test_the_migration_prints_a_path_that_the_terminal_does_not_have(tmp_path):
    repo = make_repo(tmp_path / ACCENT)
    plan_route(repo)
    (repo / ".git/agroute/plans.jsonl").write_text('{"event":"plan","route_id":"route-1"}\n')
    done = subprocess.run(
        [sys.executable, "-X", "utf8", str(MIGRATE_SCRIPT), "--no-user-config"],
        cwd=repo, env={**os.environ, "PYTHONIOENCODING": "ascii"}, capture_output=True,
    )
    assert done.returncode == 0 and rb"Migrated" in done.stdout and rb"caf\xe9" in done.stdout, done.stderr


@pytest.mark.parametrize("env", [ASCII, {"PYTHONIOENCODING": "ascii"}, UTF8], ids=["ASCII locale", "ASCII output", "UTF-8"])
def test_a_review_shows_stored_words_on_every_terminal(tmp_path, env):
    project, store, route = shipped(tmp_path, RAW)
    words = ["codex", ACCENT, RAW, "\N{EM DASH}", "\x1b[2J", "a\nb", "\N{RIGHT-TO-LEFT OVERRIDE}"]
    resumable(store, route, words, cwd=str(project), output_file=str(project / ACCENT))
    done = agr(project, "config", "trust", "--check", env=env)
    assert done.returncode == 0 and done.stdout.isascii() and b"\x1b" not in done.stdout, done.stderr
    [resumed] = [entry for entry in json.loads(done.stdout)["state_directory"]["commands"] if "resumed" in entry]
    assert resumed["command"] == words
    assert resumed["cwd"] == str(project) and resumed["output_file"] == str(project / ACCENT)


def test_a_python_program_in_another_encoding_records_no_name_that_is_not_ascii(tmp_path):
    project = tmp_path / "plain"
    project.mkdir()
    (tmp_path / ACCENT).mkdir()
    (project / ".agroute").symlink_to(tmp_path / ACCENT)
    code = (
        "from agroute import AgRouteError, Router\n"
        "try:\n    Router().usage_set('codex', session_used_pct=5)\n    print('works')\n"
        "except AgRouteError as exc:\n    print(ascii(str(exc)))\n"
    )
    assert "-X utf8" in python(project, code)
    assert entries() == [] and list((tmp_path / ACCENT).iterdir()) == []
    (project / ".agroute").unlink()
    assert python(project, code).strip() == "works"
    assert python(project, code, env=UTF8).strip() == "works"
    assert [entry["state_directory"] for entry in entries()] == [str(project / ".agroute")]


def test_the_printed_python_command_works_in_a_locale_without_utf8(tmp_path):
    project, store, route = shipped(tmp_path, RAW)
    (tmp_path / "selected.toml").write_text("")
    code = (
        "import os, sys\nfrom agroute import ConfigApprovalError, Router\n"
        "try:\n    Router(sys.argv[1], project=sys.argv[2]).list_routes()\n"
        "except ConfigApprovalError as exc:\n    print(str(exc))\n"
    )
    done = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code, tmp_path / "selected.toml", project],
        env={**os.environ, **ASCII}, capture_output=True, check=True,
    )
    assert paste(tmp_path, done.stdout.splitlines()[-1], ASCII).returncode == 0
    assert [entry["state_directory"] for entry in entries()] == [str(store)]


def test_an_empty_configuration_variable_never_reads_a_shipped_approval_file(tmp_path, marker):
    project, store, route = shipped(tmp_path, "plain")
    # The shipped files hold a valid approval of themselves, at the place an empty variable once meant.
    agr_ok(project, "config", "trust")
    (project / "agroute").mkdir()
    approvals_file().rename(project / "agroute" / "approvals.json")
    empty = {"XDG_CONFIG_HOME": ""}
    done = agr(project, "exec", route, "--no-channel", env=empty)
    assert done.returncode == 1 and b"needs your approval" in done.stderr and not marker.exists()
    agr_ok(project, "config", "trust", env=empty)
    agr(project, "exec", route, "--no-channel", env=empty)
    assert marker.exists()
    own = Path(os.environ["HOME"]) / ".config" / "agroute"
    assert sorted(path.name for path in own.iterdir()) == ["approvals.json", "approvals.lock"]
    assert [path.name for path in (project / "agroute").iterdir()] == ["approvals.json"]


@pytest.mark.parametrize("state", ["created", "approved", "new"])
def test_a_router_keeps_its_approval_file_and_store_after_the_directory_changes(tmp_path, monkeypatch, state):
    project, store, _ = shipped(tmp_path, RAW)
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    if state != "approved":
        shutil.rmtree(store)
    router = Router(project=project)
    if state == "approved":
        router.config_trust()
    elif state == "created":
        router.usage_set("codex", session_used_pct=5)
    monkeypatch.chdir(second)
    router.config_set_plan("codex", "pro-200")
    assert router.config.default_store is not None and router.paths()["state_root"] == str(store)
    router.usage_set("codex", session_used_pct=6)
    assert router.config_trust(check=True)["state_directory"]["status"] == ("approved" if state == "approved" else "created")
    if state == "approved":
        assert router.config_untrust()["removed"] == 1
        with pytest.raises(ConfigApprovalError):
            router.list_routes()
    assert not list(second.iterdir()) and (first / "relative" / "agroute" / "approvals.json").is_file()


def test_set_plan_works_while_a_store_waits_and_does_not_approve_it(tmp_path):
    project, _, _ = shipped(tmp_path, "plain")
    router = Router(project=project)
    assert router.config_set_plan("codex", "pro-200")["plan"] == "pro-200"
    with pytest.raises(ConfigApprovalError):
        router.list_routes()
    assert entries() == []


def test_a_configuration_variable_that_names_no_user_gives_an_error_only_when_it_is_needed(tmp_path, monkeypatch):
    project, _, _ = shipped(tmp_path, "plain")
    monkeypatch.setenv("XDG_CONFIG_HOME", "~no-such-user-317")
    assert json.loads(agr_ok(project, "paths", "--no-user-config"))["config_approval"] == "pending"
    done = agr(project, "list", "--no-user-config")
    assert done.returncode == 1 and b"XDG_CONFIG_HOME" in done.stderr
    agr_ok(make_repo(tmp_path / "ordinary"), "list", "--no-user-config")
