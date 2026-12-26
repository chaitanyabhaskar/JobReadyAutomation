"""Unit tests for the dedicated Naukri Q&A chatbot agent."""

from __future__ import annotations

import asyncio
from typing import Any

from jobtool.core.manual_apply_pipeline import ManualApplyPipeline, ManualQueueItem
from jobtool.core.models import Config, SearchPrefs, Secrets
from jobtool.core.naukri_agent import (
    NaukriChatbotAgent,
    _extract_latest_question_from_lines,
    _pick_matching_option,
)
from jobtool.io.layout import Layout


class _FakeLocator:
    def __init__(self, *, count: int = 0, text: str = "", href: str | None = None) -> None:
        self._count = count
        self._text = text
        self._href = href
        self.first = self
        self.last = self

    async def count(self) -> int:
        return self._count

    async def inner_text(self) -> str:
        return self._text

    async def get_attribute(self, name: str) -> str | None:
        return self._href if name == "href" else None

    async def click(self, timeout: int = 0) -> None:  # noqa: ARG002
        return None


class _FakePage:
    def __init__(
        self,
        *,
        bodies: list[str] | None = None,
        drawers: list[dict[str, Any]] | None = None,
        captcha_frames: int = 0,
        external_href: str | None = None,
    ) -> None:
        self._bodies = list(bodies or [""])
        self._drawers = list(drawers or [{"found": False}])
        self._captcha_frames = captcha_frames
        self._external_href = external_href
        self.typed: list[str] = []
        self.clicked_options: list[str] = []
        self.save_clicks: int = 0

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "body":
            text = self._bodies[0] if len(self._bodies) == 1 else self._bodies[0]
            return _FakeLocator(count=1, text=text)
        if "iframe" in selector:
            return _FakeLocator(count=self._captcha_frames)
        return _FakeLocator(count=0)

    def get_by_role(self, role: str, name: Any = None) -> _FakeLocator:  # noqa: ARG002
        if role == "link" and self._external_href:
            return _FakeLocator(count=1, href=self._external_href)
        return _FakeLocator(count=0)

    async def wait_for_timeout(self, ms: int) -> None:  # noqa: ARG002
        return None

    async def evaluate(self, script: str) -> dict[str, Any]:  # noqa: ARG002
        if len(self._drawers) > 1:
            return self._drawers.pop(0)
        return self._drawers[0]

    def advance_body(self, text: str) -> None:
        self._bodies = [text]


