"""Integration test: Email_Processor.process end-to-end against a mock IMAP server.

Drives the FULL Email_Processor flow -- filter -> classify -> match -> update ->
mark-read -- with no network and no real IMAP server. A lightweight in-memory
IMAP double satisfies the :class:`~jobtool.core.email_processor.ImapConnection`
Protocol structurally and is backed by real RFC822 message bytes built with
:class:`email.message.EmailMessage`. A real :class:`~jobtool.core.tracker.Tracker`
over a ``tmp_path`` Layout is pre-populated with Application_Records so the
status updates land in an actual CSV on disk.

Validates: Requirements 7.1, 7.2, 7.3, 7.4, 7.5, 7.8
    - 7.1: connect/login over the injected IMAP connection.
    - 7.2: only unread messages from recruiter domains are evaluated.
    - 7.3: subject+body classified against the configured phrase set.
    - 7.4: target record resolved by Company AND Platform.
    - 7.5: a single match updates exactly that record's status in the CSV.
    - 7.8: every evaluated message is marked \\Seen exactly once; a non-recruiter
      (never-evaluated) message is left untouched.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.message import EmailMessage

import pytest

from jobtool.core.email_processor import Email_Processor, HighPriorityEvent
from jobtool.core.models import (
    ApplicationRecord,
    Config,
    SearchPrefs,
    Secrets,
    Status,
)
from jobtool.io.layout import Layout
from jobtool.core.tracker import Tracker


# ---------------------------------------------------------------------------
# Mock IMAP server (implements the ImapConnection protocol in-memory).
# ---------------------------------------------------------------------------


class _MockMessage:
    """One stored message: its raw RFC822 bytes and whether it is still UNSEEN."""

    def __init__(self, uid: str, raw: bytes, *, seen: bool = False) -> None:
        self.uid = uid
        self.raw = raw
        self.seen = seen


class MockImapServer:
    """In-memory IMAP double backed by a set of RFC822 messages with UNSEEN state.

    Satisfies the :class:`~jobtool.core.email_processor.ImapConnection` Protocol
    structurally. ``search(None, "UNSEEN")`` returns only the uids of messages
    whose ``seen`` flag is False; ``store(uid, "+FLAGS", "\\Seen")`` flips that
    flag. Every mutating call is recorded so the test can assert ordering and
    exactly-once marking.
    """

    def __init__(self, messages: list[_MockMessage]) -> None:
        self._messages: dict[str, _MockMessage] = {m.uid: m for m in messages}
        self.login_args: tuple[str, str] | None = None
        self.selected: str | None = None
        self.store_calls: list[tuple[str, str, str]] = []
        self.closed = False
        self.logged_out = False

    # --- ImapConnection surface ---

    def login(self, user: str, password: str) -> object:
        self.login_args = (user, password)
        return ("OK", [b"LOGIN completed"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> object:
        self.selected = mailbox
        return ("OK", [str(len(self._messages)).encode("ascii")])

    def search(self, charset: object, *criteria: str) -> object:
        if "UNSEEN" in criteria:
            uids = [uid for uid, m in self._messages.items() if not m.seen]
        else:  # pragma: no cover - not exercised by the processor
            uids = list(self._messages)
        return ("OK", [" ".join(sorted(uids, key=int)).encode("ascii")])

    def fetch(self, message_set: str, message_parts: str) -> object:
        msg = self._messages.get(message_set)
        if msg is None:  # pragma: no cover - defensive
            return ("NO", [b"not found"])
        envelope = f"{message_set} (RFC822 {{{len(msg.raw)}}})".encode("ascii")
        return ("OK", [(envelope, msg.raw), b")"])

    def store(self, message_set: str, command: str, flags: str) -> object:
        self.store_calls.append((message_set, command, flags))
        msg = self._messages.get(message_set)
        if msg is not None and command == "+FLAGS" and "\\Seen" in flags:
            msg.seen = True
        return ("OK", [f"{message_set} (FLAGS (\\Seen))".encode("ascii")])

    def close(self) -> object:
        self.closed = True
        return ("OK", [b"CLOSE completed"])

    def logout(self) -> object:
        self.logged_out = True
        return ("BYE", [b"LOGOUT completed"])

    # --- test introspection helpers ---

    def is_seen(self, uid: str) -> bool:
        return self._messages[uid].seen


# ---------------------------------------------------------------------------
# Builders.
# ---------------------------------------------------------------------------


def _rfc822(sender: str, subject: str, body: str) -> bytes:
    """Build real RFC822 message bytes with a From header, subject, and body."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Subject"] = subject
    msg.set_content(body)
    return msg.as_bytes()


def _config() -> Config:
    """Config naming recruiter domains, platforms, and the closed phrase set."""
    return Config(
        platforms=["naukri", "linkedin"],
        search_preferences=SearchPrefs(keywords=["python"]),
        daily_caps={"naukri": 5, "linkedin": 5},
        recruiter_domains=["naukri.com", "linkedin.com"],
        phrase_patterns={
            "VIEWED": ["viewed your profile"],
            "SHORTLISTED": ["shortlisted"],
            "INTERVIEW": ["interview scheduled"],
            "ASSESSMENT": ["assessment link"],
        },
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.com",
        imap_port=993,
    )


