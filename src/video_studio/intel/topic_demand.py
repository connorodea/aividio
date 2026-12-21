"""Measure search demand and trend direction for candidate video topics.

Pure scoring functions extract series values (excluding trailing partial buckets by default),
compute recent demand level and normalized least-squares slope, and blend measured demand
onto a base topic score. Networked lookups sit behind :class:`DemandProvider`, with optional
tenant-scoped file caching under ``<data_dir>/tenants/<tenant_id>/intel/demand_cache/``.
"""

import hashlib
import json
import statistics
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_studio.intel.providers import (
    DemandProvider,
    OfflineIntelProvider,
    tenant_intel_dir,
)
from video_studio.providers.base import ProviderError

DEFAULT_GEO = "US"
DEFAULT_TIMEFRAME = "past_12_months"
DEFAULT_CACHE_TTL_S = 3 * 24 * 3600


@dataclass(frozen=True)
class DemandConfig:
    """Caller-configurable window sizes and blend weights for demand scoring."""

    demand_window: int = 8
    slope_window: int = 12
    w_demand: float = 1.2
    w_slope: float = 0.5
    demand_scale: float = 100.0
    include_partial: bool = False


DEFAULT_DEMAND_CONFIG = DemandConfig()


def first_item(output: Any) -> dict[str, Any]:
    """Unwrap the first item from an ``{"items": [...]}`` payload or pass through an item dict."""
    if isinstance(output, Mapping):
        items = output.get("items")
        if isinstance(items, list) and items and isinstance(items[0], Mapping):
            return dict(items[0])
        if "series" in output or "queries" in output or "related" in output:
            return dict(output)
    return {}


def series_values(item: Mapping[str, Any] | None, *, include_partial: bool = False) -> list[float]:
    """Extract numeric trend values, dropping trailing/incomplete ``partial`` buckets unless asked."""
    if not isinstance(item, Mapping):
        return []
    series = item.get("series")
    if not isinstance(series, list):
        return []
    values: list[float] = []
    for point in series:
        if not isinstance(point, Mapping):
            continue
        if point.get("partial") and not include_partial:
            continue
        try:
            values.append(float(point["value"]))
        except (KeyError, TypeError, ValueError):
            continue
    return values


def related_terms(item: Mapping[str, Any] | None) -> list[str]:
    """Extract non-empty query strings from a related-queries item payload."""
    if not isinstance(item, Mapping):
        return []
    for key in ("queries", "related", "items", "results"):
        value = item.get(key)
        if isinstance(value, list):
            out: list[str] = []
            for entry in value:
                if isinstance(entry, str) and entry.strip():
                    out.append(entry.strip())
                elif isinstance(entry, Mapping):
                    text = entry.get("query") or entry.get("title") or entry.get("keyword")
                    if isinstance(text, str) and text.strip():
                        out.append(text.strip())
            return out
    return []


def demand_score(values: Sequence[float], *, window: int = 8) -> float:
    """Mean of the last ``window`` complete buckets; ``0.0`` when ``values`` is empty."""
    if window <= 0:
        raise ValueError("window must be positive")
    if not values:
        return 0.0
    tail = values[-window:]
    return sum(tail) / len(tail)


def trend_slope(values: Sequence[float], *, window: int = 12) -> float:
    """Fractional linear change across the last ``window`` buckets, clamped to ``[-1.0, 1.0]``.

    Fewer than two points or a non-positive window mean returns ``0.0`` (neutral).
    """
    if window <= 0:
        raise ValueError("window must be positive")
    tail = values[-window:]
    n = len(tail)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2.0
    mean_y = sum(tail) / n
    if mean_y <= 0.0:
        return 0.0
    denominator = sum((i - mean_x) ** 2 for i in range(n))
    if denominator == 0.0:
        return 0.0
    numerator = sum((i - mean_x) * (y - mean_y) for i, y in enumerate(tail))
    change_over_window = (numerator / denominator) * (n - 1)
    return max(-1.0, min(1.0, change_over_window / mean_y))


