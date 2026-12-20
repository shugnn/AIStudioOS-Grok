"""Unified model adapter — the single port every role calls through.

Contract (from 任务分解与执行设计.md):
  input  = role + prompt + pinned params
  output = model text + model id from log + usage
  secret never enters repo / logs / artifacts.

Two modes, chosen by config (no code branch on role or task_id):
  session — free, no network. The current WorkBuddy session model produces
            decomposition and inventory; outputs are written to disk by the
            caller and handed to the adapter as a file. No paid call is made.
  direct  — reserved for a configurable free endpoint. Not enabled here; if
            enabled but unreachable the adapter raises ModelUnavailable and
            the caller must record the failure text (never fake a response).

The adapter does NOT hard-code decomposition. If a caller passes no output
file in session mode, it raises ModelUnavailable; empty output is a failure.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ModelUnavailable(RuntimeError):
    """No model output could be obtained. Callers must record and stop/fail."""


@dataclass
class ModelCall:
    role: str
    model_id: str
    mode: str
    prompt_path: str
    output_path: str
    prompt_sha256: str
    output_sha256: str
    usage: dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    error: str = ""
    ts: str = field(default_factory=utc_now)

    def to_dict(self) -> dict:
        return {
            "role": self.role,
            "model_id": self.model_id,
            "mode": self.mode,
            "prompt_path": self.prompt_path,
            "output_path": self.output_path,
            "prompt_sha256": self.prompt_sha256,
            "output_sha256": self.output_sha256,
            "usage": self.usage,
            "ok": self.ok,
            "error": self.error,
            "ts": self.ts,
        }


class ModelAdapter:
    """Pinned, role-agnostic model port. model id + params come from config."""

    def __init__(self, config_path: Path, work_root: Path):
        cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
        self.cfg = cfg
        self.model_id = cfg["model_id"]
        self.pinned = cfg["pinned"]
        self.mode = cfg["adapter"]["mode"]
        self.work_root = Path(work_root)
        self.calls: list[ModelCall] = []
        # No secret is read into this object; direct mode takes endpoint from env.

    def _rel(self, p: Path) -> str:
        try:
            return p.resolve().relative_to(self.work_root.resolve()).as_posix()
        except ValueError:
            return str(p)

    def call(self, role: str, prompt_path: Path, output_path: Path | None = None) -> str:
        """Return model text for a prompt. Fail loudly; never fabricate."""
        prompt_path = Path(prompt_path)
        prompt_text = prompt_path.read_text(encoding="utf-8")
        p_sha = sha256_text(prompt_text)
        out_rel = self._rel(output_path) if output_path else ""

        if self.mode == "session":
            if output_path is None or not Path(output_path).is_file():
                call = ModelCall(
                    role=role, model_id=self.model_id, mode=self.mode,
                    prompt_path=self._rel(prompt_path), output_path=out_rel,
                    prompt_sha256=p_sha, output_sha256="",
                    usage={"billable_calls": 0, "usd": 0.0},
                    ok=False,
                    error="session mode: no model output file supplied; refusing to fabricate a response",
                )
                self.calls.append(call)
                raise ModelUnavailable(call.error)
            text = Path(output_path).read_text(encoding="utf-8").strip()
            if not text:
                call = ModelCall(
                    role=role, model_id=self.model_id, mode=self.mode,
                    prompt_path=self._rel(prompt_path), output_path=out_rel,
                    prompt_sha256=p_sha, output_sha256="",
                    usage={"billable_calls": 0, "usd": 0.0},
                    ok=False, error="session mode: model output is empty (empty decomposition must fail)",
                )
                self.calls.append(call)
                raise ModelUnavailable(call.error)
            call = ModelCall(
                role=role, model_id=self.model_id, mode=self.mode,
                prompt_path=self._rel(prompt_path), output_path=out_rel,
                prompt_sha256=p_sha, output_sha256=sha256_text(text),
                usage={"billable_calls": 0, "usd": 0.0, "source": "session model output on disk"},
            )
            self.calls.append(call)
            return text

        if self.mode == "direct":
            url = os.environ.get("M0_MODEL_ENDPOINT", "")
            if not url:
                call = ModelCall(
                    role=role, model_id=self.model_id, mode=self.mode,
                    prompt_path=self._rel(prompt_path), output_path=out_rel,
                    prompt_sha256=p_sha, output_sha256="",
                    usage={"billable_calls": 0, "usd": 0.0}, ok=False,
                    error="direct mode: M0_MODEL_ENDPOINT not set; model unavailable, no fabricated response",
                )
                self.calls.append(call)
                raise ModelUnavailable(call.error)
            # Only a free endpoint should ever be configured. No key is logged.
            import json as _json
            import urllib.request

            payload = _json.dumps({
                "role": role,
                "prompt": prompt_text,
                "model": self.model_id,
                "params": self.pinned,
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    text = resp.read().decode("utf-8").strip()
            except Exception as exc:  # network/timeout — record the real failure text
                call = ModelCall(
                    role=role, model_id=self.model_id, mode=self.mode,
                    prompt_path=self._rel(prompt_path), output_path=out_rel,
                    prompt_sha256=p_sha, output_sha256="",
                    usage={"billable_calls": 0, "usd": 0.0}, ok=False,
                    error=f"direct mode: endpoint call failed: {type(exc).__name__}: {exc}",
                )
                self.calls.append(call)
                raise ModelUnavailable(call.error) from exc
            if not text:
                call = ModelCall(
                    role=role, model_id=self.model_id, mode=self.mode,
                    prompt_path=self._rel(prompt_path), output_path=out_rel,
                    prompt_sha256=p_sha, output_sha256="",
                    usage={"billable_calls": 0, "usd": 0.0}, ok=False,
                    error="direct mode: empty model response",
                )
                self.calls.append(call)
                raise ModelUnavailable(call.error)
            call = ModelCall(
                role=role, model_id=self.model_id, mode=self.mode,
                prompt_path=self._rel(prompt_path), output_path=out_rel,
                prompt_sha256=p_sha, output_sha256=sha256_text(text),
                usage={"billable_calls": 0, "usd": 0.0, "source": "direct endpoint"},
            )
            self.calls.append(call)
            return text

        raise ModelUnavailable(f"unknown adapter mode: {self.mode}")

    def write_calls_log(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(c.to_dict(), ensure_ascii=False, sort_keys=True) for c in self.calls]
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
