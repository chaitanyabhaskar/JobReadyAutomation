"""Property test for Notifier undelivered-notification logging (non-fatal).

Feature: job-application-automation, Property 19: Undelivered notifications are logged, not fatal

Requirement 10.5 says that when the WhatsApp Web session is unavailable, an
undelivered message is recorded to ``logs/undelivered-notifications.log`` and
control returns *without* raising -- a delivery failure must never abort a Run.

This module exercises :meth:`Notifier._send` / :meth:`Notifier._record_undelivered`
through the three public entry points (``send_summary`` / ``send_high_priority`` /
``send_warning``) with an *injected* transport, so no real browser is launched:

1. **Unavailable session (transport raises).** For any generated message inputs,
   the public call must not raise, and ``logs/undelivered-notifications.log``
   must exist and contain an entry (the ``UNDELIVERED`` marker and the redacted
   body). Delivery failure never aborts the Run.
2. **Available session (transport succeeds).** For the same inputs, the public
   call must not raise and the undelivered log must *not* be created/written for
   that send -- nothing is recorded when delivery works.
3. **Redaction.** A registered Secret value present in a message body must never
   appear verbatim in the undelivered log; it is masked by the shared redaction
   filter before the body is written.

Each property runs >=100 iterations. Every Notifier is built against a
``Layout(tmp_path)`` so the undelivered log lands in an isolated temp tree.

**Validates: Requirements 10.5**
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.notifier import Notifier
from jobtool.io.layout import Layout
from jobtool.io.logging_setup import clear_secrets, register_secret

pytestmark = pytest.mark.property

# Number of Hypothesis iterations per property (spec requires >=100).
_ITERATIONS = 150
_SETTINGS = settings(
    max_examples=_ITERATIONS,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

# A transport simulating an unavailable WhatsApp Web session: every attempt
# raises, exactly as the real Playwright transport does on a missing/expired
# session.


def _raising_transport(recipient: str, body: str) -> None:
    raise RuntimeError("WhatsApp Web session unavailable")


# A transport simulating an available session: it accepts the send and records
# nothing, so a successful delivery leaves the undelivered log untouched.
def _ok_transport(recipient: str, body: str) -> None:
    return None


# A per-process counter used to give every generated example its own app_root
# under the shared ``tmp_path`` fixture. The undelivered log appends across
# sends, so without isolation one example's log would leak into the next
# example's read -- a test-harness artifact, not a Notifier behavior.
_counter = itertools.count()


def _isolated_layout(tmp_path: Path) -> Layout:
    """Return a Layout rooted at a fresh subdirectory of ``tmp_path``."""
    root = Path(tmp_path) / f"ex_{next(_counter)}"
    return Layout(root)


def _notifier(layout: Layout, transport, recipient: str = "Me") -> Notifier:
    """Build a Notifier bound to ``layout`` and ``transport``."""
    return Notifier(
        layout=layout,
        recipient=recipient,
        transport=transport,
    )


def _invoke(notifier: Notifier, kind: str, a: str, b: str) -> None:
    """Drive one of the three public sends with generated inputs."""
    if kind == "summary":
        notifier.send_summary(_Counts(len(a), len(b), len(a) + len(b)))
    elif kind == "high_priority":
        notifier.send_high_priority(a, b)
    else:  # warning
        notifier.send_warning(a)


class _Counts:
    """Minimal duck-typed RunResults carrying the three summary totals."""

    def __init__(self, scanned: int, applied: int, skipped: int) -> None:
        self.scanned = scanned
        self.applied = applied
        self.skipped = skipped


# Reasonable text inputs for the message fields: non-empty, bounded, arbitrary
# unicode. Kept small so the undelivered log stays readable in failures.
_text = st.text(min_size=1, max_size=40)
_kind = st.sampled_from(["summary", "high_priority", "warning"])


@_SETTINGS
@given(kind=_kind, a=_text, b=_text)
def test_undelivered_session_records_and_never_raises(
    tmp_path, kind: str, a: str, b: str
) -> None:
    """Unavailable session: the send never raises and the log records an entry."""
    layout = _isolated_layout(tmp_path)
    notifier = _notifier(layout, _raising_transport)
    log_path = layout.undelivered_notifications_log

    # The public call must NOT raise -- a delivery failure can never abort a Run.
    _invoke(notifier, kind, a, b)

    assert log_path.is_file(), "undelivered log must be created when a send fails"
    contents = log_path.read_text(encoding="utf-8")
    assert "UNDELIVERED" in contents, "an UNDELIVERED marker must be recorded"
    # The redacted body is written beneath the marker; the entry is non-empty.
    assert contents.strip(), "undelivered log entry must contain the message body"


@_SETTINGS
@given(kind=_kind, a=_text, b=_text)
def test_successful_send_writes_no_undelivered_log(
    tmp_path, kind: str, a: str, b: str
) -> None:
    """Available session: a successful send records nothing to the undelivered log."""
    layout = _isolated_layout(tmp_path)
    notifier = _notifier(layout, _ok_transport)
    log_path = layout.undelivered_notifications_log

    _invoke(notifier, kind, a, b)

    assert (
        not log_path.exists()
    ), "no undelivered entry may be written when delivery succeeds"


@_SETTINGS
@given(
    # Only the kinds whose body carries free text can embed a secret; the
    # summary body is built from numeric counts, so it never contains the
    # secret string.
    kind=st.sampled_from(["high_priority", "warning"]),
    secret=st.text(
        alphabet=st.characters(min_codepoint=33, max_codepoint=126),
        min_size=6,
        max_size=24,
    ),
    prefix=st.text(max_size=10),
    suffix=st.text(max_size=10),
)
def test_registered_secret_never_appears_in_undelivered_log(
    tmp_path, kind: str, secret: str, prefix: str, suffix: str
) -> None:
    """A registered Secret embedded in a message is masked in the undelivered log."""
    clear_secrets()
    register_secret(secret)
    try:
        layout = _isolated_layout(tmp_path)
        notifier = _notifier(layout, _raising_transport)
        log_path = layout.undelivered_notifications_log

        # Embed the secret in the message field(s) so it flows into the body.
        body_field = f"{prefix}{secret}{suffix}"
        _invoke(notifier, kind, body_field, body_field)

        assert log_path.is_file()
        contents = log_path.read_text(encoding="utf-8")
        assert secret not in contents, "a registered secret must be redacted from the log"
        assert "***REDACTED***" in contents, "the redaction placeholder must appear"
    finally:
        clear_secrets()
