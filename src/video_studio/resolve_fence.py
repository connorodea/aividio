"""Cancellation handling for a future Resolve mutation worker."""

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass


class ResolveOutcomeUnknown(RuntimeError):
    """An operation ended without a result that establishes its outcome."""

    def __init__(self, message: str, *, cancellation_requested: bool = False):
        super().__init__(message)
        self.cancellation_requested = cancellation_requested


@dataclass(frozen=True)
class SettledOperation[T]:
    value: T
    cancellation_requested: bool


async def settle_before_cancellation[T](operation: Awaitable[T]) -> SettledOperation[T]:
    """Wait for a local operation after caller cancellation, then return its result.

    Caller cancellation does not cancel the underlying task. The caller must
    record the result durably before honoring ``cancellation_requested``. This
    helper does not hold a worker lock, persist an outcome, verify remote
    effects, or protect against a process crash or transport disconnect.
    """
    task = asyncio.ensure_future(operation)
    cancelled = False
    while True:
        try:
            return SettledOperation(await asyncio.shield(task), cancelled)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise ResolveOutcomeUnknown(
                    "Resolve operation was cancelled without a confirmed outcome", cancellation_requested=cancelled
                ) from exc
            cancelled = True
        except Exception as exc:
            raise ResolveOutcomeUnknown(
                "Resolve operation failed without a confirmed outcome", cancellation_requested=cancelled
            ) from exc
