"""Email_Processor: IMAP/TLS inbox processing (Requirements 6.6, 7.1-7.8, 10.3).

The Email_Processor connects to the user's inbox over a TLS-secured IMAP
connection, filters to *unread* messages whose sender domain is in the
configured recruiter-domain set, classifies each filtered message's
subject+body against the configured closed set of phrase patterns, resolves the
target :class:`~jobtool.core.models.ApplicationRecord` by Company **and**
Platform, and drives the Tracker to update that record's status. Every evaluated
filtered message is marked read exactly once, and INTERVIEW/ASSESSMENT
classifications are collected into :class:`HighPriorityEvent` objects returned to
the caller (the Run entrypoint hands these to the Notifier, Req 10.3).

Design for testability
-----------------------
Transport is kept strictly separate from logic:

- The IMAP connection is obtained from an injectable *factory* -- a zero-arg
  callable returning an :class:`imaplib.IMAP4_SSL`-like object. The default
  factory builds a real ``IMAP4_SSL`` from the Config's host/port. Tests inject a
  fake IMAP server to drive :meth:`Email_Processor.process` end-to-end without a
  network.
- The :class:`~jobtool.core.tracker.Tracker` is injectable for the same reason.
- The classification and matching logic is exposed as *pure* helpers --
  :meth:`Email_Processor._classify` and :meth:`Email_Processor._match` -- so
  property tests can target them directly without any IMAP or filesystem setup.

Secrets (the IMAP user/password) are never logged; all log output goes through
the ``jobtool`` logger, whose handlers carry the redaction filter
(:mod:`jobtool.io.logging_setup`). This module additionally never passes Secret
values to the logger in the first place.

Traceability
------------
- Req 7.1: connect over IMAP with TLS (``imaplib.IMAP4_SSL``) and login.
- Req 7.2: evaluate only unread messages from configured recruiter domains.
- Req 7.3: classify subject+body against the configured closed phrase set.
- Req 7.4: resolve the target record by Company AND Platform.
- Req 7.5: exactly one match -> update that record.
- Req 7.6: no match -> log to the unmatched-email log, change nothing.
- Req 7.7: many matches -> update most-recent-by-timestamp + log ambiguous.
- Req 7.8/6.6: mark every evaluated filtered message read exactly once; the
  status update is driven through ``Tracker.update_status``.
- Req 10.3: collect INTERVIEW/ASSESSMENT events as High_Priority_Events.
"""

from __future__ import annotations

import email
import email.header
import imaplib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import Message
from email.utils import parseaddr
from typing import Callable, Iterable, Iterator, Protocol

from jobtool.core.models import (
    HIGH_PRIORITY,
    PHRASE_STATUS_MAP,
    ApplicationRecord,
    Config,
    Secrets,
    Status,
)
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool")


# ---------------------------------------------------------------------------
# IMAP transport abstraction.
# ---------------------------------------------------------------------------


class ImapConnection(Protocol):
    """The subset of :class:`imaplib.IMAP4_SSL` the Email_Processor relies on.

    Declaring the surface as a Protocol lets tests supply a lightweight fake
    IMAP server with no inheritance ceremony, while the production default
    (:class:`imaplib.IMAP4_SSL`) satisfies it structurally.
    """

    def login(self, user: str, password: str) -> object: ...

    def select(self, mailbox: str = ..., readonly: bool = ...) -> object: ...

    def search(self, charset: object, *criteria: str) -> object: ...

    def fetch(self, message_set: str, message_parts: str) -> object: ...

    def store(self, message_set: str, command: str, flags: str) -> object: ...

    def close(self) -> object: ...

    def logout(self) -> object: ...


#: A zero-argument callable that returns a fresh :class:`ImapConnection`.
ImapFactory = Callable[[], ImapConnection]


