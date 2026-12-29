"""Configuration validation; credentials live only in environment variables."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .affiliate import offer_expiry


class ConfigError(ValueError):
    pass


def https_url(value: str, *, allow_empty: bool = False) -> str:
    if not value and allow_empty:
        return value
    try:
        parsed = urlsplit(value)
        valid = (isinstance(value, str) and not any(c.isspace() or ord(c) < 32 for c in value)
                 and "\\" not in value and parsed.scheme == "https" and parsed.hostname and
                 not parsed.username and not parsed.password and
                 parsed.port in (None, 443))
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ConfigError("Expected an absolute HTTPS URL without credentials")
    return value


def _integer(mapping: dict, key: str, default: int, minimum: int, maximum: int):
    value = mapping.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConfigError(f"{key} must be an integer between {minimum} and {maximum}")
    mapping[key] = value


def _boolean(mapping: dict, key: str, default: bool = False):
    if type(mapping.get(key, default)) is not bool:
        raise ConfigError(f"{key} must be boolean")


def load_config(path: Path) -> dict:
    path = path.resolve()
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ConfigError("Configuration must be a JSON object")
    if type(cfg.get("version")) is not int or cfg["version"] != 1:
        raise ConfigError("config.version must be 1")
    cfg["_root"] = str(path.parent)
    cfg["_path"] = str(path)
    data = Path(cfg.get("data_dir", "data"))
    cfg["data_dir"] = str((path.parent / data).resolve())
    if not isinstance(cfg.get("pages"), list) or not cfg["pages"]:
        raise ConfigError("At least one page is required")
    ids = set()
    for page in cfg["pages"]:
        if not isinstance(page, dict):
            raise ConfigError("Each page must be an object")
        slug = page.get("id", "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", slug) or slug in ids:
            raise ConfigError("Page IDs must be unique lowercase slugs")
        ids.add(slug)
        if not page.get("brand") or not page.get("niche"):
            raise ConfigError("Each page needs brand and niche")
        ZoneInfo(page.get("timezone", "America/Denver"))
        slots = page.get("slots", [])
        if not 1 <= len(slots) <= 4 or len(set(slots)) != len(slots):
            raise ConfigError("Use one to four distinct publishing slots per page")
        for slot in slots:
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", slot):
                raise ConfigError("Slots must use 24-hour HH:MM")
        if not page.get("allowed_domains") or not page.get("feeds"):
            raise ConfigError("Each page needs official-source domains and feed URLs")
        for url in page["feeds"]:
            https_url(url)
        account = page.get("instagram", {})
        if account.get("login_method", "instagram") not in ("instagram", "facebook"):
            raise ConfigError("login_method must be instagram or facebook")
        _boolean(page, "auto_publish")
        _boolean(page, "enabled", True)
        expected = account.get("expected_username", "")
        if not isinstance(expected, str) or (expected and not re.fullmatch(r"[A-Za-z0-9_.]{1,30}", expected)):
            raise ConfigError("instagram.expected_username must be an Instagram handle without @")
        if (cfg.get("publishing_enabled") and page.get("enabled", True)
                and page.get("auto_publish") and not expected):
            raise ConfigError("Live publishing requires instagram.expected_username")
        _integer(page, "affiliate_every_n_posts", 5, 3, 100)
        _integer(page, "source_max_age_days", 14, 1, 365)
        _integer(page, "daily_generation_attempts", 4, 1, 100)
        editorial = page.get("editorial", {})
        if not isinstance(editorial, dict):
            raise ConfigError("editorial must be an object")
        for key in ("keywords", "exclude_keywords", "preferred_domains"):
            values = editorial.get(key, [])
            if (not isinstance(values, list) or len(values) > 100
                    or any(not isinstance(v, str) or not v.strip() or len(v) > 120 for v in values)):
                raise ConfigError(f"editorial.{key} must be a short list of nonempty strings")
        threshold = editorial.get("duplicate_threshold", 0.82)
        if type(threshold) not in (int, float) or not 0.6 <= threshold <= 1:
            raise ConfigError("editorial.duplicate_threshold must be between 0.6 and 1")
        creative = page.setdefault("creative", {})
        if not isinstance(creative, dict):
            raise ConfigError("creative must be an object")
        templates = creative.setdefault("templates", ["photo-headline"])
        from .creative_plan import TEMPLATE_IDS
        if (not isinstance(templates, list) or not templates or len(templates) > len(TEMPLATE_IDS)
                or any(not isinstance(t, str) or t not in TEMPLATE_IDS for t in templates)
                or len(set(templates)) != len(templates)):
            raise ConfigError("creative.templates must be a unique nonempty list of supported templates")
        from .creative_plan import FORMAT_IDS, DEFAULT_FORMAT
        formats = creative.setdefault("formats", [DEFAULT_FORMAT])
        if (not isinstance(formats, list) or not formats or len(formats) > len(FORMAT_IDS)
                or any(not isinstance(f, str) or f not in FORMAT_IDS for f in formats)
                or len(set(formats)) != len(formats)):
            raise ConfigError("creative.formats must be a unique nonempty list of supported formats")
    public = cfg.get("public_base_url", "").rstrip("/")
    https_url(public, allow_empty=True)
    if public and (urlsplit(public).query or urlsplit(public).fragment or
                   urlsplit(public).path not in ("", "/")):
        raise ConfigError("public_base_url must be an HTTPS origin without a path")
    cfg["public_base_url"] = public
    _boolean(cfg, "publishing_enabled")
    offer_ids = set()
    for offer in cfg.get("offers", []):
        oid = offer.get("id", "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", oid) or oid in offer_ids:
            raise ConfigError("Offer IDs must be unique lowercase slugs")
        offer_ids.add(oid)
        for flag in ("enabled", "approved", "allow_redirect", "allow_utm"):
            _boolean(offer, flag)
        try:
            offer_expiry(offer.get("valid_until"))
        except (ValueError, OverflowError):
            raise ConfigError("Offer valid_until must be a date or timezone-aware ISO timestamp") from None
        if offer.get("enabled"):
            if not offer.get("approved") or not offer.get("name") or not offer.get("tags"):
                raise ConfigError("Enabled offers need approved=true, name and matching tags")
            https_url(offer.get("url", ""))
            if not offer.get("terms_url"):
                raise ConfigError("Enabled offers need their affiliate-program terms URL")
            https_url(offer["terms_url"])
            if (not isinstance(offer.get("tags"), list) or not all(isinstance(t, str) and t.strip() for t in offer["tags"])
                    or not isinstance(offer.get("page_ids"), list) or not offer["page_ids"]):
                raise ConfigError("Enabled offers need nonempty tag and page ID lists")
            if any(p not in ids for p in offer.get("page_ids", [])):
                raise ConfigError("Offer references an unknown page")
    _integer(cfg, "max_posts_per_tick", 4, 1, 12)
    _integer(cfg, "tick_seconds", 60, 30, 3600)
    _integer(cfg, "generation_attempts_per_slot", 2, 1, 4)
    _integer(cfg, "lookahead_hours", 24, 1, 48)
    _integer(cfg, "max_publish_lateness_minutes", 120, 1, 1440)
    _integer(cfg, "max_recovery_per_tick", 6, 1, 50)
    _integer(cfg, "max_publish_per_tick", 6, 1, 50)
    _integer(cfg, "max_expired_per_tick", 100, 1, 1000)
    _integer(cfg, "daily_generation_attempts", 12, 1, 1000)
    _integer(cfg, "asset_attempts_per_slot", 3, 1, 10)
    _integer(cfg, "checkpoint_max_age_hours", 24, 1, 72)
    _integer(cfg, "discovery_cache_minutes", 15, 1, 240)
    _integer(cfg, "retry_base_seconds", 300, 30, 3600)
    _integer(cfg, "retry_max_seconds", 21600, 300, 86400)
    if cfg["retry_max_seconds"] < cfg["retry_base_seconds"]:
        raise ConfigError("retry_max_seconds must be at least retry_base_seconds")
    _integer(cfg, "reconcile_interval_minutes", 15, 1, 1440)
    _integer(cfg, "heartbeat_stale_seconds", 1800, 120, 86400)
    ZoneInfo(cfg.get("budget_timezone", "America/Denver"))
    llm = cfg.get("llm")
    if not isinstance(llm, dict) or not isinstance(llm.get("model"), str) or not llm["model"].strip():
        raise ConfigError("llm.model must name a configured chat-completion model")
    https_url(llm.get("base_url", "https://api.openai.com/v1"))
    _integer(llm, "max_output_tokens", 2500, 128, 16000)
    _integer(llm, "timeout_seconds", 60, 5, 120)
    images = cfg.setdefault("images", {})
    if not isinstance(images, dict) or images.get("provider", "pexels") not in {"pexels", "editorial_graphic"}:
        raise ConfigError("images.provider must be pexels or editorial_graphic")
    _boolean(images, "allow_editorial_graphic_fallback")
    insights = cfg.setdefault("insights", {})
    if not isinstance(insights, dict):
        raise ConfigError("insights must be an object")
    _boolean(insights, "enabled")
    _integer(insights, "interval_hours", 6, 1, 168)
    _integer(insights, "lookback_days", 30, 1, 365)
    _integer(insights, "max_posts_per_tick", 6, 1, 50)
    if insights.get("metrics") is not None and (not isinstance(insights["metrics"], list)
            or not 1 <= len(insights["metrics"]) <= 10
            or any(not isinstance(m, str) or not re.fullmatch(r"[a-z_]+", m) for m in insights["metrics"])):
        raise ConfigError("insights.metrics must be a short list of metric names")
    tracking = cfg.setdefault("funnel_tracking", {"enabled": True})
    if not isinstance(tracking, dict):
        raise ConfigError("funnel_tracking must be an object")
    _boolean(tracking, "enabled", True)
    return cfg
