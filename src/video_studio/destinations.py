"""Tenant-owned encrypted external delivery destinations and retryable receipts.

Supports pushing finished render outputs directly to tenant-owned storage and video hosts:
  - ``s3``: AWS S3 or S3-compatible bucket (boto3 s3v4)
  - ``r2``: Cloudflare R2 bucket (S3-compatible API)
  - ``gcs``: Google Cloud Storage (REST JSON media upload via bearer_token, or S3-compatible HMAC)
  - ``azure_blob``: Azure Blob Storage (REST Put Blob via sas_token or SharedKey HMAC-SHA256)
  - ``mux``: Mux Video Direct Upload API (HTTP Basic auth)
  - ``vimeo``: Vimeo Upload API (Bearer token)
  - ``http_push``: Signed HTTPS POST/PUT push (HMAC-SHA256 ``X-VS-Signature``)

Security invariants:
  1. All credentials are encrypted at rest with ``tenant_secrets.seal`` (AES-256-GCM bound to tenant_id).
  2. Secrets are never logged, never stored in ``config``, and never echoed in API responses or errors.
  3. Every outbound URL and redirect hop is validated through ``netguard.py`` (HTTPS only, public IPs only,
     connected to the verified IP to prevent DNS rebinding).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import formatdate
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import boto3
import httpx
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import DestinationDelivery, TenantDestination, session_scope, utcnow
from video_studio.ingest import clean_filename
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.storage import DOWNLOADABLE, job_dir
from video_studio.tenant_secrets import SecretError, open_, seal

log = logging.getLogger(__name__)

DESTINATION_KINDS = frozenset({"s3", "r2", "gcs", "azure_blob", "mux", "vimeo", "http_push"})
BACKOFF_S = (15, 60, 300, 1800, 7200)
MAX_ATTEMPTS = len(BACKOFF_S) + 1
MAX_REDIRECTS = 3
DELIVERY_TIMEOUT_S = 30.0
LEASE_S = 600
BATCH = 10

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$")
_ACCOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_AZURE_ACCOUNT_RE = re.compile(r"^[a-z0-9]{3,24}$")
_AZURE_CONTAINER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])?$")
_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")

_FORBIDDEN_CONFIG_KEYS = frozenset(
    {
        "access_key_id",
        "secret_access_key",
        "session_token",
        "bearer_token",
        "sas_token",
        "account_key",
        "token_id",
        "token_secret",
        "access_token",
        "signing_secret",
        "password",
        "secret",
        "api_key",
        "authorization",
    }
)

_S3_RETRYABLE_CODES = frozenset(
    {
        "500",
        "502",
        "503",
        "504",
        "InternalError",
        "ServiceUnavailable",
        "SlowDown",
        "RequestTimeout",
        "Throttling",
        "ThrottlingException",
    }
)

# Test hooks (None in production).
_http_transport: httpx.BaseTransport | None = None
_s3_client_factory: Callable[..., Any] | None = None


class DestinationError(ValueError):
    """Validation or configuration error for a tenant destination (maps to HTTP 422)."""


class DestinationSSRFError(DestinationError):
    """Raised when a destination URL or redirect violates SSRF rules (HTTP 422, non-retryable)."""


@dataclass(frozen=True)
class DeliveryAttemptResult:
    ok: bool
    retryable: bool
    status_code: int | None = None
    error: str | None = None
    remote_key: str | None = None
    remote_url: str | None = None
    receipt: dict[str, Any] | None = None


def validate_public_https_url(url: str, *, check_dns: bool = True) -> tuple[str, int, str | None]:
    """Validate `url` is HTTPS without embedded credentials and resolves exclusively to public IPs."""
    if not isinstance(url, str) or not url.strip():
        raise DestinationSSRFError("destination URL is required")
    if len(url) > 2048:
        raise DestinationSSRFError("destination URL exceeds 2048 characters")
    try:
        host, port = netguard.https_destination(url)
    except ProviderError as exc:
        raise DestinationSSRFError(str(exc)) from exc
    if not check_dns:
        return host, port, None
    try:
        ips = netguard.public_addresses(host, port)
    except ProviderError as exc:
        raise DestinationSSRFError(str(exc)) from exc
    return host, port, ips[0]


def _check_no_secrets_in_config(config: dict[str, Any]) -> None:
    for key in config:
        if key.lower() in _FORBIDDEN_CONFIG_KEYS:
            raise DestinationError(f"move sensitive field {key!r} from config into credentials")


def _clean_prefix(prefix: str | None) -> str:
    if not prefix:
        return ""
    cleaned = prefix.strip().strip("/")
    if ".." in cleaned.split("/") or "\x00" in cleaned:
        raise DestinationError("prefix must not contain path traversal segments")
    return cleaned


def validate_destination_spec(
    kind: str,
    config: dict[str, Any],
    credentials: dict[str, Any],
    *,
    check_dns: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate and normalize destination `config` and `credentials` without leaking secret values."""
    if kind not in DESTINATION_KINDS:
        raise DestinationError(
            f"unsupported destination kind {kind!r}; choose from {', '.join(sorted(DESTINATION_KINDS))}"
        )
    if not isinstance(config, dict):
        raise DestinationError("config must be a JSON object")
    if not isinstance(credentials, dict):
        raise DestinationError("credentials must be a JSON object")
    _check_no_secrets_in_config(config)

    clean_creds: dict[str, str] = {}
    for k, v in credentials.items():
        if not isinstance(k, str) or not k.strip():
            raise DestinationError("credential keys must be non-empty strings")
        if v is None:
            continue
        if not isinstance(v, str) or not v.strip():
            raise DestinationError(f"credential {k!r} must be a non-empty string")
        clean_creds[k] = v.strip()

    clean_cfg: dict[str, Any] = {}

    if kind == "s3":
        bucket = str(config.get("bucket") or "").strip()
        if not _BUCKET_RE.fullmatch(bucket):
            raise DestinationError("s3 config requires a valid bucket name")
        region = str(config.get("region") or "us-east-1").strip()
        if not _REGION_RE.fullmatch(region):
            raise DestinationError("s3 region is invalid")
        prefix = _clean_prefix(config.get("prefix"))
        endpoint_url = config.get("endpoint_url")
        if endpoint_url is not None and str(endpoint_url).strip():
            endpoint_str = str(endpoint_url).strip().rstrip("/")
            validate_public_https_url(endpoint_str, check_dns=check_dns)
            clean_cfg["endpoint_url"] = endpoint_str
        clean_cfg.update({"bucket": bucket, "region": region, "prefix": prefix})
        if not clean_creds.get("access_key_id") or not clean_creds.get("secret_access_key"):
            raise DestinationError("s3 credentials require access_key_id and secret_access_key")

    elif kind == "r2":
        account_id = str(config.get("account_id") or "").strip().lower()
        if not _ACCOUNT_RE.fullmatch(account_id):
            raise DestinationError("r2 config requires a valid Cloudflare account_id")
        bucket = str(config.get("bucket") or "").strip()
        if not _BUCKET_RE.fullmatch(bucket):
            raise DestinationError("r2 config requires a valid bucket name")
        prefix = _clean_prefix(config.get("prefix"))
        endpoint_str = (
            str(config.get("endpoint_url") or f"https://{account_id}.r2.cloudflarestorage.com").strip().rstrip("/")
        )
        validate_public_https_url(endpoint_str, check_dns=check_dns)
        clean_cfg.update({"account_id": account_id, "bucket": bucket, "prefix": prefix, "endpoint_url": endpoint_str})
        if not clean_creds.get("access_key_id") or not clean_creds.get("secret_access_key"):
            raise DestinationError("r2 credentials require access_key_id and secret_access_key")

    elif kind == "gcs":
        bucket = str(config.get("bucket") or "").strip()
        if not _BUCKET_RE.fullmatch(bucket):
            raise DestinationError("gcs config requires a valid bucket name")
        prefix = _clean_prefix(config.get("prefix"))
        endpoint_str = str(config.get("endpoint_url") or "https://storage.googleapis.com").strip().rstrip("/")
        validate_public_https_url(endpoint_str, check_dns=check_dns)
        clean_cfg.update({"bucket": bucket, "prefix": prefix, "endpoint_url": endpoint_str})
        has_bearer = bool(clean_creds.get("bearer_token"))
        has_hmac = bool(clean_creds.get("access_key_id") and clean_creds.get("secret_access_key"))
        if not has_bearer and not has_hmac:
            raise DestinationError("gcs credentials require bearer_token or (access_key_id + secret_access_key)")

    elif kind == "azure_blob":
        account_name = str(config.get("account_name") or "").strip().lower()
        if not _AZURE_ACCOUNT_RE.fullmatch(account_name):
            raise DestinationError("azure_blob config requires a valid account_name (3-24 lowercase alphanumeric)")
        container = str(config.get("container") or "").strip().lower()
        if not _AZURE_CONTAINER_RE.fullmatch(container):
            raise DestinationError("azure_blob config requires a valid container name")
        prefix = _clean_prefix(config.get("prefix"))
        endpoint_str = (
            str(config.get("endpoint_url") or f"https://{account_name}.blob.core.windows.net").strip().rstrip("/")
        )
        validate_public_https_url(endpoint_str, check_dns=check_dns)
        clean_cfg.update(
            {"account_name": account_name, "container": container, "prefix": prefix, "endpoint_url": endpoint_str}
        )
        if not clean_creds.get("sas_token") and not clean_creds.get("account_key"):
            raise DestinationError("azure_blob credentials require sas_token or account_key")

    elif kind == "mux":
        policy = str(config.get("playback_policy") or "public").strip()
        if policy not in ("public", "signed"):
            raise DestinationError("mux playback_policy must be 'public' or 'signed'")
        endpoint_str = str(config.get("endpoint_url") or "https://api.mux.com").strip().rstrip("/")
        validate_public_https_url(endpoint_str, check_dns=check_dns)
        clean_cfg.update({"playback_policy": policy, "endpoint_url": endpoint_str})
        if not clean_creds.get("token_id") or not clean_creds.get("token_secret"):
            raise DestinationError("mux credentials require token_id and token_secret")

    elif kind == "vimeo":
        privacy = str(config.get("privacy") or "unlisted").strip()
        if privacy not in ("anybody", "nobody", "unlisted", "disable"):
            raise DestinationError("vimeo privacy must be one of anybody, nobody, unlisted, disable")
        endpoint_str = str(config.get("endpoint_url") or "https://api.vimeo.com").strip().rstrip("/")
        validate_public_https_url(endpoint_str, check_dns=check_dns)
        clean_cfg.update({"privacy": privacy, "endpoint_url": endpoint_str})
        if not clean_creds.get("access_token"):
            raise DestinationError("vimeo credentials require access_token")

    elif kind == "http_push":
        url = str(config.get("url") or "").strip()
        validate_public_https_url(url, check_dns=check_dns)
        method = str(config.get("method") or "POST").strip().upper()
        if method not in ("POST", "PUT"):
            raise DestinationError("http_push method must be POST or PUT")
        raw_headers = config.get("headers") or {}
        if not isinstance(raw_headers, dict):
            raise DestinationError("http_push headers must be an object")
        safe_headers: dict[str, str] = {}
        for hk, hv in raw_headers.items():
            if not isinstance(hk, str) or not isinstance(hv, str):
                raise DestinationError("http_push headers must map strings to strings")
            if hk.lower() in {"authorization", "cookie", "host", "x-vs-signature"}:
                raise DestinationError(f"http_push header {hk!r} is reserved; pass auth tokens in credentials")
            safe_headers[hk] = hv
        clean_cfg.update({"url": url, "method": method, "headers": safe_headers})
        if not clean_creds.get("signing_secret"):
            clean_creds["signing_secret"] = "dstsec_" + secrets.token_urlsafe(32)

    return clean_cfg, clean_creds


