"""Unit tests for core data models, enums, and the status/phrase maps.

Covers the Status enum completeness and the phrase->status map coverage.

Traceability:
    - Requirement 6.3: lifecycle statuses APPLIED, SKIPPED_DUPLICATE, FAILED_PARSING.
    - Requirement 6.4: email-driven statuses VIEWED, SHORTLISTED, INTERVIEW, ASSESSMENT.
"""

from __future__ import annotations

from jobtool.core.models import HIGH_PRIORITY, PHRASE_STATUS_MAP, Status

# The complete, required set of Status members (Req 6.3 + 6.4, plus NOT_COMPLETED).
REQUIRED_STATUS_VALUES = {
    "APPLIED",
    "SKIPPED_DUPLICATE",
    "FAILED_PARSING",
    "NOT_COMPLETED",
    "MANUAL_APPLY",
    "SKIPPED_NOT_FIT",
    "VIEWED",
    "SHORTLISTED",
    "INTERVIEW",
    "ASSESSMENT",
}

# The four email phrase categories that must each map to a valid Status.
PHRASE_CATEGORIES = {"VIEWED", "SHORTLISTED", "INTERVIEW", "ASSESSMENT"}


def test_status_enum_contains_exactly_required_values() -> None:
    """Status contains every required value and nothing extra (Req 6.3, 6.4)."""
    actual = {member.value for member in Status}
    assert actual == REQUIRED_STATUS_VALUES

    # Each member's value equals its name (string-valued enum invariant).
    for member in Status:
        assert member.value == member.name


def test_phrase_status_map_covers_every_phrase_category() -> None:
    """Each phrase category maps to a valid Status member (Req 6.4)."""
    assert set(PHRASE_STATUS_MAP.keys()) == PHRASE_CATEGORIES

    for category in PHRASE_CATEGORIES:
        mapped = PHRASE_STATUS_MAP[category]
        assert isinstance(mapped, Status)
        assert mapped in Status

    # The map resolves each category to its same-named status.
    assert PHRASE_STATUS_MAP["VIEWED"] is Status.VIEWED
    assert PHRASE_STATUS_MAP["SHORTLISTED"] is Status.SHORTLISTED
    assert PHRASE_STATUS_MAP["INTERVIEW"] is Status.INTERVIEW
    assert PHRASE_STATUS_MAP["ASSESSMENT"] is Status.ASSESSMENT


def test_high_priority_set_is_interview_and_assessment() -> None:
    """HIGH_PRIORITY is exactly the INTERVIEW and ASSESSMENT statuses (Req 10.3)."""
    assert set(HIGH_PRIORITY) == {Status.INTERVIEW, Status.ASSESSMENT}
