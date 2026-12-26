"""Session_Manager: Playwright storage-state loading and persistence.

The Session_Manager authenticates to each Supported_Platform using *only*
persisted Playwright Storage_State (cookies + localStorage) — never platform
APIs or OAuth token endpoints (Requirement 1.1). Each platform's state lives in
the protected ``state/`` folder as ``state/<platform>.json`` (see
:class:`jobtool.io.layout.Layout`).

Responsibilities (Requirement 1):

- :meth:`Session_Manager.new_context` seeds a fresh browser context from the
  platform's saved Storage_State so a Run reuses a previously established login
  (Req 1.2). When no Storage_State exists it raises :class:`NoSessionError`,
  signalling the caller to run the one-time manual login flow (Req 1.3).
- :meth:`Session_Manager.manual_login` opens a *headed* context, navigates to the
  platform's login URL, waits for the user to complete the login by hand, and
  then exports the resulting Storage_State to ``state/<platform>.json`` for reuse
  on subsequent Runs (Req 1.3, 1.4).
- :meth:`Session_Manager.is_session_valid` probes a known authenticated element
  via the platform adapter and returns ``False`` when the session is expired or
  rejected (e.g. the site redirected to a login page). On a ``False`` result the
  Scraper_Engine marks the Platform Degraded and asks the Notifier to send a
  session-expiry alert, then continues with the remaining platforms (Req 1.5).

This module speaks to Playwright through its async API. Playwright types are
imported lazily inside the methods that need them (and only for type checking),
so importing this module never requires a running browser and keeps the pure
import surface light.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from jobtool.io.layout import Layout, build_layout

if TYPE_CHECKING:  # pragma: no cover - typing only
    from playwright.async_api import Browser, BrowserContext, Page

log = logging.getLogger("jobtool")

#: A realistic, non-headless Chrome user-agent. Akamai (and similar) block the
#: literal ``HeadlessChrome`` token, so the automated browser presents as regular
#: desktop Chrome.
_STEALTH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)

#: Injected into every page before site scripts run, to hide the most common
#: automation fingerprints Akamai checks (webdriver flag, empty plugin/language
#: lists, missing window.chrome). Verified to get a logged-in Naukri session past
#: the "Access Denied" edge block when combined with a headful real-Chrome launch.
_STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || { runtime: {} };
"""


class NoSessionError(RuntimeError):
    """Raised when no Storage_State exists for a Supported_Platform.

    Signals the caller to run the one-time manual login flow
    (:meth:`Session_Manager.manual_login`) so a Storage_State is created and
    persisted for reuse on later Runs (Req 1.3).
    """

    def __init__(self, platform: str, state_path: Path) -> None:
        self.platform = platform
        self.state_path = state_path
        super().__init__(
            f"No saved session for platform {platform!r} at {state_path}; "
            "a one-time manual login is required."
        )


class _AuthProbe(Protocol):
    """Minimal interface the session validity probe needs from an adapter.

    A platform adapter exposes ``is_authenticated`` which performs a role/text
    probe for a logged-in-only element and returns ``False`` if the site has
    redirected to a login page. Only this method is required here, so the probe
    accepts any object satisfying this Protocol (the full PlatformAdapter in
    production, a stub in tests).
    """

    async def is_authenticated(self, page: "Page") -> bool: ...