def seal_credentials(signing_secret: str, tenant_id: uuid.UUID, creds: dict[str, str]) -> str:
    return seal(signing_secret, tenant_id, json.dumps(creds, sort_keys=True, separators=(",", ":")))


def open_credentials(signing_secret: str, tenant_id: uuid.UUID, sealed: str) -> dict[str, str]:
    raw = open_(signing_secret, tenant_id, sealed)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SecretError("invalid destination credentials payload")
    return {str(k): str(v) for k, v in data.items()}


def credential_key_names(signing_secret: str, tenant_id: uuid.UUID, sealed: str) -> list[str]:
    """Return sorted key names stored in sealed credentials without exposing values."""
    try:
        return sorted(open_credentials(signing_secret, tenant_id, sealed))
    except Exception:
        return []


def sign_http_push(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def build_remote_key(prefix: str, job_id: uuid.UUID, filename: str, explicit_path: str | None = None) -> str:
    if explicit_path:
        cleaned = explicit_path.strip().lstrip("/")
        parts = [seg for seg in cleaned.split("/") if seg]
        if not parts or any(seg in (".", "..") for seg in parts) or "\x00" in cleaned:
            raise DestinationError("invalid destination path")
        rel = "/".join(parts)
    else:
        rel = f"renders/{job_id}/{clean_filename(filename)}"
    return f"{prefix}/{rel}" if prefix else rel


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _send_public_https_request(
    method: str,
    url: str,
    *,
    content: bytes | None = None,
    headers: dict[str, str] | None = None,
    max_redirects: int = MAX_REDIRECTS,
    timeout_s: float = DELIVERY_TIMEOUT_S,
    transport: httpx.BaseTransport | None = None,
) -> tuple[int, dict[str, str], bytes, str]:
    """Execute an HTTPS request pinned to a netguard-checked IP, re-checking every redirect hop."""
    current = url
    active_transport = transport if transport is not None else _http_transport
    base_headers = dict(headers or {})
    for hop in range(max_redirects + 1):
        host, port, ip = validate_public_https_url(current, check_dns=True)
        assert ip is not None
        parts = urlsplit(current)
        netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
        target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
        req_headers = {**base_headers, "Host": parts.netloc}
        request = httpx.Request(
            method,
            target,
            content=content,
            headers=req_headers,
            extensions={"sni_hostname": host, "timeout": httpx.Timeout(timeout_s).as_dict()},
        )
        own = active_transport is None
        tr = httpx.HTTPTransport(trust_env=False) if own else active_transport
        assert tr is not None
        try:
            with closing(tr.handle_request(request)) as resp:
                status_code = resp.status_code
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                if status_code in (301, 302, 303, 307, 308):
                    location = resp_headers.get("location")
                    if not location:
                        return status_code, resp_headers, b"", current
                    if hop >= max_redirects:
                        raise DestinationSSRFError("destination exceeded maximum redirect hops")
                    current = urljoin(current, location)
                    # Re-check every redirect hop immediately before sending anything.
                    validate_public_https_url(current, check_dns=True)
                    # Strip sensitive headers if host changed across redirect.
                    if urlsplit(current).hostname != host:
                        base_headers.pop("Authorization", None)
                    continue
                body = b""
                for chunk in resp.iter_bytes(65536):
                    body += chunk
                    if len(body) >= 256 * 1024:
                        break
                return status_code, resp_headers, body, current
        finally:
            if own:
                tr.close()
    raise DestinationSSRFError("destination exceeded maximum redirect hops")


def _deliver_s3_compatible(
    *,
    bucket: str,
    region: str,
    endpoint_url: str | None,
    remote_key: str,
    file_path: Path,
    content_type: str,
    creds: dict[str, str],
    job_id: uuid.UUID,
    sha256_hex: str,
    path_style: bool = False,
) -> DeliveryAttemptResult:
    if endpoint_url:
        validate_public_https_url(endpoint_url, check_dns=True)

    if _s3_client_factory is not None:
        client = _s3_client_factory(
            bucket=bucket,
            region=region,
            endpoint_url=endpoint_url,
            access_key_id=creds["access_key_id"],
            secret_access_key=creds["secret_access_key"],
            session_token=creds.get("session_token"),
        )
    else:
        cfg = (
            BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"})
            if (endpoint_url or path_style)
            else BotoConfig(signature_version="s3v4")
        )
        client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id=creds["access_key_id"],
            aws_secret_access_key=creds["secret_access_key"],
            aws_session_token=creds.get("session_token"),
            config=cfg,
        )

    size_bytes = file_path.stat().st_size
    try:
        with file_path.open("rb") as fh:
            resp = client.put_object(
                Bucket=bucket,
                Key=remote_key,
                Body=fh,
                ContentType=content_type,
                Metadata={"vs-job-id": str(job_id), "vs-sha256": sha256_hex},
            )
    except ClientError as exc:
        err_info = exc.response.get("Error") or {}
        code_str = str(err_info.get("Code") or "")
        http_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        retryable = code_str in _S3_RETRYABLE_CODES or (
            isinstance(http_code, int) and (http_code >= 500 or http_code == 429)
        )
        return DeliveryAttemptResult(
            ok=False,
            retryable=retryable,
            status_code=http_code if isinstance(http_code, int) else None,
            error=f"s3 error: {code_str or 'client_error'}",
            remote_key=remote_key,
        )
    except BotoCoreError as exc:
        return DeliveryAttemptResult(
            ok=False,
            retryable=True,
            error=f"s3 transport error: {type(exc).__name__}",
            remote_key=remote_key,
        )

    etag = str(resp.get("ETag") or "").strip('"')
    if endpoint_url:
        remote_url = f"{endpoint_url.rstrip('/')}/{bucket}/{remote_key}"
    else:
        remote_url = f"https://{bucket}.s3.{region}.amazonaws.com/{remote_key}"
    return DeliveryAttemptResult(
        ok=True,
        retryable=False,
        status_code=200,
        remote_key=remote_key,
        remote_url=remote_url,
        receipt={
            "bucket": bucket,
            "key": remote_key,
            "etag": etag,
            "sha256": sha256_hex,
            "bytes_sent": size_bytes,
        },
    )


