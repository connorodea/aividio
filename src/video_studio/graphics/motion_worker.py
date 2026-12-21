"""Internal creative motion worker seam, using existing graphics and Timeline renderers.

Inputs are already admitted by the worker. Images must be tenant-authorized bytes;
audio uploads are reauthorized and content-pinned at execution. Output paths and
temporary directories are server-owned. This is not a public job or billing API.
"""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path

from sqlalchemy.orm import Session

from video_studio.graphics.audio_clock import AudioClockError, verify_audio_clock
from video_studio.graphics.audio_stage import stage_motion_audio
from video_studio.graphics.chunked_render import DEFAULT_CHUNK_FRAMES, render_scene_chunked
from video_studio.graphics.creative_spec import CreativeSpec, PixelMagnifier, compile_scene, image_refs
from video_studio.graphics.image_stage import stage_creative_images
from video_studio.graphics.motion_audio import AudioCue, attach_motion_audio, build_motion_timeline
from video_studio.graphics.render import render_scene
from video_studio.graphics.scene import SceneSpec
from video_studio.graphics.video_clock import FrameClockError, verify_video_cadence
from video_studio.graphics.video_stage import stage_timeline_footage
from video_studio.objectstore import S3ObjectStore
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import RenderError, _ffmpeg, _run, probe, render, verify_output
from video_studio.timeline import Asset, Provenance, Timeline


def _check_stream_clock(stream: dict, expected: Fraction, tolerance: Fraction) -> None:
    """Check the stream itself, not the longest stream's container duration."""
    time_base = Fraction(stream["time_base"])
    if time_base <= 0:
        raise ValueError("invalid stream time base")
    start = int(stream["start_pts"]) * time_base
    duration = int(stream["duration_ts"]) * time_base
    if abs(start) > time_base or duration <= 0 or abs(duration - expected) > tolerance + time_base:
        raise ValueError("stream clock mismatch")


def _check_motion_stream(info: dict, scene: SceneSpec, *, with_audio: bool) -> None:
    """Require exact video frames and bounded audio/video stream clocks."""
    try:
        streams = info["streams"]
        video = [s for s in streams if s["codec_type"] == "video"]
        audio = [s for s in streams if s["codec_type"] == "audio"]
        if len(video) != 1 or len(audio) != int(with_audio) or len(streams) != 1 + int(with_audio):
            raise ValueError("stream count")
        v = video[0]
        if (
            v["codec_name"] != "h264"
            or v["pix_fmt"] != "yuv420p"
            or (v["width"], v["height"]) != (scene.width, scene.height)
            or Fraction(v["avg_frame_rate"]) != scene.fps
            or int(v["nb_frames"]) != scene.frame_count
        ):
            raise ValueError("stream metadata")
        expected = Fraction(scene.frame_count, scene.fps)
        _check_stream_clock(v, expected, Fraction(0))
        if with_audio:
            a = audio[0]
            if a["codec_name"] != "aac" or int(a["sample_rate"]) != 44100:
                raise ValueError("audio stream metadata")
            # Canonical Timeline rounds to milliseconds; AAC-LC encodes 1024-sample blocks.
            _check_stream_clock(a, expected, Fraction(1024, 44100) + Fraction(1, 1000))
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise RenderError("motion output does not match the scene stream contract") from exc


def _check_video_cadence(path: Path, scene: SceneSpec, *, timeout_s: int) -> None:
    try:
        verify_video_cadence(path, scene.frame_count, scene.fps, timeout_s=timeout_s)
    except FrameClockError as exc:
        raise RenderError("motion output does not match the scene frame cadence") from exc


def _verify_decodable(path: Path, *, timeout_s: int) -> None:
    """Decode both streams; intact MP4 metadata does not prove playable samples."""
    try:
        _run(
            [
                _ffmpeg(),
                "-v",
                "error",
                "-nostdin",
                "-xerror",
                "-threads",
                "1",
                "-err_detect",
                "explode",
                "-protocol_whitelist",
                "file",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-f",
                "null",
                "-",
            ],
            timeout_s,
        )
    except (RenderError, OSError) as exc:
        raise RenderError("creative motion output failed strict A/V decode") from exc


