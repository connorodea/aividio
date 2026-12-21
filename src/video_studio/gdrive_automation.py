"""Google Drive watched-folder automation (roadmap task 09-004).

Provides least-privilege ``drive.file`` OAuth scope enforcement, an SSRF-guarded
Google Drive v3 REST client, and a SQLite WAL store orchestrating idempotent
watched-folder polling, quota-checked streaming video downloads, job creation,
and multipart output writeback.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from urllib.parse import urlencode, urlsplit

import httpx

from video_studio import quotas, templates, tenant_secrets, voices
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError

log = logging.getLogger(__name__)

ALLOWED_DRIVE_SCOPE: Final[str] = "https://www.googleapis.com/auth/drive.file"
ALLOWED_IDENTITY_SCOPES: Final[frozenset[str]] = frozenset(
    {
        "openid",
        "email",
        "profile",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
    }
)
FORBIDDEN_BROAD_DRIVE_SCOPES: Final[frozenset[str]] = frozenset(
    {
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.metadata",
        "https://www.googleapis.com/auth/drive.metadata.readonly",
        "https://www.googleapis.com/auth/drive.appdata",
        "https://www.googleapis.com/auth/drive.scripts",
        "https://www.googleapis.com/auth/drive.photos.readonly",
        "https://www.googleapis.com/auth/drive.install",
        "https://www.googleapis.com/auth/drive.apps.readonly",
    }
)

GOOGLE_OAUTH_AUTHORIZE_URL: Final[str] = "https://accounts.google.com/o/oauth2/v2/auth"
DRIVE_FILES_API_URL: Final[str] = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_API_URL: Final[str] = "https://www.googleapis.com/upload/drive/v3/files"
OAUTH_TOKENINFO_URL: Final[str] = "https://oauth2.googleapis.com/tokeninfo"

ALLOWED_GOOGLE_API_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "www.googleapis.com",
        "oauth2.googleapis.com",
    }
)
ALLOWED_DRIVE_VIDEO_MIMES: Final[frozenset[str]] = frozenset(
    {
        "video/mp4",
        "video/quicktime",
        "video/webm",
    }
)
STUDIO_GENERATED_APP_PROPERTY: Final[str] = "studio_generated"
SYNC_ITEM_STATES: Final[frozenset[str]] = frozenset(
    {
        "discovered",
        "downloaded",
        "job_created",
        "completed",
        "failed",
    }
)

_DRIVE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
_TENANT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_PKCE_CHALLENGE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._~-]{8,128}$")
_OAUTH_STATE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._~:-]{4,256}$")
_SAFE_FILENAME_CHARS_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")

_BEARER_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"\bBearer\s+[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"""(["']?(?:access_token|refresh_token|client_secret|authorization|code)["']?\s*[:=]\s*["']?)"""
    r"""([^\s"',}&]+)"""
    r"""(["']?)""",
    re.IGNORECASE,
)
_GOOGLE_TOKEN_LITERAL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+|GOC[S]PX-[A-Za-z0-9._-]+)"
)


def scrub_drive_secrets(text: str) -> str:
    """Redact OAuth bearer tokens, refresh tokens, client secrets, and auth codes."""
    if not text:
        return ""
    cleaned = _BEARER_SECRET_RE.sub("Bearer [REDACTED]", text)
    cleaned = _KV_SECRET_RE.sub(r"\1[REDACTED]\3", cleaned)
    cleaned = _GOOGLE_TOKEN_LITERAL_RE.sub("[REDACTED]", cleaned)
    return cleaned


class DriveAutomationError(ValueError):
    """Base validation/domain error for Google Drive folder automation."""

    status_code: int = 422

    def __init__(self, message: str) -> None:
        super().__init__(scrub_drive_secrets(message))


class DriveScopeError(DriveAutomationError):
    """Raised when OAuth scopes omit ``drive.file`` or include broader Drive scopes."""

    status_code: int = 422


class DriveAutomationNotFoundError(DriveAutomationError):
    """Raised when a connection, watch, or sync item does not exist for the tenant."""

    status_code: int = 404


class DriveQuotaExceededError(DriveAutomationError):
    """Raised when a remote Drive file exceeds the tenant plan's ``max_upload_bytes``."""

    status_code: int = 413


class DriveApiError(DriveAutomationError):
    """Raised on upstream Google Drive HTTP, redirect, or transient resolution failures."""

    status_code: int = 502


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not _TENANT_ID_RE.fullmatch(tenant_id):
        raise DriveAutomationError("invalid tenant_id")
    return tenant_id


def validate_drive_id(value: str, *, field_name: str = "drive_id") -> str:
    """Validate a Google Drive file or folder ID to prevent query/path injection."""
    if not isinstance(value, str) or not _DRIVE_ID_RE.fullmatch(value):
        raise DriveAutomationError(f"invalid {field_name}: expected 3..128 URL-safe Drive identifier characters")
    return value


def validate_folder_pair(input_folder_id: str, output_folder_id: str) -> tuple[str, str]:
    """Validate both Drive folder IDs and forbid input == output feedback loops."""
    clean_in = validate_drive_id(input_folder_id, field_name="input_folder_id")
    clean_out = validate_drive_id(output_folder_id, field_name="output_folder_id")
    if clean_in == clean_out:
        raise DriveAutomationError("input_folder_id and output_folder_id must be different Drive folders")
    return clean_in, clean_out


def sanitize_drive_filename(filename: str, *, fallback: str = "video.mp4") -> str:
    """Return a deterministic, traversal-free filename suitable for Drive or staging."""
    raw = (filename or "").strip().replace("\\", "/").split("/")[-1]
    cleaned = _SAFE_FILENAME_CHARS_RE.sub("_", raw).strip("._-")
    if not cleaned:
        return fallback
    if "." in raw:
        stem, ext = raw.rsplit(".", 1)
        clean_stem = _SAFE_FILENAME_CHARS_RE.sub("_", stem).strip("._-") or "file"
        clean_ext = _SAFE_FILENAME_CHARS_RE.sub("", ext).lower()[:12]
        if clean_ext:
            return f"{clean_stem[:96]}.{clean_ext}"
    return cleaned[:108]


def validate_drive_scopes(scopes: str | Sequence[str]) -> tuple[str, ...]:
    """Enforce least-privilege ``drive.file`` scope and reject all broader Drive scopes."""
    if isinstance(scopes, str):
        tokens = [tok.strip() for tok in re.split(r"[\s,]+", scopes) if tok.strip()]
    elif isinstance(scopes, Sequence):
        tokens = []
        for item in scopes:
            if not isinstance(item, str):
                raise DriveScopeError("OAuth scope entries must be strings")
            for sub in re.split(r"[\s,]+", item.strip()):
                if sub:
                    tokens.append(sub)
    else:
        raise DriveScopeError("OAuth scopes must be a string or sequence of strings")

    if not tokens:
        raise DriveScopeError("OAuth scopes cannot be empty; drive.file is required")

    ordered: list[str] = []
    seen: set[str] = set()
    for scope in tokens:
        if scope in FORBIDDEN_BROAD_DRIVE_SCOPES:
            raise DriveScopeError(
                f"forbidden broad Google Drive scope {scope!r}; only {ALLOWED_DRIVE_SCOPE!r} is allowed"
            )
        if scope != ALLOWED_DRIVE_SCOPE and scope not in ALLOWED_IDENTITY_SCOPES:
            if "drive" in scope.lower() or "googleapis.com/auth/" in scope.lower():
                raise DriveScopeError(
                    f"disallowed Google OAuth scope {scope!r}; only {ALLOWED_DRIVE_SCOPE!r} is permitted"
                )
            raise DriveScopeError(f"unsupported OAuth scope {scope!r}")
        if scope not in seen:
            seen.add(scope)
            ordered.append(scope)

    if ALLOWED_DRIVE_SCOPE not in seen:
        raise DriveScopeError(f"required least-privilege scope {ALLOWED_DRIVE_SCOPE!r} is missing")

    return tuple(ordered)


