# Implementation Plan: Job Application Automation

## Overview

This plan builds the Tool bottom-up in Python with Playwright (async API). It starts with
project scaffolding and the pure/file-backed foundations (config validation, the CSV Tracker,
the Run Lock, Session_Manager), then the platform-agnostic adapter layer and the two concrete
adapters, then the Scraper_Engine orchestration, Resume_Tailor, Email_Processor, and Notifier,
and finally wires everything into the Run entrypoint and the Windows Task Scheduler setup.

Each task builds on the previous ones and ends with integration/wiring so no code is left
orphaned. Property tests target the pure/logic layers (≥100 iterations each, tagged
`Feature: job-application-automation, Property {n}: {text}`); example and integration tests
cover wiring and external services using HTML fixtures and a mock IMAP server. Test sub-tasks
are marked optional with `*`.

## Tasks

- [x] 1. Set up project scaffolding and dependencies
  - Create package layout (`src/jobtool/` with `__init__.py`, subpackages for `adapters`, `core`, `io`), `tests/`, and `tests/fixtures/`
  - Add dependency manifest (`pyproject.toml`/`requirements.txt`) pinning `playwright`, `python-docx`, `portalocker`, and a property-testing lib (`hypothesis`) plus `pytest`
  - Create the on-disk layout helpers (resolve `app_root`, `state/`, `resume/tailored/`, `logs/`, `logs/screenshots/`) and a `.gitignore` excluding `state/`, `*.json` session files, `tracker.csv`, and `logs/`
  - Configure the test runner and a redaction-aware logging setup module (logger factory writing to `logs/run-YYYY-MM-DD.log`)
  - _Requirements: 3.5_

- [x] 2. Define core data models, enums, and the status/phrase maps
  - [x] 2.1 Implement `Status` enum, `ApplyOutcome` enum, `JobListing`, `ApplicationRecord`, `SearchPrefs`, and `Config`/`Secrets` dataclasses
    - Include the phrase→status map (`VIEWED`, `SHORTLISTED`, `INTERVIEW`, `ASSESSMENT`) and the `HIGH_PRIORITY` set (`INTERVIEW`, `ASSESSMENT`)
    - Ensure `Status` contains all required lifecycle and email-driven values (`APPLIED`, `SKIPPED_DUPLICATE`, `FAILED_PARSING`, `NOT_COMPLETED`, `VIEWED`, `SHORTLISTED`, `INTERVIEW`, `ASSESSMENT`)
    - _Requirements: 6.3, 6.4_
  - [x] 2.2 Write unit test asserting the status enum completeness and phrase→status map coverage
    - Confirm the enum contains every required value and each phrase category maps to a valid status
    - _Requirements: 6.3, 6.4_

- [x] 3. Implement the secret-redaction filter
  - [x] 3.1 Implement a redaction function/logging filter that strips every configured Secret value from any string before it is logged or sent
    - Wire the filter into the logger factory from task 1
    - _Requirements: 3.5_
  - [x] 3.2 Write property test for secret redaction
    - **Property 5: Secrets never appear in output**
    - **Validates: Requirements 3.5**

- [x] 4. Implement Config_Validator (config + secrets + base-resume gate)
  - [x] 4.1 Implement `Config_Validator.load_and_validate()`
    - Parse/validate `config.json` well-formedness and required keys (`platforms`, `search_preferences`, `daily_caps`, `recruiter_domains`, `phrase_patterns`, `resume.base_resume_path`, `resume.resume_output_folder`, `email.imap_host`, `email.imap_port`)
    - Load `EMAIL_USER`/`EMAIL_PASSWORD` from environment or secure local profile only (never from `config.json`)
    - Verify the Base_Resume path refers to an existing readable file
    - On any failure: log the error and raise `StartupError` before returning (caller dispatches the config-error alert); succeed only when all checks pass
    - _Requirements: 2.1, 2.3, 3.1, 3.2, 3.3, 3.4, 11.1, 11.8_
  - [x] 4.2 Write property test for the startup validation gate
    - **Property 4: Startup validation gate**
    - **Validates: Requirements 3.2, 3.3, 3.4**

