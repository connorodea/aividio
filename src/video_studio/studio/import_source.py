"""Keep native import source links private while old jobs and idempotency keys remain readable."""

from urllib.parse import urlsplit
from uuid import UUID

from video_studio import tenant_secrets
from video_studio.config import get_settings
from video_studio.ingest import clean_filename

SEALED_SOURCE = "_sealed_import_source"


def sealed_options(tenant_id: UUID, options: dict) -> dict:
    stored = options.copy()
    stored[SEALED_SOURCE] = tenant_secrets.seal(get_settings().signing_secret, tenant_id, stored.pop("url"))
    return stored


def source_url(tenant_id: UUID, options: dict) -> str:
    if SEALED_SOURCE in options:
        return tenant_secrets.open_(get_settings().signing_secret, tenant_id, options[SEALED_SOURCE])
    return options["url"]


def filename(options: dict, url: str) -> str:
    return clean_filename(options.get("filename") or urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1] or "media")


def public_text(value: str | None, fallback: str) -> str | None:
    """Old worker messages may contain the full link, a relative redirect, or a signed query."""
    if value and ("://" in value or ("?" in value and "=" in value)):
        return fallback
    return value
