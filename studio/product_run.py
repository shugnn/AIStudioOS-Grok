"""Product-owned scheduler: N cycles, checkpoints, abnormal-end recovery.

P11 hardenings (necessary for the P0 evidence pack, not a parallel scheduler):
- OS mutex + living-pid mutual exclusion (second instance rejected, EXIT_LOCKED)
- --resume keeps the checkpoint so a repeated wake of the same cycle is idempotent
- bounded retries (MAX_RETRIES) then FAILED and stop
- per-cycle stdout/stderr/meta written by the product scheduler itself

P12: the mutex is platform-conditional (POSIX fcntl, Windows msvcrt). fcntl is
never a hard import. --no-lock is an explicit downgrade with a warning.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from studio.clock import advance as advance_wall, reset as reset_wall, wall_time
from studio.constants import (
    EXIT_EMERGENCY_STOP,
    EXIT_ERROR,
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_USAGE,
    MAX_ATTEMPTS,
    MAX_RETRIES,
    PHASE_CYCLE_COMPLETED,
    PHASE_CYCLE_STARTED,
    PHASE_FAILED,
    PHASE_HALTED,
    PHASE_HOST_STALL,
    PHASE_LOCK_REJECTED,
    PHASE_RECOVERED,
    PHASE_RETRY,
    PHASE_SKIPPED_IDEMPOTENT,
    SOURCE_PRODUCT_SCHEDULER,
)
from studio.host_stall import (
    alert_line,
    is_host_stall,
    stall_excess_sec,
    stall_threshold,
    summarize_stalls,
)
from studio.guards import (
    apply_resource_caps,
    check_quota,
    increment_daily_wake,
    increment_weekly_units,
    load_guards,
    necessary_checkpoint,
    persist_effective_guards,
    quota_snapshot,
    sample_memory,
)
from studio.lock import LOCK_BACKEND, MutexUnavailable, open_run_mutex, pid_is_alive
from studio.scheduler import emit_event, tick
from studio.state import DataDir, PlaneState, load_state, save_state, shanghai_now_iso, utc_now_iso
from studio.taskload import load_tasks


_PRINT_LOCK = threading.Lock()
_CKPT_LOCK = threading.Lock()
_SAFE_TASK_DIR = re.compile(r"[^A-Za-z0-9._-]+")


def _print(*args: Any, **kwargs: Any) -> None:
    with _PRINT_LOCK:
        print(*args, **kwargs)


def safe_task_dirname(task_id: str) -> str:
    name = _SAFE_TASK_DIR.sub("_", task_id).strip("._") or "task"
    return name


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    return raw if isinstance(raw, dict) else None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Atomic-ish JSON write that is safe on Windows.

    Path.replace() / os.replace() on Windows raises PermissionError (WinError 5)
    if another process has the destination open for reading (the replay waiter
    or a second studio instance calling load_lock). Retry, then fall back to an
    in-place write so a reader cannot crash the holder.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    last_error: OSError | None = None
    for attempt in range(25):
        try:
            tmp.replace(path)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.02 * (attempt + 1))
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror == 5 or exc.errno in {13, 11}:
                last_error = exc
                time.sleep(0.02 * (attempt + 1))
                continue
            raise
    try:
        path.write_text(text, encoding="utf-8")
    except OSError:
        if last_error is not None:
            raise last_error
        raise
    try:
        tmp.unlink()
    except OSError:
        pass


def load_checkpoint(data: DataDir) -> dict[str, Any]:
    raw = _read_json(data.run_checkpoint) or {}
    cycles = raw.get("completed_cycles") or []
    if not isinstance(cycles, list):
        cycles = []
    completed = [int(c) for c in cycles]
    tasks = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
    return {
        "completed_cycles": completed,
        "last_artifact_sha256": raw.get("last_artifact_sha256", ""),
        "last_completed_utc": raw.get("last_completed_utc"),
        "target_cycles": raw.get("target_cycles"),
        "run_id": raw.get("run_id"),
        "last_recovery_utc": raw.get("last_recovery_utc"),
        "tasks": tasks,
    }


def load_lock(data: DataDir) -> dict[str, Any] | None:
    return _read_json(data.run_lock)


def write_lock(data: DataDir, payload: dict[str, Any]) -> None:
    _write_json_atomic(data.run_lock, payload)


def write_checkpoint(data: DataDir, payload: dict[str, Any]) -> None:
    _write_json_atomic(data.run_checkpoint, necessary_checkpoint(payload))


def scheduler_view(data: DataDir) -> dict[str, Any]:
    """Optional status.product_scheduler object (P9 contract extension)."""
    lock = load_lock(data)
    ckpt = load_checkpoint(data)
    completed = ckpt.get("completed_cycles") or []
    run_status = None
    if lock:
        status = lock.get("status")
        pid = lock.get("pid")
        if status == "running" and not pid_is_alive(int(pid or 0)):
            run_status = "abnormal_previous_end"
        else:
            run_status = status
    view = {
        "run_status": run_status,
        "last_completed_cycle": max(completed) if completed else 0,
        "completed_cycles": completed,
        "target_cycles": (lock or {}).get("target_cycles") or ckpt.get("target_cycles"),
        "last_recovery_utc": ckpt.get("last_recovery_utc"),
        "consecutive_failures": int(ckpt.get("consecutive_failures") or 0),
    }
    if (data.root / "quota_counters.json").is_file():
        try:
            view["quota"] = quota_snapshot(data, load_guards(None, data))
        except Exception:
            view["quota"] = None
    return view


def detect_abnormal_end(data: DataDir) -> dict[str, Any] | None:
    lock = load_lock(data)
    if not lock:
        return None
    if lock.get("status") != "running":
        return None
    pid = int(lock.get("pid") or 0)
    if pid == os.getpid():
        return None
    if pid_is_alive(pid):
        return None
    ckpt = load_checkpoint(data)
    completed = ckpt.get("completed_cycles") or []
    return {
        "detected": "abnormal_previous_end",
        "action": "resume_from_checkpoint",
        "dead_pid": pid,
        "last_completed_cycle": max(completed) if completed else 0,
        "lock_started_utc": lock.get("started_utc"),
    }


def living_holder(data: DataDir) -> dict[str, Any] | None:
    """Return the lock payload if a different living process holds the run lock."""
    lock = load_lock(data)
    if not lock:
        return None
    if lock.get("status") != "running":
        return None
    pid = int(lock.get("pid") or 0)
    if pid == os.getpid():
        return None
    if not pid_is_alive(pid):
        return None
    return lock


def _write_cycle_files(
    data: DataDir,
    cycle: int,
    *,
    stdout_text: str,
    stderr_text: str,
    exit_code: int,
    task_id: str,
    artifact_sha256: str,
    command: str,
    skipped: bool = False,
    attempt: int | None = None,
    subdir: str | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> None:
    log_dir = data.cycle_logs
    if subdir:
        log_dir = data.cycle_logs / subdir
    log_dir.mkdir(parents=True, exist_ok=True)
    stem = f"cycle-{cycle:02d}"
    (log_dir / f"{stem}.stdout.txt").write_text(stdout_text, encoding="utf-8")
    (log_dir / f"{stem}.stderr.txt").write_text(stderr_text, encoding="utf-8")
    meta = {
        "trigger_source": SOURCE_PRODUCT_SCHEDULER,
        "cycle": cycle,
        "human_intervention_count": 0,
        "task_id": task_id,
        "exit_code": exit_code,
        "artifact_sha256": artifact_sha256,
        "command": command,
        "ts_utc": utc_now_iso(),
        "ts_asia_shanghai": shanghai_now_iso(),
        "skipped": skipped,
        "attempt": attempt,
    }
    if extra_meta:
        meta.update(extra_meta)
    (log_dir / f"{stem}.meta.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _artifact_sha(data: DataDir, task_id: str) -> str:
    art = data.artifacts / f"{task_id}.json"
    if art.is_file():
        return hashlib.sha256(art.read_bytes()).hexdigest()
    return ""


def _task_ckpt(ckpt: dict[str, Any], task_id: str) -> dict[str, Any]:
    tasks = ckpt.setdefault("tasks", {})
    slot = tasks.get(task_id) or {
        "completed_cycles": [],
        "last_artifact_sha256": "",
        "last_exit_code": None,
        "status": "pending",
    }
    if not isinstance(slot.get("completed_cycles"), list):
        slot["completed_cycles"] = []
    tasks[task_id] = slot
    return slot


def _migrate_checkpoint(ckpt: dict[str, Any], task_ids: list[str]) -> dict[str, Any]:
    """Fill per-task slots from a legacy checkpoint that only has completed_cycles."""
    if "tasks" not in ckpt or not isinstance(ckpt.get("tasks"), dict):
        ckpt["tasks"] = {}
    legacy = [int(c) for c in (ckpt.get("completed_cycles") or [])]
    has_per_task = any(
        ((ckpt["tasks"].get(tid) or {}).get("completed_cycles") or []) for tid in task_ids
    )
    if legacy and not has_per_task:
        for tid in task_ids:
            slot = _task_ckpt(ckpt, tid)
            slot["completed_cycles"] = list(legacy)
            slot["last_artifact_sha256"] = ckpt.get("last_artifact_sha256") or ""
            slot["status"] = "ok"
    for task_id in task_ids:
        _task_ckpt(ckpt, task_id)
    return ckpt


def _all_tasks_completed_cycle(ckpt: dict[str, Any], task_ids: list[str], cycle: int) -> bool:
    for task_id in task_ids:
        slot = (ckpt.get("tasks") or {}).get(task_id) or {}
        if cycle not in [int(c) for c in (slot.get("completed_cycles") or [])]:
            return False
    return bool(task_ids)


def _count_events(data: DataDir) -> int:
    path = data.events
    if not path.is_file():
        return 0
    n = 0
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    n += 1
    except OSError:
        return n
    return n


def _write_run_summary(
    data: DataDir,
    *,
    tasks: list[dict[str, Any]],
    results: dict[str, dict[str, Any]],
    exit_code: int,
    jobs: int,
    cycles: int,
    command: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rows = []
    any_fail = False
    any_ok = False
    for task in tasks:
        task_id = task["task_id"]
        row = results.get(task_id) or {
            "task_id": task_id,
            "status": "not_run",
            "exit_code": None,
            "artifact_sha256": "",
        }
        status = row.get("status")
        if status == "ok":
            any_ok = True
        elif status == "FAILED":
            any_fail = True
        rows.append(
            {
                "task_id": task_id,
                "source": task.get("_source"),
                "status": status,
                "exit_code": row.get("exit_code"),
                "artifact_sha256": row.get("artifact_sha256") or "",
            }
        )
    if any_fail and any_ok:
        overall = "partial_failure"
    elif any_fail:
        overall = "failed"
    elif any_ok and exit_code == EXIT_OK:
        overall = "ok"
    else:
        overall = "failed" if exit_code != EXIT_OK else "ok"
    # Never report full success when a task failed.
    if any_fail:
        overall = "partial_failure" if any_ok else "failed"
        if exit_code == EXIT_OK:
            exit_code = EXIT_ERROR
    payload = {
        "status": overall,
        "exit_code": exit_code,
        "jobs": jobs,
        "target_cycles": cycles,
        "command": command,
        "ts_utc": utc_now_iso(),
        "ts_asia_shanghai": shanghai_now_iso(),
        "tasks": rows,
        "note": (
            "partial_failure means at least one task failed and at least one succeeded; "
            "exit_code is nonzero. This is not a full success."
            if overall == "partial_failure"
            else None
        ),
    }
    if payload["note"] is None:
        payload.pop("note")
    if extra:
        payload.update(extra)
    data.ensure()
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    data.run_summary.write_text(text, encoding="utf-8")
    return payload



# ---------------------------------------------------------------------------
# P25: run-segment ledger (whole-run wall clock across kill -9 / --resume)
#
# Every OS process that executes ``studio run`` is one *segment*. The summary
# fields ``wall_sec`` / ``active_sec`` have always been per segment (they are
# computed from the process start). The ledger persists each segment start the
# moment it begins, so a SIGKILLed segment still leaves its start behind, and
# the final summary can report the calendar span from the very first start to
# this exit (``total_wall_sec``) next to the segment span (``segment_wall_sec``).
# ---------------------------------------------------------------------------

SEGMENTS_SCHEMA = 1


def _parse_run_id_epoch(run_id: Any) -> float | None:
    """run_id is a second-resolution UTC stamp written at a fresh run start."""
    if not isinstance(run_id, str):
        return None
    try:
        from datetime import datetime, timezone

        return datetime.strptime(run_id, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def load_segments(data: DataDir) -> list[dict[str, Any]]:
    raw = _read_json(data.run_segments) or {}
    segs = raw.get("segments")
    if not isinstance(segs, list):
        return []
    return [s for s in segs if isinstance(s, dict) and isinstance(s.get("started_epoch"), (int, float))]


def _write_segments(data: DataDir, segments: list[dict[str, Any]]) -> None:
    _write_json_atomic(
        data.run_segments,
        {
            "schema": SEGMENTS_SCHEMA,
            "note": "one entry per studio-run process; started_epoch is written at process start",
            "segments": segments,
        },
    )


def begin_segment(
    data: DataDir,
    *,
    continuing: bool,
    run_id: Any,
    started_epoch: float,
) -> tuple[list[dict[str, Any]], str]:
    """Record the start of this process segment; return (ledger, basis).

    ``continuing`` is True for --resume or an auto-recovered abnormal end. A fresh
    run discards the previous ledger. basis is one of: ``ledger`` (first segment
    or an intact ledger), ``run_id_fallback`` (continuing but no ledger, e.g. a
    data dir created before P25: the first start is reconstructed from the
    checkpoint run_id, second resolution).
    """
    segments: list[dict[str, Any]] = load_segments(data) if continuing else []
    basis = "ledger"
    if continuing and not segments:
        first = _parse_run_id_epoch(run_id)
        if first is not None and first <= started_epoch:
            segments = [
                {
                    "index": 1,
                    "started_epoch": first,
                    "started_utc": _epoch_utc(first),
                    "ended_epoch": None,
                    "status": "reconstructed_from_run_id",
                }
            ]
            basis = "run_id_fallback"
    for seg in segments:
        if seg.get("ended_epoch") is None and seg.get("status") not in ("reconstructed_from_run_id",):
            seg["status"] = "interrupted"
    segments.append(
        {
            "index": len(segments) + 1,
            "started_epoch": started_epoch,
            "started_utc": _epoch_utc(started_epoch),
            "ended_epoch": None,
            "pid": os.getpid(),
            "status": "running",
        }
    )
    _write_segments(data, segments)
    return segments, basis


def _epoch_utc(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def finish_segment(
    data: DataDir,
    segments: list[dict[str, Any]],
    *,
    ended_epoch: float,
    basis: str,
) -> dict[str, Any]:
    """Close this process's segment and return the wall-clock summary fields."""
    cur = segments[-1]
    cur["ended_epoch"] = ended_epoch
    cur["ended_utc"] = _epoch_utc(ended_epoch)
    cur["wall_sec"] = round(ended_epoch - float(cur["started_epoch"]), 6)
    cur["status"] = "completed"
    try:
        _write_segments(data, segments)
    except OSError:
        pass
    first_start = float(segments[0]["started_epoch"])
    return {
        "total_wall_sec": round(ended_epoch - first_start, 6),
        "segment_wall_sec": cur["wall_sec"],
        "segment_index": cur["index"],
        "segment_count": len(segments),
        "total_wall_basis": basis if len(segments) > 1 or basis != "ledger" else "single_segment",
        "first_started_utc": segments[0].get("started_utc"),
        "wall_sec_semantics": "segment (this process only); use total_wall_sec for start-to-exit across --resume",
        "segments": [
            {
                "index": s.get("index"),
                "status": s.get("status"),
                "started_utc": s.get("started_utc"),
                "ended_utc": s.get("ended_utc"),
                "wall_sec": s.get("wall_sec"),
            }
            for s in segments
        ],
    }


