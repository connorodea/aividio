"""What each tenant used of the studio, one row per charge, kept for billing.

The kinds: media_minutes (minutes of audio or video a job read or made), renders (files rendered), images (pictures an
animated video made), animated_minutes (minutes of video the generator made), tts_chars (characters spoken by a text to
speech voice). Rows are written once, when a job succeeds, and never changed.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.db import StudioUsage, utcnow

UNITS = {
    "media_minutes": "minute",
    "renders": "file",
    "images": "image",
    "animated_minutes": "minute",
    "tts_chars": "character",
}


def charge(kind: str, quantity: float) -> dict:
    return {"kind": kind, "quantity": round(float(quantity), 4), "unit": UNITS[kind]}


def minutes(duration_ms: int) -> float:
    return duration_ms / 60_000


def record(
    db: Session, tenant_id: uuid.UUID, charges: list[dict], job_id: uuid.UUID, project_id: uuid.UUID | None
) -> int:
    """Write a job's charges once: a job that already has rows (it ran twice) adds none. Returns rows written."""
    if db.scalar(select(func.count()).select_from(StudioUsage).where(StudioUsage.job_id == job_id)):
        return 0
    rows = [c for c in charges if c["quantity"] > 0]
    for c in rows:
        db.add(
            StudioUsage(
                tenant_id=tenant_id,
                kind=c["kind"],
                quantity=c["quantity"],
                unit=c["unit"],
                job_id=job_id,
                project_id=project_id,
            )
        )
    if rows:
        from video_studio.config import get_settings
        from video_studio.spend import record_studio_ledger_entries

        record_studio_ledger_entries(db, get_settings(), tenant_id, rows, job_id, project_id)
    return len(rows)


def summary(db: Session, tenant_id: uuid.UUID, days: int, now: datetime | None = None) -> dict:
    """Totals per kind over the last `days` days, and the same split by day."""
    since = (now or utcnow()) - timedelta(days=days)
    rows = db.execute(
        select(StudioUsage.kind, StudioUsage.unit, func.date(StudioUsage.created_at), func.sum(StudioUsage.quantity))
        .where(StudioUsage.tenant_id == tenant_id, StudioUsage.created_at >= since)
        .group_by(StudioUsage.kind, StudioUsage.unit, func.date(StudioUsage.created_at))
        .order_by(func.date(StudioUsage.created_at))
    ).all()
    totals: dict[str, dict] = {}
    daily: dict[str, dict[str, float]] = {}
    for kind, unit, day, quantity in rows:
        t = totals.setdefault(kind, {"unit": unit, "quantity": 0.0})
        t["quantity"] = round(t["quantity"] + float(quantity), 4)
        daily.setdefault(str(day), {})[kind] = round(daily.get(str(day), {}).get(kind, 0.0) + float(quantity), 4)
    return {"days": days, "since": since, "totals": totals, "daily": daily}
