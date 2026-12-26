"""Questionnaire answer resolution for Naukri's post-apply Q&A chatbot.

Naukri frequently opens a short chatbot after "Apply" asking screening questions
(notice period, current/expected CTC, years of experience, availability, yes/no
screeners). This module maps a question's visible text to an answer drawn from the
user's configured ``questionnaire_answers`` (see config.json), plus sensible
fallbacks.

The matching (:func:`resolve_answer`) is pure and unit-testable: given the question
text and the answers mapping, it returns the string to type, the chip/option to
pick, or ``None`` when it cannot confidently answer (the caller then declines the
job rather than submitting a wrong answer).

Design intent (per the user): the questions are basic, so match on robust keyword
cues and keep a conservative default. Never fabricate beyond the user's configured
values and the explicit defaults.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Answer:
    """A resolved answer. ``value`` is what to type / which option to choose.

    ``kind`` is a hint: "number", "yes_no", or "text" -- used by the filler to
    prefer the right input strategy (e.g. click a Yes chip vs. type a number).
    """

    value: str
    kind: str  # "number" | "yes_no" | "text"


# Default answer keys expected in ``questionnaire_answers``. Missing keys fall
# back to the generic defaults so a partial config still works.
_DEFAULTS = {
    "total_experience_years": "3",
    "java_experience_years": "3",
    "python_experience_years": "3",
    "notice_period": "30 days",
    "current_ctc_lpa": "20",
    "expected_ctc_lpa": "20",
    "willing_to_relocate": "Yes",
    "available_for_interview": "Yes",
    "default_yes_no": "Yes",
    "default_number": "3",
    "default_text": "Yes",
}


def _get(answers: dict[str, str], key: str) -> str:
    return (answers.get(key) or _DEFAULTS.get(key) or "").strip()


def resolve_answer(question: str, answers: dict[str, str]) -> Answer | None:
    """Resolve an :class:`Answer` for ``question`` from ``answers``.

    Returns ``None`` when no rule matches *and* the question does not look like a
    simple yes/no or numeric prompt -- signalling the caller to decline rather
    than guess. Matching is case-insensitive keyword matching over the question
    text, ordered most-specific first.
    """
    if not question or not question.strip():
        return None
    q = question.lower()

    # --- Experience (language-specific first, then general) ---
    if re.search(r"\bjava\b", q) and _mentions_experience(q):
        return Answer(_get(answers, "java_experience_years"), "number")
    if re.search(r"\bpython\b", q) and _mentions_experience(q):
        return Answer(_get(answers, "python_experience_years"), "number")
    if _mentions_experience(q):
        return Answer(_get(answers, "total_experience_years"), "number")

    # --- Notice period ---
    if "notice" in q:
        return Answer(_get(answers, "notice_period"), "text")

    # --- Salary / CTC ---
    if ("expected" in q and ("ctc" in q or "salary" in q or "lpa" in q or "compensation" in q)):
        return Answer(_get(answers, "expected_ctc_lpa"), "number")
    if ("current" in q and ("ctc" in q or "salary" in q or "lpa" in q or "compensation" in q)):
        return Answer(_get(answers, "current_ctc_lpa"), "number")
    if "ctc" in q or ("salary" in q) or "lpa" in q:
        # Unspecified CTC question -> expected is the safer default to volunteer.
        return Answer(_get(answers, "expected_ctc_lpa"), "number")

    # --- Relocation ---
    if "relocat" in q:
        return Answer(_get(answers, "willing_to_relocate"), "yes_no")

    # --- Interview availability ---
    if "interview" in q or ("available" in q) or ("attend" in q):
        return Answer(_get(answers, "available_for_interview"), "yes_no")

    # --- Generic yes/no screeners ---
    if _looks_yes_no(q):
        return Answer(_get(answers, "default_yes_no"), "yes_no")

    # --- Generic numeric prompts ("how many years...") ---
    if re.search(r"how many|number of|years of", q):
        return Answer(_get(answers, "default_number"), "number")

    # Cannot confidently answer: let the caller decline.
    return None


def _mentions_experience(q: str) -> bool:
    return bool(re.search(r"experience|exp\b|years|yrs", q))


def _looks_yes_no(q: str) -> bool:
    """Heuristic: the question invites a yes/no answer."""
    return bool(
        re.search(
            r"\bare you\b|\bdo you\b|\bhave you\b|\bwilling\b|\bwould you\b|\bcan you\b|\bis your\b",
            q,
        )
    )


__all__ = ["Answer", "resolve_answer"]
