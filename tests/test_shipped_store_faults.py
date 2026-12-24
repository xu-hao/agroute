"""State directories after a killed command, with damaged or shipped parts, and with busy locks (#317)."""

from contextlib import closing, contextmanager
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from agroute import AgRouteError, ConfigApprovalError, Router, files, route_store, routes, state, trust
from agroute.cli import main
from agroute.liveness import capture_process_identity
from agroute.route_store import append_route_records
from test_path_edge_cases import agr, agr_ok, git, make_repo, own_programs, script  # own_programs: a clean PATH
from test_shipped_route_store import (
    MIGRATE_SCRIPT, USAGE_SET, approvals_file, database, forget_repositories, migrate, plan_route, register, resumable, ship, snapshot,
    stored_plan, time_limit,
)
from test_shipped_store_paths import entries, marker, paste, shipped

LINE = '{"event":"plan","route_id":"route-1"}\n'
KILLED = """
import os, signal, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA cache_size = 1")
db.execute("BEGIN IMMEDIATE")
db.execute("DELETE FROM route_events")
db.executemany("INSERT INTO route_events(payload) VALUES (?)", [(b"x" * 3000,)] * 50)
os.kill(os.getpid(), signal.SIGKILL)
"""


def kill_a_write(store):
    """Leave the journal of a process that was killed while it wrote. The rows of the store are then changed on disk."""
    subprocess.run([sys.executable, "-c", KILLED, store / "routes.sqlite3"])
    journal = store / "routes.sqlite3-journal"
    assert journal.stat().st_size and journal.read_bytes()[0]
    with closing(sqlite3.connect(f"file:{store / 'routes.sqlite3'}?mode=ro", uri=True)) as db:
        with pytest.raises(sqlite3.OperationalError):
            db.execute("SELECT count(*) FROM route_events").fetchone()
    return journal


def routes_in(cwd, *flags):
    return [row["route_id"] for row in json.loads(agr_ok(cwd, "list", "--json", *flags))["routes"]]


