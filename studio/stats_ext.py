"""Task-agnostic extra-stat plugin loader (P14).

This is a generic loader inside studio/, not a control-plane change to
cli.py / product_run.py / lock.py, and it does not branch on task_id or kind.

How a statistic is added (no control-plane edit):

1. Ship or install a plugin directory at ``plugins/stats/<name>/`` with
   ``plugin.json`` and a small ``compute.py``.
2. Declare the name in ``config/builtin_task.json`` (field ``extra_stats``)
   and/or in the optional declaration file ``config/stats.json``.

Core stats (byte_count, line_count, input_sha256, input_name) stay in
``studio.backends._fixture_stats``. This module only appends declared
extra keys. Missing or unsafe plugins fail loudly so a declared
``word_count`` cannot be silently omitted.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any, Callable

SAFE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
PLUGIN_SUBDIR = Path("plugins") / "stats"
STATS_DECLARATION = Path("config") / "stats.json"
BUILTIN_TASK = Path("config") / "builtin_task.json"


class StatsExtError(Exception):
    """Raised when a declared extra stat cannot be loaded or computed."""


def find_task_root(input_path: Path) -> Path | None:
    """Walk parents of the input fixture looking for a task-package marker.

    A package is identified by ``config/builtin_task.json`` or a ``config/tasks/``
    directory. No task filename is special-cased.
    """
    cur = Path(input_path).resolve().parent
    for _ in range(12):
        if (cur / BUILTIN_TASK).is_file() or (cur / Path("config") / "tasks").is_dir():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _read_json_object(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise StatsExtError(f"{path} must be a JSON object")
    return raw


def _as_name_list(value: Any, source: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise StatsExtError(f"{source}: extra_stats must be a list of strings")
    names: list[str] = []
    seen: set[str] = set()
    for name in value:
        if name in seen:
            continue
        if not SAFE_NAME.match(name):
            raise StatsExtError(f"{source}: invalid extra stat name {name!r}")
        names.append(name)
        seen.add(name)
    return names


def declared_extra_stats(task_root: Path, task: dict[str, Any] | None = None) -> list[str]:
    """Union of extra_stats from config/stats.json then the active task file.

    When *task* is provided, its ``extra_stats`` field is used (directory-loaded
    tasks included). When *task* is omitted, fall back to ``config/builtin_task.json``
    (P14 compatibility). This is field-driven, not task_id / kind driven.
    """
    names: list[str] = []
    seen: set[str] = set()
    decl = task_root / STATS_DECLARATION
    if decl.is_file():
        payload = _read_json_object(decl)
        for name in _as_name_list(payload.get("extra_stats"), str(decl)):
            if name not in seen:
                names.append(name)
                seen.add(name)
    if task is not None:
        source = str(task.get("_source") or "task.extra_stats")
        for name in _as_name_list(task.get("extra_stats"), source):
            if name not in seen:
                names.append(name)
                seen.add(name)
        return names
    task_path = task_root / BUILTIN_TASK
    if task_path.is_file():
        payload = _read_json_object(task_path)
        for name in _as_name_list(payload.get("extra_stats"), str(task_path)):
            if name not in seen:
                names.append(name)
                seen.add(name)
    return names


def _load_compute(plugin_dir: Path, name: str) -> tuple[str, Callable[..., Any]]:
    meta_path = plugin_dir / "plugin.json"
    if not meta_path.is_file():
        raise StatsExtError(
            f"extra stat {name!r} is declared but plugin.json is missing at {plugin_dir}"
        )
    meta = _read_json_object(meta_path)
    plugin_name = meta.get("name", name)
    stat_key = meta.get("stat_key", plugin_name)
    if plugin_name != name and stat_key != name:
        raise StatsExtError(
            f"plugin at {plugin_dir} does not match declared name {name!r} "
            f"(name={plugin_name!r}, stat_key={stat_key!r})"
        )
    if not isinstance(stat_key, str) or not SAFE_NAME.match(stat_key):
        raise StatsExtError(f"{meta_path}: invalid stat_key {stat_key!r}")
    entry_name = meta.get("entry", "compute.py")
    func_name = meta.get("function", "compute")
    if not isinstance(entry_name, str) or "/" in entry_name or "\\" in entry_name or entry_name in {".", ".."}:
        raise StatsExtError(f"{meta_path}: invalid entry {entry_name!r}")
    if not isinstance(func_name, str) or not SAFE_NAME.match(func_name):
        raise StatsExtError(f"{meta_path}: invalid function {func_name!r}")
    plugin_root = plugin_dir.resolve()
    entry = (plugin_dir / entry_name).resolve()
    try:
        entry.relative_to(plugin_root)
    except ValueError as exc:
        raise StatsExtError(f"{meta_path}: entry escapes plugin directory") from exc
    if not entry.is_file():
        raise StatsExtError(f"plugin {name!r} entry not found: {entry}")
    spec = importlib.util.spec_from_file_location(f"studio_stat_plugin_{name}", entry)
    if spec is None or spec.loader is None:
        raise StatsExtError(f"unable to load plugin {name!r} from {entry}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    func = getattr(module, func_name, None)
    if not callable(func):
        raise StatsExtError(f"plugin {name!r} has no callable {func_name} in {entry.name}")
    return stat_key, func


def _validate_value(name: str, value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return value
    raise StatsExtError(f"plugin {name!r} returned a non-JSON-scalar value: {type(value).__name__}")


def apply_extra_stats(
    input_path: Path,
    raw: bytes,
    text: str,
    stats: dict[str, Any],
    task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append declared extra stats to *stats* in place and return it."""
    task_root = find_task_root(input_path)
    if task_root is None:
        return stats
    declared = declared_extra_stats(task_root, task)
    if not declared:
        return stats
    for name in declared:
        plugin_dir = task_root / PLUGIN_SUBDIR / name
        if not plugin_dir.is_dir():
            raise StatsExtError(
                f"extra stat {name!r} is declared but the plugin is not installed at "
                f"{PLUGIN_SUBDIR.as_posix()}/{name}/ (copy it from plugins/bundled/stats/{name}/)"
            )
        key, func = _load_compute(plugin_dir, name)
        try:
            value = func(raw, text)
        except StatsExtError:
            raise
        except Exception as exc:  # noqa: BLE001 — surface plugin failures clearly
            raise StatsExtError(f"plugin {name!r} failed: {exc}") from exc
        stats[key] = _validate_value(name, value)
    return stats