def build_drive_oauth_authorize_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scopes: str | Sequence[str] = (ALLOWED_DRIVE_SCOPE,),
    *,
    access_type: str = "offline",
    prompt: str = "consent",
) -> str:
    """Build a PKCE S256 Google OAuth 2.0 authorization URL locked to ``drive.file``."""
    clean_client_id = (client_id or "").strip()
    if not clean_client_id or any(ch.isspace() for ch in clean_client_id):
        raise DriveAutomationError("client_id must be a non-empty OAuth client identifier")

    try:
        uri_parts = urlsplit((redirect_uri or "").strip())
    except ValueError as exc:
        raise DriveAutomationError("invalid redirect_uri") from exc
    if (
        uri_parts.scheme != "https"
        or not uri_parts.hostname
        or uri_parts.username
        or uri_parts.password
        or uri_parts.fragment
    ):
        raise DriveAutomationError("redirect_uri must be an HTTPS URL without credentials or fragments")

    if not isinstance(state, str) or not _OAUTH_STATE_RE.fullmatch(state):
        raise DriveAutomationError("state must be a 4..256 char URL-safe CSRF token")

    if not isinstance(code_challenge, str) or not _PKCE_CHALLENGE_RE.fullmatch(code_challenge):
        raise DriveAutomationError("code_challenge must be an 8..128 char PKCE S256 challenge")

    if access_type not in {"offline", "online"}:
        raise DriveAutomationError("access_type must be 'offline' or 'online'")

    validated_scopes = validate_drive_scopes(scopes)
    params = {
        "response_type": "code",
        "client_id": clean_client_id,
        "redirect_uri": redirect_uri.strip(),
        "scope": " ".join(validated_scopes),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": access_type,
        "include_granted_scopes": "false",
        "prompt": prompt,
    }
    return f"{GOOGLE_OAUTH_AUTHORIZE_URL}?{urlencode(params)}"


@dataclass(frozen=True, slots=True)
class DriveRemoteVideo:
    """Metadata for a candidate source video inside a watched Google Drive folder."""

    file_id: str
    name: str
    mime_type: str
    size_bytes: int | None
    md5_checksum: str | None
    modified_time: str | None = None
    version: str | None = None
    app_properties: Mapping[str, str] = field(default_factory=dict)

    @property
    def content_fingerprint(self) -> str:
        if self.md5_checksum:
            return f"md5:{self.md5_checksum.strip().lower()}"
        ver = (self.version or "").strip()
        mtime = (self.modified_time or "").strip()
        sz = self.size_bytes if self.size_bytes is not None else -1
        return f"rev:{ver}:{mtime}:{sz}"


@dataclass(frozen=True, slots=True)
class DownloadedDriveVideo:
    """Verified local download artifact produced by ``GoogleDriveFileClient``."""

    file_id: str
    dest_path: Path
    bytes_written: int
    md5_checksum: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class DriveUploadedFile:
    """Result of a multipart Drive v3 file upload into ``output_folder_id``."""

    drive_file_id: str
    name: str
    mime_type: str
    size_bytes: int
    md5_checksum: str
    sha256: str
    web_view_link: str | None
    app_properties: Mapping[str, str]


