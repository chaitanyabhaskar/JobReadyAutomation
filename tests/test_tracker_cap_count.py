"""Property test for same-day Daily_Cap counting in the Tracker.

Feature: job-application-automation, Property 9: Daily cap counts all same-day APPLIED

This test exercises the *counting* half of Property 9 (the blocking half lives in
the Scraper_Engine and is verified by task 11.3). The property under test is
:meth:`~jobtool.core.tracker.Tracker.count_applied_today`:

    *For any* set of Application_Records written to the Tracker_CSV,
    ``count_applied_today(platform)`` equals the number of records that
    simultaneously satisfy all three of:

      1. status is :attr:`~jobtool.core.models.Status.APPLIED`,
      2. ``platform`` matches exactly, and
      3. the record's timestamp falls on today's local calendar date,

    regardless of which Run wrote the record. Records that are a different
    platform, a non-APPLIED status, or a different calendar day are ignored, and
    records whose timestamp cannot be parsed are ignored (and never crash the
    count).

Timestamp generation mirrors how the Tracker writes/parses timestamps: ISO-8601
local strings *with offset* produced by ``datetime.now().astimezone()`` for
"today" and ``today +/- N days`` for other days. The Tracker parses these with
:func:`datetime.fromisoformat` and compares ``parsed.date()`` to
``datetime.now().astimezone().date()``.

Midnight-rollover safety: the local date is captured once at the top of each
example (``today``) and reused to build the records *and* the expected counts.
If the real local date rolls over between that capture and the ``count_applied_today``
call, the two "today" values could disagree, so the example re-reads the local
date right before asserting and skips the example on the rare boundary flip
rather than reporting a false failure.

**Validates: Requirements 5.1, 5.3**
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from jobtool.core.models import ApplicationRecord, Status
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout

# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# A small, fixed pool of platforms so collisions (several records per platform)
# are the common case rather than a rare edge.
_PLATFORMS = ("naukri", "linkedin", "workday", "taleo")

# Non-zero day offsets used to place a record on a *different* calendar day.
_OTHER_DAY_OFFSETS = (-30, -7, -2, -1, 1, 2, 7, 30)

# Timestamps that cannot be parsed by datetime.fromisoformat. These must be
# ignored by the count (and must not crash it).
_UNPARSEABLE_TIMESTAMPS = (
    "",
    "   ",
    "not-a-timestamp",
    "2024-13-45T99:99:99",
    "garbage",
    "yesterday",
)


def _today_ts(when: date) -> st.SearchStrategy[str]:
    """ISO-8601 local timestamp (with offset) somewhere on the local date ``when``.

    Mirrors how the Tracker writes timestamps: a timezone-aware local datetime
    rendered via ``.isoformat()``. The time-of-day is varied across the day to
    confirm the count keys on the calendar date, not the time.
    """
    local_tz = datetime.now().astimezone().tzinfo
    return st.times().map(
        lambda t: datetime.combine(when, t, tzinfo=local_tz).isoformat()
    )


def _other_day_ts(today: date) -> st.SearchStrategy[str]:
    """ISO-8601 local timestamp (with offset) on a day that is *not* ``today``."""
    local_tz = datetime.now().astimezone().tzinfo
    return st.builds(
        lambda offset, t: datetime.combine(
            today + timedelta(days=offset), t, tzinfo=local_tz
        ).isoformat(),
        st.sampled_from(_OTHER_DAY_OFFSETS),
        st.times(),
    )


def _record_strategy(today: date) -> st.SearchStrategy[ApplicationRecord]:
    """An Application_Record spanning all the dimensions the count must filter on.

    The timestamp is one of: a time on ``today``, a time on another day, or an
    unparseable string. The status spans the full :class:`Status` enum (so
    non-APPLIED rows exist), and the platform is drawn from the fixed pool.
    """
    timestamp = st.one_of(
        _today_ts(today),
        _other_day_ts(today),
        st.sampled_from(_UNPARSEABLE_TIMESTAMPS),
    )
    return st.builds(
        ApplicationRecord,
        job_title=st.text(max_size=20),
        company=st.text(max_size=20),
        platform=st.sampled_from(_PLATFORMS),
        unique_job_id=st.text(max_size=20),
        timestamp=timestamp,
        status=st.sampled_from(list(Status)),
        resume_reference=st.text(max_size=20),
        resume_fallback=st.booleans(),
    )


def _expected_count(records: list[ApplicationRecord], platform: str, today: date) -> int:
    """Reference count: APPLIED + platform match + parseable timestamp on ``today``."""
    total = 0
    for record in records:
        if record.status is not Status.APPLIED or record.platform != platform:
            continue
        try:
            parsed = datetime.fromisoformat(record.timestamp)
        except (ValueError, TypeError):
            continue
        if parsed.date() == today:
            total += 1
    return total


@pytest.mark.property
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(data=st.data())
def test_count_applied_today_counts_same_day_applied(tmp_path_factory, data):
    """count_applied_today == #(APPLIED & platform & today) across all Runs.

    Feature: job-application-automation, Property 9: Daily cap counts all same-day APPLIED
    Validates: Requirements 5.1, 5.3
    """
    # Capture the local date once and build every record relative to it, so the
    # record set and the expected counts agree on what "today" means.
    today = datetime.now().astimezone().date()

    records = data.draw(
        st.lists(_record_strategy(today), min_size=0, max_size=25),
        label="records",
    )

    # Isolated temp app root per example so writes never collide across examples.
    app_root = tmp_path_factory.mktemp("tracker_cap")
    tracker = Tracker(layout=Layout(app_root))
    tracker._atomic_write_all(records)

    # Midnight-rollover guard: if the real local date advanced between building
    # the records and querying the tracker, "today" no longer matches and the
    # comparison would be unfair. Skip the (extremely rare) boundary example.
    assume(datetime.now().astimezone().date() == today)

    # Every platform in the pool is checked, including those with zero matches.
    for platform in _PLATFORMS:
        expected = _expected_count(records, platform, today)
        actual = tracker.count_applied_today(platform)
        assert actual == expected, (
            f"count mismatch for platform={platform!r}: "
            f"expected {expected}, got {actual}"
        )

    # A platform that never appears in any record must count zero (and not crash).
    assert tracker.count_applied_today("platform-not-present") == 0
