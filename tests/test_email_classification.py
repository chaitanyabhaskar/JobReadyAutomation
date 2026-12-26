"""Property test for closed phrase classification (Email_Processor._classify).

Feature: job-application-automation, Property 13: Phrase classification is closed

*For any* message, the Email_Processor's classifier returns either one of the
configured phrase categories or no category, and never a category outside the
configured set.

The target is the pure helper
:meth:`jobtool.core.email_processor.Email_Processor._classify`, which does
case-insensitive substring matching of ``subject + body`` against the configured
``phrase_patterns`` (restricted to the closed set of ``PHRASE_STATUS_MAP`` keys:
VIEWED / SHORTLISTED / INTERVIEW / ASSESSMENT). When several categories match in
one message, the strongest signal wins:
``ASSESSMENT > INTERVIEW > SHORTLISTED > VIEWED``.

A Hypothesis strategy builds subject/body text that embeds zero or more
configured phrases (case-insensitively, surrounded by arbitrary noise) and
records which categories were planted. The test asserts, per generated case:

1. the result is in ``{None} ∪ set(PHRASE_STATUS_MAP keys)`` -- never a category
   outside the configured closed set (the core closed-set property),
2. when at least one configured phrase was planted, the result is the
   highest-priority planted category (priority ordering on multi-match), and
3. when no configured phrase was planted, the result is ``None``.

The classifier is pure (no IMAP, no filesystem), so the Email_Processor is built
with injected fakes for the Tracker and IMAP factory and never touches the
network or disk.

**Validates: Requirements 7.3**
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jobtool.core.email_processor import Email_Processor
from jobtool.core.models import PHRASE_STATUS_MAP, Config, Secrets, SearchPrefs

# ---------------------------------------------------------------------------
# Configured phrase set (a closed set keyed by PHRASE_STATUS_MAP categories).
# Each category carries a few distinct, multi-word phrases so a planted phrase
# cannot accidentally be a substring of noise, and so the categories are
# mutually distinguishable.
# ---------------------------------------------------------------------------

_PHRASE_PATTERNS: dict[str, list[str]] = {
    "VIEWED": ["your profile was viewed", "recruiter viewed your application"],
    "SHORTLISTED": ["you have been shortlisted", "shortlisted for the role"],
    "INTERVIEW": ["invitation to interview", "schedule your interview"],
    "ASSESSMENT": ["complete the online assessment", "coding assessment link"],
}

# Priority order documented by the classifier (strongest first).
_PRIORITY: tuple[str, ...] = ("ASSESSMENT", "INTERVIEW", "SHORTLISTED", "VIEWED")

# Sanity: the configured categories are exactly the closed set the classifier
# may ever return, and the priority order covers all of them.
assert set(_PHRASE_PATTERNS) == set(PHRASE_STATUS_MAP)
assert set(_PRIORITY) == set(PHRASE_STATUS_MAP)


def _make_processor() -> Email_Processor:
    """Build an Email_Processor with the configured phrase set and injected fakes.

    The Tracker and IMAP factory are injected so no filesystem or network access
    happens; ``_classify`` is pure and uses only ``phrase_patterns``.
    """
    config = Config(
        platforms=["linkedin", "naukri"],
        search_preferences=SearchPrefs(),
        daily_caps={},
        recruiter_domains=["linkedin.com", "naukri.com"],
        phrase_patterns={k: list(v) for k, v in _PHRASE_PATTERNS.items()},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.com",
        imap_port=993,
    )
    secrets = Secrets(email_user="user@example.com", email_password="pw")

    class _FakeTracker:
        def read_all(self):  # pragma: no cover - never called by _classify
            return []

    def _never_connect():  # pragma: no cover - never called by _classify
        raise AssertionError("IMAP factory must not be used in a _classify test")

    return Email_Processor(
        config,
        secrets,
        tracker=_FakeTracker(),  # type: ignore[arg-type]
        imap_factory=_never_connect,
        mailbox="INBOX",
    )


_PROCESSOR = _make_processor()


# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# Arbitrary "noise" text that must not itself contain any configured phrase.
# Restricting the alphabet to short words keeps generated noise from colliding
# with the multi-word configured phrases.
_noise = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz ,.!?\n", min_size=0, max_size=40
)

# Which categories to plant (a subset of the closed set, possibly empty).
_planted_categories = st.lists(
    st.sampled_from(sorted(PHRASE_STATUS_MAP)), min_size=0, max_size=4, unique=True
)


def _casefold_variant(text: str, seed: int) -> str:
    """Return ``text`` with a seed-driven mix of upper/lower casing.

    Exercises the classifier's case-insensitive matching: a planted phrase is
    injected in varied casing and must still be recognized.
    """
    out = []
    for i, ch in enumerate(text):
        out.append(ch.upper() if (seed >> (i % 8)) & 1 else ch.lower())
    return "".join(out)


@st.composite
def _message(draw):
    """Build (subject, body, planted) with zero+ configured phrases embedded.

    Returns the subject and body text plus the set of categories whose phrases
    were planted. Phrases are inserted in varied casing, surrounded by noise, and
    split arbitrarily across the subject and body.
    """
    categories = draw(_planted_categories)
    planted: set[str] = set()
    segments: list[tuple[str, str]] = []  # (where, text): where in {"s", "b"}

    for category in categories:
        phrase = draw(st.sampled_from(_PHRASE_PATTERNS[category]))
        seed = draw(st.integers(min_value=0, max_value=255))
        where = draw(st.sampled_from(["s", "b"]))
        segments.append((where, _casefold_variant(phrase, seed)))
        planted.add(category)

    subject_bits: list[str] = [draw(_noise)]
    body_bits: list[str] = [draw(_noise)]
    for where, text in segments:
        pre = draw(_noise)
        post = draw(_noise)
        chunk = f"{pre} {text} {post}"
        if where == "s":
            subject_bits.append(chunk)
        else:
            body_bits.append(chunk)
        # Trailing noise between planted phrases.
        (subject_bits if where == "s" else body_bits).append(draw(_noise))

    subject = " ".join(subject_bits)
    body = " ".join(body_bits)

    # Guard: generated noise must not have accidentally introduced a configured
    # phrase. If it did (astronomically unlikely with multi-word phrases), fold
    # that category into the planted set so the expectation stays correct.
    haystack = f"{subject}\n{body}".lower()
    for category, phrases in _PHRASE_PATTERNS.items():
        if any(p in haystack for p in phrases):
            planted.add(category)

    return subject, body, planted


def _expected(planted: set[str]) -> str | None:
    """The category the classifier must return given the planted set."""
    for category in _PRIORITY:
        if category in planted:
            return category
    return None


# ---------------------------------------------------------------------------
# Property test.
# ---------------------------------------------------------------------------

_ALLOWED = {None} | set(PHRASE_STATUS_MAP)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(case=_message())
def test_classification_is_closed(case):
    """_classify returns a configured category or None, honoring priority.

    Feature: job-application-automation, Property 13: Phrase classification is closed
    Validates: Requirements 7.3
    """
    subject, body, planted = case

    result = _PROCESSOR._classify(subject, body)

    # (1) Closed set: never a category outside the configured phrase categories.
    assert result in _ALLOWED, (
        f"classifier returned {result!r} outside the closed set {_ALLOWED!r}"
    )

    expected = _expected(planted)

    if planted:
        # (2) A planted phrase -> the highest-priority planted category wins.
        assert result == expected, (
            f"planted {sorted(planted)!r} expected {expected!r}, got {result!r}"
        )
        assert result is not None
    else:
        # (3) No configured phrase planted -> no classification.
        assert result is None, f"expected None for no planted phrase, got {result!r}"
