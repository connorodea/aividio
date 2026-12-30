"""Versioned generation checkpoints: reuse completed work without bypassing checks."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .content import validate_grounding
from .store import Store


def fingerprint(config: dict, page: dict) -> str:
    """Only writing policy affects text reuse; layout and retry limits may change."""
    llm = config.get("llm", {})
    policy = {
        "version": "verified-draft-0.3.0",
        "page": {key: page.get(key) for key in (
            "id", "brand", "niche", "audience", "topic_tags", "feeds",
            "allowed_domains", "source_max_age_days", "editorial")},
        "llm": {"model": llm.get("model"), "endpoint": os.getenv(
            llm.get("base_url_env", "LLM_BASE_URL"),
            llm.get("base_url", "https://api.openai.com/v1"))},
    }
    # Preserve legacy fingerprints for headline-only pages. Enabling takeaway
    # requires a fresh draft so an old verified checkpoint cannot skip its check.
    if "takeaway" in page.get("creative", {}).get("formats", ["headline"]):
        policy["takeaway_required"] = True
    return hashlib.sha256(json.dumps(policy, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def remove_checkpoint(store: Store, page_id: str, slot: str):
    with store.db:
        store.db.execute("DELETE FROM generation_checkpoints WHERE page_id=? AND slot=?", (page_id, slot))


def save_checkpoint(store: Store, config: dict, page: dict, slot: str,
                    record: dict, now: datetime):
    if now.tzinfo is None or record.get("stage") not in {"written", "verified"}:
        raise ValueError("Checkpoint needs a valid stage and aware timestamp")
    with store.db:
        store.db.execute("""INSERT INTO generation_checkpoints VALUES(?,?,?,?,?,?)
            ON CONFLICT(page_id,slot) DO UPDATE SET record=excluded.record,
            fingerprint=excluded.fingerprint,updated_at=excluded.updated_at""",
            (page["id"], slot, json.dumps(record, ensure_ascii=False), fingerprint(config, page),
             now.isoformat(), now.isoformat()))


def load_checkpoint(store: Store, config: dict, page: dict, slot: str,
                    now: datetime) -> dict | None:
    row = store.db.execute("SELECT * FROM generation_checkpoints WHERE page_id=? AND slot=?",
                           (page["id"], slot)).fetchone()
    if row is None:
        return None
    reason = "checkpoint_invalid"
    try:
        if now.tzinfo is None:
            raise ValueError("Clock must be timezone-aware")
        scheduled = datetime.fromisoformat(slot)
        if (scheduled.tzinfo is None or scheduled + timedelta(
                minutes=config.get("max_publish_lateness_minutes", 120)) < now):
            reason = "checkpoint_publication_window_expired"
            raise ValueError
        if row["fingerprint"] != fingerprint(config, page):
            reason = "checkpoint_policy_changed"
            raise ValueError
        created = datetime.fromisoformat(row["created_at"])
        if (created.tzinfo is None or created > now or
                now - created > timedelta(hours=config.get("checkpoint_max_age_hours", 24))):
            reason = "checkpoint_expired"
            raise ValueError
        record = json.loads(row["record"])
        if not isinstance(record, dict) or record.get("stage") not in {"written", "verified"}:
            raise ValueError
        article = record["article"]
        draft = record["draft"]
        if not isinstance(article, dict) or not isinstance(draft, dict):
            raise ValueError
        published = datetime.fromisoformat(article["published_at"].replace("Z", "+00:00"))
        if (published.tzinfo is None or published > now or
                now - published > timedelta(days=page.get("source_max_age_days", 14))):
            reason = "checkpoint_source_expired"
            raise ValueError
        url = urlsplit(article["url"])
        domains = [str(domain).casefold().rstrip(".") for domain in page.get("allowed_domains", [])]
        host = (url.hostname or "").casefold().rstrip(".")
        if (url.scheme != "https" or url.username or url.password or url.port not in (None, 443)
                or not any(host == domain or host.endswith("." + domain) for domain in domains)):
            raise ValueError
        if validate_grounding(draft, article):
            raise ValueError
        if ("takeaway" in page.get("creative", {}).get("formats", ["headline"])
                and not isinstance(draft.get("takeaway"), str)):
            raise ValueError
        if record["stage"] == "verified" and record.get("verification", {}).get("approved") is not True:
            raise ValueError
        if type(record.get("asset_attempts", 0)) is not int or record.get("asset_attempts", 0) < 0:
            raise ValueError
        if store.source_seen(page["id"], article["url"]):
            reason = "checkpoint_source_already_used"
            raise ValueError
        return record
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        remove_checkpoint(store, page["id"], slot)
        store.event(reason, {"page_id": page["id"], "slot": slot})
        return None


def reserved_source_urls(store: Store, config: dict, page: dict, slot: str,
                         now: datetime) -> set[str]:
    """Do not pay to write a second slot for an article already being completed."""
    rows = store.db.execute("SELECT slot FROM generation_checkpoints WHERE page_id=? AND slot<>?",
                            (page["id"], slot)).fetchall()
    reserved = set()
    for row in rows:
        checkpoint = load_checkpoint(store, config, page, row["slot"], now)
        if checkpoint:
            reserved.add(checkpoint["article"]["url"])
    return reserved


def checkpoint_slots(store: Store, page_id: str, now: datetime, lateness_minutes: int) -> list[str]:
    """Include previously begun due work only while its publishing window is open."""
    earliest = now - timedelta(minutes=lateness_minutes)
    result = []
    for row in store.db.execute("SELECT slot FROM generation_checkpoints WHERE page_id=?", (page_id,)):
        try:
            when = datetime.fromisoformat(row[0])
            if when.tzinfo is not None and earliest <= when <= now:
                result.append(row[0])
        except ValueError:
            continue
    return result


def checkpoint_status(store: Store) -> list[dict]:
    rows = []
    for row in store.db.execute("SELECT * FROM generation_checkpoints ORDER BY slot LIMIT 50"):
        try:
            record = json.loads(row["record"])
            rows.append({"page_id": row["page_id"], "slot": row["slot"],
                         "stage": record.get("stage"), "asset_attempts": record.get("asset_attempts", 0),
                         "created_at": row["created_at"], "updated_at": row["updated_at"]})
        except (ValueError, AttributeError):
            rows.append({"page_id": row["page_id"], "slot": row["slot"], "stage": "invalid"})
    return rows
