from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

_MAX_RETRIES = 5
_RETRY_STATUSES = {500, 502, 503, 504}
_MAX_BACKOFF_SECONDS = 60


class PublishError(Exception):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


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
) -> dict:
    if privacy not in ("private", "unlisted", "public"):
        raise ValueError(f"invalid privacyStatus: {privacy!r}")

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

    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": kept,
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": made_for_kids,
        },
    }


def _api_reason(exc: Exception) -> str:
    content = getattr(exc, "content", None)
    if content:
        try:
            return json.loads(content.decode("utf-8"))["error"]["errors"][0]["reason"]
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            pass
    return getattr(getattr(exc, "resp", None), "reason", None) or str(exc)


def upload(
    credentials,
    video_path: Path,
    body: dict,
    chunk_size: int = 8 * 1024 * 1024,
    progress: Callable[[float], None] = lambda f: None,
    service_factory=None,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    video_path = Path(video_path)
    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise PublishError(
            f"video file missing or empty: {video_path}", retryable=False
        )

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
    request = service.videos().insert(
        part="snippet,status", body=body, media_body=media
    )

    attempt = 0
    while True:
        try:
            resp, status = request.next_chunk()
            progress(status.progress() if status is not None else 1.0)
            if resp is not None:
                return resp["id"]
        except Exception as exc:
            status_code = getattr(getattr(exc, "resp", None), "status", None)
            if status_code == 403:
                if _api_reason(exc) == "quotaExceeded":
                    raise PublishError("YouTube quota exceeded", retryable=True) from exc
                raise PublishError(
                    f"YouTube API error: {_api_reason(exc)}", retryable=False
                ) from exc
            if status_code is not None:
                if status_code not in _RETRY_STATUSES:
                    raise PublishError(
                        f"YouTube API error: {_api_reason(exc)}", retryable=False
                    ) from exc
            if attempt >= _MAX_RETRIES:
                raise PublishError(
                    f"YouTube upload failed after {attempt} retries: {exc}",
                    retryable=True,
                ) from exc
            attempt += 1
            sleep(min(2 ** (attempt - 1), _MAX_BACKOFF_SECONDS))