- [x] 5. Implement the Tracker (CSV read/write, dedup, cap counting, status updates)
  - [x] 5.1 Implement CSV serialization/deserialization with RFC-4180 quoting and the fixed header
    - Columns: `job_title`, `company`, `platform`, `unique_job_id`, `timestamp`, `status`, `resume_reference`, `resume_fallback`
    - Implement `_atomic_write_all()` (write `tracker.csv.tmp`, flush+fsync, `os.replace`) guarded by a short-lived file lock (`portalocker`/`msvcrt`)
    - _Requirements: 6.1, 6.2_
  - [x] 5.2 Write property test for CSV write/read round-trip
    - **Property 11: CSV write/read round-trip**
    - **Validates: Requirements 6.2**
  - [x] 5.3 Write property test for required-field population on written records
    - **Property 10: Records contain required fields**
    - **Validates: Requirements 6.1**
  - [x] 5.4 Implement `has_applied(job_id)`, `write(record)`, and `update_status(match, new_status)`
    - `has_applied` returns true only when an existing record for the ID has status APPLIED; all reads re-load the CSV from disk
    - _Requirements: 4.3, 4.4, 6.6_
  - [x] 5.5 Write property test for duplicate detection
    - **Property 7: Duplicate detection prevents re-application**
    - **Validates: Requirements 4.3, 4.4**
  - [x] 5.6 Implement `count_applied_today(platform)`
    - Count records with status APPLIED, matching platform, and Timestamp on the current calendar day, regardless of which Run wrote them
    - _Requirements: 5.1, 5.3_
  - [x] 5.7 Write property test for same-day cap counting
    - **Property 9: Daily cap counts all same-day APPLIED and blocks beyond it** (counting half; blocking verified in task 9)
    - **Validates: Requirements 5.1, 5.3**

- [x] 6. Implement the Run Lock and Session_Manager
  - [x] 6.1 Implement `RunLock` with exclusive-create (`O_CREAT | O_EXCL`) semantics
    - Write PID + start time into `state/run.lock`; `acquire()` returns false when held by a live PID; reclaim stale locks whose PID is not alive; `release()` removes the lock
    - _Requirements: 8.3_
  - [x] 6.2 Write property test for single-Run concurrency
    - **Property 16: Single-Run concurrency**
    - **Validates: Requirements 8.3**
  - [x] 6.3 Implement `Session_Manager` (`new_context`, `manual_login`, `is_session_valid`)
    - `new_context` seeds a browser context from `<state_dir>/<platform>.json`; raise `NoSessionError` when absent
    - `manual_login` opens a headed context, waits for login, exports storage_state to the state folder; on expired/rejected session the caller marks the platform Degraded + session-expiry alert
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5_
  - [x] 6.4 Write property test for storage-state persistence round-trip
    - **Property 1: Storage-state persistence round-trip**
    - **Validates: Requirements 1.4**

- [x] 7. Checkpoint - Ensure all foundation tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 8. Implement the PlatformAdapter interface, registry, and concrete adapters
  - [x] 8.1 Define the `PlatformAdapter` protocol, the adapter `REGISTRY` keyed by `name`, and shared invariant-locator helpers
    - Expose `search`, `parse_job_id`, `is_authenticated`, `apply`; helpers prefer `get_by_role`/`get_by_text`/`get_by_label`/relative locators and prohibit deep CSS/class chains
    - _Requirements: 9.1_
  - [x] 8.2 Implement `NaukriAdapter` (search, parse_job_id, is_authenticated, apply) using invariant locators
    - `parse_job_id` is pure and stable under benign tracking-param add/remove/reorder; `apply` returns `APPLIED`/`NOT_APPLICABLE`/`PARSE_FAILED` and raises `AdapterError` on selector/navigation failure
    - _Requirements: 4.1, 4.2, 4.7, 9.1_
  - [x] 8.3 Implement `LinkedInAdapter` (search, parse_job_id, is_authenticated, apply) using invariant locators
    - Same contract as Naukri; concentrate all site-specific selectors in this one module
    - _Requirements: 4.1, 4.2, 4.7, 9.1_
  - [x] 8.4 Write property test for job-ID parsing stability (both adapters)
    - **Property 6: Job-ID parsing is stable**
    - **Validates: Requirements 4.2**
  - [x] 8.5 Write integration tests for each adapter's `search`/`apply` using saved HTML fixtures
    - Cover `APPLIED`, `NOT_APPLICABLE` on external questionnaire/off-platform, and `PARSE_FAILED`/malformed listing (no live site)
    - _Requirements: 4.1, 4.7, 6.5_

- [x] 9. Implement the Resume_Tailor
  - [x] 9.1 Implement `Resume_Tailor.tailor(listing)` using python-docx
    - Load Base_Resume into an ordered-section model; extract keywords from title+description (lowercased tokens minus stopwords, multi-word phrases); reorder/emphasize existing Skills and Experience bullets by keyword overlap; introduce no new content
    - Save to `<output_dir>/resume_<unique_job_id>.docx`; return `(tailored_path, False)` on success
    - On missing Base_Resume at generation time or any generation error: return `(base_resume_path, True)` and log a tailoring-fallback warning
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.7_
  - [x] 9.2 Write property test for tailored-content subset invariant
    - **Property 21: Tailored content is a subset of the Base_Resume**
    - **Validates: Requirements 11.3**
  - [x] 9.3 Write property test for tailored-resume filename and location
    - **Property 22: Tailored-resume filename and location**
    - **Validates: Requirements 11.4**
  - [x] 9.4 Write property test for tailoring fallback
    - **Property 24: Tailoring fallback**
    - **Validates: Requirements 11.7**

