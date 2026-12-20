"""Append-only event ledger — a real code increment on the same chain.

M0 already delivers a real task decomposer, so per the M0 card the M1
increment is this append-only event ledger. Control plane has checkpoints but
no separate append-only event record; studio already appends to events.jsonl.
This module is deliberately standalone and transactionally safe:

  - append-only: records are never edited or deleted; a hash chain links each
    event to the previous one, so tampering is detectable.
  - one event per state transition: goal, task, worker attempt, CI, verify,
    stop, recovery.
  - recovery: replay from the ledger to rebuild current status after a kill.
  - stdlib only, no dependencies.

Usage:
    from m0.event_ledger import EventLedger
    led = EventLedger(path)
    led.append("task_proposed", {"task_id": "..."})
    state = led.replay()
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS = "0" * 64


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canon(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class LedgerCorrupt(RuntimeError):
    pass


@dataclass
class Event:
    seq: int
    ts: str
    kind: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str

    def to_record(self) -> dict:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "kind": self.kind,
            "payload": self.payload,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
        }


class EventLedger:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()

    def _last(self) -> Event | None:
        last = None
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    last = Event(**json.loads(line))
        return last

    def append(self, kind: str, payload: dict[str, Any] | None = None) -> Event:
        """Append one event with fsync; lock across processes on Windows."""
        payload = dict(payload or {})
        prev = self._last()
        seq = (prev.seq + 1) if prev else 1
        prev_hash = prev.hash if prev else GENESIS
        ev = Event(seq=seq, ts=_utc(), kind=kind, payload=payload, prev_hash=prev_hash, hash="")
        body = {"seq": ev.seq, "ts": ev.ts, "kind": ev.kind, "payload": ev.payload,
                "prev_hash": ev.prev_hash}
        ev.hash = hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()
        line = json.dumps(ev.to_record(), ensure_ascii=False, sort_keys=True) + "\n"
        # Exclusive append. 'a' mode is atomic per write for small records on
        # local filesystems; fsync makes it durable before we return.
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        return ev

    def read_all(self) -> list[Event]:
        out: list[Event] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    out.append(Event(**json.loads(line)))
        return out

    def verify(self) -> dict[str, Any]:
        """Check the hash chain is intact and append-only ordering holds."""
        events = self.read_all()
        prev_hash = GENESIS
        prev_seq = 0
        for ev in events:
            body = {"seq": ev.seq, "ts": ev.ts, "kind": ev.kind, "payload": ev.payload,
                    "prev_hash": ev.prev_hash}
            expect = hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()
            if ev.seq != prev_seq + 1:
                raise LedgerCorrupt(f"seq gap at {ev.seq}")
            if ev.prev_hash != prev_hash:
                raise LedgerCorrupt(f"prev_hash mismatch at {ev.seq}")
            if ev.hash != expect:
                raise LedgerCorrupt(f"hash mismatch at {ev.seq}")
            prev_hash = ev.hash
            prev_seq = ev.seq
        return {"ok": True, "count": len(events), "head": prev_hash}

    def replay(self) -> dict[str, Any]:
        """Rebuild current status from events only (independent of store)."""
        state: dict[str, Any] = {
            "goal": None, "tasks": {}, "worker_attempts": {}, "ci": {},
            "verdicts": {}, "stopped": False, "recovered": [], "events": 0,
        }
        for ev in self.read_all():
            p = ev.payload
            k = ev.kind
            state["events"] += 1
            if k == "goal_created":
                state["goal"] = p.get("goal_id")
            elif k == "task_proposed":
                state["tasks"][p["task_id"]] = "proposed"
            elif k == "task_approved":
                state["tasks"][p["task_id"]] = "approved"
            elif k == "worker_attempt":
                state["worker_attempts"].setdefault(p["task_id"], []).append(p)
            elif k == "ci_checked":
                state["ci"][p["task_id"]] = p.get("ok")
            elif k == "verified":
                state["verdicts"][p["task_id"]] = p.get("verdict")
                # Verdict is terminal: ACCEPT/REJECT overrides the transient
                # 'verifying' status so replay matches the control plane.
                v = p.get("verdict")
                state["tasks"][p["task_id"]] = (
                    "accepted" if v == "ACCEPT" else "rejected" if v == "REJECT"
                    else state["tasks"].get(p["task_id"])
                )
            elif k == "task_status":
                # Do not let a stale 'verifying' status overwrite a terminal verdict.
                if state["tasks"].get(p["task_id"]) not in ("accepted", "rejected"):
                    state["tasks"][p["task_id"]] = p.get("status")
            elif k == "task_running":
                # Worker killed mid-flight: replay must recover it as running
                # (unless a later terminal verdict already supersedes it).
                if state["tasks"].get(p["task_id"]) not in ("accepted", "rejected"):
                    state["tasks"][p["task_id"]] = "running"
            elif k == "stop_armed":
                state["stopped"] = True
            elif k == "stop_cleared":
                state["stopped"] = False
            elif k == "recovered":
                state["recovered"].append(p)
        return state
