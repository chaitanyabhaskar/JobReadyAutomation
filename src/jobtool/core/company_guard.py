"""Anti-spam role, seniority, experience, and company deduplication guards.

Pure, side-effect-free helpers shared by the Scraper_Engine, Tracker,
AppliedMailChecker, and FollowUpMailer so all components agree on:

- How company names are normalized across Naukri variants (e.g. "Infosys Limited"
  and "Infosys" -> ``"infosys"``; "IBM India Pvt. Ltd." -> ``"ibm"``).
- Which company names are anonymous/generic placeholders ("Confidential",
  "Leading Client", "MNC's") that must not collapse unrelated employers.
- How job titles are normalized to catch reposted/variant duplicates
  (e.g. "Java Developer (2-9 y)" and "Java Developer - Pan India").
- Deterministic pre-LLM checks for seniority/level mismatch, unrelated role
  families, and experience bands before burning LLM calls or applying.
"""

from __future__ import annotations

import re
from typing import Sequence

#: Legal / regional / generic suffixes stripped from the END of a company name
#: when normalizing (only stripped when at least one meaningful token remains).
_COMPANY_SUFFIXES: frozenset[str] = frozenset(
    {
        "pvt",
        "private",
        "ltd",
        "limited",
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "llc",
        "llp",
        "co",
        "company",
        "technologies",
        "technology",
        "tech",
        "solutions",
        "solution",
        "services",
        "service",
        "systems",
        "system",
        "software",
        "consulting",
        "consultancy",
        "global",
        "group",
        "india",
        "enterprises",
        "enterprise",
        "infotech",
        "digital",
    }
)

#: Placeholder company labels that represent unnamed agencies/clients rather than
#: a single identifiable employer.
_ANONYMOUS_COMPANIES: frozenset[str] = frozenset(
    {
        "",
        "confidential",
        "undisclosed",
        "leading client",
        "reputed client",
        "mnc",
        "mncs",
        "mnc s",
        "client",
        "hiring for mnc",
        "hiring for client",
        "top mnc",
        "leading mnc",
        "unknown",
        "na",
        "n a",
    }
)

#: Default title patterns indicating seniority/level mismatch or non-backend role
#: families for a mid-level (~3 YoE) backend engineer.
DEFAULT_BLOCKED_TITLE_KEYWORDS: tuple[str, ...] = (
    # Seniority / leadership levels above mid-level (~3 YoE)
    "senior",
    "sr.",
    "sr",
    "sse",
    "sde iii",
    "sde-iii",
    "sde 3",
    "sde iv",
    "sde-iv",
    "sde 4",
    "software engineer iii",
    "software engineer 3",
    "l5",
    "l6",
    "lead",
    "tech lead",
    "team lead",
    "staff",
    "principal",
    "architect",
    "manager",
    "director",
    "head of",
    "vp",
    "vice president",
    "avp",
    "specialist",
    "consultant",
    # Too junior / entry-only
    "intern",
    "internship",
    "fresher",
    "freshers",
    "trainee",
    "apprentice",
    # Non-backend / unrelated roles frequently leaked by broad searches
    "sdet",
    "qa engineer",
    "qa/qc",
    "quality engineer",
    "test engineer",
    "automation tester",
    "manual tester",
    "testing",
    "production support",
    "technical support",
    "application support",
    "l1 support",
    "l2 support",
    "helpdesk",
    "service desk",
    "walk-in",
    "walkin",
    "recruiter",
    "talent acquisition",
    "human resources",
    "hr executive",
    "hr specialist",
    "sales",
    "business development",
    "marketing",
    "finance",
    "accountant",
    "accounting",
    "auditor",
    "mechanical",
    "civil engineer",
    "electrical engineer",
    "plc",
    "hvac",
    "drone",
    "pilot",
    "machine operator",
    "procurement",
    "insurance",
    "product design",
    "product designer",
    "ux designer",
    "ui/ux",
    "graphic designer",
    "content writer",
    "content strategist",
    "copywriter",
    "scrum master",
    "project manager",
    "product manager",
    "business analyst",
    "palantir",
    "genesys",
    "control-m",
    "sap ",
    "temenos",
    "mainframe",
    "cobol",
    "as400",
    "salesforce",
    "servicenow",
    "workday",
    "embedded",
    "firmware",
)