def _azure_shared_key_headers(
    account_name: str,
    account_key_b64: str,
    container: str,
    blob_name: str,
    content_length: int,
    content_type: str,
) -> dict[str, str]:
    x_ms_date = formatdate(usegmt=True)
    x_ms_version = "2020-10-02"
    canonical_headers = f"x-ms-blob-type:BlockBlob\nx-ms-date:{x_ms_date}\nx-ms-version:{x_ms_version}\n"
    canonical_resource = f"/{account_name}/{container}/{blob_name}"
    string_to_sign = f"PUT\n\n\n{content_length}\n\n{content_type}\n\n\n\n\n\n\n{canonical_headers}{canonical_resource}"
    key_bytes = base64.b64decode(account_key_b64)
    sig = base64.b64encode(hmac.new(key_bytes, string_to_sign.encode("utf-8"), hashlib.sha256).digest()).decode("ascii")
    return {
        "x-ms-blob-type": "BlockBlob",
        "x-ms-date": x_ms_date,
        "x-ms-version": x_ms_version,
        "Content-Type": content_type,
        "Authorization": f"SharedKey {account_name}:{sig}",
    }


def _classify_http_status(
    code: int, *, remote_key: str | None = None, remote_url: str | None = None
) -> DeliveryAttemptResult | None:
    if 200 <= code < 300:
        return None
    retryable = code in (408, 429) or 500 <= code <= 599
    return DeliveryAttemptResult(
        ok=False,
        retryable=retryable,
        status_code=code,
        error=f"remote answered HTTP {code}",
        remote_key=remote_key,
        remote_url=remote_url,
    )


