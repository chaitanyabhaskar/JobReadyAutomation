"""On-disk layout resolution and directory helpers.

Mirrors the design's On-Disk Layout:

    <app_root>/
      config.json
      state/
        <platform>.json          # Playwright storage_state
        whatsapp.json
        run.lock                 # Run Lock (PID + start time)
      resume/
        base_resume.docx
        tailored/
          resume_<unique_job_id>.docx
      tracker.csv
      logs/
        run-YYYY-MM-DD.log
        screenshots/
        unmatched-email.log
        undelivered-notifications.log

All cross-Run state lives under ``app_root``. The root is resolved, in order of
precedence, from an explicit argument, the ``JOBTOOL_APP_ROOT`` environment
variable, or the current working directory.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

#: Environment variable that overrides the application root when set.
APP_ROOT_ENV_VAR = "JOBTOOL_APP_ROOT"


def resolve_app_root(app_root: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the application root directory.

    Precedence:
      1. The explicit ``app_root`` argument, if provided.
      2. The ``JOBTOOL_APP_ROOT`` environment variable, if set and non-empty.
      3. The current working directory.

    The returned path is absolute. The directory is not created here; use
    :meth:`Layout.ensure_dirs` to materialize the directory tree.
    """
    if app_root is not None:
        root = Path(app_root)
    else:
        env_value = os.environ.get(APP_ROOT_ENV_VAR)
        root = Path(env_value) if env_value else Path.cwd()
    return root.expanduser().resolve()


