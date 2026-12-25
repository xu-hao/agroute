"""Configurable local agent router with native usage-limit filtering and howhard integration."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any

    from .adapters import AgentAdapter, get_adapter, list_adapters, register_adapter
    from .config import load_config
    from .router import Router
    from .trust import ConfigApprovalError
    from .validation import AgRouteAuthError, AgRouteError

__version__ = "0.17.0"

_EXPORTS = {
    "AgRouteAuthError": (".validation", "AgRouteAuthError"),
    "AgRouteError": (".validation", "AgRouteError"),
    "AgentAdapter": (".adapters", "AgentAdapter"),
    "ConfigApprovalError": (".trust", "ConfigApprovalError"),
    "Router": (".router", "Router"),
    "get_adapter": (".adapters", "get_adapter"),
    "list_adapters": (".adapters", "list_adapters"),
    "load_config": (".config", "load_config"),
    "register_adapter": (".adapters", "register_adapter"),
}

__all__ = [
    "AgRouteAuthError",
    "AgRouteError",
    "AgentAdapter",
    "ConfigApprovalError",
    "Router",
    "get_adapter",
    "list_adapters",
    "load_config",
    "register_adapter",
    "__version__",
]

_INTERNAL_NAMES = frozenset({"_EXPORTS", "_INTERNAL_NAMES", "TYPE_CHECKING", "annotations", "import_module"})


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr = target
    value = getattr(import_module(mod_name, __name__), attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted((set(globals()) | set(__all__)) - _INTERNAL_NAMES)
