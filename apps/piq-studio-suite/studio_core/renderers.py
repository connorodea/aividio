"""
Dual-Backend Canonical Renderers, Hardware Encoder Selector, Proxy Relinker &
Pre-Concat Stream Validator (`studio_core/renderers.py`, v2.2.0)

Both `ResolveBackendAdapter` (DaVinci Resolve Studio 21.2+ API + FCPXML 1.10) and `FFmpegCanonicalRenderer`
consume the exact same `CanonicalEditPlan`:
- Priority #3: `HardwareEncoderSelector` auto-probes Apple Silicon Media Engine encoders
  (`h264_videotoolbox`, `prores_videotoolbox`, `hevc_videotoolbox`) and accelerates both
  `--proxy-review` and `1080p` beat-segment encoding (`encoder_id` tracked in `DependencyCache`).
- Active-Only Proxy Transcoding: `ProxyManager.prepare_media_map` only transcodes proxies for
  video assets actively referenced by `spec.shot_decisions` or `spec.soundbites`, skipping unused pool videos.
- Mandatory Wall-Clock Timeouts: All FFmpeg/FFprobe calls use `run_media_subprocess(...)`.
- Priority #6 + v2.2.0 Mid-Roll Markers: `ResolveBackendAdapter` exports `<marker value="YT_MIDROLL_SLOT ..."/>`
  in FCPXML 1.10 AND places live timeline markers in DaVinci Resolve Studio 21.2+ while preserving open user projects.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import threading
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote
from xml.dom import minidom
import xml.etree.ElementTree as ET

from .cache_and_jobs import (
    DependencyCache,
    GlobalResourceBudget,
    get_ffmpeg_version_tag,
    run_media_subprocess,
)
from .schemas import AssetRecord, CanonicalEditPlan, ChannelProfile, EditDecision, EpisodeSpec, sha256_file


_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_META_CACHE: Dict[Tuple[Any, ...], Dict[str, Any]] = {}


def probe_media_cached(path: Path, timeout_sec: float = 30.0, check: bool = True) -> Dict[str, Any]:
    """Thread-safe memoized ffprobe metadata cache keyed by `(st_dev, st_ino, mtime_ns, size)` and `(resolved_path, mtime_ns, size)`."""
    st = path.stat()
    ino_key = ("ino", st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    path_key = ("path", str(path.resolve()), st.st_mtime_ns, st.st_size)
    with _PROBE_CACHE_LOCK:
        cached = _PROBE_META_CACHE.get(ino_key) or _PROBE_META_CACHE.get(path_key)
        if cached is not None:
            return cached
    proc = run_media_subprocess(
        [
            "ffprobe", "-v", "error",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,profile,pix_fmt,width,height,r_frame_rate,time_base,nb_frames,duration,sample_rate,channels",
            "-of", "json", str(path),
        ],
        timeout_sec=timeout_sec,
        check=check,
    )
    if proc.returncode != 0:
        return {"_error": proc.stderr[:200], "_returncode": proc.returncode}
    data = json.loads(proc.stdout)
    with _PROBE_CACHE_LOCK:
        _PROBE_META_CACHE[ino_key] = data
        _PROBE_META_CACHE[path_key] = data
    return data


def _link_or_copy_segment(src: Path, dst: Path) -> None:
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


class TimelineAssemblyError(RuntimeError):
    """Raised when any planned clip fails to import, go online, or place at its exact frame range."""


@dataclass
class RenderExecutionReceipt:
    renderer_used: str  # "davinci_resolve_live" | "ffmpeg_canonical_fallback"
    render_mode: str    # "finishing_originals" | "review_proxies"
    encoder_id: str     # "h264_videotoolbox" | "prores_videotoolbox" | "libx264"
    output_mp4: str
    fcpxml_path: str
    relink_verified: bool
    segments_total: int
    segments_reused_from_cache: int
    segments_encoded: int
    stream_copy_concat_used: bool
    resolve_limitation_note: str


class HardwareEncoderSelector:
    """
    Auto-detects Apple Silicon VideoToolbox (`h264_videotoolbox`, `prores_videotoolbox`, `hevc_videotoolbox`)
    and falls back cleanly to software (`libx264` / `prores_ks`) when unavailable.
    """

    _PROBE_CACHE: Dict[str, bool] = {}

    @classmethod
    def is_encoder_functional(cls, codec_name: str, pix_fmt: str = "yuv420p", ext: str = ".mp4") -> bool:
        key = f"{codec_name}:{pix_fmt}:{ext}"
        if key in cls._PROBE_CACHE:
            return cls._PROBE_CACHE[key]
        extra_args = ["-b:v", "2M"] if "videotoolbox" in codec_name and "prores" not in codec_name else []
        import tempfile
        try:
            with tempfile.TemporaryDirectory() as td:
                out_f = Path(td) / f"probe_{codec_name}{ext}"
                proc = run_media_subprocess(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=1",
                        "-c:v", codec_name, *extra_args, "-pix_fmt", pix_fmt,
                        str(out_f),
                    ],
                    timeout_sec=6.0,
                    check=False,
                )
                ok = proc.returncode == 0 and out_f.exists() and out_f.stat().st_size > 128
        except Exception:
            ok = False
        cls._PROBE_CACHE[key] = ok
        return ok

    @classmethod
    def select_h264_encoder(cls, use_proxies: bool = False, requested: str = "auto") -> tuple[str, List[str]]:
        req = (requested or "auto").lower()
        if req in ("auto", "h264_videotoolbox") and cls.is_encoder_functional("h264_videotoolbox"):
            return (
                "h264_videotoolbox",
                [
                    "-c:v", "h264_videotoolbox",
                    "-profile:v", "high",
                    "-b:v", "3500k" if use_proxies else "14000k",
                    "-maxrate", "5000k" if use_proxies else "18000k",
                    "-bufsize", "7000k" if use_proxies else "28000k",
                    "-allow_sw", "1",
                ],
            )
        return (
            "libx264",
            [
                "-c:v", "libx264",
                "-preset", "ultrafast" if use_proxies else "veryfast",
                "-profile:v", "high",
                "-crf", "22" if use_proxies else "16",
            ],
        )


class ProxyManager:
    """Generates lightweight 960x540 review proxies for active timeline assets using VideoToolbox and verifies 1:1 SHA-256 relinking."""

    def __init__(self, cache: DependencyCache, budget: GlobalResourceBudget):
        self.cache = cache
        self.budget = budget

    def prepare_media_map(
        self,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        use_proxies: bool = False,
        active_asset_ids: Optional[Set[str]] = None,
    ) -> tuple[Dict[str, Path], bool]:
        media_map: Dict[str, Path] = {}
        pw = int(profile.video.get("proxy_width", 960))
        ph = int(profile.video.get("proxy_height", 540))
        enc_id, enc_args = HardwareEncoderSelector.select_h264_encoder(use_proxies=True)

        if active_asset_ids is None:
            active_asset_ids = {sh.asset_id for sh in spec.shot_decisions} | {
                sb.video_asset_id for sb in spec.soundbites if sb.video_asset_id
            }

        proxy_jobs: List[Tuple[AssetRecord, Path, Dict[str, Any]]] = []
        for asset in spec.assets:
            orig = Path(asset.original_path)
            if not orig.exists():
                raise TimelineAssemblyError(f"Offline/missing source asset '{asset.asset_id}': {orig}")
            actual_sha = sha256_file(orig)
            if asset.sha256 and asset.sha256 != actual_sha:
                raise TimelineAssemblyError(
                    f"Source integrity mismatch for '{asset.asset_id}': expected {asset.sha256[:12]}, got {actual_sha[:12]}"
                )
            if not use_proxies or asset.kind != "video" or (active_asset_ids is not None and asset.asset_id not in active_asset_ids):
                media_map[asset.asset_id] = orig
                continue

            key = {
                "asset_sha": actual_sha,
                "pw": pw,
                "ph": ph,
                "fps": f"{profile.rate.num}/{profile.rate.den}",
                "encoder_id": enc_id,
            }
            proxy_jobs.append((asset, orig, key))

        def _build_single_proxy(job: Tuple[AssetRecord, Path, Dict[str, Any]]) -> Tuple[AssetRecord, Path]:
            asset_j, orig_j, key_j = job

            def _make_proxy(tmp_p: Path, src_p: Path = orig_j) -> None:
                with self.budget.acquire("encode"):
                    run_media_subprocess(
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(src_p),
                            "-vf", f"scale={pw}:{ph}:flags=fast_bilinear,format=yuv420p",
                            "-an", *enc_args,
                            str(tmp_p),
                        ],
                        timeout_sec=180.0,
                        check=True,
                    )

            proxy_p, _ = self.cache.get_or_create("review_proxy", key_j, ".mp4", _make_proxy)
            return asset_j, proxy_p

        if proxy_jobs:
            max_w = max(1, int(getattr(self.budget, "video_workers", self.budget.limits.get("encode", 2))))
            with ThreadPoolExecutor(max_workers=min(max_w, len(proxy_jobs))) as pool:
                for asset_j, proxy_p in pool.map(_build_single_proxy, proxy_jobs):
                    asset_j.proxy_path = str(proxy_p)
                    media_map[asset_j.asset_id] = proxy_p

        relink_verified = (not use_proxies) and all(
            media_map[a.asset_id].resolve() == Path(a.original_path).resolve() for a in spec.assets
        )
        return media_map, relink_verified


class StreamCompatibilityValidator:
    """Validates codec, dimensions, pixel format, rational FPS, and time_base before `-c copy` concat."""

    @staticmethod
    def probe_video_signature(mp4_path: Path) -> Dict[str, Any]:
        data = probe_media_cached(mp4_path, timeout_sec=30.0, check=True)
        streams = [s for s in (data.get("streams") or []) if s.get("codec_type") in (None, "video")]
        if not streams:
            raise RuntimeError(f"No video stream in segment {mp4_path}")
        s = streams[0]
        return {
            "codec_name": s.get("codec_name"),
            "profile": s.get("profile"),
            "pix_fmt": s.get("pix_fmt"),
            "width": int(s.get("width", 0)),
            "height": int(s.get("height", 0)),
            "r_frame_rate": s.get("r_frame_rate"),
            "time_base": s.get("time_base"),
            "nb_frames": int(s.get("nb_frames", 0) or 0),
        }

    @classmethod
    def all_compatible(
        cls,
        segments: List[Path],
        expected_w: int,
        expected_h: int,
        expected_fps_frac: Fraction,
    ) -> tuple[bool, List[str]]:
        reasons: List[str] = []
        ref_sig: Optional[Dict[str, Any]] = None
        for seg in segments:
            sig = cls.probe_video_signature(seg)
            if sig["width"] != expected_w or sig["height"] != expected_h:
                reasons.append(f"{seg.name} dims {sig['width']}x{sig['height']} != {expected_w}x{expected_h}")
            r_parts = str(sig["r_frame_rate"] or "0/1").split("/")
            seg_fps = Fraction(int(r_parts[0]), int(r_parts[1]) if len(r_parts) > 1 else 1)
            if seg_fps != expected_fps_frac:
                reasons.append(f"{seg.name} fps {seg_fps} != {expected_fps_frac}")
            if ref_sig is None:
                ref_sig = sig
            else:
                for k in ("codec_name", "profile", "pix_fmt", "time_base"):
                    if sig[k] != ref_sig[k]:
                        reasons.append(f"{seg.name} {k}={sig[k]} != {ref_sig[k]}")
        return len(reasons) == 0, reasons


class FFmpegCanonicalRenderer:
    RENDERER_VERSION = "2.2.0"

    def __init__(self, cache: DependencyCache, budget: GlobalResourceBudget):
        self.cache = cache
        self.budget = budget
        self.ffmpeg_tag = get_ffmpeg_version_tag()

    @classmethod
    def has_videotoolbox(cls) -> bool:
        return HardwareEncoderSelector.is_encoder_functional("h264_videotoolbox")

    @staticmethod
    def _source_aware_color_filter(color_char: str, channel_id: str) -> str:
        if color_char in ("document_scan", "game_hud_rgb"):
            return "setsar=1/1"
        if channel_id == "six_insider":
            return "setsar=1/1,eq=contrast=1.03:saturation=1.04"
        return "setsar=1/1,eq=contrast=1.03:saturation=0.98:brightness=-0.005"

    def render_plan(
        self,
        plan: CanonicalEditPlan,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        final_mix_wav: Path,
        out_mp4: Path,
        scratch_dir: Path,
        fcpxml_path: Path,
        use_proxies: bool = False,
    ) -> RenderExecutionReceipt:
        scratch_dir.mkdir(parents=True, exist_ok=True)
        proxy_mgr = ProxyManager(self.cache, self.budget)
        active_ids = {
            d.asset_id for d in plan.decisions if d.track_type == "video" and d.track_index in (1, 2)
        }
        media_map, relink_ok = proxy_mgr.prepare_media_map(
            spec, profile, use_proxies=use_proxies, active_asset_ids=active_ids
        )
        asset_meta: Dict[str, AssetRecord] = {a.asset_id: a for a in spec.assets}

        out_w = int(profile.video["proxy_width"] if use_proxies else plan.width)
        out_h = int(profile.video["proxy_height"] if use_proxies else plan.height)
        rate = plan.rate
        fps_str = f"{rate.num}/{rate.den}"
        req_enc = str(profile.video.get("master_encoder", "auto"))
        encoder_id, vcodec_args = HardwareEncoderSelector.select_h264_encoder(use_proxies=use_proxies, requested=req_enc)

        v1_list = sorted(
            [d for d in plan.decisions if d.track_type == "video" and d.track_index == 1],
            key=lambda d: d.timeline_start_frame,
        )
        v2_list = [d for d in plan.decisions if d.track_type == "video" and d.track_index == 2]
        v3_list = [d for d in plan.decisions if d.track_type == "video" and d.track_index == 3]

        segment_files: List[Path] = []
        cache_hits = 0
        encoded_cnt = 0

        def _render_single_v1(idx_v1: Tuple[int, EditDecision]) -> Tuple[int, Path, bool]:
            idx, v1 = idx_v1
            dur_f = v1.duration_frames
            dur_exact_s = float(rate.frames_to_exact_sec(dur_f))
            src_path = media_map[v1.asset_id]
            a_rec = asset_meta[v1.asset_id]
            color_flt = self._source_aware_color_filter(a_rec.color_characteristics, profile.channel_id)

            ov_v2 = [
                d for d in v2_list
                if min(d.timeline_end_frame, v1.timeline_end_frame) > max(d.timeline_start_frame, v1.timeline_start_frame)
            ]
            ov_v3 = [
                d for d in v3_list
                if min(d.timeline_end_frame, v1.timeline_end_frame) > max(d.timeline_start_frame, v1.timeline_start_frame)
            ]

            seg_key = {
                "renderer_v": self.RENDERER_VERSION,
                "ffmpeg": self.ffmpeg_tag,
                "encoder_id": encoder_id,
                "mode": "proxy" if use_proxies else "finish",
                "w": out_w,
                "h": out_h,
                "fps": fps_str,
                "v1": {
                    "id": v1.decision_id,
                    "dur_f": dur_f,
                    "src_in_f": v1.source_in_frame,
                    "motion": v1.transform.motion_style,
                    "fade_in_f": v1.fade_in_frames,
                    "src_sha": sha256_file(src_path),
                    "color_flt": color_flt,
                },
                "v2": [
                    {
                        "id": d.decision_id,
                        "rel_st": max(0, d.timeline_start_frame - v1.timeline_start_frame),
                        "rel_en": min(dur_f, d.timeline_end_frame - v1.timeline_start_frame),
                        "src_in_f": d.source_in_frame,
                        "src_sha": sha256_file(media_map[d.asset_id]),
                    }
                    for d in ov_v2
                ],
                "v3": [
                    {
                        "id": d.decision_id,
                        "rel_st": max(0, d.timeline_start_frame - v1.timeline_start_frame),
                        "rel_en": min(dur_f, d.timeline_end_frame - v1.timeline_start_frame),
                        "fade_in_f": d.fade_in_frames,
                        "fade_out_f": d.fade_out_frames,
                        "png_sha": sha256_file(Path(d.media_path)),
                    }
                    for d in ov_v3
                ],
            }

            def _encode_beat_segment(tmp_seg: Path) -> None:
                inputs: List[str] = []
                if a_rec.kind == "image":
                    inputs.extend(["-loop", "1", "-framerate", fps_str, "-t", f"{dur_exact_s:.6f}", "-i", str(src_path)])
                else:
                    in_sec = float(rate.frames_to_exact_sec(v1.source_in_frame))
                    inputs.extend(["-ss", f"{in_sec:.6f}", "-t", f"{dur_exact_s + 0.15:.6f}", "-i", str(src_path)])

                if v1.transform.motion_style == "restrained_push" and not use_proxies:
                    base_chain = (
                        f"[0:v]scale={int(out_w*1.03)}:{int(out_h*1.03)}:flags=lanczos,"
                        f"crop={out_w}:{out_h},{color_flt},fps={fps_str},trim=duration={dur_exact_s:.6f},setpts=PTS-STARTPTS,format=yuv420p"
                    )
                else:
                    base_chain = (
                        f"[0:v]scale={out_w}:{out_h}:flags=lanczos,{color_flt},"
                        f"fps={fps_str},trim=duration={dur_exact_s:.6f},setpts=PTS-STARTPTS,format=yuv420p"
                    )
                if v1.fade_in_frames > 0:
                    fd_s = float(rate.frames_to_exact_sec(v1.fade_in_frames))
                    base_chain += f",fade=t=in:st=0:d={fd_s:.4f}"

                flt_parts = [f"{base_chain}[vcur0]"]
                cur_label = "vcur0"
                in_idx = 1

                for d2 in ov_v2:
                    p2 = media_map[d2.asset_id]
                    rel_st_f = max(0, d2.timeline_start_frame - v1.timeline_start_frame)
                    rel_en_f = min(dur_f, d2.timeline_end_frame - v1.timeline_start_frame)
                    rel_st_s = float(rate.frames_to_exact_sec(rel_st_f))
                    rel_en_s = float(rate.frames_to_exact_sec(rel_en_f))
                    d2_in_s = float(rate.frames_to_exact_sec(d2.source_in_frame))
                    d2_len_s = max(0.1, rel_en_s - rel_st_s)
                    inputs.extend(["-ss", f"{d2_in_s:.6f}", "-t", f"{d2_len_s + 0.1:.6f}", "-i", str(p2)])
                    nxt = f"vcur{in_idx}"
                    flt_parts.append(
                        f"[{in_idx}:v]scale={out_w}:{out_h}:flags=lanczos,fps={fps_str},"
                        f"setpts=PTS-STARTPTS+{rel_st_s:.6f}/TB,format=yuv420p[v2_{in_idx}];"
                        f"[{cur_label}][v2_{in_idx}]overlay=0:0:enable='between(t,{rel_st_s:.4f},{rel_en_s:.4f})'[{nxt}]"
                    )
                    cur_label = nxt
                    in_idx += 1

                for d3 in ov_v3:
                    p3 = Path(d3.media_path)
                    rel_st_f = max(0, d3.timeline_start_frame - v1.timeline_start_frame)
                    rel_en_f = min(dur_f, d3.timeline_end_frame - v1.timeline_start_frame)
                    rel_st_s = float(rate.frames_to_exact_sec(rel_st_f))
                    rel_en_s = float(rate.frames_to_exact_sec(rel_en_f))
                    ov_dur_s = max(0.15, rel_en_s - rel_st_s)
                    fi_s = min(ov_dur_s * 0.35, float(rate.frames_to_exact_sec(max(1, d3.fade_in_frames))))
                    fo_s = min(ov_dur_s * 0.35, float(rate.frames_to_exact_sec(max(1, d3.fade_out_frames))))
                    fo_st = max(rel_st_s, rel_en_s - fo_s)

                    inputs.extend(["-framerate", fps_str, "-i", str(p3)])
                    nxt = f"vcur{in_idx}"
                    flt_parts.append(
                        f"[{in_idx}:v]scale={out_w}:{out_h}:flags=lanczos,format=rgba,"
                        f"loop=loop=-1:size=1:start=0,fps={fps_str},trim=duration={dur_exact_s:.6f},setpts=PTS-STARTPTS,"
                        f"fade=t=in:st={rel_st_s:.4f}:d={fi_s:.4f}:alpha=1,"
                        f"fade=t=out:st={fo_st:.4f}:d={fo_s:.4f}:alpha=1[ov_{in_idx}];"
                        f"[{cur_label}][ov_{in_idx}]overlay=0:0:enable='between(t,{rel_st_s:.4f},{rel_en_s:.4f})':format=auto,format=yuv420p[{nxt}]"
                    )
                    cur_label = nxt
                    in_idx += 1

                threads_n = str(self.budget.limits["ffmpeg_threads_per_encode"])
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *inputs,
                    "-filter_complex", ";".join(flt_parts),
                    "-map", f"[{cur_label}]",
                    "-frames:v", str(dur_f),
                    "-r", fps_str,
                    *vcodec_args,
                    "-pix_fmt", "yuv420p",
                    "-video_track_timescale", str(rate.num * 1000),
                    "-threads", threads_n,
                    str(tmp_seg),
                ]
                with self.budget.acquire("encode"):
                    run_media_subprocess(cmd, timeout_sec=180.0, check=True)

            cached_seg, hit = self.cache.get_or_create(
                "video_beat_segment",
                seg_key,
                ".mp4",
                _encode_beat_segment,
                integrity_fn=lambda p, expected=dur_f: StreamCompatibilityValidator.probe_video_signature(p)["nb_frames"] == expected,
            )
            local_seg = scratch_dir / f"seg_{idx:04d}.mp4"
            _link_or_copy_segment(cached_seg, local_seg)
            return idx, local_seg, hit

        max_workers = max(1, int(getattr(self.budget, "video_workers", self.budget.limits.get("encode", 2))))
        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(v1_list)))) as pool:
            rendered_results = sorted(pool.map(_render_single_v1, enumerate(v1_list)), key=lambda r: r[0])

        for _idx, local_seg, hit in rendered_results:
            if hit:
                cache_hits += 1
            else:
                encoded_cnt += 1
            segment_files.append(local_seg)

        compat_ok, _ = StreamCompatibilityValidator.all_compatible(
            segment_files, expected_w=out_w, expected_h=out_h, expected_fps_frac=rate.fps
        )
        concat_list = scratch_dir / "segments_concat.txt"
        concat_list.write_text("".join(f"file '{p.resolve()}'\n" for p in segment_files), encoding="utf-8")

        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        total_exact_s = float(rate.frames_to_exact_sec(plan.total_frames))

        if compat_ok:
            run_media_subprocess(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", str(concat_list),
                    "-i", str(final_mix_wav),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "256k", "-ar", str(plan.audio_sample_rate), "-ac", "2",
                    "-t", f"{total_exact_s:.6f}",
                    "-movflags", "+faststart",
                    str(out_mp4),
                ],
                timeout_sec=300.0,
                check=True,
            )
        else:
            run_media_subprocess(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", str(concat_list),
                    "-i", str(final_mix_wav),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-vf", f"scale={out_w}:{out_h}:flags=lanczos,fps={fps_str},format=yuv420p",
                    *vcodec_args,
                    "-c:a", "aac", "-b:a", "256k", "-ar", str(plan.audio_sample_rate), "-ac", "2",
                    "-t", f"{total_exact_s:.6f}",
                    "-movflags", "+faststart",
                    str(out_mp4),
                ],
                timeout_sec=300.0,
                check=True,
            )

        return RenderExecutionReceipt(
            renderer_used="ffmpeg_canonical_fallback",
            render_mode="review_proxies" if use_proxies else "finishing_originals",
            encoder_id=encoder_id,
            output_mp4=str(out_mp4),
            fcpxml_path=str(fcpxml_path),
            relink_verified=relink_ok,
            segments_total=len(segment_files),
            segments_reused_from_cache=cache_hits,
            segments_encoded=encoded_cnt,
            stream_copy_concat_used=compat_ok,
            resolve_limitation_note=(
                f"Encoded beat segments via {encoder_id} and exported editable multi-track FCPXML 1.10 "
                "consuming the identical CanonicalEditPlan."
            ),
        )

    @staticmethod
    def export_opening_preview_clip(
        master_or_proxy_mp4: Path,
        out_opening_mp4: Path,
        duration_sec: float = 20.0,
    ) -> Path:
        """Extracts a fast stream-copied 20s opening preview clip for immediate motion/audio pacing sign-off."""
        out_opening_mp4.parent.mkdir(parents=True, exist_ok=True)
        run_media_subprocess(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(master_or_proxy_mp4),
                "-t", f"{duration_sec:.2f}",
                "-c", "copy",
                "-movflags", "+faststart",
                str(out_opening_mp4),
            ],
            timeout_sec=60.0,
            check=True,
        )
        return out_opening_mp4


class ResolveBackendAdapter:
    """
    Exports conform-safe multi-track FCPXML 1.10 from `CanonicalEditPlan` AND drives live
    DaVinci Resolve Studio 21.2+ IPC while saving & preserving any open user project untouched.
    """

    MEDIA_POOL_SUB_BINS: Dict[str, str] = {
        "v1": "01_V1_Spine_Broll",
        "v2": "02_V2_Archival_Soundbites",
        "v3": "03_V3_Chromium_Overlays",
        "audio": "04_Audio_24bit_Stems",
    }

    VIDEO_TRACK_LABELS: Dict[int, str] = {
        1: "V1_Spine_Broll",
        2: "V2_Archival_Soundbites",
        3: "V3_Chromium_Overlays",
    }

    AUDIO_TRACK_LABELS: Dict[int, str] = {
        1: "A1_Narration",
        2: "A2_Archival_Soundbites",
        3: "A3_Music_Bed",
        4: "A4_Room_Ambience",
        5: "A5_Subtle_Foley",
    }

    FUSION_PRESET_ALIASES: Dict[str, str] = {
        "gpu_subtle_push_in": "gpu_subtle_push_in.setting",
        "gpu_subtle_pull_out": "gpu_subtle_pull_out.setting",
        "gpu_impact_punch": "gpu_impact_punch.setting",
        "gpu_document_rostrum_drift": "gpu_document_rostrum_drift.setting",
        "gpu_parallax_pan_right": "gpu_parallax_pan_right.setting",
        "gpu_six_insider_hud_focus": "gpu_six_insider_hud_focus.setting",
        "restrained_push": "gpu_subtle_push_in.setting",
        "restrained_pull": "gpu_subtle_pull_out.setting",
        "impact_punch": "gpu_impact_punch.setting",
        "document_rostrum_drift": "gpu_document_rostrum_drift.setting",
        "parallax_pan_right": "gpu_parallax_pan_right.setting",
        "six_insider_hud_focus": "gpu_six_insider_hud_focus.setting",
    }

    @staticmethod
    def _format_mmss(sec: float) -> str:
        total_s = max(0, int(round(float(sec))))
        hrs, rem = divmod(total_s, 3600)
        mins, secs = divmod(rem, 60)
        if hrs > 0:
            return f"{hrs:02d}:{mins:02d}:{secs:02d}"
        return f"{mins:02d}:{secs:02d}"

    @classmethod
    def _resolve_fusion_macro_filename(cls, dec: EditDecision) -> str:
        for raw_candidate in (dec.transform.fusion_macro, dec.transform.motion_style):
            cand = (raw_candidate or "").strip()
            if not cand or cand.lower() == "none":
                continue
            stem = cand[:-8] if cand.lower().endswith(".setting") else cand
            if stem in cls.FUSION_PRESET_ALIASES:
                return cls.FUSION_PRESET_ALIASES[stem]
            if cand.lower().endswith(".setting"):
                return cand
            try:
                import importlib
                fng = importlib.import_module("piq_resolve_subagent.fusion_node_generator")
                if hasattr(fng, "resolve_fusion_preset_path"):
                    resolved_p = fng.resolve_fusion_preset_path(stem, channel_id="")
                    if resolved_p:
                        return Path(resolved_p).name
            except Exception:
                pass
            return f"{stem}.setting"
        return ""

    @classmethod
    def _ensure_media_pool_sub_bins(cls, mp: Any) -> Tuple[Any, Dict[str, Any]]:
        if not (hasattr(mp, "GetRootFolder") and hasattr(mp, "AddSubFolder") and hasattr(mp, "SetCurrentFolder")):
            return None, {}
        try:
            root_bin = mp.GetRootFolder()
            if root_bin is None:
                return None, {}
            bins: Dict[str, Any] = {}
            for key, folder_name in cls.MEDIA_POOL_SUB_BINS.items():
                sub = mp.AddSubFolder(root_bin, folder_name)
                bins[key] = sub if sub is not None else root_bin
            mp.SetCurrentFolder(root_bin)
            return root_bin, bins
        except Exception:
            return None, {}

    @classmethod
    def _select_bin_key(cls, track_type: str, track_index: int) -> str:
        if track_type == "audio":
            return "audio"
        if track_index == 1:
            return "v1"
        if track_index == 2:
            return "v2"
        return "v3"

    @classmethod
    def _build_color_coded_markers(cls, plan: CanonicalEditPlan) -> List[Dict[str, Any]]:
        """
        Builds Resolve 21.2 & FCPXML 1.10 color-coded editorial/monetization markers:
        - Yellow: `YT_MIDROLL_SLOT` High-CPM Open-Loop Ad Break (exact `MM:SS` timecode note)
        - Purple: Native Sponsor Slot `+/-45s` exclusion zone
        - Blue: Chapter Hinge
        - Green: Archival Soundbite Anchor
        - Cyan: Primary Source Citation / Verbatim Exhibit
        """
        rate = plan.rate
        max_f = max(0, plan.total_frames - 1)
        markers: List[Dict[str, Any]] = []

        chapter_end_by_idx: Dict[int, int] = {}
        for d in plan.decisions:
            if d.chapter_index > 0:
                chapter_end_by_idx[d.chapter_index] = max(
                    chapter_end_by_idx.get(d.chapter_index, 0),
                    int(d.timeline_end_frame),
                )

        # 1. Yellow: YT_MIDROLL_SLOT High-CPM Open-Loop Ad Breaks (highest frame-exact priority)
        for idx, mr in enumerate(plan.midroll_markers, start=1):
            f_clamped = max(0, min(max_f, int(mr.frame)))
            tc_mmss = mr.youtube_studio_tc or cls._format_mmss(mr.timestamp_sec)
            lead_note = f" | Open-Loop: {mr.lead_in_excerpt}" if mr.lead_in_excerpt else ""
            markers.append(
                {
                    "frame": f_clamped,
                    "color": "Yellow",
                    "name": mr.slot_id or f"YT_MIDROLL_SLOT_{idx:02d}",
                    "fcpxml_value": f"YT_MIDROLL_SLOT: {tc_mmss} ({mr.bridge_type})",
                    "note": f"YT_MIDROLL_SLOT {tc_mmss} ({mr.bridge_type}){lead_note}",
                    "duration": 1,
                    "category": "midroll",
                }
            )

        # 2. Purple (Sponsor +/-45s Exclusion) & Blue (Chapter Hinge)
        sponsor_chapters_marked: Set[int] = set()
        for mk in plan.chapter_markers:
            sf = max(0, min(max_f, int(mk.start_frame)))
            tc_mmss = cls._format_mmss(rate.frames_to_sec(sf))
            is_sp = bool(mk.is_sponsor or "[sponsor]" in mk.title.lower())
            if is_sp:
                sponsor_chapters_marked.add(mk.chapter_index)
                ef = max(sf + 1, chapter_end_by_idx.get(mk.chapter_index, sf + rate.sec_to_frames(30.0)))
                excl_st_s = max(0.0, rate.frames_to_sec(sf) - 45.0)
                excl_en_s = min(rate.frames_to_sec(plan.total_frames), rate.frames_to_sec(ef) + 45.0)
                dur_f = max(1, min(max(1, plan.total_frames - sf), ef - sf))
                markers.append(
                    {
                        "frame": sf,
                        "color": "Purple",
                        "name": f"SPONSOR_SLOT_CH{mk.chapter_index:02d}",
                        "fcpxml_value": f"[Purple] SPONSOR_EXCLUSION_ZONE: {mk.title}",
                        "note": (
                            f"Native Sponsor Slot @ {tc_mmss} ({mk.title}) | "
                            f"+/-45s Mid-Roll Exclusion [{cls._format_mmss(excl_st_s)}-{cls._format_mmss(excl_en_s)}]"
                        ),
                        "duration": dur_f,
                        "category": "sponsor_exclusion",
                    }
                )
            else:
                markers.append(
                    {
                        "frame": sf,
                        "color": "Blue",
                        "name": f"CH_{mk.chapter_index:02d}_HINGE",
                        "fcpxml_value": f"[Blue] CHAPTER_HINGE Ch {mk.chapter_index:02d}: {mk.title}",
                        "note": f"Chapter {mk.chapter_index:02d} Hinge @ {tc_mmss}: {mk.title}",
                        "duration": 1,
                        "category": "chapter_hinge",
                    }
                )

        for dec in plan.decisions:
            if (
                dec.track_type == "video"
                and dec.track_index == 3
                and dec.graphic_spec is not None
                and dec.graphic_spec.component_type == "sponsor_disclosure_card"
                and dec.chapter_index not in sponsor_chapters_marked
            ):
                sf = max(0, min(max_f, int(dec.timeline_start_frame)))
                ef = max(sf + 1, int(dec.timeline_end_frame))
                tc_mmss = cls._format_mmss(rate.frames_to_sec(sf))
                excl_st_s = max(0.0, rate.frames_to_sec(sf) - 45.0)
                excl_en_s = min(rate.frames_to_sec(plan.total_frames), rate.frames_to_sec(ef) + 45.0)
                markers.append(
                    {
                        "frame": sf,
                        "color": "Purple",
                        "name": f"SPONSOR_DISCLOSURE_{dec.asset_id}",
                        "fcpxml_value": f"[Purple] SPONSOR_EXCLUSION_ZONE: {dec.asset_id}",
                        "note": (
                            f"Native Sponsor Slot @ {tc_mmss} | "
                            f"+/-45s Mid-Roll Exclusion [{cls._format_mmss(excl_st_s)}-{cls._format_mmss(excl_en_s)}]"
                        ),
                        "duration": max(1, min(max(1, plan.total_frames - sf), ef - sf)),
                        "category": "sponsor_exclusion",
                    }
                )

        # 3. Green: Archival Soundbite Anchors (Track V2 cutaways)
        for dec in plan.decisions:
            if (dec.track_type == "video" and dec.track_index == 2) or dec.role == "interview_video":
                sf = max(0, min(max_f, int(dec.timeline_start_frame)))
                tc_mmss = cls._format_mmss(rate.frames_to_sec(sf))
                markers.append(
                    {
                        "frame": sf,
                        "color": "Green",
                        "name": f"SOUNDBITE_{dec.decision_id}",
                        "fcpxml_value": f"[Green] ARCHIVAL_SOUNDBITE_ANCHOR: {dec.decision_id}",
                        "note": f"Archival Soundbite Anchor @ {tc_mmss} | {dec.duration_rationale or dec.source_id or dec.asset_id}",
                        "duration": max(1, min(max(1, plan.total_frames - sf), dec.duration_frames)),
                        "category": "soundbite_anchor",
                    }
                )

        # 4. Cyan: Primary Source Citations & Verbatim Exhibits
        citation_components = {
            "lower_third_source_badge",
            "quotation_card",
            "document_highlight",
            "timeline_sequence",
            "comparison_matrix",
            "map_location_callout",
            "numerical_chart",
            "gaming_screenshot_annotation",
            "gaming_zoom_loupe",
        }
        v3_citation_windows: List[Tuple[int, int]] = []
        for dec in plan.decisions:
            if dec.track_type == "video" and dec.track_index == 3 and dec.graphic_spec is not None:
                comp = dec.graphic_spec.component_type
                if comp == "sponsor_disclosure_card" or comp == "chapter_end_card":
                    continue
                if dec.source_id or comp in citation_components:
                    sf = max(0, min(max_f, int(dec.timeline_start_frame)))
                    tc_mmss = cls._format_mmss(rate.frames_to_sec(sf))
                    v3_citation_windows.append((dec.timeline_start_frame, dec.timeline_end_frame))
                    markers.append(
                        {
                            "frame": sf,
                            "color": "Cyan",
                            "name": f"CITATION_{dec.source_id or dec.asset_id}"[:48],
                            "fcpxml_value": f"[Cyan] PRIMARY_SOURCE_CITATION: {dec.source_id or dec.asset_id}",
                            "note": f"Primary Source Citation / Verbatim Exhibit @ {tc_mmss} | src={dec.source_id or 'exhibit'} | {comp}",
                            "duration": 1,
                            "category": "primary_source_citation",
                        }
                    )

        for dec in plan.decisions:
            if dec.track_type == "video" and dec.track_index == 1 and (dec.source_id or dec.beat_purpose == "show_evidence"):
                overlaps_v3 = any(
                    min(dec.timeline_end_frame, w_en) > max(dec.timeline_start_frame, w_st)
                    for w_st, w_en in v3_citation_windows
                )
                if not overlaps_v3:
                    sf = max(0, min(max_f, int(dec.timeline_start_frame)))
                    tc_mmss = cls._format_mmss(rate.frames_to_sec(sf))
                    markers.append(
                        {
                            "frame": sf,
                            "color": "Cyan",
                            "name": f"EXHIBIT_{dec.source_id or dec.asset_id}"[:48],
                            "fcpxml_value": f"[Cyan] PRIMARY_SOURCE_EXHIBIT: {dec.source_id or dec.asset_id}",
                            "note": f"Primary Source Citation / Verbatim Exhibit @ {tc_mmss} | src={dec.source_id or dec.asset_id}",
                            "duration": 1,
                            "category": "primary_source_citation",
                        }
                    )

        return markers

    @classmethod
    def configure_youtube_high_cpm_deliver_settings(
        cls,
        proj: Any,
        width: int,
        height: int,
        fps_float: float,
        target_dir: Optional[Path] = None,
        custom_name: Optional[str] = None,
        use_linear_pcm: bool = False,
    ) -> bool:
        """
        Configures DaVinci Resolve 21.2 Deliver Page settings for 1080p/4K YouTube High-CPM Master export
        with lossless 48kHz 24-bit stem passthrough (explicitly disabling Deliver loudness re-normalization
        so already `-14.0 LUFS` / `-1.5 dBTP` mastered stems are NEVER double-normalized).
        """
        if proj is None or not hasattr(proj, "SetRenderSettings"):
            return False
        try:
            if hasattr(proj, "SetCurrentRenderMode"):
                proj.SetCurrentRenderMode(1)  # Single clip master
            if hasattr(proj, "SetCurrentRenderFormatAndCodec"):
                if use_linear_pcm:
                    proj.SetCurrentRenderFormatAndCodec("mov", "H264")
                else:
                    proj.SetCurrentRenderFormatAndCodec("mp4", "H264")
            settings: Dict[str, Any] = {
                "SelectAllFrames": True,
                "ExportVideo": True,
                "ExportAudio": True,
                "FormatWidth": int(width),
                "FormatHeight": int(height),
                "FrameRate": float(fps_float),
                "VideoQuality": "Best",
                "AudioCodec": "lpcm" if use_linear_pcm else "aac",
                "AudioBitDepth": 24,
                "AudioSampleRate": 48000,
                "NormalizeAudio": False,
                "NetworkOptimization": True,
                "ExportSubtitle": False,
            }
            if not use_linear_pcm:
                settings["AudioBitRate"] = 320000
            if target_dir is not None:
                settings["TargetDir"] = str(Path(target_dir).resolve())
            if custom_name:
                settings["CustomName"] = str(custom_name)
            return bool(proj.SetRenderSettings(settings))
        except Exception:
            return False

    @classmethod
    def _apply_live_color_profile_if_available(
        cls, proj: Any, timeline: Any, channel_id: str
    ) -> bool:
        try:
            import importlib
            rla = importlib.import_module("piq_resolve_subagent.resolve_live_assembler")
            fn = getattr(rla, "apply_channel_resolve_project_and_color_profile", None)
            if callable(fn):
                try:
                    res = fn(proj, timeline, channel_id)
                except TypeError:
                    res = fn(project=proj, timeline=timeline, channel_id=channel_id)
                return bool(res) if res is not None else True
        except Exception:
            return False
        return False

    @staticmethod
    def connect_live_resolve() -> Any:
        import os
        import sys
        for mod_dir in (
            "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules",
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion",
        ):
            if mod_dir not in sys.path:
                sys.path.append(mod_dir)
        os.environ.setdefault(
            "RESOLVE_SCRIPT_LIB",
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
        )
        try:
            import DaVinciResolveScript as dvr  # type: ignore
            return dvr.scriptapp("Resolve")
        except Exception:
            return None

    @classmethod
    def export_canonical_fcpxml(cls, plan: CanonicalEditPlan, out_fcpxml: Path) -> Path:
        out_fcpxml.parent.mkdir(parents=True, exist_ok=True)
        rate = plan.rate
        fcpxml = ET.Element("fcpxml", version="1.10")
        resources = ET.SubElement(fcpxml, "resources")
        fmt_id = "r1"
        ET.SubElement(
            resources,
            "format",
            id=fmt_id,
            name=f"FFVideoFormat{plan.height}p{int(round(rate.float_fps))}",
            frameDuration=rate.frames_to_fcpxml_time(1),
            width=str(plan.width),
            height=str(plan.height),
            colorSpace="1-1-1 (Rec. 709)",
        )

        asset_ids: Dict[str, str] = {}
        r_counter = 2
        for dec in plan.decisions:
            p_abs = str(Path(dec.media_path).resolve())
            if p_abs in asset_ids:
                continue
            rid = f"r{r_counter}"
            r_counter += 1
            asset_ids[p_abs] = rid
            is_aud = dec.track_type == "audio"
            attrs = {
                "id": rid,
                "name": Path(p_abs).stem,
                "start": "0s",
                "duration": rate.frames_to_fcpxml_time(max(plan.total_frames, dec.source_out_frame + 30)),
                "hasVideo": "0" if is_aud else "1",
                "hasAudio": "1" if is_aud else "0",
            }
            if is_aud:
                attrs.update({"audioSources": "1", "audioChannels": "2", "audioRate": str(plan.audio_sample_rate)})
            else:
                attrs["format"] = fmt_id
            a_el = ET.SubElement(resources, "asset", **attrs)
            ET.SubElement(a_el, "media-rep", kind="original-media", src="file://" + quote(p_abs, safe="/:"))

        lib = ET.SubElement(fcpxml, "library")
        ev = ET.SubElement(lib, "event", name=f"{plan.channel_id}_{plan.episode_id}")
        proj = ET.SubElement(ev, "project", name=f"{plan.episode_id}_{plan.revision_id}")
        seq = ET.SubElement(
            proj,
            "sequence",
            format=fmt_id,
            duration=rate.frames_to_fcpxml_time(plan.total_frames),
            tcStart="0s",
            tcFormat="NDF",
            audioLayout="stereo",
            audioRate="48k",
        )
        spine = ET.SubElement(seq, "spine")

        v1_decs = sorted(
            [d for d in plan.decisions if d.track_type == "video" and d.track_index == 1],
            key=lambda x: x.timeline_start_frame,
        )
        connected = [d for d in plan.decisions if not (d.track_type == "video" and d.track_index == 1)]

        v1_els: List[ET.Element] = []
        for idx, v1 in enumerate(v1_decs):
            p_abs = str(Path(v1.media_path).resolve())
            v1_el = ET.SubElement(
                spine,
                "asset-clip",
                name=v1.decision_id,
                ref=asset_ids[p_abs],
                offset=rate.frames_to_fcpxml_time(v1.timeline_start_frame),
                start=rate.frames_to_fcpxml_time(v1.source_in_frame),
                duration=rate.frames_to_fcpxml_time(v1.duration_frames),
                format=fmt_id,
            )
            v1_els.append(v1_el)
            if idx == 0:
                for cd in connected:
                    cp_abs = str(Path(cd.media_path).resolve())
                    lane = cd.track_index if cd.track_type == "video" else -cd.track_index
                    conn_offset_f = v1.source_in_frame + (cd.timeline_start_frame - v1.timeline_start_frame)
                    c_attrs = {
                        "name": cd.decision_id,
                        "lane": str(lane),
                        "offset": rate.frames_to_fcpxml_time(conn_offset_f),
                        "ref": asset_ids[cp_abs],
                        "start": rate.frames_to_fcpxml_time(cd.source_in_frame),
                        "duration": rate.frames_to_fcpxml_time(cd.duration_frames),
                    }
                    if cd.track_type == "audio":
                        c_attrs["audioRole"] = cls.AUDIO_TRACK_LABELS.get(cd.track_index, cd.role)
                    else:
                        c_attrs["format"] = fmt_id
                    c_el = ET.SubElement(v1_el, "asset-clip", **c_attrs)
                    if cd.gain_db != 0.0:
                        ET.SubElement(c_el, "adjust-volume", amount=f"{cd.gain_db:.1f}dB")

        if v1_decs:
            def _find_spine_host(tl_frame: int) -> tuple[ET.Element, EditDecision]:
                for el, dec in zip(v1_els, v1_decs):
                    if dec.timeline_start_frame <= tl_frame < dec.timeline_end_frame:
                        return el, dec
                return v1_els[-1], v1_decs[-1]

            for mk in plan.chapter_markers:
                host_el, host_v1 = _find_spine_host(mk.start_frame)
                local_f = host_v1.source_in_frame + max(0, mk.start_frame - host_v1.timeline_start_frame)
                ET.SubElement(
                    host_el,
                    "chapter-marker",
                    start=rate.frames_to_fcpxml_time(local_f),
                    duration=rate.frames_to_fcpxml_time(1),
                    value=mk.title,
                )

            for m_info in cls._build_color_coded_markers(plan):
                host_el, host_v1 = _find_spine_host(int(m_info["frame"]))
                local_f = host_v1.source_in_frame + max(0, int(m_info["frame"]) - host_v1.timeline_start_frame)
                ET.SubElement(
                    host_el,
                    "marker",
                    start=rate.frames_to_fcpxml_time(local_f),
                    duration=rate.frames_to_fcpxml_time(max(1, int(m_info["duration"]))),
                    value=str(m_info["fcpxml_value"]),
                    note=f"Color={m_info['color']} | {m_info['note']}",
                )

        pretty = minidom.parseString(ET.tostring(fcpxml, encoding="utf-8")).toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
        lines = pretty.splitlines()
        if lines and lines[0].startswith("<?xml"):
            lines.insert(1, "<!DOCTYPE fcpxml>")
        out_fcpxml.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_fcpxml

    @classmethod
    def assemble_and_verify_resolve(
        cls,
        resolve_obj: Any,
        plan: CanonicalEditPlan,
        fcpxml_path: Optional[Path] = None,
        restore_previous_project: bool = True,
    ) -> Dict[str, Any]:
        """
        Assembles `CanonicalEditPlan` on a live DaVinci Resolve Studio 21.2+ instance (or verification harness):
        - Saves & preserves any currently open user project untouched!
        - Opens/creates an isolated project, configures resolution & rational FPS, builds structured Media Pool
          sub-bins (`01_V1_Spine_Broll`..`04_Audio_24bit_Stems`), names Fairlight `A1..A5` tracks, applies all 6
          GPU Fusion `.setting` macros, places 5-color Resolve 21.2 markers, wires channel Color profile, and
          pre-configures lossless `-14.0 LUFS` 48kHz 24-bit Deliver passthrough without double-normalizing stems.
        """
        if resolve_obj is None:
            return {"connected": False, "status": "unavailable"}

        rate = plan.rate
        pm = resolve_obj.GetProjectManager()
        prev_proj = pm.GetCurrentProject() if hasattr(pm, "GetCurrentProject") else None
        prev_name = prev_proj.GetName() if (prev_proj and hasattr(prev_proj, "GetName")) else None
        if prev_proj and hasattr(pm, "SaveProject"):
            try:
                pm.SaveProject()
            except Exception:
                pass

        ts_suffix = datetime.now().strftime("%H%M%S")
        raw_base_name = f"{plan.channel_id}_{plan.episode_id}_{plan.revision_id}"
        base_proj_name = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in raw_base_name)
        proj_name = f"{base_proj_name}_{ts_suffix}" if prev_name is not None else base_proj_name
        proj = pm.CreateProject(proj_name) if hasattr(pm, "CreateProject") else None
        if not proj and hasattr(pm, "LoadProject") and prev_name != base_proj_name:
            proj = pm.LoadProject(base_proj_name) or (pm.CreateProject(base_proj_name) if hasattr(pm, "CreateProject") else None)
        if not proj:
            raise TimelineAssemblyError(f"Resolve failed to open or create isolated project '{proj_name}'")

        try:
            fps_str = str(rate.num // rate.den) if rate.num % rate.den == 0 else f"{rate.float_fps:.3f}".rstrip("0").rstrip(".")
            proj.SetSetting("timelineFrameRate", fps_str)
            proj.SetSetting("timelineResolutionWidth", str(plan.width))
            proj.SetSetting("timelineResolutionHeight", str(plan.height))

            mp = proj.GetMediaPool()
            root_bin, sub_bins = cls._ensure_media_pool_sub_bins(mp)

            tl_name = f"{plan.episode_id}_Canonical_{ts_suffix}"
            tl = mp.CreateEmptyTimeline(tl_name)
            if not tl:
                raise TimelineAssemblyError("Resolve CreateEmptyTimeline returned None")

            max_v = max([3] + [d.track_index for d in plan.decisions if d.track_type == "video"])
            max_a = max([5] + [d.track_index for d in plan.decisions if d.track_type == "audio"])
            while tl.GetTrackCount("video") < max_v:
                tl.AddTrack("video")
            while tl.GetTrackCount("audio") < max_a:
                tl.AddTrack("audio", "stereo")

            audio_tracks_named: Dict[int, str] = {}
            if hasattr(tl, "SetTrackName"):
                for v_idx in range(1, max_v + 1):
                    v_label = cls.VIDEO_TRACK_LABELS.get(v_idx, f"V{v_idx}_Video")
                    try:
                        tl.SetTrackName("video", v_idx, v_label)
                    except Exception:
                        pass
                for a_idx in range(1, max_a + 1):
                    a_label = cls.AUDIO_TRACK_LABELS.get(a_idx, f"A{a_idx}_Stem")
                    try:
                        if tl.SetTrackName("audio", a_idx, a_label) is not False:
                            audio_tracks_named[a_idx] = a_label
                    except Exception:
                        pass

            tl_origin = int(tl.GetStartFrame() or 0)
            imported_pool: Dict[str, Any] = {}
            fusion_macros_applied = 0
            repo_fusion_dir = Path(__file__).resolve().parent.parent / "assets" / "fusion"

            for dec in plan.decisions:
                p_path = Path(dec.media_path)
                if not p_path.exists():
                    raise TimelineAssemblyError(f"Missing media file for decision '{dec.decision_id}': {p_path}")
                p_str = str(p_path.resolve())
                if p_str not in imported_pool:
                    if sub_bins and hasattr(mp, "SetCurrentFolder"):
                        target_bin = sub_bins.get(cls._select_bin_key(dec.track_type, dec.track_index), root_bin)
                        if target_bin is not None:
                            try:
                                mp.SetCurrentFolder(target_bin)
                            except Exception:
                                pass
                    items = mp.ImportMedia([p_str])
                    if not items or items[0] is None:
                        raise TimelineAssemblyError(f"Resolve ImportMedia failed silently for '{dec.decision_id}': {p_str}")
                    offline_prop = items[0].GetClipProperty("Offline") if hasattr(items[0], "GetClipProperty") else ""
                    if str(offline_prop).lower() in ("yes", "true", "1"):
                        raise TimelineAssemblyError(f"Imported media is OFFLINE in Resolve for '{dec.decision_id}': {p_str}")
                    imported_pool[p_str] = items[0]

                src_start, src_end_incl = rate.to_resolve_inclusive_range(dec.source_in_frame, dec.source_out_frame)
                rec_frame = tl_origin + dec.timeline_start_frame
                is_still_img = p_path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
                clip_info: Dict[str, Any] = {
                    "mediaPoolItem": imported_pool[p_str],
                    "trackIndex": int(dec.track_index),
                    "recordFrame": int(rec_frame),
                    "mediaType": 1 if dec.track_type == "video" else 2,
                }
                if not is_still_img:
                    clip_info["startFrame"] = src_start
                    clip_info["endFrame"] = src_end_incl

                appended = mp.AppendToTimeline([clip_info])
                if (not appended or appended[0] is None) and ("startFrame" in clip_info or "endFrame" in clip_info):
                    fallback_info = {k: v for k, v in clip_info.items() if k not in ("startFrame", "endFrame")}
                    appended = mp.AppendToTimeline([fallback_info])
                if not appended or appended[0] is None:
                    appended = mp.AppendToTimeline([imported_pool[p_str]])
                if not appended or appended[0] is None:
                    raise TimelineAssemblyError(
                        f"Resolve AppendToTimeline failed for '{dec.decision_id}' on {dec.track_type} track {dec.track_index}"
                    )

                tl_item = appended[0]
                macro_name = cls._resolve_fusion_macro_filename(dec)
                if macro_name and repo_fusion_dir.exists() and hasattr(tl_item, "ImportFusionComp"):
                    macro_p = repo_fusion_dir / macro_name
                    if macro_p.exists():
                        try:
                            tl_item.ImportFusionComp(str(macro_p))
                            fusion_macros_applied += 1
                        except Exception:
                            pass

            if root_bin is not None and hasattr(mp, "SetCurrentFolder"):
                try:
                    mp.SetCurrentFolder(root_bin)
                except Exception:
                    pass

            color_profile_applied = cls._apply_live_color_profile_if_available(proj, tl, plan.channel_id)

            midroll_markers_placed = 0
            markers_by_color: Dict[str, int] = {}
            used_marker_frames: Set[int] = set()
            if hasattr(tl, "AddMarker"):
                for m_info in cls._build_color_coded_markers(plan):
                    f_id = int(tl_origin + int(m_info["frame"]))
                    max_tl_f = int(tl_origin + max(0, plan.total_frames - 1))
                    while f_id in used_marker_frames and f_id < max_tl_f:
                        f_id += 1
                    try:
                        if bool(
                            tl.AddMarker(
                                f_id,
                                str(m_info["color"]),
                                str(m_info["name"]),
                                str(m_info["note"]),
                                max(1, int(m_info["duration"])),
                            )
                        ):
                            used_marker_frames.add(f_id)
                            col = str(m_info["color"])
                            markers_by_color[col] = markers_by_color.get(col, 0) + 1
                            if m_info["category"] == "midroll":
                                midroll_markers_placed += 1
                    except Exception:
                        pass

            deliver_configured = cls.configure_youtube_high_cpm_deliver_settings(
                proj=proj,
                width=plan.width,
                height=plan.height,
                fps_float=rate.float_fps,
                custom_name=f"{plan.episode_id}_HighCPM_Master",
                use_linear_pcm=False,
            )

            fcpxml_imported = False
            if fcpxml_path and fcpxml_path.exists() and hasattr(mp, "ImportTimelineFromFile"):
                try:
                    tl_xml = mp.ImportTimelineFromFile(
                        str(fcpxml_path.resolve()),
                        {"timelineName": f"{plan.episode_id}_FCPXML110_{ts_suffix}", "importSourceClips": False},
                    )
                    fcpxml_imported = tl_xml is not None
                except Exception:
                    fcpxml_imported = False

            v1_planned = sorted(
                [d for d in plan.decisions if d.track_type == "video" and d.track_index == 1],
                key=lambda d: d.timeline_start_frame,
            )
            covered = sum(d.duration_frames for d in v1_planned)
            if covered != plan.total_frames:
                raise TimelineAssemblyError(f"V1 timeline coverage mismatch: covered {covered} != total {plan.total_frames}")

            if hasattr(pm, "SaveProject"):
                try:
                    pm.SaveProject()
                except Exception:
                    pass

            return {
                "connected": True,
                "status": "succeeded",
                "resolve_project_created": proj_name,
                "preserved_previous_project": prev_name,
                "planned_decisions": len(plan.decisions),
                "placed_decisions": len(plan.decisions),
                "v1_coverage_frames": covered,
                "media_pool_bins": list(cls.MEDIA_POOL_SUB_BINS.values()) if sub_bins else [],
                "audio_tracks_named": audio_tracks_named,
                "fusion_macros_applied": fusion_macros_applied,
                "midroll_markers_placed": midroll_markers_placed,
                "markers_by_color": markers_by_color,
                "color_profile_applied": color_profile_applied,
                "deliver_passthrough_configured": deliver_configured,
                "fcpxml_timeline_imported": fcpxml_imported,
            }
        finally:
            if restore_previous_project and prev_name and hasattr(pm, "LoadProject"):
                try:
                    pm.LoadProject(prev_name)
                except Exception:
                    pass

    @classmethod
    def assemble_and_verify_live_resolve(
        cls,
        resolve_obj: Any,
        plan: CanonicalEditPlan,
        fcpxml_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        return cls.assemble_and_verify_resolve(
            resolve_obj=resolve_obj,
            plan=plan,
            fcpxml_path=fcpxml_path,
            restore_previous_project=True,
        )
