"""Property test for "evaluated messages become read".

Feature: job-application-automation, Property 15: Evaluated messages become read

*For any* message the Email_Processor evaluates after filtering, that message is
marked read exactly once (Req 7.8).

The guarantee is scoped to the messages the processor actually *evaluates*: the
unread messages whose sender domain is a configured recruiter domain. Every such
message must have its ``\\Seen`` flag set exactly once, regardless of the path its
evaluation takes:

- it may classify to a phrase category or not,
- it may resolve to 0, 1, or many candidate records, and
- the Tracker's ``update_status`` may even *raise* while handling it.

In every case the message being evaluated is still consumed (marked read)
exactly once, because :meth:`Email_Processor._evaluate` marks the message read in
a ``try/finally`` -- so even a failure in matching or updating still consumes the
message before the error surfaces. Messages that are *not* evaluated -- those
from non-recruiter domains that the filter drops -- are never marked read.

Two properties are checked, both driving the real
:meth:`Email_Processor.process` through a fake IMAP connection that returns real
RFC822 bytes (so parsing, From-domain extraction, recruiter-domain filtering,
classification, and matching all run for real) and records every
``store(uid, "+FLAGS", "\\Seen")`` call:

1. **Batch exactly-once.** For a batch mixing recruiter and non-recruiter
   senders across the full classify / 0-1-many-match space, every
   recruiter-domain message is marked read exactly once and every non-recruiter
   message is never marked read.
2. **Mark-read survives an evaluation failure.** When the Tracker's
   ``update_status`` raises while evaluating a message, that message is *still*
   marked read exactly once (the ``try/finally`` fires before the error
   propagates). This is the direct guarantee behind "the evaluated message
   becomes read" even on the error path.

**Validates: Requirements 7.8**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from email.message import EmailMessage

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.email_processor import Email_Processor
from jobtool.core.models import ApplicationRecord, Config, SearchPrefs, Secrets, Status

# ---------------------------------------------------------------------------
# Fixed configuration shared by every example.
# ---------------------------------------------------------------------------

_RECRUITER_DOMAINS = ("naukri.com", "linkedin.com")
_PLATFORMS = ("naukri", "linkedin")

# Phrase patterns: a known closed set so some generated bodies classify and some
# do not. Lowercased substrings are matched against subject+body.
_PHRASE_PATTERNS = {
    "VIEWED": ["your profile was viewed"],
    "SHORTLISTED": ["you have been shortlisted"],
    "INTERVIEW": ["interview invitation"],
    "ASSESSMENT": ["coding assessment"],
}

# The fixed tracker record set. Two records share Company "Acme" on different
# platforms, and two records share Company "Globex" AND Platform "naukri" -- the
# latter pair produces a many-candidate (ambiguous) match for a message that
# names Globex + naukri. "Soloco" has exactly one record.
_RECORDS = [
    ApplicationRecord("SWE", "Acme", "naukri", "acme-n-1", "2024-01-01T10:00:00+05:30",
                      Status.APPLIED, "r1.docx", False),
    ApplicationRecord("SWE", "Acme", "linkedin", "acme-l-1", "2024-01-02T10:00:00+05:30",
                      Status.APPLIED, "r2.docx", False),
    ApplicationRecord("SWE", "Globex", "naukri", "globex-n-1", "2024-01-03T10:00:00+05:30",
                      Status.APPLIED, "r3.docx", False),
    ApplicationRecord("SWE", "Globex", "naukri", "globex-n-2", "2024-01-04T10:00:00+05:30",
                      Status.APPLIED, "r4.docx", False),
    ApplicationRecord("SWE", "Soloco", "linkedin", "soloco-l-1", "2024-01-05T10:00:00+05:30",
                      Status.APPLIED, "r5.docx", False),
]

# Bodies that drive the various classify / match outcomes.
#   - no phrase          -> does not classify (returns before matching)
#   - phrase + no co.    -> classifies, 0 candidates (unmatched)
#   - phrase + Soloco    -> classifies, 1 candidate
#   - phrase + Globex    -> classifies, many candidates (ambiguous)
_BODY_VARIANTS = (
    "hello there, nothing special here",                       # no classify
    "your profile was viewed by a recruiter",                  # classify, no company
    "you have been shortlisted at soloco for the role",        # classify, 1 match
    "interview invitation from globex via naukri",             # classify, many match
    "coding assessment for soloco next week",                  # classify, 1 match, high-prio
)

_SUBJECTS = ("update", "news", "")


def _make_config() -> Config:
    return Config(
        platforms=list(_PLATFORMS),
        search_preferences=SearchPrefs(),
        daily_caps={},
        recruiter_domains=list(_RECRUITER_DOMAINS),
        phrase_patterns={k: list(v) for k, v in _PHRASE_PATTERNS.items()},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.com",
        imap_port=993,
    )


# ---------------------------------------------------------------------------
# Fakes: a tracker and an IMAP connection with no network / filesystem.
# ---------------------------------------------------------------------------


class _FakeTracker:
    """Serves a fixed record set; optionally raises from ``update_status``.

    ``raise_for`` is a set of record ``unique_job_id`` values for which
    ``update_status`` raises, simulating a mid-evaluation failure. The processor
    must still mark the triggering message read (try/finally).
    """

    def __init__(self, records, raise_for):
        self._records = records
        self._raise_for = raise_for

    def read_all(self):
        # Return fresh copies so in-run mutation of ``status`` can't leak across
        # examples via the shared module-level record list.
        return [
            ApplicationRecord(
                r.job_title, r.company, r.platform, r.unique_job_id,
                r.timestamp, r.status, r.resume_reference, r.resume_fallback,
            )
            for r in self._records
        ]

    def update_status(self, record, status):
        if record.unique_job_id in self._raise_for:
            raise RuntimeError(f"simulated tracker failure for {record.unique_job_id}")


@dataclass
class _Msg:
    """A generated inbound message: uid, sender domain, subject, body."""

    uid: str
    domain: str
    subject: str
    body: str

    def rfc822(self) -> bytes:
        msg = EmailMessage()
        msg["From"] = f"Recruiter <recruiter@{self.domain}>"
        msg["Subject"] = self.subject
        msg.set_content(self.body)
        return msg.as_bytes()


class _FakeImap:
    """A fake IMAP server driving :meth:`Email_Processor.process`.

    ``search(None, "UNSEEN")`` returns every generated uid; ``fetch`` returns the
    message's RFC822 bytes; ``store`` records (uid, command, flags) so the test
    can assert exactly-once ``\\Seen`` marking. ``login``/``select``/``close``/
    ``logout`` are inert.
    """

    def __init__(self, messages):
        self._messages = {m.uid: m for m in messages}
        self._order = [m.uid for m in messages]
        self.store_calls: list[tuple[str, str, str]] = []

    def login(self, user, password):
        return ("OK", [b"logged in"])

    def select(self, mailbox="INBOX", readonly=False):
        return ("OK", [b"1"])

    def search(self, charset, *criteria):
        return ("OK", [" ".join(self._order).encode("ascii")])

    def fetch(self, message_set, message_parts):
        msg = self._messages.get(message_set)
        if msg is None:
            return ("NO", [None])
        return ("OK", [(b"1 (RFC822 {})", msg.rfc822())])

    def store(self, message_set, command, flags):
        self.store_calls.append((message_set, command, flags))
        return ("OK", [b"stored"])

    def close(self):
        return ("OK", [b"closed"])

    def logout(self):
        return ("OK", [b"bye"])


# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# Domains: a mix of recruiter and non-recruiter senders.
_NON_RECRUITER_DOMAINS = ("example.com", "gmail.com", "random.org")
_ALL_DOMAINS = _RECRUITER_DOMAINS + _NON_RECRUITER_DOMAINS


def _message_strategy(uid: str):
    return st.builds(
        _Msg,
        uid=st.just(uid),
        domain=st.sampled_from(_ALL_DOMAINS),
        subject=st.sampled_from(_SUBJECTS),
        body=st.sampled_from(_BODY_VARIANTS),
    )


@st.composite
def _batch(draw):
    """A batch of 1..12 messages with distinct uids."""
    count = draw(st.integers(min_value=1, max_value=12))
    return [draw(_message_strategy(str(i + 1))) for i in range(count)]


def _is_recruiter(domain: str) -> bool:
    return domain in _RECRUITER_DOMAINS


def _seen_counts(imap: _FakeImap) -> dict[str, int]:
    """Count the \\Seen mark-read store calls per uid."""
    counts: dict[str, int] = {}
    for uid, command, flags in imap.store_calls:
        if "+FLAGS" in command and "\\Seen" in flags:
            counts[uid] = counts.get(uid, 0) + 1
    return counts


def _build_processor(imap, raise_for=frozenset()):
    return Email_Processor(
        config=_make_config(),
        secrets=Secrets(email_user="u@example.com", email_password="pw"),
        tracker=_FakeTracker(_RECORDS, raise_for),
        imap_factory=lambda: imap,
    )


# ---------------------------------------------------------------------------
# The property.
# ---------------------------------------------------------------------------


@pytest.mark.property
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(messages=_batch())
def test_every_evaluated_message_is_marked_read_exactly_once(messages):
    """Each recruiter-domain message is marked \\Seen once; others never are.

    Covers the full evaluation space: messages that do not classify, that
    classify but match 0, 1, or many records, across recruiter and non-recruiter
    senders. Regardless of path, every evaluated (recruiter-domain) message is
    marked read exactly once and no other message is.

    Feature: job-application-automation, Property 15: Evaluated messages become read
    Validates: Requirements 7.8
    """
    imap = _FakeImap(messages)
    _build_processor(imap).process()

    counts = _seen_counts(imap)
    evaluated = {m.uid for m in messages if _is_recruiter(m.domain)}
    not_evaluated = {m.uid for m in messages if not _is_recruiter(m.domain)}

    for uid in evaluated:
        assert counts.get(uid, 0) == 1, (
            f"evaluated message uid={uid} should be marked read exactly once, "
            f"saw {counts.get(uid, 0)}"
        )

    for uid in not_evaluated:
        assert counts.get(uid, 0) == 0, (
            f"non-recruiter message uid={uid} must never be marked read"
        )

    # No stray \Seen marks for uids that were never evaluated.
    assert set(counts) == evaluated


# A message whose matching resolves to a tracked record, pairable with that
# record's id so we can make the tracker raise precisely for its target. Each
# body names a company+platform that resolves to the given record.
#
# Platform is resolved from the sender domain OR the message text (longest name
# first), so each case fixes a recruiter domain whose platform agrees with the
# body's named platform -- avoiding a cross-platform mismatch that would resolve
# to 0 candidates and skip the update (and thus the raise).
_FAILURE_CASES = (
    # (recruiter domain, body naming company+platform, target id updated)
    ("linkedin.com", "you have been shortlisted at soloco via linkedin", "soloco-l-1"),  # 1
    ("linkedin.com", "coding assessment for soloco on linkedin", "soloco-l-1"),          # 1, hi
    ("naukri.com", "interview invitation from globex via naukri", "globex-n-2"),         # many
)


@pytest.mark.property
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    case=st.sampled_from(_FAILURE_CASES),
    subject=st.sampled_from(_SUBJECTS),
)
def test_mark_read_still_happens_when_update_raises(case, subject):
    """A message is marked read exactly once even if its Tracker update raises.

    Drives a single recruiter-domain message that classifies and resolves to a
    tracked record, then makes the Tracker raise for that record. The
    ``try/finally`` in ``_evaluate`` must mark the message read before the error
    propagates -- so the evaluated message still becomes read.

    Feature: job-application-automation, Property 15: Evaluated messages become read
    Validates: Requirements 7.8
    """
    domain, body, target_id = case
    message = _Msg(uid="1", domain=domain, subject=subject, body=body)
    imap = _FakeImap([message])
    processor = _build_processor(imap, raise_for=frozenset({target_id}))

    # The tracker failure surfaces out of process() -- but mark-read runs first.
    with pytest.raises(RuntimeError):
        processor.process()

    counts = _seen_counts(imap)
    assert counts.get("1", 0) == 1, (
        "the evaluated message must be marked read exactly once even when the "
        f"tracker update raises; saw {counts.get('1', 0)}"
    )
