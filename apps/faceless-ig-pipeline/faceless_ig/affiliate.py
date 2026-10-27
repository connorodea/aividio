"""Owner-approved offers and per-post attribution without invented commissions."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .store import Store, utc_now


DISCLOSURE = "Ad — I may earn a commission if you buy through this link."


def offer_expiry(value: str | None) -> datetime | None:
    """Dates are valid through that UTC day; timestamps must include a timezone."""
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError("Offer expiry must be an ISO date or timezone-aware timestamp")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc) + timedelta(days=1)
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Offer expiry timestamps require a timezone")
    return result.astimezone(timezone.utc)


def offer_eligible(offer: dict | None, page_id: str, now: datetime | None = None) -> bool:
    """Live authorization check used for generation, publication and public links."""
    if not isinstance(offer, dict) or offer.get("enabled") is not True or offer.get("approved") is not True:
        return False
    if page_id not in offer.get("page_ids", []):
        return False
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Offer eligibility needs a timezone-aware clock")
    try:
        expiry = offer_expiry(offer.get("valid_until"))
    except (ValueError, OverflowError):
        return False
    return expiry is None or now.astimezone(timezone.utc) < expiry


def offer_matches_snapshot(offer: dict | None, payload: dict | str) -> bool:
    """Do not retarget an existing promotion when its approved product changes."""
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
        original = payload.get("offer")
        return (isinstance(offer, dict) and isinstance(original, dict)
                and all(isinstance(offer.get(key), str) and offer[key] == original.get(key)
                        for key in ("id", "name", "url")))
    except (ValueError, AttributeError, TypeError):
        return False


def select_offer(config: dict, page: dict, draft: dict, sequence: int,
                 recent_offer_ids: tuple[str, ...] | list[str] = ()) -> dict | None:
    """Rotate within the strongest tag-match tier, never by unmeasured revenue.

    The caller supplies previous same-page promotional posts, newest first.
    In a tie, prefer less-used offers, then the least recently used offer,
    then a stable offer ID. Repeating selection against the same snapshot is
    deterministic and independent of configuration list order.
    """
    if sequence % int(page.get("affiliate_every_n_posts", 5)):
        return None
    tags = {str(t).casefold() for t in draft.get("tags", [])}
    usage = Counter(recent_offer_ids)
    last_seen = {}
    for age, offer_id in enumerate(recent_offer_ids):
        last_seen.setdefault(offer_id, age)
    eligible = []
    for offer in config.get("offers", []):
        if not offer_eligible(offer, page["id"]):
            continue
        overlap = tags & {str(t).casefold() for t in offer.get("tags", [])}
        if overlap:
            offer_id = offer["id"]
            eligible.append((-len(overlap), usage[offer_id],
                             -last_seen.get(offer_id, len(recent_offer_ids)), offer_id, offer))
    return min(eligible, key=lambda candidate: candidate[:4])[4] if eligible else None


def tracked_offer_url(offer: dict, post_id: str) -> str:
    """Preserve the original URL unless the program explicitly permits parameters."""
    if not re.fullmatch(r"[a-f0-9]{16}", post_id):
        raise ValueError("Invalid post ID")
    url = offer["url"]
    parsed = urlsplit(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    updates = {}
    if offer.get("allow_utm"):
        updates.update(utm_source="instagram", utm_medium="affiliate",
                       utm_campaign=offer["id"], utm_content=post_id)
    if offer.get("subid_parameter"):
        key = offer["subid_parameter"]
        if not re.fullmatch(r"[A-Za-z0-9_]{1,40}", key):
            raise ValueError("Invalid affiliate sub-ID parameter")
        updates[key] = post_id
    if not updates:
        return url
    pairs = [(k, v) for k, v in pairs if k not in updates]
    return urlunsplit(parsed._replace(query=urlencode(pairs + list(updates.items()))))


def make_caption(draft: dict, post_id: str, photo: dict, offer: dict | None,
                 public_base_url: str) -> str:
    parts = [draft["caption"].strip()]
    if offer:
        if not public_base_url:
            raise ValueError("Affiliate posts require a configured public link-in-bio origin")
        parts.insert(0, DISCLOSURE)
        parts.append(f"Related tool: {offer['name']}. Find this post in the link in bio.")
    parts.append(f"Source: {draft['source_url']}")
    if photo.get("credit"):
        parts.append(photo["credit"])
    else:
        parts.append("Original editorial graphic; illustrative, not documentary.")
    parts.append(f"Post reference: {post_id}")
    caption = "\n\n".join(parts)
    if len(caption) > 2200:
        raise ValueError("Caption exceeds Instagram's 2,200-character limit")
    return caption


def init_commissions(store: Store):
    """Add audit metadata without rewriting or dropping the v0.1 transaction table."""
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS commission_metadata (
            external_id TEXT PRIMARY KEY REFERENCES commissions(external_id),
            network TEXT NOT NULL, source_external_id TEXT NOT NULL,
            offer_id TEXT, source_updated_at TEXT,
            UNIQUE(network, source_external_id)
        );
        CREATE TABLE IF NOT EXISTS commission_history (
            id INTEGER PRIMARY KEY, external_id TEXT NOT NULL,
            recorded_at TEXT NOT NULL, source_updated_at TEXT,
            state_json TEXT NOT NULL
        );
        INSERT OR IGNORE INTO commission_metadata
            (external_id,network,source_external_id,offer_id)
            SELECT c.external_id,'legacy',c.external_id,p.offer_id
            FROM commissions c LEFT JOIN posts p ON p.id=c.post_id;
    """)