- [x] 10. Implement humanized-behavior helpers
  - [x] 10.1 Implement `humanized_delay()` (uniform 7–18 s), hover timing helper (uniform 500–2000 ms), and randomized small-step scrolling
    - _Requirements: 4.5, 4.6_
  - [x] 10.2 Write property test for humanized timing bounds
    - **Property 8: Humanized timing bounds**
    - **Validates: Requirements 4.5, 4.6**

- [x] 11. Implement the Scraper_Engine orchestration
  - [x] 11.1 Implement `Scraper_Engine.process_all()` and `_process_platform()`
    - Process only configured platforms via `REGISTRY`; per listing: `parse_job_id` → dedup (`has_applied` → write `SKIPPED_DUPLICATE`, skip) → cap check (`count_applied_today` vs cap → break) → `Resume_Tailor.tailor` → `adapter.apply` → write record (status, resume_reference, resume_fallback) → increment APPLIED counter → `humanized_delay()`
    - Write `FAILED_PARSING` on unparseable required fields and the not-completed status on `NOT_APPLICABLE`; record resume reference + fallback flag on APPLIED
    - Wrap each platform so a session-expiry/selector/navigation fault marks it Degraded, saves a debug screenshot to `logs/screenshots/`, requests a warning/session-expiry alert, and continues; the Run never crashes
    - _Requirements: 1.5, 2.2, 2.4, 4.1, 4.3, 4.4, 4.7, 5.2, 6.1, 6.5, 9.2, 9.3, 11.2, 11.5, 11.6_
  - [x] 11.2 Write property test for "only listed platforms are processed"
    - **Property 3: Only listed platforms are processed**
    - **Validates: Requirements 2.4**
  - [x] 11.3 Write property test for daily-cap blocking beyond the cap
    - **Property 9: Daily cap ... blocks beyond it** (blocking half, complements task 5.7)
    - **Validates: Requirements 5.2**
  - [x] 11.4 Write property test for continue-on-failure isolation
    - **Property 2: Continue-on-failure isolation**
    - **Validates: Requirements 1.5, 9.2, 9.3**
  - [x] 11.5 Write property test for resume-tailoring ordering within the pipeline
    - **Property 20: Resume tailoring ordering** (invoked after dedup, before apply)
    - **Validates: Requirements 11.2**
  - [x] 11.6 Write property test for resume reference recorded on success
    - **Property 23: Resume reference recorded on success**
    - **Validates: Requirements 11.5, 11.6**

- [x] 12. Checkpoint - Ensure all engine and adapter tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 13. Implement the Email_Processor
  - [x] 13.1 Implement `Email_Processor.process()` over `IMAP4_SSL`
    - Connect over TLS and login with secrets; filter to unread messages whose sender domain is in the configured recruiter-domain set
    - Classify subject+body against configured phrase patterns (closed set → category or none); resolve candidates by Company AND Platform; apply 0/1/many rule (0 → log unmatched, no change; 1 → update; ≥2 → update most-recent-by-timestamp + log ambiguous); mark every evaluated filtered message read exactly once; emit `HighPriorityEvent` for INTERVIEW/ASSESSMENT
    - _Requirements: 6.6, 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 10.3_
  - [x] 13.2 Write property test for email filtering
    - **Property 12: Email filtering**
    - **Validates: Requirements 7.2**
  - [x] 13.3 Write property test for closed phrase classification
    - **Property 13: Phrase classification is closed**
    - **Validates: Requirements 7.3**
  - [x] 13.4 Write property test for email match resolution (0/1/many + most-recent)
    - **Property 14: Email match resolution**
    - **Validates: Requirements 6.6, 7.4, 7.5, 7.6, 7.7**
  - [x] 13.5 Write property test for "evaluated messages become read"
    - **Property 15: Evaluated messages become read**
    - **Validates: Requirements 7.8**
  - [x] 13.6 Write integration test for Email_Processor against a mock IMAP server
    - Exercise the full filter → classify → match → update → mark-read flow end-to-end
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.8_

