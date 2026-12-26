"""FollowUpMailer: anti-spam follow-up drafts (and optional SMTP send) to hirers.

Reads ``logs/applied_mail_state.json`` written by :class:`AppliedMailChecker`
and prepares concise, polite, threaded follow-up emails for eligible roles.

Safety guardrails (always enforced):
- **Draft-only by default** (``follow_up_auto_send = False``): saves reviewable
  ``.txt`` drafts under ``logs/follow_up_drafts/`` and optionally appends them
  to Gmail's ``[Gmail]/Drafts`` folder via IMAP. Sending live emails requires
  explicit ``--send`` or ``follow_up_auto_send: true``.
- **At most 1 follow-up per company**: never follows up multiple roles at the
  same company (e.g. prevents spamming Infosys or CGI).
- **Human contact emails only**: rejects ``noreply@``, ``notifications@``,
  automated ATS/job-board domains (``naukri.com``, ``linkedin.com``, etc.).
- **No follow-up after reply/rejection/interview/assessment** or outside the
  ``[follow_up_after_days, follow_up_max_age_days]`` window.
- **Per-run cap** (``follow_up_max_per_run``, default 5).
"""

from __future__ import annotations

import csv
import imaplib
import json
import logging
import re
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Callable

from jobtool.core.applied_mail_checker import (
    ApplicationMailState,
    AppliedMailChecker,
    _days_since,
    is_human_contact_email,
)
from jobtool.core.company_guard import is_anonymous_company
from jobtool.core.models import Config, Secrets
from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool")


@dataclass
class FollowUpMessage:
    """A prepared follow-up email tied to one application & company."""

    unique_job_id: str
    company: str
    normalized_company: str
    job_title: str
    to_email: str
    to_name: str
    subject: str
    body: str
    in_reply_to: str = ""
    draft_path: str = ""
    status: str = "DRAFTED"  # DRAFTED | SENT | FAILED


@dataclass
class FollowUpResults:
    mode: str = "draft"  # "draft" | "send"
    eligible: int = 0
    drafted: int = 0
    sent: int = 0
    skipped_reason_counts: dict[str, int] = field(default_factory=dict)
    messages: list[FollowUpMessage] = field(default_factory=list)


SmtpSender = Callable[[EmailMessage, str, str], None]
ImapDraftAppender = Callable[[EmailMessage], bool]


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:40] or "company"


def build_follow_up_email(
    item: ApplicationMailState,
    config: Config,
    *,
    llm: object | None = None,
) -> tuple[str, str]:
    """Return ``(subject, body)`` for a concise, polite, non-spammy follow-up."""
    role = (item.job_title or "the role").strip()
    company = (item.company or "your team").strip()
    first_name = (item.hirer_name or "").strip().split()[0] if item.hirer_name.strip() else ""
    greeting = f"Hi {first_name}," if first_name and first_name.isalpha() else "Hi Hiring Team,"

    applied_date = ""
    if item.applied_at:
        try:
            applied_date = datetime.fromisoformat(item.applied_at).strftime("%d %b %Y")
        except Exception:
            applied_date = ""
    applied_clause = f" on {applied_date}" if applied_date else ""

    candidate_name = (getattr(config, "candidate_name", "") or "").strip() or "Candidate"
    phone = (getattr(config, "candidate_phone", "") or "").strip()
    linkedin = (getattr(config, "candidate_linkedin", "") or "").strip()
    github = (getattr(config, "candidate_github", "") or "").strip()
    contact_lines = [candidate_name]
    links = [p for p in (phone, linkedin, github) if p]
    if links:
        contact_lines.append(" | ".join(links))
    signature = "\n".join(contact_lines)

    subject = (
        f"Re: {item.last_email_subject}"
        if item.thread_message_id and item.last_email_subject and not item.last_email_subject.lower().startswith("re:")
        else f"Following up on {role} application — {candidate_name}"
    )

    body = (
        f"{greeting}\n\n"
        f"I hope you're doing well. I'm following up on my application for the "
        f"{role} position at {company}{applied_clause}.\n\n"
        f"I bring 3+ years of hands-on experience building and operating backend "
        f"and distributed systems in Java (Java EE, Spring Boot), SQL (Oracle, "
        f"PostgreSQL, SQL Server), Python, and AWS, along with hands-on LLM and "
        f"agentic automation tooling. I'd be glad to share any additional details "
        f"or discuss how I could contribute to the team.\n\n"
        f"Thank you for your time and consideration.\n\n"
        f"Best regards,\n"
        f"{signature}\n"
    )
    # Keep deterministic fallback strictly crisp and accurate (do not risk LLM
    # hallucinating facts into outbound recruiter emails).
    _ = llm
    return subject, body


