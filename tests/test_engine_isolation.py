"""Property test for the Scraper_Engine's continue-on-failure isolation.

Feature: job-application-automation, Property 2: Continue-on-failure isolation

This exercises :meth:`jobtool.core.scraper_engine.Scraper_Engine.process_all` as a
whole-Run driver and verifies the core resilience invariant of the design: a
per-platform fault NEVER aborts the Run.

Property 2
----------
*For any* list of Supported_Platforms and *any* subset of them that fault during
a Run -- whether the fault is a session fault (the ``is_authenticated`` probe
reporting an expired/rejected session, or the Session_Manager raising
:class:`NoSessionError` because no saved session exists) or a selector/navigation
:class:`AdapterError` raised from ``search`` -- then:

  1. ``process_all`` returns a :class:`RunResults` and never raises for a
     per-platform fault (Req 9.3);
  2. every faulting platform is marked Degraded, i.e. it appears in
     ``results.degraded``, with exactly one :class:`AlertRequest` carrying the
     right :class:`AlertKind` (``SESSION_EXPIRY`` for a session fault per Req 1.5,
     ``WARNING`` for an ``AdapterError`` per Req 9.2) and a best-effort debug
     screenshot path (Req 9.2); and
  3. every non-faulting platform is still fully processed -- its single listing
     is scanned and APPLIED, contributing an applied record and the scanned/
     applied increments (Req 9.3: the Run continues with the remaining
     platforms).

The engine is driven entirely with injected fakes: a registry of fake adapters
(a Hypothesis-chosen subset of which fault), a fake Session_Manager that either
hands back a fake context/page or raises :class:`NoSessionError`, a fake Tracker
that records writes in memory, and a fake Resume_Tailor. A fake page implements
``screenshot(...)`` and the Layout points at a temp directory so the best-effort
screenshot capture succeeds instead of erroring.

**Validates: Requirements 1.5, 9.2, 9.3**
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import AsyncIterator, List

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

# Make ``src/`` importable (mirrors tests/conftest.py; harmless if already set).
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from jobtool.adapters.base import AdapterError
from jobtool.core.models import (
    ApplicationRecord,
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Status,
)
from jobtool.core.scraper_engine import AlertKind, RunResults, Scraper_Engine
from jobtool.core.session_manager import NoSessionError
from jobtool.io.layout import Layout


# ---------------------------------------------------------------------------
# Fault model: how each platform behaves this Run.
# ---------------------------------------------------------------------------


class Fault(str, Enum):
    """How a fake platform behaves during ``process_all``.

    ``OK`` platforms yield one listing and apply it (APPLIED). The three fault
    variants each exercise a distinct path into the engine's degraded handler:

      * ``SESSION_EXPIRED`` -- ``is_authenticated`` returns ``False`` so the engine
        raises :class:`SessionExpired` (Req 1.5) -> SESSION_EXPIRY.
      * ``NO_SESSION`` -- the Session_Manager raises :class:`NoSessionError` when
        opening the context (no saved session, Req 1.3) -> SESSION_EXPIRY.
      * ``ADAPTER_ERROR`` -- ``search`` raises :class:`AdapterError`
        (selector/navigation fault, Req 9.2) -> WARNING.
    """

    OK = "OK"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    NO_SESSION = "NO_SESSION"
    ADAPTER_ERROR = "ADAPTER_ERROR"


_SESSION_FAULTS = {Fault.SESSION_EXPIRED, Fault.NO_SESSION}
_FAULTS = {Fault.SESSION_EXPIRED, Fault.NO_SESSION, Fault.ADAPTER_ERROR}


# ---------------------------------------------------------------------------
# Fakes.
# ---------------------------------------------------------------------------


class FakePage:
    """Minimal stand-in for a Playwright page that supports ``screenshot``.

    The engine's best-effort screenshot capture calls ``await page.screenshot(
    path=...)``; this writes a tiny file at ``path`` so the capture succeeds and
    the Degraded path records a real screenshot path (Req 9.2).
    """

    def __init__(self) -> None:
        self.screenshot_calls: list[str] = []

    async def screenshot(self, *, path: str) -> None:
        self.screenshot_calls.append(path)
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\n fake")


class FakeContext:
    """Fake browser context: hands out a :class:`FakePage` and closes cleanly."""

    def __init__(self) -> None:
        self.page = FakePage()
        self.closed = False

    async def new_page(self) -> FakePage:
        return self.page

    async def close(self) -> None:
        self.closed = True


class FakeSessionManager:
    """Fake Session_Manager driving the ``new_context`` outcome per platform.

    For a platform whose fault is ``NO_SESSION`` it raises :class:`NoSessionError`
    (as the real manager does when no Storage_State exists); otherwise it returns
    a fresh :class:`FakeContext`. The ``browser`` argument is ignored.
    """

    def __init__(self, faults: dict[str, Fault]) -> None:
        self._faults = faults
        self.contexts: dict[str, FakeContext] = {}

    async def new_context(self, browser, platform: str) -> FakeContext:
        if self._faults.get(platform) is Fault.NO_SESSION:
            raise NoSessionError(platform, Path(f"state/{platform}.json"))
        context = FakeContext()
        self.contexts[platform] = context
        return context


class FakeTracker:
    """In-memory Tracker: records writes, no dedup/cap collisions for this test.

    ``count_applied_today`` returns 0 so the Daily_Cap never blocks an OK
    platform's single listing, and ``has_applied`` returns ``False`` so dedup
    never short-circuits it. Writes are captured in :attr:`records` so the test
    can assert the per-platform applied records.
    """

    def __init__(self) -> None:
        self.records: list[ApplicationRecord] = []

    def count_applied_today(self, platform: str) -> int:
        return 0

    def has_applied(self, job_id: str) -> bool:
        return False

    def write(self, record: ApplicationRecord) -> None:
        self.records.append(record)


class FakeResumeTailor:
    """Fake Resume_Tailor: returns a deterministic path, never falls back."""

    def tailor(self, listing: JobListing) -> tuple[Path, bool]:
        return Path(f"resume_{listing.job_id}.docx"), False


class FakeAdapter:
    """Fake platform adapter whose per-method behavior is driven by its fault.

    An ``OK`` adapter authenticates, yields exactly one listing from ``search``,
    and applies it as APPLIED. A ``SESSION_EXPIRED`` adapter reports an invalid
    session from ``is_authenticated`` (the engine turns that into a
    :class:`SessionExpired`). An ``ADAPTER_ERROR`` adapter authenticates fine but
    raises :class:`AdapterError` from ``search`` (a selector/navigation fault).
    ``NO_SESSION`` adapters never get this far -- the Session_Manager fails first.
    """

    login_url = "https://example.test/login"

    def __init__(self, name: str, fault: Fault) -> None:
        self.name = name
        self.fault = fault

    async def is_authenticated(self, page) -> bool:
        return self.fault is not Fault.SESSION_EXPIRED

    async def search(self, page, prefs: SearchPrefs) -> AsyncIterator[JobListing]:
        if self.fault is Fault.ADAPTER_ERROR:
            raise AdapterError(f"selector/navigation fault on {self.name}")
        yield JobListing(
            url=f"https://{self.name}.test/jobs/{self.name}-1",
            job_id=f"{self.name}-1",
            title=f"{self.name} Engineer",
            company=f"{self.name} Co",
            description="python backend",
        )

    def parse_job_id(self, url: str) -> str:
        return url.rsplit("/", 1)[-1]

    async def apply(self, page, listing: JobListing, resume_path: Path) -> ApplyOutcome:
        return ApplyOutcome.APPLIED


# ---------------------------------------------------------------------------
# Builders.
# ---------------------------------------------------------------------------


def _make_config(platforms: list[str]) -> Config:
    """A Config whose ``platforms`` is the drawn list; caps are generous."""
    return Config(
        platforms=list(platforms),
        search_preferences=SearchPrefs(keywords=["python"], locations=["Remote"]),
        daily_caps={p: 100 for p in platforms},
        recruiter_domains=[],
        phrase_patterns={},
        base_resume_path="base_resume.docx",
        resume_output_folder="resume/tailored",
        imap_host="imap.example.test",
        imap_port=993,
    )


def _build_engine(
    platforms: list[str], faults: dict[str, Fault], app_root: Path
) -> tuple[Scraper_Engine, FakeTracker, FakeSessionManager]:
    """Wire a Scraper_Engine over the fakes for the given platforms/faults."""
    registry = {name: FakeAdapter(name, faults[name]) for name in platforms}
    tracker = FakeTracker()
    sessions = FakeSessionManager(faults)
    engine = Scraper_Engine(
        config=_make_config(platforms),
        session_manager=sessions,
        tracker=tracker,
        resume_tailor=FakeResumeTailor(),
        browser=None,
        registry=registry,
        notifier=None,
        layout=Layout(app_root),
        llm=_ApproveLLM(),
    )
    return engine, tracker, sessions


# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# Distinct platform names (the registry/config are keyed by name, so names must
# be unique within a Run). ``unique=True`` guarantees distinctness.
_platform_names = st.lists(
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8),
    min_size=1,
    max_size=6,
    unique=True,
)

# No humanized_delay slowdown: the engine awaits ``humanized_delay()`` after each
# applied listing. Keep examples fast and deterministic by stubbing it to a
# no-op for the duration of each example (patched in the test body).



class _ApproveLLM:
    """Fake LLM fit-gate that approves every job (apply=True, confidence=1.0)."""

    class _Fit:
        apply = True
        confidence = 1.0
        reason = "approved by fake LLM"

    def score_job_fit(self, description, profile):
        return _ApproveLLM._Fit()

@pytest.mark.property
@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(data=st.data())
def test_process_all_isolates_per_platform_faults(tmp_path_factory, monkeypatch, data):
    """process_all degrades faulting platforms and still processes the rest.

    Feature: job-application-automation, Property 2: Continue-on-failure isolation
    Validates: Requirements 1.5, 9.2, 9.3
    """
    platforms = data.draw(_platform_names, label="platforms")
    # Independently assign each platform a behaviour; the faulting subset is any
    # subset (including empty and all).
    faults = {
        name: data.draw(st.sampled_from(list(Fault)), label=f"fault[{name}]")
        for name in platforms
    }

    # Neutralize the inter-application humanized pause so examples run fast and
    # deterministically without changing the control flow under test.
    async def _no_delay(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(
        "jobtool.core.scraper_engine.humanized_delay", _no_delay, raising=True
    )

    app_root = tmp_path_factory.mktemp("engine_isolation")
    engine, tracker, _sessions = _build_engine(platforms, faults, app_root)

    # (1) process_all must complete and return RunResults, never raising for a
    #     per-platform fault (Req 9.3).
    results = asyncio.run(engine.process_all())
    assert isinstance(results, RunResults)

    expected_degraded = {name for name in platforms if faults[name] in _FAULTS}
    expected_ok = [name for name in platforms if faults[name] is Fault.OK]

    # (2) The degraded set is exactly the faulting platforms (order-insensitive),
    #     with no duplicates.
    assert set(results.degraded) == expected_degraded
    assert len(results.degraded) == len(set(results.degraded))

    # Exactly one alert per degraded platform, with the right kind + a screenshot.
    alerts_by_platform = {alert.platform: alert for alert in results.alerts}
    assert len(results.alerts) == len(expected_degraded)
    assert set(alerts_by_platform) == expected_degraded
    for name in expected_degraded:
        alert = alerts_by_platform[name]
        if faults[name] in _SESSION_FAULTS:
            assert alert.kind is AlertKind.SESSION_EXPIRY
        else:  # ADAPTER_ERROR
            assert alert.kind is AlertKind.WARNING
        # Best-effort debug screenshot was captured (Req 9.2). NO_SESSION faults
        # fail before a page exists, so no screenshot is possible there.
        if faults[name] is Fault.NO_SESSION:
            assert alert.screenshot_path is None
        else:
            assert alert.screenshot_path is not None
            assert Path(alert.screenshot_path).is_file()

    # (3) Every non-faulting platform was fully processed: one scanned + one
    #     APPLIED applied record each; the counters reflect only the OK platforms.
    assert results.scanned == len(expected_ok)
    assert results.applied == len(expected_ok)
    assert results.skipped == 0

    applied_records = [r for r in tracker.records if r.status is Status.APPLIED]
    assert len(applied_records) == len(expected_ok)
    applied_platforms = {r.platform for r in applied_records}
    assert applied_platforms == set(expected_ok)
    for record in applied_records:
        assert record.unique_job_id == f"{record.platform}-1"
        assert record.resume_reference == f"resume_{record.platform}-1.docx"
        assert record.resume_fallback is False

    # A faulting platform must never have produced an applied record.
    assert not (applied_platforms & expected_degraded)
