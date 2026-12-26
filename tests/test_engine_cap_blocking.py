"""Property test for Daily_Cap *blocking* in the Scraper_Engine.

Feature: job-application-automation, Property 9: Daily cap counts all same-day APPLIED and blocks beyond it

This test exercises the *blocking* half of Property 9 (the counting half lives in
the Tracker and is verified by task 5.7,
``tests/test_tracker_cap_count.py``). The behaviour under test is the cap
enforcement inside
:meth:`~jobtool.core.scraper_engine.Scraper_Engine._process_platform`:

    *For any* Daily_Cap ``C`` for a platform, any prior same-day APPLIED count
    ``P`` (``0 <= P``), and a search that yields ``N`` apply-able listings (each
    fresh -- never previously applied -- and each applied successfully by the
    adapter), the number of NEW applications the engine submits to that platform
    in the Run is exactly::

        max(0, min(N, C - P))

    Equivalently: the engine keeps submitting until the running same-day APPLIED
    total (prior ``P`` plus new submissions) reaches ``C``, then stops processing
    that platform. The post-Run same-day APPLIED total therefore never exceeds
    ``C`` (it equals ``min(N + P, C)`` when ``P <= C``, and stays at ``P`` when
    ``P`` already met or exceeded ``C``).

How the engine is driven
------------------------
The engine's collaborators are all injected, so the pipeline runs with in-memory
fakes and no browser, filesystem, or real timing:

* a fake :class:`Session_Manager` whose ``new_context`` returns a fake context
  that hands back a fake page;
* a fake adapter whose ``is_authenticated`` is always true, whose ``search``
  yields ``N`` fresh listings, whose ``parse_job_id`` is the identity on the
  listing's job id, and whose ``apply`` always returns
  :attr:`~jobtool.core.models.ApplyOutcome.APPLIED`;
* a fake :class:`Tracker` whose ``count_applied_today`` returns the prior ``P``
  and whose ``has_applied`` is always false (so dedup never short-circuits a
  listing), capturing every written :class:`ApplicationRecord`;
* a fake :class:`Resume_Tailor` returning ``(path, False)``.

The real ``humanized_delay`` (uniform 7-18 s) is patched to a no-op so the
property runs its >=100 iterations without sleeping.

**Validates: Requirements 5.2**
"""

from __future__ import annotations

from pathlib import Path
from typing import AsyncIterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.models import (
    ApplicationRecord,
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Status,
)
from jobtool.core.scraper_engine import Scraper_Engine

_PLATFORM = "naukri"


# ---------------------------------------------------------------------------
# In-memory fakes for the engine's injected collaborators.
# ---------------------------------------------------------------------------


class _FakePage:
    """A page the fake adapter never actually touches."""


class _FakeContext:
    """A browser context that yields a fake page and closes cleanly."""

    def __init__(self) -> None:
        self.closed = False

    async def new_page(self) -> _FakePage:
        return _FakePage()

    async def close(self) -> None:
        self.closed = True


class _FakeSessionManager:
    """Session_Manager stand-in: hands back a fresh fake context per platform."""

    async def new_context(self, browser, platform: str) -> _FakeContext:  # noqa: ANN001
        return _FakeContext()


class _CountingTracker:
    """Tracker stand-in.

    ``count_applied_today`` reports the prior same-day APPLIED count ``P`` and
    ``has_applied`` is always ``False`` so no listing is skipped as a duplicate.
    Every written record is captured for assertions.
    """

    def __init__(self, prior_applied: int) -> None:
        self._prior = prior_applied
        self.written: list[ApplicationRecord] = []

    def count_applied_today(self, platform: str) -> int:
        return self._prior

    def has_applied(self, job_id: str) -> bool:
        return False

    def write(self, record: ApplicationRecord) -> None:
        self.written.append(record)


class _FakeResumeTailor:
    """Resume_Tailor stand-in: always a successful, non-fallback tailoring."""

    def tailor(self, listing: JobListing) -> tuple[Path, bool]:
        return (Path(f"resume_{listing.job_id}.docx"), False)