#: Matches experience ranges like "5-10 yrs", "4 to 8 years", "6+ yrs", "3 - 6 YRS".
_EXP_RANGE_RE = re.compile(
    r"\b(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|to|–|—)\s*(\d{1,2})\s*)?(?:yrs?|years?|y)\b",
    re.IGNORECASE,
)

#: Strips parenthesized noise like "(2-9 y)", "(3-6 years)", "[Remote]".
_PAREN_NOISE_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")

#: Trailing location/variant markers stripped when comparing duplicate titles.
_TITLE_VARIANT_SUFFIX_RE = re.compile(
    r"\b\d{1,2}\s*(?:to|-|–|—)\s*\d{1,2}\s*(?:yrs?|years?|y)\b|"
    r"\b(?:pan india|remote|hybrid|wfh|work from home|bangalore|bengaluru|"
    r"hyderabad|pune|chennai|mumbai|noida|gurgaon|gurugram|delhi|kolkata|"
    r"immediate|urgent|hiring|inf|yrs?|years?|n)\b",
    re.IGNORECASE,
)

#: Non-alphanumeric separator cleanup.
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_company_name(company: str | None) -> str:
    """Normalize a company name for cross-listing deduplication.

    Examples:
        ``"Infosys Limited"`` -> ``"infosys"``
        ``"IBM India Pvt. Ltd."`` -> ``"ibm"``
        ``"CGI"`` -> ``"cgi"``
    """
    if not company:
        return ""
    cleaned = _NON_ALNUM_RE.sub(" ", company.lower()).strip()
    if not cleaned:
        return ""
    tokens = cleaned.split()
    while len(tokens) > 1 and tokens[-1] in _COMPANY_SUFFIXES:
        tokens.pop()
    # Collapse e.g. "mnc s" edge cases safely.
    return " ".join(tokens)


def is_anonymous_company(company: str | None) -> bool:
    """Return True for blank or unnamed placeholder company labels."""
    raw = _NON_ALNUM_RE.sub(" ", (company or "").lower()).strip()
    if raw in _ANONYMOUS_COMPANIES:
        return True
    norm = normalize_company_name(company)
    if norm in _ANONYMOUS_COMPANIES:
        return True
    return raw.startswith("hiring for ") or raw.startswith("leading ")


def normalize_title(title: str | None) -> str:
    """Normalize a job title to catch reposted variants at the same company."""
    if not title:
        return ""
    text = _PAREN_NOISE_RE.sub(" ", title.lower())
    text = _TITLE_VARIANT_SUFFIX_RE.sub(" ", text)
    text = _NON_ALNUM_RE.sub(" ", text).strip()
    return text


def extract_experience_bounds(text: str) -> tuple[int | None, int | None]:
    """Extract the most plausible ``(min_years, max_years)`` stated in ``text``.

    Ignores implausible numbers (e.g. "110 Vacancies" or calendar years like
    "2026"). Returns ``(None, None)`` when no experience requirement is found.
    """
    if not text:
        return None, None
    best: tuple[int | None, int | None] = (None, None)
    for m in _EXP_RANGE_RE.finditer(text):
        # Guard against matching a lone "2 y" unrelated fragment without "+"/"-".
        raw = m.group(0)
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) is not None else None
        if lo > 25 or (hi is not None and (hi > 30 or hi < lo)):
            continue
        if hi is None and "+" not in raw and "plus" not in raw.lower():
            # Require nearby "experience"/"exp" context for single-number matches
            # like "3 years" so phrases like "founded 10 years ago" don't trip.
            window_start = max(0, m.start() - 30)
            window_end = min(len(text), m.end() + 30)
            ctx = text[window_start:window_end].lower()
            if not re.search(r"exp|experience|minimum|min\b|at least|require", ctx):
                continue
        if hi is None and ("+" in raw or "plus" in raw.lower()):
            return (lo, None)
        best = (lo, hi)
        if hi is not None:
            return best
    return best


