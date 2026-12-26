# Requirements Document

## Introduction

This document specifies requirements for a self-hosted, cross-platform automated job application and tracking tool. The tool uses browser automation to apply for roles on supported job platforms (Naukri, LinkedIn, and extensible aggregators), tracks every application in a CSV file, processes recruiter email responses over IMAP to update application statuses, and sends notifications to the user over WhatsApp. The tool runs on a Windows host, triggered twice daily by Windows Task Scheduler, executing one short-lived run per invocation rather than a long-running daemon.

The implementation uses Python with Playwright for browser automation and Python's `imaplib` for IMAP email processing. Browser authentication is preserved through Playwright persistent context (storage state), avoiding platform APIs and OAuth. WhatsApp notifications are delivered through WhatsApp Web automation using the user's own session.

**Assumptions and constraints:**
- The tool acts only on accounts the user owns and has authenticated manually.
- Automated interaction with job platforms may conflict with those platforms' terms of service; configurable application caps and randomized delays are provided as safety limits, not as guarantees against detection or account action.
- WhatsApp Web automation depends on the user's own logged-in WhatsApp Web session; this delivery method is free but less reliable than a managed messaging API, and the WhatsApp Web session may expire and require manual re-authentication.
- The host is a Windows machine that remains powered on during scheduled run windows.

## Glossary

- **Tool**: The complete automated job application and tracking system described in this document.
- **Scraper_Engine**: The component that navigates job platforms, searches for jobs, and submits applications using browser automation.
- **Session_Manager**: The component that loads and persists Playwright storage state (cookies and localStorage) for each supported platform.
- **Tracker**: The component that reads from and writes to the application tracker CSV file.
- **Email_Processor**: The component that connects to the user's inbox over IMAP, filters recruiter messages, and maps matched messages to tracked applications.
- **Notifier**: The component that sends messages to the user through WhatsApp Web automation.
- **Scheduler**: Windows Task Scheduler, configured with two daily triggers that invoke the Tool.
- **Config_Validator**: The component that validates configuration and required secrets on startup.
- **Platform**: A supported job site (for example, Naukri or LinkedIn).
- **Supported_Platform**: A Platform that the Tool is configured to process in a given run.
- **Application_Record**: A single row in the application tracker CSV representing one job application attempt.
- **Unique_Job_ID**: An identifier for a job listing parsed from the job's URL.
- **Tracker_CSV**: The plain CSV file that stores all Application_Records, openable in spreadsheet software.
- **Storage_State**: The Playwright-exported cookies and localStorage for a Platform, saved to a secure local state folder.
- **Config_File**: The `config.json` file containing search preferences, per-platform daily caps, and operational settings.
- **Secret**: A credential, cookie, token, or email password required by the Tool.
- **Daily_Cap**: The configurable maximum number of applications the Tool may submit per Platform per calendar day, shared across both scheduled runs.
- **Run**: A single end-to-end execution of the Tool triggered by one Scheduler invocation.
- **Degraded**: The state assigned to a Platform when a selector or navigation step fails during a Run.
- **High_Priority_Event**: An inbound email matched to an interview invitation or assessment/test link.
- **Base_Resume**: The user's source resume document, located at a file path configured in the Config_File, used as the input for resume tailoring.
- **Tailored_Resume**: A resume document generated from the Base_Resume for a specific job listing by re-emphasizing and reordering existing Base_Resume content to align with the job listing's keywords and description, without adding experience or qualifications absent from the Base_Resume.
- **Resume_Tailor**: The component that generates a Tailored_Resume from the Base_Resume for a given job listing and writes it to the configured resume output folder.

## Requirements

### Requirement 1: Session Preservation and Authentication

**User Story:** As a job seeker, I want the Tool to reuse my manually established browser sessions, so that I do not re-authenticate on every run and the Tool avoids platform APIs and OAuth.

#### Acceptance Criteria

