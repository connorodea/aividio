"""LinkedIn video publisher over the official LinkedIn Community Management API (VS-09-001).

Uses only the versioned ``/rest/videos`` and ``/rest/posts`` endpoints under ``https://api.linkedin.com`` with
``X-Restli-Protocol-Version: 2.0.0`` and ``Linkedin-Version: YYYYMM`` (no legacy ``/v2/ugcPosts``, no ``/v2/assets``,
and no browser automation):

1. ``POST /rest/videos?action=initializeUpload`` declares the owner URN (``urn:li:person:...`` or
   ``urn:li:organization:...``) and file size, returning a ``video`` URN, ``uploadToken``, and ordered
   ``uploadInstructions`` (byte ranges + single-use ``uploadUrl`` values).
2. ``PUT`` each byte slice to its ``uploadUrl`` and collect the returned ``ETag`` headers in order. Transient part
   failures are retried; nothing is published until step 5.
3. ``POST /rest/videos?action=finalizeUpload`` completes the video asset with the collected ``uploadedPartIds``.
4. ``GET /rest/videos/{encodedVideoUrn}`` polls until ``status`` is ``AVAILABLE`` (bounded wait).
5. ``POST /rest/posts`` publishes the organic video post and reads the created post URN from ``x-restli-id``.
6. ``GET /rest/posts/{encodedPostUrn}`` checks the post lifecycle and returns
   ``https://www.linkedin.com/feed/update/<post_urn>/``.

LinkedIn Posts API has no self-only private mode (``CONNECTIONS`` broadcasts to a member's network and is refused for
organizations), so only ``public`` (``PUBLIC``) is accepted. Errors never echo tokens or raw response messages.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from video_studio.publisher import PublishError, PublishStatus, is_plausible_token

API_BASE = "https://api.linkedin.com"
API_VERSION = "202610"
VIDEOS_PATH = "/rest/videos"
POSTS_PATH = "/rest/posts"

MIB = 1024 * 1024
MAX_VIDEO_BYTES = 500 * MIB
MAX_COMMENTARY_CHARS = 3000
MAX_MEDIA_TITLE_CHARS = 200
VIDEO_POLL_SECONDS = 5.0
VIDEO_POLL_LIMIT = 60
_CHUNK_RETRIES = 3

AUTHOR_URN_RE = re.compile(r"^urn:li:(person|organization):[A-Za-z0-9_-]{1,40}$")
VIDEO_URN_RE = re.compile(r"^urn:li:video:[A-Za-z0-9_-]{1,64}$")
POST_URN_RE = re.compile(r"^urn:li:(share|ugcPost):[A-Za-z0-9_-]{1,64}$")
_API_VERSION_RE = re.compile(r"^[0-9]{6}$")
_SAFE_CODE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ALLOWED_UPLOAD_SUFFIXES = (".linkedin.com", ".licdn.com")


def _upload_url_ok(url: str) -> bool:
    """Allow only HTTPS LinkedIn DMS upload hosts (blocks SSRF to arbitrary or private hosts)."""
    if not isinstance(url, str) or not url or not url.isascii() or not all(33 <= ord(ch) <= 126 for ch in url):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or parts.netloc.lower() != host:
        return False
    return host == "linkedin.com" or any(host.endswith(suffix) for suffix in _ALLOWED_UPLOAD_SUFFIXES)


def _json_object(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        raise PublishError("LinkedIn's answer was not JSON", kind="bad_response") from None
    if not isinstance(body, dict):
        raise PublishError("LinkedIn's answer was not an object", kind="bad_response")
    return body


def _service_error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    code = body.get("serviceErrorCode")
    if isinstance(code, int):
        return f"error {code}"
    raw = body.get("code")
    if isinstance(raw, str) and _SAFE_CODE.fullmatch(raw):
        return raw
    return ""


def _check_error(resp: httpx.Response, action: str) -> None:
    if resp.is_success:
        return
    if resp.status_code in (401, 403):
        raise PublishError(
            f"LinkedIn rejected the access token while trying to {action} (HTTP {resp.status_code}): "
            "check token expiry and w_member_social/w_organization_social scopes",
            kind="auth",
        )
    if resp.status_code == 429:
        raise PublishError(f"LinkedIn rate limit reached while trying to {action}", retryable=True, kind="rate_limited")
    if resp.status_code >= 500:
        raise PublishError(
            f"LinkedIn is unavailable while trying to {action} (HTTP {resp.status_code})",
            retryable=True,
            kind="network",
        )
    code = _service_error_code(resp)
    reason = f"{code} (HTTP {resp.status_code})" if code else f"HTTP {resp.status_code}"
    raise PublishError(f"LinkedIn refused to {action}: {reason}", kind="rejected")


def _check_json(resp: httpx.Response, action: str) -> dict:
    _check_error(resp, action)
    return _json_object(resp)


def _media_title(commentary: str) -> str:
    first_line = commentary.strip().splitlines()[0].strip()
    return first_line[:MAX_MEDIA_TITLE_CHARS]


class LinkedInPublisher:
    """Publishes one video post to one LinkedIn member or organization via Community Management API."""

    platform = "linkedin"

    def __init__(
        self,
        access_token: str,
        *,
        author_urn: str,
        api_version: str = API_VERSION,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 60.0,
    ) -> None:
        if not access_token or not is_plausible_token(access_token):
            raise PublishError("no usable LinkedIn access token: connect LinkedIn first", kind="auth")
        if not isinstance(author_urn, str) or not AUTHOR_URN_RE.fullmatch(author_urn):
            raise PublishError(
                "the LinkedIn author URN must be urn:li:person:<id> or urn:li:organization:<id>",
                kind="auth",
            )
        if not isinstance(api_version, str) or not _API_VERSION_RE.fullmatch(api_version):
            raise PublishError("the LinkedIn API version must be YYYYMM", kind="rejected")
        self._token = access_token
        self._author_urn = author_urn
        self._api_version = api_version
        self._sleep = sleep
        self._http = httpx.Client(base_url=API_BASE, transport=transport, timeout=timeout_s, follow_redirects=False)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> LinkedInPublisher:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- public ---------------------------------------------------------------------------------------------------

    def publish(
        self,
        video_path: Path,
        *,
        title: str,
        privacy: str = "PUBLIC",
        on_progress: Callable[[float], None] | None = None,
    ) -> str:
        video_path = Path(video_path)
        if not video_path.is_file() or video_path.stat().st_size == 0:
            raise PublishError(f"video file missing or empty: {video_path.name}", kind="missing_file")
        size = video_path.stat().st_size
        if size > MAX_VIDEO_BYTES:
            raise PublishError("the video is too large for a LinkedIn upload (limit 500 MiB)", kind="rejected")
        if not title or not title.strip():
            raise PublishError("the LinkedIn commentary is empty", kind="rejected")
        if len(title) > MAX_COMMENTARY_CHARS:
            raise PublishError(
                f"the LinkedIn commentary is longer than {MAX_COMMENTARY_CHARS} characters", kind="rejected"
            )
        if privacy not in ("PUBLIC", "public"):
            raise PublishError("LinkedIn posts can only be public through the API", kind="rejected")

        init = _check_json(
            self._post_rest(
                f"{VIDEOS_PATH}?action=initializeUpload",
                {
                    "initializeUploadRequest": {
                        "owner": self._author_urn,
                        "fileSizeBytes": size,
                        "uploadCaptions": False,
                        "uploadThumbnail": False,
                    }
                },
            ),
            "start the LinkedIn video upload",
        )
        value = init.get("value")
        if not isinstance(value, dict):
            raise PublishError("LinkedIn's upload answer had no value object", kind="bad_response")
        video_urn = value.get("video")
        upload_token = value.get("uploadToken")
        instructions = value.get("uploadInstructions")
        if not isinstance(video_urn, str) or not VIDEO_URN_RE.fullmatch(video_urn):
            raise PublishError("LinkedIn's upload answer had no usable video URN", kind="bad_response")
        if not isinstance(upload_token, str) or not upload_token or len(upload_token) > 4096:
            raise PublishError("LinkedIn's upload answer had no usable uploadToken", kind="bad_response")
        if not isinstance(instructions, list) or not instructions:
            raise PublishError("LinkedIn's upload answer had no uploadInstructions", kind="bad_response")

        parsed_parts = self._validate_instructions(instructions, size)
        etags = self._upload_parts(video_path, size, parsed_parts, on_progress)

        _check_error(
            self._post_rest(
                f"{VIDEOS_PATH}?action=finalizeUpload",
                {
                    "finalizeUploadRequest": {
                        "video": video_urn,
                        "uploadToken": upload_token,
                        "uploadedPartIds": etags,
                    }
                },
            ),
            "finalize the LinkedIn video upload",
        )

        self._wait_available(video_urn)
        return self._create_post(title, video_urn)

    def status(self, publish_id: str) -> PublishStatus:
        if not isinstance(publish_id, str) or not POST_URN_RE.fullmatch(publish_id):
            raise PublishError("not a LinkedIn post URN", kind="rejected")
        resp = self._get_rest(f"{POSTS_PATH}/{quote(publish_id, safe='')}")
        if resp.status_code == 404:
            return PublishStatus("failed", reason="not_found")
        data = _check_json(resp, "check the LinkedIn post")
        state = data.get("lifecycleState")
        if state == "PUBLISHED":
            return PublishStatus(
                "published",
                post_id=publish_id,
                post_url=f"https://www.linkedin.com/feed/update/{publish_id}/",
            )
        if state in ("PUBLISH_FAILED", "DELETED"):
            return PublishStatus("failed", reason=state.lower())
        if state in ("PROCESSING", "DRAFT"):
            return PublishStatus("processing")
        raise PublishError("LinkedIn's status answer was not understood", kind="bad_response")

    # -- internals ------------------------------------------------------------------------------------------------

    def _rest_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "X-Restli-Protocol-Version": "2.0.0",
            "Linkedin-Version": self._api_version,
        }

    def _post_rest(self, path: str, payload: dict) -> httpx.Response:
        try:
            return self._http.post(path, json=payload, headers=self._rest_headers())
        except httpx.HTTPError:
            raise PublishError("could not reach LinkedIn", retryable=True, kind="network") from None

    def _get_rest(self, path: str) -> httpx.Response:
        try:
            return self._http.get(path, headers=self._rest_headers())
        except httpx.HTTPError:
            raise PublishError("could not reach LinkedIn", retryable=True, kind="network") from None

    def _validate_instructions(self, instructions: list, size: int) -> list[tuple[str, int, int]]:
        parts: list[tuple[str, int, int]] = []
        for item in instructions:
            if not isinstance(item, dict):
                raise PublishError("LinkedIn returned a malformed upload instruction", kind="bad_response")
            url = item.get("uploadUrl")
            first = item.get("firstByte")
            last = item.get("lastByte")
            if not isinstance(url, str) or not _upload_url_ok(url):
                raise PublishError(
                    "LinkedIn's upload address is not a LinkedIn address; nothing was sent", kind="bad_response"
                )
            if (
                not isinstance(first, int)
                or isinstance(first, bool)
                or not isinstance(last, int)
                or isinstance(last, bool)
                or first < 0
                or last < first
                or last >= size
            ):
                raise PublishError("LinkedIn returned an invalid upload byte range", kind="bad_response")
            parts.append((url, first, last))
        return parts

    def _upload_parts(
        self,
        path: Path,
        size: int,
        parts: list[tuple[str, int, int]],
        on_progress: Callable[[float], None] | None,
    ) -> list[str]:
        etags: list[str] = []
        with open(path, "rb") as f:
            for url, first, last in parts:
                f.seek(first)
                piece = f.read(last - first + 1)
                if len(piece) != last - first + 1:
                    raise PublishError("video file changed while reading upload bytes", kind="missing_file")
                etags.append(self._put_part(url, piece))
                if on_progress is not None:
                    on_progress(min((last + 1) / size, 1.0))
        return etags

    def _put_part(self, url: str, piece: bytes) -> str:
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(piece)),
        }
        failure = "connection failed"
        rate_limited = False
        for attempt in range(_CHUNK_RETRIES + 1):
            try:
                resp = self._http.put(url, content=piece, headers=headers)
            except httpx.HTTPError:
                failure = "connection failed"
                rate_limited = False
            else:
                if resp.is_success:
                    etag = resp.headers.get("etag")
                    if not etag or not etag.strip():
                        raise PublishError("LinkedIn's upload answer had no ETag header", kind="bad_response")
                    return etag.strip()
                if resp.status_code in (401, 403):
                    raise PublishError(
                        f"LinkedIn rejected the upload part (HTTP {resp.status_code})",
                        kind="auth",
                    )
                if resp.status_code in (408, 429) or resp.status_code >= 500:
                    failure = f"HTTP {resp.status_code}"
                    rate_limited = resp.status_code == 429
                else:
                    raise PublishError(f"LinkedIn refused the video bytes (HTTP {resp.status_code})", kind="rejected")
            if attempt < _CHUNK_RETRIES:
                self._sleep(min(2**attempt, 30))
        if rate_limited:
            raise PublishError(
                f"LinkedIn rate limit reached while uploading; {_CHUNK_RETRIES} retries did not get through",
                retryable=True,
                kind="rate_limited",
            )
        raise PublishError(
            f"LinkedIn video upload stopped after {_CHUNK_RETRIES} retries ({failure})",
            retryable=True,
            kind="network",
        )

    def _wait_available(self, video_urn: str) -> None:
        encoded = quote(video_urn, safe="")
        for _ in range(VIDEO_POLL_LIMIT):
            data = _check_json(self._get_rest(f"{VIDEOS_PATH}/{encoded}"), "check the LinkedIn video")
            state = data.get("status")
            if state == "AVAILABLE":
                return
            if state in ("PROCESSING_FAILED", "FAILED"):
                raise PublishError("LinkedIn could not process the video", kind="rejected")
            if state not in ("WAITING_UPLOAD", "PROCESSING"):
                raise PublishError("LinkedIn's video status answer was not understood", kind="bad_response")
            self._sleep(VIDEO_POLL_SECONDS)
        raise PublishError(
            "LinkedIn did not finish processing the video in time; nothing was published",
            retryable=True,
            kind="network",
        )

    def _create_post(self, commentary: str, video_urn: str) -> str:
        """Send ``POST /rest/posts``. Once dispatched, a transport error, 5xx, or missing post URN may still mean the
        post exists, so it is flagged ``outcome_unknown`` for reconciliation instead of retrying."""
        payload = {
            "author": self._author_urn,
            "commentary": commentary,
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "content": {
                "media": {
                    "id": video_urn,
                    "title": _media_title(commentary),
                }
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        try:
            resp = self._post_rest(POSTS_PATH, payload)
        except PublishError:
            raise PublishError(
                "could not confirm the LinkedIn post; check the LinkedIn account before publishing again",
                retryable=True,
                kind="network",
                outcome_unknown=True,
            ) from None
        if resp.status_code >= 500:
            raise PublishError(
                "LinkedIn did not confirm the post; check the LinkedIn account before publishing again",
                retryable=True,
                kind="network",
                outcome_unknown=True,
            )
        _check_error(resp, "create the LinkedIn post")
        post_urn = resp.headers.get("x-restli-id")
        if not post_urn and resp.content:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and isinstance(body.get("id"), str):
                post_urn = body["id"]
        if not isinstance(post_urn, str) or not POST_URN_RE.fullmatch(post_urn):
            raise PublishError(
                "LinkedIn's post answer had no usable post URN; check the LinkedIn account before publishing again",
                kind="bad_response",
                outcome_unknown=True,
            )
        return post_urn
