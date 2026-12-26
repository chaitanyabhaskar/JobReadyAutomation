"""Integration tests for the Naukri and LinkedIn adapters' ``search`` / ``apply``.

These exercise the *real* adapter code paths end-to-end against saved HTML
fixtures, with **no live site and no network**. The adapters locate elements via
Playwright's accessibility-tree locators (``get_by_role`` / ``get_by_text`` /
``get_by_label`` / relative ``filter``), so the tests drive a real Playwright
``chromium`` page whose content is loaded from a local fixture file.

How the "no live site" guarantee is met
---------------------------------------
``search`` / ``apply`` call ``page.goto("https://www.<platform>.com/...")``
internally. We never let that reach the network: each adapter is driven through a
thin :class:`_FixturePage` proxy that overrides **only** ``goto`` to swap in the
fixture HTML via ``page.set_content(...)``. Every other attribute (``get_by_role``,
``wait_for_load_state``, ``url`` ...) passes straight through to the genuine
Playwright page, so the locator behaviour under test is exactly the production
behaviour. No ``http``/``https`` request is ever issued.

If the Playwright browser binary is unavailable in the environment, the whole
module is skipped (rather than falsely failing) with an actionable message.

Covered for each adapter (Requirements 4.1, 4.7, 6.5):
  * ``search``  - a fixture results page yields the expected ``JobListing``(s)
    with parsed ``job_id`` / ``title``; a malformed card is skipped.
  * ``apply``   - APPLIED on an in-platform (easy-apply) + confirmation fixture;
    NOT_APPLICABLE on an off-platform / questionnaire fixture; PARSE_FAILED when
    the apply control is absent.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Make ``src/`` importable (mirrors tests/conftest.py; harmless if already set).
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from jobtool.adapters.linkedin import LinkedInAdapter
from jobtool.adapters.naukri import NaukriAdapter
from jobtool.core.models import ApplyOutcome, JobListing, SearchPrefs

pytestmark = pytest.mark.integration

# Playwright's async API is imported lazily / guarded so this module is skipped
# cleanly when Playwright (or its browser binary) is unavailable.
async_playwright = pytest.importorskip(
    "playwright.async_api", reason="Playwright is required for adapter integration tests"
).async_playwright

_FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _fixture_html(name: str) -> str:
    """Read a saved HTML fixture by file name."""
    return (_FIXTURES / name).read_text(encoding="utf-8")


class _FixturePage:
    """Proxy around a real Playwright ``Page`` that serves local fixtures.

    Only :meth:`goto` is overridden: instead of navigating to the live URL the
    adapter requests, it loads the fixture HTML into the page via
    ``set_content``. All other access is delegated to the wrapped page, so the
    adapters run against genuine Playwright locators without touching the network.
    """

    def __init__(self, page, html: str) -> None:
        self._page = page
        self._html = html
        # Some adapters read ``page.url`` (e.g. auth probes); keep it plausible.
        self.url = "about:blank"

    async def goto(self, url: str, **_kwargs):  # noqa: D401 - matches Page.goto
        await self._page.set_content(self._html, wait_until="domcontentloaded")
        self.url = url
        return None

    def __getattr__(self, name):
        # Delegate every non-overridden attribute to the real page.
        return getattr(self._page, name)


@pytest.fixture
async def chromium_page():
    """Yield a fresh real Playwright chromium page, skipping if unlaunchable."""
    try:
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch()
            except Exception as exc:  # browser binary not installed, etc.
                pytest.skip(f"Playwright chromium is unavailable: {exc}")
            page = await browser.new_page()
            try:
                yield page
            finally:
                await browser.close()
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"Playwright could not start: {exc}")


@pytest.fixture
def resume_file(tmp_path) -> Path:
    """A real (dummy) resume file so ``set_input_files`` succeeds on apply."""
    path = tmp_path / "resume.docx"
    path.write_bytes(b"PK\x03\x04 dummy docx content")
    return path


async def _collect_search(adapter, page, html: str, prefs: SearchPrefs):
    """Drive ``adapter.search`` against ``html`` and collect the listings."""
    proxy = _FixturePage(page, html)
    return [listing async for listing in adapter.search(proxy, prefs)]


async def _run_apply(adapter, page, html: str, listing: JobListing, resume: Path):
    """Drive ``adapter.apply`` against ``html`` and return the outcome."""
    proxy = _FixturePage(page, html)
    return await adapter.apply(proxy, listing, resume)


# ---------------------------------------------------------------------------
# Naukri
# ---------------------------------------------------------------------------


class TestNaukriSearch:
    async def test_yields_parsed_listings_and_skips_malformed_card(self, chromium_page):
        """search() yields a JobListing per valid card with parsed id/title, and
        skips the malformed card. (Req 4.1, 6.5)"""
        adapter = NaukriAdapter()
        prefs = SearchPrefs(keywords=["python"], locations=["Bengaluru"])
        listings = await _collect_search(
            adapter, chromium_page, _fixture_html("naukri_search_results.html"), prefs
        )

        # Three cards in the fixture; the middle (/about-us) one is unparseable
        # and must be skipped, leaving exactly the two real jobs.
        assert len(listings) == 2
        by_id = {l.job_id: l for l in listings}
        assert set(by_id) == {"240124500123", "991234567890"}
        assert by_id["240124500123"].title == "Backend Engineer"
        assert by_id["240124500123"].company == "Acme Corp"
        assert by_id["991234567890"].title == "Data Scientist"
        assert by_id["991234567890"].company == "Globex"
        # Each yielded listing has a non-empty, Naukri-origin URL.
        assert all(l.url.startswith("https://www.naukri.com/") for l in listings)


class TestNaukriApply:
    @pytest.fixture
    def listing(self) -> JobListing:
        return JobListing(
            url="https://www.naukri.com/job-listings-backend-engineer-acme-240124500123",
            job_id="240124500123",
            title="Backend Engineer",
            company="Acme Corp",
            description="",
        )

    async def test_applied_on_in_platform_apply_with_confirmation(
        self, chromium_page, listing, resume_file
    ):
        """In-platform Apply + visible confirmation -> APPLIED. (Req 4.1)"""
        outcome = await _run_apply(
            NaukriAdapter(),
            chromium_page,
            _fixture_html("naukri_apply_applied.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.APPLIED

    async def test_not_applicable_on_questionnaire(
        self, chromium_page, listing, resume_file
    ):
        """Apply opens a questionnaire step -> NEEDS_MANUAL (user notified). (Req 4.7)"""
        outcome = await _run_apply(
            NaukriAdapter(),
            chromium_page,
            _fixture_html("naukri_apply_questionnaire.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.NEEDS_MANUAL

    async def test_not_applicable_on_off_platform(
        self, chromium_page, listing, resume_file
    ):
        """"Apply on company site" (off-platform) -> NEEDS_MANUAL (user notified). (Req 4.7)"""
        outcome = await _run_apply(
            NaukriAdapter(),
            chromium_page,
            _fixture_html("naukri_apply_offplatform.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.NEEDS_MANUAL

    async def test_parse_failed_when_apply_control_absent(
        self, chromium_page, listing, resume_file
    ):
        """No apply control at all -> PARSE_FAILED. (Req 4.7, 6.5)"""
        outcome = await _run_apply(
            NaukriAdapter(),
            chromium_page,
            _fixture_html("naukri_apply_no_control.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.PARSE_FAILED


# ---------------------------------------------------------------------------
# LinkedIn
# ---------------------------------------------------------------------------


class TestLinkedInSearch:
    async def test_yields_parsed_listings_and_skips_malformed_card(self, chromium_page):
        """search() yields a JobListing per valid card with parsed id/title, and
        skips the malformed card. (Req 4.1, 6.5)"""
        adapter = LinkedInAdapter()
        prefs = SearchPrefs(keywords=["python"], locations=["Remote"])
        listings = await _collect_search(
            adapter, chromium_page, _fixture_html("linkedin_search_results.html"), prefs
        )

        # Three cards; the /help/ one is unparseable and must be skipped.
        assert len(listings) == 2
        by_id = {l.job_id: l for l in listings}
        assert set(by_id) == {"3812345678", "3998877665"}
        assert by_id["3812345678"].title == "Senior Backend Engineer"
        assert by_id["3812345678"].company == "Acme"
        assert by_id["3998877665"].title == "Data Scientist"
        assert by_id["3998877665"].company == "Globex"
        assert all(l.url.startswith("https://www.linkedin.com/") for l in listings)


class TestLinkedInApply:
    @pytest.fixture
    def listing(self) -> JobListing:
        return JobListing(
            url="https://www.linkedin.com/jobs/view/3812345678/",
            job_id="3812345678",
            title="Senior Backend Engineer",
            company="Acme",
            description="",
        )

    async def test_applied_on_easy_apply_with_confirmation(
        self, chromium_page, listing, resume_file
    ):
        """Single-step Easy Apply + confirmation -> APPLIED. (Req 4.1)"""
        outcome = await _run_apply(
            LinkedInAdapter(),
            chromium_page,
            _fixture_html("linkedin_apply_easy.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.APPLIED

    async def test_not_applicable_on_multi_step_questionnaire(
        self, chromium_page, listing, resume_file
    ):
        """Multi-step Easy Apply (Next/Review) -> NOT_APPLICABLE. (Req 4.7)"""
        outcome = await _run_apply(
            LinkedInAdapter(),
            chromium_page,
            _fixture_html("linkedin_apply_questionnaire.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.NOT_APPLICABLE

    async def test_not_applicable_on_off_platform(
        self, chromium_page, listing, resume_file
    ):
        """"Apply on company website" (off-platform) -> NOT_APPLICABLE. (Req 4.7)"""
        outcome = await _run_apply(
            LinkedInAdapter(),
            chromium_page,
            _fixture_html("linkedin_apply_offplatform.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.NOT_APPLICABLE

    async def test_parse_failed_when_apply_control_absent(
        self, chromium_page, listing, resume_file
    ):
        """No Easy Apply and no external apply link -> PARSE_FAILED. (Req 4.7, 6.5)"""
        outcome = await _run_apply(
            LinkedInAdapter(),
            chromium_page,
            _fixture_html("linkedin_apply_no_control.html"),
            listing,
            resume_file,
        )
        assert outcome is ApplyOutcome.PARSE_FAILED
