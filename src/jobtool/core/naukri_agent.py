"""Dedicated Naukri post-apply Q&A chatbot agent.

Handles Naukri's slide-out screening drawer (seen on live listings like
Easemytrip: right-hand overlay containing a bot question bubble, optional
single-/multi-select chips, ``Type message here...`` contenteditable/input,
``Skip this question``, and ``Save``).

Why a dedicated agent?
- Naukri keeps an empty ``#chatbot-container`` placeholder in the DOM while the
  real drawer lives in a separate visible overlay element. This agent locates
  the *visible* drawer containing the active question and Save/input controls.
- Extracts only the **latest** bot question bubble (never the full transcript).
- Matches exact chip/radio option labels or fills contenteditable/input fields
  reliably via ``insert_text`` / ``fill``.
- Answers strictly from verified ``questionnaire_answers``, candidate facts,
  and grounded Gemini fallback (never fabricates EEO/NDA/legal/visa answers,
  never bypasses CAPTCHAs, and pauses immediately on any uncertain question).
"""

from __future__ import annotations

import re
import logging
from dataclasses import dataclass, field
from typing import Any

from jobtool.core.manual_apply_pipeline import (
    _CAPTCHA_RE,
    resolve_form_field_answer,
)

log = logging.getLogger("jobtool")

#: Confirmed applied phrases on Naukri after answering screening Q&A.
_APPLIED_RE = re.compile(
    r"(?:applied to|successfully applied|application sent|you have applied|already applied)",
    re.IGNORECASE,
)


@dataclass
class NaukriAgentResult:
    status: str  # "SUBMITTED" | "PREFILLED_NEEDS_REVIEW" | "CAPTCHA_BLOCKED" | "ERROR"
    filled: dict[str, str] = field(default_factory=dict)
    unanswered: list[str] = field(default_factory=list)
    captcha_detected: bool = False
    note: str = ""


def _pick_matching_option(answer: str, options: list[str]) -> str | None:
    """Match ``answer`` against visible Naukri chip/radio options."""
    if not answer or not options:
        return None
    ans = answer.strip().lower()
    # 1. Exact case-insensitive match.
    for opt in options:
        if opt.strip().lower() == ans:
            return opt
    # 2. Numeric match (e.g. "3" matches "3 years" / "3+").
    if ans.isdigit():
        for opt in options:
            if re.search(rf"(?<!\d){re.escape(ans)}(?!\d)", opt):
                return opt
    # 3. Common notice-period equivalence ("30 days" <-> "1 month").
    if ans in ("30 days", "30"):
        for opt in options:
            if re.search(r"(?<!\d)(?:1\s*month|30\s*days?)(?!\d)", opt.strip().lower()):
                return opt
    # 4. Substring containment (e.g. "30 days" matches "30 Days or less").
    for opt in options:
        low = opt.strip().lower()
        if ans in low or low in ans:
            return opt
    return None


def _extract_latest_question_from_lines(lines: list[str], seen_answers: set[str]) -> str:
    """Pure helper: pick the newest bot question line from drawer text lines."""
    ignore_re = re.compile(
        r"^(?:save|submit|next|send|skip this question|skip|type message here\.{0,3}|"
        r"close|back|ok|got it|hi|hello|yes|no)$",
        re.IGNORECASE,
    )
    greeting_re = re.compile(
        r"(?:thank you for showing interest|kindly answer all|successfully apply for the job|"
        r"answer a few questions|recruiter'?s questions)",
        re.IGNORECASE,
    )
    cleaned: list[str] = []
    for raw in lines:
        ln = re.sub(r"\s+", " ", (raw or "")).strip()
        if not ln or ignore_re.match(ln) or greeting_re.search(ln):
            continue
        if ln.lower() in seen_answers:
            continue
        cleaned.append(ln)
    if not cleaned:
        return ""
    # Prefer the last line ending with or containing a question mark.
    for ln in reversed(cleaned):
        if "?" in ln:
            return ln
    return cleaned[-1]


