"""
Split-Layer Top-Production Overlay Choreographer & Tactile Sound Designer (v3.2)
- Enforces `>= 3.2s` minimum reading hold on `quotation_card` and `document_highlight`.
- Blocks V3 clutter over V2 soundbites (except `lower_third_source_badge`).
- Supports all 6 GPU Fusion 21.2 `.setting` presets (`gpu_subtle_push_in`, `gpu_subtle_pull_out`,
  `gpu_impact_punch`, `gpu_document_rostrum_drift`, `gpu_parallax_pan_right`,
  `gpu_six_insider_hud_focus`).
- Supports both the 8 PIQ HTML templates and the 11 `studio_core` broadcast components.
"""
from __future__ import annotations

from fractions import Fraction
import html
import math
from pathlib import Path
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple
import wave

import numpy as np

from .cpm_retention_planner import (
    EVIDENCE_HOLD_TEMPLATES,
    MIN_EVIDENCE_HOLD_SEC,
    EditDecisionPlan,
    ResolveTransformSpec,
    TrackClipPlacement,
    fps_to_fraction,
    frames_to_sec_rational,
)
from .fusion_node_generator import (
    DEFAULT_FUSION_ASSETS_DIR,
    FUSION_PRESET_NAMES,
    FUSION_PRESET_REGISTRY,
    normalize_channel_id,
    normalize_preset_id,
    resolve_fusion_preset,
)
from .procedural_score_mixer import ProceduralDocumentaryMixer

ALLOWED_V2_SOUNDBITE_OVERLAYS: Tuple[str, ...] = ("lower_third_source_badge",)
SUPPORTED_GPU_FUSION_PRESETS: Tuple[str, ...] = FUSION_PRESET_NAMES

STUDIO_CORE_11_COMPONENTS: Tuple[str, ...] = (
    "lower_third_source_badge",
    "quotation_card",
    "document_highlight",
    "timeline_sequence",
    "comparison_matrix",
    "map_location_callout",
    "numerical_chart",
    "chapter_end_card",
    "gaming_screenshot_annotation",
    "gaming_zoom_loupe",
    "sponsor_disclosure_card",
)


def _cubic_bezier_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - ((1.0 - t) ** 3.2)


def is_v2_soundbite(pl: TrackClipPlacement) -> bool:
    """Identifies V2 archival soundbite/interview cutaways (excluding PiP/50-50 layout panes)."""
    if pl.track_type != "video" or pl.track_index != 2:
        return False
    role_l = (pl.role or "").strip().lower()
    tpl_l = (pl.template_name or "").strip().lower()
    if role_l in ("pip_subject", "split_right") or tpl_l in ("pip_dossier_stamp", "split_screen_5050"):
        return False
    return True


