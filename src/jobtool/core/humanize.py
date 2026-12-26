"""Humanized-behavior helpers for the Scraper_Engine.

These helpers make the browser's interaction pattern look less mechanical:
a randomized pause between consecutive applications, randomized hover timings,
and small randomized scroll steps while interacting with a listing.

The random-draw logic is kept in pure, importable functions whose bounds are
unit-testable without sleeping or driving a browser:

* :func:`draw_delay` -> inter-application delay in seconds, uniform ``[7, 18]``.
* :func:`draw_hover_seconds` -> hover timing in seconds, uniform ``[0.5, 2.0]``.
* :func:`draw_scroll_steps` -> a sequence of small randomized scroll increments.

The async / Playwright wrappers (:func:`humanized_delay`, :func:`hover_with_timing`,
:func:`humanized_scroll`) consume those pure draws and apply the side effects.

Requirements: 4.5, 4.6.
"""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only
    from playwright.async_api import Locator, Page

# --- Inter-application delay (Req 4.5): uniform 7-18 seconds ---

#: Inclusive lower bound of the inter-application delay, in seconds.
DELAY_MIN_SECONDS: float = 7.0
#: Inclusive upper bound of the inter-application delay, in seconds.
DELAY_MAX_SECONDS: float = 18.0

# --- Hover timing (Req 4.6): uniform 500-2000 ms (0.5-2.0 s) ---

#: Inclusive lower bound of a hover timing, in seconds.
HOVER_MIN_SECONDS: float = 0.5
#: Inclusive upper bound of a hover timing, in seconds.
HOVER_MAX_SECONDS: float = 2.0

# --- Scrolling (Req 4.6): small randomized step increments, in pixels ---

#: Inclusive lower bound of a single scroll step, in pixels.
SCROLL_STEP_MIN_PX: int = 80
#: Inclusive upper bound of a single scroll step, in pixels.
SCROLL_STEP_MAX_PX: int = 240


def draw_delay(rng: Optional[random.Random] = None) -> float:
    """Draw an inter-application delay in seconds, uniform in ``[7, 18]``.

    Pure: performs no I/O and does not sleep. Pass an explicit ``rng`` for
    deterministic tests; otherwise the module-global RNG is used.
    """
    source = rng if rng is not None else random
    return source.uniform(DELAY_MIN_SECONDS, DELAY_MAX_SECONDS)


def draw_hover_seconds(rng: Optional[random.Random] = None) -> float:
    """Draw a hover timing in seconds, uniform in ``[0.5, 2.0]`` (500-2000 ms).

    Pure: performs no I/O and does not sleep.
    """
    source = rng if rng is not None else random
    return source.uniform(HOVER_MIN_SECONDS, HOVER_MAX_SECONDS)


def draw_scroll_steps(
    total_px: int,
    rng: Optional[random.Random] = None,
    *,
    step_min_px: int = SCROLL_STEP_MIN_PX,
    step_max_px: int = SCROLL_STEP_MAX_PX,
) -> list[int]:
    """Partition ``total_px`` of scrolling into small randomized step increments.

    Returns a list of positive per-step pixel deltas whose sum equals
    ``abs(total_px)``; each step (except possibly the last remainder) lies within
    ``[step_min_px, step_max_px]``. The sign of ``total_px`` is dropped — callers
    decide scroll direction. ``total_px == 0`` yields an empty list.

    Pure: performs no I/O. Pass an explicit ``rng`` for deterministic tests.

    Raises:
        ValueError: if ``step_min_px`` is not a positive value ``<= step_max_px``.
    """
    if step_min_px <= 0 or step_min_px > step_max_px:
        raise ValueError("require 0 < step_min_px <= step_max_px")

    source = rng if rng is not None else random
    remaining = abs(int(total_px))
    steps: list[int] = []
    while remaining > 0:
        step = source.randint(step_min_px, step_max_px)
        if step >= remaining:
            steps.append(remaining)
            break
        steps.append(step)
        remaining -= step
    return steps


async def humanized_delay(rng: Optional[random.Random] = None) -> float:
    """Sleep a randomized inter-application delay and return the drawn duration.

    Draws via :func:`draw_delay` (uniform ``[7, 18]`` s), awaits
    ``asyncio.sleep`` for that duration, and returns the number of seconds slept
    so callers/tests can observe the drawn value (Req 4.5).
    """
    seconds = draw_delay(rng)
    await asyncio.sleep(seconds)
    return seconds


async def hover_with_timing(
    target: "Locator", rng: Optional[random.Random] = None
) -> float:
    """Hover ``target`` then pause a randomized hover timing; return the duration.

    Draws via :func:`draw_hover_seconds` (uniform ``[0.5, 2.0]`` s), moves the
    pointer over the Playwright ``Locator``, waits that long, and returns the
    number of seconds held (Req 4.6).
    """
    seconds = draw_hover_seconds(rng)
    await target.hover()
    await asyncio.sleep(seconds)
    return seconds


async def humanized_scroll(
    page: "Page",
    total_px: int,
    rng: Optional[random.Random] = None,
    *,
    down: bool = True,
) -> list[int]:
    """Scroll ``page`` by ``total_px`` in small randomized increments.

    Partitions the distance via :func:`draw_scroll_steps` and applies each step
    with ``window.scrollBy`` plus a short randomized hover-length pause between
    steps, so the scroll looks hand-driven rather than instantaneous (Req 4.6).
    Returns the list of signed per-step pixel deltas that were applied.
    """
    steps = draw_scroll_steps(total_px, rng)
    sign = 1 if down else -1
    applied: list[int] = []
    for step in steps:
        delta = sign * step
        await page.evaluate("(dy) => window.scrollBy(0, dy)", delta)
        applied.append(delta)
        await asyncio.sleep(draw_hover_seconds(rng))
    return applied
