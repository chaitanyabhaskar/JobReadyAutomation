# Requirements Document: Automated Cross-Platform Job Application & Tracking Tool

## 1. Project Overview
The objective is to build a custom, self-hosted automated job application tool that leverages browser automation to apply for roles across multiple platforms (Naukri, LinkedIn, and others). The tool will run continuously on a dedicated 24/7 home laptop, scheduling runs during peak job posting hours, tracking applications, parsing email responses, and providing real-time mobile updates via WhatsApp.

---

## 2. Core Architecture & System Design
To bypass strict API token requirements and API blocks, the tool relies entirely on programmatic browser session persistence.

```
+-----------------------------------------------------------------+
|                         Host Laptop (24/7)                     |
|                                                                 |
|  +--------------------+      Cron / Task     +---------------+  |
|  |   Playwright/Node  | <=================== | Task Scheduler|  |
|  | Browser Automation |   (Peak Post Hours)  +---------------+  |
|  +---------+----------+                                         |
|            |                                                    |
|            v                                                    |
|  +--------------------+     IMAP Check       +---------------+  |
|  | Persistent Session | -------------------> |  Email Parser |  |
|  |  (Cookies / Local) |                      +-------+-------+  |
|  +---------+----------+                              |          |
|            |                                         v          |
|            | Store Metadata                  +---------------+  |
|            +-------------------------------> | SQLite / JSON |  |
|                                              +-------+-------+  |
|                                                      |          |
|                                                      v          |
|                                              +---------------+  |
|                                              |  WhatsApp Bot |  |
|                                              +---------------+  |
+-----------------------------------------------------------------+
```

### 2.1 Technology Stack
*   **Automation Framework:** Playwright (Python or Node.js) for robust browser emulation and stealth/fingerprint evasion.
*   **Runtime Environment:** Kiro IDE / Kiro Sub+ environment running locally on a 24/7 active host OS.
*   **Data Tier:** SQLite or a structured JSON flat-file system for low-overhead application state tracking.
*   **Scheduling:** Native OS Cron (Linux/macOS) or Windows Task Scheduler depending on host machine configuration.
*   **Messaging Engine:** Twilio WhatsApp API, Baileys (WhatsApp Web API wrapper), or Kiro-native alert hooks.
*   **Inbound Engine:** Python `imaplib` / Node `imap` with secure SSL context for direct inbox reading.

---

## 3. Functional Requirements

### 3.1 Session Preservation & Authentication Strategy
*   **Anti-Token Architecture:** The scraper will completely bypass standard API endpoints (`nkparam` flags or OAuth tokens).
*   **Context Persistence:** The system must use Playwright’s persistent context storage (`browser_context.storage_state()`). The user logs in manually *once*; the system exports cookies and `localStorage` parameters to an encrypted state folder, reusing them on daily initialization.

### 3.2 Intelligent Multi-Platform Scraper Engine
*   **Target Sites:** Naukri.com, LinkedIn Job Search, and secondary targeted aggregators.
*   **Search Customisation:** Must read user preferences (Keywords, Locations, Experience Level, Remote vs. On-site) from a centralized configuration file (`config.json`).
*   **Stealth Profiles:** Implement humanized scrolling speed, variable hover timings (500ms–2000ms), and randomized application delays (7–18 seconds per job post) to mitigate strict bot detection metrics.

### 3.3 Dynamic Job Application Tracker
*   **State Capture:** For every application loop, extract and record:
    *   Job Title & Corporate Entity Name
    *   Target Platform (Naukri/LinkedIn)
    *   Unique Job ID (from URL parameter parsing)
    *   Timestamp of Application
    *   Application Status (`APPLIED`, `SKIPPED_DUPLICATE`, `FAILED_PARSING`)
*   **Deduplication:** The script must query the tracking store *before* executing click events to ensure zero redundant applications to the same listing ID.

### 3.4 Email Inbox Processor
*   **Protocol:** Periodic IMAP polling over TLS.
*   **Filtering Parameters:** Filter unread messages arriving from standard HR domains (`@naukri.com`, `@linkedin.com`, recruitment platforms like Workday, Taleo).
*   **Pattern Matching:** Parse headers and body copy using regular expressions to flag phrases like *"Interview Schedule"*, *"Shortlisted"*, *"Application Viewed"*, or *"Assessment Link Available"*.
*   **State Synchronization:** Update the local application ledger whenever a matching record maps to an existing tracked company profile.

### 3.5 Chronological Execution Scheduler
*   **Host Constraints:** Capitalise on the 24/7 machine uptime.
*   **Peak Targeting:** Configured execution matrix running twice daily to target standard employer posting spikes:
    *   *Morning Window:* 10:00 AM – 11:30 AM IST
    *   *Afternoon Window:* 03:00 PM – 04:30 PM IST
*   **Safety Lock:** Max application ceilings configured per run (e.g., maximum 25 automated applications per target platform per day) to preempt account throttling flags.

### 3.6 WhatsApp Outbound Notification Pipeline
*   **Instant Alert Conditions:**
    *   Successful daily execution summary (Total scanned, Total applied, Total skipped).
    *   High-priority inbound triggers flagged by the Email Processor (Interview invitations or test links).
    *   Fatal Execution Interrupts (Session expiry, broken DOM element selectors requiring script updating).

---

## 4. Non-Functional & Operational Requirements

### 4.1 Resiliency to UI Layout Churn
*   **Dynamic Selectors:** Maximise reliance on invariant locator strategies (Playwright text matchers, robust relative layout axes) over brittle, deep-nested class structures.
*   **Graceful Recovery:** If an element path changes, the engine must flag that platform as degraded, dump a debugging screenshot to a local log folder, send a warning alert to WhatsApp, and successfully proceed to the next platform without crashing out completely.

### 4.2 Local Data Security
*   **Credentials Protection:** Storage of local cookies, application tokens, and email passwords must use localized secure configuration profiles or environment variables rather than hardcoded string definitions.
