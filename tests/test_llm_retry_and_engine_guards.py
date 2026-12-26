"""Unit tests for LLM retry parsing, Tracker company caps, and engine anti-spam guards."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import AsyncIterator

from jobtool.core import scraper_engine as engine_mod
from jobtool.core.llm import _parse_retry_seconds
from jobtool.core.models import (
    ApplicationRecord,
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Status,
)
from jobtool.core.scraper_engine import Scraper_Engine
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout


def test_parse_retry_seconds_handles_formats() -> None:
    assert _parse_retry_seconds("Please try again in 1.25s.") == 1.25
    assert _parse_retry_seconds("Please try again in 450ms.") == 0.45
    assert _parse_retry_seconds("Please try again in 2m.") == 120.0
    assert _parse_retry_seconds("no hint here", retry_after_header="7.5") == 7.5
    assert _parse_retry_seconds("no hint here", retry_after_header=None) is None


def test_tracker_company_cap_and_has_seen(tmp_path: Path) -> None:
    tracker = Tracker(Layout(tmp_path).ensure_dirs())
    now = datetime.now().astimezone()
    recent = (now - timedelta(days=5)).isoformat()
    old = (now - timedelta(days=45)).isoformat()

    tracker.write(
        ApplicationRecord("Java Developer", "Infosys Limited", "naukri", "j1", recent, Status.APPLIED, "r1", False)
    )
    tracker.write(
        ApplicationRecord("Backend Engineer", "Oracle", "naukri", "j2", old, Status.VIEWED, "r2", False)
    )
    tracker.write(
        ApplicationRecord("Java Developer", "Acme", "naukri", "j3", recent, Status.SKIPPED_NOT_FIT, "", False)
    )
    tracker.write(
        ApplicationRecord("Java Dev", "Confidential", "naukri", "j4", recent, Status.APPLIED, "r4", False)
    )

    assert tracker.count_applied_for_company("Infosys", within_days=30) == 1
    assert tracker.count_applied_for_company("Oracle", within_days=30) == 0
    assert tracker.count_applied_for_company("Oracle", within_days=0) == 1
    # Anonymous companies do not collide
    assert tracker.count_applied_for_company("Confidential", within_days=30) == 0
    # Duplicate normalized title check
    assert tracker.has_applied_company_title("Infosys", "Java Developer (2-9 y)", within_days=30) is True
    assert tracker.has_applied_company_title("Infosys", "Python Developer", within_days=30) is False
    # has_seen includes SKIPPED_NOT_FIT, whereas has_applied does not
    assert tracker.has_seen("j3") is True
    assert tracker.has_applied("j3") is False


def test_engine_blocks_multi_role_company_spam_and_re_evaluation(tmp_path: Path, monkeypatch) -> None:
    async def _no_delay(*_a, **_k) -> float:
        return 0.0

    monkeypatch.setattr(engine_mod, "humanized_delay", _no_delay)

    layout = Layout(tmp_path).ensure_dirs()
    tracker = Tracker(layout)
    # Pre-seed an already-rejected listing and an already-applied company (CGI).
    now = datetime.now().astimezone().isoformat()
    tracker.write(
        ApplicationRecord("Old Reject", "BetaCorp", "naukri", "seen-99", now, Status.SKIPPED_NOT_FIT, "", False)
    )
    tracker.write(
        ApplicationRecord("Java API Developer", "CGI", "naukri", "cgi-old", now, Status.APPLIED, "r.docx", False)
    )

    listings = [
        # Already seen -> must NOT hit LLM or write another row
        JobListing("https://naukri.com/job-seen-99", "seen-99", "Backend Engineer", "BetaCorp", "Java 3-5 yrs"),
        # Same company CGI (already applied) -> blocked by company cap
        JobListing("https://naukri.com/job-cgi-2", "cgi-2", "Python Developer", "CGI India", "Python 3-5 yrs"),
        # Wrong seniority -> blocked by pre-LLM guard without calling LLM
        JobListing("https://naukri.com/job-sr-1", "sr-1", "Senior Software Engineer", "DeltaCo", "Java 3-5 yrs"),
        # Two valid roles at Acme -> only the FIRST should be applied!
        JobListing("https://naukri.com/job-acme-1", "acme-1", "Backend Engineer", "Acme", "Java 2-5 yrs"),
        JobListing("https://naukri.com/job-acme-2", "acme-2", "Python Engineer", "Acme Limited", "Python 2-5 yrs"),
    ]

    class _Adapter:
        name = "naukri"
        login_url = "https://example.test/login"

        async def is_authenticated(self, _page) -> bool:
            return True

        async def search(self, _page, _prefs) -> AsyncIterator[JobListing]:
            for item in listings:
                yield item

        def parse_job_id(self, url: str) -> str:
            return url.rsplit("job-", 1)[-1]

        async def fetch_description(self, _page, listing: JobListing) -> str:
            return listing.description

        async def apply(self, _page, _listing: JobListing, _resume_path: Path) -> ApplyOutcome:
            return ApplyOutcome.APPLIED

    class _Tailor:
        def tailor(self, listing: JobListing) -> tuple[Path, bool]:
            return Path(f"resume_{listing.job_id}.docx"), False

    class _Sessions:
        async def new_context(self, _b, _p):
            class _Ctx:
                async def new_page(self):
                    return object()

                async def close(self):
                    pass

            return _Ctx()

    class _CountingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def score_job_fit(self, _desc, _profile):
            self.calls += 1

            class _Fit:
                apply = True
                confidence = 0.9
                reason = "good mid-level backend match"

            return _Fit()

    cfg = Config(
        platforms=["naukri"],
        search_preferences=SearchPrefs(keywords=["backend"], locations=["Remote"], experience_years=3),
        daily_caps={"naukri": 10},
        recruiter_domains=["naukri.com"],
        phrase_patterns={"VIEWED": ["viewed"]},
        base_resume_path="base.docx",
        resume_output_folder=str(tmp_path / "out"),
        imap_host="imap.example.com",
        imap_port=993,
        max_applications_per_company=1,
        company_cooldown_days=30,
        skip_previously_evaluated=True,
        max_required_experience_years=4,
    )

    llm = _CountingLLM()
    engine = Scraper_Engine(
        cfg, _Sessions(), tracker, _Tailor(), registry={"naukri": _Adapter()}, layout=layout, llm=llm
    )
    results = asyncio.run(engine.process_all())

    assert results.applied == 1
    applied = [r for r in tracker.read_all() if r.status is Status.APPLIED]
    assert {r.unique_job_id for r in applied} == {"cgi-old", "acme-1"}
    # LLM called ONLY for acme-1 (seen-99, cgi-2, sr-1, and acme-2 never hit LLM!)
    assert llm.calls == 1
    # seen-99 did NOT get a duplicate row appended to tracker.csv
    assert sum(1 for r in tracker.read_all() if r.unique_job_id == "seen-99") == 1