def metrics(
    item: Mapping[str, Any] | None,
    *,
    config: DemandConfig = DEFAULT_DEMAND_CONFIG,
) -> dict[str, Any]:
    """Summarize ``demand``, ``slope``, and bucket metadata for one trend item."""
    values = series_values(item, include_partial=config.include_partial)
    meta = item if isinstance(item, Mapping) else {}
    return {
        "demand": round(demand_score(values, window=config.demand_window), 1),
        "slope": round(trend_slope(values, window=config.slope_window), 3),
        "buckets": len(values),
        "granularity": meta.get("granularity"),
        "stale": bool(meta.get("stale")),
    }


def seasonality_metrics(
    item: Mapping[str, Any] | None,
    *,
    config: DemandConfig = DEFAULT_DEMAND_CONFIG,
) -> dict[str, Any]:
    """Compute demand level, freshness slope, and seasonality signals from a stored demand series.

    Reuses ``series_values``, ``demand_score``, and ``trend_slope`` so seasonality and freshness
    are derived purely from the stored demand series with zero hardcoded constants.
    """
    values = series_values(item, include_partial=config.include_partial)
    buckets = len(values)
    level = round(demand_score(values, window=config.demand_window), 2)
    slope = round(trend_slope(values, window=config.slope_window), 4)
    if buckets == 0:
        return {
            "demand": 0.0,
            "slope": 0.0,
            "buckets": 0,
            "mean": 0.0,
            "current": 0.0,
            "seasonality_index": 0.0,
            "seasonality_cv": 0.0,
            "seasonality_amplitude": 0.0,
            "seasonality_score": 0.0,
        }
    mean_val = sum(values) / buckets
    current_val = values[-1]
    if buckets == 1 or mean_val <= 0.0:
        index = 1.0 if current_val > 0.0 and mean_val > 0.0 else 0.0
        score = 0.5 if index > 0.0 else 0.0
        return {
            "demand": level,
            "slope": slope,
            "buckets": buckets,
            "mean": round(mean_val, 2),
            "current": round(current_val, 2),
            "seasonality_index": round(index, 4),
            "seasonality_cv": 0.0,
            "seasonality_amplitude": 0.0,
            "seasonality_score": round(score, 4),
        }
    seasonality_index = current_val / mean_val
    cv = statistics.pstdev(values) / mean_val
    amplitude = (max(values) - min(values)) / mean_val
    in_season_factor = seasonality_index / (1.0 + seasonality_index)
    freshness_factor = 0.5 * (slope + 1.0)
    score = 0.5 * in_season_factor + 0.5 * freshness_factor
    return {
        "demand": level,
        "slope": slope,
        "buckets": buckets,
        "mean": round(mean_val, 2),
        "current": round(current_val, 2),
        "seasonality_index": round(seasonality_index, 4),
        "seasonality_cv": round(cv, 4),
        "seasonality_amplitude": round(amplitude, 4),
        "seasonality_score": round(max(0.0, min(1.0, score)), 4),
    }


def blend_score(
    base: float,
    measured: Mapping[str, Any] | None,
    *,
    w_demand: float = 1.2,
    w_slope: float = 0.5,
    demand_scale: float = 100.0,
) -> float:
    """Additively blend measured ``demand`` and ``slope`` onto ``base``.

    When ``measured`` is ``None`` or empty, ``base`` is returned unchanged so an unmeasured
    topic is neither promoted nor penalized.
    """
    if demand_scale <= 0.0:
        raise ValueError("demand_scale must be positive")
    if not measured:
        return base
    raw_demand = float(measured.get("demand") or 0.0)
    norm_demand = max(0.0, min(1.0, raw_demand / demand_scale))
    clamped_slope = max(-1.0, min(1.0, float(measured.get("slope") or 0.0)))
    return base + w_demand * norm_demand + w_slope * clamped_slope