class GoogleDriveFileClient:
    """SSRF-guarded Google Drive v3 client restricted to ``drive.file`` operations."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 30.0,
        chunk_size: int = 65536,
    ) -> None:
        if chunk_size <= 0:
            raise DriveAutomationError("chunk_size must be positive")
        self._transport = transport
        self._timeout_s = timeout_s
        self._chunk_size = chunk_size

    def _guard_url(self, url: str) -> None:
        try:
            parts = urlsplit(url)
        except ValueError as exc:
            raise DriveAutomationError("invalid Google Drive API URL") from exc
        if parts.scheme != "https" or not parts.hostname:
            raise DriveAutomationError("Google Drive API URL must use https")
        if parts.username or parts.password:
            raise DriveAutomationError("Google Drive API URL cannot contain credentials")
        host = parts.hostname.lower()
        if host not in ALLOWED_GOOGLE_API_HOSTS:
            raise DriveAutomationError(f"untrusted Google API host: {host}")
        try:
            netguard.require_public_https(url)
        except ProviderError as exc:
            if exc.retryable:
                raise DriveApiError(f"Google API DNS resolution failed: {exc}") from exc
            raise DriveAutomationError(f"SSRF guard rejected Google API target: {exc}") from exc

    @staticmethod
    def _validate_access_token(
        access_token: str,
        granted_scopes: str | Sequence[str],
    ) -> tuple[str, tuple[str, ...]]:
        clean_tok = (access_token or "").strip()
        if not clean_tok or any(ch.isspace() for ch in clean_tok):
            raise DriveAutomationError("access_token must be a non-empty bearer token")
        scopes = validate_drive_scopes(granted_scopes)
        return clean_tok, scopes

    @contextmanager
    def _http_client(self):
        with httpx.Client(
            transport=self._transport,
            timeout=self._timeout_s,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            yield client

    @staticmethod
    def _check_response_status(response: httpx.Response, *, context: str) -> None:
        if 300 <= response.status_code < 400:
            raise DriveApiError(f"refusing HTTP {response.status_code} redirect during {context}")
        if response.status_code >= 400:
            try:
                raw_detail = response.text[:512]
            except Exception:
                raw_detail = "<unreadable response body>"
            safe_detail = scrub_drive_secrets(raw_detail)
            raise DriveApiError(f"Google Drive API HTTP {response.status_code} during {context}: {safe_detail}")

    def verify_remote_token_scopes(self, access_token: str) -> tuple[str, ...]:
        """Query OAuth2 tokeninfo and enforce least-privilege ``drive.file`` scopes."""
        clean_tok = (access_token or "").strip()
        if not clean_tok or any(ch.isspace() for ch in clean_tok):
            raise DriveAutomationError("access_token must be a non-empty bearer token")
        self._guard_url(OAUTH_TOKENINFO_URL)
        with self._http_client() as client:
            try:
                resp = client.get(
                    OAUTH_TOKENINFO_URL,
                    headers={"Authorization": f"Bearer {clean_tok}"},
                )
            except httpx.HTTPError as exc:
                raise DriveApiError(f"tokeninfo request failed: {exc}") from exc
            self._check_response_status(resp, context="tokeninfo verification")
            try:
                payload = resp.json()
            except ValueError as exc:
                raise DriveApiError("invalid JSON from Google tokeninfo endpoint") from exc
        raw_scope = payload.get("scope", "")
        if not isinstance(raw_scope, str):
            raise DriveScopeError("tokeninfo response omitted scope string")
        return validate_drive_scopes(raw_scope)

    def list_folder_videos(
        self,
        *,
        access_token: str,
        input_folder_id: str,
        granted_scopes: str | Sequence[str] = (ALLOWED_DRIVE_SCOPE,),
        page_size: int = 100,
        max_pages: int = 20,
    ) -> list[DriveRemoteVideo]:
        """List eligible source videos inside ``input_folder_id`` via Drive v3."""
        clean_tok, _ = self._validate_access_token(access_token, granted_scopes)
        clean_folder = validate_drive_id(input_folder_id, field_name="input_folder_id")
        if page_size < 1 or page_size > 1000:
            raise DriveAutomationError("page_size must be in 1..1000")
        if max_pages < 1 or max_pages > 100:
            raise DriveAutomationError("max_pages must be in 1..100")

        mime_clause = " or ".join(f"mimeType = '{mime}'" for mime in sorted(ALLOWED_DRIVE_VIDEO_MIMES))
        query = f"'{clean_folder}' in parents and trashed = false and ({mime_clause})"
        fields_spec = "files(id,name,mimeType,size,md5Checksum,modifiedTime,version,appProperties),nextPageToken"

        results: list[DriveRemoteVideo] = []
        page_token: str | None = None

        with self._http_client() as client:
            for _ in range(max_pages):
                params: dict[str, str] = {
                    "q": query,
                    "fields": fields_spec,
                    "pageSize": str(page_size),
                    "spaces": "drive",
                    "orderBy": "createdTime asc",
                }
                if page_token:
                    params["pageToken"] = page_token
                full_url = f"{DRIVE_FILES_API_URL}?{urlencode(params)}"
                self._guard_url(full_url)
                try:
                    resp = client.get(
                        full_url,
                        headers={"Authorization": f"Bearer {clean_tok}"},
                    )
                except httpx.HTTPError as exc:
                    raise DriveApiError(f"Google Drive list files failed: {exc}") from exc
                self._check_response_status(resp, context="list_folder_videos")
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise DriveApiError("invalid JSON from Google Drive files.list") from exc

                raw_files = data.get("files", [])
                if not isinstance(raw_files, list):
                    raise DriveApiError("unexpected files payload from Google Drive API")

                for entry in raw_files:
                    if not isinstance(entry, Mapping):
                        continue
                    raw_props = entry.get("appProperties")
                    props: dict[str, str] = {}
                    if isinstance(raw_props, Mapping):
                        props = {str(k): str(v) for k, v in raw_props.items()}
                    if props.get(STUDIO_GENERATED_APP_PROPERTY) == "true":
                        continue
                    mime = str(entry.get("mimeType") or "")
                    if mime not in ALLOWED_DRIVE_VIDEO_MIMES:
                        continue
                    file_id = validate_drive_id(
                        str(entry.get("id") or ""),
                        field_name="drive_file_id",
                    )
                    raw_size = entry.get("size")
                    size_bytes: int | None = None
                    if raw_size is not None:
                        try:
                            size_bytes = int(raw_size)
                        except (TypeError, ValueError) as exc:
                            raise DriveApiError("invalid file size in Google Drive metadata") from exc
                    md5_val = entry.get("md5Checksum")
                    results.append(
                        DriveRemoteVideo(
                            file_id=file_id,
                            name=str(entry.get("name") or f"{file_id}.mp4"),
                            mime_type=mime,
                            size_bytes=size_bytes,
                            md5_checksum=str(md5_val) if md5_val else None,
                            modified_time=(str(entry["modifiedTime"]) if entry.get("modifiedTime") else None),
                            version=str(entry["version"]) if entry.get("version") else None,
                            app_properties=props,
                        )
                    )

                next_tok = data.get("nextPageToken")
                if not next_tok:
                    break
                page_token = str(next_tok)

        return results

    def download_video_to_path(
        self,
        *,
        access_token: str,
        file_meta: DriveRemoteVideo | str,
        dest_path: Path,
        plan_name: str = "free",
        granted_scopes: str | Sequence[str] = (ALLOWED_DRIVE_SCOPE,),
    ) -> DownloadedDriveVideo:
        """Stream a Drive video to ``dest_path``, enforcing ``plan.max_upload_bytes`` live."""
        clean_tok, _ = self._validate_access_token(access_token, granted_scopes)
        if plan_name not in quotas.PLANS:
            raise DriveAutomationError(f"unknown quota plan: {plan_name!r}")
        plan = quotas.PLANS[plan_name]

        if isinstance(file_meta, DriveRemoteVideo):
            file_id = validate_drive_id(file_meta.file_id, field_name="drive_file_id")
            declared_size = file_meta.size_bytes
            expected_md5 = file_meta.md5_checksum
        else:
            file_id = validate_drive_id(file_meta, field_name="drive_file_id")
            declared_size = None
            expected_md5 = None

        if declared_size is not None:
            if declared_size <= 0:
                raise DriveAutomationError("remote Drive file is empty")
            decision = quotas.check_upload(plan, declared_size)
            if not decision.allowed:
                raise DriveQuotaExceededError(decision.reason or "upload size limit exceeded")

        download_url = f"{DRIVE_FILES_API_URL}/{file_id}?alt=media"
        self._guard_url(download_url)

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_name(f".{dest_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
        md5_hasher = hashlib.md5(usedforsecurity=False)
        sha256_hasher = hashlib.sha256()
        total_bytes = 0

        try:
            with self._http_client() as client:
                try:
                    with client.stream(
                        "GET",
                        download_url,
                        headers={"Authorization": f"Bearer {clean_tok}"},
                    ) as resp:
                        if 300 <= resp.status_code < 400:
                            raise DriveApiError(f"refusing HTTP {resp.status_code} redirect during media download")
                        if resp.status_code >= 400:
                            err_bytes = resp.read()[:512]
                            err_text = err_bytes.decode("utf-8", errors="replace")
                            raise DriveApiError(
                                f"Google Drive media download HTTP {resp.status_code}: {scrub_drive_secrets(err_text)}"
                            )

                        content_len_hdr = resp.headers.get("Content-Length")
                        if content_len_hdr is not None:
                            try:
                                hdr_bytes = int(content_len_hdr)
                            except ValueError:
                                hdr_bytes = -1
                            if hdr_bytes > plan.max_upload_bytes:
                                raise DriveQuotaExceededError(
                                    f"stream Content-Length exceeds {plan.max_upload_bytes} bytes"
                                )

                        with tmp_path.open("wb") as handle:
                            for chunk in resp.iter_bytes(chunk_size=self._chunk_size):
                                if not chunk:
                                    continue
                                total_bytes += len(chunk)
                                if total_bytes > plan.max_upload_bytes:
                                    raise DriveQuotaExceededError(
                                        f"remote Drive stream exceeded plan limit of {plan.max_upload_bytes} bytes"
                                    )
                                md5_hasher.update(chunk)
                                sha256_hasher.update(chunk)
                                handle.write(chunk)
                except httpx.HTTPError as exc:
                    raise DriveApiError(f"Google Drive media stream failed: {exc}") from exc

            if total_bytes <= 0:
                raise DriveAutomationError("downloaded Drive file is empty (0 bytes)")

            actual_md5 = md5_hasher.hexdigest()
            if expected_md5 and actual_md5.lower() != expected_md5.strip().lower():
                raise DriveAutomationError("md5Checksum mismatch on Google Drive media download")

            actual_sha256 = sha256_hasher.hexdigest()
            os.replace(tmp_path, dest_path)
            return DownloadedDriveVideo(
                file_id=file_id,
                dest_path=dest_path,
                bytes_written=total_bytes,
                md5_checksum=actual_md5,
                content_sha256=actual_sha256,
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    def upload_multipart_file(
        self,
        *,
        access_token: str,
        output_folder_id: str,
        local_path: Path,
        remote_filename: str,
        mime_type: str,
        job_id: str,
        watch_id: str,
        source_drive_file_id: str,
        granted_scopes: str | Sequence[str] = (ALLOWED_DRIVE_SCOPE,),
        extra_app_properties: Mapping[str, str] | None = None,
    ) -> DriveUploadedFile:
        """Upload a local artifact into ``output_folder_id`` via Drive multipart upload."""
        clean_tok, _ = self._validate_access_token(access_token, granted_scopes)
        clean_out_folder = validate_drive_id(output_folder_id, field_name="output_folder_id")
        clean_src_id = validate_drive_id(source_drive_file_id, field_name="source_drive_file_id")
        safe_name = sanitize_drive_filename(remote_filename)

        if not local_path.is_file():
            raise DriveAutomationError("local artifact file does not exist")
        payload_bytes = local_path.read_bytes()
        if not payload_bytes:
            raise DriveAutomationError("local artifact file is empty")

        local_md5 = hashlib.md5(payload_bytes, usedforsecurity=False).hexdigest()
        local_sha256 = hashlib.sha256(payload_bytes).hexdigest()

        app_props: dict[str, str] = {
            "job_id": str(job_id),
            "watch_id": str(watch_id),
            "source_drive_file_id": clean_src_id,
            STUDIO_GENERATED_APP_PROPERTY: "true",
        }
        if extra_app_properties:
            for key, val in extra_app_properties.items():
                app_props[str(key)] = str(val)

        metadata = {
            "name": safe_name,
            "mimeType": mime_type,
            "parents": [clean_out_folder],
            "appProperties": app_props,
        }
        boundary = f"studio_drive_{uuid.uuid4().hex}"
        meta_json = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
        body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n").encode("ascii")
        body += meta_json
        body += (f"\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n").encode("ascii")
        body += payload_bytes
        body += f"\r\n--{boundary}--\r\n".encode("ascii")

        upload_url = (
            f"{DRIVE_UPLOAD_API_URL}"
            "?uploadType=multipart"
            "&fields=id,name,mimeType,size,md5Checksum,webViewLink,appProperties"
        )
        self._guard_url(upload_url)

        with self._http_client() as client:
            try:
                resp = client.post(
                    upload_url,
                    headers={
                        "Authorization": f"Bearer {clean_tok}",
                        "Content-Type": f"multipart/related; boundary={boundary}",
                    },
                    content=body,
                )
            except httpx.HTTPError as exc:
                raise DriveApiError(f"Google Drive multipart upload failed: {exc}") from exc
            self._check_response_status(resp, context="upload_multipart_file")
            try:
                data = resp.json()
            except ValueError as exc:
                raise DriveApiError("invalid JSON from Google Drive multipart upload") from exc

        uploaded_id = validate_drive_id(
            str(data.get("id") or ""),
            field_name="uploaded_drive_file_id",
        )
        remote_md5 = str(data.get("md5Checksum") or local_md5)
        if remote_md5.lower() != local_md5.lower():
            raise DriveApiError("Google Drive upload md5Checksum verification failed")

        raw_props = data.get("appProperties")
        returned_props = {str(k): str(v) for k, v in raw_props.items()} if isinstance(raw_props, Mapping) else app_props
        return DriveUploadedFile(
            drive_file_id=uploaded_id,
            name=str(data.get("name") or safe_name),
            mime_type=str(data.get("mimeType") or mime_type),
            size_bytes=len(payload_bytes),
            md5_checksum=local_md5,
            sha256=local_sha256,
            web_view_link=str(data["webViewLink"]) if data.get("webViewLink") else None,
            app_properties=returned_props,
        )


@dataclass(frozen=True, slots=True)
class DriveConnectionRecord:
    """Tenant Google Drive OAuth connection metadata (tokens excluded from public export)."""

    connection_id: str
    tenant_id: str
    account_email: str | None
    granted_scopes: tuple[str, ...]
    has_refresh_token: bool
    created_at: str
    updated_at: str

    def to_public_dict(self) -> dict[str, object]:
        return {
            "connection_id": self.connection_id,
            "tenant_id": self.tenant_id,
            "account_email": self.account_email,
            "granted_scopes": list(self.granted_scopes),
            "has_refresh_token": self.has_refresh_token,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class _ConnectionWithTokens:
    connection_id: str
    tenant_id: str
    access_token: str
    refresh_token: str | None
    granted_scopes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DriveFolderWatch:
    """Configured input/output Drive folder automation watch for a tenant."""

    watch_id: str
    tenant_id: str
    connection_id: str
    name: str
    input_folder_id: str
    output_folder_id: str
    template: str
    voice: str | None
    clips_count: int
    plan_name: str
    paused: bool
    last_polled_at: str | None
    created_at: str
    updated_at: str

    def to_public_dict(self) -> dict[str, object]:
        return {
            "watch_id": self.watch_id,
            "tenant_id": self.tenant_id,
            "connection_id": self.connection_id,
            "name": self.name,
            "input_folder_id": self.input_folder_id,
            "output_folder_id": self.output_folder_id,
            "template": self.template,
            "voice": self.voice,
            "clips_count": self.clips_count,
            "plan_name": self.plan_name,
            "paused": self.paused,
            "last_polled_at": self.last_polled_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class DriveSyncItem:
    """State-machine record for an individual ingested Drive video revision."""

    item_id: str
    tenant_id: str
    watch_id: str
    drive_file_id: str
    drive_file_name: str
    mime_type: str
    content_fingerprint: str
    source_size_bytes: int | None
    source_md5: str | None
    source_sha256: str | None
    staged_path: str | None
    state: str
    job_id: str | None
    output_drive_file_id: str | None
    caption_drive_file_id: str | None
    manifest_drive_file_id: str | None
    output_sha256: str | None
    error_message: str | None
    created_at: str
    updated_at: str

    def to_public_dict(self) -> dict[str, object]:
        return {
            "item_id": self.item_id,
            "tenant_id": self.tenant_id,
            "watch_id": self.watch_id,
            "drive_file_id": self.drive_file_id,
            "drive_file_name": self.drive_file_name,
            "mime_type": self.mime_type,
            "content_fingerprint": self.content_fingerprint,
            "source_size_bytes": self.source_size_bytes,
            "source_md5": self.source_md5,
            "source_sha256": self.source_sha256,
            "state": self.state,
            "job_id": self.job_id,
            "output_drive_file_id": self.output_drive_file_id,
            "caption_drive_file_id": self.caption_drive_file_id,
            "manifest_drive_file_id": self.manifest_drive_file_id,
            "output_sha256": self.output_sha256,
            "error_message": self.error_message,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class DriveJobCreationRequest:
    """Payload passed to ``job_creator`` when a newly staged video triggers a render job."""

    tenant_id: str
    watch_id: str
    item_id: str
    drive_file_id: str
    drive_file_name: str
    staged_path: Path
    source_sha256: str
    template: str
    voice: str | None
    clips_count: int
    plan_name: str


@dataclass(frozen=True, slots=True)
class DriveWatchCycleSummary:
    """Outcome summary for one ``run_folder_watch_cycle`` execution."""

    watch_id: str
    skipped_paused: bool
    discovered_count: int
    downloaded_count: int
    jobs_created_count: int
    duplicates_skipped: int
    failed_count: int
    created_job_ids: tuple[str, ...]

    def to_public_dict(self) -> dict[str, object]:
        return {
            "watch_id": self.watch_id,
            "skipped_paused": self.skipped_paused,
            "discovered_count": self.discovered_count,
            "downloaded_count": self.downloaded_count,
            "jobs_created_count": self.jobs_created_count,
            "duplicates_skipped": self.duplicates_skipped,
            "failed_count": self.failed_count,
            "created_job_ids": list(self.created_job_ids),
        }


@dataclass(frozen=True, slots=True)
class DriveWritebackResult:
    """Artifact IDs and checksums recorded when writing a finished render back to Drive."""

    item_id: str
    watch_id: str
    job_id: str
    output_drive_file_id: str
    caption_drive_file_id: str | None
    manifest_drive_file_id: str | None
    output_sha256: str
    web_view_link: str | None

    def to_public_dict(self) -> dict[str, object]:
        return {
            "item_id": self.item_id,
            "watch_id": self.watch_id,
            "job_id": self.job_id,
            "output_drive_file_id": self.output_drive_file_id,
            "caption_drive_file_id": self.caption_drive_file_id,
            "manifest_drive_file_id": self.manifest_drive_file_id,
            "output_sha256": self.output_sha256,
            "web_view_link": self.web_view_link,
        }


def _validate_watch_settings(
    *,
    template: str,
    voice: str | None,
    clips_count: int,
    plan_name: str,
    name: str,
) -> str:
    clean_name = (name or "").strip()
    if not clean_name or len(clean_name) > 120:
        raise DriveAutomationError("watch name must be 1..120 non-whitespace characters")
    if template not in templates.TEMPLATES:
        raise DriveAutomationError(f"unknown template {template!r}")
    if voice is not None and voices.parse_voice_id(voice) is None:
        raise DriveAutomationError(f"invalid voice id {voice!r}")
    if isinstance(clips_count, bool) or not isinstance(clips_count, int) or not 1 <= clips_count <= 10:
        raise DriveAutomationError("clips_count must be an integer in 1..10")
    if plan_name not in quotas.PLANS:
        raise DriveAutomationError(f"unknown quota plan {plan_name!r}")
    return clean_name


def _validate_contained_artifact_path(
    artifact_path: Path,
    *,
    allowed_root: Path,
    expected_suffix: str,
) -> Path:
    """Reject ``..`` traversal, symlinks, outside-root escapes, and empty files."""
    if ".." in artifact_path.parts:
        raise DriveAutomationError("path traversal ('..') is forbidden in artifact path")
    if artifact_path.is_symlink():
        raise DriveAutomationError("symlink artifact paths are forbidden")

    resolved_root = allowed_root.resolve()
    resolved_file = artifact_path.resolve()
    if not resolved_file.is_relative_to(resolved_root):
        raise DriveAutomationError("artifact path escapes allowed_output_root")

    rel = resolved_file.relative_to(resolved_root)
    cur = resolved_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise DriveAutomationError("symlink component inside allowed_output_root is forbidden")

    if resolved_file.suffix.lower() != expected_suffix.lower():
        raise DriveAutomationError(f"expected {expected_suffix} artifact file")
    if not resolved_file.is_file() or resolved_file.stat().st_size <= 0:
        raise DriveAutomationError("artifact file does not exist or is empty")
    return resolved_file


_UNSET_VOICE: Final[object] = object()


def _tenant_aad_uuid(tenant_id: str) -> uuid.UUID:
    """Map a tenant identifier to a deterministic UUID for AES-256-GCM AAD binding."""
    try:
        return uuid.UUID(tenant_id)
    except ValueError:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"video-studio:gdrive:{tenant_id}")


class DriveFolderAutomationStore:
    """Durable SQLite WAL store for Google Drive connections, folder watches, and sync items."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        staging_root: Path | None = None,
        signing_secret: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.staging_root = (
            Path(staging_root).resolve()
            if staging_root is not None
            else (self.db_path.resolve().parent / "drive_staging")
        )
        self.staging_root.mkdir(parents=True, exist_ok=True)
        self._signing_secret = (signing_secret or "").strip() or None
        self._init_schema()

    def _seal_token(self, tenant_id: str, plaintext: str | None) -> str | None:
        if plaintext is None:
            return None
        if not self._signing_secret:
            return plaintext
        try:
            return tenant_secrets.seal(self._signing_secret, _tenant_aad_uuid(tenant_id), plaintext)
        except tenant_secrets.SecretError as exc:
            raise DriveAutomationError(f"failed to encrypt Drive OAuth token: {exc}") from exc

    def _open_token(self, tenant_id: str, stored: str | None) -> str | None:
        if stored is None:
            return None
        if stored.startswith(tenant_secrets.PREFIX):
            if not self._signing_secret:
                raise DriveAutomationError("signing secret is required to decrypt stored Drive OAuth token")
            try:
                return tenant_secrets.open_(self._signing_secret, _tenant_aad_uuid(tenant_id), stored)
            except tenant_secrets.SecretError as exc:
                raise DriveAutomationError("stored Drive OAuth token could not be decrypted") from exc
        return stored

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS drive_connections (
                    connection_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    account_email TEXT,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT,
                    granted_scopes_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drive_conn_tenant
                    ON drive_connections(tenant_id);

                CREATE TABLE IF NOT EXISTS drive_folder_watches (
                    watch_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    connection_id TEXT NOT NULL
                        REFERENCES drive_connections(connection_id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    input_folder_id TEXT NOT NULL,
                    output_folder_id TEXT NOT NULL,
                    template TEXT NOT NULL,
                    voice TEXT,
                    clips_count INTEGER NOT NULL,
                    plan_name TEXT NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0,
                    last_polled_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drive_watches_tenant
                    ON drive_folder_watches(tenant_id);

                CREATE TABLE IF NOT EXISTS drive_sync_items (
                    item_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    watch_id TEXT NOT NULL
                        REFERENCES drive_folder_watches(watch_id) ON DELETE CASCADE,
                    drive_file_id TEXT NOT NULL,
                    drive_file_name TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    content_fingerprint TEXT NOT NULL,
                    source_size_bytes INTEGER,
                    source_md5 TEXT,
                    source_sha256 TEXT,
                    staged_path TEXT,
                    state TEXT NOT NULL,
                    job_id TEXT,
                    output_drive_file_id TEXT,
                    caption_drive_file_id TEXT,
                    manifest_drive_file_id TEXT,
                    output_sha256 TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(tenant_id, watch_id, drive_file_id, content_fingerprint)
                );
                CREATE INDEX IF NOT EXISTS idx_drive_items_tenant_watch
                    ON drive_sync_items(tenant_id, watch_id);
                """
            )

    @staticmethod
    def _row_to_connection(row: sqlite3.Row) -> DriveConnectionRecord:
        scopes = tuple(json.loads(str(row["granted_scopes_json"])))
        return DriveConnectionRecord(
            connection_id=str(row["connection_id"]),
            tenant_id=str(row["tenant_id"]),
            account_email=str(row["account_email"]) if row["account_email"] else None,
            granted_scopes=scopes,
            has_refresh_token=bool(row["refresh_token"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_watch(row: sqlite3.Row) -> DriveFolderWatch:
        return DriveFolderWatch(
            watch_id=str(row["watch_id"]),
            tenant_id=str(row["tenant_id"]),
            connection_id=str(row["connection_id"]),
            name=str(row["name"]),
            input_folder_id=str(row["input_folder_id"]),
            output_folder_id=str(row["output_folder_id"]),
            template=str(row["template"]),
            voice=str(row["voice"]) if row["voice"] else None,
            clips_count=int(row["clips_count"]),
            plan_name=str(row["plan_name"]),
            paused=bool(row["paused"]),
            last_polled_at=str(row["last_polled_at"]) if row["last_polled_at"] else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> DriveSyncItem:
        return DriveSyncItem(
            item_id=str(row["item_id"]),
            tenant_id=str(row["tenant_id"]),
            watch_id=str(row["watch_id"]),
            drive_file_id=str(row["drive_file_id"]),
            drive_file_name=str(row["drive_file_name"]),
            mime_type=str(row["mime_type"]),
            content_fingerprint=str(row["content_fingerprint"]),
            source_size_bytes=(int(row["source_size_bytes"]) if row["source_size_bytes"] is not None else None),
            source_md5=str(row["source_md5"]) if row["source_md5"] else None,
            source_sha256=str(row["source_sha256"]) if row["source_sha256"] else None,
            staged_path=str(row["staged_path"]) if row["staged_path"] else None,
            state=str(row["state"]),
            job_id=str(row["job_id"]) if row["job_id"] else None,
            output_drive_file_id=(str(row["output_drive_file_id"]) if row["output_drive_file_id"] else None),
            caption_drive_file_id=(str(row["caption_drive_file_id"]) if row["caption_drive_file_id"] else None),
            manifest_drive_file_id=(str(row["manifest_drive_file_id"]) if row["manifest_drive_file_id"] else None),
            output_sha256=str(row["output_sha256"]) if row["output_sha256"] else None,
            error_message=str(row["error_message"]) if row["error_message"] else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def save_connection(
        self,
        *,
        tenant_id: str,
        access_token: str,
        granted_scopes: str | Sequence[str],
        refresh_token: str | None = None,
        account_email: str | None = None,
        connection_id: str | None = None,
    ) -> DriveConnectionRecord:
        """Persist a tenant's Google Drive OAuth connection after verifying ``drive.file`` scope."""
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_tok = (access_token or "").strip()
        if not clean_tok or any(ch.isspace() for ch in clean_tok):
            raise DriveAutomationError("access_token must be non-empty")
        validated_scopes = validate_drive_scopes(granted_scopes)
        clean_refresh = refresh_token.strip() if refresh_token else None
        stored_tok = self._seal_token(clean_tenant, clean_tok)
        assert stored_tok is not None
        stored_refresh = self._seal_token(clean_tenant, clean_refresh)
        now = _utc_now_iso()
        conn_id = connection_id or f"gconn_{uuid.uuid4().hex[:16]}"
        validate_drive_id(conn_id, field_name="connection_id")

        with self._connect() as db:
            existing = db.execute(
                "SELECT tenant_id FROM drive_connections WHERE connection_id = ?",
                (conn_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["tenant_id"]) != clean_tenant:
                    raise DriveAutomationNotFoundError("Drive connection not found")
                db.execute(
                    """
                    UPDATE drive_connections
                    SET account_email = ?, access_token = ?, refresh_token = ?,
                        granted_scopes_json = ?, updated_at = ?
                    WHERE connection_id = ? AND tenant_id = ?
                    """,
                    (
                        account_email,
                        stored_tok,
                        stored_refresh,
                        json.dumps(list(validated_scopes)),
                        now,
                        conn_id,
                        clean_tenant,
                    ),
                )
            else:
                db.execute(
                    """
                    INSERT INTO drive_connections (
                        connection_id, tenant_id, account_email, access_token,
                        refresh_token, granted_scopes_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        conn_id,
                        clean_tenant,
                        account_email,
                        stored_tok,
                        stored_refresh,
                        json.dumps(list(validated_scopes)),
                        now,
                        now,
                    ),
                )
            row = db.execute(
                "SELECT * FROM drive_connections WHERE connection_id = ? AND tenant_id = ?",
                (conn_id, clean_tenant),
            ).fetchone()
            assert row is not None
            return self._row_to_connection(row)

    def list_connections(self, tenant_id: str) -> list[DriveConnectionRecord]:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM drive_connections
                WHERE tenant_id = ?
                ORDER BY created_at ASC, connection_id ASC
                """,
                (clean_tenant,),
            ).fetchall()
            return [self._row_to_connection(r) for r in rows]

    def get_connection(self, tenant_id: str, connection_id: str) -> DriveConnectionRecord:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM drive_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, clean_tenant),
            ).fetchone()
            if row is None:
                raise DriveAutomationNotFoundError("Drive connection not found")
            return self._row_to_connection(row)

    def _get_connection_with_tokens(
        self,
        tenant_id: str,
        connection_id: str,
    ) -> _ConnectionWithTokens:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM drive_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, clean_tenant),
            ).fetchone()
            if row is None:
                raise DriveAutomationNotFoundError("Drive connection not found")
            raw_scopes = json.loads(str(row["granted_scopes_json"]))
            validated_scopes = validate_drive_scopes(raw_scopes)
            plain_access = self._open_token(clean_tenant, str(row["access_token"]))
            assert plain_access is not None
            plain_refresh = self._open_token(clean_tenant, str(row["refresh_token"]) if row["refresh_token"] else None)
            return _ConnectionWithTokens(
                connection_id=str(row["connection_id"]),
                tenant_id=str(row["tenant_id"]),
                access_token=plain_access,
                refresh_token=plain_refresh,
                granted_scopes=validated_scopes,
            )

    def update_connection_tokens(
        self,
        tenant_id: str,
        connection_id: str,
        *,
        access_token: str,
        granted_scopes: str | Sequence[str],
        refresh_token: str | None = None,
    ) -> DriveConnectionRecord:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_tok = (access_token or "").strip()
        if not clean_tok or any(ch.isspace() for ch in clean_tok):
            raise DriveAutomationError("access_token must be non-empty")
        validated_scopes = validate_drive_scopes(granted_scopes)
        stored_tok = self._seal_token(clean_tenant, clean_tok)
        assert stored_tok is not None
        now = _utc_now_iso()
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM drive_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, clean_tenant),
            ).fetchone()
            if row is None:
                raise DriveAutomationNotFoundError("Drive connection not found")
            next_refresh = (
                self._seal_token(clean_tenant, refresh_token.strip()) if refresh_token else row["refresh_token"]
            )
            db.execute(
                """
                UPDATE drive_connections
                SET access_token = ?, refresh_token = ?, granted_scopes_json = ?, updated_at = ?
                WHERE connection_id = ? AND tenant_id = ?
                """,
                (
                    stored_tok,
                    next_refresh,
                    json.dumps(list(validated_scopes)),
                    now,
                    connection_id,
                    clean_tenant,
                ),
            )
            updated = db.execute(
                "SELECT * FROM drive_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, clean_tenant),
            ).fetchone()
            assert updated is not None
            return self._row_to_connection(updated)

    def delete_connection(self, tenant_id: str, connection_id: str) -> None:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            cur = db.execute(
                "DELETE FROM drive_connections WHERE connection_id = ? AND tenant_id = ?",
                (connection_id, clean_tenant),
            )
            if cur.rowcount == 0:
                raise DriveAutomationNotFoundError("Drive connection not found")

    def create_watch(
        self,
        *,
        tenant_id: str,
        connection_id: str,
        input_folder_id: str,
        output_folder_id: str,
        template: str = "bold",
        voice: str | None = None,
        clips_count: int = 3,
        plan_name: str = "free",
        name: str = "Drive Watch",
    ) -> DriveFolderWatch:
        """Create a watched input/output Drive folder pair for ``tenant_id``."""
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_in, clean_out = validate_folder_pair(input_folder_id, output_folder_id)
        clean_name = _validate_watch_settings(
            template=template,
            voice=voice,
            clips_count=clips_count,
            plan_name=plan_name,
            name=name,
        )
        # Enforce tenant ownership + least-privilege scope validity on connection_id.
        self._get_connection_with_tokens(clean_tenant, connection_id)

        watch_id = f"gwatch_{uuid.uuid4().hex[:16]}"
        now = _utc_now_iso()
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO drive_folder_watches (
                    watch_id, tenant_id, connection_id, name,
                    input_folder_id, output_folder_id, template, voice,
                    clips_count, plan_name, paused, last_polled_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)
                """,
                (
                    watch_id,
                    clean_tenant,
                    connection_id,
                    clean_name,
                    clean_in,
                    clean_out,
                    template,
                    voice,
                    clips_count,
                    plan_name,
                    now,
                    now,
                ),
            )
            row = db.execute(
                "SELECT * FROM drive_folder_watches WHERE watch_id = ? AND tenant_id = ?",
                (watch_id, clean_tenant),
            ).fetchone()
            assert row is not None
            return self._row_to_watch(row)

    def list_watches(self, tenant_id: str) -> list[DriveFolderWatch]:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM drive_folder_watches
                WHERE tenant_id = ?
                ORDER BY created_at ASC, watch_id ASC
                """,
                (clean_tenant,),
            ).fetchall()
            return [self._row_to_watch(r) for r in rows]

    def get_watch(self, tenant_id: str, watch_id: str) -> DriveFolderWatch:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM drive_folder_watches WHERE watch_id = ? AND tenant_id = ?",
                (watch_id, clean_tenant),
            ).fetchone()
            if row is None:
                raise DriveAutomationNotFoundError("Drive folder watch not found")
            return self._row_to_watch(row)

    def update_watch(
        self,
        tenant_id: str,
        watch_id: str,
        *,
        name: str | None = None,
        template: str | None = None,
        voice: str | None | object = _UNSET_VOICE,
        clips_count: int | None = None,
        plan_name: str | None = None,
        paused: bool | None = None,
    ) -> DriveFolderWatch:
        existing = self.get_watch(tenant_id, watch_id)
        next_name = existing.name if name is None else name
        next_template = existing.template if template is None else template
        next_voice = existing.voice if voice is _UNSET_VOICE else voice  # type: ignore[assignment]
        next_clips = existing.clips_count if clips_count is None else clips_count
        next_plan = existing.plan_name if plan_name is None else plan_name
        next_paused = existing.paused if paused is None else bool(paused)

        clean_name = _validate_watch_settings(
            template=next_template,
            voice=next_voice,  # type: ignore[arg-type]
            clips_count=next_clips,
            plan_name=next_plan,
            name=next_name,
        )
        now = _utc_now_iso()
        with self._connect() as db:
            db.execute(
                """
                UPDATE drive_folder_watches
                SET name = ?, template = ?, voice = ?, clips_count = ?,
                    plan_name = ?, paused = ?, updated_at = ?
                WHERE watch_id = ? AND tenant_id = ?
                """,
                (
                    clean_name,
                    next_template,
                    next_voice,
                    next_clips,
                    next_plan,
                    1 if next_paused else 0,
                    now,
                    watch_id,
                    existing.tenant_id,
                ),
            )
            row = db.execute(
                "SELECT * FROM drive_folder_watches WHERE watch_id = ? AND tenant_id = ?",
                (watch_id, existing.tenant_id),
            ).fetchone()
            assert row is not None
            return self._row_to_watch(row)

    def set_watch_paused(
        self,
        tenant_id: str,
        watch_id: str,
        *,
        paused: bool,
    ) -> DriveFolderWatch:
        return self.update_watch(tenant_id, watch_id, paused=paused)

    def delete_watch(self, tenant_id: str, watch_id: str) -> None:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            cur = db.execute(
                "DELETE FROM drive_folder_watches WHERE watch_id = ? AND tenant_id = ?",
                (watch_id, clean_tenant),
            )
            if cur.rowcount == 0:
                raise DriveAutomationNotFoundError("Drive folder watch not found")

    def list_sync_items(
        self,
        tenant_id: str,
        *,
        watch_id: str | None = None,
    ) -> list[DriveSyncItem]:
        clean_tenant = _validate_tenant_id(tenant_id)
        if watch_id is not None:
            self.get_watch(clean_tenant, watch_id)
            with self._connect() as db:
                rows = db.execute(
                    """
                    SELECT * FROM drive_sync_items
                    WHERE tenant_id = ? AND watch_id = ?
                    ORDER BY created_at ASC, item_id ASC
                    """,
                    (clean_tenant, watch_id),
                ).fetchall()
                return [self._row_to_item(r) for r in rows]

        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM drive_sync_items
                WHERE tenant_id = ?
                ORDER BY created_at ASC, item_id ASC
                """,
                (clean_tenant,),
            ).fetchall()
            return [self._row_to_item(r) for r in rows]

    def get_sync_item(self, tenant_id: str, item_id: str) -> DriveSyncItem:
        clean_tenant = _validate_tenant_id(tenant_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM drive_sync_items WHERE item_id = ? AND tenant_id = ?",
                (item_id, clean_tenant),
            ).fetchone()
            if row is None:
                raise DriveAutomationNotFoundError("Drive sync item not found")
            return self._row_to_item(row)

    def run_folder_watch_cycle(
        self,
        *,
        tenant_id: str,
        watch_id: str,
        client: GoogleDriveFileClient,
        job_creator: Callable[[DriveJobCreationRequest], str],
        raise_on_item_error: bool = False,
    ) -> DriveWatchCycleSummary:
        """Poll ``input_folder_id``, stage new/updated videos, and create render jobs idempotently."""
        watch = self.get_watch(tenant_id, watch_id)
        conn = self._get_connection_with_tokens(watch.tenant_id, watch.connection_id)

        if watch.paused:
            return DriveWatchCycleSummary(
                watch_id=watch.watch_id,
                skipped_paused=True,
                discovered_count=0,
                downloaded_count=0,
                jobs_created_count=0,
                duplicates_skipped=0,
                failed_count=0,
                created_job_ids=(),
            )

        remote_videos = client.list_folder_videos(
            access_token=conn.access_token,
            input_folder_id=watch.input_folder_id,
            granted_scopes=conn.granted_scopes,
        )

        now = _utc_now_iso()
        with self._connect() as db:
            db.execute(
                "UPDATE drive_folder_watches SET last_polled_at = ?, updated_at = ? WHERE watch_id = ?",
                (now, now, watch.watch_id),
            )

        discovered_count = 0
        downloaded_count = 0
        jobs_created_count = 0
        duplicates_skipped = 0
        failed_count = 0
        created_job_ids: list[str] = []

        for remote in remote_videos:
            fingerprint = remote.content_fingerprint
            with self._connect() as db:
                existing = db.execute(
                    """
                    SELECT * FROM drive_sync_items
                    WHERE tenant_id = ? AND watch_id = ?
                      AND drive_file_id = ? AND content_fingerprint = ?
                    """,
                    (watch.tenant_id, watch.watch_id, remote.file_id, fingerprint),
                ).fetchone()

            if existing is not None and str(existing["state"]) in {"job_created", "completed"}:
                duplicates_skipped += 1
                continue

            discovered_count += 1
            item_id = str(existing["item_id"]) if existing is not None else f"gitem_{uuid.uuid4().hex[:16]}"
            step_now = _utc_now_iso()

            with self._connect() as db:
                if existing is None:
                    db.execute(
                        """
                        INSERT INTO drive_sync_items (
                            item_id, tenant_id, watch_id, drive_file_id, drive_file_name,
                            mime_type, content_fingerprint, source_size_bytes, source_md5,
                            state, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?)
                        """,
                        (
                            item_id,
                            watch.tenant_id,
                            watch.watch_id,
                            remote.file_id,
                            remote.name,
                            remote.mime_type,
                            fingerprint,
                            remote.size_bytes,
                            remote.md5_checksum,
                            step_now,
                            step_now,
                        ),
                    )
                else:
                    db.execute(
                        """
                        UPDATE drive_sync_items
                        SET state = 'discovered', error_message = NULL, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (step_now, item_id),
                    )

            safe_name = sanitize_drive_filename(remote.name, fallback=f"{remote.file_id}.mp4")
            dest_dir = (self.staging_root / watch.tenant_id / watch.watch_id).resolve()
            if not dest_dir.is_relative_to(self.staging_root):
                raise DriveAutomationError("staging directory escaped staging_root")
            dest_path = dest_dir / f"{item_id}_{safe_name}"

            try:
                dl = client.download_video_to_path(
                    access_token=conn.access_token,
                    file_meta=remote,
                    dest_path=dest_path,
                    plan_name=watch.plan_name,
                    granted_scopes=conn.granted_scopes,
                )
                downloaded_count += 1

                # Secondary SHA-256 content dedup in case Drive omitted md5Checksum.
                with self._connect() as db:
                    sha_dup = db.execute(
                        """
                        SELECT item_id FROM drive_sync_items
                        WHERE tenant_id = ? AND watch_id = ? AND drive_file_id = ?
                          AND source_sha256 = ? AND state IN ('job_created', 'completed')
                          AND item_id != ?
                        """,
                        (
                            watch.tenant_id,
                            watch.watch_id,
                            remote.file_id,
                            dl.content_sha256,
                            item_id,
                        ),
                    ).fetchone()
                    if sha_dup is not None:
                        db.execute("DELETE FROM drive_sync_items WHERE item_id = ?", (item_id,))
                        dest_path.unlink(missing_ok=True)
                        duplicates_skipped += 1
                        continue

                    dl_now = _utc_now_iso()
                    db.execute(
                        """
                        UPDATE drive_sync_items
                        SET source_size_bytes = ?, source_md5 = ?, source_sha256 = ?,
                            staged_path = ?, state = 'downloaded', updated_at = ?
                        WHERE item_id = ?
                        """,
                        (
                            dl.bytes_written,
                            dl.md5_checksum,
                            dl.content_sha256,
                            str(dl.dest_path),
                            dl_now,
                            item_id,
                        ),
                    )

                job_req = DriveJobCreationRequest(
                    tenant_id=watch.tenant_id,
                    watch_id=watch.watch_id,
                    item_id=item_id,
                    drive_file_id=remote.file_id,
                    drive_file_name=remote.name,
                    staged_path=dl.dest_path,
                    source_sha256=dl.content_sha256,
                    template=watch.template,
                    voice=watch.voice,
                    clips_count=watch.clips_count,
                    plan_name=watch.plan_name,
                )
                job_id = str(job_creator(job_req) or "").strip()
                if not job_id:
                    raise DriveAutomationError("job_creator returned an empty job_id")

                job_now = _utc_now_iso()
                with self._connect() as db:
                    db.execute(
                        """
                        UPDATE drive_sync_items
                        SET job_id = ?, state = 'job_created', error_message = NULL, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (job_id, job_now, item_id),
                    )
                jobs_created_count += 1
                created_job_ids.append(job_id)
            except Exception as exc:
                safe_err = scrub_drive_secrets(str(exc))
                err_now = _utc_now_iso()
                with self._connect() as db:
                    db.execute(
                        """
                        UPDATE drive_sync_items
                        SET state = 'failed', error_message = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (safe_err, err_now, item_id),
                    )
                failed_count += 1
                if raise_on_item_error:
                    raise

        return DriveWatchCycleSummary(
            watch_id=watch.watch_id,
            skipped_paused=False,
            discovered_count=discovered_count,
            downloaded_count=downloaded_count,
            jobs_created_count=jobs_created_count,
            duplicates_skipped=duplicates_skipped,
            failed_count=failed_count,
            created_job_ids=tuple(created_job_ids),
        )

    def write_completed_job_to_drive(
        self,
        *,
        tenant_id: str,
        item_id: str,
        client: GoogleDriveFileClient,
        output_mp4_path: Path,
        allowed_output_root: Path,
        captions_srt_path: Path | None = None,
        include_manifest_json: bool = False,
    ) -> DriveWritebackResult:
        """Upload a completed render (.mp4 + optional .srt / .json) into ``output_folder_id``."""
        item = self.get_sync_item(tenant_id, item_id)
        watch = self.get_watch(item.tenant_id, item.watch_id)
        conn = self._get_connection_with_tokens(item.tenant_id, watch.connection_id)

        if not item.job_id:
            raise DriveAutomationError("cannot write back sync item without an associated job_id")

        verified_mp4 = _validate_contained_artifact_path(
            output_mp4_path,
            allowed_root=allowed_output_root,
            expected_suffix=".mp4",
        )
        verified_srt = (
            _validate_contained_artifact_path(
                captions_srt_path,
                allowed_root=allowed_output_root,
                expected_suffix=".srt",
            )
            if captions_srt_path is not None
            else None
        )

        base_stem = sanitize_drive_filename(item.drive_file_name, fallback="clip.mp4").rsplit(".", 1)[0]
        mp4_remote_name = f"{base_stem}_{item.job_id}.mp4"

        uploaded_mp4 = client.upload_multipart_file(
            access_token=conn.access_token,
            output_folder_id=watch.output_folder_id,
            local_path=verified_mp4,
            remote_filename=mp4_remote_name,
            mime_type="video/mp4",
            job_id=item.job_id,
            watch_id=watch.watch_id,
            source_drive_file_id=item.drive_file_id,
            granted_scopes=conn.granted_scopes,
        )

        caption_drive_id: str | None = None
        if verified_srt is not None:
            srt_remote_name = f"{base_stem}_{item.job_id}.srt"
            uploaded_srt = client.upload_multipart_file(
                access_token=conn.access_token,
                output_folder_id=watch.output_folder_id,
                local_path=verified_srt,
                remote_filename=srt_remote_name,
                mime_type="application/x-subrip",
                job_id=item.job_id,
                watch_id=watch.watch_id,
                source_drive_file_id=item.drive_file_id,
                granted_scopes=conn.granted_scopes,
                extra_app_properties={"artifact_kind": "captions_srt"},
            )
            caption_drive_id = uploaded_srt.drive_file_id

        manifest_drive_id: str | None = None
        if include_manifest_json:
            manifest_payload = {
                "job_id": item.job_id,
                "watch_id": watch.watch_id,
                "source_drive_file_id": item.drive_file_id,
                "source_sha256": item.source_sha256,
                "output_drive_file_id": uploaded_mp4.drive_file_id,
                "output_sha256": uploaded_mp4.sha256,
                "caption_drive_file_id": caption_drive_id,
                "template": watch.template,
                "voice": watch.voice,
            }
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                encoding="utf-8",
                delete=False,
            ) as tmp_manifest:
                json.dump(manifest_payload, tmp_manifest, indent=2, sort_keys=True)
                tmp_manifest_path = Path(tmp_manifest.name)
            try:
                uploaded_manifest = client.upload_multipart_file(
                    access_token=conn.access_token,
                    output_folder_id=watch.output_folder_id,
                    local_path=tmp_manifest_path,
                    remote_filename=f"{base_stem}_{item.job_id}_manifest.json",
                    mime_type="application/json",
                    job_id=item.job_id,
                    watch_id=watch.watch_id,
                    source_drive_file_id=item.drive_file_id,
                    granted_scopes=conn.granted_scopes,
                    extra_app_properties={"artifact_kind": "manifest_json"},
                )
                manifest_drive_id = uploaded_manifest.drive_file_id
            finally:
                tmp_manifest_path.unlink(missing_ok=True)

        done_now = _utc_now_iso()
        with self._connect() as db:
            db.execute(
                """
                UPDATE drive_sync_items
                SET state = 'completed',
                    output_drive_file_id = ?,
                    caption_drive_file_id = ?,
                    manifest_drive_file_id = ?,
                    output_sha256 = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE item_id = ? AND tenant_id = ?
                """,
                (
                    uploaded_mp4.drive_file_id,
                    caption_drive_id,
                    manifest_drive_id,
                    uploaded_mp4.sha256,
                    done_now,
                    item.item_id,
                    item.tenant_id,
                ),
            )

        return DriveWritebackResult(
            item_id=item.item_id,
            watch_id=watch.watch_id,
            job_id=item.job_id,
            output_drive_file_id=uploaded_mp4.drive_file_id,
            caption_drive_file_id=caption_drive_id,
            manifest_drive_file_id=manifest_drive_id,
            output_sha256=uploaded_mp4.sha256,
            web_view_link=uploaded_mp4.web_view_link,
        )


