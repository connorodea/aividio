"""Reusable tenant-private presenter portrait store with consent and integrity checks (G71).

Connects saved, authorized presenter photos by ID to `TalkingPhotoTool` while enforcing
tenant isolation, anti-impersonation screening, recorded consent, and SHA-256 integrity.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from video_studio.avatars import _IMPERSONATION_PHRASE_RE, _PUBLIC_FIGURE_RE
from video_studio.path_guard import (
    PathGuardError,
    reject_symlink_target,
    require_regular_file,
    require_safe_dir_under,
    require_safe_filename,
)

PORTRAIT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
MAX_PORTRAIT_BYTES = 25 * 1024 * 1024
MAX_PORTRAIT_PIXELS = 25_000_000
ALLOWED_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


class PresenterPortraitError(ValueError):
    """Raised when a presenter portrait fails consent, impersonation, or image validation."""


class PresenterPortraitNotFoundError(LookupError):
    """Raised with 404 semantics when a portrait is missing, cross-tenant, or tampered."""


@dataclass(frozen=True)
class PresenterPortrait:
    portrait_id: str
    tenant_id: str
    name: str
    description: str
    image_path: Path
    sha256: str
    width: int
    height: int
    consent_attestation: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "portrait_id": self.portrait_id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "description": self.description,
            "image_path": str(self.image_path),
            "sha256": self.sha256,
            "width": self.width,
            "height": self.height,
            "consent_attestation": dict(self.consent_attestation),
            "created_at": self.created_at,
        }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_not_impersonation(text: str, field: str) -> None:
    if _PUBLIC_FIGURE_RE.search(text) or _IMPERSONATION_PHRASE_RE.search(text):
        raise PresenterPortraitError(f"{field} references a blocked public figure or impersonation phrase")


def _validate_consent(consent: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(consent, dict):
        raise PresenterPortraitError("consent_attestation (who, when, scope, confirmed=True) is required")
    if consent.get("confirmed") is not True:
        raise PresenterPortraitError("consent_attestation.confirmed must be True")
    cleaned: dict[str, Any] = {"confirmed": True}
    for key in ("who", "when", "scope"):
        val = consent.get(key)
        if not isinstance(val, str) or not val.strip():
            raise PresenterPortraitError(f"consent_attestation.{key} is required")
        cleaned[key] = val.strip()
    raw_when = cleaned["when"]
    if raw_when.endswith("Z"):
        raw_when = f"{raw_when[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(raw_when)
    except ValueError as exc:
        raise PresenterPortraitError("consent_attestation.when must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise PresenterPortraitError("consent_attestation.when must be timezone-aware")
    _check_not_impersonation(cleaned["who"], "consent_attestation.who")
    if isinstance(consent.get("attested_by"), str) and consent["attested_by"].strip():
        cleaned["attested_by"] = consent["attested_by"].strip()
    return cleaned


class PresenterPortraitStore:
    """Tenant-isolated file store for reusable consented presenter portraits."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)

    def _tenant_root(self, tenant_id: str | uuid.UUID) -> Path:
        tid = str(uuid.UUID(str(tenant_id)))
        base = self._data_dir.resolve()
        root = base / "tenants" / tid / "presenters"
        try:
            return require_safe_dir_under(base, root, label="presenter tenant root")
        except PathGuardError as exc:
            raise PresenterPortraitNotFoundError("presenter portrait not found") from exc

    def _portrait_dir(self, tenant_id: str | uuid.UUID, portrait_id: str) -> Path:
        if not isinstance(portrait_id, str) or not PORTRAIT_ID_RE.fullmatch(portrait_id):
            raise PresenterPortraitNotFoundError(f"unknown presenter portrait {portrait_id!r}")
        root = self._tenant_root(tenant_id)
        try:
            target = require_safe_dir_under(root, root / portrait_id, label="presenter portrait dir")
        except PathGuardError as exc:
            raise PresenterPortraitNotFoundError(f"unknown presenter portrait {portrait_id!r}") from exc
        if target.parent != root:
            raise PresenterPortraitNotFoundError(f"unknown presenter portrait {portrait_id!r}")
        return target

    def register_portrait(
        self,
        tenant_id: str | uuid.UUID,
        image_path: Path,
        *,
        name: str,
        consent_attestation: dict[str, Any] | None,
        description: str = "",
        portrait_id: str | None = None,
        allowed_root: Path | None = None,
    ) -> PresenterPortrait:
        """Validate, screen, and store a reusable consented presenter portrait for `tenant_id`."""
        tid = str(uuid.UUID(str(tenant_id)))
        cleaned_name = " ".join((name or "").split())[:120]
        if not cleaned_name:
            raise PresenterPortraitError("name must not be blank")
        _check_not_impersonation(cleaned_name, "name")
        cleaned_desc = " ".join((description or "").split())[:500]
        if cleaned_desc:
            _check_not_impersonation(cleaned_desc, "description")
        consent = _validate_consent(consent_attestation)

        try:
            src = require_regular_file(
                image_path,
                allowed_root=allowed_root,
                max_bytes=MAX_PORTRAIT_BYTES,
                label="portrait image",
            )
        except PathGuardError as exc:
            raise PresenterPortraitError(str(exc)) from exc

        try:
            with Image.open(src) as img:
                fmt = img.format
                if fmt not in ALLOWED_FORMATS:
                    raise PresenterPortraitError(f"unsupported portrait image format {fmt!r}; use PNG, JPEG, or WEBP")
                w, h = img.size
                if w <= 0 or h <= 0 or w * h > MAX_PORTRAIT_PIXELS:
                    raise PresenterPortraitError("portrait image dimensions exceed allowed limits")
                img.load()
        except (UnidentifiedImageError, OSError) as exc:
            raise PresenterPortraitError(f"unreadable portrait image: {exc}") from exc

        pid = portrait_id.strip().lower() if portrait_id else f"presenter_{uuid.uuid4().hex[:12]}"
        if not PORTRAIT_ID_RE.fullmatch(pid):
            raise PresenterPortraitError(f"invalid portrait_id {pid!r}")

        pdir = self._portrait_dir(tid, pid)
        pdir.mkdir(parents=True, exist_ok=True)
        try:
            manifest_path = reject_symlink_target(
                pdir / "manifest.json",
                allowed_root=pdir,
                label="presenter portrait manifest",
            )
        except PathGuardError as exc:
            raise PresenterPortraitError(str(exc)) from exc

        prev_image_name: str | None = None
        if manifest_path.is_file() and not manifest_path.is_symlink():
            try:
                prev_data = json.loads(manifest_path.read_text(encoding="utf-8"))
                raw_prev = prev_data.get("image_filename") if isinstance(prev_data, dict) else None
                if isinstance(raw_prev, str) and raw_prev:
                    prev_image_name = require_safe_filename(raw_prev, label="portrait image filename")
            except (OSError, ValueError, PathGuardError):
                prev_image_name = None

        image_filename = f"portrait-{uuid.uuid4().hex[:12]}{ALLOWED_FORMATS[fmt]}"
        try:
            dest_img = reject_symlink_target(
                pdir / image_filename,
                allowed_root=pdir,
                label="portrait destination",
            )
        except PathGuardError as exc:
            raise PresenterPortraitError(str(exc)) from exc

        manifest_replaced = False
        try:
            shutil.copyfile(src, dest_img)
            digest = _sha256_file(dest_img)
            created_at = datetime.now(UTC).isoformat()

            manifest = {
                "portrait_id": pid,
                "tenant_id": tid,
                "name": cleaned_name,
                "description": cleaned_desc,
                "image_filename": dest_img.name,
                "sha256": digest,
                "width": w,
                "height": h,
                "consent_attestation": consent,
                "created_at": created_at,
            }
            fd, tmp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".json", dir=pdir)
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(manifest, fh, indent=2, sort_keys=True)
                    fh.write("\n")
                os.replace(tmp, manifest_path)
                manifest_replaced = True
            finally:
                tmp.unlink(missing_ok=True)
        finally:
            if not manifest_replaced:
                dest_img.unlink(missing_ok=True)

        if prev_image_name and prev_image_name != dest_img.name:
            try:
                old_img = reject_symlink_target(
                    pdir / prev_image_name,
                    allowed_root=pdir,
                    label="prior portrait image",
                )
                old_img.unlink(missing_ok=True)
            except (OSError, PathGuardError):
                pass

        return PresenterPortrait(
            portrait_id=pid,
            tenant_id=tid,
            name=cleaned_name,
            description=cleaned_desc,
            image_path=dest_img,
            sha256=digest,
            width=w,
            height=h,
            consent_attestation=consent,
            created_at=created_at,
        )

    def get_portrait(self, tenant_id: str | uuid.UUID, portrait_id: str) -> PresenterPortrait:
        """Load one tenant-owned presenter portrait and verify its SHA-256 digest."""
        tid = str(uuid.UUID(str(tenant_id)))
        pdir = self._portrait_dir(tid, portrait_id)
        try:
            manifest_path = require_regular_file(
                pdir / "manifest.json",
                allowed_root=pdir,
                max_bytes=1024 * 1024,
                label="presenter portrait manifest",
            )
        except PathGuardError as exc:
            raise PresenterPortraitNotFoundError(f"presenter portrait {portrait_id!r} not found") from exc
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PresenterPortraitNotFoundError(f"presenter portrait {portrait_id!r} is unreadable") from exc
        if data.get("tenant_id") != tid:
            raise PresenterPortraitNotFoundError(f"presenter portrait {portrait_id!r} not found")
        img_name = data.get("image_filename")
        try:
            safe_img_name = (
                require_safe_filename(img_name, label="portrait image filename") if isinstance(img_name, str) else ""
            )
        except PathGuardError as exc:
            raise PresenterPortraitNotFoundError(f"presenter portrait {portrait_id!r} is invalid") from exc
        if not safe_img_name:
            raise PresenterPortraitNotFoundError(f"presenter portrait {portrait_id!r} is invalid")
        try:
            img_path = require_regular_file(pdir / safe_img_name, allowed_root=pdir, label="portrait image")
        except PathGuardError as exc:
            raise PresenterPortraitNotFoundError(f"presenter portrait {portrait_id!r} image missing") from exc
        if _sha256_file(img_path) != data.get("sha256"):
            raise PresenterPortraitNotFoundError(f"presenter portrait {portrait_id!r} failed integrity check")
        return PresenterPortrait(
            portrait_id=data["portrait_id"],
            tenant_id=tid,
            name=data["name"],
            description=data.get("description", ""),
            image_path=img_path,
            sha256=data["sha256"],
            width=int(data["width"]),
            height=int(data["height"]),
            consent_attestation=dict(data["consent_attestation"]),
            created_at=str(data["created_at"]),
        )

    def list_portraits(self, tenant_id: str | uuid.UUID) -> list[PresenterPortrait]:
        """List all valid authorized presenter portraits owned by `tenant_id`."""
        root = self._tenant_root(tenant_id)
        if not root.is_dir():
            return []
        portraits: list[PresenterPortrait] = []
        for entry in sorted(root.iterdir()):
            if entry.is_symlink() or not entry.is_dir() or not PORTRAIT_ID_RE.fullmatch(entry.name):
                continue
            try:
                portraits.append(self.get_portrait(tenant_id, entry.name))
            except PresenterPortraitNotFoundError:
                continue
        return portraits

    def delete_portrait(self, tenant_id: str | uuid.UUID, portrait_id: str) -> bool:
        """Delete a tenant-owned presenter portrait and scrub its files."""
        pdir = self._portrait_dir(tenant_id, portrait_id)
        if pdir.is_symlink() or not pdir.is_dir():
            return False
        shutil.rmtree(pdir, ignore_errors=True)
        return True
