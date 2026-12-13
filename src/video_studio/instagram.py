"""Instagram Reels publisher over the Instagram Graph API (VS-07-010), the official content-publishing flow.

1. ``POST /{ig-user-id}/media`` with ``media_type=REELS`` and ``upload_type=resumable`` creates a container and returns
   its id. (The video is uploaded from this machine, so no public video URL has to be hosted.)
2. ``POST`` the video bytes to the upload host with ``offset`` and ``file_size`` headers.
3. ``GET /{container-id}?fields=status_code`` until Instagram reports ``FINISHED`` (bounded wait).
4. ``POST /{ig-user-id}/media_publish`` with ``creation_id`` publishes the Reel and returns the media id.
5. ``GET /{media-id}?fields=id,permalink`` gives the post URL.

Instagram Reels have no private or unlisted mode through the API, so only ``public`` is accepted. Errors name Graph
API's numeric error code and never its message, which can echo the request.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from video_studio.publisher import PublishError, PublishStatus, is_plausible_token

GRAPH_VERSION = "v23.0"
API_BASE = "https://graph.facebook.com"
UPLOAD_HOST = "rupload.facebook.com"
UPLOAD_PREFIX = f"/ig-api-upload/{GRAPH_VERSION}/"
MAX_CAPTION_CHARS = 2200
CONTAINER_POLL_SECONDS = 5.0
CONTAINER_POLL_LIMIT = 60
_FINISHED = "FINISHED"
_ID = re.compile(r"^[0-9]{1,32}$")
_CODES = {
    190: ("auth", False),  # access token invalid, expired or revoked
    10: ("auth", False),  # permission not granted
    200: ("auth", False),  # permission error
    4: ("rate_limited", True),  # app-level throttling
    17: ("rate_limited", True),  # user-level throttling
    32: ("rate_limited", True),  # page-level throttling
    613: ("rate_limited", True),  # calls-per-window limit
    2: ("network", True),  # temporary service error
}


def _graph_code(resp: httpx.Response) -> int | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, int) else None


def _json_object(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        raise PublishError("Instagram's answer was not JSON", kind="bad_response") from None
    if not isinstance(body, dict):
        raise PublishError("Instagram's answer was not an object", kind="bad_response")
    return body


def _check(resp: httpx.Response, action: str) -> dict:
    """The JSON object of a successful Graph API answer, or the PublishError for a failed one."""
    if resp.is_success:
        return _json_object(resp)
    code = _graph_code(resp)
    if code in _CODES:
        kind, retryable = _CODES[code]
        raise PublishError(f"Instagram refused to {action}: error {code}", retryable=retryable, kind=kind)
    if resp.status_code == 429:
        raise PublishError(
            f"Instagram rate limit reached while trying to {action}", retryable=True, kind="rate_limited"
        )
    if resp.status_code >= 500:
        raise PublishError(
            f"Instagram is unavailable while trying to {action} (HTTP {resp.status_code})",
            retryable=True,
            kind="network",
        )
    reason = f"error {code}" if code is not None else f"HTTP {resp.status_code}"
    raise PublishError(f"Instagram refused to {action}: {reason}", kind="rejected")


class InstagramPublisher:
    """Publishes one Reel to one Instagram business account. Built with the account's token and id, which the caller
    opened for its tenant and channel."""

    platform = "instagram"

    def __init__(
        self,
        access_token: str,
        *,
        account_id: str,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 60.0,
    ) -> None:
        if not access_token or not is_plausible_token(access_token):
            raise PublishError("no usable Instagram access token: connect Instagram first", kind="auth")
        if not isinstance(account_id, str) or not _ID.fullmatch(account_id):
            raise PublishError("the Instagram account id must be the numeric business account id", kind="auth")
        self._token = access_token
        self._account = account_id
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=f"{API_BASE}/{GRAPH_VERSION}/",
            transport=transport,
            timeout=timeout_s,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> InstagramPublisher:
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
        if not title or not title.strip():
            raise PublishError("the Instagram caption is empty", kind="rejected")
        if len(title) > MAX_CAPTION_CHARS:
            raise PublishError(f"the Instagram caption is longer than {MAX_CAPTION_CHARS} characters", kind="rejected")
        if privacy != "public":
            raise PublishError("Instagram Reels can only be public through the API", kind="rejected")
        size = video_path.stat().st_size

        created = _check(
            self._post(
                f"{self._account}/media",
                data={"media_type": "REELS", "upload_type": "resumable", "caption": title, "share_to_feed": "true"},
            ),
            "create the Instagram container",
        )
        container = created.get("id")
        if not isinstance(container, str) or not _ID.fullmatch(container):
            raise PublishError("Instagram's container answer had no usable id", kind="bad_response")

        self._upload(container, video_path, size)
        if on_progress is not None:
            on_progress(1.0)
        self._wait_finished(container)

        published = self._publish_container(container)
        media_id = published.get("id")
        if not isinstance(media_id, str) or not _ID.fullmatch(media_id):
            # The post may exist, but the answer that names it is lost: a retry could duplicate it.
            raise PublishError(
                "Instagram's publish answer had no usable media id; check the account before publishing again",
                kind="bad_response",
                outcome_unknown=True,
            )
        return media_id

    def status(self, publish_id: str) -> PublishStatus:
        if not isinstance(publish_id, str) or not _ID.fullmatch(publish_id):
            raise PublishError("not an Instagram media id", kind="rejected")
        data = _check(self._get(publish_id, params={"fields": "id,permalink"}), "check the Instagram post")
        permalink = data.get("permalink")
        url = permalink if isinstance(permalink, str) and urlsplit(permalink).scheme == "https" else None
        return PublishStatus("published", post_id=publish_id, post_url=url)

    # -- internals ------------------------------------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def _post(self, path: str, *, data: dict) -> httpx.Response:
        try:
            return self._http.post(path, data=data, headers=self._headers())
        except httpx.HTTPError:
            raise PublishError("could not reach Instagram", retryable=True, kind="network") from None

    def _get(self, path: str, *, params: dict) -> httpx.Response:
        try:
            return self._http.get(path, params=params, headers=self._headers())
        except httpx.HTTPError:
            raise PublishError("could not reach Instagram", retryable=True, kind="network") from None

    def _publish_container(self, container: str) -> dict:
        """The publish call. Once it is sent, a lost or 5xx answer may still mean the Reel exists, so it is marked
        outcome_unknown: the record goes to reconciliation instead of being published a second time."""
        try:
            resp = self._post(f"{self._account}/media_publish", data={"creation_id": container})
        except PublishError:
            raise PublishError(
                "could not confirm the Instagram publish; check the account before publishing again",
                retryable=True,
                kind="network",
                outcome_unknown=True,
            ) from None
        if resp.status_code >= 500:
            raise PublishError(
                "Instagram did not confirm the publish; check the account before publishing again",
                retryable=True,
                kind="network",
                outcome_unknown=True,
            )
        return _check(resp, "publish the Reel")

    def _upload(self, container: str, path: Path, size: int) -> None:
        url = f"https://{UPLOAD_HOST}{UPLOAD_PREFIX}{container}"
        headers = {"Authorization": f"OAuth {self._token}", "offset": "0", "file_size": str(size)}
        try:
            with open(path, "rb") as f:
                resp = self._http.post(url, content=f, headers={**headers, "Content-Length": str(size)})
        except httpx.HTTPError:
            # Nothing is published until the container is published, so a lost upload is safe to retry.
            raise PublishError("could not upload the video to Instagram", retryable=True, kind="network") from None
        if not resp.is_success:
            raise PublishError(f"Instagram refused the video bytes (HTTP {resp.status_code})", kind="rejected")

    def _wait_finished(self, container: str) -> None:
        for _ in range(CONTAINER_POLL_LIMIT):
            data = _check(self._get(container, params={"fields": "status_code"}), "check the Instagram video")
            state = data.get("status_code")
            if state == _FINISHED:
                return
            if state == "ERROR":
                raise PublishError("Instagram could not process the video", kind="rejected")
            if state == "EXPIRED":
                raise PublishError(
                    "the Instagram upload expired before it was published", retryable=True, kind="network"
                )
            self._sleep(CONTAINER_POLL_SECONDS)
        raise PublishError(
            "Instagram did not finish processing the video in time; nothing was published",
            retryable=True,
            kind="network",
        )
