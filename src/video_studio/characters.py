"""Consistent characters and photo-to-effect clips (VS-10-008).

Provides tenant-isolated storage, training, and cross-job reuse of consistent characters on top of
the native VS-14 SVG rig / pose-sheet stack (`video_studio.anim.rig`, `video_studio.anim.sheet`),
the VS-15 doodle character-lock sheet (`video_studio.illustrate.character`), and consented photo
reference packs, plus single-image photo-to-effect clip rendering through the single canonical
FFmpeg timeline renderer (`video_studio.render.render`).

Storage layout (strict UUID-only paths, symlink-checked, SHA-256 verified):
  <root>/tenants/<tenant_uuid>/characters/catalog.sqlite3
  <root>/tenants/<tenant_uuid>/characters/<character_uuid>/...
  <root>/tenants/<tenant_uuid>/photo_effects/<clip_uuid>/...

Security & compliance invariants:
- Cross-tenant, missing, deleted, traversal, or tampered lookups always raise 404.
- Photos depicting real people require an explicit timezone-aware `ConsentAttestation`
  (who, when, scope, confirmed=True) — enforced on both character training and photo effects.
- Commercial-license assets/rights bases only (`original`, `customer-owned`,
  `cleared-commercial-license`, `public-domain`).
- No new renderer: photo-to-effect clips render through `video_studio.render.render()` using the
  already-merged `VisualClip.motion` camera moves (`zoom_in`, `zoom_out`, `push_in`, `pull_out`,
  `pan_left`, `pan_right`, `parallax`, `none`) and `verify_output()`.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import uuid
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, UnidentifiedImageError

from video_studio import ingest
from video_studio.anim.rig import RIGS_DIR, RigManifest, check_rig, load_rig, rig_ids
from video_studio.illustrate.character import CharacterSheet, default_sheet
from video_studio.providers.base import MediaResult
from video_studio.render import FONT_PATH, render, verify_output
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionStyle,
    Motion,
    Provenance,
    Timeline,
    VisualClip,
)

CharacterKind = Literal["rig", "doodle", "photo_reference"]
CHARACTER_KINDS: Final[tuple[CharacterKind, ...]] = ("rig", "doodle", "photo_reference")

TrainingStatus = Literal["draft", "ready"]
RightsBasis = Literal["original", "customer-owned", "cleared-commercial-license", "public-domain"]
RIGHTS_BASES: Final[tuple[RightsBasis, ...]] = (
    "original",
    "customer-owned",
    "cleared-commercial-license",
    "public-domain",
)

AspectPreset = Literal["vertical", "portrait45", "square", "landscape"]
ASPECT_DIMENSIONS: Final[dict[AspectPreset, tuple[int, int]]] = {
    "vertical": (1080, 1920),
    "portrait45": (1080, 1350),
    "square": (1080, 1080),
    "landscape": (1920, 1080),
}

PhotoEffectPreset = Literal[
    "ken_burns_zoom_in",
    "ken_burns_zoom_out",
    "cinematic_push",
    "dramatic_pull",
    "pan_left",
    "pan_right",
    "parallax_drift",
    "noir_push",
    "warm_glow",
    "static_portrait",
]


@dataclass(frozen=True, slots=True)
class PhotoEffectSpec:
    id: PhotoEffectPreset
    label: str
    description: str
    motion: Motion
    look: Literal["natural", "cinematic", "dramatic", "noir", "warm"]
    vignette: float


PHOTO_EFFECT_SPECS: Final[dict[PhotoEffectPreset, PhotoEffectSpec]] = {
    "ken_burns_zoom_in": PhotoEffectSpec(
        id="ken_burns_zoom_in",
        label="Ken Burns Zoom In",
        description="Smooth cubic-eased zoom-in across the still photo.",
        motion="zoom_in",
        look="natural",
        vignette=0.0,
    ),
    "ken_burns_zoom_out": PhotoEffectSpec(
        id="ken_burns_zoom_out",
        label="Ken Burns Zoom Out",
        description="Smooth cubic-eased zoom-out revealing the full frame.",
        motion="zoom_out",
        look="natural",
        vignette=0.0,
    ),
    "cinematic_push": PhotoEffectSpec(
        id="cinematic_push",
        label="Cinematic Push",
        description="Subtle slow push-in with warm cinema contrast and gentle vignette.",
        motion="push_in",
        look="cinematic",
        vignette=0.22,
    ),
    "dramatic_pull": PhotoEffectSpec(
        id="dramatic_pull",
        label="Dramatic Pull",
        description="Slow pull-out with deep contrast and studio vignette.",
        motion="pull_out",
        look="dramatic",
        vignette=0.28,
    ),
    "pan_left": PhotoEffectSpec(
        id="pan_left",
        label="Pan Left",
        description="Steady horizontal camera pan from right to left.",
        motion="pan_left",
        look="natural",
        vignette=0.08,
    ),
    "pan_right": PhotoEffectSpec(
        id="pan_right",
        label="Pan Right",
        description="Steady horizontal camera pan from left to right.",
        motion="pan_right",
        look="natural",
        vignette=0.08,
    ),
    "parallax_drift": PhotoEffectSpec(
        id="parallax_drift",
        label="Parallax Drift",
        description="Combined depth push and lateral drift for a 2.5D camera feel.",
        motion="parallax",
        look="cinematic",
        vignette=0.18,
    ),
    "noir_push": PhotoEffectSpec(
        id="noir_push",
        label="Noir Push",
        description="High-contrast monochrome film look with slow push-in.",
        motion="push_in",
        look="noir",
        vignette=0.35,
    ),
    "warm_glow": PhotoEffectSpec(
        id="warm_glow",
        label="Warm Glow",
        description="Golden-hour warm lift with gentle zoom-in.",
        motion="zoom_in",
        look="warm",
        vignette=0.14,
    ),
    "static_portrait": PhotoEffectSpec(
        id="static_portrait",
        label="Static Portrait",
        description="Locked camera framing with crisp presentation.",
        motion="none",
        look="natural",
        vignette=0.0,
    ),
}

PHOTO_EFFECT_PRESETS: Final[tuple[PhotoEffectPreset, ...]] = tuple(PHOTO_EFFECT_SPECS.keys())

MAX_IMAGE_BYTES: Final[int] = 25 * 1024 * 1024
MAX_IMAGE_PIXELS: Final[int] = 25_000_000
MAX_RIG_SVG_BYTES: Final[int] = 2 * 1024 * 1024
MAX_REFERENCES_PER_CHARACTER: Final[int] = 8
MIN_CLIP_DURATION_S: Final[float] = 2.0
MAX_CLIP_DURATION_S: Final[float] = 15.0
SUPPORTED_CLIP_FPS: Final[tuple[int, ...]] = (24, 30)

_IMAGE_FORMATS: Final[dict[str, tuple[str, str]]] = {
    "png": ("PNG", ".png"),
    "jpeg": ("JPEG", ".jpg"),
    "webp": ("WEBP", ".webp"),
}
_SLUG_CLEAN_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
_FORBIDDEN_MODELS: Final[tuple[str, ...]] = (
    "insightface",
    "inswapper",
    "liveportrait",
    "sadtalker",
    "wav2lip",
    "flux-dev",
    "bria-rmbg-2.0",
)


class CharacterError(Exception):
    """Base error for consistent character and photo-effect operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class CharacterNotFoundError(CharacterError):
    """404 error raised for missing, deleted, cross-tenant, traversal, or tampered resources."""

    status_code: int = 404


class CharacterValidationError(CharacterError):
    """422 error raised for invalid consent, rights, rig, image, or effect parameters."""

    status_code: int = 422


class CharacterConflictError(CharacterError):
    """409 error raised for slug collisions or invalid state transitions."""

    status_code: int = 409