def _record(company: str, platform: str, job_id: str, status: Status) -> ApplicationRecord:
    """An Application_Record whose Company+Platform can be matched by an email."""
    return ApplicationRecord(
        job_title=f"{company} Engineer",
        company=company,
        platform=platform,
        unique_job_id=job_id,
        timestamp=datetime.now(timezone.utc).astimezone().isoformat(),
        status=status,
        resume_reference=f"resume_{job_id}.docx",
        resume_fallback=False,
    )


# ---------------------------------------------------------------------------
# The end-to-end integration test.
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_email_processor_full_flow_end_to_end(tmp_path):
    """Full filter -> classify -> match -> update -> mark-read flow via a mock IMAP."""
    layout = Layout(tmp_path).ensure_dirs()
    tracker = Tracker(layout)

    # Pre-populate the Tracker_CSV with records matching some of the emails.
    acme = _record("Acme", "naukri", "naukri-1", Status.APPLIED)
    globex = _record("Globex", "linkedin", "linkedin-2", Status.APPLIED)
    initech = _record("Initech", "linkedin", "linkedin-3", Status.APPLIED)
    unrelated = _record("Umbrella", "naukri", "naukri-9", Status.APPLIED)
    for rec in (acme, globex, initech, unrelated):
        tracker.write(rec)

    # Build the mock inbox. uids 1-3 are recruiter-domain + phrase-matching;
    # uid 4 is a recruiter email with NO matching record; uid 5 is a NON-recruiter
    # domain (must never be evaluated and must stay unread).
    messages = [
        _MockMessage(
            "1",
            _rfc822(
                "Recruiter <jobs@naukri.com>",
                "You have been shortlisted at Acme",
                "Great news from Acme: you have been shortlisted for the role.",
            ),
        ),
        _MockMessage(
            "2",
            _rfc822(
                "Talent <talent@linkedin.com>",
                "Interview scheduled with Globex",
                "Your interview scheduled details for Globex are inside.",
            ),
        ),
        _MockMessage(
            "3",
            _rfc822(
                "Hiring <hiring@linkedin.com>",
                "Initech assessment link",
                "Please complete the assessment link for Initech.",
            ),
        ),
        _MockMessage(
            "4",
            _rfc822(
                "Noreply <noreply@naukri.com>",
                "You were shortlisted at NoSuchCo",
                "You have been shortlisted at NoSuchCo via naukri.",
            ),
        ),
        _MockMessage(
            "5",
            _rfc822(
                "Friend <friend@gmail.com>",
                "interview scheduled - personal",
                "Totally unrelated personal note about Acme on naukri, ignore.",
            ),
        ),
    ]
    server = MockImapServer(messages)

    processor = Email_Processor(
        _config(),
        Secrets(email_user="me@example.com", email_password="app-password"),
        tracker=tracker,
        imap_factory=lambda: server,
        layout=layout,
    )

    events = processor.process()

    # --- Req 7.1: connected / logged in / selected / cleanly torn down. ---
    assert server.login_args == ("me@example.com", "app-password")
    assert server.selected == "INBOX"
    assert server.closed is True
    assert server.logged_out is True

    # --- Req 7.5 / 7.3 / 7.4: single matches updated the right records' status. ---
    final = {r.unique_job_id: r for r in tracker.read_all()}
    assert final["naukri-1"].status is Status.SHORTLISTED
    assert final["linkedin-2"].status is Status.INTERVIEW
    assert final["linkedin-3"].status is Status.ASSESSMENT

    # --- Req 7.2: the non-recruiter email left its (coincidentally named) record
    #     untouched and was never marked read; the no-match recruiter email also
    #     changed nothing. ---
    assert final["naukri-9"].status is Status.APPLIED  # Umbrella untouched

    # --- Req 7.8: every EVALUATED (recruiter-domain) message is \Seen exactly
    #     once; the non-recruiter message (uid 5) is never evaluated nor marked. ---
    for uid in ("1", "2", "3", "4"):
        assert server.is_seen(uid) is True
    assert server.is_seen("5") is False

    stored_uids = [uid for (uid, cmd, flags) in server.store_calls]
    assert sorted(stored_uids) == ["1", "2", "3", "4"]  # exactly once each, none extra
    assert len(stored_uids) == len(set(stored_uids))  # no duplicate marks
    assert all(cmd == "+FLAGS" and flags == "\\Seen" for (_u, cmd, flags) in server.store_calls)

    # --- Req 10.3 (bonus coverage): INTERVIEW + ASSESSMENT produce events;
    #     SHORTLISTED does not. ---
    event_pairs = {(e.company, e.status) for e in events}
    assert event_pairs == {
        ("Globex", Status.INTERVIEW),
        ("Initech", Status.ASSESSMENT),
    }
    assert all(isinstance(e, HighPriorityEvent) for e in events)
    assert ("Acme", Status.SHORTLISTED) not in event_pairs
