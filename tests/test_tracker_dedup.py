"""Property test for Tracker duplicate detection.

Feature: job-application-automation, Property 7: Duplicate detection prevents re-application

*For any* tracker state (any set of :class:`~jobtool.core.models.ApplicationRecord`
rows written to the Tracker_CSV), :meth:`Tracker.has_applied` returns ``True`` for a
``job_id`` *if and only if* at least one existing record for that ``unique_job_id`` has
status :attr:`~jobtool.core.models.Status.APPLIED`. Records carrying any other status
(``SKIPPED_DUPLICATE``, ``VIEWED``, ``SHORTLISTED``, ``INTERVIEW``, ``ASSESSMENT``,
``FAILED_PARSING``, ``NOT_COMPLETED``) do not, on their own, make ``has_applied`` true.

This is the Tracker-level guarantee the Scraper_Engine relies on to skip a second
application to the same listing (Req 4.3: before submitting, confirm no existing
Application_Record for that Unique_Job_ID has status APPLIED; Req 4.4: when one does,
skip and record ``SKIPPED_DUPLICATE``).

The property drives the real write/read layer -- records are written through
:meth:`Tracker.write` to an isolated temporary app root (its own ``Layout``) and
``has_applied`` re-reads the CSV from disk, so the test exercises serialization,
on-disk reload, and the dedup predicate together.

What each example checks:

- For *every* ``unique_job_id`` present in the generated state,
  ``has_applied(job_id)`` equals ``any(record.status is APPLIED)`` over the records
  carrying that id -- the exact "if and only if" biconditional.
- A ``unique_job_id`` that is not present at all yields ``has_applied == False``.
- The skip semantic: after an APPLIED record exists for an id, ``has_applied`` is
  ``True`` (so the engine would record ``SKIPPED_DUPLICATE`` for a second attempt).

**Validates: Requirements 4.3, 4.4**
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.models import ApplicationRecord, Status
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout

# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# A small pool of ids keeps collisions frequent, so the generated state usually
# has several records sharing a unique_job_id -- exactly the case that exercises
# the "any APPLIED among records for this id" logic.
_JOB_IDS = ("job-A", "job-B", "job-C", "job-D")

# Plain, non-empty text for the descriptive columns (their values are irrelevant
# to dedup; they just need to be present).
_TEXT = st.text(
    alphabet=st.characters(min_codepoint=97, max_codepoint=122),
    min_size=1,
    max_size=8,
)

# Statuses other than APPLIED -- used to confirm they never, by themselves, make
# has_applied true.
_NON_APPLIED_STATUSES = tuple(s for s in Status if s is not Status.APPLIED)


def _record(job_id: str, status: Status, salt: str) -> ApplicationRecord:
    """Build an ApplicationRecord for ``job_id`` with ``status`` (other fields filler)."""
    return ApplicationRecord(
        job_title=f"title-{salt}",
        company=f"company-{salt}",
        platform="naukri",
        unique_job_id=job_id,
        timestamp="2024-01-01T10:00:00+05:30",
        status=status,
        resume_reference=f"resume-{salt}.docx",
        resume_fallback=False,
    )


_RECORD = st.builds(
    _record,
    job_id=st.sampled_from(_JOB_IDS),
    status=st.sampled_from(list(Status)),
    salt=_TEXT,
)


@pytest.mark.property
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(records=st.lists(_RECORD, min_size=0, max_size=16))
def test_has_applied_iff_an_applied_record_exists(tmp_path_factory, records):
    """has_applied(id) is True iff some record for that id has status APPLIED.

    Feature: job-application-automation, Property 7: Duplicate detection prevents re-application
    Validates: Requirements 4.3, 4.4
    """
    # Isolated temp app root per example so writes never collide across examples.
    app_root = tmp_path_factory.mktemp("tracker_dedup")
    tracker = Tracker(layout=Layout(app_root))

    for record in records:
        tracker.write(record)

    # Biconditional over every id actually present in the tracker state.
    present_ids = {record.unique_job_id for record in records}
    for job_id in present_ids:
        expected = any(
            record.unique_job_id == job_id and record.status is Status.APPLIED
            for record in records
        )
        assert tracker.has_applied(job_id) == expected, (
            f"has_applied({job_id!r}) should be {expected} given the written state"
        )

    # An id that is not present at all is never "applied".
    absent_id = "job-absent-" + "".join(sorted(present_ids))
    assert tracker.has_applied(absent_id) is False


@pytest.mark.property
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    noise=st.lists(_RECORD, min_size=0, max_size=10),
    target_id=st.sampled_from(_JOB_IDS),
    pre_statuses=st.lists(st.sampled_from(_NON_APPLIED_STATUSES), min_size=0, max_size=4),
)
def test_applied_record_makes_subsequent_attempt_a_duplicate(
    tmp_path_factory, noise, target_id, pre_statuses
):
    """Non-APPLIED records don't trigger dedup; a later APPLIED record does.

    Models the engine's flow: non-APPLIED records (e.g. a prior SKIPPED_DUPLICATE
    or email-driven VIEWED) for ``target_id`` leave has_applied False, so a first
    application proceeds. Once an APPLIED record exists, has_applied is True, so a
    second attempt would be skipped and recorded SKIPPED_DUPLICATE (Req 4.4).

    Feature: job-application-automation, Property 7: Duplicate detection prevents re-application
    Validates: Requirements 4.3, 4.4
    """
    app_root = tmp_path_factory.mktemp("tracker_dedup_skip")
    tracker = Tracker(layout=Layout(app_root))

    for record in noise:
        tracker.write(record)
    for index, status in enumerate(pre_statuses):
        tracker.write(_record(target_id, status, f"pre{index}"))

    # Only non-APPLIED records exist for target_id so far: dedup must not fire
    # unless some noise record happened to be an APPLIED for the same id.
    noise_applied = any(
        r.unique_job_id == target_id and r.status is Status.APPLIED for r in noise
    )
    assert tracker.has_applied(target_id) == noise_applied

    # Record the application: now a duplicate is detected regardless of history.
    tracker.write(_record(target_id, Status.APPLIED, "applied"))
    assert tracker.has_applied(target_id) is True
