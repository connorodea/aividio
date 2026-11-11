"""
Split-Layer Top-Production Overlay Choreographer & Tactile Sound Designer (v3)
Supports all 8 PIQ HTML templates (6 core + ROI 1 `sponsor_lower_third.html` + ROI 4 `end_screen_funnel.html`).
"""
from __future__ import annotations

import html
import subprocess
import wave
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np

from .cpm_retention_planner import EditDecisionPlan, TrackClipPlacement
from .procedural_score_mixer import ProceduralDocumentaryMixer


def _cubic_bezier_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - ((1.0 - t) ** 3.2)


class OverlayChoreographer:
    """Renders V3 ProRes 4444 overlays across all 8 PIQ HTML templates with 30fps entrance/stamp motion."""

    def __init__(self, template_dir: Path, smooth_30fps_transitions: bool = True):
        self.template_dir = template_dir
        self.smooth_30fps_transitions = smooth_30fps_transitions
        self._pw = None

    def _get_renderer(self):
        if self._pw is None:
            from jinja2 import Environment, FileSystemLoader

            class MotionPlaywrightAdapter:
                def __init__(self, tpl_dir: Path):
                    self.jinja_env = Environment(loader=FileSystemLoader(str(tpl_dir)))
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
                        self.browser.close()
                        self.browser = None
                    if self.playwright:
                        self.playwright.stop()
                        self.playwright = None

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
                    self.start()
                    out_mov.parent.mkdir(parents=True, exist_ok=True)
                    html_str = self.jinja_env.get_template(tpl_name).render(**ctx)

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
                    )
                    concat_txt.unlink(missing_ok=True)
                    for seg in segs:
                        seg.unlink(missing_ok=True)
                        seg.with_suffix(".png").unlink(missing_ok=True)

            self._pw = MotionPlaywrightAdapter(self.template_dir)
        return self._pw

    def render_all_overlays(self, plan: EditDecisionPlan, force: bool = False) -> List[Path]:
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
                self._render_single_placement(pw, item, out_mov)
                rendered.append(out_mov)
        finally:
            pw.close()
        return rendered

    def _render_single_placement(self, pw, item: TrackClipPlacement, out_mov: Path) -> None:
        tpl = item.template_name
        p = item.template_payload
        dur = max(0.5, float(p.get("duration_sec", (item.record_end_frame - item.record_start_frame) / 30.0)))
        smooth = self.smooth_30fps_transitions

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
                {"source_label": p.get("source_label", "ARCHIVAL SOURCE")},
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
            subprocess.run(["cp", str(raw_score_wav), str(ducked_score_wav)], check=True)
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
