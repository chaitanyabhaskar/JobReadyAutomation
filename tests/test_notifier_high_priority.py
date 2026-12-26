"""Property-based test for high-priority alert content.

Feature: job-application-automation, Property 18: High-priority alert content
Validates: Requirements 10.3

Property 18: A high-priority alert always names the Company and the matched
event type. For any company string and any event type (a plain string such as
``"INTERVIEW"``/``"ASSESSMENT"`` or a :class:`Status` enum member), the alert
body produced by the pure formatter, the duck-typed-event builder, and the
``Notifier.send_high_priority`` public API (both the positional and the
single-event-object forms) always contains the Company text and the event
label (an enum rendered as its ``.value``).
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jobtool.core.models import Status
from jobtool.core.notifier import (
    Notifier,
    format_high_priority,
    high_priority_from_event,
)
from jobtool.io.logging_setup import clear_secrets


@pytest.fixture(autouse=True)
def _no_registered_secrets():
    """Isolate from any process-wide redaction so bodies are compared verbatim."""
    clear_secrets()
    yield
    clear_secrets()

# Event types exercised by the property: the two high-priority Status members
# (Req 10.3's INTERVIEW / ASSESSMENT) as enums, plus their plain-string forms
# and a couple of other plausible plain labels.
_EVENT_TYPES = st.sampled_from(
    [
        Status.INTERVIEW,
        Status.ASSESSMENT,
        "INTERVIEW",
        "ASSESSMENT",
        "VIEWED",
        "SHORTLISTED",
    ]
)

# Company strings, including unicode and surrounding/embedded spaces.
_COMPANIES = st.text(
    alphabet=st.characters(min_codepoint=0x20, max_codepoint=0x2FFF),
    min_size=1,
    max_size=40,
)


def _expected_label(event_type: object) -> str:
    """The label the alert must contain: an enum renders as its ``.value``."""
    value = getattr(event_type, "value", None)
    return value if isinstance(value, str) else str(event_type)


class _Event:
    """Duck-typed stand-in for the Email_Processor's HighPriorityEvent."""

    def __init__(self, company: object, event_type: object) -> None:
        self.company = company
        self.event_type = event_type


@given(company=_COMPANIES, event_type=_EVENT_TYPES)
@settings(max_examples=200)
def test_format_high_priority_contains_company_and_event(company, event_type):
    """The pure formatter names the Company and the matched event label."""
    body = format_high_priority(company, event_type)

    assert company in body
    assert _expected_label(event_type) in body


@given(company=_COMPANIES, event_type=_EVENT_TYPES)
@settings(max_examples=200)
def test_high_priority_from_event_contains_company_and_event(company, event_type):
    """Building from a duck-typed event names the Company and event label."""
    body = high_priority_from_event(_Event(company, event_type))

    assert company in body
    assert _expected_label(event_type) in body


@given(company=_COMPANIES, event_type=_EVENT_TYPES)
@settings(max_examples=200)
def test_send_high_priority_positional_sends_company_and_event(company, event_type):
    """send_high_priority(company, event_type) sends a body naming both."""
    sent: list[tuple[str, str]] = []
    notifier = Notifier(
        recipient="chat",
        transport=lambda recipient, body: sent.append((recipient, body)),
    )

    notifier.send_high_priority(company, event_type)

    assert len(sent) == 1
    _, body = sent[0]
    assert company in body
    assert _expected_label(event_type) in body


@given(company=_COMPANIES, event_type=_EVENT_TYPES)
@settings(max_examples=200)
def test_send_high_priority_event_object_sends_company_and_event(company, event_type):
    """send_high_priority(event) with a single event object names both."""
    sent: list[tuple[str, str]] = []
    notifier = Notifier(
        recipient="chat",
        transport=lambda recipient, body: sent.append((recipient, body)),
    )

    notifier.send_high_priority(_Event(company, event_type))

    assert len(sent) == 1
    _, body = sent[0]
    assert company in body
    assert _expected_label(event_type) in body
