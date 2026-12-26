"""Notifier: best-effort WhatsApp Web delivery of run summaries, alerts, warnings.

The Notifier delivers three kinds of message to the user over WhatsApp Web
automation, driven by the user's own logged-in WhatsApp Web session
(Requirement 10.1):

- :meth:`Notifier.send_summary` — a run summary with the number of jobs scanned,
  applied, and skipped (Req 10.2).
- :meth:`Notifier.send_high_priority` — a high-priority alert naming the Company
  and the matched event type (INTERVIEW / ASSESSMENT) (Req 10.3).
- :meth:`Notifier.send_warning` — a warning describing a fatal interrupt such as
  session expiry, a broken selector, or a Degraded Platform (Req 10.4).

Delivery is **best-effort** (design: "failure to deliver is logged and never
aborts a Run"). Every message body is first passed through the shared redaction
filter so no configured Secret value can leak into a message or a log line
(Req 3.5). If the WhatsApp Web session is unavailable — the user is not logged
in, or the send fails for any reason — the undelivered message is appended to
``logs/undelivered-notifications.log`` and control returns *without* raising, so
a notification failure can never abort a Run (Req 10.5).

Design for testability
-----------------------
``_send`` drives WhatsApp Web through an injectable *transport*: a callable that
accepts ``(recipient, body)`` and returns ``None`` (or an awaitable). The default
transport uses Playwright and the saved ``state/whatsapp.json`` Storage_State,
but tests inject a plain callable to simulate "session available" (succeeds) or
"session unavailable" (raises) without launching a real browser. The three
message bodies are produced by *pure* module-level helpers
(:func:`format_summary`, :func:`format_high_priority`, :func:`format_warning`)
so unit and property tests can assert content and redaction directly.

Collaborators (``RunResults`` from the Scraper_Engine, ``HighPriorityEvent`` from
the Email_Processor) are referenced only by duck typing — the Notifier reads
plain attributes/counts and never imports those modules, avoiding tight coupling
and import cycles.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol, runtime_checkable

from jobtool.io.layout import Layout, build_layout
from jobtool.io.logging_setup import redact

if TYPE_CHECKING:  # pragma: no cover - typing only
    from jobtool.core.models import Config, Secrets

log = logging.getLogger("jobtool")

#: A transport sends one already-redacted ``body`` to ``recipient``. It may be a
#: plain callable or an async coroutine function; both are supported by ``_send``.
Transport = Callable[[str, str], Any]


@runtime_checkable
class _SupportsCounts(Protocol):
    """Minimal duck-typed view of a Scraper_Engine ``RunResults``.

    Only the three totals the summary reports are required. Any object exposing
    these attributes (the real ``RunResults`` or a test stub) is accepted.
    """

    scanned: int
    applied: int
    skipped: int


# --------------------------------------------------------------------------- #
# Pure message formatting helpers (no I/O, no browser, fully testable).
# --------------------------------------------------------------------------- #


def _coerce_count(value: Any) -> int:
    """Best-effort convert a count-like value to a non-negative int.

    Formatting must never raise on a slightly-off input, so unparseable values
    fall back to ``0`` rather than crashing the summary.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def format_summary(scanned: Any, applied: Any, skipped: Any) -> str:
    """Return the run-summary body containing scanned/applied/skipped totals (Req 10.2).

    Pure: given the same counts it always returns the same string. The three
    totals always appear so the summary reflects the Run's actual counts
    (Property 17).
    """
    scanned_n = _coerce_count(scanned)
    applied_n = _coerce_count(applied)
    skipped_n = _coerce_count(skipped)
    return (
        "Job automation run complete.\n"
        f"Scanned: {scanned_n}\n"
        f"Applied: {applied_n}\n"
        f"Skipped: {skipped_n}"
    )