@dataclass(frozen=True, slots=True)
class ConsentAttestation:
    """Verifiable consent record required for photos depicting real people."""

    who: str
    when: str
    scope: str
    confirmed: bool = True
    attested_by: str | None = None

    def validate(self) -> ConsentAttestation:
        who = " ".join(self.who.split()).strip()
        if not who or len(who) > 200:
            raise CharacterValidationError("consent_attestation.who must be 1..200 characters")
        scope = " ".join(self.scope.split()).strip()
        if not scope or len(scope) > 500:
            raise CharacterValidationError("consent_attestation.scope must be 1..500 characters")
        if self.confirmed is not True:
            raise CharacterValidationError("consent_attestation.confirmed must be true")
        raw_when = (self.when or "").strip()
        if not raw_when:
            raise CharacterValidationError("consent_attestation.when must be a timezone-aware ISO-8601 timestamp")
        normalized_when = f"{raw_when[:-1]}+00:00" if raw_when.endswith(("Z", "z")) else raw_when
        try:
            parsed = datetime.fromisoformat(normalized_when)
        except ValueError as exc:
            raise CharacterValidationError("consent_attestation.when must be a valid ISO-8601 timestamp") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise CharacterValidationError("consent_attestation.when must include a timezone offset (e.g. Z or +00:00)")
        attested_by: str | None = None
        if self.attested_by is not None:
            cleaned = " ".join(self.attested_by.split()).strip()
            if not cleaned or len(cleaned) > 160:
                raise CharacterValidationError("consent_attestation.attested_by must be 1..160 characters")
            attested_by = cleaned
        return ConsentAttestation(
            who=who,
            when=parsed.isoformat(),
            scope=scope,
            confirmed=True,
            attested_by=attested_by,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "who": self.who,
            "when": self.when,
            "scope": self.scope,
            "confirmed": self.confirmed,
            "attested_by": self.attested_by,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> ConsentAttestation | None:
        if not raw:
            return None
        return cls(
            who=str(raw.get("who") or ""),
            when=str(raw.get("when") or ""),
            scope=str(raw.get("scope") or ""),
            confirmed=bool(raw.get("confirmed", False)),
            attested_by=raw.get("attested_by"),
        ).validate()


@dataclass(frozen=True, slots=True)
class CharacterReference:
    """One verified reference image stored under a character."""

    reference_id: str
    filename: str
    canonical_ext: str
    sha256: str
    size_bytes: int
    width: int
    height: int
    label: str | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference_id": self.reference_id,
            "filename": self.filename,
            "canonical_ext": self.canonical_ext,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "width": self.width,
            "height": self.height,
            "label": self.label,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class Character:
    """A tenant-owned consistent character compiled once and reused across jobs."""

    character_id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    slug: str
    kind: CharacterKind
    description: str | None
    appearance_notes: str | None
    rig_id: str | None
    doodle_sheet: dict[str, Any] | None
    default_voice: str | None
    depicts_real_person: bool
    consent_attestation: ConsentAttestation | None
    rights_basis: RightsBasis
    training_status: TrainingStatus
    training_version: int
    identity_hash: str | None
    pose_sheet_sha256: str | None
    pose_sheet_size_bytes: int | None
    references: tuple[CharacterReference, ...]
    jobs_used_count: int
    recent_job_ids: tuple[str, ...]
    storage_bytes: int
    trained_at: datetime | None
    created_at: datetime
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.character_id),
            "name": self.name,
            "slug": self.slug,
            "kind": self.kind,
            "description": self.description,
            "appearance_notes": self.appearance_notes,
            "rig_id": self.rig_id,
            "doodle_sheet": self.doodle_sheet,
            "default_voice": self.default_voice,
            "depicts_real_person": self.depicts_real_person,
            "consent_attestation": self.consent_attestation.to_dict() if self.consent_attestation else None,
            "rights_basis": self.rights_basis,
            "training_status": self.training_status,
            "training_version": self.training_version,
            "identity_hash": self.identity_hash,
            "pose_sheet_sha256": self.pose_sheet_sha256,
            "pose_sheet_size_bytes": self.pose_sheet_size_bytes,
            "references": [r.to_dict() for r in self.references],
            "reference_count": len(self.references),
            "jobs_used_count": self.jobs_used_count,
            "recent_job_ids": list(self.recent_job_ids),
            "storage_bytes": self.storage_bytes,
            "trained_at": self.trained_at.isoformat() if self.trained_at else None,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class PhotoEffectClip:
    """A rendered photo-to-effect MP4 clip produced from a single still image."""

    clip_id: uuid.UUID
    tenant_id: uuid.UUID
    effect: PhotoEffectPreset
    motion: Motion
    aspect: AspectPreset
    width: int
    height: int
    fps: int
    duration_ms: int
    caption_text: str | None
    character_id: uuid.UUID | None
    source_media_id: str | None
    source_sha256: str
    output_sha256: str
    output_size_bytes: int
    depicts_real_person: bool
    consent_attestation: ConsentAttestation | None
    rights_basis: RightsBasis
    verify: dict[str, Any]
    provenance: dict[str, Any]
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.clip_id),
            "effect": self.effect,
            "motion": self.motion,
            "aspect": self.aspect,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "duration_ms": self.duration_ms,
            "caption_text": self.caption_text,
            "character_id": str(self.character_id) if self.character_id else None,
            "source_media_id": self.source_media_id,
            "source_sha256": self.source_sha256,
            "output_sha256": self.output_sha256,
            "output_size_bytes": self.output_size_bytes,
            "depicts_real_person": self.depicts_real_person,
            "consent_attestation": self.consent_attestation.to_dict() if self.consent_attestation else None,
            "rights_basis": self.rights_basis,
            "verify": self.verify,
            "provenance": self.provenance,
            "created_at": self.created_at.isoformat(),
        }


def characters_root(data_dir: Path) -> Path:
    """Root directory holding per-tenant character & photo-effect catalogs."""
    return Path(data_dir).resolve()


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_uuid(value: str | uuid.UUID, label: str = "id") -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    raw = str(value).strip()
    if "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        raise CharacterNotFoundError(f"{label} not found")
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise CharacterNotFoundError(f"{label} not found") from exc


def _ensure_no_symlink(path: Path, stop_at: Path) -> None:
    cur = path
    stop = stop_at.resolve()
    while True:
        if cur.is_symlink():
            raise CharacterNotFoundError("resource not found")
        if cur == stop or cur.parent == cur:
            break
        cur = cur.parent


def _safe_under(base: Path, target: Path) -> Path:
    _ensure_no_symlink(target, base)
    base_res = base.resolve()
    target_res = target.resolve()
    try:
        target_res.relative_to(base_res)
    except ValueError as exc:
        raise CharacterNotFoundError("resource not found") from exc
    return target_res


def _tenant_dir(root: Path, tenant_id: uuid.UUID) -> Path:
    base = Path(root).resolve()
    tdir = base / "tenants" / str(tenant_id) / "characters"
    _ensure_no_symlink(tdir, base)
    tdir.mkdir(parents=True, exist_ok=True)
    return tdir


def _char_dir(root: Path, tenant_id: uuid.UUID, character_id: uuid.UUID) -> Path:
    tdir = _tenant_dir(root, tenant_id)
    cdir = tdir / str(character_id)
    return _safe_under(tdir, cdir)


def _clips_root(root: Path, tenant_id: uuid.UUID) -> Path:
    base = Path(root).resolve()
    pdir = base / "tenants" / str(tenant_id) / "photo_effects"
    _ensure_no_symlink(pdir, base)
    pdir.mkdir(parents=True, exist_ok=True)
    return pdir


def _clip_dir(root: Path, tenant_id: uuid.UUID, clip_id: uuid.UUID) -> Path:
    pdir = _clips_root(root, tenant_id)
    cdir = pdir / str(clip_id)
    return _safe_under(pdir, cdir)


