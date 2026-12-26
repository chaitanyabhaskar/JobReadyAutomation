# Design Document: hirist-platform-support

> **Scope note.** This is an *additive* platform adapter for the existing, working
> job-application tool. It introduces exactly one new module
> (`src/jobtool/adapters/hirist.py`) plus three small wiring edits (two import
> sites and `config.json`). It does **not** redesign the engine, session model,
> tracker, notifier, LLM fit-gate, or resume tailor. The new adapter slots in
> behind the existing `PlatformAdapter` protocol exactly like `NaukriAdapter` and
> `IndeedAdapter`.

> **Provisional-selector disclaimer (read first).** The hirist live DOM has **not**
> yet been verified against the running site. Every selector, URL shape, and
> job-id rule below is **best-effort / provisional** and is marked
> **TO-BE-VERIFIED (TBV)**. Each TBV item must be confirmed against
> `www.hirist.tech` during implementation and, if wrong, corrected in exactly one
> place — the `HiristAdapter` module — per the invariant-locator policy (Req 9.1).
> This mirrors the empirical approach used for Naukri, whose selectors were
> likewise tuned against the live site. A consolidated TBV checklist appears at
> the end of this document.

---

## Overview

hirist (now served at `www.hirist.tech`; `hirist.com` redirects to the recruiter
side) is a tech-only job board owned by the same company as Naukri. It advertises
a native **"Apply in just one click"** flow. For a backend-engineer candidate it is
a strong-fit, lower-volume source (listings are screened/premium, so expect fewer
results than Naukri).

This feature adds a `HiristAdapter` that structurally satisfies the existing
`PlatformAdapter` protocol (`src/jobtool/adapters/base.py`). The engine
(`src/jobtool/core/scraper_engine.py`) is already platform-agnostic: it resolves
adapters by the names listed in `config.platforms`, opens one browser context per
platform, and drives the fixed loop *search → dedup → daily-cap → LLM fit-gate →
resume tailor → apply → record → humanized delay* through the protocol only.
Adding hirist therefore requires **zero changes to that core loop**: we implement
the adapter, register it, import it at the two registry sites, and add `"hirist"`
to config.

The conservative auto-apply policy (a prior user decision, mirrored from Naukri
and Indeed) is preserved: auto-apply **only** native one-click/easy-apply jobs;
anything that opens a questionnaire/chatbot or routes off-platform is flagged
`NEEDS_MANUAL`, which the engine maps to the `MANUAL_APPLY` status and notifies the
user with a WhatsApp link. Because hirist offers native one-click apply, a
confirmed one-click submission maps to `APPLIED`.

---

# Part 1 — High-Level Design

## 1.1 Where `HiristAdapter` fits

```
src/jobtool/adapters/
├── base.py        PlatformAdapter protocol + invariant-locator helpers (UNCHANGED)
├── registry.py    REGISTRY + register()/get_adapter() (UNCHANGED)
├── naukri.py      existing adapter (reference implementation)
├── indeed.py      existing adapter (persistent-profile precedent)
├── linkedin.py    existing adapter
└── hirist.py      ← NEW: HiristAdapter, registered as "hirist"
```

`HiristAdapter` is a plain class that structurally satisfies `PlatformAdapter`
(`name`, `login_url`, async `search`, pure `parse_job_id`, async
`is_authenticated`, async `apply`). It raises `AdapterError` on
selector/navigation faults and expresses ordinary results via `ApplyOutcome`. It
registers itself at import time with a module-level singleton:

```python
hirist = register(HiristAdapter())
```

### Integration points (the complete change set)

| Location | Change | Why |
|---|---|---|
| `src/jobtool/adapters/hirist.py` | **New module** with `HiristAdapter` + `hirist = register(HiristAdapter())` | The adapter itself |
| `src/jobtool/core/scraper_engine.py` → `_default_registry()` | Add `import jobtool.adapters.hirist  # noqa: F401` | Engine imports the module so the adapter self-registers before the registry is read |
| `src/jobtool/platform_login.py` → `_registry()` | Add `import jobtool.adapters.hirist  # noqa: F401` | `python -m jobtool.platform_login hirist` can resolve the login URL and save a session |
| `config.json` | Add `"hirist"` to `platforms`; add `"hirist": 10` to `daily_caps` | Opt the platform in and bound its daily applies |

