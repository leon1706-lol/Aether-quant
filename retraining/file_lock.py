"""A cross-process lock on a name (V6.7.3): `with exclusive_lock(path_key): ...` runs its body in one process at a time.

The trial ledger is appended to by every trial, and a parallel sweep appends from several processes at once; a lock file in the
system temp folder (never beside a tracked file) keeps each JSON line whole. Windows locks a byte with `msvcrt.locking`, everything
else uses `fcntl.flock`; both take the module as an argument so each is tested on every operating system.
"""

from __future__ import annotations

import hashlib
import importlib
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def _lock_windows(handle: Any, module: Any) -> None:
    handle.seek(0)
    module.locking(handle.fileno(), module.LK_NBLCK, 1)


def _unlock_windows(handle: Any, module: Any) -> None:
    handle.seek(0)
    module.locking(handle.fileno(), module.LK_UNLCK, 1)


def _lock_posix(handle: Any, module: Any) -> None:
    module.flock(handle.fileno(), module.LOCK_EX | module.LOCK_NB)


def _unlock_posix(handle: Any, module: Any) -> None:
    module.flock(handle.fileno(), module.LOCK_UN)


BACKENDS = {"win32": ("msvcrt", _lock_windows, _unlock_windows)}
DEFAULT_BACKEND = ("fcntl", _lock_posix, _unlock_posix)


def lock_path(key: str) -> Path:
    """The lock file for `key`, in the temp folder."""
    return Path(tempfile.gettempdir()) / "aq-locks" / f"{hashlib.sha1(key.encode('utf-8'), usedforsecurity=False).hexdigest()[:24]}.lock"


@contextmanager
def exclusive_lock(key: str, timeout: float = 120.0, poll: float = 0.05, *, platform: str | None = None, module: Any = None) -> Iterator[None]:
    """Holds the lock named `key` for the body; waits up to `timeout` seconds for another process to let go, then raises TimeoutError."""
    name, lock, unlock = BACKENDS.get(platform or sys.platform, DEFAULT_BACKEND)
    backend = module if module is not None else importlib.import_module(name)
    path = lock_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    deadline = time.monotonic() + timeout
    with path.open("r+b") as handle:
        while True:
            try:
                lock(handle, backend)
                break
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"lock {key!r} still held after {timeout:g}s") from error
                time.sleep(poll)
        try:
            yield
        finally:
            unlock(handle, backend)
