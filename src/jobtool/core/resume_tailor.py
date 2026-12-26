"""Resume_Tailor: generate a per-listing Tailored_Resume from the Base_Resume.

The Resume_Tailor reads the user's Base_Resume (a ``.docx`` document), extracts
keywords from a job listing, and produces a tailored copy whose *existing* Skills
entries and Experience bullets are reordered and emphasized to surface the items
most relevant to the listing. It never introduces any experience, skill, or
qualification that is not already present in the Base_Resume: the output content
set is strictly a permutation/emphasis of the base content (the subset invariant,
Requirement 11.3).

Traceability:
    - Req 11.1: read the Base_Resume from the configured path.
    - Req 11.2: re-emphasize and reorder existing content to align with keywords.
    - Req 11.3: derive content only from the Base_Resume (subset invariant).
    - Req 11.4: save to ``<output_dir>/resume_<unique_job_id>.docx``.
    - Req 11.7: on missing Base_Resume or any generation error, fall back to the
      Base_Resume path, log a tailoring-fallback warning, and signal fallback.

The default engine uses ``python-docx``. The public contract is a plain
``tailor(listing) -> (path, used_fallback)`` so an alternative rendering engine
could replace the implementation without touching callers.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

from docx import Document
from docx.document import Document as DocumentType
from docx.text.paragraph import Paragraph

from jobtool.core.models import JobListing
from jobtool.io.logging_setup import LOGGER_NAME

#: Common English stopwords plus listing-boilerplate words that carry no signal
#: for keyword matching. Kept small and lowercase; matching is case-insensitive.
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "if", "then", "else", "for", "of",
        "to", "in", "on", "at", "by", "with", "as", "is", "are", "was", "were",
        "be", "been", "being", "this", "that", "these", "those", "it", "its",
        "we", "you", "your", "our", "their", "they", "he", "she", "his", "her",
        "from", "into", "over", "under", "about", "will", "shall", "can", "may",
        "must", "should", "would", "could", "have", "has", "had", "do", "does",
        "did", "not", "no", "yes", "all", "any", "each", "more", "most", "other",
        "some", "such", "only", "own", "same", "so", "than", "too", "very",
        "job", "role", "work", "team", "company", "candidate", "experience",
        "years", "year", "looking", "join", "across", "within", "etc",
    }
)

#: A keyword token: letters/digits with internal ``+``/``#``/``.``/``-`` so that
#: skills like ``c++``, ``c#``, ``node.js`` and ``ci-cd`` survive tokenization.
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#.\-]*")

#: Minimum token length (after stripping) worth considering as a keyword.
_MIN_TOKEN_LEN = 2


class Resume_Tailor:
    """Generate a Tailored_Resume per job listing from a ``.docx`` Base_Resume.

    Parameters:
        base_resume_path: Path to the user's Base_Resume ``.docx`` (Req 11.1).
        output_dir: Folder that tailored resumes are written to (Req 11.4).

    The constructor performs no filesystem access; the Base_Resume is read and
    the output directory created only when :meth:`tailor` runs, so a Base_Resume
    that disappears between startup and generation is handled as a fallback
    (Req 11.7) rather than crashing construction.
    """

    def __init__(self, base_resume_path: Path, output_dir: Path, llm: object | None = None) -> None:
        self.base_resume_path = Path(base_resume_path)
        self.output_dir = Path(output_dir)
        self._log = logging.getLogger(LOGGER_NAME)
        # Optional LLM client. When available, tailoring uses the LLM to rank the
        # resume's existing content blocks by relevance to the job (no new
        # content is ever introduced); otherwise it falls back to the local
        # keyword-overlap reorder.
        self._llm = llm

    # ------------------------------------------------------------------ public

    def tailor(self, listing: JobListing) -> tuple[Path, bool]:
        """Produce a Tailored_Resume for ``listing``.

        Returns ``(resume_path, used_fallback)``:
            - On success: ``(tailored_path, False)`` where ``tailored_path`` is
              ``<output_dir>/resume_<unique_job_id>.docx``.
            - On any failure (Base_Resume missing at generation time, parse or
              render error): ``(base_resume_path, True)`` with a tailoring-fallback
              warning logged (Req 11.7).
        """
        try:
            if not self.base_resume_path.is_file():
                return self._fallback(
                    listing,
                    reason=f"Base_Resume not found at {self.base_resume_path}",
                )

            document = Document(str(self.base_resume_path))
            # Prefer LLM-ranked reordering of existing blocks; fall back to the
            # local keyword-overlap reorder on any LLM failure. Either way, only
            # EXISTING content is reordered/emphasized -- never fabricated.
            if not self._llm_reemphasize(document, listing):
                keywords = extract_keywords(listing)
                _reemphasize_document(document, keywords)

            output_path = self._output_path(listing.job_id)
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self._save_document(document, output_path)
            return output_path, False
        except Exception as exc:  # noqa: BLE001 - any generation error -> fallback
            return self._fallback(listing, reason=repr(exc))

    # ----------------------------------------------------------------- helpers

    def _output_path(self, unique_job_id: str) -> Path:
        """Resolve the tailored-resume path (filename contains the job id)."""
        return self.output_dir / f"resume_{unique_job_id}.docx"

    def _save_document(self, document, output_path: Path) -> None:
        """Save the tailored ``.docx`` resiliently against a locked target file.

        ``python-docx`` writes directly to the destination; on Windows, if that
        file is open (Word / preview) the save raises ``PermissionError``. To
        avoid falling back to the Base_Resume for a transient lock, we save to a
        sibling temp file first, then ``os.replace`` it over the target with a
        short retry/backoff -- the same pattern the Tracker uses.
        """
        tmp_path = output_path.with_name(output_path.name + ".tmp")
        document.save(str(tmp_path))
        last_exc: OSError | None = None
        for delay in (0.0, 0.2, 0.5, 1.0, 2.0):
            if delay:
                time.sleep(delay)
            try:
                os.replace(tmp_path, output_path)
                return
            except PermissionError as exc:
                last_exc = exc
                self._log.info(
                    "Tailored resume target is locked (open in Word/preview?); "
                    "retrying save ..."
                )
        # Could not replace: clean up the temp file and surface the error so the
        # caller logs a fallback (the profile/apply still uses a valid resume).
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        assert last_exc is not None
        raise last_exc

    def _fallback(self, listing: JobListing, *, reason: str) -> tuple[Path, bool]:
        """Log a tailoring-fallback warning and return the Base_Resume path."""
        self._log.warning(
            "Resume tailoring fell back to the Base_Resume for job %s: %s",
            listing.job_id,
            reason,
        )
        return self.base_resume_path, True

    def _llm_reemphasize(self, document, listing: JobListing) -> bool:
        """Reorder existing list-item blocks by LLM relevance ranking.

        Returns True when the LLM successfully ranked and reordered the content;
        False when no LLM is configured or any LLM/ranking step fails (the caller
        then uses the local keyword reorder). The LLM only RANKS existing blocks
        -- it never adds content, preserving the subset invariant (Req 11.3).
        """
        if self._llm is None or not getattr(self._llm, "available", False):
            return False
        from jobtool.core.llm import LLMUnavailable

        try:
            jd = " ".join(p for p in (listing.title, listing.description) if p)
            # Rank/emphasize each contiguous block of list-item paragraphs.
            paragraphs = document.paragraphs
            index = 0
            n = len(paragraphs)
            keywords: set[str] = set()
            try:
                keywords = set(self._llm.extract_keywords(jd))
            except LLMUnavailable:
                keywords = extract_keywords(listing)
            reordered_any = False
            while index < n:
                if not _is_list_item(paragraphs[index]):
                    index += 1
                    continue
                start = index
                while index < n and _is_list_item(paragraphs[index]):
                    index += 1
                block = paragraphs[start:index]
                if len(block) > 1:
                    texts = [p.text for p in block]
                    order = self._llm.rank_resume_blocks(texts, jd, keywords=list(keywords))
                    snapshots = [_runs_xml(p) for p in block]
                    for dest_pos, src_index in enumerate(order):
                        _set_runs_xml(block[dest_pos], snapshots[src_index])
                    reordered_any = True
            if keywords:
                for paragraph in paragraphs:
                    _bold_matched_terms(paragraph, keywords)
            return reordered_any
        except LLMUnavailable as exc:
            self._log.info("LLM resume reorder unavailable; using local reorder: %s", exc)
            return False
        except Exception as exc:  # noqa: BLE001 - never let tailoring crash on the LLM
            self._log.info("LLM resume reorder failed; using local reorder: %s", exc)
            return False


# ---------------------------------------------------------------------------
# Keyword extraction (pure).
# ---------------------------------------------------------------------------


def extract_keywords(listing: JobListing) -> set[str]:
    """Extract lowercased keyword tokens from ``listing.title`` + ``description``.

    Tokens are lowercased, stripped of surrounding punctuation, filtered against
    the stopword set and a minimum length, so the result is the signal-bearing
    vocabulary of the listing used to score existing resume content.
    """
    text = " ".join(part for part in (listing.title, listing.description) if part)
    return _tokenize(text)


def _tokenize(text: str) -> set[str]:
    """Lowercase, split into keyword tokens, and drop stopwords/short tokens."""
    tokens: set[str] = set()
    for raw in _TOKEN_RE.findall(text.lower()):
        token = raw.strip(".-")
        if len(token) < _MIN_TOKEN_LEN:
            continue
        if token in _STOPWORDS:
            continue
        tokens.add(token)
    return tokens


def _score_text(text: str, keywords: set[str]) -> int:
    """Count how many distinct listing keywords appear in ``text``.

    Multi-word listing phrases are matched implicitly because each resume item is
    tokenized the same way the listing is, so a shared phrase contributes each of
    its component keywords.
    """
    if not keywords:
        return 0
    item_tokens = _tokenize(text)
    return len(item_tokens & keywords)


# ---------------------------------------------------------------------------
# Document re-emphasis (reorder existing content only; add nothing).
# ---------------------------------------------------------------------------


def _reemphasize_document(document: DocumentType, keywords: set[str]) -> None:
    """Reorder existing list-item paragraphs by keyword overlap, in place.

    Only paragraphs that look like list items (bullets / skills entries) are
    reordered, and only *within a contiguous run* of such paragraphs. Headings
    and prose paragraphs keep their position, so the document's section structure
    is preserved while the most relevant existing items float to the top of each
    list block. No paragraph is created or deleted: the multiset of paragraph
    texts is identical before and after (the subset/permutation invariant).
    """
    paragraphs = document.paragraphs
    index = 0
    n = len(paragraphs)
    while index < n:
        if not _is_list_item(paragraphs[index]):
            index += 1
            continue
        # Collect the contiguous block of list-item paragraphs.
        start = index
        while index < n and _is_list_item(paragraphs[index]):
            index += 1
        block = paragraphs[start:index]
        if len(block) > 1:
            _reorder_block(block, keywords)

    if keywords:
        for paragraph in paragraphs:
            _bold_matched_terms(paragraph, keywords)


def _reorder_block(block: list[Paragraph], keywords: set[str]) -> None:
    """Stable-sort a contiguous block of paragraphs by descending keyword score.

    Reordering is performed by rewriting the XML runs of the paragraphs in the
    block among themselves: the paragraph *elements* keep their document
    positions, but the run content is permuted so the highest-scoring existing
    text appears first. Because content only moves between paragraphs already in
    the block, nothing is added or removed from the document.
    """
    order = sorted(
        range(len(block)),
        key=lambda i: _score_text(block[i].text, keywords),
        reverse=True,
    )
    # Snapshot each paragraph's run XML before mutating any of them.
    snapshots = [_runs_xml(p) for p in block]
    for dest_pos, src_index in enumerate(order):
        _set_runs_xml(block[dest_pos], snapshots[src_index])


def _runs_xml(paragraph: Paragraph) -> list[object]:
    """Return deep copies of a paragraph's run (``w:r``) XML elements."""
    import copy

    return [copy.deepcopy(run._r) for run in paragraph.runs]