# ---------------------------------------------------------------------------
# High_Priority_Event.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HighPriorityEvent:
    """A High_Priority_Event derived from an INTERVIEW/ASSESSMENT email (Req 10.3).

    Carries the Company the email referenced and the email-driven
    :class:`~jobtool.core.models.Status` it classified to (INTERVIEW or
    ASSESSMENT). The Notifier turns this into a high-priority alert containing the
    Company and the matched event type.
    """

    company: str
    status: Status

    @property
    def event_type(self) -> str:
        """The matched event type as a plain string (e.g. ``"INTERVIEW"``)."""
        return self.status.value


# ---------------------------------------------------------------------------
# A parsed, filtered inbound message.
# ---------------------------------------------------------------------------


@dataclass
class _InboundMessage:
    """A fetched message reduced to the fields the processor reasons about.

    ``uid`` is the IMAP message identifier used to mark the message read.
    ``sender_domain`` is the lowercased domain of the From address. ``subject``
    and ``body`` feed classification; ``company`` and ``platform`` feed matching.
    """

    uid: str
    sender_domain: str
    subject: str
    body: str
    text: str  # subject + body, lowercased, for classify/match scanning


class Email_Processor:
    """Processes recruiter email and drives Tracker status updates.

    Parameters
    ----------
    config:
        Validated non-secret configuration. Supplies the IMAP host/port, the
        ``recruiter_domains`` set, the configured ``platforms``, and the
        ``phrase_patterns`` map.
    secrets:
        IMAP credentials. Used only to log in; never logged.
    tracker:
        Optional :class:`~jobtool.core.tracker.Tracker`. Injected by tests;
        defaults to a Tracker over the resolved layout.
    imap_factory:
        Optional zero-arg callable returning an :class:`ImapConnection`. Injected
        by tests to drive :meth:`process` against a fake IMAP server; defaults to
        a factory building a real :class:`imaplib.IMAP4_SSL` from the Config.
    layout:
        Optional resolved :class:`~jobtool.io.layout.Layout` (for the
        unmatched-email log location); defaults to the standard precedence.
    mailbox:
        The mailbox to select; defaults to ``"INBOX"``.
    """

    def __init__(
        self,
        config: Config,
        secrets: Secrets,
        *,
        tracker: Tracker | None = None,
        imap_factory: ImapFactory | None = None,
        layout: Layout | None = None,
        mailbox: str = "INBOX",
    ) -> None:
        self._config = config
        self._secrets = secrets
        self._layout = layout if layout is not None else build_layout()
        self._tracker = tracker if tracker is not None else Tracker(self._layout)
        self._imap_factory = (
            imap_factory if imap_factory is not None else self._default_imap_factory
        )
        self._mailbox = mailbox

        # Normalized recruiter-domain set (lowercased), e.g. {"naukri.com",
        # "linkedin.com", "myworkday.com", "taleo.net"}.
        self._recruiter_domains: frozenset[str] = frozenset(
            d.strip().lower() for d in config.recruiter_domains if d and d.strip()
        )
        # Configured platforms, lowercased, longest-first so a more specific name
        # ("linkedin") is tried before a shorter prefix of it.
        self._platforms: tuple[str, ...] = tuple(
            sorted(
                (p.strip().lower() for p in config.platforms if p and p.strip()),
                key=len,
                reverse=True,
            )
        )
        # Lowercased phrase patterns per category, restricted to known categories
        # in PHRASE_STATUS_MAP so classification is a closed set (Req 7.3).
        self._phrase_patterns: dict[str, tuple[str, ...]] = {
            category: tuple(
                phrase.strip().lower()
                for phrase in phrases
                if phrase and phrase.strip()
            )
            for category, phrases in config.phrase_patterns.items()
            if category in PHRASE_STATUS_MAP
        }

    # ------------------------------------------------------------------ #
    # Default transport factory.
    # ------------------------------------------------------------------ #

    def _default_imap_factory(self) -> ImapConnection:
        """Build a real :class:`imaplib.IMAP4_SSL` from the Config host/port (Req 7.1)."""
        return imaplib.IMAP4_SSL(self._config.imap_host, self._config.imap_port)

    # ------------------------------------------------------------------ #
    # Public entrypoint.
    # ------------------------------------------------------------------ #

    def process(self) -> list[HighPriorityEvent]:
        """Process unread recruiter mail and return High_Priority_Events.

        Connects over TLS, logs in, selects the inbox, and for every unread
        message from a configured recruiter domain (Req 7.2) classifies it
        (Req 7.3), resolves and updates the matching Application_Record under the
        0/1/many rule (Req 7.4-7.7), marks the message read exactly once
        (Req 7.8), and collects INTERVIEW/ASSESSMENT High_Priority_Events
        (Req 10.3).

        The IMAP connection is always closed/logged out, even on error. Secret
        credentials are never logged.
        """
        events: list[HighPriorityEvent] = []

        imap = self._imap_factory()
        try:
            imap.login(self._secrets.email_user, self._secrets.email_password)
            imap.select(self._mailbox)

            records = self._tracker.read_all()  # re-read from disk (Req 6.1)

            for message in self._unread_from_recruiter_domains(imap):
                event = self._evaluate(imap, message, records)
                if event is not None:
                    events.append(event)
        finally:
            self._safe_close(imap)

        return events

    # ------------------------------------------------------------------ #
    # Per-message evaluation.
    # ------------------------------------------------------------------ #

    def _evaluate(
        self,
        imap: ImapConnection,
        message: _InboundMessage,
        records: list[ApplicationRecord],
    ) -> HighPriorityEvent | None:
        """Classify, match, update, and mark one filtered message read.

        Returns a :class:`HighPriorityEvent` when the message classified to an
        INTERVIEW/ASSESSMENT status, otherwise ``None``. The message is marked
        read exactly once in all paths (Req 7.8), via a ``try/finally`` so a
        failure in matching or updating still consumes the message.
        """
        try:
            category = self._classify(message.subject, message.body)
            if category is None:
                return None

            status = PHRASE_STATUS_MAP[category]
            company, platform = self._referenced_company_platform(message, records)
            candidates = self._match(company, platform, records)

            if len(candidates) == 0:
                self._log_unmatched(message, company, platform)
                return None  # leave all records unchanged (Req 7.6)

            if len(candidates) == 1:
                target = candidates[0]  # Req 7.5
            else:
                target = max(candidates, key=lambda r: r.timestamp)  # Req 7.7
                self._log_ambiguous(message, candidates, target)

            # Drive the Tracker to update the matched record (Req 6.6, 7.5/7.7).
            self._tracker.update_status(target, status)
            # Reflect the update in our in-memory snapshot so a later message in
            # the same Run matching the same record sees the new status.
            target.status = status

            resolved_company = target.company or company
            if status in HIGH_PRIORITY:  # Req 10.3
                return HighPriorityEvent(company=resolved_company, status=status)
            return None
        finally:
            self._mark_read(imap, message.uid)  # Req 7.8 (exactly once)

    # ------------------------------------------------------------------ #
    # Pure logic helpers (property-test targets).
    # ------------------------------------------------------------------ #

    def _classify(self, subject: str, body: str) -> str | None:
        """Classify ``subject`` + ``body`` against the configured phrase set (Req 7.3).

        Returns one of the configured phrase categories (a key of
        ``PHRASE_STATUS_MAP``) or ``None`` -- never a category outside the
        configured closed set. Matching is case-insensitive substring matching
        over the combined subject+body text.

        When the text matches phrases from more than one category, the
        higher-priority category wins so the strongest signal in a single email
        is not lost: ASSESSMENT > INTERVIEW > SHORTLISTED > VIEWED. This keeps the
        result a single element of the closed set.
        """
        haystack = f"{subject}\n{body}".lower()
        matched: set[str] = set()
        for category, phrases in self._phrase_patterns.items():
            if any(phrase in haystack for phrase in phrases):
                matched.add(category)
        if not matched:
            return None
        for category in _CLASSIFY_PRIORITY:
            if category in matched:
                return category
        # Any matched category not in the priority order (defensive): return one
        # deterministically. All PHRASE_STATUS_MAP keys are in the priority list,
        # so this is unreachable in practice.
        return sorted(matched)[0]

    def _match(
        self,
        company: str | None,
        platform: str | None,
        records: Iterable[ApplicationRecord],
    ) -> list[ApplicationRecord]:
        """Return records matching ``company`` AND ``platform`` (Req 7.4).

        A record matches when its Company equals ``company`` and its Platform
        equals ``platform``, both compared case-insensitively after trimming
        surrounding whitespace. When either ``company`` or ``platform`` is
        ``None``/blank, no record can match (the message did not reference enough
        to resolve a target), so an empty list is returned.

        This helper is pure: it reads only its arguments and returns a new list,
        making it a direct target for property tests.
        """
        if not company or not company.strip() or not platform or not platform.strip():
            return []
        want_company = company.strip().lower()
        want_platform = platform.strip().lower()
        return [
            record
            for record in records
            if record.company.strip().lower() == want_company
            and record.platform.strip().lower() == want_platform
        ]

    # ------------------------------------------------------------------ #
    # Message resolution: Company + Platform referenced by a message.
    # ------------------------------------------------------------------ #

    def _referenced_company_platform(
        self, message: _InboundMessage, records: Iterable[ApplicationRecord]
    ) -> tuple[str | None, str | None]:
        """Resolve the Company and Platform a message references.

        Platform is resolved from the configured ``platforms``: a platform name
        appearing in the sender domain, subject, or body wins (longest name
        first). Company is resolved by scanning tracked records: the Company of
        any record whose Company name appears in the message text is used. This
        keeps matching anchored to real tracked records rather than brittle
        free-text extraction.
        """
        platform = self._referenced_platform(message)
        company = self._referenced_company(message, records)
        return company, platform

    def _referenced_platform(self, message: _InboundMessage) -> str | None:
        """Return the configured platform referenced by the message, if any."""
        domain = message.sender_domain
        for platform in self._platforms:
            if platform in domain or platform in message.text:
                return platform
        return None

    def _referenced_company(
        self, message: _InboundMessage, records: Iterable[ApplicationRecord]
    ) -> str | None:
        """Return the tracked Company referenced by the message, if any.

        Prefers the longest matching Company name so "Acme Analytics" is picked
        over "Acme" when both are tracked and both appear.
        """
        companies = {
            record.company.strip()
            for record in records
            if record.company and record.company.strip()
        }
        best: str | None = None
        for company in companies:
            if company.lower() in message.text and (
                best is None or len(company) > len(best)
            ):
                best = company
        return best

    # ------------------------------------------------------------------ #
    # IMAP fetch + filter.
    # ------------------------------------------------------------------ #

    def _unread_from_recruiter_domains(
        self, imap: ImapConnection
    ) -> Iterator[_InboundMessage]:
        """Yield unread messages whose sender domain is a recruiter domain (Req 7.2).

        Searches for UNSEEN messages, fetches each, parses the From domain, and
        yields only those whose domain is in the configured recruiter-domain set.
        A sender domain is considered a recruiter domain when it equals or is a
        subdomain of a configured domain (so ``jobs.naukri.com`` matches
        ``naukri.com``).
        """
        status, data = imap.search(None, "UNSEEN")
        if status != "OK" or not data:
            return
        uids = self._parse_uid_list(data[0])
        for uid in uids:
            # Peek the From header first so huge non-recruiter emails (newsletters,
            # attachments) are never downloaded in full, avoiding IMAP EOF/timeouts.
            if not self._header_is_recruiter_domain(imap, uid):
                continue
            parsed = self._fetch_message(imap, uid)
            if parsed is None:
                continue
            if self._is_recruiter_domain(parsed.sender_domain):
                yield parsed

    def _header_is_recruiter_domain(self, imap: ImapConnection, uid: str) -> bool:
        """Lightweight header peek before downloading the full RFC822 message."""
        try:
            status, data = imap.fetch(uid, "(BODY.PEEK[HEADER.FIELDS (FROM)])")
        except Exception:  # pragma: no cover - transport error, fall back to full fetch
            return True
        if status != "OK" or not data:
            return False
        raw = self._extract_rfc822(data)
        if raw is None:
            return False
        msg = email.message_from_bytes(raw)
        domain = self._sender_domain(msg)
        return self._is_recruiter_domain(domain)

    def _fetch_message(
        self, imap: ImapConnection, uid: str
    ) -> _InboundMessage | None:
        """Fetch and parse one message by UID into an :class:`_InboundMessage`.

        Returns ``None`` when the message cannot be fetched or parsed; such a
        message is skipped rather than crashing the Run.
        """
        try:
            status, data = imap.fetch(uid, "(RFC822)")
        except Exception:  # pragma: no cover - transport error, defensive
            log.warning("email: fetch failed for message uid=%s", uid)
            return None
        if status != "OK" or not data:
            return None

        raw = self._extract_rfc822(data)
        if raw is None:
            return None

        msg = email.message_from_bytes(raw)
        sender_domain = self._sender_domain(msg)
        subject = self._decode_header(msg.get("Subject", ""))
        body = self._extract_body(msg)
        text = f"{subject}\n{body}".lower()
        return _InboundMessage(
            uid=uid,
            sender_domain=sender_domain,
            subject=subject,
            body=body,
            text=text,
        )

    def _is_recruiter_domain(self, domain: str) -> bool:
        """Return whether ``domain`` is in or under a configured recruiter domain."""
        if not domain:
            return False
        domain = domain.lower()
        for configured in self._recruiter_domains:
            if domain == configured or domain.endswith("." + configured):
                return True
        return False

    def _mark_read(self, imap: ImapConnection, uid: str) -> None:
        """Mark the message ``uid`` read by setting the ``\\Seen`` flag (Req 7.8)."""
        try:
            imap.store(uid, "+FLAGS", "\\Seen")
        except Exception:  # pragma: no cover - transport error, defensive
            log.warning("email: failed to mark message uid=%s as read", uid)

    def _safe_close(self, imap: ImapConnection) -> None:
        """Close and log out of the IMAP connection, ignoring teardown errors."""
        for method in ("close", "logout"):
            try:
                getattr(imap, method)()
            except Exception:  # pragma: no cover - teardown best-effort
                pass

    # ------------------------------------------------------------------ #
    # Parsing helpers.
    # ------------------------------------------------------------------ #

    @staticmethod
    def _parse_uid_list(blob: object) -> list[str]:
        """Parse the IMAP SEARCH response payload into a list of UID strings."""
        if blob is None:
            return []
        if isinstance(blob, bytes):
            text = blob.decode("ascii", errors="ignore")
        else:
            text = str(blob)
        return text.split()

    @staticmethod
    def _extract_rfc822(data: object) -> bytes | None:
        """Extract the raw RFC822 bytes from an IMAP FETCH response payload.

        IMAP FETCH returns a list where a tuple ``(header, body)`` carries the
        message bytes. Handles the common shapes and returns ``None`` when none
        is found.
        """
        if not isinstance(data, (list, tuple)):
            return None
        for part in data:
            if isinstance(part, tuple) and len(part) >= 2:
                payload = part[1]
                if isinstance(payload, (bytes, bytearray)):
                    return bytes(payload)
            elif isinstance(part, (bytes, bytearray)):
                return bytes(part)
        return None

    def _sender_domain(self, msg: Message) -> str:
        """Return the lowercased domain of the message's From address."""
        _name, addr = parseaddr(msg.get("From", ""))
        if "@" not in addr:
            return ""
        return addr.rsplit("@", 1)[1].strip().lower()

    @staticmethod
    def _decode_header(value: str) -> str:
        """Decode an RFC 2047 encoded header into a plain string."""
        if not value:
            return ""
        parts = email.header.decode_header(value)
        decoded: list[str] = []
        for text, charset in parts:
            if isinstance(text, bytes):
                decoded.append(text.decode(charset or "utf-8", errors="replace"))
            else:
                decoded.append(text)
        return "".join(decoded)

    @staticmethod
    def _extract_body(msg: Message) -> str:
        """Extract a plain-text body from a possibly-multipart message.

        Prefers ``text/plain`` parts; falls back to concatenating any decodable
        text parts. Attachments and non-text parts are ignored.
        """
        chunks: list[str] = []
        if msg.is_multipart():
            for part in msg.walk():
                if part.is_multipart():
                    continue
                ctype = part.get_content_type()
                if ctype == "text/plain" or ctype.startswith("text/"):
                    chunks.append(Email_Processor._decode_part(part))
        else:
            chunks.append(Email_Processor._decode_part(msg))
        return "\n".join(chunk for chunk in chunks if chunk)

    @staticmethod
    def _decode_part(part: Message) -> str:
        """Decode a single message part's payload to text, best-effort."""
        try:
            payload = part.get_payload(decode=True)
        except Exception:  # pragma: no cover - defensive
            return ""
        if payload is None:
            raw = part.get_payload()
            return raw if isinstance(raw, str) else ""
        charset = part.get_content_charset() or "utf-8"
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload).decode(charset, errors="replace")
        return str(payload)

    # ------------------------------------------------------------------ #
    # Logging the 0-match / many-match outcomes (Req 7.6, 7.7).
    # ------------------------------------------------------------------ #

    def _log_unmatched(
        self, message: _InboundMessage, company: str | None, platform: str | None
    ) -> None:
        """Record a phrase-matched message that resolved to no record (Req 7.6)."""
        self._append_unmatched_log(
            "UNMATCHED",
            uid=message.uid,
            subject=message.subject,
            company=company,
            platform=platform,
            detail="no tracked Application_Record matched",
        )

    def _log_ambiguous(
        self,
        message: _InboundMessage,
        candidates: list[ApplicationRecord],
        target: ApplicationRecord,
    ) -> None:
        """Record an ambiguous (>=2) match and which record was updated (Req 7.7)."""
        ids = ", ".join(record.unique_job_id for record in candidates)
        self._append_unmatched_log(
            "AMBIGUOUS",
            uid=message.uid,
            subject=message.subject,
            company=target.company,
            platform=target.platform,
            detail=(
                f"{len(candidates)} records matched "
                f"[{ids}]; updated most-recent unique_job_id={target.unique_job_id}"
            ),
        )

    def _append_unmatched_log(
        self,
        kind: str,
        *,
        uid: str,
        subject: str,
        company: str | None,
        platform: str | None,
        detail: str,
    ) -> None:
        """Append one line to ``logs/unmatched-email.log`` (Req 7.6, 7.7).

        The unmatched/ambiguous records go to a dedicated log file in the log
        folder. The write is best-effort: a logging failure never aborts the Run.
        Only non-secret metadata (uid, subject, company, platform) is written.
        """
        timestamp = datetime.now(timezone.utc).astimezone().isoformat()
        line = (
            f"{timestamp}\t{kind}\tuid={uid}\tcompany={company!r}\t"
            f"platform={platform!r}\tsubject={subject!r}\t{detail}\n"
        )
        path = self._layout.unmatched_email_log
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:  # pragma: no cover - defensive
            log.warning("email: failed to append to unmatched-email log at %s", path)


#: Classification priority: when a single email matches multiple categories, the
#: strongest signal wins so a High_Priority_Event is not downgraded. Ordered
#: strongest-first. All keys are in ``PHRASE_STATUS_MAP``.
_CLASSIFY_PRIORITY: tuple[str, ...] = ("ASSESSMENT", "INTERVIEW", "SHORTLISTED", "VIEWED")


__all__ = [
    "Email_Processor",
    "HighPriorityEvent",
    "ImapConnection",
    "ImapFactory",
]
