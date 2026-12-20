"""Producer adapters. Slice 1 ships only DryRunProducer, which validates a brief and never renders or publishes.

The other names are declared so the API schema and idempotency checks are stable; they are not available in this
release and dispatching to them answers 422 (see service.dispatch).
"""

# The fields a brief must carry before any producer may accept it.
REQUIRED_BRIEF_FIELDS = (
    "commission_id",
    "approved_revision",
    "approved_revision_hash",
    "approval_decision_id",
    "channel_profile_id",
    "profile_version",
    "title",
    "hook",
    "production_mode",
    "outline",
    "visual_plan",
    "evidence_ids",
)

PRODUCER_NAMES = ("dry_run", "filmfusion_draft", "filmfusion_job", "animation_studio")


class AdapterRejected(Exception):
    """The producer refused the brief. The attempt is recorded as failed and no receipt is minted."""


class DryRunProducer:
    name = "dry_run"

    def accept(self, brief: dict) -> dict:
        missing = [f for f in REQUIRED_BRIEF_FIELDS if brief.get(f) in (None, "", [])]
        if missing:
            raise AdapterRejected(f"brief missing required fields: {missing}")
        # No downstream job exists in a dry run, so no job id is invented or shown.
        return {"status": "dry_run_validated", "dry_run": True}


AVAILABLE = {"dry_run": DryRunProducer}
