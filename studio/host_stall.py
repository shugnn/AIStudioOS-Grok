"""Host-stall detection: oversized cycle gaps as first-class events (P19 / R10).

A stall is observational: it must be recorded and warned, never swallowed as
normal rhythm, and never used to mark a task failed.
"""

from __future__ import annotations

from typing import Any

DEFAULT_HOST_STALL: dict[str, Any] = {
    "min_gap_sec": 15.0,
    "factor": 2.0,
}


def host_stall_policy(policy: dict[str, Any] | None) -> dict[str, float]:
    raw = (policy or {}).get("host_stall") or {}
    try:
        min_gap = float(raw.get("min_gap_sec", DEFAULT_HOST_STALL["min_gap_sec"]))
    except (TypeError, ValueError):
        min_gap = float(DEFAULT_HOST_STALL["min_gap_sec"])
    try:
        factor = float(raw.get("factor", DEFAULT_HOST_STALL["factor"]))
    except (TypeError, ValueError):
        factor = float(DEFAULT_HOST_STALL["factor"])
    if min_gap < 0:
        min_gap = 0.0
    if factor < 1.0:
        factor = 1.0
    return {"min_gap_sec": min_gap, "factor": factor}


def stall_threshold(expected_sec: float, policy: dict[str, Any] | None) -> float:
    hs = host_stall_policy(policy)
    expected = max(float(expected_sec or 0.0), 0.0)
    return max(hs["min_gap_sec"], expected * hs["factor"])


def is_host_stall(gap_sec: float, expected_sec: float, policy: dict[str, Any] | None) -> bool:
    return float(gap_sec) >= stall_threshold(expected_sec, policy)


def stall_excess_sec(gap_sec: float, expected_sec: float) -> float:
    """Unexpected extra time beyond the configured interval."""
    return max(0.0, float(gap_sec) - max(float(expected_sec or 0.0), 0.0))


def summarize_stalls(stalls: list[dict[str, Any]]) -> dict[str, Any]:
    excesses = [float(s.get("excess_sec") or 0.0) for s in stalls]
    return {
        "count": len(stalls),
        "total_sec": round(sum(excesses), 6),
        "max_sec": round(max(excesses) if excesses else 0.0, 6),
    }


def alert_line(rec: dict[str, Any]) -> str:
    return (
        "HOST_STALL: "
        f"cycle={rec.get('cycle')} "
        f"gap_sec={rec.get('gap_sec')} "
        f"expected_sec={rec.get('expected_sec')} "
        f"excess_sec={rec.get('excess_sec')} "
        f"threshold_sec={rec.get('threshold_sec')}"
    )
