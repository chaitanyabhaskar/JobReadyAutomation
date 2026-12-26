"""Property test for the tailored-content subset invariant.

Feature: job-application-automation, Property 21: Tailored content is a subset of the Base_Resume

*For any* Base_Resume content and *any* job listing, the Tailored_Resume
introduces no new text content: the set of non-empty paragraph texts in the
output ``.docx`` is a subset of the set of non-empty paragraph texts in the
Base_Resume. The Resume_Tailor may reorder and emphasize (bold) existing items,
but it must never add an experience, skill, or qualification that is not already
present in the Base_Resume.

This exercises :meth:`jobtool.core.resume_tailor.Resume_Tailor.tailor`:

- A temporary Base_Resume ``.docx`` is built from Hypothesis-generated section
  content (a summary paragraph, a Skills list, and Experience bullets).
- A :class:`JobListing` is generated with title/description keywords, some
  overlapping the resume content and some not.
- ``tailor(listing)`` produces a Tailored_Resume ``.docx``; its paragraph texts
  are collected and compared against the Base_Resume's.

**Validates: Requirements 11.3**
"""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.models import JobListing
from jobtool.core.resume_tailor import Resume_Tailor

# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# Content lines for the resume. Letters, digits, and spaces keep the generated
# text readable and avoid control characters that python-docx would reject,
# while still producing varied vocabulary that may or may not overlap keywords.
_WORD = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789+#.",
    min_size=1,
    max_size=10,
).filter(lambda s: s.strip("+#.") != "")

# A content line is a few words joined by spaces; non-empty after stripping.
_LINE = st.lists(_WORD, min_size=1, max_size=6).map(lambda ws: " ".join(ws))

# A listing keyword/token used to build the title and description. Some are
# drawn from the same alphabet as resume words so overlap occurs naturally.
_KEYWORD = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789+#.",
    min_size=1,
    max_size=10,
).filter(lambda s: s.strip("+#.") != "")

_PHRASE = st.lists(_KEYWORD, min_size=0, max_size=8).map(lambda ws: " ".join(ws))


def _build_base_resume(
    path: Path,
    summary: str,
    skills: list[str],
    bullets: list[str],
) -> set[str]:
    """Write a Base_Resume ``.docx`` and return its set of non-empty para texts.

    The document mirrors a realistic resume layout: a Summary heading + prose, a
    Skills heading followed by ``List Bullet`` entries, and an Experience heading
    followed by ``List Bullet`` entries. The returned set is exactly the content
    the Tailored_Resume is allowed to draw from.
    """
    document = Document()
    document.add_heading("Summary", level=1)
    document.add_paragraph(summary)

    document.add_heading("Skills", level=1)
    for skill in skills:
        document.add_paragraph(skill, style="List Bullet")

    document.add_heading("Experience", level=1)
    for bullet in bullets:
        document.add_paragraph(bullet, style="List Bullet")

    document.save(str(path))
    return _paragraph_text_set(document)


def _paragraph_text_set(document) -> set[str]:
    """Collect the set of non-empty, stripped paragraph texts in a document."""
    return {p.text.strip() for p in document.paragraphs if p.text.strip()}


@pytest.mark.property
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    summary=_LINE,
    skills=st.lists(_LINE, min_size=0, max_size=6, unique=True),
    bullets=st.lists(_LINE, min_size=0, max_size=6, unique=True),
    title=_PHRASE,
    description=_PHRASE,
    job_id=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=1, max_size=16
    ),
)
def test_tailored_content_is_subset_of_base_resume(
    tmp_path_factory,
    summary,
    skills,
    bullets,
    title,
    description,
    job_id,
):
    """The Tailored_Resume paragraph texts are a subset of the Base_Resume's.

    Feature: job-application-automation, Property 21: Tailored content is a subset of the Base_Resume
    Validates: Requirements 11.3
    """
    # Isolated temp dirs per example so .docx files never collide.
    work = tmp_path_factory.mktemp("tailor")
    base_path = work / "base_resume.docx"
    out_dir = work / "out"

    base_texts = _build_base_resume(base_path, summary, skills, bullets)

    listing = JobListing(
        url="https://example.test/jobs/" + job_id,
        job_id=job_id,
        title=title or None,
        company="Example Co",
        description=description,
    )

    tailored_path, used_fallback = Resume_Tailor(base_path, out_dir).tailor(listing)

    # With a valid Base_Resume present, tailoring must succeed (no fallback).
    assert used_fallback is False, "unexpected fallback for a valid Base_Resume"
    assert Path(tailored_path).is_file()

    tailored_doc = Document(str(tailored_path))
    tailored_texts = _paragraph_text_set(tailored_doc)

    # The universal property: tailoring introduces no new text content. Every
    # non-empty paragraph in the output already existed in the Base_Resume.
    new_content = tailored_texts - base_texts
    assert not new_content, (
        f"Tailored_Resume introduced content absent from the Base_Resume: "
        f"{sorted(new_content)!r}"
    )
