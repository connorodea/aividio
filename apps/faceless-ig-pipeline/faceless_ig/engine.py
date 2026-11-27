"""Bounded generation, scheduling and recoverable publication."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .affiliate import make_caption, offer_eligible, offer_matches_snapshot, select_offer
from .content import ContentError, discover, draft_article, fetch_photo, validate_photo, verify_draft
from .checkpoints import checkpoint_slots, load_checkpoint, remove_checkpoint, reserved_source_urls, save_checkpoint
from .creative import render_card
from .editorial import is_near_duplicate, plan_candidates
from .exports import export_post, repair_exports
from .publisher import InstagramPublisher, PublisherError, PublishUncertain
from .store import Store

LOG = logging.getLogger(__name__)


class GenerationDeferred(RuntimeError):
    """A recoverable condition before or between bounded generation attempts."""

    def __init__(self, reason: str, retry_after: int = 900):
        super().__init__(reason)
        self.retry_after = retry_after


def generation_readiness(config: dict) -> list[str]:
    """Detect missing prerequisites before using paid model calls or attempt slots."""
    missing = []
    llm = config.get("llm", {})
    if not llm.get("model"):
        missing.append("llm_model")
    if not os.environ.get(llm.get("api_key_env", "OPENAI_API_KEY"), "").strip():
        missing.append("llm_api_key")
    images = config.get("images", {})
    if (images.get("provider", "pexels") == "pexels"
            and not images.get("allow_editorial_graphic_fallback", False)
            and not os.environ.get(images.get("api_key_env", "PEXELS_API_KEY"), "").strip()):
        missing.append("photo_api_key")
    return missing


def _now(store: Store) -> datetime:
    # Tests may inject a clock. Live runs always refresh it after slow network work.
    return getattr(store, "_injected_clock", None) or datetime.now(timezone.utc)


def _account_key(page: dict, operation: str) -> str:
    account = page.get("instagram", {})
    account_id = account.get("account_id") or os.getenv(account.get("account_id_env", "IG_ACCOUNT_ID"))
    return operation + ":account:" + (account_id or page["id"])


def _job_failure(config: dict, store: Store, key: str, now: datetime, exc: Exception):
    delay = store.fail(key, now, type(exc).__name__,
                       config.get("retry_base_seconds", 300),
                       config.get("retry_max_seconds", 21600), getattr(exc, "retry_after", None))
    return delay


def future_slots(page: dict, now: datetime, horizon_hours: int = 24) -> list[str]:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    zone = ZoneInfo(page.get("timezone", "America/Denver"))
    now = now.astimezone(timezone.utc)
    local = now.astimezone(zone)
    end = now + timedelta(hours=horizon_hours)
    result = set()
    days = (end.astimezone(zone).date() - local.date()).days + 1
    for delta in range(days):
        day = local.date() + timedelta(days=delta)
        for clock in page["slots"]:
            hour, minute = map(int, clock.split(":"))
            value = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            # Skip nonexistent spring-forward local times; use fold=0 once on fall-back.
            utc = value.astimezone(timezone.utc)
            if utc.astimezone(zone).replace(tzinfo=None) != value.replace(tzinfo=None):
                continue
            if now <= utc < end:
                result.add(utc.isoformat())
    return sorted(result)


def publisher_for(config: dict, page: dict) -> InstagramPublisher:
    account = page.get("instagram", {})
    token = os.environ.get(account.get("token_env", "IG_ACCESS_TOKEN"), "")
    account_id = account.get("account_id") or os.environ.get(
        account.get("account_id_env", "IG_ACCOUNT_ID"), "")
    version = config.get("graph_api_version") or os.environ.get("META_GRAPH_API_VERSION", "")
    if not version or not account_id or not token:
        raise ValueError("Meta API version, Instagram account ID and access token are required")
    return InstagramPublisher(version, account_id, token,
                              login_method=account.get("login_method", "instagram"))


def check_publisher_identity(page: dict, publisher: InstagramPublisher,
                             store: Store | None = None, *, bind: bool = False) -> dict:
    """Bind the token to the operator-selected account before any public write."""
    account = page.get("instagram", {})
    expected_name = account.get("expected_username", "")
    expected_id = account.get("account_id") or os.environ.get(
        account.get("account_id_env", "IG_ACCOUNT_ID"), "")
    if not isinstance(expected_name, str) or not re.fullmatch(r"[A-Za-z0-9_.]{1,30}", expected_name):
        raise ValueError("Configure instagram.expected_username before checking or publishing live")
    if not isinstance(expected_id, str) or not re.fullmatch(r"[1-9][0-9]{0,39}", expected_id):
        raise ValueError("Configure the expected numeric Instagram account ID")
    identity = publisher.identity()
    if identity.get("id") != expected_id:
        raise ValueError("Meta account identity does not match the configured account ID")
    if str(identity.get("username", "")).casefold() != expected_name.casefold():
        raise ValueError("Meta account username does not match instagram.expected_username")
    if store is not None:
        key = "account_binding:" + page["id"]
        bound = store.state(key)
        if bound and bound.get("id") != identity["id"]:
            raise ValueError("Page is bound to a different Instagram account; create a new page ID")
        if bind and not bound:
            store.set_state(key, identity)
    return identity


def check_media_owner(identity: dict, media: dict):
    username = media.get("username")
    owner = media.get("owner")
    owner_id = owner.get("id") if isinstance(owner, dict) else owner
    if (not username and not owner_id) or (
        username and str(username).casefold() != identity["username"].casefold()
    ) or (owner_id and owner_id != identity["id"]):
        raise ValueError("Remote media owner does not match the configured account")


def _record_failure(store: Store, kind: str, exc: Exception, post_id: str | None = None):
    # Third-party exception messages may contain authenticated URLs; never persist them.
    detail = {"error_type": type(exc).__name__}
    store.event(kind, detail, post_id)
    LOG.warning("%s: %s%s", kind, detail["error_type"], f" post={post_id}" if post_id else "")


def generate_for_slot(config: dict, page: dict, slot: str, store: Store) -> str | None:
    from .creative_plan import choose_template, choose_format
    if store.state("paused:*", False) or store.state("paused:" + page["id"], False):
        raise GenerationDeferred("operator_paused", 60)
    if store.slot_exists(page["id"], slot):
        remove_checkpoint(store, page["id"], slot)
        return None
    now = _now(store)
    checkpoint = load_checkpoint(store, config, page, slot, now)
    verified = bool(checkpoint and checkpoint["stage"] == "verified")
    if not verified:
        if store.attempts(page["id"], slot) >= config.get("generation_attempts_per_slot", 2):
            return None
        missing = generation_readiness(config)
        if missing:
            raise GenerationDeferred("missing_configuration:" + ",".join(missing), 900)
    recent = store.rows(page_id=page["id"], limit=100)
    if checkpoint is None:
        cache_identity = json.dumps(
            {k: page.get(k) for k in ("feeds", "allowed_domains", "source_max_age_days",
                                      "niche", "topic_tags", "editorial")}, sort_keys=True)
        cache_key = "discovery:" + hashlib.sha256(cache_identity.encode()).hexdigest()
        articles = store.cache_get(cache_key, now)
        if articles is None:
            articles = discover(page["feeds"], page["allowed_domains"],
                                max_age_days=page.get("source_max_age_days", 14), limit=12,
                                page=page)
            store.cache_set(cache_key, articles, now, config.get("discovery_cache_minutes", 15) * 60)
        candidates = plan_candidates(articles, page, recent, now=now)
        reserved = reserved_source_urls(store, config, page, slot, now)
        candidate = next((c for c in candidates if c["article"]["url"] not in reserved
                          and store.source_retryable(page["id"], c["article"]["url"])), None)
        if candidate is None:
            raise GenerationDeferred("no_fresh_relevant_source", config.get("discovery_cache_minutes", 15) * 60)
        article, editorial = candidate["article"], candidate["editorial"]
    else:
        article, editorial = checkpoint["article"], checkpoint["editorial"]
    if not verified:
        if store.state("paused:*", False) or store.state("paused:" + page["id"], False):
            raise GenerationDeferred("operator_paused", 60)
        now = _now(store)
        day = now.astimezone(ZoneInfo(config.get("budget_timezone", "America/Denver"))).date().isoformat()
        if not store.reserve_generation_budget(day, page["id"],
                config.get("daily_generation_attempts", 12), page.get("daily_generation_attempts", 4)):
            raise GenerationDeferred("daily_generation_budget_exhausted", 3600)
        store.attempt(page["id"], slot)
        if checkpoint is None:
            if not store.attempt_source(page["id"], article["url"]):
                return None
            draft = draft_article(article, {**page, "_editorial_plan": editorial}, config["llm"])
            checkpoint = {"stage": "written", "article": article, "editorial": editorial,
                          "draft": draft, "asset_attempts": 0}
            save_checkpoint(store, config, page, slot, checkpoint, _now(store))
    draft = checkpoint["draft"]
    if is_near_duplicate(draft.get("headline", ""), draft.get("highlight", ""), recent,
                         threshold=page.get("editorial", {}).get("duplicate_threshold", 0.82)):
        store.reject_source(page["id"], article["url"])
        remove_checkpoint(store, page["id"], slot)
        store.event("near_duplicate_rejected", {"page_id": page["id"], "source_url": article["url"]})
        return None
    if not verified:
        if store.state("paused:*", False) or store.state("paused:" + page["id"], False):
            raise GenerationDeferred("operator_paused", 60)
        verdict = verify_draft(draft, article, config["llm"])
        if verdict.get("approved") is not True:
            store.reject_source(page["id"], article["url"])
            remove_checkpoint(store, page["id"], slot)
            store.event("grounding_rejected", {"page_id": page["id"], "slot": slot,
                                              "source_url": article["url"],
                                              "reasons": verdict.get("reasons", [])})
            return None
        checkpoint.update(stage="verified", verification=verdict)
        save_checkpoint(store, config, page, slot, checkpoint, _now(store))
    verdict = checkpoint["verification"]
    if store.state("paused:*", False) or store.state("paused:" + page["id"], False):
        raise GenerationDeferred("operator_paused", 60)
    canonical = " ".join((draft["headline"] + " " + draft["highlight"]).casefold().split())
    content_hash = hashlib.sha256(canonical.encode()).hexdigest()
    post_id = hashlib.sha256((page["id"] + slot + article["url"]).encode()).hexdigest()[:16]
    data_dir = Path(config["data_dir"])
    media = data_dir / "media"
    media.mkdir(parents=True, exist_ok=True)
    photo = {}
    background = None
    image_cfg = config.get("images", {})
    photo_path = data_dir / "photos" / f"{post_id}.jpg"
    saved_photo = checkpoint.get("photo", {})
    if (image_cfg.get("provider", "pexels") == "pexels" and isinstance(saved_photo, dict)
            and saved_photo.get("path") == str(photo_path) and photo_path.is_file()
            and not photo_path.is_symlink() and photo_path.stat().st_size <= 15_000_000):
        cached_stat = photo_path.stat()
        cached_bytes = photo_path.read_bytes()
        if checkpoint.get("photo_sha256") == hashlib.sha256(cached_bytes).hexdigest():
            try:
                # Older versions could hash a truncated or unsupported response.
                # Matching bytes alone do not make the cached image usable.
                validate_photo(cached_bytes)
            except ContentError:
                # This exact managed file has failed decoding. Remove it before
                # dropping the reference: otherwise fallback/deferred fetching
                # leaves a corrupt orphan that makes a full backup unrestorable.
                # Refuse to unlink a replacement file or a redirected directory.
                if photo_path.is_symlink() or photo_path.parent.is_symlink():
                    raise GenerationDeferred("cached_photo_changed_during_validation", 60)
                try:
                    current_stat = photo_path.stat()
                except FileNotFoundError:
                    current_stat = None
                if current_stat is not None:
                    fields = ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
                    if any(getattr(current_stat, field) != getattr(cached_stat, field) for field in fields):
                        raise GenerationDeferred("cached_photo_changed_during_validation", 60)
                    photo_path.unlink()
                checkpoint.pop("photo", None)
                checkpoint.pop("photo_sha256", None)
                save_checkpoint(store, config, page, slot, checkpoint, _now(store))
                store.event("cached_photo_rejected", {"page_id": page["id"], "slot": slot})
            else:
                photo = saved_photo
                background = photo_path
    key = os.environ.get(image_cfg.get("api_key_env", "PEXELS_API_KEY"), "")
    if (image_cfg.get("provider", "pexels") == "pexels" and background is None and not key
            and not image_cfg.get("allow_editorial_graphic_fallback", False)):
        raise GenerationDeferred("missing_configuration:photo_api_key", 900)
    if checkpoint.get("asset_attempts", 0) >= config.get("asset_attempts_per_slot", 3):
        raise GenerationDeferred("asset_attempt_limit", 3600)
    templates = page.get("creative", {}).get("templates", ["photo-headline"])
    if checkpoint.get("template_id") not in templates:
        checkpoint["template_id"] = choose_template(page, recent, post_id)
    formats = page.get("creative", {}).get("formats", ["headline"])
    if checkpoint.get("format_id") not in formats:
        checkpoint["format_id"] = choose_format(page, recent, post_id)
    checkpoint["asset_attempts"] = checkpoint.get("asset_attempts", 0) + 1
    save_checkpoint(store, config, page, slot, checkpoint, _now(store))
    if image_cfg.get("provider", "pexels") == "pexels":
        if background is None and key:
            photo = fetch_photo(draft["image_query"], photo_path, key, seed=post_id)
            background = Path(photo["path"])
            checkpoint["photo"] = photo
            checkpoint["photo_sha256"] = hashlib.sha256(background.read_bytes()).hexdigest()
            save_checkpoint(store, config, page, slot, checkpoint, _now(store))
    elif image_cfg["provider"] != "editorial_graphic":
        raise ValueError("Unsupported image provider")
    offer = select_offer(config, page, draft, store.count_posts(page["id"]) + 1,
                         store.recent_offer_ids(page["id"], before_slot=slot))
    if offer and not config["public_base_url"]:
        store.event("offer_skipped_no_public_url", {"offer_id": offer["id"]}, post_id)
        offer = None
    path = media / f"{post_id}.jpg"
    layout = render_card(
        headline=draft["headline"], highlight=draft["highlight"], brand=page["brand"],
        category=draft["category"], output=path, background=background,
        disclosure="AD / AFFILIATE LINK" if offer else None,
        source_label=urlsplit(article["url"]).hostname,
        accent=page.get("accent", "#C7F24B"), template_id=checkpoint["template_id"],
        format_id=checkpoint["format_id"], takeaway=draft.get("takeaway"))
    caption = make_caption(draft, post_id, photo, offer, config["public_base_url"])
    payload = {"draft": draft, "verification": verdict, "photo": photo, "layout": layout,
               "editorial": editorial,
               "article": article, "offer": offer}
    post = {"id": post_id, "page_id": page["id"], "slot": slot,
            "source_url": article["url"], "content_hash": content_hash,
            "status": "ready", "payload": payload, "image_path": str(path),
            "caption": caption, "offer_id": offer["id"] if offer else None}
    if not store.add(post):
        remove_checkpoint(store, page["id"], slot)
        store.event("duplicate_suppressed", {"page_id": page["id"], "slot": slot})
        return None
    remove_checkpoint(store, page["id"], slot)
    try:
        export_post(data_dir, store.get(post_id))
    except (OSError, ValueError) as exc:
        _record_failure(store, "export_deferred", exc, post_id)
    store.event("generated", {"slot": slot, "offer_id": post["offer_id"]}, post_id)
    return post_id


def _match_published(store: Store, post: dict, publisher: InstagramPublisher) -> bool:
    matches = [row for row in publisher.recent_media() if row.get("caption") == post["caption"]]
    if len(matches) == 1:
        row = matches[0]
        store.update(post["id"], status="published", media_id=row["id"],
                     permalink=row.get("permalink"))
        store.event("publication_reconciled", {"media_id": row["id"]}, post["id"])
        return True
    return False


def recover_publication(store: Store, post: dict, publisher: InstagramPublisher):
    """Never resend an uncertain publish. Evidence reconciles it, otherwise hold."""
    if post["status"] == "container_ready":
        return
    if post["status"] == "published_unresolved":
        # Publication is already known. An expired container must never downgrade
        # that knowledge or make the post eligible for another publishing call.
        _match_published(store, post, publisher)
        return
    if not post.get("container_id"):
        store.update(post["id"], status="publish_unknown")
        return
    status = publisher.status(post["container_id"])
    code = status.get("code") or status.get("status_code")
    if _match_published(store, post, publisher):
        return
    if code == "PUBLISHED":
        store.update(post["id"], status="published_unresolved")
        store.event("published_id_pending", {"container_id": post["container_id"]}, post["id"])
    else:
        store.update(post["id"], status="publish_unknown")
        store.event("publish_reconciliation_needed", {"container_status": code}, post["id"])


def _publish_window_expired(config: dict, store: Store, post: dict) -> bool:
    """Call only before a publish request is sent, never during recovery."""
    deadline = datetime.fromisoformat(post["slot"]) + timedelta(
        minutes=config.get("max_publish_lateness_minutes", 120))
    if _now(store) <= deadline:
        return False
    store.update(post["id"], status="missed")
    store.event("publication_window_expired_before_write", {"deadline": deadline.isoformat()}, post["id"])
    return True


def publish_one(config: dict, page: dict, store: Store, post: dict,
                publisher: InstagramPublisher | None = None):
    if not config.get("publishing_enabled") or not page.get("auto_publish"):
        return
    if store.state("paused:*", False) or store.state("paused:" + page["id"], False):
        return
    account_job = _account_key(page, "publish")
    if not store.due(account_job, _now(store)):
        return
    if post["status"] not in {"ready", "container_ready"}:
        return
    if store.unsettled(page["id"]):
        return
    if not config["public_base_url"]:
        raise ValueError("Public HTTPS origin is required to publish media")
    if post["offer_id"]:
        offer = next((o for o in config.get("offers", []) if o["id"] == post["offer_id"]), None)
        if not offer_eligible(offer, page["id"]):
            store.update(post["id"], status="blocked")
            store.event("affiliate_offer_expired_or_revoked", {}, post["id"])
            return
        if not offer_matches_snapshot(offer, post["payload"]):
            store.update(post["id"], status="blocked")
            store.event("affiliate_offer_changed_regeneration_required", {}, post["id"])
            return
    if post["offer_id"] and page.get("instagram", {}).get("login_method") != "facebook":
        store.update(post["id"], status="blocked")
        store.event("affiliate_requires_supported_paid_partnership_route", {}, post["id"])
        return
    publisher = publisher or publisher_for(config, page)
    check_publisher_identity(page, publisher, store, bind=True)
    if post["status"] == "ready":
        quota = publisher.quota()
        remaining = quota.get("remaining")
        if remaining is None or remaining <= 0:
            store.event("publishing_quota_unavailable", {"remaining": remaining}, post["id"])
            store.defer(account_job, _now(store), 900, reason="quota_unavailable")
            return
        image_url = f"{config['public_base_url']}/media/{post['id']}.jpg"
        # A container is not public until media_publish. Retrying creation can leak a
        # harmless unused container, but it cannot create a duplicate Instagram post.
        container_id = publisher.create(image_url, post["caption"], is_affiliate=bool(post["offer_id"]))
        store.update(post["id"], status="container_ready", container_id=container_id)
        post = store.get(post["id"])
    status = publisher.status(post["container_id"])
    code = status.get("code") or status.get("status_code")
    if code == "PUBLISHED":
        if not _match_published(store, post, publisher):
            store.update(post["id"], status="published_unresolved")
        return
    if code in {"ERROR", "EXPIRED"}:
        store.update(post["id"], status="blocked")
        store.event("container_failed", {"container_status": code}, post["id"])
        return
    if code != "FINISHED":
        return  # Poll on the next worker tick, with no blocking sleep.
    if store.state("paused:*", False) or store.state("paused:" + page["id"], False):
        return
    # Identity, quota, creation and status reads can cross the grace deadline.
    # Recheck the live clock at the write boundary, not only when queueing work.
    if _publish_window_expired(config, store, post):
        return
    # Commit BEFORE publishing, so a crash or timeout never causes a blind retry.
    store.update(post["id"], status="publishing")
    # A database wait can itself cross the deadline or allow an operator pause.
    # No publish request has been sent, so reverting this local intent is safe.
    if _publish_window_expired(config, store, post):
        return
    if store.state("paused:*", False) or store.state("paused:" + page["id"], False):
        store.update(post["id"], status="container_ready")
        return
    try:
        media_id = publisher.publish(post["container_id"])
    except PublisherError as exc:
        if isinstance(exc, PublishUncertain):
            store.update(post["id"], status="publish_unknown")
            _record_failure(store, "publish_outcome_unknown", exc, post["id"])
        else:
            # A definite rejection cannot have published the post. Retry only after
            # a persistent cooldown when the provider identifies it as retryable.
            store.update(post["id"], status="container_ready" if getattr(exc, "retryable", False) else "blocked")
            _job_failure(config, store, "publish:" + post["id"], _now(store), exc)
            _job_failure(config, store, account_job, _now(store), exc)
            _record_failure(store, "publish_rejected", exc, post["id"])
        return
    except Exception as exc:
        store.update(post["id"], status="publish_unknown")
        _record_failure(store, "publish_outcome_unknown", exc, post["id"])
        return
    store.update(post["id"], status="published", media_id=media_id)
    store.event("published", {"media_id": media_id}, post["id"])


def collect_insights(config: dict, *, store: Store | None = None,
                     now: datetime | None = None, force: bool = False) -> dict:
    from .analytics import record_insights
    now = now or datetime.now(timezone.utc)
    settings = config.get("insights", {})
    result = {"recorded": [], "errors": 0}
    if not force and not settings.get("enabled", False):
        return result
    owned = store is None
    store = store or Store(Path(config["data_dir"]) / "state.sqlite3")
    publishers = {}
    identities = {}
    page_map = {p["id"]: p for p in config["pages"] if p.get("enabled", True)}
    attempts = 0
    try:
        since = now - timedelta(days=settings.get("lookback_days", 30))
        for post in store.rows(limit=500):
            if (post["status"] != "published" or not post.get("media_id")
                    or post["page_id"] not in page_map
                    or datetime.fromisoformat(post["slot"]) < since):
                continue
            key = "insights:" + post["id"]
            page = page_map[post["page_id"]]
            account_key = _account_key(page, "insights")
            if not store.due(key, now) or not store.due(account_key, now):
                continue
            if attempts >= settings.get("max_posts_per_tick", 6):
                break
            attempts += 1
            try:
                if post["page_id"] not in publishers:
                    pub = publisher_for(config, page)
                    identities[post["page_id"]] = check_publisher_identity(page, pub, store)
                    publishers[post["page_id"]] = pub
                pub = publishers[post["page_id"]]
                media = pub.media_details(post["media_id"])
                check_media_owner(identities[post["page_id"]], media)
                response = pub.media_insights(post["media_id"], metrics=settings.get("metrics"))
                record_insights(store, post["id"], response, observed_at=now.isoformat())
                store.clear_job(key)
                store.clear_job(account_key)
                store.defer(key, now, settings.get("interval_hours", 6) * 3600, reason="collection_interval")
                result["recorded"].append(post["id"])
            except Exception as exc:
                _job_failure(config, store, key, now, exc)
                if (not isinstance(exc, PublisherError) or getattr(exc, "retryable", False)
                        or getattr(exc, "http_status", None) in {401, 403, 429}
                        or getattr(exc, "api_code", None) in {4, 10, 17, 32, 190, 200, 294, 613}):
                    _job_failure(config, store, account_key, now, exc)
                _record_failure(store, "insights_error", exc, post["id"])
                result["errors"] += 1
        return result
    finally:
        if owned:
            store.close()


def _recover_due(config: dict, pages: dict, store: Store, result: dict):
    """Reconcile uncertain writes first, without unbounded remote API work."""
    eligible = [pid for pid, page in pages.items() if page.get("auto_publish")]
    if not eligible:
        return
    now = _now(store)
    batch = store.recovery_batch(eligible, now, limit=config.get("max_recovery_per_tick", 6),
                                 after_id=store.state("recovery_cursor"))
    for post in batch:
        now = _now(store)
        # Save scan progress before remote reads. Uncertain writes remain held,
        # and a crash only delays a later read; it never permits resubmission.
        store.set_state("recovery_cursor", post["id"], now)
        page = pages[post["page_id"]]
        key = "recovery:" + post["id"]
        if not store.due(key, now):
            continue
        try:
            publisher = publisher_for(config, page)
            check_publisher_identity(page, publisher, store)
            recover_publication(store, post, publisher)
            store.clear_job(key)
            if store.get(post["id"])["status"] != "published":
                store.defer(key, _now(store), config.get("reconcile_interval_minutes", 15) * 60,
                            reason="awaiting_publication_evidence")
        except Exception as exc:
            _job_failure(config, store, key, _now(store), exc)
            _record_failure(store, "recovery_error", exc, post["id"])
            result["errors"] += 1


def _publish_due(config: dict, pages: dict, store: Store, result: dict,
                 work_budget: dict | None = None):
    """Bound expiry maintenance and eligible publishing across both tick passes."""
    if not config.get("publishing_enabled"):
        return
    eligible = [pid for pid, page in pages.items() if page.get("auto_publish")]
    if not eligible:
        return
    if work_budget is None:
        work_budget = {"publish": config.get("max_publish_per_tick", 6),
                       "expire": config.get("max_expired_per_tick", 100), "seen": set()}
    now = _now(store)
    oldest = now - timedelta(minutes=config.get("max_publish_lateness_minutes", 120))
    if work_budget["expire"] > 0:
        # Stale posts are never submitted. Cleanup progresses by changing their
        # status, leaving the next bounded batch visible on the next tick.
        for post in store.expired_batch(eligible, oldest, limit=work_budget["expire"]):
            store.update(post["id"], status="missed")
            work_budget["expire"] -= 1
    if work_budget["publish"] <= 0:
        return
    posts = store.publish_batch(eligible, now, oldest, limit=work_budget["publish"],
                                after=store.state("publish_cursor"),
                                exclude_ids=work_budget.setdefault("seen", set()))
    for post in posts:
        now = _now(store)
        # Persist fair continuation even when a due post cannot make progress
        # because another same-page outcome is still uncertain.
        store.set_state("publish_cursor", {"slot": post["slot"], "id": post["id"]}, now)
        work_budget["publish"] -= 1
        work_budget["seen"].add(post["id"])
        slot = datetime.fromisoformat(post["slot"])
        if slot < now - timedelta(minutes=config.get("max_publish_lateness_minutes", 120)):
            store.update(post["id"], status="missed")
            continue
        key = "publish:" + post["id"]
        if slot > now or not store.due(key, now):
            continue
        page = pages[post["page_id"]]
        try:
            publish_one(config, page, store, post)
            current_status = store.get(post["id"])["status"]
            if current_status == "published":
                result["published"].append(post["id"])
                store.clear_job(key)
            elif current_status == "container_ready" and store.due(key, now):
                store.defer(key, now, 60, reason="container_processing")
        except PublisherError as exc:
            if not getattr(exc, "retryable", False) and not isinstance(exc, PublishUncertain):
                store.update(post["id"], status="blocked")
            _job_failure(config, store, key, now, exc)
            if getattr(exc, "retryable", False) or getattr(exc, "api_code", None) in {10, 190, 200}:
                _job_failure(config, store, _account_key(page, "publish"), now, exc)
            _record_failure(store, "publisher_error", exc, post["id"])
            result["errors"] += 1
        except Exception as exc:
            _job_failure(config, store, key, now, exc)
            _record_failure(store, "publish_error", exc, post["id"])
            result["errors"] += 1


def tick(config: dict, now: datetime | None = None) -> dict:
    injected_clock = now
    now = now or datetime.now(timezone.utc)
    store = Store(Path(config["data_dir"]) / "state.sqlite3")
    store._injected_clock = injected_clock
    result = {"generated": [], "published": [], "errors": 0, "generation_attempts": 0,
              "deferred": 0, "paused": False, "insights_recorded": 0, "exports_repaired": 0}
    store.set_state("tick_started_at", now.isoformat(), now)
    pages = {p["id"]: p for p in config["pages"] if p.get("enabled", True)
             and not store.state("paused:" + p["id"], False)}
    try:
        if store.state("paused:*", False):
            result["paused"] = True
            return result
        if config.get("publishing_enabled"):
            _recover_due(config, pages, store, result)
        # Both due passes share these caps, including after slow generation.
        publish_budget = {"publish": config.get("max_publish_per_tick", 6),
                          "expire": config.get("max_expired_per_tick", 100), "seen": set()}
        _publish_due(config, pages, store, result, publish_budget)
        # Persist rotation so a large first page does not monopolize a small tick budget.
        ordered = list(pages.values())
        if ordered:
            offset = store.state("page_rotation", 0) % len(ordered)
            ordered = ordered[offset:] + ordered[:offset]
            store.set_state("page_rotation", offset + 1, now)
        for page in ordered:
            now = _now(store)
            slots = set(future_slots(page, now, config.get("lookahead_hours", 24)))
            slots.update(checkpoint_slots(store, page["id"], now,
                                           config.get("max_publish_lateness_minutes", 120)))
            for slot in sorted(slots):
                key = "generation:" + page["id"] + ":" + slot
                saved = load_checkpoint(store, config, page, slot, now)
                asset_resume = bool(saved and saved["stage"] == "verified")
                if (store.slot_exists(page["id"], slot)
                        or (asset_resume and saved.get("asset_attempts", 0) >= config.get("asset_attempts_per_slot", 3))
                        or (not asset_resume and store.attempts(page["id"], slot) >= config.get("generation_attempts_per_slot", 2))
                        or not store.due(key, now)):
                    continue
                if result["generation_attempts"] >= config.get("max_posts_per_tick", 4):
                    break
                result["generation_attempts"] += 1
                try:
                    post_id = generate_for_slot(config, page, slot, store)
                    if post_id:
                        result["generated"].append(post_id)
                        store.clear_job(key)
                    else:
                        store.defer(key, now, config.get("retry_base_seconds", 300), reason="quality_gate")
                except GenerationDeferred as exc:
                    store.defer(key, now, exc.retry_after, reason=str(exc))
                    store.event("generation_deferred", {"page_id": page["id"], "slot": slot,
                                                        "reason": str(exc)})
                    result["deferred"] += 1
                except Exception as exc:
                    _job_failure(config, store, key, now, exc)
                    _record_failure(store, "generation_error", exc)
                    result["errors"] += 1
        # Refresh the live clock after generation; a delayed pass cannot bypass lateness.
        _publish_due(config, pages, store, result, publish_budget)
        insights_config = {**config, "pages": list(pages.values())}
        measured = collect_insights(insights_config, store=store, now=_now(store))
        result["insights_recorded"] = len(measured["recorded"])
        result["errors"] += measured["errors"]
        if store.due("export_repair", _now(store)):
            exports = repair_exports(config, store=store, limit=8)
            result["exports_repaired"] = len(exports["repaired"])
            result["errors"] += exports["errors"]
            if exports["errors"]:
                store.defer("export_repair", _now(store), 300, reason="export_io_error")
            else:
                store.clear_job("export_repair")
        return result
    finally:
        finished = _now(store)
        store.set_state("heartbeat", {"at": finished.isoformat(), "result": result}, finished)
        store.set_state("tick_started_at", None)
        store.close()
