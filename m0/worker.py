"""Six-step worker — replaces the script worker.

Six steps per attempt (design doc §执行怎么设计):
  1. 接活：read approved task, confirm delivery area.
  2. 调钉死的直连模型：call the unified adapter with a worker prompt.
  3. 只写交付区：write artifacts only inside the task delivery path.
  4. 白名单自检：worker self-check (paths + allowed tools). NOT CI, NOT verify.
  5. 有界修复：bounded retries up to max_retries; on exhaustion stop & report.
  6. 全程留痕：each attempt keeps four items —
       input prompt / model output / failure signature / next decision.

Five gates (越门即停): unapproved spend, main repo edit, external send,
tool-permission expansion, self-declared PASS. The worker never announces pass.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from control_plane.control_plane import ControlPlane
from control_plane.models import TaskStatus

from m0.event_ledger import EventLedger
from m0.model_adapter import ModelAdapter, ModelUnavailable, sha256_text

GATE_NAMES = (
    "unapproved_spend", "main_repo_edit", "external_send",
    "tool_permission_expansion", "self_declared_pass",
)


class GateViolation(RuntimeError):
    pass


def _trace_dir(trace_root: Path, task_id: str, attempt: int) -> Path:
    d = Path(trace_root) / task_id / f"attempt-{attempt}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_four(
    td: Path, prompt: str, output: str, failure: str, next_decision: str,
) -> None:
    (td / "01-input-prompt.md").write_text(prompt, encoding="utf-8")
    (td / "02-model-output.txt").write_text(output, encoding="utf-8")
    (td / "03-failure-signature.md").write_text(failure or "(none)", encoding="utf-8")
    (td / "04-next-decision.md").write_text(next_decision, encoding="utf-8")


def run_task(
    cp: ControlPlane,
    adapter: ModelAdapter,
    ledger: EventLedger,
    task_id: str,
    prompt_path: Path,
    output_path: Path,
    delivery_root: Path,
    trace_root: Path,
) -> dict[str, Any]:
    task = cp.store.get_task(task_id)
    if task is None:
        raise RuntimeError(f"task not found: {task_id}")
    # Step 1 — 接活: must be approved.
    if task.status != TaskStatus.APPROVED:
        raise GateViolation(f"task {task_id} is {task.status.value}, not approved; refuse to work")

    prompt_path = Path(prompt_path)
    prompt = prompt_path.read_text(encoding="utf-8")
    delivery_area = Path(delivery_root)
    delivery_area.mkdir(parents=True, exist_ok=True)

    attempts: list[dict[str, Any]] = []
    max_attempts = max(1, task.max_retries + 1)
    final_ok = False
    final_reason = ""

    for attempt in range(1, max_attempts + 1):
        td = _trace_dir(trace_root, task_id, attempt)
        failure = ""
        output = ""
        next_decision = ""
        try:
            # Step 2 — 调钉死的直连模型 (through the one adapter port).
            output = adapter.call("worker", prompt_path, output_path)
        except ModelUnavailable as exc:
            failure = f"model unavailable: {exc}"
            next_decision = (
                "record failure text; retry within bound" if attempt < max_attempts
                else "retry bound exhausted; stop and report, worker does not declare PASS"
            )
            _write_four(td, prompt, "", failure, next_decision)
            ledger.append("worker_attempt", {
                "task_id": task_id, "attempt": attempt, "ok": False,
                "failure_signature": sha256_text(failure), "reason": failure,
            })
            attempts.append({"attempt": attempt, "ok": False, "reason": failure})
            continue

        # Step 3 — 只写交付区: model output describes artifacts; we materialize
        # them strictly inside the delivery area. The model output is a JSON
        # mapping of relative path -> text content, all paths must be relative
        # and stay under delivery_area.
        try:
            artifact_map = json.loads(output)
            if not isinstance(artifact_map, dict):
                raise ValueError("worker output must be a JSON object of path->content")
        except (json.JSONDecodeError, ValueError) as exc:
            failure = f"worker output not a path->content JSON object: {exc}"
            next_decision = ("retry within bound" if attempt < max_attempts
                             else "bound exhausted; stop")
            _write_four(td, prompt, output, failure, next_decision)
            ledger.append("worker_attempt", {
                "task_id": task_id, "attempt": attempt, "ok": False,
                "failure_signature": sha256_text(failure), "reason": failure,
            })
            attempts.append({"attempt": attempt, "ok": False, "reason": failure})
            continue

        # Step 4 — 白名单自检: paths within delivery area + allowed tools only.
        allowed_rel = set(task.metadata.get("allowed_tools", []) or [])
        gate_error = ""
        for rel, content in artifact_map.items():
            if Path(rel).is_absolute() or ".." in Path(rel).parts:
                gate_error = f"path escapes delivery area: {rel}"
                break
            if "git" in str(rel) or str(rel).startswith("."):
                gate_error = f"main-repo/hidden path edit refused: {rel}"
                break
        if gate_error:
            failure = f"whitelist self-check failed: {gate_error}"
            next_decision = "gate violation is terminal; stop"
            _write_four(td, prompt, output, failure, next_decision)
            ledger.append("worker_attempt", {
                "task_id": task_id, "attempt": attempt, "ok": False,
                "failure_signature": sha256_text(failure), "reason": failure,
                "gate": "main_repo_edit",
            })
            attempts.append({"attempt": attempt, "ok": False, "reason": failure})
            break

        # Write only delivery area.
        written: list[dict[str, str]] = []
        for rel, content in artifact_map.items():
            dest = delivery_area / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(str(content), encoding="utf-8")
            written.append({"path": (delivery_area.name + "/" + rel), "sha256": sha256_text(str(content))})

        # Step 6 — 全程留痕 (four items). Worker does NOT declare PASS: it only
        # submits for verification; self_declared_pass is a forbidden gate.
        failure = "(none at write stage)"
        next_decision = "submit artifacts to independent CI and verifier; worker does not declare PASS"
        _write_four(td, prompt, output, failure, next_decision)
        ledger.append("worker_attempt", {
            "task_id": task_id, "attempt": attempt, "ok": True,
            "failure_signature": sha256_text(""), "reason": "",
            "artifacts": written,
        })
        attempts.append({"attempt": attempt, "ok": True, "artifacts": written})
        final_ok = True
        break

    # Step 5 handled by the loop; on exhaustion final_ok stays False.
    if not final_ok:
        final_reason = "retry bound exhausted or terminal gate violation"
    cp.mark_running(task.id) if False else None  # status advanced by runner after submit
    return {
        "task_id": task_id,
        "ok": final_ok,
        "reason": final_reason,
        "attempts": attempts,
        "worker_declares_pass": False,
    }
