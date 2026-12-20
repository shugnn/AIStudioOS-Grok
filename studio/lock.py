"""Platform-conditional exclusive lock for the product scheduler.

POSIX uses fcntl.flock; Windows uses msvcrt.locking. Those modules are
imported only on the matching platform, so importing studio (and therefore
`python -m studio doctor|status|start|run`) must not raise ImportError on
Windows just because fcntl is Unix-only.

Default behavior never skips the OS mutex. If this platform has no backend,
acquisition fails closed unless the caller passed allow_no_lock (--no-lock),
which is an explicit downgrade and must print a warning. A missing lock is
never treated as permission to double-run.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

LockBackend = Literal["fcntl", "msvcrt", "none"]

NO_LOCK_WARNING = (
    "WARNING: --no-lock: OS mutual exclusion is disabled. "
    "A second studio run may execute in parallel. "
    "This is an explicit downgrade; default behavior refuses to hide that risk."
)

NO_BACKEND_ERROR = (
    "error: this platform has no OS mutex backend "
    "(POSIX: fcntl.flock; Windows: msvcrt.locking). "
    "Refusing to start a scheduler without mutual exclusion. "
    "Pass --no-lock to explicitly downgrade (double-run risk)."
)


def detect_lock_backend() -> LockBackend:
    if os.name == "posix":
        try:
            import fcntl  # noqa: F401

            return "fcntl"
        except ImportError:
            return "none"
    if os.name == "nt":
        try:
            import msvcrt  # noqa: F401

            return "msvcrt"
        except ImportError:
            return "none"
    return "none"


LOCK_BACKEND: LockBackend = detect_lock_backend()


def pid_is_alive(pid: int) -> bool:
    """Return True if pid looks like a living process.

    POSIX uses os.kill(pid, 0). Windows must not use os.kill: signal 0 is
    not a no-op there and can terminate the process. Windows uses OpenProcess
    + GetExitCodeProcess instead.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return _pid_is_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_is_alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    ERROR_ACCESS_DENIED = 5
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return kernel32.GetLastError() == ERROR_ACCESS_DENIED
    code = wintypes.DWORD()
    ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel32.CloseHandle(handle)
    if not ok:
        return False
    return code.value == STILL_ACTIVE


class HeldLock:
    """Process-lifetime exclusive lock. Released on close or process death."""

    def __init__(self, fd: int, backend: LockBackend):
        self.fd = fd
        self.backend = backend

    def release(self) -> None:
        if self.fd < 0:
            return
        try:
            if self.backend == "fcntl":
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_UN)
            elif self.backend == "msvcrt":
                import msvcrt

                os.lseek(self.fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = -1


class NullHeldLock:
    """Explicit --no-lock stand-in. Does not provide mutual exclusion."""

    backend: LockBackend = "none"

    def release(self) -> None:
        return


def try_acquire_exclusive(path: Path) -> HeldLock | None:
    """Non-blocking exclusive lock on path. None = already held or acquire failed."""
    backend = LOCK_BACKEND
    if backend == "none":
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(path), flags, 0o644)
    try:
        if backend == "fcntl":
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return HeldLock(fd, backend)
        if backend == "msvcrt":
            import msvcrt

            if os.fstat(fd).st_size < 1:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return HeldLock(fd, backend)
    except (BlockingIOError, OSError):
        os.close(fd)
        return None
    os.close(fd)
    return None


def open_run_mutex(path: Path, *, allow_no_lock: bool) -> HeldLock | NullHeldLock | None:
    """Acquire the OS mutex, or return a NullHeldLock when --no-lock is set.

    --no-lock is an explicit downgrade: skip the OS mutex and print a
    warning. product_run still applies the living-pid JSON check, which is
    racy without the OS mutex — that risk is what the warning states.
    When no backend exists and allow_no_lock is false, raises MutexUnavailable
    (fail closed). Returns None when the mutex is held / acquire failed.
    """
    if allow_no_lock:
        print(NO_LOCK_WARNING, file=sys.stderr)
        return NullHeldLock()
    if LOCK_BACKEND == "none":
        raise MutexUnavailable(NO_BACKEND_ERROR)
    return try_acquire_exclusive(path)


class MutexUnavailable(RuntimeError):
    """No OS mutex backend and --no-lock was not given."""


__all__ = [
    "LOCK_BACKEND",
    "HeldLock",
    "MutexUnavailable",
    "NO_BACKEND_ERROR",
    "NO_LOCK_WARNING",
    "NullHeldLock",
    "detect_lock_backend",
    "open_run_mutex",
    "pid_is_alive",
    "try_acquire_exclusive",
]
