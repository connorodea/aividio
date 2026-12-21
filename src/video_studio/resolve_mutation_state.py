"""Fail-closed state rules for a single Resolve mutation attempt.

These pure rules do not persist state or execute operations. The existing job
service must store transitions atomically and scope each record to its tenant.
"""

from dataclasses import dataclass
from enum import StrEnum


class MutationStatus(StrEnum):
    PREPARED = "prepared"
    DISPATCHED = "dispatched"
    UNKNOWN = "unknown"
    APPLIED = "applied"
    NOT_APPLIED = "not_applied"


class MutationEvent(StrEnum):
    DISPATCH = "dispatch"
    CONFIRM_APPLIED = "confirm_applied"
    OUTCOME_UNKNOWN = "outcome_unknown"
    CONFIRM_NOT_APPLIED = "confirm_not_applied"


@dataclass(frozen=True)
class MutationTransition:
    status: MutationStatus
    event: MutationEvent
    evidence: str | None = None


def transition(item: MutationTransition) -> MutationStatus:
    """Reject duplicate dispatch and require evidence for a definite outcome.

    Callers must persist DISPATCHED before contacting Resolve. A lost response
    is UNKNOWN until reconciliation finds reliable operation-specific evidence.
    Caller-supplied evidence is not verified by this function.
    """
    edges = {
        (MutationStatus.PREPARED, MutationEvent.DISPATCH): MutationStatus.DISPATCHED,
        (MutationStatus.DISPATCHED, MutationEvent.OUTCOME_UNKNOWN): MutationStatus.UNKNOWN,
        (MutationStatus.DISPATCHED, MutationEvent.CONFIRM_APPLIED): MutationStatus.APPLIED,
        (MutationStatus.DISPATCHED, MutationEvent.CONFIRM_NOT_APPLIED): MutationStatus.NOT_APPLIED,
        (MutationStatus.UNKNOWN, MutationEvent.CONFIRM_APPLIED): MutationStatus.APPLIED,
        (MutationStatus.UNKNOWN, MutationEvent.CONFIRM_NOT_APPLIED): MutationStatus.NOT_APPLIED,
    }
    if not isinstance(item.status, MutationStatus) or not isinstance(item.event, MutationEvent):
        raise ValueError("invalid mutation status or event")
    result = edges.get((item.status, item.event))
    if result is None:
        raise ValueError("invalid mutation transition")
    if result in {MutationStatus.APPLIED, MutationStatus.NOT_APPLIED} and (
        not isinstance(item.evidence, str) or not item.evidence.strip()
    ):
        raise ValueError("a definite outcome requires reconciliation evidence")
    return result