def _to_email_message(msg: FollowUpMessage, from_email: str) -> EmailMessage:
    em = EmailMessage()
    em["From"] = from_email
    em["To"] = msg.to_email
    em["Subject"] = msg.subject
    if msg.in_reply_to:
        em["In-Reply-To"] = msg.in_reply_to
        em["References"] = msg.in_reply_to
    em.set_content(msg.body)
    return em


class FollowUpMailer:
    """Drafts (default) or sends anti-spam follow-up emails to eligible hirers."""

    def __init__(
        self,
        config: Config,
        secrets: Secrets,
        *,
        layout: Layout | None = None,
        smtp_sender: SmtpSender | None = None,
        imap_draft_appender: ImapDraftAppender | None = None,
    ) -> None:
        self._config = config
        self._secrets = secrets
        self._layout = layout if layout is not None else build_layout()
        self._checker = AppliedMailChecker(config, secrets, layout=self._layout)
        self._smtp_sender = smtp_sender or self._default_smtp_send
        self._imap_draft_appender = imap_draft_appender or self._default_imap_draft

    def process(
        self,
        *,
        send: bool | None = None,
        limit: int | None = None,
        after_days: int | None = None,
        create_imap_draft: bool | None = None,
        now: datetime | None = None,
    ) -> FollowUpResults:
        now = now or datetime.now().astimezone()
        do_send = bool(send) if send is not None else bool(getattr(self._config, "follow_up_auto_send", False))
        max_per_run = int(limit if limit is not None else getattr(self._config, "follow_up_max_per_run", 5))
        min_days = int(after_days if after_days is not None else getattr(self._config, "follow_up_after_days", 7))
        max_days = int(getattr(self._config, "follow_up_max_age_days", 30))
        use_imap_draft = (
            bool(create_imap_draft)
            if create_imap_draft is not None
            else bool(getattr(self._config, "follow_up_create_imap_draft", True))
        )

        results = FollowUpResults(mode="send" if do_send else "draft")
        state = self._checker.load_state()
        if not state:
            return results

        # Block any company that already replied, rejected, or received a follow-up.
        company_blocked = self._checker._companies_with_response_or_followup(state)
        # Also pick at most 1 application per company (most recent) even if none blocked yet.
        drafted_or_sent_companies: set[str] = set()

        def bump(reason: str) -> None:
            results.skipped_reason_counts[reason] = results.skipped_reason_counts.get(reason, 0) + 1

        candidates = sorted(state.values(), key=lambda s: s.applied_at, reverse=True)
        for item in candidates:
            if max_per_run > 0 and len(results.messages) >= max_per_run:
                break
            days = _days_since(item.applied_at, now)
            if days < min_days:
                bump("too_recent")
                continue
            if max_days > 0 and days > max_days:
                bump("too_old")
                continue
            if item.rejected:
                bump("already_rejected")
                continue
            if item.replied or item.last_email_type in ("INTERVIEW", "ASSESSMENT", "SHORTLISTED", "REPLY"):
                bump("already_replied")
                continue
            if item.follow_up_sent_at:
                bump("already_followed_up")
                continue
            if not do_send and item.follow_up_draft_path and Path(item.follow_up_draft_path).is_file():
                bump("already_drafted")
                continue
            if is_anonymous_company(item.company):
                bump("anonymous_company")
                continue
            norm_co = item.normalized_company
            if norm_co and (norm_co in company_blocked or norm_co in drafted_or_sent_companies):
                bump("company_already_contacted")
                continue
            if not item.hirer_email or not is_human_contact_email(item.hirer_email):
                bump("no_human_contact_email")
                continue

            results.eligible += 1
            subject, body = build_follow_up_email(item, self._config)
            msg = FollowUpMessage(
                unique_job_id=item.unique_job_id,
                company=item.company,
                normalized_company=norm_co,
                job_title=item.job_title,
                to_email=item.hirer_email,
                to_name=item.hirer_name,
                subject=subject,
                body=body,
                in_reply_to=item.thread_message_id,
            )

            draft_path = self._write_draft_file(msg, now)
            msg.draft_path = str(draft_path)
            item.follow_up_draft_path = str(draft_path)

            if do_send:
                try:
                    em = _to_email_message(msg, self._secrets.email_user)
                    self._smtp_sender(em, self._secrets.email_user, self._secrets.email_password)
                    msg.status = "SENT"
                    item.follow_up_sent_at = now.isoformat()
                    item.follow_up_status = "SENT"
                    results.sent += 1
                    if norm_co:
                        company_blocked.add(norm_co)
                except Exception as exc:
                    msg.status = "FAILED"
                    item.follow_up_status = f"FAILED: {exc}"
                    log.warning("follow_up: failed to send to %s (%s): %s", msg.to_email, msg.company, exc)
            else:
                msg.status = "DRAFTED"
                item.follow_up_status = "DRAFTED"
                if use_imap_draft and self._secrets.has_email:
                    try:
                        em = _to_email_message(msg, self._secrets.email_user)
                        if self._imap_draft_appender(em):
                            item.follow_up_status = "DRAFTED_IN_GMAIL"
                    except Exception as exc:
                        log.debug("follow_up: IMAP Draft append skipped for %s: %s", msg.company, exc)
                results.drafted += 1

            if norm_co:
                drafted_or_sent_companies.add(norm_co)
            results.messages.append(msg)
            self._append_log(msg, now)

        self._checker.save_state(state)
        self._checker.write_report(state, now=now)
        return results

    def _write_draft_file(self, msg: FollowUpMessage, now: datetime) -> Path:
        folder = self._layout.follow_up_drafts_dir
        folder.mkdir(parents=True, exist_ok=True)
        fname = f"{now.strftime('%Y-%m-%d')}_{_slug(msg.company)}_{_slug(msg.unique_job_id)}.txt"
        path = folder / fname
        content = (
            f"To: {msg.to_email}\n"
            f"Company: {msg.company}\n"
            f"Role: {msg.job_title}\n"
            f"Job ID: {msg.unique_job_id}\n"
            + (f"In-Reply-To: {msg.in_reply_to}\n" if msg.in_reply_to else "")
            + f"Subject: {msg.subject}\n"
            f"{'-' * 60}\n"
            f"{msg.body}"
        )
        path.write_text(content, encoding="utf-8")
        return path

    def _append_log(self, msg: FollowUpMessage, now: datetime) -> None:
        path = self._layout.follow_up_log_csv
        path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            if new_file:
                writer.writerow(
                    ["timestamp", "status", "company", "job_title", "unique_job_id", "to_email", "subject", "draft_path"]
                )
            writer.writerow(
                [
                    now.isoformat(),
                    msg.status,
                    msg.company,
                    msg.job_title,
                    msg.unique_job_id,
                    msg.to_email,
                    msg.subject,
                    msg.draft_path,
                ]
            )

    def _default_smtp_send(self, em: EmailMessage, user: str, password: str) -> None:
        host = getattr(self._config, "smtp_host", "smtp.gmail.com")
        port = int(getattr(self._config, "smtp_port", 465))
        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=context, timeout=30) as server:
                server.login(user, password)
                server.send_message(em)
        else:
            with smtplib.SMTP(host, port, timeout=30) as server:
                server.starttls(context=context)
                server.login(user, password)
                server.send_message(em)

    def _default_imap_draft(self, em: EmailMessage) -> bool:
        imap = imaplib.IMAP4_SSL(self._config.imap_host, self._config.imap_port, timeout=30)
        try:
            imap.login(self._secrets.email_user, self._secrets.email_password)
            status, _ = imap.append(
                '"[Gmail]/Drafts"',
                "\\Draft",
                imaplib.Time2Internaldate(time.time()),
                em.as_bytes(),
            )
            return status == "OK"
        finally:
            try:
                imap.logout()
            except Exception:
                pass


__all__ = [
    "FollowUpMailer",
    "FollowUpMessage",
    "FollowUpResults",
    "build_follow_up_email",
]
