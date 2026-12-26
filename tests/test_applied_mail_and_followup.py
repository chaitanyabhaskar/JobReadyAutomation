"""Unit & integration tests for AppliedMailChecker and FollowUpMailer."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

from jobtool.core.applied_mail_checker import (
    AppliedMailChecker,
    classify_applied_email,
    is_human_contact_email,
)
from jobtool.core.follow_up_mailer import FollowUpMailer
from jobtool.core.models import (
    ApplicationRecord,
    Config,
    SearchPrefs,
    Secrets,
    Status,
)
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout


def _make_config(tmp_path: Path, **overrides) -> Config:
    base = dict(
        platforms=["naukri"],
        search_preferences=SearchPrefs(keywords=["backend"], locations=["Remote"], experience_years=3),
        daily_caps={"naukri": 8},
        recruiter_domains=["naukri.com"],
        phrase_patterns={
            "VIEWED": ["your application was viewed"],
            "SHORTLISTED": ["you have been shortlisted"],
            "INTERVIEW": ["interview scheduled"],
            "ASSESSMENT": ["assessment link"],
        },
        base_resume_path="base.docx",
        resume_output_folder=str(tmp_path / "out"),
        imap_host="imap.example.com",
        imap_port=993,
        mail_check_folders=["INBOX", "[Gmail]/All Mail"],
        follow_up_after_days=7,
        follow_up_max_age_days=30,
        follow_up_max_per_run=5,
        follow_up_auto_send=False,
        candidate_name="Test Engineer",
        candidate_phone="+91 9000000000",
    )
    base.update(overrides)
    return Config(**base)


def _msg_bytes(
    *,
    sender: str,
    subject: str,
    body: str,
    msg_id: str,
    when: datetime,
    reply_to: str = "",
) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    if reply_to:
        m["Reply-To"] = reply_to
    m["To"] = "me@example.com"
    m["Subject"] = subject
    m["Message-ID"] = msg_id
    m["Date"] = format_datetime(when)
    m.set_content(body)
    return m.as_bytes()


class _FakeReadOnlyImap:
    def __init__(self, folders: dict[str, dict[str, bytes]]) -> None:
        self._folders = folders
        self._active: dict[str, bytes] = {}
        self.select_calls: list[tuple[str, bool]] = []
        self.fetch_parts: list[str] = []

    def login(self, _u: str, _p: str):
        return ("OK", [b"ok"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        key = mailbox.strip('"')
        self.select_calls.append((key, readonly))
        if key not in self._folders:
            return ("NO", [b"no such folder"])
        self._active = self._folders[key]
        return ("OK", [str(len(self._active)).encode("ascii")])

    def search(self, _charset, *_criteria):
        return ("OK", [" ".join(self._active.keys()).encode("ascii")])

    def fetch(self, uid: str, message_parts: str):
        self.fetch_parts.append(message_parts)
        raw = self._active.get(uid)
        if raw is None:
            return ("NO", [None])
        return ("OK", [(b"1 (RFC822)", raw)])

    def close(self):
        return ("OK", [b"closed"])

    def logout(self):
        return ("BYE", [b"bye"])


def test_is_human_contact_email_filters_automated_senders() -> None:
    assert is_human_contact_email("priya.sharma@oracle.com") is True
    assert is_human_contact_email("hiring@startup.io") is True
    assert is_human_contact_email("noreply@oracle.com") is False
    assert is_human_contact_email("no-reply@acme.com") is False
    assert is_human_contact_email("donotreply@adobe.com") is False
    assert is_human_contact_email("careers-noreply@company.com") is False
    assert is_human_contact_email("notifications@linkedin.com") is False
    assert is_human_contact_email("jobs@naukri.com") is False
    assert is_human_contact_email("alerts@indeed.com") is False
    assert is_human_contact_email("") is False


def test_classify_applied_email_buckets_and_priority() -> None:
    assert classify_applied_email("Thank you for applying at Acme", "Application received") == "CONFIRMATION"
    assert classify_applied_email("Update from Acme", "Unfortunately we are not moving forward") == "REJECTION"
    assert classify_applied_email("Interview scheduled", "Unfortunately I moved our slot") == "INTERVIEW"
    assert classify_applied_email("Quick question", "Can you share notice period?", is_human_sender=True) == "REPLY"
    assert classify_applied_email("Weekly digest", "Random newsletter", is_human_sender=False) is None


def test_applied_mail_checker_and_followup_end_to_end(tmp_path: Path) -> None:
    layout = Layout(tmp_path).ensure_dirs()
    tracker = Tracker(layout)
    now = datetime.now(timezone.utc).astimezone()
    ten_days_ago = now - timedelta(days=10)
    twelve_days_ago = now - timedelta(days=12)

    # 2 apps at Acme (human recruiter confirmation, no reply -> follow-up ONLY 1!)
    # 1 app at BetaCo (rejection -> NO follow-up)
    # 1 app at GammaCo (noreply confirmation only -> NO follow-up)
    tracker.write(
        ApplicationRecord("Backend Engineer", "Acme", "naukri", "acme-1", ten_days_ago.isoformat(), Status.APPLIED, "r1", False)
    )
    tracker.write(
        ApplicationRecord("Java Developer", "Acme", "naukri", "acme-2", twelve_days_ago.isoformat(), Status.APPLIED, "r2", False)
    )
    tracker.write(
        ApplicationRecord("Python Developer", "BetaCo", "naukri", "beta-1", ten_days_ago.isoformat(), Status.APPLIED, "r3", False)
    )
    tracker.write(
        ApplicationRecord("Backend Engineer", "GammaCo", "naukri", "gamma-1", ten_days_ago.isoformat(), Status.APPLIED, "r4", False)
    )

    acme_msg = _msg_bytes(
        sender="Priya Sharma <priya.sharma@acme.com>",
        subject="Thank you for applying for Backend Engineer at Acme",
        body="Hi, we received your application for Backend Engineer at Acme.",
        msg_id="<acme-confirm-1@acme.com>",
        when=ten_days_ago,
    )
    beta_msg = _msg_bytes(
        sender="Talent <talent@betaco.com>",
        subject="Update on your BetaCo application",
        body="Unfortunately we have decided not to proceed with other candidates at this time.",
        msg_id="<beta-rej-1@betaco.com>",
        when=now - timedelta(days=2),
    )
    gamma_msg = _msg_bytes(
        sender="Naukri <noreply@naukri.com>",
        subject="Successfully applied to GammaCo",
        body="You have successfully applied to GammaCo Backend Engineer.",
        msg_id="<gamma-conf-1@naukri.com>",
        when=ten_days_ago,
    )

    fake_imap = _FakeReadOnlyImap(
        {
            "INBOX": {"1": acme_msg, "2": beta_msg, "3": gamma_msg},
            # Duplicate of acme_msg in All Mail must be deduplicated by Message-ID
            "[Gmail]/All Mail": {"1": acme_msg},
        }
    )

    cfg = _make_config(tmp_path)
    secrets = Secrets(email_user="me@example.com", email_password="pw")
    checker = AppliedMailChecker(
        cfg, secrets, tracker=tracker, imap_factory=lambda: fake_imap, layout=layout
    )
    summary = checker.check(now=now)

    # All folder opens must be strictly read-only, using BODY.PEEK
    assert all(ro is True for _f, ro in fake_imap.select_calls)
    assert all("PEEK" in part for part in fake_imap.fetch_parts)
    assert summary.confirmed == 2  # Acme + GammaCo
    assert summary.rejected == 1  # BetaCo
    assert summary.follow_up_eligible == 1  # ONLY Acme acme-1 (human email, not rejected)
    assert Path(summary.report_path).is_file()
    assert Path(summary.state_path).is_file()

    # FollowUpMailer in draft mode: writes 1 draft, never calls SMTP
    sent_messages = []
    draft_appends = []

    def _smtp(em, _u, _p):
        sent_messages.append(em)

    def _draft(em):
        draft_appends.append(em)
        return True

    mailer = FollowUpMailer(cfg, secrets, layout=layout, smtp_sender=_smtp, imap_draft_appender=_draft)
    draft_res = mailer.process(send=False, now=now)
    assert draft_res.mode == "draft"
    assert draft_res.drafted == 1
    assert draft_res.sent == 0
    assert sent_messages == []
    assert len(draft_appends) == 1
    assert draft_res.messages[0].to_email == "priya.sharma@acme.com"
    assert Path(draft_res.messages[0].draft_path).is_file()

    # FollowUpMailer in explicit send mode: sends exactly 1, records SENT, blocks re-send
    send_res = mailer.process(send=True, now=now)
    assert send_res.mode == "send"
    assert send_res.sent == 1
    assert len(sent_messages) == 1
    assert sent_messages[0]["To"] == "priya.sharma@acme.com"
    assert sent_messages[0]["In-Reply-To"] == "<acme-confirm-1@acme.com>"

    # Second send run must NOT double-follow-up the same company
    send_res_2 = mailer.process(send=True, now=now)
    assert send_res_2.sent == 0
    assert len(sent_messages) == 1
