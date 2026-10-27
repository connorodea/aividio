"""Privacy-minimal request counts with explicit observation coverage.

No IP address, cookie, fingerprint, referrer or user-agent value is stored.
Request filters reduce obvious automated traffic; they do not identify humans.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from .store import Store


KINDS = ("post_view", "source_click", "offer_click")


def init_funnel(store: Store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS funnel_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            observed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS funnel_periods (
            id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_funnel_period
            ON funnel_periods((1)) WHERE ended_at IS NULL;
        CREATE TABLE IF NOT EXISTS funnel_counts (
            period_id INTEGER NOT NULL REFERENCES funnel_periods(id),
            post_id TEXT NOT NULL REFERENCES posts(id),
            kind TEXT NOT NULL CHECK(kind IN ('post_view','source_click','offer_click')),
            request_count INTEGER NOT NULL CHECK(request_count>=0),
            first_observed_at TEXT NOT NULL, last_observed_at TEXT NOT NULL,
            PRIMARY KEY(period_id,post_id,kind)
        );
    """)


def _time(now: datetime | None) -> str:
    now = now or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("Funnel observation time must be timezone-aware")
    return now.astimezone(timezone.utc).isoformat()


def _sync_locked(store: Store, enabled: bool, at: str) -> int | None:
    current = store.db.execute("SELECT * FROM funnel_state WHERE singleton=1").fetchone()
    active = store.db.execute("SELECT id,started_at FROM funnel_periods WHERE ended_at IS NULL").fetchone()
    if current and at < current["observed_at"]:
        raise ValueError("Funnel configuration observations cannot move backwards")
    if current is None or bool(current["enabled"]) != enabled:
        if active:
            if at < active["started_at"]:
                raise ValueError("Funnel period cannot end before it began")
            store.db.execute("UPDATE funnel_periods SET ended_at=? WHERE id=?", (at, active["id"]))
        if enabled:
            active_id = store.db.execute("INSERT INTO funnel_periods(started_at) VALUES(?)", (at,)).lastrowid
        else:
            active_id = None
        store.db.execute("""INSERT INTO funnel_state VALUES(1,?,?)
            ON CONFLICT(singleton) DO UPDATE SET enabled=excluded.enabled,observed_at=excluded.observed_at""",
            (int(enabled), at))
        return active_id
    store.db.execute("UPDATE funnel_state SET observed_at=? WHERE singleton=1", (at,))
    return active["id"] if active else None


def sync_tracking(store: Store, enabled: bool, now: datetime | None = None) -> int | None:
    """Start/close coverage when a running component observes configuration."""
    if type(enabled) is not bool:
        raise ValueError("funnel_tracking.enabled must be boolean")
    init_funnel(store)
    store.db.execute("BEGIN IMMEDIATE")
    try:
        # Read the system clock after acquiring the write lock, so concurrent
        # requests cannot record observations out of order while waiting.
        at = _time(now)
        period_id = _sync_locked(store, enabled, at)
        store.db.commit()
        return period_id
    except BaseException:
        store.db.rollback()
        raise


def countable_request(environ: dict) -> bool:
    if environ.get("REQUEST_METHOD", "GET") != "GET":
        return False
    agent = str(environ.get("HTTP_USER_AGENT", "")).casefold()
    if any(token in agent for token in ("bot", "crawler", "spider", "facebookexternalhit",
                                       "preview", "slackbot", "discordbot", "whatsapp")):
        return False
    purpose = " ".join(str(environ.get(key, "")).casefold() for key in
                       ("HTTP_PURPOSE", "HTTP_SEC_PURPOSE", "HTTP_X_PURPOSE", "HTTP_X_MOZ"))
    if any(token in purpose for token in ("prefetch", "prerender", "preview")):
        return False
    if environ.get("HTTP_DNT") == "1" or environ.get("HTTP_SEC_GPC") == "1":
        return False
    return True


def _redirect_available(post: dict) -> bool:
    try:
        payload = json.loads(post["payload"])
        offer = payload.get("offer", {}) if isinstance(payload, dict) else {}
        return bool(post.get("offer_id") and isinstance(offer, dict)
                    and offer.get("allow_redirect") is True)
    except (ValueError, TypeError):
        return False


