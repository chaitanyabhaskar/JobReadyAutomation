# Design Document

## Overview

The Tool is a self-hosted, Windows-based job application automation system. Each invocation is a single short-lived process (a Run) triggered by Windows Task Scheduler twice daily. A Run authenticates to job platforms via persisted Playwright storage state, searches and applies to matching jobs with humanized behavior, tailors the user's resume per job, records every attempt in a plain CSV, processes recruiter emails over IMAP to advance application statuses, and pushes summaries and alerts over WhatsApp Web. There is no daemon and no shared in-memory state between Runs: all cross-Run coordination happens through files on disk (the Tracker_CSV, the storage-state folder, and a lock file).

### Technology Choices

- **Python + Playwright (async API).** Playwright's async API is chosen over sync because a Run interleaves inherently I/O-bound waits (navigation, network idle, humanized `asyncio.sleep` delays, element polling) and benefits from a single `asyncio` event loop that also drives the WhatsApp Web page and can overlap IMAP work with browser idle time. The async API also composes cleanly with per-platform timeouts and cancellation. Platforms are still processed sequentially (one browser context at a time) to keep behavior human-like and avoid detection signals; async is for clean waiting, not parallelism.
- **`imaplib` (`IMAP4_SSL`) for email.** Standard-library IMAP over TLS; no third-party dependency, satisfies the TLS requirement directly.
- **WhatsApp Web automation via Playwright for notifications.** Uses the user's own logged-in WhatsApp Web session (free). This is explicitly less reliable than a managed messaging API: the session can expire and require manual QR re-authentication, and selectors can drift. The Notifier therefore treats delivery as best-effort — failure to deliver is logged and never aborts a Run.
- **Windows Task Scheduler** with two triggers; one short-lived process per trigger.
- **Plain CSV tracker** opened in Excel. Written with atomic replace (write temp file, `os.replace`) guarded by a file lock, which is sufficient for a single short-lived writer protected against overlapping Runs by the Run lock.

### Design Principles

1. **File-backed state, stateless process.** The daily cap, dedup history, and status all derive from re-reading the CSV at Run start. Two Runs on the same day coordinate purely through the CSV.
2. **Isolation of failure.** A failure in one Platform (expired session, broken selector, questionnaire wall) marks that Platform Degraded and the Run continues with the rest. The Run never crashes on a per-Platform fault.
3. **Validate before acting.** All config, secrets, and the Base_Resume path are checked before any browser launches.
4. **Invariant locators.** Adapters locate elements by visible text, ARIA role, and relative position, not brittle class chains, so sites can change layout without breaking the adapter.
5. **Extensible adapters.** New platforms are added by implementing one interface; the engine is platform-agnostic.

## Architecture

### High-Level Architecture

```
Windows Task Scheduler (10:00 IST / 15:00 IST)
        |
        v
   [ Run Entrypoint ]  --- acquires Run Lock (skip + log if held)
        |
        v
  [ Config_Validator ] -- validates config.json, secrets, Base_Resume path
        |   (on failure: log + config-error alert, exit before any browser)
        v
  [ Session_Manager ] --- loads Storage_State per platform
        |
        v
  [ Scraper_Engine ] ------------------------------+
     | for each Supported_Platform:                |
     |   adapter.search() -> listings              |
     |   for each listing:                         |
     |     parse Unique_Job_ID                     |
     |     Tracker.is_duplicate()? -> SKIP_DUP     |
     |     cap reached? -> stop platform           |
     |     Resume_Tailor.tailor() (fallback=Base)  |
     |     adapter.apply(resume) -> APPLIED/other  |
     |     Tracker.write(record)                   |
     +---------------------------------------------+
        |
        v
  [ Email_Processor ] --- IMAP/TLS; filter, match, Tracker.update_status()
        |
        v
  [ Notifier ] ----------- WhatsApp Web: run summary, high-priority, warnings
        |
        v
   release Run Lock; process exits
```

### Component List