class NaukriChatbotAgent:
    """Automates Naukri's post-apply screening Q&A drawer truthfully & safely."""

    def __init__(
        self,
        *,
        facts: dict[str, str],
        questionnaire_answers: dict[str, str],
        llm: object | None = None,
        candidate_profile: str = "",
        max_questions: int = 15,
    ) -> None:
        self._facts = facts
        self._qa = questionnaire_answers
        self._llm = llm
        self._profile = candidate_profile
        self._max_questions = max_questions

    async def run_on_page(
        self,
        page: Any,
        *,
        job_title: str,
        company: str,
        submit: bool = True,
    ) -> NaukriAgentResult:
        """Click Apply if needed and work through Naukri's Q&A drawer."""
        if await self._has_captcha(page):
            return NaukriAgentResult(
                status="CAPTCHA_BLOCKED",
                captcha_detected=True,
                note="CAPTCHA detected on Naukri page before apply.",
            )

        body = await self._safe_body_text(page)
        if _APPLIED_RE.search(body) or await self._has_applied_button(page):
            return NaukriAgentResult(status="SUBMITTED", note="already applied on Naukri")

        # External company-site redirect cannot be handled by the Naukri Q&A drawer.
        ext_link = page.get_by_role(
            "link", name=re.compile(r"apply on company (?:site|website)|company site", re.I)
        )
        if await ext_link.count():
            href = await ext_link.first.get_attribute("href")
            return NaukriAgentResult(
                status="PREFILLED_NEEDS_REVIEW",
                unanswered=["external_company_site_redirect"],
                note=f"company-site redirect: {href or 'external URL'}",
            )

        # Open the Q&A drawer if not already open.
        drawer_info = await self._inspect_drawer(page)
        if not drawer_info.get("found"):
            apply_btn = page.locator("button#apply-button")
            if await apply_btn.count() == 0:
                apply_btn = page.get_by_role("button", name=re.compile(r"^\s*apply\b", re.I))
            if await apply_btn.count() == 0:
                return NaukriAgentResult(status="ERROR", note="no Apply control found on Naukri listing")
            await apply_btn.first.click(timeout=15_000)
            await page.wait_for_timeout(3_000)

        if await self._has_captcha(page):
            return NaukriAgentResult(
                status="CAPTCHA_BLOCKED",
                captcha_detected=True,
                note="CAPTCHA appeared after clicking Apply.",
            )

        # Direct one-click apply confirmation (no chatbot opened).
        body_after = await self._safe_body_text(page)
        if _APPLIED_RE.search(body_after):
            return NaukriAgentResult(status="SUBMITTED", note="applied via Naukri one-click")

        filled: dict[str, str] = {}
        unanswered: list[str] = []
        seen_answers: set[str] = set()
        repeat_count: dict[str, int] = {}
        job_ctx = f"{job_title} @ {company}"

        for _step in range(self._max_questions):
            if await self._has_captcha(page):
                return NaukriAgentResult(
                    status="CAPTCHA_BLOCKED",
                    filled=filled,
                    unanswered=unanswered,
                    captcha_detected=True,
                    note=f"CAPTCHA inside Naukri chatbot after {len(filled)} answer(s).",
                )

            body_now = await self._safe_body_text(page)
            if _APPLIED_RE.search(body_now) and not (await self._inspect_drawer(page)).get("found"):
                return NaukriAgentResult(
                    status="SUBMITTED",
                    filled=filled,
                    note=f"Naukri Q&A completed ({len(filled)} answered).",
                )

            info = await self._inspect_drawer(page)
            if not info.get("found"):
                # Drawer closed; wait briefly and confirm applied status.
                await page.wait_for_timeout(1_500)
                if _APPLIED_RE.search(await self._safe_body_text(page)):
                    return NaukriAgentResult(
                        status="SUBMITTED",
                        filled=filled,
                        note=f"Naukri Q&A completed ({len(filled)} answered).",
                    )
                break

            question = info.get("question") or _extract_latest_question_from_lines(
                info.get("lines") or [], seen_answers
            )
            options: list[str] = list(info.get("options") or [])
            if not question:
                # Drawer may still be rendering past the welcome greeting bubble.
                await page.wait_for_timeout(1_200)
                continue

            repeat_count[question] = repeat_count.get(question, 0) + 1
            if repeat_count[question] > 2:
                unanswered.append(f"{question} (did_not_advance)")
                break

            ans, src = resolve_form_field_answer(
                question,
                field_type="text",
                required=True,
                options=options or None,
                facts=self._facts,
                questionnaire_answers=self._qa,
                llm=self._llm,
                job_context=job_ctx,
                candidate_profile=self._profile,
            )
            if not ans:
                unanswered.append(f"{question} ({src})")
                break

            # Choose exact option if chips/radios are present (or try clicking
            # Yes/No inside the drawer even when custom radio DOM classes differ);
            # otherwise type into the composer.
            matched_opt = _pick_matching_option(ans, options) if options else None
            interacted = False
            chosen_value = ans
            if matched_opt:
                interacted = await self._click_option(page, matched_opt)
                chosen_value = matched_opt
            elif ans.strip().lower() in ("yes", "no"):
                interacted = await self._click_option(page, ans.strip())
                if not interacted:
                    interacted = await self._type_into_drawer(page, ans)
            else:
                interacted = await self._type_into_drawer(page, ans)

            if not interacted:
                unanswered.append(f"{question} (input_not_found)")
                break

            filled[question] = chosen_value
            seen_answers.add(chosen_value.strip().lower())
            await page.wait_for_timeout(700)

            if not submit:
                # Review-first mode: pause after filling current question without clicking Save.
                return NaukriAgentResult(
                    status="PREFILLED_NEEDS_REVIEW",
                    filled=filled,
                    unanswered=unanswered,
                    note=f"filled {len(filled)} answer(s); paused before clicking Save",
                )

            clicked_save = await self._click_save(page)
            if not clicked_save:
                # Single-select chips sometimes auto-advance immediately.
                await page.wait_for_timeout(1_200)
            else:
                await page.wait_for_timeout(2_200)

            if _APPLIED_RE.search(await self._safe_body_text(page)) and not (
                await self._inspect_drawer(page)
            ).get("found"):
                return NaukriAgentResult(
                    status="SUBMITTED",
                    filled=filled,
                    note=f"Naukri Q&A submitted ({len(filled)} answered).",
                )

        if _APPLIED_RE.search(await self._safe_body_text(page)):
            return NaukriAgentResult(
                status="SUBMITTED",
                filled=filled,
                note=f"Naukri Q&A submitted ({len(filled)} answered).",
            )
        return NaukriAgentResult(
            status="PREFILLED_NEEDS_REVIEW",
            filled=filled,
            unanswered=unanswered,
            note=f"Naukri chatbot paused ({len(filled)} filled, {len(unanswered)} unanswered)",
        )

    async def _inspect_drawer(self, page: Any) -> dict[str, Any]:
        """Locate the *actual visible* Naukri right-hand chatbot drawer."""
        try:
            return await page.evaluate(
                """() => {
                    const isVisible = (el) => {
                        if (!el) return false;
                        const s = getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 180 && r.height > 200;
                    };
                    const selectors = [
                        '.chatbot_DrawerContentWrapper',
                        'div._chatBotContainer',
                        '[class*="chatbot_Drawer" i]',
                        '[class*="chatBotContainer" i]',
                        '[id*="chatbot" i]',
                        'div[role="dialog"]'
                    ];
                    let drawer = null;
                    for (const sel of selectors) {
                        for (const el of document.querySelectorAll(sel)) {
                            if (isVisible(el) && (el.innerText || '').trim().length > 0) {
                                drawer = el;
                                break;
                            }
                        }
                        if (drawer) break;
                    }
                    // Fallback: find the smallest visible fixed/right-side container holding
                    // "Type message here" or "Skip this question".
                    if (!drawer) {
                        const candidates = Array.from(document.querySelectorAll('div, aside, section')).filter(el => {
                            if (!isVisible(el)) return false;
                            const txt = el.innerText || '';
                            if (!(/type message here|skip this question/i.test(txt))) return false;
                            const r = el.getBoundingClientRect();
                            return r.left > window.innerWidth * 0.35 && r.width < window.innerWidth * 0.7;
                        });
                        candidates.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
                        drawer = candidates[0] || null;
                    }
                    if (!drawer) return { found: false };

                    // Extract latest *real* bot question bubble (ignore greetings & "Skip").
                    const greetingRe = /thank you for showing interest|kindly answer all|successfully apply for the job|answer a few questions|recruiter'?s questions/i;
                    let question = '';
                    const botEls = drawer.querySelectorAll(
                        'li.botItem .botMsg, .botMsg, li.botItem, [class*="botMsg" i], [class*="botItem" i]'
                    );
                    for (let i = botEls.length - 1; i >= 0; i--) {
                        const t = (botEls[i].innerText || '').replace(/\\s+/g, ' ').trim();
                        if (t && !/skip this question/i.test(t) && !greetingRe.test(t)) {
                            question = t;
                            break;
                        }
                    }

                    // Extract selectable chip/radio option labels (CSS + structural fallback).
                    const optSet = new Set();
                    const ignoreOpt = /^(save|submit|next|send|skip this question|skip|close|back)$/i;
                    const optEls = drawer.querySelectorAll(
                        '.singleselect-radiobutton-container label, .ssrc__radio-btn-container label, ' +
                        '.multiselectcheckboxes label, [class*="chatbot_Chip" i], [role="radio"], [role="option"], ' +
                        'button.ssrc__radio-btn, input[type="radio"] + label, input[type="checkbox"] + label, ' +
                        'input[type="radio"], label, [class*="radio" i], [class*="option" i]'
                    );
                    optEls.forEach(el => {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0 || r.height > 76) return;
                        let t = (el.innerText || el.textContent || el.value || '').replace(/\\s+/g, ' ').trim();
                        if (el.tagName === 'INPUT' && !t && el.parentElement) {
                            t = (el.parentElement.innerText || '').replace(/\\s+/g, ' ').trim();
                        }
                        if (t && t.length <= 60 && !ignoreOpt.test(t) && !greetingRe.test(t) && !t.includes('?')) {
                            optSet.add(t);
                        }
                    });

                    const lines = (drawer.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                    return {
                        found: true,
                        question,
                        options: Array.from(optSet),
                        lines: lines.slice(-20)
                    };
                }"""
            )
        except Exception as exc:
            log.debug("naukri_agent: drawer inspection failed: %s", exc)
            return {"found": False}

    @staticmethod
    async def _click_option(page: Any, option_label: str) -> bool:
        target = option_label.strip()
        # 1. Right-hand drawer Playwright locators (strictly visible & x > 400).
        escaped_re = re.compile(rf"^\s*{re.escape(target)}\s*$", re.I)
        safe_has = target.replace("'", "")
        for locator in (
            page.get_by_role("radio", name=escaped_re),
            page.get_by_role("button", name=escaped_re),
            page.locator(f"label:has-text('{safe_has}')"),
            page.get_by_text(target, exact=True),
        ):
            try:
                cnt = await locator.count()
                for idx in range(cnt - 1, -1, -1):
                    el = locator.nth(idx)
                    if not await el.is_visible():
                        continue
                    box = await el.bounding_box()
                    if box and box["x"] < 400:
                        continue
                    await el.click(timeout=5_000, force=True)
                    return True
            except Exception as exc:
                log.debug("naukri_agent: locator click failed for %r: %s", target, exc)
                continue

        # 2. Structural DOM fallback inside the right-hand slide-out drawer.
        try:
            clicked = await page.evaluate(
                """(label) => {
                    const want = label.trim().toLowerCase();
                    const candidates = Array.from(document.querySelectorAll('label, button, div, span, li')).filter(el => {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0 || r.height > 76) return false;
                        if (r.left < window.innerWidth * 0.35) return false;
                        const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                        return txt === want;
                    });
                    if (!candidates.length) return false;
                    // Prefer the deepest/smallest matching element (closest to the radio label).
                    candidates.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) -
                                              (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
                    const el = candidates[0];
                    const row = el.closest('label, li, [class*="radio" i], [class*="option" i]') || el.parentElement;
                    const inp = (row && row.querySelector('input[type="radio"], input[type="checkbox"]')) ||
                                (el.htmlFor ? document.getElementById(el.htmlFor) : null);
                    el.click();
                    if (inp) {
                        inp.checked = true;
                        inp.dispatchEvent(new Event('input', { bubbles: true }));
                        inp.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                    if (row && row !== el) row.click();
                    return true;
                }""",
                target,
            )
            if clicked:
                return True
        except Exception as exc:
            log.debug("naukri_agent: JS fallback click failed for %r: %s", target, exc)
        return False

    @staticmethod
    async def _type_into_drawer(page: Any, answer: str) -> bool:
        selectors = (
            "div[contenteditable='true'][data-placeholder*='Type message' i]",
            "div[contenteditable='true'][aria-label*='message' i]",
            "div.textArea[contenteditable='true']",
            "input[placeholder*='Type message' i]",
            "textarea[placeholder*='Type message' i]",
            "div[contenteditable='true']",
            "input.chatbot_InputBox",
            "input[type='number']",
            "input[type='text']",
            "textarea",
        )
        for sel in selectors:
            loc = page.locator(sel)
            try:
                cnt = await loc.count()
                for idx in range(cnt - 1, -1, -1):
                    el = loc.nth(idx)
                    if not await el.is_visible():
                        continue
                    box = await el.bounding_box()
                    # Prefer inputs inside the right-hand slide-out drawer.
                    if box and box["x"] < 400:
                        continue
                    await el.click(timeout=5_000)
                    tag = await el.evaluate("e => e.tagName.toLowerCase()")
                    if tag in ("input", "textarea"):
                        await el.fill(answer, timeout=5_000)
                    else:
                        await page.keyboard.press("Control+A")
                        await page.keyboard.press("Backspace")
                        await page.keyboard.insert_text(answer)
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    async def _click_save(page: Any) -> bool:
        candidates = (
            page.get_by_role("button", name=re.compile(r"^\s*(?:save|submit|next)\s*$", re.I)),
            page.locator("div.sendMsg, button.sendMsg, [class*='sendMsg' i]"),
        )
        for loc in candidates:
            try:
                cnt = await loc.count()
                for idx in range(cnt - 1, -1, -1):
                    el = loc.nth(idx)
                    if not await el.is_visible():
                        continue
                    box = await el.bounding_box()
                    if box and box["x"] < 400:
                        continue
                    if await el.is_disabled():
                        continue
                    await el.click(timeout=5_000)
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    async def _has_applied_button(page: Any) -> bool:
        try:
            applied_re = re.compile(r"^\s*applied\s*$", re.I)
            btn = page.get_by_role("button", name=applied_re)
            if await btn.count() > 0 and await btn.first.is_visible():
                return True
            span = page.locator("span.already-applied, button#already-applied, #already-applied")
            if await span.count() > 0 and await span.first.is_visible():
                return True
        except Exception:
            pass
        return False

    @staticmethod
    async def _safe_body_text(page: Any) -> str:
        try:
            return (await page.locator("body").inner_text())[:4000]
        except Exception:
            return ""

    async def _has_captcha(self, page: Any) -> bool:
        try:
            if _CAPTCHA_RE.search(await self._safe_body_text(page)):
                return True
            frames = page.locator("iframe[src*='recaptcha' i], iframe[src*='hcaptcha' i], iframe[src*='turnstile' i]")
            return await frames.count() > 0
        except Exception:
            return False


__all__ = [
    "NaukriChatbotAgent",
    "NaukriAgentResult",
    "_pick_matching_option",
    "_extract_latest_question_from_lines",
]
