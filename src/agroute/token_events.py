"""Project provider JSONL into counts. Never pass transcript text to SQLite."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re

from .usage import _parse_json_objects, _patch_windows, _quota_history_report
from .validation import parse_timestamp


@dataclass(frozen=True)
class Response:
    key: bytes
    at: float
    model: str | None
    speed: str | None
    service_tier: str | None
    counts: tuple[int, ...]
    inferred: bool = False
    total: tuple[int, ...] | None = None


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()


def label(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}", value):
        return value


def _count(row, key, default=None):
    if not isinstance(row, dict):
        raise ValueError(key)
    value = row.get(key)
    if value is None:
        value = default
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError(key)
    return value


def _claude(event, now, field, recover):
    message = event["message"]
    if message.get("type") == "error" or message.get("model") == "<synthetic>":
        return
    usage = message.get("usage")
    if usage is None:
        return
    identity = message.get("id") or event.get("requestId")
    if not isinstance(identity, str) or not identity:
        raise ValueError("no response identity")
    creation = usage.get("cache_creation")
    if creation is None:
        creation = {}
    short = recover(lambda: _count(creation, "ephemeral_5m_input_tokens", 0), 0)
    long = recover(lambda: _count(creation, "ephemeral_1h_input_tokens", 0), 0)
    total = recover(lambda: _count(usage, "cache_creation_input_tokens", short + long), short + long)
    if total < short + long:
        raise ValueError("cache creation")
    other = total - short - long
    return Response(
        digest(identity), _event_time(event, now).timestamp(), field("model", message),
        field("speed", usage, message, event),
        field("service_tier", usage, message, event),
        (_count(usage, "input_tokens"), _count(usage, "output_tokens"),
         _count(usage, "cache_read_input_tokens", 0), other, short, long),
    )


def _codex_counts(row):
    cached = _count(row, "cached_input_tokens", 0)
    fresh = _count(row, "input_tokens") - cached
    if fresh < 0:
        raise ValueError("cached input")
    return fresh, _count(row, "output_tokens"), cached


def _codex(payload, info, when, context, field, recover):
    total = info.get("total_token_usage")
    last = info.get("last_token_usage")
    current = recover(lambda: _codex_counts(total)) if total is not None else None
    explicit = recover(lambda: _codex_counts(last)) if last is not None else None
    if current is None and explicit is None:
        raise ValueError("missing counters")

    # Even a repeated snapshot can contain damaged service metadata.
    sources = [row for row in (info, payload, last, total, context) if isinstance(row, dict)]
    labels = [field(name, *sources) for name in ("model", "speed", "service_tier")]
    stamp = when.timestamp()
    key = digest(stamp, current or explicit)
    return Response(key, stamp, *labels, explicit or (), inferred=explicit is None, total=current)


_INVALID = (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError, RecursionError)


class AfterSweep(Exception):
    """The cursor must stop before this event until the clock catches up."""


def _event_time(event, now):
    when = parse_timestamp(event["timestamp"])
    if when.timestamp() < 600:
        raise ValueError("timestamp outside positive UTC slices")
    if when > now:
        # Local writers can append between sweep start and this read.
        if when > datetime.now(timezone.utc):
            raise ValueError("timestamp beyond read time")
        raise AfterSweep
    return when


def parse_line(config, agent, raw, context, now):
    """Return (response, quota report, unread). Independent evidence survives a bad sibling."""
    report = response = None
    unread = 0

    def recover(read, default=None):
        nonlocal unread
        try:
            return read()
        except ValueError:
            unread = 1
            return default

    def field(name, *sources):
        nonlocal unread
        for source in sources:
            value = source.get(name)
            if value is not None:
                parsed = label(value)
                if parsed is None:
                    # Retain valid counts, but never substitute a default for damaged evidence.
                    unread = 1
                return parsed

    def limits_from(source):
        nonlocal unread
        limits = source.get("rate_limits")
        if limits is None:
            return
        if not isinstance(limits, dict):
            unread = 1
            return
        # Null slots are valid in Codex reports. Drop damaged containers
        # independently so another slot or counter can still be read.
        for slot in ("primary", "secondary", "session_5h", "weekly_7d", "tiers"):
            if limits.get(slot) is not None and not isinstance(limits[slot], dict):
                unread = 1
                del limits[slot]
        tiers = limits.get("tiers")
        if isinstance(tiers, dict):
            for key in list(tiers):
                if not isinstance(tiers[key], dict):
                    unread = 1
                    del tiers[key]
        return limits

    try:
        event = json.loads(raw.decode("utf-8"))
        if agent == "claude":
            if event.get("type") == "assistant":
                response = _claude(event, now, field, recover)
        else:
            is_context = event.get("type") in ("turn_context", "session_meta")
            payload = event.get("payload", None if is_context else {})
            valid_payload = isinstance(payload, dict)
            if not valid_payload:
                unread = 1
                payload = {}
            info = payload.get("info")
            if info is not None and not isinstance(info, dict):
                unread = 1
                info = None
            tokens = not is_context and payload.get("type") == "token_count" and info is not None
            limits = limits_from(event)
            payload_limits = limits_from(payload)
            info_limits = limits_from(info) if info is not None else None
            has_limits = limits or payload_limits or info_limits
            if tokens or (is_context and "timestamp" in event) or (has_limits and not is_context):
                when = _event_time(event, now)
            if is_context and valid_payload:
                for name in ("model", "speed", "service_tier"):
                    value = field(name, payload)
                    if event["type"] == "session_meta":
                        context["session_" + name] = value
                    context[name] = value if name in payload else context.get("session_" + name)
            if has_limits:
                try:
                    # Share discovery's clock and pool rules, without sending transcript
                    # content through parsers for other kinds of usage evidence.
                    quota = {"timestamp": event["timestamp"], "rate_limits": limits,
                             "payload": {"rate_limits": payload_limits, "info": {"rate_limits": info_limits}}}
                    patch = {}
                    if _parse_json_objects([quota], patch):
                        windows = dict(_patch_windows(patch))
                        report = _quota_history_report(config, "codex", patch, patch, windows,
                                                       "transcript", now)
                except _INVALID:
                    report = None
                    unread = 1
            if tokens:
                response = _codex(payload, info, when, context, field, recover)
    except _INVALID:
        unread = 1
    return response, report, unread
