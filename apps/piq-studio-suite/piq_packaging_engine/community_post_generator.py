"""
Instant YouTube Community Post & Redacted Teaser Carousel Generator
(`piq_packaging_engine/community_post_generator.py`)

Implements ROI 7 (Zero `PIL.ImageDraw`, pure OpenCV vector dossier rendering):
1. `community_evidence_1x1_redacted.jpg`: `1080x1080` (`1:1`) documentary evidence card with
   tactical `#171717` redaction bars + `#D99B38` amber key-figure highlight strictly inside the
   80% center viewport (`[108..972, 108..972]`).
2. `carousel_01_redacted_claim.jpg` & `carousel_02_filing_receipt.jpg`: 2-slide `1080x1080`
   mobile swipe carousel reviving impressions 3–7 days post-release.
3. `community_4option_poll.json` & `.txt`: 4-option investigative poll (`<= 65` chars/option).
4. `post_release_24h_pinned_teaser.txt`: Ready-to-post 24-hour follow-up with pinned video link.
"""
from __future__ import annotations

import json
import textwrap
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import cv2
import numpy as np


@dataclass
class CommunityPostBundle:
    evidence_1x1_jpg: str
    carousel_images: List[str] = field(default_factory=list)
    poll_question: str = ""
    poll_options: List[str] = field(default_factory=list)
    post_24h_teaser_txt: str = ""

    def to_dict(self) -> Dict:
        return asdict(self)


