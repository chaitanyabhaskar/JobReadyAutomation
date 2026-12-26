"""LinkedInAlertScanner: legit, read-only parser for LinkedIn Job Alert emails.

Instead of logging into or scraping LinkedIn with Playwright (which violates
LinkedIn's User Agreement and risks account restriction), this scanner reads
official LinkedIn Job Alert emails delivered to the user's own Gmail inbox over
read-only IMAP (``readonly=True`` + ``BODY.PEEK``).

For each unique ``linkedin.com/jobs/view/<id>`` job extracted:
1. Deduplicates against ``tracker.csv`` and ``logs/linkedin_alerts_state.json``.
2. Enforces ``blocked_companies`` and ``max_applications_per_company``.
3. Applies deterministic level/role pre-filtering (``check_role_level_fit``).
4. Runs the Gemini fit-gate (``GeminiClient.score_job_fit``).
5. Tailors a ``.docx`` resume copy for vetted matches and records them in
   ``logs/linkedin_vetted_jobs.csv`` (ready for one-click manual apply).
"""

from __future__ import annotations

import csv
import email
import email.header
import html
import imaplib
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parseaddr
from pathlib import Path
from typing import Callable, Protocol

from jobtool.core.company_guard import (
    DEFAULT_BLOCKED_TITLE_KEYWORDS,
    check_role_level_fit,
    is_anonymous_company,
    is_blocked_company,
    normalize_company_name,
)
from jobtool.core.models import Config, JobListing, Secrets
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool")


class ReadOnlyImapConnection(Protocol):
    def login(self, user: str, password: str) -> object: ...
    def select(self, mailbox: str = ..., readonly: bool = ...) -> object: ...
    def search(self, charset: object, *criteria: str) -> object: ...
    def fetch(self, message_set: str, message_parts: str) -> object: ...
    def close(self) -> object: ...
    def logout(self) -> object: ...


ImapFactory = Callable[[], ReadOnlyImapConnection]

#: Matches LinkedIn job-view URLs (canonical or tracking-wrapped) and captures job id.
_LINKEDIN_JOB_URL_RE = re.compile(
    r"https?://(?:www\.)?linkedin\.com/(?:comm/)?jobs/view/(?:[^\"'\s<>/?]*-)?(\d{7,14})",
    re.IGNORECASE,
)

