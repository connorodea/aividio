"""Tenant-scoped job storage on the local filesystem plus HMAC-signed download tokens.

Layout: <data_dir>/tenants/<tenant_id>/jobs/<job_id>/...
A token binds (tenant, job, file name, expiry); nothing else is downloadable.
"""

import base64
import hashlib
import hmac
import json
import tempfile
import time
import uuid
from pathlib import Path

DOWNLOADABLE = {
    "output.mp4": "video/mp4",
    "output.png": "image/png",
    "output.jpg": "image/jpeg",
    "captions.srt": "application/x-subrip",
    # Written by uploaded-video jobs: WebVTT cues, and the words with a speaker number plus speaker turns.
    "captions.vtt": "text/vtt; charset=utf-8",
    "transcript.json": "application/json",
    "timeline.json": "application/json",
    # Written only for researched (medical) videos: fact sheet, verifier report, description with sources.
    "research.json": "application/json",
    "verification.json": "application/json",
    "description.txt": "text/plain; charset=utf-8",
    # Upload metadata (title, description, hashtags) and a cover image; every job finished since VS-07-008 has them.
    "metadata.json": "application/json",
    "cover.jpg": "image/jpeg",
    # Studio jobs (video_studio.studio.jobs): audio output, transcripts, the cut in editor formats, clips.
    "output.m4a": "audio/mp4",
    "transcript.txt": "text/plain; charset=utf-8",
    "transcript.srt": "application/x-subrip",
    "transcript.vtt": "text/vtt; charset=utf-8",
    "edit.otio": "application/json",
    "edit.fcpxml": "application/xml",
    "edit.edl": "text/plain; charset=utf-8",
    "cut.json": "application/json",
    "production.json": "application/json",
    "clips.json": "application/json",
    **{f"clip-{n}.mp4": "video/mp4" for n in range(1, 11)},
}
OPTIONAL_DOWNLOADS = frozenset(DOWNLOADABLE) - {"output.mp4", "captions.srt", "timeline.json"}


def available_downloads(directory: Path, only_existing: bool = False) -> list[str]:
    """Downloadable names for one job: the required files plus whichever optional ones it produced. A studio job
    (`only_existing`) has no required files: it lists what it made."""
    return [n for n in DOWNLOADABLE if (n not in OPTIONAL_DOWNLOADS and not only_existing) or (directory / n).is_file()]


def check_writable(data_dir: Path) -> None:
    """Raise OSError when the data directory cannot take a new file. The probe file is gone when this returns."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=data_dir) as probe:
        probe.write(b"\0")
        probe.flush()


class SigningError(ValueError):
    pass


def job_dir(data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID) -> Path:
    return data_dir / "tenants" / str(tenant_id) / "jobs" / str(job_id)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(secret: str, tenant_id: uuid.UUID, job_id: uuid.UUID, name: str, ttl_s: int, now: float | None = None) -> str:
    if not secret:
        raise SigningError("signing secret is not configured")
    if name not in DOWNLOADABLE:
        raise SigningError(f"{name} is not downloadable")
    exp = int((now if now is not None else time.time()) + ttl_s)
    payload = json.dumps(
        {"t": str(tenant_id), "j": str(job_id), "n": name, "e": exp}, separators=(",", ":"), sort_keys=True
    ).encode()
    mac = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(mac)}"


def verify(secret: str, token: str, now: float | None = None) -> tuple[uuid.UUID, uuid.UUID, str]:
    if not secret:
        raise SigningError("signing secret is not configured")
    try:
        p64, m64 = token.split(".", 1)
        payload, mac = _unb64(p64), _unb64(m64)
    except (ValueError, base64.binascii.Error) as exc:
        raise SigningError("malformed token") from exc
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise SigningError("bad signature")
    data = json.loads(payload)
    if data["e"] < (now if now is not None else time.time()):
        raise SigningError("token expired")
    if data["n"] not in DOWNLOADABLE:
        raise SigningError("file not downloadable")
    return uuid.UUID(data["t"]), uuid.UUID(data["j"]), data["n"]


def purge_job_files(settings, tenant_id: uuid.UUID, job_id: uuid.UUID) -> None:
    """Delete everything stored for one job: its local directory and, with the S3 backend, its objects."""
    import shutil

    shutil.rmtree(job_dir(settings.data_dir, tenant_id, job_id), ignore_errors=True)
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings

        from_settings(settings).delete_prefix(f"tenants/{tenant_id}/jobs/{job_id}/")
