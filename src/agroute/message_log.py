"""Read only the selected worker's already recorded message stream."""

from __future__ import annotations

import json
from pathlib import Path
import re

from .exec_channel import load_channel_meta
from .native_agy import default_state_dir, valid_conversation_id
from .native_claude import default_projects_dir
from .native_codex import CodexNativeTracker, default_state_dir as default_codex_state_dir

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MAX_BYTES = 4 * 1024 * 1024
_MAX_MESSAGES = 1000
MISSING = "No transcript available for this worker."


def _source(row: dict) -> tuple[Path | None, str]:
    host = row.get("target_agent") or row.get("host")
    route_id = row.get("route_id")
    if row.get("execution_mode") == "cli" and row.get("state_root") and isinstance(route_id, str):
        meta = load_channel_meta(Path(row["state_root"]), route_id)
        session = meta.get("session_id") if isinstance(meta, dict) else None
        if isinstance(session, str) and _SAFE_ID.fullmatch(session):
            transcript = _session_transcript(str(host), session)
            if transcript is not None:
                return transcript
        output = meta.get("output_file") if isinstance(meta, dict) else None
        if isinstance(output, str) and output:
            return Path(output), str(host)
        return None, str(host)
    agent_id = row.get("agent_id") or row.get("subagent_id")
    if not isinstance(agent_id, str) or not _SAFE_ID.fullmatch(agent_id):
        return None, str(host)
    if host == "agy" and valid_conversation_id(agent_id):
        return default_state_dir() / "brain" / agent_id / ".system_generated" / "logs" / "transcript.jsonl", "agy-native"
    if host == "claude":
        owner = row.get("owner_session_id")
        if owner is None and isinstance(row.get("owner_session"), dict):
            owner = row["owner_session"].get("session_id")
        if not isinstance(owner, str) or not _SAFE_ID.fullmatch(owner):
            return None, "claude-native"
        # Claude's project directory is a runtime encoding of the cwd. The
        # session and worker filenames are exact; ambiguity is treated as missing.
        matches = list(default_projects_dir().glob(f"*/{owner}/subagents/agent-{agent_id}.jsonl"))
        return (matches[0] if len(matches) == 1 else None), "claude-native"
    if host == "codex":
        return _session_transcript("codex", agent_id) or (None, "codex-native")
    return None, str(host)


def _session_transcript(host: str, session: str) -> tuple[Path, str] | None:
    if host == "codex":
        codex_root = default_codex_state_dir()
        matches = [
            path
            for subdir in ("sessions", "archived_sessions")
            for path in (codex_root / subdir).glob(f"**/rollout-*-{session}.jsonl")
        ]
        if not matches:
            rollout = CodexNativeTracker(codex_root).rollout_path(session)
            if rollout is not None:
                matches = [rollout]
        source = "codex-native"
    elif host == "claude":
        matches = list(default_projects_dir().glob(f"*/{session}.jsonl"))
        source = "claude-native"
    elif host == "agy" and valid_conversation_id(session):
        matches = [default_state_dir() / "brain" / session / ".system_generated" / "logs" / "transcript.jsonl"]
        source = "agy-native"
    else:
        return None
    return (matches[0], source) if len(matches) == 1 and matches[0].is_file() and not matches[0].is_symlink() else None


def _content(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _content(value.get("text") or value.get("content") or value.get("response"))
    if isinstance(value, list):
        return "\n".join(filter(None, (_content(part) for part in value)))
    return ""


def _message(record: dict, source: str) -> tuple[str, str, str | None] | None:
    kind = record.get("type")
    stamp = record.get("timestamp") or record.get("time")
    role = ""
    body = ""
    if source == "agy-native":
        role = {"MODEL": "assistant", "USER": "user", "SYSTEM": "system"}.get(record.get("source"), "")
        if kind in ("PLANNER_RESPONSE", "USER_MESSAGE", "SYSTEM_MESSAGE"):
            body = _content(record.get("content"))
        stamp = stamp or record.get("created_at")
    elif source in ("claude", "claude-native"):
        if kind in ("assistant", "user"):
            role = kind
            body = _content((record.get("message") or {}).get("content")) if isinstance(record.get("message"), dict) else ""
    elif source in ("codex", "codex-native"):
        item = record.get("item") or record.get("payload") or {}
        if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            role, body = "assistant", _content(item.get("text"))
        elif kind == "response_item" and isinstance(item, dict) and item.get("type") == "message":
            role = str(item.get("role") or "")
            body = _content(item.get("content"))
        elif kind == "event_msg" and isinstance(item, dict) and item.get("type") == "agent_message":
            role, body = "assistant", _content(item.get("message"))
    elif source == "agy":
        if record.get("event") == "result":
            role, body = "assistant", _content(record.get("result"))
        elif record.get("event") == "user":
            role, body = "user", _content(record.get("content"))
    if role not in ("assistant", "user", "system") or not body.strip():
        return None
    return role, body.strip(), str(stamp) if stamp else None


def read_agent_messages(row: dict) -> str:
    """Return a bounded, readable tail; never substitute the owning conversation."""
    path, source = _source(row)
    if path is None:
        return MISSING
    try:
        if path.is_symlink() or not path.is_file():
            return MISSING
        size = path.stat().st_size
        with path.open("rb") as handle:
            start = max(0, size - _MAX_BYTES)
            handle.seek(start)
            if start:
                handle.readline()  # skip a partial JSONL record
            data = handle.read(_MAX_BYTES)
    except OSError:
        return MISSING
    lines = data.splitlines()
    if data and not data.endswith(b"\n"):
        lines = lines[:-1]  # an in-flight record is not complete yet
    messages = []
    for raw in lines:
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict):
            message = _message(record, source)
            if message is not None:
                messages.append(message)
    if not messages:
        return "Transcript found, but it contains no readable messages yet."
    prefix = "Earlier transcript content omitted.\n\n" if start or len(messages) > _MAX_MESSAGES else ""
    return prefix + "\n\n".join(
        f"{f'[{stamp}] ' if stamp else ''}{role.upper()}\n{body}"
        for role, body, stamp in messages[-_MAX_MESSAGES:]
    )
