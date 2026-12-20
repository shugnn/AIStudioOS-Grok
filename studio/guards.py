"""Long-run guards for the product scheduler (P16).

Three hard gates:
1. Resource cap — rotate events.jsonl and bound cycle logs; checkpoint
   stores only necessary fields.
2. Consecutive failure threshold — after N failed cycles the scheduler
   stops and writes status ``halted_after_consecutive_failures``.
3. QUOTA_GUARD — halt when the product-internal daily-wake or weekly
   usage counter exceeds the limit in ``config/guards.json``.

These limits are in-product. They are not the host bot's founder-set
A-class patrol cadence (18/day), not this card's operator instruction
「日唤醒 ≤8」, and not the host 85% usage guard.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from studio.state import DataDir, utc_now_iso

SHANGHAI = timezone(timedelta(hours=8))
_CYCLE_STEM = re.compile(r"^cycle-(\d{2,})$")

# Default policy. Operators override via config/guards.json and/or
# <data-dir>/guards.json (the latter wins on a key-by-key basis).
DEFAULT_GUARDS: dict[str, Any] = {
    "consecutive_failure_threshold": 3,
    "resource": {
        "events_max_bytes": 1_048_576,
        "events_rotated_retain": 4,
        "cycle_log_retain_cycles": 32,
        "cycle_log_max_file_bytes": 262_144,
    },
    "host_stall": {
        "min_gap_sec": 15.0,
        "factor": 2.0,
    },
    "quota_guard": {
        "daily_wake_limit": 32,
        "weekly_usage_units_limit": 10_000,
        "weekly_unit": "task_cycle",
        "threshold_source": (
            "config/guards.json (product-internal). "
            "daily_wake_limit counts studio-run starts on an Asia/Shanghai date. "
            "weekly_usage_units_limit counts task-cycles (one task in one cycle) "
            "in the ISO week of Asia/Shanghai. "
            "These are not the host Grok Bot A-class 18/day patrol, "
            "not the official-card operator budget 日唤醒 ≤8, "
            "and not the host 85% usage guard."
        ),
    },
}

CHECKPOINT_TASK_FIELDS = (
    "completed_cycles",
    "last_artifact_sha256",
    "last_exit_code",
    "status",
)
CHECKPOINT_ROOT_FIELDS = (
    "completed_cycles",
    "last_artifact_sha256",
    "last_completed_utc",
    "target_cycles",
    "run_id",
    "last_recovery_utc",
    "consecutive_failures",
    "tasks",
)


def shanghai_now() -> datetime:
    return datetime.now(SHANGHAI)


def shanghai_date_str(now: datetime | None = None) -> str:
    return (now or shanghai_now()).strftime("%Y-%m-%d")


def shanghai_iso_week_str(now: datetime | None = None) -> str:
    current = now or shanghai_now()
    iso = current.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    return raw if isinstance(raw, dict) else None


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in overlay.items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_guards(task_root: Path | None, data: DataDir | None = None) -> dict[str, Any]:
    """Load policy: defaults <- config/guards.json <- data-dir/guards.json."""
    policy = json.loads(json.dumps(DEFAULT_GUARDS))
    if task_root is not None:
        cfg = _read_json(Path(task_root) / "config" / "guards.json")
        if cfg:
            policy = _deep_merge(policy, cfg)
    if data is not None:
        overlay = _read_json(data.root / "guards.json")
        if overlay:
            policy = _deep_merge(policy, overlay)
    # Coerce types we rely on.
    try:
        policy["consecutive_failure_threshold"] = int(policy["consecutive_failure_threshold"])
    except (TypeError, ValueError, KeyError):
        policy["consecutive_failure_threshold"] = int(
            DEFAULT_GUARDS["consecutive_failure_threshold"]
        )
    if policy["consecutive_failure_threshold"] < 1:
        policy["consecutive_failure_threshold"] = 1
    hs = policy.get("host_stall") if isinstance(policy.get("host_stall"), dict) else {}
    try:
        min_gap = float(hs.get("min_gap_sec", 15.0))
    except (TypeError, ValueError):
        min_gap = 15.0
    try:
        factor = float(hs.get("factor", 2.0))
    except (TypeError, ValueError):
        factor = 2.0
    if min_gap < 0:
        min_gap = 0.0
    if factor < 1.0:
        factor = 1.0
    policy["host_stall"] = {"min_gap_sec": min_gap, "factor": factor}
    return policy


def persist_effective_guards(data: DataDir, policy: dict[str, Any]) -> None:
    data.root.mkdir(parents=True, exist_ok=True)
    path = data.root / "guards.effective.json"
    payload = {
        "ts_utc": utc_now_iso(),
        "policy": policy,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def necessary_checkpoint(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep only fields required to resume or inspect a run."""
    slim: dict[str, Any] = {}
    for key in CHECKPOINT_ROOT_FIELDS:
        if key in payload and key != "tasks":
            slim[key] = payload[key]
    tasks_in = payload.get("tasks") if isinstance(payload.get("tasks"), dict) else {}
    tasks_out: dict[str, Any] = {}
    for tid, slot in tasks_in.items():
        if not isinstance(slot, dict):
            continue
        tasks_out[str(tid)] = {k: slot.get(k) for k in CHECKPOINT_TASK_FIELDS}
    slim["tasks"] = tasks_out
    if "consecutive_failures" not in slim:
        slim["consecutive_failures"] = int(payload.get("consecutive_failures") or 0)
    return slim


