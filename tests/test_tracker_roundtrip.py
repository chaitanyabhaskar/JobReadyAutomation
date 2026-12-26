"""Property test for the Tracker_CSV write/read round-trip.

Feature: job-application-automation, Property 11: CSV write/read round-trip

*For any* list of :class:`~jobtool.core.models.ApplicationRecord` values, writing
them to the Tracker_CSV via :meth:`Tracker._atomic_write_all` and reading them
back via :meth:`Tracker.read_all` yields an equivalent list of records -- same
length, same fields, in the same order. This is the serialization layer's core
guarantee (Req 6.2): the on-disk CSV is a lossless encoding of the records.

The property pays special attention to RFC-4180 edge cases. Field values are
generated to frequently contain the three characters that force the stdlib
:mod:`csv` writer to quote a field -- commas, double quotes, and newlines
(``\\n``) -- so the test exercises that quoting/unquoting round-trips exactly.

Character-set constraints (documented, not arbitrary):

- **NUL (``\\x00``)** is excluded. Python's text layer and the CSV reader do not
  round-trip embedded NULs reliably across platforms, so it is kept out of the
  input space (as the task directs).
- **Carriage return (``\\r``)** is excluded from field values. ``read_all`` opens
  the file with ``newline=""`` and the :mod:`csv` reader performs universal
  newline handling, so a lone ``\\r`` or ``\\r\\n`` embedded in a quoted field is
  normalized to ``\\n`` on read and would not round-trip byte-for-byte. ``\\n`` is
  included because it *does* round-trip exactly through the quoting path.
- **Lone UTF-16 surrogates (category ``Cs``, U+D800..U+DFFF)** are excluded.
  They are not valid scalar values and cannot be encoded as UTF-8, so they can
  never appear in a real record field; including them would exercise an
  encoding error, not the CSV round-trip.
- Characters are otherwise drawn from a broad Unicode range (Basic Multilingual
  Plane) so the test covers non-ASCII text, not just ASCII.

The ``status`` field is drawn from the :class:`~jobtool.core.models.Status` enum
and compared by value; ``resume_fallback`` is a bool compared as a bool.

Each example uses an isolated temporary app root (its own ``Layout``) so writes
never collide across examples.

**Validates: Requirements 6.2**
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

# A broad text strategy covering non-ASCII content, excluding NUL and carriage
# return (see the module docstring for why those are excluded).
_BASE_TEXT = st.text(
    alphabet=st.characters(
        min_codepoint=1,
        max_codepoint=0xFFFF,
        blacklist_characters="\x00\r",
        blacklist_categories=("Cs",),
    ),
    min_size=0,
    max_size=40,
)

# Snippets that force RFC-4180 quoting. Mixing these into generated values makes
# the quoting/unquoting path the common case rather than a rare edge.
_RFC4180_SNIPPET = st.sampled_from(
    [
        ",",
        '"',
        '""',
        "\n",
        'a,b',
        'say "hi"',
        "line1\nline2",
        '"quoted, with comma"\nand newline',
        "trailing comma,",
        ",leading comma",
    ]
)


def _edgey_text() -> st.SearchStrategy[str]:
    """Text that often embeds commas/quotes/newlines around arbitrary content.

    Builds a value by interleaving arbitrary ``_BASE_TEXT`` fragments with
    RFC-4180 snippets, so a large fraction of generated fields require quoting
    while the rest stay plain. The result still excludes NUL and ``\\r``.
    """
    return st.lists(
        st.one_of(_BASE_TEXT, _RFC4180_SNIPPET),
        min_size=0,
        max_size=4,
    ).map("".join)


_RECORD = st.builds(
    ApplicationRecord,
    job_title=_edgey_text(),
    company=_edgey_text(),
    platform=_edgey_text(),
    unique_job_id=_edgey_text(),
    timestamp=_edgey_text(),
    status=st.sampled_from(list(Status)),
    resume_reference=_edgey_text(),
    resume_fallback=st.booleans(),
)


def _assert_records_equal(
    written: list[ApplicationRecord], read_back: list[ApplicationRecord]
) -> None:
    """Assert two record lists are field-by-field equivalent, in order."""
    assert len(read_back) == len(written), (
        f"row count changed: wrote {len(written)}, read {len(read_back)}"
    )
    for index, (want, got) in enumerate(zip(written, read_back)):
        assert got.job_title == want.job_title, f"job_title differs at row {index}"
        assert got.company == want.company, f"company differs at row {index}"
        assert got.platform == want.platform, f"platform differs at row {index}"
        assert got.unique_job_id == want.unique_job_id, (
            f"unique_job_id differs at row {index}"
        )
        assert got.timestamp == want.timestamp, f"timestamp differs at row {index}"
        # Status compared by value (both are Status/str members).
        assert got.status.value == want.status.value, f"status differs at row {index}"
        assert got.resume_reference == want.resume_reference, (
            f"resume_reference differs at row {index}"
        )
        # resume_fallback compared as a bool.
        assert bool(got.resume_fallback) == bool(want.resume_fallback), (
            f"resume_fallback differs at row {index}"
        )


@pytest.mark.property
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(records=st.lists(_RECORD, min_size=0, max_size=12))
def test_csv_write_read_round_trip(tmp_path_factory, records):
    """Writing records to the Tracker_CSV and reading them back is lossless.

    Feature: job-application-automation, Property 11: CSV write/read round-trip
    Validates: Requirements 6.2
    """
    # Isolated temp app root per example so concurrent examples never collide.
    app_root = tmp_path_factory.mktemp("tracker")
    tracker = Tracker(layout=Layout(app_root))

    tracker._atomic_write_all(records)
    read_back = tracker.read_all()

    _assert_records_equal(records, read_back)