1. THE Session_Manager SHALL authenticate to each Supported_Platform using only persisted Storage_State and SHALL NOT use platform APIs or OAuth token endpoints.
2. WHEN a Run begins, THE Session_Manager SHALL load the Storage_State for each Supported_Platform from the secure local state folder.
3. WHERE no Storage_State exists for a Supported_Platform, THE Session_Manager SHALL support a manual one-time login flow and SHALL export the resulting cookies and localStorage to the secure local state folder.
4. WHEN a manual login completes for a Supported_Platform, THE Session_Manager SHALL persist the Storage_State to the secure local state folder for reuse in subsequent Runs.
5. IF the Storage_State for a Supported_Platform is expired or rejected during a Run, THEN THE Session_Manager SHALL mark that Platform as Degraded, direct the Notifier to send a session-expiry alert, and continue the Run with the remaining Supported_Platforms.

### Requirement 2: Configuration and Search Preferences

**User Story:** As a job seeker, I want to define my search preferences and operational settings in a configuration file, so that the Tool searches for relevant roles without code changes.

#### Acceptance Criteria

1. WHEN a Run begins, THE Scraper_Engine SHALL read search keywords, locations, experience level, and remote-versus-on-site preference from the Config_File.
2. THE Scraper_Engine SHALL apply the search preferences from the Config_File when searching each Supported_Platform.
3. THE Config_File SHALL define the Daily_Cap for each Supported_Platform.
4. WHERE the Config_File specifies a list of Supported_Platforms, THE Tool SHALL process only the listed Platforms during a Run.

### Requirement 3: Configuration Validation and Secret Management

**User Story:** As a job seeker, I want the Tool to validate its configuration and read secrets securely, so that misconfiguration is caught early and credentials are never hardcoded.

#### Acceptance Criteria

1. THE Config_Validator SHALL read every Secret from environment variables or a secure local configuration profile.
2. WHEN a Run begins, THE Config_Validator SHALL validate that the Config_File is present and well-formed and that all required Secrets are available before any browser automation starts.
3. WHEN a Run begins, THE Config_Validator SHALL validate that the Base_Resume path configured in the Config_File refers to an existing, readable file before any browser automation starts.
4. IF a required configuration value or Secret is missing or invalid at startup, THEN THE Config_Validator SHALL stop the Run before browser automation starts, record the validation error to the log folder, and direct the Notifier to send a configuration-error alert.
5. THE Tool SHALL exclude Secret values from all log output and notification messages.

### Requirement 4: Multi-Platform Job Search and Application

**User Story:** As a job seeker, I want the Tool to search and apply for matching jobs across platforms with human-like behavior, so that applications are submitted while reducing bot-detection signals.

#### Acceptance Criteria

1. WHEN the Scraper_Engine processes a Supported_Platform, THE Scraper_Engine SHALL search for jobs matching the search preferences from the Config_File.
2. WHEN the Scraper_Engine evaluates a job listing, THE Scraper_Engine SHALL parse the Unique_Job_ID from the job's URL.
3. BEFORE the Scraper_Engine submits an application to a job listing, THE Tracker SHALL confirm that no existing Application_Record for that Unique_Job_ID has status APPLIED.
4. IF an Application_Record with status APPLIED already exists for a Unique_Job_ID, THEN THE Scraper_Engine SHALL skip the application and THE Tracker SHALL record an Application_Record with status SKIPPED_DUPLICATE.
5. WHILE applying to jobs, THE Scraper_Engine SHALL insert a randomized delay between 7 and 18 seconds between consecutive job applications.
6. WHILE interacting with a job listing, THE Scraper_Engine SHALL apply randomized hover timings between 500 and 2000 milliseconds and humanized scrolling.
7. IF a job listing requires an external questionnaire or is not directly applicable within the Platform, THEN THE Scraper_Engine SHALL skip the application and THE Tracker SHALL record an Application_Record with a status indicating the application was not completed.