def _verify_audio_prefix(path: Path, duration_ms: int, *, timeout_s: int) -> None:
    """Require decoded samples for the requested cue, not just a container duration.

    MP3 duration includes encoder delay/padding; the mixer silently pads short
    decoded input. Decode only the required prefix using the mixer's resampling
    and trim, then count contiguous mono PCM samples (bounded by the scene cap).
    """
    if type(duration_ms) is not int or not 0 < duration_ms <= 120_000:
        raise RenderError("invalid creative audio prefix duration")
    seconds = f"{duration_ms / 1000:.3f}"
    # A timestamp gap followed by an equal overlap can preserve sample count.
    # In a 1/44100 time base, register 0 tracks the decoded sample cursor;
    # register 1 latches the first missing/discontinuous timestamp. Drop that
    # frame and the remainder, so the existing length check fails closed.
    clock_filter = (
        "asettb=1/44100,aselect='if(isnan(pts)+gt(abs(pts-ld(0)),1),st(1,1),0);st(0,ld(0)+samples_n);not(ld(1))'"
    )
    try:
        proc = run_bounded(
            [
                _ffmpeg(),
                "-v",
                "error",
                "-nostdin",
                "-xerror",
                "-threads",
                "1",
                "-err_detect",
                "explode",
                "-protocol_whitelist",
                "file",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-af",
                f"aresample=44100,aformat=channel_layouts=stereo,atrim=0:{seconds},{clock_filter}",
                "-t",
                seconds,
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-f",
                "s16le",
                "pipe:1",
            ],
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
        raise RenderError("creative audio prefix could not be decoded") from exc
    if proc.returncode or len(proc.stdout) % 2:
        raise RenderError("creative audio prefix could not be decoded")
    if abs(len(proc.stdout) // 2 - round(duration_ms * 44100 / 1000)) > 1:
        raise RenderError("decoded audio is shorter than its requested interval or has a discontinuous sample clock")


def _footage_pins(picture: Timeline, scene: CreativeSpec) -> dict[str, str]:
    """Accept only picture uploads that will be replaced in the private snapshot."""
    if (picture.width, picture.height, picture.fps, picture.duration_ms) != (
        scene.width,
        scene.height,
        scene.fps,
        round(scene.frame_count * 1000 / scene.fps),
    ):
        raise ValueError("footage and overlay must have the same canvas and clock")
    if picture.audio() or picture.caption_font is not None or picture.effects is not None:
        raise ValueError("footage requires staged audio cues and cannot reference external effects or fonts")
    clips = picture.visuals()
    kinds = {asset.id: asset.kind for asset in picture.assets}
    if not clips or set(kinds) != {clip.asset_id for clip in clips} or "audio" in kinds.values():
        raise ValueError("footage must contain only referenced video and image uploads")
    if any(kinds[clip.asset_id] == "video" and clip.motion != "none" for clip in clips):
        raise ValueError("uploaded footage uses source motion")
    cut_points = {cut.at_ms for cut in picture.cuts}
    if len(cut_points) != len(picture.cuts) or not cut_points <= {clip.start_ms for clip in clips[1:]}:
        raise ValueError("each transition must select a unique scene boundary")
    return {asset.id: asset.sha256 for asset in picture.assets if asset.kind == "video"}


def render_creative_motion(
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    out_path: Path,
    spec: CreativeSpec,
    cues: Sequence[AudioCue] = (),
    *,
    variables: Mapping[str, str] | None = None,
    resolved_images: Mapping[str, bytes] | None = None,
    footage_timeline: Timeline | None = None,
    object_store: S3ObjectStore | None = None,
    timeout_s: int = 300,
    chunk_frames: int | None = None,
    concurrency: int | None = None,
) -> Path:
    """Compile, stage, render and verify before replacing a server-owned MP4.

    The timeout is per existing renderer subprocess, not a total job deadline.
    The DB session and outer job admission/cancellation are caller-owned.
    An optional picture-only Timeline supplies pinned footage, cuts and captions.
    Its input asset paths are ignored. Each upload is reauthorized in local or S3
    storage. An alpha-bearing scene background reveals the source underneath.
    """
    out = Path(out_path)
    if out.suffix != ".mp4":
        raise ValueError("creative motion output must be .mp4")
    if type(timeout_s) is not int or not 1 <= timeout_s <= 3600:
        raise ValueError("timeout_s must be an integer in [1, 3600]")
    pins = _footage_pins(footage_timeline, spec) if footage_timeline is not None else {}
    image_pins = image_refs(spec) if resolved_images is None else {}
    if footage_timeline is not None:
        for asset in footage_timeline.assets:
            if asset.kind == "image" and image_pins.setdefault(asset.id, asset.sha256) != asset.sha256:
                raise ValueError("conflicting image digests for the overlay and picture")
    cues = tuple(cues)
    # Use a private directory on the output filesystem, so publication is atomic.
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="creative-motion-", dir=out.parent) as directory:
        root = Path(directory)
        motion = root / ("overlay.mov" if footage_timeline is not None else "motion.mp4")
        with ExitStack() as stack:
            images = stack.enter_context(
                stage_creative_images(db, tenant_id, data_dir, root, image_pins, object_store=object_store)
            )
            layer_images = resolved_images
            if layer_images is None:
                layer_images = {key: images[key].source.read_bytes() for key in image_refs(spec)}
            scene = compile_scene(
                spec, variables, resolved_images=layer_images, transparent_motion=footage_timeline is not None
            )
            audio = stack.enter_context(
                stage_motion_audio(db, tenant_id, data_dir, root, cues, object_store=object_store)
            )
            if footage_timeline is None:
                visual = Asset(
                    id="creative-motion",
                    kind="video",
                    path=motion.name,
                    sha256="0" * 64,
                    provenance=Provenance(source="render", license="generated"),
                )
                timeline = build_motion_timeline(scene, visual, cues, resolved_audio=audio)
            else:
                assets = [images[a.id].asset if a.kind == "image" else a for a in footage_timeline.assets]
                snapshot = footage_timeline.model_copy(update={"assets": assets}, deep=True)
                picture, strict_ids = stack.enter_context(
                    stage_timeline_footage(db, tenant_id, data_dir, root, snapshot, pins, object_store=object_store)
                )
                timeline = attach_motion_audio(picture, cues, resolved_audio=audio)
            # Validate all requested source prefixes before the browser captures a frame.
            required: dict[str, int] = {}
            for clip in timeline.audio():
                required[clip.asset_id] = max(required.get(clip.asset_id, 0), clip.duration_ms)
            for asset_id, duration_ms in required.items():
                _verify_audio_prefix(root / audio[asset_id].asset.path, duration_ms, timeout_s=timeout_s)
            use_bt709 = any(isinstance(layer, PixelMagnifier) for layer in spec.layers) and footage_timeline is None
            use_chunked = chunk_frames is not None or (concurrency is not None and concurrency > 1)
            if use_chunked:
                render_scene_chunked(
                    scene,
                    motion,
                    chunk_frames=DEFAULT_CHUNK_FRAMES if chunk_frames is None else chunk_frames,
                    concurrency=concurrency,
                    timeout_s=timeout_s,
                    timeline_bt709=use_bt709,
                )
            elif use_bt709:
                render_scene(scene, motion, timeout_s=timeout_s, timeline_bt709=True)
            else:
                render_scene(scene, motion, timeout_s=timeout_s)
            candidate = root / "candidate.mp4"
            if footage_timeline is None:
                _check_motion_stream(probe(motion), scene, with_audio=False)
                _check_video_cadence(motion, scene, timeout_s=timeout_s)
                with motion.open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                timeline = build_motion_timeline(
                    scene, visual.model_copy(update={"sha256": digest}), cues, resolved_audio=audio
                )
                render(timeline, root, root / "work", candidate, timeout_s=timeout_s)
            else:
                render(
                    timeline,
                    root,
                    root / "work",
                    candidate,
                    timeout_s=timeout_s,
                    strict_video_assets=strict_ids,
                    creative_overlay=motion,
                )
            verify_output(candidate, timeline)
            _check_motion_stream(probe(candidate), scene, with_audio=True)
            _check_video_cadence(candidate, scene, timeout_s=timeout_s)
            _verify_decodable(candidate, timeout_s=timeout_s)
            try:
                verify_audio_clock(candidate, scene.frame_count, scene.fps, timeout_s=timeout_s)
            except AudioClockError as exc:
                raise RenderError("creative motion output failed decoded audio sample clock") from exc
            candidate.replace(out)
    return out
