"""Configurable local agent router with native usage-limit filtering and howhard integration."""

from importlib import import_module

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


def __getattr__(name: str):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr = target
    value = getattr(import_module(mod_name, __name__), attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
