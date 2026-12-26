# JobTool scheduling & configuration

This folder holds the Windows Task Scheduler setup and a configuration template for the
jobtool automated job application tool.

## Files

| File | Purpose |
|------|---------|
| `install_scheduled_task.ps1` | Registers the scheduled task with two daily triggers (10:00 AM / 03:00 PM IST). Prints the plan and asks for confirmation. |
| `uninstall_scheduled_task.ps1` | Removes the scheduled task (data left untouched). |
| `jobtool_task.xml` | Exported Task Scheduler definition for manual import, with documented placeholders. |
| `../config.example.json` | Template for `config.json`. Copy to the app root and edit. |

## 1. Create your config

Copy the template to your application root (the folder that holds `config.json`,
`state/`, `tracker.csv`, and `logs/`) and edit it:

```powershell
Copy-Item .\config.example.json "C:\path\to\app_root\config.json"
```

Keys:

- `platforms` — only these platforms are processed in a Run (e.g. `naukri`, `linkedin`).
- `search_preferences` — `keywords`, `locations`, `experience_level`, `work_mode`
  (`remote` | `onsite` | `hybrid`).
- `daily_caps` — per-platform daily application cap, shared across both runs
  (e.g. `naukri: 20`, `linkedin: 15`).
- `recruiter_domains` — sender domains to evaluate for status updates. Includes
  `naukri.com`, `linkedin.com`, Workday (`myworkday.com`), and Taleo (`taleo.net`).
- `phrase_patterns` — phrase lists mapped to the `VIEWED`, `SHORTLISTED`, `INTERVIEW`,
  and `ASSESSMENT` statuses.
- `resume.base_resume_path` — path to your source `.docx` resume.
- `resume.resume_output_folder` — folder where tailored resumes are written.
- `email.imap_host` / `email.imap_port` — IMAP-over-TLS server and port (e.g.
  `imap.gmail.com` / `993`).

### Secrets are NEVER in config.json

The IMAP credentials come from environment variables, not the config file:

- `EMAIL_USER` — your email/IMAP username.
- `EMAIL_PASSWORD` — your IMAP app password.

Set them for your user so the scheduled task (which runs as you) can read them:

```powershell
setx EMAIL_USER "me@example.com"
setx EMAIL_PASSWORD "your-imap-app-password"
```

`setx` persists the variables to your user profile; open a new session afterwards.

### WhatsApp uses your saved web session

WhatsApp notifications are delivered through **WhatsApp Web using your own logged-in
session** — there is no token or password in config. The session is stored under the app
root at `state/whatsapp.json`. If it expires you will need to re-scan the QR code once;
until then, undelivered notifications are logged rather than failing the Run.

## 2. Install the scheduled task

From the repository root:

```powershell
# India host whose clock is already IST (recommended): preview, then confirm.
.\scripts\install_scheduled_task.ps1
```

If your host clock is **not** IST, convert the IST trigger times to local automatically:

```powershell
.\scripts\install_scheduled_task.ps1 -LocalTimeIsIST:$false
```

The script runs the task as the **current user** with **least privilege** (not elevated,
not SYSTEM), creates two daily triggers, and launches one short-lived process per trigger
via `python -m jobtool.run`. It prints exactly what it will do before registering.

Useful parameters: `-AppRoot`, `-PythonExe`, `-TaskName`, `-Force` (skip the prompt).

### IST note

Task Scheduler fires on the host's local clock; the triggers carry no timezone. Pick one:

1. **Host clock is IST** — leave the default; triggers are the literal 10:00 / 15:00.
2. **Host clock differs** — pass `-LocalTimeIsIST:$false` and the script converts
   10:00 / 15:00 IST (UTC+05:30) to the host-local equivalent and prints the result.

## 3. Verify / run on demand

```powershell
Get-ScheduledTask -TaskName "JobTool - Automated Job Application" | Get-ScheduledTaskInfo
Start-ScheduledTask -TaskName "JobTool - Automated Job Application"
```

## 4. Uninstall

```powershell
.\scripts\uninstall_scheduled_task.ps1
```

or the one-liner:

```powershell
Unregister-ScheduledTask -TaskName "JobTool - Automated Job Application" -Confirm:$false
```

Removing the task does not delete your config, tracker, sessions, or logs.

## Manual XML import (alternative)

Edit `jobtool_task.xml`, replace the `__USER__`, `__PYTHON_EXE__`, and `__APP_ROOT__`
placeholders, then:

```powershell
Register-ScheduledTask -Xml (Get-Content -Raw scripts\jobtool_task.xml) `
    -TaskName "JobTool - Automated Job Application" -User "DOMAIN\username"
```
