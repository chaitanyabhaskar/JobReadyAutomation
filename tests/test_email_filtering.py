"""Property test for Email_Processor recruiter-domain filtering.

Feature: job-application-automation, Property 12: Email filtering

Requirement 7.2 says the Email_Processor SHALL evaluate *only* unread messages
whose sender domain is in the configured set of recruiter domains (a domain
counts when it equals a configured domain *or* is a subdomain of one, e.g.
``jobs.naukri.com`` matches ``naukri.com``). Everything else is ignored.

This module tests that invariant from two angles:

1. The pure predicate :meth:`Email_Processor._is_recruiter_domain` over
   generated domains -- exact matches and subdomain matches are accepted, and
   domains that are neither (nor a sibling like ``evilnaukri.com``) are
   rejected.
2. The end-to-end :meth:`Email_Processor.process` driven by a fake IMAP
   connection that returns a mix of UNSEEN messages from recruiter and
   non-recruiter domains. Only the recruiter-domain messages must be
   *evaluated* -- observed here as the set of messages marked ``\\Seen`` (every
   evaluated filtered message is marked read exactly once, Req 7.8). The fake
   Tracker holds no records, so no classification ever resolves a match and no
   status update occurs; the test is purely about *which* messages get past the
   filter.

**Validates: Requirements 7.2**
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.email_processor import Email_Processor
from jobtool.core.models import ApplicationRecord, Config, SearchPrefs, Secrets, Status

# ---------------------------------------------------------------------------
# Shared config / secrets factory.
# ---------------------------------------------------------------------------

# The configured recruiter-domain set used across the whole module. All lower
# case and normalized the way Config.recruiter_domains would be supplied.
RECRUITER_DOMAINS: list[str] = ["naukri.com", "linkedin.com", "myworkday.com", "taleo.net"]


def _make_processor(
    *, tracker, imap_factory=None
) -> Email_Processor:
    """Build an Email_Processor over the shared recruiter-domain config.

    ``tracker`` and ``imap_factory`` are injected so no filesystem or network is
    touched. ``phrase_patterns`` is left empty on purpose: with no phrases, no
    message ever classifies, so ``process`` never attempts a status update --
    isolating the test to the recruiter-domain filter.
    """
    config = Config(
        platforms=["naukri", "linkedin"],
        search_preferences=SearchPrefs(),
        daily_caps={"naukri": 10, "linkedin": 10},
        recruiter_domains=list(RECRUITER_DOMAINS),
        phrase_patterns={},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.test",
        imap_port=993,
    )
    secrets = Secrets(email_user="person@example.com", email_password="pw")
    return Email_Processor(
        config,
        secrets,
        tracker=tracker,
        imap_factory=imap_factory,
    )


# ===========================================================================
# Part 1: the pure predicate _is_recruiter_domain.
# ===========================================================================

# Labels used to assemble domains: lowercase ascii letters, non-empty, no dots.
_LABEL = st.text(
    alphabet=st.characters(min_codepoint=ord("a"), max_codepoint=ord("z")),
    min_size=1,
    max_size=8,
)


@pytest.fixture(scope="module")
def predicate_processor():
    """An Email_Processor whose Tracker/IMAP are never used (predicate-only)."""

    class _UnusedTracker:
        def read_all(self):  # pragma: no cover - never called in predicate tests
            return []

    return _make_processor(tracker=_UnusedTracker())


@settings(max_examples=150, deadline=None)
@given(configured=st.sampled_from(RECRUITER_DOMAINS))
def test_exact_recruiter_domain_accepted(predicate_processor, configured):
    """A sender domain equal to a configured recruiter domain is accepted.

    Feature: job-application-automation, Property 12: Email filtering
    Validates: Requirements 7.2
    """
    assert predicate_processor._is_recruiter_domain(configured) is True
    # Case-insensitivity: the predicate lowercases before comparing.
    assert predicate_processor._is_recruiter_domain(configured.upper()) is True


@settings(max_examples=200, deadline=None)
@given(
    configured=st.sampled_from(RECRUITER_DOMAINS),
    subdomain_labels=st.lists(_LABEL, min_size=1, max_size=3),
)
def test_subdomain_of_recruiter_domain_accepted(
    predicate_processor, configured, subdomain_labels
):
    """Any subdomain of a configured recruiter domain is accepted.

    e.g. ``jobs.naukri.com`` and ``a.b.linkedin.com`` match. The predicate's
    rule is ``domain.endswith("." + configured)``.

    Feature: job-application-automation, Property 12: Email filtering
    Validates: Requirements 7.2
    """
    domain = ".".join(subdomain_labels) + "." + configured
    assert predicate_processor._is_recruiter_domain(domain) is True


@settings(max_examples=200, deadline=None)
@given(labels=st.lists(_LABEL, min_size=1, max_size=3), tld=st.sampled_from(["com", "net", "io", "org"]))
def test_non_recruiter_domain_rejected(predicate_processor, labels, tld):
    """A domain that is neither a configured domain nor a subdomain is rejected.

    This also covers the "sibling" trap: ``evilnaukri.com`` ends with
    ``naukri.com`` as a *substring* but not as a dot-delimited suffix, so it must
    be rejected -- the predicate requires a leading dot for the subdomain case.

    Feature: job-application-automation, Property 12: Email filtering
    Validates: Requirements 7.2
    """
    domain = ".".join(labels) + "." + tld
    # Keep only domains that are genuinely NOT recruiter domains: not equal to a
    # configured domain and not a true dot-suffixed subdomain of one.
    is_true_recruiter = any(
        domain == c or domain.endswith("." + c) for c in RECRUITER_DOMAINS
    )
    if is_true_recruiter:
        # Rare collision with a generated label like "naukri" + ".com"; the
        # predicate should (correctly) accept these, so skip -- they are covered
        # by the exact/subdomain tests above.
        return
    assert predicate_processor._is_recruiter_domain(domain) is False


@settings(max_examples=50, deadline=None)
@given(configured=st.sampled_from(RECRUITER_DOMAINS))
def test_substring_sibling_domain_rejected(predicate_processor, configured):
    """A domain that merely *contains* a recruiter domain is rejected.

    ``evilnaukri.com`` / ``xnaukri.com`` share a suffix with ``naukri.com`` but
    are not subdomains (no dot boundary), so they must not pass the filter.

    Feature: job-application-automation, Property 12: Email filtering
    Validates: Requirements 7.2
    """
    sibling = "evil" + configured
    assert predicate_processor._is_recruiter_domain(sibling) is False


def test_empty_domain_rejected(predicate_processor):
    """An empty/blank sender domain is never a recruiter domain."""
    assert predicate_processor._is_recruiter_domain("") is False


# ===========================================================================
# Part 2: process() with a fake IMAP connection.
# ===========================================================================


@dataclass
class _FakeImap:
    """A minimal in-memory IMAP that serves generated RFC822 messages.

    ``messages`` maps UID -> raw RFC822 bytes. SEARCH("UNSEEN") returns every
    UID; FETCH returns the stored bytes in the ``(header, body)`` tuple shape
    the processor's ``_extract_rfc822`` understands. STORE records which UIDs
    were marked ``\\Seen`` -- that recorded set is the test's observation of
    which messages were *evaluated*.
    """

    messages: dict[str, bytes]
    marked_seen: list[str] = field(default_factory=list)
    closed: bool = False
    logged_out: bool = False

    def login(self, user, password):
        return ("OK", [b"ok"])

    def select(self, mailbox="INBOX", readonly=False):
        return ("OK", [b"1"])

    def search(self, charset, *criteria):
        uids = " ".join(self.messages).encode("ascii")
        return ("OK", [uids])

    def fetch(self, message_set, message_parts):
        raw = self.messages.get(message_set)
        if raw is None:
            return ("NO", [None])
        return ("OK", [(f"{message_set} (RFC822)".encode("ascii"), raw)])

    def store(self, message_set, command, flags):
        if command == "+FLAGS" and "\\Seen" in flags:
            self.marked_seen.append(message_set)
        return ("OK", [b"stored"])

    def close(self):
        self.closed = True
        return ("OK", [b"closed"])

    def logout(self):
        self.logged_out = True
        return ("OK", [b"bye"])


@dataclass
class _FakeTracker:
    """A Tracker stand-in holding a fixed record list and recording updates.

    ``read_all`` returns the (empty, by default) record list; ``update_status``
    records any call. With an empty list no classification can resolve a match,
    so ``update_status`` must never be called in these filter-only tests.
    """

    records: list[ApplicationRecord] = field(default_factory=list)
    updates: list[tuple[ApplicationRecord, Status]] = field(default_factory=list)

    def read_all(self):
        return list(self.records)

    def update_status(self, record, new_status):  # pragma: no cover - never hit
        self.updates.append((record, new_status))


def _build_rfc822(sender_domain: str, subject: str, body: str) -> bytes:
    """Assemble a tiny but valid RFC822 message from a sender domain."""
    headers = (
        f"From: Recruiter <recruiter@{sender_domain}>\r\n"
        f"To: person@example.com\r\n"
        f"Subject: {subject}\r\n"
        f"\r\n"
    )
    return (headers + body).encode("utf-8")


# A domain that is definitively NOT in or under any recruiter domain.
_NON_RECRUITER = st.sampled_from(
    [
        "example.com",
        "gmail.com",
        "evilnaukri.com",  # substring-but-not-subdomain trap
        "linkedin.com.attacker.net",  # recruiter domain as a non-suffix label
        "random.org",
        "notaleo.net",  # substring trap for taleo.net
    ]
)

# A recruiter domain: either an exact configured domain or a subdomain of one.
_RECRUITER = st.one_of(
    st.sampled_from(RECRUITER_DOMAINS),
    st.builds(
        lambda label, base: f"{label}.{base}",
        _LABEL,
        st.sampled_from(RECRUITER_DOMAINS),
    ),
)


@pytest.mark.property
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    recruiter_domains=st.lists(_RECRUITER, min_size=0, max_size=5),
    other_domains=st.lists(_NON_RECRUITER, min_size=0, max_size=5),
    ordering=st.randoms(use_true_random=False),
)
def test_process_evaluates_only_recruiter_domain_messages(
    recruiter_domains, other_domains, ordering
):
    """process() marks \\Seen exactly the recruiter-domain messages and no others.

    A mix of UNSEEN messages from recruiter and non-recruiter domains is served
    by a fake IMAP. Only recruiter-domain messages pass the filter and get
    evaluated (observed as being marked ``\\Seen``); non-recruiter messages are
    ignored entirely. With an empty Tracker, no status update ever happens.

    Feature: job-application-automation, Property 12: Email filtering
    Validates: Requirements 7.2
    """
    # Assign stable UIDs and remember, per UID, whether it is a recruiter message.
    messages: dict[str, bytes] = {}
    expected_recruiter_uids: set[str] = set()

    uid = 1
    combined = [("recruiter", d) for d in recruiter_domains] + [
        ("other", d) for d in other_domains
    ]
    ordering.shuffle(combined)

    for kind, domain in combined:
        key = str(uid)
        messages[key] = _build_rfc822(
            domain, subject=f"Update {uid}", body=f"body for {domain}"
        )
        if kind == "recruiter":
            expected_recruiter_uids.add(key)
        uid += 1

    fake_imap = _FakeImap(messages=messages)
    fake_tracker = _FakeTracker(records=[])

    processor = _make_processor(
        tracker=fake_tracker, imap_factory=lambda: fake_imap
    )

    events = processor.process()

    # Only recruiter-domain messages are evaluated -> only they are marked read.
    assert set(fake_imap.marked_seen) == expected_recruiter_uids
    # Each evaluated message is marked read exactly once (no duplicates).
    assert len(fake_imap.marked_seen) == len(expected_recruiter_uids)
    # Empty tracker + empty phrase set => no updates and no high-priority events.
    assert fake_tracker.updates == []
    assert events == []
    # The connection is always torn down.
    assert fake_imap.closed is True
    assert fake_imap.logged_out is True


def test_process_with_no_messages_marks_nothing():
    """An empty inbox evaluates nothing and still tears the connection down."""
    fake_imap = _FakeImap(messages={})
    fake_tracker = _FakeTracker(records=[])
    processor = _make_processor(tracker=fake_tracker, imap_factory=lambda: fake_imap)

    events = processor.process()

    assert fake_imap.marked_seen == []
    assert events == []
    assert fake_imap.closed is True
    assert fake_imap.logged_out is True