def _set_runs_xml(paragraph: Paragraph, runs_xml: list[object]) -> None:
    """Replace a paragraph's runs with the provided run XML elements."""
    for run in list(paragraph.runs):
        run._r.getparent().remove(run._r)
    p_elem = paragraph._p
    for run_elem in runs_xml:
        p_elem.append(run_elem)


def _bold_matched_terms(paragraph: Paragraph, keywords: set[str]) -> None:
    """Bold runs whose text contains a matched listing keyword (emphasis only).

    This only toggles the bold property of existing runs; it never changes the
    text, so the content set is untouched.
    """
    for run in paragraph.runs:
        run_tokens = _tokenize(run.text)
        if run_tokens & keywords:
            run.bold = True


def _is_list_item(paragraph: Paragraph) -> bool:
    """Heuristically decide whether ``paragraph`` is a bullet / list entry.

    A paragraph is treated as a list item when its style name mentions "list" or
    "bullet", or when its text begins with a common bullet glyph. This keeps the
    reordering confined to Skills entries and Experience bullets rather than
    headings or prose.
    """
    text = paragraph.text.strip()
    if not text:
        return False
    # Keep "Tech: ..." summary lines anchored at the bottom of project entries.
    if text.lower().startswith("tech:"):
        return False
    style_name = ""
    try:
        if paragraph.style is not None and paragraph.style.name:
            style_name = paragraph.style.name.lower()
    except Exception:  # noqa: BLE001 - defensive; styles are optional
        style_name = ""
    if "list" in style_name or "bullet" in style_name:
        return True
    return text[0] in {"-", "*", "\u2022", "\u2023", "\u25e6", "\u2043"}
