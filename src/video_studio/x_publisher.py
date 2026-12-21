"""X (Twitter) video publisher over the official X API v2 (VS-09-001).

Uses only X API v2 endpoints under ``https://api.x.com`` (no legacy v1.1 ``upload.twitter.com`` and no browser
automation):

1. ``POST /2/media/upload/initialize`` declares the upload (``total_bytes``, ``media_type``, ``media_category``) and
   returns a numeric ``media_id``.
2. ``POST /2/media/upload/{media_id}/append`` uploads the MP4 bytes in ordered chunks (< 5 MiB each). Transient chunk
   failures are retried; nothing is posted until step 5.
3. ``POST /2/media/upload/{media_id}/finalize`` completes the upload and starts video transcoding.
4. ``GET /2/media/upload?command=STATUS&media_id={media_id}`` polls until ``processing_info.state`` is ``succeeded``
   (bounded wait).
5. ``POST /2/tweets`` creates the post with ``text`` and ``media.media_ids`` and returns the tweet id.
6. ``GET /2/tweets/{tweet_id}`` verifies the post and produces ``https://x.com/<handle>/status/<tweet_id>``.

Requires an OAuth 2.0 user-context Bearer token with ``tweet.write``, ``tweet.read`` and ``media.write`` scopes.
X API v2 posts are always public, so only ``public`` privacy is accepted. Errors never echo tokens or raw response
messages.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from video_studio.publisher import PublishError, PublishStatus, is_plausible_token

API_BASE = "https://api.x.com"
INIT_PATH = "/2/media/upload/initialize"
STATUS_PATH = "/2/media/upload"
TWEETS_PATH = "/2/tweets"

MIB = 1024 * 1024
# X API v2 append chunks must stay below 5 MiB; 4 MiB leaves headroom for multipart framing.
CHUNK_BYTES = 4 * MIB
MAX_VIDEO_BYTES = 512 * MIB
MAX_TEXT_CHARS = 280
PROCESSING_POLL_SECONDS = 5.0
PROCESSING_POLL_LIMIT = 60
_CHUNK_RETRIES = 3

_ID = re.compile(r"^[0-9]{1,32}$")
_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_SAFE_CODE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _json_object(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        raise PublishError("X's answer was not JSON", kind="bad_response") from None
    if not isinstance(body, dict):
        raise PublishError("X's answer was not an object", kind="bad_response")
    return body


def _safe_error_tag(resp: httpx.Response) -> str:
    """A short machine-readable tag from X's error body, never free-form text that could echo request data."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    for candidate in (body.get("title"), body.get("type")):
        if isinstance(candidate, str) and _SAFE_CODE.fullmatch(candidate):
            return candidate
    errors = body.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        code = errors[0].get("code")
        if isinstance(code, int):
            return f"error {code}"
        title = errors[0].get("title")
        if isinstance(title, str) and _SAFE_CODE.fullmatch(title):
            return title
    return ""


def _check(resp: httpx.Response, action: str) -> dict:
    """Return the JSON body for a 2xx X API v2 response, or raise a classified PublishError."""
    if resp.is_success:
        if not resp.content:
            return {}
        return _json_object(resp)
    if resp.status_code in (401, 403):
        raise PublishError(
            f"X rejected the access token while trying to {action} (HTTP {resp.status_code}): "
            "check token expiry and tweet.write/media.write scopes",
            kind="auth",
        )
    if resp.status_code == 429:
        raise PublishError(f"X rate limit reached while trying to {action}", retryable=True, kind="rate_limited")
    if resp.status_code >= 500:
        raise PublishError(
            f"X is unavailable while trying to {action} (HTTP {resp.status_code})", retryable=True, kind="network"
        )
    tag = _safe_error_tag(resp)
    reason = f"{tag} (HTTP {resp.status_code})" if tag else f"HTTP {resp.status_code}"
    raise PublishError(f"X refused to {action}: {reason}", kind="rejected")


def _extract_media_id(body: dict) -> str | None:
    data = body.get("data")
    candidates: list[object] = []
    if isinstance(data, dict):
        candidates.extend([data.get("id"), data.get("media_id_string"), data.get("media_id")])
    candidates.extend([body.get("id"), body.get("media_id_string"), body.get("media_id")])
    for raw in candidates:
        if isinstance(raw, int):
            raw = str(raw)
        if isinstance(raw, str) and _ID.fullmatch(raw):
            return raw
    return None


