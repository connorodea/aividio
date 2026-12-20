"""Observed Instagram counters and provider-reported affiliate outcomes.

Missing metrics remain unknown. Click requests are not unique people, imported
commissions are not bank receipts, and observational ratios are not causal lift.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .affiliate import init_commissions
from .funnel import build_funnel_report
from .store import Store, utc_now


STATUSES = ("pending", "approved", "paid", "reversed")
CORE_INSIGHT_METRICS = ("reach", "saved", "shares")


def init_analytics(store: Store):
    init_commissions(store)
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS media_metrics (
            id INTEGER PRIMARY KEY,
            post_id TEXT NOT NULL REFERENCES posts(id),
            media_id TEXT NOT NULL, observed_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL, response_hash TEXT NOT NULL,
            metrics_json TEXT NOT NULL, unavailable_json TEXT NOT NULL,
            UNIQUE(post_id,observed_at,response_hash)
        );
        CREATE INDEX IF NOT EXISTS media_metrics_post_time
            ON media_metrics(post_id,observed_at DESC,id DESC);
    """)


def _timestamp(value: datetime | str | None) -> str:
    if value is None:
        result = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        result = value
    else:
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, AttributeError, TypeError):
            raise ValueError("An observation timestamp must be an ISO timestamp with timezone") from None
    if result.tzinfo is None:
        raise ValueError("Observation timestamps require a timezone")
    result = result.astimezone(timezone.utc)
    if result > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise ValueError("Observation timestamp is in the future")
    return result.isoformat()


