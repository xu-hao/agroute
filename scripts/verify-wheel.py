"""Check built artifacts at their packaging boundary, including the version source."""

import ast
from collections.abc import Mapping
import configparser
import contextlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile


def _zip_member_kind(member: zipfile.ZipInfo) -> str:
    file_type = stat.S_IFMT(member.external_attr >> 16)
    if file_type == stat.S_IFREG:
        return "file"
    if file_type == stat.S_IFDIR:
        return "dir"
    if file_type == stat.S_IFLNK:
        return "symlink"
    if file_type == stat.S_IFIFO:
        return "fifo"
    if file_type == stat.S_IFCHR:
        return "char device"
    if file_type == stat.S_IFBLK:
        return "block device"
    if file_type == stat.S_IFSOCK:
        return "socket"
    if file_type == 0:
        return "dir" if member.is_dir() else "file"
    return f"unknown type 0o{file_type:o}"


def _tar_member_kind(member: tarfile.TarInfo) -> str:
    if member.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
        return "file"
    if member.isdir():
        return "dir"
    if member.issym():
        return "symlink"
    if member.islnk():
        return "hardlink"
    if member.ischr():
        return "char device"
    if member.isblk():
        return "block device"
    if member.isfifo():
        return "fifo"
    return f"type {member.type!r}"


def check_modes(archive: Path, root: Path | None = None, *, platform: str | None = None) -> None:
    root = Path(__file__).resolve().parents[1] if root is None else root
    win32 = (sys.platform == "win32") if platform is None else (platform == "win32")
    version = read_checkout_version(root)
    dist_info_dir = f"agroute-{version}.dist-info"
    tracked: dict[str, tuple[str, str]] = {}
    tracked_dirs: set[str] = set()
    for line in subprocess.check_output(["git", "-C", str(root), "ls-files", "-s", "-z"]).split(b"\0"):
        if line:
            details, name = line.split(b"\t", 1)
            fields = details.split()
            path = name.decode()
            tracked[path] = (fields[0].decode(), fields[1].decode())
            parent = path
            while "/" in parent:
                parent = parent.rsplit("/", 1)[0]
                tracked_dirs.add(parent)

    def read_index_blob(blob_id: str) -> str:
        return subprocess.check_output(["git", "-C", str(root), "cat-file", "-p", blob_id]).decode("utf-8")

    problems = []

    def inspect(name: str, mode: int, kind: str, target: str | None = None) -> None:
        trimmed = name.rstrip("/")
        if not trimmed or name.startswith("/") or ".." in trimmed.split("/"):
            problems.append(f"{name} ({kind}, {mode:04o}; expected normalized relative path)")
            return

        if archive.suffix == ".whl":
            if trimmed == dist_info_dir:
                if kind != "dir" or mode != 0o755:
                    problems.append(f"{name} ({kind}, {mode:04o}; expected dir 0755)")
                return
            if trimmed.startswith(dist_info_dir + "/"):
                if kind == "dir":
                    if mode != 0o755:
                        problems.append(f"{name} ({kind}, {mode:04o}; expected dir 0755)")
                elif kind == "file":
                    if mode != 0o644:
                        problems.append(f"{name} ({kind}, {mode:04o}; expected file 0644)")
                else:
                    problems.append(f"{name} ({kind}, {mode:04o}; expected file 0644 or dir 0755)")
                return
            if trimmed == "agroute" or trimmed.startswith("agroute/"):
                source = "src/" + trimmed
            else:
                problems.append(f"{name} ({kind}, {mode:04o}; expected tracked package member or {dist_info_dir}/)")
                return
        else:
            if "/" not in trimmed:
                if kind != "dir" or mode != 0o755:
                    problems.append(f"{name} ({kind}, {mode:04o}; expected dir 0755)")
                return
            _, source = trimmed.split("/", 1)
            if source == "PKG-INFO":
                if kind != "file" or mode != 0o644:
                    problems.append(f"{name} ({kind}, {mode:04o}; expected file 0644)")
                return

        git_entry = tracked.get(source)
        if kind not in ("file", "dir", "symlink"):
            if git_entry is not None:
                expected = (
                    "symlink"
                    if git_entry[0] == "120000"
                    else f"file {0o755 if git_entry[0] == '100755' else 0o644:04o}"
                )
            elif source in tracked_dirs:
                expected = "dir 0755"
            else:
                expected = "tracked file"
            problems.append(f"{name} ({kind}, {mode:04o}; expected {expected})")
            return

        if kind == "dir":
            if git_entry is not None:
                expected = (
                    "symlink"
                    if git_entry[0] == "120000"
                    else f"file {0o755 if git_entry[0] == '100755' else 0o644:04o}"
                )
                problems.append(f"{name} (dir, {mode:04o}; expected {expected})")
                return
            if mode != 0o755:
                problems.append(f"{name} (dir, {mode:04o}; expected dir 0755)")
            if source not in tracked_dirs:
                problems.append(f"{name} (dir, {mode:04o}; expected tracked dir)")
            return

        if kind == "symlink":
            if git_entry is None:
                expected = "dir 0755" if source in tracked_dirs else "tracked file"
                problems.append(f"{name} (symlink, {mode:04o}; expected {expected})")
                return
            git_mode, blob_id = git_entry
            if git_mode != "120000":
                expected_mode = 0o755 if git_mode == "100755" else 0o644
                problems.append(f"{name} (symlink, {mode:04o}; expected file {expected_mode:04o})")
                return
            expected_target = read_index_blob(blob_id)
            if target != expected_target:
                problems.append(
                    f"{name} (symlink, {mode:04o}; expected symlink target {expected_target!r}, got {target!r})"
                )
            return

        if git_entry is None:
            if source in tracked_dirs:
                problems.append(f"{name} (file, {mode:04o}; expected dir 0755)")
                return
            if mode != 0o644:
                problems.append(f"{name} (file, {mode:04o}; expected file 0644)")
            problems.append(f"{name} (file, {mode:04o}; expected tracked file)")
            return

        git_mode, blob_id = git_entry
        if git_mode == "120000":
            expected_target = read_index_blob(blob_id)
            problems.append(f"{name} (file, {mode:04o}; expected symlink target {expected_target!r})")
            return
        if git_mode in ("100644", "100755"):
            expected_mode = 0o755 if git_mode == "100755" else 0o644
            if win32 and archive.suffix != ".whl" and git_mode == "100755":
                # Windows filesystems do not carry POSIX +x bits for shell/Python scripts,
                # so flit_core normalizes 100755 sdist entries to 0644 on native Windows.
                if mode not in (0o644, 0o755):
                    problems.append(f"{name} (file, {mode:04o}; expected file 0644 or 0755)")
                return
            if mode != expected_mode:
                problems.append(f"{name} (file, {mode:04o}; expected file {expected_mode:04o})")
            return
        problems.append(f"{name} (file, {mode:04o}; expected tracked git mode {git_mode})")

    if archive.suffix == ".whl":
        with zipfile.ZipFile(archive) as contents:
            for member in contents.infolist():
                mode = (member.external_attr >> 16) & 0o7777
                kind = _zip_member_kind(member)
                target = contents.read(member).decode("utf-8", errors="replace") if kind == "symlink" else None
                inspect(member.filename, mode, kind, target)
    else:
        with tarfile.open(archive) as contents:
            for member in contents:
                mode = member.mode & 0o7777
                kind = _tar_member_kind(member)
                target = member.linkname if member.issym() else None
                inspect(member.name, mode, kind, target)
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


