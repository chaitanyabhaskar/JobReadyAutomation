"""The adapter ``REGISTRY`` and its registration/lookup helpers.

Concrete adapters (``NaukriAdapter``, ``LinkedInAdapter``, ...) register
themselves here keyed by their :attr:`~jobtool.adapters.base.PlatformAdapter.name`.
The Scraper_Engine is platform-agnostic: it resolves adapters by the platform
names configured in ``config.json`` through :func:`get_adapter` and never imports
a concrete adapter directly.

Adding a new site = implement :class:`~jobtool.adapters.base.PlatformAdapter`,
decorate it with :func:`register`, and add the platform name to
``config.json``'s ``platforms`` list.
"""

from __future__ import annotations

from typing import Callable, TypeVar

from jobtool.adapters.base import PlatformAdapter

__all__ = [
    "REGISTRY",
    "register",
    "get_adapter",
    "available_platforms",
]


#: Maps a platform ``name`` to its adapter instance. Populated at import time as
#: concrete adapter modules call :func:`register`.
REGISTRY: dict[str, PlatformAdapter] = {}


A = TypeVar("A", bound=PlatformAdapter)


def register(adapter: A, *, name: str | None = None) -> A:
    """Register ``adapter`` under its ``name`` and return it unchanged.

    Usable both as a plain call and as a decorator on a module-level adapter
    instance::

        naukri = register(NaukriAdapter())

    ``name`` defaults to ``adapter.name``. Returning the adapter makes decorator
    use ergonomic. Raises :class:`ValueError` on a missing/blank name or a
    duplicate registration (two adapters claiming the same key is a programming
    error, not something to silently overwrite).
    """
    key = name if name is not None else getattr(adapter, "name", None)
    if not key:
        raise ValueError("adapter must have a non-empty 'name' to be registered")
    if key in REGISTRY:
        raise ValueError(f"adapter already registered for platform {key!r}")
    REGISTRY[key] = adapter
    return adapter


def get_adapter(name: str) -> PlatformAdapter:
    """Return the registered adapter for ``name``.

    Raises :class:`KeyError` with the set of known platforms when ``name`` is not
    registered, so a misconfigured ``platforms`` entry fails loudly and early.
    """
    try:
        return REGISTRY[name]
    except KeyError:
        known = ", ".join(sorted(REGISTRY)) or "<none>"
        raise KeyError(f"no adapter registered for platform {name!r}; known: {known}")


def available_platforms() -> tuple[str, ...]:
    """Return the sorted tuple of registered platform names."""
    return tuple(sorted(REGISTRY))
