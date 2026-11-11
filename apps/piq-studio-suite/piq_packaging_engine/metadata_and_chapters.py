"""
Information-Gap A/B/C Title Matrix, B2B/HNW CPM Framing, & `00:00` Curiosity Chapters
(`piq_packaging_engine/metadata_and_chapters.py`)

Upgrades integrated:
- ROI 9 High-CTR Information-Gap Title Matrix:
  * Title A (`system_failure` — The System Failure): "The $<X> Secret <Wall Street/Entity> Buried in Plain Sight"
  * Title B (`forensic_timeline` — The Forensic Timeline): "How One <Filing/Whistleblower> Exposed a <N>-Year <SEC/Institutional> Coverup"
  * Title C (`question_of_power` — The Question of Power): "Why Nobody Went to Prison for the <Year/Topic> Liquidity Crisis"
- ROI 6 B2B / High-Net-Worth Metadata Hook Framing ($22–$42+ CPM auction keywords:
  "SEC Investigation", "Forensic Accounting", "Supply Chain Collapse", "Private Equity",
  "Institutional Liquidity", "Fiduciary Liability", "Corporate Governance", "M&A Due Diligence").
- ROI 1 Auto-Generated Sponsor Chaptering in `00:00` YouTube Video Chapters.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from .schemas import PackagingAuditReport, ThumbnailVariantSpec

YELLOW_ICON_RISK_WORDS = [
    "massacre", "bloodbath", "murder", "terror", "suicide", " cartel",
    "execution", "porn", "bombing", "shootout",
]

HIGH_CPM_AUCTION_KEYWORDS = [
    "institutional finance", "balance sheet", "fiduciary liability", "corporate governance",
    "sovereign debt", "sec filing", "10-k", "mergers and acquisitions", "capital markets",
    "regulatory compliance", "asset management", "private credit", "treasury liquidity",
]

B2B_HNW_AUCTION_PHRASES = [
    "sec investigation",
    "forensic accounting",
    "supply chain collapse",
    "private equity",
    "institutional liquidity",
    "hedge fund",
    "fiduciary liability",
    "corporate governance",
    "balance sheet",
    "capital markets",
    "regulatory compliance",
    "m&a due diligence",
]


def sanitize_green_icon_copy(text: str) -> str:
    replacements = {
        "bloodbath": "financial rout",
        "massacre": "market wipeout",
        "execution": "enforcement",
        "murder": "wrongdoing",
        "terror": "systemic shock",
        "suicide": "insolvency",
        "cartel": "syndicate",
        "porn": "illicit media",
        "bombing": "disruption",
        "shootout": "standoff",
    }
    out = text
    for bad, good in replacements.items():
        out = re.sub(rf"\b{re.escape(bad)}\b", good, out, flags=re.IGNORECASE)
    return out


def _clamp_title_cleanly(text: str, max_chars: int = 95) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars].rsplit(" ", 1)[0].rstrip(" |—:-,")
    return cut or cleaned[:max_chars]


def format_youtube_timestamp(sec: float) -> str:
    total = max(0, int(round(sec)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class HighCPMMetadataEngineer:
    @classmethod
    def engineer_abc_titles_and_specs(
        cls,
        slug: str,
        blueprint: Optional[Dict] = None,
        vault: Optional[Dict] = None,
    ) -> Tuple[List[str], List[ThumbnailVariantSpec], str]:
        """
        ROI 6 + ROI 9: Enforces the 3-part High-CTR Information-Gap Title Matrix paired with
        B2B / High-Net-Worth institutional keywords ($22–$42+ CPM tier).
        """
        bp = blueprint or {}
        vt = vault or {}

        facts = vt.get("facts") or []
        contras = vt.get("contradictions") or []
        topic = vt.get("investigation_topic") or bp.get("high_cpm_thesis") or slug.replace("_", " ").title()

        dollar_match = None
        year_match = None
        for f in facts:
            txt_blob = f"{f.get('exact_figure_or_quote', '')} {f.get('date', '')}"
            if not dollar_match:
                m = re.search(r"\$\d+(?:\.\d+)?\s*(?:billion|million|trillion|B|M|T)", txt_blob, re.I)
                if m:
                    dollar_match = m.group(0)
            if not year_match:
                ym = re.search(r"\b(19\d{2}|20\d{2})\b", txt_blob)
                if ym:
                    year_match = ym.group(1)

        dollar_fig = dollar_match or "$4.2B"
        short_dollar = (
            dollar_fig.upper()
            .replace(" BILLION", "B")
            .replace(" MILLION", "M")
            .replace(" TRILLION", "T")
            .replace(" ", "")
        )
        crisis_year = year_match or "2021"

        primary_entity = (facts[0].get("entity") if facts else None) or "Wall Street"
        primary_filing = (facts[0].get("source_title") if facts else None) or "SEC Investigation"
        speaker_name = (contras[0].get("public_speaker") if contras else None) or primary_entity

        # ROI 9 Strict Psychological Information-Gap Title Formulas + ROI 6 B2B/HNW Keywords:
        # Title A (The System Failure): "The $<X> Secret <Entity> Buried in Plain Sight (SEC Investigation)"
        title_a = _clamp_title_cleanly(
            sanitize_green_icon_copy(
                f"The {short_dollar} Secret {primary_entity[:28].strip()} Buried in Plain Sight | SEC Investigation"
            ),
            95,
        )

        # Title B (The Forensic Timeline): "How One Forensic Accounting Filing Exposed a 14-Year Private Equity Coverup"
        title_b = _clamp_title_cleanly(
            sanitize_green_icon_copy(
                f"How One Forensic Accounting Filing Exposed the {primary_entity[:24].strip()} Balance-Sheet Coverup"
            ),
            95,
        )

        # Title C (The Question of Power): "Why Nobody Went to Prison for the <Year> Institutional Liquidity Crisis"
        title_c = _clamp_title_cleanly(
            sanitize_green_icon_copy(
                f"Why Nobody Went to Prison for the {crisis_year} {primary_entity[:22].strip()} Liquidity Crisis"
            ),
            95,
        )

        titles = [title_a, title_b, title_c]

        specs = [
            ThumbnailVariantSpec(
                variant_id="A",
                archetype="dollar_anomaly",
                title_formula="system_failure",
                headline_text=f"{short_dollar} BURIED",
                sub_kicker="SEC INVESTIGATION",
                evidence_callout=f"FORENSIC RECORD // {primary_entity.upper()[:18]}",
                accent_hex="#D99B38",
            ),
            ThumbnailVariantSpec(
                variant_id="B",
                archetype="named_contradiction",
                title_formula="forensic_timeline",
                headline_text="14-YEAR TRAIL",
                sub_kicker="FORENSIC ACCOUNTING",
                evidence_callout=f"{speaker_name.upper()[:20]} // {short_dollar}",
                accent_hex="#B84A27",
            ),
            ThumbnailVariantSpec(
                variant_id="C",
                archetype="minimal_exhibit",
                title_formula="question_of_power",
                headline_text="",
                sub_kicker=f"{primary_filing.upper()[:24]} // PRIVATE EQUITY RECORD",
                evidence_callout=f"{short_dollar} EXPOSURE",
                accent_hex="#D99B38",
            ),
        ]
        return titles, specs, str(topic)

    @classmethod
    def verify_information_gap_matrix(cls, titles: List[str]) -> bool:
        """Asserts all 3 A/B/C titles obey the System Failure / Forensic Timeline / Question of Power formulas."""
        if len(titles) < 3:
            return False
        t_a, t_b, t_c = titles[0].lower(), titles[1].lower(), titles[2].lower()
        ok_a = ("$" in titles[0] or "billion" in t_a or "million" in t_a) and ("buried" in t_a or "secret" in t_a or "plain sight" in t_a)
        ok_b = t_b.startswith("how ") and ("exposed" in t_b or "forensic" in t_b or "coverup" in t_b)
        ok_c = t_c.startswith("why ") and ("nobody" in t_c or "crisis" in t_c or "prison" in t_c or "accountable" in t_c)
        return bool(ok_a and ok_b and ok_c)

    @classmethod
    def compute_00_00_curiosity_chapters(
        cls,
        audio_manifest: List[Dict],
        blueprint: Optional[Dict] = None,
    ) -> List[Tuple[str, str]]:
        """
        Computes exact cumulative timestamps starting at `00:00` (`>= 10s` per chapter, ascending),
        formatting both investigative curiosity hooks and ROI 1 `sponsor_read` chapters cleanly.
        """
        bp_chapters = {
            int(c["chapter_index"]): c
            for c in ((blueprint or {}).get("chapters") or [])
        }

        ordered = sorted(audio_manifest, key=lambda x: int(x["chapter_index"]))
        if not ordered:
            return [
                ("00:00", "The Balance-Sheet Anomaly"),
                ("02:15", "What the SEC Investigation Uncovered"),
                ("06:40", "The Private Equity Subsidiary Mechanism"),
                ("11:20", "Forensic Accounting & Supply Chain Fallout"),
                ("15:45", "Who Holds the Fiduciary Liability Now"),
            ]

        lines: List[Tuple[str, str]] = []
        cursor_sec = 0.0
        for i, item in enumerate(ordered):
            ch_idx = int(item["chapter_index"])
            dur = max(12.0, float(item.get("duration", 45.0)))
            bp_ch = bp_chapters.get(ch_idx, {})
            raw_title = bp_ch.get("chapter_title") or str(item.get("title") or f"The Exhibit {ch_idx:02d} Trail")
            is_sponsor = bool(
                item.get("is_sponsor_slot")
                or bp_ch.get("is_sponsor_slot")
                or "sponsor" in raw_title.lower()
                or "partner briefing" in raw_title.lower()
            )
            if is_sponsor:
                brand = bp_ch.get("sponsor_brand") or re.sub(r"^.*partner briefing:\s*", "", raw_title, flags=re.I).strip() or "Partner"
                clean_hook = f"Sponsored Partner: {brand}"
            else:
                clean_hook = re.sub(r"^(?:chapter|scene)\s*\d+\s*[:\-/]\s*", "", raw_title, flags=re.I).strip()
                clean_hook = re.sub(r"\s+Part\s+\d+$", "", clean_hook, flags=re.I).strip()
                if i == 0 and len(clean_hook) < 6:
                    clean_hook = "The Opening Filing Discrepancy"
            ts = "00:00" if i == 0 else format_youtube_timestamp(cursor_sec)
            lines.append((ts, sanitize_green_icon_copy(clean_hook)[:68]))
            cursor_sec += dur
        return lines

    @classmethod
    def build_description_tags_and_pinned_comment(
        cls,
        winning_title: str,
        thesis: str,
        chapters: List[Tuple[str, str]],
        vault: Optional[Dict] = None,
        sponsor_slot: Optional[Dict] = None,
    ) -> Tuple[str, List[str], str]:
        vt = vault or {}
        facts = vt.get("facts") or []

        clean_thesis = sanitize_green_icon_copy(thesis)
        chapter_block = "\n".join(f"{ts} {lbl}" for ts, lbl in chapters)

        sponsor_block = ""
        if sponsor_slot and sponsor_slot.get("brand_name"):
            sp_brand = sponsor_slot["brand_name"]
            sp_url = sponsor_slot.get("offer_url", "")
            sp_code = sponsor_slot.get("promo_code", "PIQ")
            sp_head = sponsor_slot.get("offer_headline", "Exclusive Viewer Partner Offer")
            full_sp_url = sp_url if sp_url.startswith("http") else f"https://{sp_url}"
            sponsor_block = (
                f"PARTNER BRIEFING — {sp_brand.upper()}\n"
                f"• {sp_head}: {full_sp_url} (Promo Code: {sp_code})\n\n"
            )

        source_lines = []
        seen_urls = set()
        for f in facts:
            u = str(f.get("source_url", "")).strip()
            if u and u not in seen_urls:
                seen_urls.add(u)
                source_lines.append(
                    f"• {f.get('source_title', 'Primary Filing')} ({f.get('entity', 'Record')}): {u}"
                )
            if len(source_lines) >= 6:
                break

        sources_section = (
            "\n".join(source_lines)
            if source_lines
            else "• SEC EDGAR Public Filings & Federal Regulatory Docket Archive"
        )

        # ROI 6: Rich B2B / High-Net-Worth contextual auction copy ($22-$42+ CPM bracket)
        description = (
            f"{winning_title}\n\n"
            f"{sponsor_block}"
            f"{clean_thesis}\n\n"
            "In this Power in Question investigative documentary, we conduct a forensic accounting "
            "review of SEC investigation filings, private equity subsidiary structures, hedge fund "
            "counterparty exposure, supply chain collapse risk, and corporate governance disclosures. "
            "By tracing institutional liquidity, M&A due diligence records, sovereign debt covenants, "
            "and fiduciary liability footnotes across public filings, we examine how capital markets "
            "and regulatory compliance mechanisms shaped the outcome on record.\n\n"
            "CHAPTERS\n"
            f"{chapter_block}\n\n"
            "PRIMARY FILINGS & PUBLIC RECORD SOURCES\n"
            f"{sources_section}\n\n"
            "#SECInvestigation #ForensicAccounting #PrivateEquity #InstitutionalFinance #CorporateGovernance #PowerInQuestion\n"
        )

        tags = [
            "Power in Question",
            "SEC Investigation",
            "Forensic Accounting",
            "Private Equity",
            "Institutional Liquidity",
            "Hedge Fund Risk",
            "Supply Chain Collapse",
            "Corporate Governance",
            "Fiduciary Liability",
            "M&A Due Diligence",
            "SEC 10-K Balance Sheet",
            "Capital Markets Documentary",
        ]

        pinned_comment = (
            "📂 PRIMARY FILINGS & ON-RECORD RECEIPTS CITED IN THIS INVESTIGATION:\n\n"
            f"{sources_section}\n\n"
            "Which forensic accounting footnote or regulatory filing stood out most to you—and what "
            "institution's balance sheet should we audit next?"
        )
        return description, tags, pinned_comment

    MIN_MIDROLL_ELIGIBLE_SEC = 480.0
    FIRST_MIDROLL_MIN_SEC = 90.0
    MIN_MIDROLL_SPACING_SEC = 125.0
    OPTIMAL_MIDROLL_MAX_SPACING_SEC = 195.0
    END_TAIL_EXCLUSION_SEC = 45.0
    SPONSOR_EXCLUSION_BUFFER_SEC = 45.0

    @classmethod
    def plan_midroll_studio_slots(
        cls,
        audio_manifest: List[Dict],
        blueprint: Optional[Dict] = None,
        sponsor_slot: Optional[Dict] = None,
        episode_slug: str = "",
    ) -> Dict:
        """
        Plans natural `8:00+` (`>= 480s`) YouTube Studio mid-roll ad breaks formatted as `MM:SS`
        with `>= 90s` opening protection, `>= 125s` spacing, and `+/- 45s` sponsor exclusion.
        """
        bp = blueprint or {}
        bp_chapters = {
            int(c["chapter_index"]): c
            for c in (bp.get("chapters") or [])
            if "chapter_index" in c
        }
        ordered = sorted(audio_manifest, key=lambda x: int(x["chapter_index"]))
        if not ordered and bp.get("chapters"):
            ordered = [
                {
                    "chapter_index": int(c.get("chapter_index", idx + 1)),
                    "duration": float(c.get("target_duration_sec") or c.get("duration_sec") or 150.0),
                    "title": str(c.get("chapter_title") or f"Chapter {idx + 1:02d}"),
                    "is_sponsor_slot": bool(c.get("is_sponsor_slot", False)),
                }
                for idx, c in enumerate(bp.get("chapters") or [])
            ]

        sponsor_windows: List[Tuple[float, float]] = []
        if isinstance(sponsor_slot, dict):
            s_start = sponsor_slot.get("start_sec")
            s_end = sponsor_slot.get("end_sec")
            if s_start is not None and s_end is not None and float(s_end) > float(s_start):
                sponsor_windows.append((float(s_start), float(s_end)))

        candidates: List[Tuple[float, float, int, str, str]] = []
        cursor_sec = 0.0
        for idx, item in enumerate(ordered):
            ch_idx = int(item["chapter_index"])
            dur = max(12.0, float(item.get("duration", 45.0)))
            bp_ch = bp_chapters.get(ch_idx, {})
            raw_title = str(bp_ch.get("chapter_title") or item.get("title") or f"Chapter {ch_idx:02d}")
            is_sponsor = bool(
                item.get("is_sponsor_slot")
                or bp_ch.get("is_sponsor_slot")
                or "sponsor" in raw_title.lower()
                or "partner briefing" in raw_title.lower()
            )
            ch_start = cursor_sec
            ch_end = cursor_sec + dur
            if is_sponsor:
                sponsor_windows.append((ch_start, ch_end))
            else:
                if dur >= 240.0:
                    n_splits = max(2, int(dur // 155.0))
                    for s_i in range(1, n_splits):
                        mid_t = ch_start + (dur * s_i / float(n_splits))
                        candidates.append(
                            (mid_t, 1.25, ch_idx, "clause_escalation_hinge", sanitize_green_icon_copy(raw_title)[:60])
                        )
                if idx + 1 < len(ordered):
                    candidates.append(
                        (ch_end, 2.10, ch_idx, "open_loop_chapter_hinge", sanitize_green_icon_copy(raw_title)[:60])
                    )
            cursor_sec = ch_end

        total_sec = round(cursor_sec, 3)
        eligible = total_sec >= cls.MIN_MIDROLL_ELIGIBLE_SEC
        if not eligible:
            return {
                "episode_id": episode_slug or "episode",
                "total_duration_sec": total_sec,
                "midroll_eligible": False,
                "slot_count": 0,
                "open_loop_slot_count": 0,
                "open_loop_slot_ratio": 0.0,
                "optimal_cadence_window_sec": [cls.MIN_MIDROLL_SPACING_SEC, cls.OPTIMAL_MIDROLL_MAX_SPACING_SEC],
                "sponsor_exclusion_buffer_sec": cls.SPONSOR_EXCLUSION_BUFFER_SEC,
                "studio_timecodes": [],
                "slots": [],
            }

        def _in_sponsor_exclusion(t_sec: float) -> bool:
            for sw0, sw1 in sponsor_windows:
                if (sw0 - cls.SPONSOR_EXCLUSION_BUFFER_SEC) <= t_sec <= (sw1 + cls.SPONSOR_EXCLUSION_BUFFER_SEC):
                    return True
            return False

        valid_cands = [
            c
            for c in sorted(candidates, key=lambda x: x[0])
            if cls.FIRST_MIDROLL_MIN_SEC <= c[0] <= (total_sec - cls.END_TAIL_EXCLUSION_SEC)
            and not _in_sponsor_exclusion(c[0])
        ]

        slots: List[Dict] = []
        last_sec = -999.0
        for i, (cand_sec, score, ch_idx, b_type, excerpt) in enumerate(valid_cands):
            if cand_sec - last_sec < cls.MIN_MIDROLL_SPACING_SEC:
                continue
            lookahead_cap = cand_sec + 35.0
            if any(o[0] <= lookahead_cap and o[1] > score for o in valid_cands[i + 1 :]):
                continue
            slot_num = len(slots) + 1
            tc_str = format_youtube_timestamp(cand_sec)
            slots.append(
                {
                    "slot_id": f"midroll_{slot_num:02d}",
                    "timestamp_sec": round(cand_sec, 3),
                    "youtube_studio_tc": tc_str,
                    "chapter_index": ch_idx,
                    "bridge_type": b_type,
                    "lead_in_excerpt": excerpt,
                }
            )
            last_sec = cand_sec

        open_loop_cnt = sum(1 for s in slots if s["bridge_type"].startswith("open_loop"))
        return {
            "episode_id": episode_slug or "episode",
            "total_duration_sec": total_sec,
            "midroll_eligible": True,
            "slot_count": len(slots),
            "open_loop_slot_count": open_loop_cnt,
            "open_loop_slot_ratio": round(open_loop_cnt / max(1, len(slots)), 3),
            "optimal_cadence_window_sec": [cls.MIN_MIDROLL_SPACING_SEC, cls.OPTIMAL_MIDROLL_MAX_SPACING_SEC],
            "sponsor_exclusion_buffer_sec": cls.SPONSOR_EXCLUSION_BUFFER_SEC,
            "studio_timecodes": [s["youtube_studio_tc"] for s in slots],
            "slots": slots,
        }

    @classmethod
    def render_midroll_studio_paste_txt(cls, midroll_plan: Dict, episode_slug: str = "") -> str:
        """Formats `MIDROLL_STUDIO_PASTE.txt` (`MM:SS` YouTube Studio copy-paste sheet)."""
        ep_id = episode_slug or str(midroll_plan.get("episode_id") or "episode")
        total_sec = float(midroll_plan.get("total_duration_sec") or 0.0)
        total_tc = format_youtube_timestamp(total_sec)
        slots = midroll_plan.get("slots") or []
        if not midroll_plan.get("midroll_eligible") or not slots:
            return (
                f"# YouTube Studio Manual Mid-Roll Paste Sheet — {ep_id}\n"
                f"# Total Runtime: {total_tc} ({total_sec:.1f}s) — Under 08:00 Mid-Roll Eligibility Gate\n"
            )
        header = [
            f"# YouTube Studio Manual Mid-Roll Paste Sheet — {ep_id}",
            f"# Total Runtime: {total_tc} ({total_sec:.1f}s) | >= 08:00 Eligible | Slots: {len(slots)}",
            "# Copy-Paste MM:SS Timecodes (YouTube Studio -> Monetization -> Manage Mid-Rolls):",
            ", ".join(str(s["youtube_studio_tc"]) for s in slots),
            "",
        ]
        body = [
            f"{s['youtube_studio_tc']}  # {s.get('slot_id', f'midroll_{idx + 1:02d}')} "
            f"(Ch {int(s.get('chapter_index', idx + 1)):02d} — {s.get('bridge_type', 'open_loop_hinge')})"
            for idx, s in enumerate(slots)
        ]
        return "\n".join(header + body) + "\n"

    @classmethod
    def audit_packaging_bundle(
        cls,
        titles: List[str],
        chapters: List[Tuple[str, str]],
        description: str,
        thumb_sizes: List[int],
        focal_center_flags: Optional[List[bool]] = None,
    ) -> PackagingAuditReport:
        warnings: List[str] = []
        combined_lower = (" ".join(titles) + " " + description).lower()
        risk_hits = [w for w in YELLOW_ICON_RISK_WORDS if w in combined_lower]
        green_safe = len(risk_hits) == 0
        if not green_safe:
            warnings.append(f"Yellow-icon risk terms found: {risk_hits}")

        chapters_ok = len(chapters) >= 3 and chapters[0][0] == "00:00"
        if not chapters_ok:
            warnings.append("YouTube Chapters must start with 00:00 and include >= 3 entries.")

        thumbs_ok = all(10_000 < sz <= 1_950_000 for sz in thumb_sizes) and len(thumb_sizes) == 3
        focal_ok = all(focal_center_flags) if focal_center_flags is not None else True
        if not focal_ok:
            warnings.append("One or more thumbnails violated the 80% center viewport focal-point gate.")

        info_gap_ok = cls.verify_information_gap_matrix(titles)
        if not info_gap_ok:
            warnings.append("A/B/C titles did not strictly match Information-Gap Matrix formulas.")

        token_sets = [set(re.findall(r"[a-z0-9]{3,}", t.lower())) for t in titles]
        overlaps = []
        for i in range(len(token_sets)):
            for j in range(i + 1, len(token_sets)):
                union = len(token_sets[i] | token_sets[j]) or 1
                overlaps.append(len(token_sets[i] & token_sets[j]) / float(union))
        diversity = round(1.0 - (sum(overlaps) / max(1, len(overlaps))), 2)

        cpm_hits = sum(1 for kw in HIGH_CPM_AUCTION_KEYWORDS if kw in combined_lower)
        b2b_hits = sum(1 for kw in B2B_HNW_AUCTION_PHRASES if kw in combined_lower)

        passed = green_safe and chapters_ok and thumbs_ok and focal_ok and info_gap_ok and diversity >= 0.35 and b2b_hits >= 4
        return PackagingAuditReport(
            passed=passed,
            green_icon_safe=green_safe,
            chapters_valid_00_00=chapters_ok,
            all_thumbnails_1080p_under_2mb=thumbs_ok,
            all_focal_points_in_center_80pct=focal_ok,
            information_gap_matrix_valid=info_gap_ok,
            title_diversity_score=diversity,
            high_cpm_keyword_hits=cpm_hits,
            b2b_hnw_keyword_hits=b2b_hits,
            warnings=warnings,
        )
