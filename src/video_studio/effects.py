"""FilmFusion effects: the effects pack, per-job effect planning and the ffmpeg filter graph that applies it.

The pack (built by scripts/effects_pack.py, mounted at VS_EFFECTS_DIR) holds transitions, film/VHS overlays,
SFX, music, LUTs and fonts with a provenance manifest. Effects are optional: with no pack configured, or with a
file missing or not matching its manifest size/sha256, the render still succeeds without that effect and a
warning is logged. If ffmpeg still rejects the effects, the pipeline drops them and renders once more without.

Flow: a template's `EffectsSpec` lists candidate asset ids -> `plan_effects` picks concrete assets and timings
with an RNG seeded by the job, so a job always gets the same look but two jobs differ -> the plan is stored in
the timeline (`Timeline.effects`) -> `render` resolves the files (`usable_effects`) and adds the graph built by
`video_graph` / `audio_graph`.
"""

import hashlib
import json
import logging
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_studio.beats import BeatError, beat_times, snap_cuts
from video_studio.timeline import (
    Blend,
    CutFx,
    EffectAsset,
    Effects,
    LutFx,
    MusicFx,
    OverlayFx,
    Provenance,
    SfxFx,
    Timeline,
    TransitionFx,
)

log = logging.getLogger(__name__)

# How far a scene cut may move to reach a beat (seconds). Cuts with no beat in reach stay where they are.
BEAT_SNAP_S = 0.25

MANIFEST_NAME = "effects-manifest.json"
SOURCE = "filmfusion-2024"
BUNDLED_AUDIO_SOURCE = "video-studio-bundled-audio"
BUNDLED_AUDIO_DIR = Path(__file__).resolve().parent / "assets" / "bundled_audio"
BUNDLED_MUSIC_ID = "music-bundled-ambient-pulse"
BUNDLED_WHOOSH_ID = "sfx-bundled-whoosh"
BUNDLED_INTRO_ID = "sfx-bundled-intro"
Kind = Literal["transition", "overlay", "sfx", "music", "lut", "font"]
NEUTRAL = {"screen": "black", "multiply": "white", "overlay": "0x808080"}


# --- pack manifest -------------------------------------------------------------------------------------------


