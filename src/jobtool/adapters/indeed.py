"""Indeed platform adapter (conservative auto-apply).

Concentrates all Indeed-specific knowledge in one module: the login URL, how a
Unique_Job_ID is parsed from an Indeed job URL (the ``jk`` job-key query param),
and how search / auth / apply are driven via invariant locators (Req 9.1).

Apply policy (user decision -- "conservative auto-apply")
---------------------------------------------------------
Indeed only auto-applies to native "Indeed Apply" (a.k.a. "Easily apply") jobs
that complete in a single confirmation step. Anything else is flagged
:attr:`ApplyOutcome.NEEDS_MANUAL` so the user is notified with the link and
applies by hand:

  * "Apply now" that routes to the company site / an ATS (Workday, Greenhouse,
    ...) -> NEEDS_MANUAL (off-platform).
  * An Indeed Apply flow that opens a multi-step questionnaire / resume-review
    modal (fields we do not auto-fill) -> NEEDS_MANUAL.
  * No apply control found -> PARSE_FAILED.

This mirrors the Naukri decision (Q&A chatbot / company-site jobs are notified,
not auto-answered) and keeps the account-ban blast radius small.

Locator policy (Req 9.1): elements are located via role/text/label helpers; no
deep CSS or hashed-class chains. ``parse_job_id`` is pure (no I/O / no browser).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator
from urllib.parse import parse_qs, quote_plus, urlsplit

from jobtool.adapters.base import AdapterError
from jobtool.adapters.registry import register
from jobtool.core.models import ApplyOutcome, JobListing, SearchPrefs

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps Playwright import lazy
    from playwright.async_api import Locator, Page

__all__ = ["IndeedAdapter", "indeed"]

log = logging.getLogger("jobtool")

# An Indeed job URL carries its canonical id in the ``jk`` (job key) query param:
#   https://in.indeed.com/viewjob?jk=fd5fae9c8825702b&...   -> "fd5fae9c8825702b"
# Some result links instead embed it as ``/rc/clk?jk=...`` or a ``jk=`` fragment
# inside the href. The job key is a 10-16 char hex token.
_JK_RE = re.compile(r"\b([0-9a-f]{10,16})\b", re.IGNORECASE)


class IndeedAdapter:
    """Adapter for indeed.com (structurally satisfies ``PlatformAdapter``)."""

    name = "indeed"
    login_url = "https://secure.indeed.com/account/login"

    #: Indeed sits behind Cloudflare, whose cf_clearance token + device
    #: fingerprint are tied to a specific browser profile. The engine opens a
    #: persistent context at ``state/indeed_profile`` (the one the user cleared
    #: the challenge in during login) instead of a storage_state context, so the
    #: scheduled Run reuses that trusted profile.
    uses_persistent_profile = True

    #: India site host; Indeed localizes by TLD/subdomain.
    _BASE = "https://in.indeed.com"
    _ACTION_TIMEOUT_MS = 15_000

    # -- Pure URL parsing ---------------------------------------------------

    def parse_job_id(self, url: str) -> str:
        """Extract Indeed's Unique_Job_ID (the ``jk`` job key) from ``url``.

        Pure and deterministic (Req 4.2): the job key is read from the ``jk``
        query param when present, else from a ``jk=`` fragment anywhere in the
        URL, so tracking params (``tk``, ``from``, ``q``, ``l`` ...) never change
        the result. Equivalent URLs map to the same id.

        Raises :class:`ValueError` when no job key can be parsed, so the engine
        records a deterministic FAILED_PARSING.
        """
        if not url or not url.strip():
            raise ValueError("cannot parse job id from empty url")

        parts = urlsplit(url.strip())
        # (1) explicit ``jk`` query param (the canonical shape).
        qs = parse_qs(parts.query)
        jk = qs.get("jk", [None])[0]
        if jk and _JK_RE.fullmatch(jk):
            return jk.lower()

        # (2) a ``jk=<key>`` embedded anywhere (e.g. nested redirect URLs).
        m = re.search(r"jk=([0-9a-f]{10,16})", url, re.IGNORECASE)
        if m:
            return m.group(1).lower()

        raise ValueError(f"could not parse an Indeed job key from url: {url!r}")

    # -- Search -------------------------------------------------------------

    async def search(
        self, page: "Page", prefs: SearchPrefs
    ) -> AsyncIterator[JobListing]:
        """Yield listings matching ``prefs`` from Indeed search results.

        Builds a ``/jobs?q=&l=&sort=date&fromage=<days>`` query from
        :class:`SearchPrefs` (sorted by date so each Run sees fresh postings),
        then reads the result cards. Every listing is snapshotted BEFORE yielding
        (the engine navigates the page away per job, which would otherwise
        invalidate live card locators -- same lesson as the Naukri adapter).

        Raises :class:`AdapterError` on a selector/navigation failure so the
        engine marks Indeed Degraded (Req 9.2).
        """
        try:
            await self._run_search(page, prefs)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(f"indeed search failed: {exc}") from exc

        # Result cards: each job card exposes a title anchor whose href is a
        # /viewjob?jk=... (or /rc/clk?jk=...) link. Locate by that stable href
        # shape rather than hashed class names.
        cards = page.locator("a[href*='viewjob?jk='], a[href*='/rc/clk?jk=']")
        try:
            count = await cards.count()
        except Exception as exc:
            raise AdapterError(f"indeed results enumeration failed: {exc}") from exc

        snapshot: list[JobListing] = []
        seen: set[str] = set()
        for i in range(count):
            listing = await self._read_card(cards.nth(i))
            if listing is not None and listing.job_id not in seen:
                seen.add(listing.job_id)
                snapshot.append(listing)
        for listing in snapshot:
            yield listing

    async def _run_search(self, page: "Page", prefs: SearchPrefs) -> None:
        """Navigate the Indeed results page built from ``prefs`` (sorted by date)."""
        q = quote_plus(" ".join(prefs.keywords).strip())
        loc = quote_plus(" ".join(prefs.locations).strip())
        url = f"{self._BASE}/jobs?q={q}&l={loc}&sort=date"
        if getattr(prefs, "max_job_age_days", 0):
            url += f"&fromage={int(prefs.max_job_age_days)}"
        try:
            await page.goto(url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(2_000)
        except Exception as exc:
            raise AdapterError(f"indeed search navigation failed: {exc}") from exc

        # A Cloudflare / bot "verify you are human" interstitial means we cannot
        # read results this Run; surface as Degraded rather than silently empty.
        try:
            body = (await page.locator("body").inner_text())[:400]
        except Exception:
            body = ""
        if re.search(r"verify you are human|additional verification|unusual traffic", body, re.I):
            raise AdapterError("indeed presented a bot-verification interstitial")

        await self._dismiss_popups(page)

    async def _dismiss_popups(self, page: "Page") -> None:
        """Best-effort close of Indeed's cookie / email-signup overlays."""
        for name in ("Accept all", "Accept All", "Accept", "No thanks", "Close"):
            btn = page.get_by_role("button", name=name)
            try:
                if await btn.count():
                    await btn.first.click(timeout=3_000)
                    await page.wait_for_timeout(300)
            except Exception:
                continue

    async def _read_card(self, card: "Locator") -> JobListing | None:
        """Build a :class:`JobListing` from one result-card title anchor."""
        try:
            href = await card.get_attribute("href")
            if not href:
                return None
            url = href if href.startswith("http") else f"{self._BASE}{href}"
            try:
                job_id = self.parse_job_id(url)
            except ValueError:
                return None
            # Normalize to the canonical viewjob URL so dedup + apply are stable.
            canonical = f"{self._BASE}/viewjob?jk={job_id}"
            title = None
            try:
                title = (await card.inner_text()).strip() or None
            except Exception:
                pass
            return JobListing(
                url=canonical,
                job_id=job_id,
                title=title,
                company=None,
                description=title or "",
            )
        except Exception:
            return None

    # -- Job description fetch (for the LLM fit-gate) -----------------------

    async def fetch_description(self, page: "Page", listing: JobListing) -> str:
        """Return the full job-description text for ``listing`` (LLM fit-gate).

        The engine calls this before gating. Indeed renders the real description
        inside ``#jobDescriptionText`` on the viewjob page; reading the whole page
        body instead would feed the LLM cookie/nav/Cloudflare chrome (which caused
        "job details missing" low-confidence guesses). We navigate to the viewjob
        page and read that container, falling back to the job title container plus
        the body text if the specific element is absent.

        Returns an empty string on any failure so the engine falls back to the
        search-card text rather than crashing the gate.
        """
        try:
            await page.goto(listing.url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(1_500)
        except Exception:
            return ""

        # Bot wall -> no usable description; let the gate fall back.
        try:
            head = (await page.locator("body").inner_text())[:300]
        except Exception:
            head = ""
        if re.search(r"verify you are human|additional verification", head, re.I):
            return ""

        parts: list[str] = []
        # Job title (gives the role/seniority signal explicitly).
        try:
            title_el = page.locator("h1, h2").first
            if await title_el.count():
                t = (await title_el.inner_text()).strip()
                if t:
                    parts.append(t)
        except Exception:
            pass
        # The real description container.
        for sel in ("#jobDescriptionText", "[id='jobDescriptionText']", "div.jobsearch-JobComponent-description"):
            try:
                el = page.locator(sel).first
                if await el.count():
                    body = (await el.inner_text()).strip()
                    if body:
                        parts.append(body)
                        break
            except Exception:
                continue

        text_out = "\n".join(parts).strip()
        if text_out:
            return text_out[:6000]
        # Last resort: whole-body text (better than nothing for the gate).
        try:
            return (await page.locator("body").inner_text())[:6000]
        except Exception:
            return ""

    # -- Authentication probe ----------------------------------------------

    async def is_authenticated(self, page: "Page") -> bool:
        """Report whether the current session is logged in to Indeed.

        Probes the account page for a signed-in affordance. Never raises: a probe
        failure is treated as "not authenticated" so the engine requests a
        session-expiry alert (Req 1.5) rather than crashing.
        """
        try:
            await page.goto(f"{self._BASE}/", wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(2_000)
        except Exception:
            return False

        try:
            body = (await page.locator("body").inner_text())[:400]
            if re.search(r"verify you are human|additional verification", body, re.I):
                return False
        except Exception:
            pass

        try:
            # Signed-in users see a "Sign out"/account affordance and NOT a
            # prominent "Sign in" link.
            signed_in = page.get_by_role("link", name=re.compile(r"sign out|my profile|account", re.I))
            if await signed_in.count():
                return True
            menu = page.get_by_role("button", name=re.compile(r"account|profile", re.I))
            if await menu.count():
                return True
            # Fallback: absence of a "Sign in" affordance implies a live session.
            sign_in = page.get_by_role("link", name=re.compile(r"^\s*sign in\b", re.I))
            return (await sign_in.count()) == 0
        except Exception:
            return False

    # -- Apply (conservative) ----------------------------------------------

    async def apply(
        self, page: "Page", listing: JobListing, resume_path: Path
    ) -> ApplyOutcome:
        """Attempt a conservative in-platform apply for ``listing`` on Indeed.

        Only native "Indeed Apply" ("Easily apply") jobs that complete in a single
        confirmation step are auto-applied. Company-site / ATS redirects and any
        multi-step questionnaire flow are flagged NEEDS_MANUAL (user notified).

        Raises :class:`AdapterError` only on a navigation/selector-interaction
        failure (-> Degraded, Req 9.2).
        """
        try:
            await page.goto(listing.url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
            except Exception:
                pass
            await page.wait_for_timeout(2_000)
        except Exception as exc:
            raise AdapterError(f"indeed apply navigation failed: {exc}") from exc

        # A bot-verification wall -> cannot act -> Degraded.
        try:
            body = (await page.locator("body").inner_text())
        except Exception:
            body = ""
        if re.search(r"verify you are human|additional verification", body, re.I):
            raise AdapterError("indeed presented a bot-verification interstitial on apply")

        # Already applied? Indeed shows an "applied" state on revisit.
        if re.search(r"you(?:'ve| have) applied|application submitted|applied on", body, re.I):
            return ApplyOutcome.APPLIED

        try:
            # Native Indeed Apply is labelled "Easily apply" / "Apply now" and is
            # backed by the indeed-apply widget. A plain "Apply on company site"
            # (or any button that is NOT the Indeed Apply widget) routes off-site.
            easy = page.get_by_role("button", name=re.compile(r"easily apply|apply now", re.I))
            company_site = page.get_by_role(
                "link", name=re.compile(r"apply on company site|apply on company website", re.I)
            )
            if await company_site.count() and (await easy.count()) == 0:
                return ApplyOutcome.NEEDS_MANUAL
            if await easy.count() == 0:
                # No recognizable apply control at all.
                return ApplyOutcome.PARSE_FAILED

            before_host = urlsplit(page.url).netloc
            await easy.first.click(timeout=self._ACTION_TIMEOUT_MS)
            await page.wait_for_timeout(3_000)
        except Exception as exc:
            raise AdapterError(f"indeed apply interaction failed: {exc}") from exc

        try:
            # If the click left Indeed (opened the company/ATS), it's manual.
            if "indeed.com" not in urlsplit(page.url).netloc:
                return ApplyOutcome.NEEDS_MANUAL

            # The Indeed Apply flow opens a form (smartapply.indeed.com or an
            # in-page modal). We do NOT auto-fill unknown questionnaire fields:
            # if a multi-step form / questions appear, flag for manual apply.
            form_text = ""
            try:
                form_text = (await page.locator("body").inner_text())
            except Exception:
                pass

            if re.search(r"application submitted|your application has been submitted|applied", form_text, re.I):
                return ApplyOutcome.APPLIED

            # A questionnaire / continue step we don't auto-complete.
            if re.search(r"continue|next|answer the following|screening question|add your resume", form_text, re.I):
                return ApplyOutcome.NEEDS_MANUAL

            # No explicit confirmation: do not falsely report success.
            return ApplyOutcome.NEEDS_MANUAL
        except Exception as exc:
            raise AdapterError(f"indeed apply confirmation failed: {exc}") from exc


#: Module-level singleton registered under ``"indeed"`` at import time.
indeed = register(IndeedAdapter())
