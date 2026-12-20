"""studio doctor: environment and runtime diagnostics.

Read-only: does not write state, events, audit, locks, or the emergency-stop
flag. A write probe used to test data-dir writability is deleted afterwards.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from studio.configload import ConfigError, load_role_backends
from studio.constants import EXIT_CONFIG, EXIT_ERROR, EXIT_OK, EXIT_USAGE, STUDIO_VERSION
from studio.guards import load_guards, quota_snapshot, theoretical_cap_bytes
from studio.product_run import load_lock, pid_is_alive
from studio.state import DataDir, utc_now_iso

NOW_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

ADVICE_CONFIG_MISSING = (
    "Create or point --config at a file with exactly the keys manager, worker, and verifier, "
    "each set to script, null, or llm. See config/role_backends.yaml."
)
ADVICE_CONFIG_ILLEGAL = (
    "Fix the config: keys must be exactly manager, worker, verifier; values must be script, null, or llm. "
    "Then re-run studio doctor."
)
ADVICE_STALE_LOCK = (
    "run.lock.json points at a dead pid; recovery is possible. "
    "Re-run `studio run --cycles N` on the same --work-dir to resume from the checkpoint "
    "without repeating completed cycles."
)
ADVICE_EMERGENCY = (
    "Emergency stop is active. Run `studio authorize resume` before start, tick, or run."
)
ADVICE_DATA_DIR = (
    "Pass --work-dir (or --data-dir) to a writable directory. "
    "Do not point it at a regular file or a path whose parent cannot be used as a directory."
)

REQUIRED_CHECK_IDS = (
    "python_version",
    "studio_version",
    "backends",
    "data_dir_writable",
    "emergency_stop",
    "run_lock",
)


def parse_now(value: str | None) -> str:
    if value is None:
        return utc_now_iso()
    text = value.strip()
    try:
        datetime.strptime(text, NOW_FORMAT)
    except ValueError as exc:
        raise ValueError(f"invalid --now {value!r}; want YYYY-MM-DDTHH:MM:SSZ") from exc
    return text


def _check(check_id: str, status: str, value: Any, detail: str, advice: str | None = None) -> dict[str, Any]:
    return {
        "id": check_id,
        "status": status,
        "value": value,
        "detail": detail,
        "advice": advice,
    }


def _python_version() -> str:
    info = sys.version_info
    return f"{info.major}.{info.minor}.{info.micro}"


def _probe_data_dir(root: Path) -> tuple[str, bool | str, str, str | None]:
    """Return (status, value, detail, advice). value is True, False, or 'missing'."""
    root = Path(root)
    if root.exists() and not root.is_dir():
        return (
            "fail",
            False,
            f"work-dir is not a directory: {root}",
            ADVICE_DATA_DIR,
        )
    if not root.exists():
        parent = root.parent
        if parent.is_dir():
            return (
                "warn",
                "missing",
                f"work-dir does not exist yet (var/ not present); parent is a directory so start/run can create it: {root}",
                None,
            )
        return (
            "fail",
            False,
            f"work-dir does not exist and parent is not a directory: {root}",
            ADVICE_DATA_DIR,
        )
    probe = root / ".studio-doctor-write-probe"
    try:
        probe.write_bytes(b"ok\n")
        probe.unlink()
    except OSError as exc:
        return (
            "fail",
            False,
            f"work-dir is not writable: {root} ({exc})",
            ADVICE_DATA_DIR,
        )
    return ("ok", True, f"work-dir is writable: {root}", None)


def _peek_emergency_stop(data: DataDir) -> bool:
    if data.stop_flag.is_file():
        return True
    if data.state_file.is_file():
        try:
            raw = json.loads(data.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if isinstance(raw, dict) and raw.get("emergency_stop"):
            return True
    return False


def _config_advice(message: str) -> str:
    lowered = message.lower()
    if "not found" in lowered or "config not found" in lowered:
        return ADVICE_CONFIG_MISSING
    return ADVICE_CONFIG_ILLEGAL


def _guards_view(data: DataDir, config_path: Path) -> dict[str, Any]:
    """Best-effort long-run guard snapshot for `studio doctor`."""
    try:
        task_root = Path(config_path).resolve().parent.parent
        policy = load_guards(task_root, data)
        snap = quota_snapshot(data, policy)
        cap = theoretical_cap_bytes(policy, n_tasks=2)
        return {"policy": policy, "quota": snap, "theoretical_cap": cap}
    except Exception as exc:  # noqa: BLE001 — doctor must still return
        return {"error": str(exc)}


def build_report(data: DataDir, config_path: Path, generated_at: str) -> dict[str, Any]:

    checks: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []

    py = _python_version()
    checks.append(
        _check(
            "python_version",
            "ok",
            py,
            f"Python {py} ({sys.executable})",
        )
    )
    checks.append(
        _check(
            "studio_version",
            "ok",
            STUDIO_VERSION,
            "from studio.constants.STUDIO_VERSION",
        )
    )

    status, value, detail, advice = _probe_data_dir(data.root)
    checks.append(_check("data_dir_writable", status, value, detail, advice))
    # data-dir failure is a check failure; it is not one of the three required anomaly classes.

    try:
        backends = load_role_backends(config_path)
        be_value = {
            "manager": backends["manager"],
            "worker": backends["worker"],
            "verifier": backends["verifier"],
        }
        checks.append(
            _check(
                "backends",
                "ok",
                be_value,
                "manager={manager} worker={worker} verifier={verifier}".format(**be_value),
            )
        )
    except ConfigError as exc:
        message = str(exc)
        advice = _config_advice(message)
        checks.append(_check("backends", "fail", None, message, advice))
        anomalies.append(
            {
                "class": "config_invalid",
                "check_id": "backends",
                "message": message,
                "advice": advice,
            }
        )

    emergency = _peek_emergency_stop(data)
    if emergency:
        checks.append(
            _check(
                "emergency_stop",
                "warn",
                True,
                "emergency stop is active",
                ADVICE_EMERGENCY,
            )
        )
        anomalies.append(
            {
                "class": "emergency_stop",
                "check_id": "emergency_stop",
                "message": "emergency stop is active",
                "advice": ADVICE_EMERGENCY,
            }
        )
    else:
        checks.append(_check("emergency_stop", "ok", False, "emergency stop is not active"))

    lock = load_lock(data)
    if not lock:
        checks.append(_check("run_lock", "ok", "none", "no run.lock.json present"))
    else:
        raw_pid = lock.get("pid")
        try:
            pid = int(raw_pid or 0)
        except (TypeError, ValueError):
            pid = 0
        status = lock.get("status")
        alive = pid_is_alive(pid)
        lock_value = {
            "status": status,
            "pid": pid,
            "alive": alive,
        }
        if status == "running" and not alive:
            checks.append(
                _check(
                    "run_lock",
                    "warn",
                    lock_value,
                    f"run.lock.json points at dead pid {pid}",
                    ADVICE_STALE_LOCK,
                )
            )
            anomalies.append(
                {
                    "class": "stale_run_lock",
                    "check_id": "run_lock",
                    "message": f"run.lock.json points at dead pid {pid}",
                    "advice": ADVICE_STALE_LOCK,
                }
            )
        elif status == "running" and alive:
            checks.append(
                _check(
                    "run_lock",
                    "ok",
                    lock_value,
                    f"run.lock.json pid {pid} is alive",
                )
            )
        else:
            checks.append(
                _check(
                    "run_lock",
                    "ok",
                    lock_value,
                    f"run.lock.json status={status!r} pid={pid}",
                )
            )

    fail_ids = {c["id"] for c in checks if c["status"] == "fail"}
    if "backends" in fail_ids:
        exit_code = EXIT_CONFIG
    elif "data_dir_writable" in fail_ids:
        exit_code = EXIT_ERROR
    else:
        exit_code = EXIT_OK

    ok = all(c["status"] == "ok" for c in checks) and not anomalies
    return {
        "generated_at": generated_at,
        "ok": ok,
        "exit_code": exit_code,
        "studio_version": STUDIO_VERSION,
        "python_version": py,
        "work_dir": str(data.root),
        "config_path": str(config_path),
        "checks": checks,
        "anomalies": anomalies,
        "guards": _guards_view(data, config_path),
    }


def format_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def format_human(report: dict[str, Any]) -> str:
    overall = "PASS" if report.get("ok") else "FAIL"
    lines = [
        "studio doctor",
        f"generated_at: {report.get('generated_at')}",
        f"overall: {overall}",
        f"exit_code: {report.get('exit_code')}",
        f"studio_version: {report.get('studio_version')}",
        f"python_version: {report.get('python_version')}",
        f"work_dir: {report.get('work_dir')}",
        f"config_path: {report.get('config_path')}",
        "",
        "checks:",
    ]
    for check in report.get("checks") or []:
        value = json.dumps(check.get("value"), ensure_ascii=False, sort_keys=True)
        lines.append(
            f"  - id={check.get('id')} status={check.get('status')} value={value}"
        )
        detail = check.get("detail")
        if detail:
            lines.append(f"    detail: {detail}")
        advice = check.get("advice")
        if advice:
            lines.append(f"    advice: {advice}")
    lines.append("")
    anomalies = report.get("anomalies") or []
    lines.append(f"anomalies ({len(anomalies)}):")
    if not anomalies:
        lines.append("  (none)")
    else:
        for anom in anomalies:
            lines.append(f"  - class={anom.get('class')}")
            if anom.get("message"):
                lines.append(f"    message: {anom.get('message')}")
            if anom.get("advice"):
                lines.append(f"    advice: {anom.get('advice')}")
    lines.append("")
    return "\n".join(lines)


def run_doctor(
    data: DataDir,
    config_path: Path,
    *,
    as_json: bool = False,
    now: str | None = None,
) -> int:
    try:
        generated_at = parse_now(now)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    report = build_report(data, Path(config_path), generated_at)
    if as_json:
        sys.stdout.write(format_json(report))
    else:
        sys.stdout.write(format_human(report))
    return int(report["exit_code"])
