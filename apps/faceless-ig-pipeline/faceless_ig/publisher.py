"""Small, conservative client for Meta's official Instagram publishing APIs.

This module never retries a write.  Persist a container ID before publishing,
and reconcile ambiguous results in the application before taking another write
action.  It deliberately does not accept arbitrary Graph API hosts or paths.
"""

from __future__ import annotations

import ipaddress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import math
import re
import socket
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class PublisherError(Exception):
    """A redacted failure with structured, credential-free recovery hints.

    ``retryable`` is a hint for reads and definite API rejections only. A
    ``PublishUncertain`` must be reconciled even if its underlying HTTP status
    would otherwise be transient. No retry is performed by this client.
    """

    def __init__(self, message: str, *, http_status: int | None = None,
                 api_code: int | None = None, api_subcode: int | None = None,
                 retryable: bool = False, retry_after: float | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.api_code = api_code
        self.api_subcode = api_subcode
        self.code = api_code if api_code is not None else http_status
        self.retryable = retryable
        self.retry_after = retry_after


class PublishUncertain(PublisherError):
    """Meta may have accepted a write. Reconcile; do not blindly retry it."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward an account's bearer token to a new host.
        return None


_ID = re.compile(r"[1-9][0-9]{0,39}\Z")
_VERSION = re.compile(r"v[1-9][0-9]{0,2}\.[0-9]{1,3}\Z")
_PATH = re.compile(
    r"[1-9][0-9]{0,39}(?:/(?:media|media_publish|content_publishing_limit|insights))?\Z"
)
_STATUSES = {"IN_PROGRESS", "FINISHED", "PUBLISHED", "ERROR", "EXPIRED"}
_MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_INSIGHT_METRICS = ("reach", "saved", "shares")
SUPPORTED_INSIGHT_METRICS = frozenset((*DEFAULT_INSIGHT_METRICS,
                                     "total_views", "total_likes", "total_comments"))


def _retry_after(value: str | None) -> float | None:
    """Parse a numeric or HTTP-date header without retaining arbitrary text."""
    if not isinstance(value, str):
        return None
    try:
        result = float(value)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            result = (stamp - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    if not math.isfinite(result):
        return None
    return max(0.0, min(result, 86400.0))


def _error_metadata(details: Any, http_status: int | None,
                    retry_after: float | None = None) -> dict[str, Any]:
    details = details if isinstance(details, dict) else {}
    code = details.get("code") if type(details.get("code")) is int else None
    subcode = details.get("error_subcode") if type(details.get("error_subcode")) is int else None
    transient = details.get("is_transient") is True
    retryable = bool(transient or http_status in {408, 429} or
                     (http_status is not None and 500 <= http_status < 600))
    # Meta also communicates rate limiting with a 400 Graph error response.
    # These are the documented application/user request-limit codes.
    if code in {4, 17, 32, 613}:
        retryable = True
    if code in {10, 190, 200}:
        retryable = False
    return {"http_status": http_status, "api_code": code, "api_subcode": subcode,
            "retryable": retryable, "retry_after": retry_after}


def _insight_value(row: dict[str, Any]) -> tuple[int | float | None, str | None]:
    """Extract one lifetime aggregate, never sum a time series or infer zero."""
    if row.get("period") not in (None, "lifetime"):
        return None, "non_lifetime_period"
    candidates = []
    total = row.get("total_value")
    if isinstance(total, dict) and "value" in total:
        candidates.append(total["value"])
    values = row.get("values")
    if isinstance(values, list):
        if len(values) > 1:
            return None, "ambiguous_time_series"
        if values and isinstance(values[0], dict) and "value" in values[0]:
            candidates.append(values[0]["value"])
    if not candidates:
        return None, "value_not_returned"
    if any(type(value) not in (int, float) or value < 0
           or (type(value) is float and not math.isfinite(value))
           or value > 2**63 - 1 for value in candidates):
        return None, "invalid_value"
    if any(value != candidates[0] for value in candidates[1:]):
        return None, "conflicting_values"
    return candidates[0], None


def _object_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise PublisherError(f"{label} must be a numeric Meta object ID.")
    return value


def _public_image_url(value: str) -> str:
    """Require a public HTTPS URL without printing its potentially signed query.

    Resolution rejects internal and non-routable destinations. Meta retrieves
    the actual image, so this check is an early configuration check rather than
    a guarantee of the remote server's later DNS state or HTTP behavior.
    """
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 8192
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        raise PublisherError("Image URL must be a public HTTPS URL.")
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        raise PublisherError("Image URL is invalid.") from None
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
        or hostname == "localhost"
        or hostname.endswith((".localhost", ".local", ".internal", ".lan"))
    ):
        raise PublisherError("Image URL must use public HTTPS without credentials.")
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if not literal.is_global:
            raise PublisherError("Image URL must not refer to a private address.")
    else:
        if "." not in hostname:
            raise PublisherError("Image URL must use a public hostname.")
        try:
            addresses = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            raise PublisherError("Image hostname could not be resolved.") from None
        try:
            if not addresses or any(
                not ipaddress.ip_address(item[4][0].split("%", 1)[0]).is_global
                for item in addresses
            ):
                raise PublisherError("Image hostname must resolve only to public addresses.")
        except ValueError:
            raise PublisherError("Image hostname resolved to an invalid address.") from None
    return value


def _nonnegative_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise PublisherError(f"Meta returned an invalid {name}.")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.isdecimal():
        number = int(value)
    else:
        raise PublisherError(f"Meta returned an invalid {name}.")
    if number < 0:
        raise PublisherError(f"Meta returned an invalid {name}.")
    return number


class InstagramPublisher:
    """Publish one account's JPEG feed posts through an explicitly chosen API.

    ``instagram`` uses Instagram Login and ``graph.instagram.com``.
    ``facebook`` uses Facebook Login and ``graph.facebook.com``. Affiliate posts
    require the latter because the documented paid-partnership publishing
    parameters are Facebook Login-specific. A disclosure in the caption is
    still required; the platform label is not a replacement for it.

    Select an API version supported by the configured Meta application; no
    version is silently assumed. Long-lived token refresh is handled outside
    this stateless client.
    """

    def __init__(
        self,
        api_version: str,
        account_id: str,
        token: str,
        login_method: str = "instagram",
    ) -> None:
        if not isinstance(api_version, str) or not _VERSION.fullmatch(api_version):
            raise PublisherError("api_version must be an explicit Graph version such as v26.0.")
        self.account_id = _object_id(account_id, "account_id")
        if (
            not isinstance(token, str)
            or not token
            or any(character.isspace() or ord(character) < 33 for character in token)
        ):
            raise PublisherError("A valid Meta access token is required.")
        if login_method not in {"instagram", "facebook"}:
            raise PublisherError("login_method must be 'instagram' or 'facebook'.")
        self.api_version = api_version
        self.login_method = login_method
        self._token = token
        host = "graph.instagram.com" if login_method == "instagram" else "graph.facebook.com"
        self._base_url = f"https://{host}/{api_version}"
        self._opener = build_opener(_NoRedirect())

    def _request(
        self, method: str, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Make exactly one request. Returned errors never contain response text."""
        if method not in {"GET", "POST"} or not _PATH.fullmatch(path):
            raise PublisherError("Unsupported API request.")
        encoded = urlencode(params or {}).encode("utf-8")
        url = f"{self._base_url}/{path}"
        data = None
        if method == "GET" and encoded:
            url += "?" + encoded.decode("ascii")
        elif method == "POST":
            data = encoded
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "FacelessIGEngine/1.0",
        }
        if method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=30) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            # HTTP 5xx/408 can happen after a write reaches the application.
            # A response message may contain credentials, so only numeric codes
            # are retained. Even a definite rejection is not retried here.
            details = {}
            retry_after = _retry_after(error.headers.get("Retry-After") if error.headers else None)
            try:
                payload = json.loads(error.read(_MAX_RESPONSE_BYTES))
                details = payload.get("error", {}) if isinstance(payload, dict) else {}
            except (ValueError, OSError, UnicodeError, HTTPException):
                pass
            finally:
                error.close()
            metadata = _error_metadata(details, error.code, retry_after)
            api_code, api_subcode = metadata["api_code"], metadata["api_subcode"]
            summary = f"Meta API rejected the request (HTTP {error.code}"
            if api_code is not None:
                summary += f", code {api_code}"
            if api_subcode is not None:
                summary += f", subcode {api_subcode}"
            summary += ")."
            if method == "POST" and (error.code >= 500 or error.code == 408):
                raise PublishUncertain("Write outcome is uncertain; reconcile before retrying. " + summary,
                                       **{**metadata, "retryable": False}) from None
            raise PublisherError(summary, **metadata) from None
        except (URLError, OSError, HTTPException):
            if method == "POST":
                raise PublishUncertain("Write outcome is uncertain after a transport failure; reconcile before retrying.") from None
            raise PublisherError("Meta API read failed because of a transport error.",
                                 retryable=True) from None
        try:
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("oversized response")
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("invalid response shape")
        except (ValueError, UnicodeError):
            if method == "POST":
                raise PublishUncertain("Write returned an unreadable response; reconcile before retrying.") from None
            raise PublisherError("Meta API returned an unreadable response.", retryable=True) from None
        if "error" in payload:
            details = payload["error"]
            code = details.get("code") if isinstance(details, dict) else None
            suffix = f" (code {code})" if type(code) is int else ""
            if method == "POST":
                raise PublishUncertain("Write returned an unexpected error response" + suffix + "; reconcile before retrying.",
                                       **{**_error_metadata(details, 200), "retryable": False})
            raise PublisherError("Meta API returned an error" + suffix + ".",
                                 **_error_metadata(details, 200))
        return payload

    @staticmethod
    def _write_id(payload: dict[str, Any]) -> str:
        value = payload.get("id")
        if type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise PublishUncertain("Write returned no usable object ID; reconcile before retrying.")
        return value

    def create(self, image_url: str, caption: str, is_affiliate: bool = False) -> str:
        """Create a single-image media container; this does not publish it."""
        if not isinstance(caption, str) or not caption.strip() or len(caption) > 2200:
            raise PublisherError("Caption must contain 1 to 2200 characters.")
        if not isinstance(is_affiliate, bool):
            raise PublisherError("is_affiliate must be a boolean.")
        if is_affiliate and self.login_method != "facebook":
            raise PublisherError(
                "Affiliate publishing requires Facebook Login and Meta's paid-partnership label; "
                "the Instagram Login publishing route is not enabled for affiliate posts."
            )
        params: dict[str, Any] = {
            "image_url": _public_image_url(image_url),
            "caption": caption,
        }
        if is_affiliate:
            params["is_paid_partnership"] = "true"
        return self._write_id(self._request("POST", f"{self.account_id}/media", params))

    def status(self, container_id: str) -> dict[str, str]:
        """Read container status; FINISHED is ready, PUBLISHED is already live."""
        container_id = _object_id(container_id, "container_id")
        payload = self._request("GET", container_id, {"fields": "status_code"})
        code = payload.get("status_code")
        if not isinstance(code, str) or code.upper() not in _STATUSES:
            raise PublisherError("Meta returned an unknown container status.")
        code = code.upper()
        return {"id": container_id, "code": code, "status_code": code}

    def publish(self, container_id: str) -> str:
        """Make one publish attempt. Caller must persist intent beforehand."""
        container_id = _object_id(container_id, "container_id")
        return self._write_id(
            self._request(
                "POST", f"{self.account_id}/media_publish", {"creation_id": container_id}
            )
        )

    def identity(self) -> dict[str, str]:
        """Verify a known account before enabling publishing; this is read-only."""
        identity_field = "user_id" if self.login_method == "instagram" else "id"
        payload = self._request("GET", self.account_id, {"fields": f"{identity_field},username"})
        identifier = payload.get(identity_field)
        if type(identifier) is int:
            identifier = str(identifier)
        identifier = _object_id(identifier, "account identity ID")
        username = payload.get("username")
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.]{1,30}", username):
            raise PublisherError("Meta returned no usable account username.")
        return {"id": identifier, "username": username}

    def recent_media(self) -> list[dict[str, str]]:
        """Read the latest 100 posts for reconciliation, never follow remote URLs.

        Absence from this recent window is not proof a write failed. The caller
        must keep an uncertain publish blocked when it cannot identify it.
        """
        payload = self._request(
            "GET",
            f"{self.account_id}/media",
            {"fields": "id,caption,permalink,timestamp", "limit": "100"},
        )
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise PublisherError("Meta returned invalid recent-media data.")
        result: list[dict[str, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                raise PublisherError("Meta returned an invalid recent-media record.")
            identifier = row.get("id")
            if type(identifier) is int:
                identifier = str(identifier)
            identifier = _object_id(identifier, "recent media ID")
            result.append(
                {"id": identifier, **{
                    field: row.get(field, "") if isinstance(row.get(field, ""), str) else ""
                    for field in ("caption", "permalink", "timestamp")
                }}
            )
        return result

    def media_details(self, media_id: str) -> dict[str, Any]:
        """Read one published media record without treating hidden counts as zero.

        ``like_count`` and ``comments_count`` cover the target media only. They
        are not silently replaced with cross-surface ``total_*`` insights.
        """
        media_id = _object_id(media_id, "media_id")
        fields = ("id", "caption", "permalink", "timestamp", "media_type",
                  "media_product_type", "like_count", "comments_count", "owner", "username")
        payload = self._request("GET", media_id, {"fields": ",".join(fields)})
        identifier = payload.get("id")
        if type(identifier) is int:
            identifier = str(identifier)
        if _object_id(identifier, "media details ID") != media_id:
            raise PublisherError("Meta returned details for a different media ID.")
        result: dict[str, Any] = {"id": identifier}
        for field in fields[1:6]:
            value = payload.get(field)
            if value is not None and not isinstance(value, str):
                raise PublisherError("Meta returned an invalid media detail field.")
            result[field] = value
        for field in ("like_count", "comments_count"):
            value = payload.get(field)
            result[field] = _nonnegative_int(value, field) if value is not None else None
        owner = payload.get("owner")
        if owner is not None:
            owner_id = owner.get("id") if isinstance(owner, dict) else owner
            if type(owner_id) is int:
                owner_id = str(owner_id)
            result["owner"] = {"id": _object_id(owner_id, "media owner ID")}
        else:
            result["owner"] = None
        username = payload.get("username")
        if username is not None and (not isinstance(username, str)
                or not re.fullmatch(r"[A-Za-z0-9_.]{1,30}", username)):
            raise PublisherError("Meta returned an invalid media owner username.")
        result["username"] = username
        if result["owner"] is None and username is None:
            raise PublisherError("Meta returned no verifiable media owner.")
        return result

    def media_insights(self, media_id: str,
                       metrics: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
        """Read independent lifetime metrics for a published feed image.

        One GET per metric isolates unavailable/unsupported metrics. The
        documented default set is reach, saved and shares; ``total_views``,
        ``total_likes`` and ``total_comments`` are explicit optional metrics
        whose wider scope differs from the media object's count fields.

        A missing/unsupported metric is None. A real measured zero remains 0.
        Authentication, authorization, rate-limit and transport failures raise
        rather than masquerading as empty snapshots. No metric aliases or
        fallback metric names are tried behind the caller's back.
        """
        media_id = _object_id(media_id, "media_id")
        names = DEFAULT_INSIGHT_METRICS if metrics is None else metrics
        if (not isinstance(names, (list, tuple)) or not 1 <= len(names) <= len(SUPPORTED_INSIGHT_METRICS)
                or any(not isinstance(name, str) or name not in SUPPORTED_INSIGHT_METRICS for name in names)
                or len(set(names)) != len(names)):
            raise PublisherError("Choose distinct supported feed-image insight metric names.")
        normalized: dict[str, int | float | None] = {}
        reasons: dict[str, str] = {}
        for name in names:
            try:
                payload = self._request("GET", f"{media_id}/insights",
                                        {"metric": name, "period": "lifetime"})
            except PublisherError as error:
                if (error.http_status == 400 and error.api_code == 100
                        and error.api_subcode in (None, 0) and not error.retryable):
                    normalized[name] = None
                    reasons[name] = "metric_unavailable_or_unsupported"
                    continue
                raise
            rows = payload.get("data")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise PublisherError("Meta returned an invalid insight dataset.")
            matching = [row for row in rows if row.get("name") == name]
            if not matching:
                normalized[name] = None
                reasons[name] = "metric_not_returned"
                continue
            if len(matching) != 1:
                raise PublisherError("Meta returned duplicate insight metric records.")
            value, reason = _insight_value(matching[0])
            normalized[name] = value
            if reason:
                reasons[name] = reason
        return {
            "media_id": media_id,
            "metrics": normalized,
            "available": [name for name in names if normalized[name] is not None],
            "unavailable": [name for name in names if normalized[name] is None],
            "unavailable_reasons": reasons,
            "period": "lifetime",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    def quota(self) -> dict[str, int | None]:
        """Get the account's live publishing limit rather than assuming 50/100."""
        payload = self._request(
            "GET", f"{self.account_id}/content_publishing_limit", {"fields": "quota_usage,config"}
        )
        rows = payload.get("data")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise PublisherError("Meta returned no usable publishing quota.")
        row = rows[0]
        config = row.get("config")
        if not isinstance(config, dict):
            raise PublisherError("Meta returned no usable publishing quota configuration.")
        usage = _nonnegative_int(row.get("quota_usage"), "quota usage")
        total = _nonnegative_int(config.get("quota_total"), "quota total")
        duration = config.get("quota_duration")
        if duration is not None:
            duration = _nonnegative_int(duration, "quota duration")
        return {
            "quota_usage": usage,
            "quota_total": total,
            "quota_duration": duration,
            "remaining": max(0, total - usage),
        }
