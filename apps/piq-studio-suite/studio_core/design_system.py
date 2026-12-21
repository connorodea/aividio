"""
Profile-Driven Compact Professional Design System (`studio_core/design_system.py`, v2.2.0)

Implements 11 profile-driven components across `16:9` and `9:16` with live Chromium DOM
readability, overflow, HUD, and caption safe-zone verification:
  1. lower_third_source_badge
  2. quotation_card
  3. document_highlight
  4. timeline_sequence
  5. comparison_matrix
  6. map_location_callout
  7. numerical_chart
  8. chapter_end_card
  9. gaming_screenshot_annotation (HUD-safe reticle + epistemic badge + optional magnified zoom-loupe)
 10. gaming_zoom_loupe (magnified inset crop + coordinate grid + vector leader line, HUD-clear)
 11. sponsor_disclosure_card (FTC/YouTube-compliant SPONSORED PARTNER card + offer code + URL, HUD-clear)
"""
from __future__ import annotations

import base64
import html
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .browser_worker import BrowserRenderResult, LayoutReadabilityError, SingleOwnerBrowserWorker
from .schemas import ChannelProfile, GraphicOverlaySpec

CORE_COMPONENTS = (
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


def boxes_overlap(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int], pad: int = 6) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (ax1 + pad <= bx0 or bx1 + pad <= ax0 or ay1 + pad <= by0 or by1 + pad <= ay0)