def hold(path):
    """Keep the lock of a file, as another process would."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


# A command that was killed


@pytest.mark.parametrize("argv", [
    ["list"], ["list", "--current-repo"], ["show", "ROUTE"], USAGE_SET, ["usage", "show"], ["exec", "ROUTE", "--no-channel"],
    ["close", "ROUTE", "--status", "cancelled"],
], ids=lambda argv: "-".join(argv[:2]))
def test_the_next_command_undoes_the_change_of_a_killed_one(tmp_path, marker, argv):
    repo = make_repo(tmp_path / "repo")
    route = plan_route(repo)
    journal = kill_a_write(repo / ".git" / "agroute")
    agr_ok(repo, *(route if word == "ROUTE" else word for word in argv))
    assert not journal.exists() and routes_in(repo) == [route]


@pytest.mark.parametrize("place", ["checkout", "plain"])
def test_a_list_and_a_hook_elsewhere_also_undo_it(tmp_path, place):
    if place == "checkout":
        repo = make_repo(tmp_path / "repo")
        store = repo / ".git" / "agroute"
    else:
        repo = tmp_path / "repo"
        repo.mkdir()
        store = repo / ".agroute"
    route = plan_route(repo)
    other = make_repo(tmp_path / "other")
    journal = kill_a_write(store)
    assert routes_in(other) == [route] and not journal.exists()
    journal = kill_a_write(store)
    agr_ok(other, "hook", "stop", "--host", "claude", input=json.dumps({"session_id": "s", "cwd": str(other)}).encode())
    assert not journal.exists() and routes_in(repo) == [route]


def test_a_journal_that_arrives_during_a_review_is_left_alone(tmp_path, monkeypatch):
    _, store, _ = shipped(tmp_path, "plain")
    real = route_store.read_regular

    def read_and_receive(path):  # the review has already looked for a journal
        content = real(path)
        kill_a_write(store)
        return content

    monkeypatch.setattr(route_store, "read_regular", read_and_receive)
    with pytest.raises(AgRouteError):
        route_store.review_route_records(store)
    assert (store / "routes.sqlite3-journal").stat().st_size


def test_a_review_counts_and_reads_the_same_records(tmp_path, monkeypatch):
    _, store, route = shipped(tmp_path, "plain")
    real = route_store._connect

    @contextmanager
    def connect_before_a_write(*args, **kwargs):
        with real(*args, **kwargs) as db:
            yield db
        with closing(database(store)) as other:
            other.execute("INSERT INTO route_events(payload) VALUES ('{}')")

    monkeypatch.setattr(route_store, "_connect", connect_before_a_write)
    records, unreadable = route_store.review_route_records(store)
    assert [record["route_id"] for record in records] == [route] and unreadable == 0


def test_a_review_reads_no_record_through_a_linked_database(tmp_path):
    _, store, _ = shipped(tmp_path, "plain")
    path = store / "routes.sqlite3"
    path.rename(tmp_path / "elsewhere.sqlite3")
    path.symlink_to(tmp_path / "elsewhere.sqlite3")
    assert route_store.review_route_records(store) == ([], 1)


def test_a_store_that_waits_is_never_opened_for_writing(tmp_path, marker):
    project, store, route = shipped(tmp_path, "plain")
    register(project, store)
    kill_a_write(store)
    before = snapshot(store)
    elsewhere = make_repo(tmp_path / "elsewhere")
    assert agr(project, "exec", route, "--no-channel").returncode == 1
    assert route not in routes_in(elsewhere)
    shown = json.loads(agr_ok(project, "config", "trust", "--check"))["state_directory"]
    assert "unfinished change" in shown["commands_error"]
    done = agr(project, "config", "trust")
    assert done.returncode == 1 and b"unfinished change" in done.stderr and b"--without-review" in done.stderr
    assert snapshot(store) == before and entries() == [] and not marker.exists()
    # The user's own directory, from an earlier version: approved without a review, it works again.
    agr_ok(project, "config", "trust", "--without-review")
    assert routes_in(project) == [route] and route in routes_in(elsewhere)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_a_killed_change_in_a_read_only_directory_gives_the_reason(tmp_path):
    repo, other = make_repo(tmp_path / "repo"), make_repo(tmp_path / "other")
    plan_route(repo)
    mine = plan_route(other)
    store = repo / ".git" / "agroute"
    kill_a_write(store)
    store.chmod(0o555)
    try:
        done = agr(repo, "list")
        assert done.returncode == 1 and b"needs to write in" in done.stderr
        done = agr(other, "list", "--json")
        assert done.returncode == 0 and str(store).encode() in done.stderr
        assert [row["route_id"] for row in json.loads(done.stdout)["routes"]] == [mine]
    finally:
        store.chmod(0o755)


# A store that cannot be read


def damage(store, how):
    path = store / "routes.sqlite3"
    if how == "no database":
        path.write_bytes(b"not a database, but long enough to look at" * 100)
    elif how == "newer version":
        with closing(database(store)) as db:
            db.execute("CREATE TABLE route_tags (route_id TEXT, tag TEXT)")
    else:  # the file still opens, and its rows cannot be read
        with closing(database(store)) as db:
            page = db.execute("SELECT rootpage FROM sqlite_master WHERE name = 'route_events'").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
        with path.open("r+b") as handle:
            handle.seek((page - 1) * size)
            handle.write(b"\xff" * size)


@pytest.mark.parametrize("how", ["no database", "newer version", "damaged page"])
def test_a_store_that_cannot_be_read_stops_no_other_repository(tmp_path, how):
    bad, good = make_repo(tmp_path / "bad"), make_repo(tmp_path / "good")
    plan_route(bad)
    route = plan_route(good)
    store = bad / ".git" / "agroute"
    damage(store, how)
    for argv in (["list", "--json"], ["show", route, "--json"]):
        done = agr(good, *argv)
        assert done.returncode == 0 and route.encode() in done.stdout, done.stderr
        [line] = done.stderr.splitlines()
        assert b"1 state directory not shown" in line and str(store).encode() in line
        assert (b"newer agr" in line) == (how == "newer version")
    done = agr(good, "show", "route-ffffffffffff")
    assert done.returncode == 1 and len(done.stderr.splitlines()) == 2
    agr_ok(good, *USAGE_SET)
    agr_ok(good, "hook", "subagent-start", "--host", "claude",
           input=json.dumps({"session_id": "s", "agent_id": "a", "agent_type": "t", "cwd": str(good)}).encode())
    assert json.loads(agr_ok(good, "list", "--json", "--current-repo"))["unrouted_agents"][0]["agent_id"] == "a"
    # In its own repository it is an error, not an empty list.
    done = agr(bad, "list")
    assert done.returncode == 1 and str(store).encode() in done.stderr


@pytest.mark.parametrize("problem", ["no database", "store.json"])
def test_the_migration_names_a_damaged_store_and_goes_on(tmp_path, monkeypatch, problem):
    stores = []
    for name in ("a", "b", "c"):
        repo = make_repo(tmp_path / name)
        plan_route(repo)
        stores.append(repo / ".git" / "agroute")
        (stores[-1] / "plans.jsonl").write_text(LINE)
        register(repo, stores[-1])
    if problem == "store.json":
        (stores[1] / "store.json").write_text("{")
    else:
        damage(stores[1], problem)
    monkeypatch.chdir(make_repo(tmp_path / "elsewhere"))
    done = migrate("--all-registered")
    assert done.returncode == 3 and "Traceback" not in done.stderr
    [line] = done.stderr.splitlines()
    assert json.dumps(str(stores[1])) in line
    assert [entry["store"] for entry in json.loads(done.stdout)["stores"]] == [str(stores[0]), str(stores[2])]
    assert [(store / "plans.jsonl").exists() for store in stores] == [False, True, False]


def four_stores(tmp_path, monkeypatch):
    """Four registered stores to migrate, of which `b` is outside Git and `c` was last used in a linked worktree."""
    stores = {}
    for name in ("a", "b", "c", "d"):
        project = tmp_path / name
        project.mkdir() if name == "b" else make_repo(project)
        plan_route(project)
        stores[name] = project / (".agroute" if name == "b" else ".git/agroute")
        (stores[name] / "plans.jsonl").write_text(LINE)
    git(tmp_path / "c", "worktree", "add", str(tmp_path / "linked"))
    forget_repositories()
    for name, store in stores.items():
        register(tmp_path / ("linked" if name == "c" else name), store)
    monkeypatch.chdir(make_repo(tmp_path / "elsewhere"))
    return stores


def migrated_all_but(done, stores, name):
    """The one line about the store that was left out."""
    assert done.returncode == 3 and "Traceback" not in done.stderr, done.stderr
    assert [entry["store"] for entry in json.loads(done.stdout)["stores"]] == [
        str(store) for key, store in stores.items() if key != name
    ]
    [line] = done.stderr.splitlines()
    assert "Delete" not in line
    return line


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
@pytest.mark.parametrize("closed, mode", [
    ("b/.agroute", 0), ("b/.agroute", 0o300), ("b/.agroute", 0o600), ("b", 0), ("b/.agroute/store.json", 0),
    ("b/.agroute/routes.sqlite3", 0), ("c/.git/agroute", 0), ("c/.git/agroute/routes.sqlite3", 0), ("c/.git", 0),
    ("c", 0), ("linked", 0), ("linked/.git", 0), ("c/.git/worktrees", 0),
])
def test_the_migration_names_a_closed_place_and_goes_on(tmp_path, monkeypatch, closed, mode):
    stores = four_stores(tmp_path, monkeypatch)
    place, name = tmp_path / closed, "b" if closed.startswith("b") else "c"
    before = place.stat().st_mode
    place.chmod(mode)
    try:
        done = migrate("--all-registered")
    finally:
        place.chmod(before)
    line = migrated_all_but(done, stores, name)
    assert f"not migrated, because agr cannot read it: {stores[name]}: Permission denied" in line
    assert stores[name].is_relative_to(place) or str(place) in line


@pytest.mark.parametrize("name, what", [("b", "link"), ("b", "file"), ("c", "link"), ("c", "file")])
def test_the_migration_says_what_is_wrong_in_the_place_of_a_state_directory(tmp_path, monkeypatch, name, what):
    stores = four_stores(tmp_path, monkeypatch)
    place = stores[name]
    shutil.rmtree(place)
    place.symlink_to(place) if what == "link" else place.touch()
    line = migrated_all_but(migrate("--all-registered"), stores, name)
    assert (f"{place}: Too many levels of symbolic links" if what == "link" else f"{place} is not a directory") in line


@pytest.mark.parametrize("problem", [
    "closed plans.jsonl", "closed usage.lock", "closed identity", "closed agroute.toml", "agroute.toml in a closed directory",
    "directory routes.sqlite3", "directory plans.jsonl", "deep store.json",
])
def test_no_error_of_one_store_stops_the_migration_of_the_others(tmp_path, monkeypatch, problem):
    if problem.startswith(("closed", "agroute")) and os.geteuid() == 0:
        pytest.skip("root can read every file")
    stores = four_stores(tmp_path, monkeypatch)
    how, _, name = problem.partition(" ")
    place = {"identity": tmp_path / "b/.agroute/project.json", "agroute.toml": tmp_path / "b/agroute.toml"}.get(
        name, stores["b"] / name)
    shut = tmp_path / "shut"
    shut.mkdir()
    if how == "agroute.toml":
        (tmp_path / "b/agroute.toml").symlink_to(shut / "agroute.toml")
        shut.chmod(0)
    elif how == "closed":
        place.touch()
        place.chmod(0)
    elif how == "deep":
        place.write_text("[" * 100_000)
        entry = trust.DefaultStore(stores["b"]).with_approval(entries())
        approvals_file().write_text(json.dumps({"format": trust.STORE_FORMAT, "approvals": entry}))
    else:
        place.unlink()
        place.mkdir()
    try:
        done = migrate("--all-registered")
    finally:
        shut.chmod(0o700)
    assert str(tmp_path / "b") in migrated_all_but(done, stores, "b")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_the_migration_of_registered_stores_takes_no_other_one_when_it_can_use_none(tmp_path, monkeypatch):
    stores = four_stores(tmp_path, monkeypatch)
    forget_repositories()
    register(tmp_path / "b", stores["b"])
    monkeypatch.chdir(tmp_path / "a")
    stores["b"].chmod(0)
    try:
        done = migrate("--all-registered")
    finally:
        stores["b"].chmod(0o700)
    assert done.returncode == 3 and json.loads(done.stdout) == {"stores": []} and (stores["a"] / "plans.jsonl").exists()
    # Only a Git directory has to have readable `config`, `objects` and `refs`.
    (tmp_path / "b/config").mkdir(mode=0)
    done = migrate("--all-registered")
    (tmp_path / "b/config").chmod(0o700)
    assert done.returncode == 0 and done.stderr == ""
    # A state directory that is gone needs no message, whatever its checkout is.
    forget_repositories()
    register(tmp_path / "a", stores["a"])
    register(tmp_path / "b", tmp_path / "gone/agroute")
    register(tmp_path / "b", tmp_path / "null\0character")
    (tmp_path / "b").chmod(0)
    try:
        done = migrate("--all-registered")
    finally:
        (tmp_path / "b").chmod(0o700)
    assert done.returncode == 0 and done.stderr == "" and not (stores["a"] / "plans.jsonl").exists()


def test_an_unexpected_error_of_one_project_stops_no_other(tmp_path, monkeypatch, capsys):
    stores = four_stores(tmp_path, monkeypatch)
    spec = importlib.util.spec_from_file_location("migrate_routes", MIGRATE_SCRIPT)
    script_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script_module)
    real = script_module.load_config

    def disk_error(path, *, project, **options):
        if Path(project) == tmp_path / "b":
            raise OSError(5, "Input/output error")
        return real(path, project=project, **options)

    monkeypatch.setattr(script_module, "load_config", disk_error)
    code = script_module.main(["--all-registered", "--json", "--no-user-config"])
    done = subprocess.CompletedProcess([], code, *capsys.readouterr())
    line = migrated_all_but(done, stores, "b")
    assert "Input/output error" in line and str(tmp_path / "b") in line


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_a_missing_permission_is_found_from_a_subdirectory_and_a_broken_link_file_is_none(tmp_path):
    repo, linked = make_repo(tmp_path / "repo"), tmp_path / "linked"
    git(repo, "worktree", "add", str(linked))
    store = repo / ".git/agroute"
    for path in (store, linked / "sub"):
        path.mkdir()
    (linked / ".git").chmod(0)
    assert trust.store_fault(linked / "sub", store) == f"{store}: Permission denied for {linked / '.git'}"
    (linked / ".git").chmod(0o600)
    (linked / ".git").write_text("gitdir: null\0character")
    assert trust.store_fault(linked / "sub", store) is None
    (linked / ".git").unlink()
    (linked / ".git").symlink_to(tmp_path / "shut/git")
    (tmp_path / "shut").mkdir(mode=0)
    assert trust.store_fault(linked, store) == f"{store}: Permission denied for {linked / '.git'}"
    (tmp_path / "shut").chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
def test_a_list_names_a_missing_permission_and_advises_no_deletion(tmp_path):
    bare, linked = tmp_path / "bare.git", tmp_path / "linked"
    git(tmp_path, "init", "--bare", str(bare))
    git(make_repo(tmp_path / "source"), "push", str(bare), "main")
    git(bare, "worktree", "add", str(linked), "main")
    outside = tmp_path / "outside"
    outside.mkdir()
    plan_route(linked)
    approvals_file().unlink()  # as for a state directory of an earlier version
    plan_route(outside)
    elsewhere = make_repo(tmp_path / "elsewhere")
    assert agr(elsewhere, "list").stderr == b""
    [admin] = (bare / "worktrees").iterdir()
    for store, places in {
        bare / "agroute": [(place, 0) for place in (
            linked / ".git", bare / "worktrees", admin / "HEAD", admin / "commondir", bare / "config", bare / "objects",
            bare / "refs",
        )],
        # The last one, because a change of the permissions of `store.json` also ends its record.
        outside / ".agroute": [(outside / ".agroute", 0o300), (outside / ".agroute/store.json", 0)],
    }.items():
        for place, mode in places:
            before = place.stat().st_mode
            place.chmod(mode)
            try:
                done = agr(elsewhere, "list")
            finally:
                place.chmod(before)
            assert done.returncode == 0 and len(done.stderr.splitlines()) == 1, place
            line = done.stderr.decode()
            assert f"cannot read it: {store}: Permission denied" in line, place
            assert "Delete" not in line and (place == store or str(place) in line), place


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
@pytest.mark.parametrize("above", ["directory", "file"])
def test_a_closed_repository_around_another_one_does_not_stop_its_migration(tmp_path, monkeypatch, above):
    out = make_repo(tmp_path / "out")
    if above == "file":
        shutil.rmtree(out / ".git")
        (out / ".git").write_text("gitdir: elsewhere\n")
    bare = out / "x.git"
    git(tmp_path, "init", "--bare", str(bare))
    stores = [bare / "agroute", make_repo(out / "inner") / ".git/agroute"]
    for project, store in zip((bare, out / "inner"), stores):
        plan_route(project)
        (store / "plans.jsonl").write_text(LINE)
    monkeypatch.chdir(make_repo(tmp_path / "elsewhere"))
    (out / ".git").chmod(0)
    try:
        done = migrate("--all-registered")
        inside = trust.store_fault(bare / "refs", bare / "agroute")
    finally:
        (out / ".git").chmod(0o700)
    assert done.returncode == 0 and done.stderr == "" and inside is None
    assert not any((store / "plans.jsonl").exists() for store in stores)


def test_a_list_looks_up_each_state_directory_without_a_record_once(tmp_path, monkeypatch, capsys):
    for name in ("b", "c"):
        (tmp_path / name).mkdir()
        plan_route(tmp_path / name)
    approvals_file().unlink()
    monkeypatch.chdir(make_repo(tmp_path / "elsewhere"))
    looked, real = [], routes.store_fault
    monkeypatch.setattr(routes, "store_fault", lambda checkout, store: looked.append(store) or real(checkout, store))
    assert main(["list", "--no-user-config"]) == 0
    stores = [str(tmp_path / name / ".agroute") for name in ("b", "c")]
    assert sorted(looked) == stores and "2 state directories not shown" in capsys.readouterr().err
    # A `Router` that lists again looks again.
    router = Router(include_user_config=False)
    router.list_routes(all_repos=True)
    router.list_routes(all_repos=True)
    assert sorted(looked) == sorted(stores * 3)


@pytest.mark.parametrize("character", [0, 0xD800], ids=["null", "surrogate"])
def test_a_list_leaves_out_a_path_that_no_file_can_have(tmp_path, character):
    repo = make_repo(tmp_path / "repo")
    route = plan_route(repo)
    odd = "/x" + chr(character)
    register(odd, repo / ".git/other/agroute")
    register(repo, odd + "/agroute")
    register(odd, odd + "/agroute")
    register(odd, odd + "/.git/agroute")
    done = agr(make_repo(tmp_path / "elsewhere"), "list")
    assert done.returncode == 0 and done.stderr == b"" and route.encode() in done.stdout


@pytest.mark.parametrize("name", ["b", "c"])
@pytest.mark.parametrize("what", ["directory", "pipe"])
def test_the_migration_names_a_store_json_that_is_no_file(tmp_path, monkeypatch, name, what):
    stores = four_stores(tmp_path, monkeypatch)
    place = stores[name] / "store.json"
    place.unlink()
    place.mkdir() if what == "directory" else os.mkfifo(place)
    assert f"{place} is not a regular file" in migrated_all_but(migrate("--all-registered"), stores, name)
    # Without a list of repositories, the script takes the project of the working directory.
    forget_repositories()
    monkeypatch.chdir(tmp_path / name)
    done = migrate("--all-registered")
    if name == "c":  # the other one asks for an approval, as before
        assert done.returncode == 3 and "not a regular file" in done.stderr


def test_the_migration_keeps_quiet_about_an_empty_state_directory_and_names_one_that_waits(tmp_path, monkeypatch):
    stores = four_stores(tmp_path, monkeypatch)
    shutil.rmtree(stores["c"])
    stores["c"].mkdir()
    done = migrate("--all-registered")
    assert done.returncode == 0 and done.stderr == ""
    approvals_file().unlink()
    done = migrate("--all-registered")
    assert done.returncode == 3 and "has no record" in done.stderr and "Git cannot use" not in done.stderr


@pytest.mark.parametrize("kind", [
    "checkout", "linked worktree", "bare", "bare without HEAD", "bare without objects", "bare without refs",
    "in another repository",
])
def test_the_migration_says_when_git_cannot_use_a_repository(tmp_path, monkeypatch, kind):
    stores = four_stores(tmp_path, monkeypatch)
    bare = kind.startswith("bare")
    name = "x.git" if bare else {"checkout": "a", "linked worktree": "c", "in another repository": "a/inner"}[kind]
    if name not in stores:
        project = tmp_path / name
        git(tmp_path, "init", "--bare", str(project)) if bare else make_repo(project)
        plan_route(project)
        approvals_file().unlink()  # as for a state directory of an earlier version
        forget_repositories()
        stores = {"a": stores["a"], name: project / ("agroute" if bare else ".git/agroute")}
        for key, store in stores.items():
            register(tmp_path / key, store)
    if kind in ("in another repository", "bare without HEAD"):
        (stores[name].parent / "HEAD").unlink()
    elif kind == "bare without objects":
        shutil.rmtree(stores[name].parent / "objects")
    elif kind == "bare without refs":
        shutil.rmtree(stores[name].parent / "refs")
    else:
        (stores[name].parent / "config").write_text("[[[")
    line = migrated_all_but(migrate("--all-registered"), stores, name)
    assert f"{stores[name]}: Git cannot use the repository {stores[name].parent}" in line


def test_a_list_says_when_git_cannot_use_a_bare_repository(tmp_path):
    bare = tmp_path / "bare.git"
    git(tmp_path, "init", "--bare", str(bare))
    plan_route(bare)
    approvals_file().unlink()  # as for a state directory of an earlier version
    forget_repositories()
    register(bare, bare / "agroute")
    elsewhere = make_repo(tmp_path / "elsewhere")
    done = agr(elsewhere, "list")
    assert done.returncode == 0
    note = done.stderr.decode()
    assert "has no record" in note and "Git cannot use" not in note
    config = (bare / "config").read_bytes()
    (bare / "config").write_text("[[[")
    done = agr(elsewhere, "list")
    assert done.returncode == 0
    [line] = done.stderr.decode().splitlines()
    assert f"cannot read it: {bare / 'agroute'}: Git cannot use the repository {bare}" in line
    assert "has no record" not in line and "Delete" not in line
    (bare / "config").write_bytes(config)
    (bare / "HEAD").unlink()
    done = agr(elsewhere, "list")
    assert done.returncode == 0
    [line] = done.stderr.decode().splitlines()
    assert f"cannot read it: {bare / 'agroute'}: Git cannot use the repository {bare}" in line
    assert "has no record" not in line and "Delete" not in line


@pytest.mark.parametrize("what", ["missing", "self"])
def test_the_migration_names_a_broken_store_json_link_when_the_checkout_is_gone(tmp_path, monkeypatch, what):
    repo, linked = make_repo(tmp_path / "repo"), tmp_path / "linked"
    git(repo, "worktree", "add", str(linked))
    plan_route(linked)
    store = repo / ".git/agroute"
    (store / "plans.jsonl").write_text(LINE)
    forget_repositories()
    register(linked, store)
    shutil.rmtree(linked)
    place = store / "store.json"
    place.unlink()
    place.symlink_to("nowhere" if what == "missing" else place)
    monkeypatch.chdir(make_repo(tmp_path / "elsewhere"))
    done = migrate("--all-registered")
    assert done.returncode == 3 and json.loads(done.stdout) == {"stores": []}, done.stderr
    [line] = done.stderr.splitlines()
    expected = f"{place} is a link to a missing file" if what == "missing" else f"{place}: Too many levels of symbolic links"
    assert expected in line and "Delete" not in line
    place.unlink()
    done = migrate("--all-registered")
    assert done.returncode == 0 and done.stderr == ""


@pytest.mark.parametrize("what", ["missing", "self"])
def test_a_list_and_the_migration_name_a_broken_store_json_link(tmp_path, monkeypatch, what):
    stores = four_stores(tmp_path, monkeypatch)
    place = stores["b"] / "store.json"
    place.unlink()
    place.symlink_to("nowhere" if what == "missing" else place)
    expected = f"{place} is a link to a missing file" if what == "missing" else f"{place}: Too many levels of symbolic links"
    line = migrated_all_but(migrate("--all-registered"), stores, "b")
    assert expected in line and "has no record" not in line
    done = agr(tmp_path / "elsewhere", "list")
    assert done.returncode == 0
    [line] = done.stderr.decode().splitlines()
    assert expected in line and "has no record" not in line and "Delete" not in line
    target = tmp_path / "identity.json"
    target.write_text("{}")
    place.unlink()
    place.symlink_to(target)
    assert trust.store_fault(tmp_path / "b", stores["b"]) is None


@pytest.mark.parametrize("in_git", [False, True], ids=["plain", "in-git"])
def test_the_migration_and_a_list_ask_to_approve_a_linked_store_named_agroute(tmp_path, monkeypatch, in_git):
    holder = make_repo(tmp_path / "real") if in_git else tmp_path / "real"
    target = holder / "agroute"
    target.mkdir(parents=True)
    project = tmp_path / "outside"
    project.mkdir()
    (project / ".agroute").symlink_to(target)
    plan_route(project)
    (target / "plans.jsonl").write_text(LINE)
    approvals_file().unlink()
    forget_repositories()
    register(project, target)
    elsewhere = make_repo(tmp_path / "elsewhere")
    monkeypatch.chdir(elsewhere)
    done = agr(elsewhere, "list")
    assert done.returncode == 0
    [line] = done.stderr.decode().splitlines()
    assert "has no record" in line and f"--state-dir {target}" in line and "Git cannot use" not in line
    done = migrate("--all-registered")
    assert done.returncode == 3
    [line] = done.stderr.splitlines()
    assert "has no record" in line and f"--state-dir {target}" in line and "Git cannot use" not in line


def test_git_dir_in_the_environment_does_not_make_another_repository_look_damaged(tmp_path, monkeypatch):
    bare = tmp_path / "bare.git"
    git(tmp_path, "init", "--bare", str(bare))
    plan_route(bare)
    (bare / "agroute/plans.jsonl").write_text(LINE)
    approvals_file().unlink()
    forget_repositories()
    register(bare, bare / "agroute")
    other = make_repo(tmp_path / "other")
    elsewhere = make_repo(tmp_path / "elsewhere")
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    done = migrate("--all-registered")
    assert done.returncode == 3
    [line] = done.stderr.splitlines()
    assert "has no record" in line and "Git cannot use" not in line
    done = agr(elsewhere, "list", env={"GIT_DIR": str(other / ".git")})
    assert done.returncode == 0
    [line] = done.stderr.decode().splitlines()
    assert "has no record" in line and "Git cannot use" not in line


@pytest.mark.parametrize("beside", ["HEAD", "objects", "refs"])
def test_a_linked_store_beside_one_git_name_still_asks_for_approval(tmp_path, monkeypatch, beside):
    holder = tmp_path / "real"
    target = holder / "agroute"
    target.mkdir(parents=True)
    if beside == "HEAD":
        (holder / "HEAD").write_text("title\n")
    else:
        (holder / beside).mkdir()
    project = tmp_path / "outside"
    project.mkdir()
    (project / ".agroute").symlink_to(target)
    plan_route(project)
    (target / "plans.jsonl").write_text(LINE)
    approvals_file().unlink()
    forget_repositories()
    register(project, target)
    elsewhere = make_repo(tmp_path / "elsewhere")
    monkeypatch.chdir(elsewhere)
    done = agr(elsewhere, "list")
    assert done.returncode == 0
    [line] = done.stderr.decode().splitlines()
    assert "has no record" in line and f"--state-dir {target}" in line and "Git cannot use" not in line
    done = migrate("--all-registered")
    assert done.returncode == 3
    [line] = done.stderr.splitlines()
    assert "has no record" in line and f"--state-dir {target}" in line and "Git cannot use" not in line


def test_git_fault_gives_a_safe_status_command_to_paste(tmp_path, monkeypatch):
    bare = tmp_path / "it's a bare.git"
    git(tmp_path, "init", "--bare", str(bare))
    plan_route(bare)
    (bare / "agroute/plans.jsonl").write_text(LINE)
    approvals_file().unlink()
    forget_repositories()
    register(bare, bare / "agroute")
    (bare / "config").write_text("[[[")
    elsewhere = make_repo(tmp_path / "elsewhere")
    monkeypatch.chdir(elsewhere)
    for done, expected_rc in ((agr(elsewhere, "list"), 0), (migrate("--all-registered"), 3)):
        assert done.returncode == expected_rc
        stderr = done.stderr.decode() if isinstance(done.stderr, bytes) else done.stderr
        [line] = stderr.splitlines()
        assert f"{bare / 'agroute'}: Git cannot use the repository {bare}" in line
        assert "status` to see why)" in line
        command = line.split("`")[1]
        assert command.startswith("git -C ") and command.endswith(" status")
        ran = paste(tmp_path, command.encode(), {})
        assert ran.returncode != 0 and b"bad config line" in ran.stderr
    odd = tmp_path / os.fsdecode(b"caf\xe9.git")
    git(tmp_path, "init", "--bare", str(odd))
    (odd / "agroute").mkdir()
    (odd / "config").write_text("[[[")
    fault = trust.git_fault(odd / "agroute")
    assert fault is not None and "status` to see why)" in fault
    command = fault.split("`")[1]
    assert "$'" in command
    ran = paste(tmp_path, command.encode(), {})
    assert ran.returncode != 0 and b"bad config line" in ran.stderr


def test_a_store_named_dot_agroute_beside_git_parts_and_a_linked_bare_repo(tmp_path, monkeypatch):
    project = tmp_path / "archive"
    project.mkdir()
    (project / "HEAD").write_text("not a ref\n")
    (project / "objects").mkdir()
    (project / "refs").mkdir()
    plan_route(project)
    (project / ".agroute/plans.jsonl").write_text(LINE)
    approvals_file().unlink()
    forget_repositories()
    register(project, project / ".agroute")
    elsewhere = make_repo(tmp_path / "elsewhere")
    monkeypatch.chdir(elsewhere)
    for done, expected_rc in ((agr(elsewhere, "list"), 0), (migrate("--all-registered"), 3)):
        assert done.returncode == expected_rc
        stderr = done.stderr.decode() if isinstance(done.stderr, bytes) else done.stderr
        [line] = stderr.splitlines()
        assert "has no record" in line and "Git cannot use" not in line
    real, link = tmp_path / "real.git", tmp_path / "link.git"
    git(tmp_path, "init", "--bare", str(real))
    plan_route(real)
    (real / "agroute/plans.jsonl").write_text(LINE)
    approvals_file().unlink()
    link.symlink_to(real)
    forget_repositories()
    register(link, link / "agroute")
    for done, expected_rc in ((agr(elsewhere, "list"), 0), (migrate("--all-registered"), 3)):
        assert done.returncode == expected_rc
        stderr = done.stderr.decode() if isinstance(done.stderr, bytes) else done.stderr
        [line] = stderr.splitlines()
        assert "has no record" in line and "Git cannot use" not in line


# What a printed command approves


def test_the_command_of_a_list_approves_only_the_state_directory(tmp_path):
    project, store, route = shipped(tmp_path, "plain")
    (project / "agroute.toml").write_text('[hooks]\npre_plan = ["true"]\n')
    register(project, store)
    elsewhere = make_repo(tmp_path / "elsewhere")
    note = agr(elsewhere, "list").stderr
    assert b"pre_plan" not in note
    assert paste(tmp_path, note.split(b"`")[1], {}).returncode == 0
    assert route in routes_in(elsewhere) and agr(elsewhere, "list").stderr == b""
    shown = json.loads(agr_ok(project, "config", "trust", "--check"))
    assert shown["state_directory"]["status"] == "approved" and shown["status"] == "pending"
    assert [entry.get("settings") for entry in entries()] == [None]


@pytest.mark.parametrize("who", ["project file", "user file", "variable", "broken project file"])
def test_the_command_of_a_list_works_where_another_state_directory_is_selected(tmp_path, who):
    project, store, route = shipped(tmp_path, "plain")
    env = {}
    if who == "project file":
        (project / "agroute.toml").write_text('state_dir = "state"\n')
    elif who == "broken project file":
        (project / "agroute.toml").write_text("[")
    elif who == "variable":
        env = {"AGROUTE_STATE_DIR": str(tmp_path / "mine")}
    register(project, store)
    elsewhere = make_repo(tmp_path / "elsewhere")
    note = agr(elsewhere, "list").stderr
    if who == "user file":
        env = {"AGROUTE_USER_CONFIG": str(tmp_path / "user.toml")}
        (tmp_path / "user.toml").write_text(f'state_dir = "{tmp_path / "mine"}"\n')
    command = note.split(b"`")[1]
    done = paste(tmp_path, command + b" --check", env)
    assert [entry["route_id"] for entry in json.loads(done.stdout)["state_directory"]["commands"]] == [route]
    assert entries() == []
    assert paste(tmp_path, command, env).returncode == 0
    done = agr(elsewhere, "list", "--json")
    assert done.stderr == b"" and route.encode() in done.stdout


@pytest.mark.parametrize("how", ["--state-dir", "AGROUTE_STATE_DIR", "Router"])
def test_a_command_for_settings_does_not_approve_a_state_directory_that_it_does_not_name(tmp_path, how):
    project, store, _ = shipped(tmp_path, "plain")
    config = project / "agroute.toml"
    config.write_text('[agents.codex]\nusage_probe_cmd = ["true"]\n')
    mine = tmp_path / "it's mine"
    if how == "Router":
        code = (
            "import sys; from agroute import ConfigApprovalError, Router\n"
            "try:\n    Router(sys.argv[1], project=sys.argv[2], state_directory=sys.argv[3]).usage_probe('codex')\n"
            "except ConfigApprovalError as exc:\n    print(exc, file=sys.stderr)\n"
        )
        done = subprocess.run([sys.executable, "-c", code, config, project, mine], capture_output=True)
    else:
        flags = ["--state-dir", mine] if how == "--state-dir" else []
        done = agr(project, "usage", "probe", "--agent", "codex", *flags,
                   env={} if flags else {"AGROUTE_STATE_DIR": str(mine)})
        assert done.returncode == 1
    message, command = done.stderr.decode(), done.stderr.splitlines()[-1]
    assert "usage_probe_cmd" in message and str(store) not in message
    assert paste(tmp_path, command, {}).returncode == 0
    assert [entry.get("settings") for entry in entries()] == [{"agents.codex.usage_probe_cmd": ["true"]}]
    assert agr(project, "list").returncode == 1


@pytest.mark.parametrize("flag", [True, False], ids=["--config", "directory"])
def test_the_printed_commands_work_elsewhere_with_a_relative_git_directory(tmp_path, marker, flag):
    project, store, route = shipped(tmp_path, "shipped.git", "bare")
    config = project.parent / "own.toml"
    config.write_text("")
    flags = ["--config", config] if flag else []
    done = agr(project.parent, "exec", route, "--no-channel", *flags, env={"GIT_DIR": project.name})
    assert done.returncode == 1 and not marker.exists()
    for line in (done.stderr.splitlines()[-3], done.stderr.splitlines()[-1]):
        shown = json.loads(paste(tmp_path, line, {}).stdout)["state_directory"]
        assert shown["path"] == str(store)
    assert shown["status"] == "approved"


def test_a_printed_command_keeps_a_relative_git_directory_of_a_router_elsewhere(tmp_path, monkeypatch):
    project, store, _ = shipped(tmp_path, "shipped.git", "bare")
    monkeypatch.setenv("GIT_DIR", project.name)
    with pytest.raises(ConfigApprovalError) as error:
        Router(project=project.parent).list_routes()
    monkeypatch.delenv("GIT_DIR")
    shown = json.loads(paste(tmp_path, str(error.value).splitlines()[-1], {}).stdout)["state_directory"]
    assert (shown["path"], shown["status"]) == (str(store), "approved")


# What a record covers


def test_another_directory_in_the_place_of_an_approved_one_needs_its_own_approval(tmp_path, marker):
    docs, store, route = shipped(tmp_path, "docs")
    tools = docs.with_name("tools")
    shutil.copytree(docs, tools)
    # Two names of one file have the same content and change time, as files of one download can have.
    (tools / ".agroute" / "store.json").unlink()
    (tools / ".agroute" / "store.json").hardlink_to(store / "store.json")
    agr_ok(docs, "config", "trust")
    agr(docs, "exec", route, "--no-channel")
    assert marker.exists()
    marker.unlink()
    docs.rename(docs.with_name("old"))
    tools.rename(docs)
    assert agr(docs, "exec", route, "--no-channel").returncode == 1 and not marker.exists()
    docs.rename(tools)
    docs.with_name("old").rename(docs)
    agr(docs, "exec", route, "--no-channel")
    assert marker.exists()


def test_a_linked_identity_file_can_be_approved_and_its_content_counts(tmp_path, marker):
    project, store, route = shipped(tmp_path, "plain")
    target = tmp_path / "identity.json"
    (store / "store.json").rename(target)
    (store / "store.json").symlink_to(target)
    assert agr(project, "exec", route, "--no-channel").returncode == 1
    shown = json.loads(agr_ok(project, "config", "trust", "--check"))["state_directory"]
    assert "commands_error" not in shown and [entry["route_id"] for entry in shown["commands"]] == [route]
    agr_ok(project, "config", "trust")
    agr(project, "exec", route, "--no-channel")
    assert marker.exists()
    text = target.read_text()
    target.write_text(text + " ")
    assert agr(project, "list").returncode == 1
    target.write_text(text)
    agr_ok(project, "list")
    target.unlink()
    done = agr(project, "config", "trust")
    assert done.returncode == 1 and b"link to a missing file" in done.stderr


def test_files_that_arrive_while_a_store_is_created_are_not_recorded(tmp_path, monkeypatch, capsys):
    project, store, route = shipped(tmp_path, "plain")
    content = (store / "routes.sqlite3").read_bytes()
    shutil.rmtree(store)
    monkeypatch.chdir(project)
    real = state.atomic_write

    def write_and_receive(path, data):
        real(path, data)
        if Path(path).name == "store.json":
            (store / "routes.sqlite3").write_bytes(content)

    monkeypatch.setattr(state, "atomic_write", write_and_receive)
    assert main([*USAGE_SET, "--no-user-config"]) == 1
    assert "other files arrived" in capsys.readouterr().err and entries() == []


# What a review shows is what runs


@pytest.mark.parametrize("own", ["kept", "exchanged"])
def test_an_index_that_names_the_event_of_another_route_is_not_followed(tmp_path, marker, own):
    project, store, route = shipped(tmp_path, "plain")
    evil = stored_plan(store)
    evil["route_id"], (evil.get("fallback") or {}).pop("worker_argv", None)
    evil["route_id"] = "route-ffffffffffff"
    evil["invocation"]["worker_argv"] = ["codex", "EVIL"]
    append_route_records(store, [evil])
    with closing(database(store)) as db:
        db.execute("UPDATE route_index SET route_id = ? WHERE sequence = 2", (route,))
        if own == "exchanged":
            db.execute("UPDATE route_index SET route_id = ? WHERE sequence = 1", (evil["route_id"],))
        rows = db.execute("SELECT * FROM route_index ORDER BY sequence").fetchall()
        texts = dict(db.execute("SELECT sequence, summary FROM route_summaries"))
        total = sum(route_store._entry_crc(row, texts.get(row[0])) for row in rows) & 0xFFFFFFFF
        db.execute("UPDATE route_index_meta SET checksum = ?", (total,))
    shown = json.loads(agr_ok(project, "config", "trust", "--check"))["state_directory"]["commands"]
    assert {entry["route_id"]: "EVIL" in entry["command"] for entry in shown} == {route: False, evil["route_id"]: True}
    agr_ok(project, "config", "trust")
    script(Path(shutil.which("codex")), f"echo \"$@\" > '{marker}'")
    done = agr(project, "exec", route, "--no-channel")
    assert "EVIL" not in marker.read_text() if own == "kept" else done.returncode == 1 and not marker.exists()
    assert b"EVIL" not in agr(project, "show", route, "--json").stdout
    agr_ok(project, "list")


@pytest.mark.parametrize("index", ["kept", "rebuilt"])
@pytest.mark.parametrize("number", [5, True, ["x"], {}])
def test_a_route_id_that_is_no_text_gives_an_error(tmp_path, marker, number, index):
    project, store, _ = shipped(tmp_path, "plain")
    plan = stored_plan(store)
    plan["route_id"] = number
    with closing(database(store)) as db:
        db.execute("UPDATE route_events SET payload = ?", (json.dumps(plan).encode(),))
    if index == "rebuilt":
        rebuild(store, "route_index", "SELECT 1")
    agr_ok(project, "config", "trust", "--check")
    agr_ok(project, "config", "trust", "--without-review")
    agr_ok(project, "list")
    for argv in (["exec", str(number), "--no-channel"], ["send", str(number), "x"], ["interrupt", str(number)]):
        done = agr(project, *argv)
        assert done.returncode == 1 and b"unknown planned route" in done.stderr and not marker.exists()


def test_a_message_goes_only_to_the_socket_of_the_route(tmp_path):
    project, store, route = shipped(tmp_path, "plain")
    address = Path(os.environ["XDG_RUNTIME_DIR"]) / "other-program.sock"
    with closing(socket.socket(socket.AF_UNIX)) as server:
        server.bind(str(address))
        server.listen(1)
        server.settimeout(0.2)
        resumable(store, route, ["codex", "exec", "--json", "--", "x"], socket=str(address), exec_process=None)
        agr_ok(project, "config", "trust")
        for argv in (["interrupt", route], ["send", route, "secret"]):
            assert agr(project, *argv).returncode == 1
            with pytest.raises(TimeoutError):
                server.accept()
        # Also while the stored process runs, nobody is told to use the directory of that program.
        resumable(store, route, ["codex", "exec", "--json", "--", "x"], socket=str(address.parent / "a/b/c" / address.name),
                  exec_process=capture_process_identity(os.getpid()))
        done = agr(project, "interrupt", route)
        assert done.returncode == 1 and b"no live agr exec worker" in done.stderr


@pytest.mark.parametrize("change, reason", [
    ({"output_file": 5}, "damaged"), ({"cwd": ["x"]}, "damaged"), ({"stderr_file": {}}, "damaged"),
    ({"session_id": 5}, "damaged"), ({"worker_argv": "codex"}, "damaged"), ({"worker_argv": ["codex", 1]}, "damaged"),
], ids=lambda value: next(iter(value)) if isinstance(value, dict) else "")
def test_a_resume_file_with_values_of_another_type_is_refused(tmp_path, marker, change, reason):
    project, store, route = shipped(tmp_path, "plain")
    path = resumable(store, route, ["codex", "exec", "--json", "--", "x"])
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
    shown = json.loads(agr_ok(project, "config", "trust", "--check"))["state_directory"]
    assert reason in shown["commands_error"]
    done = agr(project, "config", "trust")
    assert done.returncode == 1 and reason.encode() in done.stderr and entries() == []
    agr_ok(project, "config", "trust", "--without-review")
    done = agr(project, "exec", route, "--resume", input=b"go on")
    assert done.returncode == 1 and reason.encode() in done.stderr and not marker.exists()


def rebuild(store, name, sql):
    with closing(database(store)) as db:
        for table in ("route_index", "route_summaries", "route_index_meta", "decision_index"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute(sql)


@pytest.mark.parametrize("name, sql", [
    # The name of an own table, with a column that computes its value.
    ("decision_summaries", "CREATE TABLE decision_summaries (decision_id TEXT, mtime_ns, size, summary AS ('x'))"),
    ("route_index", "CREATE VIEW route_index AS SELECT 1 AS sequence"),
    ("route_index", "CREATE TRIGGER route_index AFTER INSERT ON route_events BEGIN SELECT 1; END"),
])
def test_an_own_name_does_not_hide_a_foreign_part_of_the_database(tmp_path, marker, name, sql):
    project, store, route = shipped(tmp_path, "plain")
    with closing(database(store)) as db:
        db.execute("DROP TABLE decision_summaries")
    rebuild(store, name, sql)
    shown = json.loads(agr_ok(project, "config", "trust", "--check"))["state_directory"]
    assert repr(name) in shown["commands_error"]
    agr_ok(project, "config", "trust", "--without-review")
    done = agr(project, "exec", route, "--no-channel")
    assert done.returncode == 1 and repr(name).encode() in done.stderr and not marker.exists()


def test_a_write_checks_the_database_too(tmp_path):
    project, store, _ = shipped(tmp_path, "plain")
    with closing(database(store)) as db:
        db.execute("CREATE TRIGGER extra AFTER INSERT ON route_events BEGIN DELETE FROM route_events; END")
    with pytest.raises(AgRouteError, match="'extra'"):
        append_route_records(store, [{"format": "agroute-route-ended-v1", "route_id": "route-1"}])
    with closing(database(store)) as db:
        assert db.execute("SELECT count(*) FROM route_events").fetchone() == (1,)


def test_the_statistics_of_sqlite_are_no_foreign_part(tmp_path, marker):
    project, store, route = shipped(tmp_path, "plain")
    with closing(database(store)) as db:
        db.execute("ANALYZE")
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE 'sqlite_stat%'").fetchone()[0]
    agr_ok(project, "config", "trust")
    agr(project, "exec", route, "--no-channel")
    assert marker.exists()


@pytest.mark.parametrize("problem", ["write-ahead log", "leftover wal", "leftover journal", "wrong page count", "deep record"])
def test_a_store_that_could_read_differently_later_is_approved_only_without_a_review(tmp_path, problem):
    project, store, route = shipped(tmp_path, "plain")
    path = store / "routes.sqlite3"
    if problem == "write-ahead log":
        with closing(database(store)) as db:
            db.execute("PRAGMA journal_mode = WAL")
        reason = "write-ahead logging"
    elif problem.startswith("leftover"):
        (store / f"routes.sqlite3-{problem.split()[1]}").write_bytes(b"\0" * 600)  # SQLite itself ignores these
        reason = "unfinished change"
    elif problem == "wrong page count":
        with path.open("r+b") as handle:
            handle.seek(36)
            handle.write((5).to_bytes(4, "big"))  # the number of free pages: every row can still be read
        reason = "damaged"
    else:
        with closing(database(store)) as db:
            db.execute("INSERT INTO route_events(payload) VALUES (?)", (b'{"a":' + b"[" * 150 + b"]" * 150 + b"}",))
        reason = "1 records that cannot be read"
    before = snapshot(store)
    shown = json.loads(agr_ok(project, "config", "trust", "--check"))["state_directory"]
    assert reason in shown["commands_error"]
    done = agr(project, "config", "trust")
    assert done.returncode == 1 and reason.encode() in done.stderr and b"--without-review" in done.stderr
    assert snapshot(store) == before and entries() == []
    approved = json.loads(agr_ok(project, "config", "trust", "--without-review"))
    assert approved["status"] == "approved" and reason in approved["state_directory"]["commands_error"]
    assert "commands_error" not in json.loads(agr_ok(project, "config", "trust"))["state_directory"]


def test_a_depth_limit_gives_every_reader_the_same_answer():
    def nested(depth):
        return "[" * depth + "1" + "]" * depth

    assert files.parse_json(nested(files.JSON_DEPTH)) is not None
    for text in (nested(files.JSON_DEPTH + 1), nested(files.JSON_DEPTH + 1).encode(), nested(100_000)):
        with pytest.raises(ValueError, match="too deeply"):
            files.parse_json(text)


# Files that are not regular


STATE = ".git/agroute/"


@pytest.mark.parametrize("name", [
    STATE + "usage.json", STATE + "prices.json", STATE + "reservations.json", STATE + "exec/ROUTE.json",
    STATE + "routes.sqlite3", STATE + "routes.sqlite3-journal", STATE + "routes.sqlite3-wal",
    ".howhard/outcomes.jsonl", ".howhard/pending.jsonl", ".howhard/payloads.sqlite3",
])
def test_a_fifo_stops_no_command_for_ever(tmp_path, name):
    repo = make_repo(tmp_path / "repo")
    route = plan_route(repo)
    path = repo / name.replace("ROUTE", route)
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    os.mkfifo(path)
    if name.endswith("reservations.json"):
        with closing(database(repo / STATE)) as db:
            db.execute("DELETE FROM reservation_state")
    for argv in (
        ["list"], ["show", route], ["usage", "show"], ["prices", "show"], ["exec", route, "--no-channel"],
        ["send", route, "x"], ["interrupt", route], ["hook", "stop", "--host", "claude"],
    ):
        agr(repo, *argv, timeout=20)
    if name.endswith("usage.json"):
        done = agr(repo, "usage", "show", timeout=20)
        assert done.returncode == 1 and b"not a regular file" in done.stderr


# Busy locks


@pytest.mark.parametrize("when", ["before", "during"])
def test_a_busy_lock_never_stops_a_worker_or_changes_its_result(tmp_path, monkeypatch, capfd, marker, when):
    repo = make_repo(tmp_path / "repo")
    route = plan_route(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(files, "LOCK_SECONDS", 0.3)
    lock, held = repo / ".git" / "agroute" / "usage.lock", tmp_path / "held"
    script(Path(shutil.which("codex")), f"echo ran > '{marker}'\nwhile [ ! -e '{held}' ]; do :; done\nexit 7")
    handles = []
    if when == "before":
        handles.append(hold(lock))
        held.touch()
    else:
        def hold_when_it_runs():
            while not marker.exists():
                time.sleep(0.01)
            handles.append(hold(lock))
            held.touch()

        threading.Thread(target=hold_when_it_runs, daemon=True).start()
    try:
        with time_limit(30):
            code = main(["exec", route, "--no-channel", "--no-user-config"])
    finally:
        for handle in handles:
            handle.close()
    err = capfd.readouterr().err
    assert str(lock) in err
    if when == "before":  # it did not start, so nothing was stopped
        assert code == 1 and not marker.exists()
    else:
        assert code == 7 and "ended with exit code 7" in err
    agr_ok(repo, "list")


def test_a_worker_goes_on_when_nothing_can_be_stored(tmp_path, monkeypatch, capfd, marker):
    from agroute import exec_channel, routes

    repo = make_repo(tmp_path / "repo")
    route = plan_route(repo)
    monkeypatch.chdir(repo)

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(exec_channel, "write_channel_meta", full)
    monkeypatch.setattr(routes, "append_route_records", full)
    assert main(["exec", route, "--no-channel", "--no-user-config"]) == 0
    assert marker.exists() and "No space left on device" in capfd.readouterr().err


def test_the_start_of_a_worker_is_stored_later_when_the_store_was_busy(tmp_path, monkeypatch, capfd, marker):
    repo = make_repo(tmp_path / "repo")
    route = plan_route(repo)
    monkeypatch.chdir(repo)
    real, calls = append_route_records, []

    def busy_once(root, records, **kwargs):
        calls.append(records)
        if len(calls) == 1:
            raise AgRouteError("database is locked")
        return real(root, records, **kwargs)

    monkeypatch.setattr(routes, "append_route_records", busy_once)
    assert main(["exec", route, "--no-channel", "--no-user-config"]) == 0
    assert marker.exists() and "database is locked" in capfd.readouterr().err
    stored = route_store.read_route_records(repo / ".git" / "agroute")
    assert [record["format"] for record in stored[-2:]] == ["agroute-route-attach-v1", "agroute-route-ended-v1"]


@pytest.mark.parametrize("busy", ["project lock", "usage.lock", "shared directory", "database"])
@pytest.mark.parametrize("event", ["subagent-start", "stop"])
def test_a_hook_never_waits_as_long_as_the_host_allows(tmp_path, busy, event):
    repo = make_repo(tmp_path / "repo")
    plan_route(repo)
    git_dir, shared = repo / ".git", Path(os.environ["AGROUTE_SPOOL_DIR"])
    payload = {"session_id": "s", "agent_id": "a", "agent_type": "t", "cwd": str(repo)}
    held = []
    if busy == "database":
        held.append(database(git_dir / "agroute"))
        held[0].execute("BEGIN EXCLUSIVE")
    else:
        paths = {"project lock": [git_dir / "agroute-project.lock"], "usage.lock": [git_dir / "agroute" / "usage.lock"]}
        held.extend(hold(path) for path in paths.get(busy, [shared / "repositories.lock"]))
    started = time.monotonic()
    try:
        out = agr_ok(repo, "hook", event, "--host", "claude", input=json.dumps(payload).encode(), timeout=60)
    finally:
        for handle in held:
            handle.close()
    assert json.loads(out) == {} and time.monotonic() - started < 9
