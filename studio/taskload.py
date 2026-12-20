"""Generic task-definition loader.

Loads every ``*.json`` file in ``config/tasks/`` (sorted by filename).
Task names and the file list are never hardcoded. If that directory is
missing or contains no valid task files, fall back to the single-task
file ``config/builtin_task.json`` (backward compatible).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TASKS_DIR = Path("config") / "tasks"
BUILTIN_TASK_FILE = Path("config") / "builtin_task.json"


class TaskLoadError(ValueError):
    """Raised when a task definition is missing or invalid."""


def load_task_file(path: Path) -> dict[str, Any]:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise TaskLoadError(f"invalid task JSON {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise TaskLoadError(f"{path} must be a JSON object")
    if "task_id" not in raw or "input" not in raw:
        raise TaskLoadError(f"{path} must contain task_id and input")
    task_id = raw["task_id"]
    if not isinstance(task_id, str) or not task_id.strip():
        raise TaskLoadError(f"{path}: task_id must be a non-empty string")
    if not isinstance(raw["input"], str) or not raw["input"]:
        raise TaskLoadError(f"{path}: input must be a non-empty string")
    raw["_source"] = path.as_posix()
    return raw


def iter_task_definition_paths(task_root: Path) -> list[Path]:
    """Return task JSON paths from ``config/tasks/``, or empty if none.

    The returned list is sorted by filename. No name is special-cased.
    """
    directory = Path(task_root) / TASKS_DIR
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() == ".json")


def load_builtin_task(task_root: Path) -> dict[str, Any]:
    path = Path(task_root) / BUILTIN_TASK_FILE
    if not path.is_file():
        raise TaskLoadError(f"builtin task not found: {path}")
    return load_task_file(path)


def load_tasks(task_root: Path) -> list[dict[str, Any]]:
    """Load all tasks. Directory wins when it has valid files; else builtin."""
    task_root = Path(task_root)
    loaded: list[dict[str, Any]] = []
    seen: dict[str, Path] = {}
    for path in iter_task_definition_paths(task_root):
        task = load_task_file(path)
        task_id = task["task_id"]
        if task_id in seen:
            raise TaskLoadError(
                f"duplicate task_id {task_id!r} in {path} and {seen[task_id]}"
            )
        seen[task_id] = path
        loaded.append(task)
    if loaded:
        return loaded
    return [load_builtin_task(task_root)]


def task_by_id(tasks: list[dict[str, Any]], task_id: str) -> dict[str, Any] | None:
    index = {task["task_id"]: task for task in tasks}
    return index.get(task_id)
