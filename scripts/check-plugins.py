"""Explicit read-only plugin packaging and native CLI validation; no installs or agent calls."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

_SHELL_METACHARS = ("&&", "||", ";", "|", "$", "`", ">", "<", "\n", "\r")
_EXPECTED_CLAUDE_HOOK_EVENTS = (
    "SessionStart",
    "PostToolUse",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "SessionEnd",
)
_EXPECTED_AGY_HOOK_EVENTS = ("PostToolUse", "Stop")
_EXPECTED_SKILL_REFERENCES = ("hosts.md", "workflow.md", "usage.md")


def read_checkout_version(root: Path = ROOT) -> str:
    """Read ``__version__`` directly from ``src/agroute/__init__.py``."""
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


def _validate_hook_command(command: object, *, label: str) -> None:
    assert isinstance(command, str) and command.startswith("agr hook "), (
        f"{label}: hook command must start with 'agr hook ', got {command!r}"
    )
    for token in _SHELL_METACHARS:
        assert token not in command, (
            f"{label}: hook command must be bare portable argv without shell syntax {token!r}: {command!r}"
        )


def _validate_hook_entry(entry: object, *, label: str) -> None:
    assert isinstance(entry, dict), f"{label}: expected object"
    assert entry.get("type") == "command", f"{label}: expected type='command'"
    timeout = entry.get("timeout")
    assert isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0, (
        f"{label}: expected positive timeout"
    )
    _validate_hook_command(entry.get("command"), label=label)


def _validate_hook_groups(groups: object, *, label: str) -> int:
    assert isinstance(groups, list) and groups, f"{label}: expected non-empty hook group list"
    count = 0
    for idx, group in enumerate(groups):
        assert isinstance(group, dict), f"{label}[{idx}]: expected object"
        if "hooks" in group:
            entries = group.get("hooks")
            assert isinstance(entries, list) and entries, f"{label}[{idx}].hooks: expected non-empty list"
            for hidx, entry in enumerate(entries):
                _validate_hook_entry(entry, label=f"{label}[{idx}].hooks[{hidx}]")
                count += 1
        else:
            _validate_hook_entry(group, label=f"{label}[{idx}]")
            count += 1
    return count


def validate_offline(root: Path = ROOT) -> dict[str, object]:
    """Validate all plugin manifests, marketplaces, skills, snippet, and hook files offline."""
    expected_version = read_checkout_version(root)

    for rel in ("plugin.json", ".claude-plugin/plugin.json", ".antigravity-plugin/plugin.json"):
        path = root / rel
        assert path.is_file(), f"missing plugin manifest: {rel}"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(manifest, dict), f"{rel}: expected JSON object"
        assert manifest.get("name") == "agroute", f"{rel}: expected name='agroute', got {manifest.get('name')!r}"
        assert manifest.get("version") == expected_version, (
            f"{rel}: expected version={expected_version!r}, got {manifest.get('version')!r}"
        )
        assert isinstance(manifest.get("description"), str) and manifest["description"].strip(), (
            f"{rel}: description must be non-empty"
        )
        assert manifest.get("repository") == "https://github.com/xu-hao/agroute", (
            f"{rel}: unexpected repository {manifest.get('repository')!r}"
        )

    for rel in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json"):
        path = root / rel
        assert path.is_file(), f"missing marketplace manifest: {rel}"
        marketplace = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(marketplace, dict), f"{rel}: expected JSON object"
        assert marketplace.get("name") == "agroute", f"{rel}: expected name='agroute'"
        plugins = marketplace.get("plugins")
        assert isinstance(plugins, list) and [p.get("name") for p in plugins if isinstance(p, dict)] == ["agroute"], (
            f"{rel}: expected single plugin named 'agroute'"
        )
        source = plugins[0].get("source")
        assert source == "./" or (isinstance(source, dict) and source.get("source") == "local" and source.get("path") == "./"), (
            f"{rel}: expected local root source './', got {source!r}"
        )

    skill_md = root / "skills" / "agroute" / "SKILL.md"
    assert skill_md.is_file(), "missing skills/agroute/SKILL.md"
    skill_text = skill_md.read_text(encoding="utf-8")
    assert skill_text.startswith("---\n") and "name: agroute" in skill_text[:400], (
        "skills/agroute/SKILL.md missing expected frontmatter 'name: agroute'"
    )
    for ref in _EXPECTED_SKILL_REFERENCES:
        ref_path = root / "skills" / "agroute" / "references" / ref
        assert ref_path.is_file() and ref_path.read_text(encoding="utf-8").strip(), (
            f"missing or empty skill reference: skills/agroute/references/{ref}"
        )

    snippet_path = root / "AGENTS.snippet.md"
    assert snippet_path.is_file() and snippet_path.read_text(encoding="utf-8").strip(), (
        "missing or empty AGENTS.snippet.md"
    )

    agy_hooks = json.loads((root / "hooks.json").read_text(encoding="utf-8"))
    lifecycle = agy_hooks.get("agroute-lifecycle")
    assert isinstance(lifecycle, dict), "hooks.json: expected 'agroute-lifecycle' object"
    agy_hook_count = 0
    for event in _EXPECTED_AGY_HOOK_EVENTS:
        assert event in lifecycle, f"hooks.json: missing event {event!r}"
        agy_hook_count += _validate_hook_groups(lifecycle[event], label=f"hooks.json:{event}")

    claude_hooks = json.loads((root / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    hook_map = claude_hooks.get("hooks")
    assert isinstance(hook_map, dict), "hooks/hooks.json: expected 'hooks' object"
    claude_hook_count = 0
    for event in _EXPECTED_CLAUDE_HOOK_EVENTS:
        assert event in hook_map, f"hooks/hooks.json: missing event {event!r}"
        claude_hook_count += _validate_hook_groups(hook_map[event], label=f"hooks/hooks.json:{event}")

    # Verify the exact Antigravity host payload copies cleanly across platforms.
    with tempfile.TemporaryDirectory(prefix="agroute-plugin-payload-") as directory:
        payload = Path(directory)
        shutil.copytree(root / ".antigravity-plugin", payload / ".antigravity-plugin")
        shutil.copytree(root / "skills", payload / "skills")
        shutil.copy(root / "AGENTS.snippet.md", payload / "AGENTS.snippet.md")
        shutil.copy(root / "hooks.json", payload / "hooks.json")
        assert (payload / ".antigravity-plugin" / "plugin.json").is_file()
        assert (payload / "skills" / "agroute" / "SKILL.md").is_file()
        assert (payload / "AGENTS.snippet.md").read_bytes() == snippet_path.read_bytes()
        assert (payload / "hooks.json").is_file()

    return {
        "version": expected_version,
        "agy_hooks": agy_hook_count,
        "claude_hooks": claude_hook_count,
    }


def build_native_command(
    command: tuple[str, ...],
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str] | str, str | None]:
    """Resolve a native validator CLI command portably on POSIX and Windows."""
    win32 = (sys.platform == "win32") if platform is None else (platform == "win32")
    source_env = os.environ if env is None else env
    path_env = source_env.get("PATH")
    executable = command[0]
    if win32:
        pathext = source_env.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        resolved = None
        if path_env:
            exts = [ext.strip() for ext in pathext.split(";") if ext.strip()]
            for directory in path_env.split(os.pathsep):
                if not directory:
                    continue
                dir_path = Path(directory)
                if not dir_path.is_dir():
                    continue
                try:
                    by_lower = {entry.name.lower(): entry for entry in dir_path.iterdir() if entry.is_file()}
                except OSError:
                    continue
                if Path(executable).suffix:
                    match = by_lower.get(executable.lower())
                    if match is not None:
                        resolved = str(match)
                        break
                else:
                    for ext in exts:
                        match = by_lower.get(f"{executable}{ext}".lower())
                        if match is not None:
                            resolved = str(match)
                            break
                    if resolved:
                        break
        if resolved is None:
            resolved = shutil.which(executable, path=path_env)
        if resolved is None:
            raise FileNotFoundError(
                f"Required native plugin validator {executable!r} was not found on PATH. "
                "Install it or pass --offline for manifest and packaging validation."
            )
        suffix = Path(resolved).suffix.lower()
        if suffix in (".cmd", ".bat"):
            comspec = source_env.get("COMSPEC", "cmd.exe")
            inner = subprocess.list2cmdline([resolved, *command[1:]])
            return f'"{comspec}" /d /v:off /s /c "{inner}"', comspec
        return [resolved, *command[1:]], resolved

    resolved = shutil.which(executable, path=path_env)
    if resolved is None:
        raise FileNotFoundError(
            f"Required native plugin validator {executable!r} was not found on PATH. "
            "Install it or pass --offline for manifest and packaging validation."
        )
    return [resolved, *command[1:]], None


def run_native_validation(
    root: Path = ROOT,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Run read-only native ``claude`` and ``agy`` plugin validators without installs."""
    run_env = dict(os.environ if env is None else env)

    def run(*command: str) -> str:
        print("$ " + " ".join(map(str, command)), flush=True)
        args, executable = build_native_command(command, platform=platform, env=run_env)
        result = subprocess.run(
            args,
            executable=executable,
            cwd=root,
            env=run_env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=60,
        )
        print(result.stdout, flush=True)
        if result.stderr:
            print(result.stderr, flush=True)
        result.check_returncode()
        return result.stdout

    run("claude", "plugin", "validate", str(root), "--strict")
    checkout = json.loads(run("agy", "plugin", "validate", str(root), "--json"))
    assert not any(finding["severity"] == "error" for finding in checkout["findings"])
    assert checkout["components"]["skills"] == 1
    assert checkout["components"]["hooks"] == 1

    # The multiprovider checkout intentionally contains contributor AGENTS.md and a
    # portable manifest that Agy ignores. Validate its exact host payload strictly too.
    with tempfile.TemporaryDirectory(prefix="agroute-native-plugin-") as directory:
        payload = Path(directory)
        shutil.copytree(root / ".antigravity-plugin", payload / ".antigravity-plugin")
        shutil.copytree(root / "skills", payload / "skills")
        shutil.copy(root / "AGENTS.snippet.md", payload / "AGENTS.snippet.md")
        shutil.copy(root / "hooks.json", payload / "hooks.json")
        strict = json.loads(run("agy", "plugin", "validate", str(payload), "--strict", "--json"))
        assert strict["components"]["skills"] == 1
        assert strict["components"]["hooks"] == 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate agroute plugin manifests, hooks, and skills.")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Validate plugin manifests, marketplaces, skills, and hooks without invoking host CLIs.",
    )
    args = parser.parse_args(argv)

    summary = validate_offline(ROOT)
    if args.offline:
        print(
            f"Verified agroute {summary['version']} plugin manifests, marketplaces, skills, and "
            f"{summary['agy_hooks']}+{summary['claude_hooks']} portable hooks offline; no installs"
        )
        return 0

    run_native_validation(ROOT)
    print("Verified Claude native manifests and Antigravity checkout/exact host payload; no installs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
