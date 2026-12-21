"""Check built artifacts at their packaging boundary, including the version source."""

import ast
import configparser
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import zipfile


def check_modes(archive: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    tracked = {}
    for line in subprocess.check_output(["git", "-C", str(root), "ls-files", "-s", "-z"]).split(b"\0"):
        if line:
            details, name = line.split(b"\t", 1)
            tracked[name.decode()] = details.split()[0].decode()
    problems = []
    def inspect(name, mode, kind, target=None):
        source = name
        if archive.suffix != ".whl":
            source = name.split("/", 1)[1] if "/" in name else ""
        elif source.startswith("agroute/"):
            source = "src/" + source
        if not source:
            return
        generated = source == "PKG-INFO" or ".dist-info/" in source
        package_file = archive.suffix == ".whl" and source.startswith("src/agroute/")
        git_mode = tracked.get(source)
        if kind == "symlink":
            expected_target = (subprocess.check_output(["git", "-C", str(root), "show", f"HEAD:{source}"]).decode() if git_mode == "120000" else None)
            if target != expected_target:
                problems.append(f"{name} ({mode:04o}; expected tracked symlink target {expected_target})")
            return
        expected = 0o755 if kind == "dir" or git_mode == "100755" else 0o644
        if mode != expected:
            problems.append(f"{name} ({mode:04o}; expected {expected:04o})")
        if archive.suffix != ".whl" or package_file:
            is_tracked = source in tracked or (kind == "dir" and any(path.startswith(source.rstrip("/") + "/") for path in tracked))
            if not is_tracked and not generated:
                problems.append(f"{name} ({mode:04o}; expected tracked file)")
    if archive.suffix == ".whl":
        with zipfile.ZipFile(archive) as contents:
            for member in contents.infolist():
                mode = (member.external_attr >> 16) & 0o7777
                inspect(member.filename, mode, "dir" if member.is_dir() else "file")
    else:
        with tarfile.open(archive) as contents:
            for member in contents:
                mode = member.mode & 0o7777
                kind = "symlink" if member.issym() else "dir" if member.isdir() else "file"
                inspect(member.name, mode, kind, member.linkname if member.issym() else None)
    assert not problems, f"Files in {archive.name} with invalid modes or contents: {', '.join(problems)}"

def read_checkout_version(root: Path = Path(".")) -> str:
    """Read ``__version__`` directly from ``src/agroute/__init__.py`` in the checkout."""
    tree = ast.parse((root / "src" / "agroute" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) and node.value.value.strip():
                        return node.value.value.strip()
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "__version__":
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) and node.value.value.strip():
                return node.value.value.strip()
    raise RuntimeError("Could not find string __version__ in src/agroute/__init__.py")


def main() -> None:
    expected = read_checkout_version()
    wheel = Path("dist") / f"agroute-{expected}-py3-none-any.whl"
    check_modes(wheel)
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert "agroute/data/default_config.toml" in names
        assert "agroute/py.typed" in names
        assert not any(name.startswith("agroute/skills/") for name in names)
        assert not any("migrate" in name for name in names)
        metadata = archive.read(f"agroute-{expected}.dist-info/METADATA").decode()
        assert f"Version: {expected}\n" in metadata
        entrypoints = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        entrypoints.optionxform = str
        entrypoints.read_string(archive.read(f"agroute-{expected}.dist-info/entry_points.txt").decode())
        assert {group: dict(entrypoints[group]) for group in entrypoints.sections()} == {"console_scripts": {"agr": "agroute.cli:main"}}

    sdist = Path("dist") / f"agroute-{expected}.tar.gz"
    check_modes(sdist)
    with tarfile.open(sdist) as archive:
        sdist_names = archive.getnames()
        assert f"agroute-{expected}/tests/conftest.py" in sdist_names
        assert f"agroute-{expected}/scripts/migrate-routes.py" in sdist_names
        snippet = archive.extractfile(f"agroute-{expected}/AGENTS.snippet.md")
        assert snippet.read() == Path("AGENTS.snippet.md").read_bytes()
        for name in ("SKILL.md", "references/hosts.md", "references/workflow.md", "references/usage.md"):
            assert f"agroute-{expected}/skills/agroute/{name}" in sdist_names
        for name in ("hooks.json", "hooks/hooks.json"):
            assert f"agroute-{expected}/{name}" in sdist_names
        for name in ("plugin.json", ".claude-plugin/plugin.json", ".antigravity-plugin/plugin.json"):
            manifest = json.load(archive.extractfile(f"agroute-{expected}/{name}"))
            assert manifest["name"] == "agroute" and manifest["version"] == expected
        for name in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json"):
            marketplace = json.load(archive.extractfile(f"agroute-{expected}/{name}"))
            assert marketplace["name"] == "agroute"
            assert [plugin["name"] for plugin in marketplace["plugins"]] == ["agroute"]

    # Exercise an installed wheel outside the source checkout. No editable install or
    # inherited PYTHONPATH can supply its resources or entry point.
    with tempfile.TemporaryDirectory(prefix="agroute-wheel-") as directory:
        root = Path(directory)
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        environment.pop("AGROUTE_STATE_DIR", None)
        environment.pop("AGROUTE_USER_CONFIG", None)
        codex_home = root / "codex-home"
        codex_home.mkdir()
        (codex_home / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-5.4",
                            "visibility": "list",
                            "priority": 1,
                            "default_reasoning_level": "medium",
                            "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                        }
                    ]
                }
            )
        )
        claude_home = root / "claude-home"
        (claude_home / "cache" / "model-catalog").mkdir(parents=True)
        (claude_home / "cache" / "model-catalog" / "catalog.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "catalog": {
                        "config": {
                            "models": [
                                {
                                    "id": "claude-sonnet-4-6",
                                    "short_name": "Sonnet",
                                    "section": "main",
                                    "quick_select": True,
                                    "runtime": {
                                        "effort_levels": ["medium", "high"],
                                        "default_effort": "medium",
                                    },
                                }
                            ]
                        }
                    },
                }
            )
        )
        spool_dir = root / "agroute-spool"
        spool_dir.mkdir()
        (spool_dir / "agy_models_cache.json").write_text(
            json.dumps(
                {
                    "format": "agroute-agy-models-cache-v1",
                    "fetched_at": 9999999999.0,
                    "candidates": [
                        {"model": "gemini-2.5-pro", "effort": "high", "tier": "pro"},
                    ],
                }
            )
        )
        environment["CODEX_HOME"] = str(codex_home)
        environment["CLAUDE_CONFIG_DIR"] = str(claude_home)
        environment["AGROUTE_SPOOL_DIR"] = str(spool_dir)
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(root / "venv")], check=True)
        python = root / "venv/bin/python"
        subprocess.run(
            [str(python), "-m", "pip", "install", "--quiet", "--no-deps", str(wheel.resolve())],
            cwd=root,
            env=environment,
            check=True,
        )
        code = (
            "from importlib.resources import files; import agroute; "
            "assert files('agroute').joinpath('data/default_config.toml').is_file(); "
            "print(agroute.__version__)"
        )
        installed_version = subprocess.check_output(
            [str(python), "-c", code], cwd=root, env=environment, text=True
        ).strip()
        assert installed_version == expected

        command = root / "venv/bin/agr"
        assert command.is_file()
        assert not (root / "venv/bin/agroute").exists()
        assert (
            subprocess.check_output(
                [str(command), "--version"], cwd=root, env=environment, text=True
            ).strip()
            == f"agr {expected}"
        )
        assert (
            subprocess.check_output(
                [str(python), "-m", "agroute", "--version"], cwd=root, env=environment, text=True
            ).strip()
            == f"agr {expected}"
        )

        paths = json.loads(
            subprocess.check_output(
                [str(command), "paths", "--no-user-config", "--json"],
                cwd=root,
                env=environment,
                text=True,
            )
        )
        assert Path(paths["capture_root"]) == root.resolve()

        # Keep automatic quota refresh inside this owned fixture, including when an
        # installed provider CLI exists on the host. The marker files demonstrate that
        # the installed wheel really probed the missing AGY and Claude evidence.
        probe = root / "quota-probe.py"
        probe.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "Path(__file__).with_name('probe-' + sys.argv[1]).write_text('called')\n"
            "print('5h limit: 10% used (resets 2099-01-01T00:00:00Z)')\n"
        )
        (root / "agroute.toml").write_text(
            "\n".join(
                f"[agents.{agent}]\nusage_probe_cmd = "
                + json.dumps([str(python), str(probe), agent])
                for agent in ("agy", "claude", "codex")
            )
            + "\n"
        )

        # Ingest Codex rate_limits JSONL and verify candidate filtering + plan resolution
        codex_event = root / "codex.jsonl"
        codex_event.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "primary": {
                                "used_percent": 95.0,
                                "window_minutes": 300,
                                "resets_at": "2099-01-01T00:00:00Z",
                            }
                        },
                    },
                }
            )
            + "\n"
        )
        subprocess.check_output(
            [
                str(command),
                "usage",
                "ingest",
                "--agent",
                "codex",
                "--file",
                str(codex_event),
                "--no-user-config",
                "--json",
            ],
            cwd=root,
            env=environment,
            text=True,
        )

        candidates_file = root / "candidates.json"
        cands = json.loads(
            subprocess.check_output(
                [
                    str(command),
                    "candidates",
                    "--host",
                    "agy",
                    "--output",
                    str(candidates_file),
                    "--no-user-config",
                    "--json",
                ],
                cwd=root,
                env=environment,
                text=True,
            )
        )
        models = [c["model"] for c in cands["candidates"]]
        assert "agy/gemini-2.5-pro" in models
        assert "claude/claude-sonnet-4-6" in models
        assert not any(m.startswith("codex/") for m in models)
        assert (root / "probe-agy").read_text() == "called"
        assert (root / "probe-claude").read_text() == "called"
        assert not (root / "probe-codex").exists()  # Fresh, exhausted evidence is reused.

        # Resolve both a native swarm plan (agy/gemini-2.5-pro) and a cross-agent CLI plan
        # (claude/claude-sonnet-4-6)
        decision_native = root / "decision-native.json"
        decision_native.write_text(
            json.dumps(
                {
                    "decision_id": "dec-wheel-1",
                    "chosen": {"model": "agy/gemini-2.5-pro", "effort": "high"},
                    "cap_met": True,
                    "needs_review": False,
                }
            )
        )
        plan_native = json.loads(
            subprocess.check_output(
                [
                    str(command),
                    "plan",
                    "--host",
                    "agy",
                    "--decision",
                    str(decision_native),
                    "--prompt",
                    "verify wheel",
                    "--no-user-config",
                    "--json",
                ],
                cwd=root,
                env=environment,
                text=True,
            )
        )
        assert plan_native["execution_mode"] == "native"
        assert plan_native["invocation"]["tool_name"] == "swarm"
        assert plan_native["invocation"]["parameters"]["action"] == "add"
        assert plan_native["invocation"]["parameters"]["model"] == "gemini-2.5-pro"
        native_route_id = plan_native["route_id"]
        assert plan_native["invocation"]["parameters"]["brief"] == (
            f"verify wheel\n\nagroute-route: {native_route_id}"
        )
        assert plan_native["invocation"]["parameters"]["name"] == native_route_id
        assert plan_native["invocation"]["route_token"] == f"agroute-route: {native_route_id}"

        decision_cli = root / "decision-cli.json"
        decision_cli.write_text(
            json.dumps(
                {
                    "decision_id": "dec-wheel-2",
                    "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"},
                    "cap_met": True,
                    "needs_review": False,
                }
            )
        )
        plan_cli = json.loads(
            subprocess.check_output(
                [
                    str(command),
                    "plan",
                    "--host",
                    "agy",
                    "--decision",
                    str(decision_cli),
                    "--prompt",
                    "verify cli",
                    "--no-user-config",
                    "--json",
                ],
                cwd=root,
                env=environment,
                text=True,
            )
        )
        assert plan_cli["execution_mode"] == "cli"
        assert plan_cli["invocation"]["argv"][:2] == ["agr", "exec"]
        assert plan_cli["invocation"]["worker_argv"][:3] == ["claude", "-p", "--verbose"]
        assert plan_cli["invocation"]["argv"][-len(plan_cli["invocation"]["worker_argv"])-2:] == [
            plan_cli["route_id"], "--", *plan_cli["invocation"]["worker_argv"]
        ]
        dummy_bin = root / "dummy-bin"
        dummy_bin.mkdir()
        dummy = dummy_bin / "claude"
        dummy.write_text(f"#!{python}\nprint('wheel worker')\n", encoding="utf-8")
        dummy.chmod(0o755)
        environment["PATH"] = str(command.parent) + os.pathsep + str(dummy_bin) + os.pathsep + environment.get("PATH", "")
        executed = subprocess.run(
            plan_cli["invocation"]["argv"],
            cwd=root, env=environment, capture_output=True, text=True,
        )
        assert executed.returncode == 0, executed.stderr
        assert executed.stdout.strip() == "wheel worker"
        from sqlite3 import connect
        with connect(paths["state_root"] + "/routes.sqlite3") as db:
            events = [json.loads(row[0]) for row in db.execute("SELECT payload FROM route_events")]
        assert any(e.get("route_id") == plan_cli["route_id"] and e.get("format") == "agroute-route-attach-v1" for e in events)
        assert any(e.get("route_id") == plan_cli["route_id"] and e.get("format") == "agroute-route-ended-v1" and e.get("reason") == "cli_exit" for e in events)

        listed = json.loads(
            subprocess.check_output(
                [str(command), "list", "--no-user-config", "--json"],
                cwd=root,
                env=environment,
                text=True,
            )
        )
        assert len(listed["routes"]) == 2
        shown = json.loads(
            subprocess.check_output(
                [str(command), "show", plan_cli["route_id"], "--no-user-config", "--json"],
                cwd=root,
                env=environment,
                text=True,
            )
        )
        assert shown["route_id"] == plan_cli["route_id"]
        assert shown["route_status"] == "done" and shown["outcome"] is None

    print(f"Verified agroute {expected} source distribution and clean installed wheel")


if __name__ == "__main__":
    main()
