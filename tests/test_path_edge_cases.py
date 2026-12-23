"""Repository and configuration paths that need care: not valid UTF-8, a leading tilde, dots after a link (#320)."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from agroute import Router
from agroute.cli import main

RECEIPT = {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
           "selection": {"cap_met": True, "needs_review": False}}
RAW = os.fsdecode(b"caf\xe9")  # a directory name in Latin-1, which is not valid UTF-8
SHOWN = RAW.encode("utf-8", "backslashreplace").decode("utf-8")  # how text output shows it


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
    assert SHOWN in ok(capsys, "show", route)
    assert json.loads(ok(capsys, "show", route, "--json"))["repository"] == str(repo)
    ok(capsys, "attach", route, "--session-id", "s-1", "--host", "agy")
    ok(capsys, "close", route, "--status", "cancelled")


def test_repositories_with_similar_names_stay_apart(tmp_path, capsys, monkeypatch):
    names = [RAW, SHOWN, "caf\N{REPLACEMENT CHARACTER}", "caf\N{LATIN SMALL LETTER E WITH ACUTE}",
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

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "agr").write_text(f"#!{sys.executable}\nfrom agroute.cli import main\nraise SystemExit(main())\n")
    (bin_dir / "agr").chmod(0o755)
    done = subprocess.run(
        ["/bin/bash", "-c", line.split(": ", 1)[1]], cwd=tmp_path, capture_output=True,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )
    assert done.returncode == 0, done.stderr
    monkeypatch.chdir(repo)
    assert json.loads(ok(capsys, "list", "--current-repo", "--state", "cancelled", "--json"))["routes"][0]["route_id"] == route


def test_a_hook_reads_a_payload_that_holds_the_raw_path(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / RAW)
    monkeypatch.chdir(repo)
    route = plan(capsys, tmp_path / "decision.json")
    shutil.rmtree(os.environ["AGROUTE_SPOOL_DIR"])  # the payload alone names the repository
    payload = b'{"conversationId": "s-1", "fullyIdle": true, "cwd": "' + os.fsencode(repo) + b'"}'
    done = subprocess.run(
        [sys.executable, "-c", "from agroute.cli import main; raise SystemExit(main())", "hook", "stop", "--host", "agy"],
        input=payload, cwd=tmp_path, capture_output=True,
    )
    assert done.returncode == 0, done.stderr
    assert route in json.loads(done.stdout)["reason"]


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
    cell = tui._compact_cell(tui._repository_label(row["repository"])).plain
    for text in (tui._detail_text(row), tui._modal_detail(row), cell):
        assert SHOWN in text
        text.encode("utf-8")


def test_a_config_name_that_starts_with_a_tilde_is_a_file_name(tmp_path, capsys, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    name = "~agroute-no-such-user"
    for argv in (["paths"], ["config", "set-plan", "codex", "auto"]):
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