class OverlayChoreographer:
    """Renders V3 ProRes 4444 overlays, enforces hold/clutter gates, and resolves all 6 GPU Fusion presets."""

    MIN_EVIDENCE_HOLD_SEC: float = MIN_EVIDENCE_HOLD_SEC
    EVIDENCE_HOLD_TEMPLATES: Tuple[str, ...] = EVIDENCE_HOLD_TEMPLATES
    ALLOWED_V2_SOUNDBITE_OVERLAYS: Tuple[str, ...] = ALLOWED_V2_SOUNDBITE_OVERLAYS
    SUPPORTED_GPU_FUSION_PRESETS: Tuple[str, ...] = SUPPORTED_GPU_FUSION_PRESETS

    def __init__(
        self,
        template_dir: Optional[Path] = None,
        smooth_30fps_transitions: bool = True,
        channel_id: str = "power_in_question",
        fusion_assets_dir: Optional[Path] = None,
    ):
        self.template_dir = template_dir or (Path(__file__).resolve().parent / "templates")
        self.smooth_30fps_transitions = smooth_30fps_transitions
        self.channel_id = normalize_channel_id(channel_id)
        self.fusion_assets_dir = fusion_assets_dir or DEFAULT_FUSION_ASSETS_DIR
        self._pw = None

    @classmethod
    def resolve_clip_fusion_preset(
        cls,
        pl: TrackClipPlacement,
        channel_id: str = "power_in_question",
        previous_preset: str = "",
    ) -> str:
        norm_channel = normalize_channel_id(channel_id)
        existing = normalize_preset_id(pl.transform.fusion_macro if pl.transform and pl.transform.fusion_macro else "")
        if existing in FUSION_PRESET_REGISTRY and existing != previous_preset:
            return existing

        tpl = (pl.template_name or "").strip().lower()
        is_hook = pl.record_start_frame == 0 or "[0:28 shield]" in (pl.note or "").lower() or is_v2_soundbite(pl)
        is_doc = tpl in ("quotation_card", "document_highlight", "pip_dossier_stamp") or "rostrum" in (pl.note or "").lower()
        is_hud = tpl in ("gaming_screenshot_annotation", "gaming_zoom_loupe") or "hud" in (pl.note or "").lower()
        motion_hint = "parallax_pan_right" if tpl in ("progressive_cards", "timeline_sequence", "map_location_callout") else ""

        return resolve_fusion_preset(
            channel_id=norm_channel,
            beat_index=max(0, int(pl.beat_index) - 1),
            preset=existing if existing != previous_preset else "",
            motion_style=motion_hint,
            is_document=is_doc,
            is_hook=is_hook,
            is_hud=is_hud,
            previous_preset=previous_preset,
        )

    @classmethod
    def enforce_choreography_rules(
        cls,
        plan: EditDecisionPlan,
        channel_id: str = "power_in_question",
    ) -> Dict[str, int]:
        """
        Enforces V3 editorial gates and GPU Fusion preset validity in-place on `plan`:
        1. `>= 3.2s` minimum hold on `quotation_card` and `document_highlight`.
        2. Blocks V3 clutter overlapping V2 soundbites (permitting ONLY `lower_third_source_badge`).
        3. Resolves V3-to-V3 collisions caused by extended evidence holds.
        4. Ensures all 6 GPU Fusion presets are valid on V1/V2 transforms.
        """
        fps_frac = fps_to_fraction(plan.fps)
        min_ev_frames = math.ceil(float(Fraction(str(cls.MIN_EVIDENCE_HOLD_SEC)) * fps_frac))
        min_generic_frames = math.ceil(float(Fraction("1.5") * fps_frac))
        norm_channel = normalize_channel_id(channel_id)

        holds_extended = 0
        clutter_blocked = 0
        v3_collisions_resolved = 0
        presets_assigned = 0

        soundbite_windows = [
            (int(p.record_start_frame), int(p.record_end_frame))
            for p in plan.placements
            if is_v2_soundbite(p)
        ]

        kept_placements: List[TrackClipPlacement] = []
        blocked_beats: set[Tuple[int, int]] = set()

        for pl in plan.placements:
            if pl.track_type != "video" or pl.track_index != 3:
                kept_placements.append(pl)
                continue

            tpl = (pl.template_name or pl.template_payload.get("component") or "").strip()
            st_f = int(pl.record_start_frame)
            en_f = int(pl.record_end_frame)

            # Gate 1: Block V3 clutter over V2 soundbites (except lower_third_source_badge)
            if tpl not in cls.ALLOWED_V2_SOUNDBITE_OVERLAYS and soundbite_windows:
                drop_v3 = False
                req_min_f = min_ev_frames if tpl in cls.EVIDENCE_HOLD_TEMPLATES else min_generic_frames
                for sb_st, sb_en in soundbite_windows:
                    if st_f < sb_en and en_f > sb_st:
                        before_len = sb_st - st_f
                        after_len = en_f - sb_en
                        if before_len >= req_min_f and before_len >= after_len:
                            en_f = sb_st
                            clutter_blocked += 1
                        elif after_len >= req_min_f:
                            st_f = sb_en
                            clutter_blocked += 1
                        else:
                            drop_v3 = True
                            clutter_blocked += 1
                            break
                if drop_v3:
                    blocked_beats.add((pl.chapter_index, pl.beat_index))
                    continue

            # Gate 2: Enforce >= 3.2s hold on quotation_card and document_highlight
            if tpl in cls.EVIDENCE_HOLD_TEMPLATES:
                cur_dur_f = en_f - st_f
                if cur_dur_f < min_ev_frames:
                    target_en = st_f + min_ev_frames
                    if plan.total_frames >= min_ev_frames and target_en > plan.total_frames:
                        en_f = int(plan.total_frames)
                        st_f = max(0, en_f - min_ev_frames)
                    else:
                        en_f = target_en
                    # Re-verify we did not expand into a V2 soundbite window
                    if any(st_f < sb_en and en_f > sb_st for sb_st, sb_en in soundbite_windows):
                        blocked_beats.add((pl.chapter_index, pl.beat_index))
                        clutter_blocked += 1
                        continue
                    holds_extended += 1

            new_dur_f = max(1, en_f - st_f)
            pl.record_start_frame = st_f
            pl.record_end_frame = en_f
            pl.source_end_frame = int(pl.source_start_frame) + new_dur_f
            if isinstance(pl.template_payload, dict):
                dur_s = round(float(frames_to_sec_rational(new_dur_f, fps_frac)), 3)
                if tpl in cls.EVIDENCE_HOLD_TEMPLATES:
                    dur_s = max(cls.MIN_EVIDENCE_HOLD_SEC, dur_s)
                pl.template_payload["duration_sec"] = dur_s
            kept_placements.append(pl)

        # Drop orphaned tactile SFX hits belonging to blocked V3 clutter cards
        if blocked_beats:
            kept_placements = [
                p
                for p in kept_placements
                if not (
                    p.track_type == "audio"
                    and p.role == "sfx_hit"
                    and (p.chapter_index, p.beat_index) in blocked_beats
                    and p.beat_index > 0
                )
            ]

        # Gate 3: Resolve V3-to-V3 frame overlaps cleanly while preserving >= 3.2s evidence holds
        v3_sorted = sorted(
            [p for p in kept_placements if p.track_type == "video" and p.track_index == 3],
            key=lambda x: (x.record_start_frame, x.record_end_frame),
        )
        v3_to_remove: set[int] = set()
        prev_v3: Optional[TrackClipPlacement] = None
        for cur_v3 in v3_sorted:
            if prev_v3 is None:
                prev_v3 = cur_v3
                continue
            if cur_v3.record_start_frame < prev_v3.record_end_frame:
                prev_tpl = (prev_v3.template_name or "").strip()
                cur_tpl = (cur_v3.template_name or "").strip()
                prev_min = min_ev_frames if prev_tpl in cls.EVIDENCE_HOLD_TEMPLATES else min_generic_frames
                cur_min = min_ev_frames if cur_tpl in cls.EVIDENCE_HOLD_TEMPLATES else min_generic_frames

                # Try trimming prev_v3 end first if it keeps prev_min, else shift/trim cur_v3
                if (cur_v3.record_start_frame - prev_v3.record_start_frame) >= prev_min:
                    prev_v3.record_end_frame = cur_v3.record_start_frame
                    prev_dur = prev_v3.record_end_frame - prev_v3.record_start_frame
                    prev_v3.source_end_frame = prev_v3.source_start_frame + prev_dur
                    prev_v3.template_payload["duration_sec"] = round(float(frames_to_sec_rational(prev_dur, fps_frac)), 3)
                    v3_collisions_resolved += 1
                    prev_v3 = cur_v3
                elif (cur_v3.record_end_frame - prev_v3.record_end_frame) >= cur_min:
                    cur_v3.record_start_frame = prev_v3.record_end_frame
                    cur_dur = cur_v3.record_end_frame - cur_v3.record_start_frame
                    cur_v3.source_end_frame = cur_v3.source_start_frame + cur_dur
                    cur_v3.template_payload["duration_sec"] = round(float(frames_to_sec_rational(cur_dur, fps_frac)), 3)
                    v3_collisions_resolved += 1
                    prev_v3 = cur_v3
                else:
                    v3_to_remove.add(id(cur_v3))
                    v3_collisions_resolved += 1
            else:
                prev_v3 = cur_v3

        if v3_to_remove:
            kept_placements = [p for p in kept_placements if id(p) not in v3_to_remove]

        # Gate 4: Validate / assign the 6 GPU Fusion presets across V1 placements
        prev_macro = ""
        for pl in sorted(
            [p for p in kept_placements if p.track_type == "video" and p.track_index == 1],
            key=lambda x: x.record_start_frame,
        ):
            if pl.transform is None:
                pl.transform = ResolveTransformSpec()
            if pl.template_name == "split_screen_5050" and pl.transform.fusion_macro is None:
                continue
            cur_macro = normalize_preset_id(pl.transform.fusion_macro or "")
            if cur_macro not in FUSION_PRESET_REGISTRY:
                resolved = cls.resolve_clip_fusion_preset(pl, channel_id=norm_channel, previous_preset=prev_macro)
                pl.transform.fusion_macro = resolved
                cur_macro = resolved
                presets_assigned += 1
            prev_macro = cur_macro

        plan.placements = kept_placements
        if plan.total_frames > 0:
            max_end = max((p.record_end_frame for p in plan.placements), default=plan.total_frames)
            if max_end > plan.total_frames:
                plan.total_frames = max_end
                plan.total_duration_sec = round(float(frames_to_sec_rational(plan.total_frames, fps_frac)), 3)

        return {
            "holds_extended": holds_extended,
            "clutter_blocked": clutter_blocked,
            "v3_collisions_resolved": v3_collisions_resolved,
            "presets_assigned": presets_assigned,
        }

    def choreograph_plan(self, plan: EditDecisionPlan, channel_id: Optional[str] = None) -> Dict[str, int]:
        return self.enforce_choreography_rules(plan, channel_id=channel_id or self.channel_id)

    def _get_renderer(self):
        if self._pw is None:
            from jinja2 import Environment, FileSystemLoader

            class MotionPlaywrightAdapter:
                def __init__(self, tpl_dir: Path):
                    self.tpl_dir = tpl_dir
                    self.jinja_env = Environment(loader=FileSystemLoader(str(tpl_dir))) if tpl_dir.exists() else None
                    self.playwright = None
                    self.browser = None
                    self.page = None

                def start(self):
                    if self.browser is None:
                        from playwright.sync_api import sync_playwright

                        self.playwright = sync_playwright().start()
                        self.browser = self.playwright.chromium.launch(headless=True)
                    if self.page is None or self.page.is_closed():
                        self.page = self.browser.new_page(viewport={"width": 1920, "height": 1080})

                def close(self):
                    if self.page:
                        try:
                            self.page.close()
                        except Exception:
                            pass
                        self.page = None
                    if self.browser:
                        try:
                            self.browser.close()
                        except Exception:
                            pass
                        self.browser = None
                    if self.playwright:
                        try:
                            self.playwright.stop()
                        except Exception:
                            pass
                        self.playwright = None

                def render_raw_html_with_motion(
                    self,
                    html_str: str,
                    out_mov: Path,
                    dur_sec: float,
                    smooth_in_out: bool = True,
                    align_right: bool = False,
                    stamp_slam: bool = False,
                ):
                    self.start()
                    out_mov.parent.mkdir(parents=True, exist_ok=True)
                    page = self.page
                    page.set_content(html_str, wait_until="domcontentloaded")

                    if align_right:
                        page.evaluate(
                            """() => {
                                const box = document.querySelector('.tear-box');
                                if (box) { box.style.left = 'auto'; box.style.right = '72px'; }
                            }"""
                        )

                    page.evaluate(
                        """() => {
                            const els = document.querySelectorAll('.title, .subtitle, .quote-body, .card-title, .card-body, .headline, .dossier-card, .tear-box, .banner-wrap, .grid-wrap');
                            for (const el of els) {
                                let sz = parseInt(window.getComputedStyle(el).fontSize, 10) || 24;
                                while ((el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight) && sz > 16) {
                                    sz -= 1;
                                    el.style.fontSize = sz + 'px';
                                }
                            }
                        }"""
                    )

                    if not smooth_in_out or dur_sec < 0.9:
                        png_p = out_mov.with_suffix(".png")
                        page.screenshot(path=str(png_p), omit_background=True)
                        self._encode_still_prores(png_p, dur_sec, out_mov)
                        return

                    in_frames = 10
                    out_frames = 6
                    hold_dur = max(0.10, round(dur_sec - (in_frames + out_frames) / 30.0, 4))

                    seq_dir = out_mov.parent / f"_{out_mov.stem}_frames"
                    seq_dir.mkdir(parents=True, exist_ok=True)

                    in_mov = seq_dir / "part_in.mov"
                    hold_mov = seq_dir / "part_hold.mov"
                    out_part_mov = seq_dir / "part_out.mov"

                    for f_i in range(in_frames):
                        prog = _cubic_bezier_out((f_i + 1) / float(in_frames))
                        y_px = round((1.0 - prog) * 26.0, 2)
                        st_scale = round(1.38 - 0.38 * prog, 3) if stamp_slam else 1.0
                        page.evaluate(
                            f"""() => {{
                                document.body.style.opacity = '{prog:.4f}';
                                document.body.style.transform = 'translateY({y_px}px)';
                                const st = document.querySelector('.stamp');
                                if (st && {str(stamp_slam).lower()}) {{
                                    st.style.transform = 'rotate(-10deg) scale({st_scale})';
                                    st.style.opacity = '{prog:.4f}';
                                }}
                            }}"""
                        )
                        page.screenshot(path=str(seq_dir / f"in_{f_i:03d}.png"), omit_background=True)

                    page.evaluate(
                        """() => {
                            document.body.style.opacity = '1';
                            document.body.style.transform = 'translateY(0px)';
                            const st = document.querySelector('.stamp');
                            if (st) { st.style.transform = 'rotate(-10deg) scale(1)'; st.style.opacity = '1'; }
                        }"""
                    )
                    hold_png = seq_dir / "hold.png"
                    page.screenshot(path=str(hold_png), omit_background=True)

                    for f_o in range(out_frames):
                        prog_out = 1.0 - ((f_o + 1) / float(out_frames))
                        page.evaluate(f"() => {{ document.body.style.opacity = '{prog_out:.4f}'; }}")
                        page.screenshot(path=str(seq_dir / f"out_{f_o:03d}.png"), omit_background=True)

                    self._encode_seq_prores(seq_dir / "in_%03d.png", in_mov)
                    self._encode_still_prores(hold_png, hold_dur, hold_mov)
                    self._encode_seq_prores(seq_dir / "out_%03d.png", out_part_mov)

                    concat_f = seq_dir / "parts.txt"
                    concat_f.write_text(
                        f"file '{in_mov.resolve()}'\nfile '{hold_mov.resolve()}'\nfile '{out_part_mov.resolve()}'\n",
                        encoding="utf-8",
                    )
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-f", "concat", "-safe", "0", "-i", str(concat_f),
                            "-c", "copy", str(out_mov),
                        ],
                        check=True,
                        timeout=120.0,
                    )

                def render_html_with_motion(
                    self,
                    tpl_name: str,
                    ctx: dict,
                    out_mov: Path,
                    dur_sec: float,
                    smooth_in_out: bool = True,
                    align_right: bool = False,
                    stamp_slam: bool = False,
                ):
                    if self.jinja_env is not None and (self.tpl_dir / tpl_name).exists():
                        html_str = self.jinja_env.get_template(tpl_name).render(**ctx)
                    else:
                        label = html.escape(str(ctx.get("source_label") or ctx.get("title") or "PRIMARY RECORD"))
                        html_str = (
                            "<!doctype html><html><body style='margin:0;background:transparent;'>"
                            f"<div style='position:absolute;left:72px;bottom:92px;padding:14px 22px;"
                            "background:rgba(16,24,32,0.88);border-left:4px solid #5AC8D8;color:#F4F6F8;"
                            f"font-family:sans-serif;font-size:24px;font-variant-numeric:tabular-nums;'>{label}</div>"
                            "</body></html>"
                        )
                    self.render_raw_html_with_motion(
                        html_str,
                        out_mov,
                        dur_sec,
                        smooth_in_out=smooth_in_out,
                        align_right=align_right,
                        stamp_slam=stamp_slam,
                    )

                @staticmethod
                def _encode_seq_prores(pattern: Path, out_mov: Path) -> None:
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-framerate", "30", "-i", str(pattern),
                            "-threads", "0", "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
                            "-r", "30", "-s", "1920x1080", str(out_mov),
                        ],
                        check=True,
                        timeout=120.0,
                    )

                @staticmethod
                def _encode_still_prores(png_p: Path, dur: float, out_mov: Path) -> None:
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-loop", "1", "-framerate", "30", "-t", f"{dur:.3f}", "-i", str(png_p),
                            "-threads", "0", "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
                            "-r", "30", "-s", "1920x1080", str(out_mov),
                        ],
                        check=True,
                        timeout=120.0,
                    )

                def render_state_sequence_to_prores4444(
                    self,
                    states: List[Tuple[str, dict, float, bool, bool]],
                    out_mov: Path,
                    align_right: bool = False,
                ):
                    out_mov.parent.mkdir(parents=True, exist_ok=True)
                    segs = []
                    concat_txt = out_mov.parent / f"{out_mov.stem}_concat.txt"
                    try:
                        for idx, (t_name, c_dict, d_sec, ease_seg, slam_seg) in enumerate(states):
                            seg = out_mov.parent / f"{out_mov.stem}_seg{idx}.mov"
                            self.render_html_with_motion(
                                t_name,
                                c_dict,
                                seg,
                                d_sec,
                                smooth_in_out=ease_seg,
                                align_right=align_right,
                                stamp_slam=slam_seg,
                            )
                            segs.append(seg)
                        concat_txt.write_text("".join(f"file '{s.resolve()}'\n" for s in segs), encoding="utf-8")
                        subprocess.run(
                            [
                                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                                "-c", "copy", str(out_mov),
                            ],
                            check=True,
                            timeout=120.0,
                        )
                    finally:
                        concat_txt.unlink(missing_ok=True)
                        for seg in segs:
                            seg.unlink(missing_ok=True)
                            seg.with_suffix(".png").unlink(missing_ok=True)

            self._pw = MotionPlaywrightAdapter(self.template_dir)
        return self._pw

    def render_all_overlays(self, plan: EditDecisionPlan, force: bool = False) -> List[Path]:
        self.enforce_choreography_rules(plan, channel_id=self.channel_id)
        rendered: List[Path] = []
        v3_items = [p for p in plan.placements if p.track_type == "video" and p.track_index == 3]
        if not v3_items:
            return rendered

        pw = self._get_renderer()
        try:
            for item in v3_items:
                out_mov = Path(item.media_path)
                out_mov.parent.mkdir(parents=True, exist_ok=True)
                if out_mov.exists() and out_mov.stat().st_size > 1000 and not force:
                    rendered.append(out_mov)
                    continue
                self._render_single_placement(pw, item, out_mov, fps=plan.fps)
                rendered.append(out_mov)
        finally:
            pw.close()
        return rendered

    def _build_studio_core_component_html(self, component_type: str, payload: dict) -> Optional[str]:
        try:
            from studio_core.design_system import DesignSystemRenderer
            from studio_core.schemas import ChannelProfile, OverlaySpec

            profile_path = Path(__file__).resolve().parent.parent / "profiles" / f"{self.channel_id}.json"
            if not profile_path.exists():
                return None
            profile = ChannelProfile.load(profile_path)
            renderer = DesignSystemRenderer(browser_worker=None)  # type: ignore[arg-type]
            spec = OverlaySpec(
                component_type=component_type,
                payload=dict(payload),
                start_offset_sec=0.0,
                duration_sec=max(
                    self.MIN_EVIDENCE_HOLD_SEC if component_type in self.EVIDENCE_HOLD_TEMPLATES else 2.0,
                    float(payload.get("duration_sec", 3.2)),
                ),
            )
            return renderer.build_component_html(profile, spec, width=1920, height=1080)
        except Exception:
            return None

    def _render_single_placement(self, pw, item: TrackClipPlacement, out_mov: Path, fps: int = 30) -> None:
        tpl = item.template_name or ""
        p = item.template_payload or {}
        fps_frac = fps_to_fraction(fps)
        clip_dur = float(frames_to_sec_rational(max(1, item.record_end_frame - item.record_start_frame), fps_frac))
        dur = max(0.5, float(p.get("duration_sec", clip_dur)))
        if tpl in self.EVIDENCE_HOLD_TEMPLATES:
            dur = max(self.MIN_EVIDENCE_HOLD_SEC, dur)
        smooth = self.smooth_30fps_transitions

        if tpl in STUDIO_CORE_11_COMPONENTS:
            comp_html = self._build_studio_core_component_html(tpl, p)
            if comp_html:
                pw.render_raw_html_with_motion(comp_html, out_mov, dur, smooth_in_out=smooth)
                return

        if tpl == "chapter_banner":
            pw.render_html_with_motion(
                "chapter_banner.html",
                {"kicker": p["kicker"], "title": p["title"], "subtitle": p["subtitle"]},
                out_mov,
                dur,
                smooth_in_out=smooth,
            )

        elif tpl == "sponsor_lower_third":
            pw.render_html_with_motion(
                "sponsor_lower_third.html",
                {
                    "disclosure_badge": p.get("disclosure_badge", "SPONSORED PARTNER"),
                    "sponsor_name": p.get("sponsor_name", "PARTNER"),
                    "headline": p.get("headline", "Exclusive Viewer Partner Offer"),
                    "subtext": p.get("subtext", ""),
                    "promo_label": p.get("promo_label", "EXCLUSIVE LINK"),
                    "offer_url": p.get("offer_url", ""),
                },
                out_mov,
                dur,
                smooth_in_out=smooth,
            )

        elif tpl == "end_screen_funnel":
            pw.render_html_with_motion(
                "end_screen_funnel.html",
                {
                    "kicker": p.get("kicker", "NEXT INVESTIGATION // WATCH THIS FILE NEXT"),
                    "next_video_tease": p.get("next_video_tease", "Open the Next Investigation Dossier"),
                    "cta_subtext": p.get("cta_subtext", "Select the dossier below to continue following the balance-sheet trail."),
                    "subscribe_label": p.get("subscribe_label", "SUBSCRIBE FOR NEW FILINGS"),
                },
                out_mov,
                dur,
                smooth_in_out=smooth,
            )

        elif tpl == "pip_dossier_stamp":
            words: List[str] = p.get("words", ["Verified", "record"])
            n = len(words)
            s1_cnt = max(1, n // 3)
            s2_cnt = max(s1_cnt, (2 * n) // 3)

            def fmt_words(lit_upto: int) -> str:
                return " ".join(
                    f'<span class="{"word-lit" if i < lit_upto else "word-dim"}">{html.escape(w)}</span>'
                    for i, w in enumerate(words)
                )

            d1 = round(dur * 0.24, 3)
            d2 = round(dur * 0.24, 3)
            d3 = round(dur * 0.24, 3)
            d4 = max(0.35, round(dur - (d1 + d2 + d3), 3))

            base = {"header": p["header"], "meta_html": p["meta_html"]}
            states = [
                ("pip_dossier_stamp.html", {**base, "quote_html": fmt_words(s1_cnt), "stamp": ""}, d1, False, False),
                ("pip_dossier_stamp.html", {**base, "quote_html": fmt_words(s2_cnt), "stamp": ""}, d2, False, False),
                ("pip_dossier_stamp.html", {**base, "quote_html": fmt_words(n), "stamp": ""}, d3, False, False),
                ("pip_dossier_stamp.html", {**base, "quote_html": fmt_words(n), "stamp": p.get("stamp", "ON RECORD")}, d4, smooth, True),
            ]
            pw.render_state_sequence_to_prores4444(states, out_mov)

        elif tpl == "lower_left_sweep":
            lead = html.escape(p.get("lead_text", ""))
            hl_txt = html.escape(p.get("highlight_gold", ""))
            tail = html.escape(p.get("tail_text", ""))
            align_r = bool(p.get("align_right", False))
            d_unlit = round(min(0.65, dur * 0.25), 3)
            d_lit = max(0.35, round(dur - d_unlit, 3))
            h_unlit = f'{lead} <span class="hl unlit">{hl_txt}</span> {tail}'.strip()
            h_lit = f'{lead} <span class="hl lit-gold">{hl_txt}</span> {tail}'.strip()
            states = [
                ("lower_left_sweep.html", {"tag": p["tag"], "headline_html": h_unlit}, d_unlit, False, False),
                ("lower_left_sweep.html", {"tag": p["tag"], "headline_html": h_lit}, d_lit, smooth, False),
            ]
            pw.render_state_sequence_to_prores4444(states, out_mov, align_right=align_r)

        elif tpl == "progressive_cards":
            raw_cards = p.get("cards", [])
            num_c = max(1, len(raw_cards))
            step_d = round(dur / num_c, 3)
            states = []
            for active_i in range(num_c):
                rem_d = step_d if active_i < num_c - 1 else max(0.35, round(dur - step_d * (num_c - 1), 3))
                c_list = [{**rc, "state": "active" if idx_c == active_i else ""} for idx_c, rc in enumerate(raw_cards)]
                states.append(
                    ("progressive_cards.html", {"section_title": p["section_title"], "cards": c_list}, rem_d, active_i == (num_c - 1) and smooth, False)
                )
            pw.render_state_sequence_to_prores4444(states, out_mov)

        elif tpl == "split_screen_5050":
            pw.render_html_with_motion(
                "split_screen_5050.html",
                {
                    "badge_text": p.get("badge_text", "VS"),
                    "left_kicker": p["left_kicker"],
                    "left_title": p["left_title"],
                    "right_kicker": p["right_kicker"],
                    "right_title": p["right_title"],
                },
                out_mov,
                dur,
                smooth_in_out=smooth,
            )

        else:
            pw.render_html_with_motion(
                "source_badge.html",
                {"source_label": p.get("source_label", p.get("source_citation", "ARCHIVAL SOURCE"))},
                out_mov,
                dur,
                smooth_in_out=smooth,
            )


class TactileSoundDesigner:
    """Synthesizes 48kHz 16-bit stereo documentary editorial SFX + Act-aware score."""

    SAMPLE_RATE = 48000

    @classmethod
    def generate_sfx_pack(
        cls,
        sfx_dir: Path,
        episode_duration_sec: float,
        midroll_seconds: List[float] | None = None,
        master_dialogue_wav: Path | None = None,
    ) -> Dict[str, Path]:
        sfx_dir.mkdir(parents=True, exist_ok=True)
        sr = cls.SAMPLE_RATE
        rng = np.random.default_rng(42)
        outputs: Dict[str, Path] = {}

        t = np.linspace(0, 0.9, int(sr * 0.9), endpoint=False)
        lp_noise = np.convolve(rng.normal(0, 1.0, len(t)), np.ones(48) / 48.0, mode="same")
        env = np.sin(np.pi * (t / 0.9)) ** 2.2
        sub_sweep = np.sin(2 * np.pi * (55 + 65 * np.sin(np.pi * t / 0.9)) * t)
        outputs["banner_whoosh"] = cls._write_stereo_wav(
            sfx_dir / "banner_whoosh.wav", (0.55 * lp_noise + 0.45 * sub_sweep) * env, peak_dbfs=-16.0, stereo_spread=0.08
        )

        t2 = np.linspace(0, 0.6, int(sr * 0.6), endpoint=False)
        n2 = rng.normal(0, 1.0, len(t2))
        bp = np.convolve(n2, np.ones(12) / 12.0, mode="same") - np.convolve(n2, np.ones(64) / 64.0, mode="same")
        slide = 0.7 * bp * np.exp(-6.5 * t2) * np.minimum(1.0, t2 / 0.025) + 0.3 * np.sin(2 * np.pi * 180 * t2) * np.exp(-38.0 * t2)
        outputs["dossier_slide"] = cls._write_stereo_wav(sfx_dir / "dossier_slide.wav", slide, peak_dbfs=-18.0, stereo_spread=0.04)

        t3 = np.linspace(0, 0.7, int(sr * 0.7), endpoint=False)
        phase = 2 * np.pi * np.cumsum(120.0 * np.exp(-18.0 * t3) + 42.0) / sr
        stamp = 0.8 * np.sin(phase) * np.exp(-7.5 * t3) + 0.25 * rng.normal(0, 1.0, len(t3)) * np.exp(-55.0 * t3)
        outputs["stamp_impact"] = cls._write_stereo_wav(sfx_dir / "stamp_impact.wav", stamp, peak_dbfs=-14.5, stereo_spread=0.02)

        t4 = np.linspace(0, 1.6, int(sr * 1.6), endpoint=False)
        ph_rise = 2 * np.pi * np.cumsum(np.linspace(65.0, 220.0, len(t4))) / sr
        shimmer = np.convolve(rng.normal(0, 1.0, len(t4)), np.ones(18) / 18.0, mode="same")
        env4 = (t4 / 1.6) ** 2.4 * np.minimum(1.0, (1.6 - t4) / 0.06)
        outputs["midroll_riser"] = cls._write_stereo_wav(
            sfx_dir / "midroll_riser.wav", (0.65 * np.sin(ph_rise) + 0.35 * shimmer) * env4, peak_dbfs=-17.0, stereo_spread=0.10
        )

        raw_score_wav = sfx_dir / "episode_raw_score_48k.wav"
        ducked_score_wav = sfx_dir / "episode_ducked_score_48k.wav"
        ProceduralDocumentaryMixer.generate_act_aware_score(
            raw_score_wav,
            total_duration_sec=episode_duration_sec,
            midroll_seconds=midroll_seconds or [],
        )
        outputs["episode_raw_score"] = raw_score_wav

        if master_dialogue_wav and master_dialogue_wav.exists():
            mix_res = ProceduralDocumentaryMixer.render_sidechain_ducked_master(
                dialogue_wav=master_dialogue_wav,
                score_wav=raw_score_wav,
                out_ducked_score_wav=ducked_score_wav,
                out_master_mix_wav=sfx_dir / "master_mix_14lufs_48k.wav",
            )
            outputs.update(mix_res)
        else:
            shutil.copy2(raw_score_wav, ducked_score_wav)
            outputs["ducked_score_wav"] = ducked_score_wav

        return outputs

    @classmethod
    def _write_stereo_wav(cls, path: Path, mono: np.ndarray, peak_dbfs: float, stereo_spread: float = 0.05) -> Path:
        max_abs = float(np.max(np.abs(mono))) or 1.0
        norm = (mono / max_abs) * (10.0 ** (peak_dbfs / 20.0))
        shift = max(1, int(cls.SAMPLE_RATE * stereo_spread * 0.01))
        right = np.roll(norm, shift)
        right[:shift] = 0.0
        pcm = np.clip(np.column_stack([norm, right]) * 32767.0, -32767, 32767).astype(np.int16)
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(cls.SAMPLE_RATE)
            wf.writeframes(pcm.tobytes())
        return path
