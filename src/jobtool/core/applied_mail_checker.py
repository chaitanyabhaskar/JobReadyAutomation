"""AppliedMailChecker: read-only mailbox audit across all sender domains.

Unlike :class:`~jobtool.core.email_processor.Email_Processor` (which only
evaluates ``UNSEEN`` messages from the small ``recruiter_domains`` allowlist and
marks them read), ``AppliedMailChecker``:

- Opens each configured folder in **read-only** mode (``readonly=True``) and uses
  ``BODY.PEEK`` so it never alters the user's unread flags.
- Filters with ``SINCE <DD-Mon-YYYY>`` over a lookback window (default 60 days)
  and peeks headers (``From``, ``To``, ``Reply-To``, ``Subject``, ``Date``,
  ``Message-ID``) before fetching full bodies, avoiding IMAP EOF/timeouts on
  large unrelated messages.
- Matches **read and unread** emails from *any* domain (direct company HR,
  ATS platforms like Greenhouse/Lever/Workday/Ashby/Darwinbox/Keka, and job
  boards) against active applications in ``tracker.csv``.
- Classifies messages into: ``CONFIRMATION``, ``VIEWED``, ``SHORTLISTED``,
  ``INTERVIEW``, ``ASSESSMENT``, ``REJECTION``, or ``REPLY``.
- Extracts the best ``Reply-To`` / ``From`` contact email, sender name,
  ``Message-ID``, and flags automated/no-reply addresses so the follow-up mailer
  never emails a ``noreply@`` inbox.
- Persists ``logs/applied_mail_state.json`` and ``logs/applied_mail_report.csv``,
  and optionally advances ``tracker.csv`` statuses strictly *forward*
  (``APPLIED -> VIEWED -> SHORTLISTED -> INTERVIEW/ASSESSMENT``).
"""

from __future__ import annotations

import csv
import email
import email.header
import email.utils
import imaplib
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterable, Protocol

from jobtool.core.company_guard import (
    company_matches_text,
    is_anonymous_company,
    normalize_company_name,
    normalize_title,
)
from jobtool.core.models import (
    ApplicationRecord,
    Config,
    Secrets,
    Status,
)
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool")


# --------------------------------------------------------------------------- #
# IMAP protocol (duck-typed for tests; real imaplib.IMAP4_SSL satisfies it).
# --------------------------------------------------------------------------- #


class ReadOnlyImapConnection(Protocol):
    def login(self, user: str, password: str) -> object: ...
    def select(self, mailbox: str = ..., readonly: bool = ...) -> object: ...
    def search(self, charset: object, *criteria: str) -> object: ...
    def fetch(self, message_set: str, message_parts: str) -> object: ...
    def close(self) -> object: ...
    def logout(self) -> object: ...


ImapFactory = Callable[[], ReadOnlyImapConnection]


# --------------------------------------------------------------------------- #
# Known ATS / job-board domains and automated-sender heuristics.
# --------------------------------------------------------------------------- #

KNOWN_JOB_DOMAINS: frozenset[str] = frozenset(
    {
        "naukri.com",
        "linkedin.com",
        "indeed.com",
        "myworkday.com",
        "workday.com",
        "taleo.net",
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "smartrecruiters.com",
        "icims.com",
        "jobvite.com",
        "successfactors.com",
        "darwinbox.in",
        "keka.com",
        "zohorecruit.com",
        "instahyre.com",
        "cutshort.io",
        "hirist.tech",
        "wellfound.com",
        "foundit.in",
        "glassdoor.com",
        "hackerrank.com",
        "codility.com",
        "hirevue.com",
        "karat.com",
        "shine.com",
        "monsterindia.com",
    }
)

#: Review/shopping/promo domains ignored unconditionally in applied-mail matching.
_DROP_ALWAYS_DOMAINS: frozenset[str] = frozenset(
    {
        "ambitionbox.com",
        "glassdoor.com",
        "tatacliq.com",
        "quora.com",
        "medium.com",
        "educative.io",
        "coursera.org",
        "udemy.com",
        "fibe.in",
    }
)

#: Automated/bulk local-parts that should never receive a follow-up email.
_NOREPLY_LOCAL_RE = re.compile(
    r"(?:no[-_.]?reply|donotreply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|"
    r"bounce|notification|notifications|alert|alerts|updates?|newsletter|"
    r"digest|jobalert|job[-_.]?alert|automated|auto[-_.]?mail|system|daemon|"
    r"postmaster|unsubscribe|marketing|promo|reply[-_.]?disabled|"
    r"jobs[-_.]?noreply|careers[-_.]?noreply|^info$|^support$|^reviews$|"
    r"^news$|^hello$|^noreply$|^donotreply$|^team$|^contact$)",
    re.IGNORECASE,
)

#: Platform/job-board domains that are aggregators, not a direct hiring manager.
AGGREGATOR_DOMAINS: frozenset[str] = frozenset(
    {
        "naukri.com",
        "linkedin.com",
        "indeed.com",
        "glassdoor.com",
        "foundit.in",
        "shine.com",
        "monsterindia.com",
        "ambitionbox.com",
        "instahyre.com",
        "cutshort.io",
        "hirist.tech",
        "hirist.com",
        "wellfound.com",
        "hackerrank.com",
        "codility.com",
        "hirevue.com",
        "karat.com",
        "myworkday.com",
        "taleo.net",
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "smartrecruiters.com",
        "icims.com",
        "jobvite.com",
        "successfactors.com",
        "darwinbox.in",
        "keka.com",
        "zohorecruit.com",
    }
)