def _extract_processing_info(body: dict) -> dict | None:
    data = body.get("data")
    if isinstance(data, dict) and isinstance(data.get("processing_info"), dict):
        return data["processing_info"]
    if isinstance(body.get("processing_info"), dict):
        return body["processing_info"]
    return None


class XPublisher:
    """Publishes one video post to one X account via official X API v2."""

    platform = "x"

    def __init__(
        self,
        access_token: str,
        *,
        handle: str | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 60.0,
        chunk_bytes: int = CHUNK_BYTES,
    ) -> None:
        if not access_token or not is_plausible_token(access_token):
            raise PublishError("no usable X access token: connect X first", kind="auth")
        if handle is not None and (not isinstance(handle, str) or not _HANDLE.fullmatch(handle)):
            raise PublishError("the X handle has characters or a length X does not allow", kind="auth")
        if chunk_bytes <= 0 or chunk_bytes > 5 * MIB:
            raise PublishError("X chunk size must be between 1 byte and 5 MiB", kind="rejected")
        self._token = access_token
        self._handle = handle
        self._sleep = sleep
        self._chunk_bytes = chunk_bytes
        self._http = httpx.Client(base_url=API_BASE, transport=transport, timeout=timeout_s, follow_redirects=False)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> XPublisher:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- public ---------------------------------------------------------------------------------------------------

    def publish(
        self,
        video_path: Path,
        *,
        title: str,
        privacy: str = "public",
        on_progress: Callable[[float], None] | None = None,
    ) -> str:
        video_path = Path(video_path)
        if not video_path.is_file() or video_path.stat().st_size == 0:
            raise PublishError(f"video file missing or empty: {video_path.name}", kind="missing_file")
        size = video_path.stat().st_size
        if size > MAX_VIDEO_BYTES:
            raise PublishError("the video is too large for an X upload (limit 512 MiB)", kind="rejected")
        if not title or not title.strip():
            raise PublishError("the X post text is empty", kind="rejected")
        if len(title) > MAX_TEXT_CHARS:
            raise PublishError(f"the X post text is longer than {MAX_TEXT_CHARS} characters", kind="rejected")
        if privacy != "public":
            raise PublishError("X posts can only be public through the API", kind="rejected")

        init_body = _check(
            self._post_json(
                INIT_PATH,
                {"total_bytes": size, "media_type": "video/mp4", "media_category": "tweet_video"},
            ),
            "start the X media upload",
        )
        media_id = _extract_media_id(init_body)
        if media_id is None:
            raise PublishError("X's media initialize answer had no usable media id", kind="bad_response")

        self._upload_chunks(media_id, video_path, size, on_progress)

        finalize_body = _check(
            self._post_json(f"/2/media/upload/{media_id}/finalize", {}),
            "finalize the X media upload",
        )
        info = _extract_processing_info(finalize_body)
        if info is not None:
            self._wait_processed(media_id, info)

        created = self._create_post(title, media_id)
        data = created.get("data")
        tweet_id = data.get("id") if isinstance(data, dict) else None
        if isinstance(tweet_id, int):
            tweet_id = str(tweet_id)
        if not isinstance(tweet_id, str) or not _ID.fullmatch(tweet_id):
            raise PublishError(
                "X's post answer had no usable post id; check the X account before publishing again",
                kind="bad_response",
                outcome_unknown=True,
            )
        return tweet_id

    def status(self, publish_id: str) -> PublishStatus:
        if not isinstance(publish_id, str) or not _ID.fullmatch(publish_id):
            raise PublishError("not an X post id", kind="rejected")
        resp = self._get(f"{TWEETS_PATH}/{publish_id}", params={"tweet.fields": "id,author_id"})
        if resp.status_code == 404:
            return PublishStatus("failed", reason="not_found")
        body = _check(resp, "check the X post")
        data = body.get("data")
        if isinstance(data, dict) and str(data.get("id", "")) == publish_id:
            url = (
                f"https://x.com/{self._handle}/status/{publish_id}"
                if self._handle
                else f"https://x.com/i/web/status/{publish_id}"
            )
            return PublishStatus("published", post_id=publish_id, post_url=url)
        if isinstance(body.get("errors"), list) and body["errors"]:
            return PublishStatus("failed", reason="not_found")
        raise PublishError("X's status answer was not understood", kind="bad_response")

    # -- internals ------------------------------------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def _post_json(self, path: str, payload: dict) -> httpx.Response:
        try:
            return self._http.post(path, json=payload, headers=self._headers())
        except httpx.HTTPError:
            raise PublishError("could not reach X", retryable=True, kind="network") from None

    def _get(self, path: str, *, params: dict | None = None) -> httpx.Response:
        try:
            return self._http.get(path, params=params, headers=self._headers())
        except httpx.HTTPError:
            raise PublishError("could not reach X", retryable=True, kind="network") from None

    def _upload_chunks(
        self,
        media_id: str,
        path: Path,
        size: int,
        on_progress: Callable[[float], None] | None,
    ) -> None:
        sent = 0
        index = 0
        with open(path, "rb") as f:
            while sent < size:
                piece = f.read(self._chunk_bytes)
                if not piece:
                    break
                self._append_chunk(media_id, index, piece)
                sent += len(piece)
                index += 1
                if on_progress is not None:
                    on_progress(min(sent / size, 1.0))

    def _append_chunk(self, media_id: str, segment_index: int, piece: bytes) -> None:
        path = f"/2/media/upload/{media_id}/append"
        failure = "connection failed"
        rate_limited = False
        for attempt in range(_CHUNK_RETRIES + 1):
            try:
                resp = self._http.post(
                    path,
                    data={"segment_index": str(segment_index)},
                    files={"media": ("chunk.mp4", piece, "application/octet-stream")},
                    headers=self._headers(),
                )
            except httpx.HTTPError:
                failure = "connection failed"
                rate_limited = False
            else:
                if resp.is_success:
                    return
                if resp.status_code in (401, 403):
                    raise PublishError(
                        f"X rejected the access token while uploading video bytes (HTTP {resp.status_code})",
                        kind="auth",
                    )
                if resp.status_code in (408, 429) or resp.status_code >= 500:
                    failure = f"HTTP {resp.status_code}"
                    rate_limited = resp.status_code == 429
                else:
                    raise PublishError(f"X refused the video bytes (HTTP {resp.status_code})", kind="rejected")
            if attempt < _CHUNK_RETRIES:
                self._sleep(min(2**attempt, 30))
        if rate_limited:
            raise PublishError(
                f"X rate limit reached while uploading; {_CHUNK_RETRIES} retries did not get through",
                retryable=True,
                kind="rate_limited",
            )
        # No tweet is created until POST /2/tweets succeeds, so a failed chunk upload is safe to retry.
        raise PublishError(
            f"X video upload stopped after {_CHUNK_RETRIES} retries ({failure})",
            retryable=True,
            kind="network",
        )

    def _wait_processed(self, media_id: str, initial: dict) -> None:
        info: dict | None = initial
        for _ in range(PROCESSING_POLL_LIMIT):
            state = info.get("state") if isinstance(info, dict) else None
            if state == "succeeded":
                return
            if state == "failed":
                err = info.get("error") if isinstance(info, dict) else None
                name = err.get("name") if isinstance(err, dict) else None
                suffix = f": {name}" if isinstance(name, str) and _SAFE_CODE.fullmatch(name) else ""
                raise PublishError(f"X could not process the video{suffix}", kind="rejected")
            if state not in ("pending", "in_progress"):
                raise PublishError("X's media processing status was not understood", kind="bad_response")
            wait_s = info.get("check_after_secs", PROCESSING_POLL_SECONDS) if isinstance(info, dict) else None
            delay = float(wait_s) if isinstance(wait_s, (int, float)) and 0 <= wait_s <= 30 else PROCESSING_POLL_SECONDS
            self._sleep(delay)
            body = _check(
                self._get(STATUS_PATH, params={"command": "STATUS", "media_id": media_id}),
                "check the X video upload",
            )
            info = _extract_processing_info(body)
            if info is None:
                # X omits processing_info once processing is complete on some responses.
                return
        raise PublishError(
            "X did not finish processing the video in time; nothing was posted",
            retryable=True,
            kind="network",
        )

    def _create_post(self, text: str, media_id: str) -> dict:
        """Send ``POST /2/tweets``. Once dispatched, a transport error or 5xx may still mean the post exists, so it
        is flagged ``outcome_unknown`` to force reconciliation rather than a duplicate post."""
        try:
            resp = self._post_json(TWEETS_PATH, {"text": text, "media": {"media_ids": [media_id]}})
        except PublishError:
            raise PublishError(
                "could not confirm the X post; check the X account before publishing again",
                retryable=True,
                kind="network",
                outcome_unknown=True,
            ) from None
        if resp.status_code >= 500:
            raise PublishError(
                "X did not confirm the post; check the X account before publishing again",
                retryable=True,
                kind="network",
                outcome_unknown=True,
            )
        return _check(resp, "create the X post")
