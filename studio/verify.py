"""Independent verifier process.

This module is the Verifier entrypoint. It must not open worker receipts,
events.jsonl, or done markers as the basis of the verdict. The verdict is
computed only from the task input fixture and the worker artifact (the work
product), by recomputing fixture stats and comparing them to artifact.stats.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from studio.backends import _fixture_stats, _sha256_file
from studio.constants import EXIT_ERROR, EXIT_OK, EXIT_USAGE
from studio.state import shanghai_now_iso, utc_now_iso
from studio.taskload import load_tasks, task_by_id

ENTRYPOINT = "studio verify"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_verdict(path: Path, payload: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return _sha256_bytes(text.encode("utf-8"))


def independent_verify(task_root: Path, data_root: Path, task_id: str | None = None) -> dict[str, Any]:
    """Recompute expected stats from the input fixture and compare to the artifact.

    Deliberately does not read:
      - data_root/receipts/   (worker receipt)
      - data_root/events.jsonl
      - data_root/done/
    """
    tasks = load_tasks(Path(task_root))
    requested = task_id
    if requested is None:
        if len(tasks) != 1:
            raise ValueError("multiple tasks loaded; pass --task-id to verify one of them")
        task = tasks[0]
        task_id = task["task_id"]
    else:
        task = task_by_id(tasks, requested)
        if task is None:
            return {
                "task_id": task_id,
                "verdict": "REJECTED",
                "ok": False,
                "exit_code": EXIT_ERROR,
                "reason": f"task_id {task_id!r} is not in the loaded task set",
                "pid": os.getpid(),
                "entrypoint": ENTRYPOINT,
                "basis": "independent recompute of fixture stats vs artifact.stats",
                "ts_utc": utc_now_iso(),
                "ts_asia_shanghai": shanghai_now_iso(),
            }

    input_path = (task_root / task["input"]).resolve()
    artifact_path = Path(data_root) / "artifacts" / f"{task_id}.json"
    expected = None
    actual_stats = None
    artifact_sha = ""
    reason = ""
    ok = False

    if not input_path.is_file():
        reason = f"input fixture not found: {input_path}"
    elif not artifact_path.is_file():
        reason = f"artifact not found: {artifact_path}"
    else:
        expected = _fixture_stats(input_path, task)
        artifact_sha = _sha256_file(artifact_path)
        actual = json.loads(artifact_path.read_text(encoding="utf-8"))
        actual_stats = actual.get("stats")
        if actual_stats != expected:
            reason = "stats mismatch"
        else:
            reason = "verified: artifact.stats equal independently recomputed fixture stats"
            ok = True

    payload = {
        "task_id": task_id,
        "verdict": "ACCEPTED" if ok else "REJECTED",
        "ok": ok,
        "exit_code": EXIT_OK if ok else EXIT_ERROR,
        "reason": reason,
        "pid": os.getpid(),
        "entrypoint": ENTRYPOINT,
        "basis": "independent recompute of fixture stats vs artifact.stats",
        "artifact_path": str(artifact_path),
        "artifact_sha256": artifact_sha,
        "expected_stats": expected,
        "actual_stats": actual_stats,
        "ts_utc": utc_now_iso(),
        "ts_asia_shanghai": shanghai_now_iso(),
    }
    verdict_path = Path(data_root) / "verdicts" / f"{task_id}.json"
    payload["verdict_sha256"] = write_verdict(verdict_path, {k: v for k, v in payload.items() if k != "verdict_sha256"})
    payload["verdict_path"] = str(verdict_path)
    return payload


def run_verify(task_root: Path, data_root: Path, task_id: str | None = None) -> int:
    try:
        payload = independent_verify(task_root, data_root, task_id)
    except Exception as exc:  # noqa: BLE001 — surface any verifier error as REJECTED
        print(f"verify error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    json.dump(payload, sys.stdout, indent=2, sort_keys=True, ensure_ascii=False)
    sys.stdout.write("\n")
    return int(payload.get("exit_code", EXIT_ERROR))


def spawn_verify(task_root: Path, data_root: Path, task_id: str) -> tuple[int, str, str, dict[str, Any] | None]:
    """Spawn this verifier as a separate process. Returns (exit, stdout, stderr, verdict dict)."""
    import subprocess

    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    # Isolated workspaces used by tests copy only config/fixtures; the studio
    # package lives next to this file's package root.
    pkg_root = Path(__file__).resolve().parent.parent
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(pkg_root), str(task_root), existing) if p
    )
    cmd = [
        sys.executable,
        "-m",
        "studio",
        "--task-root",
        str(task_root),
        "--data-dir",
        str(data_root),
        "verify",
        "--task-id",
        task_id,
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(task_root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    verdict = None
    vpath = Path(data_root) / "verdicts" / f"{task_id}.json"
    if vpath.is_file():
        try:
            verdict = json.loads(vpath.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            verdict = None
    logs = Path(data_root) / "verifier_logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"{task_id}.stdout.txt").write_text(proc.stdout or "", encoding="utf-8")
    (logs / f"{task_id}.stderr.txt").write_text(proc.stderr or "", encoding="utf-8")
    (logs / f"{task_id}.exitcode.txt").write_text(f"{proc.returncode}\n", encoding="utf-8")
    (logs / f"{task_id}.cmd.txt").write_text(" ".join(cmd) + "\n", encoding="utf-8")
    (logs / f"{task_id}.spawner_pid.txt").write_text(f"{os.getpid()}\n", encoding="utf-8")
    return proc.returncode, proc.stdout or "", proc.stderr or "", verdict
