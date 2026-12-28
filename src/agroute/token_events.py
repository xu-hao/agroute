"""Project provider JSONL into counts. Never pass transcript text to SQLite."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re

from .usage import _apply_rate_limits_dict, _patch_windows, _quota_history_report
from .validation import format_timestamp, parse_timestamp


@dataclass(frozen=True)
class Response:
    key: bytes
    at: float
    model: str | None
    speed: str | None
    service_tier: str | None
    counts: tuple[int, ...]
    inferred: bool = False


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()


def label(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}", value):
        return value


def _count(row, key, default=None):
    value = row.get(key, default)
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError(key)
    return value


def _claude(event, now):
    message = event["message"]
    if message.get("type") == "error" or message.get("model") == "<synthetic>":
        return
    usage = message.get("usage")
    if usage is None:
        return
    identity = message.get("id") or event.get("requestId")
    if not isinstance(identity, str) or not identity:
        raise ValueError("no response identity")
    creation = usage.get("cache_creation") or {}
    short = _count(creation, "ephemeral_5m_input_tokens", 0)
    long = _count(creation, "ephemeral_1h_input_tokens", 0)
    other = _count(usage, "cache_creation_input_tokens", short + long) - short - long
    if other < 0:
        raise ValueError("cache creation")
    return Response(
        digest(identity), _event_time(event, now).timestamp(), label(message.get("model")),
        label(usage.get("speed") or message.get("speed") or event.get("speed")),
        label(usage.get("service_tier") or message.get("service_tier") or event.get("service_tier")),
        (_count(usage, "input_tokens"), _count(usage, "output_tokens"),
         _count(usage, "cache_read_input_tokens", 0), other, short, long),
    )


def _codex_counts(row):
    cached = _count(row, "cached_input_tokens", 0)
    fresh = _count(row, "input_tokens") - cached
    if fresh < 0:
        raise ValueError("cached input")
    return fresh, _count(row, "output_tokens"), cached


def _codex(payload, info, when, context, seen, repeats):
    total = info.get("total_token_usage")
    last = info.get("last_token_usage")
    current = _codex_counts(total) if total else None
    explicit = _codex_counts(last) if last else None
    if current is None and explicit is None:
        raise ValueError("missing counters")

    stamp = when.timestamp()
    key = digest(stamp, current or explicit)
    previous = context.get("total")
    previous_at = context.get("total_at", 0)
    if previous and current and list(current) == previous and stamp > previous_at:
        # A later observation proves that this snapshot contributed nothing.
        repeats.add(key)
        return

    # Replays can enrich an existing response but must never rewind the
    # file cursor's counter state, even if a reset has lowered the totals.
    # A newer reset still advances this file even if a fork saw it first.
    replay = previous and stamp <= previous_at and seen(key)
    if replay and not explicit:
        return

    if explicit:
        counts = explicit
    else:
        counts = tuple(a - b for a, b in zip(current, previous or (0, 0, 0)))
        if min(counts) < 0:
            raise ValueError("counter reset without last usage")

    if not replay:
        if current is None:
            # Carry a last-only increment into the next cumulative delta.
            current = tuple(a + b for a, b in zip(previous or (0, 0, 0), counts))
        context.update(total=list(current), total_at=stamp)
        if not any(counts):
            repeats.add(key)
    if not any(counts):
        return

    def field(name):
        return label(info.get(name) or payload.get(name) or (last or {}).get(name)) or context.get(name)

    return Response(key, stamp, field("model"), field("speed"), field("service_tier"),
                    (*counts, 0, 0, 0), inferred=explicit is None)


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


def parse_line(config, agent, raw, context, now, seen, repeats):
    """Return (response, quota report, unread). Independent evidence survives a bad sibling."""
    report = response = None
    unread = 0
    try:
        event = json.loads(raw.decode("utf-8"))
        if agent == "claude":
            if event.get("type") == "assistant":
                response = _claude(event, now)
        elif event.get("type") in ("turn_context", "session_meta"):
            if "timestamp" in event:
                _event_time(event, now)
            payload = event["payload"]
            for field in ("model", "speed", "service_tier"):
                if event["type"] == "session_meta":
                    context["session_" + field] = label(payload.get(field))
                context[field] = label(payload[field]) if field in payload else context.get("session_" + field)
        else:
            payload = event.get("payload", {})
            info = payload.get("info") or {}
            limits = payload.get("rate_limits") or info.get("rate_limits") or event.get("rate_limits")
            tokens = payload.get("type") == "token_count" and info
            if limits or tokens:
                when = _event_time(event, now)
                if limits:
                    try:
                        patch = {}
                        if _apply_rate_limits_dict(limits, patch):
                            stamp = format_timestamp(when)
                            windows = dict(_patch_windows(patch, include_history=True))
                            for win in windows.values():
                                win["measured_at"] = win["observed_at"] = stamp
                            patch["updated_at"] = stamp
                            report = _quota_history_report(config, "codex", patch, patch, windows,
                                                           "transcript", now)
                    except _INVALID:
                        report = None
                        unread = 1
                if tokens:
                    response = _codex(payload, info, when, context, seen, repeats)
    except _INVALID:
        unread = 1
    return response, report, unread