| Component | Responsibility |
|-----------|----------------|
| **Run Entrypoint / Orchestrator** | Owns the Run lifecycle, acquires/releases the Run Lock, invokes components in order, guarantees clean termination and the end-of-run summary. |
| **Config_Validator** | Loads and validates `config.json`, loads secrets from environment/secure profile, verifies the Base_Resume path, and gates all browser work. |
| **Session_Manager** | Loads/persists Playwright storage state per Platform; supports one-time manual login; detects expired/rejected sessions. |
| **Scraper_Engine** | Platform-agnostic driver: iterates Supported_Platforms, runs search, dedup, cap enforcement, tailoring, submission, humanized delays, and Degraded handling. |
| **Platform Adapter (interface)** | Per-site implementation (NaukriAdapter, LinkedInAdapter) using invariant locators. |
| **Resume_Tailor** | Generates a Tailored_Resume from the Base_Resume per listing; falls back to Base_Resume on error. |
| **Tracker** | Reads/writes the Tracker_CSV; dedup lookups; same-day APPLIED counting; status updates; atomic write under lock. |
| **Email_Processor** | Connects over IMAP/TLS; filters unread recruiter mail; classifies by phrase; matches to records; drives status updates. |
| **Notifier** | Sends run summaries, high-priority alerts, and warnings over WhatsApp Web; logs undelivered messages. |
| **Scheduler Integration** | Windows Task Scheduler task definition (two triggers) invoking the entrypoint. |

## Components and Interfaces

Interfaces below are shown in Python (async where I/O is involved). Signatures are illustrative of contracts, not final code.

### Run Entrypoint / Orchestrator

```python
async def run() -> int:
    """Single Run. Returns process exit code. Never raises for per-platform faults."""
    lock = RunLock(LOCK_PATH)
    if not lock.acquire():                 # Req 8.3
        log.info("Run skipped: another Run holds the lock")
        return 0
    try:
        config, secrets = Config_Validator.load_and_validate()   # Req 3.2-3.4
        results = await Scraper_Engine(config, secrets).process_all()
        email_events = Email_Processor(config, secrets).process()
        Notifier(config, secrets).send_summary(results, email_events)
        return 0
    finally:
        lock.release()
```

The Run Lock is a file in the state folder created with exclusive-create semantics (`O_CREAT | O_EXCL`) containing the PID and start time. A stale lock (PID not alive) is reclaimed. Missed triggers need no special handling: each Run simply reads current CSV state and proceeds; there is no catch-up queue (Req 8.4).

### Config_Validator

```python
@dataclass
class Secrets:
    email_user: str
    email_password: str          # IMAP app password
    # never logged; see redaction in Notifier/logging

class Config_Validator:
    @staticmethod
    def load_and_validate() -> tuple[Config, Secrets]:
        """Validate config.json well-formedness, required keys, per-platform caps,
        recruiter domains, phrase patterns, base_resume path (exists+readable),
        resume_output_folder, and IMAP settings. Load secrets from env / secure
        profile only. On any failure: log to log folder, send config-error alert,
        and raise StartupError BEFORE any browser launches."""
```

Validation runs entirely before Session_Manager/Scraper_Engine are constructed, satisfying "before any browser automation starts."

### Session_Manager

```python
class Session_Manager:
    def __init__(self, state_dir: Path): ...

    async def new_context(self, browser, platform: str) -> BrowserContext:
        """Create a context seeded with the platform's storage_state file.
        If none exists, raise NoSessionError (prompting one-time manual login)."""

    async def manual_login(self, browser, platform: str, login_url: str) -> None:
        """Open a headed context, let the user log in, then export
        storage_state to <state_dir>/<platform>.json."""   # Req 1.3, 1.4

    @staticmethod
    def is_session_valid(context, platform_adapter) -> bool:
        """Probe a known authenticated element/URL; False if redirected to login."""
```

On an invalid/expired session the Scraper_Engine marks the Platform Degraded, asks the Notifier for a session-expiry alert, and continues (Req 1.5).

### Platform Adapter Interface