class PackAsset(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str
    kind: Kind
    path: str
    source: str
    sha256: str
    size_bytes: int
    license: str
    duration_ms: int | None = None
    blend: Blend | None = None
    still: bool = False
    tags: list[str] = []
    sfx: str | None = None


class Manifest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: Literal[1]
    license: str
    assets: list[PackAsset]


@dataclass
class Library:
    root: Path
    manifest: Manifest
    by_id: dict[str, PackAsset] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.by_id = {a.id: a for a in self.manifest.assets}

    def usable(self, asset_id: str, kind: Kind) -> PackAsset | None:
        """The asset if the manifest lists it with that kind and its file is intact (size, sha256); warns otherwise."""
        asset = self.by_id.get(asset_id)
        if asset is None or asset.kind != kind:
            log.warning("effects: %s %s is not in the pack manifest; skipped", kind, asset_id)
            return None
        problem = file_problem(self.root / asset.path, asset.sha256, asset.size_bytes)
        if problem:
            log.warning("effects: %s file %s %s; skipped", asset_id, asset.path, problem)
            return None
        return asset


def file_problem(path: Path, sha256: str, size_bytes: int | None = None) -> str | None:
    """Why `path` is not the pack file the manifest describes, or None when it is. Checks existence, then size,
    then the sha256. Re-read the bytes on each check: a mutable pack file can change without
    changing its size or timestamp, particularly on filesystems with coarse timestamp resolution."""
    try:
        st = path.stat()
    except OSError:
        return "is missing"
    if not path.is_file():
        return "is missing"
    if size_bytes is not None and st.st_size != size_bytes:
        return f"is {st.st_size} bytes, manifest says {size_bytes}"
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return "is unreadable"
    if digest.hexdigest() != sha256:
        return "does not match the manifest checksum"
    return None


_LIBRARIES: dict[tuple[str, int], Library] = {}


def load_library(effects_dir: Path | None) -> Library | None:
    """The pack at `effects_dir`, or None (effects off) when unset, missing or unreadable."""
    if effects_dir is None:
        return None
    manifest_path = Path(effects_dir) / MANIFEST_NAME
    try:
        key = (str(manifest_path.resolve()), manifest_path.stat().st_mtime_ns)
    except OSError:
        log.warning("effects: no pack manifest at %s; rendering without effects", manifest_path)
        return None
    if key not in _LIBRARIES:
        try:
            manifest = Manifest.model_validate(json.loads(manifest_path.read_text()))
        except (OSError, ValueError, ValidationError) as exc:
            log.warning("effects: unreadable pack manifest %s (%s); rendering without effects", manifest_path, exc)
            return None
        _LIBRARIES.clear()
        _LIBRARIES[key] = Library(Path(effects_dir), manifest)
    return _LIBRARIES[key]


# --- template settings ---------------------------------------------------------------------------------------


class OverlayLayer(BaseModel, frozen=True):
    """One texture layer: one of `choices` is picked per job."""

    choices: list[str] = Field(min_length=1)
    opacity: float = Field(gt=0, le=1)
    blend: Blend | None = Field(default=None, description="Override the pack's blend mode for this asset")


class EffectsSpec(BaseModel, frozen=True):
    """Per-template effect settings. Every list holds candidate pack ids; the job's seed picks among them."""

    transitions: list[str] = []
    transition_opacity: float = Field(default=1.0, gt=0, le=1)
    transition_sfx: list[str] = Field(default=[], description="Sound for transitions that have none of their own")
    sfx_gain_db: float = Field(default=-10.0, ge=-40, le=6)
    intro_sfx: list[str] = Field(default=[], description="A hit at the very start")
    overlays: list[OverlayLayer] = Field(default=[], max_length=3)
    luts: list[str] = []
    lut_strength: float = Field(default=1.0, gt=0, le=1)
    fonts: list[str] = Field(default=[], description="Caption font; the bundled DejaVu font when empty or missing")
    music: list[str] = []
    music_gain_db: float = Field(default=-20.0, ge=-40, le=0)
    duck: bool = True

    def asset_ids(self) -> set[str]:
        ids = {*self.transitions, *self.transition_sfx, *self.intro_sfx, *self.luts, *self.fonts, *self.music}
        for layer in self.overlays:
            ids.update(layer.choices)
        return ids


# --- planning ------------------------------------------------------------------------------------------------


def _rng(seed: str) -> random.Random:
    return random.Random(int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big"))  # noqa: S311


def load_bundled_audio_library() -> Library | None:
    """Load the shipped CC0 fallback audio pack (music bed + transition SFX) when present and intact."""
    if not (BUNDLED_AUDIO_DIR / MANIFEST_NAME).is_file():
        return None
    return load_library(BUNDLED_AUDIO_DIR)


def _fx_asset(a: PackAsset, *, source_override: str | None = None) -> EffectAsset:
    return EffectAsset(
        id=a.id,
        kind=a.kind,
        path=a.path,
        sha256=a.sha256,
        duration_ms=a.duration_ms,
        provenance=Provenance(
            source=source_override or (a.source if a.source == BUNDLED_AUDIO_SOURCE else SOURCE),
            license=a.license,
            url=None,
            author=None,
        ),
    )


def plan_bundled_audio_effects(
    spec: EffectsSpec | None,
    seed: str,
    cuts_ms: list[int],
    duration_ms: int,
    *,
    min_sfx_gap_ms: int = 600,
) -> Effects | None:
    """Fallback audio plan using the bundled CC0 music bed + transition SFX with ducking under narration."""
    if spec is None or not (spec.music or spec.transition_sfx or spec.intro_sfx):
        return None
    library = load_bundled_audio_library()
    if library is None:
        return None
    rng = _rng(f"bundled:{seed}")
    used: dict[str, PackAsset] = {}
    sfx: list[SfxFx] = []

    if spec.intro_sfx:
        intro = library.usable(BUNDLED_INTRO_ID, "sfx") or library.usable(BUNDLED_WHOOSH_ID, "sfx")
        if intro and intro.duration_ms:
            used[intro.id] = intro
            sfx.append(
                SfxFx(
                    asset_id=intro.id,
                    start_ms=0,
                    duration_ms=min(intro.duration_ms, max(1, duration_ms)),
                    gain_db=spec.sfx_gain_db,
                )
            )

    if spec.transition_sfx and cuts_ms:
        whoosh = library.usable(BUNDLED_WHOOSH_ID, "sfx")
        if whoosh and whoosh.duration_ms:
            last_sfx_start = -min_sfx_gap_ms
            for cut in cuts_ms:
                if cut <= 0 or cut >= duration_ms:
                    continue
                dur = min(whoosh.duration_ms, duration_ms - cut)
                start = max(0, cut - dur // 2)
                if start - last_sfx_start < min_sfx_gap_ms:
                    continue
                used[whoosh.id] = whoosh
                sfx.append(
                    SfxFx(
                        asset_id=whoosh.id,
                        start_ms=start,
                        duration_ms=min(whoosh.duration_ms, max(1, duration_ms - start)),
                        gain_db=spec.sfx_gain_db,
                    )
                )
                last_sfx_start = start

    music: MusicFx | None = None
    if spec.music:
        bed = library.usable(BUNDLED_MUSIC_ID, "music")
        if bed and bed.duration_ms:
            used[bed.id] = bed
            room = max(bed.duration_ms - duration_ms - 1000, 0) // 1000
            music = MusicFx(
                asset_id=bed.id,
                offset_ms=rng.randint(0, room) * 1000,
                gain_db=spec.music_gain_db,
                duck=spec.duck,
            )

    if not (sfx or music):
        return None
    return Effects(
        seed=seed,
        assets=[_fx_asset(used[i], source_override=BUNDLED_AUDIO_SOURCE) for i in sorted(used)],
        sfx=sfx,
        music=music,
    )


def supplement_missing_audio_effects(
    effects: Effects | None,
    spec: EffectsSpec | None,
    seed: str,
    cuts_ms: list[int],
    duration_ms: int,
) -> Effects | None:
    """Fill in bundled CC0 music/SFX when a pack lacked requested audio assets (or when the pack was missing)."""
    if spec is None:
        return effects
    if effects is None:
        return plan_bundled_audio_effects(spec, seed, cuts_ms, duration_ms)
    need_music = bool(spec.music) and effects.music is None
    need_sfx = bool(spec.transition_sfx or spec.intro_sfx) and not effects.sfx
    if not (need_music or need_sfx):
        return effects
    partial_spec = EffectsSpec(
        music=spec.music if need_music else [],
        music_gain_db=spec.music_gain_db,
        duck=spec.duck,
        transition_sfx=spec.transition_sfx if need_sfx else [],
        intro_sfx=spec.intro_sfx if need_sfx else [],
        sfx_gain_db=spec.sfx_gain_db,
    )
    fallback = plan_bundled_audio_effects(partial_spec, seed, cuts_ms, duration_ms)
    if fallback is None:
        return effects
    assets_by_id = {a.id: a for a in effects.assets}
    for a in fallback.assets:
        assets_by_id.setdefault(a.id, a)
    return effects.model_copy(
        update={
            "assets": list(assets_by_id.values()),
            "music": effects.music or fallback.music,
            "sfx": list(effects.sfx) if effects.sfx else list(fallback.sfx),
        }
    )


def plan_effects(
    spec: EffectsSpec | None, library: Library | None, seed: str, cuts_ms: list[int], duration_ms: int
) -> Effects | None:
    """Pick concrete effects for one job. Same (spec, pack, seed, cuts) -> same plan.

    `cuts_ms` are the scene boundaries (start of every visual clip after the first).
    """
    if spec is None or library is None:
        return None
    rng = _rng(seed)
    used: dict[str, PackAsset] = {}

    def pick(ids: list[str], kind: Kind, avoid: str | None = None) -> PackAsset | None:
        pool = [a for a in (library.usable(i, kind) for i in ids) if a is not None]
        if avoid and len(pool) > 1:
            pool = [a for a in pool if a.id != avoid]
        if not pool:
            return None
        chosen = rng.choice(pool)
        used[chosen.id] = chosen
        return chosen

    transitions: list[TransitionFx] = []
    sfx: list[SfxFx] = []
    intro = pick(spec.intro_sfx, "sfx")
    if intro and intro.duration_ms:
        sfx.append(
            SfxFx(
                asset_id=intro.id,
                start_ms=0,
                duration_ms=min(intro.duration_ms, duration_ms),
                gain_db=spec.sfx_gain_db,
            )
        )
    last_end, last_id = 0, None
    for cut in cuts_ms:
        t = pick(spec.transitions, "transition", avoid=last_id)
        if t is None or not t.duration_ms or t.blend not in NEUTRAL:
            continue
        dur = min(t.duration_ms, duration_ms)
        start = min(max(cut - dur // 2, 0), duration_ms - dur)
        if start < last_end:
            continue  # scenes shorter than a transition: skip rather than stack two
        transitions.append(
            TransitionFx(asset_id=t.id, start_ms=start, duration_ms=dur, blend=t.blend, opacity=spec.transition_opacity)
        )
        last_end, last_id = start + dur, t.id
        sound = library.usable(t.sfx, "sfx") if t.sfx else pick(spec.transition_sfx, "sfx")
        if sound and sound.duration_ms:
            used[sound.id] = sound
            sfx.append(
                SfxFx(
                    asset_id=sound.id,
                    start_ms=start,
                    duration_ms=min(sound.duration_ms, duration_ms - start),
                    gain_db=spec.sfx_gain_db,
                )
            )

    overlays: list[OverlayFx] = []
    for layer in spec.overlays:
        o = pick(layer.choices, "overlay")
        if o and (layer.blend or o.blend):
            overlays.append(
                OverlayFx(asset_id=o.id, blend=layer.blend or o.blend, opacity=layer.opacity, still=o.still)
            )

    lut = pick(spec.luts, "lut")
    font = pick(spec.fonts, "font")
    music_asset = pick(spec.music, "music")
    music = None
    if music_asset and music_asset.duration_ms:
        # Start somewhere different in the track for each job, on a whole second, leaving room for the video.
        room = max(music_asset.duration_ms - duration_ms - 1000, 0) // 1000
        music = MusicFx(
            asset_id=music_asset.id,
            offset_ms=rng.randint(0, room) * 1000,
            gain_db=spec.music_gain_db,
            duck=spec.duck,
        )
    if not (transitions or overlays or sfx or music or lut or font):
        return None
    referenced = {
        *(t.asset_id for t in transitions),
        *(o.asset_id for o in overlays),
        *(x.asset_id for x in sfx),
        *([music.asset_id] if music else []),
        *([lut.id] if lut else []),
        *([font.id] if font else []),
    }
    return Effects(
        seed=seed,
        assets=[_fx_asset(used[i]) for i in sorted(referenced)],
        transitions=transitions,
        overlays=overlays,
        sfx=sfx,
        music=music,
        lut=LutFx(asset_id=lut.id, strength=spec.lut_strength) if lut else None,
        caption_font=font.id if font else None,
    )


def _resolve_effect_path(rel_path: str, root: Path | None, fallback_root: Path | None = None) -> Path | None:
    """Locate an effect asset under `root`, then `fallback_root`, then the bundled CC0 audio pack."""
    for base in (root, fallback_root, BUNDLED_AUDIO_DIR if BUNDLED_AUDIO_DIR.is_dir() else None):
        if base is None:
            continue
        candidate = base / rel_path
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def usable_effects(effects: Effects | None, root: Path | None, fallback_root: Path | None = None) -> Effects | None:
    """Drop missing or corrupt effects under `root` (or `fallback_root` / bundled audio); return None if none left."""
    if effects is None:
        return None
    has_bundled = any(a.provenance.source == BUNDLED_AUDIO_SOURCE for a in effects.assets)
    if root is None and fallback_root is None and not has_bundled:
        log.warning("effects: timeline has effects but VS_EFFECTS_DIR is not set; rendering without them")
        return None
    present = set()
    for a in effects.assets:
        resolved = _resolve_effect_path(a.path, root, fallback_root)
        problem = "is missing" if resolved is None else file_problem(resolved, a.sha256)
        if problem:
            log.warning("effects: %s file %s %s; rendering without it", a.id, a.path, problem)
        else:
            present.add(a.id)
    kept = effects.model_copy(
        update={
            "assets": [a for a in effects.assets if a.id in present],
            "transitions": [t for t in effects.transitions if t.asset_id in present],
            "overlays": [o for o in effects.overlays if o.asset_id in present],
            "sfx": [x for x in effects.sfx if x.asset_id in present],
            "music": effects.music if effects.music and effects.music.asset_id in present else None,
            "lut": effects.lut if effects.lut and effects.lut.asset_id in present else None,
            "caption_font": effects.caption_font if effects.caption_font in present else None,
        }
    )
    if not (kept.transitions or kept.overlays or kept.sfx or kept.music or kept.lut or kept.caption_font):
        return None
    return Effects.model_validate(kept.model_dump())


# --- filter graph --------------------------------------------------------------------------------------------


def filter_path(path: Path) -> str:
    """Escape a file path for use as an unquoted filter option value inside a filtergraph: first the option
    level (\\ ' :), then the graph level (\\ ' [ ] , ;). Do not wrap the result in quotes."""
    value = str(path)
    for ch in ("\\", "'", ":"):
        value = value.replace(ch, "\\" + ch)
    for ch in ("\\", "'", "[", "]", ",", ";"):
        value = value.replace(ch, "\\" + ch)
    return value


def _frame(ms: int, fps: int) -> int:
    return round(ms * fps / 1000)


@dataclass
class Graph:
    """ffmpeg inputs and filter chains to append to the final composite."""

    inputs: list[str] = field(default_factory=list)
    filters: list[str] = field(default_factory=list)
    count: int = 0  # inputs added

    def add_input(self, *args: str) -> int:
        self.inputs += ["-threads", "1", *args]
        self.count += 1
        return self.count - 1


def _asset_file(fx: Effects, asset_id: str, root: Path | None, fallback_root: Path | None = None) -> Path:
    rel = fx.asset(asset_id).path
    resolved = _resolve_effect_path(rel, root, fallback_root)
    if resolved is not None:
        return resolved
    base = root if root is not None else fallback_root
    assert base is not None
    return base / rel


def video_graph(
    tl: Timeline,
    fx: Effects,
    root: Path | None,
    in_label: str,
    first_input: int,
    graph: Graph,
    *,
    fallback_root: Path | None = None,
) -> str:
    """Grade, transitions and overlays on `in_label`; returns the output label (yuv420p)."""
    w, h, fps = tl.width, tl.height, tl.fps
    total = _frame(tl.duration_ms, fps)
    norm = f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"
    retime = f"setpts=N/({fps}*TB)"
    f = graph.filters
    f.append(f"[{in_label}]{retime},format=gbrp[fx0]")
    cur = "fx0"
    if fx.lut:
        lut = f"lut3d=file={filter_path(_asset_file(fx, fx.lut.asset_id, root, fallback_root))}:interp=tetrahedral"
        if fx.lut.strength >= 1:
            f.append(f"[{cur}]{lut}[fxl]")
        else:
            f.append(
                f"[{cur}]split[fxo][fxg];[fxg]{lut}[fxgl];[fxgl][fxo]blend=all_mode=normal:all_opacity={fx.lut.strength:.3f}[fxl]"
            )
        cur = "fxl"

    groups: dict[tuple[str, float], list[TransitionFx]] = {}
    for t in sorted(fx.transitions, key=lambda t: t.start_ms):
        groups.setdefault((t.blend, t.opacity), []).append(t)
    for g, ((blend, opacity), items) in enumerate(groups.items()):
        neutral = NEUTRAL[blend]
        segs: list[str] = []
        cursor = 0
        for i, t in enumerate(items):
            start = _frame(t.start_ms, fps)
            n = max(_frame(t.start_ms + t.duration_ms, fps) - start, 1)
            if start > cursor:
                f.append(
                    f"color=c={neutral}:s={w}x{h}:r={fps},trim=end_frame={start - cursor},format=yuv420p[tg{g}f{i}]"
                )
                segs.append(f"[tg{g}f{i}]")
            idx = first_input + graph.add_input("-i", str(_asset_file(fx, t.asset_id, root, fallback_root)))
            f.append(
                f"[{idx}:v]{norm},format=yuv420p,tpad=stop={n}:color={neutral},trim=end_frame={n},"
                f"setpts=PTS-STARTPTS[tg{g}c{i}]"
            )
            segs.append(f"[tg{g}c{i}]")
            cursor = start + n
        if total > cursor:
            f.append(f"color=c={neutral}:s={w}x{h}:r={fps},trim=end_frame={total - cursor},format=yuv420p[tg{g}e]")
            segs.append(f"[tg{g}e]")
        f.append(f"{''.join(segs)}concat=n={len(segs)}:v=1:a=0,{retime},format=gbrp[tg{g}]")
        f.append(f"[{cur}][tg{g}]blend=all_mode={blend}:all_opacity={opacity:.3f}[fxt{g}]")
        cur = f"fxt{g}"

    for i, o in enumerate(fx.overlays):
        path = str(_asset_file(fx, o.asset_id, root, fallback_root))
        if o.still:
            idx = first_input + graph.add_input("-loop", "1", "-framerate", str(fps), "-i", path)
        else:
            idx = first_input + graph.add_input("-stream_loop", "-1", "-i", path)
        chain = f"[{idx}:v]{norm},trim=end_frame={total},{retime}"
        enable = ""
        if o.start_ms is not None or o.duration_ms is not None:
            s_sec = (o.start_ms or 0) / 1000.0
            if o.duration_ms is not None:
                e_sec = s_sec + o.duration_ms / 1000.0
                enable = f":enable='between(t,{s_sec:.3f},{e_sec:.3f})'"
            else:
                enable = f":enable='gte(t,{s_sec:.3f})'"
        if o.blend == "alpha":
            f.append(f"{chain},format=gbrap,colorchannelmixer=aa={o.opacity:.3f}[ov{i}]")
            f.append(f"[{cur}][ov{i}]overlay=format=gbrp:eof_action=pass{enable}[fxo{i}]")
        else:
            f.append(f"{chain},format=gbrp[ov{i}]")
            f.append(f"[{cur}][ov{i}]blend=all_mode={o.blend}:all_opacity={o.opacity:.3f}{enable}[fxo{i}]")
        cur = f"fxo{i}"
    f.append(f"[{cur}]format=yuv420p[fxv]")
    return "fxv"


def has_video(fx: Effects) -> bool:
    return bool(fx.lut or fx.transitions or fx.overlays)


def has_audio(fx: Effects) -> bool:
    return bool(fx.sfx or fx.music)


def _music_duration_ms(asset: EffectAsset, file_path: Path) -> int | None:
    if asset.duration_ms is not None:
        return asset.duration_ms
    if not file_path.is_file() or file_path.is_symlink():
        return None
    try:
        import wave

        with wave.open(str(file_path), "rb") as wf:
            rate = wf.getframerate()
            if rate > 0:
                return round(wf.getnframes() * 1000 / rate)
    except (OSError, wave.Error, EOFError) as exc:
        log.debug("wav duration probe skipped for %s: %s", file_path.name, exc)
    try:
        from video_studio.render import probe

        info = probe(file_path)
        dur = float((info.get("format") or {}).get("duration") or 0.0)
        if dur > 0:
            return round(dur * 1000)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        log.debug("ffprobe duration probe failed for %s: %s", file_path.name, exc)
    return None


def audio_graph(
    tl: Timeline,
    fx: Effects,
    root: Path | None,
    speech: str,
    first_input: int,
    graph: Graph,
    *,
    fallback_root: Path | None = None,
) -> str:
    """Mix SFX and a (ducked) music bed under `speech`; returns the mixed label (44.1 kHz stereo)."""
    f = graph.filters
    total_s = tl.duration_ms / 1000
    fmt = "aresample=44100,aformat=channel_layouts=stereo"
    music = fx.music
    duck = bool(music and music.duck)
    if duck:
        f.append(f"[{speech}]asplit=2[spm][sps]")
        speech = "spm"
    labels = [f"[{speech}]"]
    for i, x in enumerate(fx.sfx):
        idx = first_input + graph.add_input("-i", str(_asset_file(fx, x.asset_id, root, fallback_root)))
        f.append(
            f"[{idx}:a]{fmt},atrim=0:{x.duration_ms / 1000:.3f},adelay={x.start_ms}|{x.start_ms},"
            f"volume={x.gain_db}dB[sx{i}]"
        )
        labels.append(f"[sx{i}]")
    if music:
        path = str(_asset_file(fx, music.asset_id, root, fallback_root))
        music_asset = fx.asset(music.asset_id)
        music_dur_ms = _music_duration_ms(music_asset, Path(path))
        loop_args = (
            ["-stream_loop", "-1"]
            if music_dur_ms is not None and music_dur_ms < tl.duration_ms + music.offset_ms
            else []
        )
        idx = first_input + graph.add_input(
            *loop_args, "-ss", f"{music.offset_ms / 1000:.3f}", "-t", f"{total_s:.3f}", "-i", path
        )
        effective_gain_db = music.gain_db
        if music.relative_rms_db is not None:
            from video_studio.rms_mix import (
                RmsMixError,
                SpeechClipMixInput,
                compute_timeline_relative_music_gain_db,
            )
            from video_studio.timeline import AudioClip

            asset_by_id = {a.id: a for a in tl.assets}
            base_dir = fallback_root if fallback_root is not None else root
            speech_inputs: list[SpeechClipMixInput] = []
            for clip in tl.items:
                if not isinstance(clip, AudioClip):
                    continue
                asset = asset_by_id.get(clip.asset_id)
                if asset is None:
                    continue
                cand = Path(asset.path)
                if not cand.is_absolute() and base_dir is not None:
                    cand = base_dir / cand
                if cand.is_file() and not cand.is_symlink():
                    speech_inputs.append(
                        SpeechClipMixInput(
                            path=cand,
                            start_ms=clip.start_ms,
                            duration_ms=clip.duration_ms,
                            gain_db=clip.gain_db,
                        )
                    )
            try:
                effective_gain_db = compute_timeline_relative_music_gain_db(
                    speech_inputs,
                    Path(path),
                    relative_db=music.relative_rms_db,
                    music_offset_ms=music.offset_ms,
                    timeline_duration_ms=tl.duration_ms,
                    loop_music=bool(loop_args),
                )
            except RmsMixError:
                effective_gain_db = music.relative_rms_db
        fade_out = max(total_s - 1.5, 0)
        f.append(
            f"[{idx}:a]{fmt},volume={effective_gain_db:.2f}dB,afade=t=in:d=0.6,afade=t=out:st={fade_out:.3f}:d=1.5[mus]"
        )
        if duck:
            f.append("[mus][sps]sidechaincompress=threshold=0.02:ratio=8:attack=15:release=350[musd]")
            labels.append("[musd]")
        else:
            labels.append("[mus]")
    f.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0,alimiter=limit=0.95:level=0[fxa]")
    return "fxa"


def _snap_transition_effects(fx: Effects, remap: dict[int, int], duration_ms: int) -> Effects:
    """Anchor a pack window to the nearest original cut inside it; preserve time-authored effects elsewhere."""
    starts = {}
    transitions = []
    for transition in fx.transitions:
        start = transition.start_ms
        end = start + transition.duration_ms
        anchor = min(remap, key=lambda cut: abs(2 * cut - start - end))
        if start <= anchor < end:
            start = min(max(0, start + remap[anchor] - anchor), duration_ms - transition.duration_ms)
            starts[transition.start_ms] = start
        transitions.append(transition.model_copy(update={"start_ms": start}))
    sounds = []
    for sound in fx.sfx:
        # plan_effects places the accent at the start of its transition. Keep the opening sound anchored at zero.
        start = starts.get(sound.start_ms, sound.start_ms) if sound.start_ms else 0
        sounds.append(
            sound.model_copy(update={"start_ms": start, "duration_ms": min(sound.duration_ms, duration_ms - start)})
        )
    return fx.model_copy(update={"transitions": transitions, "sfx": sounds})


def beat_snapped_timeline(
    tl: Timeline, fx: Effects | None, root: Path | None, fallback_root: Path | None = None
) -> Timeline:
    """Opt-in (Effects.beat_sync): move each scene cut onto a beat of the music bed, within BEAT_SNAP_S.

    A scene boundary and the transition mark on it move together. `fx` is the usable effects (see usable_effects).
    Returns `tl` unchanged when the job did not ask for it, there is no music, the scenes are not back to back, or
    the track cannot be read: the video is still made, with the cuts where the job put them."""
    if fx is None or (root is None and fallback_root is None) or not fx.beat_sync or fx.music is None:
        return tl
    visuals = tl.visuals()
    if len(visuals) < 2 or any(
        a.start_ms + a.duration_ms != b.start_ms for a, b in zip(visuals, visuals[1:], strict=False)
    ):
        return tl
    try:
        beats = beat_times(_asset_file(fx, fx.music.asset_id, root, fallback_root))
    except BeatError as exc:
        log.warning("beat sync: %s; cuts stay where they are", exc)
        return tl
    offset = fx.music.offset_ms / 1000
    beats = [b - offset for b in beats if b >= offset]  # the bed starts `offset` into its track, at time 0
    old_ms = [v.start_ms for v in visuals[1:]]
    new_ms = [round(s * 1000) for s in snap_cuts([c / 1000 for c in old_ms], beats, max_shift=BEAT_SNAP_S)]
    if new_ms == old_ms:
        return tl
    if not all(0 < m < tl.duration_ms for m in new_ms) or any(b <= a for a, b in zip(new_ms, new_ms[1:], strict=False)):
        return tl
    starts = [visuals[0].start_ms, *new_ms]
    ends = [*new_ms, visuals[-1].start_ms + visuals[-1].duration_ms]
    moved = {id(v): (s, e - s) for v, s, e in zip(visuals, starts, ends, strict=True)}
    items = []
    for item in tl.items:
        if id(item) in moved:
            start, duration = moved[id(item)]
            item = item.model_copy(update={"start_ms": start, "duration_ms": duration})
        items.append(item)
    remap = dict(zip(old_ms, new_ms, strict=True))
    cuts = [c.model_copy(update={"at_ms": remap.get(c.at_ms, c.at_ms)}) for c in tl.cuts]
    synced = _snap_transition_effects(fx, remap, tl.duration_ms)
    # A wide original overlay can span two cuts. If snapping separates them, cover the newly exposed cut.
    assigned = {c.at_ms for c in cuts}
    for before, after in remap.items():
        if after not in assigned and fx.covers_cut(before) and not synced.covers_cut(after):
            cuts.append(CutFx(at_ms=after, name="motion-dissolve"))
    data = tl.model_dump(mode="json")
    data["effects"] = synced.model_dump(mode="json")
    data["items"] = [i.model_dump(mode="json") for i in items]
    data["cuts"] = [c.model_dump(mode="json") for c in cuts]
    try:
        return Timeline.model_validate(data)
    except ValidationError as exc:
        log.warning("beat sync: the snapped timeline was refused (%s); cuts stay where they are", str(exc)[:200])
        return tl


def font_path(fx: Effects | None, root: Path | None, fallback_root: Path | None = None) -> Path | None:
    if fx is None or (root is None and fallback_root is None) or fx.caption_font is None:
        return None
    return _asset_file(fx, fx.caption_font, root, fallback_root)