#: Anchor tag matcher for extracting title text alongside the job link.
_HTML_ANCHOR_RE = re.compile(
    r'<a\b[^>]*href=["\']([^"\']*linkedin\.com/(?:comm/)?jobs/view/[^"\']*)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)

_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_ALERT_SUBJECT_RE = re.compile(
    r"\b(?:job alert|new jobs?|jobs? matching|top picks|jobs? for you|recommended|hiring)\b",
    re.IGNORECASE,
)

VETTED_HEADER: tuple[str, ...] = (
    "found_at",
    "source",
    "job_id",
    "company",
    "title",
    "location",
    "url",
    "confidence",
    "reason",
    "resume_path",
)


@dataclass
class AlertJob:
    """One job listing parsed from a LinkedIn Job Alert email."""

    job_id: str
    url: str
    title: str
    company: str
    location: str
    snippet: str


@dataclass
class VettedAlertJob:
    found_at: str
    source: str
    job_id: str
    company: str
    title: str
    location: str
    url: str
    confidence: float
    reason: str
    resume_path: str = ""


@dataclass
class AlertScanSummary:
    emails_scanned: int = 0
    jobs_parsed: int = 0
    skipped_seen: int = 0
    skipped_blocked: int = 0
    skipped_level: int = 0
    skipped_llm: int = 0
    vetted: list[VettedAlertJob] = field(default_factory=list)
    csv_path: str = ""
    state_path: str = ""


def _clean_html_text(fragment: str) -> str:
    txt = _TAG_STRIP_RE.sub(" ", fragment or "")
    txt = html.unescape(txt)
    return _WS_RE.sub(" ", txt).strip()


def parse_linkedin_alert_email(subject: str, body_text: str, body_html: str) -> list[AlertJob]:
    """Extract unique LinkedIn jobs from a single alert email's text/HTML bodies."""
    jobs_by_id: dict[str, AlertJob] = {}

    if body_html:
        for m in _HTML_ANCHOR_RE.finditer(body_html):
            href = html.unescape(m.group(1))
            id_m = _LINKEDIN_JOB_URL_RE.search(href)
            if not id_m:
                continue
            job_id = id_m.group(1)
            if job_id in jobs_by_id:
                continue
            anchor_text = _clean_html_text(m.group(2))
            if not anchor_text or anchor_text.lower() in ("view job", "apply", "apply now", "see job"):
                # Grab nearby trailing text for fallback title/company.
                anchor_text = ""
            # Inspect a small window after the closing </a>, stopping before the
            # next anchor tag so fields from the next job card never bleed in.
            after_raw = body_html[m.end() : m.end() + 500]
            next_anchor = re.search(r"<a\b", after_raw, re.IGNORECASE)
            if next_anchor:
                after_raw = after_raw[: next_anchor.start()]
            after_clean = _clean_html_text(after_raw)
            title, company, location = _split_card_fields(anchor_text, after_clean, subject)
            if not title:
                continue
            jobs_by_id[job_id] = AlertJob(
                job_id=job_id,
                url=f"https://www.linkedin.com/jobs/view/{job_id}/",
                title=title[:160],
                company=company[:120],
                location=location[:120],
                snippet=f"{title} | {company} | {location} | {after_clean[:240]}",
            )

    # Fallback: parse plain-text body for any job-view URLs missed in HTML.
    if body_text:
        lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
        for idx, line in enumerate(lines):
            id_m = _LINKEDIN_JOB_URL_RE.search(line)
            if not id_m:
                continue
            job_id = id_m.group(1)
            if job_id in jobs_by_id:
                continue
            prev_lines = lines[max(0, idx - 3) : idx]
            prev_lines = [ln for ln in prev_lines if "http" not in ln.lower()]
            title = prev_lines[0] if prev_lines else subject
            company = prev_lines[1] if len(prev_lines) >= 2 else ""
            location = prev_lines[2] if len(prev_lines) >= 3 else ""
            if "·" in company and not location:
                parts = [p.strip() for p in company.split("·", 1)]
                company, location = parts[0], parts[1]
            jobs_by_id[job_id] = AlertJob(
                job_id=job_id,
                url=f"https://www.linkedin.com/jobs/view/{job_id}/",
                title=title[:160],
                company=company[:120],
                location=location[:120],
                snippet=" | ".join(prev_lines)[:300],
            )

    return list(jobs_by_id.values())


def _split_card_fields(anchor_text: str, after_clean: str, subject: str) -> tuple[str, str, str]:
    title = anchor_text.strip()
    company = ""
    location = ""
    # LinkedIn HTML cards typically follow the title link with "Company · Location".
    if after_clean:
        # Stop before another action marker.
        trimmed = re.split(
            r"\b(?:view job|actively recruiting|be an early applicant|easy apply|\d+\s+(?:day|hour|week|minute)s?\s+ago)\b",
            after_clean,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" ·|-–—")
        if "·" in trimmed:
            parts = [p.strip() for p in trimmed.split("·") if p.strip()]
            if parts:
                company = parts[0]
            if len(parts) >= 2:
                location = parts[1]
        elif trimmed and len(trimmed) <= 100:
            company = trimmed
    if not title and subject:
        title = subject
    return title, company, location


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    parts = email.header.decode_header(value)
    return "".join(
        text.decode(cs or "utf-8", errors="replace") if isinstance(text, bytes) else text
        for text, cs in parts
    )


def _extract_parts(msg: Message) -> tuple[str, str]:
    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            try:
                payload = part.get_payload(decode=True)
                if payload is None:
                    raw = part.get_payload()
                    text = raw if isinstance(raw, str) else ""
                else:
                    text = bytes(payload).decode(part.get_content_charset() or "utf-8", errors="replace")
            except Exception:
                continue
            if ctype == "text/plain":
                plain_chunks.append(text)
            elif ctype == "text/html":
                html_chunks.append(text)
    else:
        try:
            payload = msg.get_payload(decode=True)
            text = (
                bytes(payload).decode(msg.get_content_charset() or "utf-8", errors="replace")
                if payload is not None
                else (msg.get_payload() if isinstance(msg.get_payload(), str) else "")
            )
        except Exception:
            text = ""
        if msg.get_content_type() == "text/html":
            html_chunks.append(text)
        else:
            plain_chunks.append(text)
    return "\n".join(plain_chunks), "\n".join(html_chunks)


def _extract_raw_bytes(data: object) -> bytes | None:
    if not isinstance(data, (list, tuple)):
        return None
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
        if isinstance(part, (bytes, bytearray)):
            return bytes(part)
    return None


class LinkedInAlertScanner:
    """Scans LinkedIn Job Alert emails read-only and vets matches via Gemini."""

    def __init__(
        self,
        config: Config,
        secrets: Secrets,
        *,
        tracker: Tracker | None = None,
        imap_factory: ImapFactory | None = None,
        llm: object | None = None,
        tailor: object | None = None,
        layout: Layout | None = None,
    ) -> None:
        self._config = config
        self._secrets = secrets
        self._layout = layout if layout is not None else build_layout()
        self._tracker = tracker if tracker is not None else Tracker(self._layout)
        self._imap_factory = imap_factory or self._default_imap_factory
        self._lookback_days = int(getattr(config, "linkedin_alert_lookback_days", 7) or 7)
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

    def _default_imap_factory(self) -> ReadOnlyImapConnection:
        return imaplib.IMAP4_SSL(self._config.imap_host, self._config.imap_port, timeout=30)

    def _state_path(self) -> Path:
        return self._layout.logs_dir / "linkedin_alerts_state.json"

    def _csv_path(self) -> Path:
        return self._layout.logs_dir / "linkedin_vetted_jobs.csv"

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

    def _append_vetted_csv(self, vetted: list[VettedAlertJob]) -> Path:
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
                        v.source,
                        v.job_id,
                        v.company,
                        v.title,
                        v.location,
                        v.url,
                        f"{v.confidence:.2f}",
                        v.reason,
                        v.resume_path,
                    ]
                )
        return path

    def scan(self, *, now: datetime | None = None) -> AlertScanSummary:
        now = now or datetime.now().astimezone()
        summary = AlertScanSummary(csv_path=str(self._csv_path()), state_path=str(self._state_path()))
        seen = self._load_seen()
        parsed_jobs: list[AlertJob] = []

        since_date = (now - timedelta(days=max(1, self._lookback_days))).strftime("%d-%b-%Y")
        imap = self._imap_factory()
        try:
            imap.login(self._secrets.email_user, self._secrets.email_password)
            status, _ = imap.select("INBOX", readonly=True)
            if status != "OK":
                return summary
            try:
                st, data = imap.search(None, "SINCE", since_date, "FROM", "linkedin")
            except Exception:
                st, data = imap.search(None, "ALL")
            uids = (
                (data[0].decode("ascii", errors="ignore") if isinstance(data[0], bytes) else str(data[0])).split()
                if st == "OK" and data and data[0]
                else []
            )
            for uid in uids:
                summary.emails_scanned += 1
                try:
                    fst, fdata = imap.fetch(uid, "(BODY.PEEK[])")
                except Exception:
                    continue
                if fst != "OK" or not fdata:
                    continue
                raw = _extract_raw_bytes(fdata)
                if not raw:
                    continue
                msg = email.message_from_bytes(raw)
                _name, sender_addr = parseaddr(_decode_header(msg.get("From")))
                domain = sender_addr.rsplit("@", 1)[1].lower() if "@" in sender_addr else ""
                if not (domain == "linkedin.com" or domain.endswith(".linkedin.com")):
                    continue
                subject = _decode_header(msg.get("Subject"))
                if "jobalerts" not in sender_addr.lower() and "jobs-noreply" not in sender_addr.lower() and not _ALERT_SUBJECT_RE.search(subject):
                    continue
                plain, html_body = _extract_parts(msg)
                parsed_jobs.extend(parse_linkedin_alert_email(subject, plain, html_body))
        finally:
            for m in ("close", "logout"):
                try:
                    getattr(imap, m)()
                except Exception:
                    pass

        summary.jobs_parsed = len(parsed_jobs)
        records = self._tracker.read_all()
        vetted_new: list[VettedAlertJob] = []
        vetted_companies: set[str] = set()

        for job in parsed_jobs:
            if job.job_id in seen or self._tracker.has_seen(job.job_id):
                summary.skipped_seen += 1
                continue
            seen.add(job.job_id)

            if job.company and is_blocked_company(job.company, self._blocked_companies):
                summary.skipped_blocked += 1
                continue
            if job.company and not is_anonymous_company(job.company) and self._max_per_company > 0:
                norm_co = normalize_company_name(job.company)
                if norm_co in vetted_companies or self._tracker.count_applied_for_company(
                    job.company, within_days=self._cooldown_days, records=records
                ) >= self._max_per_company:
                    summary.skipped_blocked += 1
                    continue

            ok, _reason = check_role_level_fit(
                job.title,
                job.snippet,
                blocked_title_keywords=self._blocked_keywords,
                candidate_years=self._candidate_years,
                max_required_experience_years=self._max_min_exp,
            )
            if not ok:
                summary.skipped_level += 1
                continue

            fit_ok, conf, fit_reason = self._llm_check(job)
            if not fit_ok:
                summary.skipped_llm += 1
                continue

            resume_path = ""
            if self._tailor is not None:
                try:
                    listing = JobListing(
                        url=job.url,
                        job_id=f"li_{job.job_id}",
                        title=job.title,
                        company=job.company,
                        description=job.snippet,
                    )
                    rpath, _fb = self._tailor.tailor(listing)
                    resume_path = str(rpath)
                except Exception as exc:
                    log.debug("linkedin_alerts: tailor failed for %s: %s", job.job_id, exc)

            vetted_new.append(
                VettedAlertJob(
                    found_at=now.isoformat(),
                    source="linkedin_email_alert",
                    job_id=job.job_id,
                    company=job.company,
                    title=job.title,
                    location=job.location,
                    url=job.url,
                    confidence=conf,
                    reason=fit_reason,
                    resume_path=resume_path,
                )
            )
            if job.company and not is_anonymous_company(job.company):
                vetted_companies.add(normalize_company_name(job.company))

        summary.vetted = vetted_new
        summary.state_path = str(self._save_seen(seen))
        if vetted_new:
            summary.csv_path = str(self._append_vetted_csv(vetted_new))
        return summary

    def _llm_check(self, job: AlertJob) -> tuple[bool, float, str]:
        if self._llm is None:
            return False, 0.0, "LLM disabled"
        try:
            prompt_text = (
                f"Source: LinkedIn Job Alert\n"
                f"Title: {job.title}\n"
                f"Company: {job.company}\n"
                f"Location: {job.location}\n"
                f"Snippet: {job.snippet}\n"
            )
            fit = self._llm.score_job_fit(prompt_text, self._candidate_profile)
            ok = bool(fit.apply) and float(fit.confidence) >= self._confidence_threshold
            return ok, float(fit.confidence), str(fit.reason)
        except Exception as exc:
            return False, 0.0, f"LLM error: {exc}"


__all__ = [
    "LinkedInAlertScanner",
    "AlertJob",
    "VettedAlertJob",
    "AlertScanSummary",
    "parse_linkedin_alert_email",
]
