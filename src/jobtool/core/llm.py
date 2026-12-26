"""Minimal Google Gemini REST API client using only the standard library.

Calls Gemini's ``generateContent`` endpoint via ``urllib`` so the tool adds no
new dependencies. The API key is read from ``GEMINI_API_KEY`` (or fallback
``GOOGLE_API_KEY``) in the environment -- never from ``config.json`` -- and is
sent in the ``x-goog-api-key`` HTTP header (never in the URL query string) so it
cannot leak into URLs or error messages.

Task helpers:
- :meth:`GeminiClient.extract_keywords` -- pull the most important skills/keywords
  from a job description.
- :meth:`GeminiClient.rank_resume_blocks` -- reorder existing resume content
  blocks by relevance to a job description (no fabrication).
- :meth:`GeminiClient.score_job_fit` -- strict JSON fit verdict targeting
  mid-level backend / distributed-systems / LLM roles at product-based
  companies (fintech / fin-corp, AI-focused, and WMS / supply-chain SaaS).

All calls are best-effort: on a missing key, network error, rate limit, or bad
response the methods raise :class:`LLMUnavailable`, and callers fail safe
(resume tailoring falls back to local keyword reordering; job fit-gate declines
rather than spam-applying).
"""

from __future__ import annotations

import json
import os
import re as _re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

GEMINI_API_KEY_ENV = "GEMINI_API_KEY"
GOOGLE_API_KEY_ENV = "GOOGLE_API_KEY"
GEMINI_MODEL_ENV = "GEMINI_MODEL"
_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
#: Default fast/cost-effective Gemini model. Overridable via ``GEMINI_MODEL``.
_DEFAULT_MODEL = "gemini-3.5-flash-lite"


def _parse_retry_seconds(detail: str, retry_after_header: str | None = None) -> float | None:
    """Extract a suggested retry delay in seconds from HTTP 429/503 responses.

    Supports the ``Retry-After`` header, Gemini's JSON ``"retryDelay": "12s"``
    field, and natural-language hints like ``"try again in 1.23s"`` /
    ``"Please retry in 500ms"``.
    """
    if retry_after_header:
        try:
            val = float(retry_after_header.strip())
            if val > 0:
                return val
        except (ValueError, TypeError):
            pass
    if not detail:
        return None
    m_delay = _re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', detail, _re.IGNORECASE)
    if m_delay:
        return float(m_delay.group(1))
    m_ms = _re.search(r"(?:try again|retry)\s+in\s+(\d+(?:\.\d+)?)\s*ms", detail, _re.IGNORECASE)
    if m_ms:
        return float(m_ms.group(1)) / 1000.0
    m_s = _re.search(r"(?:try again|retry)\s+in\s+(\d+(?:\.\d+)?)\s*s", detail, _re.IGNORECASE)
    if m_s:
        return float(m_s.group(1))
    m_min = _re.search(r"(?:try again|retry)\s+in\s+(\d+(?:\.\d+)?)\s*m", detail, _re.IGNORECASE)
    if m_min:
        return float(m_min.group(1)) * 60.0
    return None


class LLMUnavailable(Exception):
    """Raised when the LLM cannot be used (no key, network/rate/parse failure)."""


@dataclass
class JobFit:
    """An LLM fit decision for one job vs. the candidate's profile.

    ``apply`` is the yes/no recommendation; ``confidence`` is 0.0-1.0; ``reason``
    is a short human-readable rationale (surfaced in logs / notifications).
    """

    apply: bool
    confidence: float
    reason: str


