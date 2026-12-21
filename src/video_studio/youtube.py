from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# youtube.readonly lets a channel profile check which channel a credential belongs to (channel_id_for).
SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]

_MAX_RETRIES = 5
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_MAX_BACKOFF_SECONDS = 60
# 403 reasons that mean "try again later", not "retry this request now".
_QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"}
# 403 reasons that are per-second throttles: back off and retry in-process.
_RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}


class PublishError(Exception):
    """An upload that did not produce a video.

    ``kind`` is one of ``missing_file``, ``auth``, ``quota``, ``rejected``, ``network`` or ``bad_response``.
    ``retryable`` means a later attempt can succeed without changing anything. ``outcome_unknown`` means
    YouTube may already hold the video (the session was open when the upload gave up, or YouTube answered
    without an id): check the channel before uploading again, or a duplicate can appear.
    """

    def __init__(self, message: str, retryable: bool = False, kind: str = "rejected", outcome_unknown: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.kind = kind
        self.outcome_unknown = outcome_unknown


@dataclass(frozen=True)
class VideoMeta:
    width: int
    height: int
    duration_ms: int


def classify(meta: VideoMeta) -> str:
    if meta.height > meta.width and meta.duration_ms <= 180_000:
        return "short"
    return "video"


def _save_credentials(creds, token_path: Path) -> None:
    token_path = Path(token_path)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_path.with_name(token_path.name + ".tmp")
    tmp.write_text(creds.to_json() + "\n")
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, token_path)


def login(client_secrets: Path, token_path: Path, open_browser: bool = True) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=open_browser)
    _save_credentials(creds, Path(token_path))


def load_credentials(token_path: Path):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_path = Path(token_path)
    hint = "not logged in: run `video-studio youtube login`"
    if not token_path.is_file():
        raise PublishError(hint)
    try:
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    except Exception:
        raise PublishError(hint) from None
    if not creds.valid:
        if not creds.expired or not creds.refresh_token:
            raise PublishError(hint)
        try:
            creds.refresh(Request())
        except Exception:
            raise PublishError(hint) from None
        _save_credentials(creds, token_path)
    return creds


def channel_id_for(authorized_user: dict, service_factory=None) -> str:
    """The id ("UC...") of the channel an OAuth authorized-user credential acts for (channels.list mine=true).
    Never logs or returns any part of the credential."""
    from google.oauth2.credentials import Credentials

    try:
        creds = Credentials.from_authorized_user_info(authorized_user, SCOPES)
    except Exception:
        raise PublishError("the credential is not a valid OAuth authorized-user credential") from None
    if service_factory is None:
        from googleapiclient.discovery import build as _build

        def service_factory(c):
            return _build("youtube", "v3", credentials=c, cache_discovery=False)

    try:
        resp = service_factory(creds).channels().list(part="id", mine=True).execute()
    except Exception as exc:
        raise PublishError(
            f"the YouTube channel lookup failed ({type(exc).__name__}); a credential made before channel profiles "
            "lacks the youtube.readonly scope and needs a new login",
            retryable=False,
        ) from None
    items = resp.get("items") or []
    if len(items) != 1 or not isinstance(items[0].get("id"), str):
        raise PublishError(f"the credential can act for {len(items)} channels; expected exactly one")
    return items[0]["id"]


def credentials_from(authorized_user: dict):
    """OAuth credentials from a channel profile's stored credential (``channels.open_credential``). The client
    library refreshes the access token on first use; a revoked refresh token surfaces there as ``kind="auth"``."""
    from google.oauth2.credentials import Credentials

    try:
        return Credentials.from_authorized_user_info(authorized_user, SCOPES)
    except Exception:
        raise PublishError("the channel credential is not a valid OAuth credential", kind="auth") from None


def video_status(credentials, video_ids: list[str], service_factory=None) -> dict[str, dict]:
    """``videos.list(part=status,processingDetails)`` for up to 50 ids, keyed by video id.

    An id YouTube does not list is missing from the result, so callers must only treat absence as "gone" after this
    returns; a failed call always raises PublishError (``auth``, ``quota``, ``network`` retryable, else ``rejected``).
    """
    if not video_ids:
        return {}
    if len(video_ids) > 50:
        raise ValueError("videos.list accepts at most 50 ids per call")
    if service_factory is None:
        from googleapiclient.discovery import build as _build

        def service_factory(c):
            return _build("youtube", "v3", credentials=c, cache_discovery=False)

    refresh_error = _refresh_error()
    try:
        resp = (
            service_factory(credentials)
            .videos()
            .list(part="status,processingDetails", id=",".join(video_ids), maxResults=50)
            .execute()
        )
    except Exception as exc:
        if refresh_error is not None and isinstance(exc, refresh_error):
            raise PublishError("YouTube credentials expired or were revoked", kind="auth") from None
        code = _http_status(exc)
        if code is None and not isinstance(exc, _transport_errors()):
            raise  # a bug, not a failed request
        reason = _api_reason(exc) if code is not None else type(exc).__name__
        if code == 401:
            raise PublishError("YouTube rejected the credentials", kind="auth") from None
        if code == 403 and reason in _QUOTA_REASONS:
            raise PublishError(f"YouTube quota exceeded ({reason})", retryable=True, kind="quota") from None
        if code is None or code in _RETRY_STATUSES or (code == 403 and reason in _RATE_REASONS):
            raise PublishError(f"YouTube status check failed: {reason}", retryable=True, kind="network") from None
        raise PublishError(f"YouTube status check refused: {reason}", kind="rejected") from None
    return {item["id"]: item for item in resp.get("items") or [] if isinstance(item.get("id"), str)}


