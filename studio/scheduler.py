"""Minimal scheduler: one tick, one builtin task, idempotent, stop-aware."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from studio.backends import get_backend
from studio.taskload import load_builtin_task, load_tasks
from studio.constants import (
    BUILTIN_TASK_ID,
    EXIT_EMERGENCY_STOP,
    EXIT_ERROR,
    EXIT_NOT_RUNNING,
    EXIT_OK,
    PHASE_COMPLETED,
    PHASE_REJECTED_STOP,
    PHASE_SKIPPED_IDEMPOTENT,
    PHASE_STARTED,
)
from studio.state import DataDir, PlaneState, append_jsonl, save_state, utc_now_iso


def _done_path(data: DataDir, task_id: str) -> Path:
    return data.done / f"{task_id}.json"


def _input_sha(task_root: Path, task: dict) -> str:
    import hashlib

    raw = (task_root / task["input"]).read_bytes()
    return hashlib.sha256(raw).hexdigest()


def _is_done(data: DataDir, task: dict, task_root: Path) -> dict | None:
    path = _done_path(data, task["task_id"])
    if not path.is_file():
        return None
    marker = json.loads(path.read_text(encoding="utf-8"))
    if marker.get("input_sha256") != _input_sha(task_root, task):
        return None
    return marker


def _write_done(data: DataDir, task: dict, task_root: Path, artifact_sha256: str) -> None:
    payload = {
        "task_id": task["task_id"],
        "input_sha256": _input_sha(task_root, task),
        "artifact_sha256": artifact_sha256,
    }
    path = _done_path(data, task["task_id"])
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def emit_event(
    data: DataDir,
    task_id: str,
    phase: str,
    exit_code: int,
    artifact_sha256: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """Append one event. Required fields are always present.

    Extra keys (source, cycle, detected, action, ...) are allowed and are
    used by the product scheduler. Human-direct start/tick do not pass extras,
    so those records stay at the original five fields.
    """
    rec = {
        "ts": utc_now_iso(),
        "task_id": task_id,
        "phase": phase,
        "exit_code": exit_code,
        "artifact_sha256": artifact_sha256,
    }
    for key, value in extra.items():
        if value is not None:
            rec[key] = value
    append_jsonl(data.events, rec)
    try:
        from studio.guards import rotate_events_if_needed

        rotate_events_if_needed(data)
    except Exception:
        # Rotation must never fail a tick; caps are best-effort around I/O races.
        pass
    return rec


def _event(
    data: DataDir,
    task_id: str,
    phase: str,
    exit_code: int,
    artifact_sha256: str = "",
) -> dict[str, Any]:
    return emit_event(data, task_id, phase, exit_code, artifact_sha256)


def tick(
    data: DataDir,
    state: PlaneState,
    task_root: Path,
    *,
    require_running: bool = True,
    task: dict[str, Any] | None = None,
) -> int:
    """Run one scheduler tick. Returns a process exit code.

    Emergency stop: no task execution, one rejected_stop event, exit 3.
    Idempotent success: no second artifact rewrite, one skipped event max? 
    Contract: no repeated *side effects*. A skipped_idempotent event is an
    observation record only (no artifact change) and is allowed once per tick
    call so the operator can see the decision; artifacts and done markers stay
    unchanged.
    """
    data.ensure()
    tasks = [task] if task is not None else load_tasks(task_root)

    if state.emergency_stop or data.stop_flag.is_file():
        state.emergency_stop = True
        state.scheduler_running = False
        state.last_tick_utc = utc_now_iso()
        save_state(data, state)
        for item in tasks:
            _event(data, item["task_id"], PHASE_REJECTED_STOP, EXIT_EMERGENCY_STOP)
        return EXIT_EMERGENCY_STOP

    if require_running and not state.scheduler_running:
        return EXIT_NOT_RUNNING

    if task is None and len(tasks) > 1:
        last_code = EXIT_OK
        for item in tasks:
            code = tick(data, state, task_root, require_running=require_running, task=item)
            if code != EXIT_OK:
                last_code = code
        return last_code

    task = tasks[0]
    task_id = task["task_id"]
    existing = _is_done(data, task, task_root)
    state.last_tick_utc = utc_now_iso()
    if existing is not None:
        # Idempotent: update last_tick_utc only. Do not rewrite artifacts,
        # done markers, or append another task event (no repeated side effects).
        save_state(data, state)
        return EXIT_OK

    _event(data, task_id, PHASE_STARTED, EXIT_OK)

    manager = get_backend(state.backends["manager"])
    worker = get_backend(state.backends["worker"])
    verifier_kind = state.backends["verifier"]

    planned = manager.run("manager", task, data.root, task_root)
    if not planned.ok:
        save_state(data, state)
        _event(data, task_id, PHASE_COMPLETED, planned.exit_code or EXIT_ERROR, planned.artifact_sha256)
        return planned.exit_code or EXIT_ERROR

    worked = worker.run("worker", task, data.root, task_root)
    if not worked.ok:
        save_state(data, state)
        _event(data, task_id, PHASE_COMPLETED, worked.exit_code or EXIT_ERROR, worked.artifact_sha256)
        return worked.exit_code or EXIT_ERROR

    # Independent verifier: a separate process when the configured kind is not
    # the no-op "null" backend (kept in-process for P8/P9/P10 compatibility).
    if verifier_kind == "null":
        verified = get_backend(verifier_kind).run("verifier", task, data.root, task_root)
        artifact_sha = worked.artifact_sha256 or verified.artifact_sha256
        if not verified.ok:
            save_state(data, state)
            _event(data, task_id, PHASE_COMPLETED, verified.exit_code or EXIT_ERROR, artifact_sha)
            return verified.exit_code or EXIT_ERROR
    else:
        from studio.verify import spawn_verify

        vcode, _vout, _verr, verdict = spawn_verify(task_root, data.root, task_id)
        artifact_sha = worked.artifact_sha256 or ((verdict or {}).get("artifact_sha256") or "")
        if vcode != EXIT_OK or not (verdict or {}).get("ok"):
            save_state(data, state)
            _event(data, task_id, PHASE_COMPLETED, vcode or EXIT_ERROR, artifact_sha)
            return vcode or EXIT_ERROR

    _write_done(data, task, task_root, artifact_sha)
    save_state(data, state)
    _event(data, task_id, PHASE_COMPLETED, EXIT_OK, artifact_sha)
    return EXIT_OK