No change is needed to `base.py`, `registry.py`, `models.py`, the engine loop, the
tracker, the notifier, `Config_Validator`, or any other adapter. The engine
resolves hirist through `get_adapter("hirist")` exactly as it does the others.

## 1.2 Component / data-flow

Reused, unchanged components (the adapter plugs into all of them):

- **Scraper_Engine** — platform-agnostic driver loop.
- **Session_Manager** — seeds a stealth context from `state/hirist.json`
  (storage_state) by default; opens a persistent context at
  `state/hirist_profile` if the adapter sets `uses_persistent_profile`.
- **LLM fit-gate** — judges each listing against `candidate_profile`; uses the
  optional `fetch_description(page, listing)` hook when present.
- **Resume_Tailor** — produces a tailored resume per gated job.
- **Tracker_CSV** — records `APPLIED` / `MANUAL_APPLY` / `SKIPPED_*` / `FAILED_PARSING`.
- **Notifier (WhatsApp)** — sends the manual-apply link for `MANUAL_APPLY`.
- **Daily-cap** — `daily_caps["hirist"]` bounds applies per platform per day.
- **Run Lock** — single-run mutual exclusion (platform-agnostic).

```mermaid
graph TD
    CFG["config.json<br/>platforms includes &quot;hirist&quot;<br/>daily_caps.hirist = 10"] --> ENG

    subgraph Engine["Scraper_Engine (platform-agnostic, UNCHANGED)"]
        ENG["for platform in config.platforms"] --> CTX["open context per platform"]
        CTX --> SRCH["adapter.search(page, prefs)"]
        SRCH --> DEDUP["dedup by Unique_Job_ID"]
        DEDUP --> CAP["daily-cap check"]
        CAP --> GATE["LLM fit-gate<br/>(uses fetch_description hook)"]
        GATE --> TAILOR["Resume_Tailor"]
        TAILOR --> APPLY["adapter.apply(page, listing, resume)"]
        APPLY --> REC["Tracker_CSV record"]
        REC --> DELAY["humanized delay"]
    end

    subgraph Session["Session_Manager (UNCHANGED)"]
        SS["state/hirist.json (storage_state + stealth)"]
        PP["state/hirist_profile (fallback: persistent context)"]
    end
    CTX -. default .-> SS
    CTX -. if uses_persistent_profile .-> PP

    subgraph Hirist["HiristAdapter (NEW — src/jobtool/adapters/hirist.py)"]
        SRCH --> HS["search → snapshot all result cards, then yield"]
        GATE --> HF["fetch_description → read JD container"]
        APPLY --> HA["apply → one-click? APPLIED · off-platform/Q&amp;A? NEEDS_MANUAL · none? PARSE_FAILED"]
    end

    APPLY -->|NEEDS_MANUAL| NOTIF["Notifier → WhatsApp manual-apply link<br/>(status MANUAL_APPLY)"]
    REC --> CSV[("Tracker_CSV")]
```

Data flow in words: `config.platforms` contains `"hirist"` → the engine opens a
context for hirist (storage_state by default) → `HiristAdapter.search` yields
`JobListing`s → engine dedups and applies the daily cap → the LLM fit-gate (using
`fetch_description`) decides fit → Resume_Tailor builds the resume →
`HiristAdapter.apply` returns an `ApplyOutcome` → the engine records to the tracker
and, for `NEEDS_MANUAL`→`MANUAL_APPLY`, the notifier sends the WhatsApp link →
humanized delay → next job.

## 1.3 Session / auth strategy

**Primary path — storage_state + stealth (same as Naukri).** The one-time login
is `python -m jobtool.platform_login hirist`: a headful real-Chrome window opens
`login_url`, the user signs in by hand, and the session is exported to
`state/hirist.json`. On each Run, Session_Manager seeds a fresh context from that
file with the existing stealth measures: a clean (non-"HeadlessChrome") UA,
`navigator.webdriver` hidden, `--disable-blink-features=AutomationControlled`, and
headful real Chrome. This is the default for adapters that do **not** set
`uses_persistent_profile`.

**Decision point — Cloudflare/Akamai fallback.** If, during implementation, hirist
proves to sit behind a challenge that invalidates a cookies-only `storage_state`
(so the session fails to carry over between Runs), fall back to the existing
`uses_persistent_profile` mechanism used by Indeed:

```python
# Only if storage_state proves insufficient (TBV):
uses_persistent_profile = True
```