The abstraction that makes new sites pluggable. Every adapter speaks in terms of invariant locators.

```python
class PlatformAdapter(Protocol):
    name: str                      # e.g. "naukri", "linkedin"
    login_url: str

    async def search(self, page: Page, prefs: SearchPrefs) -> AsyncIterator[JobListing]:
        """Yield listings matching prefs using text/role/relative locators."""

    def parse_job_id(self, url: str) -> str:
        """Pure: extract Unique_Job_ID from a job URL. Stable under benign
        query-param reordering / extra tracking params."""   # Req 4.2

    async def is_authenticated(self, page: Page) -> bool:
        """Role/text probe for a logged-in-only element."""

    async def apply(self, page: Page, listing: JobListing, resume_path: Path) -> ApplyOutcome:
        """Attempt in-platform apply, attaching resume_path. Returns:
           APPLIED | NOT_APPLICABLE (external questionnaire / off-platform) | PARSE_FAILED.
           Raises AdapterError on selector/navigation failure -> Degraded."""


@dataclass
class JobListing:
    url: str
    job_id: str
    title: str | None
    company: str | None
    description: str          # used by Resume_Tailor for keywords

class ApplyOutcome(Enum):
    APPLIED = "APPLIED"
    NOT_APPLICABLE = "NOT_APPLICABLE"   # maps to not-completed status
    PARSE_FAILED = "PARSE_FAILED"
```

**Invariant-locator convention** (Req 9.1): adapters use, in order of preference, `get_by_role(...)`, `get_by_text(...)`, `get_by_label(...)`, and relative locators (`page.get_by_role("listitem").filter(has_text=...)`). Deep CSS/class chains are prohibited. Each adapter concentrates all site-specific selectors in one module so a layout change touches one file.

Adding a new site = implement `PlatformAdapter`, register it in the adapter registry keyed by `name`, and add the platform to `config.json` `platforms`.

### Scraper_Engine

```python
class Scraper_Engine:
    async def process_all(self) -> RunResults:
        for platform in self.supported_platforms():       # Req 2.4
            try:
                await self._process_platform(platform)
            except Exception as e:
                self._mark_degraded(platform, e)           # Req 9.2, 9.3
        return self.results

    async def _process_platform(self, platform):
        adapter = REGISTRY[platform]
        context = await self.sessions.new_context(self.browser, platform)
        page = await context.new_page()
        if not await adapter.is_authenticated(page):
            raise SessionExpired(platform)                 # -> Degraded + alert (Req 1.5)
        applied_today = self.tracker.count_applied_today(platform)   # Req 5.1/5.3
        async for listing in adapter.search(page, self.prefs):
            self.results.scanned += 1
            job_id = adapter.parse_job_id(listing.url)
            if self.tracker.has_applied(job_id):           # Req 4.3
                self.tracker.write(record(listing, Status.SKIPPED_DUPLICATE))  # Req 4.4
                continue
            if applied_today >= self.cap(platform):        # Req 5.2
                break
            resume_path, used_fallback = self.tailor.tailor(listing)  # Req 11.2
            outcome = await adapter.apply(page, listing, resume_path)
            self.tracker.write(record_from(listing, outcome, resume_path, used_fallback))
            if outcome is ApplyOutcome.APPLIED:
                applied_today += 1
                self.results.applied += 1
            await humanized_delay()                        # Req 4.5
```

Humanized behavior helpers: `humanized_delay()` sleeps `random.uniform(7, 18)` s between applications; hover helper draws `random.uniform(0.5, 2.0)` s; scrolling steps in small randomized increments (Req 4.5, 4.6).

### Resume_Tailor

```python
class Resume_Tailor:
    def __init__(self, base_resume_path: Path, output_dir: Path): ...

    def tailor(self, listing: JobListing) -> tuple[Path, bool]:
        """Return (resume_path, used_fallback).
        Success -> (tailored_path, False); failure -> (base_resume_path, True)."""
```

**Default approach (python-docx on a `.docx` Base_Resume):**

