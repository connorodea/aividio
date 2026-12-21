#!/usr/bin/env python3
"""Curate Connor's 2024 FilmFusion effects library into a render-ready effects pack.

    uv run python scripts/effects_pack.py [--source DIR] [--out DIR] [--manifest-copy FILE]

Reads the library read-only, then writes to --out:

    transitions/<id>.mp4   1080x1920, 30 fps, yuv420p, no audio (audio is split out to sfx/)
    overlays/<id>.mp4|png  1080x1920 loops (max 10 s) or RGBA stills
    sfx/<id>.wav           48 kHz stereo PCM
    music/<id>.m4a         48 kHz AAC, loudness-normalised
    luts/<id>.cube         copied byte for byte (validated)
    fonts/<id>.ttf|otf     copied byte for byte (validated with Pillow)
    effects-manifest.json  one provenance entry per asset (see docs/licenses/FILMFUSION_2024_ASSETS.md)

Sources are deduplicated by sha256 (duplicates are listed under `also_at`). Ids are stable: they come from the
kind and the file name, so a rebuild gives the same ids. Rebuilds skip assets whose source and recipe are
unchanged (`.build-cache.json` in the pack). The manifest holds no timestamps, so an unchanged library gives a
byte-identical manifest. Asset files never go into git; only the manifest copy does.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

LICENSE = "attested-by-owner-2026-10-24"
DEFAULT_SOURCE = Path("/Volumes/ToshibaODEA/FilmFusion-legacy-2024/drive")
DEFAULT_OUT = Path("/Volumes/ToshibaODEA/agent-runs/legacy-effects/pack")
MANIFEST_COPY = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "assets" / "effects-manifest.json"
MANIFEST_NAME = "effects-manifest.json"
RECIPE = "3"  # bump to force re-encoding every asset
W, H, FPS = 1080, 1920, 30
MAX_OVERLAY_S = 10.0
SAMPLE_RATE = 48000

# Folder -> kind. Paths are relative to the library root; video clips under a transition folder are
# transitions even when their name does not say so.
FOLDERS: dict[str, str] = {
    "FILM_FUSION/TRANSITIONS": "transition",
    "FILM_FUSION/TRAN+SFX": "transition",
    "VIDMATION/overlays/Transitions": "transition",
    "VIDEO_AUTOMATION/transitions": "transition",
    "PYTHON/VIDEO-AUTOMATION/transitions": "transition",
    "FILM_FUSION/OVERLAYS": "overlay",
    "VIDMATION/overlays/Film Matte": "overlay",
    "VIDEO_AUTOMATION/grain:scratch_overlay": "overlay",
    "FILM_FUSION/SFX": "sfx",
    "VIDEO_AUTOMATION/sounds": "sfx",
    "PYTHON/VIDEO-AUTOMATION/sounds": "sfx",
    "FILM_FUSION/BG_MUSIC": "music",
    "VIDMATION/background_music": "music",
    "VIDEO_AUTOMATION/background_music": "music",
    "PYTHON/VIDEO-AUTOMATION/background_music": "music",
}
# Footage and editor-project folders: not effects, or formats ffmpeg cannot use (DaVinci/Motion templates).
# LUTs are the one thing taken from MOTION TEMPLATES.
SKIP_PARTS = ("STOCK_FOOTAGE", "PROCESSED_FOOTAGE", "_OUTPUT", "ZOOM.IN-FOOTAGE", "OUTPUT-vid-files")
VIDEO_EXT = {".mp4", ".mov", ".m4v"}
IMAGE_EXT = {".png"}
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".aif", ".aiff", ".flac"}
FONT_EXT = {".ttf", ".otf"}

# Files that are re-encodes of another file in the library. sha256 cannot see that, so they are listed here.
REENCODES: dict[str, str] = {
    "FILM_FUSION/OVERLAYS/16mm _film_grain_encoded.mp4": "re-encode of FILM_FUSION/OVERLAYS/16mm FILM GRAIN.mp4",
    "PYTHON/VIDEO-AUTOMATION/transitions/FG_transition_encoded.mp4": (
        "re-encode of FILM_FUSION/TRANSITIONS/FG_Transition_05_S.mp4"
    ),
    "PYTHON/VIDEO-AUTOMATION/transitions/transition1-1.mov": (
        "re-encode of PYTHON/VIDEO-AUTOMATION/transitions/transition1.mov"
    ),
}
# Landscape sources are rotated a quarter turn by default: film frames, grain and burns keep their full picture
# and a film gate reads naturally in portrait. These keep their orientation and are centre-cropped instead,
# because they hold horizontal scan lines or on-screen text.
COVER_FIT = re.compile(r"^(GE_|Nostalgic VHS)", re.IGNORECASE)

TAG_WORDS = {
    "grain": "grain",
    "16mm": "16mm",
    "8mm": "8mm",
    "film": "film",
    "dirt": "dust",
    "scratch": "scratch",
    "damaged": "damage",
    "burn": "burn",
    "vhs": "vhs",
    "chromatic": "vhs",
    "matte": "matte",
    "frame": "frame",
    "ge_": "glitch",
    "fg_": "film",
    "cinematic": "cinematic",
    "vintage": "vintage",
    "pastel": "pastel",
    "music": "music",
    "meditation": "ambient",
    "switch": "click",
    "clean": "frame",
}


@dataclass
class Source:
    rel: str
    kind: str
    sha256: str
    also_at: list[str] = field(default_factory=list)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "asset"


_FONTSPACE_SUFFIX = re.compile(r"-([A-Za-z0-9]{3,5})$")


def base_id(kind: str, rel: str) -> str:
    """Readable id from the kind and file name. Font downloads carry a random 3-5 character suffix
    ("RalewayBlack-8VzB"), which is dropped."""
    stem = Path(rel).stem
    if kind == "font":
        stem = _FONTSPACE_SUFFIX.sub("", stem)
    return f"{kind}-{slugify(stem)}"


def assign_ids(sources: list[Source]) -> dict[str, str]:
    """sha256 -> id. Sorted by source path, so ids are stable; a name clash gets a short-hash suffix."""
    ids: dict[str, str] = {}
    taken: set[str] = set()
    clashes = {}
    for s in sources:
        clashes.setdefault(base_id(s.kind, s.rel), []).append(s)
    for s in sorted(sources, key=lambda s: s.rel):
        bid = base_id(s.kind, s.rel)
        cand = bid if len(clashes[bid]) == 1 else f"{bid}-{s.sha256[:6]}"
        if cand in taken:
            raise ValueError(f"id clash for {s.rel}: {cand}")
        taken.add(cand)
        ids[s.sha256] = cand
    return ids


def classify(rel: str) -> str | None:
    """Kind for a library path, or None when the file is not part of the effects pack."""
    p = Path(rel)
    if any(part in SKIP_PARTS for part in p.parts) or p.name.startswith("."):
        return None
    ext = p.suffix.lower()
    if ext == ".cube":
        return "lut"
    if ext in FONT_EXT:
        return "font"
    if "MOTION TEMPLATES" in p.parts:
        return None
    parent = str(p.parent)
    kind = FOLDERS.get(parent)
    if kind is None:
        return None
    if kind in ("transition", "overlay"):
        if ext not in VIDEO_EXT | IMAGE_EXT:
            return None
        if kind == "overlay" and "transition" in p.name.lower() and ext in VIDEO_EXT:
            return "transition"
        return kind
    return kind if ext in AUDIO_EXT else None


def discover(root: Path) -> tuple[list[Source], list[dict]]:
    """Walk the library; returns unique sources (by sha256) and the skipped re-encodes."""
    by_sha: dict[str, Source] = {}
    skipped: list[dict] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        kind = classify(rel)
        if kind is None:
            continue
        if rel in REENCODES:
            skipped.append({"source": rel, "reason": REENCODES[rel]})
            continue
        digest = sha256_file(path)
        if digest in by_sha:
            by_sha[digest].also_at.append(rel)
        else:
            by_sha[digest] = Source(rel, kind, digest)
    return sorted(by_sha.values(), key=lambda s: s.rel), skipped


def blend_for(kind: str, luma: float, has_alpha: bool) -> str:
    """Blend mode from the clip's average brightness (8-bit, 16-235): dark clips add light (screen), bright
    clips take light away (multiply), mid-grey textures sit in overlay mode. Alpha stills composite as-is."""
    if has_alpha:
        return "alpha"
    if luma < 70:
        return "screen"
    if luma > 170:
        return "multiply"
    return "overlay"


def tags_for(kind: str, rel: str) -> list[str]:
    name = Path(rel).name.lower()
    tags = {kind}
    for word, tag in TAG_WORDS.items():
        if word in name or (kind == "lut" and word in rel.lower()):
            tags.add(tag)
    if kind == "transition" and re.search(r"_m\.", name):
        tags.add("matte")
    return sorted(tags)


def fit_for(rel: str, width: int, height: int) -> str:
    if width <= height:
        return "cover"
    return "cover" if COVER_FIT.search(Path(rel).name) else "rotate"


def video_filter(fit: str) -> str:
    rotate = "transpose=1," if fit == "rotate" else ""
    return f"{rotate}scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1"


def validate_cube(path: Path) -> int:
    """Return the LUT_3D_SIZE of a .cube file; raise ValueError if it is not a usable 3D LUT."""
    size = None
    rows = 0
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.upper().startswith("LUT_3D_SIZE"):
            size = int(line.split()[1])
        elif re.match(r"^[-+0-9.eE]+\s+[-+0-9.eE]+\s+[-+0-9.eE]+$", line):
            rows += 1
    if size is None or not 2 <= size <= 256:
        raise ValueError(f"{path.name}: no valid LUT_3D_SIZE")
    if rows != size**3:
        raise ValueError(f"{path.name}: {rows} rows, expected {size**3}")
    return size


# --- media probing and encoding (ffmpeg) ---------------------------------------------------------------------


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        check=True,
        timeout=120,
    )
    return json.loads(out.stdout)


def _ffmpeg(args: list[str], timeout: int = 1800) -> None:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", *args], capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode(errors="replace")[-1500:])


def median_luma(path: Path, seconds: float = 4.0) -> float:
    """Median per-frame 8-bit luma of the first `seconds` (sources may be 10-bit, so convert first). The median
    ignores the odd black or white frame a matte opens or closes on."""
    proc = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-t", str(seconds), "-i", str(path), "-an",
            "-vf", "format=yuv420p,scale=192:108,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )  # fmt: skip
    values = [float(v) for v in re.findall(r"YAVG=([0-9.]+)", proc.stdout)]
    if not values:
        raise RuntimeError(f"could not measure luma of {path.name}")
    values.sort()
    return values[len(values) // 2]


def max_volume_db(path: Path) -> float:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=600,
    )
    m = re.search(r"max_volume: (-?[0-9.]+|-inf) dB", proc.stderr)
    return float(m.group(1)) if m and m.group(1) != "-inf" else -200.0


def media_info(path: Path) -> dict:
    info = ffprobe(path)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = info.get("format", {}).get("duration")
    out: dict = {"duration_ms": round(float(duration) * 1000) if duration not in (None, "N/A") else None}
    if video:
        out.update(width=int(video["width"]), height=int(video["height"]))
        num, _, den = video.get("avg_frame_rate", "0/1").partition("/")
        if float(den or 1) and float(num):
            out["fps"] = round(float(num) / float(den or 1), 3)
        out["has_alpha"] = bool(re.match(r"(rgba|bgra|argb|abgr|yuva|gbrap|ya)", video.get("pix_fmt", "")))
    if audio:
        out["sample_rate"] = int(audio["sample_rate"])
    return out


def build_transition(src: Path, dst: Path, fit: str) -> None:
    _ffmpeg(
        ["-i", str(src), "-an", "-vf", f"{video_filter(fit)},fps={FPS},format=yuv420p",
         "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-g", str(FPS), "-movflags", "+faststart", str(dst)]
    )  # fmt: skip


def build_overlay_video(src: Path, dst: Path, fit: str) -> None:
    _ffmpeg(
        ["-i", str(src), "-t", str(MAX_OVERLAY_S), "-an", "-vf", f"{video_filter(fit)},fps={FPS},format=yuv420p",
         "-c:v", "libx264", "-preset", "medium", "-crf", "23", "-g", str(FPS), "-movflags", "+faststart", str(dst)]
    )  # fmt: skip


def build_still(src: Path, dst: Path, fit: str) -> None:
    _ffmpeg(["-i", str(src), "-frames:v", "1", "-vf", f"{video_filter(fit)},format=rgba", str(dst)])


def build_sfx(src: Path, dst: Path) -> None:
    _ffmpeg(["-i", str(src), "-vn", "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(dst)])


def build_music(src: Path, dst: Path) -> None:
    _ffmpeg(
        ["-i", str(src), "-vn", "-af", f"loudnorm=I=-20:TP=-2:LRA=11,aresample={SAMPLE_RATE}", "-ac", "2",
         "-ar", str(SAMPLE_RATE), "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(dst)],
        timeout=3600,
    )  # fmt: skip


# --- pack build ----------------------------------------------------------------------------------------------


def _entry(asset_id: str, kind: str, rel_out: str, src: Source, out: Path) -> dict:
    return {
        "id": asset_id,
        "kind": kind,
        "path": rel_out,
        "source": src.rel,
        "also_at": sorted(src.also_at),
        "source_sha256": src.sha256,
        "sha256": sha256_file(out),
        "size_bytes": out.stat().st_size,
        "license": LICENSE,
    }


def build_asset(src: Source, asset_id: str, root: Path, out_dir: Path) -> list[dict]:
    """Normalise one source into the pack; returns its manifest entries (a transition with sound adds an sfx)."""
    path = root / src.rel
    kind = src.kind
    tags = tags_for(kind, src.rel)
    if kind == "lut":
        rel_out = f"luts/{asset_id}.cube"
        size = validate_cube(path)
        dst = out_dir / rel_out
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dst)
        return [{**_entry(asset_id, kind, rel_out, src, dst), "duration_ms": None, "tags": tags, "lut_size": size}]
    if kind == "font":
        from PIL import ImageFont

        rel_out = f"fonts/{asset_id}{path.suffix.lower()}"
        family, style = ImageFont.truetype(str(path), 40).getname()
        dst = out_dir / rel_out
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dst)
        entry = _entry(asset_id, kind, rel_out, src, dst)
        return [{**entry, "duration_ms": None, "tags": tags, "family": family, "style": style}]
    if kind in ("sfx", "music"):
        rel_out = f"{kind}/{asset_id}.{'wav' if kind == 'sfx' else 'm4a'}"
        dst = out_dir / rel_out
        dst.parent.mkdir(parents=True, exist_ok=True)
        (build_sfx if kind == "sfx" else build_music)(path, dst)
        info = media_info(dst)
        return [
            {
                **_entry(asset_id, kind, rel_out, src, dst),
                "duration_ms": info["duration_ms"],
                "sample_rate": info.get("sample_rate"),
                "tags": tags,
            }
        ]
    # transition / overlay: video or still image
    info = media_info(path)
    fit = fit_for(src.rel, info["width"], info["height"])
    still = path.suffix.lower() in IMAGE_EXT
    blend = blend_for(kind, 128.0 if still else median_luma(path), bool(still and info.get("has_alpha")))
    if still:
        rel_out = f"overlays/{asset_id}.png"
        dst = out_dir / rel_out
        dst.parent.mkdir(parents=True, exist_ok=True)
        build_still(path, dst, fit)
    else:
        rel_out = f"{kind}s/{asset_id}.mp4"
        dst = out_dir / rel_out
        dst.parent.mkdir(parents=True, exist_ok=True)
        (build_transition if kind == "transition" else build_overlay_video)(path, dst, fit)
    out_info = media_info(dst)
    entry = {
        **_entry(asset_id, kind, rel_out, src, dst),
        "duration_ms": None if still else out_info["duration_ms"],
        "width": out_info["width"],
        "height": out_info["height"],
        "fps": None if still else FPS,
        "blend": blend,
        "fit": fit,
        "still": still,
        "tags": tags,
    }
    entries = [entry]
    if kind == "transition" and info.get("sample_rate") and max_volume_db(path) > -50:
        sfx_id = f"sfx-{asset_id.removeprefix('transition-')}"
        sfx_rel = f"sfx/{sfx_id}.wav"
        sfx_dst = out_dir / sfx_rel
        sfx_dst.parent.mkdir(parents=True, exist_ok=True)
        build_sfx(path, sfx_dst)
        sfx_info = media_info(sfx_dst)
        entry["sfx"] = sfx_id
        entries.append(
            {
                **_entry(sfx_id, "sfx", sfx_rel, src, sfx_dst),
                "duration_ms": sfx_info["duration_ms"],
                "sample_rate": sfx_info.get("sample_rate"),
                "tags": sorted({"sfx", *tags}),
            }
        )
    return entries


def build_manifest(entries: list[dict], skipped: list[dict]) -> dict:
    entries = sorted(entries, key=lambda e: (e["kind"], e["id"]))
    ids = [e["id"] for e in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate asset id in manifest")
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1
    return {
        "version": 1,
        "license": LICENSE,
        "source_root": "FilmFusion-legacy-2024/drive",
        "generated_by": "scripts/effects_pack.py",
        "counts": dict(sorted(counts.items())),
        "total_bytes": sum(e["size_bytes"] for e in entries),
        "assets": entries,
        "skipped": sorted(skipped, key=lambda s: s["source"]),
    }


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")
    os.replace(tmp, path)


def build_pack(root: Path, out_dir: Path, log=print) -> dict:
    sources, skipped = discover(root)
    ids = assign_ids(sources)
    cache_path = out_dir / ".build-cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    entries: list[dict] = []
    for i, src in enumerate(sources, 1):
        asset_id = ids[src.sha256]
        key = f"{src.sha256}:{RECIPE}"
        cached = cache.get(asset_id)
        if cached and cached["key"] == key and all((out_dir / e["path"]).exists() for e in cached["entries"]):
            built = cached["entries"]
            for e in built:
                e["also_at"] = sorted(src.also_at)
        else:
            log(f"[{i}/{len(sources)}] {src.kind:10} {asset_id}")
            try:
                built = build_asset(src, asset_id, root, out_dir)
                cache[asset_id] = {"key": key, "entries": built}
            except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                built = []
                reason = f"unusable: {(str(exc).strip().splitlines() or [type(exc).__name__])[-1][:200]}"
                cache[asset_id] = {"key": key, "entries": [], "skipped": reason}
                log(f"    skipped: {reason}")
            write_json(cache_path, cache)
        if cache[asset_id].get("skipped"):
            skipped.append({"source": src.rel, "reason": cache[asset_id]["skipped"]})
        entries.extend(built)
    manifest = build_manifest(entries, skipped)
    write_json(out_dir / MANIFEST_NAME, manifest)
    prune(out_dir, manifest, cache, cache_path)
    return manifest


def prune(out_dir: Path, manifest: dict, cache: dict, cache_path: Path) -> None:
    """Remove pack files and cache entries no manifest entry points at (left over from renamed ids)."""
    keep = {e["path"] for e in manifest["assets"]}
    for sub in ("transitions", "overlays", "sfx", "music", "luts", "fonts"):
        for f in (out_dir / sub).glob("*") if (out_dir / sub).is_dir() else []:
            if f"{sub}/{f.name}" not in keep:
                f.unlink()
    ids = {e["id"] for e in manifest["assets"]} | {k for k, v in cache.items() if v.get("skipped")}
    stale = [k for k in cache if k not in ids]
    if stale:
        for k in stale:
            del cache[k]
        write_json(cache_path, cache)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="library root (read-only)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="pack directory (not in git)")
    ap.add_argument("--manifest-copy", type=Path, default=MANIFEST_COPY, help="committed manifest copy")
    args = ap.parse_args(argv)
    if not args.source.is_dir():
        print(f"library not found: {args.source}", file=sys.stderr)
        return 2
    if args.out.resolve().is_relative_to(args.source.resolve()):
        print("--out must not be inside the read-only library", file=sys.stderr)
        return 2
    manifest = build_pack(args.source, args.out)
    if args.manifest_copy:
        write_json(args.manifest_copy, manifest)
    print(json.dumps({"counts": manifest["counts"], "total_bytes": manifest["total_bytes"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
