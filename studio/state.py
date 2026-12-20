"""Persistent control-plane state, including the emergency-stop flag."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TZ_SHANGHAI = timezone(timedelta(hours=8))

# In-process locks: OS flock is process-wide and does not serialize threads.
_STATE_IO_LOCK = threading.Lock()
_JSONL_LOCK = threading.Lock()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def shanghai_now_iso() -> str:
    """Host timestamp in UTC+08 (Asia/Shanghai), with explicit offset."""
    return datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%dT%H:%M:%S+08:00")


@dataclass
class PlaneState:
    scheduler_running: bool = False
    last_tick_utc: str | None = None
    emergency_stop: bool = False
    backends: dict[str, str] = field(
        default_factory=lambda: {"manager": "script", "worker": "script", "verifier": "null"}
    )

    def to_status(self) -> dict[str, Any]:
        return {
            "scheduler_running": bool(self.scheduler_running),
            "last_tick_utc": self.last_tick_utc,
            "emergency_stop": bool(self.emergency_stop),
            "backends": {
                "manager": self.backends["manager"],
                "worker": self.backends["worker"],
                "verifier": self.backends["verifier"],
            },
        }


class DataDir:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.state_file = self.root / "state.json"
        self.stop_flag = self.root / "emergency.stop"
        self.events = self.root / "events.jsonl"
        self.audit = self.root / "audit.jsonl"
        self.artifacts = self.root / "artifacts"
        self.done = self.root / "done"
        self.plan = self.root / "plan"
        self.run_lock = self.root / "run.lock.json"
        self.run_checkpoint = self.root / "run-checkpoint.json"
        self.scheduler_flock = self.root / "scheduler.flock"
        self.receipts = self.root / "receipts"
        self.verdicts = self.root / "verdicts"
        self.failed = self.root / "failed"
        self.cycle_logs = self.root / "cycle_logs"
        self.verifier_logs = self.root / "verifier_logs"
        self.run_summary = self.root / "run-summary.json"
        self.run_segments = self.root / "run-segments.json"  # registration-only (P25)

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.done.mkdir(parents=True, exist_ok=True)
        self.plan.mkdir(parents=True, exist_ok=True)
        self.receipts.mkdir(parents=True, exist_ok=True)
        self.verdicts.mkdir(parents=True, exist_ok=True)
        self.failed.mkdir(parents=True, exist_ok=True)
        self.cycle_logs.mkdir(parents=True, exist_ok=True)
        self.verifier_logs.mkdir(parents=True, exist_ok=True)


def load_state(data: DataDir) -> PlaneState:
    data.ensure()
    with _STATE_IO_LOCK:
        return _load_state_unlocked(data)


def _load_state_unlocked(data: DataDir) -> PlaneState:
    if data.state_file.is_file():
        raw = json.loads(data.state_file.read_text(encoding="utf-8"))
        backends = raw.get("backends") or {}
        state = PlaneState(
            scheduler_running=bool(raw.get("scheduler_running", False)),
            last_tick_utc=raw.get("last_tick_utc"),
            emergency_stop=bool(raw.get("emergency_stop", False)),
            backends={
                "manager": backends.get("manager", "script"),
                "worker": backends.get("worker", "script"),
                "verifier": backends.get("verifier", "null"),
            },
        )
    else:
        state = PlaneState()
    # Flag file is authoritative for emergency stop (crash-safe).
    if data.stop_flag.is_file():
        state.emergency_stop = True
        state.scheduler_running = False
    return state


def save_state(data: DataDir, state: PlaneState) -> None:
    data.ensure()
    with _STATE_IO_LOCK:
        _save_state_unlocked(data, state)


def _save_state_unlocked(data: DataDir, state: PlaneState) -> None:
    tmp = data.state_file.with_suffix(".json.tmp")
    payload = {
        "scheduler_running": state.scheduler_running,
        "last_tick_utc": state.last_tick_utc,
        "emergency_stop": state.emergency_stop,
        "backends": dict(state.backends),
    }
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(data.state_file)
    if state.emergency_stop:
        data.stop_flag.write_text("emergency_stop=true\n", encoding="utf-8")
    elif data.stop_flag.exists():
        data.stop_flag.unlink()


def jsonl_io_lock():
    """Shared lock for events.jsonl append and rotation."""
    return _JSONL_LOCK


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=False)
    with _JSONL_LOCK:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
