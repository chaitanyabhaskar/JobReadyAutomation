"""Property test for the Resume_Tailor tailoring fallback.

Feature: job-application-automation, Property 24: Tailoring fallback

*Whenever* tailoring cannot be performed — the Base_Resume is missing at
generation time, or any generation/parse error occurs — :meth:`Resume_Tailor.tailor`
must return ``(base_resume_path, True)`` (fall back to the Base_Resume path and
signal ``used_fallback=True``) rather than raising, and it must log a
tailoring-fallback warning on the ``jobtool`` logger.

Two fallback conditions are exercised across arbitrary generated listings:

- **Case A — missing Base_Resume:** ``base_resume_path`` points at a file that
  does not exist. ``tailor()`` returns ``(base_resume_path, True)``.
- **Case B — corrupt Base_Resume:** ``base_resume_path`` points at an existing
  file that is *not* a valid ``.docx`` (plain text with a ``.docx`` extension, or
  random bytes), so ``python-docx`` fails to open it. ``tailor()`` returns
  ``(base_resume_path, True)`` and does not raise.

**Validates: Requirements 11.7**
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.models import JobListing
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.io.logging_setup import LOGGER_NAME

# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# A unique_job_id that is also a safe filename fragment on Windows: no path
# separators, drive colons, or wildcard/reserved characters, and non-empty after
# stripping. The tailor builds "resume_<id>.docx" from this, so keeping it
# filesystem-safe isolates the fallback behaviour under test from unrelated
# path-construction errors.
_SAFE_ID_ALPHABET = (
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789-_"
)
_job_id = st.text(alphabet=_SAFE_ID_ALPHABET, min_size=1, max_size=24).filter(
    lambda s: s.strip() != ""
)

_optional_text = st.one_of(st.none(), st.text(max_size=120))


@st.composite
def _listings(draw) -> JobListing:
    """Generate an arbitrary JobListing with a filesystem-safe job id."""
    return JobListing(
        url=draw(st.text(max_size=80)),
        job_id=draw(_job_id),
        title=draw(_optional_text),
        company=draw(_optional_text),
        description=draw(st.text(max_size=200)),
    )


# Bytes that are not a valid .docx (a .docx is a ZIP; these never are): either
# plain text saved with a .docx extension, or arbitrary random bytes.
_corrupt_bytes = st.one_of(
    st.text(min_size=0, max_size=200).map(lambda s: s.encode("utf-8")),
    st.binary(min_size=0, max_size=200),
).filter(lambda b: not b.startswith(b"PK"))  # exclude anything ZIP-magic-like


@pytest.mark.property
@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(listing=_listings())
def test_fallback_when_base_resume_missing(tmp_path_factory, caplog, listing):
    """Case A: a missing Base_Resume falls back to its path with used_fallback=True.

    Feature: job-application-automation, Property 24: Tailoring fallback
    Validates: Requirements 11.7
    """
    root: Path = tmp_path_factory.mktemp("tailor_missing")
    base_resume_path = root / "base_resume.docx"  # intentionally never created
    output_dir = root / "tailored"
    assert not base_resume_path.exists()

    tailor = Resume_Tailor(base_resume_path, output_dir)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result_path, used_fallback = tailor.tailor(listing)

    assert used_fallback is True
    assert Path(result_path) == base_resume_path
    # No tailored artefact should have been produced on the fallback path.
    assert not (output_dir / f"resume_{listing.job_id}.docx").exists()
    # A tailoring-fallback warning was logged on the jobtool logger.
    assert any(
        rec.levelno >= logging.WARNING and rec.name == LOGGER_NAME
        for rec in caplog.records
    ), "expected a tailoring-fallback warning on the jobtool logger"


@pytest.mark.property
@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(listing=_listings(), payload=_corrupt_bytes)
def test_fallback_when_base_resume_corrupt(
    tmp_path_factory, caplog, listing, payload
):
    """Case B: a corrupt/invalid .docx falls back without raising.

    Feature: job-application-automation, Property 24: Tailoring fallback
    Validates: Requirements 11.7
    """
    root: Path = tmp_path_factory.mktemp("tailor_corrupt")
    base_resume_path = root / "base_resume.docx"
    output_dir = root / "tailored"
    base_resume_path.write_bytes(payload)  # exists, but is not a valid .docx
    assert base_resume_path.is_file()

    tailor = Resume_Tailor(base_resume_path, output_dir)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        # Must not raise despite the unreadable document.
        result_path, used_fallback = tailor.tailor(listing)

    assert used_fallback is True
    assert Path(result_path) == base_resume_path
    assert not (output_dir / f"resume_{listing.job_id}.docx").exists()
    assert any(
        rec.levelno >= logging.WARNING and rec.name == LOGGER_NAME
        for rec in caplog.records
    ), "expected a tailoring-fallback warning on the jobtool logger"
