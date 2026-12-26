"""Property test for secret redaction.

Feature: job-application-automation, Property 5: Secrets never appear in output

*For any* Run event context containing Secret values, no Secret value appears in
any log line or notification message body. This test exercises the redaction
machinery in :mod:`jobtool.io.logging_setup`:

- :func:`register_secret` / :func:`register_secrets` register Secret values.
- :func:`redact` strips every registered Secret value from a string, replacing it
  with :data:`REDACTION_PLACEHOLDER`.
- :class:`RedactionFilter` (wired into every handler by :func:`get_run_logger`)
  strips Secret values from log records before they reach the log file, including
  secrets interpolated through ``%s`` args.

**Validates: Requirements 3.5**
"""

from __future__ import annotations

import logging

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.io.layout import Layout
from jobtool.io.logging_setup import (
    LOGGER_NAME,
    REDACTION_PLACEHOLDER,
    clear_secrets,
    get_run_logger,
    redact,
    register_secret,
    register_secrets,
)

# A secret is any non-empty string that carries at least one non-whitespace
# character (the registry ignores blank/whitespace-only values by design, so a
# blank secret can never blank out an entire message).
#
# It must NOT be a substring of the redaction placeholder itself: redaction
# replaces each secret with ``***REDACTED***``, so a secret like "A" (which
# occurs inside "RED*A*CTED") would be "found" inside the placeholder that
# replaced it -- a false positive about the placeholder text, not a real leak.
# Such secrets are excluded so the property tests a genuine leak.
_secret = st.text(min_size=1, max_size=24).filter(
    lambda s: s.strip() != "" and s not in REDACTION_PLACEHOLDER
)

# Surrounding "filler" text that embeds the secrets. The placeholder itself must
# not already appear in the filler, otherwise the "contains none of the secrets"
# assertion could be confused by pre-existing placeholders. We also forbid filler
# that happens to equal a secret substring, which is handled per-example below.
_filler = st.text(max_size=40).filter(lambda s: REDACTION_PLACEHOLDER not in s)

# A secret used in the file-logging test. Log lines carry scaffolding the test
# does not control (an ISO timestamp, the level name, the logger name). A naive
# secret like "0" or "jobtool" could coincidentally appear in that scaffolding
# and be flagged as a "leak" even though redaction worked. To test the real
# property — that a registered credential value never survives into the file —
# we draw secrets from a distinctive alphabet and prefix them with a sentinel so
# they cannot collide with timestamps, level names, or the logger name.
_LOG_SECRET_ALPHABET = "ABCDEFGHIJKLMNPQRSTUVWXYZ_-@!#"
_log_secret = st.text(alphabet=_LOG_SECRET_ALPHABET, min_size=3, max_size=24).map(
    lambda s: "SECRET~" + s
)


def _reset_logger() -> None:
    """Detach all handlers from the shared ``jobtool`` logger between examples."""
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)


@pytest.fixture(autouse=True)
def _isolation():
    """Clear registered secrets and logger handlers before and after each example."""
    clear_secrets()
    _reset_logger()
    yield
    clear_secrets()
    _reset_logger()


@pytest.mark.property
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    secrets=st.lists(_secret, min_size=1, max_size=5, unique=True),
    pieces=st.lists(_filler, min_size=1, max_size=6),
)
def test_redact_removes_every_registered_secret(secrets, pieces):
    """redact() leaves no registered secret value in the embedding text.

    Feature: job-application-automation, Property 5: Secrets never appear in output
    Validates: Requirements 3.5
    """
    clear_secrets()
    register_secrets(secrets)

    # Build text that embeds the secrets interleaved with arbitrary filler.
    text_parts: list[str] = []
    for i, piece in enumerate(pieces):
        text_parts.append(piece)
        text_parts.append(secrets[i % len(secrets)])
    # Ensure every secret appears at least once.
    text_parts.extend(secrets)
    text = "".join(text_parts)

    redacted = redact(text)

    # The universal property: no registered secret survives in the output.
    for secret in secrets:
        assert secret not in redacted, (
            f"secret {secret!r} leaked through redaction into {redacted!r}"
        )
    # And the placeholder was actually substituted in.
    assert REDACTION_PLACEHOLDER in redacted


@pytest.mark.property
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    secret=_log_secret,
    prefix=_filler,
    suffix=_filler,
)
def test_secret_never_written_to_log_file(tmp_path_factory, secret, prefix, suffix):
    """A secret interpolated into a log line never reaches the log file.

    Feature: job-application-automation, Property 5: Secrets never appear in output
    Validates: Requirements 3.5
    """
    clear_secrets()
    _reset_logger()

    # Isolated app root per example so log files never collide across examples.
    app_root = tmp_path_factory.mktemp("logredact")
    layout = Layout(app_root).ensure_dirs()
    day = "2024-01-01"

    # Filler is arbitrary text; defend against it coincidentally containing the
    # secret so the only secret occurrences in the line are the ones we inject.
    prefix = prefix.replace(secret, "")
    suffix = suffix.replace(secret, "")

    register_secret(secret)
    logger = get_run_logger(layout, day=day)

    # Emit the secret two ways: pre-interpolated, and via %s args.
    logger.info("%scredential=%s%s", prefix, secret, suffix)
    logger.warning("inline secret " + prefix + secret + suffix)
    for handler in logger.handlers:
        handler.flush()

    log_path = layout.run_log(day)
    contents = log_path.read_text(encoding="utf-8")

    assert secret not in contents, (
        f"secret {secret!r} leaked into log file:\n{contents}"
    )
    assert REDACTION_PLACEHOLDER in contents


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(text=_filler)
def test_empty_input_and_blank_secrets_are_safe(text):
    """Empty input is unchanged; blank/whitespace secrets never blank out text.

    Feature: job-application-automation, Property 5: Secrets never appear in output
    Validates: Requirements 3.5
    """
    clear_secrets()

    # Empty-string input returns unchanged regardless of what is registered.
    register_secret("real-secret")
    assert redact("") == ""

    # Registering empty / whitespace-only "secrets" must be a no-op: they are
    # ignored, so non-secret text passes through untouched.
    clear_secrets()
    for blank in ("", " ", "\t", "\n", "   \t  "):
        register_secret(blank)
    register_secrets(["", "  ", "\n\n"])

    assert redact(text) == text, "a blank secret blanked out non-secret text"
    assert REDACTION_PLACEHOLDER not in redact(text)
