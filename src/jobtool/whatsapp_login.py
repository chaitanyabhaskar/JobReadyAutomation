"""One-time WhatsApp Web login helper (persistent profile).

Opens a *visible* (headful) Chromium window using a persistent on-disk profile
(``state/whatsapp_profile/``) and navigates to WhatsApp Web. The user links the
device by scanning the QR code once. Because the context is persistent, WhatsApp's
IndexedDB device-link keys are written into that profile directory and survive
across Runs -- so the Notifier can reopen the SAME profile later and already be
logged in. (A plain ``storage_state`` export cannot capture IndexedDB, which is
why a persistent profile is required for WhatsApp Web.)

Run once (and again only if the session expires):

    python -m jobtool.whatsapp_login
"""

from __future__ import annotations

import asyncio
import sys

from jobtool.io.layout import build_layout

#: Non-headless Chrome user-agent. WhatsApp Web blocks the literal
#: ``HeadlessChrome`` token with an "update your browser" screen, so a clean
#: Chrome UA is used for both login and sending.
WHATSAPP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)

_LOGIN_TIMEOUT_S = 240
_POLL_S = 2.0


async def _is_logged_in(page) -> bool:
    """True when the chat-list app shell is present (QR gone, pane loaded)."""
    try:
        if await page.locator("#pane-side").count():
            return True
    except Exception:
        pass
    return False


async def _login(timeout_seconds: int = _LOGIN_TIMEOUT_S) -> int:
    layout = build_layout(create=True)
    profile_dir = layout.whatsapp_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)

    from playwright.async_api import async_playwright

    print("Opening a browser window for WhatsApp Web...", flush=True)
    print(
        "On your phone: WhatsApp > Linked devices > Link a device, then scan the QR.",
        flush=True,
    )

    async with async_playwright() as pw:
        launch_kwargs = dict(
            user_data_dir=str(profile_dir),
            headless=False,
            user_agent=WHATSAPP_UA,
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

            waited = 0.0
            logged_in = False
            while waited < timeout_seconds:
                if await _is_logged_in(page):
                    logged_in = True
                    break
                await asyncio.sleep(_POLL_S)
                waited += _POLL_S
                if int(waited) % 20 == 0:
                    print(f"  ...waiting for login ({int(waited)}s)", flush=True)

            if not logged_in:
                print(
                    f"Timed out after {timeout_seconds}s. Re-run and scan the QR.",
                    file=sys.stderr,
                    flush=True,
                )
                return 1

            # Let WhatsApp finish writing IndexedDB keys into the profile.
            await asyncio.sleep(5)
            print(f"WhatsApp Web session linked; profile saved at {profile_dir}", flush=True)
            return 0
        finally:
            await context.close()


def main(argv: list[str] | None = None) -> int:
    """Entry point: run the interactive WhatsApp Web login. Returns an exit code."""
    _ = argv if argv is not None else sys.argv[1:]
    return asyncio.run(_login())


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
