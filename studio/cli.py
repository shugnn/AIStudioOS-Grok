"""studio CLI: start / stop / status / authorize, plus tick and product-owned run."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from studio.authorize import authorize
from studio.configload import ConfigError, load_role_backends
from studio.constants import EXIT_CONFIG, EXIT_EMERGENCY_STOP, EXIT_OK, EXIT_USAGE
from studio.doctor import run_doctor
from studio.product_run import run_cycles, scheduler_view
from studio.scheduler import tick
from studio.state import DataDir, load_state, save_state, utc_now_iso

TASK_ROOT = Path(__file__).resolve().parent.parent


def _configure_stdio() -> None:
    """Use UTF-8 for stdio so a GBK Windows console cannot crash the CLI."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass

DEFAULT_CONFIG = TASK_ROOT / "config" / "role_backends.yaml"
DEFAULT_DATA = TASK_ROOT / "var"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="studio",
        description="studio control-plane CLI (P8–P15: multi-task directory load, isolation, concurrent jobs).",
    )
    parser.add_argument(
        "--data-dir",
        default=str(DEFAULT_DATA),
        help="state / events / artifacts directory (default: ./var)",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="alias of --data-dir (preferred). If both are set, --work-dir wins.",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help="role backend config (YAML subset or JSON)",
    )
    parser.add_argument(
        "--task-root",
        default=str(TASK_ROOT),
        help="task package root (config/, fixtures/)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("start", help="Start scheduler and run one tick")
    sub.add_parser("stop", help="Emergency-stop: refuse any later task-executing tick")
    sub.add_parser("status", help="Print status JSON to stdout")
    auth = sub.add_parser("authorize", help="Authorize a whitelist action and append an audit record")
    auth.add_argument("action", help="whitelist action (acknowledge | resume)")
    sub.add_parser("tick", help="Run one tick (refused during emergency stop)")
    run_p = sub.add_parser(
        "run",
        help="Product-owned scheduler: trigger N cycles with an interval (kill-safe)",
    )
    run_p.add_argument("--cycles", type=int, required=True, help="number of cycles (>= 1)")
    run_p.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="seconds to wait after each completed cycle except the last (default 1)",
    )
    run_p.add_argument(
        "--resume",
        action="store_true",
        help="resume from checkpoint; already-completed cycles are skipped (idempotent)",
    )
    run_p.add_argument(
        "--no-lock",
        action="store_true",
        dest="no_lock",
        help=(
            "explicit downgrade: skip the OS mutex and print a warning. "
            "Default refuses to start if this platform has no mutex backend. "
            "A living holder in the JSON lock is still rejected."
        ),
    )
    run_p.add_argument(
        "--jobs",
        type=int,
        default=1,
        help=(
            "max concurrent tasks in a cycle (default 1 = serial). "
            "Values >= 2 use in-process threads. Artifact SHA must match serial."
        ),
    )
    run_p.add_argument(
        "--simulate-stall",
        type=float,
        default=0.0,
        metavar="SEC",
        help=(
            "inject a logical host-stall of SEC seconds after the first cycle "
            "(advances the product clock; does not sleep SEC and does not hang "
            "the machine). Also accepted as STUDIO_SIMULATE_STALL_SEC."
        ),
    )
    ver = sub.add_parser(
        "verify",
        help="Independent verifier process: recompute fixture stats vs artifact; do not read worker receipts",
    )
    ver.add_argument("--task-id", default=None, help="task id (default: builtin task)")
    doc = sub.add_parser("doctor", help="Environment and runtime diagnostics")
    doc.add_argument("--json", action="store_true", help="print one JSON object to stdout")
    doc.add_argument(
        "--now",
        default=None,
        help="UTC timestamp for generated_at (YYYY-MM-DDTHH:MM:SSZ); makes output deterministic",
    )
    return parser


def _apply_backends(data: DataDir, state, config_path: Path) -> None:
    state.backends = load_role_backends(config_path)
    save_state(data, state)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return EXIT_OK
        return int(code) if code else EXIT_OK

    work = getattr(args, "work_dir", None) or args.data_dir
    data = DataDir(Path(work))
    task_root = Path(args.task_root)
    config_path = Path(args.config)

    # doctor is a read-only diagnostic. It must run even when the config is
    # missing/illegal, and it must not create or rewrite control-plane files.
    # Shared ensure() / _apply_backends would hide those cases and mutate state.
    if args.command == "doctor":
        return run_doctor(
            data,
            config_path,
            as_json=bool(getattr(args, "json", False)),
            now=getattr(args, "now", None),
        )

    if args.command == "verify":
        from studio.verify import run_verify

        return run_verify(task_root, data.root, getattr(args, "task_id", None))

    data.ensure()
    state = load_state(data)

    try:
        if args.command != "stop":
            # stop must work even if config is broken (fail-safe halt).
            _apply_backends(data, state, config_path)
            state = load_state(data)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code or EXIT_CONFIG

    if args.command == "status":
        status = state.to_status()
        status["product_scheduler"] = scheduler_view(data)
        try:
            from studio.taskload import load_tasks

            loaded = load_tasks(task_root)
            status["tasks"] = [
                {"task_id": t["task_id"], "input": t.get("input"), "source": t.get("_source")}
                for t in loaded
            ]
        except Exception as exc:  # noqa: BLE001 — status should still print
            status["tasks"] = []
            status["tasks_error"] = str(exc)
        summary_path = data.run_summary
        if summary_path.is_file():
            try:
                status["last_run"] = json.loads(summary_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                status["last_run"] = None
        json.dump(status, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return EXIT_OK

    if args.command == "stop":
        state.emergency_stop = True
        state.scheduler_running = False
        save_state(data, state)
        print("emergency_stop=true")
        return EXIT_OK

    if args.command == "authorize":
        return authorize(args.action, data, state)

    if args.command == "start":
        if state.emergency_stop:
            print("emergency stop is active; authorize resume first", file=sys.stderr)
            state.last_tick_utc = utc_now_iso()
            save_state(data, state)
            return EXIT_EMERGENCY_STOP
        state.scheduler_running = True
        save_state(data, state)
        return tick(data, state, task_root, require_running=True)

    if args.command == "tick":
        return tick(data, state, task_root, require_running=True)

    if args.command == "run":
        if state.emergency_stop:
            print("emergency stop is active; authorize resume first", file=sys.stderr)
            return EXIT_EMERGENCY_STOP
        return run_cycles(
            data,
            state,
            task_root,
            cycles=args.cycles,
            interval=args.interval,
            resume=bool(getattr(args, "resume", False)),
            allow_no_lock=bool(getattr(args, "no_lock", False)),
            jobs=int(getattr(args, "jobs", 1) or 1),
            simulate_stall=float(getattr(args, "simulate_stall", 0.0) or 0.0),
        )

    print(f"unknown command: {args.command}", file=sys.stderr)
    return EXIT_USAGE
