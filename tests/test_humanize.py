"""Property test for humanized timing bounds.

Feature: job-application-automation, Property 8: Humanized timing bounds

*For any* number of draws, the pure humanized-behavior draws stay inside their
configured bounds: every inter-application delay lies within ``[7, 18]`` seconds,
every hover timing lies within ``[0.5, 2.0]`` seconds (500-2000 ms), and every
scroll-step partition is made up of positive steps that sum exactly to the
requested distance.

This exercises the pure draw functions in :mod:`jobtool.core.humanize`:

- :func:`draw_delay` -> inter-application delay in seconds, uniform ``[7, 18]``.
- :func:`draw_hover_seconds` -> hover timing in seconds, uniform ``[0.5, 2.0]``.
- :func:`draw_scroll_steps` -> small randomized scroll increments summing to
  ``abs(total_px)``.

The draws are driven with a seeded :class:`random.Random` so the properties hold
without sleeping or driving a browser.

**Validates: Requirements 4.5, 4.6**
"""

from __future__ import annotations

import random

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jobtool.core.humanize import (
    DELAY_MAX_SECONDS,
    DELAY_MIN_SECONDS,
    HOVER_MAX_SECONDS,
    HOVER_MIN_SECONDS,
    SCROLL_STEP_MAX_PX,
    SCROLL_STEP_MIN_PX,
    draw_delay,
    draw_hover_seconds,
    draw_scroll_steps,
)

# A Hypothesis-provided seed drives a deterministic RNG; a count drives how many
# draws to take, so the bounds are checked across "any number of draws".
_seed = st.integers(min_value=0, max_value=2**63 - 1)
_count = st.integers(min_value=1, max_value=50)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(seed=_seed, count=_count)
def test_delay_draws_within_bounds(seed, count):
    """Every draw_delay() result lies within [7, 18] seconds.

    Feature: job-application-automation, Property 8: Humanized timing bounds
    Validates: Requirements 4.5
    """
    rng = random.Random(seed)
    for _ in range(count):
        value = draw_delay(rng)
        assert DELAY_MIN_SECONDS <= value <= DELAY_MAX_SECONDS, (
            f"delay {value} outside [{DELAY_MIN_SECONDS}, {DELAY_MAX_SECONDS}]"
        )


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(seed=_seed, count=_count)
def test_hover_draws_within_bounds(seed, count):
    """Every draw_hover_seconds() result lies within [0.5, 2.0] seconds.

    Feature: job-application-automation, Property 8: Humanized timing bounds
    Validates: Requirements 4.6
    """
    rng = random.Random(seed)
    for _ in range(count):
        value = draw_hover_seconds(rng)
        assert HOVER_MIN_SECONDS <= value <= HOVER_MAX_SECONDS, (
            f"hover {value} outside [{HOVER_MIN_SECONDS}, {HOVER_MAX_SECONDS}]"
        )


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(seed=_seed, total_px=st.integers(min_value=-5000, max_value=5000))
def test_scroll_steps_partition_total(seed, total_px):
    """draw_scroll_steps() yields positive bounded steps summing to abs(total_px).

    Every step is positive; each step except possibly the final remainder lies
    within [step_min_px, step_max_px]; the steps sum exactly to abs(total_px);
    and total_px == 0 yields an empty list.

    Feature: job-application-automation, Property 8: Humanized timing bounds
    Validates: Requirements 4.6
    """
    rng = random.Random(seed)
    steps = draw_scroll_steps(total_px, rng)

    expected_sum = abs(total_px)

    if total_px == 0:
        assert steps == [], "total_px == 0 must yield an empty list"
        return

    # All steps are strictly positive.
    assert all(step > 0 for step in steps), f"non-positive step in {steps}"

    # The steps sum exactly to abs(total_px).
    assert sum(steps) == expected_sum, (
        f"steps {steps} sum to {sum(steps)}, expected {expected_sum}"
    )

    # Every step except possibly the last (the remainder) lies in the step band.
    for step in steps[:-1]:
        assert SCROLL_STEP_MIN_PX <= step <= SCROLL_STEP_MAX_PX, (
            f"interior step {step} outside "
            f"[{SCROLL_STEP_MIN_PX}, {SCROLL_STEP_MAX_PX}]"
        )

    # The final step is a remainder: positive and never larger than the max band.
    last = steps[-1]
    assert 0 < last <= SCROLL_STEP_MAX_PX, (
        f"final step {last} not in (0, {SCROLL_STEP_MAX_PX}]"
    )


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(
    seed=_seed,
    total_px=st.integers(min_value=1, max_value=5000),
    step_min_px=st.integers(min_value=1, max_value=300),
    span=st.integers(min_value=0, max_value=300),
)
def test_scroll_steps_respect_custom_bounds(seed, total_px, step_min_px, span):
    """Custom step bounds are honored for all interior steps.

    Feature: job-application-automation, Property 8: Humanized timing bounds
    Validates: Requirements 4.6
    """
    step_max_px = step_min_px + span
    rng = random.Random(seed)
    steps = draw_scroll_steps(
        total_px, rng, step_min_px=step_min_px, step_max_px=step_max_px
    )

    assert sum(steps) == total_px
    assert all(step > 0 for step in steps)
    for step in steps[:-1]:
        assert step_min_px <= step <= step_max_px, (
            f"interior step {step} outside [{step_min_px}, {step_max_px}]"
        )
    assert 0 < steps[-1] <= step_max_px