def demand_cache_path(
    data_dir: Path,
    tenant_id: uuid.UUID,
    keyword: str,
    *,
    geo: str = DEFAULT_GEO,
    timeframe: str = DEFAULT_TIMEFRAME,
) -> Path:
    """Tenant-scoped cache file path for one ``(keyword, geo, timeframe)`` lookup."""
    key_raw = json.dumps(
        {"keyword": keyword.strip().lower(), "geo": geo, "timeframe": timeframe},
        sort_keys=True,
    )
    digest = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:24]
    return tenant_intel_dir(data_dir, tenant_id, "demand_cache") / f"{digest}.json"


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _read_cached_item(path: Path, *, ttl_s: int, now: datetime) -> dict[str, Any] | None:
    if ttl_s <= 0:
        return None
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        cached_at = _as_utc(datetime.fromisoformat(str(envelope["cached_at"])))
        item = envelope["item"]
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(item, dict):
        return None
    age_s = (_as_utc(now) - cached_at).total_seconds()
    if age_s > ttl_s:
        return None
    return item


def _write_cached_item(path: Path, item: Mapping[str, Any], *, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    envelope = {
        "cached_at": _as_utc(now).isoformat(),
        "item": dict(item),
    }
    path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")


def measure_topics(
    topics: Sequence[str],
    *,
    provider: DemandProvider | None = None,
    geo: str = DEFAULT_GEO,
    timeframe: str = DEFAULT_TIMEFRAME,
    config: DemandConfig = DEFAULT_DEMAND_CONFIG,
    data_dir: Path | None = None,
    tenant_id: uuid.UUID | None = None,
    cache_ttl_s: int = DEFAULT_CACHE_TTL_S,
    now: datetime | None = None,
    degrade_on_error: bool = False,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Measure demand for each topic via ``provider``.

    - If ``data_dir`` or ``tenant_id`` is passed, both are required so cache files are strictly tenant-scoped.
    - When ``degrade_on_error=False`` (default), :class:`ProviderError` from ``provider`` propagates directly.
    - When ``degrade_on_error=True``, failed topics are omitted from ``measured`` and recorded in ``errors``.
    """
    if (data_dir is None) != (tenant_id is None):
        raise ValueError("data_dir and tenant_id must both be provided for tenant-scoped caching")

    active_provider = provider if provider is not None else OfflineIntelProvider()
    clock = _as_utc(now) if now is not None else datetime.now(UTC)
    measured: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    for topic in topics:
        cache_file: Path | None = None
        raw_item: dict[str, Any] | None = None
        if data_dir is not None and tenant_id is not None:
            cache_file = demand_cache_path(data_dir, tenant_id, topic, geo=geo, timeframe=timeframe)
            raw_item = _read_cached_item(cache_file, ttl_s=cache_ttl_s, now=clock)

        if raw_item is None:
            try:
                fetched = active_provider.fetch_trend(topic, geo=geo, timeframe=timeframe)
            except ProviderError as exc:
                if not degrade_on_error:
                    raise
                errors.append(f"{topic!r}: {exc}")
                continue
            raw_item = first_item(fetched)
            if cache_file is not None and raw_item:
                _write_cached_item(cache_file, raw_item, now=clock)

        got = metrics(raw_item, config=config)
        if got["buckets"] > 0:
            measured[topic] = got
        else:
            errors.append(f"{topic!r}: trend series was empty")

    return measured, errors


def expand_related_queries(
    keyword: str,
    *,
    provider: DemandProvider | None = None,
    geo: str = DEFAULT_GEO,
) -> list[str]:
    """Fetch related search queries for ``keyword`` through ``provider``."""
    active_provider = provider if provider is not None else OfflineIntelProvider()
    return active_provider.fetch_related_queries(keyword, geo=geo)