def run_folder_watch_cycle(
    store: DriveFolderAutomationStore,
    *,
    tenant_id: str,
    watch_id: str,
    client: GoogleDriveFileClient,
    job_creator: Callable[[DriveJobCreationRequest], str],
    raise_on_item_error: bool = False,
) -> DriveWatchCycleSummary:
    """Module-level helper delegating to ``DriveFolderAutomationStore.run_folder_watch_cycle``."""
    return store.run_folder_watch_cycle(
        tenant_id=tenant_id,
        watch_id=watch_id,
        client=client,
        job_creator=job_creator,
        raise_on_item_error=raise_on_item_error,
    )


def write_completed_job_to_drive(
    store: DriveFolderAutomationStore,
    *,
    tenant_id: str,
    item_id: str,
    client: GoogleDriveFileClient,
    output_mp4_path: Path,
    allowed_output_root: Path,
    captions_srt_path: Path | None = None,
    include_manifest_json: bool = False,
) -> DriveWritebackResult:
    """Module-level helper delegating to ``store.write_completed_job_to_drive``."""
    return store.write_completed_job_to_drive(
        tenant_id=tenant_id,
        item_id=item_id,
        client=client,
        output_mp4_path=output_mp4_path,
        allowed_output_root=allowed_output_root,
        captions_srt_path=captions_srt_path,
        include_manifest_json=include_manifest_json,
    )


