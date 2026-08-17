from __future__ import annotations

import subprocess
from pathlib import Path


def expand_path(p: str) -> Path:
    return Path(p).expanduser()


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a command, raise on failure, return CompletedProcess."""
    res = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if res.returncode != 0:
        raise RuntimeError(
            f"cmd failed ({res.returncode}): {' '.join(cmd)}\n{res.stderr}"
        )
    return res
