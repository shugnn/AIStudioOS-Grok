"""Independent CI process — checks artifacts exist and hashes match. No model.

Run as a separate process:
    python -m m0.ci_check --manifest <ci-manifest.json> --out <result.json>

It does NOT import the worker, does NOT call any model, and does NOT judge
task correctness (that is the verifier's job). It only checks: for each
expected artifact, the file exists and its SHA-256 equals the recorded hash.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check(manifest_path: Path) -> dict:
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    root = Path(manifest["root"])
    results = []
    for item in manifest["artifacts"]:
        f = root / item["path"]
        exists = f.is_file()
        actual = sha256_file(f) if exists else ""
        ok = exists and actual == item["sha256"]
        results.append({
            "path": item["path"], "exists": exists,
            "expected": item["sha256"], "actual": actual, "ok": ok,
        })
    all_ok = all(r["ok"] for r in results) and len(results) > 0
    return {"ok": all_ok, "checked": len(results), "artifacts": results}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result = check(Path(args.manifest))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ci_ok": result["ok"], "checked": result["checked"]}, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