Setting that flag makes **both** the engine (`_open_persistent_platform`) and the
login helper (`_login_persistent`) use a persistent context rooted at
`state/hirist_profile`, so the challenge token / device fingerprint established at
login persist into automated Runs. No engine change is required — the flag is
already honored generically.

**Expectation.** hirist is Naukri-owned and likely sits behind the same Akamai edge
as Naukri (which the existing stealth already beats) rather than Indeed's
Cloudflare. So the **default storage_state path is expected to work**, and the
persistent-profile fallback is a documented contingency, not the starting point.

## 1.4 Risks

- **ToS / bot-detection.** Automated apply may violate hirist ToS and risks account
  flags. Mitigated by: conservative one-click-only apply, humanized delays
  (engine), a modest daily cap (10), and reuse of the proven stealth session.
- **Blast-radius isolation.** A hirist selector/navigation fault raises
  `AdapterError`, which the engine already treats as a **per-platform** Degraded
  condition (screenshot, alert, continue). A hirist failure degrades only hirist;
  Naukri/LinkedIn/Indeed in the same Run are unaffected.
- **Slower / fewer listings.** Screened/premium board → fewer results and possibly
  slower pages. Handled by a modest cap and the engine's existing waits; not a
  correctness risk.
- **Provisional selectors.** Highest practical risk: the live DOM is unverified.
  Mitigated by the invariant-locator policy (role/text/label), explicit fallbacks,
  and the TBV checklist — all contained to one module.

---

# Part 2 — Low-Level Design

All code below is **Python** (the project language) and uses the shared
invariant-locator helpers from `base.py` (`role`, `text`, `label`,
`listitem_with_text`). No deep CSS or hashed-class chains (Req 9.1). Signatures and
provisional bodies mirror `NaukriAdapter`/`IndeedAdapter` so the module reads as a
natural sibling. **This design document contains no application code to be shipped;
the snippets are specifications/skeletons for the implementer.**

## 2.1 Class skeleton

```python
# src/jobtool/adapters/hirist.py
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator
from urllib.parse import quote_plus, urlsplit

from jobtool.adapters.base import AdapterError, role, text
from jobtool.adapters.registry import register
from jobtool.core.models import ApplyOutcome, JobListing, SearchPrefs

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps Playwright import lazy
    from playwright.async_api import Locator, Page

__all__ = ["HiristAdapter", "hirist"]

log = logging.getLogger("jobtool")


class HiristAdapter:
    """Adapter for hirist.tech (structurally satisfies ``PlatformAdapter``).

    Conservative auto-apply (mirrors Naukri/Indeed): only a native
    "Apply in just one click" submission maps to APPLIED; off-platform or
    questionnaire/chatbot flows -> NEEDS_MANUAL; no apply control -> PARSE_FAILED.
    """

    name = "hirist"
    # TBV: confirm the live sign-in URL / host.
    login_url = "https://www.hirist.tech/login"

    # Provisional base host. hirist.com redirects to the recruiter side; the
    # candidate/job-seeker site is www.hirist.tech. TBV against the live site.
    _BASE = "https://www.hirist.tech"

    # Timeout (ms) for invariant-locator interactions during search/auth/apply.
    _ACTION_TIMEOUT_MS = 15_000

    # Start on the Naukri-style storage_state path. If hirist turns out to sit
    # behind a challenge that a cookies-only storage_state cannot carry across
    # Runs, flip this to True to reuse state/hirist_profile (Indeed precedent).
    # uses_persistent_profile = True   # (fallback — enable only if TBV says so)
```

## 2.2 `parse_job_id(url)` — pure URL parser

**Purity (Req 4.2):** no I/O, no browser; importable/testable without Playwright.
**Stability (Req 4.2):** the query string and fragment are discarded so adding,
removing, or reordering tracking params never changes the id; equivalent URLs map
to the same id. Raises `ValueError` when unparseable so the engine records a
deterministic `FAILED_PARSING`.

**Provisional id rule (TBV).** hirist job URLs are *assumed* to carry a canonical
numeric id as either (a) the trailing all-digit token of the last path segment of
a slugged URL (e.g. `/j/backend-engineer-acme-1234567`), (b) a purely-numeric final
path segment (e.g. `/job/1234567`), or (c) an explicit `jobId`/`id` segment. The
exact shape is **unverified** and must be confirmed against the live site.