def theoretical_cap_bytes(policy: dict[str, Any], *, n_tasks: int = 2) -> dict[str, Any]:
    """Upper bound on long-run log/state growth under the resource policy.

    Artifacts, receipts, verdicts and verifier logs are overwritten in
    place (O(1) in cycle count). The growing sets are rotated events
    segments and retained cycle logs, plus a small checkpoint/lock/state.
    """
    resource = policy.get("resource") or {}
    events_max = int(resource.get("events_max_bytes") or 0)
    retain = int(resource.get("events_rotated_retain") or 0)
    cycle_retain = int(resource.get("cycle_log_retain_cycles") or 0)
    file_cap = int(resource.get("cycle_log_max_file_bytes") or 0)
    # Active events.jsonl + retained rotated segments.
    events_cap = events_max * (1 + max(retain, 0))
    # Per cycle: 3 files (stdout/stderr/meta) for each task plus 3 aggregate.
    files_per_cycle = 3 * (max(int(n_tasks), 0) + 1)
    cycle_logs_cap = cycle_retain * files_per_cycle * file_cap
    # Small fixed records (checkpoint, lock, state, quota, summary, artifacts).
    fixed_allowance = 2 * 1024 * 1024
    total = events_cap + cycle_logs_cap + fixed_allowance
    return {
        "events_cap_bytes": events_cap,
        "cycle_logs_cap_bytes": cycle_logs_cap,
        "fixed_allowance_bytes": fixed_allowance,
        "n_tasks": n_tasks,
        "files_per_cycle": files_per_cycle,
        "theoretical_cap_bytes": total,
        "theoretical_cap_mib": round(total / (1024 * 1024), 3),
        "formula": (
            "events_max_bytes*(1+events_rotated_retain) + "
            "cycle_log_retain_cycles*(n_tasks+1)*3*cycle_log_max_file_bytes + "
            "2MiB_fixed"
        ),
    }


def _jsonl_lock():
    from studio.state import jsonl_io_lock

    return jsonl_io_lock()


