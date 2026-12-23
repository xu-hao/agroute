"""Configurable local agent router with native usage-limit filtering and howhard integration."""

__version__ = "0.16.0"

from .adapters import AgentAdapter, get_adapter, list_adapters, register_adapter
from .config import load_config
from .router import Router
from .trust import ConfigApprovalError
from .validation import AgRouteAuthError, AgRouteError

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