def _utf8_truncate(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")[:max_bytes]
    while data:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            data = data[:-1]
    return ""


def build_metadata(
    kind: str,
    title: str,
    description: str,
    tags: list[str] | None = None,
    privacy: str = "private",
    category_id: str = "22",
    made_for_kids: bool = False,
    publish_at: str | None = None,
    contains_synthetic_media: bool | None = None,
) -> dict:
    """``publish_at`` is an RFC 3339 UTC time; YouTube honours it only on a private video.
    ``contains_synthetic_media`` sets status.containsSyntheticMedia (YouTube's altered/synthetic content flag)."""
    if privacy not in ("private", "unlisted", "public"):
        raise ValueError(f"invalid privacyStatus: {privacy!r}")
    if publish_at is not None and privacy != "private":
        raise ValueError("publish_at needs privacy 'private': YouTube makes the video public at that time")

    # The Data API rejects < and > anywhere in the title or description.
    title = title.replace("<", "").replace(">", "")[:100]
    description = (description or "").replace("<", "").replace(">", "")

    if kind == "short" and "#shorts" not in title.lower():
        candidate = f"{title} #Shorts".strip()
        if len(candidate) <= 100:
            title = candidate
        elif not description.lower().lstrip().startswith("#shorts"):
            description = f"#Shorts {description}"

    description = _utf8_truncate(description, 5000)

    kept: list[str] = []
    total = 0
    for tag in tags or ():
        tag = tag[:30]
        if total + len(tag) > 500:
            break
        kept.append(tag)
        total += len(tag)

    status: dict = {"privacyStatus": privacy, "selfDeclaredMadeForKids": made_for_kids}
    if publish_at is not None:
        status["publishAt"] = publish_at
    if contains_synthetic_media is not None:
        status["containsSyntheticMedia"] = contains_synthetic_media
    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": kept,
            "categoryId": category_id,
        },
        "status": status,
    }


def _api_reason(exc: Exception) -> str:
    content = getattr(exc, "content", None)
    if content:
        try:
            return json.loads(content.decode("utf-8"))["error"]["errors"][0]["reason"]
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            pass
    return getattr(getattr(exc, "resp", None), "reason", None) or str(exc)


def _http_status(exc: Exception) -> int | None:
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _transport_errors() -> tuple[type[BaseException], ...]:
    """Exceptions that mean the connection failed, not that the request or the code is wrong."""
    errors: list[type[BaseException]] = [OSError]  # socket timeouts, resets, SSL errors
    try:
        import httplib2

        errors.append(httplib2.HttpLib2Error)
    except ImportError:  # pragma: no cover - httplib2 ships with google-api-python-client
        pass
    try:
        from google.auth.exceptions import TransportError

        errors.append(TransportError)
    except ImportError:  # pragma: no cover
        pass
    return tuple(errors)


def _refresh_error() -> type[BaseException] | None:
    try:
        from google.auth.exceptions import RefreshError

        return RefreshError
    except ImportError:  # pragma: no cover
        return None


