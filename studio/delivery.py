"""Delivery-channel preflight and pipeline (P17).

Stdlib only. The happy path never performs a git/network push. Reachability
is read from a connector-exported or cached HEAD evidence file — the box is
not expected to hold git credentials, and this module will not configure any.
A real push is not used as a reachability probe. Tokens are not hardcoded and
are not read from the environment for any push.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

SHANGHAI = timezone(timedelta(hours=8))

# deliveries/DS-<card>-<YYYYMMDD>/  e.g. deliveries/DS-P17-20261127/
TARGET_DIR_RE = re.compile(r"^deliveries/(DS-[A-Za-z0-9]+-\d{8})/$")
TARGET_FILE_RE = re.compile(r"^deliveries/(DS-[A-Za-z0-9]+-\d{8})/")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

PUSH_MODES = (
    "parent-handoff",
    "dry-run",
    "simulate-unavailable",
    "simulate-approval-block",
)
REAL_PUSH_MODES = frozenset({"real", "git-push", "push", "network"})

ENV_PUSH_MODE = "DELIVERY_PUSH_MODE"
ENV_FORCE_UNREACHABLE = "DELIVERY_STAGING_FORCE_UNREACHABLE"
ENV_FORCE_PREFLIGHT_FAIL = "DELIVERY_PREFLIGHT_FORCE_FAIL"

# Hard cap defaults; overridable via CLI. 100 MiB / 20k files is generous
# for a delivery tree and still stops accidental whole-repo copies.
DEFAULT_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_FILES = 20000
DEFAULT_MIN_FILES = 1

FORBIDDEN_SOURCE_SNIPPETS = (
    "AKIA",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "github_pat_",
    "-----BEGIN",
    "xoxb-",
    "xoxp-",
)


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "data": self.data}


@dataclass
class PreflightReport:
    ok: bool
    checks: list[CheckResult]
    raw_error: str = ""
    ts_asia_shanghai: str = ""
    ts_utc: str = ""
    ts_epoch: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "raw_error": self.raw_error,
            "ts_asia_shanghai": self.ts_asia_shanghai,
            "ts_utc": self.ts_utc,
            "ts_epoch": self.ts_epoch,
            "checks": [c.as_dict() for c in self.checks],
        }


@dataclass
class PipelineResult:
    ok: bool
    phase: str
    preflight: PreflightReport | None
    blocked: bool
    blocked_body: str = ""
    blocked_path: str = ""
    raw_error: str = ""
    push_mode: str = ""
    ts_asia_shanghai: str = ""
    ts_utc: str = ""
    ts_epoch: float = 0.0
    block_start: str | None = None
    block_end: str | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "phase": self.phase,
            "blocked": self.blocked,
            "blocked_body": self.blocked_body,
            "blocked_path": self.blocked_path,
            "raw_error": self.raw_error,
            "push_mode": self.push_mode,
            "ts_asia_shanghai": self.ts_asia_shanghai,
            "ts_utc": self.ts_utc,
            "ts_epoch": self.ts_epoch,
            "block_start": self.block_start,
            "block_end": self.block_end,
            "notes": self.notes,
            "preflight": None if self.preflight is None else self.preflight.as_dict(),
        }


def shanghai_now(ts: float | None = None) -> datetime:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), SHANGHAI)


def format_shanghai(ts: float | None = None) -> str:
    return shanghai_now(ts).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def format_utc(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json_bytes(obj))


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not text.endswith("\n"):
        text += "\n"
    path.write_bytes(text.encode("utf-8"))


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def official_manifest_digest(payload: Mapping[str, Any]) -> str:
    """SHA-256 of canonical JSON with manifest_sha256 zeroed (official method)."""
    tmp = json.loads(json.dumps(payload))
    tmp["manifest_sha256"] = "0" * 64
    return sha256_bytes(canonical_json_bytes(tmp))


def normalize_sha(value: str) -> str:
    return (value or "").strip().lower()


def sha_matches(actual: str, expected: str) -> bool:
    a = normalize_sha(actual)
    b = normalize_sha(expected)
    if not a or not b:
        return False
    n = min(len(a), len(b))
    if n < 7:
        return False
    return a[:n] == b[:n] or a.startswith(b) or b.startswith(a)


def resolve_push_mode(cli_mode: str | None = None, environ: Mapping[str, str] | None = None) -> str:
    env = environ if environ is not None else os.environ
    raw = (cli_mode or env.get(ENV_PUSH_MODE) or "parent-handoff").strip()
    return raw


def env_flag(name: str, environ: Mapping[str, str] | None = None) -> bool:
    env = environ if environ is not None else os.environ
    return env.get(name, "").strip() in {"1", "true", "TRUE", "yes", "YES", "on", "ON"}


def _stamp() -> tuple[float, str, str]:
    epoch = time.time()
    return epoch, format_shanghai(epoch), format_utc(epoch)


# ---------------------------------------------------------------------------
# Individual preflight checks
# ---------------------------------------------------------------------------

def check_staging_head(
    head_source: Path,
    *,
    expected_repo: str = "shugnn/AIStudioOS-Staging",
    expected_branch: str = "main",
    max_age_sec: int | None = None,
    environ: Mapping[str, str] | None = None,
    now: float | None = None,
) -> CheckResult:
    name = "staging_reachable_head"
    if env_flag(ENV_FORCE_UNREACHABLE, environ):
        return CheckResult(
            name,
            False,
            f"{ENV_FORCE_UNREACHABLE} is set: staging treated as unreachable "
            "(controlled simulation; no network was cut, no push was attempted)",
            {"env": ENV_FORCE_UNREACHABLE, "simulation": True},
        )
    if not head_source.is_file():
        return CheckResult(
            name,
            False,
            f"HEAD evidence file missing: {head_source}. "
            "Documented method: export origin/main via a GitHub connector "
            "(no box git credentials; do not use git push as a probe).",
            {"path": str(head_source)},
        )
    try:
        ev = load_json(head_source)
    except (OSError, json.JSONDecodeError) as exc:
        return CheckResult(name, False, f"HEAD evidence unreadable: {exc}", {"path": str(head_source)})
    if not isinstance(ev, dict):
        return CheckResult(name, False, "HEAD evidence must be a JSON object", {})

    # Refuse evidence that looks like a push probe or carries secrets.
    source = str(ev.get("source") or "")
    blob = json.dumps(ev, ensure_ascii=False)
    for snippet in FORBIDDEN_SOURCE_SNIPPETS:
        if snippet in blob:
            return CheckResult(
                name,
                False,
                "HEAD evidence appears to contain a credential-like token or key; refused",
                {"reason": "secret_like_field"},
            )
    if "git push" in source.lower() or ev.get("probe") == "git-push":
        return CheckResult(
            name,
            False,
            "HEAD evidence source must not be a git-push reachability probe",
            {"source": source},
        )

    if ev.get("reachable") is not True:
        return CheckResult(
            name,
            False,
            f"HEAD evidence reachable!=true (source={source!r})",
            {"evidence": _public_head(ev)},
        )
    repo = str(ev.get("repo") or "")
    branch = str(ev.get("branch") or ev.get("ref") or "")
    sha = normalize_sha(str(ev.get("sha") or ev.get("head_sha") or ""))
    if repo != expected_repo:
        return CheckResult(
            name,
            False,
            f"HEAD evidence repo {repo!r} != expected {expected_repo!r}",
            {"repo": repo},
        )
    if branch and branch not in {expected_branch, f"refs/heads/{expected_branch}"}:
        return CheckResult(
            name,
            False,
            f"HEAD evidence branch {branch!r} != expected {expected_branch!r}",
            {"branch": branch},
        )
    if not GIT_SHA_RE.fullmatch(sha):
        return CheckResult(name, False, f"HEAD sha missing or malformed: {sha!r}", {})

    if max_age_sec is not None:
        fetched = ev.get("fetched_at") or ev.get("fetched_at_utc") or ev.get("fetched_at_epoch")
        age = _age_seconds(fetched, now=now)
        if age is None:
            return CheckResult(
                name,
                False,
                "HEAD evidence is missing fetched_at; cannot apply max-age",
                {"max_age_sec": max_age_sec},
            )
        if age > max_age_sec:
            return CheckResult(
                name,
                False,
                f"HEAD evidence is stale: age={age:.0f}s > max_age={max_age_sec}s",
                {"age_sec": age, "max_age_sec": max_age_sec},
            )

    return CheckResult(
        name,
        True,
        f"staging reachable via cached/connector evidence; HEAD={sha} source={source}",
        {"sha": sha, "parent_sha": normalize_sha(str(ev.get("parent_sha") or "")), "source": source, "repo": repo, "branch": branch or expected_branch},
    )


def _public_head(ev: Mapping[str, Any]) -> dict[str, Any]:
    keep = ("repo", "branch", "ref", "sha", "head_sha", "parent_sha", "source", "reachable", "html_url", "fetched_at", "fetched_at_utc")
    return {k: ev.get(k) for k in keep if k in ev}


def _age_seconds(fetched: Any, *, now: float | None = None) -> float | None:
    if fetched is None or fetched == "":
        return None
    now_ts = now if now is not None else time.time()
    if isinstance(fetched, (int, float)):
        return now_ts - float(fetched)
    text = str(fetched).strip()
    try:
        if text.endswith("Z"):
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(text)
        return now_ts - dt.timestamp()
    except ValueError:
        return None


def check_parent_commit(
    head_check: CheckResult,
    *,
    expected_parent: str,
    expected_head_parent: str | None = None,
) -> CheckResult:
    name = "parent_commit"
    if not head_check.ok:
        return CheckResult(name, False, "skipped: staging HEAD check failed", {})
    head_sha = str(head_check.data.get("sha") or "")
    recorded_parent = str(head_check.data.get("parent_sha") or "")
    if not sha_matches(head_sha, expected_parent):
        return CheckResult(
            name,
            False,
            f"current HEAD {head_sha} does not match expected parent {expected_parent} "
            "(new self-submit must be parented on this HEAD)",
            {"head_sha": head_sha, "expected_parent": expected_parent},
        )
    if expected_head_parent:
        if not recorded_parent:
            return CheckResult(
                name,
                False,
                "HEAD evidence is missing parent_sha; cannot confirm expected_head_parent",
                {"expected_head_parent": expected_head_parent},
            )
        if not sha_matches(recorded_parent, expected_head_parent):
            return CheckResult(
                name,
                False,
                f"HEAD's parent {recorded_parent} does not match expected_head_parent {expected_head_parent}",
                {"head_parent": recorded_parent, "expected_head_parent": expected_head_parent},
            )
    return CheckResult(
        name,
        True,
        f"parent commit confirmed: HEAD={head_sha} (this will be the parent of the new self-submit); "
        f"HEAD's own parent={recorded_parent or 'unspecified'}",
        {"head_sha": head_sha, "expected_parent": normalize_sha(expected_parent), "head_parent": recorded_parent},
    )


def _posix_rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def iter_pending_files(staging_root: Path) -> list[Path]:
    files: list[Path] = []
    if not staging_root.exists():
        return files
    for path in sorted(staging_root.rglob("*")):
        if path.is_file():
            files.append(path)
    return files


def check_target_dir(
    staging_root: Path,
    *,
    task_id: str,
    historical: Iterable[str] | None = None,
) -> CheckResult:
    name = "target_dir_scope"
    expected_prefix = f"deliveries/{task_id}/"
    if not re.fullmatch(r"DS-[A-Za-z0-9]+-\d{8}", task_id):
        return CheckResult(name, False, f"task_id {task_id!r} does not match DS-<id>-<YYYYMMDD>", {})
    if not staging_root.is_dir():
        return CheckResult(name, False, f"staging root is not a directory: {staging_root}", {"path": str(staging_root)})

    historical_names = {h.strip().rstrip("/") for h in (historical or []) if h and h.strip()}
    # Allow either bare names (DS-P16-...) or paths (deliveries/DS-P16-...).
    historical_dirs = set()
    for h in historical_names:
        if h.startswith("deliveries/"):
            historical_dirs.add(h.split("/", 1)[1].split("/", 1)[0])
        else:
            historical_dirs.add(h.split("/", 1)[0])
    historical_dirs.discard(task_id)
    historical_dirs.discard("")

    files = iter_pending_files(staging_root)
    if not files:
        return CheckResult(
            name,
            False,
            f"no pending files under {staging_root}",
            {"staging_root": str(staging_root), "expected_prefix": expected_prefix},
        )

    offenders: list[str] = []
    historical_hits: list[str] = []
    for path in files:
        rel = _posix_rel(path, staging_root)
        if rel == "deliveries" or rel == f"deliveries/{task_id}":
            continue
        if not rel.startswith(expected_prefix):
            offenders.append(rel)
            if rel.startswith("deliveries/"):
                parts = rel.split("/")
                if len(parts) >= 2 and parts[1] in historical_dirs:
                    historical_hits.append(rel)
            elif rel.split("/", 1)[0] in historical_dirs:
                historical_hits.append(rel)

    if offenders:
        detail = (
            f"{len(offenders)} path(s) are outside {expected_prefix} "
            f"(historical hits={len(historical_hits)})"
        )
        return CheckResult(
            name,
            False,
            detail,
            {
                "expected_prefix": expected_prefix,
                "offenders_head": offenders[:20],
                "offender_count": len(offenders),
                "historical_hits_head": historical_hits[:20],
                "historical_hit_count": len(historical_hits),
            },
        )

    return CheckResult(
        name,
        True,
        f"all {len(files)} pending file(s) are under {expected_prefix}; no historical deliveries touched",
        {
            "expected_prefix": expected_prefix,
            "file_count": len(files),
            "historical_dirs_considered": sorted(historical_dirs),
        },
    )


def check_pending_stats(
    staging_root: Path,
    *,
    min_files: int = DEFAULT_MIN_FILES,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    task_id: str | None = None,
) -> CheckResult:
    name = "pending_file_stats"
    files = iter_pending_files(staging_root)
    total = 0
    for path in files:
        try:
            total += path.stat().st_size
        except OSError as exc:
            return CheckResult(name, False, f"stat failed for {path}: {exc}", {})
    data = {
        "file_count": len(files),
        "total_bytes": total,
        "min_files": min_files,
        "max_files": max_files,
        "max_bytes": max_bytes,
        "task_id": task_id,
    }
    if len(files) < min_files:
        return CheckResult(name, False, f"pending file count {len(files)} < min {min_files}", data)
    if len(files) > max_files:
        return CheckResult(name, False, f"pending file count {len(files)} > max {max_files}", data)
    if total > max_bytes:
        return CheckResult(name, False, f"pending size {total} bytes > max {max_bytes}", data)
    if total <= 0:
        return CheckResult(name, False, "pending tree has zero total bytes", data)
    return CheckResult(
        name,
        True,
        f"pending {len(files)} file(s), {total} bytes (limits files={min_files}..{max_files}, bytes<={max_bytes})",
        data,
    )


def check_card_manifest(
    card_path: Path,
    manifest_path: Path,
    *,
    expected_card_sha256: str | None = None,
) -> CheckResult:
    name = "card_sha256_matches_manifest"
    if not card_path.is_file():
        return CheckResult(name, False, f"CARD missing: {card_path}", {})
    if not manifest_path.is_file():
        return CheckResult(name, False, f"manifest missing: {manifest_path}", {})
    try:
        card = card_path.read_bytes()
    except OSError as exc:
        return CheckResult(name, False, f"cannot read CARD: {exc}", {})
    try:
        manifest = load_json(manifest_path)
    except (OSError, json.JSONDecodeError) as exc:
        return CheckResult(name, False, f"cannot read manifest: {exc}", {})
    if not isinstance(manifest, dict):
        return CheckResult(name, False, "manifest is not a JSON object", {})

    digest = sha256_bytes(card)
    declared = str(manifest.get("card_sha256") or "")
    declared_bytes = manifest.get("card_bytes")
    problems: list[str] = []
    if not SHA256_RE.fullmatch(declared):
        problems.append(f"manifest.card_sha256 is not a 64-char lowercase hex digest: {declared!r}")
    elif declared != digest:
        problems.append(f"CARD sha256 {digest} != manifest.card_sha256 {declared}")
    if expected_card_sha256:
        exp = normalize_sha(expected_card_sha256)
        if digest != exp:
            problems.append(f"CARD sha256 {digest} != expected {exp}")
        if declared and declared != exp:
            problems.append(f"manifest.card_sha256 {declared} != expected {exp}")
    if declared_bytes is not None and declared_bytes != len(card):
        problems.append(f"manifest.card_bytes {declared_bytes} != CARD size {len(card)}")

    # Official digest, if present, must recompute.
    if "manifest_sha256" in manifest:
        recomputed = official_manifest_digest(manifest)
        stored = str(manifest.get("manifest_sha256") or "")
        if stored != recomputed:
            problems.append(
                f"manifest_sha256 {stored} != recomputed official digest {recomputed}"
            )

    data = {
        "card_path": str(card_path),
        "manifest_path": str(manifest_path),
        "card_bytes": len(card),
        "card_sha256": digest,
        "manifest_card_sha256": declared,
        "manifest_card_bytes": declared_bytes,
    }
    if problems:
        return CheckResult(name, False, "; ".join(problems), data)
    return CheckResult(
        name,
        True,
        f"card_sha256 agrees: {digest} ({len(card)} bytes)",
        data,
    )


def check_push_transport(mode: str) -> CheckResult:
    name = "push_transport_ready"
    normalized = (mode or "").strip()
    if normalized in REAL_PUSH_MODES:
        return CheckResult(
            name,
            False,
            f"refusing real-push mode {normalized!r}: this pipeline never performs a git/network push "
            "(parent-handoff or dry-run only; use simulate-* for the failure path)",
            {"mode": normalized, "refused_real_push": True},
        )
    if normalized == "simulate-unavailable":
        return CheckResult(
            name,
            False,
            "push transport unavailable: simulated by DELIVERY_PUSH_MODE=simulate-unavailable "
            "(no network cut, no token used, no git push executed)",
            {"mode": normalized, "simulation": True},
        )
    if normalized == "simulate-approval-block":
        return CheckResult(
            name,
            False,
            "push transport blocked by simulated platform approval card "
            "(DELIVERY_PUSH_MODE=simulate-approval-block; no real approval card was waited on, no push executed)",
            {"mode": normalized, "simulation": True, "approval_block": True},
        )
    if normalized in {"parent-handoff", "dry-run"}:
        return CheckResult(
            name,
            True,
            f"push transport ready in {normalized} mode (no real push will be executed here)",
            {"mode": normalized, "real_push": False},
        )
    return CheckResult(
        name,
        False,
        f"unknown push mode {normalized!r}; allowed: {', '.join(PUSH_MODES)}",
        {"mode": normalized},
    )


def load_historical_names(path: Path | None) -> list[str]:
    if path is None:
        return []
    if not path.is_file():
        raise FileNotFoundError(f"historical dirs file missing: {path}")
    raw = load_json(path)
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, dict):
        if isinstance(raw.get("names"), list):
            return [str(x) for x in raw["names"]]
        entries = raw.get("entries") or raw.get("deliveries") or []
        names: list[str] = []
        for item in entries:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                names.append(str(item.get("name") or item.get("path") or ""))
        return [n for n in names if n]
    raise ValueError("historical dirs file must be a list or an object with names/entries")


def run_preflight(
    *,
    head_source: Path,
    expected_parent: str,
    staging_root: Path,
    task_id: str,
    card_path: Path,
    manifest_path: Path,
    historical_path: Path | None = None,
    expected_head_parent: str | None = None,
    expected_card_sha256: str | None = None,
    expected_repo: str = "shugnn/AIStudioOS-Staging",
    expected_branch: str = "main",
    max_age_sec: int | None = None,
    min_files: int = DEFAULT_MIN_FILES,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    push_mode: str | None = None,
    environ: Mapping[str, str] | None = None,
    include_transport: bool = True,
) -> PreflightReport:
    epoch, ts_sh, ts_utc = _stamp()
    checks: list[CheckResult] = []

    if env_flag(ENV_FORCE_PREFLIGHT_FAIL, environ):
        forced = CheckResult(
            "forced_preflight_fail",
            False,
            f"{ENV_FORCE_PREFLIGHT_FAIL} is set (controlled simulation; no network cut, no push)",
            {"env": ENV_FORCE_PREFLIGHT_FAIL, "simulation": True},
        )
        checks.append(forced)
        return PreflightReport(
            ok=False,
            checks=checks,
            raw_error=forced.detail,
            ts_asia_shanghai=ts_sh,
            ts_utc=ts_utc,
            ts_epoch=epoch,
        )

    head = check_staging_head(
        head_source,
        expected_repo=expected_repo,
        expected_branch=expected_branch,
        max_age_sec=max_age_sec,
        environ=environ,
    )
    checks.append(head)
    checks.append(
        check_parent_commit(
            head,
            expected_parent=expected_parent,
            expected_head_parent=expected_head_parent,
        )
    )
    try:
        historical = load_historical_names(historical_path) if historical_path is not None else []
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        checks.append(CheckResult("target_dir_scope", False, f"historical dirs unreadable: {exc}", {}))
        historical = None
    if historical is not None:
        checks.append(check_target_dir(staging_root, task_id=task_id, historical=historical))
    checks.append(
        check_pending_stats(
            staging_root,
            min_files=min_files,
            max_files=max_files,
            max_bytes=max_bytes,
            task_id=task_id,
        )
    )
    checks.append(
        check_card_manifest(
            card_path,
            manifest_path,
            expected_card_sha256=expected_card_sha256,
        )
    )
    if include_transport:
        mode = resolve_push_mode(push_mode, environ)
        checks.append(check_push_transport(mode))

    failed = [c for c in checks if not c.ok]
    ok = not failed
    raw = "" if ok else failed[0].detail
    return PreflightReport(
        ok=ok,
        checks=checks,
        raw_error=raw,
        ts_asia_shanghai=ts_sh,
        ts_utc=ts_utc,
        ts_epoch=epoch,
    )


# ---------------------------------------------------------------------------
# BLOCKED publisher and pipeline
# ---------------------------------------------------------------------------

def format_blocked_body(raw_error: str, *, simulation: bool = False, extra: str = "") -> str:
    """Issue comment body. Starts with BLOCKED. No internal task keys."""
    lines = []
    if simulation:
        lines.append(f"BLOCKED controlled simulation: {raw_error}")
        lines.append("")
        lines.append(
            "This is a controlled failure-path demonstration, not a real outage "
            "and not a real push attempt. No network was cut, no token was used, "
            "and no git push was executed."
        )
    else:
        lines.append(f"BLOCKED {raw_error}")
    if extra:
        lines.append("")
        lines.append(extra)
    return "\n".join(lines).rstrip() + "\n"


def is_simulation_error(raw_error: str, report: PreflightReport | None = None) -> bool:
    if report is not None:
        for c in report.checks:
            if c.data.get("simulation"):
                return True
    text = raw_error.lower()
    return "simulated" in text or "controlled simulation" in text or "simulate-" in text


def write_blocked_body(path: Path, body: str) -> Path:
    write_text(path, body if body.endswith("\n") else body + "\n")
    return path


def append_timeline(path: Path, event: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(event)
    if "ts_epoch" not in row:
        row["ts_epoch"] = time.time()
    if "ts_asia_shanghai" not in row:
        row["ts_asia_shanghai"] = format_shanghai(row["ts_epoch"])
    if "ts_utc" not in row:
        row["ts_utc"] = format_utc(row["ts_epoch"])
    with path.open("a", encoding="utf-8", newline="") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def run_pipeline(
    *,
    preflight: PreflightReport | None = None,
    preflight_kwargs: dict[str, Any] | None = None,
    push_mode: str | None = None,
    environ: Mapping[str, str] | None = None,
    blocked_path: Path | None = None,
    timeline_path: Path | None = None,
    blocked_extra: str = "",
) -> PipelineResult:
    """Run preflight, then a non-push transport. On failure, write BLOCKED immediately.

    A real git/network push is never executed.
    """
    epoch, ts_sh, ts_utc = _stamp()
    mode = resolve_push_mode(push_mode, environ)
    notes: list[str] = []
    if timeline_path is not None:
        append_timeline(
            timeline_path,
            {"event": "pipeline_start", "push_mode": mode, "ts_epoch": epoch, "ts_asia_shanghai": ts_sh, "ts_utc": ts_utc},
        )

    if preflight is None:
        if not preflight_kwargs:
            raise ValueError("run_pipeline requires preflight or preflight_kwargs")
        kw = dict(preflight_kwargs)
        kw["push_mode"] = mode
        if environ is not None:
            kw["environ"] = environ
        preflight = run_preflight(**kw)
        if timeline_path is not None:
            append_timeline(
                timeline_path,
                {
                    "event": "preflight_done",
                    "ok": preflight.ok,
                    "raw_error": preflight.raw_error,
                    "ts_epoch": preflight.ts_epoch,
                    "ts_asia_shanghai": preflight.ts_asia_shanghai,
                    "ts_utc": preflight.ts_utc,
                },
            )

    if not preflight.ok:
        simulation = is_simulation_error(preflight.raw_error, preflight)
        body = format_blocked_body(preflight.raw_error, simulation=simulation, extra=blocked_extra)
        written = ""
        if blocked_path is not None:
            write_blocked_body(blocked_path, body)
            written = str(blocked_path)
        block_start = None
        if any(c.data.get("approval_block") for c in preflight.checks):
            block_start = preflight.ts_asia_shanghai
            notes.append("approval-block start recorded; recover by switching push mode and re-running immediately (do not wait for the next hourly patrol)")
        if timeline_path is not None:
            append_timeline(
                timeline_path,
                {
                    "event": "blocked_written",
                    "raw_error": preflight.raw_error,
                    "blocked_path": written,
                    "simulation": simulation,
                    "block_start": block_start,
                    "ts_epoch": time.time(),
                },
            )
        return PipelineResult(
            ok=False,
            phase="preflight",
            preflight=preflight,
            blocked=True,
            blocked_body=body,
            blocked_path=written,
            raw_error=preflight.raw_error,
            push_mode=mode,
            ts_asia_shanghai=ts_sh,
            ts_utc=ts_utc,
            ts_epoch=epoch,
            block_start=block_start,
            notes=notes,
        )

    # Preflight passed: do not push. Record the handoff / dry-run success.
    notes.append(
        f"preflight passed; push mode={mode}; no git or network push was executed"
    )
    if mode == "dry-run":
        notes.append("dry-run: would hand the verified tree to the parent self-submit path")
    elif mode == "parent-handoff":
        notes.append("parent-handoff: pack is ready for the parent to self-submit (CloudAgent/push is out of band)")
    if timeline_path is not None:
        append_timeline(
            timeline_path,
            {"event": "push_handoff", "ok": True, "push_mode": mode, "ts_epoch": time.time()},
        )
    return PipelineResult(
        ok=True,
        phase="handoff",
        preflight=preflight,
        blocked=False,
        push_mode=mode,
        ts_asia_shanghai=format_shanghai(),
        ts_utc=format_utc(),
        ts_epoch=time.time(),
        notes=notes,
    )


def scan_sources_for_safety(paths: Iterable[Path]) -> list[str]:
    """Static review helpers: flag hardcoded tokens or a real-push probe.

    Mentions of token *prefixes* in forbidden-pattern lists are allowed.
    A finding is reserved for a value that looks like a real secret
    (prefix plus a long random payload).
    """
    findings: list[str] = []
    live_token_re = re.compile(
        r"(ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16,}|xox[bps]-[A-Za-z0-9-]{20,}"
    )
    for path in paths:
        if not path.is_file():
            continue
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(body.splitlines(), 1):
            if live_token_re.search(line):
                findings.append(f"{path}:{i}: possible hardcoded token")
            if re.search(r"\bgit\s+push\b", line):
                lower = line.lower()
                allowed = (
                    "no git push" in lower
                    or "not" in lower
                    or "never" in lower
                    or "must not" in lower
                    or "do not" in lower
                    or "don't" in lower
                    or "probe" in lower
                    or "without" in lower
                    or "refuse" in lower
                    or "refusing" in lower
                )
                if not allowed:
                    findings.append(f"{path}:{i}: git push mentioned without a prohibition")
    return findings