1. Load the Base_Resume into an in-memory model of ordered sections (Summary, Skills, Experience bullets, etc.). Only existing content is ever referenced.
2. Extract keywords from `listing.title` + `listing.description` (lowercased tokens minus stopwords; multi-word skills matched as phrases).
3. **Re-emphasize and reorder existing content only:**
   - Score each Skills entry and each Experience bullet by keyword overlap with the listing.
   - Reorder the Skills list and bullets within each role so the highest-scoring existing items appear first.
   - Optionally bold matched existing keywords where they already appear.
   - **No new experience, skill, or qualification is ever introduced** (Req 11.3). The set of content items in the output is a permutation/emphasis of the Base_Resume's items — nothing added.
4. Save to `<output_dir>/resume_<Unique_Job_ID>.docx` (filename contains the Unique_Job_ID, Req 11.4).
5. On any failure (Base_Resume missing at generation time, parse/render error): return the Base_Resume path with `used_fallback=True`, and the Scraper_Engine/Resume_Tailor logs a tailoring-fallback warning (Req 11.7).

The approach is intentionally implementation-agnostic at the interface boundary (`tailor()` returns a path), so an alternative engine (e.g., template-driven rendering) can replace the python-docx default without changing callers.

Pipeline placement: tailoring is invoked **after** the dedup check and cap check and **before** `adapter.apply()` (Req 11.2). The resulting path is attached to the application (Req 11.5) and its reference + fallback flag are written to the Application_Record (Req 11.6).

### Tracker

```python
class Tracker:
    def has_applied(self, job_id: str) -> bool:               # Req 4.3
    def count_applied_today(self, platform: str) -> int:      # Req 5.1/5.3
    def write(self, record: ApplicationRecord) -> None:       # atomic + locked
    def update_status(self, job_id_or_match, new_status: Status) -> None:  # Req 6.6

    def _atomic_write_all(self, rows): ...
        # write to tracker.csv.tmp, flush+fsync, os.replace(tmp, tracker.csv)
```

All reads re-load the CSV from disk (no caching across Runs). Writes rewrite the file atomically while holding a short-lived file lock (`portalocker`/`msvcrt`), which is safe because the Run Lock already prevents a second concurrent Run.

### Email_Processor

```python
class Email_Processor:
    def process(self) -> list[HighPriorityEvent]:
        with imaplib.IMAP4_SSL(host, port) as imap:    # Req 7.1 (TLS)
            imap.login(user, password)
            for msg in self._unread_from_recruiter_domains(imap):   # Req 7.2
                category = self._classify(msg)                      # Req 7.3
                if category is None:
                    self._mark_read(msg); continue
                candidates = self.tracker.find(company=..., platform=...)  # Req 7.4
                if len(candidates) == 0:
                    log_unmatched(msg)                              # Req 7.6
                elif len(candidates) == 1:
                    self.tracker.update_status(candidates[0], STATUS[category])  # Req 7.5
                else:
                    target = max(candidates, key=lambda r: r.timestamp)   # Req 7.7
                    self.tracker.update_status(target, STATUS[category])
                    log_ambiguous(msg, candidates)
                self._mark_read(msg)                                # Req 7.8
                if category in HIGH_PRIORITY: events.append(...)    # Req 10.3
        return events
```

Phrase→status map: `Application Viewed→VIEWED`, `Shortlisted→SHORTLISTED`, `Interview Schedule→INTERVIEW`, `Assessment Link Available→ASSESSMENT`. `INTERVIEW` and `ASSESSMENT` are High_Priority_Events.

### Notifier

```python
class Notifier:
    def send_summary(self, results, events) -> None:    # Req 10.2
    def send_high_priority(self, company, event_type) -> None:   # Req 10.3
    def send_warning(self, text) -> None:               # Req 10.4
    def _send(self, body) -> None:
        """Drive WhatsApp Web. On unavailable session: log undelivered + return."""  # Req 10.5
```

All message bodies pass through a redaction filter that strips any configured Secret value before send/log (Req 3.5).

