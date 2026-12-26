"""Property test for the resume reference recorded on a successful apply.

Feature: job-application-automation, Property 23: Resume reference recorded on success

*Whenever* the Scraper_Engine applies to a listing, the Application_Record it
writes must carry the ``resume_reference`` returned by ``resume_tailor.tailor()``
and the matching ``resume_fallback`` flag (``True`` when the tailor fell back to
the Base_Resume, ``False`` when a tailored resume was produced); and the resume
path the engine hands to ``adapter.apply`` must equal that same resume reference.

This drives :meth:`Scraper_Engine._process_platform` end-to-end with fakes:

* a fake ``resume_tailor`` whose ``tailor()`` returns a Hypothesis-chosen
  ``(path, used_fallback)`` pair for every listing,
* a fake adapter whose ``apply()`` records the ``resume_path`` it was handed and
  returns :attr:`ApplyOutcome.APPLIED`,
* a fake ``Tracker`` that captures every written :class:`ApplicationRecord`,
  reports ``has_applied`` False and ``count_applied_today`` 0, and
* a large per-platform cap so no listing is capped out.

For each applied listing we assert:

* ``record.resume_reference == str(path)`` returned by the tailor,
* ``record.resume_fallback == used_fallback`` returned by the tailor, and
* the path passed to ``adapter.apply`` equals that same ``path``.

**Validates: Requirements 11.5, 11.6**
"""

from __future__ import annotations

import asyncio
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import AsyncIterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import jobtool.core.scraper_engine as engine_mod
from jobtool.core.models import (
    ApplicationRecord,
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Status,
)
from jobtool.core.scraper_engine import Scraper_Engine

# ---------------------------------------------------------------------------
# Fakes.
# ---------------------------------------------------------------------------


class _FakeSessionManager:
    """Session_Manager stand-in: hands back a context whose page is irrelevant.

    The engine only uses ``new_context`` -> ``new_page``; neither the context nor
    the page is exercised beyond ``is_authenticated``/``search``/``apply`` on the
    adapter, which ignore the page in these fakes.
    """

    async def new_context(self, _browser, _platform):
        return _FakeContext()


class _FakeContext:
    async def new_page(self):
        return object()  # opaque page; the fake adapter never touches it

    async def close(self):
        return None


class _FakeTailor:
    """Resume_Tailor stand-in returning a per-listing ``(path, used_fallback)``.

    The engine indexes listings in search order, so this fake pops answers in the
    same order the engine consumes listings.
    """

    def __init__(self, answers: list[tuple[Path, bool]]) -> None:
        self._answers = list(answers)
        self._i = 0

    def tailor(self, _listing: JobListing) -> tuple[Path, bool]:
        answer = self._answers[self._i]
        self._i += 1
        return answer


class _FakeAdapter:
    """Adapter stand-in: authenticated, yields the given listings, always APPLIED.

    Captures the ``resume_path`` handed to :meth:`apply` for every listing so the
    test can assert the engine passed through exactly what the tailor returned.
    """

    name = "fake"
    login_url = "https://example.test/login"

    def __init__(self, listings: list[JobListing]) -> None:
        self._listings = listings
        self.applied_paths: list[Path] = []

    async def is_authenticated(self, _page) -> bool:
        return True

    async def search(self, _page, _prefs: SearchPrefs) -> AsyncIterator[JobListing]:
        for listing in self._listings:
            yield listing

    def parse_job_id(self, url: str) -> str:
        return url  # unique per listing (see the generator below)

    async def apply(self, _page, _listing: JobListing, resume_path: Path) -> ApplyOutcome:
        self.applied_paths.append(resume_path)
        return ApplyOutcome.APPLIED


class _FakeTracker:
    """Tracker stand-in: never deduped, nothing applied yet, captures writes."""

    def __init__(self) -> None:
        self.records: list[ApplicationRecord] = []

    def has_applied(self, _job_id: str) -> bool:
        return False

    def count_applied_today(self, _platform: str) -> int:
        return 0

    def write(self, record: ApplicationRecord) -> None:
        self.records.append(record)


# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------


def _config() -> Config:
    """Minimal Config naming the single fake platform with a large cap."""
    return Config(
        platforms=["fake"],
        search_preferences=SearchPrefs(),
        daily_caps={"fake": 10_000},
        recruiter_domains=[],
        phrase_patterns={},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.test",
        imap_port=993,
    )


# Resume paths from a mix of POSIX- and Windows-style strings so the assertion on
# ``str(path)`` is exercised across path flavours, not just the host OS default.
_resume_paths = st.one_of(
    st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_",
            min_size=1,
            max_size=12,
        ),
        min_size=1,
        max_size=4,
    ).map(lambda parts: Path(str(PurePosixPath("/resumes", *parts)) + ".docx")),
    st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_",
            min_size=1,
            max_size=12,
        ),
        min_size=1,
        max_size=4,
    ).map(lambda parts: Path(str(PureWindowsPath("C:\\resumes", *parts)) + ".docx")),
)


@st.composite
def _tailor_answers(draw) -> list[tuple[Path, bool]]:
    """A non-empty list of per-listing ``(resume_path, used_fallback)`` answers."""
    return draw(
        st.lists(
            st.tuples(_resume_paths, st.booleans()),
            min_size=1,
            max_size=12,
        )
    )


# ---------------------------------------------------------------------------
# Property.
# ---------------------------------------------------------------------------



class _ApproveLLM:
    """Fake LLM fit-gate that approves every job (apply=True, confidence=1.0).

    Injected so engine tests exercise the apply pipeline without a real LLM; the
    fit-gate itself is covered separately.
    """

    class _Fit:
        apply = True
        confidence = 1.0
        reason = "approved by fake LLM"

    def score_job_fit(self, description, profile):
        return _ApproveLLM._Fit()

@pytest.mark.property
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(answers=_tailor_answers())
def test_resume_reference_recorded_on_success(monkeypatch, answers):
    """Applied records carry the tailor's resume reference + fallback flag.

    Feature: job-application-automation, Property 23: Resume reference recorded on success
    Validates: Requirements 11.5, 11.6
    """
    # Neutralise the humanized inter-application pause so 150 iterations don't
    # sleep 7-18s each; the engine binds ``humanized_delay`` in its own module.
    async def _no_delay(*_a, **_k):
        return 0.0

    monkeypatch.setattr(engine_mod, "humanized_delay", _no_delay)

    # One listing per tailor answer, each with a unique URL so parse_job_id (which
    # returns the URL here) yields a distinct job id and nothing is deduped.
    listings = [
        JobListing(
            url=f"https://jobs.example.test/{i}",
            job_id=f"j{i}",
            title=f"Role {i}",
            company=f"Co {i}",
            description="desc",
        )
        for i in range(len(answers))
    ]

    tailor = _FakeTailor(answers)
    adapter = _FakeAdapter(listings)
    tracker = _FakeTracker()

    engine = Scraper_Engine(
        config=_config(),
        session_manager=_FakeSessionManager(),
        llm=_ApproveLLM(),
        tracker=tracker,
        resume_tailor=tailor,
        registry={"fake": adapter},
    )

    results = asyncio.run(engine.process_all())

    # Every listing applied (fake adapter always returns APPLIED, cap is large).
    assert results.applied == len(answers)
    assert len(adapter.applied_paths) == len(answers)

    applied_records = [r for r in tracker.records if r.status is Status.APPLIED]
    assert len(applied_records) == len(answers)

    for (expected_path, expected_fallback), record, applied_path in zip(
        answers, applied_records, adapter.applied_paths
    ):
        # The record carries the tailor's reference and matching fallback flag.
        assert record.resume_reference == str(expected_path)
        assert record.resume_fallback == expected_fallback
        # The engine handed the adapter exactly that resume path.
        assert applied_path == expected_path
