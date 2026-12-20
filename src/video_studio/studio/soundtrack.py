"""Apply selected, verified effects-pack sounds to a Studio render without a paid provider."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio import effects
from video_studio.config import Settings
from video_studio.render import RenderError, _ffmpeg, _run
from video_studio.studio.render import verify
from video_studio.timeline import EffectAsset, Effects, MusicFx, Provenance, SfxFx, Timeline

_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$"


class SoundCue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(pattern=_ID)
    start_ms: int = Field(ge=0, le=10_800_000)
    gain_db: float = Field(default=-18, ge=-40, le=0)


class Soundtrack(BaseModel):
    model_config = ConfigDict(extra="forbid")
    music_id: str | None = Field(default=None, pattern=_ID)
    music_gain_db: float = Field(default=-22, ge=-40, le=0)
    duck: bool = True
    cues: list[SoundCue] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def _has_sound(self):
        if self.music_id is None and not self.cues:
            raise ValueError("choose music or at least one sound cue")
        return self


def _inside(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise RenderError("an effects-pack file is outside the pack")
    return path


def catalog(settings: Settings, kind: Literal["music", "sfx"] | None = None, limit: int = 100) -> list[dict]:
    library = effects.load_library(settings.effects_dir)
    if library is None:
        return []
    result = []
    for asset in library.manifest.assets:
        if asset.kind not in ("music", "sfx") or (kind and asset.kind != kind):
            continue
        try:
            present = _inside(library.root, asset.path).is_file()
        except (OSError, RenderError):
            present = False
        result.append(
            {
                "id": asset.id,
                "kind": asset.kind,
                "duration_ms": asset.duration_ms,
                "license": asset.license,
                "tags": asset.tags,
                "file_present": present,
            }
        )
        if len(result) >= limit:
            break
    return result


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def mix(
    output: Path, settings: Settings, request: Soundtrack, duration_ms: int, width: int, height: int, timeout: int
) -> tuple[dict, dict]:
    """Mix a ducked music bed and timed sound cues into an existing video, then verify its streams."""
    library = effects.load_library(settings.effects_dir)
    if library is None:
        raise RenderError("the effects pack is not available")
    selected = {}

    def use(asset_id: str, kind: Literal["music", "sfx"]):
        asset = library.by_id.get(asset_id)
        if asset is None or asset.kind != kind or not asset.duration_ms:
            raise RenderError(f"the requested {kind} asset is unavailable or has no duration")
        path = _inside(library.root, asset.path)
        if not path.is_file() or path.stat().st_size != asset.size_bytes or _hash(path) != asset.sha256:
            raise RenderError("an effects-pack file changed")
        selected[asset.id] = asset
        return asset

    music = None
    if request.music_id:
        asset = use(request.music_id, "music")
        if asset.duration_ms < duration_ms:
            raise RenderError("the music track is shorter than the edited video")
        music = MusicFx(asset_id=asset.id, offset_ms=0, gain_db=request.music_gain_db, duck=request.duck)
    cues = []
    for cue in request.cues:
        asset = use(cue.asset_id, "sfx")
        if cue.start_ms >= duration_ms:
            raise RenderError("a sound cue starts after the video ends")
        cues.append(
            SfxFx(
                asset_id=asset.id,
                start_ms=cue.start_ms,
                duration_ms=min(asset.duration_ms, duration_ms - cue.start_ms),
                gain_db=cue.gain_db,
            )
        )
    assets = [
        EffectAsset(
            id=a.id,
            kind=a.kind,
            path=a.path,
            sha256=a.sha256,
            duration_ms=a.duration_ms,
            provenance=Provenance(source="configured-effects-pack", license=a.license),
        )
        for a in selected.values()
    ]
    planned = Effects(seed="studio-soundtrack", assets=assets, music=music, sfx=cues)
    graph = effects.Graph()
    timeline = Timeline(duration_ms=duration_ms, assets=[], items=[])
    label = effects.audio_graph(timeline, planned, library.root, "0:a", 1, graph)
    temp = output.with_name(output.stem + ".soundtrack-partial" + output.suffix)
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        "-i",
        str(output),
        *graph.inputs,
        "-filter_complex",
        ";".join(graph.filters),
        "-map",
        "0:v:0",
        "-map",
        f"[{label}]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-t",
        f"{duration_ms / 1000:.3f}",
        "-movflags",
        "+faststart",
        str(temp),
    ]
    try:
        _run(cmd, timeout)
        output_facts = verify(temp, duration_ms, True, True, (width, height))
        if any(_hash(_inside(library.root, a.path)) != a.sha256 for a in selected.values()):
            raise RenderError("an effects-pack file changed during mixing")
        temp.replace(output)
    finally:
        temp.unlink(missing_ok=True)
    provenance = {a.id: {"sha256": a.sha256, "license": a.license} for a in selected.values()}
    return (
        {
            "music": music.model_dump(mode="json") if music else None,
            "cues": [cue.model_dump(mode="json") for cue in cues],
            "assets": provenance,
        },
        output_facts,
    )