def upload(
    credentials,
    video_path: Path,
    body: dict,
    chunk_size: int = 8 * 1024 * 1024,
    progress: Callable[[float], None] = lambda f: None,
    service_factory=None,
    sleep: Callable[[float], None] = time.sleep,
    on_session: Callable[[str], None] | None = None,
) -> str:
    """Upload ``video_path`` with a resumable session and return the new YouTube video id.

    ``request.next_chunk()`` follows Google's contract: it returns ``(status, body)``, where ``status`` is a
    ``MediaUploadProgress`` (or None) and ``body`` is None until the last chunk, then the ``videos`` resource.

    Retries happen inside this process on the same request object, so the client library asks YouTube how many
    bytes it holds and continues from there (no second video). The session lives only in memory: if the process
    ends, a new call starts a new session. ``on_session`` receives the session URI whenever it changes, so a
    caller can persist it as recovery information; treat it as a secret (it accepts uploads without OAuth).

    Programming errors (TypeError, KeyError, ...) are not caught: they propagate unchanged and are never retried.
    """
    video_path = Path(video_path)
    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise PublishError(f"video file missing or empty: {video_path}", retryable=False, kind="missing_file")

    if service_factory is None:
        from googleapiclient.discovery import build as _build

        def service_factory(creds):
            return _build("youtube", "v3", credentials=creds, cache_discovery=False)

    from googleapiclient.http import MediaFileUpload

    service = service_factory(credentials)
    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=chunk_size,
        resumable=True,
    )
    request = service.videos().insert(part="snippet,status", body=body, media_body=media)

    transport_errors = _transport_errors()
    refresh_error = _refresh_error()
    session_uri: str | None = None
    attempt = 0
    while True:
        try:
            status, response = request.next_chunk()
        except Exception as exc:
            if refresh_error is not None and isinstance(exc, refresh_error):
                raise PublishError(
                    "YouTube credentials expired or were revoked: run `video-studio youtube login`",
                    retryable=False,
                    kind="auth",
                    outcome_unknown=session_uri is not None,
                ) from None
            code = _http_status(exc)
            if code is None and not isinstance(exc, transport_errors):
                raise  # a bug, not a network failure
            reason = _api_reason(exc) if code is not None else type(exc).__name__
            if code == 401:
                raise PublishError(
                    "YouTube rejected the credentials: run `video-studio youtube login`",
                    retryable=False,
                    kind="auth",
                    outcome_unknown=session_uri is not None,
                ) from exc
            if code == 403 and reason in _QUOTA_REASONS:
                raise PublishError(
                    f"YouTube quota exceeded ({reason}): try again after the quota resets",
                    retryable=True,
                    kind="quota",
                    outcome_unknown=session_uri is not None,
                ) from exc
            in_process_retry = code is None or code in _RETRY_STATUSES or (code == 403 and reason in _RATE_REASONS)
            if not in_process_retry:
                raise PublishError(f"YouTube API error: {reason}", retryable=False, kind="rejected") from exc
            if attempt >= _MAX_RETRIES:
                unknown = session_uri is not None
                note = " YouTube may already have the video: check the channel before uploading again."
                note = note if unknown else ""
                raise PublishError(
                    f"YouTube upload failed after {attempt} retries: {reason}.{note}",
                    retryable=True,
                    kind="network",
                    outcome_unknown=unknown,
                ) from exc
            attempt += 1
            sleep(min(2 ** (attempt - 1), _MAX_BACKOFF_SECONDS))
            continue
        finally:
            uri = getattr(request, "resumable_uri", None)
            if isinstance(uri, str) and uri and uri != session_uri:
                session_uri = uri
                if on_session is not None:
                    on_session(uri)

        if response is None:
            if status is not None:
                progress(status.progress())
            continue
        video_id = response.get("id") if isinstance(response, dict) else None
        if not isinstance(video_id, str) or not video_id:
            raise PublishError(
                "YouTube finished the upload but returned no video id: check the channel before uploading again",
                retryable=False,
                kind="bad_response",
                outcome_unknown=True,
            )
        progress(1.0)
        return video_id


_SESSION_PREFIX = "https://www.googleapis.com/upload/youtube/"


def probe_session(session_uri: str, size: int, http=None) -> tuple[str, str | None]:
    """Ask YouTube what happened to a resumable upload session, without sending any video bytes.

    Google's resumable protocol: an empty PUT with ``Content-Range: bytes */<size>`` returns 200/201 and the
    ``videos`` resource when the upload completed, 308 while it is still open, and 404/410 once the session is
    gone. Returns ``("complete", video_id)``, ``("incomplete", None)`` or ``("gone", None)``. "gone" does not prove
    that no video exists; the caller must still check the channel. Any other answer raises a retryable PublishError.
    """
    if not session_uri.startswith(_SESSION_PREFIX):
        raise PublishError("not a YouTube upload session URI", kind="bad_response")
    if http is None:
        import httplib2

        http = httplib2.Http(timeout=30)
    headers = {"Content-Length": "0", "Content-Range": f"bytes */{size}"}
    try:
        resp, content = http.request(session_uri, method="PUT", body=b"", headers=headers)
    except _transport_errors() as exc:
        raise PublishError(
            f"upload session check failed: {type(exc).__name__}", retryable=True, kind="network"
        ) from None
    code = int(resp.status)
    if code in (200, 201):
        try:
            video_id = json.loads(content.decode("utf-8")).get("id")
        except (ValueError, AttributeError):
            video_id = None
        if not isinstance(video_id, str) or not video_id:
            raise PublishError("upload session finished without a video id", kind="bad_response", outcome_unknown=True)
        return "complete", video_id
    if code == 308:
        return "incomplete", None
    if code in (404, 410):
        return "gone", None
    raise PublishError(f"upload session check returned HTTP {code}", retryable=True, kind="network")
