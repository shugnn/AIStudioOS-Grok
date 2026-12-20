"""Independent verifier — separate process, separate directory, separate context.

Mirrors studio/verify.py discipline: the verifier recomputes expected facts
from the real input source itself and never reads worker receipts or worker
self-checks. It returns ACCEPT / REJECT; the worker never declares PASS.

Run as a separate process:
    python -m m0.verify --task <task-id> --input <task-spec.json> \
        --artifacts <delivery-area> --out <verdict.json>

For the dog-food task, the verifier independently re-scans the real source
tree (control_plane/ + studio/) and checks that the worker's module inventory
lists exactly the .py modules that exist, with a stated model flag per module.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


MODEL_MARKERS = (
    "ModelAdapter", "model_call", "get_backend", "LlmBackend",
    "backend_http", "urllib.request", "propose_next_actions",
    "model_id", "MODEL_REQUEST",
)


def scan_modules(source_root: Path) -> dict[str, dict]:
    """Independently enumerate real modules under control_plane/ and studio/.

    Keys are '<subdir>/<relpath>.py' so the inventory covers both trees.
    touches_model is a static source scan (no model, no worker receipt).
    """
    out: dict[str, dict] = {}
    for sub in ("control_plane", "studio"):
        base = Path(source_root) / sub
        if not base.is_dir():
            continue
        for py in sorted(base.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            key = sub + "/" + py.relative_to(base).as_posix()
            text = py.read_text(encoding="utf-8", errors="replace")
            touches = any(m in text for m in MODEL_MARKERS)
            out[key] = {
                "module": key,
                "role": _role_of(key),
                "bytes": len(py.read_bytes()),
                "touches_model": touches,
            }
    return out


def _role_of(key: str) -> str:
    """Coarse independent role tag from the module's own docstring keywords."""
    base = key.rsplit("/", 1)[-1]
    return base


def verify(task_spec_path: Path, artifacts_dir: Path, source_root: Path) -> dict:
    spec = json.loads(Path(task_spec_path).read_text(encoding="utf-8"))
    mode = spec.get("mode", "inventory")
    artifacts_dir = Path(artifacts_dir)

    if mode == "code":
        # Independent check for a code-increment task: the delivered file must
        # exist and contain the required symbols. No worker receipt is read.
        f = artifacts_dir / spec["file"]
        if not f.is_file():
            return {"verdict": "REJECT", "reasons": [f"code file missing: {spec['file']}"], "checked": 0}
        text = f.read_text(encoding="utf-8", errors="replace")
        reasons = [f"missing symbol: {s}" for s in spec.get("must_contain", []) if s not in text]
        return {
            "verdict": "ACCEPT" if not reasons else "REJECT",
            "reasons": reasons[:20],
            "checked": len(spec.get("must_contain", [])),
            "bytes": len(f.read_bytes()),
        }

    # mode == inventory: independently re-scan the real source tree.
    inv_path = artifacts_dir / spec["inventory_file"]
    if not inv_path.is_file():
        return {"verdict": "REJECT", "reasons": ["inventory file missing"], "checked": 0}
    try:
        claimed = json.loads(inv_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"verdict": "REJECT", "reasons": [f"inventory not JSON: {exc}"], "checked": 0}

    real = scan_modules(Path(source_root))
    claimed_map = {}
    for m in claimed.get("modules", []):
        claimed_map[m.get("module")] = m

    reasons: list[str] = []
    for rel, meta in real.items():
        if rel not in claimed_map:
            reasons.append(f"missing module in inventory: {rel}")
            continue
        cm = claimed_map[rel]
        if cm.get("touches_model") != meta["touches_model"]:
            reasons.append(f"touches_model mismatch for {rel}: claimed={cm.get('touches_model')} real={meta['touches_model']}")
    for rel in claimed_map:
        if rel not in real:
            reasons.append(f"inventory lists non-existent module: {rel}")
    return {
        "verdict": "ACCEPT" if not reasons else "REJECT",
        "reasons": reasons[:20],
        "checked": len(real),
        "claimed": len(claimed_map),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--input", required=True)
    ap.add_argument("--artifacts", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result = verify(Path(args.input), Path(args.artifacts), Path(args.source))
    result["task_id"] = args.task
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"verdict": result["verdict"], "checked": result["checked"]}, ensure_ascii=False))
    raise SystemExit(0 if result["verdict"] == "ACCEPT" else 1)


if __name__ == "__main__":
    main()
