"""Example tests for the Run entrypoint / Orchestrator lifecycle (task 15.2).

These are example/unit tests (not property-based). They drive :func:`jobtool.run.run`
directly with fakes so no real browser launches and no network is touched. The
injectable factories on ``run`` (``playwright_factory``, ``session_manager_factory``,
``tracker_factory``, ``resume_tailor_factory``, ``engine_factory``,
``notifier_factory``, ``email_processor_factory``) are used together with
monkeypatching of ``jobtool.run`` module symbols (``Config_Validator``, ``RunLock``).

Covered scenarios:
  1. One-Run-then-exit: run() returns EXIT_OK, engine runs once, email processed
     once, and the summary is sent once (Req 8.2, 10.2).
  2. Skipped trigger when the lock is held: run() returns 0, logs a skipped-trigger
     message, and does NOT launch the browser / run the engine (Req 8.3).
  3. Config error: Config_Validator raises StartupError -> non-zero config-error
     exit code, a config-error warning via Notifier.send_warning, no browser launch
     (Req 3.4).
  4. Warning alert on Degraded / fatal interrupt: the engine returns RunResults with
     a degraded platform + an AlertRequest; the alert is routed to
     Notifier.send_warning exactly once (no double-send) (Req 9.3, 10.4).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import jobtool.run as run_module
from jobtool.core.config_validator import StartupError
from jobtool.core.scraper_engine import AlertKind, AlertRequest, RunResults
from jobtool.io.layout import Layout
from jobtool.run import EXIT_CONFIG_ERROR, EXIT_OK, run


# --------------------------------------------------------------------------- #
# Fakes that record calls.
# --------------------------------------------------------------------------- #


class FakeBrowser:
    """Stand-in for a Playwright Browser. Records whether it was launched."""

    def __init__(self) -> None:
        self.closed = False


class FakePlaywrightFactory:
    """Async context manager yielding a FakeBrowser (no real Chromium)."""

    def __init__(self) -> None:
        self.entered = False
        self.exited = False
        self.browser = FakeBrowser()

    def __call__(self) -> "FakePlaywrightFactory":
        return self

    async def __aenter__(self) -> FakeBrowser:
        self.entered = True
        return self.browser

    async def __aexit__(self, *exc: object) -> None:
        self.exited = True
        self.browser.closed = True


class FakeEngine:
    """Records that process_all ran and returns a configured RunResults."""

    def __init__(self, results: RunResults, *, notifier: Any = None) -> None:
        self._results = results
        self._notifier = notifier
        self.process_all_calls = 0

    async def process_all(self) -> RunResults:
        self.process_all_calls += 1
        return self._results


class FakeEmailProcessor:
    """Records that process() ran and returns a configured list of events."""

    def __init__(self, events: list[Any] | None = None) -> None:
        self._events = events or []
        self.process_calls = 0

    def process(self) -> list[Any]:
        self.process_calls += 1
        return list(self._events)


class FakeNotifier:
    """Records every notification call so tests can assert routing."""

    def __init__(self) -> None:
        self.summaries: list[tuple[Any, Any]] = []
        self.warnings: list[str] = []
        self.high_priority: list[Any] = []

    def send_summary(self, results: Any, events: Any) -> None:
        self.summaries.append((results, events))

    def send_warning(self, message: str) -> None:
        self.warnings.append(message)

    def send_high_priority(self, event: Any) -> None:
        self.high_priority.append(event)


class FakeConfigValidator:
    """Monkeypatch target for jobtool.run.Config_Validator (success path).

    ``returned_secrets`` carries real IMAP credentials so ``Secrets.has_email`` is
    True and the email step runs. Tests that want the no-email path override
    ``returned_secrets`` with a credential-less Secrets.
    """

    from jobtool.core.models import Secrets as _Secrets

    returned_config: Any = object()
    returned_secrets: Any = _Secrets(email_user="u@example.com", email_password="pw")

    @staticmethod
    def load_and_validate(config_path=None, *, layout=None):  # noqa: ANN001
        return FakeConfigValidator.returned_config, FakeConfigValidator.returned_secrets


class RaisingConfigValidator:
    """Monkeypatch target that fails startup validation with a StartupError."""

    @staticmethod
    def load_and_validate(config_path=None, *, layout=None):  # noqa: ANN001
        raise StartupError("bad config: missing required key 'platforms'")


class FakeRunLock:
    """Monkeypatch target for jobtool.run.RunLock.

    ``acquirable`` controls whether acquire() succeeds (True) or reports the lock
    held by another Run (False). Records acquire/release calls.
    """

    acquirable = True

    def __init__(self, layout: Layout) -> None:  # noqa: D401 - matches RunLock(layout)
        self.layout = layout
        self.acquired = False
        self.released = False

    def acquire(self) -> bool:
        if FakeRunLock.acquirable:
            self.acquired = True
            return True
        return False

    def release(self) -> None:
        self.released = True


# --------------------------------------------------------------------------- #
# Fixtures / helpers.
# --------------------------------------------------------------------------- #


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    """A real Layout rooted at a temp dir, with managed directories created."""
    return Layout(tmp_path).ensure_dirs()


@pytest.fixture
def notifier() -> FakeNotifier:
    return FakeNotifier()


@pytest.fixture
def patched_lock(monkeypatch: pytest.MonkeyPatch) -> type[FakeRunLock]:
    """Patch jobtool.run.RunLock with the fake; default acquirable=True."""
    FakeRunLock.acquirable = True
    monkeypatch.setattr(run_module, "RunLock", FakeRunLock)
    return FakeRunLock


def _notifier_factory(notifier: FakeNotifier):
    def factory(config: Any, secrets: Any, layout: Layout) -> FakeNotifier:
        return notifier

    return factory


# --------------------------------------------------------------------------- #
# Scenario 1: one-Run-then-exit.
# --------------------------------------------------------------------------- #


async def test_single_run_then_exit_ok(
    layout: Layout,
    notifier: FakeNotifier,
    patched_lock: type[FakeRunLock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run() completes one Run: EXIT_OK, engine once, email once, summary once.

    Validates Requirements 8.2 (single short-lived process) and 10.2 (summary).
    """
    monkeypatch.setattr(run_module, "Config_Validator", FakeConfigValidator)

    pw_factory = FakePlaywrightFactory()
    results = RunResults(scanned=5, applied=2, skipped=3)
    engine = FakeEngine(results)
    email = FakeEmailProcessor(events=[])

    exit_code = await run(
        layout=layout,
        playwright_factory=pw_factory,
        session_manager_factory=lambda _layout: object(),
        tracker_factory=lambda _layout: object(),
        resume_tailor_factory=lambda _config, _layout: object(),
        engine_factory=lambda *a, **k: engine,
        notifier_factory=_notifier_factory(notifier),
        email_processor_factory=lambda *a, **k: email,
    )

    assert exit_code == EXIT_OK
    assert pw_factory.entered is True and pw_factory.exited is True
    assert engine.process_all_calls == 1
    assert email.process_calls == 1
    assert len(notifier.summaries) == 1
    # The summary carries the engine's actual results (Req 10.2).
    sent_results, sent_events = notifier.summaries[0]
    assert sent_results is results
    assert sent_events == []
    # No alerts on a clean Run -> no warnings sent.
    assert notifier.warnings == []
    # Lock was acquired and released exactly as a single short-lived process.
    # (The FakeRunLock instance is created inside run(); we assert release via a
    # clean exit path above and the lock-held test below covers the skip case.)