def _run_one_task_cycle(
    data: DataDir,
    task_root: Path,
    task: dict[str, Any],
    *,
    cycle: int,
    command: str,
    ckpt: dict[str, Any],
    resume_or_recover: bool,
) -> dict[str, Any]:
    """Run one cycle for one task, with bounded retries. Isolation: exceptions stay here."""
    task_id = task["task_id"]
    slot = _task_ckpt(ckpt, task_id)
    completed = [int(c) for c in (slot.get("completed_cycles") or [])]
    if cycle in completed:
        art_sha = _artifact_sha(data, task_id) or slot.get("last_artifact_sha256", "")
        line = (
            f"cycle={cycle} trigger_source={SOURCE_PRODUCT_SCHEDULER} "
            "skipped_idempotent=true human_intervention_count=0 "
            f"task_id={task_id} artifact_sha256={art_sha}\n"
        )
        _print(line, end="")
        _write_cycle_files(
            data,
            cycle,
            stdout_text=line,
            stderr_text="",
            exit_code=EXIT_OK,
            task_id=task_id,
            artifact_sha256=art_sha,
            command=command,
            skipped=True,
            subdir=safe_task_dirname(task_id),
        )
        emit_event(
            data,
            task_id,
            PHASE_SKIPPED_IDEMPOTENT,
            EXIT_OK,
            art_sha,
            source=SOURCE_PRODUCT_SCHEDULER,
            cycle=cycle,
        )
        return {
            "task_id": task_id,
            "status": "ok",
            "exit_code": EXIT_OK,
            "artifact_sha256": art_sha,
            "skipped": True,
        }

    emit_event(
        data,
        task_id,
        PHASE_CYCLE_STARTED,
        EXIT_OK,
        slot.get("last_artifact_sha256", ""),
        source=SOURCE_PRODUCT_SCHEDULER,
        cycle=cycle,
    )

    code = EXIT_ERROR
    attempts_used = 0
    cycle_out: list[str] = []
    cycle_err: list[str] = []
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            attempts_used = attempt
            state = load_state(data)
            code = tick(data, state, task_root, require_running=True, task=task)
            art_sha = _artifact_sha(data, task_id)
            line = (
                f"cycle={cycle} attempt={attempt}/{MAX_ATTEMPTS} "
                f"max_retries={MAX_RETRIES} trigger_source={SOURCE_PRODUCT_SCHEDULER} "
                f"human_intervention_count=0 task_id={task_id} exit_code={code} "
                f"artifact_sha256={art_sha} ts_asia_shanghai={shanghai_now_iso()}\n"
            )
            cycle_out.append(line)
            _print(line, end="")
            if code == EXIT_OK:
                break
            if attempt < MAX_ATTEMPTS:
                retry_line = (
                    f"retry: cycle={cycle} attempt={attempt} failed exit_code={code}; "
                    f"will retry ({attempt}/{MAX_RETRIES} retries used, cap={MAX_RETRIES}) "
                    f"task_id={task_id}\n"
                )
                cycle_err.append(retry_line)
                _print(retry_line, end="", file=sys.stderr)
                emit_event(
                    data,
                    task_id,
                    PHASE_RETRY,
                    code,
                    art_sha,
                    source=SOURCE_PRODUCT_SCHEDULER,
                    cycle=cycle,
                    attempt=attempt,
                    max_retries=MAX_RETRIES,
                )
            else:
                fail_line = (
                    f"FAILED: cycle={cycle} attempts={attempts_used} "
                    f"max_retries={MAX_RETRIES} exhausted; marking FAILED "
                    f"task_id={task_id} (other tasks still run in this cycle)\n"
                )
                cycle_err.append(fail_line)
                _print(fail_line, end="", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — isolate one task so siblings can finish
        code = EXIT_ERROR
        fail_line = f"FAILED: cycle={cycle} task_id={task_id} isolated exception: {exc}\n"
        cycle_err.append(fail_line)
        _print(fail_line, end="", file=sys.stderr)

    art_sha = _artifact_sha(data, task_id)
    _write_cycle_files(
        data,
        cycle,
        stdout_text="".join(cycle_out),
        stderr_text="".join(cycle_err),
        exit_code=code,
        task_id=task_id,
        artifact_sha256=art_sha,
        command=command,
        attempt=attempts_used,
        subdir=safe_task_dirname(task_id),
    )
    emit_event(
        data,
        task_id,
        PHASE_CYCLE_COMPLETED,
        code,
        art_sha,
        source=SOURCE_PRODUCT_SCHEDULER,
        cycle=cycle,
        attempts=attempts_used,
        max_retries=MAX_RETRIES,
    )

    if code != EXIT_OK:
        failed_payload = {
            "task_id": task_id,
            "status": "FAILED",
            "cycle": cycle,
            "attempts": attempts_used,
            "max_retries": MAX_RETRIES,
            "max_attempts": MAX_ATTEMPTS,
            "last_exit_code": code,
            "ts_utc": utc_now_iso(),
            "ts_asia_shanghai": shanghai_now_iso(),
            "note": "retries exhausted for this task; siblings in this cycle still run",
        }
        fail_path = data.failed / f"{task_id}.json"
        fail_path.write_text(json.dumps(failed_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        emit_event(
            data,
            task_id,
            PHASE_FAILED,
            code,
            art_sha,
            source=SOURCE_PRODUCT_SCHEDULER,
            cycle=cycle,
            attempts=attempts_used,
            max_retries=MAX_RETRIES,
            status="FAILED",
        )
        with _CKPT_LOCK:
            slot = _task_ckpt(ckpt, task_id)
            slot["last_exit_code"] = code
            slot["status"] = "FAILED"
            slot["last_artifact_sha256"] = art_sha
        return {
            "task_id": task_id,
            "status": "FAILED",
            "exit_code": code,
            "artifact_sha256": art_sha,
            "skipped": False,
            "attempts": attempts_used,
        }

    with _CKPT_LOCK:
        slot = _task_ckpt(ckpt, task_id)
        done = [int(c) for c in (slot.get("completed_cycles") or [])]
        if cycle not in done:
            done.append(cycle)
        slot["completed_cycles"] = done
        slot["last_artifact_sha256"] = art_sha
        slot["last_exit_code"] = EXIT_OK
        slot["status"] = "ok"
        # Keep a legacy rollup for tools that still read completed_cycles.
        union = sorted(
            {
                int(c)
                for other in (ckpt.get("tasks") or {}).values()
                for c in (other.get("completed_cycles") or [])
            }
        )
        ckpt["completed_cycles"] = union
        ckpt["last_artifact_sha256"] = art_sha
        ckpt["last_completed_utc"] = utc_now_iso()
        write_checkpoint(data, ckpt)
    return {
        "task_id": task_id,
        "status": "ok",
        "exit_code": EXIT_OK,
        "artifact_sha256": art_sha,
        "skipped": False,
        "attempts": attempts_used,
    }


def run_cycles(
    data: DataDir,
    state: PlaneState,
    task_root: Path,
    *,
    cycles: int,
    interval: float,
    resume: bool = False,
    allow_no_lock: bool = False,
    jobs: int = 1,
    simulate_stall: float = 0.0,
) -> int:
    if cycles < 1:
        _print("run: --cycles must be >= 1", file=sys.stderr)
        return EXIT_USAGE
    if interval < 0:
        _print("run: --interval must be >= 0", file=sys.stderr)
        return EXIT_USAGE
    if jobs < 1:
        _print("run: --jobs must be >= 1", file=sys.stderr)
        return EXIT_USAGE
    if simulate_stall is None:
        simulate_stall = 0.0
    if simulate_stall < 0:
        _print("run: --simulate-stall must be >= 0", file=sys.stderr)
        return EXIT_USAGE
    if simulate_stall == 0:
        env_raw = os.environ.get("STUDIO_SIMULATE_STALL_SEC", "").strip()
        if env_raw:
            try:
                simulate_stall = float(env_raw)
            except ValueError:
                _print("run: STUDIO_SIMULATE_STALL_SEC must be a number >= 0", file=sys.stderr)
                return EXIT_USAGE
            if simulate_stall < 0:
                _print("run: STUDIO_SIMULATE_STALL_SEC must be >= 0", file=sys.stderr)
                return EXIT_USAGE
    reset_wall()

    data.ensure()
    try:
        tasks = load_tasks(task_root)
    except Exception as exc:
        _print(f"run: failed to load tasks: {exc}", file=sys.stderr)
        return EXIT_ERROR
    task_ids = [t["task_id"] for t in tasks]
    command = (
        f"studio run --cycles {cycles} --interval {interval} --jobs {jobs}"
        + (" --resume" if resume else "")
        + (f" --simulate-stall {simulate_stall}" if simulate_stall else "")
    )
    policy = load_guards(task_root, data)
    persist_effective_guards(data, policy)
    halt_info: dict[str, Any] | None = None

    if state.emergency_stop or data.stop_flag.is_file():
        _print("emergency stop is active; authorize resume first", file=sys.stderr)
        return EXIT_EMERGENCY_STOP

    holder = living_holder(data)
    try:
        flock = open_run_mutex(data.scheduler_flock, allow_no_lock=allow_no_lock)
    except MutexUnavailable as exc:
        _print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    if flock is None or holder is not None:
        reason_lock = load_lock(data) or holder or {}
        reason = {
            "rejected": "scheduler already running",
            "reason": "lock_held",
            "holder_pid": reason_lock.get("pid"),
            "holder_started_utc": reason_lock.get("started_utc"),
            "holder_status": reason_lock.get("status"),
        }
        msg = (
            "rejected: scheduler already running "
            f"reason=lock_held holder_pid={reason['holder_pid']} "
            f"holder_started_utc={reason['holder_started_utc']}"
        )
        _print(msg)
        _print(msg, file=sys.stderr)
        emit_event(
            data,
            task_ids[0],
            PHASE_LOCK_REJECTED,
            EXIT_LOCKED,
            source=SOURCE_PRODUCT_SCHEDULER,
            reason="lock_held",
            holder_pid=reason["holder_pid"],
            loaded_task_ids=task_ids,
        )
        if flock is not None:
            flock.release()
        return EXIT_LOCKED

    recovery = detect_abnormal_end(data)
    ckpt = _migrate_checkpoint(load_checkpoint(data), task_ids)
    if not (recovery or resume):
        ckpt = {
            "completed_cycles": [],
            "last_artifact_sha256": ckpt.get("last_artifact_sha256", ""),
            "last_completed_utc": None,
            "target_cycles": cycles,
            "run_id": utc_now_iso(),
            "tasks": {
                tid: {
                    "completed_cycles": [],
                    "last_artifact_sha256": "",
                    "last_exit_code": None,
                    "status": "pending",
                }
                for tid in task_ids
            },
            "consecutive_failures": 0,
        }
        write_checkpoint(data, ckpt)

    if recovery:
        rec = emit_event(
            data,
            task_ids[0],
            PHASE_RECOVERED,
            EXIT_OK,
            ckpt.get("last_artifact_sha256", ""),
            source=SOURCE_PRODUCT_SCHEDULER,
            cycle=recovery["last_completed_cycle"],
            detected=recovery["detected"],
            action=recovery["action"],
            loaded_task_ids=task_ids,
        )
        ckpt["last_recovery_utc"] = rec["ts"]
        write_checkpoint(data, ckpt)
        msg = (
            f"recovery: detected={recovery['detected']} "
            f"action={recovery['action']} "
            f"last_completed_cycle={recovery['last_completed_cycle']} "
            f"dead_pid={recovery['dead_pid']}"
        )
        _print(msg)
        _print(msg, file=sys.stderr)

    quota_hit = check_quota(data, policy)
    if quota_hit:
        halt_info = quota_hit
        flock.release()
        summary = _write_run_summary(
            data,
            tasks=tasks,
            results={
                tid: {"task_id": tid, "status": "not_run", "exit_code": None, "artifact_sha256": ""}
                for tid in task_ids
            },
            exit_code=EXIT_ERROR,
            jobs=jobs,
            cycles=cycles,
            command=command,
            extra={
                "status": "halted_quota_guard",
                "halt_reason": quota_hit["reason"],
                "quota": quota_hit["quota"],
                "recovery": quota_hit["recovery"],
                "guards": {
                    "consecutive_failure_threshold": int(policy["consecutive_failure_threshold"]),
                    "quota_guard": policy.get("quota_guard"),
                    "resource": policy.get("resource"),
                },
            },
        )
        emit_event(
            data,
            task_ids[0],
            PHASE_HALTED,
            EXIT_ERROR,
            source=SOURCE_PRODUCT_SCHEDULER,
            reason=quota_hit["reason"],
            status="halted_quota_guard",
            loaded_task_ids=task_ids,
        )
        msg = f"HALTED: halted_quota_guard {quota_hit['reason']}"
        _print(msg)
        _print(msg, file=sys.stderr)
        _print(
            "run-summary: "
            f"status={summary['status']} exit_code={summary['exit_code']} "
            f"tasks={len(tasks)} jobs={jobs}"
        )
        return EXIT_ERROR

    increment_daily_wake(data, policy)

    state.scheduler_running = True
    save_state(data, state)

    lock = {
        "status": "running",
        "pid": os.getpid(),
        "started_utc": utc_now_iso(),
        "target_cycles": cycles,
        "interval_sec": interval,
        "current_cycle": 0,
        "resume": bool(resume),
        "lock_backend": LOCK_BACKEND if not allow_no_lock else "no-lock",
        "allow_no_lock": bool(allow_no_lock),
        "jobs": jobs,
        "loaded_task_ids": task_ids,
    }
    write_lock(data, lock)

    last_code = EXIT_OK
    last_results: dict[str, dict[str, Any]] = {
        tid: {"task_id": tid, "status": "pending", "exit_code": None, "artifact_sha256": ""}
        for tid in task_ids
    }
    run_started_wall = wall_time()
    segment_ledger, segment_basis = begin_segment(
        data,
        continuing=bool(recovery or resume),
        run_id=ckpt.get("run_id"),
        started_epoch=run_started_wall,
    )
    last_cycle_end_wall: float | None = None
    stall_records: list[dict[str, Any]] = []
    stall_alerts: list[str] = []
    simulated_applied = False
    try:
        for cycle in range(1, cycles + 1):
            state = load_state(data)
            if state.emergency_stop or data.stop_flag.is_file():
                _print("emergency stop during run; remaining cycles not started", file=sys.stderr)
                last_code = EXIT_EMERGENCY_STOP
                break

            mid_quota = check_quota(data, policy, include_daily=False)
            if mid_quota:
                last_code = EXIT_ERROR
                halt_info = mid_quota
                _print(f"HALTED: halted_quota_guard {mid_quota['reason']}", file=sys.stderr)
                emit_event(
                    data,
                    task_ids[0],
                    PHASE_HALTED,
                    EXIT_ERROR,
                    source=SOURCE_PRODUCT_SCHEDULER,
                    reason=mid_quota["reason"],
                    status="halted_quota_guard",
                    cycle=cycle,
                    loaded_task_ids=task_ids,
                )
                break

            now_wall = wall_time()
            if last_cycle_end_wall is not None:
                gap_sec = now_wall - last_cycle_end_wall
                expected_sec = float(interval)
                if is_host_stall(gap_sec, expected_sec, policy):
                    excess = stall_excess_sec(gap_sec, expected_sec)
                    threshold = stall_threshold(expected_sec, policy)
                    rec = {
                        "cycle": cycle,
                        "gap_sec": round(gap_sec, 6),
                        "expected_sec": expected_sec,
                        "excess_sec": round(excess, 6),
                        "threshold_sec": round(threshold, 6),
                    }
                    emit_event(
                        data,
                        task_ids[0],
                        PHASE_HOST_STALL,
                        EXIT_OK,
                        source=SOURCE_PRODUCT_SCHEDULER,
                        cycle=cycle,
                        gap_sec=rec["gap_sec"],
                        expected_sec=expected_sec,
                        excess_sec=rec["excess_sec"],
                        threshold_sec=rec["threshold_sec"],
                        loaded_task_ids=task_ids,
                    )
                    line = alert_line(rec)
                    stall_records.append(rec)
                    stall_alerts.append(line)
                    _print(line, file=sys.stderr)
                    _print(line)

            lock["current_cycle"] = cycle
            lock["heartbeat_utc"] = utc_now_iso()
            write_lock(data, lock)

            cycle_t0 = time.monotonic()
            ev_before = _count_events(data)
            mem_before = sample_memory()

            use_threads = jobs > 1 and len(tasks) > 1
            cycle_results: dict[str, dict[str, Any]] = {}
            if use_threads:
                workers = min(jobs, len(tasks))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = {
                        pool.submit(
                            _run_one_task_cycle,
                            data,
                            task_root,
                            task,
                            cycle=cycle,
                            command=command,
                            ckpt=ckpt,
                            resume_or_recover=bool(recovery or resume),
                        ): task["task_id"]
                        for task in tasks
                    }
                    for fut in as_completed(futs):
                        tid = futs[fut]
                        try:
                            cycle_results[tid] = fut.result()
                        except Exception as exc:  # noqa: BLE001 — keep siblings
                            _print(
                                f"FAILED: cycle={cycle} task_id={tid} isolated future: {exc}",
                                file=sys.stderr,
                            )
                            cycle_results[tid] = {
                                "task_id": tid,
                                "status": "FAILED",
                                "exit_code": EXIT_ERROR,
                                "artifact_sha256": _artifact_sha(data, tid),
                            }
            else:
                for task in tasks:
                    cycle_results[task["task_id"]] = _run_one_task_cycle(
                        data,
                        task_root,
                        task,
                        cycle=cycle,
                        command=command,
                        ckpt=ckpt,
                        resume_or_recover=bool(recovery or resume),
                    )

            last_results.update(cycle_results)
            # Aggregate cycle log at the historical path (P11 replay).
            agg_exit = EXIT_OK
            shas = {}
            for tid, row in cycle_results.items():
                shas[tid] = row.get("artifact_sha256") or ""
                if row.get("status") != "ok":
                    agg_exit = int(row.get("exit_code") or EXIT_ERROR)
            _write_cycle_files(
                data,
                cycle,
                stdout_text="",
                stderr_text="",
                exit_code=agg_exit,
                task_id=task_ids[0],
                artifact_sha256=shas.get(task_ids[0], ""),
                command=command,
                skipped=_all_tasks_completed_cycle(ckpt, task_ids, cycle)
                and all(r.get("skipped") for r in cycle_results.values()),
                extra_meta={
                    "loaded_task_ids": task_ids,
                    "task_artifact_sha256": shas,
                    "task_exit_codes": {
                        tid: row.get("exit_code") for tid, row in cycle_results.items()
                    },
                    "jobs": jobs,
                    "concurrent": use_threads,
                    "duration_sec": round(time.monotonic() - cycle_t0, 6),
                    "event_count_before": ev_before,
                    "event_count_after": _count_events(data),
                    "memory_sample": mem_before,
                    "memory_sample_after": sample_memory(),
                },
            )

            failed_now = [tid for tid, row in cycle_results.items() if row.get("status") != "ok"]
            attempted = [tid for tid, row in cycle_results.items() if not row.get("skipped")]
            increment_weekly_units(data, len(attempted), policy)
            if failed_now:
                last_code = EXIT_ERROR
                ckpt["consecutive_failures"] = int(ckpt.get("consecutive_failures") or 0) + 1
            else:
                ckpt["consecutive_failures"] = 0
            ckpt["target_cycles"] = cycles
            write_checkpoint(data, ckpt)
            apply_resource_caps(data, policy, latest_cycle=cycle)

            threshold = int(policy["consecutive_failure_threshold"])
            consec = int(ckpt.get("consecutive_failures") or 0)
            if failed_now and consec >= threshold:
                # Stop further cycles. N=1 restores classic E3.3.
                halt_info = {
                    "status": "halted_after_consecutive_failures",
                    "consecutive_failures": consec,
                    "consecutive_failure_threshold": threshold,
                    "failed_tasks": failed_now,
                    "halted_after_cycle": cycle,
                    "recovery": (
                        "Inspect run-summary.json and failed/*.json. Fix the failing "
                        "task (or remove inject_fail), then start `studio run --resume` "
                        "or a new run. The scheduler does not silently continue past "
                        "N consecutive failed cycles."
                    ),
                }
                emit_event(
                    data,
                    task_ids[0],
                    PHASE_HALTED,
                    EXIT_ERROR,
                    source=SOURCE_PRODUCT_SCHEDULER,
                    cycle=cycle,
                    status="halted_after_consecutive_failures",
                    consecutive_failures=consec,
                    consecutive_failure_threshold=threshold,
                    loaded_task_ids=task_ids,
                )
                msg = (
                    f"HALTED: halted_after_consecutive_failures "
                    f"consecutive_failures={consec} threshold={threshold} "
                    f"failed_tasks={failed_now} cycle={cycle}"
                )
                _print(msg)
                _print(msg, file=sys.stderr)
                break

            last_cycle_end_wall = wall_time()
            # P23: skipped (already completed) cycles must not be re-waited.
            # Sleeping the full --interval for skipped_idempotent cycles would
            # redo wall-clock work and make repeated kill -9 / --resume
            # impractical on a long run. Uninterrupted cycles still sleep.
            skipped_cycle = bool(cycle_results) and all(
                r.get("skipped") for r in cycle_results.values()
            )
            if cycle < cycles and interval > 0 and not skipped_cycle:
                time.sleep(interval)
            if cycle < cycles and simulate_stall and not simulated_applied:
                # Logical gap only: do not sleep this duration, do not hang the host.
                advance_wall(simulate_stall)
                simulated_applied = True
    finally:
        try:
            completed_ok = last_code == EXIT_OK and all(
                (last_results.get(tid) or {}).get("status") == "ok" for tid in task_ids
            )
            if completed_ok:
                if data.run_lock.is_file():
                    data.run_lock.unlink()
            else:
                lock = load_lock(data) or lock
                if last_code == EXIT_EMERGENCY_STOP:
                    lock["status"] = "stopped"
                    write_lock(data, lock)
                if last_code not in (EXIT_OK, EXIT_EMERGENCY_STOP, EXIT_LOCKED):
                    if halt_info and halt_info.get("status"):
                        lock["status"] = halt_info["status"]
                    else:
                        lock["status"] = "failed"
                    write_lock(data, lock)

            state = load_state(data)
            if last_code != EXIT_EMERGENCY_STOP:
                state.scheduler_running = False
                save_state(data, state)
        finally:
            flock.release()

    run_ended_wall = wall_time()
    wall_sec = round(run_ended_wall - run_started_wall, 6)
    stall_summary = summarize_stalls(stall_records)
    active_sec = round(max(0.0, wall_sec - stall_summary["total_sec"]), 6)
    summary_extra: dict[str, Any] = {
        "guards": {
            "consecutive_failure_threshold": int(policy["consecutive_failure_threshold"]),
            "quota_guard": policy.get("quota_guard"),
            "resource": policy.get("resource"),
            "host_stall": policy.get("host_stall"),
        },
        "quota": quota_snapshot(data, policy),
        "wall_sec": wall_sec,
        "active_sec": active_sec,
        "host_stalls": stall_summary,
    }
    # P25: whole-run calendar wall (first start -> this exit) next to the segment
    # wall. Old fields above stay unchanged: wall_sec/active_sec are per segment.
    summary_extra.update(
        finish_segment(data, segment_ledger, ended_epoch=run_ended_wall, basis=segment_basis)
    )
    if stall_alerts:
        summary_extra["host_stall_alerts"] = stall_alerts
    if halt_info:
        summary_extra["status"] = halt_info.get("status") or summary_extra.get("status")
        if halt_info.get("reason"):
            summary_extra["halt_reason"] = halt_info["reason"]
        if halt_info.get("recovery"):
            summary_extra["recovery"] = halt_info["recovery"]
        if "consecutive_failures" in halt_info:
            summary_extra["consecutive_failures"] = halt_info["consecutive_failures"]
            summary_extra["consecutive_failure_threshold"] = halt_info[
                "consecutive_failure_threshold"
            ]
            summary_extra["failed_tasks"] = halt_info.get("failed_tasks")
            summary_extra["halted_after_cycle"] = halt_info.get("halted_after_cycle")
        if halt_info.get("quota"):
            summary_extra["quota"] = halt_info["quota"]
    summary = _write_run_summary(
        data,
        tasks=tasks,
        results=last_results,
        exit_code=last_code,
        jobs=jobs,
        cycles=cycles,
        command=command,
        extra=summary_extra,
    )
    _print(
        "run-summary: "
        f"status={summary['status']} exit_code={summary['exit_code']} "
        f"tasks={len(tasks)} jobs={jobs} "
        f"wall_sec={summary.get('wall_sec')} active_sec={summary.get('active_sec')} "
        f"total_wall_sec={summary.get('total_wall_sec')} segment_wall_sec={summary.get('segment_wall_sec')} "
        f"host_stalls={summary.get('host_stalls')}"
    )
    if summary["status"] != "ok" and last_code == EXIT_OK:
        last_code = EXIT_ERROR
    return last_code
