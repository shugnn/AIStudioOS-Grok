"""Forced-kill / restart recovery drill (separate from the main run).

Spawn a child that appends a 'task_running' event then sleeps (simulating a
worker killed mid-flight). Parent kills it, then recovers final state purely
from the append-only ledger via replay(). Writes evidence to a JSON file.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

CHILD = r'''
import sys, time, json
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from m0.event_ledger import EventLedger
led = EventLedger(sys.argv[2])
led.append("task_running", {"task_id": "drill-task", "stage": "worker-midflight", "pid": __import__("os").getpid()})
sys.stdout.write("READY\n"); sys.stdout.flush()
time.sleep(30)
'''

def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--ledger", required=True)
    ap.add_argument("--child-ledger", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    child_code = Path(args.work) / "m0" / "_kill_child.py"
    child_code.write_text(CHILD, encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(child_code), str(args.work), str(args.child_ledger)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    line = proc.stdout.readline().strip()
    pid = proc.pid
    proc.kill()
    proc.wait()

    # Recover from the child's ledger only (simulating restart with no memory).
    sys.path.insert(0, args.work)
    from m0.event_ledger import EventLedger
    led = EventLedger(args.child_ledger)
    replay = led.replay()
    chain = led.verify()
    evidence = {
        "drill": "forced-kill then restart recovery",
        "child_pid": pid,
        "child_signal": "SIGKILL (subprocess.kill)",
        "child_ready_line": line,
        "child_events": [json.loads(l)["kind"] for l in open(args.child_ledger, encoding="utf-8") if l.strip()],
        "recovered_from_ledger_only": True,
        "replay_tasks": replay["tasks"],
        "chain_ok": chain["ok"],
        "chain_head": chain["head"],
        "note": "控制平面进程被强杀后，不依赖内存，仅从只增事件账本回放恢复任务状态。",
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"chain_ok": chain["ok"], "recovered": replay["tasks"]}, ensure_ascii=False))
    child_code.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