__all__ = [
    "ALLOWED_DRIVE_SCOPE",
    "ALLOWED_DRIVE_VIDEO_MIMES",
    "ALLOWED_GOOGLE_API_HOSTS",
    "ALLOWED_IDENTITY_SCOPES",
    "FORBIDDEN_BROAD_DRIVE_SCOPES",
    "GOOGLE_OAUTH_AUTHORIZE_URL",
    "STUDIO_GENERATED_APP_PROPERTY",
    "SYNC_ITEM_STATES",
    "DownloadedDriveVideo",
    "DriveApiError",
    "DriveAutomationError",
    "DriveAutomationNotFoundError",
    "DriveConnectionRecord",
    "DriveFolderAutomationStore",
    "DriveFolderWatch",
    "DriveJobCreationRequest",
    "DriveQuotaExceededError",
    "DriveRemoteVideo",
    "DriveScopeError",
    "DriveSyncItem",
    "DriveUploadedFile",
    "DriveWatchCycleSummary",
    "DriveWritebackResult",
    "GoogleDriveFileClient",
    "build_drive_oauth_authorize_url",
    "run_folder_watch_cycle",
    "sanitize_drive_filename",
    "scrub_drive_secrets",
    "validate_drive_id",
    "validate_drive_scopes",
    "validate_folder_pair",
    "write_completed_job_to_drive",
]