def _catalog_path(root: Path, tenant_id: uuid.UUID) -> Path:
    return _tenant_dir(root, tenant_id) / "catalog.sqlite3"


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _slugify(name: str, fallback: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", name.strip().lower()).strip("-")
    return cleaned[:80] or fallback[:80]


def _clean_name(name: str) -> str:
    cleaned = " ".join(str(name).split()).strip()
    if not cleaned or len(cleaned) > 120:
        raise CharacterValidationError("name must be 1..120 non-empty characters")
    return cleaned


def _check_rights_basis(basis: str) -> RightsBasis:
    if basis not in RIGHTS_BASES:
        raise CharacterValidationError(
            f"rights_basis must be one of {', '.join(RIGHTS_BASES)} (commercial-license assets only)"
        )
    return basis  # type: ignore[return-value]


def _check_model_hint(model: str | None) -> None:
    if not model:
        return
    low = model.lower()
    for banned in _FORBIDDEN_MODELS:
        if banned in low:
            raise CharacterValidationError(f"model {model!r} is disallowed (non-commercial dependency: {banned})")


@contextmanager
def _connect(root: Path, tenant_id: uuid.UUID) -> Iterator[sqlite3.Connection]:
    db_path = _catalog_path(root, tenant_id)
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS characters (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                name TEXT NOT NULL,
                slug TEXT NOT NULL,
                kind TEXT NOT NULL,
                description TEXT,
                appearance_notes TEXT,
                rig_id TEXT,
                doodle_sheet_json TEXT,
                default_voice TEXT,
                depicts_real_person INTEGER NOT NULL DEFAULT 0,
                consent_json TEXT,
                rights_basis TEXT NOT NULL,
                training_status TEXT NOT NULL DEFAULT 'draft',
                training_version INTEGER NOT NULL DEFAULT 0,
                identity_hash TEXT,
                pose_sheet_rel TEXT,
                pose_sheet_sha256 TEXT,
                pose_sheet_size_bytes INTEGER,
                trained_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS character_references (
                id TEXT PRIMARY KEY,
                character_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                canonical_ext TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                label TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(character_id) REFERENCES characters(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS character_job_uses (
                character_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                used_at TEXT NOT NULL,
                PRIMARY KEY(character_id, job_id),
                FOREIGN KEY(character_id) REFERENCES characters(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS photo_effect_clips (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                effect TEXT NOT NULL,
                motion TEXT NOT NULL,
                aspect TEXT NOT NULL,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                fps INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL,
                caption_text TEXT,
                character_id TEXT,
                source_media_id TEXT,
                source_rel TEXT NOT NULL,
                source_sha256 TEXT NOT NULL,
                output_rel TEXT NOT NULL,
                output_sha256 TEXT NOT NULL,
                output_size_bytes INTEGER NOT NULL,
                depicts_real_person INTEGER NOT NULL DEFAULT 0,
                consent_json TEXT,
                rights_basis TEXT NOT NULL,
                verify_json TEXT NOT NULL,
                provenance_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                deleted_at TEXT
            )
            """
        )
        yield conn
    finally:
        conn.close()


def _validate_image_bytes(data: bytes, filename: str = "image.png") -> tuple[str, str, int, int, bytes]:
    """Validate uploaded image via magic bytes and Pillow; return (fmt, ext, w, h, normalized_bytes)."""
    if not data:
        raise CharacterValidationError("image upload is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise CharacterValidationError(f"image exceeds maximum size of {MAX_IMAGE_BYTES} bytes")
    tmp_magic = ingest.sniff_image_bytes(data) if hasattr(ingest, "sniff_image_bytes") else None
    if tmp_magic is None:
        # Sniff via magic header bytes directly matching ingest.IMAGE_DEMUXERS (png, jpeg, webp).
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            tmp_magic = "png"
        elif data.startswith(b"\xff\xd8\xff"):
            tmp_magic = "jpeg"
        elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            tmp_magic = "webp"
        else:
            raise CharacterValidationError("image must be a valid PNG, JPEG, or WebP file")
    if tmp_magic not in _IMAGE_FORMATS:
        raise CharacterValidationError(f"unsupported image format {tmp_magic!r}; expected PNG, JPEG, or WebP")
    pil_fmt, ext = _IMAGE_FORMATS[tmp_magic]
    old_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            if img.format != pil_fmt:
                raise CharacterValidationError(f"image header ({pil_fmt}) does not match decoded format ({img.format})")
            w, h = img.size
            if w < 32 or h < 32:
                raise CharacterValidationError(f"image dimensions {w}x{h} are below the minimum 32x32")
            if w * h > MAX_IMAGE_PIXELS:
                raise CharacterValidationError(f"image pixel count {w * h} exceeds maximum {MAX_IMAGE_PIXELS}")
            # Re-encode cleanly to strip EXIF/metadata and guarantee well-formed pixels.
            rgb = ImageOps.exif_transpose(img)
            out = io.BytesIO()
            if pil_fmt == "JPEG":
                rgb = rgb.convert("RGB")
                rgb.save(out, format="JPEG", quality=94)
            elif pil_fmt == "WEBP":
                rgb = rgb.convert("RGBA" if "A" in rgb.getbands() else "RGB")
                rgb.save(out, format="WEBP", quality=92)
            else:
                rgb = rgb.convert("RGBA" if "A" in rgb.getbands() else "RGB")
                rgb.save(out, format="PNG")
            clean_bytes = out.getvalue()
            w, h = rgb.size
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise CharacterValidationError(f"invalid or unreadable image ({filename}): {exc}") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = old_max
    return tmp_magic, ext, w, h, clean_bytes


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(str(FONT_PATH), size=size)
    except OSError:
        return ImageFont.load_default()


def _character_storage_bytes(cdir: Path) -> int:
    if not cdir.exists():
        return 0
    total = 0
    for p in cdir.rglob("*"):
        if p.is_file() and not p.is_symlink():
            total += p.stat().st_size
    return total


def _row_to_character(
    conn: sqlite3.Connection,
    root: Path,
    tenant_id: uuid.UUID,
    row: sqlite3.Row,
) -> Character:
    char_id = uuid.UUID(row["id"])
    ref_rows = conn.execute(
        "SELECT * FROM character_references WHERE character_id = ? ORDER BY created_at ASC, id ASC",
        (row["id"],),
    ).fetchall()
    refs = tuple(
        CharacterReference(
            reference_id=r["id"],
            filename=r["filename"],
            canonical_ext=r["canonical_ext"],
            sha256=r["sha256"],
            size_bytes=int(r["size_bytes"]),
            width=int(r["width"]),
            height=int(r["height"]),
            label=r["label"],
            created_at=r["created_at"],
        )
        for r in ref_rows
    )
    use_rows = conn.execute(
        "SELECT job_id FROM character_job_uses WHERE character_id = ? ORDER BY used_at DESC",
        (row["id"],),
    ).fetchall()
    recent_job_ids = tuple(r["job_id"] for r in use_rows[:25])
    total_uses_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM character_job_uses WHERE character_id = ?",
        (row["id"],),
    ).fetchone()
    jobs_used_count = int(total_uses_row["cnt"]) if total_uses_row is not None else 0

    consent = ConsentAttestation.from_dict(json.loads(row["consent_json"])) if row["consent_json"] else None
    doodle_sheet = json.loads(row["doodle_sheet_json"]) if row["doodle_sheet_json"] else None
    cdir = _char_dir(root, tenant_id, char_id)
    storage_bytes = _character_storage_bytes(cdir)

    return Character(
        character_id=char_id,
        tenant_id=uuid.UUID(row["tenant_id"]),
        name=row["name"],
        slug=row["slug"],
        kind=row["kind"],
        description=row["description"],
        appearance_notes=row["appearance_notes"],
        rig_id=row["rig_id"],
        doodle_sheet=doodle_sheet,
        default_voice=row["default_voice"],
        depicts_real_person=bool(row["depicts_real_person"]),
        consent_attestation=consent,
        rights_basis=row["rights_basis"],
        training_status=row["training_status"],
        training_version=int(row["training_version"]),
        identity_hash=row["identity_hash"],
        pose_sheet_sha256=row["pose_sheet_sha256"],
        pose_sheet_size_bytes=int(row["pose_sheet_size_bytes"]) if row["pose_sheet_size_bytes"] is not None else None,
        references=refs,
        jobs_used_count=jobs_used_count,
        recent_job_ids=recent_job_ids,
        storage_bytes=storage_bytes,
        trained_at=datetime.fromisoformat(row["trained_at"]) if row["trained_at"] else None,
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def available_rigs() -> list[dict[str, Any]]:
    """Return metadata for the shipped VS-14 commercial-safe SVG character rigs."""
    out: list[dict[str, Any]] = []
    for rid in rig_ids():
        manifest, _svg = load_rig(RIGS_DIR / rid)
        out.append(
            {
                "rig_id": manifest.character_id,
                "version": manifest.version,
                "parts": [p.id for p in manifest.parts],
                "mouth_shapes": sorted(manifest.mouths.ids().keys()),
                "rights_basis": manifest.rights.basis,
                "rights_record_id": manifest.rights.record_id,
                "pose_sheet_sha256": manifest.pose_sheet.sha256,
            }
        )
    return out


def create_character(
    root: Path,
    tenant_id: uuid.UUID | str,
    *,
    name: str,
    kind: CharacterKind = "rig",
    slug: str | None = None,
    description: str | None = None,
    appearance_notes: str | None = None,
    rig_id: str | None = None,
    doodle_sheet: dict[str, Any] | None = None,
    default_voice: str | None = None,
    depicts_real_person: bool | None = None,
    consent_attestation: ConsentAttestation | dict[str, Any] | None = None,
    rights_basis: RightsBasis | None = None,
) -> Character:
    """Create a tenant-scoped character definition (ready to upload references/rig and train once)."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    clean_name = _clean_name(name)
    if kind not in CHARACTER_KINDS:
        raise CharacterValidationError(f"kind must be one of {', '.join(CHARACTER_KINDS)}")

    real_person = (kind == "photo_reference") if depicts_real_person is None else bool(depicts_real_person)
    consent: ConsentAttestation | None = None
    if isinstance(consent_attestation, ConsentAttestation):
        consent = consent_attestation.validate()
    elif isinstance(consent_attestation, dict):
        consent = ConsentAttestation.from_dict(consent_attestation)
    if real_person and consent is None:
        raise CharacterValidationError(
            "depicts_real_person=true requires a valid consent_attestation (who, when, scope, confirmed=true)"
        )

    resolved_rights: RightsBasis = _check_rights_basis(
        rights_basis or ("original" if kind in ("rig", "doodle") else "customer-owned")
    )

    resolved_rig_id: str | None = None
    resolved_doodle_sheet: dict[str, Any] | None = None
    if kind == "rig":
        known_rigs = rig_ids()
        resolved_rig_id = rig_id or (known_rigs[0] if known_rigs else "bobbin")
        if resolved_rig_id != "custom" and resolved_rig_id not in known_rigs:
            raise CharacterValidationError(
                f"unknown rig_id {resolved_rig_id!r}; choose one of {', '.join(known_rigs)} or 'custom'"
            )
    elif kind == "doodle":
        sheet = CharacterSheet.model_validate(doodle_sheet) if doodle_sheet is not None else default_sheet()
        resolved_doodle_sheet = sheet.model_dump(mode="json")

    char_id = uuid.uuid4()
    resolved_slug = _slugify(slug or clean_name, char_id.hex[:12])
    now = _utcnow().isoformat()

    with _connect(root, tid) as conn:
        existing = conn.execute(
            "SELECT id FROM characters WHERE tenant_id = ? AND slug = ? AND deleted_at IS NULL",
            (str(tid), resolved_slug),
        ).fetchone()
        if existing is not None:
            resolved_slug = f"{resolved_slug[:68]}-{char_id.hex[:8]}"
        conn.execute(
            """
            INSERT INTO characters (
                id, tenant_id, name, slug, kind, description, appearance_notes,
                rig_id, doodle_sheet_json, default_voice, depicts_real_person,
                consent_json, rights_basis, training_status, training_version,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', 0, ?, ?)
            """,
            (
                str(char_id),
                str(tid),
                clean_name,
                resolved_slug,
                kind,
                description.strip()[:1000] if description else None,
                appearance_notes.strip()[:2000] if appearance_notes else None,
                resolved_rig_id,
                json.dumps(resolved_doodle_sheet, sort_keys=True) if resolved_doodle_sheet else None,
                default_voice.strip()[:120] if default_voice else None,
                1 if real_person else 0,
                json.dumps(consent.to_dict(), sort_keys=True) if consent else None,
                resolved_rights,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM characters WHERE id = ?", (str(char_id),)).fetchone()
        assert row is not None
        return _row_to_character(conn, root, tid, row)


def list_characters(root: Path, tenant_id: uuid.UUID | str) -> list[Character]:
    """List active characters owned by `tenant_id`, newest first."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    with _connect(root, tid) as conn:
        rows = conn.execute(
            "SELECT * FROM characters WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY updated_at DESC, id DESC",
            (str(tid),),
        ).fetchall()
        return [_row_to_character(conn, root, tid, row) for row in rows]


def get_character(root: Path, tenant_id: uuid.UUID | str, character_id: uuid.UUID | str) -> Character:
    """Fetch one owned character; raises 404 for missing, deleted, or cross-tenant IDs."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT * FROM characters WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("character not found")
        return _row_to_character(conn, root, tid, row)


def update_character(
    root: Path,
    tenant_id: uuid.UUID | str,
    character_id: uuid.UUID | str,
    *,
    name: str | None = None,
    description: str | None = None,
    appearance_notes: str | None = None,
    default_voice: str | None = None,
    consent_attestation: ConsentAttestation | dict[str, Any] | None = None,
) -> Character:
    """Update mutable metadata on a tenant-owned character."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT * FROM characters WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("character not found")

        updates: dict[str, Any] = {}
        if name is not None:
            updates["name"] = _clean_name(name)
        if description is not None:
            updates["description"] = description.strip()[:1000] or None
        if appearance_notes is not None:
            updates["appearance_notes"] = appearance_notes.strip()[:2000] or None
        if default_voice is not None:
            updates["default_voice"] = default_voice.strip()[:120] or None
        if consent_attestation is not None:
            consent = (
                consent_attestation.validate()
                if isinstance(consent_attestation, ConsentAttestation)
                else ConsentAttestation.from_dict(consent_attestation)
            )
            assert consent is not None
            updates["consent_json"] = json.dumps(consent.to_dict(), sort_keys=True)
        if updates:
            updates["updated_at"] = _utcnow().isoformat()
            new_name = updates.get("name", row["name"])
            new_desc = updates["description"] if "description" in updates else row["description"]
            new_notes = updates["appearance_notes"] if "appearance_notes" in updates else row["appearance_notes"]
            new_voice = updates["default_voice"] if "default_voice" in updates else row["default_voice"]
            new_consent = updates["consent_json"] if "consent_json" in updates else row["consent_json"]
            conn.execute(
                """
                UPDATE characters
                   SET name = ?, description = ?, appearance_notes = ?,
                       default_voice = ?, consent_json = ?, updated_at = ?
                 WHERE id = ? AND tenant_id = ?
                """,
                (new_name, new_desc, new_notes, new_voice, new_consent, updates["updated_at"], str(cid), str(tid)),
            )
        refreshed = conn.execute("SELECT * FROM characters WHERE id = ?", (str(cid),)).fetchone()
        assert refreshed is not None
        return _row_to_character(conn, root, tid, refreshed)


def delete_character(root: Path, tenant_id: uuid.UUID | str, character_id: uuid.UUID | str) -> bool:
    """Soft-delete a tenant-owned character and unlink its stored reference & pose files."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT id FROM characters WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("character not found")
        now = _utcnow().isoformat()
        conn.execute(
            "UPDATE characters SET deleted_at = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
            (now, now, str(cid), str(tid)),
        )
    cdir = _char_dir(root, tid, cid)
    if cdir.exists():
        shutil.rmtree(cdir, ignore_errors=True)
    return True


def add_character_reference(
    root: Path,
    tenant_id: uuid.UUID | str,
    character_id: uuid.UUID | str,
    data: bytes,
    *,
    filename: str = "reference.png",
    label: str | None = None,
) -> Character:
    """Upload a verified PNG/JPEG/WebP reference photo for a tenant-owned character."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")
    _fmt, ext, w, h, clean_bytes = _validate_image_bytes(data, filename)
    digest = _sha256_bytes(clean_bytes)

    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT * FROM characters WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("character not found")
        if bool(row["depicts_real_person"]) and not row["consent_json"]:
            raise CharacterValidationError(
                "cannot attach reference photos of a real person without a valid consent_attestation"
            )
        count_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM character_references WHERE character_id = ?",
            (str(cid),),
        ).fetchone()
        if int(count_row["cnt"]) >= MAX_REFERENCES_PER_CHARACTER:
            raise CharacterValidationError(
                f"character already has the maximum {MAX_REFERENCES_PER_CHARACTER} references"
            )

        ref_id = uuid.uuid4().hex
        rel_path = f"references/{ref_id}{ext}"
        cdir = _char_dir(root, tid, cid)
        dest = _safe_under(cdir, cdir / rel_path)
        _atomic_write_bytes(dest, clean_bytes)
        now = _utcnow().isoformat()
        clean_fname = Path(filename).name[:120] or f"reference{ext}"
        conn.execute(
            """
            INSERT INTO character_references (
                id, character_id, filename, canonical_ext, rel_path, sha256,
                size_bytes, width, height, label, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ref_id,
                str(cid),
                clean_fname,
                ext,
                rel_path,
                digest,
                len(clean_bytes),
                w,
                h,
                label.strip()[:80] if label else None,
                now,
            ),
        )
        conn.execute("UPDATE characters SET updated_at = ? WHERE id = ?", (now, str(cid)))
        refreshed = conn.execute("SELECT * FROM characters WHERE id = ?", (str(cid),)).fetchone()
        assert refreshed is not None
        return _row_to_character(conn, root, tid, refreshed)


def upload_custom_rig(
    root: Path,
    tenant_id: uuid.UUID | str,
    character_id: uuid.UUID | str,
    *,
    svg_text: str,
    manifest_data: dict[str, Any],
) -> Character:
    """Attach a custom VS-14 layered SVG rig + RigManifest verified with `check_rig`."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")
    svg_bytes = svg_text.encode("utf-8")
    if not svg_bytes or len(svg_bytes) > MAX_RIG_SVG_BYTES:
        raise CharacterValidationError(f"rig SVG must be 1..{MAX_RIG_SVG_BYTES} bytes")

    try:
        manifest = RigManifest.model_validate(manifest_data)
    except Exception as exc:
        raise CharacterValidationError(f"invalid rig manifest: {exc}") from exc

    problems = check_rig(manifest, svg_text)
    if problems:
        raise CharacterValidationError("rig failed check_rig: " + "; ".join(problems))

    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT * FROM characters WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("character not found")
        if row["kind"] != "rig":
            raise CharacterValidationError("custom SVG rigs apply only to kind='rig' characters")

        cdir = _char_dir(root, tid, cid)
        svg_dest = _safe_under(cdir, cdir / "custom_rig" / "character.svg")
        manifest_dest = _safe_under(cdir, cdir / "custom_rig" / "rig.json")
        _atomic_write_bytes(svg_dest, svg_bytes)
        _atomic_write_bytes(
            manifest_dest,
            json.dumps(manifest.to_contract(), indent=2, sort_keys=True).encode("utf-8"),
        )
        now = _utcnow().isoformat()
        conn.execute(
            "UPDATE characters SET rig_id = 'custom', updated_at = ? WHERE id = ?",
            (now, str(cid)),
        )
        refreshed = conn.execute("SELECT * FROM characters WHERE id = ?", (str(cid),)).fetchone()
        assert refreshed is not None
        return _row_to_character(conn, root, tid, refreshed)


def _render_doodle_reference_sheet(sheet: CharacterSheet, name: str, notes: str | None) -> bytes:
    """Synthesize a crisp 1080x1920 character reference sheet PNG from a validated Doodle CharacterSheet."""
    canvas = Image.new("RGB", (1080, 1920), "#f4f1ea")
    draw = ImageDraw.Draw(canvas)
    title_font = _load_font(60)
    sub_font = _load_font(34)
    small_font = _load_font(26)

    # Header band with character accent
    draw.rectangle([(0, 0), (1080, 210)], fill=sheet.accent)
    draw.text((56, 48), name[:28], fill="#1d1d1d", font=title_font)
    draw.text((56, 128), f"Doodle Character Sheet · {sheet.character_id}", fill="#1d1d1d", font=sub_font)

    # Draw 3 consistent portrait/pose panels using the locked palette & stroke style
    sw = max(4, min(14, int(round((sheet.stroke_width.min + sheet.stroke_width.max) / 2))))
    fills = list(sheet.shirt_fills)
    labels = ("FRONT POSE", "SPEAKING POSE", "GESTURE POSE")
    for idx, label in enumerate(labels):
        top = 260 + idx * 450
        box = (72, top, 1008, top + 400)
        draw.rounded_rectangle(box, radius=28, fill="#ffffff", outline=sheet.stroke, width=max(4, sw // 2))
        shirt = fills[idx % len(fills)]
        cx, cy = 280, top + 205
        # Torso
        draw.rounded_rectangle(
            (cx - 72, cy + 28, cx + 72, cy + 165), radius=32, fill=shirt, outline=sheet.stroke, width=sw
        )
        # Head
        draw.ellipse((cx - 64, cy - 110, cx + 64, cy + 18), fill="#f4f1ea", outline=sheet.stroke, width=sw)
        # Eyes
        draw.ellipse((cx - 26, cy - 62, cx - 12, cy - 48), fill=sheet.stroke)
        draw.ellipse((cx + 12, cy - 62, cx + 26, cy - 48), fill=sheet.stroke)
        # Expression per panel
        if idx == 0:
            draw.arc((cx - 24, cy - 38, cx + 24, cy - 8), start=10, end=170, fill=sheet.stroke, width=sw // 2 + 1)
        elif idx == 1:
            draw.ellipse(
                (cx - 18, cy - 34, cx + 18, cy - 4), fill=sheet.accent, outline=sheet.stroke, width=sw // 2 + 1
            )
        else:
            draw.arc((cx - 26, cy - 40, cx + 26, cy - 6), start=0, end=180, fill=sheet.stroke, width=sw // 2 + 1)
            draw.line((cx + 72, cy + 60, cx + 135, cy - 10), fill=sheet.stroke, width=sw)

        draw.text((430, top + 60), label, fill="#1d1d1d", font=sub_font)
        draw.text((430, top + 120), f"Shirt palette: {shirt}", fill="#333333", font=small_font)
        draw.text(
            (430, top + 165),
            f"Stroke: {sheet.stroke} ({sheet.stroke_width.min:g}-{sheet.stroke_width.max:g}px)",
            fill="#333333",
            font=small_font,
        )
        draw.text(
            (430, top + 210),
            f"Heads: {len(sheet.heads)} · Bodies: {len(sheet.bodies)}",
            fill="#333333",
            font=small_font,
        )

    # Palette swatches footer
    draw.text((72, 1640), "LOCKED PALETTE & NOTES", fill="#1d1d1d", font=sub_font)
    for i, color in enumerate(fills[:8]):
        x0 = 72 + i * 116
        draw.rounded_rectangle((x0, 1700, x0 + 96, 1780), radius=14, fill=color, outline=sheet.stroke, width=3)
    if notes:
        draw.text((72, 1815), notes[:72], fill="#333333", font=small_font)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def _render_photo_reference_sheet(ref_paths: list[Path], name: str, notes: str | None) -> tuple[bytes, list[str]]:
    """Build a 1080x1920 identity reference sheet PNG and extract dominant palette hex colors."""
    canvas = Image.new("RGB", (1080, 1920), "#12131a")
    draw = ImageDraw.Draw(canvas)
    title_font = _load_font(56)
    sub_font = _load_font(30)

    palette_hex: list[str] = []
    imgs: list[Image.Image] = []
    for path in ref_paths[:4]:
        with Image.open(path) as im:
            rgb = im.convert("RGB")
            imgs.append(rgb.copy())
            small = rgb.resize((16, 16))
            raw = small.tobytes()
            n_px = len(raw) // 3
            r = sum(raw[0::3]) // n_px
            g = sum(raw[1::3]) // n_px
            b = sum(raw[2::3]) // n_px
            palette_hex.append(f"#{r:02x}{g:02x}{b:02x}")

    accent = palette_hex[0] if palette_hex else "#3b82f6"
    draw.rectangle([(0, 0), (1080, 190)], fill=accent)
    draw.text((52, 42), name[:28], fill="#ffffff", font=title_font)
    draw.text((52, 118), f"Consistent Character Identity Pack ({len(ref_paths)} ref)", fill="#f3f4f6", font=sub_font)

    # Hero portrait panel (top half)
    hero = ImageOps.fit(imgs[0], (960, 960), method=Image.Resampling.LANCZOS)
    canvas.paste(hero, (60, 230))
    draw.rectangle([(60, 230), (1020, 1190)], outline="#ffffff", width=4)

    # Reference strip (bottom tiles)
    for idx in range(3):
        tile_img = ImageOps.fit(imgs[idx % len(imgs)], (300, 400), method=Image.Resampling.LANCZOS)
        x0 = 60 + idx * 330
        canvas.paste(tile_img, (x0, 1240))
        draw.rectangle([(x0, 1240), (x0 + 300, 1640)], outline="#d1d5db", width=3)

    # Dominant palette strip + notes
    for idx, color in enumerate(palette_hex[:6]):
        x0 = 60 + idx * 155
        draw.rounded_rectangle((x0, 1690, x0 + 135, 1765), radius=12, fill=color, outline="#ffffff", width=2)
    if notes:
        draw.text((60, 1805), notes[:68], fill="#e5e7eb", font=sub_font)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue(), palette_hex


def _render_rig_scene_cards(pose_sheet_png: Path, name: str, out_dir: Path) -> list[Path]:
    """Slice a horizontal VS-14 pose sheet PNG into 3 consistent 1080x1920 vertical scene cards."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(pose_sheet_png) as src:
        rgb = src.convert("RGB")
        sw, sh = rgb.size
        # VS-14 pose sheets place 6 character poses side by side; crop 3 hero panels + fit onto 1080x1920.
        cards: list[Path] = []
        title_font = _load_font(44)
        slices = (
            (0.0, 0.34, "Intro Pose"),
            (0.33, 0.67, "Action Pose"),
            (0.66, 1.0, "Reaction Pose"),
        )
        for idx, (x0_r, x1_r, label) in enumerate(slices):
            crop = rgb.crop((int(sw * x0_r), int(sh * 0.08), int(sw * x1_r), sh))
            card = Image.new("RGB", (1080, 1920), "#f3efe6")
            fitted = ImageOps.contain(crop, (980, 1480), method=Image.Resampling.LANCZOS)
            px = (1080 - fitted.width) // 2
            py = 180 + (1480 - fitted.height) // 2
            card.paste(fitted, (px, py))
            draw = ImageDraw.Draw(card)
            draw.text((54, 60), f"{name[:26]} · {label}", fill="#2a2438", font=title_font)
            dest = out_dir / f"scene_card_{idx:02d}.png"
            buf = io.BytesIO()
            card.save(buf, format="PNG")
            _atomic_write_bytes(dest, buf.getvalue())
            cards.append(dest)
        return cards


def train_character(
    root: Path,
    tenant_id: uuid.UUID | str,
    character_id: uuid.UUID | str,
    *,
    force: bool = False,
) -> tuple[Character, bool]:
    """Compile a character's identity pack ONCE for cross-job reuse.

    Returns `(character, retrained)`. Calling again on an already-trained character with unchanged
    inputs and `force=False` is idempotent and returns `retrained=False` without incrementing
    `training_version`.
    """
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")

    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT * FROM characters WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("character not found")

        kind: CharacterKind = row["kind"]
        depicts_real_person = bool(row["depicts_real_person"])
        consent = ConsentAttestation.from_dict(json.loads(row["consent_json"])) if row["consent_json"] else None
        if depicts_real_person and consent is None:
            raise CharacterValidationError("training a real-person character requires a valid consent_attestation")

        cdir = _char_dir(root, tid, cid)
        cdir.mkdir(parents=True, exist_ok=True)
        ref_rows = conn.execute(
            "SELECT * FROM character_references WHERE character_id = ? ORDER BY created_at ASC, id ASC",
            (str(cid),),
        ).fetchall()

        ref_paths: list[Path] = []
        ref_hashes: list[str] = []
        for r in ref_rows:
            p = _safe_under(cdir, cdir / r["rel_path"])
            if not p.is_file() or _sha256_file(p) != r["sha256"]:
                raise CharacterNotFoundError("character reference file missing or tampered")
            ref_paths.append(p)
            ref_hashes.append(r["sha256"])

        identity_inputs: dict[str, Any] = {
            "kind": kind,
            "name": row["name"],
            "appearance_notes": row["appearance_notes"] or "",
            "rig_id": row["rig_id"],
            "doodle_sheet": json.loads(row["doodle_sheet_json"]) if row["doodle_sheet_json"] else None,
            "reference_hashes": ref_hashes,
            "rights_basis": row["rights_basis"],
        }

        rig_manifest: RigManifest | None = None
        rig_svg_path: Path | None = None
        shipped_pose_sheet: Path | None = None
        if kind == "rig":
            if row["rig_id"] == "custom":
                custom_dir = _safe_under(cdir, cdir / "custom_rig")
                if not (custom_dir / "rig.json").is_file() or not (custom_dir / "character.svg").is_file():
                    raise CharacterValidationError("custom rig requires uploading character.svg and rig.json first")
                rig_manifest, svg_text = load_rig(custom_dir)
                rig_svg_path = custom_dir / "character.svg"
                identity_inputs["rig_svg_sha256"] = _sha256_bytes(svg_text.encode("utf-8"))
            else:
                rid = row["rig_id"] or "bobbin"
                rig_dir = RIGS_DIR / rid
                rig_manifest, svg_text = load_rig(rig_dir)
                rig_svg_path = rig_dir / rig_manifest.svg.path
                candidate_sheet = rig_dir / rig_manifest.pose_sheet.path
                if candidate_sheet.is_file():
                    shipped_pose_sheet = candidate_sheet
                identity_inputs["rig_svg_sha256"] = _sha256_bytes(svg_text.encode("utf-8"))
        elif kind == "photo_reference":
            if not ref_paths:
                raise CharacterValidationError(
                    "photo_reference characters require at least one uploaded reference image before training"
                )
        elif kind == "doodle":
            raw_sheet = json.loads(row["doodle_sheet_json"]) if row["doodle_sheet_json"] else None
            sheet_obj = CharacterSheet.model_validate(raw_sheet) if raw_sheet else default_sheet()
            identity_inputs["doodle_sheet"] = sheet_obj.model_dump(mode="json")

        identity_hash = _sha256_bytes(
            json.dumps(identity_inputs, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )

        # Idempotent fast-path: already trained with the exact same inputs and verified pose sheet on disk.
        pose_rel = row["pose_sheet_rel"]
        if (
            not force
            and row["training_status"] == "ready"
            and row["identity_hash"] == identity_hash
            and pose_rel
            and (cdir / pose_rel).is_file()
            and _sha256_file(cdir / pose_rel) == row["pose_sheet_sha256"]
        ):
            return _row_to_character(conn, root, tid, row), False

        # Produce the canonical pose_sheet.png + consistent scene cards for job reuse.
        pose_sheet_dest = _safe_under(cdir, cdir / "pose_sheet.png")
        scene_cards_dir = _safe_under(cdir, cdir / "scene_cards")
        palette_hex: list[str] = []

        if kind == "rig":
            if shipped_pose_sheet is not None:
                _atomic_write_bytes(pose_sheet_dest, shipped_pose_sheet.read_bytes())
            else:
                # Custom rig: synthesize a clean 1920x1080 pose card sheet from its manifest/SVG metadata.
                assert rig_manifest is not None
                canvas = Image.new("RGB", (1920, 1080), "#f3efe6")
                draw = ImageDraw.Draw(canvas)
                draw.text(
                    (72, 64),
                    f"{row['name']} · custom rig v{rig_manifest.version} ({rig_manifest.character_id})",
                    fill="#2a2438",
                    font=_load_font(52),
                )
                for idx, part in enumerate(rig_manifest.parts[:6]):
                    x0 = 72 + idx * 300
                    draw.rounded_rectangle(
                        (x0, 220, x0 + 270, 920), radius=24, fill="#ffffff", outline="#2a2438", width=4
                    )
                    draw.text((x0 + 24, 260), part.id, fill="#2a2438", font=_load_font(30))
                    draw.text(
                        (x0 + 24, 320),
                        f"pivot {part.pivot[0]:g},{part.pivot[1]:g}",
                        fill="#555555",
                        font=_load_font(22),
                    )
                buf = io.BytesIO()
                canvas.save(buf, format="PNG")
                _atomic_write_bytes(pose_sheet_dest, buf.getvalue())
            _render_rig_scene_cards(pose_sheet_dest, row["name"], scene_cards_dir)
        elif kind == "doodle":
            sheet_obj = CharacterSheet.model_validate(identity_inputs["doodle_sheet"])
            sheet_bytes = _render_doodle_reference_sheet(sheet_obj, row["name"], row["appearance_notes"])
            _atomic_write_bytes(pose_sheet_dest, sheet_bytes)
            scene_cards_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(scene_cards_dir / "scene_card_00.png", sheet_bytes)
            palette_hex = list(sheet_obj.shirt_fills)
        else:
            sheet_bytes, palette_hex = _render_photo_reference_sheet(ref_paths, row["name"], row["appearance_notes"])
            _atomic_write_bytes(pose_sheet_dest, sheet_bytes)
            scene_cards_dir.mkdir(parents=True, exist_ok=True)
            for idx, rpath in enumerate(ref_paths):
                with Image.open(rpath) as im:
                    fitted = ImageOps.fit(im.convert("RGB"), (1080, 1920), method=Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    fitted.save(buf, format="PNG")
                    _atomic_write_bytes(scene_cards_dir / f"scene_card_{idx:02d}.png", buf.getvalue())

        pose_sha = _sha256_file(pose_sheet_dest)
        pose_size = pose_sheet_dest.stat().st_size
        new_version = int(row["training_version"]) + 1
        now = _utcnow().isoformat()

        identity_pack = {
            "character_id": str(cid),
            "name": row["name"],
            "kind": kind,
            "training_version": new_version,
            "identity_hash": identity_hash,
            "rig_id": row["rig_id"],
            "rig_svg": str(rig_svg_path.name) if rig_svg_path else None,
            "pose_sheet_sha256": pose_sha,
            "palette": palette_hex,
            "reference_hashes": ref_hashes,
            "rights_basis": row["rights_basis"],
            "depicts_real_person": depicts_real_person,
            "consent_attestation": consent.to_dict() if consent else None,
            "trained_at": now,
        }
        _atomic_write_bytes(
            _safe_under(cdir, cdir / "identity.json"),
            json.dumps(identity_pack, indent=2, sort_keys=True).encode("utf-8"),
        )

        conn.execute(
            """
            UPDATE characters
               SET training_status = 'ready',
                   training_version = ?,
                   identity_hash = ?,
                   pose_sheet_rel = 'pose_sheet.png',
                   pose_sheet_sha256 = ?,
                   pose_sheet_size_bytes = ?,
                   trained_at = ?,
                   updated_at = ?
             WHERE id = ? AND tenant_id = ?
            """,
            (new_version, identity_hash, pose_sha, pose_size, now, now, str(cid), str(tid)),
        )
        refreshed = conn.execute("SELECT * FROM characters WHERE id = ?", (str(cid),)).fetchone()
        assert refreshed is not None
        return _row_to_character(conn, root, tid, refreshed), True


def get_character_pose_sheet_path(root: Path, tenant_id: uuid.UUID | str, character_id: uuid.UUID | str) -> Path:
    """Return the verified path to a trained character's pose sheet PNG (404 if missing/untrained/tampered)."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            """
            SELECT pose_sheet_rel, pose_sheet_sha256
              FROM characters
             WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
            """,
            (str(cid), str(tid)),
        ).fetchone()
        if row is None or not row["pose_sheet_rel"] or not row["pose_sheet_sha256"]:
            raise CharacterNotFoundError("character pose sheet not found")
        cdir = _char_dir(root, tid, cid)
        path = _safe_under(cdir, cdir / row["pose_sheet_rel"])
        if not path.is_file() or _sha256_file(path) != row["pose_sheet_sha256"]:
            raise CharacterNotFoundError("character pose sheet not found")
        return path


def record_character_job_use(
    root: Path,
    tenant_id: uuid.UUID | str,
    character_id: uuid.UUID | str,
    job_id: uuid.UUID | str,
) -> None:
    """Record that `job_id` reused the trained character `character_id`."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(character_id, "character_id")
    jid = _parse_uuid(job_id, "job_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT id FROM characters WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("character not found")
        now = _utcnow().isoformat()
        conn.execute(
            "INSERT OR IGNORE INTO character_job_uses (character_id, job_id, used_at) VALUES (?, ?, ?)",
            (str(cid), str(jid), now),
        )


def stage_character_scenes(
    root: Path,
    tenant_id: uuid.UUID | str,
    character_id: uuid.UUID | str,
    out_dir: Path,
    scene_count: int,
) -> list[MediaResult]:
    """Stage verified visual stills from a trained character for every scene in a video job."""
    char = get_character(root, tenant_id, character_id)
    if char.training_status != "ready" or not char.identity_hash:
        raise CharacterValidationError("character must be trained before use in a job")

    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = char.character_id
    cdir = _char_dir(root, tid, cid)
    pose_path = get_character_pose_sheet_path(root, tid, cid)
    cards_dir = _safe_under(cdir, cdir / "scene_cards")
    card_paths = sorted(p for p in cards_dir.glob("scene_card_*.png") if p.is_file() and not p.is_symlink())
    sources = card_paths or [pose_path]

    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[MediaResult] = []
    for i in range(max(1, scene_count)):
        src = sources[i % len(sources)]
        dest = out_dir / f"character_scene_{i:02d}{src.suffix.lower()}"
        shutil.copyfile(src, dest)
        prov = Provenance(
            source=f"character:{char.character_id}",
            license=char.rights_basis,
            author=char.name,
            content_hash=char.identity_hash,
        )
        results.append(MediaResult(path=dest, kind="image", provenance=prov))
    return results


# ---------- Photo-to-effect clips (rendered through the ONE canonical video_studio.render stack) ----------


def list_photo_effect_presets() -> list[dict[str, Any]]:
    """List supported photo-to-effect presets and their underlying canonical motion moves."""
    return [
        {
            "id": spec.id,
            "label": spec.label,
            "description": spec.description,
            "motion": spec.motion,
            "look": spec.look,
            "vignette": spec.vignette,
        }
        for spec in PHOTO_EFFECT_SPECS.values()
    ]


def _apply_photo_look(src_path: Path, dest_path: Path, spec: PhotoEffectSpec, width: int, height: int) -> None:
    """Apply deterministic commercial-safe Pillow grading/vignette before canonical FFmpeg motion rendering."""
    with Image.open(src_path) as im:
        rgb = ImageOps.fit(im.convert("RGB"), (width, height), method=Image.Resampling.LANCZOS)
        if spec.look == "cinematic":
            rgb = ImageEnhance.Contrast(rgb).enhance(1.12)
            rgb = ImageEnhance.Color(rgb).enhance(1.08)
        elif spec.look == "dramatic":
            rgb = ImageEnhance.Contrast(rgb).enhance(1.22)
            rgb = ImageEnhance.Brightness(rgb).enhance(0.95)
            rgb = ImageEnhance.Color(rgb).enhance(0.88)
        elif spec.look == "noir":
            gray = ImageOps.grayscale(rgb).convert("RGB")
            rgb = ImageEnhance.Contrast(gray).enhance(1.28)
        elif spec.look == "warm":
            r, g, b = rgb.split()
            r = r.point(lambda v: min(255, int(v * 1.08 + 6)))
            g = g.point(lambda v: min(255, int(v * 1.03 + 2)))
            b = b.point(lambda v: max(0, int(v * 0.92)))
            rgb = Image.merge("RGB", (r, g, b))
            rgb = ImageEnhance.Color(rgb).enhance(1.1)

        if spec.vignette > 0:
            # Build a smooth radial vignette mask (deterministic, pure Pillow).
            mask = Image.new("L", (128, 128), 255)
            px = mask.load()
            assert px is not None
            strength = min(0.8, max(0.0, spec.vignette))
            for y in range(128):
                dy = (y - 63.5) / 64.0
                for x in range(128):
                    dx = (x - 63.5) / 64.0
                    dist = min(1.0, math.hypot(dx, dy) / 1.15)
                    factor = 1.0 - strength * (dist**2)
                    px[x, y] = max(40, min(255, int(round(255 * factor))))
            mask = mask.resize((width, height), Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(radius=12))
            rgb = ImageChops.multiply(rgb, Image.merge("RGB", (mask, mask, mask)))

        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        _atomic_write_bytes(dest_path, buf.getvalue())


def _synthesize_ambient_audio_wav(dest: Path, duration_s: float, *, sample_rate: int = 44100) -> Path:
    """Synthesize a clean, original, audible ambient chord pad WAV (pure stdlib, commercial-safe)."""
    n_frames = max(1, int(round(duration_s * sample_rate)))
    fade_frames = min(n_frames // 5, int(0.35 * sample_rate))
    # Warm major-9th harmonic bed (A3, E4, B4, C#5) around -18 dBFS so audio is clearly audible & non-harsh.
    freqs = (220.0, 329.63, 493.88, 554.37)
    weights = (0.42, 0.28, 0.18, 0.12)
    amp = 0.16 * 32767.0
    frames = bytearray()
    two_pi = 2.0 * math.pi
    for i in range(n_frames):
        t = i / sample_rate
        env = 1.0
        if fade_frames > 0:
            if i < fade_frames:
                env = i / fade_frames
            elif i >= n_frames - fade_frames:
                env = max(0.0, (n_frames - 1 - i) / fade_frames)
        # Gentle breathing swell so the audio is dynamic rather than a flat test tone.
        swell = 0.85 + 0.15 * math.sin(two_pi * 0.35 * t)
        val = sum(w * math.sin(two_pi * f * t) for f, w in zip(freqs, weights, strict=True))
        sample = max(-32767, min(32767, int(round(amp * env * swell * val))))
        frames += struct.pack("<hh", sample, sample)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return dest


def create_photo_effect_clip(
    root: Path,
    tenant_id: uuid.UUID | str,
    *,
    image_bytes: bytes | None = None,
    filename: str = "photo.png",
    character_id: uuid.UUID | str | None = None,
    source_media_id: str | None = None,
    effect: PhotoEffectPreset = "ken_burns_zoom_in",
    duration_s: float = 4.0,
    aspect: AspectPreset = "vertical",
    fps: int = 30,
    caption_text: str | None = None,
    depicts_real_person: bool | None = None,
    consent_attestation: ConsentAttestation | dict[str, Any] | None = None,
    rights_basis: RightsBasis | None = None,
    model_hint: str | None = None,
) -> PhotoEffectClip:
    """Create and render a real playable MP4 photo-to-effect clip from one image through `video_studio.render`."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    _check_model_hint(model_hint)
    if effect not in PHOTO_EFFECT_SPECS:
        raise CharacterValidationError(f"unknown effect {effect!r}; choose from {', '.join(PHOTO_EFFECT_PRESETS)}")
    if aspect not in ASPECT_DIMENSIONS:
        raise CharacterValidationError(f"unknown aspect {aspect!r}; choose from {', '.join(ASPECT_DIMENSIONS)}")
    if fps not in SUPPORTED_CLIP_FPS:
        raise CharacterValidationError(f"fps must be one of {', '.join(str(f) for f in SUPPORTED_CLIP_FPS)}")
    if not (MIN_CLIP_DURATION_S <= float(duration_s) <= MAX_CLIP_DURATION_S):
        raise CharacterValidationError(
            f"duration_s must be between {MIN_CLIP_DURATION_S:g} and {MAX_CLIP_DURATION_S:g}"
        )

    sources_given = sum(x is not None for x in (image_bytes, character_id, source_media_id))
    if sources_given != 1:
        raise CharacterValidationError(
            "provide exactly one image source: image upload, character_id, or source_media_id"
        )

    resolved_char_id: uuid.UUID | None = None
    char_obj: Character | None = None
    resolved_bytes: bytes
    resolved_rights: RightsBasis

    if character_id is not None:
        char_obj = get_character(root, tid, character_id)
        if char_obj.training_status != "ready":
            raise CharacterValidationError("character must be trained before creating a photo-effect clip from it")
        resolved_char_id = char_obj.character_id
        cdir = _char_dir(root, tid, char_obj.character_id)
        cards = sorted((cdir / "scene_cards").glob("scene_card_*.png")) if (cdir / "scene_cards").is_dir() else []
        src_file = cards[0] if cards else get_character_pose_sheet_path(root, tid, char_obj.character_id)
        resolved_bytes = src_file.read_bytes()
        filename = src_file.name
        real_person = char_obj.depicts_real_person if depicts_real_person is None else bool(depicts_real_person)
        resolved_rights = _check_rights_basis(rights_basis or char_obj.rights_basis)
    elif source_media_id is not None:
        from video_studio import media_library as ml

        try:
            item = ml.get_media_item(root, tid, source_media_id)
            if item.category not in ("image", "logo"):
                raise CharacterValidationError("source_media_id must reference an image item in the media library")
            src_path = ml.open_media_content(root, tid, source_media_id)
            resolved_bytes = src_path.read_bytes()
            filename = item.filename
        except ml.MediaLibraryNotFoundError as exc:
            raise CharacterNotFoundError("source media not found") from exc
        real_person = True if depicts_real_person is None else bool(depicts_real_person)
        resolved_rights = _check_rights_basis(rights_basis or "customer-owned")
    else:
        assert image_bytes is not None
        resolved_bytes = image_bytes
        real_person = True if depicts_real_person is None else bool(depicts_real_person)
        resolved_rights = _check_rights_basis(rights_basis or "customer-owned")

    consent: ConsentAttestation | None = None
    if isinstance(consent_attestation, ConsentAttestation):
        consent = consent_attestation.validate()
    elif isinstance(consent_attestation, dict):
        consent = ConsentAttestation.from_dict(consent_attestation)
    elif char_obj is not None and char_obj.consent_attestation is not None:
        consent = char_obj.consent_attestation

    if real_person and consent is None:
        raise CharacterValidationError(
            "photos depicting a real person require a valid consent_attestation (who, when, scope, confirmed=true)"
        )

    _fmt, ext, _src_w, _src_h, clean_bytes = _validate_image_bytes(resolved_bytes, filename)
    source_sha = _sha256_bytes(clean_bytes)
    width, height = ASPECT_DIMENSIONS[aspect]
    spec = PHOTO_EFFECT_SPECS[effect]
    duration_ms = int(round(float(duration_s) * 1000))

    clip_id = uuid.uuid4()
    cdir = _clip_dir(root, tid, clip_id)
    cdir.mkdir(parents=True, exist_ok=True)
    source_rel = f"source{ext}"
    source_path = _safe_under(cdir, cdir / source_rel)
    _atomic_write_bytes(source_path, clean_bytes)

    styled_path = _safe_under(cdir, cdir / "styled_frame.png")
    _apply_photo_look(source_path, styled_path, spec, width, height)

    audio_path = _safe_under(cdir, cdir / "ambient.wav")
    _synthesize_ambient_audio_wav(audio_path, duration_ms / 1000.0)

    clean_caption = " ".join(caption_text.split()).strip()[:200] if caption_text else None
    items: list[Any] = [
        VisualClip(asset_id="photo", start_ms=0, duration_ms=duration_ms, motion=spec.motion),
        AudioClip(asset_id="audio", start_ms=0, duration_ms=duration_ms, gain_db=0.0),
    ]
    if clean_caption:
        items.append(Caption(text=clean_caption, start_ms=0, duration_ms=duration_ms))

    timeline = Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=duration_ms,
        caption_style=CaptionStyle(),
        assets=[
            Asset(
                id="photo",
                kind="image",
                path=styled_path.name,
                sha256=_sha256_file(styled_path),
                provenance=Provenance(
                    source=f"character:{resolved_char_id}" if resolved_char_id else "photo-effect-upload",
                    license=resolved_rights,
                    author=char_obj.name if char_obj else None,
                    content_hash=source_sha,
                ),
            ),
            Asset(
                id="audio",
                kind="audio",
                path=audio_path.name,
                sha256=_sha256_file(audio_path),
                provenance=Provenance(
                    source="video-studio-ambient-synth",
                    license="original",
                    engine="stdlib-harmonic-pad",
                ),
            ),
        ],
        items=items,
    )

    output_rel = "output.mp4"
    output_path = _safe_under(cdir, cdir / output_rel)
    work_dir = _safe_under(cdir, cdir / "work")
    try:
        render(timeline, cdir, work_dir, output_path, timeout_s=180)
        verify = verify_output(output_path, timeline)
    except Exception:
        shutil.rmtree(cdir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    output_sha = _sha256_file(output_path)
    output_size = output_path.stat().st_size
    provenance = {
        "generator": "video-studio:photo-effects",
        "renderer": "video_studio.render",
        "effect": spec.id,
        "motion": spec.motion,
        "look": spec.look,
        "rights_basis": resolved_rights,
        "depicts_real_person": real_person,
        "consent_attested": consent is not None,
        "character_id": str(resolved_char_id) if resolved_char_id else None,
        "source_media_id": source_media_id,
        "source_sha256": source_sha,
        "output_sha256": output_sha,
    }
    _atomic_write_bytes(
        _safe_under(cdir, cdir / "verify.json"),
        json.dumps(verify, indent=2, sort_keys=True).encode("utf-8"),
    )
    _atomic_write_bytes(
        _safe_under(cdir, cdir / "timeline.json"),
        timeline.model_dump_json(indent=2).encode("utf-8"),
    )
    # Remove intermediate styled frame & raw WAV now that output.mp4 + source + verify.json are verified.
    styled_path.unlink(missing_ok=True)
    audio_path.unlink(missing_ok=True)

    now = _utcnow()
    with _connect(root, tid) as conn:
        conn.execute(
            """
            INSERT INTO photo_effect_clips (
                id, tenant_id, effect, motion, aspect, width, height, fps, duration_ms,
                caption_text, character_id, source_media_id, source_rel, source_sha256,
                output_rel, output_sha256, output_size_bytes, depicts_real_person,
                consent_json, rights_basis, verify_json, provenance_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(clip_id),
                str(tid),
                spec.id,
                spec.motion,
                aspect,
                width,
                height,
                fps,
                duration_ms,
                clean_caption,
                str(resolved_char_id) if resolved_char_id else None,
                source_media_id,
                source_rel,
                source_sha,
                output_rel,
                output_sha,
                output_size,
                1 if real_person else 0,
                json.dumps(consent.to_dict(), sort_keys=True) if consent else None,
                resolved_rights,
                json.dumps(verify, sort_keys=True),
                json.dumps(provenance, sort_keys=True),
                now.isoformat(),
            ),
        )
    return PhotoEffectClip(
        clip_id=clip_id,
        tenant_id=tid,
        effect=spec.id,
        motion=spec.motion,
        aspect=aspect,
        width=width,
        height=height,
        fps=fps,
        duration_ms=duration_ms,
        caption_text=clean_caption,
        character_id=resolved_char_id,
        source_media_id=source_media_id,
        source_sha256=source_sha,
        output_sha256=output_sha,
        output_size_bytes=output_size,
        depicts_real_person=real_person,
        consent_attestation=consent,
        rights_basis=resolved_rights,
        verify=verify,
        provenance=provenance,
        created_at=now,
    )


def _row_to_clip(row: sqlite3.Row) -> PhotoEffectClip:
    return PhotoEffectClip(
        clip_id=uuid.UUID(row["id"]),
        tenant_id=uuid.UUID(row["tenant_id"]),
        effect=row["effect"],
        motion=row["motion"],
        aspect=row["aspect"],
        width=int(row["width"]),
        height=int(row["height"]),
        fps=int(row["fps"]),
        duration_ms=int(row["duration_ms"]),
        caption_text=row["caption_text"],
        character_id=uuid.UUID(row["character_id"]) if row["character_id"] else None,
        source_media_id=row["source_media_id"],
        source_sha256=row["source_sha256"],
        output_sha256=row["output_sha256"],
        output_size_bytes=int(row["output_size_bytes"]),
        depicts_real_person=bool(row["depicts_real_person"]),
        consent_attestation=ConsentAttestation.from_dict(json.loads(row["consent_json"]))
        if row["consent_json"]
        else None,
        rights_basis=row["rights_basis"],
        verify=json.loads(row["verify_json"]),
        provenance=json.loads(row["provenance_json"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def list_photo_effect_clips(root: Path, tenant_id: uuid.UUID | str) -> list[PhotoEffectClip]:
    """List active photo-to-effect clips owned by `tenant_id`, newest first."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    with _connect(root, tid) as conn:
        rows = conn.execute(
            """
            SELECT * FROM photo_effect_clips
             WHERE tenant_id = ? AND deleted_at IS NULL
             ORDER BY created_at DESC, id DESC
            """,
            (str(tid),),
        ).fetchall()
        return [_row_to_clip(r) for r in rows]


def get_photo_effect_clip(root: Path, tenant_id: uuid.UUID | str, clip_id: uuid.UUID | str) -> PhotoEffectClip:
    """Fetch one owned photo-to-effect clip; raises 404 for missing, deleted, or cross-tenant IDs."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(clip_id, "clip_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT * FROM photo_effect_clips WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("photo-effect clip not found")
        return _row_to_clip(row)


def get_photo_effect_file_path(
    root: Path,
    tenant_id: uuid.UUID | str,
    clip_id: uuid.UUID | str,
    filename: str = "output.mp4",
) -> Path:
    """Return verified file path (`output.mp4` or `verify.json`) for a tenant-owned photo-effect clip."""
    if filename not in ("output.mp4", "verify.json"):
        raise CharacterNotFoundError("photo-effect file not found")
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(clip_id, "clip_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            """
            SELECT output_rel, output_sha256
              FROM photo_effect_clips
             WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
            """,
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("photo-effect clip not found")
        cdir = _clip_dir(root, tid, cid)
        path = _safe_under(cdir, cdir / filename)
        try:
            if not path.is_file():
                raise CharacterNotFoundError("photo-effect file not found")
            if filename == "output.mp4" and _sha256_file(path) != row["output_sha256"]:
                raise CharacterNotFoundError("photo-effect file not found")
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP):
                raise CharacterNotFoundError("photo-effect file not found") from exc
            raise
        return path


def delete_photo_effect_clip(root: Path, tenant_id: uuid.UUID | str, clip_id: uuid.UUID | str) -> bool:
    """Soft-delete a tenant-owned photo-to-effect clip and unlink its files."""
    tid = _parse_uuid(tenant_id, "tenant_id")
    cid = _parse_uuid(clip_id, "clip_id")
    with _connect(root, tid) as conn:
        row = conn.execute(
            "SELECT id FROM photo_effect_clips WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (str(cid), str(tid)),
        ).fetchone()
        if row is None:
            raise CharacterNotFoundError("photo-effect clip not found")
        conn.execute(
            "UPDATE photo_effect_clips SET deleted_at = ? WHERE id = ? AND tenant_id = ?",
            (_utcnow().isoformat(), str(cid), str(tid)),
        )
    cdir = _clip_dir(root, tid, cid)
    if cdir.exists():
        shutil.rmtree(cdir, ignore_errors=True)
    return True