def rotate_events_if_needed(data: DataDir, policy: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Rotate events.jsonl when it reaches the per-file cap. Returns a record if rotated."""
    if policy is None:
        policy = load_guards(None, data)
        cached = _read_json(data.root / "guards.effective.json")
        if cached and isinstance(cached.get("policy"), dict):
            policy = _deep_merge(policy, cached["policy"])
    resource = policy.get("resource") or {}
    max_bytes = int(resource.get("events_max_bytes") or 0)
    retain = int(resource.get("events_rotated_retain") or 0)
    if max_bytes <= 0:
        return None
    path = data.events
    with _jsonl_lock():
        try:
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            return None
        if size < max_bytes:
            return None
        # Shift events.jsonl.N -> N+1; drop beyond retain.
        if retain >= 0:
            # Shift first, then drop the segment past the retain window
            # (otherwise deleting .{retain+1} before the shift just comes back
            # as a rename of .{retain}).
            for index in range(retain, 0, -1):
                src = path.with_name(f"{path.name}.{index}")
                dst = path.with_name(f"{path.name}.{index + 1}")
                if src.is_file():
                    try:
                        src.replace(dst)
                    except OSError:
                        pass
            if retain >= 1:
                rotated = path.with_name(f"{path.name}.1")
                try:
                    path.replace(rotated)
                except OSError:
                    return None
            else:
                try:
                    path.unlink()
                except OSError:
                    return None
            overflow = path.with_name(f"{path.name}.{retain + 1}")
            if overflow.is_file():
                try:
                    overflow.unlink()
                except OSError:
                    pass
        path.write_text("", encoding="utf-8")
        return {
            "rotated": True,
            "previous_bytes": size,
            "max_bytes": max_bytes,
            "retain": retain,
            "ts_utc": utc_now_iso(),
        }


def apply_cycle_log_caps(data: DataDir, policy: dict[str, Any], *, latest_cycle: int) -> dict[str, Any]:
    """Delete cycle logs older than the retain window; truncate oversize files."""
    resource = policy.get("resource") or {}
    retain = int(resource.get("cycle_log_retain_cycles") or 0)
    file_cap = int(resource.get("cycle_log_max_file_bytes") or 0)
    deleted: list[str] = []
    truncated: list[str] = []
    log_root = data.cycle_logs
    if not log_root.is_dir():
        return {"deleted": deleted, "truncated": truncated}
    min_keep = 1 if latest_cycle <= 0 else max(1, latest_cycle - retain + 1) if retain > 0 else 1
    if retain <= 0:
        min_keep = latest_cycle + 1  # retain none of the historical set except we still keep current? 
        # retain 0 means "do not keep historical cycle files"; we still keep the latest cycle.
        min_keep = max(latest_cycle, 1)
    for dirpath, _dirnames, filenames in os.walk(log_root):
        for name in filenames:
            fp = Path(dirpath) / name
            stem = fp.name.split(".")[0]  # cycle-01
            match = _CYCLE_STEM.match(stem)
            if match:
                cycle_no = int(match.group(1))
                if retain > 0 and cycle_no < min_keep:
                    try:
                        fp.unlink()
                        deleted.append(str(fp.relative_to(data.root)))
                    except OSError:
                        pass
                    continue
            if file_cap > 0 and fp.suffix.lower() in {".txt"}:
                try:
                    size = fp.stat().st_size
                except OSError:
                    continue
                if size > file_cap:
                    try:
                        raw = fp.read_bytes()[: max(0, file_cap - 32)]
                        marker = b"\n[truncated by resource cap]\n"
                        fp.write_bytes(raw + marker)
                        truncated.append(str(fp.relative_to(data.root)))
                    except OSError:
                        pass
    return {"deleted": deleted, "truncated": truncated, "min_keep_cycle": min_keep if retain > 0 else latest_cycle}


def apply_resource_caps(
    data: DataDir,
    policy: dict[str, Any],
    *,
    latest_cycle: int = 0,
) -> dict[str, Any]:
    rotated = rotate_events_if_needed(data, policy)
    logs = apply_cycle_log_caps(data, policy, latest_cycle=latest_cycle)
    return {"events_rotation": rotated, "cycle_logs": logs}


def load_quota_counters(data: DataDir) -> dict[str, Any]:
    raw = _read_json(data.root / "quota_counters.json") or {}
    return {
        "daily": raw.get("daily") if isinstance(raw.get("daily"), dict) else {},
        "weekly": raw.get("weekly") if isinstance(raw.get("weekly"), dict) else {},
        "updated_utc": raw.get("updated_utc"),
        "updated_asia_shanghai": raw.get("updated_asia_shanghai"),
    }


def save_quota_counters(data: DataDir, counters: dict[str, Any]) -> None:
    from studio.state import shanghai_now_iso

    counters = dict(counters)
    counters["updated_utc"] = utc_now_iso()
    counters["updated_asia_shanghai"] = shanghai_now_iso()
    path = data.root / "quota_counters.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(counters, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def quota_snapshot(data: DataDir, policy: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    qg = policy.get("quota_guard") or {}
    counters = load_quota_counters(data)
    day = shanghai_date_str(now)
    week = shanghai_iso_week_str(now)
    daily_used = int((counters.get("daily") or {}).get(day) or 0)
    weekly_used = int((counters.get("weekly") or {}).get(week) or 0)
    daily_limit = int(qg.get("daily_wake_limit") or 0)
    weekly_limit = int(qg.get("weekly_usage_units_limit") or 0)
    return {
        "day_asia_shanghai": day,
        "iso_week_asia_shanghai": week,
        "daily_wakes": daily_used,
        "daily_wake_limit": daily_limit,
        "weekly_usage_units": weekly_used,
        "weekly_usage_units_limit": weekly_limit,
        "weekly_unit": qg.get("weekly_unit") or "task_cycle",
        "threshold_source": qg.get("threshold_source") or DEFAULT_GUARDS["quota_guard"]["threshold_source"],
        "daily_over": bool(daily_limit and daily_used >= daily_limit),
        "weekly_over": bool(weekly_limit and weekly_used >= weekly_limit),
    }


def check_quota(
    data: DataDir,
    policy: dict[str, Any],
    now: datetime | None = None,
    *,
    include_daily: bool = True,
    include_weekly: bool = True,
) -> dict[str, Any] | None:
    """Return a halt record if over limit, else None. Does not increment.

    Mid-run checks should pass include_daily=False: the current wake was
    already accepted (and counted) at start, so the daily counter being
    equal to the limit must not abort the run that was just allowed.
    """
    snap = quota_snapshot(data, policy, now=now)
    daily_over = bool(include_daily and snap["daily_over"])
    weekly_over = bool(include_weekly and snap["weekly_over"])
    if daily_over or weekly_over:
        reason = []
        if daily_over:
            reason.append(
                f"daily_wakes {snap['daily_wakes']} >= daily_wake_limit {snap['daily_wake_limit']}"
            )
        if weekly_over:
            reason.append(
                f"weekly_usage_units {snap['weekly_usage_units']} >= "
                f"weekly_usage_units_limit {snap['weekly_usage_units_limit']}"
            )
        return {
            "status": "halted_quota_guard",
            "reason": "; ".join(reason),
            "quota": snap,
            "recovery": (
                "Inspect `studio status` (quota + last_run.status). "
                "Either wait until the next Asia/Shanghai date (daily) or ISO week "
                "(weekly), or have an operator reset the relevant key in "
                "quota_counters.json after reviewing the run, then start a new "
                "`studio run`. This is an in-product halt; it does not change "
                "the host bot patrol cadence or the 85% host usage guard."
            ),
        }
    return None


def increment_daily_wake(data: DataDir, policy: dict[str, Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    counters = load_quota_counters(data)
    day = shanghai_date_str(now)
    daily = dict(counters.get("daily") or {})
    daily[day] = int(daily.get(day) or 0) + 1
    # Keep a short history (14 days) so the file cannot grow without bound.
    if len(daily) > 14:
        for key in sorted(daily)[:-14]:
            daily.pop(key, None)
    counters["daily"] = daily
    save_quota_counters(data, counters)
    return quota_snapshot(data, policy or load_guards(None, data), now=now)


def increment_weekly_units(
    data: DataDir,
    units: int,
    policy: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if units <= 0:
        return quota_snapshot(data, policy or load_guards(None, data), now=now)
    counters = load_quota_counters(data)
    week = shanghai_iso_week_str(now)
    weekly = dict(counters.get("weekly") or {})
    weekly[week] = int(weekly.get(week) or 0) + int(units)
    if len(weekly) > 8:
        for key in sorted(weekly)[:-8]:
            weekly.pop(key, None)
    counters["weekly"] = weekly
    save_quota_counters(data, counters)
    return quota_snapshot(data, policy or load_guards(None, data), now=now)


def sample_memory() -> dict[str, Any]:
    """resource / /proc sample of the current process (raw fields preserved)."""
    out: dict[str, Any] = {"pid": os.getpid()}
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        out["resource_getrusage"] = {
            "ru_maxrss": usage.ru_maxrss,
            "ru_utime": usage.ru_utime,
            "ru_stime": usage.ru_stime,
            "ru_minflt": usage.ru_minflt,
            "ru_majflt": usage.ru_majflt,
            "ru_inblock": usage.ru_inblock,
            "ru_oublock": usage.ru_oublock,
            "ru_nvcsw": usage.ru_nvcsw,
            "ru_nivcsw": usage.ru_nivcsw,
        }
        # On Linux ru_maxrss is kilobytes.
        out["ru_maxrss_unit_note"] = "Linux: kilobytes; platform-dependent"
    except (ImportError, OSError) as exc:
        out["resource_error"] = str(exc)
    status_path = Path("/proc/self/status")
    if status_path.is_file():
        keep = ("Name", "State", "Pid", "VmPeak", "VmSize", "VmRSS", "VmHWM", "Threads")
        fields: dict[str, str] = {}
        raw_lines = []
        for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if any(line.startswith(k) for k in keep):
                raw_lines.append(line)
                key, _, rest = line.partition(":")
                fields[key] = rest.strip()
        out["proc_status_raw"] = "\n".join(raw_lines)
        out["proc_status"] = fields
    return out
