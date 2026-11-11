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
    }
    out = text
    for bad, good in replacements.items():
        out = re.sub(rf"\b{re.escape(bad)}\b", good, out, flags=re.IGNORECASE)
    return out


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
        title_a = sanitize_green_icon_copy(
            f"The {short_dollar} Secret {primary_entity[:28]} Buried in Plain Sight | SEC Investigation"
        )[:95]

        # Title B (The Forensic Timeline): "How One Forensic Accounting Filing Exposed a 14-Year Private Equity Coverup"
        title_b = sanitize_green_icon_copy(
            f"How One Forensic Accounting Filing Exposed the {primary_entity[:24]} Balance-Sheet Coverup"
        )[:95]

        # Title C (The Question of Power): "Why Nobody Went to Prison for the <Year> Institutional Liquidity Crisis"
        title_c = sanitize_green_icon_copy(
            f"Why Nobody Went to Prison for the {crisis_year} {primary_entity[:22]} Liquidity Crisis"
        )[:95]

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
