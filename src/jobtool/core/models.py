"""Core domain data models, enums, and the status/phrase maps.

This module holds pure data definitions only (enums, dataclasses, and lookup
maps). It contains no I/O, browser, or network logic.

Traceability:
    - Requirement 6.3: lifecycle statuses APPLIED, SKIPPED_DUPLICATE, FAILED_PARSING.
    - Requirement 6.4: email-driven statuses VIEWED, SHORTLISTED, INTERVIEW, ASSESSMENT.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Status(str, Enum):
    """Application lifecycle and email-driven statuses recorded in the Tracker_CSV.

    Inherits from ``str`` so values serialize directly to CSV cells and compare
    equal to their plain-string form. Each member's value matches its name.
    """

    # Lifecycle statuses (Req 6.3)
    APPLIED = "APPLIED"
    SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE"
    FAILED_PARSING = "FAILED_PARSING"
    # External questionnaire / off-platform listing (Req 4.7)
    NOT_COMPLETED = "NOT_COMPLETED"
    # Needs the user to apply by hand (Q&A chatbot or company-site redirect);
    # the tool notifies the user instead of auto-applying.
    MANUAL_APPLY = "MANUAL_APPLY"
    # LLM judged the job a poor fit for the candidate -> not applied.
    SKIPPED_NOT_FIT = "SKIPPED_NOT_FIT"
    # Email-driven statuses (Req 6.4)
    VIEWED = "VIEWED"
    SHORTLISTED = "SHORTLISTED"
    INTERVIEW = "INTERVIEW"
    ASSESSMENT = "ASSESSMENT"


class ApplyOutcome(str, Enum):
    """Result of an adapter's in-platform apply attempt."""

    APPLIED = "APPLIED"
    NOT_APPLICABLE = "NOT_APPLICABLE"  # external questionnaire / off-platform
    NEEDS_MANUAL = "NEEDS_MANUAL"  # Q&A chatbot or company-site redirect -> notify user
    PARSE_FAILED = "PARSE_FAILED"


# ---------------------------------------------------------------------------
# Phrase -> Status map and the High_Priority set.
# ---------------------------------------------------------------------------

#: Maps the four email phrase categories to their corresponding email-driven
#: :class:`Status`. The categories form a closed set (Req 7.3): a classified
#: message resolves to exactly one of these statuses or to none.
PHRASE_STATUS_MAP: dict[str, Status] = {
    "VIEWED": Status.VIEWED,
    "SHORTLISTED": Status.SHORTLISTED,
    "INTERVIEW": Status.INTERVIEW,
    "ASSESSMENT": Status.ASSESSMENT,
}

#: Statuses that trigger a High_Priority_Event notification (Req 10.3).
HIGH_PRIORITY: frozenset[Status] = frozenset({Status.INTERVIEW, Status.ASSESSMENT})


# ---------------------------------------------------------------------------
# Domain dataclasses.
# ---------------------------------------------------------------------------


@dataclass
class JobListing:
    """A single job listing yielded by a platform adapter's search."""

    url: str
    job_id: str
    title: str | None
    company: str | None
    description: str  # used by Resume_Tailor for keyword extraction


@dataclass
class ApplicationRecord:
    """One row of the Tracker_CSV describing an application attempt (Req 6.1)."""

    job_title: str
    company: str
    platform: str
    unique_job_id: str
    timestamp: str  # ISO-8601 local time with offset
    status: Status
    resume_reference: str  # path to tailored resume, or base resume on fallback
    resume_fallback: bool  # True when the Base_Resume was used as fallback


@dataclass
class SearchPrefs:
    """Search preferences loaded from ``config.json`` (search_preferences)."""

    keywords: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    experience_level: str = ""
    work_mode: str = ""  # remote | onsite | hybrid
    experience_years: int = 0        # years of experience to match in the search filter
    max_job_age_days: int = 0        # only jobs posted within the last N days (0 = no filter)


@dataclass
class Config:
    """Validated, non-secret configuration loaded from ``config.json``.

    Mirrors the config.json schema in design.md.
    """

    platforms: list[str]
    search_preferences: SearchPrefs
    daily_caps: dict[str, int]
    recruiter_domains: list[str]
    phrase_patterns: dict[str, list[str]]
    base_resume_path: str
    resume_output_folder: str
    imap_host: str
    imap_port: int
    whatsapp_recipient: str = ""  # WhatsApp Web chat/contact name for notifications
    questionnaire_answers: dict[str, str] = field(default_factory=dict)  # Q&A chatbot answers
    llm_enabled: bool = True                       # use the LLM fit-gate / tailoring
    confidence_threshold: float = 0.7              # min LLM confidence to auto-apply
    candidate_profile: str = ""                    # profile text sent to the LLM fit-gate
    target_companies: list[str] = field(default_factory=list)  # interested companies to also search
    target_company_urls: dict[str, str] = field(default_factory=dict)  # explicit name->Naukri company/jobs URL
    update_profile_resume: bool = True             # upload a tailored resume to the profile once per run
    # Anti-spam targeting & company cooldown settings (all optional).
    max_applications_per_company: int = 1          # 0 = unlimited; default 1 prevents multi-role spam
    company_cooldown_days: int = 30                # 0 = permanent once max_applications_per_company reached
    skip_previously_evaluated: bool = True         # skip already rejected/manual/failed job IDs without re-querying LLM
    max_required_experience_years: int = 5         # deterministic ceiling on minimum required YoE (0 = disabled)
    blocked_title_keywords: list[str] = field(default_factory=list)  # empty => use DEFAULT_BLOCKED_TITLE_KEYWORDS
    blocked_companies: list[str] = field(default_factory=list)       # companies never to apply to (e.g. current employer, staffing/IT-services)
    # Applied-mail checker settings (read-only inbox/sent scan across all domains).
    mail_check_enabled: bool = True
    mail_check_lookback_days: int = 60
    mail_check_folders: list[str] = field(
        default_factory=lambda: ["INBOX", "[Gmail]/Sent Mail"]
    )
    # Hirer follow-up mailer settings (draft-only by default for safety).
    follow_up_enabled: bool = True
    follow_up_auto_send: bool = False
    follow_up_after_days: int = 7
    follow_up_max_age_days: int = 30
    follow_up_max_per_run: int = 5
    follow_up_create_imap_draft: bool = True
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    candidate_name: str = ""
    candidate_phone: str = ""
    candidate_linkedin: str = ""
    candidate_github: str = ""
    # Legit LinkedIn Job Alert email scanner (read-only IMAP, zero LinkedIn login).
    linkedin_alerts_enabled: bool = True
    linkedin_alert_lookback_days: int = 7
    # Public ATS product-company scanner (Greenhouse/Lever/Ashby official JSON APIs).
    ats_scan_enabled: bool = True
    ats_max_job_age_days: int = 14
    ats_max_vetted_per_run: int = 10
    # Manual-apply agent auto-run during scheduled cron runs (pre-fill only for
    # external ATS forms; dedicated Naukri Q&A agent submits only truthful matches).
    manual_apply_auto_run: bool = False
    manual_apply_max_per_run: int = 3
    naukri_qa_auto_submit: bool = True


@dataclass
class Secrets:
    """Secret credentials, loaded from environment / secure profile only.

    Never read from ``config.json`` and never written to logs or notifications
    (Req 3.1, 3.5).
    """

    email_user: str
    email_password: str  # IMAP app password

    @property
    def has_email(self) -> bool:
        """Whether both IMAP credentials are present (email tracking enabled)."""
        return bool(self.email_user.strip()) and bool(self.email_password.strip())