def _source_time(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError("updated_at requires an ISO timestamp with timezone") from None
    return parsed.astimezone(timezone.utc).isoformat()


def _commission_key(network: str, source_id: str) -> str:
    # Preserve existing identifiers when no provider namespace was supplied.
    return source_id if network == "legacy" else "network:" + hashlib.sha256(
        (network + "\0" + source_id).encode()).hexdigest()


def import_commissions(store: Store, path) -> int:
    """Import provider-reported transaction snapshots atomically, with audit history.

    Required CSV fields retain the v0.1 format. Optional ``network`` separates
    provider ID spaces, and ``updated_at`` orders status/amount corrections.
    Amounts are nonnegative magnitudes. A reversal changes the transaction's
    state; it is not an additional negative cashflow. The return value includes
    unchanged idempotent rows, but excludes stale provider snapshots.
    """
    init_commissions(store)
    records = []
    with open(path, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        required = {"external_id", "post_id", "amount", "currency", "status"}
        if (not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames))
                or not required.issubset(reader.fieldnames)):
            raise ValueError("Commission CSV needs unique external_id,post_id,amount,currency,status columns")
        for index, row in enumerate(reader, 1):
            if index > 50_000:
                raise ValueError("Commission import exceeds the 50,000-row limit")
            if None in row or any(row.get(key) is None for key in required):
                raise ValueError("Malformed commission CSV row")
            source_id = row["external_id"].strip()
            network = (row.get("network") or "legacy").strip()
            if (not source_id or len(source_id) > 150
                    or any(ord(c) < 32 for c in source_id)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,49}", network)):
                raise ValueError("Supply a transaction ID and lowercase provider network slug")
            post = store.get(row["post_id"])
            if not post or post["status"] != "published" or not post.get("offer_id") or not post.get("media_id"):
                raise ValueError("Commissions must reference a published affiliate post with a known media ID")
            try:
                snapshot = json.loads(post["payload"]) if isinstance(post["payload"], str) else post["payload"]
                original_offer = snapshot.get("offer", {})
                if (original_offer.get("id") != post["offer_id"]
                        or original_offer.get("approved") is not True):
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                raise ValueError("Commission post is missing its approved affiliate offer snapshot") from None
            if row["status"] not in {"pending", "approved", "paid", "reversed"}:
                raise ValueError("Commission status must be pending, approved, paid or reversed")
            if not re.fullmatch(r"[A-Z]{3}", row["currency"]):
                raise ValueError("Use uppercase three-letter currency codes")
            try:
                amount = Decimal(row["amount"])
                cents = amount * 100
                if (not amount.is_finite() or amount < 0 or cents != cents.to_integral_value()
                        or cents > 2**63 - 1):
                    raise ValueError("Commission amounts must be nonnegative with at most two decimal places")
                cents = int(cents)
            except (InvalidOperation, OverflowError):
                raise ValueError("Invalid commission amount") from None
            records.append({"external_id": _commission_key(network, source_id),
                "network": network, "source_external_id": source_id, "post_id": post["id"],
                "offer_id": post["offer_id"], "amount_cents": cents, "currency": row["currency"],
                "status": row["status"], "source_updated_at": _source_time(row.get("updated_at"))})
    count = 0
    order = {"pending": 0, "approved": 1, "paid": 2, "reversed": 3}
    with store.db:
        for record in records:
            existing = store.db.execute("SELECT c.*,m.network,m.source_external_id,m.offer_id,m.source_updated_at "
                "FROM commissions c JOIN commission_metadata m ON m.external_id=c.external_id "
                "WHERE c.external_id=?", (record["external_id"],)).fetchone()
            if existing:
                for field in ("post_id", "offer_id", "network", "source_external_id", "currency"):
                    if existing[field] != record[field]:
                        raise ValueError("A commission's post, offer, network and currency cannot be reassigned")
                old_time, new_time = existing["source_updated_at"], record["source_updated_at"]
                changed = any(existing[field] != record[field] for field in ("amount_cents", "status"))
                if old_time and new_time and new_time < old_time:
                    continue
                if old_time and (not new_time or new_time == old_time) and changed:
                    raise ValueError("Commission correction requires a newer provider updated_at")
                correction = (existing["amount_cents"] != record["amount_cents"] or
                              order[record["status"]] < order[existing["status"]])
                if correction and (not new_time or (old_time and new_time <= old_time)):
                    raise ValueError("Amount changes or status downgrades require a newer updated_at")
                if not changed and (not new_time or new_time == old_time):
                    count += 1
                    continue
                if not new_time:
                    record["source_updated_at"] = old_time
            at = utc_now()
            store.db.execute("""INSERT INTO commissions
                (external_id,post_id,amount_cents,currency,status,recorded_at) VALUES(?,?,?,?,?,?)
                ON CONFLICT(external_id) DO UPDATE SET amount_cents=excluded.amount_cents,
                status=excluded.status,recorded_at=excluded.recorded_at""",
                (record["external_id"], record["post_id"], record["amount_cents"],
                 record["currency"], record["status"], at))
            store.db.execute("""INSERT INTO commission_metadata
                (external_id,network,source_external_id,offer_id,source_updated_at) VALUES(?,?,?,?,?)
                ON CONFLICT(external_id) DO UPDATE SET source_updated_at=excluded.source_updated_at""",
                (record["external_id"], record["network"], record["source_external_id"],
                 record["offer_id"], record["source_updated_at"]))
            store.db.execute("INSERT INTO commission_history(external_id,recorded_at,source_updated_at,state_json) "
                "VALUES(?,?,?,?)", (record["external_id"], at, record["source_updated_at"],
                                    json.dumps(record, sort_keys=True)))
            count += 1
    return count
