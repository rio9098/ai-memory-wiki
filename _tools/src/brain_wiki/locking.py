"""Stdlib-only cross-process and re-entrant same-thread vault lock."""

from __future__ import annotations

import errno
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_POLL_INTERVAL_S = 0.02

_thread_locks_guard = threading.Lock()
_thread_locks: dict[Path, threading.RLock] = {}
_local = threading.local()


def _get_lock_path(vault_path: Path) -> Path:
    return Path(vault_path).expanduser().resolve() / "_index" / ".cache" / "vault.lock"


def _get_thread_rlock(lock_path: Path) -> threading.RLock:
    with _thread_locks_guard:
        rlock = _thread_locks.get(lock_path)
        if rlock is None:
            rlock = threading.RLock()
            _thread_locks[lock_path] = rlock
        return rlock


def _thread_depths() -> dict[Path, int]:
    depths = getattr(_local, "depths", None)
    if depths is None:
        depths = {}
        _local.depths = depths
    return depths


def _try_acquire_os_lock(fd: int) -> bool:
    if os.name == "nt":
        try:
            if os.fstat(fd).st_size == 0:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN) or isinstance(exc, PermissionError):
                return False
            raise
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise


def _release_os_lock(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def vault_lock(vault_path: Path, timeout: float = 10.0) -> Iterator[None]:
    """Acquire an exclusive cross-process lock on ``<vault>/_index/.cache/vault.lock``.

    Re-entrant within the same thread so nested ``VaultStore`` and ``Tier1Indexer``
    operations never self-deadlock.
    """
    lock_path = _get_lock_path(vault_path)
    deadline = time.monotonic() + max(timeout, 0.0)
    rlock = _get_thread_rlock(lock_path)

    if not rlock.acquire(timeout=max(timeout, 0.0)):
        raise TimeoutError(f"Timed out acquiring thread vault lock for {lock_path} after {timeout}s")

    depths = _thread_depths()
    current_depth = depths.get(lock_path, 0)
    if current_depth > 0:
        depths[lock_path] = current_depth + 1
        try:
            yield
        finally:
            depths[lock_path] -= 1
            rlock.release()
        return

    fd: int | None = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        while True:
            if _try_acquire_os_lock(fd):
                locked = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out acquiring vault lock {lock_path} after {timeout}s")
            time.sleep(min(_POLL_INTERVAL_S, remaining))

        depths[lock_path] = 1
        yield
    finally:
        if locked:
            depths.pop(lock_path, None)
            try:
                _release_os_lock(fd)  # type: ignore[arg-type]
            except OSError:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        rlock.release()
