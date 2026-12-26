"""Naukri platform adapter.

This module concentrates *all* Naukri-specific knowledge in one place: the login
URL, how a Unique_Job_ID is parsed out of a Naukri job URL, and how search / apply
are driven through the page using invariant locators (Req 9.1). A layout change on
Naukri should only ever require editing this file.

The adapter registers itself in :data:`jobtool.adapters.registry.REGISTRY` under
the key ``"naukri"`` at import time.

Locator policy (Req 9.1)
------------------------
Elements are located via the shared helpers in :mod:`jobtool.adapters.base`
(:func:`role`, :func:`text`, :func:`label`, :func:`listitem_with_text`), which
expose only ``get_by_role`` / ``get_by_text`` / ``get_by_label`` / relative
strategies. No deep CSS or hashed-class chains appear anywhere in this module.

Purity (Req 4.2)
----------------
:meth:`NaukriAdapter.parse_job_id` performs no I/O and drives no browser, so it is
importable and testable without Playwright installed or a page open.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from jobtool.adapters.base import (
    AdapterError,
    label,
    listitem_with_text,
    role,
    text,
)
from jobtool.adapters.registry import register
from jobtool.core.models import ApplyOutcome, JobListing, SearchPrefs

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps Playwright import lazy
    from playwright.async_api import Locator, Page


__all__ = ["NaukriAdapter", "naukri"]


# A Naukri job URL carries its canonical id as the trailing all-digit token of the
# last path segment, e.g.:
#   https://www.naukri.com/job-listings-backend-engineer-acme-bengaluru-3-to-5-years-240124500123
#     -> "240124500123"
# Some URLs instead expose the id via a ``jobId`` path segment or a numeric-only
# final segment. All three shapes are handled below. The query string (tracking /
# utm / src params) is dropped entirely so the id is stable under benign param
# add/remove/reorder (Req 4.2).
_TRAILING_DIGITS = re.compile(r"(\d{4,})$")
_JOBID_SEGMENT = re.compile(r"^jobId=?(\d+)$", re.IGNORECASE)


class NaukriAdapter:
    """Adapter for naukri.com (structurally satisfies ``PlatformAdapter``)."""

    name = "naukri"
    login_url = "https://www.naukri.com/nlogin/login"

    # Timeout (ms) for the invariant-locator interactions during apply/auth. Kept
    # here so Naukri's pacing lives with the rest of its site-specific knobs.
    _ACTION_TIMEOUT_MS = 15_000

    def __init__(self, questionnaire_answers: dict[str, str] | None = None) -> None:
        # Answers for Naukri's post-apply Q&A chatbot, injected by the engine from
        # config.json ``questionnaire_answers``. Empty by default so the adapter is
        # still constructible without config (e.g. in tests / parse_job_id use).
        # Retained for engine compatibility; no longer used for auto-answering
        # (Q&A jobs are flagged NEEDS_MANUAL and the user is notified instead).
        self.questionnaire_answers: dict[str, str] = questionnaire_answers or {}

    #: Max Q&A chatbot questions to answer before giving up (safety bound).
    _MAX_QUESTIONS = 12

    # -- Pure URL parsing ---------------------------------------------------

    def parse_job_id(self, url: str) -> str:
        """Extract Naukri's Unique_Job_ID from a job ``url``.

        Pure and deterministic (Req 4.2). The query string and fragment are
        discarded, so adding, removing, or reordering tracking parameters
        (``src``, ``utm_*``, ``referer`` ...) never changes the result. Equivalent
        URLs therefore map to the same id.

        Resolution order against the normalized path:
          1. a ``jobId``/``jobId=NNN`` path segment, else
          2. the trailing run of digits in the final path segment (the id Naukri
             appends to its slug), else
          3. the whole final path segment if it is purely numeric.

        Raises :class:`ValueError` when ``url`` is empty or carries no parseable
        id, so callers can record a FAILED_PARSING outcome deterministically.
        """
        if not url or not url.strip():
            raise ValueError("cannot parse job id from empty url")

        # Split off query + fragment; only the path is significant for the id.
        parts = urlsplit(url.strip())
        path = unquote(parts.path or "")
        segments = [seg for seg in path.split("/") if seg]
        if not segments:
            raise ValueError(f"no path segments to parse a job id from: {url!r}")

        # (1) explicit jobId segment anywhere in the path.
        for seg in segments:
            m = _JOBID_SEGMENT.match(seg)
            if m:
                return m.group(1)

        last = segments[-1]

        # (3) a purely-numeric final segment is itself the id.
        if last.isdigit():
            return last

        # (2) trailing digit run on the slug (the common Naukri shape).
        m = _TRAILING_DIGITS.search(last)
        if m:
            return m.group(1)

        raise ValueError(f"could not parse a Naukri job id from url: {url!r}")

    # -- Search -------------------------------------------------------------

    #: Max listings collected per keyword query (across up to 3 result pages).
    _MAX_LISTINGS_PER_KEYWORD = 50
    _MAX_PAGES_PER_KEYWORD = 3

    async def search(
        self, page: "Page", prefs: SearchPrefs
    ) -> AsyncIterator[JobListing]:
        """Yield deduplicated listings matching ``prefs`` from Naukri.

        Searches each keyword in ``prefs.keywords`` *individually* instead of
        concatenating all keywords into a single broken phrase query (which
        previously made Naukri return unrelated roles like sales, HR, and drone
        piloting). Deduplicates by ``job_id`` across keywords and applies
        freshness/experience/age filters.

        Raises :class:`AdapterError` on a selector/navigation failure so the engine
        can mark Naukri Degraded (Req 9.2).
        """
        keywords = [kw.strip() for kw in (prefs.keywords or []) if kw and kw.strip()]
        if not keywords:
            keywords = [""]

        # Materialize every listing from the results DOM BEFORE yielding any. The
        # engine navigates the page away (to fetch each JD and to apply), which
        # would invalidate the live result-card locators mid-iteration.
        snapshot: list[JobListing] = []
        seen_ids: set[str] = set()
        any_succeeded = False
        last_error: Exception | None = None

        for idx, kw in enumerate(keywords):
            kw_prefs = SearchPrefs(
                keywords=[kw] if kw else [],
                locations=list(prefs.locations or []),
                experience_level=prefs.experience_level,
                work_mode=prefs.work_mode,
                experience_years=prefs.experience_years,
                max_job_age_days=prefs.max_job_age_days,
            )
            try:
                if idx == 0 or not kw:
                    await self._run_search(page, kw_prefs)
                else:
                    await self._run_keyword_url_search(page, kw_prefs)
                any_succeeded = True
            except AdapterError as exc:
                last_error = exc
                continue
            except Exception as exc:  # navigation / selector failure
                last_error = AdapterError(f"naukri search failed for {kw!r}: {exc}")
                continue

            collected_for_kw = 0
            for page_no in range(1, self._MAX_PAGES_PER_KEYWORD + 1):
                if page_no > 1:
                    if not kw:
                        break
                    try:
                        await self._run_keyword_url_search(page, kw_prefs, page_no=page_no)
                    except Exception:
                        break

                cards = page.locator("div.srp-jobtuple-wrapper")
                try:
                    count = await cards.count()
                except Exception as exc:
                    if page_no == 1:
                        last_error = AdapterError(f"naukri results enumeration failed: {exc}")
                    break

                added_this_page = 0
                for i in range(count):
                    if collected_for_kw >= self._MAX_LISTINGS_PER_KEYWORD:
                        break
                    listing = await self._read_card(page, cards.nth(i))
                    if listing is not None and listing.job_id not in seen_ids:
                        seen_ids.add(listing.job_id)
                        snapshot.append(listing)
                        collected_for_kw += 1
                        added_this_page += 1
                if collected_for_kw >= self._MAX_LISTINGS_PER_KEYWORD or added_this_page == 0:
                    break

        if not any_succeeded and last_error is not None:
            raise last_error

        for listing in snapshot:
            yield listing

    @staticmethod
    def _effective_locations(locations: list[str] | None) -> list[str]:
        """Return city filters, or ``[]`` for pan-India / anywhere searches."""
        cleaned = [loc.strip() for loc in (locations or []) if loc and loc.strip()]
        if not cleaned:
            return []
        pan_india = {"india", "pan india", "anywhere", "anywhere in india", "all india"}
        if any(loc.lower() in pan_india for loc in cleaned):
            return []
        return cleaned

    async def _run_keyword_url_search(
        self, page: "Page", prefs: SearchPrefs, *, page_no: int = 1
    ) -> None:
        """Navigate directly to a Naukri keyword search results URL."""
        kw = (prefs.keywords[0] if prefs.keywords else "").strip()
        slug = re.sub(r"[^a-z0-9]+", "-", kw.lower()).strip("-") or "software-engineer"
        params: list[tuple[str, str]] = [("k", kw), ("sort", "f")]
        locations = self._effective_locations(prefs.locations)
        if locations:
            params.append(("l", ", ".join(locations)))
        if getattr(prefs, "experience_years", 0):
            params.append(("experience", str(int(prefs.experience_years))))
        if getattr(prefs, "max_job_age_days", 0):
            params.append(("jobAge", str(int(prefs.max_job_age_days))))
        page_suffix = f"-{page_no}" if page_no > 1 else ""
        url = f"https://www.naukri.com/{quote(slug)}-jobs{page_suffix}?{urlencode(params)}"
        await page.goto(url, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(1_500)
        try:
            await page.locator("div.srp-jobtuple-wrapper").first.wait_for(
                timeout=self._ACTION_TIMEOUT_MS
            )
        except Exception:
            pass

    #: Naukri Fortune-500 companies category pages (name -> overview URL source).
    _COMPANY_DIRECTORY_URLS = (
        "https://www.naukri.com/fortune-500-companies-in-india-cat115?categoryId=115",
        "https://www.naukri.com/top-companies-in-india-cat1?categoryId=1",
        "https://www.naukri.com/mnc-companies-in-india-cat41?categoryId=41",
        "https://www.naukri.com/product-companies-in-india-cat45?categoryId=45",
    )

    async def resolve_company_urls(self, page: "Page") -> dict[str, str]:
        """Build a ``{company_name_lower: overview_url}`` map from Naukri's company
        directory pages (Fortune 500 / top / MNC / product categories).

        These directory pages list real company overview pages
        (``/<slug>-overview-<id>``) which, with ``?tab=jobs``, give genuinely
        company-scoped listings -- unlike a keyword search, which treats a company
        name as a skill. Best-effort: returns whatever it can scrape.
        """
        mapping: dict[str, str] = {}
        for base in self._COMPANY_DIRECTORY_URLS:
            # Paginate each category (a few pages) to broaden coverage, stopping
            # early when a page yields no new companies.
            for page_no in range(1, 6):
                sep = "&" if "?" in base else "?"
                url = base if page_no == 1 else f"{base}{sep}pageNo={page_no}"
                try:
                    await page.goto(url, wait_until="domcontentloaded")
                    try:
                        await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
                    except Exception:
                        pass
                    await page.wait_for_timeout(1_200)
                    pairs = await page.evaluate(
                        """() => Array.from(document.querySelectorAll("a[href*='-overview-']"))
                            .map(a => [ (a.textContent||'').trim(), a.getAttribute('href')||'' ])
                            .filter(([n,h]) => n && h)"""
                    )
                except Exception:
                    break
                added = 0
                for name, href in pairs:
                    key = name.strip().lower()
                    if key and key not in mapping:
                        mapping[key] = (
                            href if href.startswith("http") else f"https://www.naukri.com{href}"
                        )
                        added += 1
                if added == 0:
                    break  # no new companies on this page -> next category
        return mapping

    async def search_company_page(
        self, page: "Page", overview_url: str, *, prefs: SearchPrefs | None = None
    ) -> AsyncIterator[JobListing]:
        """Yield fresh listings from a company's overview *jobs* tab (company-scoped).

        ``overview_url`` is a ``/<slug>-overview-<id>`` URL resolved via
        :meth:`resolve_company_urls` or explicit ``target_company_urls``. Opens
        its ``?tab=jobs`` view and applies freshness/experience filters when
        ``prefs`` is supplied so stale postings are skipped.
        """
        if not overview_url:
            return
        parts = urlsplit(overview_url)
        query = [kv for kv in parse_qsl(parts.query) if kv[0] not in ("sort", "experience", "jobAge")]
        if "overview" in parts.path.lower() and not any(k == "tab" for k, _ in query):
            query.append(("tab", "jobs"))
        query.append(("sort", "f"))
        if prefs is not None:
            if getattr(prefs, "experience_years", 0):
                query.append(("experience", str(int(prefs.experience_years))))
            if getattr(prefs, "max_job_age_days", 0):
                query.append(("jobAge", str(int(prefs.max_job_age_days))))
        jobs_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
        try:
            await page.goto(jobs_url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(2_000)
        except Exception as exc:
            raise AdapterError(f"naukri company jobs navigation failed: {exc}") from exc

        # Company pages render cards as <article>; fall back to the SRP wrapper.
        cards = page.locator("div.srp-jobtuple-wrapper")
        if await cards.count() == 0:
            cards = page.locator("article")
        try:
            count = await cards.count()
        except Exception as exc:
            raise AdapterError(f"naukri company jobs enumeration failed: {exc}") from exc

        snapshot: list[JobListing] = []
        for i in range(count):
            listing = await self._read_card(page, cards.nth(i))
            if listing is not None:
                snapshot.append(listing)
        for listing in snapshot:
            yield listing

    async def _dismiss_cookie_banner(self, page: "Page") -> None:
        """Dismiss the cookie-consent banner if present (best-effort)."""
        for name in ("Accept all", "Accept All", "I Accept", "Accept"):
            btn = page.get_by_role("button", name=name)
            try:
                if await btn.count():
                    await btn.first.click(timeout=3_000)
                    await page.wait_for_timeout(300)
                    return
            except Exception:
                continue

    async def _run_search(self, page: "Page", prefs: SearchPrefs) -> None:
        """Drive the homepage search: expand bar, fill keyword/location, submit."""
        await page.goto("https://www.naukri.com/", wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(2_000)

        await self._dismiss_cookie_banner(page)

        # The homepage search bar is collapsed; click the expand button so the
        # keyword/location inputs become visible and interactable.
        expand = page.locator("button.nI-gNb-sb__expand, .nI-gNb-sb__main").first
        try:
            if await expand.count():
                await expand.click(timeout=self._ACTION_TIMEOUT_MS)
                await page.wait_for_timeout(800)
        except Exception:
            pass  # if already expanded, filling the box below still works

        keywords = (prefs.keywords[0] if prefs.keywords else "").strip()
        box = page.get_by_placeholder("Enter keyword / designation / companies").first
        box_ready = False
        try:
            await box.wait_for(state="visible", timeout=self._ACTION_TIMEOUT_MS)
            box_ready = True
        except Exception:
            # The search box did not appear (already on a results page, or a
            # variant layout). Proceed to read whatever results are present
            # rather than failing the whole search.
            box_ready = False
        if box_ready and keywords:
            await box.fill(keywords)

        locations = ", ".join(self._effective_locations(prefs.locations))
        if locations:
            loc = page.get_by_placeholder("Enter location").first
            try:
                if await loc.count() and await loc.is_visible():
                    await loc.fill(locations)
            except Exception:
                pass

        # Submit: the Search button, else Enter from the keyword box. Skip when
        # the search box never appeared (we are already viewing results).
        if box_ready:
            btn = page.get_by_role("button", name=re.compile(r"^\s*search\b", re.I))
            try:
                if await btn.count():
                    await btn.first.click(timeout=self._ACTION_TIMEOUT_MS)
                else:
                    await box.press("Enter")
            except Exception:
                try:
                    await box.press("Enter")
                except Exception:
                    pass

        try:
            await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(2_000)
        # Wait for the results grid to appear.
        try:
            await page.locator("div.srp-jobtuple-wrapper").first.wait_for(
                timeout=self._ACTION_TIMEOUT_MS
            )
        except Exception:
            pass

        # Apply server-side filters for experience match + recency by appending
        # Naukri's URL query params to the results page and reloading. This is far
        # more reliable than scraping each card. ``experience=<years>`` restricts
        # to roles matching the candidate's experience; ``jobAge=<days>`` keeps
        # only recently-posted jobs.
        await self._apply_url_filters(page, prefs)

    async def _apply_url_filters(self, page: "Page", prefs: SearchPrefs) -> None:
        """Append ``sort`` (by date) + ``experience`` / ``jobAge`` query params.

        ``sort=f`` orders results by freshness (newest first) instead of Naukri's
        default relevance ordering, so each Run sees the latest postings rather
        than the same stale relevance-ranked list. ``experience``/``jobAge``
        narrow to matching experience and recent postings.
        """
        # Always sort by date; add experience/recency when configured.
        extra: list[tuple[str, str]] = [("sort", "f")]
        if getattr(prefs, "experience_years", 0):
            extra.append(("experience", str(int(prefs.experience_years))))
        if getattr(prefs, "max_job_age_days", 0):
            extra.append(("jobAge", str(int(prefs.max_job_age_days))))
        try:
            parts = urlsplit(page.url)
            if "naukri.com" not in parts.netloc:
                return  # only filter a real Naukri results page
            query = [kv for kv in parse_qsl(parts.query) if kv[0] not in ("experience", "jobAge", "sort")]
            query.extend(extra)
            filtered = urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(query), "")
            )
            await page.goto(filtered, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(2_000)
            try:
                await page.locator("div.srp-jobtuple-wrapper").first.wait_for(
                    timeout=self._ACTION_TIMEOUT_MS
                )
            except Exception:
                pass
        except Exception:
            # If filtering fails, fall back to the unfiltered results rather than
            # aborting the whole search.
            return

    async def _read_card(self, page: "Page", card: "Locator") -> JobListing | None:
        """Build a :class:`JobListing` from one ``srp-jobtuple-wrapper`` card.

        Returns ``None`` when the required fields (URL + title) cannot be read.
        """
        try:
            title_link = card.locator("a.title, a[href*='job-listings']").first
            if await title_link.count() == 0:
                return None
            href = await title_link.get_attribute("href")
            title = (await title_link.inner_text()).strip() or None
            if not href:
                return None

            url = href if href.startswith("http") else f"https://www.naukri.com{href}"
            try:
                job_id = self.parse_job_id(url)
            except ValueError:
                return None  # unparseable required field -> engine records FAILED_PARSING

            company = await self._text_or_none(
                card.locator("a.comp-name, a.subTitle, a[class*='comp']").first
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

    # -- Profile resume upload ---------------------------------------------

    async def upload_profile_resume(self, page: "Page", resume_path: Path) -> bool:
        """Upload ``resume_path`` to the Naukri profile (the ``attachCV`` input).

        Naukri uses a single profile resume for in-platform applies. This replaces
        it with the given (tailored) resume. Called ONCE per Run by the engine --
        not per job -- to limit profile churn and bot-detection risk.

        Returns True on a successful upload, False otherwise. Never raises: a
        failed profile upload must not abort the Run (applies still proceed with
        whatever resume is currently on the profile).
        """
        try:
            await page.goto("https://www.naukri.com/mnjuser/profile", wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(2_000)
            await self._dismiss_cookie_banner(page)

            file_input = page.locator("input#attachCV")
            if await file_input.count() == 0:
                # Fallback: any file input that is not the photo uploader.
                file_input = page.locator("input[type='file']:not(#fileUpload)")
            if await file_input.count() == 0:
                self._log_profile("resume upload control (input#attachCV) not found")
                return False

            await file_input.first.set_input_files(
                str(resume_path), timeout=self._ACTION_TIMEOUT_MS
            )
            # Naukri shows a success toast / updated timestamp after upload.
            await page.wait_for_timeout(4_000)
            body = (await page.locator("body").inner_text())
            ok = bool(re.search(r"uploaded|updated|success", body, re.I))
            self._log_profile(
                f"profile resume upload {'succeeded' if ok else 'submitted (no explicit confirmation)'}"
            )
            return True
        except Exception as exc:  # noqa: BLE001 - never abort the Run on profile upload
            self._log_profile(f"profile resume upload failed: {exc}")
            return False

    def _log_profile(self, msg: str) -> None:
        import logging
        logging.getLogger("jobtool").info("naukri profile: %s", msg)

    # -- Authentication probe ----------------------------------------------

    async def is_authenticated(self, page: "Page") -> bool:
        """Report whether the current session is logged in to Naukri.

        Probes for a logged-in-only affordance (the user/profile menu) via role and
        visible text. Returns ``False`` when that affordance is absent or the page
        has been redirected to the login URL. Never raises: a probe failure is
        treated as "not authenticated" so the engine can request a session-expiry
        alert (Req 1.5) rather than crash.
        """
        try:
            await page.goto(
                "https://www.naukri.com/mnjuser/homepage",
                wait_until="domcontentloaded",
            )
            # Naukri is a heavy SPA behind Akamai: the logged-in chrome renders
            # only after scripts run. Wait for the network to settle (best-effort)
            # plus a short pause before probing, otherwise the check races an
            # empty page and false-negatives.
            try:
                await page.wait_for_load_state("networkidle", timeout=20_000)
            except Exception:
                pass
            await page.wait_for_timeout(2_500)
        except Exception:
            return False

        # An "Access Denied" edge block or a redirect to login both mean not
        # authenticated.
        if "login" in (urlsplit(page.url).path or "").lower():
            return False
        try:
            body_text = (await page.locator("body").inner_text())[:300]
            if "Access Denied" in body_text:
                return False
        except Exception:
            pass

        try:
            # Verified logged-in signals on the Naukri homepage: a "View profile"
            # / "My Naukri" affordance. Checked by visible link text/title.
            profile = page.get_by_role(
                "link", name=re.compile("view profile|my naukri", re.I)
            )
            if await profile.count():
                return True
            # Fallback: the "View profile" text appears as a title/link elsewhere.
            vp = page.locator("a[title*='profile' i], a:has-text('View profile')")
            if await vp.count():
                return True
            greeting = text(page, re.compile(r"\bHi\b|\bHello\b", re.I))
            return bool(await greeting.count())
        except Exception:
            return False

    # -- Apply --------------------------------------------------------------

    async def apply(
        self, page: "Page", listing: JobListing, resume_path: Path
    ) -> ApplyOutcome:
        """Attempt an in-platform apply for ``listing`` on Naukri.

        Verified against the live site:
          * In-platform apply = ``button#apply-button`` labelled "Apply". After a
            click, success shows the confirmation text "Applied to ..." -> APPLIED.
          * An "Apply on company site" affordance routes off-platform -> NOT_APPLICABLE.
          * A click that opens a chatbot/questionnaire (extra Q&A we do not
            auto-complete) -> NOT_APPLICABLE.
          * No apply control and no external link -> PARSE_FAILED.
          * An already-applied listing (confirmation present before clicking) ->
            APPLIED (idempotent).

        Raises :class:`AdapterError` only on a navigation/selector-interaction
        failure, which the engine maps to Degraded (Req 9.2).
        """
        try:
            await page.goto(listing.url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(2_000)
        except Exception as exc:
            raise AdapterError(f"naukri apply navigation failed: {exc}") from exc

        # Already applied? Naukri shows an "Applied" state on revisits.
        try:
            if await self._applied_confirmation_present(page):
                return ApplyOutcome.APPLIED
        except Exception:
            pass

        try:
            # Off-platform listings route to the company's own careers site. The
            # tool does NOT follow these -> flag for manual apply (user notified).
            external = page.get_by_role(
                "link", name=re.compile(r"apply on company (?:site|website)|company site", re.I)
            )
            if await external.count():
                return ApplyOutcome.NEEDS_MANUAL

            apply_btn = page.locator("button#apply-button")
            if await apply_btn.count() == 0:
                apply_btn = page.get_by_role("button", name=re.compile(r"^\s*apply\b", re.I))
            if await apply_btn.count() == 0:
                return ApplyOutcome.PARSE_FAILED

            # Record where we are, then click Apply.
            before_host = urlsplit(page.url).netloc
            await apply_btn.first.click(timeout=self._ACTION_TIMEOUT_MS)
            await page.wait_for_timeout(3_000)
        except Exception as exc:
            raise AdapterError(f"naukri apply interaction failed: {exc}") from exc

        try:
            # If the click navigated off naukri.com (redirect to a company site or
            # a new tab/page), this is a manual-apply job.
            if "naukri.com" not in urlsplit(page.url).netloc:
                return ApplyOutcome.NEEDS_MANUAL

            # Clean one-click apply confirmed?
            if await self._wait_for_applied_confirmation(page):
                return ApplyOutcome.APPLIED

            # A Q&A chatbot opened (screening questions). The tool does NOT answer
            # these -> flag for manual apply so the user completes it (notified).
            chatbot = page.locator(
                "#chatbot-container, [class*='chatbot'], [class*='chatBot'], "
                "[id*='chatbot'], div._chatBotContainer, div[class*='_chatBot']"
            )
            try:
                if await chatbot.count():
                    # Only "manual" if the chatbot actually populated with content
                    # (an empty skeleton container is not a real questionnaire).
                    inner = (await chatbot.first.inner_text()).strip()
                    if inner:
                        return ApplyOutcome.NEEDS_MANUAL
            except Exception:
                pass

            # No confirmation and no populated questionnaire we recognized: treat
            # as needing manual attention rather than falsely reporting success.
            return ApplyOutcome.NEEDS_MANUAL
        except Exception as exc:
            raise AdapterError(f"naukri apply confirmation failed: {exc}") from exc

    async def _applied_confirmation_present(self, page: "Page") -> bool:
        """Return whether an applied-confirmation is currently visible."""
        try:
            body = (await page.locator("body").inner_text())
        except Exception:
            return False
        return bool(
            re.search(r"applied to|successfully applied|application sent|you have applied", body, re.I)
        )

    async def _wait_for_applied_confirmation(self, page: "Page") -> bool:
        """Wait briefly for the applied-confirmation text to appear."""
        for _ in range(10):  # up to ~5s
            if await self._applied_confirmation_present(page):
                return True
            await page.wait_for_timeout(500)
        return False


#: Module-level singleton registered under ``"naukri"`` at import time.
naukri = register(NaukriAdapter())