def summary_from_results(results: Any) -> str:
    """Build the summary body from a duck-typed ``RunResults`` object (Req 10.2).

    Reads the ``scanned`` / ``applied`` / ``skipped`` attributes defensively so a
    missing attribute degrades to ``0`` rather than raising.
    """
    return format_summary(
        getattr(results, "scanned", 0),
        getattr(results, "applied", 0),
        getattr(results, "skipped", 0),
    )


def format_high_priority(company: Any, event_type: Any) -> str:
    """Return the high-priority alert body naming Company + event type (Req 10.3).

    Pure. The alert always contains the given Company and matched event type so
    the message reflects the High_Priority_Event (Property 18). ``event_type``
    may be a plain string or an enum (``Status``); its ``.value`` is preferred
    when present so an enum renders as its string form.
    """
    company_text = "" if company is None else str(company)
    event_text = _event_label(event_type)
    return (
        "High-priority update!\n"
        f"Company: {company_text}\n"
        f"Event: {event_text}"
    )


def high_priority_from_event(event: Any) -> str:
    """Build the high-priority body from a duck-typed ``HighPriorityEvent`` (Req 10.3).

    Accepts any object exposing ``company`` and one of ``event_type`` / ``status``
    (the Email_Processor's event). Reads attributes defensively.
    """
    company = getattr(event, "company", None)
    event_type = getattr(event, "event_type", None)
    if event_type is None:
        event_type = getattr(event, "status", None)
    return format_high_priority(company, event_type)


def format_warning(text: Any) -> str:
    """Return the warning body describing an interrupt (Req 10.4).

    Pure. Used for session expiry, a broken selector, or a Degraded Platform.
    """
    detail = "" if text is None else str(text)
    return f"Warning: {detail}"


def format_manual_jobs(jobs: Any) -> str:
    """Build the WhatsApp body listing jobs the user must apply to by hand.

    ``jobs`` is a sequence of objects exposing ``title``, ``company`` and ``url``
    (the engine's ``ManualJob``). Each entry is rendered with its link so the user
    can tap through and apply. Pure; returns a single message string. An empty
    list yields an empty string (the caller then sends nothing).
    """
    items = list(jobs or [])
    if not items:
        return ""
    lines = [f"{len(items)} job(s) need you to apply manually (Q&A or company site):", ""]
    for i, j in enumerate(items, 1):
        title = getattr(j, "title", "") or "(job)"
        company = getattr(j, "company", "") or ""
        url = getattr(j, "url", "") or ""
        header = f"{i}. {title}" + (f" @ {company}" if company else "")
        lines.append(header)
        if url:
            lines.append(url)
        lines.append("")
    return "\n".join(lines).rstrip()


def _event_label(event_type: Any) -> str:
    """Render an event type as a plain string, unwrapping enums when present."""
    if event_type is None:
        return ""
    value = getattr(event_type, "value", None)
    if isinstance(value, str):
        return value
    return str(event_type)


# --------------------------------------------------------------------------- #
# Notifier
# --------------------------------------------------------------------------- #