async def test_email_skipped_when_no_credentials(
    layout: Layout,
    notifier: FakeNotifier,
    patched_lock: type[FakeRunLock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Secrets.has_email is False, the Run skips email but still succeeds.

    Email tracking is optional: a user without IMAP credentials still gets job
    applications and the WhatsApp summary. The Email_Processor must not run.
    """
    from jobtool.core.models import Secrets

    # A validator that returns credential-less secrets -> has_email is False.
    class _NoEmailValidator:
        @staticmethod
        def load_and_validate(config_path=None, *, layout=None):  # noqa: ANN001
            return FakeConfigValidator.returned_config, Secrets(
                email_user="", email_password=""
            )

    monkeypatch.setattr(run_module, "Config_Validator", _NoEmailValidator)

    pw_factory = FakePlaywrightFactory()
    results = RunResults(scanned=3, applied=1, skipped=0)
    engine = FakeEngine(results)
    email = FakeEmailProcessor(events=[])

    exit_code = await run(
        layout=layout,
        playwright_factory=pw_factory,
        session_manager_factory=lambda _layout: object(),
        tracker_factory=lambda _layout: object(),
        resume_tailor_factory=lambda _config, _layout: object(),
        engine_factory=lambda *a, **k: engine,
        notifier_factory=_notifier_factory(notifier),
        email_processor_factory=lambda *a, **k: email,
    )

    assert exit_code == EXIT_OK
    assert engine.process_all_calls == 1
    # Email processing was skipped entirely.
    assert email.process_calls == 0
    # The summary still goes out (Req 10.2), with no high-priority events.
    assert len(notifier.summaries) == 1
    assert notifier.high_priority == []


# --------------------------------------------------------------------------- #
# Scenario 2: skipped trigger when the lock is held.
# --------------------------------------------------------------------------- #


async def test_skipped_trigger_when_lock_held(
    layout: Layout,
    notifier: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Lock held by another Run -> EXIT_OK, skip logged, no browser / engine.

    Validates Requirement 8.3 (single-Run concurrency, no catch-up).
    """
    monkeypatch.setattr(run_module, "Config_Validator", FakeConfigValidator)
    FakeRunLock.acquirable = False
    monkeypatch.setattr(run_module, "RunLock", FakeRunLock)

    pw_factory = FakePlaywrightFactory()
    engine = FakeEngine(RunResults())
    email = FakeEmailProcessor()

    def _engine_factory(*a: Any, **k: Any):
        raise AssertionError("engine must not be built when the lock is held")

    with caplog.at_level("INFO", logger="jobtool"):
        exit_code = await run(
            layout=layout,
            playwright_factory=pw_factory,
            engine_factory=_engine_factory,
            notifier_factory=_notifier_factory(notifier),
            email_processor_factory=lambda *a, **k: email,
        )

    assert exit_code == EXIT_OK
    # Browser never launched, engine never ran, email never processed.
    assert pw_factory.entered is False
    assert engine.process_all_calls == 0
    assert email.process_calls == 0
    # A skipped-trigger message was logged to the run logger.
    assert any(
        "skipped" in record.getMessage().lower() for record in caplog.records
    ), f"expected a skipped-trigger log, got: {[r.getMessage() for r in caplog.records]}"
    # No notifications on a skipped trigger.
    assert notifier.summaries == [] and notifier.warnings == []


# --------------------------------------------------------------------------- #
# Scenario 3: config error before any browser launch.
# --------------------------------------------------------------------------- #


async def test_config_error_sends_warning_and_no_browser(
    layout: Layout,
    notifier: FakeNotifier,
    patched_lock: type[FakeRunLock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """StartupError -> config-error exit code, warning sent, no browser launch.

    Validates Requirement 3.4 (abort before any browser on config failure).
    """
    monkeypatch.setattr(run_module, "Config_Validator", RaisingConfigValidator)

    pw_factory = FakePlaywrightFactory()

    def _engine_factory(*a: Any, **k: Any):
        raise AssertionError("engine must not be built on a config error")

    exit_code = await run(
        layout=layout,
        playwright_factory=pw_factory,
        engine_factory=_engine_factory,
        notifier_factory=_notifier_factory(notifier),
        email_processor_factory=lambda *a, **k: FakeEmailProcessor(),
    )

    assert exit_code == EXIT_CONFIG_ERROR
    # No browser was ever launched (Req 3.4).
    assert pw_factory.entered is False
    # A config-error warning was dispatched via Notifier.send_warning.
    assert len(notifier.warnings) == 1
    assert "config" in notifier.warnings[0].lower()
    # The summary is never sent on a config error.
    assert notifier.summaries == []


# --------------------------------------------------------------------------- #
# Scenario 4: Degraded platform + AlertRequest routed to send_warning once.
# --------------------------------------------------------------------------- #


async def test_degraded_alert_routed_to_send_warning_once(
    layout: Layout,
    notifier: FakeNotifier,
    patched_lock: type[FakeRunLock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Degraded platform's AlertRequest is sent as a warning exactly once.

    The engine accumulates the alert on RunResults.alerts but does NOT invoke the
    notifier hook here, so the end-of-run sweep must deliver it once (no double
    send). Validates Requirements 9.3 and 10.4.
    """
    monkeypatch.setattr(run_module, "Config_Validator", FakeConfigValidator)

    alert = AlertRequest(
        platform="linkedin",
        kind=AlertKind.WARNING,
        message="linkedin degraded: selector/navigation fault",
    )
    results = RunResults(
        scanned=4, applied=1, skipped=1, degraded=["linkedin"], alerts=[alert]
    )
    engine = FakeEngine(results)

    exit_code = await run(
        layout=layout,
        playwright_factory=FakePlaywrightFactory(),
        session_manager_factory=lambda _layout: object(),
        tracker_factory=lambda _layout: object(),
        resume_tailor_factory=lambda _config, _layout: object(),
        engine_factory=lambda *a, **k: engine,
        notifier_factory=_notifier_factory(notifier),
        email_processor_factory=lambda *a, **k: FakeEmailProcessor(),
    )

    assert exit_code == EXIT_OK
    # The alert was routed to send_warning exactly once (no double-send).
    assert notifier.warnings == [alert.message]
    # The summary still went out once alongside the warning.
    assert len(notifier.summaries) == 1


async def test_degraded_alert_dispatched_via_hook_not_resent(
    layout: Layout,
    notifier: FakeNotifier,
    patched_lock: type[FakeRunLock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the engine already dispatched an alert via the notifier hook, the
    end-of-run sweep must NOT re-send it (avoid double-send; Req 10.4).

    The fake engine here invokes the injected hook once (as the real engine does
    when a platform goes Degraded) and also records the alert on results.alerts.
    """
    monkeypatch.setattr(run_module, "Config_Validator", FakeConfigValidator)

    alert = AlertRequest(
        platform="naukri",
        kind=AlertKind.SESSION_EXPIRY,
        message="naukri session expired; re-login required",
    )
    results = RunResults(
        scanned=2, applied=0, skipped=0, degraded=["naukri"], alerts=[alert]
    )

    class HookDispatchingEngine(FakeEngine):
        async def process_all(self) -> RunResults:
            # Mimic the real engine: dispatch the alert through the hook as it is
            # raised, which records its id in the entrypoint's `dispatched` set.
            if self._notifier is not None:
                self._notifier(alert)
            return await super().process_all()

    engine = HookDispatchingEngine(results)

    def _engine_factory(*a: Any, **k: Any):
        engine._notifier = k.get("notifier")
        return engine

    exit_code = await run(
        layout=layout,
        playwright_factory=FakePlaywrightFactory(),
        session_manager_factory=lambda _layout: object(),
        tracker_factory=lambda _layout: object(),
        resume_tailor_factory=lambda _config, _layout: object(),
        engine_factory=_engine_factory,
        notifier_factory=_notifier_factory(notifier),
        email_processor_factory=lambda *a, **k: FakeEmailProcessor(),
    )

    assert exit_code == EXIT_OK
    # Delivered exactly once: the hook sent it, the sweep skipped it.
    assert notifier.warnings == [alert.message]
    assert len(notifier.summaries) == 1