@dataclass
class GeminiClient:
    """Thin Google Gemini ``generateContent`` client over stdlib ``urllib``."""

    api_key: str | None = None
    model: str | None = None
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        self.api_key = (
            self.api_key
            or os.environ.get(GEMINI_API_KEY_ENV)
            or os.environ.get(GOOGLE_API_KEY_ENV)
        )
        self.model = self.model or os.environ.get(GEMINI_MODEL_ENV) or _DEFAULT_MODEL

    @property
    def available(self) -> bool:
        """Whether an API key is configured (necessary, not sufficient)."""
        return bool(self.api_key and self.api_key.strip())

    # ------------------------------------------------------------------ #
    # Low-level call
    # ------------------------------------------------------------------ #

    def _chat(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 1024,
        json_mode: bool = False,
    ) -> str:
        """Send a single Gemini ``generateContent`` request and return text.

        Raises :class:`LLMUnavailable` on any failure so callers can fall back.
        """
        if not self.available:
            raise LLMUnavailable(f"{GEMINI_API_KEY_ENV} is not set")

        gen_config: dict[str, object] = {
            "temperature": 0.2,
            "maxOutputTokens": max_tokens,
        }
        if json_mode:
            gen_config["responseMimeType"] = "application/json"

        payload = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": gen_config,
            }
        ).encode("utf-8")

        url = f"{_GEMINI_BASE_URL}/{self.model}:generateContent"
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "x-goog-api-key": self.api_key or "",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        last_err: Exception | None = None
        for attempt in range(4):  # initial try + 3 retries
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    body = resp.read().decode("utf-8")
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8")
                except Exception:
                    pass
                if exc.code in (429, 503) and attempt < 3:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    wait = _parse_retry_seconds(detail, retry_after) or (3.0 * (attempt + 1))
                    time.sleep(min(wait, 25.0))
                    last_err = LLMUnavailable(f"Gemini HTTP {exc.code} (retry {attempt+1})")
                    continue
                raise LLMUnavailable(f"Gemini HTTP {exc.code}: {detail[:200]}") from exc
            except Exception as exc:  # URLError, timeout, etc.
                last_err = exc
                if attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise LLMUnavailable(f"Gemini request failed: {exc}") from exc
        else:
            raise LLMUnavailable(f"Gemini request failed after retries: {last_err}")

        return _extract_gemini_text(body)

    # ------------------------------------------------------------------ #
    # Task helpers
    # ------------------------------------------------------------------ #

    def extract_keywords(self, job_description: str, *, limit: int = 25) -> list[str]:
        """Return the most relevant skills/keywords from a job description."""
        system = (
            "You extract the key technical skills, tools, and role keywords from a "
            "job description. Reply with ONLY a comma-separated list, lowercase, no "
            "prose, no numbering."
        )
        user = f"Job description:\n{job_description[:4000]}\n\nTop {limit} keywords:"
        text = self._chat(system, user, max_tokens=1024)
        parts = [p.strip().lower() for p in text.replace("\n", ",").split(",")]
        seen: list[str] = []
        for p in parts:
            if p and p not in seen:
                seen.append(p)
        return seen[:limit]

    def rank_resume_blocks(
        self, blocks: list[str], job_description: str, *, keywords: list[str] | None = None
    ) -> list[int]:
        """Return ``blocks`` indices ordered most- to least-relevant for the job.

        The LLM only *reorders* existing blocks; it never invents content. The
        returned list is a permutation of ``range(len(blocks))``.
        """
        numbered = "\n".join(f"[{i}] {b[:200]}" for i, b in enumerate(blocks))
        kw = ", ".join(keywords or [])
        system = (
            "You rank resume content blocks by relevance to a job. You MUST NOT "
            "invent content. Output ONLY a JSON array of the block indices, most "
            "relevant first, each index exactly once. Example: [3,0,1,2]. No other text."
        )
        user = (
            f"Job description:\n{job_description[:3000]}\n\n"
            f"Target keywords: {kw}\n\nBlocks:\n{numbered}\n\nJSON array:"
        )
        text = self._chat(system, user, max_tokens=2048, json_mode=True)
        order: list[int] = []
        start = text.find("[")
        end = text.find("]", start + 1)
        if start != -1 and end != -1 and end > start:
            candidates = text[start + 1 : end].replace("\n", ",").split(",")
        else:
            candidates = _re.findall(r"\d+", text)
        for tok in candidates:
            tok = tok.strip().strip("[]")
            if tok.isdigit():
                idx = int(tok)
                if 0 <= idx < len(blocks) and idx not in order:
                    order.append(idx)
        if not order:
            raise LLMUnavailable(f"LLM ranking returned no usable indices: {text[:120]!r}")
        for idx in range(len(blocks)):
            if idx not in order:
                order.append(idx)
        return order

    def score_job_fit(self, job_description: str, candidate_profile: str) -> JobFit:
        """Decide whether the candidate should apply to this job.

        Strictly screens for mid-level backend / distributed-systems / LLM roles
        at **product-based companies** (especially fin-corp/fintech, AI-focused,
        and WMS / supply-chain SaaS products) anywhere in India.
        """
        system = (
            "You are a strict job-application screener protecting a candidate from "
            "spam-applying to poorly matched, IT-services, or wrong-level roles. "
            "Set apply=true ONLY when ALL of the following hold: "
            "(1) The employer is a PRODUCT-BASED company OR a product-company GCC / "
            "R&D engineering hub (e.g. JPMorgan, Goldman Sachs, Visa, Mastercard, "
            "PayPal, Intuit, Fidelity, Wells Fargo, Barclays, Citi, Amex, Adobe, "
            "Google, Microsoft, Razorpay, PhonePe, CRED, Stripe, Databricks, Snowflake, "
            "Manhattan Associates, Blue Yonder, Ecolab Global Services, Delhivery, etc.). "
            "Reject pure IT-services, staffing, body-shopping, recruiting agencies, "
            "and generic bulk-hiring listings (e.g. '110 Vacancies'). "
            "(2) The core role matches the candidate's backend / distributed-systems / "
            "software engineering domain (including backend-heavy full-stack or "
            "LLM-powered backend/API roles matching Java, Spring Boot, Python, SQL, "
            "Kafka, AWS, or LLM/agent workflows). "
            "(3) The seniority level fits ~2-4 years of experience. Treat experience "
            "ranges by their MINIMUM years: e.g. '2-5 yrs', '3-6 yrs', or '3-8 yrs' "
            "IS a fit for a 3-year candidate; reject ONLY when the minimum required is "
            "5+ years OR the title is Senior, Sr, SSE, SDE-III, SDE 3, Lead, Staff, "
            "Principal, Architect, Manager, Director, Specialist, Intern, Fresher, or Trainee. "
            "(4) It is NOT a mismatched specialization or profession (reject sales, HR, "
            "recruiting, finance operations, credit control, audit, marketing, design, UX, "
            "mechanical, hardware, warehouse operations, logistics ops, embedded C/C++, "
            "graphics, pure ML/data-science research, ETL/Control-M data engineering, "
            "Palantir, Genesys, SAP, Salesforce, ServiceNow, Mainframe, SDET, QA/testing, "
            "production/L1/L2 support, or DevOps/infra-only). "
            "(5) Location is in India (any city or remote in India is acceptable). "
            "When genuinely uncertain or details are missing, set apply=false. "
            "Reply with ONLY compact JSON: {\"apply\": true|false, "
            "\"confidence\": 0.0-1.0, \"reason\": \"<=15 word reason\"}. "
            "Keep reason under 15 words. No prose outside the JSON."
        )
        user = (
            f"Candidate profile:\n{candidate_profile[:1500]}\n\n"
            f"Job description:\n{job_description[:2500]}\n\nVerdict JSON:"
        )
        text = self._chat(system, user, max_tokens=1024, json_mode=True).strip()
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise LLMUnavailable(f"job-fit response not JSON: {text[:120]}")
        try:
            data = json.loads(text[start : end + 1])
            apply = bool(data.get("apply", False))
            conf = float(data.get("confidence", 0.0))
            conf = max(0.0, min(1.0, conf))
            reason = str(data.get("reason", "")).strip()[:200]
        except Exception as exc:
            raise LLMUnavailable(f"job-fit JSON parse failed: {exc}") from exc
        return JobFit(apply=apply, confidence=conf, reason=reason)


def _extract_gemini_text(body: str) -> str:
    """Extract concatenated non-thought text parts from a Gemini response."""
    try:
        data = json.loads(body)
        candidates = data.get("candidates") or []
        if not candidates:
            raise ValueError("response contained no candidates")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        texts = [
            p.get("text", "")
            for p in parts
            if isinstance(p, dict) and not p.get("thought", False) and isinstance(p.get("text"), str)
        ]
        return "".join(texts)
    except Exception as exc:
        raise LLMUnavailable(f"Gemini response parse failed: {exc}") from exc


__all__ = [
    "GeminiClient",
    "JobFit",
    "LLMUnavailable",
    "GEMINI_API_KEY_ENV",
    "GOOGLE_API_KEY_ENV",
    "GEMINI_MODEL_ENV",
]
