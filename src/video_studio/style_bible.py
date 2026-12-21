"""Per-tenant, versioned Style Bible helpers backed by `ChannelProfile` / `ChannelProfileVersion`
and the single canonical `video_studio.director.models.StyleBible` model.

No second style model and no `presets` table storage: every style bible is stored as the versioned
`style_bible` creative field on `ChannelProfileVersion.config` (managed via `video_studio.channels`).
Editing writes immutable version N+1 in `channel_profile_versions`. At most one channel profile per
tenant has `ChannelProfile.style_bible_active = True`; the director pipeline and film workflow load
the job's channel profile bible (if any) or fall back to the tenant's active style bible.
"""

from __future__ import annotations

import copy
import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import channels
from video_studio.db import ChannelProfile, ChannelProfileVersion, utcnow
from video_studio.director.models import StyleBible
from video_studio.film_styles import get_style

DEFAULT_SFX_CUES = ["whoosh", "pop", "hit", "typewriter", "ui_click", "riser"]

_SLUG_CLEAN = re.compile(r"[^a-z0-9]+")


def slug_for_name(name: str) -> str:
    """Derive a valid `ChannelProfile.slug` (`^[a-z0-9][a-z0-9-]{1,47}$`) from a human name."""
    base = _SLUG_CLEAN.sub("-", name.strip().lower()).strip("-")
    if len(base) < 2:
        base = f"sb-{base or 'bible'}"
    return base[:48].rstrip("-") or "style-bible"