#: Classification phrases (checked strongest-first after normalization).
MAIL_CLASS_PATTERNS: dict[str, tuple[str, ...]] = {
    "ASSESSMENT": (
        "assessment link",
        "online assessment",
        "coding challenge",
        "coding assessment",
        "coding test",
        "take the test",
        "technical assessment",
        "hackerrank",
        "codility",
        "complete the test",
        "assessment invitation",
    ),
    "INTERVIEW": (
        "interview scheduled",
        "schedule your interview",
        "invitation to interview",
        "interview invitation",
        "interview invite",
        "invite you to interview",
        "phone screen",
        "technical round",
        "panel interview",
        "discussion regarding",
        "schedule a call",
        "book a time",
        "availability for a call",
        "interview slot",
    ),
    "REJECTION": (
        "unfortunately",
        "regret to inform",
        "not moving forward",
        "will not be moving forward",
        "decided not to proceed",
        "will not be proceeding",
        "not selected",
        "other candidates",
        "position has been filled",
        "role has been filled",
        "unable to move forward",
        "unable to offer",
        "not a match at this time",
        "not a fit at this time",
        "application was unsuccessful",
        "we have chosen to pursue",
        "no longer considering",
    ),
    "SHORTLISTED": (
        "you have been shortlisted",
        "shortlisted for",
        "profile has been shortlisted",
        "application has been shortlisted",
        "moving forward with your application",
        "pleased to let you know",
        "next steps in the hiring",
        "advance to the next",
    ),
    "VIEWED": (
        "your application was viewed",
        "recruiter viewed your profile",
        "application has been viewed",
        "viewed your application",
        "resume was viewed",
        "resume downloaded",
        "shortlisted your resume",
        "recruiter downloaded",
    ),
    "CONFIRMATION": (
        "thank you for applying",
        "thanks for applying",
        "application received",
        "we have received your application",
        "we received your application",
        "successfully applied",
        "application submitted",
        "application confirmation",
        "applied to",
        "thanks for your interest",
        "thank you for your interest",
        "your application for",
    ),
}

#: Status progression rank so tracker.csv is only ever upgraded, never downgraded.
_STATUS_RANK: dict[Status, int] = {
    Status.APPLIED: 1,
    Status.VIEWED: 2,
    Status.SHORTLISTED: 3,
    Status.ASSESSMENT: 4,
    Status.INTERVIEW: 5,
}

_MAIL_CLASS_TO_TRACKER_STATUS: dict[str, Status] = {
    "VIEWED": Status.VIEWED,
    "SHORTLISTED": Status.SHORTLISTED,
    "ASSESSMENT": Status.ASSESSMENT,
    "INTERVIEW": Status.INTERVIEW,
}

_CLASS_PRIORITY: tuple[str, ...] = (
    "INTERVIEW",
    "ASSESSMENT",
    "REJECTION",
    "SHORTLISTED",
    "VIEWED",
    "REPLY",
    "CONFIRMATION",
)

#: Extra keywords indicating an email is job-application related even if the
#: sender domain isn't a known ATS (avoids generic promo words like "offer").
_JOB_SIGNAL_RE = re.compile(
    r"\b(?:application|applied|interview|assessment|shortlist(?:ed)?|"
    r"recruiter|hiring|candidacy|candidate|resume|cv|unfortunately|"
    r"viewed your|downloaded your|message from)\b",
    re.IGNORECASE,
)

#: Obvious job-board alert/digest/promo subject patterns to skip before
#: downloading bodies from aggregator domains.
_ALERT_NOISE_RE = re.compile(
    r"\b(?:job alert|new jobs?|recommended jobs?|jobs? matching|jobs? for you|"
    r"top jobs?|similar jobs?|daily digest|weekly digest|newsletter|"
    r"apply now|see what employees have to say|reviews? & salaries|"
    r"rate your|review your|salary insight|hiring trend|career advice|"
    r"profile views? this week|people also viewed|upgrade to premium|"
    r"webinar|workshop|course|certification)\b",
    re.IGNORECASE,
)

#: Strong lifecycle signals that override _ALERT_NOISE_RE.
_STRONG_LIFECYCLE_RE = re.compile(
    r"\b(?:applied|application|interview|assessment|shortlist(?:ed)?|"
    r"viewed your|downloaded your|unfortunately|regret|not moving forward|"
    r"coding challenge|online test|hackerrank|codility|status update)\b",
    re.IGNORECASE,
)