## Data Models

### Tracker_CSV Schema

One row per Application_Record. Plain CSV with a header row, UTF-8, RFC-4180 quoting (fields with commas/quotes/newlines are quoted) so it opens cleanly in Excel.

| Column | Type | Notes |
|--------|------|-------|
| `job_title` | string | From listing; may be empty if parse failed |
| `company` | string | Used for email matching (Req 7.4) |
| `platform` | string | e.g. `naukri`, `linkedin`; used for cap + email matching |
| `unique_job_id` | string | Parsed from URL (Req 4.2); dedup key |
| `timestamp` | ISO-8601 string | Local time with offset; used for same-day cap + most-recent email match |
| `status` | enum (below) | Lifecycle + email-driven |
| `resume_reference` | string (path) | Path to Tailored_Resume, or Base_Resume path on fallback (Req 11.6) |
| `resume_fallback` | bool (`true`/`false`) | `true` when Base_Resume used as fallback (Req 11.7) |

**Status enum:**

```python
class Status(Enum):
    APPLIED = "APPLIED"
    SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE"
    FAILED_PARSING = "FAILED_PARSING"
    NOT_COMPLETED = "NOT_COMPLETED"   # external questionnaire / off-platform (Req 4.7)
    VIEWED = "VIEWED"
    SHORTLISTED = "SHORTLISTED"
    INTERVIEW = "INTERVIEW"
    ASSESSMENT = "ASSESSMENT"
```

### config.json Schema

```jsonc
{
  "platforms": ["naukri", "linkedin"],          // only these are processed (Req 2.4)
  "search_preferences": {
    "keywords": ["backend engineer", "python"],
    "locations": ["Bengaluru", "Remote"],
    "experience_level": "mid",
    "work_mode": "remote"                         // remote | onsite | hybrid
  },
  "daily_caps": { "naukri": 20, "linkedin": 15 }, // per-platform (Req 2.3, 5.x)
  "recruiter_domains": ["naukri.com", "linkedin.com", "myworkday.com", "taleo.net"],
  "phrase_patterns": {
    "VIEWED":      ["your application was viewed", "recruiter viewed"],
    "SHORTLISTED": ["you have been shortlisted", "shortlisted for"],
    "INTERVIEW":   ["interview scheduled", "schedule your interview"],
    "ASSESSMENT":  ["assessment link", "take the test", "coding challenge"]
  },
  "resume": {
    "base_resume_path": "C:/Users/me/resume/base_resume.docx",   // Req 11.1, 11.8
    "resume_output_folder": "C:/Users/me/resume/tailored"         // Req 11.4, 11.8
  },
  "email": {
    "imap_host": "imap.gmail.com",
    "imap_port": 993
    // credentials via env/secure profile, never in this file (Req 3.1)
  }
}
```

Secrets (`EMAIL_USER`, `EMAIL_PASSWORD`) are read from environment variables or a secure local profile — never from `config.json` (Req 3.1, 3.5).

### On-Disk Layout

```
<app_root>/
  config.json
  state/                       # protected folder (Storage_State + lock)
    naukri.json                # Playwright storage_state (cookies + localStorage)
    linkedin.json
    whatsapp.json              # WhatsApp Web session state
    run.lock                   # Run Lock (PID + start time)
  resume/
    base_resume.docx           # Base_Resume (path configurable)
    tailored/
      resume_<unique_job_id>.docx   # one Tailored_Resume per applied job
  tracker.csv                  # Tracker_CSV (atomic replace target)
  logs/
    run-YYYY-MM-DD.log         # per-day run log (secrets redacted)
    screenshots/
      <platform>-<job_id>-<ts>.png   # debug screenshots on failure (Req 9.2)
    unmatched-email.log        # no-match + ambiguous email records (Req 7.6, 7.7)
    undelivered-notifications.log    # WhatsApp failures (Req 10.5)
```

## Key Flows

### Run Lifecycle