class _TestAgent(NaukriChatbotAgent):
    """Subclass overriding low-level DOM interactions to test the state machine cleanly."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.type_ok = True
        self.option_ok = True
        self.save_ok = True
        self.on_save_body: str | None = None

    async def _type_into_drawer(self, page: Any, answer: str) -> bool:
        if not self.type_ok:
            return False
        page.typed.append(answer)
        return True

    async def _click_option(self, page: Any, option_label: str) -> bool:
        if not self.option_ok:
            return False
        page.clicked_options.append(option_label)
        return True

    async def _click_save(self, page: Any) -> bool:
        if not self.save_ok:
            return False
        page.save_clicks += 1
        if self.on_save_body is not None:
            page.advance_body(self.on_save_body)
        return True


_FACTS = {
    "first_name": "Chaitanya",
    "last_name": "Chalapaka",
    "full_name": "Chaitanya Chalapaka",
    "email": "me@example.com",
    "phone": "+91 9000000000",
    "current_company": "Infor",
    "location": "Hyderabad, India",
}
_QA = {
    "total_experience_years": "3",
    "java_experience_years": "3",
    "python_experience_years": "3",
    "notice_period": "30 days",
    "current_ctc_lpa": "20",
    "expected_ctc_lpa": "20",
    "willing_to_relocate": "Yes",
    "default_yes_no": "Yes",
}


def test_pick_matching_option_variants() -> None:
    assert _pick_matching_option("Yes", ["No", "yes"]) == "yes"
    assert _pick_matching_option("3", ["0-2 years", "3 years", "5+ years"]) == "3 years"
    assert _pick_matching_option("30 days", ["15 Days or less", "30 Days or less", "60 Days"]) == "30 Days or less"
    assert _pick_matching_option("30 days", ["Immediate", "1 Month", "2 Months"]) == "1 Month"
    assert _pick_matching_option("9", ["1 Month", "2 Months"]) is None


def test_extract_latest_question_ignores_chrome_and_prior_answers() -> None:
    lines = [
        "Hi Chaitanya, answer a few questions",
        "How many years of experience do you have in Python?",
        "3",
        "What is your current notice period?",
        "Skip this question",
        "Type message here...",
        "Save",
    ]
    assert _extract_latest_question_from_lines(lines, {"3"}) == "What is your current notice period?"
    assert (
        _extract_latest_question_from_lines(
            [
                "Hi CHAITANYA BHASKAR CHALAPAKA, thank you for showing interest. "
                "Kindly answer all the recruiter's questions to successfully apply for the job."
            ],
            set(),
        )
        == ""
    )


def test_agent_captcha_and_already_applied_and_external_redirect() -> None:
    agent = _TestAgent(facts=_FACTS, questionnaire_answers=_QA)

    res_cap = asyncio.run(
        agent.run_on_page(_FakePage(captcha_frames=1), job_title="SDE", company="Acme", submit=True)
    )
    assert res_cap.status == "CAPTCHA_BLOCKED"
    assert res_cap.captcha_detected is True

    res_done = asyncio.run(
        agent.run_on_page(
            _FakePage(bodies=["You have already applied to this job"]),
            job_title="SDE",
            company="Acme",
            submit=True,
        )
    )
    assert res_done.status == "SUBMITTED"

    res_ext = asyncio.run(
        agent.run_on_page(
            _FakePage(external_href="https://careers.acme.com/job/1"),
            job_title="SDE",
            company="Acme",
            submit=True,
        )
    )
    assert res_ext.status == "PREFILLED_NEEDS_REVIEW"
    assert "external_company_site_redirect" in res_ext.unanswered


def test_agent_qa_submit_and_review_only_modes() -> None:
    # Review-only (submit=False): fills Python=3, stops before Save.
    page_rev = _FakePage(
        bodies=["Generative AI Engineer - Easemytrip"],
        drawers=[
            {
                "found": True,
                "question": "How many years of experience do you have in Python?",
                "options": [],
                "lines": ["How many years of experience do you have in Python?", "Save"],
            }
        ],
    )
    agent_rev = _TestAgent(facts=_FACTS, questionnaire_answers=_QA)
    res_rev = asyncio.run(
        agent_rev.run_on_page(page_rev, job_title="Generative AI Engineer", company="Easemytrip", submit=False)
    )
    assert res_rev.status == "PREFILLED_NEEDS_REVIEW"
    assert page_rev.typed == ["3"]
    assert page_rev.save_clicks == 0

    # Auto-submit (submit=True): answers Python=3, clicks option for notice period, submits.
    page_sub = _FakePage(
        bodies=["Generative AI Engineer - Easemytrip"],
        drawers=[
            # initial check
            {
                "found": True,
                "question": "How many years of experience do you have in Python?",
                "options": [],
                "lines": [],
            },
            # loop step 1
            {
                "found": True,
                "question": "How many years of experience do you have in Python?",
                "options": [],
                "lines": [],
            },
            # loop step 2 (notice period with chips)
            {
                "found": True,
                "question": "What is your notice period?",
                "options": ["15 Days", "1 Month", "2 Months"],
                "lines": [],
            },
            # drawer closed after save
            {"found": False},
        ],
    )
    agent_sub = _TestAgent(facts=_FACTS, questionnaire_answers=_QA)
    agent_sub.on_save_body = "You have successfully applied to Generative AI Engineer"
    res_sub = asyncio.run(
        agent_sub.run_on_page(page_sub, job_title="Generative AI Engineer", company="Easemytrip", submit=True)
    )
    assert res_sub.status == "SUBMITTED"
    assert res_sub.filled["How many years of experience do you have in Python?"] == "3"
    assert page_sub.save_clicks >= 1


def test_agent_stops_on_unverified_skill_and_nda_questions() -> None:
    for q in (
        "How many years of experience do you have in LangChain and Pinecone?",
        "Please review the NDA and type your full name to agree",
    ):
        page = _FakePage(
            bodies=["Role details"],
            drawers=[{"found": True, "question": q, "options": [], "lines": [q]}],
        )
        agent = _TestAgent(facts=_FACTS, questionnaire_answers=_QA, llm=None)
        res = asyncio.run(agent.run_on_page(page, job_title="GenAI", company="Acme", submit=True))
        assert res.status == "PREFILLED_NEEDS_REVIEW"
        assert page.typed == []
        assert page.save_clicks == 0
        assert res.unanswered


def test_handle_naukri_manual_respects_explicit_no_submit_override(tmp_path, monkeypatch) -> None:
    captured: dict[str, bool] = {}

    class _SpyAgent:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def run_on_page(self, _page: Any, *, job_title: str, company: str, submit: bool) -> Any:  # noqa: ARG002
            captured["submit"] = submit
            from jobtool.core.naukri_agent import NaukriAgentResult

            return NaukriAgentResult(status="PREFILLED_NEEDS_REVIEW", note="spy")

    monkeypatch.setattr("jobtool.core.naukri_agent.NaukriChatbotAgent", _SpyAgent)

    cfg = Config(
        platforms=["naukri"],
        search_preferences=SearchPrefs(keywords=["java"], locations=["India"], experience_years=3),
        daily_caps={"naukri": 10},
        recruiter_domains=["naukri.com"],
        phrase_patterns={"VIEWED": ["viewed"]},
        base_resume_path=str(tmp_path / "base.docx"),
        resume_output_folder=str(tmp_path / "out"),
        imap_host="imap.example.com",
        imap_port=993,
        naukri_qa_auto_submit=True,
    )
    pipeline = ManualApplyPipeline(cfg, Secrets("me@example.com", "pw"), layout=Layout(tmp_path).ensure_dirs(), llm=None)
    item = ManualQueueItem(
        job_id="120525010837",
        source="naukri_manual",
        priority=3,
        company="Easemytrip",
        title="Generative AI Engineer",
        location="Gurugram",
        url="https://www.naukri.com/job-listings-120525010837",
        resume_path="",
    )

    # Explicit naukri_submit=False MUST override config.naukri_qa_auto_submit=True (--no-submit).
    asyncio.run(pipeline._handle_naukri_manual(object(), item, submit=False, naukri_submit=False))
    assert captured["submit"] is False

    # Cron mode (naukri_submit=None, submit=False) MUST inherit config.naukri_qa_auto_submit=True.
    asyncio.run(pipeline._handle_naukri_manual(object(), item, submit=False, naukri_submit=None))
    assert captured["submit"] is True
