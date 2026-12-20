"""Load role-backend config from a tiny YAML subset or equivalent JSON."""

from __future__ import annotations

import json
from pathlib import Path

from studio.constants import BACKEND_KINDS, EXIT_CONFIG, ROLES


class ConfigError(Exception):
    def __init__(self, message: str, exit_code: int = EXIT_CONFIG):
        super().__init__(message)
        self.exit_code = exit_code


def parse_simple_yaml(text: str) -> dict[str, str]:
    """Parse a minimal YAML subset: comments, blank lines, `key: value`.

    Values `null`, `Null`, `NULL`, `~`, and empty become the kind "null".
    Quoted strings are unquoted. No anchors, tags, multiline, or nested maps.
    """
    result: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ConfigError(f"YAML line {lineno}: expected 'key: value', got {raw!r}")
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            raise ConfigError(f"YAML line {lineno}: empty key")
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if val in ("", "null", "Null", "NULL", "~"):
            val = "null"
        result[key] = val
    return result


def normalize_backends(raw: dict) -> dict[str, str]:
    missing = [role for role in ROLES if role not in raw]
    if missing:
        raise ConfigError(f"config missing roles: {', '.join(missing)}")
    backends: dict[str, str] = {}
    for role in ROLES:
        kind = raw[role]
        if not isinstance(kind, str):
            kind = "null" if kind is None else str(kind)
        if kind not in BACKEND_KINDS:
            raise ConfigError(
                f"invalid backend for {role}: {kind!r} (want one of {', '.join(BACKEND_KINDS)})"
            )
        backends[role] = kind
    extra = sorted(set(raw) - set(ROLES))
    if extra:
        raise ConfigError(f"unknown config keys: {', '.join(extra)}")
    return backends


def load_role_backends(path: Path) -> dict[str, str]:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"config not found: {path}")
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON config: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError("JSON config must be an object")
    else:
        raw = parse_simple_yaml(text)
    return normalize_backends(raw)
