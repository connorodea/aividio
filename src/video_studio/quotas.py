"""Quota plans, usage accounting, and admission control.

Pure, DB-agnostic value objects and functions. The caller owns persistence of
Usage and is responsible for rolling it over at period boundaries. Billing
periods are monthly, anchored to a day of the month; anchors 29-31 clamp to
the last day of shorter months. Datetimes must be timezone-aware and are
evaluated in their own timezone.
"""

import calendar
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from math import ceil
from typing import Final

CONCURRENCY_RETRY_S: Final = 30


@dataclass(frozen=True, slots=True)
class Plan:
    name: str
    monthly_render_seconds: int
    max_concurrent_jobs: int
    max_video_seconds: int


PLANS: dict[str, Plan] = {
    "free": Plan("free", 300, 1, 60),
    "pro": Plan("pro", 6000, 3, 180),
    "business": Plan("business", 60000, 10, 600),
}


@dataclass(frozen=True, slots=True)
class Usage:
    period_start: date
    render_seconds_used: int = 0
    jobs_running: int = 0


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    reason: str | None = None
    retry_after_s: int | None = None


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")


def _anchored_day(year: int, month: int, anchor_day: int) -> int:
    return min(anchor_day, calendar.monthrange(year, month)[1])


def billing_period_start(now: datetime, anchor_day: int) -> date:
    """First day of the monthly billing period that contains `now`.

    `anchor_day` must be in 1..31; in months with fewer days it clamps to the
    month's last day.
    """
    _require_aware(now)
    if not 1 <= anchor_day <= 31:
        raise ValueError("anchor_day must be in 1..31")
    year, month = now.year, now.month
    effective = _anchored_day(year, month, anchor_day)
    if now.day >= effective:
        return date(year, month, effective)
    if month == 1:
        year, month = year - 1, 12
    else:
        month -= 1
    return date(year, month, _anchored_day(year, month, anchor_day))


def next_period_start(period_start: date, anchor_day: int | None = None) -> date:
    """First day of the billing period after the one starting at `period_start`.

    Pass `anchor_day` when it can exceed the period's start day (e.g. anchor 31, period starting Feb 28).
    """
    year, month = divmod(period_start.year * 12 + period_start.month, 12)
    month += 1
    return date(year, month, _anchored_day(year, month, anchor_day or period_start.day))


def check_admission(plan: Plan, usage: Usage, now: datetime, anchor_day: int | None = None) -> Decision:
    """Decide whether one more job may start under `plan`.

    Concurrency is checked before the monthly render-seconds budget. Denials
    carry a short user-facing reason and a retry hint: a fixed 30 s hint for
    concurrency, the seconds until the next period for an exhausted budget.
    """
    _require_aware(now)
    if usage.jobs_running >= plan.max_concurrent_jobs:
        return Decision(allowed=False, reason="concurrency limit reached", retry_after_s=CONCURRENCY_RETRY_S)
    if usage.render_seconds_used >= plan.monthly_render_seconds:
        reset = datetime.combine(next_period_start(usage.period_start, anchor_day), time.min, tzinfo=now.tzinfo)
        wait = ceil((reset - now).total_seconds())
        return Decision(allowed=False, reason="monthly render quota exceeded", retry_after_s=max(wait, 0))
    return Decision(allowed=True)


def charge(usage: Usage, video_ms: int) -> Usage:
    """Return a new Usage with `video_ms` of rendered time added.

    Milliseconds round up to whole seconds; negative inputs count as zero so a
    charge never reduces usage.
    """
    seconds = (max(video_ms, 0) + 999) // 1000
    return replace(usage, render_seconds_used=max(usage.render_seconds_used, 0) + seconds)


def clamp_target_duration(plan: Plan, requested_s: int) -> int:
    """Clamp a requested video duration to [1, plan.max_video_seconds] seconds."""
    return max(1, min(requested_s, plan.max_video_seconds))
