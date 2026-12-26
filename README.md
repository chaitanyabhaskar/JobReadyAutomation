# Job Application Automation Tool

A self-hosted, Windows-based tool that applies to jobs on supported platforms
(Naukri, LinkedIn, and extensible aggregators), tracks every attempt in a CSV,
processes recruiter email over IMAP to advance statuses, and sends summaries and
alerts over WhatsApp Web. Each invocation is a single short-lived process (a Run),
triggered twice daily by Windows Task Scheduler.

## Layout

```
<app_root>/
  config.json          # search prefs, caps, recruiter domains, phrase patterns, resume + email settings
  state/               # Playwright storage_state per platform + run.lock (secrets)
  resume/
    tailored/          # per-job tailored resumes
  tracker.csv          # application history (atomic replace target)
  logs/
    run-YYYY-MM-DD.log # per-day run log (secrets redacted)
    screenshots/       # debug screenshots on failure
```

Source lives under `src/jobtool/` with subpackages:

- `jobtool.io` - on-disk layout resolution (`layout.py`) and redaction-aware logging (`logging_setup.py`)
- `jobtool.core` - data models, config validation, tracker, engine, email, notifier
- `jobtool.adapters` - per-platform adapters and the registry

## Development

Create a virtual environment and install pinned dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# then install browser binaries for Playwright
python -m playwright install
```

Run the test suite:

```powershell
pytest
```

Property tests use [Hypothesis](https://hypothesis.readthedocs.io/) (>=100 iterations
each) and are tagged `Feature: job-application-automation, Property {n}: {text}`.
