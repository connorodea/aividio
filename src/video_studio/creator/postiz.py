"""Postiz adapter for creator videos, with explicit uncertain publication outcomes.

POST /posts is deliberately never retried here. A transport failure can happen
after Postiz has accepted a post; the caller must reconcile its durable receipt
before attempting another delivery. Provider responses are reduced to safe,
useful fields rather than returning error bodies that may contain credentials.

API contracts: https://docs.postiz.com/public-api/posts/create and the provider
settings pages, checked 2026-11-17. No Postiz source code is incorporated.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

PROVIDERS = frozenset(
    {"youtube", "instagram", "instagram-standalone", "tiktok", "facebook", "linkedin", "linkedin-page", "x", "threads"}
)
# Conservative, single-post limits. X is limited to the standard post tier.
CONTENT_LIMITS = {
    "youtube": 5000,
    "instagram": 2200,
    "instagram-standalone": 2200,
    "tiktok": 2200,
    "facebook": 5000,
    "linkedin": 3000,
    "linkedin-page": 3000,
    "x": 280,
    "threads": 500,
}
_PUBLIC_HOSTS = {
    "youtube": ("youtube.com", "youtu.be"),
    "instagram": ("instagram.com",),
    "instagram-standalone": ("instagram.com",),
    "tiktok": ("tiktok.com",),
    "facebook": ("facebook.com", "fb.watch"),
    "linkedin": ("linkedin.com",),
    "linkedin-page": ("linkedin.com",),
    "x": ("x.com", "twitter.com"),
    "threads": ("threads.net", "threads.com"),
}
_TOKEN = re.compile(r"[\x21-\x7e]{1,4096}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")


class PostizError(Exception):
    """A safe, user-readable provider failure with no raw response attached."""

    outcome_unknown = False
    retryable = False


class PublicationRejected(PostizError):
    """A known local validation failure or HTTP 4xx refusal."""

    def __init__(self, message: str, *, status_code: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = status_code == 429


class PublicationUncertain(PostizError):
    """The scheduler may hold this post. Automatic resubmission is unsafe."""

    outcome_unknown = True


class PostizUnavailable(PostizError):
    """A read or media upload could not be completed; no post was created."""

    retryable = True


class MediaNotReady(PostizError):
    """An upload exists but has not been confirmed ready for publication."""

    def __init__(self, media: dict[str, str]):
        super().__init__("Postiz media is still processing; do not publish it until ready.")
        self.media = media


def _url(value: str, *, base: bool = False) -> str:
    if not isinstance(value, str) or not value or any(ord(c) < 33 for c in value):
        raise ValueError("A valid HTTPS URL is required.")
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        raise ValueError("A valid HTTPS URL is required.") from None
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname
        or parsed.scheme not in {"http", "https"}
        or (parsed.scheme != "https" and not local)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (base and parsed.query)
    ):
        raise ValueError("Use HTTPS without embedded credentials; HTTP is permitted only for localhost.")
    return value.rstrip("/") if base else value


def _identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise PublicationRejected(f"{field} must be a nonempty provider identifier.")
    return value


def _utc(value: datetime | str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        if not isinstance(result, datetime) or result.tzinfo is None or result.utcoffset() is None:
            raise ValueError
        return result.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        raise PublicationRejected("Dates must be timezone-aware ISO 8601 values.") from None


def _iso(value: datetime | str) -> str:
    return _utc(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _length(value: str) -> int:
    # UTF-16 accounts conservatively for astral characters and TikTok's API limit.
    try:
        return len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise PublicationRejected("Post text contains invalid Unicode.") from None


def _content_length(provider: str, value: str) -> int:
    units = _length(value)
    if provider == "x":
        # X weights non-Latin characters and shortens URLs. A byte budget plus
        # a full URL allowance is deliberately stricter than its weighted count.
        # This adapter never silently truncates a statement to fit a platform.
        return len(value.encode("utf-8")) + 23 * len(re.findall(r"https?://\S+", value))
    return units


def _media_ref(media: dict[str, Any]) -> dict[str, str]:
    if not isinstance(media, dict):
        raise PublicationRejected("A completed Postiz media upload is required.")
    if media.get("status", "ready") != "ready":
        raise PublicationRejected("Media must be ready before creating a post.")
    media_id = _identifier(media.get("id"), "media id")
    try:
        path = _url(media.get("path"))
    except (TypeError, ValueError):
        raise PublicationRejected("Media needs a valid HTTPS path returned by Postiz.") from None
    return {"id": media_id, "path": path}


def _retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After", "")
    try:
        seconds = int(value)
    except ValueError:
        try:
            seconds = int((parsedate_to_datetime(value).astimezone(UTC) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0, seconds)


def _provider_settings(
    provider: str, title: str, settings: dict[str, Any], thumbnail: dict[str, Any] | None
) -> dict[str, Any]:
    if not isinstance(settings, dict):
        raise PublicationRejected("Provider settings must be an object.")
    if settings.get("__type", provider) != provider:
        raise PublicationRejected("Provider settings cannot change the destination platform.")
    result = {**settings, "__type": provider}
    if "title" in result and result["title"] != title:
        raise PublicationRejected("Use the title argument to set the title; conflicting settings are refused.")
    if provider == "youtube":
        if not 2 <= _length(title) <= 100:
            raise PublicationRejected("YouTube titles must contain 2 to 100 characters.")
        result["title"] = title
        result.setdefault("type", "public")
        if not isinstance(result["type"], str) or result["type"] not in {"public", "unlisted", "private"}:
            raise PublicationRejected("YouTube visibility must be public, unlisted, or private.")
        result.setdefault("selfDeclaredMadeForKids", "no")
        if not isinstance(result["selfDeclaredMadeForKids"], str) or result["selfDeclaredMadeForKids"] not in {
            "yes",
            "no",
        }:
            raise PublicationRejected("YouTube made-for-kids setting must be yes or no.")
        if "<" in title or ">" in title:
            raise PublicationRejected("YouTube titles cannot include angle brackets.")
        tags = result.get("tags", [])
        if not isinstance(tags, list) or any(
            not isinstance(tag, dict) or not isinstance(tag.get("value"), str) or not isinstance(tag.get("label"), str)
            for tag in tags
        ):
            raise PublicationRejected("YouTube tags must be value/label objects.")
        if sum(_length(tag["value"]) + 1 for tag in tags) > 500:
            raise PublicationRejected("YouTube tags exceed the supported tag budget.")
    elif provider in {"instagram", "instagram-standalone"}:
        result.setdefault("post_type", "post")
        if not isinstance(result["post_type"], str) or result["post_type"] not in {"post", "story"}:
            raise PublicationRejected("Instagram post_type must be post or story; video posts become Reels.")
    elif provider == "tiktok":
        required = {
            "privacy_level",
            "duet",
            "stitch",
            "comment",
            "autoAddMusic",
            "brand_content_toggle",
            "brand_organic_toggle",
            "content_posting_method",
        }
        if required - result.keys():
            raise PublicationRejected("TikTok needs explicit privacy, interaction, disclosure, and posting settings.")
        if not isinstance(result["privacy_level"], str) or result["privacy_level"] not in {
            "PUBLIC_TO_EVERYONE",
            "MUTUAL_FOLLOW_FRIENDS",
            "FOLLOWER_OF_CREATOR",
            "SELF_ONLY",
        }:
            raise PublicationRejected("TikTok privacy setting is unsupported.")
        for key in ("duet", "stitch", "comment", "brand_content_toggle", "brand_organic_toggle"):
            if not isinstance(result[key], bool):
                raise PublicationRejected(f"TikTok {key} must be a boolean.")
        if "video_made_with_ai" in result and not isinstance(result["video_made_with_ai"], bool):
            raise PublicationRejected("TikTok video_made_with_ai must be a boolean.")
        if not isinstance(result["autoAddMusic"], str) or result["autoAddMusic"] not in {"yes", "no"}:
            raise PublicationRejected("TikTok autoAddMusic must be yes or no.")
        if not isinstance(result["content_posting_method"], str) or result["content_posting_method"] not in {
            "DIRECT_POST",
            "UPLOAD",
        }:
            raise PublicationRejected("TikTok posting method must be DIRECT_POST or UPLOAD.")
        if _length(title) > 90:
            raise PublicationRejected("TikTok's Postiz title must be at most 90 characters.")
        result["title"] = title
    elif provider == "facebook":
        result.setdefault("post_type", "post")
        if not isinstance(result["post_type"], str) or result["post_type"] not in {"post", "story"}:
            raise PublicationRejected("Facebook post_type must be post or story.")
        result["title"] = title
    elif provider == "x":
        result.setdefault("who_can_reply_post", "everyone")
        if not isinstance(result["who_can_reply_post"], str) or result["who_can_reply_post"] not in {
            "everyone",
            "following",
            "mentionedUsers",
            "subscribers",
            "verified",
        }:
            raise PublicationRejected("X reply setting is unsupported.")
        if result.get("post_type", "post") != "post":
            raise PublicationRejected("This video adapter supports X posts, not articles.")
    if thumbnail is not None:
        if provider != "youtube":
            raise PublicationRejected("The thumbnail parameter is supported only for YouTube.")
        result["thumbnail"] = _media_ref(thumbnail)
    return result


class PostizClient:
    """A synchronous account-scoped API client. Caller owns durable job state."""

    def __init__(self, base_url: str, api_key: str, http: httpx.Client | None = None):
        self.base_url = _url(base_url, base=True)
        if not isinstance(api_key, str) or _TOKEN.fullmatch(api_key) is None:
            raise ValueError("A nonempty printable Postiz API key without spaces is required.")
        self._api_key = api_key
        self._http = http if http is not None else httpx.Client(timeout=60, follow_redirects=False)
        self._owns_http = http is None
        self._posting_methods: dict[str, str] = {}

    def __enter__(self) -> PostizClient:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def _request(self, method: str, endpoint: str, *, creating_post: bool = False, **kwargs: Any) -> Any:
        try:
            response = self._http.request(
                method,
                self.base_url + endpoint,
                headers={"Authorization": self._api_key, "Accept": "application/json"},
                follow_redirects=False,
                **kwargs,
            )
        except (httpx.HTTPError, OSError):
            if creating_post:
                raise PublicationUncertain("Post submission outcome is unknown; reconcile before retrying.") from None
            raise PostizUnavailable(
                "Postiz request could not complete. No post was submitted by this operation."
            ) from None
        if 400 <= response.status_code < 500 and response.status_code != 408:
            message = {
                401: "Postiz authentication failed. Reconnect the publisher.",
                403: "Postiz refused access to this resource.",
                429: "Postiz rate limit reached. Wait before submitting again.",
            }.get(response.status_code, f"Postiz refused the request (HTTP {response.status_code}).")
            raise PublicationRejected(message, status_code=response.status_code, retry_after=_retry_after(response))
        if not 200 <= response.status_code < 300:
            if creating_post:
                raise PublicationUncertain("Post submission outcome is unknown; reconcile before retrying.")
            raise PostizUnavailable(f"Postiz did not complete this operation (HTTP {response.status_code}).")
        try:
            return response.json()
        except (ValueError, UnicodeError):
            if creating_post:
                raise PublicationUncertain(
                    "Postiz returned an unreadable receipt; reconcile before retrying."
                ) from None
            raise PostizUnavailable("Postiz returned an unreadable response.") from None

    def list_integrations(self) -> list[dict[str, Any]]:
        rows = self._request("GET", "/integrations")
        if not isinstance(rows, list):
            raise PostizUnavailable("Postiz returned an invalid channel list.")
        result = []
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("id"), str)
                or not isinstance(row.get("identifier"), str)
            ):
                raise PostizUnavailable("Postiz returned an invalid channel record.")
            result.append(
                {
                    "id": row["id"],
                    "provider": row["identifier"],
                    "identifier": row["identifier"],
                    "name": str(row.get("name", "")),
                    "profile": str(row.get("profile", "")),
                    "disabled": row.get("disabled") is not False,
                }
            )
        return result

    def upload(self, path: Path) -> dict[str, str]:
        path = Path(path)
        if not path.is_file() or path.stat().st_size == 0:
            raise PublicationRejected("Upload requires a nonempty local media file.")
        mime = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}.get(
            path.suffix.lower()
        )
        if mime is None:
            raise PublicationRejected("Upload an MP4 video or a JPEG/PNG thumbnail.")
        with path.open("rb") as media_file:
            data = self._request(
                "POST",
                "/upload",
                files={"file": (path.name, media_file, mime)},
                data={"adjust": "false"},
                timeout=600,
            )
        if not isinstance(data, dict):
            raise PostizUnavailable("Postiz returned an invalid media receipt.")
        try:
            # Validate identity before checking readiness so a pending receipt can be retained.
            media = _media_ref({**data, "status": "ready"})
        except PublicationRejected:
            raise PostizUnavailable("Postiz returned an invalid media receipt.") from None
        state = data.get("status", "ready")
        if state != "ready":
            raise MediaNotReady({**media, "status": str(state)})
        if data.get("warning"):
            raise PostizUnavailable("Postiz reported a media processing warning; inspect the upload before publishing.")
        return {**media, "status": "ready"}

    def create_post(
        self,
        integration_id: str,
        provider: str,
        media: dict[str, Any],
        title: str,
        content: str,
        settings: dict[str, Any],
        *,
        mode: str = "now",
        publish_at: datetime | str | None = None,
        thumbnail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        integration_id = _identifier(integration_id, "integration id")
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise PublicationRejected("This publisher does not support the requested platform.")
        if not isinstance(title, str) or not title.strip() or _length(title) > 200:
            raise PublicationRejected("A nonempty title of at most 200 characters is required.")
        if (
            not isinstance(content, str)
            or not content.strip()
            or _content_length(provider, content) > CONTENT_LIMITS[provider]
        ):
            raise PublicationRejected(
                f"Post content must contain 1 to {CONTENT_LIMITS[provider]} characters for {provider}."
            )
        if provider == "youtube" and ("<" in content or ">" in content):
            raise PublicationRejected("YouTube descriptions cannot include angle brackets.")
        if not isinstance(mode, str) or mode not in {"now", "schedule", "draft"}:
            raise PublicationRejected("Post mode must be now, schedule, or draft.")
        now = datetime.now(UTC)
        if mode == "schedule":
            if publish_at is None or _utc(publish_at) <= now:
                raise PublicationRejected("A scheduled post needs a future, timezone-aware publish time.")
            date = _iso(publish_at)
        else:
            if publish_at is not None:
                raise PublicationRejected("publish_at is valid only with schedule mode.")
            date = _iso(now)
        selected_settings = _provider_settings(provider, title, settings, thumbnail)
        body = {
            "type": mode,
            "date": date,
            "shortLink": False,
            "tags": [],
            "posts": [
                {
                    "integration": {"id": integration_id},
                    "value": [{"content": content, "image": [_media_ref(media)]}],
                    "settings": selected_settings,
                }
            ],
        }
        data = self._request("POST", "/posts", json=body, creating_post=True)
        if (
            not isinstance(data, list)
            or len(data) != 1
            or not isinstance(data[0], dict)
            or not isinstance(data[0].get("postId"), str)
            or _ID.fullmatch(data[0]["postId"]) is None
            or data[0].get("integration") != integration_id
        ):
            raise PublicationUncertain("Postiz returned an invalid post receipt; reconcile before retrying.")
        posting_method = selected_settings.get("content_posting_method")
        if posting_method:
            self._posting_methods[data[0]["postId"]] = posting_method
        return {
            "post_id": data[0]["postId"],
            "integration_id": integration_id,
            "state": "draft" if mode == "draft" else "submitted",
            "provider": provider,
            "posting_method": posting_method,
            "requested_visibility": selected_settings.get("privacy_level", selected_settings.get("type")),
        }

    def media_status(self, media_id: str) -> dict[str, str]:
        """Check a pending upload once; the worker controls polling cadence."""
        _identifier(media_id, "media id")
        data = self._request("GET", f"/media/{media_id}/status")
        if not isinstance(data, dict) or data.get("id") != media_id:
            raise PostizUnavailable("Postiz returned an invalid media status receipt.")
        if data.get("status") == "failed":
            raise PublicationRejected("Postiz could not prepare this upload; inspect the media before retrying.")
        if data.get("status") not in {"ready", "processing"}:
            raise PostizUnavailable("Postiz returned an unknown media state.")
        try:
            media = _media_ref({**data, "status": "ready"})
        except PublicationRejected:
            raise PostizUnavailable("Postiz returned an invalid media status receipt.") from None
        if data.get("warning"):
            raise PostizUnavailable("Postiz reported a media warning; inspect the upload before publishing.")
        return {**media, "status": data["status"]}

    def list_posts(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        if _utc(start) >= _utc(end):
            raise PublicationRejected("Post lookup start must be before end.")
        data = self._request("GET", "/posts", params={"startDate": _iso(start), "endDate": _iso(end)})
        if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
            raise PostizUnavailable("Postiz returned an invalid post list.")
        result = []
        for row in data["posts"]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise PostizUnavailable("Postiz returned an invalid post record.")
            integration = row.get("integration")
            integration = integration if isinstance(integration, dict) else {}
            settings = row.get("settings")
            settings = settings if isinstance(settings, dict) else {}
            result.append(
                {
                    "id": row["id"],
                    "state": str(row.get("state", "")),
                    "releaseURL": row.get("releaseURL"),
                    "publishDate": row.get("publishDate"),
                    "has_error": bool(row.get("error")),
                    "integration": {
                        "id": integration.get("id"),
                        "providerIdentifier": integration.get("providerIdentifier"),
                    },
                    "settings": {"content_posting_method": settings.get("content_posting_method")},
                }
            )
        return result

    def reconcile(
        self, post_id: str, start: datetime, end: datetime, *, posting_method: str | None = None
    ) -> dict[str, Any]:
        _identifier(post_id, "post id")
        row = next((p for p in self.list_posts(start, end) if p["id"] == post_id), None)
        result: dict[str, Any] = {
            "post_id": post_id,
            "state": "missing",
            "url": None,
            "provider_state": None,
            "reason": None,
        }
        if row is None:
            result["reason"] = "not_in_lookup_window"
            return result
        state = row["state"].upper()
        result["provider_state"] = state
        provider = row["integration"].get("providerIdentifier")
        methods = (posting_method, row["settings"].get("content_posting_method"), self._posting_methods.get(post_id))
        method = "UPLOAD" if "UPLOAD" in methods else next((m for m in methods if m), None)
        if state in {"ERROR", "FAILED"}:
            result.update(state="failed", reason="provider_rejected_post")
        elif row["has_error"]:
            result.update(state="submitted", reason="provider_result_inconsistent")
        elif state == "DRAFT":
            result["state"] = "draft"
        elif method == "UPLOAD":
            result.update(state="needs_action", reason="tiktok_inbox_requires_manual_publish")
        elif state == "PUBLISHED":
            if provider == "tiktok" and method != "DIRECT_POST":
                result.update(state="submitted", reason="tiktok_posting_method_unverified")
                return result
            url = row.get("releaseURL")
            try:
                parsed = urlsplit(_url(url))
                hosts = _PUBLIC_HOSTS.get(provider, ())
                if parsed.scheme != "https" or not any(
                    parsed.hostname == h or parsed.hostname.endswith("." + h) for h in hosts
                ):
                    raise ValueError
            except (TypeError, ValueError):
                result.update(state="submitted", reason="awaiting_verified_platform_url")
            else:
                result.update(state="published", url=url)
        else:
            result.update(state="submitted", reason="awaiting_platform_result")
        return result
