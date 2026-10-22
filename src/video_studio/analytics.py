from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class JobRow:
    status: str
    template: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    duration_ms: int | None
    attempts: int
    batch_id: str | None
    source_job_id: str | None


def _percentile(sorted_values: list[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    rank = max(1, math.ceil(pct / 100 * len(sorted_values)))
    return round(sorted_values[rank - 1], 1)


def summarize(rows: Iterable[JobRow], now: datetime, days: int = 30) -> dict:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    window_start = now - timedelta(days=days)
    in_window = [r for r in rows if window_start <= r.created_at <= now]

    by_status: dict[str, int] = defaultdict(int)
    by_template: dict[str, dict[str, float]] = defaultdict(
        lambda: {"jobs": 0, "succeeded": 0, "rendered_seconds": 0.0}
    )
    # The chart shows the last `days` calendar days; totals use the inclusive [now - days, now] window,
    # so a job at the very start of that window counts in totals but has no chart day.
    daily: dict[str, dict[str, int]] = {}
    _none = {"created": 0, "succeeded": 0, "failed": 0}
    for offset in range(days):
        day = (now - timedelta(days=days - 1 - offset)).date()
        daily[day.isoformat()] = {"created": 0, "succeeded": 0, "failed": 0}

    rendered_seconds = 0.0
    turnarounds: list[float] = []
    retries = 0
    edits = 0
    batch_jobs = 0

    for row in in_window:
        by_status[row.status] += 1
        tpl = by_template[row.template]
        tpl["jobs"] += 1
        daily.get(row.created_at.date().isoformat(), dict(_none))["created"] += 1
        if row.attempts > 1:
            retries += row.attempts - 1
        if row.batch_id is not None:
            batch_jobs += 1
        if row.source_job_id is not None:
            edits += 1
        if row.status == "succeeded":
            tpl["succeeded"] += 1
            daily.get(row.created_at.date().isoformat(), dict(_none))["succeeded"] += 1
            if row.duration_ms is not None:
                seconds = row.duration_ms / 1000
                rendered_seconds += seconds
                tpl["rendered_seconds"] += round(seconds, 1)
            if row.finished_at is not None:
                turnarounds.append((row.finished_at - row.created_at).total_seconds())
        elif row.status == "failed":
            daily.get(row.created_at.date().isoformat(), dict(_none))["failed"] += 1

    turnarounds.sort()
    finished = by_status.get("succeeded", 0) + by_status.get("failed", 0)
    success_rate = (by_status.get("succeeded", 0) / finished) if finished else None

    return {
        "window_days": days,
        "jobs_total": len(in_window),
        "by_status": dict(by_status),
        "success_rate": success_rate,
        "rendered_seconds": round(rendered_seconds, 1),
        "median_turnaround_s": _percentile(turnarounds, 50),
        "p95_turnaround_s": _percentile(turnarounds, 95),
        "retries": retries,
        "by_template": {
            t: {**stats, "rendered_seconds": round(stats["rendered_seconds"], 1)}
            for t, stats in by_template.items()
        },
        "edits": edits,
        "batch_jobs": batch_jobs,
        "daily": [
            {"date": date, **counts} for date, counts in sorted(daily.items())
        ],
    }
