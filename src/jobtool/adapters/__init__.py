"""Platform adapters (Naukri, LinkedIn, ...) and the adapter registry.

Each adapter concentrates all site-specific invariant locators in one module so a
layout change on a single platform touches exactly one file.
"""

from jobtool.adapters.base import (
    AdapterError,
    PlatformAdapter,
    label,
    listitem_with_text,
    role,
    text,
)
from jobtool.adapters.registry import (
    REGISTRY,
    available_platforms,
    get_adapter,
    register,
)

__all__ = [
    "AdapterError",
    "PlatformAdapter",
    "role",
    "text",
    "label",
    "listitem_with_text",
    "REGISTRY",
    "register",
    "get_adapter",
    "available_platforms",
]