### Requirement 5: Daily Application Cap Enforcement

**User Story:** As a job seeker, I want a configurable per-platform daily application limit, so that the Tool reduces the risk of account throttling.

#### Acceptance Criteria

1. WHILE processing a Supported_Platform, THE Scraper_Engine SHALL count applications with status APPLIED recorded for that Platform on the current calendar day across all Runs.
2. IF the count of APPLIED applications for a Supported_Platform on the current calendar day has reached the Daily_Cap, THEN THE Scraper_Engine SHALL stop submitting new applications to that Platform for the remainder of the current calendar day.
3. THE Scraper_Engine SHALL enforce the Daily_Cap as a shared limit across both scheduled Runs within the same calendar day.

### Requirement 6: Application Tracking in CSV

**User Story:** As a job seeker, I want every application attempt recorded in a spreadsheet-openable file, so that I can review my application history and current statuses.

#### Acceptance Criteria

1. WHEN the Scraper_Engine completes a decision for a job listing, THE Tracker SHALL write an Application_Record to the Tracker_CSV containing Job Title, Company, Platform, Unique_Job_ID, Timestamp, and Status.
2. THE Tracker SHALL store the Tracker_CSV as a plain CSV file openable in spreadsheet software.
3. THE Tracker SHALL support the application-lifecycle statuses APPLIED, SKIPPED_DUPLICATE, and FAILED_PARSING.
4. THE Tracker SHALL support the email-driven statuses VIEWED, SHORTLISTED, INTERVIEW, and ASSESSMENT.
5. IF the Scraper_Engine cannot parse the required fields for a job listing, THEN THE Tracker SHALL record an Application_Record with status FAILED_PARSING.
6. WHEN the Email_Processor matches an inbound message to an Application_Record, THE Tracker SHALL update the Status of the matched Application_Record to the corresponding email-driven status.

### Requirement 7: Email Inbox Processing

**User Story:** As a job seeker, I want the Tool to read recruiter emails and update my application statuses, so that I see progress such as viewed, shortlisted, interview, and assessment without manual tracking.

#### Acceptance Criteria

1. WHEN a Run processes email, THE Email_Processor SHALL connect to the user's inbox over IMAP using a TLS-secured connection.
2. THE Email_Processor SHALL evaluate only unread messages whose sender domain is in the configured set of recruiter domains, including naukri.com, linkedin.com, Workday, and Taleo.
3. WHEN the Email_Processor evaluates a filtered message, THE Email_Processor SHALL match the subject and body against the configured phrase patterns for Application Viewed, Shortlisted, Interview Schedule, and Assessment Link Available.
4. WHEN a message matches a phrase pattern, THE Email_Processor SHALL identify the target Application_Record by matching the Company and Platform referenced in the message to a tracked Application_Record.
5. WHEN exactly one tracked Application_Record matches a phrase-matched message, THE Email_Processor SHALL direct the Tracker to update that Application_Record to the status corresponding to the matched phrase.
6. IF a phrase-matched message maps to no tracked Application_Record, THEN THE Email_Processor SHALL record the unmatched message to the log folder and SHALL leave all Application_Records unchanged.
7. IF a phrase-matched message maps to more than one tracked Application_Record, THEN THE Email_Processor SHALL update the most recent matching Application_Record by Timestamp and SHALL record the ambiguous match to the log folder.
8. WHEN the Email_Processor finishes evaluating a filtered message, THE Email_Processor SHALL mark that message as read.

### Requirement 8: Scheduled Execution

**User Story:** As a job seeker, I want the Tool to run automatically at peak posting times, so that applications are submitted twice daily without manual intervention.

#### Acceptance Criteria