def record_request(store: Store, post_id: str, kind: str, environ: dict, *,
                   enabled: bool, now: datetime | None = None) -> bool:
    """Count one eligible request; no claim of unique visitors or conversions."""
    if kind not in KINDS:
        raise ValueError("Unsupported funnel request kind")
    if type(enabled) is not bool:
        raise ValueError("funnel_tracking.enabled must be boolean")
    init_funnel(store)
    store.db.execute("BEGIN IMMEDIATE")
    try:
        at = _time(now)
        period_id = _sync_locked(store, enabled, at)
        post = store.get(post_id)
        counted = bool(enabled and period_id and countable_request(environ)
                       and post and post["status"] == "published"
                       and (kind != "offer_click" or _redirect_available(post)))
        if counted:
            store.db.execute("""INSERT INTO funnel_counts VALUES(?,?,?,1,?,?)
                ON CONFLICT(period_id,post_id,kind) DO UPDATE SET
                request_count=request_count+1,last_observed_at=excluded.last_observed_at""",
                (period_id, post_id, kind, at, at))
            if kind == "offer_click":
                # Retain the pre-v0.3 redirect request history and report API.
                store.db.execute("INSERT INTO clicks(at,post_id,offer_id) VALUES(?,?,?)",
                                 (at, post_id, post["offer_id"]))
        store.db.commit()
        return counted
    except BaseException:
        store.db.rollback()
        raise


def build_funnel_report(store: Store, enabled: bool | None = None,
                        now: datetime | None = None) -> dict:
    """Describe recorded intervals and counts; never invent pre-activation zeros."""
    init_funnel(store)
    if enabled is not None:
        sync_tracking(store, enabled, now)
    store.db.execute("BEGIN")
    try:
        state = store.db.execute("SELECT * FROM funnel_state WHERE singleton=1").fetchone()
        at = _time(now)
        if state and at < state["observed_at"]:
            raise ValueError("A funnel report cannot predate the latest configuration observation")
        periods = [dict(row) for row in store.db.execute("SELECT * FROM funnel_periods ORDER BY started_at,id")]
        aggregates = {(r["period_id"], r["post_id"], r["kind"]): r["request_count"]
                      for r in store.db.execute("SELECT * FROM funnel_counts")}
        posts = store.rows()
        store.db.commit()
    except BaseException:
        store.db.rollback()
        raise
    active = next((p for p in periods if p["ended_at"] is None), None)
    tracking_enabled = bool(state["enabled"]) if state else None
    rows = []
    for post in posts:
        measured = bool(tracking_enabled and active and post["status"] == "published")
        reason = ("not_published" if post["status"] != "published" else
                  "tracking_not_observed" if state is None else
                  "tracking_disabled" if not tracking_enabled else "current_tracking_interval")
        values = {kind: (aggregates.get((active["id"], post["id"], kind), 0)
                         if measured else None) for kind in KINDS}
        availability = {kind: reason for kind in KINDS}
        if not _redirect_available(post):
            values["offer_click"] = None
            availability["offer_click"] = "no_affiliate_offer" if not post.get("offer_id") else "direct_link_not_measured"
        total_recorded = {kind: (sum(count for (period_id, pid, key), count in aggregates.items()
                                         if pid == post["id"] and key == kind) if periods else None)
                          for kind in KINDS}
        if post["status"] != "published":
            # A global tracking interval says nothing about traffic for a draft
            # or failed post. Keep any actual old counts without inventing zero.
            total_recorded = {kind: count if count else None for kind, count in total_recorded.items()}
        if not _redirect_available(post) and not total_recorded.get("offer_click"):
            total_recorded["offer_click"] = None
        rows.append({"post_id": post["id"], "page_id": post["page_id"],
                     "measurement_status": reason,
                     "request_availability": availability,
                     "current_period_started_at": active["started_at"] if measured else None,
                     "measured_through": at if measured else None,
                     "current_period_requests": values,
                     "recorded_requests_across_tracking_periods": total_recorded})
    return {"tracking_enabled": tracking_enabled,
            "measurement_started_at": periods[0]["started_at"] if periods else None,
            "active_period_started_at": active["started_at"] if active else None,
            "configuration_last_observed_at": state["observed_at"] if state else None,
            "report_at": at, "coverage_periods": periods, "posts": rows,
            "notes": [
                "Counts are accepted GET requests, not unique people, sales or conversion rates.",
                "HEAD, obvious crawlers, prefetch requests and explicit browser privacy preferences are excluded.",
                "Coverage begins when a running component observes enabled tracking; earlier traffic is unknown.",
                "Periods describe observed configuration, not guaranteed continuous uptime or visitor coverage.",
                "Post availability and publication times can differ within an interval; no funnel rate is inferred.",
                "Offer requests are measured only on permitted local redirects; direct affiliate links remain unknown.",
                "Disabled periods are not filled with zero. Historical recorded requests are retained separately.",
                "No IP addresses, cookies, fingerprints, referrers or user-agent values are stored."
            ]}
