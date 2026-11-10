"""Commissioning state machine: runs, concept revisions, review decisions, briefs and dry-run handoff.

Invariants (from the Spectanda VCA-WP001 contract, ported):
- A decision is bound to (revision, content_hash) and the revision must be the commission's current, ready_for_review
  revision. Anything else is a Conflict (HTTP 409).
- Repeating an identical decision returns the stored decision (idempotent). A different decision on a decided
  revision is a Conflict.
- Revising never mutates a revision: the old one becomes superseded and revision N+1 is a draft, limited to
  REVISABLE_FIELDS; evidence citations carry over unchanged.
- Approval materializes a brief hashed over its payload. The brief always has publication_authorized=False.
- Dispatch needs an approved commission whose current brief_hash matches. Idempotency-Key is scoped per tenant.

Every query filters on tenant_id. Mutations lock the commission row first so decisions and dispatches on one
commission are serialized.
"""

import uuid
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio import channels
from video_studio.commissioning import fixtures
from video_studio.commissioning.hashing import content_hash
from video_studio.commissioning.producers import AVAILABLE, AdapterRejected
from video_studio.db import (
    Commission,
    CommissionBrief,
    CommissionDecision,
    CommissionHandoffAttempt,
    CommissioningEvidenceItem,
    CommissioningEvidenceSnapshot,
    CommissioningRun,
    CommissionReceipt,
    CommissionRevision,
)

DECISION_STATUS = {"approve": "approved", "revise": "superseded", "reject": "rejected", "defer": "deferred"}
REVISABLE_FIELDS = frozenset(
    {"title", "hook", "angle", "outline", "visual_plan", "production_mode", "target_length_seconds"}
)
PRODUCTION_MODES = ("filmfusion", "animation")
PLANNER_MODE = "deterministic"
SYNTHETIC_ASSUMPTION = "Evidence is synthetic fixture data; no live channel analytics were observed."


class CommissioningError(Exception):
    """Base class. Routes map each subclass to one HTTP status."""


class NotFound(CommissioningError):
    pass


class Conflict(CommissioningError):
    pass


class Invalid(CommissioningError):
    pass


