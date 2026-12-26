"""One-time platform login helper for Naukri and LinkedIn.

Opens a *visible* (headful) Chromium window at a platform's login page, waits for
the user to sign in by hand, then exports the Playwright ``storage_state`` (cookies
+ localStorage) to ``state/<platform>.json`` -- the file the Session_Manager /
Scraper_Engine load to reuse the session on each Run.

Usage::

    python -m jobtool.platform_login naukri
    python -m jobtool.platform_login linkedin
    python -m jobtool.platform_login            # logs in to every registered platform

Unlike WhatsApp (whose device-link keys live in IndexedDB and need a persistent
profile), Naukri and LinkedIn keep auth in cookies, which ``storage_state``
captures -- so the engine's existing storage_state mechanism is used here.
"""

from __future__ import annotations

import asyncio
import sys
from urllib.parse import urlsplit

from jobtool.io.layout import build_layout

# A non-headless Chrome user-agent: some sites block the "HeadlessChrome" token.
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)

_LOGIN_TIMEOUT_S = 300
_POLL_S = 2.0


def _registry():
    """Import adapter modules (registering them) and return the REGISTRY."""
    import jobtool.adapters.naukri  # noqa: F401 - registers the adapter
    import jobtool.adapters.linkedin  # noqa: F401 - registers the adapter
    import jobtool.adapters.indeed  # noqa: F401 - registers the adapter
    from jobtool.adapters.registry import REGISTRY

    return REGISTRY


def _login_urls() -> dict[str, str]:
    """Return {platform_name: login_url} from the registered adapters."""
    return {name: adapter.login_url for name, adapter in _registry().items()}


async def _login_persistent(platform: str, login_url: str) -> int:
    """Interactive login into a PERSISTENT browser profile (Cloudflare-gated).

    Opens ``launch_persistent_context`` rooted at ``state/<platform>_profile`` --
    the same directory the engine reuses on scheduled Runs -- so the Cloudflare
    ``cf_clearance`` cookie and device fingerprint the user establishes here
    persist into automated Runs. There is no storage_state export: the profile
    dir itself holds cookies + localStorage + IndexedDB. Waits for the user to
    press ENTER in the terminal (no URL auto-detection).
    """
    from playwright.async_api import async_playwright

    layout = build_layout(create=True)
    profile_dir = layout.platform_profile_dir(platform)
    profile_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n=== {platform} login (persistent profile) ===", flush=True)
    print(f"Opening {login_url}", flush=True)
    print(f"Profile: {profile_dir}", flush=True)
    print("", flush=True)
    print("  1. Sign in FULLY: email, password, any OTP, and the Cloudflare", flush=True)
    print("     'verify you are human' checkbox if it appears.", flush=True)
    print("  2. Keep going until you reach your logged-in home page.", flush=True)
    print("  3. THEN return here and press ENTER to save.", flush=True)
    print("", flush=True)
    print("The window will NOT close on its own -- it waits for your ENTER.", flush=True)

    async with async_playwright() as pw:
        launch_kwargs = dict(
            user_data_dir=str(profile_dir),
            headless=False,
            user_agent=_UA,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = await pw.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
        except Exception:
            context = await pw.chromium.launch_persistent_context(**launch_kwargs)
        try:
            await context.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
            )
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(login_url, wait_until="domcontentloaded")

            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, input, f"Press ENTER once you are signed in to {platform}... "
            )
            # Nothing to export: the persistent profile dir already holds the
            # full session (cookies + localStorage + IndexedDB + cf_clearance).
            print(f"{platform} persistent profile saved at {profile_dir}", flush=True)
            return 0
        finally:
            await context.close()


async def _login_one(platform: str, login_url: str, timeout_seconds: int) -> int:
    # Platforms whose adapter uses a persistent profile (e.g. Indeed, behind
    # Cloudflare) log in into that profile dir -- the Run reuses the exact same
    # profile so the cf_clearance token / device fingerprint carry over.
    adapter = _registry().get(platform)
    if bool(getattr(adapter, "uses_persistent_profile", False)):
        return await _login_persistent(platform, login_url)

    layout = build_layout(create=True)
    state_path = layout.session_state(platform)
    state_path.parent.mkdir(parents=True, exist_ok=True)

    from playwright.async_api import async_playwright

    print(f"\n=== {platform} login ===", flush=True)
    print(f"Opening {login_url}", flush=True)
    print("", flush=True)
    print("  1. Sign in FULLY in the opened window: email, password, any OTP,", flush=True)
    print("     and any 'verify you are human' / Cloudflare step.", flush=True)
    print("  2. Keep going until you are on your logged-in home page.", flush=True)
    print("  3. THEN come back here and press ENTER to save the session.", flush=True)
    print("", flush=True)
    print("The window will NOT close on its own -- it waits for your ENTER.", flush=True)

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(
                headless=False,
                channel="chrome",
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:
            browser = await pw.chromium.launch(headless=False)
        try:
            context = await browser.new_context(user_agent=_UA)
            await context.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
            )
            page = await context.new_page()
            await page.goto(login_url, wait_until="domcontentloaded")

            # Wait for the user to confirm (press ENTER) in the terminal. The
            # blocking input() runs in a thread so it never blocks the asyncio
            # event loop / the live browser page. This replaces URL auto-detection
            # entirely: no polling, no adapter navigation fighting the user's
            # typing, and the window can never close before the user is done.
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, input, f"Press ENTER once you are signed in to {platform}... "
            )

            await context.storage_state(path=str(state_path))
            print(f"{platform} session saved to {state_path}", flush=True)
            return 0
        finally:
            await browser.close()


async def _run(platforms: list[str]) -> int:
    urls = _login_urls()
    targets = platforms or list(urls)
    rc = 0
    for platform in targets:
        if platform not in urls:
            print(f"Unknown platform {platform!r}; known: {', '.join(urls)}", file=sys.stderr)
            rc = 1
            continue
        rc |= await _login_one(platform, urls[platform], _LOGIN_TIMEOUT_S)
    return rc


def main(argv: list[str] | None = None) -> int:
    """Entry point. Positional args name the platforms; none means all."""
    args = argv if argv is not None else sys.argv[1:]
    platforms = [a.strip().lower() for a in args if a.strip()]
    return asyncio.run(_run(platforms))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
