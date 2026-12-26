"""The ``PlatformAdapter`` protocol, adapter error type, and shared
invariant-locator helpers.

This module defines the platform-agnostic contract every concrete adapter
(e.g. ``NaukriAdapter``, ``LinkedInAdapter``) implements, plus the helper
functions adapters use to locate elements the way the design mandates.

Invariant-locator convention (Req 9.1)
--------------------------------------
Adapters locate elements by what the user *sees* and by ARIA semantics, not by
brittle markup. In order of preference:

    1. ``get_by_role(...)``  - ARIA role (+ accessible name) is the most stable.
    2. ``get_by_text(...)``  - visible text content.
    3. ``get_by_label(...)`` - form controls associated with a visible label.
    4. Relative locators     - e.g. ``get_by_role("listitem").filter(has_text=...)``.

Deep CSS/class chains (``div.foo > span.bar:nth-child(3)``) and auto-generated
hashed class names are PROHIBITED: they break on any layout change. The helpers
below exist so adapters never have to reach for raw selector strings, and so a
layout change on one platform touches exactly one adapter module.

The ``Page`` type is imported only under ``TYPE_CHECKING`` so this module (and the
protocol it exports) stays importable without eagerly importing Playwright.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator, Protocol, runtime_checkable

from jobtool.core.models import ApplyOutcome, JobListing, SearchPrefs

if TYPE_CHECKING:
    # Imported for type checking only. Avoiding a module-level Playwright import
    # keeps the adapter contract importable in contexts (tests, tooling) that do
    # not drive a browser.
    from playwright.async_api import Locator, Page


__all__ = [
    "AdapterError",
    "PlatformAdapter",
    "role",
    "text",
    "label",
    "listitem_with_text",
]


class AdapterError(Exception):
    """Raised by an adapter on a selector or navigation failure.

    The Scraper_Engine treats this as a per-platform fault: the platform is
    marked Degraded, a debug screenshot is captured, a warning/session-expiry
    alert is requested, and the Run continues with the remaining platforms
    (Req 9.2, 9.3). It MUST NOT be used for the ordinary "nothing applicable"
    path - that is expressed via :class:`~jobtool.core.models.ApplyOutcome`.
    """


@runtime_checkable
class PlatformAdapter(Protocol):
    """Contract every platform adapter implements (Req 9.1).

    Concrete adapters are plain objects/classes that structurally satisfy this
    protocol and register themselves in :data:`jobtool.adapters.registry.REGISTRY`
    under their :attr:`name`. The engine is platform-agnostic: it only ever talks
    to this interface.
    """

    #: Stable registry key / platform identifier, e.g. ``"naukri"``, ``"linkedin"``.
    name: str
    #: URL used to drive the one-time manual login flow.
    login_url: str

    async def search(
        self, page: "Page", prefs: SearchPrefs
    ) -> AsyncIterator[JobListing]:
        """Yield listings matching ``prefs`` using invariant locators.

        Implementations are async generators. On a selector/navigation failure
        they raise :class:`AdapterError`.
        """
        ...

    def parse_job_id(self, url: str) -> str:
        """Extract the Unique_Job_ID from a job ``url``.

        Pure and deterministic: no I/O, no browser. Stable under benign query
        param reordering and the addition/removal of tracking parameters
        (Req 4.2). Equivalent URLs MUST map to the same id.
        """
        ...

    async def is_authenticated(self, page: "Page") -> bool:
        """Probe for a logged-in-only element via role/text and report session validity."""
        ...

    async def apply(
        self, page: "Page", listing: JobListing, resume_path: Path
    ) -> ApplyOutcome:
        """Attempt an in-platform apply for ``listing``, attaching ``resume_path``.

        Returns one of:
          * :attr:`ApplyOutcome.APPLIED`        - submitted on-platform.
          * :attr:`ApplyOutcome.NOT_APPLICABLE` - external questionnaire / off-platform.
          * :attr:`ApplyOutcome.PARSE_FAILED`   - required fields unparseable.

        Raises :class:`AdapterError` on selector/navigation failure (-> Degraded).
        """
        ...


# ---------------------------------------------------------------------------
# Shared invariant-locator helpers.
#
# These thin wrappers exist so adapters express intent ("the Apply button",
# "the listing containing this title") instead of reaching for raw selector
# strings. They deliberately expose ONLY role/text/label/relative strategies so
# that deep CSS/class chains are impossible to introduce through them (Req 9.1).
# ---------------------------------------------------------------------------


def role(page_or_locator, aria_role: str, *, name: str | None = None, **kwargs) -> "Locator":
    """Locate by ARIA ``aria_role`` (most stable strategy; preference order #1).

    ``name`` is the accessible name (visible label/text). Extra keyword arguments
    (``exact``, ``checked``, ``selected``, ...) are forwarded to Playwright's
    ``get_by_role``.
    """
    if name is not None:
        kwargs["name"] = name
    return page_or_locator.get_by_role(aria_role, **kwargs)


def text(page_or_locator, value: str, *, exact: bool = False) -> "Locator":
    """Locate by visible text content (preference order #2)."""
    return page_or_locator.get_by_text(value, exact=exact)


def label(page_or_locator, value: str, *, exact: bool = False) -> "Locator":
    """Locate a form control by its associated visible label (preference order #3)."""
    return page_or_locator.get_by_label(value, exact=exact)


def listitem_with_text(page_or_locator, value: str) -> "Locator":
    """Relative locator (preference order #4): the ``listitem`` containing ``value``.

    Prefer this over positional/nth-child selectors when picking one card out of
    a results list, e.g. the search-result row whose text includes a job title.
    """
    return page_or_locator.get_by_role("listitem").filter(has_text=value)
