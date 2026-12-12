"""The route token: a linking aid that ties a native agent launch back to its planned route.

A native launch call carries one trailer line, `agroute-route: route-<12 hex>`, at the end of
its prompt. An Antigravity `swarm` worker is named after its route id instead. Hooks read the
token from the launch tool's input. It is never required for counting an agent; it only helps
link a launch to a route that the model planned.
"""

from __future__ import annotations

import re

ROUTE_TOKEN_LABEL = "agroute-route"
_ROUTE_ID = r"route-[0-9a-f]{12}"
_TOKEN_LINE_RE = re.compile(rf"^[ \t]*{ROUTE_TOKEN_LABEL}:[ \t]*({_ROUTE_ID})[ \t]*$", re.MULTILINE)
_NAME_ROUTE_RE = re.compile(rf"(?<![0-9a-z])({_ROUTE_ID})(?![0-9a-f])")
_NAME_KEYS = frozenset({"name", "worker_name"})
_MAX_DEPTH = 6


def route_token_line(route_id: str) -> str:
    """Return the exact trailer line for `route_id`."""
    return f"{ROUTE_TOKEN_LABEL}: {route_id}"


def quote_route_tokens(prompt: str) -> str:
    """Keep route-token lines in a reused brief as quoted text, invisible to the launch matcher."""
    return _TOKEN_LINE_RE.sub(r"> \g<0>", prompt)


def append_route_token(prompt: str | None, route_id: str) -> str:
    """Return `prompt` with the route token as its own final line (the bare token for no prompt)."""
    line = route_token_line(route_id)
    if not prompt:
        return line
    return f"{prompt.rstrip()}\n\n{line}"


def _scan(value: object, found: set[str], depth: int) -> None:
    if depth > _MAX_DEPTH:
        return
    if isinstance(value, str):
        found.update(_TOKEN_LINE_RE.findall(value))
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in _NAME_KEYS and isinstance(item, str):
                found.update(_NAME_ROUTE_RE.findall(item))
            else:
                _scan(item, found, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _scan(item, found, depth + 1)


def route_tokens_in(value: object) -> set[str]:
    """Return every distinct route id a launch tool input names by token or by worker name."""
    found: set[str] = set()
    _scan(value, found, 0)
    return found


def extract_route_token(value: object) -> str | None:
    """Return the one route id `value` names, or `None` for none or contradictory tokens."""
    found = route_tokens_in(value)
    return next(iter(found)) if len(found) == 1 else None
