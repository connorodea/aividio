"""Quota plans, usage accounting, and admission control.

Pure, DB-agnostic value objects and functions. The caller owns persistence of
Usage and is responsible for rolling it over at period boundaries. Billing
periods are monthly, anchored to a day of the month; anchors 29-31 clamp to
the last day of shorter months. Datetimes must be timezone-aware and are
evaluated in their own timezone.
"""

import calendar
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from math import ceil
from typing import Final, Literal

CONCURRENCY_RETRY_S: Final = 30
CREDIT_USD_VALUE: Final[float] = 0.01
CREDIT_MICROS: Final[int] = 10_000


MB: Final = 1024 * 1024

ResolutionTier = Literal["1080p", "1440p", "2160p"]
RESOLUTION_ORDER: Final[tuple[ResolutionTier, ...]] = ("1080p", "1440p", "2160p")
RESOLUTION_SHORT_SIDES: Final[dict[ResolutionTier, int]] = {
    "1080p": 1080,
    "1440p": 1440,
    "2160p": 2160,
}
RESOLUTION_ALIASES: Final[dict[str, ResolutionTier]] = {
    "1080p": "1080p",
    "fhd": "1080p",
    "1440p": "1440p",
    "2k": "1440p",
    "qhd": "1440p",
    "2160p": "2160p",
    "4k": "2160p",
    "uhd": "2160p",
}


def normalize_resolution(value: str) -> ResolutionTier:
    """Normalize a resolution tier string (1080p, 1440p/2k, 2160p/4k) to canonical form."""
    if not isinstance(value, str):
        raise ValueError("resolution must be one of 1080p, 1440p, 2160p")
    key = value.strip().lower()
    tier = RESOLUTION_ALIASES.get(key)
    if tier is None:
        raise ValueError("resolution must be one of 1080p, 1440p (2k), 2160p (4k)")
    return tier


@dataclass(frozen=True, slots=True)
class Plan:
    name: str
    monthly_render_seconds: int
    max_concurrent_jobs: int
    max_video_seconds: int
    # Uploaded source videos (POST /v1/uploads): file size and source length caps, and the total bytes a
    # tenant's unfinished and ready uploads may hold at once.
    max_upload_bytes: int = 250 * MB
    max_upload_seconds: int = 120
    max_upload_storage_bytes: int = 1024 * MB
    # Synchronous heavy-subprocess concurrency cap (e.g. POST /v1/model3d/eval, POST /v1/model3d/shot).
    max_concurrent_cpu_ops: int = 1
    # Optional unified monthly USD spend cap; None defers to server config (VS_SPEND_CAP_<PLAN>_MONTHLY_USD).
    monthly_spend_cap_usd: float | None = None
    # Highest export resolution tier allowed on this plan ("1080p", "1440p" = 2K, "2160p" = 4K).
    max_export_resolution: ResolutionTier = "1080p"
    # Monthly AI credit allowance (1 credit = $0.01 provider budget, backed by agent_ledger; VS-10-002).
    included_ai_credits: int = 0
    # Self-hosted commercial licenses allow unlimited local render minutes and bring-your-own-keys (BYOK).
    unlimited_renders: bool = False
    byok: bool = False


def allowed_resolutions_for_plan(plan: Plan) -> tuple[ResolutionTier, ...]:
    """Return every export resolution tier allowed on `plan` in ascending order."""
    max_tier = normalize_resolution(plan.max_export_resolution)
    max_idx = RESOLUTION_ORDER.index(max_tier)
    return RESOLUTION_ORDER[: max_idx + 1]


def plan_allows_resolution(plan: Plan, resolution: str) -> bool:
    """Whether `plan` permits exporting at `resolution` (1080p, 1440p/2K, or 2160p/4K)."""
    tier = normalize_resolution(resolution)
    return tier in allowed_resolutions_for_plan(plan)


PLANS: dict[str, Plan] = {
    "free": Plan(
        "free",
        300,
        1,
        60,
        250 * MB,
        120,
        1024 * MB,
        max_concurrent_cpu_ops=1,
        max_export_resolution="1080p",
        included_ai_credits=10,
    ),
    "creator": Plan(
        "creator",
        3600,
        2,
        180,
        512 * MB,
        300,
        4096 * MB,
        max_concurrent_cpu_ops=2,
        max_export_resolution="1080p",
        included_ai_credits=450,
    ),
    "pro": Plan(
        "pro",
        12000,
        3,
        600,
        1024 * MB,
        900,
        10240 * MB,
        max_concurrent_cpu_ops=2,
        max_export_resolution="1440p",
        included_ai_credits=1300,
    ),
    "business": Plan(
        "business",
        36000,
        10,
        1800,
        3072 * MB,
        2400,
        30720 * MB,
        max_concurrent_cpu_ops=4,
        max_export_resolution="2160p",
        included_ai_credits=3200,
    ),
    "self_hosted": Plan(
        "self_hosted",
        360000,
        10,
        1800,
        3072 * MB,
        2400,
        30720 * MB,
        max_concurrent_cpu_ops=4,
        max_export_resolution="2160p",
        included_ai_credits=0,
        unlimited_renders=True,
        byok=True,
    ),
}
# Uploads are deleted when unfinished this long after creation, or ready this long after their check with no
# queued or running job using them (the worker sweeps every tenant; creating an upload sweeps the caller's).
PENDING_UPLOAD_TTL: Final = timedelta(hours=24)
READY_UPLOAD_TTL: Final = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class Usage:
    period_start: date
    render_seconds_used: int = 0
    jobs_running: int = 0
    jobs_reserved: int = 0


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