def coerce_style_bible_input(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Flatten optional nested section dicts (format/look/character_design/text_rules/pacing/camera_rules/...)
    into flat `director.models.StyleBible` fields. Unknown top-level keys stay so Pydantic validates them.
    """
    if not raw:
        return {}
    src = copy.deepcopy(raw)
    # Strip envelope-only keys that might arrive from serialized snapshots.
    for meta_key in ("version", "active", "revisions", "latest_version"):
        src.pop(meta_key, None)

    out: dict[str, Any] = {}
    nested_keys = {
        "format",
        "character_design",
        "text_rules",
        "pacing",
        "camera_rules",
        "sound_rules",
        "title_card",
        "game_feel",
    }
    for k, v in src.items():
        if k == "look" and isinstance(v, dict):
            if "background" in v:
                out["look"] = v["background"]
            if "palette" in v:
                out["palette"] = v["palette"]
            if "lighting" in v:
                out["lighting"] = v["lighting"]
            if "camera_perspective" in v:
                out["camera_perspective"] = v["camera_perspective"]
            if "line_style" in v:
                out["line_style"] = v["line_style"]
            if "avoid" in v:
                out["avoid"] = v["avoid"]
        elif k == "format" and isinstance(v, dict):
            for fk in ("width", "height", "fps", "min_duration_s", "max_duration_s", "letterbox_px", "voiceover"):
                if fk in v:
                    out[fk] = v[fk]
        elif k == "character_design" and isinstance(v, dict):
            if "protagonist" in v:
                out["protagonist"] = v["protagonist"]
            if "secondary" in v:
                out["secondary_character"] = v["secondary"]
            if "primary_color" in v:
                out["primary_color"] = v["primary_color"]
            if "accent_color" in v:
                out["accent_color"] = v["accent_color"]
        elif k == "text_rules" and isinstance(v, dict):
            for tk in ("font", "narrator_max_words", "narrator_position", "narrator_color", "dialogue_color"):
                if tk in v:
                    out[tk] = v[tk]
            if "transition" in v:
                out["text_transition"] = v["transition"]
        elif k == "pacing" and isinstance(v, dict):
            for pk in ("calm_shot_min_s", "calm_shot_max_s", "montage_shot_s"):
                if pk in v:
                    out[pk] = v[pk]
        elif k == "camera_rules" and isinstance(v, dict):
            if "default_framing" in v:
                out["lens"] = v["default_framing"]
            if "emotional_move" in v:
                out["emotional_move"] = v["emotional_move"]
            if "object_cuts" in v:
                out["object_cuts"] = v["object_cuts"]
        elif k == "sound_rules" and isinstance(v, dict):
            if "procedural_sfx_only" in v:
                out["procedural_sfx_only"] = v["procedural_sfx_only"]
            if "cues" in v:
                out["sfx_cues"] = v["cues"]
        elif k == "title_card" and isinstance(v, dict):
            if "duration_s" in v:
                out["title_card_duration_s"] = v["duration_s"]
            if "reveal" in v:
                out["title_card_reveal"] = v["reveal"]
            if "end_fade" in v:
                out["title_card_end_fade"] = v["end_fade"]
        elif k == "game_feel" and isinstance(v, dict):
            if "hud_counter" in v:
                out["hud_counter"] = v["hud_counter"]
        elif k not in nested_keys:
            out[k] = v
    return out


def parse_style_bible(raw: dict[str, Any] | StyleBible | None) -> StyleBible:
    """Validate any style-bible dict (or existing StyleBible) into the single canonical `StyleBible`."""
    if isinstance(raw, StyleBible):
        return raw
    if not raw:
        return StyleBible()
    inner = raw.get("config") if isinstance(raw.get("config"), dict) else raw
    return StyleBible.model_validate(coerce_style_bible_input(inner))


def seed_for_style(style_id: str, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Adapt a `StyleBible` dict around a chosen animation style from `film_styles`."""
    style = get_style(style_id)
    data = coerce_style_bible_input(base)
    data["style_id"] = style.id
    data["palette"] = ", ".join(style.palette)
    data["look"] = f"{style.name} stage: {style.description}"
    if style.render_hints.get("lighting"):
        data["lighting"] = f"{style.render_hints['lighting']} lighting tuned for {style.name}"
    data["primary_color"] = style.palette[2]
    data["accent_color"] = style.palette[3]
    data["dialogue_color"] = style.palette[3]
    data["narrator_color"] = style.palette[4]
    return data


def _version_row(db: Session, profile: ChannelProfile, version: int | None = None) -> ChannelProfileVersion:
    target = profile.version if version is None else version
    row = db.execute(
        select(ChannelProfileVersion).where(
            ChannelProfileVersion.profile_id == profile.id,
            ChannelProfileVersion.version == target,
        )
    ).scalar_one_or_none()
    if row is None:
        raise KeyError(f"style bible version {target} not found")
    return row


def serialize_bible(db: Session, profile: ChannelProfile, version: int | None = None) -> dict[str, Any]:
    ver_row = _version_row(db, profile, version)
    raw_bible = (ver_row.config or {}).get("style_bible")
    if raw_bible is None:
        raise KeyError(f"style bible version {ver_row.version} has no style_bible config")
    parsed = parse_style_bible(raw_bible)
    cfg = parsed.model_dump(mode="json")
    return {
        "id": str(profile.id),
        "channel_profile_id": str(profile.id),
        "slug": profile.slug,
        "name": profile.name,
        "version": ver_row.version,
        "latest_version": profile.version,
        "active": bool(profile.style_bible_active),
        "style_id": parsed.style_id,
        "config": cfg,
        "created_at": profile.created_at.isoformat(),
        "updated_at": profile.updated_at.isoformat(),
    }


def _has_bible(db: Session, profile: ChannelProfile) -> bool:
    ver = channels.current_version(db, profile)
    return isinstance(ver.config, dict) and ver.config.get("style_bible") is not None


def find_bible(db: Session, tenant_id: uuid.UUID, ref: str) -> ChannelProfile | None:
    """Lookup a tenant's style-bible-bearing `ChannelProfile` by UUID, slug, or exact name."""
    try:
        uid = uuid.UUID(ref)
    except ValueError:
        uid = None
    if uid is not None:
        row = channels.owned(db, tenant_id, uid)
        if row is not None and _has_bible(db, row):
            return row
    by_slug = db.execute(
        select(ChannelProfile).where(ChannelProfile.tenant_id == tenant_id, ChannelProfile.slug == ref)
    ).scalar_one_or_none()
    if by_slug is not None and _has_bible(db, by_slug):
        return by_slug
    by_name = db.execute(
        select(ChannelProfile).where(ChannelProfile.tenant_id == tenant_id, ChannelProfile.name == ref)
    ).scalar_one_or_none()
    if by_name is not None and _has_bible(db, by_name):
        return by_name
    return None


def list_bibles(db: Session, tenant_id: uuid.UUID) -> list[ChannelProfile]:
    profiles = list(
        db.execute(
            select(ChannelProfile)
            .where(ChannelProfile.tenant_id == tenant_id)
            .order_by(ChannelProfile.updated_at.desc(), ChannelProfile.created_at.desc())
        ).scalars()
    )
    return [p for p in profiles if _has_bible(db, p)]


def active_bible_row(db: Session, tenant_id: uuid.UUID) -> ChannelProfile | None:
    row = db.execute(
        select(ChannelProfile).where(
            ChannelProfile.tenant_id == tenant_id,
            ChannelProfile.style_bible_active.is_(True),
        )
    ).scalar_one_or_none()
    if row is not None and _has_bible(db, row):
        return row
    return None


def load_active_bible(db: Session, tenant_id: uuid.UUID) -> dict[str, Any] | None:
    row = active_bible_row(db, tenant_id)
    return serialize_bible(db, row) if row is not None else None


def load_channel_bible(
    db: Session, tenant_id: uuid.UUID, channel_profile_id: uuid.UUID | None, *, version: int | None = None
) -> dict[str, Any] | None:
    """Load the versioned style bible from a specific `ChannelProfile` (if present), else None."""
    if channel_profile_id is None:
        return None
    profile = channels.owned(db, tenant_id, channel_profile_id)
    if profile is None:
        return None
    try:
        return serialize_bible(db, profile, version=version)
    except KeyError:
        return None


def activate_bible(db: Session, tenant_id: uuid.UUID, target: ChannelProfile) -> ChannelProfile:
    """Mark `target.style_bible_active = True` and clear it on every other profile for this tenant."""
    now = utcnow()
    rows = db.execute(select(ChannelProfile).where(ChannelProfile.tenant_id == tenant_id)).scalars().all()
    for row in rows:
        want = row.id == target.id
        if bool(row.style_bible_active) != want:
            row.style_bible_active = want
            row.updated_at = now
    db.commit()
    db.refresh(target)
    return target


def create_bible(
    db: Session,
    tenant_id: uuid.UUID,
    name: str,
    *,
    style_id: str | None = None,
    config: dict[str, Any] | None = None,
    activate: bool = False,
    channel_profile_id: uuid.UUID | None = None,
) -> ChannelProfile:
    """Create a new versioned style bible on a `ChannelProfile` (or attach to an existing one)."""
    raw = coerce_style_bible_input(config)
    if style_id:
        raw = seed_for_style(style_id, raw)
    bible = StyleBible.model_validate(raw)

    if channel_profile_id is not None:
        profile = channels.owned(db, tenant_id, channel_profile_id, lock=True)
        if profile is None:
            raise KeyError("channel profile not found")
        cur_cfg = channels.ChannelConfig.model_validate(channels.current_version(db, profile).config)
        updated_cfg = cur_cfg.model_copy(update={"style_bible": bible})
        channels.update(db, profile, config=updated_cfg)
    else:
        slug = slug_for_name(name)
        ch_cfg = channels.ChannelConfig(style_bible=bible)
        profile = channels.create(db, tenant_id, slug, name, ch_cfg, youtube_channel_id=None)

    db.commit()
    db.refresh(profile)
    if activate:
        profile = activate_bible(db, tenant_id, profile)
    return profile


def edit_bible(
    db: Session,
    tenant_id: uuid.UUID,
    profile: ChannelProfile,
    *,
    name: str | None = None,
    config: dict[str, Any] | None = None,
    replace: bool = False,
    rewrite_for_style: str | None = None,
) -> ChannelProfile:
    """Write a new immutable `ChannelProfileVersion` with the updated `StyleBible`."""
    cur_ver = channels.current_version(db, profile)
    cur_ch = channels.ChannelConfig.model_validate(cur_ver.config)
    cur_bible = cur_ch.style_bible or StyleBible()

    new_ch_cfg: channels.ChannelConfig | None = None
    if config or replace or rewrite_for_style:
        patch = coerce_style_bible_input(config)
        merged = patch if replace else {**cur_bible.model_dump(mode="json"), **patch}
        if rewrite_for_style:
            merged = seed_for_style(rewrite_for_style, merged)
        next_bible = StyleBible.model_validate(merged)
        new_ch_cfg = cur_ch.model_copy(update={"style_bible": next_bible})

    channels.update(db, profile, name=name, config=new_ch_cfg)
    db.commit()
    db.refresh(profile)
    return profile


def delete_bible(db: Session, tenant_id: uuid.UUID, profile: ChannelProfile) -> dict[str, Any]:
    """Remove a style bible from its `ChannelProfile` (deleting an unreferenced bible-only profile)."""
    snapshot = serialize_bible(db, profile)
    profile.style_bible_active = False
    cur_ch = channels.ChannelConfig.model_validate(channels.current_version(db, profile).config)
    cleared = cur_ch.model_copy(update={"style_bible": None})
    channels.update(db, profile, config=cleared)
    db.commit()
    return snapshot


def ensure_default_channel(db: Session, tenant_id: uuid.UUID) -> ChannelProfile:
    """Return the active style-bible channel profile, any existing tenant channel, or create a default one."""
    active = active_bible_row(db, tenant_id)
    if active is not None:
        return active
    existing = db.execute(
        select(ChannelProfile)
        .where(ChannelProfile.tenant_id == tenant_id)
        .order_by(ChannelProfile.created_at.asc())
        .limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    profile = channels.create(
        db,
        tenant_id,
        slug="default-film-channel",
        name="Default Film Channel",
        config=channels.ChannelConfig(style_bible=StyleBible()),
        youtube_channel_id=None,
    )
    db.flush()
    return profile


def director_prompt_block(bible: dict[str, Any] | StyleBible | None) -> str:
    """Compact rule block injected into director planning and shot stages when an active bible exists."""
    if not bible:
        return ""
    parsed = parse_style_bible(bible)
    name = bible.get("name", "Active Style Bible") if isinstance(bible, dict) else "Active Style Bible"
    version = bible.get("version", 1) if isinstance(bible, dict) else 1
    lines = [
        f"ACTIVE STYLE BIBLE ({name}, v{version}" + (f", style={parsed.style_id}" if parsed.style_id else "") + "):",
        f"- Format: {parsed.width}x{parsed.height} @ {parsed.fps}fps, "
        f"voiceover={'on' if parsed.voiceover else 'off (text-on-screen only)'}, "
        f"letterbox={parsed.letterbox_px}px.",
        f"- Look: {parsed.look} Lighting: {parsed.lighting} "
        f"Perspective: {parsed.camera_perspective}. Lines: {parsed.line_style}. "
        f"Palette: {parsed.palette}.",
        f"- Characters: {parsed.protagonist} Secondary: {parsed.secondary_character}",
        f"- Text rules: font={parsed.font}, max {parsed.narrator_max_words} words per "
        f"narrator line ({parsed.narrator_position}, {parsed.text_transition}).",
        f"- Pacing: calm shots {parsed.calm_shot_min_s}-{parsed.calm_shot_max_s}s, "
        f"montage shots ~{parsed.montage_shot_s}s.",
        f"- Camera: default={parsed.lens}; emotional={parsed.emotional_move}; objects={parsed.object_cuts}.",
        f"- Sound: procedural_sfx_only={parsed.procedural_sfx_only}, cues={', '.join(parsed.sfx_cues)}.",
        f"- Title card: final {parsed.title_card_duration_s}s ({parsed.title_card_reveal}, "
        f"fade to {parsed.title_card_end_fade}).",
        f"- HUD: counter={parsed.hud_counter}.",
    ]
    if parsed.avoid:
        lines.append(f"- Avoid: {', '.join(parsed.avoid)}.")
    if parsed.notes:
        lines.append(f"- Extra direction: {parsed.notes}")
    return "\n".join(lines)