1. THE Scheduler SHALL invoke the Tool with a morning trigger at 10:00 AM IST and an afternoon trigger at 3:00 PM IST.
2. WHEN the Scheduler invokes the Tool, THE Tool SHALL execute a single Run and SHALL terminate when that Run completes.
3. IF a Run is still executing when the next scheduled trigger fires, THEN THE Tool SHALL skip starting a second concurrent Run and SHALL record the skipped trigger to the log folder.
4. IF a scheduled trigger does not fire because the host was unavailable, THEN THE Tool SHALL proceed normally on the next trigger that fires without reprocessing the missed window.

### Requirement 9: Resiliency to UI Changes and Failures

**User Story:** As a job seeker, I want the Tool to survive broken selectors and layout changes, so that one failing platform does not stop the entire run.

#### Acceptance Criteria

1. THE Scraper_Engine SHALL prefer text-based, role-based, and relative locators over deep-nested class-based selectors.
2. IF a selector or navigation step fails for a Supported_Platform during a Run, THEN THE Scraper_Engine SHALL mark that Platform as Degraded, save a debug screenshot to the log folder, direct the Notifier to send a warning alert, and continue the Run with the next Supported_Platform.
3. WHEN a Platform is marked Degraded, THE Tool SHALL complete the Run for all remaining Supported_Platforms and SHALL terminate without an unhandled crash.

### Requirement 10: WhatsApp Notifications

**User Story:** As a job seeker, I want timely WhatsApp updates, so that I receive run summaries, high-priority alerts, and failure warnings on my phone.

#### Acceptance Criteria

1. THE Notifier SHALL send messages through WhatsApp Web automation using the user's own WhatsApp Web session.
2. WHEN a Run completes, THE Notifier SHALL send a summary message containing the total number of jobs scanned, the number applied, and the number skipped.
3. WHEN the Email_Processor identifies a High_Priority_Event, THE Notifier SHALL send a high-priority alert containing the Company and the matched event type.
4. WHEN the Tool encounters a fatal interrupt, including session expiry or a broken selector flagged as Degraded, THE Notifier SHALL send a warning alert describing the interrupt.
5. IF the WhatsApp Web session is unavailable when the Notifier attempts to send a message, THEN THE Notifier SHALL record the undelivered message to the log folder and THE Tool SHALL continue the Run.

### Requirement 11: Resume Tailoring per Job Listing

**User Story:** As a job seeker, I want the Tool to tailor my resume to each job before applying, so that my application emphasizes the experience most relevant to that role without misrepresenting my background.

#### Acceptance Criteria

1. THE Resume_Tailor SHALL read the Base_Resume from the file path configured in the Config_File.
2. WHEN a job listing passes the duplicate check and before the Scraper_Engine submits the application, THE Resume_Tailor SHALL generate a Tailored_Resume for that job listing by re-emphasizing and reordering existing Base_Resume content to align with the job listing's keywords and description.
3. THE Resume_Tailor SHALL derive the Tailored_Resume content only from content present in the Base_Resume and SHALL exclude any experience, skill, or qualification not present in the Base_Resume.
4. WHEN the Resume_Tailor generates a Tailored_Resume, THE Resume_Tailor SHALL save the Tailored_Resume to the resume output folder configured in the Config_File using a file name that contains the Unique_Job_ID.
5. WHEN a Tailored_Resume is generated for a job listing, THE Scraper_Engine SHALL attach the Tailored_Resume to the application for that job listing.
6. WHEN the Scraper_Engine submits an application using a Tailored_Resume, THE Tracker SHALL record a reference to the generated Tailored_Resume file in the corresponding Application_Record.
7. IF the Resume_Tailor cannot generate a Tailored_Resume for a job listing because the Base_Resume is missing at generation time or a generation error occurs, THEN THE Scraper_Engine SHALL attach the Base_Resume to the application for that job listing, THE Resume_Tailor SHALL record a tailoring-fallback warning to the log folder, and THE Tracker SHALL record in the Application_Record that the Base_Resume was used as a fallback.
8. THE Config_File SHALL define the Base_Resume path and the resume output folder.
