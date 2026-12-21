"""Atomic publication for local media projects."""

import os
import sys
from pathlib import Path


def publish_project(staged: Path, destination: Path) -> None:
    """Publish the full directory in one step, including when another process creates an empty destination."""
    if os.name == "nt":
        # Windows rename already fails if the destination exists.
        staged.rename(destination)
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    src, dest = os.fsencode(staged), os.fsencode(destination)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dest, 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dest, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError("This platform does not support exclusive directory publication")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)
