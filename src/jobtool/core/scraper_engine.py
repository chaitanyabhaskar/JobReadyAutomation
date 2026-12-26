"""Scraper_Engine: the platform-agnostic Run driver.

The Scraper_Engine orchestrates one Run across the configured Supported_Platforms.
For each platform it drives the per-listing pipeline:

    search -> parse_job_id -> dedup -> cap check -> tailor -> apply -> record -> delay

and isolates every platform's work so a selector/navigation/session fault on one
platform never aborts the Run: the platform is marked Degraded, a debug
screenshot is saved to ``logs/screenshots/``, a warning / session-expiry alert is
requested, and the Run continues with the next platform. :meth:`process_all`
always returns a :class:`RunResults`; it never raises for a per-platform fault.

Pipeline ordering (Req 11.2): tailoring runs *after* the dedup check and the cap
check and *before* ``adapter.apply`` for a listing. Dedup (Req 4.3/4.4) short-
circuits *before* any tailoring or applying so a duplicate is never re-applied.

Testability
-----------
Every collaborator is injected: the adapter ``registry`` (defaults to the global
:data:`jobtool.adapters.registry.REGISTRY`), the :class:`Session_Manager`, the
:class:`Tracker`, the :class:`Resume_Tailor`, the Playwright ``browser``, the
search ``prefs``, the per-platform ``caps``, and an optional ``notifier`` hook.
Alerts are also accumulated on the returned :class:`RunResults`, so unit and
property tests can drive the engine with fakes and assert on structured results
without a browser, a notifier, or the filesystem (screenshot capture degrades
gracefully when the page/layout cannot produce one).

Traceability:
    - Req 1.5: expired/rejected session -> Degraded + session-expiry alert, continue.
    - Req 2.2, 2.4: process only the configured, supported platforms.
    - Req 4.1, 4.3, 4.4: search listings; dedup writes SKIPPED_DUPLICATE and skips.
    - Req 4.7: NOT_APPLICABLE / external questionnaire -> not-completed status.
    - Req 5.2: stop a platform once its Daily_Cap is reached.
    - Req 6.1, 6.5: write an Application_Record per processed listing.
    - Req 9.2, 9.3: selector/navigation fault -> Degraded + screenshot + warning,
      Run completes for the remaining platforms and never crashes.
    - Req 11.2, 11.5, 11.6: tailor after dedup/cap and before apply; record the
      resume reference and the fallback flag.
"""

from __future__ import annotations

import csv
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Mapping, Optional

from jobtool.core.company_guard import (
    DEFAULT_BLOCKED_TITLE_KEYWORDS,
    check_role_level_fit,
    is_anonymous_company,
    is_blocked_company,
    normalize_company_name,
)
from jobtool.core.humanize import humanized_delay
from jobtool.core.models import (
    ApplicationRecord,
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Status,
)
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.core.session_manager import NoSessionError, Session_Manager
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout, build_layout
from jobtool.io.logging_setup import LOGGER_NAME

if TYPE_CHECKING:  # pragma: no cover - typing only
    from playwright.async_api import Browser, BrowserContext, Page

    from jobtool.adapters.base import PlatformAdapter

log = logging.getLogger(LOGGER_NAME)


def _default_registry() -> Mapping[str, "PlatformAdapter"]:
    """Return the global adapter registry, imported lazily.

    The import is deferred to call time so importing this module (and the
    ``jobtool.core`` package) never triggers the ``jobtool.adapters`` package,
    whose ``base`` module imports back into ``jobtool.core`` -- a top-level import
    here would form an initialization cycle.
    """
    # Import the concrete adapter modules so their module-level ``register(...)``
    # calls run and populate the REGISTRY. Importing only ``registry`` would
    # return an EMPTY registry (the adapters self-register on their own import),
    # which would make the engine skip every platform as "no registered adapter".
    import jobtool.adapters.naukri  # noqa: F401 - registers the Naukri adapter
    import jobtool.adapters.linkedin  # noqa: F401 - registers the LinkedIn adapter
    import jobtool.adapters.indeed  # noqa: F401 - registers the Indeed adapter
    from jobtool.adapters.registry import REGISTRY

    return REGISTRY


def _adapter_error_type() -> type[Exception]:
    """Return the :class:`AdapterError` type, imported lazily (see above)."""
    from jobtool.adapters.base import AdapterError

    return AdapterError


__all__ = [
    "SessionExpired",
    "AlertKind",
    "AlertRequest",
    "RunResults",
    "ManualJob",
    "Scraper_Engine",
]


class SessionExpired(RuntimeError):
    """Raised when a platform's session is expired/rejected during a Run.

    Signals the engine to mark the platform Degraded and request a session-expiry
    alert, then continue with the remaining platforms (Req 1.5). It carries the
    platform name so the fault handler can attribute the alert correctly.
    """

    def __init__(self, platform: str) -> None:
        self.platform = platform
        super().__init__(f"session expired or rejected for platform {platform!r}")


