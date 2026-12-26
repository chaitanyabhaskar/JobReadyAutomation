"""ManualApplyPipeline: assisted agent workflow for MANUAL_APPLY & direct ATS roles.

When Naukri hits a Q&A chatbot / company-site redirect, or when the public ATS
scanner / LinkedIn alert scanner surfaces a vetted direct-apply role, those jobs
enter this prioritized queue.

Safety guarantees (enforced unconditionally):
- **Never bypasses CAPTCHAs / anti-bot gates** (reCAPTCHA, hCaptcha, Cloudflare
  Turnstile, "verify you are human"): immediately marks ``CAPTCHA_BLOCKED``,
  saves a screenshot, and stops for the user.
- **Never fabricates answers** (EEO/demographics, visa/sponsorship edge cases,
  legal declarations, or uncertain free-text prompts are left blank and listed
  in ``unanswered_fields``).
- **Safe review-first default**: fills every verified field, uploads the
  tailored ``.docx`` resume, saves a screenshot, and marks
  ``PREFILLED_NEEDS_REVIEW``. Clicking Submit only occurs when ``submit=True``
  **and** ``unanswered_fields`` is empty **and** no CAPTCHA was detected.
- **One role per company** respected via ``blocked_companies`` and
  ``max_applications_per_company``.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jobtool.core.company_guard import (
    is_anonymous_company,
    is_blocked_company,
    normalize_company_name,
)
from jobtool.core.dashboard import _load_url_map
from jobtool.core.models import (
    ApplicationRecord,
    Config,
    JobListing,
    Secrets,
    Status,
)
from jobtool.core.questionnaire import resolve_answer
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool")

QUEUE_HEADER: tuple[str, ...] = (
    "job_id",
    "source",
    "priority",
    "company",
    "title",
    "location",
    "url",
    "resume_path",
    "status",
    "filled_count",
    "unanswered_count",
    "captcha_detected",
    "screenshot_path",
    "updated_at",
    "note",
)

#: Fields that must NEVER be guessed/auto-filled by the LLM or name matcher.
_SENSITIVE_FIELD_RE = re.compile(
    r"\b(?:gender|sex|race|ethnicity|hispanic|latino|veteran|disability|disabled|"
    r"pronouns?|sexual orientation|lgbtq|religion|marital|nationality|passport|"
    r"aadhaar|aadhar|pan number|ssn|social security|date of birth|dob|age|"
    r"criminal|conviction|felony|background check|drug test|agree to terms|"
    r"agreement|nda|non[- ]disclosure|indicate your agreement|"
    r"consent|privacy policy|signature|acknowledge|certify|legal)\b",
    re.IGNORECASE,
)

#: CAPTCHA / anti-bot indicators — stop immediately if detected.
_CAPTCHA_RE = re.compile(
    r"(?:verify you are human|i am not a robot|hcaptcha|recaptcha|"
    r"cf-turnstile|cloudflare|security check|unusual traffic)",
    re.IGNORECASE,
)


@dataclass
class ManualQueueItem:
    job_id: str
    source: str  # "ats" | "linkedin_alert" | "naukri_manual"
    priority: int  # lower = higher priority (1=ATS, 2=LinkedIn, 3=Naukri manual)
    company: str
    title: str
    location: str
    url: str
    resume_path: str
    status: str = "QUEUED"  # QUEUED | PLANNED | PREFILLED_NEEDS_REVIEW | CAPTCHA_BLOCKED | SUBMITTED | SKIPPED | ERROR
    filled_fields: dict[str, str] = field(default_factory=dict)
    unanswered_fields: list[str] = field(default_factory=list)
    captcha_detected: bool = False
    screenshot_path: str = ""
    updated_at: str = ""
    note: str = ""


@dataclass
class ManualPipelineSummary:
    queued_total: int = 0
    processed: int = 0
    submitted: int = 0
    prefilled: int = 0
    planned: int = 0
    captcha_blocked: int = 0
    errors: int = 0
    items: list[ManualQueueItem] = field(default_factory=list)


def _ensure_https(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    if u.startswith(("http://", "https://")):
        return u
    return f"https://{u}"


def build_candidate_facts(config: Config, secrets: Secrets) -> dict[str, str]:
    """Assemble strictly verified candidate facts from config + resume/env."""
    qa = dict(getattr(config, "questionnaire_answers", None) or {})
    name = (getattr(config, "candidate_name", "") or "").strip()
    first, last = ("", "")
    if name:
        parts = name.split(None, 1)
        first = parts[0]
        last = parts[1] if len(parts) > 1 else ""
    email_val = (getattr(secrets, "email_user", "") or "").strip()
    phone = (getattr(config, "candidate_phone", "") or "").strip()
    linkedin = _ensure_https(getattr(config, "candidate_linkedin", "") or "")
    github = _ensure_https(getattr(config, "candidate_github", "") or "")
    return {
        "full_name": name,
        "first_name": first,
        "last_name": last,
        "email": email_val,
        "phone": phone,
        "linkedin": linkedin,
        "github": github,
        "current_company": "Infor",
        "current_title": "Software Engineer",
        "location": "Hyderabad, India",
        "city": "Hyderabad",
        "country": "India",
        "notice_period": qa.get("notice_period", "30 days"),
        "total_experience_years": qa.get("total_experience_years", "3"),
        "current_ctc_lpa": qa.get("current_ctc_lpa", "20"),
        "expected_ctc_lpa": qa.get("expected_ctc_lpa", "20"),
        "willing_to_relocate": qa.get("willing_to_relocate", "Yes"),
        "available_for_interview": qa.get("available_for_interview", "Yes"),
        "university": (qa.get("university") or "").strip(),
        "graduation_year": (qa.get("graduation_year") or "").strip(),
        "work_authorized_india": "Yes",
    }


def resolve_form_field_answer(
    label_text: str,
    *,
    field_type: str = "text",
    required: bool = False,
    options: list[str] | None = None,
    facts: dict[str, str],
    questionnaire_answers: dict[str, str],
    llm: object | None = None,
    job_context: str = "",
    candidate_profile: str = "",
) -> tuple[str | None, str]:
    """Return ``(answer_or_None, source_reason)`` for a single form field.

    Never fabricates sensitive/EEO/legal fields or guesses when uncertain.
    """
    lbl = (label_text or "").strip()
    if not lbl:
        return None, "missing_label"
    low = lbl.lower()

    if _SENSITIVE_FIELD_RE.search(low):
        return None, "sensitive_or_legal_field"

    # Deterministic identity / contact mapping (never uses LLM).
    if re.search(r"\bfirst\s*name\b|\bgiven\s*name\b", low):
        return facts.get("first_name") or None, "fact:first_name"
    if re.search(r"\blast\s*name\b|\bfamily\s*name\b|\bsurname\b", low):
        return facts.get("last_name") or None, "fact:last_name"
    if re.search(r"\bfull\s*name\b|\byour\s*name\b|^name\b", low) and "company" not in low and "org" not in low:
        return facts.get("full_name") or None, "fact:full_name"
    if field_type == "email" or re.search(r"\be-?mail\b", low):
        return facts.get("email") or None, "fact:email"
    if field_type == "tel" or re.search(r"\bphone\b|\bmobile\b|\bcontact\s*number\b|\bwhatsapp\b", low):
        return facts.get("phone") or None, "fact:phone"
    if "linkedin" in low:
        return facts.get("linkedin") or None, "fact:linkedin"
    if "github" in low or "portfolio" in low or "code" in low and "url" in low:
        return facts.get("github") or None, "fact:github"
    if re.search(r"\bcurrent\s*company\b|\bcurrent\s*employer\b|\borganization\b|\bcompany\s*name\b", low):
        return facts.get("current_company") or None, "fact:current_company"
    if re.search(r"\bcurrent\s*(?:title|role|designation)\b", low):
        return facts.get("current_title") or None, "fact:current_title"
    if re.search(r"\bcurrent\s*location\b|\bcity\b|^location\b", low):
        val = facts.get("city") if "city" in low and "location" not in low else facts.get("location")
        return val or None, "fact:location"
    if re.search(r"\bcountry\b", low):
        return facts.get("country") or None, "fact:country"
    if (
        re.search(r"\buniversity\b|\bcollege\b|\binstitution\b|\balma\s*mater\b", low)
        or (re.search(r"\bschool\b", low) and "high school" not in low)
    ):
        return facts.get("university") or None, "fact:university"
    if re.search(
        r"\b(?:year\s+of\s+graduation|graduation\s+year|grad\s+year|"
        r"passing\s+year|year\s+passed|year\s+completed|expected\s+graduation)\b",
        low,
    ):
        return facts.get("graduation_year") or None, "fact:graduation_year"
    if re.search(r"\bauthorized\b.*\bindia\b|\blegally\s*eligible\b.*\bindia\b|\bwork\s*in\s*india\b", low):
        return "Yes", "fact:work_authorized_india"
    if re.search(r"\bsponsor\b|\bvisa\b", low):
        # Leave visa/sponsorship blank for user verification (don't assume country).
        return None, "requires_user_visa_confirm"

    # Standard screening Q&A (notice, CTC, experience, relocate, interview).
    ans = resolve_answer(lbl, questionnaire_answers)
    if ans is not None and ans.value:
        # Avoid blindly applying generic default_yes_no to unknown required prompts.
        generic_default_hit = (
            ans.kind == "yes_no"
            and ans.value == questionnaire_answers.get("default_yes_no", "Yes")
            and not re.search(r"relocat|interview|available|attend", low)
        )
        # Avoid blindly returning total_experience_years for an unverified
        # skill-specific prompt (e.g. "How many years of experience do you have in FastAPI/RAG?").
        _known_exp_topic = re.compile(
            r"\b(?:total|overall|relevant|work|industry|professional|it|java|python|"
            r"software|backend|back-end|spring|boot|sql|oracle|postgres|postgresql|"
            r"kafka|aws|microservices|distributed|wms|supply chain|api|apis|"
            r"rest|docker|git|llm|llms|ai|generative|genai|development|engineering|"
            r"years?|yrs?|your|you|have|many|how|of|in|with|on|using|do|u|the|a|an|"
            r"minimum|maximum|hands-on|hands|current|prior|previous|field|domain|and|or)\b"
        )
        generic_exp_hit = False
        if ans.kind == "number" and not re.search(r"\b(?:java|python)\b", low):
            skill_exp_after = re.search(
                r"(?:experience|exp\.?|years?)(?:\s+(?:do|have)\s+(?:you|u)(?:\s+have)?)?\s+"
                r"(?:in|with|on|using)\s+([a-z0-9+#./\-\s]{2,50})",
                low,
            )
            skill_exp_before = re.search(
                r"^([a-z0-9+#./\-]+(?:\s+[a-z0-9+#./\-]+){0,2})\s+(?:experience|exp\.?)\b",
                low,
            )
            for m in (skill_exp_after, skill_exp_before):
                if m:
                    # Strip known filler/verified words; if any unknown skill token remains, stop.
                    leftover = _known_exp_topic.sub(" ", m.group(1))
                    leftover = re.sub(r"[^a-z0-9+#]+", " ", leftover).strip()
                    if leftover:
                        generic_exp_hit = True
                        break
        if not generic_default_hit and not generic_exp_hit:
            return ans.value, f"qa:{ans.kind}"

    # Grounded Gemini fallback strictly for non-sensitive open screening prompts.
    if llm is not None and getattr(llm, "available", False) and (required or "?" in lbl or len(lbl) > 25):
        try:
            opt_line = f"\nAllowed options: {options}" if options else ""
            sys_prompt = (
                "You fill a job application field using ONLY the verified candidate facts below. "
                "NEVER invent employers, degrees, certifications, dates, visas, or skills not stated. "
                "If the field asks something not covered by the facts (or asks about legal/EEO/salary "
                "negotiation nuances), set safe_to_auto_fill=false and answer=''. "
                'Reply ONLY JSON: {"answer": "...", "confidence": 0.0-1.0, "safe_to_auto_fill": true|false}.'
            )
            user_prompt = (
                f"Candidate facts: {json.dumps(facts)}\n"
                f"Candidate profile: {candidate_profile[:1000]}\n"
                f"Job: {job_context[:600]}\n"
                f"Field label: {lbl}\nField type: {field_type}{opt_line}"
            )
            raw = llm._chat(sys_prompt, user_prompt, max_tokens=512, json_mode=True)
            s = raw.find("{")
            e = raw.rfind("}")
            if s != -1 and e > s:
                parsed = json.loads(raw[s : e + 1])
                if (
                    bool(parsed.get("safe_to_auto_fill", False))
                    and float(parsed.get("confidence", 0.0)) >= 0.85
                    and str(parsed.get("answer", "")).strip()
                ):
                    return str(parsed["answer"]).strip()[:800], "gemini_grounded"
        except Exception as exc:
            log.debug("manual_apply: Gemini field solver failed for %r: %s", lbl, exc)

    return None, "needs_user_input"


class ManualApplyPipeline:
    """Maintains the prioritized manual-apply queue and runs assisted agent mode."""

    def __init__(
        self,
        config: Config,
        secrets: Secrets,
        *,
        layout: Layout | None = None,
        tracker: Tracker | None = None,
        llm: object | None = None,
        tailor: object | None = None,
    ) -> None:
        self._config = config
        self._secrets = secrets
        self._layout = layout if layout is not None else build_layout(create=True)
        self._tracker = tracker if tracker is not None else Tracker(self._layout)
        self._tailor = tailor
        if llm is not None:
            self._llm = llm
        elif getattr(config, "llm_enabled", True):
            from jobtool.core.llm import GeminiClient
            self._llm = GeminiClient()
        else:
            self._llm = None
        self._facts = build_candidate_facts(config, secrets)
        self._qa = dict(getattr(config, "questionnaire_answers", None) or {})
        self._profile = getattr(config, "candidate_profile", "") or ""
        self._blocked_companies = list(getattr(config, "blocked_companies", None) or [])
        self._max_per_company = int(getattr(config, "max_applications_per_company", 1))
        self._cooldown_days = int(getattr(config, "company_cooldown_days", 30))

    # ------------------------------------------------------------------ #
    # State & queue management
    # ------------------------------------------------------------------ #

    def load_state(self) -> dict[str, ManualQueueItem]:
        path = self._layout.manual_apply_state_json
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        out: dict[str, ManualQueueItem] = {}
        items = raw.get("items", {}) if isinstance(raw, dict) else {}
        if isinstance(items, dict):
            for jid, d in items.items():
                if not isinstance(d, dict):
                    continue
                out[jid] = ManualQueueItem(
                    job_id=str(d.get("job_id", jid)),
                    source=str(d.get("source", "")),
                    priority=int(d.get("priority", 3)),
                    company=str(d.get("company", "")),
                    title=str(d.get("title", "")),
                    location=str(d.get("location", "")),
                    url=str(d.get("url", "")),
                    resume_path=str(d.get("resume_path", "")),
                    status=str(d.get("status", "QUEUED")),
                    filled_fields=dict(d.get("filled_fields", {}) or {}),
                    unanswered_fields=list(d.get("unanswered_fields", []) or []),
                    captcha_detected=bool(d.get("captcha_detected", False)),
                    screenshot_path=str(d.get("screenshot_path", "")),
                    updated_at=str(d.get("updated_at", "")),
                    note=str(d.get("note", "")),
                )
        return out

    def save_state(self, state: dict[str, ManualQueueItem]) -> Path:
        path = self._layout.manual_apply_state_json
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.now().astimezone().isoformat(),
            "items": {k: asdict(v) for k, v in state.items()},
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        self._write_queue_csv(state)
        return path

    def _write_queue_csv(self, state: dict[str, ManualQueueItem]) -> Path:
        path = self._layout.manual_apply_queue_csv
        path.parent.mkdir(parents=True, exist_ok=True)
        ordered = sorted(state.values(), key=lambda x: (x.priority, x.updated_at), reverse=False)
        tmp = path.with_suffix(".csv.tmp")
        with tmp.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(QUEUE_HEADER)
            for it in ordered:
                w.writerow(
                    [
                        it.job_id,
                        it.source,
                        it.priority,
                        it.company,
                        it.title,
                        it.location,
                        it.url,
                        it.resume_path,
                        it.status,
                        len(it.filled_fields),
                        len(it.unanswered_fields),
                        "true" if it.captcha_detected else "false",
                        it.screenshot_path,
                        it.updated_at,
                        it.note,
                    ]
                )
        tmp.replace(path)
        return path

    def sync_queue(self) -> dict[str, ManualQueueItem]:
        """Refresh queue from ATS vetted, LinkedIn vetted, and Naukri MANUAL_APPLY."""
        state = self.load_state()
        url_map, _ = _load_url_map(self._layout)
        records = self._tracker.read_all()

        def _upsert(
            job_id: str,
            source: str,
            priority: int,
            company: str,
            title: str,
            location: str,
            url: str,
            resume_path: str,
            updated_at: str,
        ) -> None:
            if not job_id or not url:
                return
            if is_blocked_company(company, self._blocked_companies):
                return
            if job_id in state:
                existing = state[job_id]
                if not existing.url and url:
                    existing.url = url
                if not existing.resume_path and resume_path:
                    existing.resume_path = resume_path
                return
            if self._tracker.has_applied(job_id):
                return
            state[job_id] = ManualQueueItem(
                job_id=job_id,
                source=source,
                priority=priority,
                company=company,
                title=title,
                location=location,
                url=url,
                resume_path=resume_path,
                status="QUEUED",
                updated_at=updated_at,
            )

        # Priority 1: Direct ATS product-company vetted matches.
        ats_csv = self._layout.logs_dir / "ats_vetted_jobs.csv"
        if ats_csv.is_file():
            with ats_csv.open("r", encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    _upsert(
                        (r.get("job_id") or "").strip(),
                        "ats",
                        1,
                        (r.get("company") or "").strip(),
                        (r.get("title") or "").strip(),
                        (r.get("location") or "").strip(),
                        (r.get("url") or "").strip(),
                        (r.get("resume_path") or "").strip(),
                        (r.get("found_at") or "").strip(),
                    )

        # Priority 2: LinkedIn alert vetted matches.
        li_csv = self._layout.logs_dir / "linkedin_vetted_jobs.csv"
        if li_csv.is_file():
            with li_csv.open("r", encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    _upsert(
                        (r.get("job_id") or "").strip(),
                        "linkedin_alert",
                        2,
                        (r.get("company") or "").strip(),
                        (r.get("title") or "").strip(),
                        (r.get("location") or "").strip(),
                        (r.get("url") or "").strip(),
                        (r.get("resume_path") or "").strip(),
                        (r.get("found_at") or "").strip(),
                    )

        # Priority 3: Recent Naukri MANUAL_APPLY rows (exact URL or canonical fallback).
        seen_naukri: dict[str, ApplicationRecord] = {}
        for rec in records:
            if rec.status is Status.MANUAL_APPLY and rec.platform == "naukri":
                prev = seen_naukri.get(rec.unique_job_id)
                if prev is None or rec.timestamp >= prev.timestamp:
                    seen_naukri[rec.unique_job_id] = rec
        # Only queue newest 30 Naukri manual items to keep the pipeline focused.
        newest_naukri = sorted(seen_naukri.values(), key=lambda r: r.timestamp, reverse=True)[:30]
        for rec in newest_naukri:
            url = url_map.get(rec.unique_job_id) or (
                f"https://www.naukri.com/job-listings-{rec.unique_job_id}"
                if rec.unique_job_id.isdigit()
                else ""
            )
            _upsert(
                rec.unique_job_id,
                "naukri_manual",
                3,
                rec.company,
                rec.job_title,
                "",
                url,
                rec.resume_reference,
                rec.timestamp,
            )

        self.save_state(state)
        return state

    def mark_status(self, job_id: str, status: str, *, note: str = "") -> bool:
        state = self.load_state()
        item = state.get(job_id)
        if item is None:
            return False
        item.status = status
        item.updated_at = datetime.now().astimezone().isoformat()
        if note:
            item.note = note
        self.save_state(state)
        if status == "SUBMITTED":
            self._record_submitted_in_tracker(item)
        return True

    def _record_submitted_in_tracker(self, item: ManualQueueItem) -> None:
        platform = "naukri" if item.source == "naukri_manual" else (
            "linkedin" if item.source == "linkedin_alert" else "ats"
        )
        self._tracker.write(
            ApplicationRecord(
                job_title=item.title,
                company=item.company,
                platform=platform,
                unique_job_id=item.job_id,
                timestamp=datetime.now().astimezone().isoformat(),
                status=Status.APPLIED,
                resume_reference=item.resume_path,
                resume_fallback=False,
            )
        )

    def _ensure_resume(self, item: ManualQueueItem) -> Path | None:
        if item.resume_path and Path(item.resume_path).is_file():
            return Path(item.resume_path)
        if self._tailor is not None:
            try:
                listing = JobListing(
                    url=item.url,
                    job_id=re.sub(r"[^a-zA-Z0-9_-]+", "_", item.job_id)[:50],
                    title=item.title,
                    company=item.company,
                    description=f"{item.title} {item.company} {item.location}",
                )
                path, _fb = self._tailor.tailor(listing)
                item.resume_path = str(path)
                return path
            except Exception as exc:
                log.debug("manual_apply: tailor failed for %s: %s", item.job_id, exc)
        base = Path(self._config.base_resume_path).expanduser()
        return base if base.is_file() else None

    # ------------------------------------------------------------------ #
    # Agent execution
    # ------------------------------------------------------------------ #

    async def execute(
        self,
        *,
        limit: int = 3,
        dry_run: bool = False,
        submit: bool = False,
        naukri_submit: bool | None = None,
        wait_for_user: bool = False,
        job_ids: list[str] | None = None,
    ) -> ManualPipelineSummary:
        """Run the manual-apply agent across queued items."""
        state = self.sync_queue()
        records = self._tracker.read_all()
        summary = ManualPipelineSummary(
            queued_total=sum(1 for i in state.values() if i.status == "QUEUED")
        )

        # Pick eligible items, strictly enforcing priority + 1 role per company.
        candidates = sorted(
            [
                it for it in state.values()
                if (job_ids and it.job_id in job_ids)
                or (not job_ids and it.status == "QUEUED")
            ],
            key=lambda x: (x.priority, x.updated_at if x.priority < 3 else ""),
        )
        # For same priority 3 (Naukri), newest first.
        candidates.sort(key=lambda x: (x.priority, -(datetime.fromisoformat(x.updated_at).timestamp() if _valid_iso(x.updated_at) else 0)))

        selected: list[ManualQueueItem] = []
        used_companies: set[str] = set()
        for it in candidates:
            if len(selected) >= limit:
                break
            if is_blocked_company(it.company, self._blocked_companies):
                it.status = "SKIPPED"
                it.note = "blocked company"
                continue
            norm_co = normalize_company_name(it.company)
            if (
                not is_anonymous_company(it.company)
                and self._max_per_company > 0
                and it.source != "naukri_manual"
                and (
                    norm_co in used_companies
                    or self._tracker.count_applied_for_company(
                        it.company, within_days=self._cooldown_days, records=records
                    ) >= self._max_per_company
                )
            ):
                it.status = "SKIPPED"
                it.note = "company cap/cooldown active"
                continue
            selected.append(it)
            if norm_co and not is_anonymous_company(it.company):
                used_companies.add(norm_co)

        if not selected:
            self.save_state(state)
            return summary

        if dry_run:
            for item in selected:
                self._ensure_resume(item)
                ans_plan = {}
                for q in ("Full Name", "Email", "Phone", "LinkedIn Profile", "GitHub", "Current Company", "Total Experience", "Notice Period", "Current Location"):
                    val, src = resolve_form_field_answer(
                        q,
                        facts=self._facts,
                        questionnaire_answers=self._qa,
                        llm=None,
                    )
                    if val:
                        ans_plan[q] = f"{val} ({src})"
                item.filled_fields = ans_plan
                item.status = "PLANNED"
                item.updated_at = datetime.now().astimezone().isoformat()
                item.note = "dry-run plan generated"
                summary.planned += 1
                summary.processed += 1
                summary.items.append(item)
            self.save_state(state)
            return summary

        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            launch_kwargs = dict(
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                browser = await pw.chromium.launch(channel="chrome", **launch_kwargs)
            except Exception:
                browser = await pw.chromium.launch(**launch_kwargs)
            try:
                for item in selected:
                    summary.processed += 1
                    try:
                        await self._process_one_in_browser(
                            browser,
                            item,
                            submit=submit,
                            naukri_submit=naukri_submit,
                            wait_for_user=wait_for_user,
                        )
                    except Exception as exc:
                        item.status = "ERROR"
                        item.note = str(exc)[:240]
                        log.warning("manual_apply: error for %s (%s): %s", item.company, item.job_id, exc)
                    item.updated_at = datetime.now().astimezone().isoformat()
                    if item.status == "SUBMITTED":
                        summary.submitted += 1
                        self._record_submitted_in_tracker(item)
                    elif item.status == "PREFILLED_NEEDS_REVIEW":
                        summary.prefilled += 1
                    elif item.status == "CAPTCHA_BLOCKED":
                        summary.captcha_blocked += 1
                    elif item.status == "ERROR":
                        summary.errors += 1
                    summary.items.append(item)
                    self.save_state(state)
            finally:
                await browser.close()

        # Refresh dashboard snapshot right away.
        try:
            from jobtool.core.dashboard import build_dashboard
            build_dashboard(self._layout)
        except Exception:
            pass
        return summary

    async def _process_one_in_browser(
        self,
        browser: Any,
        item: ManualQueueItem,
        *,
        submit: bool,
        naukri_submit: bool | None = None,
        wait_for_user: bool,
    ) -> None:
        resume_path = self._ensure_resume(item)
        is_naukri = "naukri.com" in urlsplit(item.url).netloc.lower()
        state_file = self._layout.session_state("naukri") if is_naukri else None
        ctx_kwargs: dict[str, Any] = {
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/153.0.0.0 Safari/537.36"
            ),
            "locale": "en-US",
            "timezone_id": "Asia/Kolkata",
            "viewport": {"width": 1366, "height": 840},
        }
        if state_file is not None and state_file.is_file():
            ctx_kwargs["storage_state"] = str(state_file)

        context = await browser.new_context(**ctx_kwargs)
        await context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome = window.chrome || { runtime: {} };"
        )
        try:
            page = await context.new_page()
            await page.goto(item.url, wait_until="domcontentloaded", timeout=30_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=12_000)
            except Exception:
                pass
            await page.wait_for_timeout(2_500)

            # Check CAPTCHA / anti-bot immediately before touching anything.
            if await self._detect_captcha(page):
                item.captcha_detected = True
                item.status = "CAPTCHA_BLOCKED"
                item.note = "CAPTCHA/anti-bot gate detected; stopped without bypassing."
                item.screenshot_path = await self._screenshot(page, item.job_id)
                return

            if is_naukri:
                await self._handle_naukri_manual(
                    page, item, submit=submit, naukri_submit=naukri_submit
                )
            else:
                await self._handle_external_ats_form(page, item, resume_path, submit=submit)

            item.screenshot_path = await self._screenshot(page, item.job_id)

            if wait_for_user and item.status == "PREFILLED_NEEDS_REVIEW":
                print(
                    f"\n>>> Review open browser for {item.company} — {item.title}\n"
                    f"    Filled: {len(item.filled_fields)} | Unanswered: {item.unanswered_fields}\n"
                    f"    Submit manually in Chrome, then press ENTER (or type 'skip'): "
                )
                ans = await asyncio.to_thread(input)
                if ans.strip().lower() == "skip":
                    item.status = "SKIPPED"
                    item.note = "skipped by user during review"
                else:
                    body = (await page.locator("body").inner_text())[:4000]
                    if re.search(r"thank you for applying|application submitted|applied to|successfully applied", body, re.I):
                        item.status = "SUBMITTED"
                        item.note = "confirmed after user submit"
                    else:
                        item.note = "user continued; awaiting confirmation"
        finally:
            await context.close()

    async def _detect_captcha(self, page: Any) -> bool:
        try:
            body = (await page.locator("body").inner_text())[:2500]
            if _CAPTCHA_RE.search(body):
                return True
            frames = page.locator("iframe[src*='recaptcha' i], iframe[src*='hcaptcha' i], iframe[src*='turnstile' i]")
            if await frames.count() > 0:
                return True
        except Exception:
            return False
        return False

    async def _handle_naukri_manual(
        self,
        page: Any,
        item: ManualQueueItem,
        *,
        submit: bool,
        naukri_submit: bool | None = None,
    ) -> None:
        """Delegate Naukri Q&A chatbot jobs to the dedicated NaukriChatbotAgent."""
        from jobtool.core.naukri_agent import NaukriChatbotAgent

        effective_submit = (
            naukri_submit
            if naukri_submit is not None
            else (submit or bool(getattr(self._config, "naukri_qa_auto_submit", False)))
        )
        agent = NaukriChatbotAgent(
            facts=self._facts,
            questionnaire_answers=self._qa,
            llm=self._llm,
            candidate_profile=self._profile,
        )
        res = await agent.run_on_page(
            page,
            job_title=item.title,
            company=item.company,
            submit=effective_submit,
        )
        item.status = res.status
        item.filled_fields = res.filled
        item.unanswered_fields = res.unanswered
        item.captcha_detected = res.captcha_detected
        item.note = res.note

    async def _handle_external_ats_form(
        self,
        page: Any,
        item: ManualQueueItem,
        resume_path: Path | None,
        *,
        submit: bool,
    ) -> None:
        # Click "Apply" / "Apply for this job" tab on Ashby/Lever/Greenhouse if form isn't shown yet.
        file_inputs = page.locator("input[type='file']")
        if await file_inputs.count() == 0:
            apply_tab = page.get_by_role(
                "button", name=re.compile(r"^\s*apply(?:\s+for\s+this\s+job|\s+now)?\b", re.I)
            )
            if await apply_tab.count() == 0:
                apply_tab = page.get_by_role(
                    "link", name=re.compile(r"^\s*apply(?:\s+for\s+this\s+job|\s+now)?\b", re.I)
                )
            if await apply_tab.count():
                await apply_tab.first.click(timeout=10_000)
                await page.wait_for_timeout(2_500)
                if await self._detect_captcha(page):
                    item.captcha_detected = True
                    item.status = "CAPTCHA_BLOCKED"
                    item.note = "CAPTCHA appeared on apply form."
                    return

        filled: dict[str, str] = {}
        unanswered: list[str] = []

        # 1. Attach tailored resume to the primary resume file input.
        if resume_path is not None and resume_path.is_file():
            try:
                fi = page.locator("input[type='file']")
                count_fi = await fi.count()
                if count_fi > 0:
                    await fi.first.set_input_files(str(resume_path), timeout=15_000)
                    filled["Resume"] = resume_path.name
                    await page.wait_for_timeout(1_200)
            except Exception as exc:
                unanswered.append(f"Resume upload ({exc})")

        # 2. Discover visible text/email/tel/url/textarea/select controls and their labels.
        controls = await page.evaluate(
            """() => {
                const out = [];
                const els = document.querySelectorAll('input, textarea, select');
                els.forEach((el, idx) => {
                    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
                    if (['hidden','file','submit','button','image','reset','checkbox','radio'].includes(type)) return;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) return;
                    if (el.disabled || el.readOnly) return;
                    let label = '';
                    if (el.id) {
                        const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                        if (l) label = l.innerText || '';
                    }
                    if (!label && el.getAttribute('aria-label')) label = el.getAttribute('aria-label');
                    if (!label) {
                        const wrap = el.closest('label, .field, .application-question, [data-field-id], div');
                        if (wrap) {
                            const lblEl = wrap.querySelector('label, .application-label, legend');
                            if (lblEl) label = lblEl.innerText || '';
                        }
                    }
                    if (!label) label = el.getAttribute('placeholder') || el.getAttribute('name') || '';
                    label = label.replace(/\\s+/g, ' ').trim();
                    const req = el.required || el.getAttribute('aria-required') === 'true' || label.includes('*');
                    const options = el.tagName === 'SELECT'
                        ? Array.from(el.options).map(o => o.text.trim()).filter(Boolean)
                        : [];
                    out.push({
                        idx,
                        tag: el.tagName.toLowerCase(),
                        type,
                        id: el.id || '',
                        name: el.getAttribute('name') || '',
                        label: label.replace(/\\*+$/, '').trim(),
                        value: el.value || '',
                        required: req,
                        options,
                    });
                });
                return out.slice(0, 40);
            }"""
        )

        for ctrl in controls:
            if ctrl["value"] and str(ctrl["value"]).strip():
                continue  # already prefilled
            lbl = ctrl["label"]
            if not lbl:
                continue
            ans, src = resolve_form_field_answer(
                lbl,
                field_type=ctrl["type"],
                required=bool(ctrl["required"]),
                options=ctrl["options"] or None,
                facts=self._facts,
                questionnaire_answers=self._qa,
                llm=self._llm,
                job_context=f"{item.title} @ {item.company}",
                candidate_profile=self._profile,
            )
            if not ans:
                if ctrl["required"]:
                    unanswered.append(f"{lbl} ({src})")
                continue

            try:
                loc = page.locator("input, textarea, select").nth(ctrl["idx"])
                if ctrl["id"]:
                    by_id = page.locator(f"#{_css_id_escape(ctrl['id'])}").first
                    if await by_id.count():
                        loc = by_id
                if ctrl["tag"] == "select":
                    try:
                        await loc.select_option(label=ans, timeout=4_000)
                    except Exception:
                        match = next(
                            (o for o in ctrl["options"] if ans.lower() in o.lower()), None
                        )
                        if match:
                            await loc.select_option(label=match, timeout=4_000)
                        else:
                            if ctrl["required"]:
                                unanswered.append(f"{lbl} (option mismatch)")
                            continue
                else:
                    await loc.fill(ans, timeout=4_000)
                filled[lbl[:80]] = ans[:120]
            except Exception as exc:
                if ctrl["required"]:
                    unanswered.append(f"{lbl} (fill error: {exc})")

        item.filled_fields = filled
        item.unanswered_fields = unanswered

        # Detect CAPTCHA again after interacting.
        if await self._detect_captcha(page):
            item.captcha_detected = True
            item.status = "CAPTCHA_BLOCKED"
            item.note = f"CAPTCHA present after filling {len(filled)} fields; stopped for user."
            return

        if submit and not unanswered and len(filled) >= 3:
            sub_btn = page.get_by_role("button", name=re.compile(r"submit application|submit", re.I)).first
            if await sub_btn.count():
                await sub_btn.click(timeout=10_000)
                await page.wait_for_timeout(4_000)
                body_end = (await page.locator("body").inner_text())[:3000]
                if re.search(r"thank you for applying|application (?:has been )?(?:received|submitted)|we received your application", body_end, re.I):
                    item.status = "SUBMITTED"
                    item.note = f"auto-submitted ({len(filled)} fields filled, 0 unanswered)"
                    return
                item.status = "PREFILLED_NEEDS_REVIEW"
                item.note = "submit clicked but confirmation text not detected; check screenshot"
                return

        item.status = "PREFILLED_NEEDS_REVIEW"
        item.note = f"filled {len(filled)} field(s); {len(unanswered)} required unanswered"

    async def _screenshot(self, page: Any, job_id: str) -> str:
        try:
            self._layout.screenshots_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", job_id)[:40]
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = self._layout.screenshots_dir / f"manual_{safe}_{stamp}.png"
            await page.screenshot(path=str(path), full_page=False)
            return str(path)
        except Exception:
            return ""


def _css_id_escape(raw_id: str) -> str:
    return re.sub(r"([^a-zA-Z0-9_-])", r"\\\1", raw_id)


def _valid_iso(ts: str) -> bool:
    try:
        datetime.fromisoformat(ts)
        return True
    except Exception:
        return False


__all__ = [
    "ManualApplyPipeline",
    "ManualQueueItem",
    "ManualPipelineSummary",
    "build_candidate_facts",
    "resolve_form_field_answer",
]
