"""Run entrypoint / Orchestrator: owns the single-Run lifecycle.

This module wires the full Run together (design: "Run Entrypoint / Orchestrator"):

1. Acquire the Run Lock. If another live Run holds it, log a skipped-trigger
   message to the log folder and return ``0`` *without* doing any Run work
   (Req 8.3). The lock is always released in a ``finally``.
2. Set up the redaction-aware run logger, then run startup validation via
   :meth:`Config_Validator.load_and_validate`. On a :class:`StartupError` a
   config-error alert is sent (best-effort) and a non-zero exit code is returned
   *before any browser launches* (Req 3.4). The validator registers the Secrets
   for redaction as it loads them.
3. Launch Playwright (async Chromium), construct the Session_Manager, Tracker,
   Resume_Tailor and Scraper_Engine (with a notifier hook that routes
   SESSION_EXPIRY / WARNING :class:`AlertRequest`\\s to
   :meth:`Notifier.send_warning`), and run :meth:`Scraper_Engine.process_all`.
4. Run :meth:`Email_Processor.process`; for every High_Priority_Event send a
   high-priority alert naming the Company and event type (Req 10.3).
5. Send the run summary with scanned/applied/skipped totals (Req 10.2). Any
   alerts accumulated on the results that were *not* already dispatched via the
   engine's notifier hook are forwarded to :meth:`Notifier.send_warning`
   (avoiding a double-send; Req 10.4).
6. Terminate cleanly after exactly one Run (Req 8.2). There is no catch-up for
   missed trigger windows (Req 8.4): each Run reads current state and proceeds.

The Run must never crash on a per-platform fault — the Scraper_Engine already
isolates those (Req 9.3) — and even an unexpected top-level error releases the
lock and attempts a best-effort warning before returning a non-zero exit code.

Testability
-----------
Browser launch and component construction are injectable so example tests can
drive :func:`run` with fakes without a real browser or network. The async
``run`` accepts optional factory callables (``playwright_factory``,
``session_manager_factory``, ``tracker_factory``, ``resume_tailor_factory``,
``engine_factory``, ``notifier_factory``, ``email_processor_factory``) that each
default to the real collaborators. Those defaults reference the module-level
symbols (``Config_Validator``, ``Session_Manager``, ``Scraper_Engine`` …) so a
test may instead monkeypatch ``jobtool.run`` symbols. ``main`` drives ``run`` via
:func:`asyncio.run` and is wired to the ``jobtool`` console script.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.email_processor import Email_Processor
from jobtool.core.notifier import Notifier
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.core.run_lock import RunLock
from jobtool.core.scraper_engine import AlertKind, AlertRequest, RunResults, Scraper_Engine
from jobtool.core.session_manager import Session_Manager
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout, build_layout
from jobtool.io.logging_setup import get_run_logger

#: Exit code returned when startup validation fails before any browser launch
#: (Req 3.4). Any non-zero value signals a failed Run to the trigger/scheduler.
EXIT_CONFIG_ERROR = 2

#: Exit code returned when the Run was skipped because another Run holds the
#: lock, or completed normally (Req 8.3). Zero means "nothing went wrong here".
EXIT_OK = 0

#: Exit code returned when an unexpected top-level error aborted the Run.
EXIT_RUN_ERROR = 1

log = logging.getLogger("jobtool")


# --------------------------------------------------------------------------- #
# Factory type aliases (all optional; each defaults to the real collaborator).
# --------------------------------------------------------------------------- #

#: Builds an *async context manager* yielding a launched Playwright browser.
#: ``async with factory() as browser:`` must yield a Playwright ``Browser``.
PlaywrightFactory = Callable[[], Any]
SessionManagerFactory = Callable[[Layout], Session_Manager]
TrackerFactory = Callable[[Layout], Tracker]
ResumeTailorFactory = Callable[[Any, Layout], Resume_Tailor]
EngineFactory = Callable[..., Scraper_Engine]
NotifierFactory = Callable[[Any, Any, Layout], Notifier]
EmailProcessorFactory = Callable[[Any, Any, Layout], Email_Processor]


# --------------------------------------------------------------------------- #
# Default collaborator factories (reference module-level symbols so tests can
# monkeypatch either the factory argument or the symbol).
# --------------------------------------------------------------------------- #


class _DefaultPlaywrightBrowser:
    """Default async-context-manager that launches a headless Chromium browser.

    Playwright is imported lazily so importing this module never requires a
    browser; the pure import surface stays light. Tests inject their own
    ``playwright_factory`` instead of using this.
    """

    def __init__(self) -> None:
        self._pw_ctx: Any = None
        self._pw: Any = None
        self._browser: Any = None

    async def __aenter__(self) -> Any:
        from playwright.async_api import async_playwright  # lazy import

        self._pw_ctx = async_playwright()
        self._pw = await self._pw_ctx.__aenter__()
        # Launch a HEADFUL, real-Chrome browser. Platforms such as Naukri sit
        # behind Akamai, which blocks headless/automation-fingerprinted browsers
        # ("Access Denied") -- empirically only a headful real-Chrome launch
        # (paired with the Session_Manager stealth context) renders the logged-in
        # pages. ``--disable-blink-features=AutomationControlled`` removes a key
        # automation tell. Falls back to bundled Chromium if the Chrome channel
        # is unavailable.
        launch_kwargs = dict(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            self._browser = await self._pw.chromium.launch(channel="chrome", **launch_kwargs)
        except Exception:
            self._browser = await self._pw.chromium.launch(**launch_kwargs)
        return self._browser

    async def __aexit__(self, *exc: object) -> None:
        try:
            if self._browser is not None:
                await self._browser.close()
        finally:
            if self._pw_ctx is not None:
                await self._pw_ctx.__aexit__(*exc)  # type: ignore[arg-type]


def _default_playwright_factory() -> Any:
    """Return the default launched-browser async context manager."""
    return _DefaultPlaywrightBrowser()


def _default_session_manager_factory(layout: Layout) -> Session_Manager:
    return Session_Manager(layout.state_dir)


def _default_tracker_factory(layout: Layout) -> Tracker:
    return Tracker(layout)


def _default_resume_tailor_factory(config: Any, layout: Layout) -> Resume_Tailor:
    output_dir = Path(config.resume_output_folder).expanduser()
    # Give the tailor an LLM client when the config enables it, so tailoring
    # ranks the resume's existing content by LLM relevance (falls back to the
    # local keyword reorder if the LLM is unavailable).
    llm = None
    if getattr(config, "llm_enabled", True):
        try:
            from jobtool.core.llm import GeminiClient
            llm = GeminiClient()
        except Exception:
            llm = None
    return Resume_Tailor(Path(config.base_resume_path).expanduser(), output_dir, llm=llm)


def _default_engine_factory(
    config: Any,
    session_manager: Session_Manager,
    tracker: Tracker,
    resume_tailor: Resume_Tailor,
    browser: Any,
    *,
    notifier: Callable[[AlertRequest], Optional[Awaitable[None]]],
    layout: Layout,
) -> Scraper_Engine:
    return Scraper_Engine(
        config,
        session_manager,
        tracker,
        resume_tailor,
        browser,
        notifier=notifier,
        layout=layout,
    )


def _default_notifier_factory(config: Any, secrets: Any, layout: Layout) -> Notifier:
    return Notifier(config, secrets, layout=layout)


def _default_email_processor_factory(
    config: Any, secrets: Any, layout: Layout
) -> Email_Processor:
    return Email_Processor(config, secrets, layout=layout)


# --------------------------------------------------------------------------- #
# Notifier hook: route engine AlertRequests to the Notifier.
# --------------------------------------------------------------------------- #


def _make_notifier_hook(
    notifier: Notifier, dispatched: set[int]
) -> Callable[[AlertRequest], None]:
    """Build the engine's notifier hook that routes alerts to the Notifier.

    Both SESSION_EXPIRY (Req 1.5) and WARNING (Req 9.2) alerts are delivered as
    warnings via :meth:`Notifier.send_warning` (Req 10.4). The ``id`` of each
    dispatched :class:`AlertRequest` is recorded in ``dispatched`` so the
    end-of-run sweep (step 5) does not re-send an alert the hook already handled
    (avoid double-send). Delivery is best-effort: the Notifier itself never
    raises, but any unexpected error here is swallowed so a notification failure
    can never crash the Run (Req 9.3).
    """

    def hook(request: AlertRequest) -> None:
        try:
            notifier.send_warning(request.message)
        except Exception as exc:  # noqa: BLE001 - notification is best-effort
            log.warning("Notifier hook failed for %s: %s", request.platform, exc)
        finally:
            dispatched.add(id(request))

    return hook


# --------------------------------------------------------------------------- #
# The Run.
# --------------------------------------------------------------------------- #


async def run(
    *,
    layout: Layout | None = None,
    config_path: str | Path | None = None,
    playwright_factory: PlaywrightFactory | None = None,
    session_manager_factory: SessionManagerFactory | None = None,
    tracker_factory: TrackerFactory | None = None,
    resume_tailor_factory: ResumeTailorFactory | None = None,
    engine_factory: EngineFactory | None = None,
    notifier_factory: NotifierFactory | None = None,
    email_processor_factory: EmailProcessorFactory | None = None,
) -> int:
    """Execute a single Run and return a process exit code.

    Never raises for a per-platform fault (the engine isolates those, Req 9.3);
    an unexpected top-level error is caught so the lock is always released and a
    best-effort warning is attempted before returning a non-zero code.

    All factory arguments are optional and default to the real collaborators.
    Tests supply fakes (or monkeypatch module symbols) to drive the Run without a
    browser or network.
    """
    layout = layout if layout is not None else build_layout(create=True)
    lock = RunLock(layout)

    # Req 8.3: only one Run at a time. If another live Run holds the lock, log a
    # skipped-trigger message and return without doing any Run work. (Set up the
    # logger first so the skip is recorded to the log folder.)
    get_run_logger(layout)
    if not lock.acquire():
        log.info("Run skipped: another Run holds the Run Lock (no catch-up).")
        return EXIT_OK

    try:
        return await _run_locked(
            layout=layout,
            config_path=config_path,
            playwright_factory=playwright_factory or _default_playwright_factory,
            session_manager_factory=(
                session_manager_factory or _default_session_manager_factory
            ),
            tracker_factory=tracker_factory or _default_tracker_factory,
            resume_tailor_factory=(
                resume_tailor_factory or _default_resume_tailor_factory
            ),
            engine_factory=engine_factory or _default_engine_factory,
            notifier_factory=notifier_factory or _default_notifier_factory,
            email_processor_factory=(
                email_processor_factory or _default_email_processor_factory
            ),
        )
    except StartupError:
        # Already handled inside _run_locked (alert + log). Defensive: should not
        # reach here, but if it does, surface the config-error exit code.
        return EXIT_CONFIG_ERROR
    except Exception as exc:  # noqa: BLE001 - top-level safety net (Req 9.3)
        # The Run must never crash the process on an unexpected fault. Log it and
        # attempt a best-effort warning, then exit non-zero.
        log.exception("Run aborted by an unexpected error: %s", exc)
        _best_effort_warning(
            layout, f"Run aborted by an unexpected error: {exc}", config=None, secrets=None
        )
        return EXIT_RUN_ERROR
    finally:
        # Req 8.2 / 8.3: single short-lived process; always release the lock so a
        # later trigger can run.
        lock.release()


async def _run_locked(
    *,
    layout: Layout,
    config_path: str | Path | None,
    playwright_factory: PlaywrightFactory,
    session_manager_factory: SessionManagerFactory,
    tracker_factory: TrackerFactory,
    resume_tailor_factory: ResumeTailorFactory,
    engine_factory: EngineFactory,
    notifier_factory: NotifierFactory,
    email_processor_factory: EmailProcessorFactory,
) -> int:
    """Run the Run body while the lock is held. Returns the exit code."""
    # Step 2: startup validation BEFORE any browser launch (Req 3.4). The
    # validator registers Secrets for redaction as it loads them.
    try:
        config, secrets = Config_Validator.load_and_validate(
            config_path, layout=layout
        )
    except StartupError as exc:
        # Config error: send a best-effort config-error alert and exit non-zero
        # BEFORE launching any browser (Req 3.4). The Notifier is constructed
        # without a validated Config; it still delivers (or records undelivered).
        log.error("Startup validation failed; aborting before browser launch.")
        _best_effort_warning(
            layout,
            f"Configuration error; Run aborted before starting: {exc}",
            config=None,
            secrets=None,
            notifier_factory=notifier_factory,
        )
        return EXIT_CONFIG_ERROR

    # From here on a validated Config + Secrets exist. Build the Notifier once and
    # reuse it for the engine hook, high-priority alerts, the summary, and the
    # end-of-run alert sweep.
    notifier = notifier_factory(config, secrets, layout)
    dispatched: set[int] = set()
    hook = _make_notifier_hook(notifier, dispatched)

    # Step 3: launch the browser and run the scrape across all platforms.
    results: RunResults
    async with playwright_factory() as browser:
        session_manager = session_manager_factory(layout)
        tracker = tracker_factory(layout)
        resume_tailor = resume_tailor_factory(config, layout)
        engine = engine_factory(
            config,
            session_manager,
            tracker,
            resume_tailor,
            browser,
            notifier=hook,
            layout=layout,
        )
        results = await engine.process_all()

    # Step 4: process recruiter email and alert on each High_Priority_Event
    # (Req 10.3). Email tracking is OPTIONAL: when no IMAP credentials are
    # configured it is skipped entirely (a user without a Gmail App Password
    # still gets applications + WhatsApp alerts). Any email processing failure is
    # non-fatal to the Run.
    events: list[Any] = []
    mail_digest_lines: list[str] = []
    if not getattr(secrets, "has_email", False):
        log.info(
            "Email credentials not configured; skipping recruiter-email tracking "
            "for this Run."
        )
    else:
        try:
            email_processor = email_processor_factory(config, secrets, layout)
            events = email_processor.process()
        except Exception as exc:  # noqa: BLE001 - email faults are non-fatal to the Run
            log.warning("Email processing failed; continuing with the Run summary: %s", exc)

        # Step 4b: read-only applied-mail audit across all domains (confirmations,
        # replies, rejections, read/unread). Non-fatal; gated on config flag so
        # fake config objects in legacy tests skip it cleanly.
        if getattr(config, "mail_check_enabled", False):
            try:
                from jobtool.core.applied_mail_checker import AppliedMailChecker

                checker = AppliedMailChecker(config, secrets, layout=layout)
                mail_summary = checker.check()
                log.info(
                    "Applied mail check: checked=%d confirmed=%d replied=%d "
                    "rejected=%d no_response=%d follow_up_eligible=%d",
                    mail_summary.checked_applications,
                    mail_summary.confirmed,
                    mail_summary.replied,
                    mail_summary.rejected,
                    mail_summary.no_response,
                    mail_summary.follow_up_eligible,
                )
                if mail_summary.new_matches:
                    mail_digest_lines.append(
                        f"Applied mail updates ({len(mail_summary.new_matches)} new):"
                    )
                    for co, title, cat, subj in mail_summary.new_matches[:8]:
                        mail_digest_lines.append(f"- [{cat}] {co} ({title}): {subj[:60]}")
            except Exception as exc:  # noqa: BLE001 - non-fatal
                log.warning("Applied mail check failed; continuing: %s", exc)

        # Step 4c: hirer follow-up mailer (DRAFT-ONLY by default unless
        # follow_up_auto_send=true). Max 1 follow-up per company, human emails only.
        if getattr(config, "follow_up_enabled", False):
            try:
                from jobtool.core.follow_up_mailer import FollowUpMailer

                mailer = FollowUpMailer(config, secrets, layout=layout)
                fu_results = mailer.process()
                log.info(
                    "Follow-up mailer (%s): eligible=%d drafted=%d sent=%d",
                    fu_results.mode,
                    fu_results.eligible,
                    fu_results.drafted,
                    fu_results.sent,
                )
                if fu_results.drafted or fu_results.sent:
                    mail_digest_lines.append(
                        f"Follow-ups ({fu_results.mode}): drafted={fu_results.drafted} sent={fu_results.sent}"
                    )
            except Exception as exc:  # noqa: BLE001 - non-fatal
                log.warning("Follow-up mailer failed; continuing: %s", exc)

        # Step 4d: legit LinkedIn Job Alert email scanner (read-only IMAP, zero scraping).
        if getattr(config, "linkedin_alerts_enabled", False):
            try:
                from jobtool.core.linkedin_alert_scanner import LinkedInAlertScanner

                li_tailor = resume_tailor_factory(config, layout)
                li_summary = LinkedInAlertScanner(
                    config, secrets, layout=layout, tailor=li_tailor
                ).scan()
                log.info(
                    "LinkedIn alert scan: emails=%d parsed=%d vetted=%d",
                    li_summary.emails_scanned,
                    li_summary.jobs_parsed,
                    len(li_summary.vetted),
                )
                if li_summary.vetted:
                    mail_digest_lines.append(
                        f"LinkedIn vetted alerts ({len(li_summary.vetted)} new):"
                    )
                    for v in li_summary.vetted[:8]:
                        mail_digest_lines.append(f"- {v.title} @ {v.company} ({v.location})\n{v.url}")
            except Exception as exc:  # noqa: BLE001 - non-fatal
                log.warning("LinkedIn alert scan failed; continuing: %s", exc)

    # Step 4e: public ATS product-company scanner (Greenhouse/Lever/Ashby official JSON APIs).
    if getattr(config, "ats_scan_enabled", False):
        try:
            from jobtool.core.ats_scanner import AtsProductScanner

            ats_tailor = resume_tailor_factory(config, layout)
            ats_summary = AtsProductScanner(
                config, layout=layout, tailor=ats_tailor
            ).scan()
            log.info(
                "ATS product scan: boards_ok=%d india=%d checked=%d vetted=%d",
                ats_summary.boards_ok,
                ats_summary.india_jobs,
                ats_summary.candidates_checked,
                len(ats_summary.vetted),
            )
            if ats_summary.vetted:
                mail_digest_lines.append(
                    f"Direct product-company roles ({len(ats_summary.vetted)} new):"
                )
                for v in ats_summary.vetted[:8]:
                    mail_digest_lines.append(
                        f"- [{v.category}] {v.title} @ {v.company} ({v.location})\n{v.url}"
                    )
        except Exception as exc:  # noqa: BLE001 - non-fatal
            log.warning("ATS product scan failed; continuing: %s", exc)

    for event in events:
        try:
            notifier.send_high_priority(event)
        except Exception as exc:  # noqa: BLE001 - best-effort notification
            log.warning("Failed to send high-priority alert: %s", exc)

    if mail_digest_lines and hasattr(notifier, "send_text"):
        try:
            notifier.send_text("\n".join(mail_digest_lines))
        except Exception as exc:  # noqa: BLE001 - best-effort notification
            log.warning("Failed to send applied-mail digest: %s", exc)

    # Step 5a: notify the user of jobs that need a manual apply (Q&A chatbot or
    # company-site redirect), including each job's link.
    try:
        manual = getattr(results, "manual_jobs", None)
        if manual:
            notifier.send_manual_jobs(manual)
    except Exception as exc:  # noqa: BLE001 - best-effort notification
        log.warning("Failed to send manual-apply notification: %s", exc)

    # Step 5b: send the run summary (Req 10.2), then sweep any alerts that were not
    # already dispatched by the engine's hook (avoid double-send; Req 10.4).
    try:
        notifier.send_summary(results, events)
    except Exception as exc:  # noqa: BLE001 - best-effort notification
        log.warning("Failed to send run summary: %s", exc)

    _dispatch_undelivered_alerts(notifier, results, dispatched)

    # Step 5c: sync manual-apply queue (and optionally run safe auto pre-fill
    # + dedicated Naukri Q&A agent during scheduled runs), then refresh dashboard.
    if (
        getattr(config, "ats_scan_enabled", False)
        or getattr(config, "linkedin_alerts_enabled", False)
        or getattr(config, "manual_apply_auto_run", False)
    ):
        try:
            from jobtool.core.manual_apply_pipeline import ManualApplyPipeline

            ma_tailor = resume_tailor_factory(config, layout)
            pipeline = ManualApplyPipeline(config, secrets, layout=layout, tailor=ma_tailor)
            if getattr(config, "manual_apply_auto_run", False):
                ma_limit = int(getattr(config, "manual_apply_max_per_run", 3) or 3)
                ma_res = await pipeline.execute(
                    limit=ma_limit, submit=False, wait_for_user=False
                )
                log.info(
                    "Manual-apply agent run: processed=%d submitted=%d prefilled=%d captcha=%d errors=%d",
                    ma_res.processed,
                    ma_res.submitted,
                    ma_res.prefilled,
                    ma_res.captcha_blocked,
                    ma_res.errors,
                )
                if ma_res.items and hasattr(notifier, "send_text"):
                    lines = [
                        f"Manual-apply agent ({ma_res.processed} job(s): "
                        f"submitted={ma_res.submitted}, review={ma_res.prefilled}, captcha={ma_res.captcha_blocked}):"
                    ]
                    for it in ma_res.items:
                        lines.append(f"- [{it.status}] {it.title} @ {it.company}\n{it.url}")
                    try:
                        notifier.send_text("\n".join(lines))
                    except Exception:
                        pass
            else:
                pipeline.sync_queue()
        except Exception as exc:  # noqa: BLE001 - non-fatal
            log.warning("Manual-apply pipeline step failed; continuing: %s", exc)

    try:
        from jobtool.core.dashboard import build_dashboard

        build_dashboard(layout)
    except Exception as exc:  # noqa: BLE001 - never fail a Run on dashboard build
        log.debug("Dashboard refresh failed: %s", exc)

    # Best-effort remote dashboard sync (Neon direct or Render /api/sync) when configured.
    try:
        import json as _json
        import os as _os
        import urllib.request as _ureq

        has_db = (_os.environ.get("DATABASE_URL") or "").startswith(("postgres://", "postgresql://"))
        sync_url = (_os.environ.get("RENDER_DASHBOARD_URL") or "").strip().rstrip("/")
        sync_tok = (_os.environ.get("DASHBOARD_SYNC_TOKEN") or "").strip()
        if has_db or (sync_url and sync_tok):
            from webapp.backend.data_store import get_dashboard_payload, write_snapshot

            payload = get_dashboard_payload()
            if has_db:
                write_snapshot(payload)
                log.info("Synced dashboard snapshot directly to Neon Postgres (%d rows).", len(payload.get("rows") or []))
            elif sync_url and sync_tok:
                req = _ureq.Request(
                    f"{sync_url}/api/sync",
                    data=_json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {sync_tok}"},
                )
                with _ureq.urlopen(req, timeout=25):
                    log.info("Synced dashboard snapshot to Render (%d rows).", len(payload.get("rows") or []))
    except Exception as exc:  # noqa: BLE001 - never fail a Run on remote sync
        log.warning("Remote dashboard sync skipped/failed: %s", exc)

    # Step 6: clean, single-Run termination (Req 8.2). No catch-up (Req 8.4).
    log.info(
        "Run complete: scanned=%d applied=%d skipped=%d degraded=%s",
        results.scanned,
        results.applied,
        results.skipped,
        results.degraded,
    )
    return EXIT_OK


def _dispatch_undelivered_alerts(
    notifier: Notifier, results: RunResults, dispatched: set[int]
) -> None:
    """Forward any results alerts the engine hook did not already send (Req 10.4).

    The engine accumulates every :class:`AlertRequest` on ``results.alerts`` and
    *also* dispatches each to the notifier hook as it is raised. The hook records
    the alert's ``id`` in ``dispatched``; here we only send the alerts whose id is
    absent so none is delivered twice. SESSION_EXPIRY and WARNING alerts both go
    out as warnings (Req 10.4). Delivery is best-effort.
    """
    for request in results.alerts:
        if id(request) in dispatched:
            continue
        try:
            notifier.send_warning(request.message)
        except Exception as exc:  # noqa: BLE001 - best-effort notification
            log.warning(
                "Failed to send pending %s alert for %s: %s",
                getattr(request.kind, "value", request.kind),
                request.platform,
                exc,
            )
        finally:
            dispatched.add(id(request))


def _best_effort_warning(
    layout: Layout,
    message: str,
    *,
    config: Any,
    secrets: Any,
    notifier_factory: NotifierFactory | None = None,
) -> None:
    """Send a warning notification without ever raising (Req 3.4, 9.3, 10.4).

    Used for the config-error alert (before any browser launch) and for the
    top-level safety-net warning. Constructing or using the Notifier must never
    raise out of this helper — a notification failure can never worsen an already
    failing Run.
    """
    try:
        factory = notifier_factory or _default_notifier_factory
        notifier = factory(config, secrets, layout)
        notifier.send_warning(message)
    except Exception as exc:  # noqa: BLE001 - truly best-effort
        log.warning("Failed to deliver best-effort warning: %s", exc)


# --------------------------------------------------------------------------- #
# Console-script entry point.
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``jobtool`` console script. Returns an exit code.

    Drives the async :func:`run` to completion via :func:`asyncio.run`. The
    process executes exactly one Run and terminates (Req 8.2); there is no
    catch-up for missed trigger windows (Req 8.4).
    """
    _ = argv if argv is not None else sys.argv[1:]
    return asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
