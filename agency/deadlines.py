"""Monotonic deadline helpers.

Units:
- Durations (`seconds`, `verification_s`, `cap`) are whole seconds (`int`).
- Wall-clock deadlines (`deadline_at`) are Unix epoch timestamps in whole seconds (`int`).
- Monotonic deadlines (`cutoff`, `deadline`) are floats on the `time.monotonic()` clock (seconds).
"""

from __future__ import annotations

import math
import time


def require(condition):
    if not condition:
        raise ValueError('Invalid commission or conflicting evidence')


class Lapsed(TimeoutError):
    pass


def cutoff_for(spec):
    require(isinstance(spec, dict))
    if 'deadline_at' not in spec:
        require('verification_s' not in spec)
        return None
    deadline, reserve = (spec['deadline_at'], spec.get('verification_s', 0))
    require(type(deadline) is int and 0 < deadline < 2 ** 63 and (type(reserve) is int) and (0 <= reserve < deadline))
    remaining = deadline - time.time() - reserve
    require(remaining >= 1)
    return time.monotonic() + remaining


def within(cutoff, seconds):
    if cutoff is None:
        return seconds
    remaining = math.floor(cutoff - time.monotonic())
    if remaining < 1:
        raise Lapsed('Project work window closed')
    return min(remaining, seconds)


def start(seconds: int) -> float:
    """Return a monotonic deadline `seconds` (whole seconds) from now."""
    require(type(seconds) is int and 0 < seconds < 2 ** 63)
    return time.monotonic() + seconds


def remaining(deadline: float, cap: int | None = None) -> int:
    """Return whole per-step seconds remaining before `deadline` (monotonic seconds).

    Delegates to `within`. Raises `Lapsed` when fewer than 1 whole second remains.
    When `cap` (whole seconds) is provided, the returned value is bounded by `cap`.
    """
    require(
        not isinstance(deadline, bool)
        and isinstance(deadline, (int, float))
        and math.isfinite(deadline)
    )
    if cap is None:
        return int(within(deadline, math.inf))
    require(type(cap) is int and 0 < cap < 2 ** 63)
    return int(within(deadline, cap))
