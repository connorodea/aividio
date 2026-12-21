"""TikTok publisher over the Content Posting API, direct-post flow (UPS-683, slice 1).

1. ``POST /v2/post/publish/video/init/`` declares the post (title, privacy, size, chunk plan) and returns a
   ``publish_id`` and a single-use ``upload_url``.
2. ``PUT`` the video bytes to ``upload_url`` in ordered chunks with ``Content-Range``. A failed chunk is retried with
   the same bytes, so a transient 5xx cannot create a second post.
3. ``POST /v2/post/publish/status/fetch/`` reports whether TikTok finished processing the post.

Apps that have not passed TikTok's audit can only post as ``SELF_ONLY``, which is therefore the default.
Errors name TikTok's error code and never its message or body, which can echo the token.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from video_studio.publisher import PublishError, PublishStatus, is_plausible_token

API_BASE = "https://open.tiktokapis.com"
INIT_PATH = "/v2/post/publish/video/init/"
STATUS_PATH = "/v2/post/publish/status/fetch/"

MIB = 1024 * 1024
# TikTok FILE_UPLOAD: a video of up to 64 MiB may be one chunk. Larger videos use chunks of 5-64 MiB, the chunk count
# is the video size floor-divided by the chunk size (at most 1000), and the final chunk absorbs the remainder (at most
# 128 MiB). CHUNK_BYTES is the preferred size; plan_chunks() is the only place the plan is computed.
SINGLE_CHUNK_MAX = 64 * MIB
CHUNK_BYTES = 10 * MIB
MIN_CHUNK_BYTES = 5 * MIB
MAX_CHUNK_BYTES = 64 * MIB
MAX_CHUNKS = 1000
MAX_TITLE_UTF16_UNITS = 2200
PRIVACY_LEVELS = frozenset({"SELF_ONLY", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "PUBLIC_TO_EVERYONE"})
_CHUNK_RETRIES = 3
_CODE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_PUBLISH_ID = re.compile(r"^[A-Za-z0-9_.~-]{1,128}$")
_PROCESSING = frozenset({"PROCESSING_UPLOAD", "PROCESSING_DOWNLOAD", "SEND_TO_USER_INBOX"})


def plan_chunks(size: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) for a video of ``size`` bytes, following TikTok's FILE_UPLOAD rules."""
    if size <= SINGLE_CHUNK_MAX:
        return size, 1
    chunk = CHUNK_BYTES
    count = size // chunk
    if count > MAX_CHUNKS:
        chunk = size // MAX_CHUNKS
        count = size // chunk
    if chunk > MAX_CHUNK_BYTES or count > MAX_CHUNKS:
        raise PublishError("the video is too large for a TikTok upload", kind="rejected")
    return chunk, count


def _json_body(resp: httpx.Response):
    try:
        return resp.json()
    except ValueError:
        return None


def _error_code(resp: httpx.Response) -> str:
    """TikTok's machine-readable error code, or '' when there is none. The free-text message is never used."""
    body = _json_body(resp)
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else ""


def _error_object_is_ok(body) -> bool:
    """True when the v2 envelope carries no error. Any error object whose code is not 'ok' is an error, even when
    its code is not one this module can name."""
    error = body.get("error") if isinstance(body, dict) else None
    if error is None:
        return True
    if isinstance(error, dict):
        return error.get("code") in (None, "", "ok")
    return False


def _upload_url_ok(url: str) -> bool:
    if not url.isascii() or not all(33 <= ord(ch) <= 126 for ch in url):
        return False
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.hostname.endswith(".tiktokapis.com")
        and parts.netloc == parts.hostname
    )


def _check_title(title: str) -> None:
    if not title or not title.strip():
        raise PublishError("the TikTok caption is empty", kind="rejected")
    if len(title.encode("utf-16-le")) // 2 > MAX_TITLE_UTF16_UNITS:
        raise PublishError(f"the TikTok caption is longer than {MAX_TITLE_UTF16_UNITS} characters", kind="rejected")


