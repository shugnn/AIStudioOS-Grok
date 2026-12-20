"""Whitelist authorization with an append-only audit log."""

from __future__ import annotations

from studio.constants import EXIT_AUTH_DENIED, EXIT_OK, WHITELIST_ACTIONS
from studio.state import DataDir, PlaneState, append_jsonl, save_state, utc_now_iso


def authorize(action: str, data: DataDir, state: PlaneState) -> int:
    data.ensure()
    ts = utc_now_iso()
    if action not in WHITELIST_ACTIONS:
        append_jsonl(
            data.audit,
            {"ts": ts, "action": action, "result": "denied"},
        )
        return EXIT_AUTH_DENIED

    result = "ok"
    if action == "resume":
        state.emergency_stop = False
        # resume does not auto-start the scheduler; operator must `studio start`.
        save_state(data, state)

    append_jsonl(
        data.audit,
        {"ts": ts, "action": action, "result": result},
    )
    return EXIT_OK
