"""Property test for Scraper_Engine platform selection.

Feature: job-application-automation, Property 3: Only listed platforms are processed

*For any* configured ``platforms`` list and *any* set of registered adapters, the
set of platforms the :class:`~jobtool.core.scraper_engine.Scraper_Engine` actually
processes during a Run equals *exactly* the configured platforms that have a
registered adapter -- that is, ``set(config.platforms) & set(registry)`` -- and the
engine never touches a platform that is not in ``config.platforms`` (Req 2.4).

The engine resolves adapters by the platform names in ``config.platforms`` through
the injected adapter registry and is platform-agnostic: a configured platform with
no adapter is skipped (and logged), and an adapter registered for a platform that is
*not* configured is never driven. This property pins both halves of that contract:

- Every configured-and-registered platform *is* processed exactly once.
- No platform outside ``config.platforms`` is processed, even when an adapter for it
  exists in the registry.

Both :meth:`Scraper_Engine.supported_platforms` (the pure selection) and
:meth:`Scraper_Engine.process_all` (the actual drive, observed via each fake
adapter's ``searched`` flag) are checked, so selection and execution agree.

Testability
-----------
Every collaborator is injected as a fake (task-5-style injection): a fake registry
(``dict`` of platform -> fake adapter), a fake Session_Manager whose ``new_context``
returns a fake context whose ``new_page`` returns a fake page, a fake Tracker, and a
fake Resume_Tailor. Each fake adapter records whether its ``search`` was invoked,
reports itself authenticated, and yields no listings so the per-listing pipeline
stays trivial -- the Run reduces to "which platforms get driven".

**Validates: Requirements 2.4**
"""

from __future__ import annotations

from pathlib import Path
from typing import AsyncIterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.models import (
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
)
from jobtool.core.scraper_engine import Scraper_Engine

# ---------------------------------------------------------------------------
# Fakes. Each is the minimal structural stub the engine needs; none touch a
# browser, the filesystem, or the network.
# ---------------------------------------------------------------------------


class FakeAdapter:
    """A platform adapter stub that records whether ``search`` was invoked.

    ``is_authenticated`` returns ``True`` so the engine proceeds past the session
    check, and ``search`` yields no listings so the per-listing pipeline is a
    no-op -- the only observable effect of processing this platform is that
    ``searched`` flips to ``True``.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.login_url = f"https://{name}.example/login"
        self.searched = False

    async def is_authenticated(self, page) -> bool:  # noqa: ANN001 - fake page
        return True

    async def search(self, page, prefs) -> AsyncIterator[JobListing]:  # noqa: ANN001
        self.searched = True
        return
        yield  # pragma: no cover - makes this an async generator yielding nothing

    def parse_job_id(self, url: str) -> str:  # pragma: no cover - no listings
        return url

    async def apply(self, page, listing, resume_path: Path) -> ApplyOutcome:  # noqa: ANN001
        return ApplyOutcome.APPLIED  # pragma: no cover - no listings


class FakePage:
    """A no-op page; the fake adapters never touch it beyond being handed it."""


class FakeContext:
    """A browser-context stub returning a :class:`FakePage` and closing cleanly."""

    def __init__(self) -> None:
        self.closed = False

    async def new_page(self) -> FakePage:
        return FakePage()

    async def close(self) -> None:
        self.closed = True


class FakeSessionManager:
    """A Session_Manager stub: ``new_context`` records the platform and returns a context."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    async def new_context(self, browser, platform: str) -> FakeContext:  # noqa: ANN001
        self.opened.append(platform)
        return FakeContext()


class FakeTracker:
    """A Tracker stub. With no listings, only the cap-count read is reachable."""

    def count_applied_today(self, platform: str) -> int:  # pragma: no cover - no listings
        return 0

    def has_applied(self, job_id: str) -> bool:  # pragma: no cover - no listings
        return False

    def write(self, record) -> None:  # pragma: no cover - no listings
        raise AssertionError("no record should be written when no listings are yielded")


class FakeResumeTailor:
    """A Resume_Tailor stub; never reached because no listings are yielded."""

    def tailor(self, listing):  # pragma: no cover - no listings
        raise AssertionError("tailor should not be called when no listings are yielded")


# ---------------------------------------------------------------------------
# Strategies.
# ---------------------------------------------------------------------------

# A small, fixed universe of platform names so configured lists and registry
# keys overlap frequently -- exercising the intersection, the configured-but-
# unregistered case, and the registered-but-unconfigured case.
_PLATFORM_POOL = ("naukri", "linkedin", "indeed", "monster", "glassdoor")

# Configured platforms: a (deduplicated, order-preserving) subset of the pool.
_configured = st.lists(
    st.sampled_from(_PLATFORM_POOL), min_size=0, max_size=len(_PLATFORM_POOL)
)

# Registry keys: an independent subset of the pool.
_registry_keys = st.lists(
    st.sampled_from(_PLATFORM_POOL), min_size=0, max_size=len(_PLATFORM_POOL)
)


def _dedup_preserve_order(names: list[str]) -> list[str]:
    """Return ``names`` with duplicates removed, first occurrence kept."""
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _make_config(platforms: list[str]) -> Config:
    """Build a minimal valid Config carrying ``platforms`` (other fields filler)."""
    return Config(
        platforms=platforms,
        search_preferences=SearchPrefs(keywords=["python"], locations=["remote"]),
        daily_caps={name: 5 for name in _PLATFORM_POOL},
        recruiter_domains=["naukri.com", "linkedin.com"],
        phrase_patterns={},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host="imap.example.com",
        imap_port=993,
    )


# ---------------------------------------------------------------------------
# Property.
# ---------------------------------------------------------------------------


@pytest.mark.property
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(configured=_configured, registered=_registry_keys)
async def test_only_listed_platforms_are_processed(configured, registered):
    """Processed platforms == configured ∩ registered; nothing outside config.

    Feature: job-application-automation, Property 3: Only listed platforms are processed
    Validates: Requirements 2.4
    """
    configured = _dedup_preserve_order(configured)
    registered = _dedup_preserve_order(registered)

    config = _make_config(configured)
    registry = {name: FakeAdapter(name) for name in registered}
    sessions = FakeSessionManager()

    engine = Scraper_Engine(
        config=config,
        session_manager=sessions,  # type: ignore[arg-type]
        tracker=FakeTracker(),  # type: ignore[arg-type]
        resume_tailor=FakeResumeTailor(),  # type: ignore[arg-type]
        browser=None,
        registry=registry,  # type: ignore[arg-type]
    )

    expected = set(config.platforms) & set(registry)

    # Pure selection agrees with the intersection, in configured order.
    selected = engine.supported_platforms()
    assert set(selected) == expected
    assert selected == [p for p in config.platforms if p in registry]

    # Driving the Run touches exactly the expected platforms, once each.
    await engine.process_all()

    # Only expected platforms had a context opened, with no duplicates/extras.
    assert set(sessions.opened) == expected
    assert len(sessions.opened) == len(expected)

    # Observed via each adapter's search flag: an adapter was driven iff its
    # platform is in the intersection -- never a platform outside config.platforms.
    for name, adapter in registry.items():
        should_process = name in expected
        assert adapter.searched is should_process, (
            f"adapter {name!r} searched={adapter.searched}, expected {should_process}"
        )
        if name not in set(config.platforms):
            # A registered-but-unconfigured platform must never be touched.
            assert adapter.searched is False
            assert name not in sessions.opened