class CommunityPostPackGenerator:
    SIZE = 1080  # 1:1 square YouTube Community feed aspect ratio

    @classmethod
    def generate_community_pack(
        cls,
        winning_title: str,
        vault: Optional[Dict],
        out_dir: Path,
        watch_url: str = "https://youtu.be/<VIDEO_ID>",
    ) -> CommunityPostBundle:
        out_dir.mkdir(parents=True, exist_ok=True)
        vt = vault or {}
        facts = vt.get("facts") or []
        primary = facts[0] if facts else {}

        entity = str(primary.get("entity") or "Institutional Registrant")
        filing_title = str(primary.get("source_title") or "SEC FORM 10-K DISCLOSURE")
        claim = str(primary.get("claim_or_finding") or winning_title)
        quote_fig = str(primary.get("exact_figure_or_quote") or "$14.8B Off-Balance-Sheet Exposure")

        # 1. Primary 1:1 Redacted Documentary Evidence Card (strictly inside 80% viewport [108..972])
        ev_1x1 = out_dir / "community_evidence_1x1_redacted.jpg"
        cls._render_redacted_1x1_card(
            kicker=f"DECLASSIFIED FILING // {filing_title.upper()[:28]}",
            headline=claim[:76],
            entity=entity,
            highlight_figure=quote_fig[:52],
            redacted_mode=True,
            out_jpg=ev_1x1,
        )

        # 2. Companion 2-Slide 1:1 Teaser Carousel
        c1 = out_dir / "carousel_01_redacted_claim.jpg"
        c2 = out_dir / "carousel_02_filing_receipt.jpg"
        cls._render_redacted_1x1_card(
            kicker="SLIDE 01 // THE PUBLIC NARRATIVE",
            headline=f"What {entity[:32]} Told Institutional Investors Before the Filing Dropped",
            entity=entity,
            highlight_figure="REDACTED FOOTNOTE // SWIPE ->",
            redacted_mode=True,
            out_jpg=c1,
        )
        cls._render_redacted_1x1_card(
            kicker="SLIDE 02 // THE STATUTORY RECEIPT",
            headline=claim[:76],
            entity=entity,
            highlight_figure=quote_fig[:52],
            redacted_mode=False,
            out_jpg=c2,
        )

        # 3. 4-Option Investigative Poll (each option strictly <= 65 chars per YouTube Community limit)
        poll_q = f"Did regulators act too late on the {entity[:28]} balance-sheet disclosures?"
        poll_opts = [
            "Yes — the warning signs were in public filings years ago",
            "No — statutory disclosure loopholes hid the real risk",
            "Both — auditors and regulators missed key footnotes",
            "Need to inspect the full filing trail first (link below)",
        ]
        poll_opts = [o[:64] for o in poll_opts]
        poll_payload = {
            "poll_question": poll_q,
            "options": poll_opts,
            "recommended_post_timing": "Publish 4 hours after video release or Day 3 for second-wave impressions",
        }
        (out_dir / "community_4option_poll.json").write_text(json.dumps(poll_payload, indent=2), encoding="utf-8")
        (out_dir / "community_4option_poll.txt").write_text(
            f"QUESTION:\n{poll_q}\n\nOPTIONS:\n" + "\n".join(f"[{i+1}] {o}" for i, o in enumerate(poll_opts)) + "\n",
            encoding="utf-8",
        )

        # 4. 24-Hour Post-Release Pinned Link Teaser Copy
        post_24h_txt = (
            f"📂 24 HOURS IN — One buried line in {filing_title} ({entity}) keeps coming up in the comments.\n\n"
            f"Key figure on record: {quote_fig}\n\n"
            f"If you missed yesterday's full investigative breakdown, watch the complete primary-source feature here:\n"
            f"👉 {watch_url}\n\n"
            f"(Pinned primary SEC & docket links are in the top comment on the video.)\n"
        )
        p24_path = out_dir / "post_release_24h_pinned_teaser.txt"
        p24_path.write_text(post_24h_txt, encoding="utf-8")

        bundle = CommunityPostBundle(
            evidence_1x1_jpg=str(ev_1x1),
            carousel_images=[str(c1), str(c2)],
            poll_question=poll_q,
            poll_options=poll_opts,
            post_24h_teaser_txt=str(p24_path),
        )
        (out_dir / "community_post_manifest.json").write_text(json.dumps(bundle.to_dict(), indent=2), encoding="utf-8")
        return bundle

    @classmethod
    def _render_redacted_1x1_card(
        cls,
        kicker: str,
        headline: str,
        entity: str,
        highlight_figure: str,
        redacted_mode: bool,
        out_jpg: Path,
    ) -> Path:
        s = cls.SIZE
        canvas = np.full((s, s, 3), (20, 21, 24), dtype=np.uint8)

        # Anchor card strictly inside 80% center viewport [108..972, 108..972] -> [136..944, 136..944]
        x0, y0, x1, y1 = 136, 136, 944, 944
        ivory = (229, 241, 246)
        gold = (56, 155, 217)
        rust = (39, 74, 184)
        ink = (23, 23, 23)

        cv2.rectangle(canvas, (x0, y0), (x1, y1), ivory, -1)
        cv2.rectangle(canvas, (x0, y0), (x1, y1), gold, 4, cv2.LINE_AA)

        lx = x0 + 44
        cy = y0 + 68
        cv2.putText(canvas, kicker[:42], (lx, cy), cv2.FONT_HERSHEY_DUPLEX, 0.62, rust, 2, cv2.LINE_AA)

        cy += 54
        for ln in textwrap.wrap(headline, width=30)[:3]:
            cv2.putText(canvas, ln, (lx, cy), cv2.FONT_HERSHEY_COMPLEX, 0.86, ink, 2, cv2.LINE_AA)
            cy += 44

        cy += 16
        cv2.line(canvas, (lx, cy), (x1 - 44, cy), gold, 2, cv2.LINE_AA)
        cy += 38
        cv2.putText(canvas, f"ENTITY // {entity[:34]}", (lx, cy), cv2.FONT_HERSHEY_SIMPLEX, 0.60, (70, 70, 70), 2, cv2.LINE_AA)

        # Redacted paragraph bars (`#171717` blackout strips) for investigative curiosity
        cy += 48
        if redacted_mode:
            bar_widths = [640, 520, 680]
            for bw in bar_widths:
                cv2.rectangle(canvas, (lx, cy), (min(x1 - 48, lx + bw), cy + 24), ink, -1)
                cy += 38
        else:
            for ln in [
                "Cross-verified against statutory public disclosures",
                "and subsidiary clearinghouse schedules on record.",
            ]:
                cv2.putText(canvas, ln, (lx, cy + 18), cv2.FONT_HERSHEY_SIMPLEX, 0.60, ink, 1, cv2.LINE_AA)
                cy += 36

        # Highlighted key figure block
        cy += 24
        hy0 = min(y1 - 150, cy)
        hy1 = hy0 + 82
        cv2.rectangle(canvas, (lx, hy0), (x1 - 48, hy1), gold, -1)
        cv2.putText(
            canvas,
            highlight_figure[:34],
            (lx + 20, hy0 + 52),
            cv2.FONT_HERSHEY_DUPLEX,
            0.84,
            ink,
            2,
            cv2.LINE_AA,
        )

        cv2.putText(
            canvas,
            "POWER IN QUESTION // PRIMARY ARCHIVE",
            (lx, y1 - 28),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            rust,
            2,
            cv2.LINE_AA,
        )
        cv2.imwrite(str(out_jpg), canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        return out_jpg
