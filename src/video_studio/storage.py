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
    "output.mov": "video/quicktime",
    "output.webm": "video/webm",
    "output.png": "image/png",
    "output.jpg": "image/jpeg",
    "captions.srt": "application/x-subrip",
    # Written by uploaded-video and rendered jobs: WebVTT cues, and the words with a speaker number plus speaker turns.
    "captions.vtt": "text/vtt; charset=utf-8",
    # Optional multi-format export deliverables (VS-08-009): animated GIF preview and chroma green-screen captions MP4.
    "preview.gif": "image/gif",
    "captions_greenscreen.mp4": "video/mp4",
    # Written by translated/dubbed jobs: ASS subtitles, validation report, glossary, dub track, and dub report.
    "captions.ass": "text/plain; charset=utf-8",
    "subtitle_report.json": "application/json",
    "glossary.json": "application/json",
    "dub_track.wav": "audio/wav",
    "dub_report.json": "application/json",
    "transcript.json": "application/json",
    "beats.json": "application/json",
    "lyrics.json": "application/json",
    "timeline.json": "application/json",
    "provenance.json": "application/json",
    "broll_manifest.json": "application/json",
    # Written only for researched (medical) videos: fact sheet, verifier report, description with sources.
    "research.json": "application/json",
    "verification.json": "application/json",
    "verify.json": "application/json",
    "description.txt": "text/plain; charset=utf-8",
    # Upload metadata (title, description, hashtags) and a cover image; every job finished since VS-07-008 has them.
    "metadata.json": "application/json",
    "cover.jpg": "image/jpeg",
    # Studio jobs (video_studio.studio.jobs): audio output, transcripts, the cut in editor formats, clips.
    "output.m4a": "audio/mp4",
    "output.wav": "audio/wav",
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
    # Film director workflow outputs: ideas, scene plans, reference frames, thumbnails, titles, style comparisons.
    "film.json": "application/json",
    "scenes.json": "application/json",
    "ideas.json": "application/json",
    "titles.json": "application/json",
    "export.json": "application/json",
    "preview.png": "image/png",
    "reference_frame.png": "image/png",
    **{f"thumbnail-{n}.png": "image/png" for n in range(1, 4)},
    **{f"style-{n}.mp4": "video/mp4" for n in range(1, 7)},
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


def _check_safe_name(name: str) -> None:
    if not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."} or "/" in name or "\\" in name:
        raise SigningError(f"{name!r} is not a valid filename")


def sign(
    secret: str,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    name: str,
    ttl_s: int,
    now: float | None = None,
    *,
    kind: str | None = None,
) -> str:
    if not secret:
        raise SigningError("signing secret is not configured")
    if kind is None:
        if name not in DOWNLOADABLE:
            raise SigningError(f"{name} is not downloadable")
    else:
        if not isinstance(kind, str) or not kind.strip():
            raise SigningError("token kind must be a non-empty string")
        _check_safe_name(name)
    exp = int((now if now is not None else time.time()) + ttl_s)
    body: dict[str, object] = {"t": str(tenant_id), "j": str(job_id), "n": name, "e": exp}
    if kind is not None:
        body["k"] = kind
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    mac = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(mac)}"


def verify(
    secret: str,
    token: str,
    now: float | None = None,
    *,
    kind: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID, str]:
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
    if data.get("k") != kind:
        raise SigningError("wrong token kind")
    if data["e"] < (now if now is not None else time.time()):
        raise SigningError("token expired")
    name = data["n"]
    if kind is None:
        if name not in DOWNLOADABLE:
            raise SigningError("file not downloadable")
    else:
        _check_safe_name(name)
    return uuid.UUID(data["t"]), uuid.UUID(data["j"]), name


def purge_job_files(settings, tenant_id: uuid.UUID, job_id: uuid.UUID) -> None:
    """Delete everything stored for one job: its local directory and, with the S3 backend, its objects."""
    import shutil

    shutil.rmtree(job_dir(settings.data_dir, tenant_id, job_id), ignore_errors=True)
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings

        from_settings(settings).delete_prefix(f"tenants/{tenant_id}/jobs/{job_id}/")