Scheduler fires → entrypoint tries to acquire `run.lock`. If held by a live PID, log a skip and exit 0 (Req 8.3). Otherwise: validate config/secrets/resume (fail-fast before any browser, Req 3.2–3.4) → load sessions → scrape+apply across platforms → process email → send WhatsApp summary → release lock → exit. No persistent process remains (Req 8.2). A missed window is not reprocessed; the next Run reads current CSV state and proceeds (Req 8.4).

### Dedup-Before-Apply

For each listing, parse the Unique_Job_ID, then ask the Tracker whether any existing record for that ID has status APPLIED. If so, record `SKIPPED_DUPLICATE` and move on without launching the apply flow or tailoring (Req 4.3, 4.4).

### Daily Cap (shared across both Runs)

At platform start, `count_applied_today(platform)` counts rows with status APPLIED, `platform` matching, and `timestamp` on the current calendar day — regardless of which Run wrote them. Because both daily Runs read the same CSV, the cap is inherently shared (Req 5.1–5.3). The in-Run counter is incremented on each new APPLIED; once it reaches the cap, the platform loop breaks.

### Resume Tailoring Step

After dedup and cap checks pass and before submission, `Resume_Tailor.tailor(listing)` produces a per-job `.docx` named with the Unique_Job_ID by reordering/emphasizing existing Base_Resume content against listing keywords. The returned path is attached to the application and its reference + `resume_fallback=false` are written to the record. On any tailoring failure, the Base_Resume path is attached, a fallback warning is logged, and `resume_fallback=true` is recorded (Req 11.2–11.7).

### Email Match Rule

Connect over IMAP/TLS; evaluate only unread messages from configured recruiter domains; classify subject+body against configured phrase patterns. Resolve the target record by Company **and** Platform referenced in the message:
- 0 candidates → log unmatched, change nothing (Req 7.6).
- 1 candidate → update to the phrase's status (Req 7.5).
- ≥2 candidates → update the record with the most recent Timestamp; log the ambiguous match (Req 7.7).

Every evaluated filtered message is marked read exactly once (Req 7.8). INTERVIEW/ASSESSMENT classifications raise High_Priority_Events for the Notifier (Req 10.3).

### Concurrency Lock

A single `run.lock` created with exclusive-create semantics guarantees only one Run executes at a time; the second overlapping invocation detects the live lock, logs a skip, and exits without doing Run work (Req 8.3). A lock whose PID is no longer alive is treated as stale and reclaimed.

### Missed-Run Handling

No catch-up logic. State is entirely derived from the CSV at Run start, so a Run that fires after a missed window behaves identically to any normal Run (Req 8.4).

### Humanized Delays

Between consecutive applications: uniform random 7–18 s. During listing interaction: hover timings uniform 500–2000 ms and small randomized scroll steps (Req 4.5, 4.6).

## Error Handling

- **Degraded-platform flagging:** Any selector/navigation failure or rejected session for a Platform marks it Degraded, saves a debug screenshot under `logs/screenshots/`, sends a warning alert, and the Run continues with the next Platform (Req 1.5, 9.2, 9.3).
- **Continue-on-failure:** Per-platform work is wrapped so one Platform's exception never aborts the Run or crashes the process; the Run always terminates cleanly and still sends its summary.
- **Session expiry:** Detected via `is_authenticated` probe → Degraded + session-expiry alert (Req 1.5, 10.4).
- **WhatsApp delivery fallback:** If the WhatsApp Web session is unavailable, the undelivered message is written to `logs/undelivered-notifications.log` and the Run continues (Req 10.5).
- **Secrets excluded from logs:** A redaction filter on the logger and the Notifier strips configured Secret values from every emitted line and message (Req 3.5).
- **Startup failures:** Missing/invalid config, secret, or Base_Resume path stops the Run before any browser launches, logs the error, and sends a config-error alert (Req 3.4).
- **Parse failures:** A listing whose required fields cannot be parsed yields a `FAILED_PARSING` record and the Run continues (Req 6.5).

## Security