```python
# Provisional id shapes (TBV against live hirist URLs):
_TRAILING_DIGITS = re.compile(r"(\d{4,})$")          # slug ...-<id>
_ID_SEGMENT = re.compile(r"^(?:job)?id=?(\d+)$", re.IGNORECASE)  # jobId=NNN / id=NNN

def parse_job_id(self, url: str) -> str:
    if not url or not url.strip():
        raise ValueError("cannot parse job id from empty url")

    parts = urlsplit(url.strip())
    path = parts.path or ""           # query + fragment deliberately ignored
    segments = [s for s in path.split("/") if s]
    if not segments:
        raise ValueError(f"no path segments to parse a job id from: {url!r}")

    # (1) explicit jobId/id segment anywhere in the path.
    for seg in segments:
        m = _ID_SEGMENT.match(seg)
        if m:
            return m.group(1)

    last = segments[-1]
    # (2) a purely-numeric final segment is itself the id.
    if last.isdigit():
        return last
    # (3) trailing digit run on a slug (the common assumed shape).
    m = _TRAILING_DIGITS.search(last)
    if m:
        return m.group(1)

    raise ValueError(f"could not parse a hirist job id from url: {url!r}")
```

> **TBV:** the real id shape (numeric vs hashed token, path vs query, min length).
> If hirist uses a non-numeric/hashed id (like Indeed's `jk`), swap the regexes for
> a `jk`-style query/fragment parser — the *contract* (pure, tracking-param-stable,
> raises on failure) stays identical.

## 2.3 `search(page, prefs)` — results snapshot before yielding

**Critical lesson from Naukri/Indeed:** the engine navigates the page away for each
job (JD fetch + apply), which invalidates live result-card locators mid-iteration.
Therefore `search` **materializes every `JobListing` into a snapshot list BEFORE
yielding any** of them. Unparseable cards are skipped (not raised). Any
selector/navigation fault raises `AdapterError` → Degraded (Req 9.2).

Search URL is built from `SearchPrefs`: `keywords`, `locations`,
`experience_years`, and — *if hirist supports them* — recency (`max_job_age_days`)
and sort-by-date so each Run sees fresh postings (mirrors Naukri's `sort=f` /
Indeed's `sort=date&fromage`).

```python
async def search(self, page: "Page", prefs: SearchPrefs) -> AsyncIterator[JobListing]:
    try:
        await self._run_search(page, prefs)
    except AdapterError:
        raise
    except Exception as exc:                      # nav/selector failure -> Degraded
        raise AdapterError(f"hirist search failed: {exc}") from exc

    # Provisional result-card locator with fallbacks (TBV). Prefer invariant
    # locators: a results list of listitems, else job-detail anchors by href shape.
    cards = page.get_by_role("listitem")
    try:
        if await cards.count() == 0:
            cards = page.locator("a[href*='/job'], a[href*='/j/']")  # TBV href shape
        count = await cards.count()
    except Exception as exc:
        raise AdapterError(f"hirist results enumeration failed: {exc}") from exc

    snapshot: list[JobListing] = []
    seen: set[str] = set()
    for i in range(count):
        listing = await self._read_card(cards.nth(i))
        if listing is not None and listing.job_id not in seen:
            seen.add(listing.job_id)
            snapshot.append(listing)
    for listing in snapshot:                       # yield only AFTER full snapshot
        yield listing

async def _run_search(self, page: "Page", prefs: SearchPrefs) -> None:
    """Navigate the hirist results URL built from prefs. Provisional (TBV)."""
    q = quote_plus(" ".join(prefs.keywords).strip())
    loc = quote_plus(" ".join(prefs.locations).strip())
    # TBV: real search path + param names (q/keyword, location, experience, sort,
    # recency). Provisional shape below.
    url = f"{self._BASE}/jobs?keyword={q}&location={loc}"
    if getattr(prefs, "experience_years", 0):
        url += f"&experience={int(prefs.experience_years)}"      # TBV param name
    if getattr(prefs, "max_job_age_days", 0):
        url += f"&postedSince={int(prefs.max_job_age_days)}"     # TBV: if supported
    url += "&sort=date"                                          # TBV: if supported
    try:
        await page.goto(url, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(2_000)
    except Exception as exc:
        raise AdapterError(f"hirist search navigation failed: {exc}") from exc

async def _read_card(self, card: "Locator") -> JobListing | None:
    """Build a JobListing from one result card. Returns None if unparseable.

    Provisional locators (TBV): the title anchor carries the job URL; company is a
    sibling text. Prefer role/text; fall back to href shape.
    """
    try:
        link = card.get_by_role("link").first                   # TBV: title anchor
        if await link.count() == 0:
            link = card.locator("a[href*='/job'], a[href*='/j/']").first  # TBV
        if await link.count() == 0:
            return None
        href = await link.get_attribute("href")
        if not href:
            return None
        url = href if href.startswith("http") else f"{self._BASE}{href}"
        try:
            job_id = self.parse_job_id(url)
        except ValueError:
            return None                                          # skip unparseable
        title = (await link.inner_text()).strip() or None
        company = await self._text_or_none(card)                 # TBV: company node
        description = title or ""
        return JobListing(url=url, job_id=job_id, title=title,
                          company=company, description=description)
    except Exception:
        return None                                              # malformed card -> skip
```

## 2.4 `is_authenticated(page)` — never raises

Navigate a logged-in-only page and probe a signed-in affordance by role/text.
Return `False` on redirect-to-login or any error (so the engine requests a
session-expiry alert, Req 1.5, rather than crashing). **Never raises.**

```python
async def is_authenticated(self, page: "Page") -> bool:
    try:
        # TBV: a page that only renders when signed in (dashboard / applied jobs).
        await page.goto(f"{self._BASE}/dashboard", wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(2_000)
    except Exception:
        return False

    # Redirected to login => not authenticated.
    if "login" in (urlsplit(page.url).path or "").lower():       # TBV login path token
        return False

    try:
        # Signed-in affordance (profile/account/logout) by role+accessible name.
        affordance = page.get_by_role(
            "link", name=re.compile(r"profile|my account|logout|sign out|dashboard", re.I)
        )
        if await affordance.count():
            return True
        menu = page.get_by_role("button", name=re.compile(r"account|profile", re.I))
        if await menu.count():
            return True
        # Fallback: absence of a prominent "Sign in"/"Login" affordance.
        sign_in = page.get_by_role("link", name=re.compile(r"^\s*(sign in|login)\b", re.I))
        return (await sign_in.count()) == 0
    except Exception:
        return False
```

## 2.5 `apply(page, listing, resume_path)` — conservative

Policy, in order:
1. **Already applied** (confirmation present on load) → `APPLIED` (idempotent).
2. **Native one-click apply** ("Apply in just one click") clicked and confirmed on
   `hirist.tech` → `APPLIED`.
3. **Off-platform** (click leaves `hirist.tech`, or an "apply on company site"
   affordance) → `NEEDS_MANUAL`.
4. **Questionnaire / chatbot** opened (fields we do not auto-fill) → `NEEDS_MANUAL`.
5. **No apply control** found → `PARSE_FAILED`.
6. **Nav/selector interaction failure** → raise `AdapterError` (→ Degraded).

The engine maps `NEEDS_MANUAL` → `MANUAL_APPLY` and notifies the user with a link.

```python
async def apply(self, page: "Page", listing: JobListing, resume_path: Path) -> ApplyOutcome:
    try:
        await page.goto(listing.url, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(2_000)
    except Exception as exc:
        raise AdapterError(f"hirist apply navigation failed: {exc}") from exc

    # (1) Already applied?
    try:
        if await self._applied_confirmation_present(page):
            return ApplyOutcome.APPLIED
    except Exception:
        pass

    try:
        # (3a) Explicit off-platform affordance -> manual.
        external = page.get_by_role(
            "link", name=re.compile(r"apply on company (?:site|website)|company site", re.I)
        )
        if await external.count():
            return ApplyOutcome.NEEDS_MANUAL

        # (2) Native one-click apply. TBV exact label; "Apply in just one click"
        # is advertised. Match a button whose accessible name starts with "Apply".
        apply_btn = page.get_by_role("button", name=re.compile(r"apply.*one click|^\s*apply\b", re.I))
        if await apply_btn.count() == 0:
            apply_btn = page.get_by_role("link", name=re.compile(r"^\s*apply\b", re.I))  # TBV
        if await apply_btn.count() == 0:
            return ApplyOutcome.PARSE_FAILED

        await apply_btn.first.click(timeout=self._ACTION_TIMEOUT_MS)
        await page.wait_for_timeout(3_000)
    except Exception as exc:
        raise AdapterError(f"hirist apply interaction failed: {exc}") from exc

    try:
        # (3b) Click left hirist.tech -> off-platform -> manual.
        if "hirist" not in urlsplit(page.url).netloc:
            return ApplyOutcome.NEEDS_MANUAL

        # (2) One-click confirmation?
        if await self._wait_for_applied_confirmation(page):
            return ApplyOutcome.APPLIED

        # (4) Questionnaire / chatbot opened -> manual (we don't auto-fill).
        body = ""
        try:
            body = await page.locator("body").inner_text()
        except Exception:
            pass
        if re.search(r"question|screening|continue|next|answer the following", body, re.I):  # TBV
            return ApplyOutcome.NEEDS_MANUAL

        # No confirmation and nothing recognized -> do not falsely report success.
        return ApplyOutcome.NEEDS_MANUAL
    except Exception as exc:
        raise AdapterError(f"hirist apply confirmation failed: {exc}") from exc

async def _applied_confirmation_present(self, page: "Page") -> bool:
    try:
        body = await page.locator("body").inner_text()
    except Exception:
        return False
    # TBV exact confirmation copy.
    return bool(re.search(r"applied|application sent|successfully applied", body, re.I))

async def _wait_for_applied_confirmation(self, page: "Page") -> bool:
    for _ in range(10):                                # up to ~5s
        if await self._applied_confirmation_present(page):
            return True
        await page.wait_for_timeout(500)
    return False
```

## 2.6 Optional `fetch_description(page, listing)` — LLM fit-gate

The engine prefers an adapter `fetch_description` when present (otherwise it reads
whole-page text). Reading the **real JD container** — not whole-page chrome —
avoids feeding the LLM nav/cookie boilerplate (the lesson that caused Indeed's
low-confidence guesses). Falls back to body text, then returns `""` on failure so
the gate falls back to the search-card text.

```python
async def fetch_description(self, page: "Page", listing: JobListing) -> str:
    try:
        await page.goto(listing.url, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=self._ACTION_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(1_500)
    except Exception:
        return ""

    parts: list[str] = []
    try:
        title_el = page.locator("h1, h2").first                  # role/seniority signal
        if await title_el.count():
            t = (await title_el.inner_text()).strip()
            if t:
                parts.append(t)
    except Exception:
        pass
    # TBV: the real JD container selector on the hirist detail page.
    for sel in ("[class*='jobDescription']", "[class*='job-description']",
                "article", "main"):
        try:
            el = page.locator(sel).first
            if await el.count():
                body = (await el.inner_text()).strip()
                if body:
                    parts.append(body)
                    break
        except Exception:
            continue

    out = "\n".join(parts).strip()
    if out:
        return out[:6000]
    try:
        return (await page.locator("body").inner_text())[:6000]  # last-resort fallback
    except Exception:
        return ""
```

## 2.7 Registration + import sites

```python
# end of src/jobtool/adapters/hirist.py
hirist = register(HiristAdapter())
```

```python
# src/jobtool/core/scraper_engine.py  — _default_registry()
import jobtool.adapters.naukri    # noqa: F401
import jobtool.adapters.linkedin  # noqa: F401
import jobtool.adapters.indeed    # noqa: F401
import jobtool.adapters.hirist    # noqa: F401 - registers the hirist adapter   # ADD
```

```python
# src/jobtool/platform_login.py  — _registry()
import jobtool.adapters.naukri    # noqa: F401
import jobtool.adapters.linkedin  # noqa: F401
import jobtool.adapters.indeed    # noqa: F401
import jobtool.adapters.hirist    # noqa: F401 - registers the hirist adapter   # ADD
```

`_login_urls()` derives `{name: login_url}` from the registry automatically, so no
further login-helper change is needed.

## 2.8 Config changes

```jsonc
{
  "platforms": ["naukri", "hirist"],      // add "hirist"
  "daily_caps": {
    "naukri": 20,
    "indeed": 10,
    "hirist": 10                           // modest cap — screened/premium board
  }
}
```

`Config_Validator` already validates arbitrary platform names and per-platform
caps (the engine resolves each `platforms` entry via `get_adapter`, and
`daily_caps` is a free-form `dict[str, int]`), so **no validator change is
needed**. `config.example.json` should be updated to mirror this for discoverability.

## 2.9 Testing strategy

**Pure property test (now).** Extend `tests/test_job_id_parsing.py` with a hirist
section mirroring the Naukri/Indeed sections: a Hypothesis strategy builds valid
hirist URLs carrying a known id (slugged `/j/<slug>-<id>`, numeric `/job/<id>`,
and `jobId=<id>` shapes), then `_assert_stable(...)` asserts the planted id is
recovered and is invariant to tracking-param add/remove/reorder (Req 4.2). This
needs no browser and runs with the rest of the suite. Example skeleton:

```python
_hirist = HiristAdapter()
_hirist_slugged = st.builds(
    lambda slug, jid: (f"https://www.hirist.tech/j/{slug}-{jid}", jid), _slug, _job_id)
_hirist_numeric = st.builds(
    lambda jid: (f"https://www.hirist.tech/job/{jid}", jid), _job_id)
_hirist_url = st.one_of(_hirist_slugged, _hirist_numeric)

@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(case=_hirist_url, params=_tracking_params)
def test_hirist_job_id_parsing_is_stable(case, params):
    clean_url, expected_id = case
    assert _hirist.parse_job_id(clean_url) == expected_id
    _assert_stable(_hirist.parse_job_id, clean_url, params)
```

> The suite currently has **74 passing tests**; the hirist property test(s) add to
> that count. Update the hirist URL strategies once the real id shape is verified.

**HTML-fixture integration tests (after live-selector capture).** Once the live DOM
is captured, add saved-HTML fixtures (mirroring `tests/fixtures/naukri_apply_*.html`)
for: a search results page (card enumeration + snapshot-before-yield), a one-click
apply success (`APPLIED`), an already-applied page (`APPLIED` idempotent), an
off-platform / company-site page (`NEEDS_MANUAL`), a questionnaire/chatbot page
(`NEEDS_MANUAL`), and a page with no apply control (`PARSE_FAILED`). These lock the
selectors against regressions without hitting the live site.

---

## 2.10 TO-BE-VERIFIED checklist (implementation gate)

Nothing below is final until confirmed against the live `www.hirist.tech` DOM:

- [ ] **Base host** `_BASE = "https://www.hirist.tech"` (and that `hirist.com`
      redirects to the recruiter side, so it must not be used).
- [ ] **`login_url`** — the real sign-in URL.
- [ ] **Session strategy** — storage_state (`state/hirist.json`) carries across
      Runs; if not, set `uses_persistent_profile = True` (→ `state/hirist_profile`).
- [ ] **Job-id URL shape** — numeric vs hashed token; path vs query; the
      `parse_job_id` regexes (`_TRAILING_DIGITS`, `_ID_SEGMENT`) and min digit
      length.
- [ ] **Search URL** — path and param names (`keyword`/`q`, `location`,
      `experience`, recency `postedSince`/`fromage`, `sort` by date) and which are
      actually supported.
- [ ] **Result-card locator** — listitem vs anchor-by-href; the title-anchor and
      company-text locators in `_read_card`.
- [ ] **Signed-in probe page + affordance** — the logged-in-only URL and the
      role/text used in `is_authenticated`; the login-redirect path token.
- [ ] **Apply control** — exact accessible name for the native
      "Apply in just one click" button, and the applied-confirmation copy.
- [ ] **Off-platform / questionnaire detection** — the host-change check and the
      questionnaire/chatbot text/locator.
- [ ] **JD container selector** — the real job-description container for
      `fetch_description`.
- [ ] **Fixtures** — capture the six HTML fixtures listed in §2.9.

---

## Dependencies

No new runtime or test dependencies. Reuses Playwright (async Chrome), the existing
`register`/`REGISTRY`, `PlatformAdapter`, `JobListing`/`ApplyOutcome`/`SearchPrefs`,
Session_Manager stealth, the LLM fit-gate, Resume_Tailor, Tracker_CSV, the WhatsApp
Notifier, Hypothesis (property test), and pytest.

## Assumptions (explicit)

- hirist offers a genuine native one-click apply reachable while signed in (per its
  "Apply in just one click" advertising).
- Being Naukri-owned, hirist's edge/anti-bot behavior is closer to Naukri (Akamai,
  which stealth already beats) than Indeed (Cloudflare); storage_state is the
  default, persistent-profile the documented fallback.
- Job ids are stable, derivable from the URL, and tracking-param-independent (the
  provisional parser assumes numeric; adjust if hashed).
- The engine, session model, tracker, notifier, fit-gate, resume tailor, and
  `Config_Validator` are unchanged by this feature.
