"""Pluggable role backends. Control plane looks up kinds from config only."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from studio.constants import BACKEND_KINDS


@dataclass
class BackendResult:
    ok: bool
    exit_code: int
    artifact_path: Path | None = None
    artifact_sha256: str = ""
    note: str = ""


class Backend(Protocol):
    kind: str

    def run(self, role: str, task: dict, data_root: Path, task_root: Path) -> BackendResult:
        ...


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _write_json(path: Path, payload: dict) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    data = text.encode("utf-8")
    path.write_bytes(data)
    return _sha256_bytes(data)




INJECT_FAIL_NAME = "inject_fail.json"


def _inject_fail(data_root: Path, role: str, task: dict | None = None) -> "BackendResult | None":
    """Documented fault-injection hook for the worker.

    Backward compatible: if ``data_root/inject_fail.json`` exists and does not
    name a ``task_ids`` list, every worker fails (P11 E3.3).

    Selective isolation: a ``task_ids`` list in that file, or a per-task file
    at ``data_root/inject_fail/<task_id>.json``, fails only the listed tasks.
    Membership is looked up from the file; there is no named task_id branch.
    """
    if role != "worker":
        return None
    task_id = (task or {}).get("task_id")
    if isinstance(task_id, str) and task_id:
        specific = Path(data_root) / "inject_fail" / f"{task_id}.json"
        if specific.is_file():
            return BackendResult(False, 1, note=f"injected failure (inject_fail/{task_id}.json)")
    path = Path(data_root) / INJECT_FAIL_NAME
    if not path.is_file():
        return None
    named: list[str] | None = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        raw = None
    if isinstance(raw, dict) and "task_ids" in raw:
        value = raw.get("task_ids")
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            return BackendResult(False, 1, note="injected failure (invalid task_ids in inject_fail.json)")
        named = value
    if named is not None:
        index = {item: True for item in named}
        if not (isinstance(task_id, str) and index.get(task_id)):
            return None
        return BackendResult(False, 1, note=f"injected failure for listed task {task_id}")
    return BackendResult(False, 1, note="injected failure (inject_fail.json present)")


def write_worker_receipt(data_root: Path, task_id: str, result: BackendResult, entrypoint: str) -> Path:
    """Write a worker-claimed receipt. The independent verifier must not read this file."""
    path = Path(data_root) / "receipts" / f"{task_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "role": "worker",
        "task_id": task_id,
        "ok": bool(result.ok),
        "exit_code": int(result.exit_code),
        "artifact_sha256": result.artifact_sha256,
        "note": result.note,
        "pid": os.getpid(),
        "entrypoint": entrypoint,
        "kind": "worker-receipt",
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path

def _fixture_stats(input_path: Path, task: dict | None = None) -> dict:
    raw = input_path.read_bytes()
    # Count lines like `wc -l`: number of newline-separated lines, last line
    # without a trailing newline still counts if the file is non-empty.
    text = raw.decode("utf-8")
    if text == "":
        lines = 0
    else:
        lines = text.count("\n") + (0 if text.endswith("\n") else 1)
    stats = {
        "byte_count": len(raw),
        "line_count": lines,
        "input_sha256": _sha256_bytes(raw),
        "input_name": input_path.name,
    }
    # Generic extension hook: declared extra stats via plugins (no task_id / kind branches).
    from studio.stats_ext import apply_extra_stats

    apply_extra_stats(input_path, raw, text, stats, task=task)
    return stats


class ScriptBackend:
    """Local deterministic backend: plan / hash-fixture / verify. No network."""

    kind = "script"

    def run(self, role: str, task: dict, data_root: Path, task_root: Path) -> BackendResult:
        task_id = task["task_id"]
        input_path = (task_root / task["input"]).resolve()
        if not input_path.is_file():
            return BackendResult(False, 1, note=f"input not found: {input_path}")
        if role == "manager":
            plan_path = data_root / "plan" / f"{task_id}.json"
            payload = {
                "task_id": task_id,
                "kind": task.get("kind", "hash_fixture"),
                "input": task["input"],
                "input_sha256": _sha256_file(input_path),
                "backend": "script",
            }
            sha = _write_json(plan_path, payload)
            return BackendResult(True, 0, plan_path, sha, note="plan written")
        injected = _inject_fail(data_root, role, task)
        if injected is not None:
            return injected
        if role == "worker":
            stats = _fixture_stats(input_path, task)
            artifact_path = data_root / "artifacts" / f"{task_id}.json"
            payload = {"task_id": task_id, "backend": "script", "stats": stats}
            sha = _write_json(artifact_path, payload)
            result = BackendResult(True, 0, artifact_path, sha, note="artifact written")
            write_worker_receipt(data_root, task_id, result, "studio.backends.ScriptBackend.run")
            return result
        if role == "verifier":
            artifact_path = data_root / "artifacts" / f"{task_id}.json"
            if not artifact_path.is_file():
                return BackendResult(False, 1, note="artifact missing for verify")
            expected = _fixture_stats(input_path, task)
            actual = json.loads(artifact_path.read_text(encoding="utf-8"))
            if actual.get("stats") != expected:
                return BackendResult(
                    False, 1, artifact_path, _sha256_file(artifact_path), note="stats mismatch"
                )
            return BackendResult(True, 0, artifact_path, _sha256_file(artifact_path), note="verified")
        return BackendResult(False, 1, note=f"unknown role: {role}")


class NullBackend:
    """No-op backend: success, no artifact side effects."""

    kind = "null"

    def run(self, role: str, task: dict, data_root: Path, task_root: Path) -> BackendResult:
        return BackendResult(True, 0, note=f"null backend skipped {role}")


class LlmBackend:
    """Offline stub that *computes* the same fixture stats as ScriptBackend.

    Never opens a network connection or calls a paid API. Artifacts are
    marked stub_no_network. Stats are calculated from the input file, not
    returned as a constant.
    """

    kind = "llm"

    def run(self, role: str, task: dict, data_root: Path, task_root: Path) -> BackendResult:
        task_id = task["task_id"]
        input_path = (task_root / task["input"]).resolve()
        if not input_path.is_file():
            return BackendResult(False, 1, note=f"input not found: {input_path}")
        if role == "manager":
            plan_path = data_root / "plan" / f"{task_id}.json"
            payload = {
                "task_id": task_id,
                "kind": task.get("kind", "hash_fixture"),
                "input": task["input"],
                "input_sha256": _sha256_file(input_path),
                "backend": "llm",
                "stub_no_network": True,
            }
            sha = _write_json(plan_path, payload)
            return BackendResult(True, 0, plan_path, sha, note="llm plan written, no network")
        injected = _inject_fail(data_root, role, task)
        if injected is not None:
            return injected
        if role == "worker":
            # Real computation of the same three stats the script worker produces.
            stats = _fixture_stats(input_path, task)
            artifact_path = data_root / "artifacts" / f"{task_id}.json"
            payload = {
                "task_id": task_id,
                "backend": "llm",
                "stub_no_network": True,
                "stats": stats,
            }
            sha = _write_json(artifact_path, payload)
            result = BackendResult(True, 0, artifact_path, sha, note="llm artifact computed, no network")
            write_worker_receipt(data_root, task_id, result, "studio.backends.LlmBackend.run")
            return result
        if role == "verifier":
            artifact_path = data_root / "artifacts" / f"{task_id}.json"
            if not artifact_path.is_file():
                return BackendResult(False, 1, note="artifact missing for verify")
            expected = _fixture_stats(input_path, task)
            actual = json.loads(artifact_path.read_text(encoding="utf-8"))
            if actual.get("stats") != expected:
                return BackendResult(
                    False, 1, artifact_path, _sha256_file(artifact_path), note="stats mismatch"
                )
            return BackendResult(True, 0, artifact_path, _sha256_file(artifact_path), note="verified")
        return BackendResult(False, 1, note=f"unknown role: {role}")


_REGISTRY: dict[str, type] = {
    "script": ScriptBackend,
    "null": NullBackend,
    "llm": LlmBackend,
}

# P24 registration point (only addition in this file): plug-in kinds from
# studio/backend_http.py. No backend-specific branch is added anywhere.
from studio.backend_http import register as _register_p24  # noqa: E402

_register_p24(_REGISTRY)


def get_backend(kind: str) -> Backend:
    if kind not in _REGISTRY:
        raise KeyError(f"unknown backend kind: {kind}; known={', '.join(BACKEND_KINDS)}")
    return _REGISTRY[kind]()