class TikTokPublisher:
    """Publishes one video to one TikTok account. Built with an access token that the caller opened for its tenant."""

    platform = "tiktok"

    def __init__(
        self,
        access_token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 60.0,
    ) -> None:
        if not access_token or not is_plausible_token(access_token):
            raise PublishError("no usable TikTok access token: connect TikTok first", kind="auth")
        self._token = access_token
        self._sleep = sleep
        self._http = httpx.Client(base_url=API_BASE, transport=transport, timeout=timeout_s, follow_redirects=False)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> TikTokPublisher:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- public ---------------------------------------------------------------------------------------------------

    def publish(
        self,
        video_path: Path,
        *,
        title: str,
        privacy: str = "SELF_ONLY",
        on_progress: Callable[[float], None] | None = None,
    ) -> str:
        video_path = Path(video_path)
        if not video_path.is_file() or video_path.stat().st_size == 0:
            raise PublishError(f"video file missing or empty: {video_path.name}", kind="missing_file")
        _check_title(title)
        if privacy not in PRIVACY_LEVELS:
            raise PublishError(f"unknown TikTok privacy level {privacy!r}", kind="rejected")

        size = video_path.stat().st_size
        chunk, count = plan_chunks(size)
        body = {
            "post_info": {
                "title": title,
                "privacy_level": privacy,
                "disable_duet": False,
                "disable_comment": False,
                "disable_stitch": False,
            },
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": chunk,
                "total_chunk_count": count,
            },
        }
        data = self._call(INIT_PATH, body, "start the TikTok upload")
        publish_id = data.get("publish_id")
        upload_url = data.get("upload_url")
        if not isinstance(publish_id, str) or not _PUBLISH_ID.fullmatch(publish_id):
            raise PublishError("TikTok's upload answer had no usable publish id", kind="bad_response")
        if not isinstance(upload_url, str) or not _upload_url_ok(upload_url):
            raise PublishError("TikTok's upload address is not a TikTok address; nothing was sent", kind="bad_response")

        self._upload(upload_url, video_path, size, chunk, count, on_progress)
        return publish_id

    def status(self, publish_id: str) -> PublishStatus:
        if not isinstance(publish_id, str) or not _PUBLISH_ID.fullmatch(publish_id):
            raise PublishError("not a TikTok publish id", kind="rejected")
        data = self._call(STATUS_PATH, {"publish_id": publish_id}, "check the TikTok post")
        state = data.get("status")
        if state == "PUBLISH_COMPLETE":
            return PublishStatus("published", post_id=_public_post_id(data))
        if state == "FAILED":
            reason = data.get("fail_reason")
            return PublishStatus("failed", reason if isinstance(reason, str) and _CODE.fullmatch(reason) else None)
        if state in _PROCESSING:
            return PublishStatus("processing")
        raise PublishError("TikTok's status answer was not understood", kind="bad_response")

    # -- internals ------------------------------------------------------------------------------------------------

    def _call(self, path: str, body: dict, action: str) -> dict:
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json; charset=UTF-8"}
        try:
            resp = self._http.post(path, json=body, headers=headers)
        except httpx.HTTPError:
            raise PublishError(f"could not reach TikTok to {action}", retryable=True, kind="network") from None
        return _answer(resp, action)

    def _upload(
        self,
        url: str,
        path: Path,
        size: int,
        chunk: int,
        count: int,
        on_progress: Callable[[float], None] | None,
    ) -> None:
        with open(path, "rb") as f:
            for index in range(count):
                start = index * chunk
                final = index == count - 1
                end = size - 1 if final else start + chunk - 1
                piece = f.read(end - start + 1)
                self._put_chunk(url, piece, start, end, size, final=final)
                if on_progress is not None:
                    on_progress((end + 1) / size)

    def _put_chunk(self, url: str, piece: bytes, start: int, end: int, size: int, *, final: bool) -> None:
        headers = {
            "Content-Type": "video/mp4",
            "Content-Range": f"bytes {start}-{end}/{size}",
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
                if resp.status_code in (200, 201, 206):
                    return
                if resp.status_code in (408, 429) or resp.status_code >= 500:
                    failure = f"HTTP {resp.status_code}"
                    rate_limited = resp.status_code == 429
                else:
                    code = _error_code(resp) or f"HTTP {resp.status_code}"
                    raise PublishError(f"TikTok refused the video bytes: {code}", kind="rejected")
            if attempt < _CHUNK_RETRIES:
                self._sleep(min(2**attempt, 30))
        if rate_limited:
            # TikTok turned the chunk away and holds nothing: a later attempt starts from a fresh init.
            raise PublishError(
                f"TikTok rate limit reached while uploading; {_CHUNK_RETRIES} retries did not get through",
                retryable=True,
                kind="rate_limited",
            )
        # A failed non-final chunk leaves no complete upload, so retrying from a fresh init cannot duplicate a post.
        # A failed final chunk may have landed, so the post may already exist.
        suffix = "; check the TikTok account before uploading again" if final else ""
        raise PublishError(
            f"TikTok upload stopped after {_CHUNK_RETRIES} retries ({failure}){suffix}",
            retryable=True,
            kind="network",
            outcome_unknown=final,
        )


def _public_post_id(data: dict) -> str | None:
    """The first public post id TikTok reports for a completed post, if it is a plain number."""
    ids = data.get("publicaly_available_post_id")
    if isinstance(ids, list) and ids:
        first = str(ids[0])
        if first.isdigit() and len(first) <= 32:
            return first
    return None


def _answer(resp: httpx.Response, action: str) -> dict:
    code = _error_code(resp)
    if code == "scope_not_authorized":
        # TikTok answers this with HTTP 401 too, so it must be checked before the generic token-expiry branch.
        raise PublishError(
            "the TikTok connection lacks the video.publish permission; reconnect TikTok with it", kind="auth"
        )
    if resp.status_code == 401 or code == "access_token_invalid":
        raise PublishError(
            f"TikTok rejected the access token while trying to {action}: it may have expired or been revoked; "
            "reconnect TikTok",
            kind="auth",
        )
    if resp.status_code == 429 or code == "rate_limit_exceeded":
        raise PublishError(f"TikTok rate limit reached while trying to {action}", retryable=True, kind="rate_limited")
    if resp.status_code >= 500 or code == "internal_error":
        # Transient: nothing is published until the upload completes, so the caller may safely try again.
        raise PublishError(
            f"TikTok is unavailable while trying to {action} (HTTP {resp.status_code})", retryable=True, kind="network"
        )
    body = _json_body(resp)
    if resp.status_code != 200 or not _error_object_is_ok(body):
        reason = code or f"HTTP {resp.status_code}"
        raise PublishError(f"TikTok refused to {action}: {reason}", kind="rejected")
    if body is None:
        raise PublishError("TikTok's answer was not JSON", kind="bad_response")
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else {}
