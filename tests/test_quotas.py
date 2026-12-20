from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from video_studio.quotas import (
    MB,
    PLANS,
    Decision,
    Plan,
    Usage,
    allowed_resolutions_for_plan,
    billing_period_start,
    charge,
    check_admission,
    clamp_target_duration,
    next_period_start,
    normalize_resolution,
    plan_allows_resolution,
)

FREE = PLANS["free"]


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def test_plans_catalog():
    assert PLANS == {
        "free": Plan(
            "free",
            300,
            1,
            60,
            max_upload_bytes=250 * MB,
            max_upload_seconds=120,
            max_upload_storage_bytes=1024 * MB,
            max_concurrent_cpu_ops=1,
            monthly_spend_cap_usd=None,
            max_export_resolution="1080p",
            included_ai_credits=10,
        ),
        "creator": Plan(
            "creator",
            3600,
            2,
            180,
            max_upload_bytes=512 * MB,
            max_upload_seconds=300,
            max_upload_storage_bytes=4096 * MB,
            max_concurrent_cpu_ops=2,
            monthly_spend_cap_usd=None,
            max_export_resolution="1080p",
            included_ai_credits=450,
        ),
        "pro": Plan(
            "pro",
            12000,
            3,
            600,
            max_upload_bytes=1024 * MB,
            max_upload_seconds=900,
            max_upload_storage_bytes=10240 * MB,
            max_concurrent_cpu_ops=2,
            monthly_spend_cap_usd=None,
            max_export_resolution="1440p",
            included_ai_credits=1300,
        ),
        "business": Plan(
            "business",
            36000,
            10,
            1800,
            max_upload_bytes=3072 * MB,
            max_upload_seconds=2400,
            max_upload_storage_bytes=30720 * MB,
            max_concurrent_cpu_ops=4,
            monthly_spend_cap_usd=None,
            max_export_resolution="2160p",
            included_ai_credits=3200,
        ),
        "self_hosted": Plan(
            "self_hosted",
            360000,
            10,
            1800,
            max_upload_bytes=3072 * MB,
            max_upload_seconds=2400,
            max_upload_storage_bytes=30720 * MB,
            max_concurrent_cpu_ops=4,
            monthly_spend_cap_usd=None,
            max_export_resolution="2160p",
            included_ai_credits=0,
            unlimited_renders=True,
            byok=True,
        ),
    }


def test_period_start_on_anchor_day():
    assert billing_period_start(utc(2025, 6, 15), 15) == date(2025, 6, 15)


def test_period_start_before_anchor_rolls_to_previous_month():
    assert billing_period_start(utc(2025, 6, 14, 23, 59, 59), 15) == date(2025, 5, 15)


def test_january_rolls_to_december_of_previous_year():
    assert billing_period_start(utc(2025, 1, 5), 15) == date(2024, 12, 15)


def test_anchor_31_in_feb_non_leap():
    assert billing_period_start(utc(2025, 2, 27, 23, 59, 59), 31) == date(2025, 1, 31)
    assert billing_period_start(utc(2025, 2, 28), 31) == date(2025, 2, 28)
    assert billing_period_start(utc(2025, 3, 1), 31) == date(2025, 2, 28)
    assert billing_period_start(utc(2025, 3, 30, 23, 59, 59), 31) == date(2025, 2, 28)
    assert billing_period_start(utc(2025, 3, 31), 31) == date(2025, 3, 31)


def test_anchor_31_in_feb_leap_year():
    assert billing_period_start(utc(2024, 2, 28, 23, 59, 59), 31) == date(2024, 1, 31)
    assert billing_period_start(utc(2024, 2, 29), 31) == date(2024, 2, 29)
    assert billing_period_start(utc(2024, 3, 1), 31) == date(2024, 2, 29)


def test_anchor_30_clamps_to_28_in_feb():
    assert billing_period_start(utc(2025, 2, 27), 30) == date(2025, 1, 30)
    assert billing_period_start(utc(2025, 2, 28), 30) == date(2025, 2, 28)


def test_period_is_evaluated_in_now_own_timezone():
    local = datetime(2025, 2, 28, 1, 0, tzinfo=timezone(timedelta(hours=2)))
    assert local.astimezone(UTC).date() == date(2025, 2, 27)
    assert billing_period_start(local, 31) == date(2025, 2, 28)


def test_naive_now_rejected():
    with pytest.raises(ValueError):
        billing_period_start(datetime(2025, 2, 10), 31)


@pytest.mark.parametrize("anchor_day", [0, 32, -1])
def test_anchor_day_out_of_range_rejected(anchor_day):
    with pytest.raises(ValueError):
        billing_period_start(utc(2025, 2, 10), anchor_day)


