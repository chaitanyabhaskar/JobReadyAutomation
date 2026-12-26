"""LinkedIn platform adapter.

This module concentrates *all* LinkedIn-specific knowledge in one place: the login
URL, how a Unique_Job_ID is parsed out of a LinkedIn job URL, and how search /
apply are driven through the page using invariant locators (Req 9.1). A layout
change on LinkedIn should only ever require editing this file.

The adapter registers itself in :data:`jobtool.adapters.registry.REGISTRY` under
the key ``"linkedin"`` at import time.

Locator policy (Req 9.1)
------------------------
Elements are located via the shared helpers in :mod:`jobtool.adapters.base`
(:func:`role`, :func:`text`, :func:`label`, :func:`listitem_with_text`), which
expose only ``get_by_role`` / ``get_by_text`` / ``get_by_label`` / relative
strategies. No deep CSS or hashed-class chains appear anywhere in this module.

Purity (Req 4.2)
----------------
:meth:`LinkedInAdapter.parse_job_id` performs no I/O and drives no browser, so it
is importable and testable without Playwright installed or a page open.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator
from urllib.parse import parse_qs, unquote, urlsplit

from jobtool.adapters.base import (
    AdapterError,
    label,
    role,
    text,
)
from jobtool.adapters.registry import register
from jobtool.core.models import ApplyOutcome, JobListing, SearchPrefs

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps Playwright import lazy
    from playwright.async_api import Locator, Page


__all__ = ["LinkedInAdapter", "linkedin"]


# A LinkedIn job URL exposes its canonical id in one of two shapes:
#   1. the ``/jobs/view/<id>/`` path segment, e.g.
#        https://www.linkedin.com/jobs/view/3812345678/
#      (sometimes the id is embedded in a slug: /jobs/view/some-title-3812345678)
#   2. a ``currentJobId=<id>`` query param on a collections/search URL, e.g.
#        https://www.linkedin.com/jobs/collections/recommended/?currentJobId=3812345678
#
# The path form is preferred over the query form so that a canonical view URL and
# the equivalent collections URL (which may also *carry* a currentJobId) resolve
# consistently. Benign tracking params (``refId``, ``trackingId``, ``trk`` ...)
# are irrelevant to both shapes, so adding / removing / reordering them never
# changes the result (Req 4.2).
_VIEW_SEGMENT = re.compile(r"^(?:jobs|view)$", re.IGNORECASE)
# The id itself is the trailing all-digit run of the segment after ``.../view``.
# LinkedIn job ids are long numeric tokens; a slug may precede them with hyphens.
_TRAILING_DIGITS = re.compile(r"(\d{4,})$")


class LinkedInAdapter:
    """Adapter for linkedin.com (structurally satisfies ``PlatformAdapter``)."""

    name = "linkedin"
    login_url = "https://www.linkedin.com/login"

    # Timeout (ms) for the invariant-locator interactions during apply/auth. Kept
    # here so LinkedIn's pacing lives with the rest of its site-specific knobs.
    _ACTION_TIMEOUT_MS = 15_000

    # -- Pure URL parsing ---------------------------------------------------

    def parse_job_id(self, url: str) -> str:
        """Extract LinkedIn's Unique_Job_ID from a job ``url``.

        Pure and deterministic (Req 4.2). Resolution order:
          1. the ``/jobs/view/<id>/`` path segment (the canonical job-view URL),
             reading the trailing digit run so a slugged segment
             (``/jobs/view/backend-engineer-3812345678``) still resolves, else
          2. the ``currentJobId=<id>`` query param carried by collections / search
             URLs.

        Only the path and the ``currentJobId`` value are significant, so adding,
        removing, or reordering tracking parameters (``refId``, ``trackingId``,
        ``trk``, ``eBP`` ...) never changes the result. Equivalent URLs therefore
        map to the same id.

        Raises :class:`ValueError` when ``url`` is empty or carries no parseable
        id, so callers can record a FAILED_PARSING outcome deterministically.
        """
        if not url or not url.strip():
            raise ValueError("cannot parse job id from empty url")

        parts = urlsplit(url.strip())
        path = unquote(parts.path or "")
        segments = [seg for seg in path.split("/") if seg]

        # (1) prefer the id that follows a ``view`` path segment.
        for i, seg in enumerate(segments):
            if seg.lower() == "view":
                # The id is the next segment (possibly a slug ending in digits).
                if i + 1 < len(segments):
                    candidate = segments[i + 1]
                    if candidate.isdigit():
                        return candidate
                    m = _TRAILING_DIGITS.search(candidate)
                    if m:
                        return m.group(1)
                break

        # (2) fall back to the ``currentJobId`` query param (collections/search).
        query = parse_qs(parts.query or "")
        for key, values in query.items():
            if key.lower() == "currentjobid" and values:
                raw = values[0].strip()
                if raw.isdigit():
                    return raw
                m = _TRAILING_DIGITS.search(raw)
                if m:
                    return m.group(1)

        raise ValueError(f"could not parse a LinkedIn job id from url: {url!r}")

    # -- Search -------------------------------------------------------------

    async def search(
        self, page: "Page", prefs: SearchPrefs
    ) -> AsyncIterator[JobListing]:
        """Yield listings matching ``prefs`` using invariant locators.

        The search is built from :class:`SearchPrefs`: keywords and locations drive
        the search boxes, work mode / experience level are applied as visible
        filter controls when present, and the "Easy Apply" filter is preferred so
        the yielded listings favour in-platform applies (Req 4.1). Each result card
        is read via its ARIA role and visible text; a card missing its link/title
        is skipped (the engine records FAILED_PARSING for unparseable fields).

        Raises :class:`AdapterError` on a selector/navigation failure so the engine
        can mark LinkedIn Degraded (Req 9.2).
        """
        try:
            await self._run_search(page, prefs)
        except AdapterError:
            raise
        except Exception as exc:  # navigation / selector failure -> Degraded
            raise AdapterError(f"linkedin search failed: {exc}") from exc

        # Each job result is a listitem containing a link to the job view. Narrow
        # to listitems that contain a link so non-job rows are excluded.
        cards = page.get_by_role("listitem").filter(
            has=role(page, "link", name=re.compile(r".+"))
        )
        try:
            count = await cards.count()
        except Exception as exc:
            raise AdapterError(f"linkedin results enumeration failed: {exc}") from exc

        for i in range(count):
            card = cards.nth(i)
            listing = await self._read_card(page, card)
            if listing is not None:
                yield listing

    async def _run_search(self, page: "Page", prefs: SearchPrefs) -> None:
        """Navigate to the jobs page and drive the search inputs from ``prefs``."""
        await page.goto(
            "https://www.linkedin.com/jobs/", wait_until="domcontentloaded"
        )

        keywords = ", ".join(prefs.keywords).strip()
        if keywords:
            box = label(page, re.compile(r"search by title|search jobs|keyword", re.I))
            if await box.count() == 0:
                box = role(page, "combobox", name=re.compile("search|title|keyword", re.I))
            if await box.count():
                await box.first.fill(keywords, timeout=self._ACTION_TIMEOUT_MS)

        locations = ", ".join(prefs.locations).strip()
        if locations:
            loc = label(page, re.compile(r"city, state|location|search location", re.I))
            if await loc.count() == 0:
                loc = role(page, "combobox", name=re.compile("location", re.I))
            if await loc.count():
                await loc.first.fill(locations, timeout=self._ACTION_TIMEOUT_MS)

        await role(page, "button", name=re.compile(r"^\s*search\b", re.I)).first.click(
            timeout=self._ACTION_TIMEOUT_MS
        )
        await page.wait_for_load_state("domcontentloaded")

        # Prefer in-platform listings: toggle the Easy Apply filter when present.
        await self._apply_optional_filter(page, "Easy Apply")
        # Work mode and experience level are applied as visible filter toggles when
        # LinkedIn surfaces them; absence is not an error (filters vary by page).
        await self._apply_optional_filter(page, prefs.work_mode)
        await self._apply_optional_filter(page, prefs.experience_level)

    async def _apply_optional_filter(self, page: "Page", value: str) -> None:
        """Click a filter toggle/checkbox labelled ``value`` if it is present."""
        value = (value or "").strip()
        if not value:
            return
        try:
            toggle = role(page, "switch", name=re.compile(re.escape(value), re.I))
            if await toggle.count():
                await toggle.first.click(timeout=self._ACTION_TIMEOUT_MS)
                await page.wait_for_load_state("domcontentloaded")
                return
            checkbox = role(page, "checkbox", name=re.compile(re.escape(value), re.I))
            if await checkbox.count():
                await checkbox.first.check(timeout=self._ACTION_TIMEOUT_MS)
                await page.wait_for_load_state("domcontentloaded")
                return
            button = role(page, "button", name=re.compile(re.escape(value), re.I))
            if await button.count():
                await button.first.click(timeout=self._ACTION_TIMEOUT_MS)
                await page.wait_for_load_state("domcontentloaded")
        except Exception:
            # A missing/non-interactive filter must not fail the whole search; the
            # unfiltered results are still usable.
            return

    async def _read_card(self, page: "Page", card: "Locator") -> JobListing | None:
        """Build a :class:`JobListing` from one result card, or ``None`` if the
        required fields (URL + title) cannot be read."""
        try:
            title_link = card.get_by_role("link").first
            href = await title_link.get_attribute("href")
            title = (await title_link.inner_text()).strip() or None
            if not href:
                return None

            url = href if href.startswith("http") else f"https://www.linkedin.com{href}"
            try:
                job_id = self.parse_job_id(url)
            except ValueError:
                return None  # unparseable required field -> engine records FAILED_PARSING

            company = await self._text_or_none(
                card.get_by_role("link", name=re.compile(r".+")).nth(1)
            )
            description = await self._text_or_none(card) or ""

            return JobListing(
                url=url,
                job_id=job_id,
                title=title,
                company=company,
                description=description,
            )
        except Exception:
            # A single malformed card should not abort enumeration; skip it.
            return None

    @staticmethod
    async def _text_or_none(locator: "Locator") -> str | None:
        try:
            if await locator.count() == 0:
                return None
            value = (await locator.first.inner_text()).strip()
            return value or None
        except Exception:
            return None

    # -- Authentication probe ----------------------------------------------

    async def is_authenticated(self, page: "Page") -> bool:
        """Report whether the current session is logged in to LinkedIn.

        Probes for a logged-in-only affordance (the primary nav / "Me" menu) via
        role and visible text. Returns ``False`` when that affordance is absent or
        the page has been redirected to the login URL. Never raises: a probe
        failure is treated as "not authenticated" so the engine can request a
        session-expiry alert (Req 1.5) rather than crash.
        """
        try:
            await page.goto(
                "https://www.linkedin.com/feed/", wait_until="domcontentloaded"
            )
        except Exception:
            return False

        path = (urlsplit(page.url).path or "").lower()
        if "login" in path or "authwall" in path or "checkpoint" in path:
            return False

        try:
            # Logged-in LinkedIn exposes a "Me" account menu and a primary nav.
            me = role(page, "button", name=re.compile(r"\bme\b|account|profile", re.I))
            if await me.count() and await me.first.is_visible():
                return True
            nav = role(page, "navigation", name=re.compile("primary", re.I))
            if await nav.count():
                return True
            home = role(page, "link", name=re.compile(r"\bhome\b|\bmy network\b", re.I))
            return bool(await home.count())
        except Exception:
            return False

    # -- Apply --------------------------------------------------------------

    async def apply(
        self, page: "Page", listing: JobListing, resume_path: Path
    ) -> ApplyOutcome:
        """Attempt an in-platform ("Easy Apply") apply for ``listing``.

        Returns:
          * :attr:`ApplyOutcome.APPLIED`        - the Easy Apply flow completed.
          * :attr:`ApplyOutcome.NOT_APPLICABLE` - the listing routes off-platform
            ("Apply on company website") or opens a multi-step external
            questionnaire, i.e. not a self-contained Easy Apply (Req 4.7).
          * :attr:`ApplyOutcome.PARSE_FAILED`   - no apply control (neither Easy
            Apply nor an external apply link) could be located.

        Raises :class:`AdapterError` on navigation or selector-interaction failure
        (as opposed to a cleanly-absent control), which the engine maps to Degraded
        (Req 9.2).
        """
        try:
            await page.goto(listing.url, wait_until="domcontentloaded")
        except Exception as exc:
            raise AdapterError(f"linkedin apply navigation failed: {exc}") from exc

        try:
            easy_apply = role(page, "button", name=re.compile(r"easy apply", re.I))
            if await easy_apply.count() == 0:
                # No Easy Apply control: an external "Apply" link means off-platform
                # (not applicable); nothing at all means the control is unparseable.
                external = role(
                    page,
                    "link",
                    name=re.compile(r"apply on company (?:website|site)|^\s*apply\b", re.I),
                )
                if await external.count():
                    return ApplyOutcome.NOT_APPLICABLE
                return ApplyOutcome.PARSE_FAILED

            await easy_apply.first.click(timeout=self._ACTION_TIMEOUT_MS)
        except Exception as exc:
            raise AdapterError(f"linkedin apply interaction failed: {exc}") from exc

        # The Easy Apply dialog opens. A single-step flow offers Submit directly; a
        # multi-step flow shows Next/Review and (often) additional-questions fields
        # we do not auto-complete -> NOT_APPLICABLE.
        try:
            dialog = role(page, "dialog", name=re.compile("easy apply|apply", re.I))
            scope = dialog if await dialog.count() else page

            # Attach the resume where an upload control is offered in this step.
            resume_input = scope.get_by_label(re.compile("resume|upload|cv", re.I))
            if await resume_input.count():
                await resume_input.first.set_input_files(
                    str(resume_path), timeout=self._ACTION_TIMEOUT_MS
                )

            # A multi-step application (Next / Review before Submit) implies an
            # extended questionnaire beyond a one-click apply.
            multi_step = role(
                scope, "button", name=re.compile(r"^\s*(?:next|review)\b", re.I)
            )
            if await multi_step.count():
                return ApplyOutcome.NOT_APPLICABLE

            submit = role(
                scope,
                "button",
                name=re.compile(r"submit application|^\s*submit\b", re.I),
            )
            if await submit.count() == 0:
                return ApplyOutcome.PARSE_FAILED
            await submit.first.click(timeout=self._ACTION_TIMEOUT_MS)

            # Confirm success via the visible applied-confirmation affordance.
            applied = text(
                page,
                re.compile(
                    r"application sent|your application was sent|applied", re.I
                ),
            )
            await applied.first.wait_for(
                state="visible", timeout=self._ACTION_TIMEOUT_MS
            )
            return ApplyOutcome.APPLIED
        except Exception as exc:
            raise AdapterError(f"linkedin apply confirmation failed: {exc}") from exc


#: Module-level singleton registered under ``"linkedin"`` at import time.
linkedin = register(LinkedInAdapter())