class Notifier:
    """Send WhatsApp Web notifications, best-effort, with secrets redacted.

    Parameters
    ----------
    config:
        Validated :class:`~jobtool.core.models.Config`. Optional. When it carries
        a WhatsApp recipient (``whatsapp_recipient`` attribute) it is used as the
        default destination; otherwise ``recipient`` must be supplied.
    secrets:
        :class:`~jobtool.core.models.Secrets`. Optional and currently unused by
        delivery (WhatsApp uses the saved session, not credentials), but accepted
        to match the component signature ``Notifier(config, secrets)`` from the
        design and to allow future use.
    layout:
        On-disk :class:`~jobtool.io.layout.Layout`. Resolved from the standard
        precedence when ``None``. Provides the WhatsApp Storage_State path and the
        undelivered-notifications log path.
    recipient:
        Explicit WhatsApp recipient (chat name or phone). Overrides any value on
        ``config``.
    transport:
        Injectable sender ``(recipient, body) -> None | Awaitable[None]``. When
        ``None``, a Playwright-backed transport using the saved WhatsApp session
        is used. Tests inject a stub to simulate session available/unavailable
        without a real browser.
    """

    def __init__(
        self,
        config: "Config | None" = None,
        secrets: "Secrets | None" = None,
        *,
        layout: Layout | None = None,
        recipient: str | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._config = config
        self._secrets = secrets
        self._layout = layout or build_layout()
        self._recipient = recipient or self._recipient_from_config(config)
        self._transport = transport

    # ------------------------------------------------------------------ #
    # Public API (Req 10.2, 10.3, 10.4)
    # ------------------------------------------------------------------ #

    def send_summary(self, results: Any, events: Any = None) -> None:
        """Send the run summary with scanned/applied/skipped totals (Req 10.2).

        ``events`` is accepted to match the design signature
        ``send_summary(results, events)`` but the summary body depends only on the
        Run's counts (Property 17); high-priority events are delivered separately
        via :meth:`send_high_priority`.
        """
        self._send(summary_from_results(results))

    def send_high_priority(self, company: Any, event_type: Any = None) -> None:
        """Send a high-priority alert naming the Company + matched event (Req 10.3).

        Accepts either positional ``(company, event_type)`` plain values, or a
        single duck-typed ``HighPriorityEvent`` as ``company`` (with
        ``event_type`` left ``None``), in which case Company and event type are
        read from the object.
        """
        if event_type is None and not isinstance(company, (str, bytes)) and company is not None:
            body = high_priority_from_event(company)
        else:
            body = format_high_priority(company, event_type)
        self._send(body)

    def send_warning(self, text: Any) -> None:
        """Send a warning describing an interrupt (session expiry / broken selector / Degraded) (Req 10.4)."""
        self._send(format_warning(text))

    def send_manual_jobs(self, jobs: Any) -> None:
        """Send the list of jobs the user must apply to manually, with links.

        Does nothing when ``jobs`` is empty. Best-effort delivery (same as every
        other send): an unavailable WhatsApp session is logged, never fatal.
        """
        body = format_manual_jobs(jobs)
        if body:
            self._send(body)

    def send_text(self, text: str) -> None:
        """Send a plain redacted notification message (best-effort)."""
        if text and text.strip():
            self._send(text)

    # ------------------------------------------------------------------ #
    # Delivery (Req 3.5, 10.1, 10.5)
    # ------------------------------------------------------------------ #

    def _send(self, body: str) -> None:
        """Deliver ``body`` over WhatsApp Web; log + swallow on unavailable session.

        The body is redacted *before* any send or log so no Secret value leaves
        the process (Req 3.5). The configured transport drives WhatsApp Web using
        the user's session (Req 10.1). If the session is unavailable or the send
        raises for any reason, the undelivered message is appended to
        ``logs/undelivered-notifications.log`` and control returns without raising
        (Req 10.5) — delivery is best-effort and never aborts a Run.
        """
        safe_body = redact(body)
        transport = self._transport or self._default_transport
        try:
            result = transport(self._recipient, safe_body)
            if inspect.isawaitable(result):
                self._run_awaitable(result)
            log.info("Notification delivered to %r.", self._recipient)
        except Exception as exc:  # noqa: BLE001 - delivery is best-effort (Req 10.5)
            self._record_undelivered(safe_body, exc)

    def _record_undelivered(self, safe_body: str, exc: BaseException) -> None:
        """Append an undelivered message to the undelivered-notifications log (Req 10.5).

        ``safe_body`` is already redacted. The failure reason is redacted here as
        well, defensively, in case an exception message echoes any secret. Writing
        the log must itself never raise out of the Notifier, so a failure to even
        write the log is caught and logged.
        """
        reason = redact(str(exc))
        timestamp = datetime.now(timezone.utc).isoformat()
        entry = (
            f"[{timestamp}] UNDELIVERED to={self._recipient!r} reason={reason}\n"
            f"{safe_body}\n"
            "---\n"
        )
        path = self._layout.undelivered_notifications_log
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(entry)
            log.warning(
                "WhatsApp session unavailable; recorded undelivered notification to %s (reason: %s).",
                path,
                reason,
            )
        except Exception as write_exc:  # noqa: BLE001 - never let logging abort a Run
            log.error(
                "Failed to record undelivered notification to %s: %s", path, write_exc
            )

    # ------------------------------------------------------------------ #
    # Default Playwright transport
    # ------------------------------------------------------------------ #

    async def _default_transport(self, recipient: str, body: str) -> None:
        """Drive WhatsApp Web via Playwright using the persistent profile (Req 10.1).

        Reopens the persistent browser profile at ``state/whatsapp_profile/`` (the
        one created by ``python -m jobtool.whatsapp_login``). A persistent context
        preserves WhatsApp's IndexedDB device-link keys -- which a ``storage_state``
        export cannot capture -- so the linked session is restored. It then searches
        for the recipient chat, opens it, types ``body`` (already redacted), and
        sends it.

        A non-headless Chrome user-agent is used because WhatsApp Web blocks the
        literal ``HeadlessChrome`` token with an "update your browser" screen. Any
        failure (no profile, expired link, UI drift) propagates to :meth:`_send`,
        which records the message as undelivered and continues (Req 10.5).

        Playwright is imported lazily so importing this module never requires a
        browser; the pure import surface stays light.
        """
        profile_dir = self._layout.whatsapp_profile_dir
        if not Path(profile_dir).is_dir():
            raise RuntimeError(
                f"WhatsApp Web profile not found at {profile_dir}; run "
                "'python -m jobtool.whatsapp_login' once to link the device."
            )

        from playwright.async_api import async_playwright  # lazy import

        _UA = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/153.0.0.0 Safari/537.36"
        )

        async with async_playwright() as pw:
            launch_kwargs = dict(
                user_data_dir=str(profile_dir),
                headless=True,
                user_agent=_UA,
            )
            try:
                context = await pw.chromium.launch_persistent_context(
                    channel="chrome", **launch_kwargs
                )
            except Exception:
                context = await pw.chromium.launch_persistent_context(**launch_kwargs)
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto("https://web.whatsapp.com/", wait_until="domcontentloaded")

                # Logged-in app shell; fail fast (session expired) if never shown.
                await page.locator("#pane-side").wait_for(timeout=60_000)
                await page.wait_for_timeout(1_500)

                # Dismiss any blocking promo/notification dialog (e.g. "Download
                # WhatsApp for Windows") that would intercept clicks. Best-effort.
                await self._dismiss_blocking_dialog(page)

                # Search box: current WhatsApp Web uses a real <input> labelled
                # "Search or start a new chat" (not a contenteditable).
                search_box = page.locator(
                    "input[aria-label='Search or start a new chat'], "
                    "div[role='textbox'][aria-label*='Search' i]"
                ).first
                await search_box.wait_for(timeout=20_000)
                await search_box.click()
                try:
                    await search_box.fill(recipient)
                except Exception:
                    await search_box.type(recipient, delay=20)

                # Open the recipient's chat from the search results. WhatsApp Web
                # renders results as role="gridcell" rows, each with a title span.
                # Match the title case-insensitively (the user may configure a
                # different case than WhatsApp displays), else fall back to the
                # first result row.
                await page.wait_for_timeout(2_500)
                opened = False
                import re as _re
                title_match = page.locator("#pane-side span[title]").filter(
                    has_text=_re.compile(_re.escape(recipient), _re.IGNORECASE)
                ).first
                if await title_match.count():
                    await title_match.click(timeout=15_000)
                    opened = True
                else:
                    first_cell = page.locator(
                        "#pane-side [role='gridcell'] span[title], "
                        "#pane-side span[title]"
                    ).first
                    if await first_cell.count():
                        await first_cell.click(timeout=15_000)
                        opened = True
                if not opened:
                    raise RuntimeError(f"could not open a chat for recipient {recipient!r}")

                # Message composer: the footer contenteditable (appears once a
                # chat is open), labelled "Type a message".
                await page.wait_for_timeout(1_500)
                message_box = page.locator(
                    "footer div[contenteditable='true'], "
                    "div[contenteditable='true'][aria-label^='Type a message'], "
                    "div[contenteditable='true'][data-tab='10']"
                ).first
                await message_box.wait_for(timeout=20_000)
                await message_box.click()
                await self._type_message(page, message_box, body)
                await message_box.press("Enter")

                # Give WhatsApp a moment to dispatch before closing.
                await page.wait_for_timeout(2_500)
            finally:
                await context.close()


    @staticmethod
    async def _type_message(page, message_box, body: str) -> None:
        """Insert ``body`` into WhatsApp's composer fast and reliably.

        WhatsApp Web's composer is a ``data-lexical-editor`` contenteditable.
        Typing character-by-character (``type`` with a per-key delay) is far too
        slow for a multi-job message with long URLs -- it blew past the 30s
        action timeout and the whole send failed, so the user received nothing.

        Instead we insert the text in one shot via the keyboard's ``insertText``
        (CDP ``Input.insertText`` under the hood), which places the entire string
        -- newlines included, as literal text, NOT as send -- instantly. Lines are
        inserted individually with an explicit Shift+Enter between them so each
        newline becomes a soft line break in the message rather than sending it
        early. Falls back to a no-delay ``type`` if ``insert_text`` is unavailable.
        """
        await message_box.focus()
        lines = body.split("\n")
        for i, line in enumerate(lines):
            if i > 0:
                # Soft newline inside the message (Shift+Enter), never a send.
                await page.keyboard.down("Shift")
                await page.keyboard.press("Enter")
                await page.keyboard.up("Shift")
            if not line:
                continue
            try:
                await page.keyboard.insert_text(line)
            except Exception:
                await message_box.type(line, delay=0)

    @staticmethod
    async def _dismiss_blocking_dialog(page) -> None:
        """Best-effort dismiss of a modal that would intercept clicks.

        WhatsApp Web sometimes shows a promo/notification dialog on load (e.g.
        "Download WhatsApp for Windows"). It is ``role="dialog" aria-modal`` and
        intercepts pointer events, so it must be closed before interacting with
        the chat list. Any failure here is ignored -- the dialog may simply not be
        present.
        """
        try:
            dialog = page.locator("div[role='dialog'][aria-modal='true']").first
            if not await dialog.count():
                return
            # Prefer an explicit close/dismiss control, else press Escape.
            for name in ("Close", "Not now", "Continue", "OK", "Dismiss"):
                btn = dialog.get_by_role("button", name=name)
                if await btn.count():
                    await btn.first.click(timeout=5_000)
                    await page.wait_for_timeout(500)
                    return
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)
        except Exception:
            return

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _recipient_from_config(config: Any) -> str:
        """Read the WhatsApp recipient from ``config`` defensively (empty if absent)."""
        if config is None:
            return ""
        recipient = getattr(config, "whatsapp_recipient", None)
        return "" if recipient is None else str(recipient)

    @staticmethod
    def _run_awaitable(awaitable: Awaitable[Any]) -> None:
        """Drive an async transport to completion from sync code.

        When no event loop is running, ``asyncio.run`` is used. When called from
        within a running loop, the awaitable is scheduled and run to completion on
        that loop via a fresh task is not possible synchronously, so a dedicated
        loop is used instead to keep the public API synchronous.
        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is None:
            asyncio.run(_consume(awaitable))
            return

        # Already inside a running loop: run the coroutine on a separate loop in
        # a worker thread so the public sync API still blocks until send finishes.
        import threading

        error: list[BaseException] = []

        def _worker() -> None:
            try:
                asyncio.run(_consume(awaitable))
            except BaseException as exc:  # noqa: BLE001 - re-raised on caller thread
                error.append(exc)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        thread.join()
        if error:
            raise error[0]


async def _consume(awaitable: Awaitable[Any]) -> None:
    """Await ``awaitable`` and discard its result."""
    await awaitable