def test_next_period_start_adds_one_month_with_clamping():
    assert next_period_start(date(2025, 1, 31)) == date(2025, 2, 28)
    assert next_period_start(date(2024, 1, 31)) == date(2024, 2, 29)
    assert next_period_start(date(2025, 2, 28)) == date(2025, 3, 28)
    assert next_period_start(date(2024, 12, 31)) == date(2025, 1, 31)
    assert next_period_start(date(2025, 6, 1)) == date(2025, 7, 1)


def test_admission_allowed_within_limits():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=299, jobs_running=0)
    assert check_admission(FREE, usage, utc(2025, 2, 15, 12)) == Decision(allowed=True)


@pytest.mark.parametrize(
    "plan_name, render_seconds_used, jobs_running",
    [("free", 299, 0), ("creator", 3599, 1), ("pro", 11999, 2), ("business", 35999, 9)],
)
def test_admission_allowed_one_below_each_limit(plan_name, render_seconds_used, jobs_running):
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=render_seconds_used, jobs_running=jobs_running)
    assert check_admission(PLANS[plan_name], usage, utc(2025, 2, 15)).allowed is True


@pytest.mark.parametrize(
    "plan_name, render_seconds_used, jobs_running",
    [("free", 300, 1), ("creator", 3600, 2), ("pro", 12000, 3), ("business", 36000, 10)],
)
def test_admission_denied_at_exact_limits(plan_name, render_seconds_used, jobs_running):
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=render_seconds_used, jobs_running=jobs_running)
    decision = check_admission(PLANS[plan_name], usage, utc(2025, 2, 15))
    assert decision == Decision(allowed=False, reason="concurrency limit reached", retry_after_s=30)


def test_admission_denies_concurrency_with_fixed_retry_after():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=0, jobs_running=1)
    decision = check_admission(FREE, usage, utc(2025, 2, 15, 12))
    assert decision.allowed is False
    assert decision.reason == "concurrency limit reached"
    assert decision.retry_after_s == 30


def test_concurrency_is_checked_before_the_monthly_quota():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=300, jobs_running=1)
    decision = check_admission(FREE, usage, utc(2025, 2, 15, 12))
    assert decision.reason == "concurrency limit reached"
    assert decision.retry_after_s == 30


def test_admission_denies_exhausted_monthly_quota_with_exact_retry_after():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=300, jobs_running=0)
    decision = check_admission(FREE, usage, utc(2025, 2, 15, 12))
    assert decision.allowed is False
    assert decision.reason == "monthly render quota exceeded"
    # 12.5 days from 2025-02-15T12:00Z to the next period start, 2025-02-28T00:00Z.
    assert decision.retry_after_s == 1_080_000


def test_admission_quota_retry_after_in_leap_year():
    usage = Usage(period_start=date(2024, 1, 31), render_seconds_used=300)
    decision = check_admission(FREE, usage, utc(2024, 2, 15))
    assert decision.allowed is False
    # 14 days from 2024-02-15T00:00Z to 2024-02-29T00:00Z.
    assert decision.retry_after_s == 1_209_600


def test_admission_quota_retry_rounds_partial_seconds_up():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=300)
    decision = check_admission(FREE, usage, utc(2025, 2, 27, 23, 59, 59, 500_000))
    assert decision.retry_after_s == 1


def test_admission_quota_retry_is_zero_when_usage_period_is_stale():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=300)
    decision = check_admission(FREE, usage, utc(2025, 6, 1))
    assert decision.allowed is False
    assert decision.retry_after_s == 0


def test_admission_rejects_naive_now():
    usage = Usage(period_start=date(2025, 1, 31))
    with pytest.raises(ValueError):
        check_admission(FREE, usage, datetime(2025, 2, 15))


def test_charging_until_the_limit_blocks_admission():
    usage = Usage(period_start=date(2025, 1, 31))
    for _ in range(5):
        usage = charge(usage, 60_000)
    assert usage.render_seconds_used == 300
    decision = check_admission(FREE, usage, utc(2025, 2, 15, 12))
    assert decision.reason == "monthly render quota exceeded"


def test_charge_rounds_1_ms_up_to_a_full_second():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=10)
    assert charge(usage, 1).render_seconds_used == 11


def test_charge_counts_exactly_1000_ms_as_one_second():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=10)
    assert charge(usage, 1000).render_seconds_used == 11


def test_charge_rounds_1001_ms_up_to_two_seconds():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=10)
    assert charge(usage, 1001).render_seconds_used == 12


def test_charge_of_zero_ms_leaves_usage_unchanged():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=10)
    assert charge(usage, 0) == usage


def test_charge_never_reduces_usage():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=10)
    assert charge(usage, -5_000).render_seconds_used == 10


