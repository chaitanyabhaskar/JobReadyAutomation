"""Property test for Email_Processor match resolution (the 0/1/many rule).

Feature: job-application-automation, Property 14: Email match resolution

This test exercises how :class:`~jobtool.core.email_processor.Email_Processor`
resolves a phrase-matched recruiter message to a tracked Application_Record by
**Company AND Platform** and applies the 0/1/many rule when driving the Tracker:

- **0 candidates** -> no record is updated (``Tracker.update_status`` is never
  called) and the outcome is logged as *unmatched* (Req 7.6).
- **exactly 1 candidate** -> that one record is updated to the phrase's status
  (Req 7.5).
- **>=2 candidates** -> the most-recent-by-timestamp candidate is updated, the
  other candidates are left unchanged, and the outcome is logged as *ambiguous*
  (Req 7.7).

Two layers are checked:

1. The pure helper :meth:`Email_Processor._match` directly -- it returns exactly
   the records whose Company AND Platform match (case-insensitive, trimmed), and
   returns ``[]`` when either Company or Platform is ``None``/blank (Req 7.4).

2. The end-to-end resolution in :meth:`Email_Processor._evaluate`, driven by a
   constructed classified recruiter message, a fake IMAP connection (only
   ``store`` is exercised, to mark the message read), and a stub Tracker that
   captures every ``update_status`` call as ``(record, new_status)``. The chosen
   target and the status it is updated to are asserted against the 0/1/many rule
   and ``PHRASE_STATUS_MAP[category]`` (Req 6.6, 7.5-7.7).

Test design notes
------------------
- Company and Platform tokens are drawn from fixed, mutually non-substring pools
  so that message-text resolution is unambiguous: the message text contains only
  the *target* company's token (and the target platform lives in the sender
  domain), so ``_referenced_company_platform`` resolves to exactly the intended
  Company + Platform regardless of what distractor records exist.
- Candidate records all share the target Company + Platform but carry distinct,
  strictly-ordered timestamps, so "most-recent-by-timestamp" is well-defined.
- Distractor records deliberately differ in Company and/or Platform so they must
  never be selected.

**Validates: Requirements 6.6, 7.4, 7.5, 7.6, 7.7**
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

# Make ``src/`` importable (mirrors tests/conftest.py; harmless if already set).
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from jobtool.core.email_processor import (  # noqa: E402
    Email_Processor,
    _InboundMessage,
)
from jobtool.core.models import (  # noqa: E402
    PHRASE_STATUS_MAP,
    ApplicationRecord,
    Config,
    Secrets,
    SearchPrefs,
    Status,
)

pytestmark = pytest.mark.property


# ---------------------------------------------------------------------------
# Fixed token pools.
#
# Company tokens and platform tokens are chosen so no token is a substring of
# another. That keeps text-based resolution (longest-company-name wins, platform
# substring in sender domain) unambiguous: only the target company's token is
# placed in the message text, so exactly one Company resolves.
# ---------------------------------------------------------------------------

_COMPANIES = ("Acme", "Globex", "Initech", "Umbrella", "Hooli", "Pied", "Vandelay")

# Platform tokens are the recruiter platforms the processor knows about. Each is
# used both as the configured platform name and as the sender-domain host.
_PLATFORMS = ("naukri", "linkedin", "workday", "taleo")

# The phrase categories form the closed classification set (Req 7.3).
_CATEGORIES = tuple(PHRASE_STATUS_MAP.keys())

# One distinctive phrase per category, lowercased as the processor stores them.
_PHRASES: dict[str, str] = {
    "VIEWED": "your application was viewed",
    "SHORTLISTED": "you have been shortlisted",
    "INTERVIEW": "invitation to interview",
    "ASSESSMENT": "online assessment",
}


def _make_processor() -> Email_Processor:
    """Build an Email_Processor with a known config and a stub Tracker.

    The Tracker is a stub that records every ``update_status(record, status)``
    call so the test can assert which record (if any) was updated and to what
    status. ``read_all`` is unused by the paths under test but provided for
    completeness. The IMAP factory is never invoked here (we call ``_evaluate``
    directly), so a trivial factory is supplied.
    """
    config = Config(
        platforms=list(_PLATFORMS),
        search_preferences=SearchPrefs(),
        daily_caps={p: 10 for p in _PLATFORMS},
        recruiter_domains=[f"{p}.com" for p in _PLATFORMS],
        phrase_patterns={cat: [phrase] for cat, phrase in _PHRASES.items()},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.com",
        imap_port=993,
    )
    secrets = Secrets(email_user="u@example.com", email_password="pw")

    processor = Email_Processor(
        config,
        secrets,
        tracker=_StubTracker(),
        imap_factory=lambda: _FakeImap(),
        layout=_StubLayout(),
    )
    return processor


class _StubTracker:
    """Captures ``update_status`` calls without touching disk."""

    def __init__(self) -> None:
        self.calls: list[tuple[ApplicationRecord, Status]] = []

    def read_all(self) -> list[ApplicationRecord]:  # pragma: no cover - unused here
        return []

    def update_status(self, match: ApplicationRecord, new_status: Status) -> None:
        self.calls.append((match, new_status))


class _FakeImap:
    """Minimal fake IMAP connection: only ``store`` is used by ``_evaluate``."""

    def __init__(self) -> None:
        self.stored: list[tuple[str, str, str]] = []

    def store(self, message_set: str, command: str, flags: str) -> object:
        self.stored.append((message_set, command, flags))
        return ("OK", [b""])


class _StubLayout:
    """A layout whose unmatched-email log points at an ignored temp path.

    ``_evaluate`` only touches the log on the 0-match and >=2-match branches; we
    direct that write to a throwaway file in the system temp dir so the property
    body never depends on a real app layout.
    """

    @property
    def unmatched_email_log(self) -> Path:
        import tempfile

        return Path(tempfile.gettempdir()) / "jobtool-test-unmatched-email.log"


def _record(
    company: str,
    platform: str,
    *,
    timestamp: str,
    status: Status = Status.APPLIED,
    unique_job_id: str = "",
) -> ApplicationRecord:
    """Build an Application_Record with the fields matching keys on."""
    return ApplicationRecord(
        job_title="Engineer",
        company=company,
        platform=platform,
        unique_job_id=unique_job_id or f"{company}-{platform}-{timestamp}",
        timestamp=timestamp,
        status=status,
        resume_reference="r.docx",
        resume_fallback=False,
    )


def _message_for(company: str, platform: str, category: str) -> _InboundMessage:
    """A classified recruiter message that references ``company`` + ``platform``.

    The subject carries the category phrase (so ``_classify`` returns
    ``category``); the body carries the company token (so ``_referenced_company``
    resolves to it); and the sender domain carries the platform token (so
    ``_referenced_platform`` resolves to it).
    """
    subject = _PHRASES[category]
    body = f"Regarding your application to {company}."
    sender_domain = f"jobs.{platform}.com"
    text = f"{subject}\n{body}".lower()
    return _InboundMessage(
        uid="42",
        sender_domain=sender_domain,
        subject=subject,
        body=body,
        text=text,
    )


# ---------------------------------------------------------------------------
# Timestamp helper: distinct, strictly ISO-ordered strings.
# ---------------------------------------------------------------------------


def _timestamps(n: int) -> list[str]:
    """Return ``n`` distinct ISO-8601 timestamps in strictly increasing order."""
    # Minutes 00..59, hours 00..23 give ample distinct ordered values; n is small.
    return [f"2024-01-01T{i // 60:02d}:{i % 60:02d}:00+00:00" for i in range(n)]


# ---------------------------------------------------------------------------
# Part 1 -- _match purity.
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    want_company=st.sampled_from(_COMPANIES),
    want_platform=st.sampled_from(_PLATFORMS),
    records=st.lists(
        st.builds(
            _record,
            company=st.sampled_from(_COMPANIES),
            platform=st.sampled_from(_PLATFORMS),
            timestamp=st.just("2024-01-01T00:00:00+00:00"),
        ),
        max_size=12,
    ),
    pad_company=st.sampled_from(["", "  ", "\t"]),
    pad_platform=st.sampled_from(["", "  ", "\t"]),
    upper_company=st.booleans(),
    upper_platform=st.booleans(),
)
def test_match_returns_exactly_company_and_platform_matches(
    want_company,
    want_platform,
    records,
    pad_company,
    pad_platform,
    upper_company,
    upper_platform,
):
    """``_match`` returns exactly the records whose Company AND Platform match.

    Matching is case-insensitive and whitespace-trimmed, so padding/casing the
    query does not change the result set. (Req 7.4)
    """
    proc = _make_processor()

    query_company = pad_company + (
        want_company.upper() if upper_company else want_company
    )
    query_platform = pad_platform + (
        want_platform.upper() if upper_platform else want_platform
    )

    result = proc._match(query_company, query_platform, records)

    expected = [
        r
        for r in records
        if r.company.strip().lower() == want_company.strip().lower()
        and r.platform.strip().lower() == want_platform.strip().lower()
    ]
    # Same records, same order, nothing extra.
    assert result == expected
    assert all(r in records for r in result)
    for r in result:
        assert r.company.strip().lower() == want_company.lower()
        assert r.platform.strip().lower() == want_platform.lower()


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    company=st.one_of(st.none(), st.sampled_from(["", "   ", "\t"])),
    platform=st.sampled_from(_PLATFORMS),
    records=st.lists(
        st.builds(
            _record,
            company=st.sampled_from(_COMPANIES),
            platform=st.sampled_from(_PLATFORMS),
            timestamp=st.just("2024-01-01T00:00:00+00:00"),
        ),
        min_size=1,
        max_size=8,
    ),
)
def test_match_blank_or_none_company_matches_nothing(company, platform, records):
    """When Company is ``None``/blank, ``_match`` resolves no record (Req 7.4)."""
    proc = _make_processor()
    assert proc._match(company, platform, records) == []
    # Symmetrically, a blank/None platform also resolves nothing.
    assert proc._match(records[0].company, None, records) == []
    assert proc._match(records[0].company, "   ", records) == []


# ---------------------------------------------------------------------------
# Part 2 -- the 0/1/many rule through _evaluate.
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    data=st.data(),
    target_company=st.sampled_from(_COMPANIES),
    target_platform=st.sampled_from(_PLATFORMS),
    category=st.sampled_from(_CATEGORIES),
    n_candidates=st.integers(min_value=0, max_value=5),
    n_distractors=st.integers(min_value=0, max_value=5),
)
def test_evaluate_applies_zero_one_many_rule(
    data,
    target_company,
    target_platform,
    category,
    n_candidates,
    n_distractors,
):
    """``_evaluate`` resolves and updates per the 0/1/many rule (Req 6.6, 7.5-7.7).

    - 0 candidates -> no ``update_status`` call.
    - 1 candidate  -> that record updated to ``PHRASE_STATUS_MAP[category]``.
    - >=2          -> the most-recent-by-timestamp candidate is updated; the
      other candidates are left untouched.
    """
    proc = _make_processor()
    tracker: _StubTracker = proc._tracker  # type: ignore[assignment]
    imap = _FakeImap()

    # Distinct, strictly increasing timestamps so most-recent is well defined.
    stamps = _timestamps(n_candidates)

    # Candidates all share the target Company + Platform.
    candidates = [
        _record(
            target_company,
            target_platform,
            timestamp=stamps[i],
            unique_job_id=f"cand-{i}",
        )
        for i in range(n_candidates)
    ]

    # Distractors differ in Company and/or Platform so they must never match. We
    # pick companies/platforms that are not the target pair; to keep text
    # resolution unambiguous we only ever place the *target* company token in the
    # message, so distractor company tokens appearing in records is harmless.
    distractors: list[ApplicationRecord] = []
    for j in range(n_distractors):
        dc = data.draw(st.sampled_from(_COMPANIES))
        dp = data.draw(st.sampled_from(_PLATFORMS))
        # Ensure the pair differs from the target pair.
        if dc == target_company and dp == target_platform:
            dp = next(p for p in _PLATFORMS if p != target_platform)
        distractors.append(
            _record(dc, dp, timestamp=f"2024-06-0{j % 9 + 1}T00:00:00+00:00",
                    unique_job_id=f"dist-{j}")
        )

    # Interleave candidates and distractors into a single record list.
    records = distractors[: n_distractors // 2] + candidates + distractors[n_distractors // 2 :]

    message = _message_for(target_company, target_platform, category)
    expected_status = PHRASE_STATUS_MAP[category]

    event = proc._evaluate(imap, message, records)

    # The message is always marked read exactly once (Req 7.8), independent of
    # the match outcome -- a precondition for the resolution branches to run.
    assert imap.stored == [("42", "+FLAGS", "\\Seen")]

    if n_candidates == 0:
        # 0 -> nothing updated (Req 7.6).
        assert tracker.calls == []
    else:
        # 1 or many -> exactly one update, to the phrase's status.
        assert len(tracker.calls) == 1
        updated_record, updated_status = tracker.calls[0]
        assert updated_status == expected_status

        if n_candidates == 1:
            # The single candidate is the one updated (Req 7.5).
            assert updated_record is candidates[0]
        else:
            # The most-recent-by-timestamp candidate wins (Req 7.7); because the
            # stamps are strictly increasing, that is the last candidate.
            expected_target = max(candidates, key=lambda r: r.timestamp)
            assert updated_record is expected_target
            assert updated_record is candidates[-1]

        # No candidate other than the chosen target was handed to update_status.
        assert all(
            rec is updated_record
            for rec, _ in tracker.calls
        )
        # Other candidates keep their original (pre-update) status untouched by
        # the Tracker. The in-memory snapshot mutates only the chosen target.
        for cand in candidates:
            if cand is not updated_record:
                assert cand.status == Status.APPLIED

    # When the resolved status is high-priority, an event is returned carrying
    # that status; otherwise None. This ties the returned event to the same rule.
    if n_candidates >= 1 and expected_status in (Status.INTERVIEW, Status.ASSESSMENT):
        assert event is not None
        assert event.status == expected_status
    else:
        assert event is None
