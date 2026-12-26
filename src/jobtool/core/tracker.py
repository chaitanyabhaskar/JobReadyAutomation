"""Tracker: Tracker_CSV read/write (Requirements 6.1, 6.2).

The Tracker owns the plain-CSV application log on disk. This module implements
the serialization layer only:

- :class:`Tracker` serializes/deserializes :class:`~jobtool.core.models.ApplicationRecord`
  rows to/from a UTF-8 CSV file with a fixed header row and RFC-4180 quoting
  (handled by the stdlib :mod:`csv` module, which quotes any field containing a
  comma, quote, or newline).
- :meth:`Tracker.read_all` re-reads and parses the whole file from disk on every
  call -- there is no in-memory cache, so reads always reflect what another Run
  wrote (Req 6.1/6.2 rely on the on-disk file being the single source of truth).
- :meth:`Tracker._atomic_write_all` rewrites the file atomically: it writes to
  ``tracker.csv.tmp``, flushes and ``os.fsync``s it, then ``os.replace``s it over
  ``tracker.csv``, all while holding a short-lived ``portalocker`` file lock. The
  Run Lock already prevents a second concurrent Run, so this lock only guards
  against incidental overlap; it is held for the duration of a single rewrite.

Column order is fixed and must match the design's Tracker_CSV schema exactly:
``job_title, company, platform, unique_job_id, timestamp, status,
resume_reference, resume_fallback``.

Higher-level operations ``has_applied``, ``write``, and ``update_status`` are
implemented here (task 5.4); ``count_applied_today`` is implemented in task 5.6.
"""

from __future__ import annotations

import csv
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import portalocker

from jobtool.core.company_guard import (
    is_anonymous_company,
    normalize_company_name,
    normalize_title,
)
from jobtool.core.models import ApplicationRecord, Status
from jobtool.io.layout import Layout, build_layout

#: Statuses that count as an active/submitted application when enforcing
#: per-company caps, cooldowns, and mail/follow-up checks.
ACTIVE_APPLICATION_STATUSES: frozenset[Status] = frozenset(
    {
        Status.APPLIED,
        Status.VIEWED,
        Status.SHORTLISTED,
        Status.INTERVIEW,
        Status.ASSESSMENT,
    }
)

#: Statuses indicating a job ID has already been evaluated and decided, so
#: subsequent Runs do not waste LLM quota or bloat ``tracker.csv`` re-checking it.
SEEN_JOB_STATUSES: frozenset[Status] = frozenset(
    {
        Status.APPLIED,
        Status.SKIPPED_NOT_FIT,
        Status.MANUAL_APPLY,
        Status.NOT_COMPLETED,
        Status.FAILED_PARSING,
        Status.VIEWED,
        Status.SHORTLISTED,
        Status.INTERVIEW,
        Status.ASSESSMENT,
    }
)

log = logging.getLogger("jobtool")

#: The Tracker_CSV header, in the exact column order required by the design.
HEADER: tuple[str, ...] = (
    "job_title",
    "company",
    "platform",
    "unique_job_id",
    "timestamp",
    "status",
    "resume_reference",
    "resume_fallback",
)

#: Serialized forms of the boolean ``resume_fallback`` column.
_FALLBACK_TRUE = "true"
_FALLBACK_FALSE = "false"

#: On Windows, ``tracker.csv`` being open in another app (e.g. Excel) locks
#: the file and blocks the atomic replace with WinError 5. We retry the
#: replace a few times with a short backoff so a brief external lock does not
#: drop an Application_Record. Total worst-case wait ~= sum of these delays.
_REPLACE_RETRY_DELAYS: tuple[float, ...] = (0.2, 0.5, 1.0, 2.0, 3.0)


def _bool_to_cell(value: bool) -> str:
    """Serialize a ``resume_fallback`` boolean to its ``true``/``false`` cell."""
    return _FALLBACK_TRUE if value else _FALLBACK_FALSE


def _cell_to_bool(cell: str) -> bool:
    """Parse a ``resume_fallback`` cell back to a boolean.

    Accepts the canonical ``true``/``false`` forms case-insensitively; any other
    value is treated as ``False`` so a hand-edited file never crashes a read.
    """
    return cell.strip().lower() == _FALLBACK_TRUE


