"""AtsProductScanner: legit public JSON API scanner for product-company ATS boards.

Polls official, unauthenticated public job-board endpoints exposed by:
- **Greenhouse**:      ``https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true``
- **Lever**:           ``https://api.lever.co/v0/postings/{slug}?mode=json``
- **Ashby**:           ``https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false``
- **SmartRecruiters**: ``https://api.smartrecruiters.com/v1/companies/{slug}/postings?country=in&limit=50``
- **Public remote feeds**: Remotive, Jobicy, and Himalayas (India / APAC / worldwide remote)

Zero login, zero scraping, zero ban risk — and direct-to-ATS applications
typically achieve much higher response rates than job-board blasts.
"""

from __future__ import annotations

import concurrent.futures
import csv
import html
import json
import logging
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jobtool.core.company_guard import (
    DEFAULT_BLOCKED_TITLE_KEYWORDS,
    check_role_level_fit,
    is_blocked_company,
    normalize_company_name,
)
from jobtool.core.models import Config, JobListing
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool")

#: Verified live product-company boards hiring in India across fin-corp/fintech,
#: AI-focused, WMS/supply-chain/logistics, and top SaaS engineering orgs.
DEFAULT_ATS_BOARDS: tuple[dict[str, str], ...] = (
    # Fin-corp / Fintech / Payments
    {"provider": "lever", "company": "Paytm", "slug": "paytm", "category": "fintech"},
    {"provider": "greenhouse", "company": "Stripe", "slug": "stripe", "category": "fintech"},
    {"provider": "lever", "company": "Zeta", "slug": "zeta", "category": "fintech"},
    {"provider": "lever", "company": "CRED", "slug": "cred", "category": "fintech"},
    {"provider": "greenhouse", "company": "Groww", "slug": "groww", "category": "fintech"},
    {"provider": "greenhouse", "company": "Coinbase", "slug": "coinbase", "category": "fintech"},
    {"provider": "greenhouse", "company": "Adyen", "slug": "adyen", "category": "fintech"},
    # AI-focused / Data / Dev-infra
    {"provider": "greenhouse", "company": "Databricks", "slug": "databricks", "category": "ai"},
    {"provider": "ashby", "company": "Sarvam", "slug": "sarvam", "category": "ai"},
    {"provider": "greenhouse", "company": "Glean", "slug": "gleanwork", "category": "ai"},
    {"provider": "ashby", "company": "OpenAI", "slug": "openai", "category": "ai"},
    {"provider": "greenhouse", "company": "Anthropic", "slug": "anthropic", "category": "ai"},
    {"provider": "greenhouse", "company": "Together AI", "slug": "togetherai", "category": "ai"},
    {"provider": "greenhouse", "company": "Observe.AI", "slug": "observeai", "category": "ai"},
    {"provider": "greenhouse", "company": "Scale AI", "slug": "scaleai", "category": "ai"},
    {"provider": "lever", "company": "Hevo", "slug": "hevodata", "category": "data"},
    {"provider": "greenhouse", "company": "MongoDB", "slug": "mongodb", "category": "saas"},
    {"provider": "greenhouse", "company": "Okta", "slug": "okta", "category": "saas"},
    {"provider": "greenhouse", "company": "Zscaler", "slug": "zscaler", "category": "saas"},
    {"provider": "greenhouse", "company": "Rubrik", "slug": "rubrik", "category": "saas"},
    {"provider": "greenhouse", "company": "GitLab", "slug": "gitlab", "category": "saas"},
    {"provider": "lever", "company": "Mindtickle", "slug": "mindtickle", "category": "saas"},
    {"provider": "greenhouse", "company": "Twilio", "slug": "twilio", "category": "saas"},
    {"provider": "greenhouse", "company": "Elastic", "slug": "elastic", "category": "saas"},
    {"provider": "greenhouse", "company": "Druva", "slug": "druva", "category": "saas"},
    {"provider": "lever", "company": "Meesho", "slug": "meesho", "category": "ecommerce"},
    {"provider": "greenhouse", "company": "Airbnb", "slug": "airbnb", "category": "product"},
    {"provider": "greenhouse", "company": "Figma", "slug": "figma", "category": "product"},
    {"provider": "ashby", "company": "Notion", "slug": "notion", "category": "product"},
    # WMS / Supply-Chain / Logistics SaaS
    {"provider": "greenhouse", "company": "Flexport", "slug": "flexport", "category": "wms_logistics"},
    {"provider": "greenhouse", "company": "Samsara", "slug": "samsara", "category": "wms_logistics"},
    {"provider": "greenhouse", "company": "Project44", "slug": "project44", "category": "wms_logistics"},
    {"provider": "greenhouse", "company": "FourKites", "slug": "fourkites", "category": "wms_logistics"},
    {"provider": "smartrecruiters", "company": "Bosch", "slug": "BoschGroup", "category": "wms_logistics"},
    # Expanded Fin-corp / Fintech / Payments (live-verified 200 OK)
    {"provider": "greenhouse", "company": "Affirm", "slug": "affirm", "category": "fintech"},
    {"provider": "greenhouse", "company": "Block", "slug": "block", "category": "fintech"},
    {"provider": "greenhouse", "company": "Brex", "slug": "brex", "category": "fintech"},
    {"provider": "greenhouse", "company": "Checkr", "slug": "checkr", "category": "fintech"},
    {"provider": "greenhouse", "company": "Chime", "slug": "chime", "category": "fintech"},
    {"provider": "greenhouse", "company": "Gusto", "slug": "gusto", "category": "fintech"},
    {"provider": "greenhouse", "company": "HighRadius", "slug": "highradius", "category": "fintech"},
    {"provider": "greenhouse", "company": "Mercury", "slug": "mercury", "category": "fintech"},
    {"provider": "ashby", "company": "Ramp", "slug": "ramp", "category": "fintech"},
    {"provider": "greenhouse", "company": "Robinhood", "slug": "robinhood", "category": "fintech"},
    {"provider": "greenhouse", "company": "Slice", "slug": "slice", "category": "fintech"},
    {"provider": "greenhouse", "company": "Toast", "slug": "toast", "category": "fintech"},
    {"provider": "greenhouse", "company": "Wise", "slug": "wise", "category": "fintech"},
    # Expanded AI-focused (live-verified 200 OK)
    {"provider": "greenhouse", "company": "C3 AI", "slug": "c3iot", "category": "ai"},
    {"provider": "ashby", "company": "Cohere", "slug": "cohere", "category": "ai"},
    {"provider": "greenhouse", "company": "Cresta", "slug": "cresta", "category": "ai"},
    {"provider": "ashby", "company": "E2B", "slug": "e2b", "category": "ai"},
    {"provider": "ashby", "company": "ElevenLabs", "slug": "elevenlabs", "category": "ai"},
    {"provider": "ashby", "company": "Fireworks AI", "slug": "fireworks", "category": "ai"},
    {"provider": "ashby", "company": "Harvey", "slug": "harvey", "category": "ai"},
    {"provider": "ashby", "company": "LangChain", "slug": "langchain", "category": "ai"},
    {"provider": "ashby", "company": "Modal", "slug": "modal", "category": "ai"},
    {"provider": "ashby", "company": "OpenRouter", "slug": "openrouter", "category": "ai"},
    {"provider": "ashby", "company": "Perplexity", "slug": "perplexity", "category": "ai"},
    {"provider": "ashby", "company": "Replit", "slug": "replit", "category": "ai"},
    {"provider": "ashby", "company": "Sierra", "slug": "sierra", "category": "ai"},
    {"provider": "ashby", "company": "Vapi", "slug": "vapi", "category": "ai"},
    {"provider": "ashby", "company": "Writer", "slug": "writer", "category": "ai"},
    # Expanded Data / Distributed Infra (live-verified 200 OK)
    {"provider": "ashby", "company": "Airbyte", "slug": "airbyte", "category": "data"},
    {"provider": "ashby", "company": "ClickHouse", "slug": "clickhouse", "category": "data"},
    {"provider": "greenhouse", "company": "Cockroach Labs", "slug": "cockroachlabs", "category": "data"},
    {"provider": "greenhouse", "company": "Fivetran", "slug": "fivetran", "category": "data"},
    {"provider": "greenhouse", "company": "Neo4j", "slug": "neo4j", "category": "data"},
    {"provider": "greenhouse", "company": "SingleStore", "slug": "singlestore", "category": "data"},
    {"provider": "ashby", "company": "Snowflake", "slug": "snowflake", "category": "data"},
    {"provider": "greenhouse", "company": "Starburst", "slug": "starburst", "category": "data"},
    {"provider": "ashby", "company": "Supabase", "slug": "supabase", "category": "data"},
    # Expanded SaaS / Cloud / DevTools (live-verified 200 OK)
    {"provider": "greenhouse", "company": "Braze", "slug": "braze", "category": "saas"},
    {"provider": "greenhouse", "company": "Celonis", "slug": "celonis", "category": "saas"},
    {"provider": "greenhouse", "company": "Cloudflare", "slug": "cloudflare", "category": "saas"},
    {"provider": "greenhouse", "company": "Datadog", "slug": "datadog", "category": "saas"},
    {"provider": "smartrecruiters", "company": "Freshworks", "slug": "Freshworks", "category": "saas"},
    {"provider": "greenhouse", "company": "Grafana Labs", "slug": "grafanalabs", "category": "saas"},
    {"provider": "greenhouse", "company": "Intercom", "slug": "intercom", "category": "saas"},
    {"provider": "greenhouse", "company": "Klaviyo", "slug": "klaviyo", "category": "saas"},
    {"provider": "greenhouse", "company": "Mixpanel", "slug": "mixpanel", "category": "saas"},
    {"provider": "greenhouse", "company": "Netskope", "slug": "netskope", "category": "saas"},
    {"provider": "greenhouse", "company": "New Relic", "slug": "newrelic", "category": "saas"},
    {"provider": "greenhouse", "company": "PagerDuty", "slug": "pagerduty", "category": "saas"},
    {"provider": "ashby", "company": "PostHog", "slug": "posthog", "category": "saas"},
    {"provider": "ashby", "company": "Sentry", "slug": "sentry", "category": "saas"},
    {"provider": "greenhouse", "company": "Sumo Logic", "slug": "sumologic", "category": "saas"},
    {"provider": "greenhouse", "company": "Vercel", "slug": "vercel", "category": "saas"},
    # Expanded Product / Consumer / Platform (live-verified 200 OK)
    {"provider": "greenhouse", "company": "Airtable", "slug": "airtable", "category": "product"},
    {"provider": "greenhouse", "company": "Asana", "slug": "asana", "category": "product"},
    {"provider": "greenhouse", "company": "Dropbox", "slug": "dropbox", "category": "product"},
    {"provider": "greenhouse", "company": "InMobi", "slug": "inmobi", "category": "product"},
    {"provider": "greenhouse", "company": "Instacart", "slug": "instacart", "category": "product"},
    {"provider": "ashby", "company": "Linear", "slug": "linear", "category": "product"},
    {"provider": "greenhouse", "company": "Lyft", "slug": "lyft", "category": "product"},
    {"provider": "greenhouse", "company": "Pinterest", "slug": "pinterest", "category": "product"},
    {"provider": "ashby", "company": "Plane", "slug": "plane", "category": "product"},
    {"provider": "greenhouse", "company": "PubMatic", "slug": "pubmatic", "category": "product"},
    {"provider": "greenhouse", "company": "Reddit", "slug": "reddit", "category": "product"},
    {"provider": "greenhouse", "company": "Squarespace", "slug": "squarespace", "category": "product"},
    {"provider": "smartrecruiters", "company": "Western Digital", "slug": "WesternDigital", "category": "product"},
)