def venv_paths(venv_dir: Path, *, platform: str | None = None) -> tuple[Path, Path, tuple[Path, ...]]:
    """Return ``(python_exe, agr_exe, forbidden_agroute_exes)`` for ``venv_dir``."""
    win32 = (sys.platform == "win32") if platform is None else (platform == "win32")
    if win32:
        scripts = venv_dir / "Scripts"
        return (
            scripts / "python.exe",
            scripts / "agr.exe",
            (scripts / "agroute.exe", scripts / "agroute"),
        )
    bindir = venv_dir / "bin"
    return (
        bindir / "python",
        bindir / "agr",
        (bindir / "agroute",),
    )


def isolated_environment(
    base_env: Mapping[str, str],
    config_home: Path,
    *,
    codex_home: Path,
    claude_home: Path,
    spool_dir: Path,
) -> dict[str, str]:
    """Build an environment isolated from real POSIX and Windows user directories."""
    environment = dict(base_env)
    for var in (
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "AGROUTE_STATE_DIR",
        "AGROUTE_USER_CONFIG",
        "AGROUTE_AGY_STATE_DIR",
        "AGROUTE_CODEX_STATE_DIR",
        "AGROUTE_RUNTIME_DIR",
        "CLAUDE_CODE_TMPDIR",
        "XDG_RUNTIME_DIR",
    ):
        environment.pop(var, None)

    user_home = config_home / "home"
    appdata = config_home / "appdata"
    local_appdata = config_home / "localappdata"
    temp_dir = config_home / "temp"
    for directory in (user_home, appdata, local_appdata, temp_dir):
        directory.mkdir(parents=True, exist_ok=True)

    # Approvals and user config stay inside config_home on both POSIX (XDG_CONFIG_HOME)
    # and native Windows (APPDATA / USERPROFILE), away from real user directories.
    environment["XDG_CONFIG_HOME"] = str(config_home)
    environment["XDG_DATA_HOME"] = str(local_appdata)
    environment["XDG_STATE_HOME"] = str(local_appdata)
    environment["HOME"] = str(user_home)
    environment["USERPROFILE"] = str(user_home)
    environment["APPDATA"] = str(appdata)
    environment["LOCALAPPDATA"] = str(local_appdata)
    environment["TEMP"] = str(temp_dir)
    environment["TMP"] = str(temp_dir)
    environment["CODEX_HOME"] = str(codex_home)
    environment["CLAUDE_CONFIG_DIR"] = str(claude_home)
    environment["AGROUTE_SPOOL_DIR"] = str(spool_dir)
    return environment