class Session_Manager:
    """Load and persist Playwright Storage_State per Supported_Platform.

    Parameters
    ----------
    state_dir:
        The ``state/`` folder that holds each platform's Storage_State file.
        When ``None``, the directory is resolved from the standard layout
        precedence (explicit arg > ``JOBTOOL_APP_ROOT`` > cwd) via
        :func:`jobtool.io.layout.build_layout`.
    """

    def __init__(self, state_dir: Path | None = None) -> None:
        if state_dir is not None:
            self._state_dir = Path(state_dir)
        else:
            self._state_dir = build_layout().state_dir

    @property
    def state_dir(self) -> Path:
        """The ``state/`` folder holding per-platform Storage_State files."""
        return self._state_dir

    def state_path(self, platform: str) -> Path:
        """Path to a platform's Storage_State file (``state/<platform>.json``)."""
        return self._state_dir / f"{platform}.json"

    def has_session(self, platform: str) -> bool:
        """Return whether a Storage_State file exists for ``platform``."""
        return self.state_path(platform).is_file()

    # ------------------------------------------------------------------ #
    # Context creation from persisted state (Req 1.1, 1.2)
    # ------------------------------------------------------------------ #

    async def new_context(self, browser: "Browser", platform: str) -> "BrowserContext":
        """Create a browser context seeded with ``platform``'s Storage_State.

        The context is created with ``storage_state=<state_dir>/<platform>.json``
        so the Run reuses the manually established login without any API/OAuth
        calls (Req 1.1, 1.2).

        Raises
        ------
        NoSessionError
            When no Storage_State file exists for ``platform``. The caller is
            expected to run :meth:`manual_login` once to create it (Req 1.3).
        """
        path = self.state_path(platform)
        if not path.is_file():
            raise NoSessionError(platform, path)

        log.info("Loading saved session for platform %r from %s", platform, path)
        context = await browser.new_context(
            storage_state=str(path),
            user_agent=_STEALTH_UA,
            locale="en-US",
            timezone_id="Asia/Kolkata",
            viewport={"width": 1366, "height": 768},
        )
        # Anti-bot evasion: platforms like Naukri sit behind Akamai, which blocks
        # automated browsers that expose ``navigator.webdriver`` and headless
        # fingerprints. This init script normalizes those signals before any page
        # script runs. (The caller must also launch a HEADFUL, real-Chrome
        # browser -- headless alone is still blocked/renders empty.)
        await context.add_init_script(_STEALTH_INIT_SCRIPT)
        return context

    # ------------------------------------------------------------------ #
    # One-time manual login (Req 1.3, 1.4)
    # ------------------------------------------------------------------ #

    async def manual_login(
        self,
        browser: "Browser",
        platform: str,
        login_url: str,
        *,
        wait_for: Any | None = None,
    ) -> Path:
        """Run the interactive one-time login and persist the Storage_State.

        Opens a context, navigates to ``login_url``, and waits for the user to
        complete the login by hand. Once login finishes, the resulting cookies
        and localStorage are exported to ``state/<platform>.json`` for reuse on
        subsequent Runs (Req 1.3, 1.4).

        For this flow to be usable the ``browser`` must have been launched in a
        *headed* mode (``headless=False``) by the caller, so the user can see and
        interact with the login page.

        Parameters
        ----------
        wait_for:
            Optional awaitable (or callable returning an awaitable) that resolves
            when the user has completed login — for example a page waiting for an
            authenticated-only element. When ``None``, the method waits for the
            login page to close, which is the natural signal that the user has
            finished the interactive step.

        Returns
        -------
        Path
            The path the Storage_State was written to.
        """
        path = self.state_path(platform)
        path.parent.mkdir(parents=True, exist_ok=True)

        context = await browser.new_context()
        try:
            page = await context.new_page()
            log.info(
                "Opening manual login for platform %r at %s; "
                "complete the login in the opened browser window.",
                platform,
                login_url,
            )
            await page.goto(login_url)

            await self._await_login_completion(page, wait_for)

            # Export cookies + localStorage to the state folder (Req 1.4).
            await context.storage_state(path=str(path))
            log.info("Saved session for platform %r to %s", platform, path)
            return path
        finally:
            await context.close()

    @staticmethod
    async def _await_login_completion(page: "Page", wait_for: Any | None) -> None:
        """Block until the user has completed the interactive login.

        When ``wait_for`` is provided it is awaited (supporting both a plain
        awaitable and a zero-argument callable that returns one). Otherwise the
        default signal is the login page being closed by the user.
        """
        if wait_for is not None:
            result = wait_for() if callable(wait_for) else wait_for
            await result
            return

        # Default: treat the user closing the login page/tab as "done".
        close_event = getattr(page, "wait_for_event", None)
        if close_event is not None:
            await page.wait_for_event("close")

    # ------------------------------------------------------------------ #
    # Session validity probe (Req 1.5)
    # ------------------------------------------------------------------ #

    @staticmethod
    async def is_session_valid(page: "Page", platform_adapter: _AuthProbe) -> bool:
        """Return whether the current session is still authenticated.

        Delegates the actual authenticated-element probe to the adapter's
        :meth:`is_authenticated`, which looks for a logged-in-only element and
        returns ``False`` if the site has redirected to a login page. Any error
        raised by the probe is treated as an invalid session (a conservative
        signal) so the caller can mark the Platform Degraded and request a
        session-expiry alert (Req 1.5).
        """
        try:
            return await platform_adapter.is_authenticated(page)
        except Exception as exc:  # noqa: BLE001 - any probe failure means "invalid"
            log.warning("Session validity probe raised; treating session as invalid: %s", exc)
            return False

    # Alias matching the Requirement/design vocabulary ("is_authenticated probe").
    is_authenticated = is_session_valid
