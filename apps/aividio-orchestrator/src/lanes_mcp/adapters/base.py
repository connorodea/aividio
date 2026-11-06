"""What every runtime adapter (vps now; mac, modal later) must provide."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from lanes_mcp.schemas import Lane


class AdapterError(RuntimeError):
    pass


@dataclass(frozen=True)
class Handle:
    runtime: str
    host: str | None
    ref: str  # systemd unit / pid / Modal app id
    attempt: int
    started_at: float
    log_path: str | None = None  # adapters without a log service (mac) point at their own file


class Adapter(Protocol):
    def start(self, lane: Lane, attempt: int) -> Handle: ...
    def alive(self, handle: Handle) -> bool: ...
    def logs(self, handle: Handle, n: int = 20) -> str: ...
    def stop(self, handle: Handle) -> None: ...
    def read(self, lane: Lane, relpath: str) -> str | None: ...
    def mtime(self, lane: Lane, relpath: str) -> float | None: ...