def check_admission(
    plan: Plan,
    usage: Usage,
    now: datetime,
    anchor_day: int | None = None,
    *,
    requested_ms: int = 0,
    renders: bool = True,
    bonus_render_seconds: int = 0,
) -> Decision:
    """Decide whether one more job may start under `plan`.

    Concurrency is checked before the monthly render-seconds budget. Denials
    carry a short user-facing reason and a retry hint: a fixed 30 s hint for
    concurrency, the seconds until the next period for an exhausted budget.
    Active top-up `bonus_render_seconds` expand the monthly render-seconds cap.
    """
    _require_aware(now)
    if usage.jobs_running >= plan.max_concurrent_jobs:
        return Decision(allowed=False, reason="concurrency limit reached", retry_after_s=CONCURRENCY_RETRY_S)
    effective_render_seconds = plan.monthly_render_seconds + max(0, int(bonus_render_seconds))
    if (
        renders
        and not plan.unlimited_renders
        and (
            usage.render_seconds_used >= effective_render_seconds
            or charge(usage, requested_ms).render_seconds_used > effective_render_seconds
        )
    ):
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


def check_upload(plan: Plan, size_bytes: int) -> Decision:
    """Whether a new upload of `size_bytes` fits the plan's per-file cap."""
    if size_bytes <= 0:
        return Decision(allowed=False, reason="file is empty")
    if size_bytes > plan.max_upload_bytes:
        return Decision(
            allowed=False, reason=f"file is larger than this plan's {plan.max_upload_bytes // MB} MB upload limit"
        )
    return Decision(allowed=True)


def check_upload_storage(plan: Plan, held_bytes: int, size_bytes: int) -> Decision:
    """Whether a new upload of `size_bytes` fits next to the `held_bytes` the tenant's uploads already hold."""
    if held_bytes + size_bytes > plan.max_upload_storage_bytes:
        return Decision(
            allowed=False,
            reason=f"your uploads already use {held_bytes // MB} MB of this plan's "
            f"{plan.max_upload_storage_bytes // MB} MB upload storage; delete uploads you no longer need",
        )
    return Decision(allowed=True)


def clamp_target_duration(plan: Plan, requested_s: int) -> int:
    """Clamp a requested video duration to [1, plan.max_video_seconds] seconds."""
    return max(1, min(requested_s, plan.max_video_seconds))


def check_llm_calls(
    limit: int, used: int, period_start: date, now: datetime, anchor_day: int | None = None
) -> Decision:
    """Whether one more paid LLM call (POST /v1/scripts, POST /v1/research) fits the plan's monthly call budget.

    `used` counts every call attempted in the billing period that starts at `period_start`, failed ones included.
    A denial carries the seconds until the next billing period starts.
    """
    _require_aware(now)
    if used < limit:
        return Decision(allowed=True)
    reset = datetime.combine(next_period_start(period_start, anchor_day), time.min, tzinfo=now.tzinfo)
    wait = ceil((reset - now).total_seconds())
    return Decision(
        allowed=False,
        reason=f"this plan's monthly budget of {limit} script and research calls is used up",
        retry_after_s=max(wait, 1),
    )


def next_utc_month_start(now: datetime) -> datetime:
    """First instant (00:00:00 UTC) of the UTC calendar month after `now`."""
    _require_aware(now)
    utc_now = now.astimezone(UTC)
    if utc_now.month == 12:
        return datetime(utc_now.year + 1, 1, 1, tzinfo=UTC)
    return datetime(utc_now.year, utc_now.month + 1, 1, tzinfo=UTC)


def check_spend_cap(
    cap_usd: float | None,
    used_usd: float,
    now: datetime,
    *,
    requested_usd: float = 0.0,
) -> Decision:
    """Decide whether a tenant's unified monthly USD spend fits under `cap_usd`.

    When `cap_usd` is None (not configured), admission is allowed. When denied, `retry_after_s`
    gives the seconds until the next UTC calendar month starts (>= 1).
    """
    _require_aware(now)
    if cap_usd is None:
        return Decision(allowed=True)
    if used_usd >= cap_usd or (requested_usd > 0 and used_usd + requested_usd > cap_usd):
        reset = next_utc_month_start(now)
        wait = ceil((reset - now.astimezone(UTC)).total_seconds())
        return Decision(
            allowed=False,
            reason=f"monthly spend quota exceeded: ${used_usd:.6f} USD used of ${cap_usd:.4f} USD plan cap",
            retry_after_s=max(wait, 1),
        )
    return Decision(allowed=True)


def check_cpu_concurrency(limit: int, active_ops: int) -> Decision:
    """Decide whether another synchronous CPU-heavy subprocess may start for this tenant."""
    effective_limit = max(1, int(limit))
    if active_ops >= effective_limit:
        return Decision(
            allowed=False,
            reason=(
                f"synchronous compute concurrency limit reached: {active_ops} active "
                f"(plan allows {effective_limit} concurrent CPU operations)"
            ),
            retry_after_s=CONCURRENCY_RETRY_S,
        )
    return Decision(allowed=True)
