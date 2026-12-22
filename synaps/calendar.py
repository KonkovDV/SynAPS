"""Shift calendar for a work center or an auxiliary resource.

An empty calendar is 24/7 open — that is not a night shift. A
non-empty calendar is a hard constraint: occupancy
``[start - setup, end]`` must sit inside one interval (an operation cannot
straddle a closed period). Dispatch clips setup together with processing
(ADR-0005).
"""

from __future__ import annotations

import bisect
import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime


def work_centers_have_calendar(work_centers: Sequence[Any]) -> bool:
    """True when any work center publishes a non-empty shift list."""

    return any(getattr(wc, "calendar", None) for wc in work_centers)


def processing_fits_calendar(
    start: datetime,
    end: datetime,
    calendar: Sequence[Any],
) -> bool:
    """True when processing sits in one published interval, or calendar is empty."""

    if not calendar:
        return True
    return any(interval.start <= start and end <= interval.end for interval in calendar)


def shift_minute_spans(
    calendar: Sequence[Any],
    horizon_start: datetime,
) -> list[tuple[int, int]]:
    """Integer-minute [open, close] spans that sit inside published shifts.

    Open is ceiled and close is floored so a CP-SAT grid point cannot sit
    outside the interval (same conservative direction as release / horizon).
    """

    spans: list[tuple[int, int]] = []
    for interval in calendar:
        open_m = math.ceil((interval.start - horizon_start).total_seconds() / 60.0)
        close_m = math.floor((interval.end - horizon_start).total_seconds() / 60.0)
        if close_m > open_m:
            spans.append((open_m, close_m))
    return spans


def open_shift_spans(
    calendar: Sequence[Any],
    horizon_start: datetime,
) -> list[tuple[int, int]] | None:
    """Sorted spans of :func:`shift_minute_spans`; ``None`` for a 24/7 calendar.

    A span inside another one is dropped: whatever fits the inner span fits the
    outer one, and both the opens and the closes of the rest increase. A
    published calendar without one whole open minute gives an empty list, which
    is "never open" and must not be read as "always open".
    """

    if not calendar:
        return None
    spans: list[tuple[int, int]] = []
    for span in sorted(shift_minute_spans(calendar, horizon_start), key=lambda s: (s[0], -s[1])):
        if not spans or span[1] > spans[-1][1]:
            spans.append(span)
    return spans


def earliest_open_occupancy(
    start: float,
    length: float,
    calendars: Sequence[list[tuple[int, int]]],
) -> float | None:
    """Earliest ``t >= start`` whose ``[t, t + length)`` sits in one span of EVERY calendar.

    ``calendars`` holds the spans of :func:`open_shift_spans` for the machine
    and for each resource held; ``None`` when no such ``t`` exists. Each round
    moves ``t`` to a bound every legal occupancy must respect, so the first
    fixed point is the least one.
    """

    moved = True
    while moved:
        moved = False
        for spans in calendars:
            index = bisect.bisect_left(spans, start + length - 1e-9, key=lambda span: span[1])
            while index < len(spans) and max(start, spans[index][0]) + length > (
                spans[index][1] + 1e-9
            ):
                index += 1
            if index == len(spans):
                return None
            if spans[index][0] > start:
                start, moved = float(spans[index][0]), True
    return start


def delay_start_to_open_shift(
    start: float,
    duration: float,
    calendar: Sequence[Any],
    horizon_start: datetime,
) -> float | None:
    """Earliest start ≥ ``start`` whose processing fits one interval, or None."""

    if not calendar:
        return start
    offsets: list[tuple[float, float]] = []
    for interval in calendar:
        open_m = (interval.start - horizon_start).total_seconds() / 60.0
        close_m = (interval.end - horizon_start).total_seconds() / 60.0
        if close_m > open_m:
            offsets.append((open_m, close_m))
    offsets.sort()
    for open_m, close_m in offsets:
        candidate = max(start, open_m)
        if candidate + duration <= close_m + 1e-9:
            return candidate
    return None