class AlertKind(str, Enum):
    """The kind of alert a Degraded platform requests from the Notifier."""

    #: Expired/rejected session (Req 1.5) -> session-expiry alert.
    SESSION_EXPIRY = "SESSION_EXPIRY"
    #: Selector/navigation fault (Req 9.2) -> warning alert.
    WARNING = "WARNING"


@dataclass
class AlertRequest:
    """A request for the Notifier to send a per-platform alert.

    Accumulated on :class:`RunResults` (and optionally dispatched to an injected
    notifier hook) so the Run entrypoint / tests can route alerts without the
    engine depending on a concrete Notifier.
    """

    platform: str
    kind: AlertKind
    message: str
    #: Path to the debug screenshot captured for the fault, when one was saved.
    screenshot_path: Optional[Path] = None


@dataclass
class ManualJob:
    """A job the tool could not auto-apply to (Q&A chatbot or company-site
    redirect). The user is notified with the link to apply by hand."""

    title: str
    company: str
    url: str


@dataclass
class RunResults:
    """Aggregate counters and per-platform outcomes for a single Run.

    ``scanned`` / ``applied`` / ``skipped`` feed the Run-summary notification
    (Req 10.2). ``degraded`` lists the platforms marked Degraded during the Run,
    and ``alerts`` collects the alert requests the Run should dispatch (Req 1.5,
    9.2) so the entrypoint can forward them to the Notifier.
    """

    scanned: int = 0
    applied: int = 0
    skipped: int = 0
    degraded: list[str] = field(default_factory=list)
    alerts: list[AlertRequest] = field(default_factory=list)
    #: Jobs flagged for manual apply (Q&A / company-site). The entrypoint
    #: sends the user a WhatsApp message with each job's link.
    manual_jobs: list["ManualJob"] = field(default_factory=list)


#: Signature of the optional notifier hook: receives each :class:`AlertRequest`
#: as it is raised. May be sync or async; the engine awaits an awaitable result.
NotifierHook = Callable[[AlertRequest], Optional[Awaitable[None]]]

#: Mapping of adapter apply outcomes to the Tracker status recorded for them.
#: APPLIED -> APPLIED; NOT_APPLICABLE (external questionnaire / off-platform,
#: Req 4.7) -> NOT_COMPLETED; PARSE_FAILED -> FAILED_PARSING.
_OUTCOME_STATUS: dict[ApplyOutcome, Status] = {
    ApplyOutcome.APPLIED: Status.APPLIED,
    ApplyOutcome.NOT_APPLICABLE: Status.NOT_COMPLETED,
    ApplyOutcome.PARSE_FAILED: Status.FAILED_PARSING,
    ApplyOutcome.NEEDS_MANUAL: Status.MANUAL_APPLY,
}


