"""Logical wall clock for stall accounting (P19 / R10).

``--simulate-stall`` advances this clock so a host pause can be demonstrated
without actually hanging, freezing, or disconnecting the machine.
"""

from __future__ import annotations

import time

_offset = 0.0


def wall_time() -> float:
    """Seconds since epoch, plus any simulated stall offset."""
    return time.time() + _offset


def advance(seconds: float) -> None:
    """Add a logical gap. Does not sleep and does not pause the host."""
    global _offset
    if seconds and seconds > 0:
        _offset += float(seconds)


def offset() -> float:
    return _offset


def reset() -> None:
    global _offset
    _offset = 0.0
