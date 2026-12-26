"""Property test for tailored-resume filename and location.

Feature: job-application-automation, Property 22: Tailored-resume filename and location

*For any* job listing carrying a Unique_Job_ID, a successful tailoring run writes
the Tailored_Resume into the configured resume output folder with a filename that
contains the Unique_Job_ID. Concretely, for a valid Base_Resume ``.docx`` and an
isolated output directory, :meth:`Resume_Tailor.tailor` returns
``(path, used_fallback=False)`` where ``path`` lives inside the output directory,
the file exists on disk, and the job id string appears in ``path.name``.

This exercises :meth:`jobtool.core.resume_tailor.Resume_Tailor.tailor` end to end
against a real (tiny) ``.docx`` built with ``python-docx``, using a fresh temporary
output directory per example so runs never collide.

**Validates: Requirements 11.4**
"""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from hypothesis import given, settings
from hypothesis import strategies as st

from jobtool.core.models import JobListing
from jobtool.core.resume_tailor import Resume_Tailor


def _build_base_resume(path: Path) -> Path:
    """Write a small but valid Base_Resume ``.docx`` with reorderable content."""
    document = Document()
    document.add_heading("Skills", level=1)
    for skill in ("- Python", "- Docker", "- SQL", "- Kubernetes"):
        document.add_paragraph(skill, style="List Bullet")
    document.add_heading("Experience", level=1)
    for bullet in (
        "- Built data pipelines in Python",
        "- Deployed services with Docker and Kubernetes",
        "- Tuned SQL queries for reporting",
    ):
        document.add_paragraph(bullet, style="List Bullet")
    document.save(str(path))
    return path


@pytest.fixture(scope="module")
def base_resume(tmp_path_factory) -> Path:
    """A valid Base_Resume ``.docx`` shared across examples (built once)."""
    base_dir = tmp_path_factory.mktemp("base_resume")
    return _build_base_resume(base_dir / "base_resume.docx")


# Adapters produce numeric / slug-style ids parsed from job URLs, so the id space
# is filesystem-safe. Constrain the generated ids to that safe alphabet
# (alphanumerics plus '-' and '_') and keep them non-empty.
_job_id = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")),
    min_size=1,
    max_size=24,
).filter(lambda s: s != "")


def _make_listing(job_id: str) -> JobListing:
    """Build a JobListing carrying ``job_id`` with plausible keyword text."""
    return JobListing(
        url=f"https://example.com/jobs/{job_id}",
        job_id=job_id,
        title="Senior Python Engineer",
        company="Acme Corp",
        description="Work with Python, Docker, Kubernetes, and SQL on data pipelines.",
    )


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(job_id=_job_id)
def test_tailored_resume_filename_and_location(job_id, base_resume, tmp_path_factory):
    """A successful tailoring saves into output_dir with the job id in the name.

    Feature: job-application-automation, Property 22: Tailored-resume filename and location
    Validates: Requirements 11.4
    """
    # Isolated output directory per example so parallel ids never collide.
    output_dir = tmp_path_factory.mktemp("resume_output")

    tailor = Resume_Tailor(base_resume, output_dir)
    path, used_fallback = tailor.tailor(_make_listing(job_id))

    # The success path is what Property 22 constrains; fallback is Property 24.
    assert used_fallback is False, (
        f"expected a successful tailoring for job id {job_id!r}, got fallback"
    )

    resolved = path.resolve()
    output_root = output_dir.resolve()

    # The returned path lives inside the configured output folder.
    assert output_root in resolved.parents, (
        f"tailored resume {resolved} is not inside output dir {output_root}"
    )

    # The file was actually written.
    assert resolved.exists(), f"tailored resume {resolved} does not exist on disk"

    # The filename contains the Unique_Job_ID.
    assert job_id in path.name, (
        f"job id {job_id!r} not found in filename {path.name!r}"
    )