def test_charge_returns_new_usage_and_keeps_other_fields():
    usage = Usage(period_start=date(2025, 1, 31), render_seconds_used=10, jobs_running=2)
    charged = charge(usage, 2_500)
    assert charged is not usage
    assert charged == Usage(period_start=date(2025, 1, 31), render_seconds_used=13, jobs_running=2)
    assert usage.render_seconds_used == 10


def test_usage_is_immutable():
    usage = Usage(period_start=date(2025, 1, 31))
    with pytest.raises(FrozenInstanceError):
        usage.render_seconds_used = 5


def test_clamp_target_duration_within_plan_is_unchanged():
    assert clamp_target_duration(FREE, 60) == 60
    assert clamp_target_duration(PLANS["pro"], 30) == 30


def test_clamp_target_duration_caps_at_plan_max():
    assert clamp_target_duration(FREE, 61) == 60
    assert clamp_target_duration(PLANS["pro"], 900) == 600
    assert clamp_target_duration(PLANS["business"], 3_600) == 1800


def test_resolution_normalization_and_plan_gating():
    assert normalize_resolution("1080p") == "1080p"
    assert normalize_resolution("2K") == "1440p"
    assert normalize_resolution("1440p") == "1440p"
    assert normalize_resolution("4k") == "2160p"
    assert normalize_resolution("UHD") == "2160p"
    for bad in ("720p", "8k", "", "4k;rm"):
        with pytest.raises(ValueError):
            normalize_resolution(bad)

    assert allowed_resolutions_for_plan(PLANS["free"]) == ("1080p",)
    assert allowed_resolutions_for_plan(PLANS["pro"]) == ("1080p", "1440p")
    assert allowed_resolutions_for_plan(PLANS["business"]) == ("1080p", "1440p", "2160p")

    assert plan_allows_resolution(PLANS["free"], "1080p") is True
    assert plan_allows_resolution(PLANS["free"], "1440p") is False
    assert plan_allows_resolution(PLANS["free"], "2160p") is False
    assert plan_allows_resolution(PLANS["pro"], "1440p") is True
    assert plan_allows_resolution(PLANS["pro"], "2k") is True
    assert plan_allows_resolution(PLANS["pro"], "2160p") is False
    assert plan_allows_resolution(PLANS["business"], "2160p") is True
    assert plan_allows_resolution(PLANS["business"], "4K") is True


def test_clamp_target_duration_floors_at_one_second():
    assert clamp_target_duration(FREE, 0) == 1
    assert clamp_target_duration(FREE, -10) == 1


def test_next_period_keeps_anchor_after_short_month():
    from video_studio.quotas import next_period_start

    assert next_period_start(date(2027, 2, 28), anchor_day=31) == date(2027, 3, 31)
    assert next_period_start(date(2027, 2, 28)) == date(2027, 3, 28)


def test_bulk_rejection_caps_queue_depth_and_projected_spend():
    from datetime import date

    from video_studio.quotas import PLANS, Usage
    from video_studio.usage import bulk_rejection

    free, business = PLANS["free"], PLANS["business"]
    fresh = Usage(period_start=date(2026, 10, 1))
    assert bulk_rejection(free, fresh, 5) is None  # 5 x 60 s = the 300 s month
    assert "monthly render quota" in bulk_rejection(free, fresh, 6)
    assert "queued jobs" in bulk_rejection(free, fresh, 11)
    busy = Usage(period_start=date(2026, 10, 1), jobs_running=99)
    assert bulk_rejection(business, busy, 1) is None
    assert "queued jobs" in bulk_rejection(business, busy, 2)
    spent = Usage(period_start=date(2026, 10, 1), render_seconds_used=35_950)
    assert "monthly render quota" in bulk_rejection(business, spent, 1)


def test_upload_storage_cap_counts_files_already_held():
    from video_studio.quotas import MB, check_upload_storage

    free = PLANS["free"]
    assert free.max_upload_storage_bytes >= free.max_upload_bytes
    assert PLANS["pro"].max_upload_storage_bytes > free.max_upload_storage_bytes
    assert check_upload_storage(free, 0, 100 * MB).allowed
    full = check_upload_storage(free, free.max_upload_storage_bytes - 10 * MB, 100 * MB)
    assert not full.allowed and "MB" in full.reason and "delete" in full.reason


def test_bulk_budget_counts_exact_reservations_once():
    from video_studio.usage import bulk_rejection

    budget = Plan("test", 61, 3, 60)
    usage = Usage(date(2026, 12, 1), render_seconds_used=1, jobs_running=1, jobs_reserved=1)
    assert bulk_rejection(budget, usage, 1) is None
    assert bulk_rejection(budget, usage, 2) == "these jobs would exceed the monthly render quota"
