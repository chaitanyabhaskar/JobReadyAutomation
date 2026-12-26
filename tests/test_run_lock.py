"""Property test for single-Run concurrency.

Feature: job-application-automation, Property 16: Single-Run concurrency

*For any* pair of overlapping Run invocations, exactly one acquires the Run Lock
and performs Run work; the other performs no Run work. This test exercises the
underlying guarantee of :class:`jobtool.core.run_lock.RunLock`: at most one lock
holds the lock at a time, releasing frees it, and a lock whose recorded PID is
not alive is reclaimed.

**Validates: Requirements 8.3**
"""

from __future__ import annotations

import os

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.run_lock import RunLock

# A PID that is extraordinarily unlikely to name a live process. Used to forge a
# stale lock file whose holder is not alive.
STALE_PID = 999999


@pytest.mark.property
@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    # Any sequence of acquire attempts, drawn as a list of "which lock tries".
    # The exact values are irrelevant to the invariant; the sequence just drives
    # repeated acquire/release cycles so the property holds across many orders.
    attempts=st.lists(st.booleans(), min_size=1, max_size=8),
)
def test_single_run_concurrency(tmp_path_factory, attempts):
    """At most one RunLock holds the lock at a time, across any attempt order.

    Feature: job-application-automation, Property 16: Single-Run concurrency
    Validates: Requirements 8.3
    """
    # Isolated lock_path per example so examples never collide.
    lock_path = tmp_path_factory.mktemp("runlock") / "run.lock"

    primary = RunLock(lock_path=lock_path)
    contender = RunLock(lock_path=lock_path)

    # --- Primary acquires; contender is excluded while the lock is held. ------
    assert primary.acquire() is True
    assert primary.is_held() is True
    assert lock_path.exists()

    # The lock file records the holder PID (first line) and a start time.
    recorded = lock_path.read_text(encoding="utf-8").splitlines()
    assert len(recorded) >= 2
    assert int(recorded[0]) == os.getpid()
    assert recorded[1].strip() != ""

    # A second RunLock on the same path cannot acquire while the first holds it.
    for _ in attempts:
        assert contender.acquire() is False
        assert contender.is_held() is False

    # --- After release, acquisition succeeds again. ---------------------------
    primary.release()
    assert primary.is_held() is False
    assert not lock_path.exists()

    assert contender.acquire() is True
    assert contender.is_held() is True
    contender.release()
    assert not lock_path.exists()

    # --- A stale lock (holder PID not alive) is reclaimed. --------------------
    lock_path.write_text(f"{STALE_PID}\n2024-01-01T00:00:00+00:00\n", encoding="utf-8")
    reclaimer = RunLock(lock_path=lock_path)
    assert reclaimer.acquire() is True
    assert reclaimer.is_held() is True
    # The reclaimed lock now records *this* process as the holder.
    assert int(lock_path.read_text(encoding="utf-8").splitlines()[0]) == os.getpid()

    # And while reclaimer holds it, yet another lock is excluded.
    other = RunLock(lock_path=lock_path)
    assert other.acquire() is False

    reclaimer.release()
    assert not lock_path.exists()
