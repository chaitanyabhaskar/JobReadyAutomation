"""Property test for run-summary count accuracy in the Notifier.

Feature: job-application-automation, Property 17: Run summary reflects actual counts

This test exercises Property 17 against the pure summary helpers and the
Notifier's delivery path:

    *For any* Run result, the summary message the Notifier sends contains the
    number of jobs scanned, applied, and skipped, each equal to the Run's actual
    totals (design.md Property 17; Requirement 10.2).

The three totals are produced by the pure module-level helpers
:func:`~jobtool.core.notifier.format_summary` and
:func:`~jobtool.core.notifier.summary_from_results`, and delivered by
:meth:`~jobtool.core.notifier.Notifier.send_summary`. The test asserts, for any
non-negative ``(scanned, applied, skipped)`` triple, that:

* ``format_summary`` labels and includes each of the three counts, so distinct
  values remain individually recoverable from the message body;
* ``summary_from_results`` on a stub carrying those counts equals
  ``format_summary``; and
* ``Notifier.send_summary`` sends, via an injected capturing transport (no
  browser), a body that contains all three counts.

**Validates: Requirements 10.2**
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st

from jobtool.core.notifier import (
    Notifier,
    format_summary,
    summary_from_results,
)

# Counts range comfortably over realistic Run totals (design: 0..10_000).
_counts = st.integers(min_value=0, max_value=10_000)


@dataclass
class _ResultsStub:
    """Minimal duck-typed ``RunResults`` carrying the three summary totals."""

    scanned: int
    applied: int
    skipped: int


def _labelled_count(body: str, label: str) -> int:
    """Return the integer the summary reports for ``label`` (e.g. "Scanned").

    Asserting on the labelled value (rather than merely "the number appears
    somewhere") keeps the three totals *distinguishable*, so a body that happens
    to contain the right digits under the wrong label cannot pass.
    """
    match = re.search(rf"^{label}:\s*(\d+)$", body, re.MULTILINE)
    assert match is not None, f"summary missing a {label!r} line:\n{body}"
    return int(match.group(1))


@settings(max_examples=200)
@given(scanned=_counts, applied=_counts, skipped=_counts)
def test_summary_reflects_actual_counts(scanned: int, applied: int, skipped: int) -> None:
    """format_summary / summary_from_results / send_summary all carry the real totals."""
    body = format_summary(scanned, applied, skipped)

    # Each total appears under its own distinguishable label and equals the input.
    assert _labelled_count(body, "Scanned") == scanned
    assert _labelled_count(body, "Applied") == applied
    assert _labelled_count(body, "Skipped") == skipped

    # Building the body from a RunResults-shaped object yields the same message.
    results = _ResultsStub(scanned=scanned, applied=applied, skipped=skipped)
    assert summary_from_results(results) == body

    # send_summary delivers, via an injected transport, a body with all three
    # counts -- no browser, recipient can be any string.
    captured: list[tuple[str, str]] = []

    def _transport(recipient: str, message: str) -> None:
        captured.append((recipient, message))

    notifier = Notifier(recipient="any-chat", transport=_transport)
    notifier.send_summary(results)

    assert len(captured) == 1, "send_summary should deliver exactly one message"
    _, sent_body = captured[0]
    assert _labelled_count(sent_body, "Scanned") == scanned
    assert _labelled_count(sent_body, "Applied") == applied
    assert _labelled_count(sent_body, "Skipped") == skipped