def write_dummy_provider(
    dummy_bin: Path,
    name: str,
    python: Path,
    message: str,
    *,
    platform: str | None = None,
) -> Path:
    """Create a local dummy provider CLI executable suitable for POSIX or native Windows."""
    win32 = (sys.platform == "win32") if platform is None else (platform == "win32")
    dummy_bin.mkdir(parents=True, exist_ok=True)
    if win32:
        worker_py = dummy_bin / f"{name}_worker.py"
        worker_py.write_text(f"print({message!r})\n", encoding="utf-8")
        shim = dummy_bin / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{python}" "{worker_py}" %*\r\n', encoding="utf-8")
        return shim
    dummy = dummy_bin / name
    dummy.write_text(f"#!{python}\nprint({message!r})\n", encoding="utf-8")
    dummy.chmod(0o755)
    return dummy


def resolve_command_argv(
    argv: list[str],
    command: Path,
    env_path: str,
    *,
    platform: str | None = None,
) -> list[str]:
    """Verify ``argv[0]`` resolves to ``command`` on ``env_path`` and return executable argv."""
    win32 = (sys.platform == "win32") if platform is None else (platform == "win32")
    assert argv and argv[0] == "agr", f"expected 'agr' entrypoint, got {argv!r}"
    located = shutil.which(argv[0], path=env_path)
    assert located is not None, f"could not locate {argv[0]!r} on PATH={env_path!r}"
    assert Path(located).resolve() == command.resolve(), f"expected {command}, resolved {located}"
    if win32:
        # Windows CreateProcessW searches the parent process PATH rather than child env["PATH"].
        return [str(command), *argv[1:]]
    return list(argv)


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
        metadata = archive.read(f"agroute-{expected}.dist-info/METADATA").decode("utf-8")
        assert f"Version: {expected}\n" in metadata
        assert "Classifier: Operating System :: POSIX :: Linux\n" in metadata
        assert "Classifier: Operating System :: Microsoft :: Windows\n" in metadata
        entrypoints = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        entrypoints.optionxform = str
        entrypoints.read_string(archive.read(f"agroute-{expected}.dist-info/entry_points.txt").decode("utf-8"))
        assert {group: dict(entrypoints[group]) for group in entrypoints.sections()} == {"console_scripts": {"agr": "agroute.cli:console_main"}}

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
    with (
        tempfile.TemporaryDirectory(prefix="agroute-wheel-") as directory,
        tempfile.TemporaryDirectory(prefix="agroute-wheel-config-") as config_home,
    ):
        root = Path(directory)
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
            ),
            encoding="utf-8",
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
            ),
            encoding="utf-8",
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
            ),
            encoding="utf-8",
        )
        environment = isolated_environment(
            os.environ,
            Path(config_home),
            codex_home=codex_home,
            claude_home=claude_home,
            spool_dir=spool_dir,
        )
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(root / "venv")], check=True)
        python, command, forbidden_commands = venv_paths(root / "venv")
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
            [str(python), "-c", code], cwd=root, env=environment, text=True, encoding="utf-8"
        ).strip()
        assert installed_version == expected

        assert command.is_file()
        for forbidden in forbidden_commands:
            assert not forbidden.exists()
        assert (
            subprocess.check_output(
                [str(command), "--version"], cwd=root, env=environment, text=True, encoding="utf-8"
            ).strip()
            == f"agr {expected}"
        )
        assert (
            subprocess.check_output(
                [str(python), "-m", "agroute", "--version"], cwd=root, env=environment, text=True, encoding="utf-8"
            ).strip()
            == f"agr {expected}"
        )

        paths = json.loads(
            subprocess.check_output(
                [str(command), "paths", "--no-user-config", "--json"],
                cwd=root,
                env=environment,
                text=True,
                encoding="utf-8",
            )
        )
        assert Path(paths["capture_root"]).resolve() == root.resolve()

        # Keep automatic quota refresh inside this owned fixture, including when an
        # installed provider CLI exists on the host. The marker files demonstrate that
        # the installed wheel really probed the missing AGY and Claude evidence.
        probe = root / "quota-probe.py"
        probe.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "Path(__file__).with_name('probe-' + sys.argv[1]).write_text('called', encoding='utf-8')\n"
            "print('5h limit: 10% used (resets 2099-01-01T00:00:00Z)')\n",
            encoding="utf-8",
        )
        (root / "agroute.toml").write_text(
            "\n".join(
                f"[agents.{agent}]\nusage_probe_cmd = "
                + json.dumps([str(python), str(probe), agent])
                for agent in ("agy", "claude", "codex")
            )
            + "\n",
            encoding="utf-8",
        )
        approved = json.loads(
            subprocess.check_output(
                [str(command), "config", "trust", "--no-user-config"],
                cwd=root,
                env=environment,
                text=True,
                encoding="utf-8",
            )
        )
        assert approved["status"] == "approved" and len(approved["settings"]) == 3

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
            + "\n",
            encoding="utf-8",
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
            encoding="utf-8",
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
                encoding="utf-8",
            )
        )
        models = [c["model"] for c in cands["candidates"]]
        assert "agy/gemini-2.5-pro" in models
        assert "claude/claude-sonnet-4-6" in models
        assert not any(m.startswith("codex/") for m in models)
        assert (root / "probe-agy").read_text(encoding="utf-8") == "called"
        assert (root / "probe-claude").read_text(encoding="utf-8") == "called"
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
            ),
            encoding="utf-8",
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
                encoding="utf-8",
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
            ),
            encoding="utf-8",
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
                encoding="utf-8",
            )
        )
        assert plan_cli["execution_mode"] == "cli"
        assert plan_cli["invocation"]["argv"][:2] == ["agr", "exec"]
        assert plan_cli["invocation"]["worker_argv"][:3] == ["claude", "-p", "--verbose"]
        assert plan_cli["invocation"]["argv"][-len(plan_cli["invocation"]["worker_argv"])-2:] == [
            plan_cli["route_id"], "--", *plan_cli["invocation"]["worker_argv"]
        ]
        dummy_bin = root / "dummy-bin"
        write_dummy_provider(dummy_bin, "claude", python, "wheel worker")
        environment["PATH"] = str(command.parent) + os.pathsep + str(dummy_bin) + os.pathsep + environment.get("PATH", "")
        exec_argv = resolve_command_argv(plan_cli["invocation"]["argv"], command, environment["PATH"])
        executed = subprocess.run(
            exec_argv,
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert executed.returncode == 0, executed.stderr
        assert executed.stdout.strip() == "wheel worker"
        from sqlite3 import connect
        with contextlib.closing(connect(Path(paths["state_root"]) / "routes.sqlite3")) as db:
            events = [json.loads(row[0]) for row in db.execute("SELECT payload FROM route_events")]
        assert any(e.get("route_id") == plan_cli["route_id"] and e.get("format") == "agroute-route-attach-v1" for e in events)
        assert any(e.get("route_id") == plan_cli["route_id"] and e.get("format") == "agroute-route-ended-v1" and e.get("reason") == "cli_exit" for e in events)

        listed = json.loads(
            subprocess.check_output(
                [str(command), "list", "--no-user-config", "--json"],
                cwd=root,
                env=environment,
                text=True,
                encoding="utf-8",
            )
        )
        assert len(listed["routes"]) == 2
        shown = json.loads(
            subprocess.check_output(
                [str(command), "show", plan_cli["route_id"], "--no-user-config", "--json"],
                cwd=root,
                env=environment,
                text=True,
                encoding="utf-8",
            )
        )
        assert shown["route_id"] == plan_cli["route_id"]
        assert shown["route_status"] == "done" and shown["outcome"] is None

    print(f"Verified agroute {expected} source distribution and clean installed wheel")


if __name__ == "__main__":
    main()
