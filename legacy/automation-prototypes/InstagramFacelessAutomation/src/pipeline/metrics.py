from __future__ import annotations

from typing import Any, Dict, Optional


def estimate_revenue(views: int, cpm: float = 3.0) -> float:
    return round((views / 1000.0) * cpm, 2)


def extract_view_count(insights: Dict[str, Any]) -> Optional[int]:
    """Pull a best-available view metric from Instagram insights response."""
    data = insights.get("data", [])
    metrics_priority = ["plays", "impressions", "reach"]
    for metric in metrics_priority:
        for item in data:
            if item.get("name") == metric:
                values = item.get("values") or []
                if values:
                    try:
                        return int(values[0].get("value", 0))
                    except (ValueError, TypeError):
                        continue
    return None

