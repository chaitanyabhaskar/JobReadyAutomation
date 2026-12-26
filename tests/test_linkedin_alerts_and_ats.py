"""Unit & integration tests for LinkedInAlertScanner and AtsProductScanner."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from jobtool.core.ats_scanner import (
    AtsProductScanner,
    parse_ashby_jobs,
    parse_greenhouse_jobs,
    parse_lever_jobs,
    parse_remote_feed_jobs,
    parse_smartrecruiters_jobs,
)
from jobtool.core.linkedin_alert_scanner import (
    LinkedInAlertScanner,
    parse_linkedin_alert_email,
)
from jobtool.core.models import Config, SearchPrefs, Secrets
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout


def _make_config(tmp_path: Path, **overrides) -> Config:
    base = dict(
        platforms=["naukri"],
        search_preferences=SearchPrefs(keywords=["java"], locations=["India"], experience_years=3),
        daily_caps={"naukri": 10},
        recruiter_domains=["naukri.com", "linkedin.com"],
        phrase_patterns={"VIEWED": ["viewed"]},
        base_resume_path="base.docx",
        resume_output_folder=str(tmp_path / "out"),
        imap_host="imap.example.com",
        imap_port=993,
        blocked_companies=["Infor", "Infosys"],
        confidence_threshold=0.75,
        ats_max_job_age_days=14,
        ats_max_vetted_per_run=5,
    )
    base.update(overrides)
    return Config(**base)


class _ApproveLLM:
    def __init__(self) -> None:
        self.calls = 0

    def score_job_fit(self, _desc, _profile):
        self.calls += 1

        class _Fit:
            apply = True
            confidence = 0.9
            reason = "strong mid-level product match"

        return _Fit()


class _FakeTailor:
    def tailor(self, listing):
        return Path(f"tailored_{listing.job_id}.docx"), False


class _FakeImap:
    def __init__(self, messages: dict[str, bytes]) -> None:
        self._messages = messages
        self.readonly_used = False
        self.peeks = []

    def login(self, _u, _p):
        return ("OK", [b"ok"])

    def select(self, _box="INBOX", readonly=False):
        self.readonly_used = readonly
        return ("OK", [str(len(self._messages)).encode()])

    def search(self, _cs, *_crit):
        return ("OK", [" ".join(self._messages.keys()).encode()])

    def fetch(self, uid: str, parts: str):
        self.peeks.append(parts)
        raw = self._messages.get(uid)
        return ("OK", [(b"1 (RFC822)", raw)]) if raw else ("NO", [None])

    def close(self):
        return ("OK", [b"ok"])

    def logout(self):
        return ("BYE", [b"bye"])


def test_parse_linkedin_alert_email_html_and_plain() -> None:
    html_body = """
    <html><body>
      <div>
        <a href="https://www.linkedin.com/comm/jobs/view/4123456789?trackingId=xyz">Backend Engineer - Java</a>
        <span>Razorpay · Bengaluru, India</span>
      </div>
      <div>
        <a href="https://www.linkedin.com/jobs/view/senior-dev-4987654321/">Senior Software Engineer</a>
        <span>Infosys · Pune</span>
      </div>
    </body></html>
    """
    jobs = parse_linkedin_alert_email("Your job alert", "", html_body)
    assert len(jobs) == 2
    assert jobs[0].job_id == "4123456789"
    assert jobs[0].url == "https://www.linkedin.com/jobs/view/4123456789/"
    assert jobs[0].company == "Razorpay"
    assert jobs[0].location == "Bengaluru, India"
    assert jobs[1].job_id == "4987654321"


def test_linkedin_alert_scanner_filters_and_tailors(tmp_path: Path) -> None:
    layout = Layout(tmp_path).ensure_dirs()
    msg = EmailMessage()
    msg["From"] = "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>"
    msg["Subject"] = "“java backend”: 3 new jobs"
    msg.set_content("plain fallback")
    msg.add_alternative(
        """
        <a href="https://www.linkedin.com/jobs/view/4111111111/">Backend Engineer</a>
        <span>Stripe · Bengaluru, India</span>
        <a href="https://www.linkedin.com/jobs/view/4222222222/">Backend Engineer</a>
        <span>Infor · Hyderabad, India</span>
        <a href="https://www.linkedin.com/jobs/view/4333333333/">Senior Staff Engineer</a>
        <span>CRED · Bengaluru, India</span>
        """,
        subtype="html",
    )
    imap = _FakeImap({"1": msg.as_bytes()})
    llm = _ApproveLLM()
    scanner = LinkedInAlertScanner(
        _make_config(tmp_path),
        Secrets("me@example.com", "pw"),
        tracker=Tracker(layout),
        imap_factory=lambda: imap,
        llm=llm,
        tailor=_FakeTailor(),
        layout=layout,
    )
    summary = scanner.scan()
    assert imap.readonly_used is True
    assert all("PEEK" in p for p in imap.peeks)
    assert summary.jobs_parsed == 3
    assert len(summary.vetted) == 1
    assert summary.vetted[0].company == "Stripe"
    assert summary.vetted[0].job_id == "4111111111"
    assert summary.skipped_blocked == 1  # Infor
    assert summary.skipped_level == 1    # Senior Staff
    assert Path(summary.csv_path).is_file()


def test_ats_parsers_and_scanner_end_to_end(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(days=2)).isoformat()
    old_iso = (now - timedelta(days=30)).isoformat()
    recent_ms = int((now - timedelta(days=3)).timestamp() * 1000)

    gh_payload = {
        "jobs": [
            {
                "id": 101,
                "title": "Software Engineer, Backend",
                "absolute_url": "https://boards.greenhouse.io/stripe/jobs/101",
                "location": {"name": "Bengaluru, India"},
                "content": "<p>Java and distributed systems, 2-4 years experience.</p>",
                "updated_at": recent_iso,
            },
            {
                "id": 102,
                "title": "Software Engineer, Backend",
                "absolute_url": "https://boards.greenhouse.io/stripe/jobs/102",
                "location": {"name": "San Francisco, CA"},
                "content": "<p>US only</p>",
                "updated_at": recent_iso,
            },
            {
                "id": 103,
                "title": "Backend Engineer",
                "absolute_url": "https://boards.greenhouse.io/stripe/jobs/103",
                "location": {"name": "India"},
                "content": "<p>Old posting</p>",
                "updated_at": old_iso,
            },
        ]
    }
    lv_payload = [
        {
            "id": "abc-1",
            "text": "Senior Backend Engineer",
            "hostedUrl": "https://jobs.lever.co/cred/abc-1",
            "categories": {"location": "Bengaluru, India"},
            "descriptionPlain": "5+ years Java",
            "createdAt": recent_ms,
        },
        {
            "id": "abc-2",
            "text": "Backend Engineer - Payments",
            "hostedUrl": "https://jobs.lever.co/cred/abc-2",
            "categories": {"location": "Bengaluru, India"},
            "descriptionPlain": "Java Spring Boot microservices, 2-4 years.",
            "createdAt": recent_ms,
        },
    ]
    ab_payload = {
        "jobs": [
            {
                "id": "xyz-1",
                "title": "AI Backend Engineer",
                "jobUrl": "https://jobs.ashbyhq.com/sarvam/xyz-1",
                "location": "Bengaluru, India",
                "descriptionPlain": "Python LLM APIs, 2-4 years experience.",
                "publishedAt": recent_iso,
            }
        ]
    }

    assert len(parse_greenhouse_jobs({"company": "Stripe", "slug": "stripe"}, gh_payload)) == 2
    assert len(parse_lever_jobs({"company": "CRED", "slug": "cred"}, lv_payload)) == 2
    assert len(parse_ashby_jobs({"company": "Sarvam", "slug": "sarvam"}, ab_payload)) == 1

    def _fake_fetcher(url: str):
        if "greenhouse" in url:
            return gh_payload
        if "lever" in url:
            return lv_payload
        return ab_payload

    layout = Layout(tmp_path).ensure_dirs()
    llm = _ApproveLLM()
    scanner = AtsProductScanner(
        _make_config(tmp_path),
        tracker=Tracker(layout),
        llm=llm,
        tailor=_FakeTailor(),
        layout=layout,
        fetcher=_fake_fetcher,
        boards=[
            {"provider": "greenhouse", "company": "Stripe", "slug": "stripe", "category": "fintech"},
            {"provider": "lever", "company": "CRED", "slug": "cred", "category": "fintech"},
            {"provider": "ashby", "company": "Sarvam", "slug": "sarvam", "category": "ai"},
        ],
    )
    summary = scanner.scan(now=now)
    assert summary.boards_ok == 3
    assert summary.skipped_old == 1
    assert summary.skipped_level == 1
    assert {v.company for v in summary.vetted} == {"Stripe", "CRED", "Sarvam"}
    assert Path(summary.csv_path).is_file()


def test_smartrecruiters_and_remote_feeds_and_location_filter() -> None:
    sr_payload = {
        "content": [
            {
                "id": "12345",
                "name": "Software Engineer - Java",
                "location": {"city": "Chennai", "country": "in", "fullLocation": "Chennai, India", "remote": False},
                "department": {"label": "Engineering"},
                "experienceLevel": {"label": "Mid-Senior"},
                "releasedDate": "2026-12-22T09:00:00.000Z",
            }
        ]
    }
    sr_jobs = parse_smartrecruiters_jobs(
        {"provider": "smartrecruiters", "company": "Freshworks", "slug": "Freshworks", "category": "saas"},
        sr_payload,
    )
    assert len(sr_jobs) == 1
    assert sr_jobs[0].url == "https://jobs.smartrecruiters.com/Freshworks/12345"

    rem_payload = {
        "jobs": [
            {
                "id": 1,
                "title": "Backend Engineer (Python/AI)",
                "company_name": "RemoteCo",
                "url": "https://remotive.com/remote-jobs/1",
                "candidate_required_location": "Worldwide",
                "description": "<p>Python LLM APIs</p>",
                "publication_date": "2026-12-22T00:00:00",
            },
            {
                "id": 2,
                "title": "Backend Engineer (US Only)",
                "company_name": "USOnlyCo",
                "url": "https://remotive.com/remote-jobs/2",
                "candidate_required_location": "Remote, US",
                "description": "<p>US only</p>",
                "publication_date": "2026-12-22T00:00:00",
            },
            {
                "id": 3,
                "title": "Backend Engineer (APAC)",
                "company_name": "ApacCo",
                "url": "https://remotive.com/remote-jobs/3",
                "candidate_required_location": "USA, Europe, APAC",
                "description": "<p>Java Spring Boot</p>",
                "publication_date": "2026-12-22T00:00:00",
            },
        ]
    }
    rem_jobs = parse_remote_feed_jobs({"provider": "remotive", "category": "remote"}, rem_payload)
    assert {j.company for j in rem_jobs} == {"RemoteCo", "ApacCo"}
