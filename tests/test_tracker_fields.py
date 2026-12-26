"""Property test for required-field population on written Tracker records.

Feature: job-application-automation, Property 10: Records contain required fields

*For any* sequence of :class:`~jobtool.core.models.ApplicationRecord`s written to
the Tracker_CSV, every written record carries all of the fields the design
mandates -- the required fields from Requirement 6.1 (Job Title, Company,
Platform, Unique_Job_ID, Timestamp, Status) plus the two resume columns
(``resume_reference``, ``resume_fallback``) -- and the CSV is laid out with the
exact fixed header/column order from the design's Tracker_CSV schema.

Concretely, for records written via :meth:`jobtool.core.tracker.Tracker.write`
into an isolated temporary app root (``Layout(tmp_path)``):

- the CSV header row equals the fixed ``HEADER`` order
  (``job_title, company, platform, unique_job_id, timestamp, status,
  resume_reference, resume_fallback``);
- every written row has a (possibly empty) cell for each required column key;
- the status / timestamp / job-identifying fields are populated exactly as
  given, with ``status`` serialized as its enum *value*.

**Validates: Requirements 6.1**
"""

from __future__ import annotations

import csv
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jobtool.core.models import ApplicationRecord, Status
from jobtool.core.tracker import HEADER, Tracker
from jobtool.io.layout import Layout

# The required columns called out by Requirement 6.1 ...
_REQUIRED_6_1 = (
    "job_title",
    "company",
    "platform",
    "unique_job_id",
    "timestamp",
    "status",
)
# ... plus the two resume columns the design's schema adds.
_ALL_REQUIRED = _REQUIRED_6_1 + ("resume_reference", "resume_fallback")


# Free-form text cells (title/company/platform/id/reference). Keep newlines and
# commas and quotes in the alphabet so RFC-4180 quoting is also exercised, but
# strip the CSV line terminator ("\r") which csv normalizes on read.
_text = st.text(max_size=40).map(lambda s: s.replace("\r", ""))

# A timestamp cell. We don't require it to parse here (that's the cap/count
# properties' concern); Property 10 only needs it populated/preserved, so use a
# non-empty text cell to assert it round-trips exactly.
_timestamp = st.text(min_size=1, max_size=40).map(lambda s: s.replace("\r", ""))


@st.composite
def _records(draw) -> ApplicationRecord:
    """Build an ApplicationRecord with populated required fields."""
    return ApplicationRecord(
        job_title=draw(_text),
        company=draw(_text),
        platform=draw(_text),
        unique_job_id=draw(_text),
        timestamp=draw(_timestamp),
        status=draw(st.sampled_from(list(Status))),
        resume_reference=draw(_text),
        resume_fallback=draw(st.booleans()),
    )


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(records=st.lists(_records(), min_size=1, max_size=12))
def test_written_records_contain_required_fields(records):
    """Written records carry every required field, in the fixed header order.

    Feature: job-application-automation, Property 10: Records contain required fields
    Validates: Requirements 6.1
    """
    # An isolated app root per generated example (a function-scoped tmp_path
    # fixture is not reset between Hypothesis inputs, so manage one directly).
    with tempfile.TemporaryDirectory() as app_root:
        tracker = Tracker(Layout(Path(app_root)))
        for record in records:
            tracker.write(record)

        # Read the raw CSV: header first, then every data row.
        with tracker.path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader)
            raw_rows = list(reader)

        # Re-read as dicts to assert field presence / population per row.
        with tracker.path.open("r", encoding="utf-8", newline="") as fh:
            dict_rows = list(csv.DictReader(fh))

        # 1. The header is exactly the design-mandated column order.
        assert tuple(header) == HEADER, (
            f"CSV header {tuple(header)!r} does not match mandated order {HEADER!r}"
        )
        # Sanity: HEADER itself contains all required columns.
        assert set(_ALL_REQUIRED) == set(HEADER)

        # 2. Every record was written as exactly one row.
        assert len(raw_rows) == len(records), (
            f"expected {len(records)} rows written, found {len(raw_rows)}"
        )

        for row, expected in zip(dict_rows, records):
            # 3. All required field keys exist for every written row.
            for column in _ALL_REQUIRED:
                assert column in row, (
                    f"required column {column!r} missing from written row {row!r}"
                )
                assert row[column] is not None, (
                    f"required column {column!r} is None in written row {row!r}"
                )

            # 4. Status / timestamp / job-identifying fields populated as given.
            assert row["status"] == expected.status.value, (
                f"status serialized as {row['status']!r}, "
                f"expected enum value {expected.status.value!r}"
            )
            # status must be a real member value, never empty.
            assert row["status"] != ""
            assert Status(row["status"]) is expected.status

            assert row["timestamp"] == expected.timestamp
            assert row["job_title"] == expected.job_title
            assert row["company"] == expected.company
            assert row["platform"] == expected.platform
            assert row["unique_job_id"] == expected.unique_job_id