- **Secrets** (IMAP user/password, any tokens) are read only from environment variables or a secure local profile, never from `config.json` and never written to logs or notifications (Req 3.1, 3.5).
- **State folder protection:** `state/` holds live session cookies/localStorage (effectively bearer credentials for the user's accounts) and the WhatsApp session. It should live under the user profile with filesystem ACLs restricting access to the running user, be excluded from backups/sync that leave the host, and never be committed to version control (`.gitignore`). Treat `*.json` session files as secrets.
- **Least privilege:** The Scheduler task runs as the user, not an elevated account.
- **No outbound exfiltration:** The Tool only contacts the configured job platforms, the user's IMAP server, and WhatsApp Web; it transmits no code or tracker data to third parties.

## Testing Strategy

**Dual approach — property tests for universal logic, example/integration tests for wiring and external services.**

- **Property tests (≥100 iterations each)** target pure/logic layers: `parse_job_id` stability, dedup, same-day cap counting, humanized-timing bounds, CSV write/read round-trip and required-field population, email filter/classification/match resolution (0/1/many + most-recent), resume content-subset invariant and fallback behavior, startup-validation gate, and secret redaction. Tag format: `Feature: job-application-automation, Property {n}: {text}`.
- **Example / unit tests** cover specific scenarios: `FAILED_PARSING` on malformed listings, `NOT_COMPLETED` on external questionnaire, one-Run-then-exit lifecycle, warning alert on fatal interrupt.
- **Integration tests** use saved HTML fixtures for each adapter's `search`/`apply` (no live site in CI) and a mock IMAP server; WhatsApp Web and real platform logins are verified manually/smoke-only.
- **Smoke/config checks** confirm Task Scheduler has two triggers, IMAP uses `IMAP4_SSL`, config schema has caps/resume keys, and the status enum contains all required values.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — a formal statement about what the system should do. Properties bridge human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Storage-state persistence round-trip

*For any* exported Playwright storage-state (cookies + localStorage), persisting it to the state folder and then loading it yields an equivalent storage-state.

**Validates: Requirements 1.4**

### Property 2: Continue-on-failure isolation

*For any* list of Supported_Platforms and *any* subset of them whose session is expired/rejected or whose step raises a selector/navigation error, each failing Platform is marked Degraded (with a debug screenshot and a warning alert) and every non-failing Platform is still processed, and the Run terminates without an unhandled crash.

**Validates: Requirements 1.5, 9.2, 9.3**

### Property 3: Only listed platforms are processed

*For any* configured platform list, the set of Platforms the Tool processes during a Run equals exactly the listed Platforms and includes no Platform outside that list.

**Validates: Requirements 2.4**

### Property 4: Startup validation gate

*For any* configuration and secret set, startup validation succeeds if and only if `config.json` is present and well-formed, all required Secrets are available, and the Base_Resume path refers to an existing readable file; and whenever validation fails, no browser automation is started, the error is logged, and a config-error alert is dispatched.

**Validates: Requirements 3.2, 3.3, 3.4**

### Property 5: Secrets never appear in output

*For any* Run event context containing Secret values, no Secret value appears in any log line or notification message body.

**Validates: Requirements 3.5**

### Property 6: Job-ID parsing is stable

*For any* valid job URL, parsing the Unique_Job_ID is deterministic and yields the same ID when benign tracking query parameters are added, removed, or reordered.

**Validates: Requirements 4.2**

### Property 7: Duplicate detection prevents re-application

*For any* Tracker state and *any* job listing whose Unique_Job_ID already has a record with status APPLIED, the Scraper_Engine submits no new application for that listing and the Tracker writes exactly one record with status SKIPPED_DUPLICATE.

**Validates: Requirements 4.3, 4.4**

### Property 8: Humanized timing bounds

*For any* number of draws, every inter-application delay lies within 7–18 seconds and every hover timing lies within 500–2000 milliseconds.

**Validates: Requirements 4.5, 4.6**

### Property 9: Daily cap counts all same-day APPLIED and blocks beyond it

*For any* set of Application_Records, `count_applied_today(platform)` equals the number of records with status APPLIED for that Platform whose Timestamp falls on the current calendar day (regardless of which Run wrote them); and whenever that count has reached the Platform's Daily_Cap, the Scraper_Engine submits zero additional applications to that Platform.

**Validates: Requirements 5.1, 5.2, 5.3**

### Property 10: Records contain required fields

*For any* job-listing decision, the Application_Record written to the Tracker_CSV contains populated Job Title, Company, Platform, Unique_Job_ID, Timestamp, and Status columns.

**Validates: Requirements 6.1**

### Property 11: CSV write/read round-trip

*For any* set of Application_Records — including fields containing commas, quotes, or newlines — writing them to the Tracker_CSV and reading them back yields the same records.

**Validates: Requirements 6.2**

### Property 12: Email filtering

*For any* set of mailbox messages, the set the Email_Processor evaluates is exactly those messages that are unread and whose sender domain is in the configured recruiter-domain set.

**Validates: Requirements 7.2**

### Property 13: Phrase classification is closed

*For any* message, the Email_Processor's classifier returns either one of the configured phrase categories or no category, and never a category outside the configured set.

**Validates: Requirements 7.3**

### Property 14: Email match resolution

*For any* phrase-matched message and *any* Tracker state, the candidate records are exactly those whose Company and Platform match the message; and the update applied is: no record changed when there are zero candidates (with an unmatched-log entry), the single candidate updated to the mapped status when there is one, and only the candidate with the most recent Timestamp updated to the mapped status when there are two or more (with an ambiguous-log entry).

**Validates: Requirements 6.6, 7.4, 7.5, 7.6, 7.7**

### Property 15: Evaluated messages become read

*For any* message the Email_Processor evaluates after filtering, that message is marked read exactly once.

**Validates: Requirements 7.8**

### Property 16: Single-Run concurrency

*For any* pair of overlapping Run invocations, exactly one acquires the Run Lock and performs Run work; the other performs no Run work and records a skipped-trigger log entry.

**Validates: Requirements 8.3**

### Property 17: Run summary reflects actual counts

*For any* Run result, the summary message the Notifier sends contains the number of jobs scanned, applied, and skipped, each equal to the Run's actual totals.

**Validates: Requirements 10.2**

### Property 18: High-priority alert content

*For any* High_Priority_Event (INTERVIEW or ASSESSMENT), the alert the Notifier sends contains that event's Company and matched event type.

**Validates: Requirements 10.3**

### Property 19: Undelivered notifications are logged, not fatal

*For any* message the Notifier attempts to send while the WhatsApp Web session is unavailable, the message is recorded to the undelivered-notifications log and control returns without crashing the Run.

**Validates: Requirements 10.5**

### Property 20: Resume tailoring ordering

*For any* job listing that passes the duplicate check, the Resume_Tailor is invoked after the dedup check and before the Scraper_Engine's submission step for that listing.

**Validates: Requirements 11.2**

### Property 21: Tailored content is a subset of the Base_Resume

*For any* Base_Resume and *any* job description, every content item (skill, experience bullet, qualification) in the generated Tailored_Resume originates from the Base_Resume; no experience, skill, or qualification absent from the Base_Resume is introduced.

**Validates: Requirements 11.3**

### Property 22: Tailored-resume filename and location

*For any* job listing for which a Tailored_Resume is generated, the output file path is under the configured resume output folder and its file name contains the Unique_Job_ID.

**Validates: Requirements 11.4**

### Property 23: Resume reference recorded on success

*For any* applied job for which a Tailored_Resume was generated, the Application_Record's resume reference equals the generated file path and its fallback flag is false.

**Validates: Requirements 11.5, 11.6**

### Property 24: Tailoring fallback

*For any* job listing where tailoring fails because the Base_Resume is missing at generation time or a generation error occurs, the application is submitted with the Base_Resume attached, a tailoring-fallback warning is logged, and the Application_Record records that the Base_Resume was used as a fallback.

**Validates: Requirements 11.7**