#: Free, unauthenticated public remote-job JSON feeds (India / APAC / worldwide).
DEFAULT_REMOTE_FEEDS: tuple[dict[str, str], ...] = (
    {"provider": "remotive", "url": "https://remotive.com/api/remote-jobs?category=software-dev&limit=100", "category": "remote"},
    {"provider": "jobicy", "url": "https://jobicy.com/api/v2/remote-jobs?count=50&tag=java", "category": "remote"},
    {"provider": "jobicy", "url": "https://jobicy.com/api/v2/remote-jobs?count=50&tag=python", "category": "remote"},
    {"provider": "jobicy", "url": "https://jobicy.com/api/v2/remote-jobs?count=50&tag=backend", "category": "remote"},
    {"provider": "himalayas", "url": "https://himalayas.app/jobs/api?limit=50", "category": "remote"},
)

_INDIA_TOKENS: tuple[str, ...] = (
    "india",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "chennai",
    "mumbai",
    "gurugram",
    "gurgaon",
    "noida",
    "delhi",
    "kolkata",
    "ahmedabad",
    "kochi",
)

#: Quick engineering-role gate before spending a Gemini API call.
_ENG_TITLE_RE = re.compile(
    r"\b(?:software|backend|back-end|back end|sde|swe|java|spring|python|"
    r"distributed|platform|api|microservices|full[- ]?stack|llm|ai engineer|"
    r"agentic|forward deployed|solutions? engineer|application engineer|"
    r"cloud engineer|systems engineer|developer|member of technical staff|mts)\b",
    re.IGNORECASE,
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

VETTED_HEADER: tuple[str, ...] = (
    "found_at",
    "provider",
    "category",
    "company",
    "job_id",
    "title",
    "location",
    "posted_at",
    "url",
    "confidence",
    "reason",
    "resume_path",
)


@dataclass
class AtsJob:
    provider: str
    category: str
    company: str
    job_id: str
    title: str
    location: str
    url: str
    description: str
    posted_at: str = ""


@dataclass
class VettedAtsJob:
    found_at: str
    provider: str
    category: str
    company: str
    job_id: str
    title: str
    location: str
    posted_at: str
    url: str
    confidence: float
    reason: str
    resume_path: str = ""


@dataclass
class AtsScanSummary:
    boards_checked: int = 0
    boards_ok: int = 0
    india_jobs: int = 0
    candidates_checked: int = 0
    skipped_seen: int = 0
    skipped_old: int = 0
    skipped_blocked: int = 0
    skipped_level: int = 0
    skipped_llm: int = 0
    vetted: list[VettedAtsJob] = field(default_factory=list)
    csv_path: str = ""
    state_path: str = ""


def _strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    text = html.unescape(_TAG_RE.sub(" ", raw))
    return _WS_RE.sub(" ", text).strip()


_WORLDWIDE_TOKENS: tuple[str, ...] = (
    "worldwide",
    "anywhere",
    "global",
    "apac",
    "asia",
)

_FOREIGN_ONLY_RE = re.compile(
    r"\b(?:united states|usa|u\.s\.|us|us only|san francisco|new york|seattle|austin|"
    r"boston|chicago|los angeles|canada|toronto|vancouver|uk|united kingdom|london|"
    r"europe|eu|eu only|amer|estonia|thailand|germany|berlin|munich|france|paris|netherlands|amsterdam|"
    r"ireland|dublin|spain|madrid|barcelona|italy|poland|sweden|switzerland|"
    r"latam|latin america|brazil|mexico|argentina|colombia|australia|sydney|"
    r"melbourne|japan|tokyo|singapore|emea|north america|israel|tel aviv|dubai|uae)\b",
    re.IGNORECASE,
)


def _is_india_location(location: str) -> bool:
    """Return True if ``location`` is in India or explicitly worldwide/APAC remote."""
    loc = (location or "").lower().strip()
    if not loc:
        return False
    if any(tok in loc for tok in _INDIA_TOKENS):
        return True
    if any(tok in loc for tok in _WORLDWIDE_TOKENS):
        return True
    if "remote" in loc and not _FOREIGN_ONLY_RE.search(loc):
        return True
    return False


def _safe_id(raw: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_")[:60]


def _parse_iso_dt(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # Lever uses millisecond epoch timestamps.
        secs = float(value) / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(secs, tz=timezone.utc)
        except Exception:
            return None
    if isinstance(value, str):
        try:
            s = value.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None
    return None


def _http_get_json(url: str, timeout: float = 12.0) -> object:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "jobtool-ats-scanner/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_greenhouse_jobs(board: dict[str, str], payload: object) -> list[AtsJob]:
    jobs_raw = payload.get("jobs", []) if isinstance(payload, dict) else []
    out: list[AtsJob] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        loc = ((j.get("location") or {}).get("name") or "").strip()
        if not _is_india_location(loc):
            continue
        title = str(j.get("title") or "").strip()
        url = str(j.get("absolute_url") or "").strip()
        jid = f"gh_{board['slug']}_{j.get('id', '')}"
        if not title or not url:
            continue
        dt = _parse_iso_dt(j.get("first_published") or j.get("updated_at"))
        out.append(
            AtsJob(
                provider="greenhouse",
                category=board.get("category", "product"),
                company=board["company"],
                job_id=jid,
                title=title,
                location=loc,
                url=url,
                description=_strip_html(j.get("content"))[:4000],
                posted_at=dt.astimezone().isoformat() if dt else "",
            )
        )
    return out


def parse_lever_jobs(board: dict[str, str], payload: object) -> list[AtsJob]:
    jobs_raw = payload if isinstance(payload, list) else []
    out: list[AtsJob] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        cats = j.get("categories") or {}
        loc_parts = [str(cats.get("location") or "")]
        all_locs = cats.get("allLocations") or []
        if isinstance(all_locs, list):
            loc_parts.extend(str(x) for x in all_locs if x)
        loc = ", ".join(dict.fromkeys(p.strip() for p in loc_parts if p.strip()))
        if not _is_india_location(loc):
            continue
        title = str(j.get("text") or "").strip()
        url = str(j.get("hostedUrl") or j.get("applyUrl") or "").strip()
        jid = f"lv_{board['slug']}_{j.get('id', '')}"
        if not title or not url:
            continue
        desc = " ".join(
            [
                str(j.get("descriptionPlain") or _strip_html(j.get("description"))),
                str(j.get("additionalPlain") or ""),
            ]
        ).strip()[:4000]
        dt = _parse_iso_dt(j.get("createdAt"))
        out.append(
            AtsJob(
                provider="lever",
                category=board.get("category", "product"),
                company=board["company"],
                job_id=jid,
                title=title,
                location=loc,
                url=url,
                description=desc,
                posted_at=dt.astimezone().isoformat() if dt else "",
            )
        )
    return out


def parse_ashby_jobs(board: dict[str, str], payload: object) -> list[AtsJob]:
    jobs_raw = payload.get("jobs", []) if isinstance(payload, dict) else []
    out: list[AtsJob] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        loc_bits = [str(j.get("location") or "")]
        sec = j.get("secondaryLocations") or []
        if isinstance(sec, list):
            for entry in sec:
                if isinstance(entry, dict):
                    loc_bits.append(str(entry.get("location") or ""))
                else:
                    loc_bits.append(str(entry))
        loc = ", ".join(dict.fromkeys(p.strip() for p in loc_bits if p.strip()))
        if not _is_india_location(loc):
            continue
        title = str(j.get("title") or "").strip()
        url = str(j.get("jobUrl") or j.get("applyUrl") or "").strip()
        jid = f"ab_{board['slug']}_{j.get('id', '')}"
        if not title or not url:
            continue
        desc = str(j.get("descriptionPlain") or _strip_html(j.get("descriptionHtml")))[:4000]
        dt = _parse_iso_dt(j.get("publishedAt"))
        out.append(
            AtsJob(
                provider="ashby",
                category=board.get("category", "product"),
                company=board["company"],
                job_id=jid,
                title=title,
                location=loc,
                url=url,
                description=desc,
                posted_at=dt.astimezone().isoformat() if dt else "",
            )
        )
    return out


def parse_smartrecruiters_jobs(board: dict[str, str], payload: object) -> list[AtsJob]:
    jobs_raw = payload.get("content", []) if isinstance(payload, dict) else []
    slug = board["slug"].strip()
    out: list[AtsJob] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        loc_obj = j.get("location") or {}
        loc = str(
            loc_obj.get("fullLocation")
            or ", ".join(p for p in (loc_obj.get("city"), loc_obj.get("country")) if p)
        ).strip()
        if loc_obj.get("remote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        if not _is_india_location(loc):
            continue
        title = str(j.get("name") or "").strip()
        raw_id = str(j.get("id") or "").strip()
        if not title or not raw_id:
            continue
        url = f"https://jobs.smartrecruiters.com/{slug}/{raw_id}"
        dept = str((j.get("department") or {}).get("label") or "")
        exp = str((j.get("experienceLevel") or {}).get("label") or "")
        desc = f"{title} at {board['company']}. Department: {dept}. Experience: {exp}. Location: {loc}."
        dt = _parse_iso_dt(j.get("releasedDate"))
        out.append(
            AtsJob(
                provider="smartrecruiters",
                category=board.get("category", "product"),
                company=board["company"],
                job_id=f"sr_{slug.lower()}_{raw_id}",
                title=title,
                location=loc,
                url=url,
                description=desc[:4000],
                posted_at=dt.astimezone().isoformat() if dt else "",
            )
        )
    return out


def parse_remote_feed_jobs(feed: dict[str, str], payload: object) -> list[AtsJob]:
    """Parse Remotive / Jobicy / Himalayas public JSON responses."""
    provider = feed["provider"].strip().lower()
    jobs_raw = payload.get("jobs", []) if isinstance(payload, dict) else []
    out: list[AtsJob] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        if provider == "remotive":
            loc = str(j.get("candidate_required_location") or "Worldwide").strip()
            title = str(j.get("title") or "").strip()
            company = str(j.get("company_name") or "").strip()
            url = str(j.get("url") or "").strip()
            jid = f"rem_{j.get('id', '')}"
            desc = _strip_html(j.get("description"))[:4000]
            dt = _parse_iso_dt(j.get("publication_date"))
        elif provider == "jobicy":
            loc = str(j.get("jobGeo") or "").strip()
            title = str(j.get("jobTitle") or "").strip()
            company = str(j.get("companyName") or "").strip()
            url = str(j.get("url") or "").strip()
            jid = f"jby_{j.get('id', '')}"
            desc = _strip_html(j.get("jobDescription") or j.get("jobExcerpt"))[:4000]
            dt = _parse_iso_dt(j.get("pubDate"))
        elif provider == "himalayas":
            restrictions = j.get("locationRestrictions") or []
            loc = ", ".join(str(x) for x in restrictions if x) if restrictions else "Worldwide Remote"
            title = str(j.get("title") or "").strip()
            company = str(j.get("companyName") or "").strip()
            url = str(j.get("applicationLink") or "").strip()
            raw_guid = str(j.get("guid") or url).split("/")[-1]
            jid = f"him_{_safe_id(raw_guid)}"
            desc = _strip_html(j.get("description") or j.get("excerpt"))[:4000]
            dt = _parse_iso_dt(j.get("pubDate"))
        else:
            continue
        if not title or not company or not url or not _is_india_location(loc):
            continue
        out.append(
            AtsJob(
                provider=provider,
                category=feed.get("category", "remote"),
                company=company,
                job_id=jid,
                title=title,
                location=loc,
                url=url,
                description=desc,
                posted_at=dt.astimezone().isoformat() if dt else "",
            )
        )
    return out


def fetch_board_jobs(board: dict[str, str], *, fetcher=_http_get_json) -> list[AtsJob]:
    provider = board["provider"].strip().lower()
    if provider in ("remotive", "jobicy", "himalayas"):
        return parse_remote_feed_jobs(board, fetcher(board["url"]))
    slug = board["slug"].strip()
    if provider == "greenhouse":
        url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
        return parse_greenhouse_jobs(board, fetcher(url))
    if provider == "lever":
        url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        return parse_lever_jobs(board, fetcher(url))
    if provider == "ashby":
        url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false"
        return parse_ashby_jobs(board, fetcher(url))
    if provider == "smartrecruiters":
        url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?country=in&limit=50"
        return parse_smartrecruiters_jobs(board, fetcher(url))
    return []


class AtsProductScanner:
    """Scans public Greenhouse/Lever/Ashby boards and vets fresh India roles via Gemini."""

    def __init__(
        self,
        config: Config,
        *,
        tracker: Tracker | None = None,
        llm: object | None = None,
        tailor: object | None = None,
        layout: Layout | None = None,
        fetcher=_http_get_json,
        boards: list[dict[str, str]] | None = None,
    ) -> None:
        self._config = config
        self._layout = layout if layout is not None else build_layout()
        self._tracker = tracker if tracker is not None else Tracker(self._layout)
        self._fetcher = fetcher
        cfg_boards = getattr(config, "ats_boards", None)
        self._boards: list[dict[str, str]] = (
            list(boards)
            if boards is not None
            else (
                list(cfg_boards)
                if cfg_boards
                else [dict(b) for b in (*DEFAULT_ATS_BOARDS, *DEFAULT_REMOTE_FEEDS)]
            )
        )
        self._max_age_days = int(getattr(config, "ats_max_job_age_days", 14) or 14)
        self._max_vetted = int(getattr(config, "ats_max_vetted_per_run", 10) or 10)
        self._confidence_threshold = float(getattr(config, "confidence_threshold", 0.75))
        self._candidate_profile = getattr(config, "candidate_profile", "") or ""
        self._blocked_companies = list(getattr(config, "blocked_companies", None) or [])
        self._max_per_company = int(getattr(config, "max_applications_per_company", 1))
        self._cooldown_days = int(getattr(config, "company_cooldown_days", 30))
        self._max_min_exp = int(getattr(config, "max_required_experience_years", 4))
        self._candidate_years = int(getattr(config.search_preferences, "experience_years", 3) or 3)
        cfg_blocked_kw = getattr(config, "blocked_title_keywords", None)
        self._blocked_keywords = list(cfg_blocked_kw) if cfg_blocked_kw else list(DEFAULT_BLOCKED_TITLE_KEYWORDS)
        if llm is not None:
            self._llm = llm
        elif getattr(config, "llm_enabled", True):
            from jobtool.core.llm import GeminiClient
            self._llm = GeminiClient()
        else:
            self._llm = None
        self._tailor = tailor

    def _state_path(self) -> Path:
        return self._layout.logs_dir / "ats_scan_state.json"

    def _csv_path(self) -> Path:
        return self._layout.logs_dir / "ats_vetted_jobs.csv"

    def _load_seen(self) -> set[str]:
        path = self._state_path()
        if not path.is_file():
            return set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return set(data.get("seen_job_ids", []) or [])
        except Exception:
            return set()

    def _save_seen(self, seen: set[str]) -> Path:
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.now().astimezone().isoformat(),
            "seen_job_ids": sorted(seen),
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
        return path

    def _append_vetted_csv(self, vetted: list[VettedAtsJob]) -> Path:
        path = self._csv_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            if new_file:
                writer.writerow(VETTED_HEADER)
            for v in vetted:
                writer.writerow(
                    [
                        v.found_at,
                        v.provider,
                        v.category,
                        v.company,
                        v.job_id,
                        v.title,
                        v.location,
                        v.posted_at,
                        v.url,
                        f"{v.confidence:.2f}",
                        v.reason,
                        v.resume_path,
                    ]
                )
        return path

    def scan(
        self,
        *,
        now: datetime | None = None,
        max_llm_checks: int = 80,
    ) -> AtsScanSummary:
        now = now or datetime.now().astimezone()
        cutoff = now - timedelta(days=self._max_age_days) if self._max_age_days > 0 else None
        summary = AtsScanSummary(
            boards_checked=len(self._boards),
            csv_path=str(self._csv_path()),
            state_path=str(self._state_path()),
        )
        seen = self._load_seen()
        records = self._tracker.read_all()

        all_jobs: list[AtsJob] = []

        def _fetch_one(b: dict[str, str]) -> list[AtsJob] | None:
            try:
                return fetch_board_jobs(b, fetcher=self._fetcher)
            except Exception as exc:
                log.debug("ats_scanner: %s (%s) failed: %s", b.get("company"), b.get("provider"), exc)
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for jobs in ex.map(_fetch_one, self._boards):
                if jobs is not None:
                    summary.boards_ok += 1
                    all_jobs.extend(jobs)

        # Deduplicate across overlapping boards/feeds by job_id.
        dedup_jobs: dict[str, AtsJob] = {}
        for j in all_jobs:
            dedup_jobs.setdefault(j.job_id, j)
        all_jobs = list(dedup_jobs.values())

        summary.india_jobs = len(all_jobs)
        # Prioritize newest postings first so we vet the freshest openings first.
        all_jobs.sort(key=lambda j: j.posted_at, reverse=True)

        vetted_new: list[VettedAtsJob] = []
        vetted_companies: set[str] = set()
        llm_calls = 0

        for job in all_jobs:
            if len(vetted_new) >= self._max_vetted or llm_calls >= max_llm_checks:
                break
            if job.job_id in seen:
                summary.skipped_seen += 1
                continue
            if cutoff is not None and job.posted_at:
                dt = _parse_iso_dt(job.posted_at)
                if dt is not None and dt < cutoff:
                    summary.skipped_old += 1
                    continue
            if not _ENG_TITLE_RE.search(job.title):
                summary.skipped_level += 1
                continue
            if is_blocked_company(job.company, self._blocked_companies):
                summary.skipped_blocked += 1
                seen.add(job.job_id)
                continue
            norm_co = normalize_company_name(job.company)
            if self._max_per_company > 0 and (
                norm_co in vetted_companies
                or self._tracker.count_applied_for_company(
                    job.company, within_days=self._cooldown_days, records=records
                ) >= self._max_per_company
            ):
                summary.skipped_blocked += 1
                continue

            ok, _reason = check_role_level_fit(
                job.title,
                job.description[:1200],
                blocked_title_keywords=self._blocked_keywords,
                candidate_years=self._candidate_years,
                max_required_experience_years=self._max_min_exp,
            )
            if not ok:
                summary.skipped_level += 1
                seen.add(job.job_id)
                continue

            summary.candidates_checked += 1
            llm_calls += 1
            fit_ok, conf, reason = self._llm_check(job)
            seen.add(job.job_id)
            if not fit_ok:
                summary.skipped_llm += 1
                continue

            resume_path = ""
            if self._tailor is not None:
                try:
                    listing = JobListing(
                        url=job.url,
                        job_id=_safe_id(job.job_id),
                        title=job.title,
                        company=job.company,
                        description=job.description,
                    )
                    rpath, _fb = self._tailor.tailor(listing)
                    resume_path = str(rpath)
                except Exception as exc:
                    log.debug("ats_scanner: tailor failed for %s: %s", job.job_id, exc)

            vetted_new.append(
                VettedAtsJob(
                    found_at=now.isoformat(),
                    provider=job.provider,
                    category=job.category,
                    company=job.company,
                    job_id=job.job_id,
                    title=job.title,
                    location=job.location,
                    posted_at=job.posted_at,
                    url=job.url,
                    confidence=conf,
                    reason=reason,
                    resume_path=resume_path,
                )
            )
            vetted_companies.add(norm_co)

        summary.vetted = vetted_new
        summary.state_path = str(self._save_seen(seen))
        if vetted_new:
            summary.csv_path = str(self._append_vetted_csv(vetted_new))
        return summary

    def _llm_check(self, job: AtsJob) -> tuple[bool, float, str]:
        if self._llm is None:
            return False, 0.0, "LLM disabled"
        try:
            text = (
                f"Company: {job.company} (category: {job.category}, product-based ATS: {job.provider})\n"
                f"Title: {job.title}\n"
                f"Location: {job.location}\n"
                f"Description:\n{job.description[:2500]}"
            )
            fit = self._llm.score_job_fit(text, self._candidate_profile)
            ok = bool(fit.apply) and float(fit.confidence) >= self._confidence_threshold
            return ok, float(fit.confidence), str(fit.reason)
        except Exception as exc:
            return False, 0.0, f"LLM error: {exc}"


__all__ = [
    "DEFAULT_ATS_BOARDS",
    "DEFAULT_REMOTE_FEEDS",
    "AtsJob",
    "VettedAtsJob",
    "AtsScanSummary",
    "AtsProductScanner",
    "parse_greenhouse_jobs",
    "parse_lever_jobs",
    "parse_ashby_jobs",
    "parse_smartrecruiters_jobs",
    "parse_remote_feed_jobs",
    "fetch_board_jobs",
]