class _AppliesAllAdapter:
    """Adapter stand-in that yields ``n`` fresh listings and applies to each.

    ``search`` is an async generator producing ``n`` distinct listings;
    ``parse_job_id`` is the identity on each listing's embedded id; ``apply``
    always reports :attr:`ApplyOutcome.APPLIED`; ``is_authenticated`` is true.
    """

    name = _PLATFORM
    login_url = "https://example.test/login"

    def __init__(self, n: int) -> None:
        self._n = n

    async def is_authenticated(self, page) -> bool:  # noqa: ANN001
        return True

    async def search(self, page, prefs: SearchPrefs) -> AsyncIterator[JobListing]:  # noqa: ANN001
        for i in range(self._n):
            yield JobListing(
                url=f"https://example.test/job/{i}",
                job_id=f"job-{i}",
                title=f"Role {i}",
                company=f"Company {i}",
                description="a description used only by the tailor",
            )

    def parse_job_id(self, url: str) -> str:
        # Identity-ish: the listing's own job_id is what the engine stores; here
        # we derive the same stable id from the url the fake search produced.
        return "job-" + url.rsplit("/", 1)[-1]

    async def apply(self, page, listing: JobListing, resume_path: Path) -> ApplyOutcome:  # noqa: ANN001
        return ApplyOutcome.APPLIED


def _make_config(cap: int) -> Config:
    """A minimal Config with a single platform and its Daily_Cap."""
    return Config(
        platforms=[_PLATFORM],
        search_preferences=SearchPrefs(),
        daily_caps={_PLATFORM: cap},
        recruiter_domains=[],
        phrase_patterns={},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.test",
        imap_port=993,
    )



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
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    cap=st.integers(min_value=0, max_value=20),
    prior=st.integers(min_value=0, max_value=20),
    listings=st.integers(min_value=0, max_value=20),
)
async def test_engine_blocks_applied_beyond_daily_cap(
    monkeypatch, cap: int, prior: int, listings: int
) -> None:
    """The engine submits exactly ``max(0, min(N, C - P))`` new applications.

    Feature: job-application-automation, Property 9: Daily cap counts all same-day APPLIED and blocks beyond it
    Validates: Requirements 5.2
    """
    # Patch out the real 7-18 s humanized pause so each example is instant. The
    # engine imported the symbol into its own namespace, so patch it there.
    async def _no_delay(*args, **kwargs):  # noqa: ANN002, ANN003
        return 0.0

    monkeypatch.setattr(
        "jobtool.core.scraper_engine.humanized_delay", _no_delay
    )

    tracker = _CountingTracker(prior_applied=prior)
    engine = Scraper_Engine(
        config=_make_config(cap),
        session_manager=_FakeSessionManager(),
        llm=_ApproveLLM(),
        tracker=tracker,
        resume_tailor=_FakeResumeTailor(),
        browser=None,
        registry={_PLATFORM: _AppliesAllAdapter(listings)},
    )

    results = await engine.process_all()

    # The engine must never crash a Run on a per-platform path.
    assert results.degraded == []

    applied_records = [
        r for r in tracker.written if r.status is Status.APPLIED
    ]
    new_applied = len(applied_records)

    expected = max(0, min(listings, cap - prior))

    # Core blocking property: the number of NEW APPLIED submissions is exactly
    # the room left under the cap, bounded by what the search offered.
    assert new_applied == expected, (
        f"cap={cap} prior={prior} listings={listings}: "
        f"expected {expected} new applications, got {new_applied}"
    )
    assert results.applied == expected

    # Every APPLIED record belongs to the platform under test.
    assert all(r.platform == _PLATFORM for r in applied_records)

    # Hard upper bound: the running same-day APPLIED total (prior + new) never
    # exceeds the cap -- the engine stops the platform the moment the cap is met.
    assert prior + new_applied <= max(prior, cap)
    if prior <= cap:
        assert prior + new_applied <= cap
        assert prior + new_applied == min(prior + listings, cap)
    else:
        # Already over cap before the Run: no new applications at all.
        assert new_applied == 0