def _extract_magnified_loupe_data_uri(
    payload: Dict[str, Any],
    rx: int,
    ry: int,
    rw: int,
    rh: int,
    out_w: int = 460,
    out_h: int = 236,
) -> str:
    img_bgr: Optional[np.ndarray] = None
    src_img = str(payload.get("source_image_path", "")).strip()
    src_vid = str(payload.get("source_video_path", "")).strip()
    if src_img and Path(src_img).exists():
        img_bgr = cv2.imread(src_img, cv2.IMREAD_COLOR)
    elif src_vid and Path(src_vid).exists():
        cap = cv2.VideoCapture(src_vid)
        cap.set(cv2.CAP_PROP_POS_MSEC, float(payload.get("source_time_sec", 2.5)) * 1000.0)
        ok, fr = cap.read()
        cap.release()
        if ok:
            img_bgr = fr

    if img_bgr is None:
        return ""

    ih, iw = img_bgr.shape[:2]
    scale_x = iw / 1920.0
    scale_y = ih / 1080.0
    x0 = max(0, int(round((rx - rw // 2) * scale_x)))
    y0 = max(0, int(round((ry - rh // 2) * scale_y)))
    x1 = min(iw, max(x0 + 16, int(round((rx + rw // 2) * scale_x))))
    y1 = min(ih, max(y0 + 16, int(round((ry + rh // 2) * scale_y))))
    crop = img_bgr[y0:y1, x0:x1]
    if crop.size == 0:
        return ""
    zoomed = cv2.resize(crop, (out_w, out_h), interpolation=cv2.INTER_CUBIC)
    ok_enc, buf = cv2.imencode(".png", zoomed)
    return ("data:image/png;base64," + base64.b64encode(buf.tobytes()).decode("ascii")) if ok_enc else ""


class DesignSystemRenderer:
    TEMPLATE_VERSION = "2.2.1"
    MIN_EVIDENCE_HOLD_SEC = 3.2
    EVIDENCE_HOLD_COMPONENTS = ("quotation_card", "document_highlight")

    def __init__(self, browser_worker: SingleOwnerBrowserWorker):
        self.worker = browser_worker

    @staticmethod
    def _hex_luminance(hex_color: str) -> float:
        hc = str(hex_color or "").strip().lstrip("#")
        if len(hc) == 3:
            hc = "".join(ch * 2 for ch in hc)
        if len(hc) < 6:
            return 0.0
        rgb = [int(hc[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    @classmethod
    def contrast_ratio(cls, hex_a: str, hex_b: str) -> float:
        la = cls._hex_luminance(hex_a)
        lb = cls._hex_luminance(hex_b)
        lighter, darker = (la, lb) if la >= lb else (lb, la)
        return (lighter + 0.05) / (darker + 0.05)

    @classmethod
    def get_min_hold_sec(cls, profile: ChannelProfile, component_type: str) -> float:
        comp_map = profile.design_tokens.get("component_min_hold_sec") or {}
        base_min = float(profile.video.get("min_clip_duration_sec", 2.0))
        configured = float(comp_map.get(component_type, base_min))
        if component_type in cls.EVIDENCE_HOLD_COMPONENTS:
            floor_sec = float(profile.design_tokens.get("min_evidence_hold_sec", cls.MIN_EVIDENCE_HOLD_SEC))
            return max(cls.MIN_EVIDENCE_HOLD_SEC, floor_sec, configured)
        return max(base_min, configured)

    @staticmethod
    def _epistemic_color(status: str, tokens: Dict[str, Any]) -> str:
        st = (status or "").upper()
        if st in ("CONFIRMED", "DOCUMENTED_FACT"):
            return tokens["accent_primary"]
        if st in ("RUMOR", "UNVERIFIED"):
            return tokens["accent_secondary"]
        if st in ("INFERENCE", "ATTRIBUTED_ARGUMENT"):
            return tokens["accent_warning"]
        return tokens["accent_primary"]

    def build_component_html(
        self,
        profile: ChannelProfile,
        spec: GraphicOverlaySpec,
    ) -> Tuple[str, int, int]:
        if spec.component_type not in CORE_COMPONENTS:
            raise ValueError(f"Unsupported component_type '{spec.component_type}'. Expected one of {CORE_COMPONENTS}")

        tokens = profile.design_tokens
        is_vert = spec.aspect_ratio == "9:16"
        w = int(profile.video.get("short_width", 1080) if is_vert else profile.video.get("width", 1920))
        h = int(profile.video.get("short_height", 1920) if is_vert else profile.video.get("height", 1080))
        p = spec.payload

        min_hold = self.get_min_hold_sec(profile, spec.component_type)
        if spec.component_type in self.EVIDENCE_HOLD_COMPONENTS:
            for hold_key in ("hold_sec", "duration_sec"):
                if hold_key in p and p[hold_key] is not None and float(p[hold_key]) + 1e-3 < min_hold:
                    raise LayoutReadabilityError(
                        f"Component '{spec.component_type}' on {spec.graphic_id} requires >= {min_hold:.1f}s "
                        f"comfortable reading hold (got {float(p[hold_key]):.2f}s)."
                    )

        max_words = int(tokens.get("max_words_per_card", 42))
        text_blobs = " ".join(
            str(v) for k, v in p.items()
            if isinstance(v, str) and k not in ("source_url", "source_image_path", "source_video_path")
        )
        if len(text_blobs.split()) > max_words * 2:
            raise LayoutReadabilityError(
                f"Text density limit exceeded on {spec.graphic_id} ({len(text_blobs.split())} words > {max_words * 2})"
            )

        badge_status = str(p.get("epistemic_status", "")).strip().upper()
        if profile.require_epistemic_badges and spec.component_type != "sponsor_disclosure_card" and not badge_status:
            raise LayoutReadabilityError(
                f"Channel '{profile.channel_id}' requires explicit epistemic_status (CONFIRMED/RUMOR/INFERENCE) on {spec.graphic_id}"
            )
        badge_col = self._epistemic_color(badge_status, tokens)
        pill_ink = (
            tokens["surface_primary"]
            if self.contrast_ratio(badge_col, tokens["surface_primary"]) >= self.contrast_ratio(badge_col, "#FFFFFF")
            else "#FFFFFF"
        )

        surface_glass = str(tokens.get("surface_glass", "rgba(16, 24, 32, 0.86)"))
        surface_elev_glass = str(tokens.get("surface_elevated_glass", "rgba(23, 35, 48, 0.88)"))
        hairline_border = str(tokens.get("border_hairline", "rgba(255,255,255,0.14)"))
        specular_top = str(tokens.get("specular_top_highlight", "rgba(255,255,255,0.18)"))
        tracking_heading = str(tokens.get("tracking_heading", "-0.018em"))
        tracking_body = str(tokens.get("tracking_body", "-0.004em"))
        tracking_kicker = str(tokens.get("tracking_kicker", "1.6px"))
        tracking_numeric = str(tokens.get("tracking_numeric", "-0.01em"))

        base_css = f"""
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        html, body {{
          width: {w}px; height: {h}px;
          background: transparent;
          overflow: hidden;
          font-family: {tokens['font_body']};
          color: {tokens['ink_on_dark']};
          letter-spacing: {tracking_body};
          font-kerning: normal;
          text-rendering: optimizeLegibility;
          -webkit-font-smoothing: antialiased;
        }}
        .surface {{
          background: linear-gradient(165deg, {surface_elev_glass} 0%, {surface_glass} 100%);
          background-color: {tokens['surface_primary']}EB;
          -webkit-backdrop-filter: blur(14px);
          backdrop-filter: blur(14px);
          border: 1px solid {hairline_border};
          border-radius: 12px;
          box-shadow: 0 20px 48px rgba(0, 0, 0, 0.58), inset 0 1px 0 {specular_top};
        }}
        .subcard {{
          background: {surface_elev_glass};
          -webkit-backdrop-filter: blur(14px);
          backdrop-filter: blur(14px);
          border: 1px solid {hairline_border};
          border-radius: 10px;
          box-shadow: inset 0 1px 0 rgba(255,255,255,0.08);
        }}
        .heading-editorial {{
          font-family: {tokens['font_heading']};
          letter-spacing: {tracking_heading};
          font-kerning: normal;
          font-variant-numeric: tabular-nums;
          font-feature-settings: "tnum" 1;
        }}
        .tabular-nums {{
          font-variant-numeric: tabular-nums;
          font-feature-settings: "tnum" 1, "zero" 1;
          letter-spacing: {tracking_numeric};
        }}
        .kicker {{
          font-family: {tokens['font_mono']};
          font-size: 22px;
          font-weight: 700;
          letter-spacing: {tracking_kicker};
          text-transform: uppercase;
          color: {tokens['accent_primary']};
          font-variant-numeric: tabular-nums;
          font-feature-settings: "tnum" 1;
        }}
        .epistemic-pill {{
          display: inline-block;
          font-family: {tokens['font_mono']};
          font-size: 22px;
          font-weight: 800;
          padding: 3px 12px;
          border-radius: 5px;
          background: {badge_col};
          color: {pill_ink};
          border: 1px solid {hairline_border};
          margin-right: 10px;
          letter-spacing: 1.1px;
          font-variant-numeric: tabular-nums;
          vertical-align: middle;
        }}
        .source-line {{
          font-family: {tokens['font_mono']};
          font-size: 22px;
          letter-spacing: 0.4px;
          font-variant-numeric: tabular-nums;
          font-feature-settings: "tnum" 1;
          color: {tokens['ink_muted']};
          margin-top: 8px;
        }}
        .hairline-rule {{
          height: 1px;
          background: linear-gradient(90deg, {tokens['border_subtle']} 0%, {hairline_border} 65%, transparent 100%);
          margin: 10px 0 8px 0;
        }}
        """

        ep_pill_html = f'<span class="epistemic-pill">{html.escape(badge_status)}</span>' if badge_status else ""
        comp = spec.component_type
        body_inner = ""

        if comp == "lower_third_source_badge":
            sz = tokens["safe_zones_9x16"]["content_box"] if is_vert else tokens["safe_zones_16x9"]["lower_third_box"]
            left_px = sz[0]
            top_px = 1040 if is_vert else sz[1]
            box_w = (sz[2] - sz[0]) if is_vert else min(1080, sz[2] - sz[0])
            box_h = 220 if is_vert else min(182, sz[3] - sz[1] + 18)
            title = html.escape(str(p.get("title", "")))
            role = html.escape(str(p.get("subtitle", "")))
            source = html.escape(str(p.get("source", "")))
            body_inner = f"""
            <div data-region-id="lower_third" class="surface"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{box_w}px; max-height:{box_h}px;
                        padding:18px 28px; border-left:6px solid {tokens['accent_primary']}; overflow:hidden;">
              <div class="kicker" data-check-overflow="1" data-type-role="body">{ep_pill_html}{role}</div>
              <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                   style="font-size:{32 if is_vert else 36}px; font-weight:700; line-height:1.16; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin-top:6px;">
                {title}
              </div>
              <div class="source-line" data-check-overflow="1" data-type-role="body">SOURCE: {source}</div>
            </div>
            """

        elif comp == "sponsor_disclosure_card":
            sz = tokens["safe_zones_9x16"]["content_box"] if is_vert else tokens["safe_zones_16x9"]["lower_third_box"]
            left_px = sz[0]
            top_px = 1020 if is_vert else sz[1]
            box_w = (sz[2] - sz[0]) if is_vert else min(1060, sz[2] - sz[0])
            box_h = 230 if is_vert else min(182, sz[3] - sz[1] + 18)
            partner = html.escape(str(p.get("sponsor_name", p.get("title", "Partner"))))
            offer = html.escape(str(p.get("offer_headline", p.get("subtitle", ""))))
            cta_url = html.escape(str(p.get("cta_url", "")))
            promo_code = html.escape(str(p.get("promo_code", "")))
            code_tag = f" // CODE: {promo_code}" if promo_code else ""
            body_inner = f"""
            <div data-region-id="sponsor_card" class="surface"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{box_w}px; max-height:{box_h}px;
                        padding:18px 28px; border-left:6px solid {tokens['accent_secondary']}; overflow:hidden;">
              <div data-check-overflow="1" data-type-role="body"
                   style="font-family:{tokens['font_mono']}; font-size:22px; font-weight:800; color:{tokens['accent_secondary']}; letter-spacing:1.5px; font-variant-numeric: tabular-nums;">
                SPONSORED PARTNER // {partner}
              </div>
              <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                   style="font-size:{31 if is_vert else 34}px; font-weight:700; line-height:1.16; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin-top:6px;">
                {offer}
              </div>
              <div class="source-line" data-check-overflow="1" data-type-role="body">
                OFFER LINK: {cta_url}{code_tag}
              </div>
            </div>
            """

        elif comp == "quotation_card":
            quote = html.escape(str(p.get("quote", "")))
            speaker = html.escape(str(p.get("speaker", "")))
            citation = html.escape(str(p.get("citation", "")))
            left_px = 72 if is_vert else 160
            top_px = 310 if is_vert else 150
            card_w = 816 if is_vert else 1600
            card_h = 840 if is_vert else 640
            body_inner = f"""
            <div data-region-id="quote_card" class="surface"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{card_w}px; max-height:{card_h}px;
                        padding:36px 46px; border-left:7px solid {tokens['accent_secondary']}; overflow:hidden;"
                 data-min-hold-sec="{min_hold:.1f}">
              <div class="kicker" data-check-overflow="1" data-type-role="body">{ep_pill_html}VERBATIM ATTRIBUTED STATEMENT</div>
              <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                   style="font-size:{34 if is_vert else 38}px; line-height:1.32; letter-spacing:-0.015em; font-variant-numeric: tabular-nums; margin:20px 0 18px 0;">
                &ldquo;{quote}&rdquo;
              </div>
              <div class="hairline-rule"></div>
              <div data-check-overflow="1" data-type-role="body"
                   style="font-size:24px; font-weight:600; letter-spacing:0.01em; color:{tokens['accent_secondary']}; font-variant-numeric: tabular-nums;">
                &mdash; {speaker}
              </div>
              <div class="source-line" data-check-overflow="1" data-type-role="body">{citation}</div>
            </div>
            """

        elif comp == "document_highlight":
            doc_title = html.escape(str(p.get("document_title", "")))
            excerpt = html.escape(str(p.get("excerpt", "")))
            citation = html.escape(str(p.get("citation", "")))
            prov_note = html.escape(str(p.get("provenance_label", "PRIMARY RECORD")))
            left_px = 72 if is_vert else 160
            top_px = 290 if is_vert else 144
            card_w = 816 if is_vert else 1600
            card_h = 816 if is_vert else 656
            is_light_doc = str(tokens["surface_document"]).upper().startswith("#F")
            doc_ink = tokens["ink_on_light"] if is_light_doc else tokens["ink_on_dark"]
            doc_muted = tokens["ink_on_light"] if is_light_doc else tokens["ink_muted"]
            doc_kicker_col = tokens["surface_primary"] if is_light_doc else tokens["accent_primary"]
            doc_border = "rgba(16, 24, 32, 0.18)" if is_light_doc else hairline_border
            callout_bg = "rgba(234, 178, 91, 0.20)" if is_light_doc else "rgba(255, 255, 255, 0.06)"
            body_inner = f"""
            <div data-region-id="doc_highlight"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{card_w}px; max-height:{card_h}px;
                        background:{tokens['surface_document']}; color:{doc_ink};
                        -webkit-backdrop-filter:blur(14px); backdrop-filter:blur(14px);
                        border:1px solid {doc_border}; border-top:5px solid {tokens['accent_primary']};
                        border-radius:12px; padding:32px 42px;
                        box-shadow:0 22px 50px rgba(0,0,0,0.58), inset 0 1px 0 {hairline_border}; overflow:hidden;"
                 data-min-hold-sec="{min_hold:.1f}">
              <div data-check-overflow="1" data-type-role="body"
                   style="font-family:{tokens['font_mono']}; font-size:22px; font-weight:700; letter-spacing:1.5px; font-variant-numeric: tabular-nums; color:{doc_kicker_col};">
                {ep_pill_html}{prov_note}
              </div>
              <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                   style="font-size:34px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin:12px 0 14px 0; color:{doc_ink};">
                {doc_title}
              </div>
              <div data-check-overflow="1" data-type-role="body"
                   style="font-size:26px; line-height:1.38; letter-spacing:-0.004em; font-variant-numeric: tabular-nums;
                          padding:16px 22px; border-left:6px solid {tokens['accent_secondary']}; border-radius:4px;
                          background:{callout_bg}; color:{doc_ink};">
                {excerpt}
              </div>
              <div data-check-overflow="1" data-type-role="body"
                   style="font-family:{tokens['font_mono']}; font-size:22px; letter-spacing:0.4px; font-variant-numeric: tabular-nums;
                          margin-top:16px; opacity:0.9; color:{doc_muted};">
                CITATION: {citation}
              </div>
            </div>
            """

        elif comp == "timeline_sequence":
            heading = html.escape(str(p.get("heading", "CHRONOLOGY")))
            events: List[Dict[str, str]] = list(p.get("events", []))[:4]
            flex_dir = "column" if is_vert else "row"
            left_px = 72 if is_vert else 110
            top_px = 270 if is_vert else 460
            wrap_w = 816 if is_vert else 1700
            wrap_h = 980 if is_vert else 330
            items_html = "".join(
                f"""
                <div class="subcard" style="flex:1; border-top:4px solid {tokens['accent_primary'] if idx % 2 == 0 else tokens['accent_secondary']};
                            padding:16px 20px; overflow:hidden;">
                  <div class="tabular-nums" data-check-overflow="1" data-type-role="body"
                       style="font-family:{tokens['font_mono']}; font-size:22px; font-weight:700; letter-spacing:0.8px; font-variant-numeric: tabular-nums; color:{tokens['accent_secondary']};">
                    {html.escape(str(ev.get('date', '')))}
                  </div>
                  <div data-check-overflow="1" data-type-role="body"
                       style="font-size:23px; line-height:1.28; letter-spacing:{tracking_body}; font-variant-numeric: tabular-nums; margin-top:8px; color:{tokens['ink_on_dark']};">
                    {html.escape(str(ev.get('label', '')))}
                  </div>
                </div>
                """
                for idx, ev in enumerate(events)
            )
            body_inner = f"""
            <div data-region-id="timeline" class="surface"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{wrap_w}px; max-height:{wrap_h}px;
                        padding:24px 30px; overflow:hidden;">
              <div class="kicker" data-check-overflow="1" data-type-role="body" style="margin-bottom:16px;">{ep_pill_html}{heading}</div>
              <div style="display:flex; flex-direction:{flex_dir}; gap:16px;">{items_html}</div>
            </div>
            """

        elif comp == "comparison_matrix":
            heading = html.escape(str(p.get("heading", "COMPETING POSITIONS")))
            left_label = html.escape(str(p.get("left_label", "POSITION A")))
            left_body = html.escape(str(p.get("left_body", "")))
            right_label = html.escape(str(p.get("right_label", "POSITION B")))
            right_body = html.escape(str(p.get("right_body", "")))
            source = html.escape(str(p.get("source", "")))
            flex_dir = "column" if is_vert else "row"
            left_px = 72 if is_vert else 120
            top_px = 260 if is_vert else 150
            wrap_w = 816 if is_vert else 1680
            wrap_h = 980 if is_vert else 640
            body_inner = f"""
            <div data-region-id="comparison" class="surface"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{wrap_w}px; max-height:{wrap_h}px;
                        padding:28px 34px; overflow:hidden;">
              <div class="kicker" data-check-overflow="1" data-type-role="body" style="margin-bottom:18px;">{ep_pill_html}{heading}</div>
              <div style="display:flex; flex-direction:{flex_dir}; gap:22px;">
                <div class="subcard" style="flex:1; border-left:5px solid {tokens['accent_primary']}; padding:22px;">
                  <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                       style="font-size:30px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; color:{tokens['accent_primary']}; margin-bottom:10px;">{left_label}</div>
                  <div data-check-overflow="1" data-type-role="body" style="font-size:24px; line-height:1.34; font-variant-numeric: tabular-nums;">{left_body}</div>
                </div>
                <div class="subcard" style="flex:1; border-left:5px solid {tokens['accent_secondary']}; padding:22px;">
                  <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                       style="font-size:30px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; color:{tokens['accent_secondary']}; margin-bottom:10px;">{right_label}</div>
                  <div data-check-overflow="1" data-type-role="body" style="font-size:24px; line-height:1.34; font-variant-numeric: tabular-nums;">{right_body}</div>
                </div>
              </div>
              <div class="source-line" data-check-overflow="1" data-type-role="body" style="margin-top:14px;">SOURCE: {source}</div>
            </div>
            """

        elif comp == "map_location_callout":
            loc_name = html.escape(str(p.get("location_name", "")))
            detail = html.escape(str(p.get("detail", "")))
            coords = html.escape(str(p.get("coordinates_or_zone", "")))
            left_px = 72 if is_vert else 120
            top_px = 300 if is_vert else 90
            box_w = 816 if is_vert else 760
            body_inner = f"""
            <div data-region-id="map_callout" class="surface"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{box_w}px; max-height:280px;
                        padding:22px 28px; border-top:5px solid {tokens['accent_primary']}; overflow:hidden;">
              <div class="kicker" data-check-overflow="1" data-type-role="body">{ep_pill_html}LOCATION // {coords}</div>
              <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                   style="font-size:34px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin-top:8px;">
                {loc_name}
              </div>
              <div data-check-overflow="1" data-type-role="body"
                   style="font-size:23px; color:{tokens['ink_muted']}; font-variant-numeric: tabular-nums; margin-top:6px;">
                {detail}
              </div>
            </div>
            """

        elif comp == "numerical_chart":
            bars: List[Dict[str, Any]] = list(p.get("bars", []))
            if not bars:
                raise LayoutReadabilityError(f"numerical_chart '{spec.graphic_id}' requires real grounded bars data.")
            chart_title = html.escape(str(p.get("title", "")))
            unit = html.escape(str(p.get("unit", "")))
            source = html.escape(str(p.get("source", "")))
            max_val = max(float(b["value"]) for b in bars) or 1.0
            left_px = 72 if is_vert else 160
            top_px = 280 if is_vert else 144
            wrap_w = 816 if is_vert else 1600
            wrap_h = 816 if is_vert else 650
            rows_html = ""
            for idx, b in enumerate(bars[:5]):
                val = float(b["value"])
                pct = max(6.0, min(100.0, (val / max_val) * 100.0))
                bar_col = tokens["accent_primary"] if idx < len(bars) - 1 else tokens["accent_secondary"]
                val_txt = html.escape(str(b.get("display", f"{val:g}{unit}")))
                rows_html += f"""
                <div style="margin-bottom:16px;">
                  <div style="display:flex; justify-content:space-between; align-items:baseline; font-size:24px; margin-bottom:6px;">
                    <span data-check-overflow="1" data-type-role="body" style="letter-spacing:{tracking_body}; font-variant-numeric: tabular-nums;">{html.escape(str(b['label']))}</span>
                    <span class="tabular-nums" data-check-overflow="1" data-type-role="body"
                          style="font-family:{tokens['font_mono']}; font-weight:700; font-variant-numeric: tabular-nums; letter-spacing:{tracking_numeric};">{val_txt}</span>
                  </div>
                  <div style="width:100%; height:24px; background:{tokens['surface_elevated']}; border:1px solid {hairline_border}; border-radius:6px; overflow:hidden;">
                    <div style="width:{pct:.1f}%; height:100%; background:{bar_col}; border-radius:5px;"></div>
                  </div>
                </div>
                """
            body_inner = f"""
            <div data-region-id="chart" class="surface"
                 style="position:absolute; left:{left_px}px; top:{top_px}px; width:{wrap_w}px; max-height:{wrap_h}px;
                        padding:30px 38px; overflow:hidden;">
              <div class="kicker" data-check-overflow="1" data-type-role="body">{ep_pill_html}VERIFIED DATA COMPARISON</div>
              <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                   style="font-size:34px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin:10px 0 20px 0;">
                {chart_title}
              </div>
              {rows_html}
              <div class="source-line" data-check-overflow="1" data-type-role="body">SOURCE: {source}</div>
            </div>
            """

        elif comp == "chapter_end_card":
            mode = str(p.get("mode", "chapter"))
            kicker = html.escape(str(p.get("kicker", "CHAPTER")))
            title = html.escape(str(p.get("title", "")))
            subtitle = html.escape(str(p.get("subtitle", "")))
            if mode == "end_card" and not is_vert:
                # Top header capped at width 1360px (left:120..1480, top:54..244) so it stays 100% clear of 6ixInsider top-right HUD [1580,36,1884,136] too!
                body_inner = f"""
                <div data-region-id="end_card_header" class="surface"
                     style="position:absolute; left:120px; top:54px; width:1360px; max-height:190px; padding:22px 32px; overflow:hidden;">
                  <div class="kicker" data-check-overflow="1" data-type-role="body">{ep_pill_html}{kicker}</div>
                  <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                       style="font-size:34px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin-top:6px;">{title}</div>
                  <div data-check-overflow="1" data-type-role="body"
                       style="font-size:22px; color:{tokens['ink_muted']}; font-variant-numeric: tabular-nums; margin-top:6px;">{subtitle}</div>
                </div>
                <div data-region-id="studio_video_element_guide"
                     style="position:absolute; left:400px; top:320px; width:760px; height:428px;
                            border:2px solid {tokens['accent_primary']}; border-radius:14px;"></div>
                <div data-region-id="studio_subscribe_element_guide"
                     style="position:absolute; left:1260px; top:390px; width:250px; height:250px;
                            border:2px dashed {tokens['accent_secondary']}; border-radius:50%;"></div>
                """
            else:
                left_px = 72 if is_vert else 140
                top_px = 290 if is_vert else 78
                box_w = 816 if is_vert else 1240
                body_inner = f"""
                <div data-region-id="chapter_card" class="surface"
                     style="position:absolute; left:{left_px}px; top:{top_px}px; width:{box_w}px; max-height:240px;
                            padding:24px 34px; border-bottom:4px solid {tokens['accent_secondary']}; overflow:hidden;">
                  <div class="kicker" data-check-overflow="1" data-type-role="body">{ep_pill_html}{kicker}</div>
                  <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                       style="font-size:36px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin-top:8px;">{title}</div>
                  <div data-check-overflow="1" data-type-role="body"
                       style="font-size:23px; color:{tokens['ink_muted']}; font-variant-numeric: tabular-nums; margin-top:6px;">{subtitle}</div>
                </div>
                """

        elif comp in ("gaming_screenshot_annotation", "gaming_zoom_loupe"):
            prov_class = html.escape(str(p.get("footage_class", "OFFICIAL_SCREENSHOT")))
            callout_title = html.escape(str(p.get("title", "")))
            detail = html.escape(str(p.get("detail", "")))
            rx = int(p.get("reticle_x", 500 if is_vert else 1080))
            ry = int(p.get("reticle_y", 620 if is_vert else 300))
            rw = int(p.get("reticle_w", 320))
            rh = int(p.get("reticle_h", 150))
            use_loupe = (comp == "gaming_zoom_loupe") or bool(p.get("zoom_loupe", False))
            zoom_factor = float(p.get("zoom_factor", 3.0))
            grid_coords = html.escape(str(p.get("grid_coords", f"SECTOR X:{rx} Y:{ry} // {zoom_factor:.1f}X")))

            loupe_html = ""
            if use_loupe and not is_vert:
                lx, ly, lw, lh = 84, 68, 460, 290
                crop_uri = _extract_magnified_loupe_data_uri(p, rx, ry, rw, rh, out_w=lw - 8, out_h=lh - 52)
                bg_style = (
                    f"background-image:url('{crop_uri}'); background-size:cover; background-position:center;"
                    if crop_uri
                    else f"background:radial-gradient(circle at 50% 50%, {tokens['surface_elevated']} 0%, {tokens['surface_primary']} 100%);"
                )
                line_x1 = lx + lw
                line_y1 = ly + lh // 2
                line_x2 = max(line_x1 + 12, rx - rw // 2)
                line_y2 = ry
                loupe_html = f"""
                <svg data-region-id="loupe_leader" style="position:absolute; left:0; top:0; width:{w}px; height:{h}px; pointer-events:none;">
                  <line x1="{line_x1}" y1="{line_y1}" x2="{line_x2}" y2="{line_y2}"
                        stroke="{badge_col}" stroke-width="2.5" stroke-dasharray="8 6" opacity="0.9" />
                </svg>
                <div data-region-id="zoom_loupe_box" class="surface"
                     style="position:absolute; left:{lx}px; top:{ly}px; width:{lw}px; height:{lh}px;
                            border:2px solid {badge_col}; border-radius:12px; overflow:hidden;">
                  <div class="tabular-nums" data-check-overflow="1" data-type-role="body"
                       style="height:46px; padding:10px 16px; background:{tokens['surface_primary']};
                              font-family:{tokens['font_mono']}; font-size:22px; font-weight:700; letter-spacing:0.6px;
                              font-variant-numeric: tabular-nums; color:{badge_col};
                              border-bottom:1px solid {hairline_border};">
                    {grid_coords}
                  </div>
                  <div style="position:relative; width:100%; height:{lh - 46}px; {bg_style}">
                    <div style="position:absolute; inset:0;
                                background-image:linear-gradient(to right, rgba(0,240,255,0.16) 1px, transparent 1px),
                                                 linear-gradient(to bottom, rgba(0,240,255,0.16) 1px, transparent 1px);
                                background-size:46px 46px;"></div>
                    <div style="position:absolute; left:50%; top:0; bottom:0; width:1px; background:{tokens['accent_secondary']}; opacity:0.65;"></div>
                    <div style="position:absolute; top:50%; left:0; right:0; height:1px; background:{tokens['accent_secondary']}; opacity:0.65;"></div>
                  </div>
                </div>
                """

            card_left = 72 if is_vert else 420
            card_top = 980 if is_vert else 676
            card_w = 816 if is_vert else 1080
            body_inner = f"""
            {loupe_html}
            <div data-region-id="reticle"
                 style="position:absolute; left:{rx - rw // 2}px; top:{ry - rh // 2}px; width:{rw}px; height:{rh}px;
                        border:2px solid {badge_col}; border-radius:8px; box-shadow:0 0 22px rgba(0,240,255,0.32), inset 0 0 0 1px {hairline_border};"></div>
            <div data-region-id="hud_annotation_card" class="surface"
                 style="position:absolute; left:{card_left}px; top:{card_top}px; width:{card_w}px; max-height:205px;
                        padding:18px 26px; border-left:6px solid {badge_col}; overflow:hidden;">
              <div class="kicker" data-check-overflow="1" data-type-role="body">
                {ep_pill_html}<span>{prov_class}</span>
              </div>
              <div class="heading-editorial" data-check-overflow="1" data-type-role="heading"
                   style="font-size:31px; font-weight:700; letter-spacing:{tracking_heading}; font-variant-numeric: tabular-nums; margin-top:6px;">
                {callout_title}
              </div>
              <div data-check-overflow="1" data-type-role="body"
                   style="font-size:22px; color:{tokens['ink_muted']}; font-variant-numeric: tabular-nums; margin-top:4px;">
                {detail}
              </div>
            </div>
            """

        full_html = f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{base_css}</style></head><body>{body_inner}</body></html>"
        return full_html, w, h

    def render_graphic_plate(
        self,
        profile: ChannelProfile,
        spec: GraphicOverlaySpec,
        out_png: Path,
        captions_active: bool = True,
        protected_boxes: Optional[List[Tuple[int, int, int, int]]] = None,
    ) -> BrowserRenderResult:
        html_doc, w, h = self.build_component_html(profile, spec)
        tokens = profile.design_tokens
        res = self.worker.render_html_to_png(
            component_id=f"{profile.channel_id}:{spec.component_type}:{spec.aspect_ratio}",
            html_content=html_doc,
            out_png=out_png,
            width=w,
            height=h,
            min_body_px=int(tokens.get("min_body_px_1080p", 22)),
            min_heading_px=int(tokens.get("min_heading_px_1080p", 30)),
            extra_cache_meta={"profile_hash": profile.profile_hash, "template_v": self.TEMPLATE_VERSION},
        )

        is_vert = spec.aspect_ratio == "9:16"
        avoid_zones: List[Tuple[str, Tuple[int, int, int, int]]] = []
        if is_vert:
            sz9 = tokens["safe_zones_9x16"]
            avoid_zones.append(("shorts_right_rail", tuple(sz9["right_rail_avoid"])))
            avoid_zones.append(("shorts_bottom_chrome", tuple(sz9["bottom_chrome_avoid"])))
        else:
            sz16 = tokens["safe_zones_16x9"]
            avoid_zones.append(("yt_duration_pill", tuple(sz16["yt_duration_avoid"])))
            if "yt_scrub_bar_avoid" in sz16:
                avoid_zones.append(("yt_scrub_bar", tuple(sz16["yt_scrub_bar_avoid"])))
            if "yt_watermark_avoid" in sz16:
                avoid_zones.append(("yt_watermark", tuple(sz16["yt_watermark_avoid"])))
            if captions_active and spec.component_type != "chapter_end_card":
                avoid_zones.append(("caption_band", tuple(sz16["caption_band"])))
            if "hud_minimap_protect" in sz16:
                avoid_zones.append(("hud_minimap", tuple(sz16["hud_minimap_protect"])))
            if "hud_topright_protect" in sz16:
                avoid_zones.append(("hud_topright", tuple(sz16["hud_topright_protect"])))

        for idx_p, pbox in enumerate(protected_boxes or []):
            avoid_zones.append((f"protected_subject_{idx_p}", pbox))

        for reg_name, rbox in res.bounding_boxes.items():
            if reg_name in ("reticle", "loupe_leader", "studio_video_element_guide", "studio_subscribe_element_guide"):
                continue
            for zone_name, zbox in avoid_zones:
                if boxes_overlap(rbox, zbox, pad=2):
                    raise LayoutReadabilityError(
                        f"Safe-zone collision on '{spec.graphic_id}': region '{reg_name}' {rbox} overlaps '{zone_name}' {zbox}"
                    )

        return res

    @staticmethod
    def compose_preview_sheet(
        sample_pngs: List[Tuple[str, Path]],
        backdrop_bgr: np.ndarray,
        out_sheet_png: Path,
        cols: int = 3,
    ) -> Path:
        out_sheet_png.parent.mkdir(parents=True, exist_ok=True)
        cell_w, cell_h = 560, 315
        hdr_h = 44
        rows = (len(sample_pngs) + cols - 1) // cols
        sheet = np.full((rows * (cell_h + hdr_h) + 20, cols * (cell_w + 20) + 20, 3), (18, 22, 28), dtype=np.uint8)

        for idx, (label, png_p) in enumerate(sample_pngs):
            rgba = cv2.imread(str(png_p), cv2.IMREAD_UNCHANGED)
            if rgba is None:
                continue
            oh, ow = rgba.shape[:2]
            bh, bw = backdrop_bgr.shape[:2]
            src_ar, dst_ar = bw / float(bh), ow / float(oh)
            if src_ar > dst_ar:
                cw = int(round(bh * dst_ar))
                x_off = (bw - cw) // 2
                bg_crop = backdrop_bgr[:, x_off : x_off + cw]
            else:
                ch = int(round(bw / dst_ar))
                y_off = (bh - ch) // 2
                bg_crop = backdrop_bgr[y_off : y_off + ch, :]
            bg = cv2.resize(bg_crop, (ow, oh), interpolation=cv2.INTER_AREA).astype(np.float32)
            if rgba.shape[2] == 4:
                alpha = (rgba[:, :, 3:4].astype(np.float32)) / 255.0
                comp = np.clip(bg * (1.0 - alpha) + rgba[:, :, :3].astype(np.float32) * alpha, 0, 255).astype(np.uint8)
            else:
                comp = rgba[:, :, :3]

            scale = min(cell_w / float(ow), cell_h / float(oh))
            tw, th = int(round(ow * scale)), int(round(oh * scale))
            thumb = cv2.resize(comp, (tw, th), interpolation=cv2.INTER_AREA)

            r = idx // cols
            c = idx % cols
            x0 = 20 + c * (cell_w + 20)
            y0 = 20 + r * (cell_h + hdr_h)
            cv2.rectangle(sheet, (x0, y0), (x0 + cell_w, y0 + hdr_h + cell_h), (28, 34, 44), -1)
            cv2.putText(sheet, label[:44], (x0 + 10, y0 + 29), cv2.FONT_HERSHEY_SIMPLEX, 0.54, (235, 240, 246), 1, cv2.LINE_AA)
            px = x0 + (cell_w - tw) // 2
            py = y0 + hdr_h + (cell_h - th) // 2
            sheet[py : py + th, px : px + tw] = thumb

        cv2.imwrite(str(out_sheet_png), sheet)
        return out_sheet_png
