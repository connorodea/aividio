import pytest

from video_studio.resolve_mutation_state import MutationEvent as Event
from video_studio.resolve_mutation_state import MutationStatus as Status
from video_studio.resolve_mutation_state import MutationTransition, transition


def test_uncertain_attempt_cannot_be_dispatched_again():
    assert transition(MutationTransition(Status.PREPARED, Event.DISPATCH)) == Status.DISPATCHED
    assert transition(MutationTransition(Status.DISPATCHED, Event.OUTCOME_UNKNOWN)) == Status.UNKNOWN
    with pytest.raises(ValueError, match="invalid mutation transition"):
        transition(MutationTransition(Status.UNKNOWN, Event.DISPATCH))


@pytest.mark.parametrize("start", [Status.DISPATCHED, Status.UNKNOWN])
@pytest.mark.parametrize(
    "event,expected",
    [
        (Event.CONFIRM_APPLIED, Status.APPLIED),
        (Event.CONFIRM_NOT_APPLIED, Status.NOT_APPLIED),
    ],
)
def test_final_outcome_requires_reconciliation_evidence(start, event, expected):
    with pytest.raises(ValueError, match="requires reconciliation evidence"):
        transition(MutationTransition(start, event))
    assert transition(MutationTransition(start, event, "verified worker readback")) == expected


@pytest.mark.parametrize("status", [Status.APPLIED, Status.NOT_APPLIED])
def test_final_attempt_cannot_be_dispatched_again(status):
    with pytest.raises(ValueError, match="invalid mutation transition"):
        transition(MutationTransition(status, Event.DISPATCH))


def test_status_strings_cannot_bypass_typed_states():
    with pytest.raises(ValueError, match="invalid mutation status"):
        transition(MutationTransition("prepared", Event.DISPATCH))