- [x] 14. Implement the Notifier (WhatsApp Web)
  - [x] 14.1 Implement `Notifier.send_summary`, `send_high_priority`, `send_warning`, and `_send`
    - `_send` drives WhatsApp Web via Playwright using the user's session; summary contains scanned/applied/skipped totals; high-priority alert contains Company + matched event type; warning describes the interrupt
    - All message bodies pass through the redaction filter; on unavailable session, record to `logs/undelivered-notifications.log` and return without crashing
    - _Requirements: 3.5, 10.1, 10.2, 10.3, 10.4, 10.5_
  - [x] 14.2 Write property test for run-summary count accuracy
    - **Property 17: Run summary reflects actual counts**
    - **Validates: Requirements 10.2**
  - [x] 14.3 Write property test for high-priority alert content
    - **Property 18: High-priority alert content**
    - **Validates: Requirements 10.3**
  - [x] 14.4 Write property test for undelivered-notification logging (non-fatal)
    - **Property 19: Undelivered notifications are logged, not fatal**
    - **Validates: Requirements 10.5**

- [x] 15. Wire the Run entrypoint / Orchestrator
  - [x] 15.1 Implement `run()` orchestrating the full lifecycle
    - Acquire `RunLock` (log skipped trigger + exit 0 if held); on `StartupError` from Config_Validator, send config-error alert and exit before any browser; otherwise launch browser → `Scraper_Engine.process_all()` → `Email_Processor.process()` → `Notifier.send_summary(results, events)`; always release the lock and terminate cleanly as a single short-lived process; no catch-up for missed windows
    - Route Degraded/session-expiry/fatal-interrupt events to `Notifier.send_warning`/`send_high_priority`
    - _Requirements: 3.4, 8.2, 8.3, 8.4, 9.3, 10.2, 10.3, 10.4_
  - [x] 15.2 Write example tests for the Run lifecycle
    - One-Run-then-exit (single short-lived process); skipped-trigger log + exit 0 when lock held; warning alert on fatal interrupt/Degraded; config-error alert and no browser launch on startup failure
    - _Requirements: 3.4, 8.2, 8.3, 9.3, 10.4_

- [x] 16. Create the Windows Task Scheduler setup and config/smoke checks
  - [x] 16.1 Author the Task Scheduler task definition and install script invoking the entrypoint
    - Two triggers (10:00 AM IST morning, 3:00 PM IST afternoon); run as the user (least privilege), not elevated; each trigger launches one short-lived process
    - Provide a `config.json` template with `platforms`, `search_preferences`, `daily_caps`, `recruiter_domains` (incl. naukri.com, linkedin.com, Workday, Taleo), `phrase_patterns`, `resume` paths, and `email` IMAP settings
    - _Requirements: 2.1, 2.3, 7.2, 8.1, 8.2, 11.8_
  - [x] 16.2 Write smoke/config checks
    - Assert the scheduled task defines exactly two triggers, the Email_Processor uses `IMAP4_SSL`, `config.json` schema contains caps + resume keys, and the status enum contains all required values
    - _Requirements: 7.1, 8.1_

- [x] 17. Final checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional (unit/property/integration tests) and can be skipped for a faster MVP; core implementation tasks are never optional.
- Each task references specific granular requirement clauses for traceability.
- Checkpoints (tasks 7, 12, 17) ensure incremental validation at natural boundaries.
- Property tests validate the design's universal correctness properties (Properties 1–24, ≥100 iterations each, tagged `Feature: job-application-automation, Property {n}: {text}`); example/integration tests cover wiring and external services using HTML fixtures and a mock IMAP server, with WhatsApp Web and real platform logins verified manually/smoke-only.
- Property 9 is split across tasks 5.7 (same-day counting) and 11.3 (cap blocking) because counting lives in the Tracker and enforcement lives in the Scraper_Engine.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["2.1", "6.1"] },
    { "id": 1, "tasks": ["2.2", "3.1", "6.2", "6.3", "8.1", "10.1"] },
    { "id": 2, "tasks": ["3.2", "4.1", "5.1", "6.4", "8.2", "8.3", "9.1", "10.2"] },
    { "id": 3, "tasks": ["4.2", "5.2", "5.3", "5.4", "5.6", "8.4", "8.5", "9.2", "9.3", "9.4"] },
    { "id": 4, "tasks": ["5.5", "5.7", "11.1", "13.1", "14.1"] },
    { "id": 5, "tasks": ["11.2", "11.3", "11.4", "11.5", "11.6", "13.2", "13.3", "13.4", "13.5", "13.6", "14.2", "14.3", "14.4"] },
    { "id": 6, "tasks": ["15.1", "16.1"] },
    { "id": 7, "tasks": ["15.2", "16.2"] }
  ]
}
```