def record_insights(store: Store, post_id: str, response: dict,
                    observed_at: datetime | str | None = None) -> int:
    """Append a validated counter snapshot; identical imports are idempotent."""
    init_analytics(store)
    post = store.get(post_id)
    if not post or post["status"] != "published" or not post.get("media_id"):
        raise ValueError("Insights require a published post with a known Instagram media ID")
    if not isinstance(response, dict) or not isinstance(response.get("metrics"), dict):
        raise ValueError("Insights response requires a metrics object")
    media_id = response.get("media_id", post["media_id"])
    if media_id != post["media_id"]:
        raise ValueError("Insights media ID does not match the published post")
    metrics = {}
    for name, value in response["metrics"].items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,59}", name):
            raise ValueError("Invalid insight metric name")
        if value is not None and (type(value) not in (int, float) or value < 0
                                  or value > 2**63 - 1 or not math.isfinite(value)):
            raise ValueError("Insight values must be finite nonnegative numbers or null")
        metrics[name] = value
    available = sorted(k for k, value in metrics.items() if value is not None)
    unavailable = sorted(k for k, value in metrics.items() if value is None)
    for key, expected in (("available", available), ("unavailable", unavailable)):
        if key in response and (not isinstance(response[key], list)
                                or any(not isinstance(x, str) for x in response[key])
                                or sorted(response[key]) != expected):
            raise ValueError("Insight availability lists must agree with the metric values")
    at = _timestamp(observed_at if observed_at is not None else response.get("fetched_at"))
    serialized = json.dumps(metrics, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    with store.db:
        store.db.execute("""INSERT OR IGNORE INTO media_metrics
            (post_id,media_id,observed_at,recorded_at,response_hash,metrics_json,unavailable_json)
            VALUES(?,?,?,?,?,?,?)""", (post_id, media_id, at, utc_now(), digest,
                                       serialized, json.dumps(unavailable)))
        row = store.db.execute("SELECT id FROM media_metrics WHERE post_id=? AND observed_at=? AND response_hash=?",
                               (post_id, at, digest)).fetchone()
    return row[0]


def _ratio(numerator, denominator):
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return round(numerator / denominator, 6)


def _payload(value) -> dict:
    try:
        result = json.loads(value) if isinstance(value, str) else value
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def _money_bucket() -> dict:
    return {f"{status}_cents": 0 for status in STATUSES} | {
        f"{status}_transactions": 0 for status in STATUSES}


def _source_domain(source_url: str) -> str | None:
    """Report the stored primary-source host without treating arbitrary text as a URL."""
    if not isinstance(source_url, str):
        return None
    try:
        parsed = urlsplit(source_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        return parsed.hostname.lower().rstrip(".")
    except ValueError:
        return None


def _metric_states(snapshot: dict | None, metrics: dict) -> dict[str, str]:
    """Metric availability is orthogonal to the age of the observation."""
    names = sorted(set(CORE_INSIGHT_METRICS) | set(metrics))
    if snapshot is None:
        return {name: "never_observed" for name in names}
    return {
        name: ("not_requested" if name not in metrics else
               "unavailable" if metrics[name] is None else
               "observed_zero" if metrics[name] == 0 else "observed_nonzero")
        for name in names
    }


def build_report(store: Store, *, min_published_posts: int = 5,
                 min_paid_transactions: int = 3,
                 funnel_tracking_enabled: bool | None = None,
                 insights_stale_after_hours: int = 24) -> dict:
    """Build descriptive evidence for review, without automatically changing policy.

    Thresholds are operational review gates, not statistical significance tests.
    Rankings compare offers only within one page and one currency.
    """
    if any(type(value) is not int or value < 1
           for value in (min_published_posts, min_paid_transactions)):
        raise ValueError("Review thresholds must be positive integers")
    if (type(insights_stale_after_hours) is not int or
            not 1 <= insights_stale_after_hours <= 24 * 365):
        raise ValueError("Insights freshness threshold must be 1 to 8760 whole hours")
    report_time = utc_now()
    report_now = datetime.fromisoformat(report_time.replace("Z", "+00:00"))
    freshness_window = timedelta(hours=insights_stale_after_hours)
    init_analytics(store)
    posts = store.rows()
    funnel = build_funnel_report(store, enabled=funnel_tracking_enabled)
    funnel_by_post = {row["post_id"]: row for row in funnel["posts"]}
    by_id = {p["id"]: p for p in posts}
    status_counts = Counter((p["page_id"], p["status"]) for p in posts)
    latest = {}
    for row in store.db.execute("SELECT * FROM media_metrics ORDER BY observed_at DESC,id DESC"):
        post = by_id.get(row["post_id"])
        # A previous media binding must not be presented as a current-media observation.
        if (post and post["status"] == "published" and post.get("media_id")
                and row["media_id"] == post["media_id"]):
            latest.setdefault(row["post_id"], dict(row))
    click_counts = {r["post_id"]: r["requests"] for r in store.db.execute(
        "SELECT post_id,count(*) AS requests FROM clicks GROUP BY post_id")}
    revenue = defaultdict(_money_bucket)
    per_post = defaultdict(lambda: defaultdict(_money_bucket))
    attribution_issues = []
    for row in store.db.execute("SELECT c.*,m.network,m.offer_id AS attributed_offer_id "
                                "FROM commissions c LEFT JOIN commission_metadata m ON m.external_id=c.external_id"):
        row = dict(row)
        post = by_id.get(row["post_id"])
        offer = _payload(post["payload"]).get("offer", {}) if post else {}
        valid = (post and post["status"] == "published" and post.get("media_id")
                 and post.get("offer_id") and isinstance(offer, dict)
                 and offer.get("id") == post["offer_id"] and offer.get("approved") is True
                 and row["attributed_offer_id"] == post["offer_id"]
                 and row["status"] in STATUSES and type(row["amount_cents"]) is int
                 and row["amount_cents"] >= 0 and re.fullmatch(r"[A-Z]{3}", row["currency"]))
        if not valid:
            attribution_issues.append({"transaction_id": row["external_id"],
                                       "post_id": row["post_id"],
                                       "reason": "Invalid legacy attribution; excluded from revenue totals"})
            continue
        amount_key, count_key = row["status"] + "_cents", row["status"] + "_transactions"
        for bucket in (revenue[row["currency"]], per_post[post["id"]][row["currency"]]):
            bucket[amount_key] += row["amount_cents"]
            bucket[count_key] += 1
    rows = []
    offer_groups = {}
    page_coverage = defaultdict(Counter)
    template_coverage = defaultdict(Counter)
    format_coverage = defaultdict(Counter)
    for post in posts:
        payload = _payload(post["payload"])
        draft = payload.get("draft", {})
        draft = draft if isinstance(draft, dict) else {}
        context = draft.get("_editorial_context")
        context = context if isinstance(context, dict) else {}
        plan = payload.get("editorial") or context.get("plan")
        plan = plan if isinstance(plan, dict) else {}
        layout = payload.get("layout")
        layout = layout if isinstance(layout, dict) else {}
        template_id = layout.get("template_id")
        template_id = template_id if isinstance(template_id, str) and template_id else None
        format_id = layout.get("format_id")
        format_id = format_id if format_id in ("headline", "takeaway") else None
        snapshot = latest.get(post["id"])
        metrics = json.loads(snapshot["metrics_json"]) if snapshot else {}
        unavailable = json.loads(snapshot["unavailable_json"]) if snapshot else []
        eligible = post["status"] == "published" and bool(post.get("media_id"))
        if not eligible:
            insights_status = "not_applicable"
        elif snapshot is None:
            insights_status = "never_observed"
        else:
            observed = datetime.fromisoformat(snapshot["observed_at"].replace("Z", "+00:00"))
            insights_status = ("stale" if report_now - observed > freshness_window
                               else "current")
        age_hours = (round(max(0, (report_now - observed).total_seconds()) / 3600, 2)
                     if snapshot else None)
        metric_states = _metric_states(snapshot, metrics) if eligible else {}
        if eligible:
            for group in (page_coverage[post["page_id"]],
                          template_coverage[(post["page_id"], template_id)],
                          format_coverage[(post["page_id"], format_id)]):
                group["eligible_posts"] += 1
                group[insights_status] += 1
        observed_clicks = click_counts.get(post["id"], 0)
        offer_snapshot = payload.get("offer")
        click_tracking = (isinstance(offer_snapshot, dict)
                          and offer_snapshot.get("allow_redirect") is True)
        # Legacy history is retained, but it has no reliable activation/opt-out
        # coverage. Current interval counters have their own explicit boundary.
        clicks = (observed_clicks if click_tracking and observed_clicks else None)
        entry = {"post_id": post["id"], "page_id": post["page_id"], "status": post["status"],
                 "offer_id": post["offer_id"], "headline": draft.get("headline"),
                 "pillar": plan.get("pillar"), "angle": plan.get("angle"),
                 "source_url": post["source_url"], "source_domain": _source_domain(post["source_url"]),
                 "template_id": template_id, "format_id": format_id,
                 "background_kind": layout.get("background_kind"),
                 "observed_at": snapshot["observed_at"] if snapshot else None,
                 "insights_status": insights_status, "insights_age_hours": age_hours,
                 "metric_observation_state": metric_states,
                 "metrics": metrics, "unavailable_metrics": unavailable,
                 "click_requests": clicks,
                 "observed_click_requests": observed_clicks,
                 "click_tracking": "redirect" if click_tracking else "not_measured",
                 "click_coverage": "recorded_requests_only_lifetime_coverage_unknown",
                 "funnel": funnel_by_post[post["id"]],
                 "ratios": {"saved_per_reached_account": _ratio(metrics.get("saved"), metrics.get("reach")),
                            "shares_per_reached_account": _ratio(metrics.get("shares"), metrics.get("reach"))},
                 "commissions_by_currency": dict(per_post.get(post["id"], {}))}
        rows.append(entry)
        if post["status"] == "published" and post.get("offer_id"):
            key = (post["page_id"], post["offer_id"])
            group = offer_groups.setdefault(key, {"page_id": post["page_id"], "offer_id": post["offer_id"],
                    "published_posts": 0, "observed_click_requests": 0,
                    "click_tracking_complete": False, "commissions_by_currency": {}})
            group["published_posts"] += 1
            group["observed_click_requests"] += observed_clicks
            group["click_tracking_complete"] = group["click_tracking_complete"] and click_tracking
            for currency, values in entry["commissions_by_currency"].items():
                bucket = group["commissions_by_currency"].setdefault(currency, _money_bucket())
                for name, value in values.items():
                    bucket[name] += value
    offers = []
    groups_by_page_currency = defaultdict(list)
    for group in offer_groups.values():
        group_clicks = group["observed_click_requests"] if group["click_tracking_complete"] else None
        for currency, values in group["commissions_by_currency"].items():
            enough = (group["published_posts"] >= min_published_posts
                      and values["paid_transactions"] >= min_paid_transactions)
            result = {"page_id": group["page_id"], "offer_id": group["offer_id"], "currency": currency,
                "published_posts": group["published_posts"], "click_requests": group_clicks,
                "observed_click_requests": group["observed_click_requests"],
                "click_tracking_complete": group["click_tracking_complete"],
                **values,
                "paid_cents_per_published_post": _ratio(values["paid_cents"], group["published_posts"]),
                "paid_cents_per_click_request": None,
                "click_yield_unavailable_reason": "Commission and request observation windows are not comparable",
                "comparison_status": "eligible_for_review" if enough else "insufficient_data"}
            offers.append(result)
            if enough:
                groups_by_page_currency[(group["page_id"], currency)].append(result)
        if not group["commissions_by_currency"]:
            offers.append({"page_id": group["page_id"], "offer_id": group["offer_id"],
                           "currency": None, "published_posts": group["published_posts"],
                           "click_requests": group_clicks,
                           "observed_click_requests": group["observed_click_requests"],
                           "click_tracking_complete": group["click_tracking_complete"],
                           "comparison_status": "insufficient_data"})
    comparisons = []
    for (page_id, currency), candidates in sorted(groups_by_page_currency.items()):
        if len(candidates) < 2:
            continue
        ordered = sorted(candidates, key=lambda item: (-item["paid_cents_per_published_post"], item["offer_id"]))
        comparisons.append({"page_id": page_id, "currency": currency,
                            "status": "ready_for_human_review", "sort_metric": "paid_cents_per_published_post",
                            "offers": [x["offer_id"] for x in ordered],
                            "note": "Descriptive ranking only; exposure, timing and selection differ. No automatic strategy change."})
    return {"schema_version": "0.3", "generated_at": report_time,
            "insights_coverage": {
                "stale_after_hours": insights_stale_after_hours,
                "by_page": [
                    {"page_id": page_id, "eligible_posts": count["eligible_posts"],
                     "current": count["current"], "stale": count["stale"],
                     "never_observed": count["never_observed"]}
                    for page_id, count in sorted(page_coverage.items())
                ],
                "by_page_template": [
                    {"page_id": page_id, "template_id": template_id,
                     "eligible_posts": count["eligible_posts"],
                     "current": count["current"], "stale": count["stale"],
                     "never_observed": count["never_observed"]}
                    for (page_id, template_id), count in
                    sorted(template_coverage.items(), key=lambda item: (item[0][0], item[0][1] or ""))
                ],
                "by_page_format": [
                    {"page_id": page_id, "format_id": format_id,
                     "eligible_posts": count["eligible_posts"],
                     "current": count["current"], "stale": count["stale"],
                     "never_observed": count["never_observed"]}
                    for (page_id, format_id), count in
                    sorted(format_coverage.items(), key=lambda item: (item[0][0], item[0][1] or ""))
                ]
            },
            "post_states": [{"page_id": key[0], "status": key[1], "count": value}
                            for key, value in sorted(status_counts.items())],
            "posts": rows, "offer_results": offers,
            "funnel": funnel,
            "imported_commissions": [{"currency": currency, **values} for currency, values in sorted(revenue.items())],
            "comparisons": comparisons, "attribution_issues": attribution_issues,
            "review_thresholds": {"published_posts_per_offer": min_published_posts,
                                  "paid_transactions_per_offer": min_paid_transactions},
            "measurement_notes": [
                "Insights freshness is based on each post's latest matching-media observation, not the request time or a claim of current reach.",
                "Current, stale and never-observed are separate from whether an individual metric was unavailable, unrequested or an observed zero.",
                "Coverage groups describe measurement completeness only, not comparative format, template or source quality; no automatic winner is selected.",
                "Missing Instagram counters are unknown, not zero. Older snapshots are retained.",
                "Click requests are not unique people or confirmed sales; direct-link clicks are not measured here.",
                "Legacy click_requests are recorded totals with unknown lifetime coverage; observed zero is available only in an active funnel interval.",
                "Funnel counts, lifetime Instagram metrics and imported commissions have different coverage; no cross-stage conversion rate or commission-per-click yield is calculated.",
                "Paid means the affiliate provider export reports paid; bank receipt is not independently verified.",
                "Current paid totals exclude reversed transactions; reversed amounts are shown separately and are not subtracted again.",
                "Currencies are never combined. Ratios are descriptive, not conversion probabilities or causal effects.",
                "Review thresholds are operational gates, not statistical significance claims; strategy is never changed automatically."
            ]}


def export_report(report: dict, path: Path) -> Path:
    """Write a complete JSON report, or a compact per-post CSV without formulas."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".json":
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    elif path.suffix.lower() == ".csv":
        with path.open("w", newline="", encoding="utf-8") as handle:
            fields = ["post_id", "page_id", "status", "offer_id", "observed_at", "reach", "saved", "shares", "click_requests",
                      "funnel_measurement_status", "funnel_period_started_at", "funnel_measured_through",
                      "post_view_requests", "source_click_requests", "offer_click_requests",
                      "source_url", "source_domain", "template_id", "format_id", "background_kind",
                      "insights_status", "insights_age_hours", "reach_metric_state",
                      "saved_metric_state", "shares_metric_state"]
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for entry in report["posts"]:
                row = {key: entry.get(key) for key in fields}
                row.update({key: entry.get("metrics", {}).get(key) for key in CORE_INSIGHT_METRICS})
                row.update({f"{key}_metric_state": entry.get("metric_observation_state", {}).get(key)
                            for key in CORE_INSIGHT_METRICS})
                funnel = entry.get("funnel", {})
                row.update({"funnel_measurement_status": funnel.get("measurement_status"),
                            "funnel_period_started_at": funnel.get("current_period_started_at"),
                            "funnel_measured_through": funnel.get("measured_through")})
                row.update({f"{kind}_requests": funnel.get("current_period_requests", {}).get(kind)
                            for kind in ("post_view", "source_click", "offer_click")})
                for key, value in row.items():
                    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
                        row[key] = "'" + value
                writer.writerow(row)
    else:
        raise ValueError("Analytics export requires a .json or .csv output path")
    return path
