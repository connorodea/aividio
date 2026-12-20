"""Cooperative local locking for workers sharing one Resolve instance."""

import errno
import fcntl
import math
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class ResolveLockError(RuntimeError):
    """Resolve's worker lock could not be acquired safely."""


@contextmanager
def resolve_worker_lock(path: Path, *, timeout: float = 10.0) -> Iterator[None]:
    """Hold a cooperative host-local lock while a worker uses a Resolve instance.

    All workers for an instance must use the same path in a trusted local
    directory that untrusted users cannot modify. This does
    not stop manual edits or processes that do not acquire the lock; it does
    not provide tenant authorization or distributed locking.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be a finite nonnegative number")
    if not hasattr(os, "O_NOFOLLOW"):
        raise ResolveLockError("safe lock files are unsupported on this platform")
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise ResolveLockError("cannot open Resolve worker lock") from exc
    acquired = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ResolveLockError("Resolve worker lock must be an owned regular file")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise ResolveLockError("cannot acquire Resolve worker lock") from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ResolveLockError("Resolve worker is busy") from exc
                time.sleep(min(remaining, 0.05))
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