REPORT_HEADER: tuple[str, ...] = (
    "unique_job_id",
    "company",
    "job_title",
    "platform",
    "applied_at",
    "days_since_apply",
    "confirmation_found",
    "last_email_date",
    "last_email_type",
    "last_email_subject",
    "email_count",
    "replied",
    "rejected",
    "hirer_name",
    "hirer_email",
    "hirer_is_human",
    "follow_up_eligible",
    "follow_up_sent_at",
    "follow_up_status",
)


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass
class MatchedEmail:
    """One matched mailbox message linked to an application or company."""

    folder: str
    uid: str
    message_id: str
    date_iso: str
    sender_name: str
    sender_email: str
    reply_to_email: str
    subject: str
    snippet: str
    category: str  # CONFIRMATION|VIEWED|SHORTLISTED|INTERVIEW|ASSESSMENT|REJECTION|REPLY
    is_human_sender: bool


@dataclass
class ApplicationMailState:
    """Persistent mailbox audit state for a single unique applied job."""

    unique_job_id: str
    company: str
    normalized_company: str
    job_title: str
    platform: str
    applied_at: str
    confirmation_found: bool = False
    replied: bool = False
    rejected: bool = False
    last_email_date: str = ""
    last_email_type: str = ""
    last_email_subject: str = ""
    email_count: int = 0
    hirer_name: str = ""
    hirer_email: str = ""
    hirer_is_human: bool = False
    thread_message_id: str = ""
    matched_message_ids: list[str] = field(default_factory=list)
    follow_up_sent_at: str = ""
    follow_up_status: str = ""
    follow_up_draft_path: str = ""


@dataclass
class MailCheckSummary:
    """Aggregate report returned by :meth:`AppliedMailChecker.check`."""

    checked_applications: int = 0
    messages_scanned: int = 0
    confirmed: int = 0
    viewed: int = 0
    shortlisted: int = 0
    interviews: int = 0
    assessments: int = 0
    replied: int = 0
    rejected: int = 0
    no_response: int = 0
    follow_up_eligible: int = 0
    new_matches: list[tuple[str, str, str, str]] = field(default_factory=list)  # (company, title, category, subject)
    report_path: str = ""
    state_path: str = ""


# --------------------------------------------------------------------------- #
# Pure helpers (unit-test targets).
# --------------------------------------------------------------------------- #


def is_domain_or_sub(domain: str, base: str) -> bool:
    d = (domain or "").strip().lower()
    b = (base or "").strip().lower()
    return bool(d and b and (d == b or d.endswith("." + b)))


def is_human_contact_email(addr: str) -> bool:
    """Return True if ``addr`` looks like a real human/recruiter address.

    Rejects empty addresses, malformed emails, ``noreply@``/automated local
    parts, and known job-board/ATS aggregator domains that drop replies.
    """
    if not addr or "@" not in addr:
        return False
    addr_clean = addr.strip().lower()
    if " " in addr_clean or addr_clean.count("@") != 1:
        return False
    local, domain = addr_clean.rsplit("@", 1)
    if not local or not domain or "." not in domain:
        return False
    if _NOREPLY_LOCAL_RE.search(local):
        return False
    if any(is_domain_or_sub(domain, agg) for agg in AGGREGATOR_DOMAINS):
        return False
    return True


def classify_applied_email(
    subject: str,
    body: str,
    *,
    is_human_sender: bool = False,
    from_sent_folder: bool = False,
    extra_patterns: dict[str, list[str]] | None = None,
) -> str | None:
    """Classify an application-related email into a detailed lifecycle bucket.

    Returns one of ``INTERVIEW``, ``ASSESSMENT``, ``REJECTION``, ``SHORTLISTED``,
    ``VIEWED``, ``CONFIRMATION``, ``REPLY``, or ``None``.
    """
    haystack = f"{subject}\n{body}".lower()
    matched: set[str] = set()

    for category, phrases in MAIL_CLASS_PATTERNS.items():
        if any(phrase in haystack for phrase in phrases):
            matched.add(category)

    if extra_patterns:
        for category, phrases in extra_patterns.items():
            cat = category.strip().upper()
            if cat in MAIL_CLASS_PATTERNS and any(
                (p or "").strip().lower() in haystack for p in phrases if p and p.strip()
            ):
                matched.add(cat)

    if from_sent_folder:
        if "CONFIRMATION" in matched or re.search(r"\bapplication\b|\bapplying\b", haystack):
            return "CONFIRMATION"
        return None

    for category in _CLASS_PRIORITY:
        if category in matched:
            return category

    if is_human_sender:
        return "REPLY"
    return None


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    parts = email.header.decode_header(value)
    out: list[str] = []
    for text, charset in parts:
        if isinstance(text, bytes):
            out.append(text.decode(charset or "utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)


def _extract_body(msg: Message) -> str:
    chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain":
                chunks.append(_decode_part(part))
        if not chunks:
            for part in msg.walk():
                if part.is_multipart():
                    continue
                if part.get_content_type().startswith("text/"):
                    chunks.append(_decode_part(part))
    else:
        chunks.append(_decode_part(msg))
    return "\n".join(c for c in chunks if c)


def _decode_part(part: Message) -> str:
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        return ""
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload).decode(charset, errors="replace")
    return str(payload)


def _extract_raw_bytes(data: object) -> bytes | None:
    if not isinstance(data, (list, tuple)):
        return None
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
        if isinstance(part, (bytes, bytearray)):
            return bytes(part)
    return None


def _parse_date_iso(date_hdr: str | None) -> str:
    if not date_hdr:
        return ""
    try:
        dt = parsedate_to_datetime(date_hdr)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().isoformat()
    except Exception:
        return ""


def _days_since(iso_ts: str, now: datetime) -> int:
    if not iso_ts:
        return 0
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=now.tzinfo)
        return max(0, (now.date() - dt.astimezone(now.tzinfo).date()).days)
    except Exception:
        return 0