class Scraper_Engine:
    """Platform-agnostic driver for one Run (Req 2.2, 2.4, 9.2, 9.3).

    Parameters
    ----------
    config:
        Validated :class:`~jobtool.core.models.Config`. Supplies the configured
        ``platforms`` list, the search ``prefs``, and the per-platform
        ``daily_caps`` unless those are overridden by the explicit arguments.
    session_manager:
        Creates a browser context seeded from each platform's Storage_State.
    tracker:
        Reads/writes the Tracker_CSV (dedup, cap counting, record writes).
    resume_tailor:
        Produces a tailored resume per listing (after dedup/cap, before apply).
    browser:
        Live Playwright ``Browser``. Optional so tests can drive the engine with
        a fake Session_Manager that ignores it.
    registry:
        Adapter registry (platform name -> adapter). Defaults to the global
        :data:`jobtool.adapters.registry.REGISTRY`; injectable for tests.
    prefs:
        Search preferences. Defaults to ``config.search_preferences``.
    caps:
        Per-platform Daily_Cap mapping. Defaults to ``config.daily_caps``.
    notifier:
        Optional hook invoked with each :class:`AlertRequest` as it is raised.
        Alerts are always also accumulated on the returned :class:`RunResults`.
    layout:
        Resolved on-disk :class:`~jobtool.io.layout.Layout`, used to locate
        ``logs/screenshots/`` for debug screenshots. Defaults to the standard
        layout.
    """

    def __init__(
        self,
        config: Config,
        session_manager: Session_Manager,
        tracker: Tracker,
        resume_tailor: Resume_Tailor,
        browser: "Browser | None" = None,
        *,
        registry: Mapping[str, PlatformAdapter] | None = None,
        prefs: SearchPrefs | None = None,
        caps: Mapping[str, int] | None = None,
        notifier: NotifierHook | None = None,
        layout: Layout | None = None,
        llm: object | None = None,
    ) -> None:
        self.config = config
        self.sessions = session_manager
        self.tracker = tracker
        self.tailor = resume_tailor
        self.browser = browser
        self.registry: Mapping[str, "PlatformAdapter"] = (
            registry if registry is not None else _default_registry()
        )
        self.prefs = prefs if prefs is not None else config.search_preferences
        self.caps: Mapping[str, int] = caps if caps is not None else config.daily_caps
        self.notifier = notifier
        self.layout = layout if layout is not None else build_layout()
        self.results = RunResults()

        # LLM fit-gate: an injected client, or a default GeminiClient when the
        # config enables the LLM. When unavailable (no key / disabled), the gate
        # is conservative -- see ``_llm_fit_ok``.
        self.confidence_threshold = float(getattr(config, "confidence_threshold", 0.7))
        self.candidate_profile = getattr(config, "candidate_profile", "") or ""
        self.max_applications_per_company = int(getattr(config, "max_applications_per_company", 1))
        self.company_cooldown_days = int(getattr(config, "company_cooldown_days", 30))
        self.skip_previously_evaluated = bool(getattr(config, "skip_previously_evaluated", True))
        self.max_required_experience_years = int(getattr(config, "max_required_experience_years", 5))
        configured_blocked = getattr(config, "blocked_title_keywords", None)
        self.blocked_title_keywords = (
            list(configured_blocked)
            if configured_blocked
            else list(DEFAULT_BLOCKED_TITLE_KEYWORDS)
        )
        self.blocked_companies = list(getattr(config, "blocked_companies", None) or [])
        # In-run company application counter (guards even if a fake tracker is used).
        self._in_run_company_applied: dict[str, int] = {}
        if llm is not None:
            self.llm = llm
        elif getattr(config, "llm_enabled", True):
            from jobtool.core.llm import GeminiClient
            self.llm = GeminiClient()
        else:
            self.llm = None

    # ------------------------------------------------------------------ #
    # Platform selection (Req 2.2, 2.4)
    # ------------------------------------------------------------------ #

    def supported_platforms(self) -> list[str]:
        """Return the configured platforms that have a registered adapter.

        Only platforms listed in ``config.platforms`` *and* present in the
        adapter registry are processed (Req 2.2, 2.4). A configured platform with
        no adapter is skipped and logged rather than crashing the Run; order
        follows the configured list so processing is deterministic.
        """
        selected: list[str] = []
        for platform in self.config.platforms:
            if platform in self.registry:
                selected.append(platform)
            else:
                log.warning(
                    "Configured platform %r has no registered adapter; skipping.",
                    platform,
                )
        return selected

    def cap(self, platform: str) -> int:
        """Return the Daily_Cap for ``platform`` (0 when unconfigured => none)."""
        return int(self.caps.get(platform, 0))

    # ------------------------------------------------------------------ #
    # Run driver (Req 9.2, 9.3: continue-on-failure, never crash)
    # ------------------------------------------------------------------ #

    async def process_all(self) -> RunResults:
        """Process every supported platform, isolating per-platform faults.

        Each platform's processing is wrapped so that any fault -- an expired
        session (:class:`SessionExpired`/:class:`NoSessionError`), a selector or
        navigation failure (:class:`AdapterError`), or any other unexpected
        exception -- marks that platform Degraded, saves a debug screenshot,
        requests the appropriate alert, and lets the Run continue with the next
        platform (Req 9.2, 9.3). The Run always terminates by returning the
        accumulated :class:`RunResults` without an unhandled crash.
        """
        adapter_error = _adapter_error_type()
        for platform in self.supported_platforms():
            page: "Page | None" = None
            context: "BrowserContext | None" = None
            try:
                context, page = await self._open_platform(platform)
                await self._process_platform(platform, page)
            except Exception as exc:  # noqa: BLE001 - isolate any per-platform fault
                # Session faults (expired/rejected, or no saved session) request a
                # session-expiry alert (Req 1.5); selector/navigation faults
                # (AdapterError) and any other unexpected error request a warning
                # alert (Req 9.2). Either way the Run continues (Req 9.3).
                if isinstance(exc, (SessionExpired, NoSessionError)):
                    kind = AlertKind.SESSION_EXPIRY
                else:
                    kind = AlertKind.WARNING
                    if not isinstance(exc, adapter_error):
                        log.debug(
                            "Unexpected (non-AdapterError) fault on %s: %r",
                            platform,
                            exc,
                        )
                await self._mark_degraded(platform, exc, page, kind=kind)
            finally:
                await self._safe_close(context)
        return self.results

    async def _open_platform(
        self, platform: str
    ) -> tuple["BrowserContext", "Page"]:
        """Create the platform's context + page.

        Most platforms seed a fresh context from their saved Storage_State on the
        shared browser. A platform whose adapter sets ``uses_persistent_profile``
        True (e.g. Indeed, behind Cloudflare) is instead opened with a *persistent*
        browser context rooted at ``state/<platform>_profile`` -- the same profile
        the user cleared the Cloudflare challenge in during login -- so the
        ``cf_clearance`` token and device fingerprint carry into the Run.
        """
        adapter = self.registry.get(platform) if hasattr(self.registry, "get") else self.registry[platform]
        if bool(getattr(adapter, "uses_persistent_profile", False)):
            return await self._open_persistent_platform(platform)
        context = await self.sessions.new_context(self.browser, platform)
        page = await context.new_page()
        return context, page

    async def _open_persistent_platform(
        self, platform: str
    ) -> tuple["BrowserContext", "Page"]:
        """Open a persistent-profile context for a Cloudflare-gated platform.

        Launches its own Chrome via ``launch_persistent_context`` on the
        platform's profile dir. Because a persistent context owns its browser
        process (there is no separate ``Browser`` handle), the Playwright
        instance is started here and stopped when the context closes; we attach a
        ``_jobtool_pw_stop`` coroutine-factory to the returned context so
        :meth:`_safe_close` can tear it down.
        """
        from playwright.async_api import async_playwright

        _UA = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
        )
        profile_dir = self.layout.platform_profile_dir(platform)
        profile_dir.mkdir(parents=True, exist_ok=True)

        pw_ctx = async_playwright()
        pw = await pw_ctx.__aenter__()
        launch_kwargs = dict(
            user_data_dir=str(profile_dir),
            headless=False,
            user_agent=_UA,
            locale="en-US",
            timezone_id="Asia/Kolkata",
            viewport={"width": 1366, "height": 768},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = await pw.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
        except Exception:
            context = await pw.chromium.launch_persistent_context(**launch_kwargs)
        await context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});"
            "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
            "window.chrome = window.chrome || { runtime: {} };"
        )

        async def _stop() -> None:
            try:
                await pw_ctx.__aexit__(None, None, None)
            except Exception:
                pass

        # Attach the pw teardown so _safe_close can stop Playwright after closing
        # the persistent context.
        setattr(context, "_jobtool_pw_stop", _stop)
        page = context.pages[0] if context.pages else await context.new_page()
        return context, page

    async def _process_platform(self, platform: str, page: "Page") -> None:
        """Drive the per-listing pipeline for a single platform.

        Verifies authentication first (raising :class:`SessionExpired` so an
        invalid session Degrades the platform and triggers a session-expiry
        alert, Req 1.5), then iterates the adapter's search results applying the
        dedup / cap / tailor / apply / record pipeline (Req 4.1, 4.3, 4.4, 4.7,
        5.2, 6.1, 11.2, 11.5, 11.6). Raising out of this method is caught by
        :meth:`process_all` and converted to a Degraded + alert outcome.
        """
        adapter = self.registry[platform]

        # Inject the configured Q&A chatbot answers onto the adapter if it accepts
        # them (e.g. the Naukri adapter answers post-apply screening questions from
        # ``config.questionnaire_answers``). Harmless for adapters without it.
        answers = getattr(self.config, "questionnaire_answers", None)
        if answers and hasattr(adapter, "questionnaire_answers"):
            try:
                adapter.questionnaire_answers = dict(answers)
            except Exception:
                pass

        if not await adapter.is_authenticated(page):
            raise SessionExpired(platform)

        # Once-per-run profile resume upload: tailor the base resume to the run's
        # primary keywords and upload it to the profile a single time (not per
        # job), so in-platform applies carry a relevant resume. Best-effort: a
        # failure here never aborts the Run.
        await self._maybe_update_profile_resume(platform, page, adapter)

        applied_today = self.tracker.count_applied_today(platform)
        platform_cap = self.cap(platform)

        # Pass 1: the normal keyword search.
        applied_today = await self._process_listings(
            platform, page, adapter, adapter.search(page, self.prefs), applied_today, platform_cap
        )

        # Pass 2: interested-companies, properly company-scoped. Resolve each
        # target company to its Naukri overview page (via the company directory),
        # then read that company's own jobs tab -- NOT a keyword search (which
        # treats a company name as a skill and returns wrong results). Each job
        # still goes through the LLM fit-gate and the shared Daily_Cap.
        targets = [c.strip().lower() for c in getattr(self.config, "target_companies", []) or [] if c.strip()]
        # Explicit, user-supplied Naukri company/jobs URLs (name -> URL). These
        # are preferred over directory resolution because many companies (Oracle,
        # Google, Microsoft, EA, Warner Bros, ...) are not listed in Naukri's
        # company directory. Keys are matched case-insensitively.
        explicit_urls = {
            str(k).strip().lower(): str(url).strip()
            for k, url in (getattr(self.config, "target_company_urls", {}) or {}).items()
            if str(k).strip() and str(url).strip()
        }
        resolve = getattr(adapter, "resolve_company_urls", None)
        search_company_page = getattr(adapter, "search_company_page", None)
        if targets and search_company_page is not None and applied_today < platform_cap:
            # Only pay for the (slow) directory scrape when at least one target
            # lacks an explicit URL and the adapter can resolve the directory.
            needs_directory = any(t not in explicit_urls for t in targets)
            directory: dict[str, str] = {}
            if needs_directory and resolve is not None:
                try:
                    directory = await resolve(page)
                except Exception as exc:  # noqa: BLE001
                    directory = {}
                    log.warning("Company directory resolution failed: %s", exc)
            for target in targets:
                if applied_today >= platform_cap:
                    log.info("Daily cap reached; stopping target-company pass.")
                    break
                # Prefer an explicit URL; otherwise fall back to the directory,
                # matching exact then substring either direction (naming variants).
                overview_url = explicit_urls.get(target)
                if overview_url is None:
                    overview_url = directory.get(target)
                if overview_url is None:
                    for name, url in directory.items():
                        if target in name or name in target:
                            overview_url = url
                            break
                if overview_url is None:
                    log.info(
                        "Target company %r has no explicit URL and was not found in "
                        "the Naukri directory; skipping.",
                        target,
                    )
                    continue
                log.info("Target-company pass: %r -> %s", target, overview_url)
                try:
                    try:
                        listings_iter = search_company_page(page, overview_url, prefs=self.prefs)
                    except TypeError:
                        listings_iter = search_company_page(page, overview_url)
                    applied_today = await self._process_listings(
                        platform, page, adapter, listings_iter, applied_today, platform_cap
                    )
                except Exception as exc:  # noqa: BLE001 - one company must not abort the rest
                    log.warning("Target-company jobs failed for %r: %s", target, exc)

    async def _process_listings(
        self,
        platform: str,
        page: "Page",
        adapter,
        listings_iter,
        applied_today: int,
        platform_cap: int,
    ) -> int:
        """Process a stream of listings through dedup / fit-gate / tailor / apply.

        Shared by the keyword pass and each target-company pass. Returns the
        updated same-day APPLIED count so the caller can enforce the Daily_Cap
        across passes.
        """
        async for listing in listings_iter:
            self.results.scanned += 1

            # Parse the Unique_Job_ID; a parse failure is a non-fatal record
            # (FAILED_PARSING) for this listing, not a platform fault.
            try:
                job_id = adapter.parse_job_id(listing.url)
            except Exception as exc:  # noqa: BLE001 - unparseable id -> record + skip
                log.warning(
                    "Failed to parse job id for %s on %s: %s",
                    listing.url,
                    platform,
                    exc,
                )
                self.tracker.write(
                    self._record(
                        listing,
                        platform,
                        status=Status.FAILED_PARSING,
                        job_id=listing.job_id,
                        resume_reference="",
                        resume_fallback=False,
                    )
                )
                continue

            # Dedup BEFORE any tailoring/applying (Req 4.3, 4.4).
            if self.tracker.has_applied(job_id):
                self.tracker.write(
                    self._record(
                        listing,
                        platform,
                        status=Status.SKIPPED_DUPLICATE,
                        job_id=job_id,
                        resume_reference="",
                        resume_fallback=False,
                    )
                )
                self.results.skipped += 1
                continue

            # Skip previously rejected / manual / unparseable job IDs without
            # re-writing duplicate rows or burning LLM tokens on every Run.
            has_seen = getattr(self.tracker, "has_seen", None)
            if self.skip_previously_evaluated and callable(has_seen) and has_seen(job_id):
                log.debug("Skipping %s (already evaluated in an earlier Run).", job_id)
                self.results.skipped += 1
                continue

            # Daily_Cap: once reached, stop processing (Req 5.2).
            if applied_today >= platform_cap:
                log.info(
                    "Daily cap (%d) reached for %s; stopping.", platform_cap, platform
                )
                break

            # Per-company anti-spam cap & cooldown + duplicate normalized title check.
            company_block_reason = self._company_limit_reason(listing)
            if company_block_reason:
                log.info(
                    "Skipping %s (%s @ %s): %s",
                    job_id,
                    listing.title or "",
                    listing.company or "",
                    company_block_reason,
                )
                self.results.skipped += 1
                continue

            # Deterministic pre-LLM seniority / level / role filter (saves LLM quota
            # and blocks Senior/Lead/Manager/SDET/support/unrelated roles outright).
            # Include the URL slug (with hyphens spaced) because Naukri encodes
            # exact experience bands like "-5-to-9-years-" in the listing URL.
            candidate_years = int(getattr(self.prefs, "experience_years", 0) or 0)
            url_hint = (listing.url or "").replace("-", " ").replace("_", " ")
            pre_text = f"{listing.description or ''}\n{url_hint}"
            pre_ok, pre_reason = check_role_level_fit(
                listing.title,
                pre_text,
                blocked_title_keywords=self.blocked_title_keywords,
                candidate_years=candidate_years,
                max_required_experience_years=self.max_required_experience_years,
            )
            if not pre_ok:
                log.info("Skipping %s (level/role guard): %s", job_id, pre_reason)
                self._log_rejection(platform, job_id, listing, False, 1.0, f"pre-filter: {pre_reason}")
                self.tracker.write(
                    self._record(
                        listing,
                        platform,
                        status=Status.SKIPPED_NOT_FIT,
                        job_id=job_id,
                        resume_reference="",
                        resume_fallback=False,
                    )
                )
                self.results.skipped += 1
                continue

            # LLM fit-gate (after dedup+cap+guards, before tailor/apply).
            full_desc = await self._fetch_job_description(adapter, page, listing)
            fit_ok, fit_reason, fit_apply, fit_conf = self._llm_fit_ok(
                full_desc or listing.description
            )
            if not fit_ok:
                log.info("Skipping %s (not a fit): %s", job_id, fit_reason)
                self._log_rejection(platform, job_id, listing, fit_apply, fit_conf, fit_reason)
                self.tracker.write(
                    self._record(
                        listing,
                        platform,
                        status=Status.SKIPPED_NOT_FIT,
                        job_id=job_id,
                        resume_reference="",
                        resume_fallback=False,
                    )
                )
                self.results.skipped += 1
                continue

            # Tailor AFTER the fit-gate and BEFORE apply (Req 11.2).
            resume_path, used_fallback = self.tailor.tailor(listing)

            outcome = await adapter.apply(page, listing, resume_path)
            status = _OUTCOME_STATUS.get(outcome, Status.NOT_COMPLETED)

            self.tracker.write(
                self._record(
                    listing,
                    platform,
                    status=status,
                    job_id=job_id,
                    resume_reference=str(resume_path),
                    resume_fallback=used_fallback,
                )
            )
            self._record_job_url(job_id, listing.url)

            if outcome is ApplyOutcome.APPLIED:
                applied_today += 1
                self.results.applied += 1
                norm_co = normalize_company_name(listing.company)
                if norm_co and not is_anonymous_company(listing.company):
                    self._in_run_company_applied[norm_co] = (
                        self._in_run_company_applied.get(norm_co, 0) + 1
                    )
            elif outcome is ApplyOutcome.NEEDS_MANUAL:
                self.results.manual_jobs.append(
                    ManualJob(
                        title=listing.title or job_id,
                        company=listing.company or "",
                        url=listing.url,
                    )
                )

            # Humanized inter-application pause (Req 4.5).
            await humanized_delay()

        return applied_today

    # ------------------------------------------------------------------ #
    # Anti-spam company cap & cooldown check
    # ------------------------------------------------------------------ #

    def _company_limit_reason(self, listing: JobListing) -> str:
        """Return a non-empty skip reason if ``listing`` violates company caps/blocklist."""
        company = (listing.company or "").strip()
        if not company:
            return ""
        if is_blocked_company(company, self.blocked_companies):
            return f"blocked company ({normalize_company_name(company)!r})"
        if is_anonymous_company(company):
            return ""
        if self.max_applications_per_company <= 0:
            return ""
        norm_co = normalize_company_name(company)
        if not norm_co:
            return ""

        count_fn = getattr(self.tracker, "count_applied_for_company", None)
        prior_count = 0
        if callable(count_fn):
            prior_count = int(count_fn(company, within_days=self.company_cooldown_days))
        in_run = self._in_run_company_applied.get(norm_co, 0)
        effective = max(prior_count, in_run)
        if effective >= self.max_applications_per_company:
            window = (
                f"in last {self.company_cooldown_days}d"
                if self.company_cooldown_days > 0
                else "total"
            )
            return (
                f"company cap reached ({effective}/{self.max_applications_per_company} "
                f"for {norm_co!r} {window})"
            )

        title_fn = getattr(self.tracker, "has_applied_company_title", None)
        if callable(title_fn) and listing.title and title_fn(
            company, listing.title, within_days=self.company_cooldown_days
        ):
            return f"duplicate role title already applied at {norm_co!r}"
        return ""

    # ------------------------------------------------------------------ #
    # Profile resume upload (once per Run)
    # ------------------------------------------------------------------ #

    async def _maybe_update_profile_resume(self, platform: str, page, adapter) -> None:
        """Upload a tailored resume to the profile once, if enabled/supported.

        Controlled by ``config.update_profile_resume``. Tailors the base resume
        to the run's primary keywords (a representative JobListing) and calls the
        adapter's ``upload_profile_resume``. Best-effort: any failure is logged
        and the Run continues using whatever resume is on the profile.
        """
        if not getattr(self.config, "update_profile_resume", False):
            return
        upload = getattr(adapter, "upload_profile_resume", None)
        if upload is None:
            return
        try:
            from jobtool.core.models import JobListing

            kw = " ".join(self.prefs.keywords)
            rep = JobListing(
                url="profile://run",
                job_id="profile",
                title=" / ".join(self.prefs.keywords[:3]) or "role",
                company="",
                description=f"{kw}. {self.candidate_profile}",
            )
            resume_path, _fallback = self.tailor.tailor(rep)
            ok = await upload(page, resume_path)
            log.info("Profile resume upload on %s: %s", platform, "ok" if ok else "skipped/failed")
        except Exception as exc:  # noqa: BLE001 - never abort the Run
            log.warning("Profile resume upload step failed on %s: %s", platform, exc)

    # ------------------------------------------------------------------ #
    # LLM fit-gate
    # ------------------------------------------------------------------ #

    async def _fetch_job_description(self, adapter, page, listing) -> str:
        """Best-effort fetch of the full job description text for the LLM gate.

        Prefers an adapter-provided ``fetch_description`` if present; otherwise
        navigates to the listing URL and reads the page text. Returns an empty
        string on any failure (the caller falls back to the search-card text).
        """
        fetch = getattr(adapter, "fetch_description", None)
        if fetch is not None:
            try:
                return await fetch(page, listing)
            except Exception as exc:  # noqa: BLE001
                log.debug("adapter.fetch_description failed: %s", exc)
        try:
            await page.goto(listing.url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:
                pass
            await page.wait_for_timeout(1_500)
            return (await page.locator("body").inner_text())[:6000]
        except Exception as exc:  # noqa: BLE001
            log.debug("description fetch failed for %s: %s", listing.url, exc)
            return ""

    def _log_rejection(
        self,
        platform: str,
        job_id: str,
        listing: "JobListing",
        apply_flag: bool | None,
        confidence: float | None,
        reason: str,
    ) -> None:
        """Append one row to ``logs/rejections.csv`` for a fit-gate rejection.

        Best-effort audit trail: lets the user review later whether the LLM is
        rejecting jobs that actually look valid. Never raises -- a logging
        failure must not abort the Run.
        """
        try:
            path = self.layout.rejections_log
            path.parent.mkdir(parents=True, exist_ok=True)
            new_file = not path.exists() or path.stat().st_size == 0
            with path.open("a", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                if new_file:
                    writer.writerow(
                        [
                            "timestamp",
                            "platform",
                            "unique_job_id",
                            "job_title",
                            "company",
                            "llm_apply",
                            "llm_confidence",
                            "reason",
                            "url",
                        ]
                    )
                writer.writerow(
                    [
                        datetime.now().astimezone().isoformat(),
                        platform,
                        job_id,
                        listing.title or "",
                        listing.company or "",
                        "" if apply_flag is None else str(apply_flag),
                        "" if confidence is None else f"{confidence:.2f}",
                        reason,
                        getattr(listing, "url", "") or "",
                    ]
                )
        except Exception as exc:  # noqa: BLE001 - audit logging is best-effort
            log.warning("Failed to write rejection log for %s: %s", job_id, exc)

    def _record_job_url(self, job_id: str, url: str | None) -> None:
        """Persist exact ``job_id -> url`` without altering tracker.csv schema."""
        if not job_id or not url or not url.startswith(("http://", "https://")):
            return
        try:
            path = self.layout.job_urls_json
            path.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, str] = {}
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = {str(k): str(v) for k, v in loaded.items()}
                except Exception:
                    data = {}
            if data.get(job_id) == url:
                return
            data[job_id] = url
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:  # noqa: BLE001 - best-effort cache
            log.debug("Failed to cache job URL for %s: %s", job_id, exc)

    def _llm_fit_ok(self, description: str) -> tuple[bool, str, bool | None, float | None]:
        """Return (apply?, reason, llm_apply, llm_confidence) from the LLM fit-gate.

        When the LLM is disabled or unavailable, the result depends on policy:
        here we DECLINE (return False) so a job is never auto-applied without an
        affirmative fit decision -- matching the user's intent that the LLM gate
        every apply. A clear reason is returned for logging/tracking.
        """
        if self.llm is None:
            return False, "LLM disabled; fit-gate declined", None, None
        from jobtool.core.llm import LLMUnavailable

        try:
            fit = self.llm.score_job_fit(description or "", self.candidate_profile)
        except LLMUnavailable as exc:
            return False, f"LLM unavailable: {exc}", None, None
        except Exception as exc:  # noqa: BLE001 - never crash a Run on the gate
            return False, f"LLM error: {exc}", None, None
        ok = bool(fit.apply) and float(fit.confidence) >= self.confidence_threshold
        reason = f"apply={fit.apply} conf={fit.confidence:.2f} :: {fit.reason}"
        return ok, reason, bool(fit.apply), float(fit.confidence)

    # ------------------------------------------------------------------ #
    # Record construction
    # ------------------------------------------------------------------ #

    @staticmethod
    def _record(
        listing: JobListing,
        platform: str,
        *,
        status: Status,
        job_id: str,
        resume_reference: str,
        resume_fallback: bool,
    ) -> ApplicationRecord:
        """Build an :class:`ApplicationRecord` for ``listing`` (Req 6.1)."""
        return ApplicationRecord(
            job_title=listing.title or "",
            company=listing.company or "",
            platform=platform,
            unique_job_id=job_id,
            timestamp=datetime.now().astimezone().isoformat(),
            status=status,
            resume_reference=resume_reference,
            resume_fallback=resume_fallback,
        )

    # ------------------------------------------------------------------ #
    # Degraded handling (Req 1.5, 9.2, 9.3)
    # ------------------------------------------------------------------ #

    async def _mark_degraded(
        self,
        platform: str,
        error: BaseException,
        page: "Page | None",
        *,
        kind: AlertKind,
    ) -> None:
        """Mark ``platform`` Degraded, screenshot, and request an alert.

        Records the platform in ``results.degraded`` (once), captures a best-
        effort debug screenshot to ``logs/screenshots/`` (Req 9.2), builds the
        appropriate :class:`AlertRequest` (session-expiry for an invalid session,
        Req 1.5; otherwise a warning, Req 9.2), appends it to ``results.alerts``,
        and dispatches it to the injected notifier hook if present. All of this is
        isolated so the Run continues with the next platform (Req 9.3).
        """
        if platform not in self.results.degraded:
            self.results.degraded.append(platform)

        log.warning("Platform %r marked Degraded: %s", platform, error)

        screenshot_path = await self._save_debug_screenshot(platform, page)

        if kind is AlertKind.SESSION_EXPIRY:
            message = f"Session expired or rejected for {platform}: {error}"
        else:
            message = f"{platform} degraded due to a selector/navigation fault: {error}"

        request = AlertRequest(
            platform=platform,
            kind=kind,
            message=message,
            screenshot_path=screenshot_path,
        )
        self.results.alerts.append(request)
        await self._dispatch_alert(request)

    async def _dispatch_alert(self, request: AlertRequest) -> None:
        """Invoke the optional notifier hook, awaiting an async result.

        A failure in the notifier hook must never crash the Run (Req 9.3): any
        exception from the hook is caught and logged.
        """
        if self.notifier is None:
            return
        try:
            result = self.notifier(request)
            if result is not None and hasattr(result, "__await__"):
                await result
        except Exception as exc:  # noqa: BLE001 - notifier failures are non-fatal
            log.warning("Notifier hook raised for %s; ignoring: %s", request.platform, exc)

    async def _save_debug_screenshot(
        self, platform: str, page: "Page | None"
    ) -> Optional[Path]:
        """Save a best-effort debug screenshot to ``logs/screenshots/`` (Req 9.2).

        Returns the screenshot path on success, or ``None`` when no page is
        available or the capture itself fails -- a screenshot failure must not
        turn a recoverable Degraded platform into a crashed Run (Req 9.3).
        """
        if page is None:
            return None
        try:
            screenshots_dir = self.layout.screenshots_dir
            screenshots_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = screenshots_dir / f"{platform}-{stamp}.png"
            await page.screenshot(path=str(path))
            log.info("Saved debug screenshot for %s to %s", platform, path)
            return path
        except Exception as exc:  # noqa: BLE001 - capture failure is non-fatal
            log.warning("Failed to capture debug screenshot for %s: %s", platform, exc)
            return None

    @staticmethod
    async def _safe_close(context: "BrowserContext | None") -> None:
        """Close ``context`` if present, swallowing any close error (Req 9.3)."""
        if context is None:
            return
        try:
            await context.close()
        except Exception as exc:  # noqa: BLE001 - close failure is non-fatal
            log.warning("Failed to close browser context: %s", exc)
        # For a persistent-profile platform the context owns its own Playwright
        # instance (started in _open_persistent_platform); stop it now.
        stop = getattr(context, "_jobtool_pw_stop", None)
        if stop is not None:
            try:
                await stop()
            except Exception as exc:  # noqa: BLE001
                log.warning("Failed to stop persistent Playwright: %s", exc)
