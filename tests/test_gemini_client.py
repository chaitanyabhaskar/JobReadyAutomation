"""Unit tests for GeminiClient, pan-India Naukri locations, and blocked_companies."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

import pytest

from jobtool.adapters.naukri import NaukriAdapter
from jobtool.core import scraper_engine as engine_mod
from jobtool.core.llm import (
    GEMINI_API_KEY_ENV,
    GEMINI_MODEL_ENV,
    GOOGLE_API_KEY_ENV,
    GeminiClient,
    LLMUnavailable,
    _extract_gemini_text,
    _parse_retry_seconds,
)
from jobtool.core.models import (
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Status,
)
from jobtool.core.scraper_engine import Scraper_Engine
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout


def test_parse_retry_seconds_supports_gemini_formats() -> None:
    assert _parse_retry_seconds('{"details":[{"retryDelay":"12.5s"}]}') == 12.5
    assert _parse_retry_seconds("Please retry in 500ms.") == 0.5
    assert _parse_retry_seconds("Please retry in 3.2s.") == 3.2
    assert _parse_retry_seconds("no hint", retry_after_header="9") == 9.0
    assert _parse_retry_seconds("no hint") is None


def test_extract_gemini_text_skips_thought_parts() -> None:
    raw = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal reasoning"},
                            {"text": '{"apply": true, '},
                            {"text": '"confidence": 0.9, "reason": "fintech match"}'},
                        ]
                    }
                }
            ]
        }
    )
    assert _extract_gemini_text(raw) == '{"apply": true, "confidence": 0.9, "reason": "fintech match"}'


def test_gemini_client_missing_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GEMINI_API_KEY_ENV, raising=False)
    monkeypatch.delenv(GOOGLE_API_KEY_ENV, raising=False)
    client = GeminiClient()
    assert client.available is False
    with pytest.raises(LLMUnavailable, match="GEMINI_API_KEY"):
        client.score_job_fit("Backend Engineer", "Java Spring Boot")


def test_gemini_client_request_uses_header_and_parses_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GEMINI_API_KEY_ENV, "test-secret-gemini-key")
    monkeypatch.setenv(GEMINI_MODEL_ENV, "gemini-2.5-flash")

    captured: list[tuple[str, dict[str, str], dict]] = []
    responses = [
        json.dumps({"candidates": [{"content": {"parts": [{"text": '{"apply": true, "confidence": 0.88, "reason": "fintech Java backend"}'}]}}]}),
        json.dumps({"candidates": [{"content": {"parts": [{"text": "[2, 0, 1]"}]}}]}),
        json.dumps({"candidates": [{"content": {"parts": [{"text": "java, spring boot, kafka"}]}}]}),
    ]

    class _Resp:
        def __init__(self, body: str) -> None:
            self._body = body.encode("utf-8")

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _fake_urlopen(req, timeout=30.0):
        headers = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8"))
        captured.append((req.full_url, headers, body))
        return _Resp(responses[len(captured) - 1])

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    client = GeminiClient()
    assert client.available is True
    fit = client.score_job_fit("Java backend at Razorpay", "3y Java")
    assert fit.apply is True and fit.confidence == 0.88
    assert client.rank_resume_blocks(["a", "b", "c"], "Java") == [2, 0, 1]
    assert client.extract_keywords("Java Spring Boot Kafka") == ["java", "spring boot", "kafka"]

    # API key must be in header, never query string.
    for url, headers, _body in captured:
        assert "test-secret-gemini-key" not in url
        assert headers.get("x-goog-api-key") == "test-secret-gemini-key"
        assert "generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent" in url
    assert captured[0][2]["generationConfig"]["responseMimeType"] == "application/json"
    assert captured[1][2]["generationConfig"]["responseMimeType"] == "application/json"


def test_naukri_effective_locations_pan_india() -> None:
    assert NaukriAdapter._effective_locations(["India"]) == []
    assert NaukriAdapter._effective_locations(["Anywhere in India"]) == []
    assert NaukriAdapter._effective_locations([]) == []
    assert NaukriAdapter._effective_locations(["Bengaluru", "Remote"]) == ["Bengaluru", "Remote"]


def test_engine_skips_blocked_companies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_delay(*_a, **_k) -> float:
        return 0.0

    monkeypatch.setattr(engine_mod, "humanized_delay", _no_delay)

    layout = Layout(tmp_path).ensure_dirs()
    tracker = Tracker(layout)
    listings = [
        JobListing("https://naukri.com/job-infor-1", "infor-1", "Backend Engineer", "Infor India", "Java 2-5 yrs"),
        JobListing("https://naukri.com/job-rp-1", "rp-1", "Backend Engineer", "Razorpay", "Java 2-5 yrs"),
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

    class _ApproveLLM:
        def __init__(self) -> None:
            self.calls = 0

        def score_job_fit(self, _desc, _profile):
            self.calls += 1

            class _Fit:
                apply = True
                confidence = 0.9
                reason = "product fintech match"

            return _Fit()

    cfg = Config(
        platforms=["naukri"],
        search_preferences=SearchPrefs(keywords=["fintech java"], locations=["India"], experience_years=3),
        daily_caps={"naukri": 10},
        recruiter_domains=["naukri.com"],
        phrase_patterns={"VIEWED": ["viewed"]},
        base_resume_path="base.docx",
        resume_output_folder=str(tmp_path / "out"),
        imap_host="imap.example.com",
        imap_port=993,
        blocked_companies=["Infor", "Infosys"],
    )
    llm = _ApproveLLM()
    engine = Scraper_Engine(
        cfg, _Sessions(), tracker, _Tailor(), registry={"naukri": _Adapter()}, layout=layout, llm=llm
    )
    res = asyncio.run(engine.process_all())
    assert res.applied == 1
    assert llm.calls == 1
    applied = [r for r in tracker.read_all() if r.status is Status.APPLIED]
    assert [r.unique_job_id for r in applied] == ["rp-1"]
