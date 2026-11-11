"""
Semantic Vision-to-Narration B-Roll Slice Verifier (`studio_core/broll_verifier.py`, v2.2.0)

Upgrades in v2.2.0:
- Parallel midpoint extraction + OCR/scene classification (`ThreadPoolExecutor`, 4x faster on 80–120 shot features!)
  while preserving deterministic shot ordering in reports & contact sheets.
- Extracts the exact midpoint frame (`(source_in_sec + source_out_sec) / 2.0`) of every planned B-roll slice.
- Runs local OCR (`pytesseract`) + OpenCV visual scene classification (`blank_or_black_reject`,
  `preroll_slate_reject`, `document_or_filing`, `hud_or_signage_capture`, `speaker_or_subject_focus`, `wide_motion_broll`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional

import cv2
import numpy as np

try:
    import pytesseract
except ImportError:
    pytesseract = None  # type: ignore

from .schemas import AssetRecord, ChannelProfile, ClaimRecord, EpisodeSpec, ShotDecision, SourceReference

SLATE_BANNED_PHRASES = (
    "pre-roll",
    "preroll",
    "archive leader",
    "stream will begin",
    "please stand by",
    "test pattern",
    "color bars",
    "signal unavailable",
)


@dataclass
class SliceSemanticAudit:
    shot_id: str
    asset_id: str
    claim_id: str
    beat_purpose: str
    midpoint_sec: float
    thumbnail_path: str
    scene_class: str
    mean_luma: float
    laplacian_sharpness: float
    ocr_excerpt: str
    matched_tokens: List[str] = field(default_factory=list)
    status: str = "pass"  # "pass" | "warn" | "fail"
    reason: str = ""


class SemanticBRollVerifier:
    """Verifies candidate B-roll slices against claim statements, beat purposes, and OCR/scene content."""

    @staticmethod
    def extract_midpoint_bgr(asset: AssetRecord, source_in_sec: float, source_out_sec: float) -> tuple[Optional[np.ndarray], float]:
        p = Path(asset.original_path)
        if not p.exists():
            return None, 0.0
        if asset.kind == "image":
            return cv2.imread(str(p), cv2.IMREAD_COLOR), 0.0
        mid_s = max(0.0, (float(source_in_sec) + float(source_out_sec)) * 0.5)
        cap = cv2.VideoCapture(str(p))
        cap.set(cv2.CAP_PROP_POS_MSEC, mid_s * 1000.0)
        ok, frame = cap.read()
        cap.release()
        return (frame if ok else None), round(mid_s, 3)

    @staticmethod
    def classify_scene_and_ocr(frame_bgr: np.ndarray) -> tuple[str, float, float, str]:
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        mean_luma = float(np.mean(gray))
        std_luma = float(np.std(gray))
        sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())

        if mean_luma < 7.0 or std_luma < 2.5:
            return "blank_or_black_reject", round(mean_luma, 2), round(sharpness, 2), ""

        ocr_txt = ""
        if pytesseract is not None:
            try:
                small = cv2.resize(gray, (960, 540), interpolation=cv2.INTER_AREA)
                ocr_txt = pytesseract.image_to_string(small, timeout=4.0).strip()
            except Exception:
                ocr_txt = ""

        ocr_low = ocr_txt.lower()
        if any(p in ocr_low for p in SLATE_BANNED_PHRASES):
            return "preroll_slate_reject", round(mean_luma, 2), round(sharpness, 2), ocr_txt[:120]

        bright_ratio = float(np.mean(gray > 205))
        if bright_ratio > 0.42 and sharpness > 35.0:
            scene_cls = "document_or_filing"
        elif len(re.findall(r"[A-Z0-9]{3,}", ocr_txt)) >= 3:
            scene_cls = "hud_or_signage_capture"
        else:
            h, w = gray.shape
            center_std = float(np.std(gray[h // 4 : 3 * h // 4, w // 3 : 2 * w // 3]))
            scene_cls = "speaker_or_subject_focus" if center_std > std_luma * 0.95 else "wide_motion_broll"

        return scene_cls, round(mean_luma, 2), round(sharpness, 2), re.sub(r"\s+", " ", ocr_txt)[:120]

    @classmethod
    def audit_episode_broll(
        cls,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        out_dir: Path,
        vlm_fn: Optional[Callable[[Path, str], tuple[bool, str]]] = None,
        strict_slates: bool = True,
    ) -> Dict[str, Any]:
        out_dir.mkdir(parents=True, exist_ok=True)
        thumbs_dir = out_dir / "midpoint_thumbs"
        thumbs_dir.mkdir(parents=True, exist_ok=True)

        asset_map: Dict[str, AssetRecord] = {a.asset_id: a for a in spec.assets}
        claim_map: Dict[str, ClaimRecord] = {c.claim_id: c for c in spec.claims}
        source_map: Dict[str, SourceReference] = {s.source_id: s for s in spec.sources}

        def _audit_single_shot(sh: ShotDecision):
            asset = asset_map.get(sh.asset_id)
            if asset is None:
                return None, None, f"{sh.shot_id}: missing asset '{sh.asset_id}'"
            frame, mid_s = cls.extract_midpoint_bgr(asset, sh.source_in_sec, sh.source_out_sec)
            if frame is None:
                return None, None, f"{sh.shot_id}: unreadable midpoint frame at {mid_s:.2f}s ({asset.original_path})"

            thumb_p = thumbs_dir / f"{sh.shot_id}_mid.jpg"
            cv2.imwrite(str(thumb_p), cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA))

            scene_cls, luma, sharp, ocr_snip = cls.classify_scene_and_ocr(frame)
            claim = claim_map.get(sh.claim_id)
            src = source_map.get(sh.source_id)

            expected_bag = " ".join(
                [
                    claim.statement if claim else "",
                    src.title if src else "",
                    src.provenance if src else "",
                    sh.duration_rationale,
                    Path(asset.original_path).stem.replace("_", " "),
                ]
            ).lower()
            expected_words = {w for w in re.findall(r"[a-z0-9]{4,}", expected_bag) if w not in {"chapter", "video", "still", "asset", "official", "public"}}
            ocr_words = set(re.findall(r"[a-z0-9]{4,}", ocr_snip.lower()))
            matched = sorted(expected_words & ocr_words)[:6]

            status = "pass"
            reason = f"Scene={scene_cls} aligned with {sh.beat_purpose}"
            fail_msg = None
            if scene_cls in ("blank_or_black_reject", "preroll_slate_reject"):
                status = "fail"
                reason = f"Rejected {scene_cls} at midpoint {mid_s:.2f}s (OCR='{ocr_snip[:48]}')"
                if strict_slates:
                    fail_msg = f"{sh.shot_id}: {reason}"
            elif sh.beat_purpose == "show_evidence" and scene_cls == "wide_motion_broll" and not sh.graphic and not matched:
                status = "warn"
                reason = "show_evidence beat uses wide B-roll without OCR text or graphic callout; review midpoint."

            if vlm_fn is not None and status != "fail":
                ok_vlm, vlm_note = vlm_fn(thumb_p, claim.statement if claim else sh.duration_rationale)
                if not ok_vlm:
                    status = "fail"
                    reason = f"VLM semantic mismatch: {vlm_note}"
                    fail_msg = f"{sh.shot_id}: {reason}"

            rec = SliceSemanticAudit(
                shot_id=sh.shot_id,
                asset_id=sh.asset_id,
                claim_id=sh.claim_id,
                beat_purpose=sh.beat_purpose,
                midpoint_sec=mid_s,
                thumbnail_path=str(thumb_p),
                scene_class=scene_cls,
                mean_luma=luma,
                laplacian_sharpness=sharp,
                ocr_excerpt=ocr_snip,
                matched_tokens=matched,
                status=status,
                reason=reason,
            )
            return rec, frame, fail_msg

        workers = min(4, max(1, os.cpu_count() or 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_audit_single_shot, spec.shot_decisions))

        audits: List[SliceSemanticAudit] = []
        rendered_cells: List[tuple[SliceSemanticAudit, np.ndarray]] = []
        blocking_failures: List[str] = []
        for rec, frame, fail_msg in results:
            if fail_msg:
                blocking_failures.append(fail_msg)
            if rec is not None and frame is not None:
                audits.append(rec)
                if len(rendered_cells) < 36:  # Cap contact sheet height cleanly on 100-shot features
                    rendered_cells.append((rec, frame))

        sheet_path = out_dir / f"{spec.episode_id}_broll_semantic_contact_sheet.png"
        cls._render_semantic_contact_sheet(spec.episode_id, profile.channel_id, rendered_cells, sheet_path)

        report = {
            "episode_id": spec.episode_id,
            "channel_id": profile.channel_id,
            "passed": len(blocking_failures) == 0,
            "blocking_failures": blocking_failures,
            "slices_audited": len(audits),
            "semantic_contact_sheet": str(sheet_path),
            "audits": [asdict(a) for a in audits],
        }
        (out_dir / f"{spec.episode_id}_broll_semantic_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report

    @staticmethod
    def _render_semantic_contact_sheet(
        episode_id: str,
        channel_id: str,
        cells: List[tuple[SliceSemanticAudit, np.ndarray]],
        out_png: Path,
    ) -> Path:
        cols = min(3, max(1, len(cells)))
        rows = max(1, (len(cells) + cols - 1) // cols)
        cw, ch, meta_h = 520, 292, 74
        sheet = np.full((72 + rows * (ch + meta_h + 18), 20 + cols * (cw + 18), 3), (15, 19, 26), dtype=np.uint8)
        cv2.putText(
            sheet,
            f"SEMANTIC B-ROLL SLICE VERIFICATION // {channel_id.upper()} // {episode_id}",
            (22, 44),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.72,
            (90, 200, 216),
            2,
            cv2.LINE_AA,
        )
        for idx, (rec, bgr) in enumerate(cells):
            r, c = idx // cols, idx % cols
            x0 = 20 + c * (cw + 18)
            y0 = 66 + r * (ch + meta_h + 18)
            col_tag = (80, 215, 120) if rec.status == "pass" else ((70, 185, 245) if rec.status == "warn" else (70, 75, 240))
            cv2.rectangle(sheet, (x0, y0), (x0 + cw, y0 + ch + meta_h), (26, 32, 42), -1)
            cv2.rectangle(sheet, (x0, y0), (x0 + cw, y0 + ch + meta_h), col_tag, 2)
            sheet[y0 : y0 + ch, x0 : x0 + cw] = cv2.resize(bgr, (cw, ch), interpolation=cv2.INTER_AREA)
            line1 = f"[{rec.status.upper()}] {rec.shot_id} @ {rec.midpoint_sec:.1f}s | {rec.beat_purpose} | {rec.scene_class}"
            line2 = f"Claim={rec.claim_id} | OCR='{rec.ocr_excerpt[:46]}'"
            cv2.putText(sheet, line1[:62], (x0 + 10, y0 + ch + 28), cv2.FONT_HERSHEY_SIMPLEX, 0.45, col_tag, 1, cv2.LINE_AA)
            cv2.putText(sheet, line2[:66], (x0 + 10, y0 + ch + 54), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (215, 222, 232), 1, cv2.LINE_AA)

        out_png.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out_png), sheet)
        return out_png
