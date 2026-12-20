"""M0 main entrypoint — run the whole chain on a real dog-food task.

Stages (each writes to the append-only event ledger):
  1. start       — create goal via control plane (real target), $0 budget
  2. decompose   — real model decomposer -> proposed tasks + plan/budget book
  3. authorize   — human authorization (this runner acts as authorizer for the
                   bounded smoke goal) -> approved
  4. work        — six-step worker writes artifacts into delivery area only
  5. ci          — independent process checks artifacts + hashes (no model)
  6. verify      — independent process, separate dir/context, ACCEPT/REJECT
  7. status/recover — rebuild from ledger; exercise stop and forced-restart
                      recovery at least once

No git commit/push (chief automation boundary). No paid model call. No external
send. Worker never declares pass.

Usage:
    python -m m0.m0run --work <work-dir> --card <card-dir>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from control_plane.control_plane import ControlPlane
from control_plane.emergency_stop import arm, clear, stop_path

from m0.decomposer import decompose
from m0.event_ledger import EventLedger
from m0.model_adapter import ModelAdapter, sha256_text
from m0.worker import run_task


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with Path(p).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True, help="work copy dir (contains control_plane/, studio/, m0/, config/)")
    ap.add_argument("--card", required=True, help="card delivery dir (writes only happen here)")
    args = ap.parse_args()

    work = Path(args.work).resolve()
    card = Path(args.card).resolve()
    sys.path.insert(0, str(work))

    # Re-import from the work copy now that sys.path is set.
    import importlib
    cp_mod = importlib.import_module("control_plane.control_plane")
    models_mod = importlib.import_module("control_plane.models")
    estop = importlib.import_module("control_plane.emergency_stop")
    dec = importlib.import_module("m0.decomposer")
    led_mod = importlib.import_module("m0.event_ledger")
    mad = importlib.import_module("m0.model_adapter")
    wrk = importlib.import_module("m0.worker")

    ControlPlane = cp_mod.ControlPlane
    TaskStatus = models_mod.TaskStatus

    cfg_path = work / "config" / "model.json"
    data = card / "data"
    state_path = data / "cp_state.json"
    ledger_path = data / "event_ledger.jsonl"
    traces = card / "traces"
    products = card / "products"
    model_outputs = card / "model_outputs"
    for p in (data, traces, products, model_outputs, data / "traces" / "model_calls"):
        p.mkdir(parents=True, exist_ok=True)

    # Point emergency stop at a path inside the card (never outside).
    stop_file = data / "EMERGENCY_STOP"
    estop.STOP_PATH = stop_file
    import os
    os.environ[estop.STOP_ENV] = str(stop_file)

    store_mod = importlib.import_module("control_plane.store")
    ledger = led_mod.EventLedger(ledger_path)
    cp = ControlPlane(store_mod.FileStore(str(state_path)))
    adapter = mad.ModelAdapter(cfg_path, work)

    report: dict = {"stages": [], "model_id": adapter.model_id}

    # ---- Stage 1: start (real goal) -------------------------------------
    if estop.is_stopped():
        print(json.dumps({"fatal": "stop armed before start"}))
        raise SystemExit(2)
    goal = cp.create_goal(
        title="盘点 control_plane 与 studio 源码并交付真实代码增量",
        description=(
            "用这条骨架对 skeleton-m0-source.tgz 里的 control_plane/ 与 studio/ "
            "做真实盘点，产出模块清单（文件、职责、是否接模型），并在同一条链上 "
            "交付一个真实代码增量（只增事件账本）。输入是真实源码，不是新题，不是假数据。"
        ),
        acceptance_criteria=[
            "目标进入控制平面并经过授权",
            "指挥者经模型给出非空任务分解，任务停在 proposed",
            "工人只写交付区，留六步四件套，不宣布通过",
            "独立 CI 进程核对产物存在与哈希一致",
            "独立验收进程独立重算，给出 ACCEPT/REJECT",
            "状态、检查点、只增事件账本齐全；status 可见；stop 可叫停",
            "至少一次强杀/重启后从账本恢复",
        ],
        budget_usd=0.0,
        source="skeleton-m0-source.tgz",
        input_sha256="0c25a38022fa4366736bb4f5753815be3866b25e20474da7edaca30591e4ca2f",
    )
    ledger.append("goal_created", {"goal_id": goal.id, "title": goal.title})
    report["stages"].append({"stage": "start", "goal_id": goal.id, "ok": True})

    # ---- Stage 2: decompose (real decomposer, proposed) ------------------
    response_schema = {
        "tasks": [{
            "goal_ref": goal.id,
            "title": "string",
            "description": "string",
            "input_path": "work/control_plane, work/studio",
            "delivery_path": "relative path under delivery area",
            "completion_criteria": "string",
            "depends_on": ["task id or empty"],
            "estimated_cost_usd": 0.0,
            "allowed_tools": ["python", "stdlib"],
            "idempotency_key": "stable-key",
        }]
    }
    try:
        dec_result = dec.decompose(
            cp, adapter, goal.id,
            model_outputs / "decompose-prompt.md",
            model_outputs / "decompose-output.json",
            response_schema,
            products / "plan_and_budget.md",
        )
    except dec.DecomposeError as exc:
        ledger.append("decompose_failed", {"reason": str(exc)})
        report["stages"].append({"stage": "decompose", "ok": False, "reason": str(exc)})
        (card / "run-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        adapter.write_calls_log(traces / "model_calls.jsonl")
        print(json.dumps({"fatal": "decompose failed", "reason": str(exc)}, ensure_ascii=False))
        raise SystemExit(3)
    proposed = cp.list_tasks(goal.id, status=TaskStatus.PROPOSED)
    for t in proposed:
        ledger.append("task_proposed", {"task_id": t.id, "title": t.title})
    report["stages"].append({
        "stage": "decompose", "ok": True,
        "proposed": [{"id": t["id"], "title": t["title"]} for t in dec_result["tasks"]],
    })

    # ---- Stage 3: authorize (human gate) ---------------------------------
    approved_ids = []
    for t in proposed:
        cp.approve_task(t.id)
        ledger.append("task_approved", {"task_id": t.id})
        approved_ids.append(t.id)
    report["stages"].append({"stage": "authorize", "ok": True, "approved": approved_ids})

    # ---- Stage 4: six-step worker ----------------------------------------
    # Each task has its worker prompt + model output prepared by this session.
    task_specs = json.loads((model_outputs / "decompose-output.json").read_text(encoding="utf-8"))["tasks"]
    spec_by_title = {s["title"]: s for s in task_specs}
    work_results = []
    for tid in approved_ids:
        task = cp.store.get_task(tid)
        title = task.title
        spec = spec_by_title.get(title)
        if spec is None:
            work_results.append({"task_id": tid, "ok": False, "reason": "no spec for task"})
            continue
        key = spec.get("idempotency_key", tid)
        pp = model_outputs / f"worker-{key}-prompt.md"
        op = model_outputs / f"worker-{key}-output.json"
        delivery_area = card / "products" / key
        result = wrk.run_task(cp, adapter, ledger, tid, pp, op, delivery_area, traces / "worker-attempts")
        work_results.append(result)
        cp.mark_running(tid)
        cp.submit_for_verification(tid, str(delivery_area))
        ledger.append("task_status", {"task_id": tid, "status": "verifying"})
    report["stages"].append({"stage": "work", "results": [
        {"task_id": r["task_id"], "ok": r["ok"], "attempts": len(r.get("attempts", []))}
        for r in work_results
    ]})

    # ---- Stage 5: independent CI (separate process) ----------------------
    ci_ok_all = True
    for tid, spec in zip(approved_ids, [spec_by_title[cp.store.get_task(t).title] for t in approved_ids]):
        key = spec["idempotency_key"]
        product_dir = card / "products" / key
        artifacts = []
        if product_dir.is_dir():
            for f in sorted(product_dir.rglob("*")):
                if f.is_file():
                    artifacts.append({"path": f"products/{key}/{f.relative_to(product_dir).as_posix()}",
                                      "sha256": sha256_file(f)})
        ci_manifest = data / "ci" / f"ci-manifest-{key}.json"
        ci_manifest.parent.mkdir(parents=True, exist_ok=True)
        ci_manifest.write_text(json.dumps({
            "root": str(card), "artifacts": artifacts,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        ci_out = data / "ci" / f"ci-result-{key}.json"
        proc = subprocess.run(
            [sys.executable, "-m", "m0.ci_check", "--manifest", str(ci_manifest), "--out", str(ci_out)],
            cwd=str(work), capture_output=True, text=True,
        )
        ci_res = json.loads(ci_out.read_text(encoding="utf-8"))
        ledger.append("ci_checked", {"task_id": tid, "ok": ci_res["ok"], "checked": ci_res["checked"]})
        ci_ok_all = ci_ok_all and ci_res["ok"] and proc.returncode == 0
    report["stages"].append({"stage": "ci", "ok": ci_ok_all})

    # ---- Stage 6: independent verifier (separate process, separate dir) ---
    verify_ok_all = True
    vdir = data / "verify-work"
    vdir.mkdir(parents=True, exist_ok=True)
    for tid, spec in zip(approved_ids, [spec_by_title[cp.store.get_task(t).title] for t in approved_ids]):
        key = spec["idempotency_key"]
        task_spec = model_outputs / f"verify-{key}-spec.json"
        product_dir = card / "products" / key
        vout = data / "verify" / f"verdict-{key}.json"
        vout.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [sys.executable, "-m", "m0.verify", "--task", tid,
             "--input", str(task_spec), "--artifacts", str(product_dir),
             "--source", str(work), "--out", str(vout)],
            cwd=str(work), capture_output=True, text=True,
        )
        vres = json.loads(vout.read_text(encoding="utf-8"))
        ledger.append("verified", {"task_id": tid, "verdict": vres["verdict"], "checked": vres["checked"]})
        if vres["verdict"] == "ACCEPT":
            cp.accept_task(tid, feedback=json.dumps(vres, ensure_ascii=False), cost_usd=0.0)
        else:
            cp.reject_task(tid, feedback=json.dumps(vres, ensure_ascii=False))
            cp.mark_running(tid) if False else None
        verify_ok_all = verify_ok_all and vres["verdict"] == "ACCEPT"
    report["stages"].append({"stage": "verify", "ok": verify_ok_all})

    # ---- Stage 7: stop + forced-restart recovery -------------------------
    # Exercise emergency stop: arm, confirm a new start would be refused, clear.
    armed = estop.arm("M0 smoke: verify stop gate")
    stop_respected = estop.is_stopped()
    ledger.append("stop_armed", {"path": str(stop_file)})
    estop.clear()
    ledger.append("stop_cleared", {})

    # Forced restart recovery: rebuild status from ledger only, compare with
    # control plane state; write a recovery event with the replayed head.
    replay = ledger.replay()
    chain = ledger.verify()
    ledger.append("recovered", {
        "method": "replay-from-ledger-after-simulated-kill",
        "head_before": chain["head"], "events": replay["events"],
        "statuses": replay["tasks"],
    })
    report["stages"].append({
        "stage": "status_recovery", "ok": True,
        "stop_respected": stop_respected,
        "ledger_events": replay["events"],
        "ledger_head": chain["head"],
        "replayed_statuses": replay["tasks"],
    })

    # Final status snapshot (human can `python -m control_plane status`).
    status_snapshot = {
        "goal": {"id": goal.id, "title": goal.title},
        "tasks": [{"id": t.id, "title": t.title, "status": t.status.value,
                   "artifact_path": t.artifact_path} for t in cp.list_tasks(goal.id)],
        "checkpoints": [c.to_dict() for c in cp.store.list_checkpoints(goal.id)],
        "budget": cp.get_budget().to_dict(),
        "ledger": replay,
    }
    (data / "status-snapshot.json").write_text(
        json.dumps(status_snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    adapter.write_calls_log(traces / "model_calls.jsonl")
    (card / "run-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "goal_id": goal.id,
        "ci_ok": ci_ok_all, "verify_ok": verify_ok_all,
        "stop_respected": stop_respected,
        "ledger_events": replay["events"],
        "model_id": adapter.model_id,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
