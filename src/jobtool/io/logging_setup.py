"""Redaction-aware logging setup.

Provides a logger factory that writes to ``logs/run-YYYY-MM-DD.log`` and installs
a redaction filter so configured Secret values never reach any log line
(Requirement 3.5).

The redaction mechanism lives here so that both the logger factory (this module)
and the Notifier can share one source of truth. Task 3 extends
:class:`RedactionFilter` with the concrete Secret values loaded at startup; this
module only guarantees the plumbing: every handler created by
:func:`get_run_logger` carries a redaction filter, and the public helpers
:func:`register_secret` / :func:`redact` are available to callers.
"""

from __future__ import annotations

import datetime as _dt
import logging
import threading
from pathlib import Path
from typing import Iterable

from jobtool.io.layout import Layout, build_layout

#: Placeholder substituted in place of any registered Secret value.
REDACTION_PLACEHOLDER = "***REDACTED***"

#: Name of the logger returned by :func:`get_run_logger`.
LOGGER_NAME = "jobtool"

_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s %(message)s"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


class RedactionRegistry:
    """Thread-safe set of Secret values to strip from any outgoing string.

    Values are stored verbatim and matched as plain substrings. Empty/whitespace
    values are ignored so a blank secret can never blank out an entire message.
    """

    def __init__(self, secrets: Iterable[str] | None = None) -> None:
        self._lock = threading.RLock()
        self._secrets: set[str] = set()
        if secrets:
            self.add_many(secrets)

    def add(self, value: str | None) -> None:
        """Register a single Secret value for redaction (no-op if empty)."""
        if value is None:
            return
        value = str(value)
        if not value.strip():
            return
        with self._lock:
            self._secrets.add(value)

    def add_many(self, values: Iterable[str]) -> None:
        """Register several Secret values at once."""
        for value in values:
            self.add(value)

    def clear(self) -> None:
        """Forget all registered secrets (used by tests)."""
        with self._lock:
            self._secrets.clear()

    def redact(self, text: str) -> str:
        """Return ``text`` with every registered Secret value replaced.

        Longest secrets are replaced first so a secret that contains another
        secret as a substring is fully masked.
        """
        if not text:
            return text
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            if secret and secret in text:
                text = text.replace(secret, REDACTION_PLACEHOLDER)
        return text


#: Process-wide registry shared by the logger factory and the Notifier.
_REGISTRY = RedactionRegistry()


def register_secret(value: str | None) -> None:
    """Register a Secret value so it is redacted from every log line and message."""
    _REGISTRY.add(value)


def register_secrets(values: Iterable[str]) -> None:
    """Register several Secret values for redaction."""
    _REGISTRY.add_many(values)


def register_secret_values(secrets: object) -> None:
    """Register the Secret values carried by a ``Secrets`` dataclass.

    Accepts any object exposing ``email_user`` / ``email_password`` attributes
    (the :class:`jobtool.core.models.Secrets` dataclass) so startup code can wire
    credentials into the redaction registry without reaching for individual
    fields. Only the password-like credential matters for redaction, but both
    values are registered defensively; empty values are ignored by the registry.
    """
    for attr in ("email_password", "email_user"):
        value = getattr(secrets, attr, None)
        if value is not None:
            _REGISTRY.add(str(value))


def clear_secrets() -> None:
    """Forget all registered secrets. Intended for test isolation."""
    _REGISTRY.clear()


def redact(text: str) -> str:
    """Redact every registered Secret value from ``text``."""
    return _REGISTRY.redact(text)


class RedactionFilter(logging.Filter):
    """Logging filter that strips registered Secret values before emission.

    The filter rewrites the final formatted message as well as the raw message
    and any string args, so secrets interpolated through ``%s`` are also masked.
    """

    def __init__(self, registry: RedactionRegistry = _REGISTRY) -> None:
        super().__init__()
        self._registry = registry

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - logging API
        # Redact the already-interpolated message.
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            message = str(record.msg)
        redacted = self._registry.redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = None

        # Redact string args that have not yet been interpolated.
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    key: self._registry.redact(value) if isinstance(value, str) else value
                    for key, value in record.args.items()
                }
            else:
                record.args = tuple(
                    self._registry.redact(value) if isinstance(value, str) else value
                    for value in record.args
                )
        return True


def _today_str(when: _dt.date | None = None) -> str:
    """Return the ``YYYY-MM-DD`` string for ``when`` (defaults to today)."""
    return (when or _dt.date.today()).strftime("%Y-%m-%d")


def get_run_logger(
    layout: Layout | None = None,
    *,
    level: int = logging.INFO,
    day: str | None = None,
    to_console: bool = False,
) -> logging.Logger:
    """Return the ``jobtool`` logger wired to write to ``logs/run-YYYY-MM-DD.log``.

    The factory is idempotent: calling it repeatedly for the same day does not
    attach duplicate handlers. Every handler carries a :class:`RedactionFilter`,
    so no registered Secret value can reach the log file or console
    (Requirement 3.5).
    """
    if layout is None:
        layout = build_layout(create=True)
    else:
        layout.ensure_dirs()

    day = day or _today_str()
    log_path = layout.run_log(day)

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False

    redaction_filter = RedactionFilter()
    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    if not _has_file_handler(logger, log_path):
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redaction_filter)
        logger.addHandler(file_handler)

    if to_console and not _has_console_handler(logger):
        console_handler = logging.StreamHandler()
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)
        console_handler.addFilter(redaction_filter)
        logger.addHandler(console_handler)

    return logger


def _has_file_handler(logger: logging.Logger, log_path: Path) -> bool:
    target = str(log_path)
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler):
            if getattr(handler, "baseFilename", None) == target or (
                Path(getattr(handler, "baseFilename", "")) == log_path
            ):
                return True
    return False


def _has_console_handler(logger: logging.Logger) -> bool:
    return any(
        isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
        for handler in logger.handlers
    )
