"""Slot spacing of a time series, read from the whole series rather than its first gap."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta


def dominant_spacing(starts: Iterable[datetime], default: timedelta) -> timedelta:
    """Return the most common positive gap between consecutive slot starts.

    A missing leading slot, or one odd gap, must not decide the resolution of
    the whole feed, which multiplies every ``kW × slot`` energy downstream.

    Args:
        starts: Slot start times, in any order; duplicates are ignored.
        default: Returned when fewer than two distinct starts exist.

    Returns:
        The gap that occurs most often; the shortest of them on a tie.
    """
    ordered = sorted(set(starts))
    gaps = Counter(later - earlier for earlier, later in zip(ordered, ordered[1:], strict=False))
    if not gaps:
        return default
    return min(gaps, key=lambda gap: (-gaps[gap], gap))