class ProducerUnavailable(CommissioningError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def _plain_actor(actor: str) -> str:
    """The audit row stores the API key id; users see a plain label instead."""
    return "you" if actor.startswith("api_key") else actor


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _citation(item: dict) -> dict:
    return {
        "evidence_id": item["evidence_id"],
        "classification": item["classification"],
        "kind": item["kind"],
        "source": item["source"],
        "summary": item["summary"],
        "content_hash": content_hash(fixtures.canonical_item(item)),
    }


def _points(items: list[dict]) -> int:
    return sum(i["metric"]["signal_points"] for i in items)


def build_slate(items: list[dict], requested_count: int) -> list[dict]:
    """Rank the topics that meet MIN_SUPPORT by summed signal points. Never pads with unsupported topics."""
    by_topic: dict[str, list[dict]] = {}
    for item in items:
        by_topic.setdefault(item["topic_key"], []).append(item)
    supported = [
        (topic, its) for topic, its in by_topic.items() if len(its) >= fixtures.MIN_SUPPORT and topic in fixtures.TOPICS
    ]
    supported.sort(key=lambda t: (-_points(t[1]), t[0]))
    slate = []
    for rank, (topic, its) in enumerate(supported[:requested_count], start=1):
        spec = fixtures.TOPICS[topic]
        slate.append(
            {
                "topic_key": topic,
                "rank": rank,
                "score": _points(its),
                "title": spec["title"],
                "hook": spec["hook"],
                "angle": spec["angle"],
                "format": spec["format"],
                "production_mode": "filmfusion",
                "target_length_seconds": spec["target_length_seconds"],
                "outline": list(spec["outline"]),
                "visual_plan": list(spec["visual_plan"]),
                "asset_requirements": list(spec["asset_requirements"]),
                "cta": spec["cta"],
                "estimated_cost_usd": spec["estimated_cost_usd"],
                "why_now": (
                    f"Ordered by {_points(its)} synthetic signal points from {len(its)} items. "
                    "This ranks editorial priority only and predicts no outcome."
                ),
                "evidence_ids": [i["evidence_id"] for i in its],
                "evidence_citations": [_citation(i) for i in its],
                "confidence": "synthetic_only",
                "assumptions": [SYNTHETIC_ASSUMPTION],
            }
        )
    return slate


def build_shortfall(items: list[dict], requested_count: int, produced: int, slate: list[dict]) -> dict | None:
    if produced >= requested_count:
        return None
    counts = Counter(i["topic_key"] for i in items)
    produced_topics = {c["topic_key"] for c in slate}
    unsupported = [
        {
            "topic_key": topic,
            "supporting_items": counts.get(topic, 0),
            "reason": (
                "no evidence items"
                if counts.get(topic, 0) == 0
                else f"{counts[topic]} evidence item(s); at least {fixtures.MIN_SUPPORT} required"
            ),
        }
        for topic in fixtures.TOPICS
        if topic not in produced_topics
    ]
    return {
        "requested_count": requested_count,
        "produced_count": produced,
        "shortfall_count": requested_count - produced,
        "minimum_support_per_concept": fixtures.MIN_SUPPORT,
        "reason": f"only {produced} of {requested_count} topics have at least {fixtures.MIN_SUPPORT} supporting "
        "evidence items; no concepts were invented to fill the gap",
        "unsupported_candidates": unsupported,
    }


class CommissioningService:
    def __init__(self, db: Session, *, actor: str = "api_key") -> None:
        self.db = db
        self.actor = actor

    # ---- lookups ------------------------------------------------------------------------

    def _lock(self, tenant_id: uuid.UUID, commission_id: uuid.UUID) -> Commission:
        row = self.db.execute(
            select(Commission)
            .where(Commission.tenant_id == tenant_id, Commission.id == commission_id)
            .with_for_update()
        ).scalar_one_or_none()
        if row is None:
            raise NotFound("commission not found")
        return row

    def _commission(self, tenant_id: uuid.UUID, commission_id: uuid.UUID) -> Commission:
        row = self.db.execute(
            select(Commission).where(Commission.tenant_id == tenant_id, Commission.id == commission_id)
        ).scalar_one_or_none()
        if row is None:
            raise NotFound("commission not found")
        return row

    def _revision(self, tenant_id: uuid.UUID, commission_id: uuid.UUID, revision: int) -> CommissionRevision | None:
        return self.db.execute(
            select(CommissionRevision).where(
                CommissionRevision.tenant_id == tenant_id,
                CommissionRevision.commission_id == commission_id,
                CommissionRevision.revision == revision,
            )
        ).scalar_one_or_none()

    def _brief(self, tenant_id: uuid.UUID, commission_id: uuid.UUID, revision: int) -> CommissionBrief | None:
        return self.db.execute(
            select(CommissionBrief).where(
                CommissionBrief.tenant_id == tenant_id,
                CommissionBrief.commission_id == commission_id,
                CommissionBrief.revision == revision,
            )
        ).scalar_one_or_none()

    # ---- views --------------------------------------------------------------------------

    @staticmethod
    def _revision_view(rev: CommissionRevision) -> dict:
        return {
            "commission_id": str(rev.commission_id),
            "revision": rev.revision,
            "status": rev.status,
            "content_hash": rev.content_hash,
            "payload": rev.payload,
            "created_at": _iso(rev.created_at),
        }

    @staticmethod
    def _decision_view(dec: CommissionDecision) -> dict:
        return {
            "decision_id": str(dec.id),
            "commission_id": str(dec.commission_id),
            "revision": dec.revision,
            "decision": dec.decision,
            "content_hash": dec.content_hash,
            "changes": dec.changes,
            "notes": dec.notes,
            "actor": _plain_actor(dec.actor),
            "created_at": _iso(dec.created_at),
        }

    @staticmethod
    def _brief_view(brief: CommissionBrief) -> dict:
        return {
            "brief_id": str(brief.id),
            "commission_id": str(brief.commission_id),
            "revision": brief.revision,
            "revision_hash": brief.revision_hash,
            "decision_id": str(brief.decision_id),
            "brief_hash": brief.brief_hash,
            "payload": brief.payload,
            "created_at": _iso(brief.created_at),
        }

    @staticmethod
    def _receipt_view(receipt: CommissionReceipt) -> dict:
        return {"receipt_id": str(receipt.id), **receipt.payload, "created_at": _iso(receipt.created_at)}

    def _summary(self, c: Commission) -> dict:
        rev = self._revision(c.tenant_id, c.id, c.current_revision)
        return {
            "commission_id": str(c.id),
            "run_id": str(c.run_id),
            "channel_profile_id": str(c.channel_profile_id),
            "profile_version": c.profile_version,
            "topic_key": c.topic_key,
            "status": c.status,
            "current_revision": c.current_revision,
            "revision": self._revision_view(rev),
            "created_at": _iso(c.created_at),
            "updated_at": _iso(c.updated_at),
        }

    # ---- runs ---------------------------------------------------------------------------

    def start_run(
        self, tenant_id: uuid.UUID, *, channel_profile_id: uuid.UUID, fixture_id: str, requested_count: int
    ) -> dict:
        profile = channels.owned(self.db, tenant_id, channel_profile_id)
        if profile is None:
            raise NotFound("channel not found")
        if fixture_id not in fixtures.FIXTURES:
            raise Invalid(f"unknown fixture {fixture_id!r}")
        version = channels.current_version(self.db, profile)
        items = fixtures.FIXTURES[fixture_id]
        now = _now()

        snapshot = CommissioningEvidenceSnapshot(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            channel_profile_id=profile.id,
            source_kind="synthetic_fixture",
            fixture_id=fixture_id,
            freshness_status="synthetic",
            content_hash=content_hash([fixtures.canonical_item(i) for i in items]),
            created_at=now,
        )
        self.db.add(snapshot)
        self.db.flush()  # FK parents first: the ORM has no relationships to order these inserts
        for item in items:
            self.db.add(
                CommissioningEvidenceItem(
                    tenant_id=tenant_id,
                    snapshot_id=snapshot.id,
                    external_key=item["evidence_id"],
                    topic_key=item["topic_key"],
                    classification=item["classification"],
                    kind=item["kind"],
                    source=item["source"],
                    summary=item["summary"],
                    metric=item["metric"],
                    content_hash=content_hash(fixtures.canonical_item(item)),
                    created_at=now,
                )
            )

        self.db.flush()
        slate = build_slate(items, requested_count)
        shortfall = build_shortfall(items, requested_count, len(slate), slate)
        run = CommissioningRun(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            channel_profile_id=profile.id,
            profile_version=version.version,
            profile_content_hash=content_hash(version.config),
            snapshot_id=snapshot.id,
            requested_count=requested_count,
            produced_count=len(slate),
            shortfall=shortfall,
            planner_mode=PLANNER_MODE,
            created_at=now,
        )
        self.db.add(run)
        self.db.flush()
        commissions = []
        for concept in slate:
            cid = uuid.uuid4()
            self.db.add(
                Commission(
                    id=cid,
                    tenant_id=tenant_id,
                    run_id=run.id,
                    channel_profile_id=profile.id,
                    profile_version=version.version,
                    topic_key=concept["topic_key"],
                    status="ready_for_review",
                    current_revision=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            self.db.flush()  # the revision below references this commission
            payload = {
                **concept,
                "commission_id": str(cid),
                "revision": 1,
                "channel_profile_id": str(profile.id),
                "profile_version": version.version,
            }
            self.db.add(
                CommissionRevision(
                    tenant_id=tenant_id,
                    commission_id=cid,
                    revision=1,
                    status="ready_for_review",
                    payload=payload,
                    content_hash=content_hash(payload),
                    created_at=now,
                )
            )
            commissions.append(cid)
        self.db.commit()

        views = [self._summary(self._commission(tenant_id, cid)) for cid in commissions]
        return {
            "run_id": str(run.id),
            "channel_profile_id": str(profile.id),
            "profile_version": version.version,
            "profile_content_hash": run.profile_content_hash,
            "snapshot_id": str(snapshot.id),
            "source_kind": snapshot.source_kind,
            "fixture_id": fixture_id,
            "synthetic": True,
            "planner_mode": PLANNER_MODE,
            "requested_count": requested_count,
            "produced_count": len(slate),
            "shortfall": shortfall,
            "commissions": views,
        }

    # ---- reads --------------------------------------------------------------------------

    def list_commissions(
        self, tenant_id: uuid.UUID, *, run_id: uuid.UUID | None = None, status: str | None = None
    ) -> list[dict]:
        q = select(Commission).where(Commission.tenant_id == tenant_id)
        if run_id is not None:
            q = q.where(Commission.run_id == run_id)
        if status is not None:
            q = q.where(Commission.status == status)
        rows = self.db.execute(q.order_by(Commission.created_at, Commission.topic_key)).scalars().all()
        return [self._summary(c) for c in rows]

    def get_commission(self, tenant_id: uuid.UUID, commission_id: uuid.UUID) -> dict:
        c = self._commission(tenant_id, commission_id)
        view = self._summary(c)
        revisions = self.db.execute(
            select(CommissionRevision)
            .where(CommissionRevision.tenant_id == tenant_id, CommissionRevision.commission_id == c.id)
            .order_by(CommissionRevision.revision)
        ).scalars()
        decisions = self.db.execute(
            select(CommissionDecision)
            .where(CommissionDecision.tenant_id == tenant_id, CommissionDecision.commission_id == c.id)
            .order_by(CommissionDecision.revision)
        ).scalars()
        view["revisions"] = [self._revision_view(r) for r in revisions]
        view["decisions"] = [self._decision_view(d) for d in decisions]
        brief = self._brief(tenant_id, c.id, c.current_revision)
        view["brief"] = self._brief_view(brief) if brief else None
        return view

    # ---- review -------------------------------------------------------------------------

    def decide(
        self,
        tenant_id: uuid.UUID,
        commission_id: uuid.UUID,
        *,
        decision: str,
        revision: int,
        content_hash_: str,
        notes: str,
        changes: dict | None,
    ) -> tuple[dict, bool]:
        """Returns (decision view, created). created=False is an identical replay."""
        if decision not in DECISION_STATUS:
            raise Invalid(f"unknown decision {decision!r}")
        if decision == "revise" and not changes:
            raise Invalid("revise requires changes")
        if decision != "revise" and changes:
            raise Invalid("changes are only accepted with decision 'revise'")
        if changes and set(changes) - REVISABLE_FIELDS:
            raise Invalid(f"fields not revisable: {sorted(set(changes) - REVISABLE_FIELDS)}")

        c = self._lock(tenant_id, commission_id)
        earlier = (
            self.db.execute(
                select(CommissionDecision)
                .where(
                    CommissionDecision.tenant_id == tenant_id,
                    CommissionDecision.commission_id == c.id,
                    CommissionDecision.revision == revision,
                )
                .order_by(CommissionDecision.created_at)
            )
            .scalars()
            .all()
        )
        for prior in earlier:
            if prior.decision == decision and prior.content_hash == content_hash_ and prior.changes == changes:
                return self._decision_view_full(prior), False
        # A defer parks a revision and leaves it open. Any other decision is final for that revision.
        if any(d.decision != "defer" for d in earlier):
            raise Conflict("revision is already decided with a different decision")
        if revision != c.current_revision:
            raise Conflict(f"revision {revision} is stale; the current revision is {c.current_revision}")
        rev = self._revision(tenant_id, c.id, revision)
        if rev is None or rev.content_hash != content_hash_:
            raise Conflict("content_hash does not match the current revision")
        if rev.status not in ("ready_for_review", "deferred"):
            raise Conflict(f"revision status is {rev.status}, not ready_for_review or deferred")

        now = _now()
        dec = CommissionDecision(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            commission_id=c.id,
            revision=revision,
            content_hash=content_hash_,
            decision=decision,
            actor=self.actor,
            notes=notes,
            changes=changes,
            created_at=now,
        )
        self.db.add(dec)
        rev.status = DECISION_STATUS[decision]
        if decision == "approve":
            self.db.flush()
            self.db.add(self._materialize_brief(c, rev, dec, now))
            c.status = "approved"
        elif decision == "revise":
            assert changes is not None  # guarded above
            new_payload = {**rev.payload, **changes, "revision": revision + 1, "revised_from": revision}
            self.db.add(
                CommissionRevision(
                    tenant_id=tenant_id,
                    commission_id=c.id,
                    revision=revision + 1,
                    status="draft",
                    payload=new_payload,
                    content_hash=content_hash(new_payload),
                    created_at=now,
                )
            )
            c.current_revision = revision + 1
            c.status = "draft"
        else:
            c.status = DECISION_STATUS[decision]
        c.updated_at = now
        self.db.commit()
        return self._decision_view_full(dec), True

    def _decision_view_full(self, dec: CommissionDecision) -> dict:
        view = self._decision_view(dec)
        if dec.decision == "revise":
            nxt = self._revision(dec.tenant_id, dec.commission_id, dec.revision + 1)
            view["new_revision"] = self._revision_view(nxt) if nxt else None
        return view

    def submit_revision(self, tenant_id: uuid.UUID, commission_id: uuid.UUID, revision: int) -> dict:
        c = self._lock(tenant_id, commission_id)
        if revision != c.current_revision:
            raise Conflict("only the current revision can be submitted")
        rev = self._revision(tenant_id, c.id, revision)
        if rev is None or rev.status != "draft":
            raise Conflict(f"revision status is {rev.status if rev else 'missing'}, not draft")
        rev.status = "ready_for_review"
        c.status = "ready_for_review"
        c.updated_at = _now()
        self.db.commit()
        return self._revision_view(rev)

    def _materialize_brief(self, c: Commission, rev: CommissionRevision, dec: CommissionDecision, now: datetime):
        content = rev.payload
        payload = {
            "commission_id": str(c.id),
            "approved_revision": rev.revision,
            "approved_revision_hash": rev.content_hash,
            "approval_decision_id": str(dec.id),
            "channel_profile_id": str(c.channel_profile_id),
            "profile_version": c.profile_version,
            "title": content["title"],
            "hook": content["hook"],
            "angle": content["angle"],
            "format": content["format"],
            "production_mode": content["production_mode"],
            "target_length_seconds": content["target_length_seconds"],
            "outline": content["outline"],
            "visual_plan": content["visual_plan"],
            "asset_requirements": content["asset_requirements"],
            "cta": content["cta"],
            "estimated_cost_usd": content["estimated_cost_usd"],
            "evidence_ids": content["evidence_ids"],
            "evidence_citations": content["evidence_citations"],
            "confidence": content["confidence"],
            "assumptions": content["assumptions"],
            "publication_authorized": False,
        }
        return CommissionBrief(
            id=uuid.uuid4(),
            tenant_id=c.tenant_id,
            commission_id=c.id,
            revision=rev.revision,
            revision_hash=rev.content_hash,
            decision_id=dec.id,
            payload=payload,
            brief_hash=content_hash(payload),
            created_at=now,
        )

    def get_brief(self, tenant_id: uuid.UUID, commission_id: uuid.UUID) -> dict:
        c = self._commission(tenant_id, commission_id)
        if c.status not in ("approved", "dispatched"):
            raise Conflict(f"commission is {c.status}; only an approved commission has a brief")
        brief = self._brief(tenant_id, c.id, c.current_revision)
        if brief is None:
            raise Conflict("current revision has no brief")
        return self._brief_view(brief)

    # ---- handoff ------------------------------------------------------------------------

    def dispatch(
        self,
        tenant_id: uuid.UUID,
        commission_id: uuid.UUID,
        *,
        producer: str,
        brief_hash: str,
        idempotency_key: str,
    ) -> tuple[dict, bool]:
        """Returns (receipt view, created). created=False is a replay of the same Idempotency-Key."""
        # Request validation first: a producer this release does not ship is refused whatever the commission state.
        adapter_cls = AVAILABLE.get(producer)
        if adapter_cls is None:
            raise ProducerUnavailable(f"producer {producer!r} is not available in this release")
        c = self._lock(tenant_id, commission_id)
        prior = self.db.execute(
            select(CommissionHandoffAttempt).where(
                CommissionHandoffAttempt.tenant_id == tenant_id,
                CommissionHandoffAttempt.idempotency_key == idempotency_key,
            )
        ).scalar_one_or_none()
        if prior is not None:
            same = prior.commission_id == c.id and prior.producer == producer and prior.brief_hash == brief_hash
            if not same:
                raise Conflict("Idempotency-Key was already used for a different dispatch")
            if prior.status == "failed":
                raise AdapterRejected(prior.error or "producer rejected the brief")
            receipt = self.db.get(CommissionReceipt, prior.receipt_id)
            return self._receipt_view(receipt), False

        if c.status != "approved":
            raise Conflict(f"commission is {c.status}; only an approved commission can be dispatched")
        brief = self._brief(tenant_id, c.id, c.current_revision)
        if brief is None:
            raise Conflict("current revision is not approved; cannot dispatch")
        if brief.brief_hash != brief_hash:
            raise Conflict("brief_hash does not match the current approved brief")

        now = _now()
        try:
            acceptance = adapter_cls().accept(brief.payload)
        except AdapterRejected as exc:
            self.db.add(
                CommissionHandoffAttempt(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    commission_id=c.id,
                    brief_id=brief.id,
                    brief_hash=brief_hash,
                    producer=producer,
                    status="failed",
                    receipt_id=None,
                    error=str(exc),
                    created_at=now,
                )
            )
            self.db.commit()
            raise

        receipt_id = uuid.uuid4()
        payload = {
            "receipt_id": str(receipt_id),
            "commission_id": str(c.id),
            "brief_id": str(brief.id),
            "brief_hash": brief_hash,
            "approved_revision": brief.revision,
            "approved_revision_hash": brief.revision_hash,
            "approval_decision_id": str(brief.decision_id),
            "producer": producer,
            "publication_invoked": False,
            **acceptance,
        }
        receipt = CommissionReceipt(
            id=receipt_id,
            tenant_id=tenant_id,
            commission_id=c.id,
            brief_id=brief.id,
            brief_hash=brief_hash,
            producer=producer,
            status=acceptance["status"],
            payload=payload,
            created_at=now,
        )
        self.db.add(receipt)
        self.db.flush()  # the attempt references the receipt
        self.db.add(
            CommissionHandoffAttempt(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                commission_id=c.id,
                brief_id=brief.id,
                brief_hash=brief_hash,
                producer=producer,
                status="succeeded",
                receipt_id=receipt_id,
                error=None,
                created_at=now,
            )
        )
        c.status = "dispatched"
        c.updated_at = now
        try:
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise Conflict("Idempotency-Key was used by a concurrent dispatch; retry with the same key") from exc
        return self._receipt_view(receipt), True

    def get_receipt(self, tenant_id: uuid.UUID, receipt_id: uuid.UUID) -> dict:
        receipt = self.db.execute(
            select(CommissionReceipt).where(
                CommissionReceipt.tenant_id == tenant_id, CommissionReceipt.id == receipt_id
            )
        ).scalar_one_or_none()
        if receipt is None:
            raise NotFound("receipt not found")
        return self._receipt_view(receipt)