class Tracker:
    """Reads and writes the Tracker_CSV.

    Parameters
    ----------
    layout:
        Optional resolved :class:`~jobtool.io.layout.Layout`. When omitted, the
        layout is resolved from the standard precedence (explicit arg >
        ``JOBTOOL_APP_ROOT`` > cwd) via :func:`build_layout`.
    """

    def __init__(self, layout: Layout | None = None) -> None:
        self._layout = layout if layout is not None else build_layout()

    # ------------------------------------------------------------------ #
    # Paths
    # ------------------------------------------------------------------ #

    @property
    def path(self) -> Path:
        """Absolute path to the Tracker_CSV (``tracker.csv``)."""
        return self._layout.tracker_csv

    @property
    def tmp_path(self) -> Path:
        """Absolute path to the temp file used by the atomic write."""
        return self._layout.tracker_csv_tmp

    # ------------------------------------------------------------------ #
    # (De)serialization helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _record_to_row(record: ApplicationRecord) -> dict[str, str]:
        """Serialize an :class:`ApplicationRecord` to a CSV row dict.

        ``status`` is written as its string value and ``resume_fallback`` as
        ``true``/``false``. Values are kept as-is otherwise; the :mod:`csv`
        writer applies RFC-4180 quoting where needed.
        """
        return {
            "job_title": record.job_title,
            "company": record.company,
            "platform": record.platform,
            "unique_job_id": record.unique_job_id,
            "timestamp": record.timestamp,
            "status": record.status.value,
            "resume_reference": record.resume_reference,
            "resume_fallback": _bool_to_cell(record.resume_fallback),
        }

    @staticmethod
    def _row_to_record(row: dict[str, str]) -> ApplicationRecord:
        """Deserialize a CSV row dict back into an :class:`ApplicationRecord`.

        ``status`` is parsed from its string value via :class:`Status`, and
        ``resume_fallback`` from its ``true``/``false`` cell.
        """
        return ApplicationRecord(
            job_title=row.get("job_title", "") or "",
            company=row.get("company", "") or "",
            platform=row.get("platform", "") or "",
            unique_job_id=row.get("unique_job_id", "") or "",
            timestamp=row.get("timestamp", "") or "",
            status=Status(row["status"]),
            resume_reference=row.get("resume_reference", "") or "",
            resume_fallback=_cell_to_bool(row.get("resume_fallback", "") or ""),
        )

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #

    def read_all(self) -> list[ApplicationRecord]:
        """Load and parse every Application_Record from the Tracker_CSV.

        The file is re-read from disk on every call (no caching). When the file
        does not exist yet, an empty list is returned.
        """
        path = self.path
        if not path.exists():
            return []

        last_exc: OSError | None = None
        for delay in (0.0, *_REPLACE_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                with path.open("r", encoding="utf-8", newline="") as fh:
                    reader = csv.DictReader(fh)
                    return [self._row_to_record(row) for row in reader]
            except PermissionError as exc:
                last_exc = exc
                log.warning(
                    "tracker.csv is locked for reading (likely open in another "
                    "app); retrying ..."
                )
        assert last_exc is not None
        log.error(
            "Could not read tracker.csv after %d attempts -- is it open in Excel "
            "or another program? Close it so the Run can continue.",
            len(_REPLACE_RETRY_DELAYS) + 1,
        )
        raise last_exc

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #

    def _atomic_write_all(self, rows: list[ApplicationRecord]) -> None:
        """Atomically rewrite the Tracker_CSV with ``rows``.

        The whole file (header + all rows) is written to ``tracker.csv.tmp``,
        flushed and ``os.fsync``ed, then ``os.replace``d over ``tracker.csv`` so a
        reader never observes a half-written file. The sequence is guarded by a
        short-lived ``portalocker`` exclusive lock on a sidecar lock file.
        """
        path = self.path
        tmp_path = self.tmp_path
        path.parent.mkdir(parents=True, exist_ok=True)

        lock_path = path.with_suffix(path.suffix + ".lock")
        with portalocker.Lock(str(lock_path), mode="a", timeout=10):
            with tmp_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(HEADER))
                writer.writeheader()
                for record in rows:
                    writer.writerow(self._record_to_row(record))
                fh.flush()
                os.fsync(fh.fileno())
            self._replace_with_retry(tmp_path, path)

    @staticmethod
    def _replace_with_retry(tmp_path: Path, path: Path) -> None:
        """``os.replace`` with retries for a transient Windows file lock.

        When ``tracker.csv`` is open in another application (commonly Excel on
        Windows), the OS holds an exclusive lock and ``os.replace`` raises
        ``PermissionError`` (WinError 5). Rather than losing the record, retry a
        few times with a short backoff. If every attempt fails, the temp file is
        left in place (so no data is written over a locked file) and the error is
        re-raised for the caller to log; the record is still safe in the next
        rewrite once the lock clears.
        """
        last_exc: OSError | None = None
        for delay in (0.0, *_REPLACE_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError as exc:
                last_exc = exc
                log.warning(
                    "tracker.csv is locked (likely open in another app); "
                    "retrying write in %.1fs ...",
                    _REPLACE_RETRY_DELAYS[0],
                )
        # Exhausted retries: surface the original error so the caller logs it.
        assert last_exc is not None
        log.error(
            "Could not write tracker.csv after %d attempts -- is it open in "
            "Excel or another program? Close it so records can be saved.",
            len(_REPLACE_RETRY_DELAYS) + 1,
        )
        raise last_exc

    # ------------------------------------------------------------------ #
    # Higher-level operations (implemented in tasks 5.4 / 5.6)
    # ------------------------------------------------------------------ #

    def has_applied(self, job_id: str) -> bool:
        """Return whether an APPLIED record exists for ``job_id`` (Req 4.3, 4.4).

        Re-reads the whole Tracker_CSV from disk (via :meth:`read_all`) so the
        answer always reflects what any Run has written. Returns ``True`` only
        when at least one existing record for ``job_id`` has status
        :attr:`Status.APPLIED`; records with other statuses (e.g.
        ``SKIPPED_DUPLICATE``, ``VIEWED``) do not count as an application.
        """
        return any(
            record.unique_job_id == job_id and record.status is Status.APPLIED
            for record in self.read_all()
        )

    def has_seen(
        self,
        job_id: str,
        statuses: frozenset[Status] = SEEN_JOB_STATUSES,
    ) -> bool:
        """Return whether ``job_id`` already has a terminal/decided record."""
        return any(
            record.unique_job_id == job_id and record.status in statuses
            for record in self.read_all()
        )

    def active_applications(
        self,
        *,
        within_days: int = 0,
        records: list[ApplicationRecord] | None = None,
    ) -> list[ApplicationRecord]:
        """Return deduplicated active applications (most recent per job id).

        Includes APPLIED as well as email-advanced statuses (VIEWED, SHORTLISTED,
        INTERVIEW, ASSESSMENT) so a company that already viewed/replied still
        counts toward company caps and mail tracking. When ``within_days > 0``,
        only records from the last ``within_days`` days are returned.
        """
        source = records if records is not None else self.read_all()
        cutoff: datetime | None = None
        if within_days > 0:
            cutoff = datetime.now().astimezone() - timedelta(days=within_days)

        by_job_id: dict[str, ApplicationRecord] = {}
        for record in source:
            if record.status not in ACTIVE_APPLICATION_STATUSES:
                continue
            if cutoff is not None:
                try:
                    parsed = datetime.fromisoformat(record.timestamp)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=cutoff.tzinfo)
                    if parsed < cutoff:
                        continue
                except (ValueError, TypeError):
                    continue
            prev = by_job_id.get(record.unique_job_id)
            if prev is None or record.timestamp >= prev.timestamp:
                by_job_id[record.unique_job_id] = record
        return list(by_job_id.values())

    def count_applied_for_company(
        self,
        company: str,
        *,
        within_days: int = 0,
        records: list[ApplicationRecord] | None = None,
    ) -> int:
        """Count distinct active applications for ``company`` (normalized).

        Returns ``0`` for anonymous/blank company labels (e.g. "Confidential")
        so unrelated employers are not conflated.
        """
        if is_anonymous_company(company):
            return 0
        want = normalize_company_name(company)
        if not want:
            return 0
        return sum(
            1
            for rec in self.active_applications(within_days=within_days, records=records)
            if not is_anonymous_company(rec.company)
            and normalize_company_name(rec.company) == want
        )

    def has_applied_company_title(
        self,
        company: str,
        title: str,
        *,
        within_days: int = 0,
        records: list[ApplicationRecord] | None = None,
    ) -> bool:
        """Return True if an active application already matches normalized company+title."""
        if is_anonymous_company(company):
            return False
        want_company = normalize_company_name(company)
        want_title = normalize_title(title)
        if not want_company or not want_title:
            return False
        for rec in self.active_applications(within_days=within_days, records=records):
            if (
                not is_anonymous_company(rec.company)
                and normalize_company_name(rec.company) == want_company
                and normalize_title(rec.job_title) == want_title
            ):
                return True
        return False

    def applied_by_company(
        self,
        *,
        within_days: int = 0,
        records: list[ApplicationRecord] | None = None,
    ) -> dict[str, list[ApplicationRecord]]:
        """Group active applications by normalized company name."""
        grouped: dict[str, list[ApplicationRecord]] = {}
        for rec in self.active_applications(within_days=within_days, records=records):
            key = normalize_company_name(rec.company) if not is_anonymous_company(rec.company) else f"__anon__:{rec.unique_job_id}"
            grouped.setdefault(key, []).append(rec)
        return grouped

    def write(self, record: ApplicationRecord) -> None:
        """Append ``record`` to the Tracker_CSV via an atomic rewrite (Req 6.1).

        Reads every existing record from disk, appends ``record``, and rewrites
        the whole file atomically via :meth:`_atomic_write_all`. There is no
        in-memory cache, so the append reflects records written by other Runs.
        """
        rows = self.read_all()
        rows.append(record)
        self._atomic_write_all(rows)

    def update_status(
        self, match: ApplicationRecord | str, new_status: Status
    ) -> None:
        """Update a matched record's status and atomically rewrite (Req 6.6).

        ``match`` identifies the target record and may be either the
        ``unique_job_id`` (a ``str``) or an :class:`ApplicationRecord` instance
        (in which case its ``unique_job_id`` is used). The whole Tracker_CSV is
        re-read from disk, the matched record's status is set to ``new_status``,
        and the file is rewritten atomically.

        When several records share the same ``unique_job_id``, the most recent
        one by ``timestamp`` is updated -- consistent with the email
        most-recent-by-timestamp rule (Req 7.7). Timestamps are ISO-8601 local
        times with offset, which order correctly as strings. When no record
        matches, the file is left unchanged.
        """
        job_id = match.unique_job_id if isinstance(match, ApplicationRecord) else match

        rows = self.read_all()
        candidates = [
            index
            for index, record in enumerate(rows)
            if record.unique_job_id == job_id
        ]
        if not candidates:
            log.warning(
                "update_status: no Application_Record matched unique_job_id=%s", job_id
            )
            return

        target = max(candidates, key=lambda index: rows[index].timestamp)
        rows[target].status = new_status
        self._atomic_write_all(rows)

    def count_applied_today(self, platform: str) -> int:
        """Count same-day APPLIED records for ``platform`` (Req 5.1, 5.3).

        Re-reads the whole Tracker_CSV from disk (via :meth:`read_all`) so the
        count reflects every Run that has written to the file, enforcing the
        Daily_Cap as a shared limit across both scheduled Runs within the same
        calendar day (Req 5.3). Only records that

        - have status :attr:`Status.APPLIED`,
        - match ``platform`` exactly, and
        - carry a timestamp whose local calendar date equals today's local date

        are counted. Timestamps are ISO-8601 local times with offset, as written
        by the Tracker; each is parsed with :func:`datetime.fromisoformat` and its
        date compared to today's local date. A record whose timestamp cannot be
        parsed (empty or malformed) is skipped rather than crashing the count.
        """
        today = datetime.now().astimezone().date()
        count = 0
        for record in self.read_all():
            if record.status is not Status.APPLIED or record.platform != platform:
                continue
            try:
                parsed = datetime.fromisoformat(record.timestamp)
            except (ValueError, TypeError):
                log.warning(
                    "count_applied_today: skipping record with unparseable "
                    "timestamp=%r (unique_job_id=%s)",
                    record.timestamp,
                    record.unique_job_id,
                )
                continue
            if parsed.date() == today:
                count += 1
        return count
