"""P24 plug-in backends: ``http`` worker adapter and ``routed`` per-task selector.

Registration only: both classes are added to ``studio.backends._REGISTRY`` by
``register()``; the control plane (cli.py, product_run.py, scheduler.py,
lock.py) is unchanged and still calls ``get_backend(kind).run(...)``.

``http`` (urllib, stdlib only) sends the task input to a JSON endpoint and
writes the returned stats as the artifact. P24 points it at a loopback fake
LLM server (scripts/fake_llm_server.py); it never contacts a paid API.

Endpoint lookup (data only, no backend branches in the control plane):
  1. env ``STUDIO_HTTP_BACKEND_URL`` (port chosen at run time), else
  2. ``task["http"]["url"]``, else
  3. ``config/http_backend.json`` -> ``url``.
Timeout / bounded in-adapter attempts come from the same JSON
(``timeout_s``, ``max_attempts``; defaults 2.0 s / 2). Every attempt is
appended to ``<data_root>/http_logs/<task_id>.jsonl``.

``routed`` reads ``task["worker_backend"]`` (default ``script``) and delegates
to that registered kind via a dict lookup (no equality branches on kind).
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

HTTP_CONFIG = Path("config") / "http_backend.json"
DEFAULT_TIMEOUT_S = 2.0
DEFAULT_MAX_ATTEMPTS = 2
ENV_URL = "STUDIO_HTTP_BACKEND_URL"


def _http_settings(task: dict, task_root: Path) -> dict:
    settings: dict = {"timeout_s": DEFAULT_TIMEOUT_S, "max_attempts": DEFAULT_MAX_ATTEMPTS, "url": ""}
    path = Path(task_root) / HTTP_CONFIG
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                settings.update({k: raw[k] for k in ("url", "timeout_s", "max_attempts") if k in raw})
        except (OSError, json.JSONDecodeError):
            pass
    per_task = task.get("http")
    if isinstance(per_task, dict):
        settings.update({k: per_task[k] for k in ("url", "timeout_s", "max_attempts") if k in per_task})
    env_url = os.environ.get(ENV_URL, "")
    if env_url:
        settings["url"] = env_url
    settings["timeout_s"] = float(settings["timeout_s"])
    settings["max_attempts"] = max(1, min(int(settings["max_attempts"]), 5))
    return settings


def _log_attempt(data_root: Path, task_id: str, record: dict) -> None:
    path = Path(data_root) / "http_logs" / f"{task_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


class HttpBackend:
    """Worker over HTTP (urllib). Manager/verifier roles reuse script logic."""

    kind = "http"

    def run(self, role: str, task: dict, data_root: Path, task_root: Path):
        from studio import backends as b

        if role != "worker":
            # Plan/verify are local and deterministic; delegate to script.
            return b.ScriptBackend().run(role, task, data_root, task_root)
        task_id = task["task_id"]
        input_path = (Path(task_root) / task["input"]).resolve()
        if not input_path.is_file():
            return b.BackendResult(False, 1, note=f"input not found: {input_path}")
        injected = b._inject_fail(data_root, role, task)
        if injected is not None:
            return injected
        cfg = _http_settings(task, task_root)
        if not cfg["url"]:
            return b.BackendResult(False, 1, note="http backend: no url configured")
        raw = input_path.read_bytes()
        body = json.dumps(
            {
                "task_id": task_id,
                "input_name": input_path.name,
                "input_b64": base64.b64encode(raw).decode("ascii"),
                "extra_stats": list(task.get("extra_stats") or []),
            },
            sort_keys=True,
        ).encode("utf-8")
        last_note = ""
        for attempt in range(1, cfg["max_attempts"] + 1):
            t0 = time.monotonic()
            rec = {"task_id": task_id, "attempt": attempt, "max_attempts": cfg["max_attempts"],
                   "url": cfg["url"], "timeout_s": cfg["timeout_s"], "pid": os.getpid(),
                   "ts_epoch": time.time()}
            try:
                req = urllib.request.Request(cfg["url"], data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=cfg["timeout_s"]) as resp:
                    status = resp.status
                    payload = json.loads(resp.read().decode("utf-8"))
                rec.update(status=status, outcome="ok", elapsed_s=round(time.monotonic() - t0, 4))
                _log_attempt(data_root, task_id, rec)
                stats = payload.get("stats")
                if not isinstance(stats, dict):
                    last_note = "http backend: response missing stats"
                    continue
                artifact_path = Path(data_root) / "artifacts" / f"{task_id}.json"
                art = {"task_id": task_id, "backend": "http", "stats": stats}
                sha = b._write_json(artifact_path, art)
                result = b.BackendResult(True, 0, artifact_path, sha,
                                         note=f"http artifact written (attempt {attempt})")
                b.write_worker_receipt(data_root, task_id, result, "studio.backend_http.HttpBackend.run")
                return result
            except urllib.error.HTTPError as exc:
                last_note = f"http error status={exc.code}"
                rec.update(status=exc.code, outcome="http_error")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_note = f"http transport error: {type(exc).__name__}: {exc}"
                rec.update(status=None, outcome="timeout_or_transport", error=f"{type(exc).__name__}: {exc}")
            except (ValueError, json.JSONDecodeError) as exc:
                last_note = f"http bad response: {exc}"
                rec.update(status=None, outcome="bad_response")
            rec["elapsed_s"] = round(time.monotonic() - t0, 4)
            _log_attempt(data_root, task_id, rec)
        result = b.BackendResult(False, 1, note=f"http backend failed after {cfg['max_attempts']} attempt(s): {last_note}")
        b.write_worker_receipt(data_root, task_id, result, "studio.backend_http.HttpBackend.run")
        return result


class RoutedBackend:
    """Per-task selector: the task file names its worker kind (data, not code)."""

    kind = "routed"

    def run(self, role: str, task: dict, data_root: Path, task_root: Path):
        from studio import backends as b

        chosen = task.get("worker_backend") or "script"
        delegate_cls = b._REGISTRY.get(chosen)
        if delegate_cls is None or delegate_cls is RoutedBackend:
            return b.BackendResult(False, 1, note=f"routed: unknown or recursive worker_backend {chosen!r}")
        return delegate_cls().run(role, task, data_root, task_root)


def register(registry: dict) -> None:
    registry.setdefault("http", HttpBackend)
    registry.setdefault("routed", RoutedBackend)