def _sender_domain_matches_company(domain: str, company: str) -> bool:
    """True when sender domain clearly belongs to ``company`` (e.g. ``oracle.com``)."""
    norm = normalize_company_name(company)
    if not norm or is_anonymous_company(company):
        return False
    compact = re.sub(r"[^a-z0-9]", "", norm)
    if len(compact) < 3:
        return False
    labels = (domain or "").lower().split(".")
    return any(label == compact or (len(compact) >= 5 and label.startswith(compact)) for label in labels[:-1])


# --------------------------------------------------------------------------- #
# AppliedMailChecker
# --------------------------------------------------------------------------- #


class AppliedMailChecker:
    """Audits inbox/sent mail (read-only) against tracked applications."""

    def __init__(
        self,
        config: Config,
        secrets: Secrets,
        *,
        tracker: Tracker | None = None,
        imap_factory: ImapFactory | None = None,
        layout: Layout | None = None,
        sync_tracker_status: bool = True,
    ) -> None:
        self._config = config
        self._secrets = secrets
        self._layout = layout if layout is not None else build_layout()
        self._tracker = tracker if tracker is not None else Tracker(self._layout)
        self._imap_factory = imap_factory or self._default_imap_factory
        self._sync_tracker_status = sync_tracker_status

        configured_domains = {
            d.strip().lower() for d in (getattr(config, "recruiter_domains", []) or []) if d and d.strip()
        }
        self._known_domains: frozenset[str] = KNOWN_JOB_DOMAINS | configured_domains
        self._lookback_days: int = int(getattr(config, "mail_check_lookback_days", 60) or 60)
        self._folders: list[str] = list(
            getattr(config, "mail_check_folders", None)
            or ["INBOX", "[Gmail]/Sent Mail"]
        )
        self._follow_up_after_days: int = int(getattr(config, "follow_up_after_days", 7) or 7)
        self._follow_up_max_age_days: int = int(getattr(config, "follow_up_max_age_days", 30) or 30)
        self._extra_patterns: dict[str, list[str]] = dict(
            getattr(config, "phrase_patterns", {}) or {}
        )

    def _default_imap_factory(self) -> ReadOnlyImapConnection:
        return imaplib.IMAP4_SSL(
            self._config.imap_host,
            self._config.imap_port,
            timeout=30,
        )

    # ------------------------------------------------------------------ #
    # State persistence
    # ------------------------------------------------------------------ #

    def load_state(self) -> dict[str, ApplicationMailState]:
        path = self._layout.applied_mail_state_json
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("applied_mail_checker: failed to load state %s: %s", path, exc)
            return {}
        out: dict[str, ApplicationMailState] = {}
        apps = raw.get("applications", {}) if isinstance(raw, dict) else {}
        if isinstance(apps, dict):
            for job_id, data in apps.items():
                if not isinstance(data, dict):
                    continue
                try:
                    out[job_id] = ApplicationMailState(
                        unique_job_id=str(data.get("unique_job_id", job_id)),
                        company=str(data.get("company", "")),
                        normalized_company=str(data.get("normalized_company", "")),
                        job_title=str(data.get("job_title", "")),
                        platform=str(data.get("platform", "")),
                        applied_at=str(data.get("applied_at", "")),
                        confirmation_found=bool(data.get("confirmation_found", False)),
                        replied=bool(data.get("replied", False)),
                        rejected=bool(data.get("rejected", False)),
                        last_email_date=str(data.get("last_email_date", "")),
                        last_email_type=str(data.get("last_email_type", "")),
                        last_email_subject=str(data.get("last_email_subject", "")),
                        email_count=int(data.get("email_count", 0) or 0),
                        hirer_name=str(data.get("hirer_name", "")),
                        hirer_email=str(data.get("hirer_email", "")),
                        hirer_is_human=bool(data.get("hirer_is_human", False)),
                        thread_message_id=str(data.get("thread_message_id", "")),
                        matched_message_ids=list(data.get("matched_message_ids", []) or []),
                        follow_up_sent_at=str(data.get("follow_up_sent_at", "")),
                        follow_up_status=str(data.get("follow_up_status", "")),
                        follow_up_draft_path=str(data.get("follow_up_draft_path", "")),
                    )
                except Exception:
                    continue
        return out

    def save_state(self, state: dict[str, ApplicationMailState]) -> Path:
        path = self._layout.applied_mail_state_json
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.now().astimezone().isoformat(),
            "applications": {job_id: asdict(entry) for job_id, entry in state.items()},
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        return path

    def write_report(
        self,
        state: dict[str, ApplicationMailState],
        *,
        now: datetime | None = None,
    ) -> Path:
        now = now or datetime.now().astimezone()
        path = self._layout.applied_mail_report_csv
        path.parent.mkdir(parents=True, exist_ok=True)
        company_has_response = self._companies_with_response_or_followup(state)

        rows = sorted(state.values(), key=lambda s: s.applied_at, reverse=True)
        tmp = path.with_suffix(".csv.tmp")
        with tmp.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(REPORT_HEADER)
            for item in rows:
                days = _days_since(item.applied_at, now)
                eligible = self._is_follow_up_eligible(item, days, company_has_response)
                writer.writerow(
                    [
                        item.unique_job_id,
                        item.company,
                        item.job_title,
                        item.platform,
                        item.applied_at,
                        days,
                        "true" if item.confirmation_found else "false",
                        item.last_email_date,
                        item.last_email_type,
                        item.last_email_subject,
                        item.email_count,
                        "true" if item.replied else "false",
                        "true" if item.rejected else "false",
                        item.hirer_name,
                        item.hirer_email,
                        "true" if item.hirer_is_human else "false",
                        "true" if eligible else "false",
                        item.follow_up_sent_at,
                        item.follow_up_status,
                    ]
                )
        tmp.replace(path)
        return path

    def _companies_with_response_or_followup(
        self, state: dict[str, ApplicationMailState]
    ) -> set[str]:
        blocked: set[str] = set()
        for item in state.values():
            key = item.normalized_company
            if not key:
                continue
            if (
                item.replied
                or item.rejected
                or item.last_email_type in ("INTERVIEW", "ASSESSMENT", "SHORTLISTED", "REJECTION", "REPLY")
                or item.follow_up_sent_at
            ):
                blocked.add(key)
        return blocked

    def _is_follow_up_eligible(
        self,
        item: ApplicationMailState,
        days_since_apply: int,
        company_blocked: set[str],
    ) -> bool:
        if days_since_apply < self._follow_up_after_days:
            return False
        if self._follow_up_max_age_days > 0 and days_since_apply > self._follow_up_max_age_days:
            return False
        if item.rejected or item.replied or item.follow_up_sent_at:
            return False
        if item.last_email_type in ("INTERVIEW", "ASSESSMENT", "SHORTLISTED", "REJECTION", "REPLY"):
            return False
        if not item.hirer_email or not item.hirer_is_human:
            return False
        if is_anonymous_company(item.company):
            return False
        if item.normalized_company and item.normalized_company in company_blocked:
            return False
        return True

    # ------------------------------------------------------------------ #
    # Main run
    # ------------------------------------------------------------------ #

    def check(self, *, now: datetime | None = None) -> MailCheckSummary:
        """Scan configured IMAP folders read-only and update report/state."""
        now = now or datetime.now().astimezone()
        records = self._tracker.read_all()
        active_apps = self._tracker.active_applications(
            within_days=self._lookback_days, records=records
        )
        all_active = self._tracker.active_applications(records=records)

        state = self.load_state()
        for app in active_apps:
            if app.unique_job_id not in state:
                norm_co = "" if is_anonymous_company(app.company) else normalize_company_name(app.company)
                state[app.unique_job_id] = ApplicationMailState(
                    unique_job_id=app.unique_job_id,
                    company=app.company,
                    normalized_company=norm_co,
                    job_title=app.job_title,
                    platform=app.platform,
                    applied_at=app.timestamp,
                )

        summary = MailCheckSummary(checked_applications=len(active_apps))
        if not active_apps:
            summary.state_path = str(self.save_state(state))
            summary.report_path = str(self.write_report(state, now=now))
            return summary

        company_names = [
            app.company for app in active_apps if app.company and not is_anonymous_company(app.company)
        ]
        # Track seen Message-IDs across folders (All Mail overlaps INBOX/Sent).
        seen_global_msg_ids: set[str] = set()
        for st_entry in state.values():
            seen_global_msg_ids.update(st_entry.matched_message_ids)

        since_date = (now - timedelta(days=max(1, self._lookback_days))).strftime("%d-%b-%Y")
        imap = self._imap_factory()
        try:
            imap.login(self._secrets.email_user, self._secrets.email_password)
            for folder in self._folders:
                is_sent = "sent" in folder.lower()
                if not self._select_readonly(imap, folder):
                    continue
                uids = self._search_since(imap, since_date)
                for chunk_start in range(0, len(uids), 100):
                    chunk = uids[chunk_start : chunk_start + 100]
                    header_map = self._peek_headers_batch(imap, chunk)
                    candidate_uids: list[str] = []
                    for uid in chunk:
                        summary.messages_scanned += 1
                        headers = header_map.get(uid)
                        if headers is None:
                            continue
                        msg_id = (headers.get("Message-ID") or f"{folder}:{uid}").strip()
                        if msg_id in seen_global_msg_ids:
                            continue
                        if not self._headers_worth_fetching(headers, company_names):
                            continue
                        candidate_uids.append(uid)

                    if not candidate_uids:
                        continue
                    raw_map = self._fetch_bodies_batch(imap, candidate_uids)
                    for uid in candidate_uids:
                        raw = raw_map.get(uid)
                        headers = header_map.get(uid)
                        if not raw or headers is None:
                            continue
                        matched = self._classify_raw_message(
                            raw, folder, uid, headers, company_names, from_sent=is_sent
                        )
                        if matched is None:
                            continue
                        target = self._match_best_application(matched, active_apps, all_active)
                        if target is None:
                            continue
                        seen_global_msg_ids.add(matched.message_id)
                        app_state = state.get(target.unique_job_id)
                        if app_state is None:
                            continue
                        self._apply_match_to_state(app_state, matched)
                        summary.new_matches.append(
                            (target.company, target.job_title, matched.category, matched.subject)
                        )
                        if self._sync_tracker_status:
                            self._maybe_upgrade_tracker_status(target, matched.category)
        finally:
            self._safe_close(imap)

        summary.state_path = str(self.save_state(state))
        summary.report_path = str(self.write_report(state, now=now))
        self._populate_summary_counts(summary, state, active_apps, now)
        return summary

    # ------------------------------------------------------------------ #
    # IMAP helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _select_readonly(imap: ReadOnlyImapConnection, folder: str) -> bool:
        try:
            # Quote folders containing spaces (e.g. "[Gmail]/Sent Mail").
            target = f'"{folder}"' if " " in folder and not folder.startswith('"') else folder
            status, _data = imap.select(target, readonly=True)
            return status == "OK"
        except Exception:
            log.debug("applied_mail_checker: folder %r unavailable; skipping.", folder)
            return False

    @staticmethod
    def _search_since(imap: ReadOnlyImapConnection, since_date: str) -> list[str]:
        try:
            status, data = imap.search(None, "SINCE", since_date)
        except Exception:
            try:
                status, data = imap.search(None, "ALL")
            except Exception:
                return []
        if status != "OK" or not data or data[0] is None:
            return []
        blob = data[0]
        text = blob.decode("ascii", errors="ignore") if isinstance(blob, bytes) else str(blob)
        return text.split()

    @classmethod
    def _peek_headers_batch(
        cls, imap: ReadOnlyImapConnection, uids: list[str]
    ) -> dict[str, Message]:
        """Fetch headers for a batch of sequence numbers in a single IMAP round-trip.

        Falls back to per-UID fetch if the server (or a test double) rejects a
        comma-separated message set.
        """
        if not uids:
            return {}
        if len(uids) == 1:
            msg = cls._peek_headers(imap, uids[0])
            return {uids[0]: msg} if msg is not None else {}

        msg_set = ",".join(uids)
        result: dict[str, Message] = {}
        try:
            status, data = imap.fetch(
                msg_set,
                "(BODY.PEEK[HEADER.FIELDS (FROM TO REPLY-TO SUBJECT DATE MESSAGE-ID)])",
            )
        except Exception:
            status, data = ("NO", None)

        if status == "OK" and isinstance(data, (list, tuple)):
            for part in data:
                if not (isinstance(part, tuple) and len(part) >= 2):
                    continue
                envelope = part[0]
                payload = part[1]
                if not isinstance(payload, (bytes, bytearray)):
                    continue
                env_text = (
                    envelope.decode("ascii", errors="ignore")
                    if isinstance(envelope, (bytes, bytearray))
                    else str(envelope)
                )
                m = re.match(r"\s*(\d+)\b", env_text)
                seq = m.group(1) if m else ""
                if seq:
                    try:
                        result[seq] = email.message_from_bytes(bytes(payload))
                    except Exception:
                        continue
            if result:
                return result

        # Fallback for test doubles or servers returning NO on batched sets.
        for uid in uids:
            msg = cls._peek_headers(imap, uid)
            if msg is not None:
                result[uid] = msg
        return result

    @staticmethod
    def _peek_headers(imap: ReadOnlyImapConnection, uid: str) -> Message | None:
        try:
            status, data = imap.fetch(
                uid,
                "(BODY.PEEK[HEADER.FIELDS (FROM TO REPLY-TO SUBJECT DATE MESSAGE-ID)])",
            )
        except Exception:
            return None
        if status != "OK" or not data:
            return None
        raw = _extract_raw_bytes(data)
        if not raw:
            return None
        try:
            return email.message_from_bytes(raw)
        except Exception:
            return None

    def _headers_worth_fetching(self, headers: Message, company_names: Iterable[str]) -> bool:
        from_hdr = _decode_header(headers.get("From"))
        subject = _decode_header(headers.get("Subject"))
        to_hdr = _decode_header(headers.get("To"))
        _name, addr = parseaddr(from_hdr)
        domain = addr.rsplit("@", 1)[1].strip().lower() if "@" in addr else ""
        blob = f"{from_hdr} {to_hdr} {subject}".lower()

        # Drop review/promo/shopping domains outright.
        if any(is_domain_or_sub(domain, d) for d in _DROP_ALWAYS_DOMAINS):
            return False

        # Drop obvious job-alert/review blasts unless carrying a strong lifecycle cue.
        if _ALERT_NOISE_RE.search(subject) and not re.search(
            r"\b(?:interview|assessment|shortlist(?:ed)?|unfortunately|regret|request for details)\b",
            subject,
            re.IGNORECASE,
        ):
            return False

        # Direct email from a tracked company or naming a tracked company: fetch!
        for company in company_names:
            if _sender_domain_matches_company(domain, company):
                return True
            if company_matches_text(company, blob) and not any(
                is_domain_or_sub(domain, agg) for agg in AGGREGATOR_DOMAINS
            ):
                return True
            if company_matches_text(company, blob) and _STRONG_LIFECYCLE_RE.search(subject):
                return True

        # Known job board / ATS: skip unless the subject has a strong lifecycle signal.
        if any(is_domain_or_sub(domain, d) for d in self._known_domains):
            return bool(_STRONG_LIFECYCLE_RE.search(subject))

        # Unknown domain: only fetch if subject signals an application/interview.
        return bool(_JOB_SIGNAL_RE.search(subject))

    @staticmethod
    def _fetch_bodies_batch(
        imap: ReadOnlyImapConnection, uids: list[str]
    ) -> dict[str, bytes]:
        """Fetch capped RFC822 previews (32KB) in batches of 25."""
        result: dict[str, bytes] = {}
        for start in range(0, len(uids), 25):
            sub = uids[start : start + 25]
            if len(sub) == 1:
                try:
                    st, data = imap.fetch(sub[0], "(BODY.PEEK[]<0.32768>)")
                    raw = _extract_raw_bytes(data) if st == "OK" else None
                    if raw:
                        result[sub[0]] = raw
                        continue
                except Exception:
                    pass
                try:
                    st, data = imap.fetch(sub[0], "(BODY.PEEK[])")
                    raw = _extract_raw_bytes(data) if st == "OK" else None
                    if raw:
                        result[sub[0]] = raw
                except Exception:
                    pass
                continue

            msg_set = ",".join(sub)
            batch_ok = False
            try:
                st, data = imap.fetch(msg_set, "(BODY.PEEK[]<0.32768>)")
                if st == "OK" and isinstance(data, (list, tuple)):
                    for part in data:
                        if not (isinstance(part, tuple) and len(part) >= 2):
                            continue
                        env, payload = part[0], part[1]
                        if not isinstance(payload, (bytes, bytearray)):
                            continue
                        env_text = (
                            env.decode("ascii", errors="ignore")
                            if isinstance(env, (bytes, bytearray))
                            else str(env)
                        )
                        m = re.match(r"\s*(\d+)\b", env_text)
                        if m:
                            result[m.group(1)] = bytes(payload)
                            batch_ok = True
            except Exception:
                batch_ok = False

            if not batch_ok:
                for uid in sub:
                    try:
                        st, data = imap.fetch(uid, "(BODY.PEEK[])")
                        raw = _extract_raw_bytes(data) if st == "OK" else None
                        if raw:
                            result[uid] = raw
                    except Exception:
                        continue
        return result

    def _classify_raw_message(
        self,
        raw: bytes,
        folder: str,
        uid: str,
        headers: Message,
        company_names: Iterable[str],
        *,
        from_sent: bool,
    ) -> MatchedEmail | None:
        msg = email.message_from_bytes(raw)
        from_raw = _decode_header(msg.get("From") or headers.get("From"))
        reply_to_raw = _decode_header(msg.get("Reply-To") or headers.get("Reply-To"))
        sender_name, sender_email = parseaddr(from_raw)
        _rname, reply_to_email = parseaddr(reply_to_raw)
        sender_email = (sender_email or "").strip().lower()
        reply_to_email = (reply_to_email or sender_email).strip().lower()
        sender_domain = sender_email.rsplit("@", 1)[1].strip().lower() if "@" in sender_email else ""
        subject = _decode_header(msg.get("Subject") or headers.get("Subject"))
        body = _extract_body(msg)[:6000]
        msg_id = (msg.get("Message-ID") or headers.get("Message-ID") or f"{folder}:{uid}").strip()
        date_iso = _parse_date_iso(msg.get("Date") or headers.get("Date"))

        if any(is_domain_or_sub(sender_domain, d) for d in _DROP_ALWAYS_DOMAINS):
            return None
        if _ALERT_NOISE_RE.search(subject) and not re.search(
            r"\b(?:interview|assessment|shortlist(?:ed)?|unfortunately|regret|request for details)\b",
            subject,
            re.IGNORECASE,
        ):
            return None

        # Check if this message actually references any tracked company.
        haystack = f"{from_raw}\n{subject}\n{body}".lower()
        touches_company = any(
            _sender_domain_matches_company(sender_domain, c) or company_matches_text(c, haystack)
            for c in company_names
        )
        if not touches_company:
            return None

        # For unknown (non-company-domain) senders, require an explicit job signal
        # so brand-name marketing emails (e.g. retail promos mentioning a conglomerate)
        # are never misclassified as recruiter replies.
        matches_company_domain = any(
            _sender_domain_matches_company(sender_domain, c) for c in company_names
        )
        if not matches_company_domain and not _JOB_SIGNAL_RE.search(f"{subject}\n{body[:1500]}"):
            return None

        # Skip self-sent emails in non-Sent folders unless they are application confirmations.
        user_email = (self._secrets.email_user or "").strip().lower()
        is_self = bool(user_email and sender_email == user_email)
        human = (not is_self) and is_human_contact_email(reply_to_email)

        category = classify_applied_email(
            subject,
            body,
            is_human_sender=human,
            from_sent_folder=(from_sent or is_self),
            extra_patterns=self._extra_patterns,
        )
        if category is None:
            return None

        snippet = re.sub(r"\s+", " ", body).strip()[:240]
        return MatchedEmail(
            folder=folder,
            uid=uid,
            message_id=msg_id,
            date_iso=date_iso,
            sender_name=(sender_name or "").strip(),
            sender_email=sender_email,
            reply_to_email=reply_to_email,
            subject=subject.strip(),
            snippet=snippet,
            category=category,
            is_human_sender=human,
        )

    def _match_best_application(
        self,
        matched: MatchedEmail,
        active_apps: list[ApplicationRecord],
        all_active: list[ApplicationRecord],
    ) -> ApplicationRecord | None:
        pool = active_apps or all_active
        text_lower = f"{matched.sender_name} {matched.sender_email} {matched.subject} {matched.snippet}".lower()
        sender_domain = matched.sender_email.rsplit("@", 1)[1].lower() if "@" in matched.sender_email else ""

        candidates: list[ApplicationRecord] = []
        for app in pool:
            if not app.company or is_anonymous_company(app.company):
                continue
            if _sender_domain_matches_company(sender_domain, app.company) or company_matches_text(
                app.company, text_lower
            ):
                candidates.append(app)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        # Narrow by normalized job title if multiple applications exist for the same company.
        title_hits = []
        norm_text = re.sub(r"[^a-z0-9]+", " ", text_lower).strip()
        for app in candidates:
            nt = normalize_title(app.job_title)
            if nt and nt in norm_text:
                title_hits.append(app)
        chosen_pool = title_hits if title_hits else candidates
        return max(chosen_pool, key=lambda r: r.timestamp)

    @staticmethod
    def _apply_match_to_state(app_state: ApplicationMailState, matched: MatchedEmail) -> None:
        if matched.message_id not in app_state.matched_message_ids:
            app_state.matched_message_ids.append(matched.message_id)
            app_state.email_count += 1

        if matched.category == "CONFIRMATION":
            app_state.confirmation_found = True
        elif matched.category == "REJECTION":
            app_state.rejected = True
            app_state.replied = True
        elif matched.category in ("INTERVIEW", "ASSESSMENT", "SHORTLISTED", "REPLY"):
            app_state.replied = True

        # Preserve strongest / newest email signal.
        if not app_state.last_email_date or matched.date_iso >= app_state.last_email_date:
            app_state.last_email_date = matched.date_iso or app_state.last_email_date
            app_state.last_email_subject = matched.subject
            app_state.last_email_type = matched.category

        # Capture the best human contact email for follow-ups.
        if matched.is_human_sender and (not app_state.hirer_is_human or not app_state.hirer_email):
            app_state.hirer_email = matched.reply_to_email
            app_state.hirer_name = matched.sender_name
            app_state.hirer_is_human = True
            app_state.thread_message_id = matched.message_id
        elif not app_state.hirer_email and matched.reply_to_email:
            app_state.hirer_email = matched.reply_to_email
            app_state.hirer_name = matched.sender_name
            app_state.hirer_is_human = matched.is_human_sender
            if not app_state.thread_message_id:
                app_state.thread_message_id = matched.message_id

    def _maybe_upgrade_tracker_status(self, target: ApplicationRecord, category: str) -> None:
        new_status = _MAIL_CLASS_TO_TRACKER_STATUS.get(category)
        if new_status is None:
            return
        cur_rank = _STATUS_RANK.get(target.status, 0)
        new_rank = _STATUS_RANK.get(new_status, 0)
        if new_rank > cur_rank:
            try:
                self._tracker.update_status(target, new_status)
                target.status = new_status
            except Exception as exc:
                log.warning("applied_mail_checker: failed to update tracker status: %s", exc)

    def _populate_summary_counts(
        self,
        summary: MailCheckSummary,
        state: dict[str, ApplicationMailState],
        active_apps: list[ApplicationRecord],
        now: datetime,
    ) -> None:
        active_ids = {a.unique_job_id for a in active_apps}
        company_blocked = self._companies_with_response_or_followup(state)
        for job_id in active_ids:
            item = state.get(job_id)
            if item is None:
                continue
            if item.confirmation_found:
                summary.confirmed += 1
            if item.rejected:
                summary.rejected += 1
            if item.replied:
                summary.replied += 1
            if item.last_email_type == "VIEWED":
                summary.viewed += 1
            elif item.last_email_type == "SHORTLISTED":
                summary.shortlisted += 1
            elif item.last_email_type == "INTERVIEW":
                summary.interviews += 1
            elif item.last_email_type == "ASSESSMENT":
                summary.assessments += 1
            if not item.replied and not item.rejected and item.last_email_type not in (
                "VIEWED",
                "SHORTLISTED",
                "INTERVIEW",
                "ASSESSMENT",
            ):
                summary.no_response += 1
            if self._is_follow_up_eligible(item, _days_since(item.applied_at, now), company_blocked):
                summary.follow_up_eligible += 1

    @staticmethod
    def _safe_close(imap: ReadOnlyImapConnection) -> None:
        for method in ("close", "logout"):
            try:
                getattr(imap, method)()
            except Exception:
                pass


__all__ = [
    "AppliedMailChecker",
    "ApplicationMailState",
    "MailCheckSummary",
    "MatchedEmail",
    "classify_applied_email",
    "is_human_contact_email",
]