def _keyword_matches_title(keyword: str, title_lower: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    # Use word boundaries on alphanumeric ends so e.g. "sr" doesn't match "sre"
    # or "hr" doesn't match "three", while "sr." and "sde-iii" still match.
    escaped = re.escape(kw)
    left = r"\b" if kw[0].isalnum() else ""
    right = r"\b" if kw[-1].isalnum() else ""
    return bool(re.search(f"{left}{escaped}{right}", title_lower))


def check_role_level_fit(
    title: str | None,
    description: str = "",
    *,
    blocked_title_keywords: Sequence[str] | None = None,
    candidate_years: int = 0,
    max_required_experience_years: int = 0,
) -> tuple[bool, str]:
    """Deterministic pre-LLM filter for title seniority/role & experience band.

    Returns ``(True, "")`` when the listing passes deterministic checks, or
    ``(False, reason)`` when it clearly violates the candidate's target level or
    role family.
    """
    title_clean = (title or "").strip()
    title_lower = title_clean.lower()

    keywords = (
        tuple(blocked_title_keywords)
        if blocked_title_keywords is not None
        else DEFAULT_BLOCKED_TITLE_KEYWORDS
    )
    for kw in keywords:
        if title_lower and _keyword_matches_title(kw, title_lower):
            return False, f"blocked title keyword {kw.strip()!r}"

    # Check experience range in title first (highest precision), then card/JD.
    if max_required_experience_years > 0 or candidate_years > 0:
        for source_label, text in (("title", title_clean), ("description", description[:1200])):
            lo, hi = extract_experience_bounds(text)
            if lo is None:
                continue
            if max_required_experience_years > 0 and lo > max_required_experience_years:
                band = f"{lo}-{hi} yrs" if hi is not None else f"{lo}+ yrs"
                return (
                    False,
                    f"experience too senior ({band} in {source_label}; max min={max_required_experience_years})",
                )
            if candidate_years >= 2 and hi is not None and hi <= max(1, candidate_years - 2):
                return (
                    False,
                    f"experience too junior ({lo}-{hi} yrs in {source_label}; candidate={candidate_years})",
                )
            break

    return True, ""


def company_matches_text(company: str, text_lower: str) -> bool:
    """Return True if ``company`` appears in ``text_lower`` on word boundaries.

    Avoids false-positive substring matches like short names ``"EA"`` matching
    inside ``"team"`` or ``"create"``.
    """
    c = (company or "").strip().lower()
    if len(c) < 2 or is_anonymous_company(c):
        return False
    norm = normalize_company_name(c)
    candidates = {c}
    if norm and len(norm) >= 2 and not is_anonymous_company(norm):
        candidates.add(norm)
    for cand in sorted(candidates, key=len, reverse=True):
        escaped = re.escape(cand)
        if re.search(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", text_lower):
            return True
    return False


def is_blocked_company(company: str | None, blocked_companies: Sequence[str] | None) -> bool:
    """Return True if ``company`` matches any entry in ``blocked_companies``."""
    if not company or not blocked_companies:
        return False
    norm = normalize_company_name(company)
    raw = _NON_ALNUM_RE.sub(" ", company.lower()).strip()
    if not norm and not raw:
        return False
    for entry in blocked_companies:
        e_norm = normalize_company_name(entry)
        e_raw = _NON_ALNUM_RE.sub(" ", (entry or "").lower()).strip()
        if (e_norm and norm == e_norm) or (e_raw and raw == e_raw):
            return True
    return False


__all__ = [
    "DEFAULT_BLOCKED_TITLE_KEYWORDS",
    "normalize_company_name",
    "is_anonymous_company",
    "is_blocked_company",
    "normalize_title",
    "extract_experience_bounds",
    "check_role_level_fit",
    "company_matches_text",
]