@dataclass(frozen=True)
class Layout:
    """Resolved on-disk paths for a single application root.

    Instances are immutable. Path properties are pure (no filesystem side effects);
    call :meth:`ensure_dirs` to create the directories that must exist.
    """

    app_root: Path

    # --- Top-level files ---

    @property
    def config_path(self) -> Path:
        """Path to ``config.json``."""
        return self.app_root / "config.json"

    @property
    def tracker_csv(self) -> Path:
        """Path to the Tracker_CSV (atomic-replace target)."""
        return self.app_root / "tracker.csv"

    @property
    def tracker_csv_tmp(self) -> Path:
        """Temp file used by the Tracker's atomic write (``write -> fsync -> replace``)."""
        return self.app_root / "tracker.csv.tmp"

    # --- state/ ---

    @property
    def state_dir(self) -> Path:
        """Protected folder holding Playwright storage_state and the run lock."""
        return self.app_root / "state"

    @property
    def run_lock(self) -> Path:
        """Path to ``state/run.lock`` (PID + start time)."""
        return self.state_dir / "run.lock"

    def session_state(self, platform: str) -> Path:
        """Path to a platform's Playwright storage_state file (``state/<platform>.json``)."""
        return self.state_dir / f"{platform}.json"

    @property
    def whatsapp_state(self) -> Path:
        """Path to the WhatsApp Web session state (``state/whatsapp.json``)."""
        return self.state_dir / "whatsapp.json"

    @property
    def whatsapp_profile_dir(self) -> Path:
        """Persistent browser profile dir for WhatsApp Web (keeps IndexedDB).

        WhatsApp Web stores its device-link keys in IndexedDB, which a
        Playwright ``storage_state`` export cannot capture. A persistent
        context rooted at this directory keeps cookies, localStorage, AND
        IndexedDB together so the linked session survives across Runs.
        """
        return self.state_dir / "whatsapp_profile"

    def platform_profile_dir(self, platform: str) -> Path:
        """Persistent browser profile dir for a platform (``state/<platform>_profile``).

        Some platforms (e.g. Indeed) sit behind Cloudflare, whose ``cf_clearance``
        token and device fingerprint are tied to a specific browser profile. A
        ``storage_state`` export does not carry the full profile, so Cloudflare
        re-challenges a fresh context on every scheduled Run. Reusing one
        persistent profile -- the same one the user cleared the challenge in
        during login -- gives the automated Run the best chance of being trusted.
        """
        return self.state_dir / f"{platform}_profile"

    # --- resume/ ---

    @property
    def resume_dir(self) -> Path:
        """Base resume folder (``resume/``)."""
        return self.app_root / "resume"

    @property
    def resume_tailored_dir(self) -> Path:
        """Folder for per-job tailored resumes (``resume/tailored/``)."""
        return self.resume_dir / "tailored"

    def tailored_resume(self, unique_job_id: str) -> Path:
        """Path to a tailored resume for a given Unique_Job_ID."""
        return self.resume_tailored_dir / f"resume_{unique_job_id}.docx"

    # --- logs/ ---

    @property
    def logs_dir(self) -> Path:
        """Per-day run logs and debug artifacts (``logs/``)."""
        return self.app_root / "logs"

    @property
    def screenshots_dir(self) -> Path:
        """Debug screenshots on failure (``logs/screenshots/``)."""
        return self.logs_dir / "screenshots"

    @property
    def unmatched_email_log(self) -> Path:
        """No-match + ambiguous email records (``logs/unmatched-email.log``)."""
        return self.logs_dir / "unmatched-email.log"

    @property
    def undelivered_notifications_log(self) -> Path:
        """WhatsApp delivery failures (``logs/undelivered-notifications.log``)."""
        return self.logs_dir / "undelivered-notifications.log"

    @property
    def rejections_log(self) -> Path:
        """LLM fit-gate rejections for later audit (``logs/rejections.csv``).

        One CSV row per SKIPPED_NOT_FIT job: timestamp, platform, job id, title,
        company, confidence, apply flag, the LLM's reason, and the job URL. Lets
        the user review whether the gate is rejecting valid-looking jobs.
        """
        return self.logs_dir / "rejections.csv"

    @property
    def applied_mail_report_csv(self) -> Path:
        """Summary CSV from the applied-mail checker (``logs/applied_mail_report.csv``)."""
        return self.logs_dir / "applied_mail_report.csv"

    @property
    def applied_mail_state_json(self) -> Path:
        """Persistent state for applied-mail & follow-up tracking (``logs/applied_mail_state.json``)."""
        return self.logs_dir / "applied_mail_state.json"

    @property
    def follow_up_drafts_dir(self) -> Path:
        """Directory holding generated follow-up email drafts (``logs/follow_up_drafts/``)."""
        return self.logs_dir / "follow_up_drafts"

    @property
    def follow_up_log_csv(self) -> Path:
        """Audit log of drafted/sent follow-up emails (``logs/follow_up_log.csv``)."""
        return self.logs_dir / "follow_up_log.csv"

    @property
    def job_urls_json(self) -> Path:
        """Persistent job_id -> exact URL cache (``logs/job_urls.json``)."""
        return self.logs_dir / "job_urls.json"

    @property
    def dashboard_html(self) -> Path:
        """Generated local HTML dashboard (``logs/dashboard.html``)."""
        return self.logs_dir / "dashboard.html"

    @property
    def dashboard_auth_json(self) -> Path:
        """Local HTTP Basic Auth credentials for remote tunnel access (``state/dashboard_auth.json``)."""
        return self.state_dir / "dashboard_auth.json"

    @property
    def dashboard_tunnel_json(self) -> Path:
        """Active Cloudflare tunnel metadata (``logs/dashboard_tunnel.json``)."""
        return self.logs_dir / "dashboard_tunnel.json"

    @property
    def dashboard_url_txt(self) -> Path:
        """Latest live remote dashboard URL (``logs/dashboard_url.txt``)."""
        return self.logs_dir / "dashboard_url.txt"

    @property
    def manual_apply_queue_csv(self) -> Path:
        """Prioritized manual-apply queue (``logs/manual_apply_queue.csv``)."""
        return self.logs_dir / "manual_apply_queue.csv"

    @property
    def manual_apply_state_json(self) -> Path:
        """Persistent state for the manual-apply agent pipeline (``logs/manual_apply_state.json``)."""
        return self.logs_dir / "manual_apply_state.json"

    def run_log(self, day: str) -> Path:
        """Path to a per-day run log (``logs/run-YYYY-MM-DD.log``)."""
        return self.logs_dir / f"run-{day}.log"

    # --- Directory lifecycle ---

    @property
    def managed_dirs(self) -> tuple[Path, ...]:
        """All directories that must exist before a Run can operate."""
        return (
            self.app_root,
            self.state_dir,
            self.resume_dir,
            self.resume_tailored_dir,
            self.logs_dir,
            self.screenshots_dir,
        )

    def ensure_dirs(self) -> "Layout":
        """Create every managed directory (idempotent). Returns ``self`` for chaining."""
        for directory in self.managed_dirs:
            directory.mkdir(parents=True, exist_ok=True)
        return self


def build_layout(
    app_root: str | os.PathLike[str] | None = None, *, create: bool = False
) -> Layout:
    """Resolve the app root and build a :class:`Layout`.

    When ``create`` is true, the managed directory tree is created before returning.
    """
    layout = Layout(resolve_app_root(app_root))
    if create:
        layout.ensure_dirs()
    return layout
