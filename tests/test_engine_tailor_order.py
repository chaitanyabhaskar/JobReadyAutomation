"""Property test for resume-tailoring ordering within the Scraper_Engine pipeline.

Feature: job-application-automation, Property 20: Resume tailoring ordering

*For any* generated set of search listings per platform -- each listing being a
brand-new job, an already-APPLIED duplicate, or a job that only becomes reachable
once the Daily_Cap is exhausted -- the per-listing pipeline in
:meth:`jobtool.core.scraper_engine.Scraper_Engine._process_platform` invokes the
Resume_Tailor at exactly the right point:

    * for a listing that is actually applied to, ``resume_tailor.tailor()`` is
      called *after* the duplicate check (``Tracker.has_applied``) and *after* the
      Daily_Cap check, and *before* ``adapter.apply()``; and
    * for a listing skipped as a duplicate (``has_applied`` True) or blocked once
      the cap is reached, ``tailor()`` is NOT called for that listing (and neither
      is ``apply()``).

This is the ordering guarantee of Requirement 11.2: "WHEN a job listing passes the
duplicate check and before the Scraper_Engine submits the application, THE
Resume_Tailor SHALL generate a Tailored_Resume." Tailoring is wasted work -- and a
spurious file write -- if it happens for a job that is never applied to, so the
engine must gate it behind dedup and the cap and keep it strictly before apply.

How the property is driven
--------------------------
The engine is run end-to-end with injected fakes that share one global, ordered
event log. Each fake appends a ``(event, job_id)`` pair as it is called:

    * fake ``Tracker.has_applied``   -> ``("dedup", job_id)`` then returns whether
      the id is a known duplicate;
    * fake ``Tracker.count_applied_today`` -> seeds the platform's starting
      APPLIED count so the cap check is exercised;
    * fake ``Resume_Tailor.tailor``  -> ``("tailor", listing.job_id)``, returns
      ``(tailored_path, False)``;
    * fake ``PlatformAdapter.apply``  -> ``("apply", listing.job_id)``, returns
      :attr:`~jobtool.core.models.ApplyOutcome.APPLIED`.

For every applied listing the test asserts the subsequence
``dedup -> tailor -> apply`` holds *for that id* within the shared log (the cap
check is implicit -- it performs no collaborator call per listing, so passing it
is witnessed by the fact that ``tailor``/``apply`` ran at all). For every
duplicate or cap-blocked listing the test asserts no ``tailor`` and no ``apply``
event exists for that id.

``humanized_delay`` is patched to a no-op so the 7-18 s inter-application sleep
never runs during the test.

**Validates: Requirements 11.2**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core import scraper_engine as engine_mod
from jobtool.core.models import (
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Status,
)
from jobtool.core.scraper_engine import Scraper_Engine

PLATFORM = "naukri"


# ---------------------------------------------------------------------------
# Scenario model: one generated listing and how the pipeline should treat it.
# ---------------------------------------------------------------------------


@dataclass
class _ListingSpec:
    """A generated listing plus its disposition in the pipeline.

    ``kind`` is one of ``"new"`` (a fresh job that should be applied to),
    ``"duplicate"`` (``has_applied`` returns True -> skipped before tailoring), or
    ``"capped"`` (a fresh, non-duplicate job that is only reached once the cap is
    already exhausted -> blocked before tailoring).
    """

    job_id: str
    kind: str  # "new" | "duplicate" | "capped"


# A compact id alphabet keeps ids short and readable in counterexamples while
# still allowing enough distinct values for a batch of listings.
_ID_SUFFIX = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789",
    min_size=1,
    max_size=6,
)


@st.composite
def _scenarios(draw) -> list[_ListingSpec]:
    """Generate a list of listings with distinct ids and mixed dispositions.

    Ids are made unique by suffixing the draw index so that per-id assertions
    over the shared event log are unambiguous (one listing per id).
    """
    kinds = draw(
        st.lists(
            st.sampled_from(["new", "duplicate", "capped"]),
            min_size=0,
            max_size=12,
        )
    )
    specs: list[_ListingSpec] = []
    for index, kind in enumerate(kinds):
        suffix = draw(_ID_SUFFIX)
        specs.append(_ListingSpec(job_id=f"job-{index}-{suffix}", kind=kind))
    return specs


# ---------------------------------------------------------------------------
# Fakes sharing one ordered event log.
# ---------------------------------------------------------------------------


@dataclass
class _EventLog:
    """Shared, ordered record of collaborator calls as ``(event, job_id)``."""

    events: list[tuple[str, str]] = field(default_factory=list)

    def record(self, event: str, job_id: str) -> None:
        self.events.append((event, job_id))

    def events_for(self, job_id: str) -> list[str]:
        return [name for (name, jid) in self.events if jid == job_id]


class _FakeContext:
    """Minimal stand-in for a Playwright BrowserContext/Page pair."""

    async def new_page(self):
        return object()  # the adapter fakes ignore the page entirely

    async def close(self) -> None:
        return None


class _FakeSessionManager:
    """Returns a fake context regardless of browser/platform."""

    async def new_context(self, browser, platform: str):
        return _FakeContext()


class _FakeTracker:
    """Records dedup checks and seeds the cap count; writes are collected.

    ``duplicate_ids`` is the set of job ids for which ``has_applied`` returns
    True. ``start_count`` is the value ``count_applied_today`` returns, letting a
    scenario start a platform already at/over its cap.
    """

    def __init__(self, log: _EventLog, duplicate_ids: set[str], start_count: int) -> None:
        self._log = log
        self._duplicate_ids = duplicate_ids
        self._start_count = start_count
        self.written: list = []

    def count_applied_today(self, platform: str) -> int:
        return self._start_count

    def has_applied(self, job_id: str) -> bool:
        self._log.record("dedup", job_id)
        return job_id in self._duplicate_ids

    def write(self, record) -> None:
        self.written.append(record)


class _FakeResumeTailor:
    """Records a tailor call and returns a tailored path with no fallback."""

    def __init__(self, log: _EventLog) -> None:
        self._log = log

    def tailor(self, listing: JobListing) -> tuple[Path, bool]:
        self._log.record("tailor", listing.job_id)
        return Path(f"tailored-{listing.job_id}.docx"), False


class _FakeAdapter:
    """Fake PlatformAdapter yielding the generated listings and recording apply."""

    name = PLATFORM
    login_url = "https://example.test/login"

    def __init__(self, log: _EventLog, specs: list[_ListingSpec]) -> None:
        self._log = log
        self._specs = specs

    async def is_authenticated(self, page) -> bool:
        return True

    async def search(self, page, prefs: SearchPrefs) -> AsyncIterator[JobListing]:
        for spec in self._specs:
            yield JobListing(
                url=f"https://example.test/jobs/{spec.job_id}",
                job_id=spec.job_id,
                title=f"Role {spec.job_id}",
                company=f"Company {spec.job_id}",
                description="Build things with Python and Playwright.",
            )

    def parse_job_id(self, url: str) -> str:
        # Ids were embedded in the url by ``search`` -> recover the trailing id.
        return url.rsplit("/", 1)[-1]

    async def apply(self, page, listing: JobListing, resume_path: Path) -> ApplyOutcome:
        self._log.record("apply", listing.job_id)
        return ApplyOutcome.APPLIED


def _config() -> Config:
    """A minimal Config; caps are injected explicitly on the engine."""
    return Config(
        platforms=[PLATFORM],
        search_preferences=SearchPrefs(keywords=["python"]),
        daily_caps={PLATFORM: 0},  # overridden by the engine ``caps`` argument
        recruiter_domains=[],
        phrase_patterns={},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.test",
        imap_port=993,
    )


def _assert_subsequence(order: list[str], events: list[str], job_id: str) -> None:
    """Assert ``order`` appears as a subsequence of ``events`` for ``job_id``."""
    pos = 0
    for name in events:
        if pos < len(order) and name == order[pos]:
            pos += 1
    assert pos == len(order), (
        f"for {job_id!r} expected events {order} as a subsequence of {events}"
    )


# ---------------------------------------------------------------------------
# The property.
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
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    specs=_scenarios(),
    cap=st.integers(min_value=0, max_value=12),
    start_count=st.integers(min_value=0, max_value=12),
)
def test_tailor_runs_after_dedup_and_cap_and_before_apply(
    monkeypatch, specs, cap, start_count
):
    """tailor() runs after dedup+cap and before apply; never for dup/capped.

    Feature: job-application-automation, Property 20: Resume tailoring ordering
    Validates: Requirements 11.2
    """
    # Patch the engine's humanized inter-application sleep to a no-op so the
    # 7-18s delay does not run for every applied listing.
    async def _no_delay(*args, **kwargs):
        return 0.0

    monkeypatch.setattr(engine_mod, "humanized_delay", _no_delay)

    log = _EventLog()
    duplicate_ids = {s.job_id for s in specs if s.kind == "duplicate"}

    tracker = _FakeTracker(log, duplicate_ids, start_count)
    tailor = _FakeResumeTailor(log)
    adapter = _FakeAdapter(log, specs)

    scraper = Scraper_Engine(
        config=_config(),
        session_manager=_FakeSessionManager(),
        llm=_ApproveLLM(),
        tracker=tracker,
        resume_tailor=tailor,
        browser=None,
        registry={PLATFORM: adapter},
        caps={PLATFORM: cap},
    )

    import asyncio

    results = asyncio.run(scraper.process_all())

    # Replay the engine's own gating to classify, per listing, whether it should
    # have been applied to. The engine checks dedup first (skip duplicates), then
    # the cap (break once applied_today >= cap). ``applied_today`` starts at
    # ``start_count`` and increments on each APPLIED listing; a cap break stops
    # processing the rest of the platform entirely.
    applied_expected: set[str] = set()
    blocked_expected: set[str] = set()  # duplicates OR cap-blocked -> no tailor/apply
    applied_today = start_count
    capped_out = False
    for spec in specs:
        if capped_out:
            # Once the cap breaks, the loop ends: remaining listings are never
            # even dedup-checked. They must show no tailor/apply event.
            blocked_expected.add(spec.job_id)
            continue
        if spec.kind == "duplicate":
            blocked_expected.add(spec.job_id)
            continue
        if applied_today >= cap:
            # Cap reached: the engine breaks here; this and all later listings
            # are blocked.
            capped_out = True
            blocked_expected.add(spec.job_id)
            continue
        # A new, non-duplicate listing with room under the cap -> applied.
        applied_expected.add(spec.job_id)
        applied_today += 1

    # 1) Every applied listing shows dedup -> tailor -> apply, in that order.
    for job_id in applied_expected:
        events = log.events_for(job_id)
        assert "tailor" in events, f"{job_id!r} should have been tailored"
        assert "apply" in events, f"{job_id!r} should have been applied"
        _assert_subsequence(["dedup", "tailor", "apply"], events, job_id)

    # 2) No duplicate or cap-blocked listing is tailored or applied.
    for job_id in blocked_expected:
        events = log.events_for(job_id)
        assert "tailor" not in events, (
            f"{job_id!r} was blocked (duplicate/cap) but was tailored: {events}"
        )
        assert "apply" not in events, (
            f"{job_id!r} was blocked (duplicate/cap) but was applied: {events}"
        )

    # 3) Cross-check against the engine's own applied counter.
    assert results.applied == len(applied_expected)