def push_file_to_destination(
    dest: TenantDestination,
    creds: dict[str, str],
    file_path: Path,
    *,
    delivery_id: uuid.UUID,
    job_id: uuid.UUID,
    filename: str,
    explicit_path: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> DeliveryAttemptResult:
    """Push `file_path` to `dest` once and return a structured `DeliveryAttemptResult`."""
    safe_name = clean_filename(filename)
    content_type = DOWNLOADABLE.get(safe_name) or "application/octet-stream"
    cfg = dest.config or {}

    try:
        if dest.kind == "s3":
            remote_key = build_remote_key(str(cfg.get("prefix") or ""), job_id, safe_name, explicit_path)
            sha256_hex = _sha256_bytes(file_path.read_bytes())
            return _deliver_s3_compatible(
                bucket=cfg["bucket"],
                region=cfg.get("region", "us-east-1"),
                endpoint_url=cfg.get("endpoint_url"),
                remote_key=remote_key,
                file_path=file_path,
                content_type=content_type,
                creds=creds,
                job_id=job_id,
                sha256_hex=sha256_hex,
            )

        if dest.kind == "r2":
            remote_key = build_remote_key(str(cfg.get("prefix") or ""), job_id, safe_name, explicit_path)
            sha256_hex = _sha256_bytes(file_path.read_bytes())
            return _deliver_s3_compatible(
                bucket=cfg["bucket"],
                region="auto",
                endpoint_url=cfg["endpoint_url"],
                remote_key=remote_key,
                file_path=file_path,
                content_type=content_type,
                creds=creds,
                job_id=job_id,
                sha256_hex=sha256_hex,
                path_style=True,
            )

        data = file_path.read_bytes()
        sha256_hex = _sha256_bytes(data)

        if dest.kind == "gcs":
            remote_key = build_remote_key(str(cfg.get("prefix") or ""), job_id, safe_name, explicit_path)
            if creds.get("bearer_token"):
                endpoint = str(cfg.get("endpoint_url") or "https://storage.googleapis.com").rstrip("/")
                url = (
                    f"{endpoint}/upload/storage/v1/b/{quote(cfg['bucket'], safe='')}/o"
                    f"?uploadType=media&name={quote(remote_key, safe='')}"
                )
                code, resp_headers, body, _final = _send_public_https_request(
                    "POST",
                    url,
                    content=data,
                    headers={"Authorization": f"Bearer {creds['bearer_token']}", "Content-Type": content_type},
                    transport=transport,
                )
                err = _classify_http_status(code, remote_key=remote_key)
                if err is not None:
                    return err
                parsed = json.loads(body.decode("utf-8", errors="replace")) if body else {}
                return DeliveryAttemptResult(
                    ok=True,
                    retryable=False,
                    status_code=code,
                    remote_key=remote_key,
                    remote_url=f"https://storage.googleapis.com/{cfg['bucket']}/{remote_key}",
                    receipt={
                        "bucket": cfg["bucket"],
                        "key": remote_key,
                        "generation": parsed.get("generation") if isinstance(parsed, dict) else None,
                        "etag": resp_headers.get("etag"),
                        "sha256": sha256_hex,
                        "bytes_sent": len(data),
                    },
                )
            return _deliver_s3_compatible(
                bucket=cfg["bucket"],
                region="auto",
                endpoint_url=str(cfg.get("endpoint_url") or "https://storage.googleapis.com"),
                remote_key=remote_key,
                file_path=file_path,
                content_type=content_type,
                creds=creds,
                job_id=job_id,
                sha256_hex=sha256_hex,
                path_style=True,
            )

        if dest.kind == "azure_blob":
            remote_key = build_remote_key(str(cfg.get("prefix") or ""), job_id, safe_name, explicit_path)
            endpoint = str(cfg["endpoint_url"]).rstrip("/")
            container = cfg["container"]
            base_url = f"{endpoint}/{quote(container, safe='')}/{quote(remote_key, safe='/')}"
            if creds.get("sas_token"):
                sas = creds["sas_token"].lstrip("?")
                url = f"{base_url}?{sas}"
                headers = {"x-ms-blob-type": "BlockBlob", "Content-Type": content_type}
            else:
                url = base_url
                headers = _azure_shared_key_headers(
                    cfg["account_name"], creds["account_key"], container, remote_key, len(data), content_type
                )
            code, resp_headers, _body, _final = _send_public_https_request(
                "PUT", url, content=data, headers=headers, transport=transport
            )
            err = _classify_http_status(code, remote_key=remote_key, remote_url=base_url)
            if err is not None:
                return err
            return DeliveryAttemptResult(
                ok=True,
                retryable=False,
                status_code=code,
                remote_key=remote_key,
                remote_url=base_url,
                receipt={
                    "container": container,
                    "blob": remote_key,
                    "etag": (resp_headers.get("etag") or "").strip('"'),
                    "request_id": resp_headers.get("x-ms-request-id"),
                    "sha256": sha256_hex,
                    "bytes_sent": len(data),
                },
            )

        if dest.kind == "mux":
            endpoint = str(cfg.get("endpoint_url") or "https://api.mux.com").rstrip("/")
            basic = base64.b64encode(f"{creds['token_id']}:{creds['token_secret']}".encode()).decode("ascii")
            init_payload = json.dumps(
                {"new_asset_settings": {"playback_policy": [cfg.get("playback_policy", "public")]}}
            ).encode()
            code, _h, body, _final = _send_public_https_request(
                "POST",
                f"{endpoint}/video/v1/uploads",
                content=init_payload,
                headers={"Authorization": f"Basic {basic}", "Content-Type": "application/json"},
                transport=transport,
            )
            err = _classify_http_status(code)
            if err is not None:
                return err
            parsed = json.loads(body.decode("utf-8", errors="replace")) if body else {}
            mux_data = parsed.get("data") if isinstance(parsed, dict) else {}
            upload_url = mux_data.get("url") if isinstance(mux_data, dict) else None
            mux_id = mux_data.get("id") if isinstance(mux_data, dict) else None
            if not isinstance(upload_url, str) or not upload_url:
                return DeliveryAttemptResult(
                    ok=False, retryable=False, status_code=code, error="mux response missing upload url"
                )
            put_code, _ph, _pbody, _pfinal = _send_public_https_request(
                "PUT",
                upload_url,
                content=data,
                headers={"Content-Type": content_type},
                transport=transport,
            )
            put_err = _classify_http_status(put_code, remote_key=str(mux_id or ""))
            if put_err is not None:
                return put_err
            return DeliveryAttemptResult(
                ok=True,
                retryable=False,
                status_code=put_code,
                remote_key=str(mux_id or ""),
                remote_url=f"https://dashboard.mux.com/video/uploads/{mux_id}" if mux_id else None,
                receipt={
                    "mux_upload_id": mux_id,
                    "playback_policy": cfg.get("playback_policy", "public"),
                    "sha256": sha256_hex,
                    "bytes_sent": len(data),
                },
            )

        if dest.kind == "vimeo":
            endpoint = str(cfg.get("endpoint_url") or "https://api.vimeo.com").rstrip("/")
            init_payload = json.dumps(
                {
                    "upload": {"approach": "post", "size": len(data)},
                    "name": explicit_path or safe_name,
                    "privacy": {"view": cfg.get("privacy", "unlisted")},
                }
            ).encode()
            code, _h, body, _final = _send_public_https_request(
                "POST",
                f"{endpoint}/me/videos",
                content=init_payload,
                headers={
                    "Authorization": f"Bearer {creds['access_token']}",
                    "Accept": "application/vnd.vimeo.*+json;version=3.4",
                    "Content-Type": "application/json",
                },
                transport=transport,
            )
            err = _classify_http_status(code)
            if err is not None:
                return err
            parsed = json.loads(body.decode("utf-8", errors="replace")) if body else {}
            vimeo_uri = parsed.get("uri") if isinstance(parsed, dict) else None
            vimeo_link = parsed.get("link") if isinstance(parsed, dict) else None
            upload_obj = parsed.get("upload") if isinstance(parsed, dict) else {}
            upload_link = upload_obj.get("upload_link") if isinstance(upload_obj, dict) else None
            if not isinstance(upload_link, str) or not upload_link:
                return DeliveryAttemptResult(
                    ok=False, retryable=False, status_code=code, error="vimeo response missing upload_link"
                )
            put_code, _ph, _pbody, _pfinal = _send_public_https_request(
                "PUT",
                upload_link,
                content=data,
                headers={"Content-Type": content_type},
                transport=transport,
            )
            put_err = _classify_http_status(put_code, remote_key=str(vimeo_uri or ""))
            if put_err is not None:
                return put_err
            return DeliveryAttemptResult(
                ok=True,
                retryable=False,
                status_code=put_code,
                remote_key=str(vimeo_uri or ""),
                remote_url=str(vimeo_link) if vimeo_link else None,
                receipt={
                    "vimeo_uri": vimeo_uri,
                    "vimeo_link": vimeo_link,
                    "sha256": sha256_hex,
                    "bytes_sent": len(data),
                },
            )

        if dest.kind == "http_push":
            ts = int(time.time())
            sig = sign_http_push(creds["signing_secret"], ts, data)
            headers: dict[str, str] = {
                **(cfg.get("headers") or {}),
                "Content-Type": content_type,
                "User-Agent": "VideoStudio-Destination/1",
                "X-VS-Delivery": str(delivery_id),
                "X-VS-Job-ID": str(job_id),
                "X-VS-Filename": safe_name,
                "X-VS-SHA256": sha256_hex,
                "X-VS-Signature": sig,
            }
            if explicit_path:
                headers["X-VS-Target-Path"] = explicit_path
            if creds.get("bearer_token"):
                headers["Authorization"] = f"Bearer {creds['bearer_token']}"
            code, resp_headers, _body, final_url = _send_public_https_request(
                cfg.get("method", "POST"),
                cfg["url"],
                content=data,
                headers=headers,
                transport=transport,
            )
            err = _classify_http_status(code, remote_key=explicit_path or safe_name, remote_url=final_url)
            if err is not None:
                return err
            return DeliveryAttemptResult(
                ok=True,
                retryable=False,
                status_code=code,
                remote_key=explicit_path or safe_name,
                remote_url=final_url,
                receipt={
                    "delivery_id": str(delivery_id),
                    "status_code": code,
                    "etag": (resp_headers.get("etag") or "").strip('"') or None,
                    "sha256": sha256_hex,
                    "bytes_sent": len(data),
                },
            )

        return DeliveryAttemptResult(ok=False, retryable=False, error=f"unsupported destination kind: {dest.kind}")
    except DestinationSSRFError as exc:
        return DeliveryAttemptResult(ok=False, retryable=False, error=f"ssrf rejected: {exc}")
    except httpx.TimeoutException:
        return DeliveryAttemptResult(ok=False, retryable=True, error="delivery timed out")
    except httpx.HTTPError:
        return DeliveryAttemptResult(ok=False, retryable=True, error="delivery connection failed")


def record_delivery_attempt(
    delivery: DestinationDelivery,
    outcome: DeliveryAttemptResult,
    *,
    now: datetime | None = None,
) -> str:
    """Update `delivery` row with attempt outcome and schedule retry backoff when retryable."""
    ts = now or utcnow()
    delivery.attempts = (delivery.attempts or 0) + 1
    delivery.last_status_code = outcome.status_code
    delivery.updated_at = ts
    if outcome.remote_key is not None:
        delivery.remote_key = outcome.remote_key
    if outcome.remote_url is not None:
        delivery.remote_url = outcome.remote_url

    if outcome.ok:
        delivery.status = "delivered"
        delivery.last_error = None
        delivery.receipt = outcome.receipt
        delivery.delivered_at = ts
    elif outcome.retryable and delivery.attempts < MAX_ATTEMPTS:
        delivery.status = "pending"
        delivery.last_error = (outcome.error or "transient delivery failure")[:300]
        delay = BACKOFF_S[min(delivery.attempts - 1, len(BACKOFF_S) - 1)]
        delivery.next_attempt_at = ts + timedelta(seconds=delay)
    else:
        delivery.status = "failed"
        delivery.last_error = (outcome.error or "delivery failed")[:300]
    return delivery.status


def execute_delivery(
    db: Session,
    settings: Settings,
    delivery: DestinationDelivery,
    file_path: Path,
    *,
    explicit_path: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> DestinationDelivery:
    """Decrypt destination credentials, run one delivery attempt, and persist the receipt."""
    dest = db.scalar(
        select(TenantDestination).where(
            TenantDestination.id == delivery.destination_id,
            TenantDestination.tenant_id == delivery.tenant_id,
            TenantDestination.deleted_at.is_(None),
        )
    )
    if dest is None or not dest.enabled:
        record_delivery_attempt(
            delivery,
            DeliveryAttemptResult(ok=False, retryable=False, error="destination disabled or deleted"),
        )
        db.flush()
        return delivery

    try:
        creds = open_credentials(settings.signing_secret, delivery.tenant_id, dest.credentials_sealed)
    except SecretError:
        record_delivery_attempt(
            delivery,
            DeliveryAttemptResult(ok=False, retryable=True, error="destination credentials unavailable"),
        )
        db.flush()
        return delivery

    outcome = push_file_to_destination(
        dest,
        creds,
        file_path,
        delivery_id=delivery.id,
        job_id=delivery.job_id,
        filename=delivery.source_file,
        explicit_path=explicit_path or delivery.remote_key,
        transport=transport,
    )
    record_delivery_attempt(delivery, outcome)
    db.flush()
    return delivery


def deliver_due_destinations(settings: Settings, *, now: datetime | None = None) -> int:
    """Periodic worker sweep: retry every due pending destination delivery."""
    ts = now or utcnow()
    processed = 0
    with session_scope() as db:
        rows = list(
            db.scalars(
                select(DestinationDelivery)
                .where(
                    DestinationDelivery.status == "pending",
                    DestinationDelivery.next_attempt_at <= ts,
                )
                .order_by(DestinationDelivery.next_attempt_at)
                .limit(BATCH)
                .with_for_update(skip_locked=True)
            ).all()
        )
        for delivery in rows:
            if delivery.attempts >= MAX_ATTEMPTS:
                delivery.status = "failed"
                delivery.last_error = delivery.last_error or "max attempts reached"
                continue
            src = job_dir(settings.data_dir, delivery.tenant_id, delivery.job_id) / delivery.source_file
            if not src.is_file():
                record_delivery_attempt(
                    delivery,
                    DeliveryAttemptResult(ok=False, retryable=False, error="render output file no longer available"),
                    now=ts,
                )
                processed += 1
                continue
            execute_delivery(db, settings, delivery, src)
            processed += 1
    return processed
