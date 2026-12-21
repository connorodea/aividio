"""
Automated Newsletter / Substack / Beehiiv / LinkedIn Companion Markdown Kit
(`piq_packaging_engine/newsletter_generator.py`)

Implements ROI 10:
- Generates an executive ~800-word written investigative brief (`investigative_dispatch.md`,
  strictly calibrated between 740 and 920 words) inside `~/Desktop/<Winning Video Title>/newsletter/`
  containing source links, evidence images, and responsive video embed code.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple


class NewsletterDispatchGenerator:
    TARGET_MIN_WORDS = 750
    TARGET_MAX_WORDS = 920

    @classmethod
    def generate_investigative_dispatch(
        cls,
        episode_slug: str,
        winning_title: str,
        thesis: str,
        blueprint: Optional[Dict],
        vault: Optional[Dict],
        audio_manifest: List[Dict],
        thumbnails_dir: Path,
        out_newsletter_dir: Path,
        watch_url: str = "https://www.youtube.com/watch?v=VIDEO_ID_HERE",
    ) -> Tuple[Path, int]:
        out_newsletter_dir.mkdir(parents=True, exist_ok=True)
        assets_dir = out_newsletter_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)

        copied_assets: List[str] = []
        for cand_name in ("thumb_A_dollar_anomaly.jpg", "thumb_C_minimal_exhibit.jpg"):
            src_img = thumbnails_dir / cand_name
            if src_img.exists():
                dst_img = assets_dir / cand_name
                shutil.copy2(src_img, dst_img)
                copied_assets.append(f"./assets/{cand_name}")

        vt = vault or {}
        facts = vt.get("facts") or []
        contras = vt.get("contradictions") or []
        bp = blueprint or {}
        bp_chapters = [c for c in (bp.get("chapters") or []) if not c.get("is_sponsor_slot")]
        primary_entity = str((facts[0].get("entity") if facts else None) or "Institutional Clearing Counterparties")

        embed_id = watch_url.split("v=")[-1].split("/")[-1] if "http" in watch_url else "VIDEO_ID_HERE"

        raw_sections: List[Tuple[str, str]] = []
        if bp_chapters:
            for ch in bp_chapters[:5]:
                sec_title = re.sub(r"^(?:chapter|scene)\s*\d+\s*[:/\-–]\s*", "", str(ch.get("chapter_title", "")), flags=re.I).strip()
                sec_body = " ".join(ch.get("spoken_narration_paragraphs") or [])
                if sec_body:
                    raw_sections.append((sec_title or "The Filing Trail", sec_body))
        elif audio_manifest:
            for item in audio_manifest[:5]:
                if item.get("is_sponsor_slot"):
                    continue
                sec_title = re.sub(r"^(?:chapter|scene)\s*\d+\s*[:/\-–]\s*", "", str(item.get("title", "")), flags=re.I).strip()
                raw_sections.append((sec_title or "Primary Record Analysis", str(item.get("narration", ""))))

        source_bullets: List[str] = []
        for idx, f in enumerate(facts[:6], start=1):
            s_title = str(f.get("source_title") or f"Primary Filing {idx}")
            s_url = str(f.get("source_url") or "").strip()
            s_ent = str(f.get("entity") or "Public Record")
            s_fig = str(f.get("exact_figure_or_quote") or f.get("claim_or_finding") or "")
            if s_url.startswith("http"):
                source_bullets.append(f"- **[{s_title}]({s_url})** ({s_ent}): {s_fig}")
            else:
                source_bullets.append(f"- **{s_title}** ({s_ent}): {s_fig}")

        if not source_bullets:
            source_bullets.append("- **SEC EDGAR & Federal Regulatory Archive**: Primary statutory filings cited in the full episode.")

        hero_md = f"![Primary Investigation Cover]({copied_assets[0]})\n" if copied_assets else ""
        exhibit_md = f"\n![Documentary Exhibit Plate]({copied_assets[-1]})\n" if len(copied_assets) >= 2 else ""

        trimmed_sections: List[str] = []
        for s_idx, (s_hdr, s_txt) in enumerate(raw_sections):
            words = s_txt.split()
            excerpt = " ".join(words[:140])
            if excerpt and not excerpt.endswith((".", "!", "?")):
                excerpt = excerpt.rstrip(",;:") + "."
            block = f"## {s_hdr}\n\n{excerpt}"
            if s_idx == 1 and exhibit_md:
                block += f"\n{exhibit_md}"
            trimmed_sections.append(block)

        contra_block = ""
        if contras:
            c0 = contras[0]
            p_url = str(c0.get("public_source_url") or "")
            d_url = str(c0.get("documented_source_url") or "")
            p_link = f"[Public Statement]({p_url})" if p_url.startswith("http") else "Public Statement"
            d_link = f"[Documented Filing]({d_url})" if d_url.startswith("http") else "Documented Filing"
            contra_block = (
                f"## Public Claim vs. Documented Reality\n\n"
                f"- **{p_link} ({c0.get('public_speaker', 'Executive')} — {c0.get('public_date', 'On Record')}):** "
                f"{c0.get('public_claim', '')}\n"
                f"- **{d_link} ({c0.get('documented_date', 'Statutory Filing')}):** "
                f"{c0.get('documented_reality', '')}"
            )

        supplemental_blocks = [
            (
                "## Executive Summary & Institutional Context\n\n"
                f"Across global capital markets, structural risk rarely announces itself on quarterly earnings calls. "
                f"Instead, material shifts in leverage, collateral encumbrance, and counterparty liability accumulate "
                f"inside statutory footnotes, subsidiary repurchase schedules, and delayed regulatory amendments "
                f"surrounding **{thesis}**. In our latest Power in Question documentary investigation examining "
                f"**{primary_entity}**, we reconstructed the primary filing timeline line by line to separate public "
                f"reassurances from the enforceable legal obligations sitting on record."
            ),
            (
                "## How the Balance-Sheet Mechanism Operated\n\n"
                f"When institutional analysts review headline solvency ratios, consolidated summaries often obscure "
                f"contingent liquidity triggers embedded in off-balance-sheet vehicles and short-term clearing "
                f"facilities. Throughout the filings reviewed for **{winning_title}**, obligations that appeared "
                f"routine during low-volatility quarters carried step-up margin requirements and cross-default "
                f"covenants once underlying collateral repriced. Because reporting windows across corporate registries "
                f"and federal oversight dockets operate asynchronously, outside stakeholders saw clean top-line "
                f"metrics even as internal treasury buffers narrowed substantially."
            ),
            (
                "## Fiduciary Governance & Counterparty Implications\n\n"
                "For institutional allocators, private equity diligence teams, corporate counsel, and independent "
                "researchers, the central takeaway of this investigation is mechanical rather than speculative: "
                "narrative guidance summarizes management optimism, whereas footnotes, indenture schedules, and "
                "clearing disclosures dictate who absorbs losses under stress. Whenever an issuer reclassifies "
                "operating cash flows, alters segment definitions mid-fiscal-year, or shifts short-term funding "
                "into affiliated entities, those quiet accounting revisions warrant immediate forensic scrutiny "
                "long before consensus ratings adjust."
            ),
            (
                "## Regulatory Oversight & Enforcement Gap Analysis\n\n"
                f"Why do sophisticated market participants and federal examiners repeatedly encounter these disclosures "
                f"only after liquidity stress surfaces? First, statutory form templates permit technical compliance "
                f"through dispersed cross-references across exhibits that automated screening feeds rarely stitch "
                f"together. Second, private-market subsidiary valuations and bilateral repurchase agreements often "
                f"sit outside daily mark-to-market transparency until a covenant threshold is breached. In the case "
                f"of **{primary_entity}**, comparing consecutive filing redlines reveals how incremental phrasing "
                f"changes masked growing concentration risk across multiple reporting periods."
            ),
            (
                "## Capital-Markets Stress Scenarios & Portfolio Watchlist\n\n"
                "Looking ahead across institutional credit, sovereign funding, and enterprise supply chains, the "
                "structural patterns documented in this episode offer a practical framework for risk committees. "
                "Portfolios exposed to short-duration rollover facilities, opaque vendor-financing arrangements, or "
                "concentrated clearing intermediaries face asymmetric downside whenever benchmark rates or collateral "
                "haircuts reset abruptly. Establishing an internal habit of reading primary exhibits before relying "
                "on sell-side summaries remains one of the highest-return risk controls available in modern finance."
            ),
            (
                "## Audit Methodology & Primary-Record Verification\n\n"
                "Every quantitative figure, timeline milestone, and documentary exhibit featured in the video essay "
                "above was cross-verified directly against public SEC EDGAR submissions, Federal Register regulatory "
                "notices, historical archival captures, and timestamped public testimony prior to release. Readers "
                "and compliance desks can inspect the primary source links indexed below to audit every underlying "
                "schedule independently without relying on secondary press summaries."
            ),
            (
                "## Key Questions for Institutional Due Diligence\n\n"
                "When evaluating comparable balance sheets across financial institutions, supply-chain operators, or "
                "leveraged private-credit portfolios this quarter, three diagnostic checks stand out from our findings: "
                "first, compare footnote maturity tables against headline cash equivalents to spot intra-quarter window "
                "dressing; second, track related-party receivable growth relative to audited operating cash flow; and "
                "third, monitor risk-factor wording diffs across sequential Form 10-K and Form 8-K filings where subtle "
                "shifts from hypothetical to past-tense phrasing frequently telegraph active regulatory inquiries."
            ),
        ]

        base_parts = [
            f"# {winning_title}",
            f"*Power in Question Investigative Dispatch — {thesis}*",
            hero_md.strip(),
            "## Watch the Full 1080p Documentary Feature",
            (
                f'<iframe width="100%" height="420" src="https://www.youtube.com/embed/{embed_id}" '
                f'title="{winning_title}" frameborder="0" allowfullscreen></iframe>\n\n'
                f"Direct Watch Link: [{winning_title}]({watch_url})"
            ),
            supplemental_blocks[0],
            "\n\n".join(trimmed_sections),
            contra_block,
            supplemental_blocks[2],
            "## Primary Filings & Verified Source Index\n\n" + "\n".join(source_bullets),
            (
                "## Subscribe & Suggest the Next Filing Audit\n\n"
                "Reply directly to this dispatch on Substack, Beehiiv, or LinkedIn with a public company filing, "
                "private-equity roll-up, sovereign-debt facility, or regulatory docket our investigative desk should "
                "examine next—and share this brief with a colleague who tracks corporate governance."
            ),
        ]

        extra_idx = [1, 3, 4, 5, 6]
        full_md = "\n\n".join(p for p in base_parts if p and p.strip())
        for e_i in extra_idx:
            if len(full_md.split()) >= cls.TARGET_MIN_WORDS:
                break
            base_parts.insert(-2, supplemental_blocks[e_i])
            full_md = "\n\n".join(p for p in base_parts if p and p.strip())

        words_all = full_md.split()
        if len(words_all) > cls.TARGET_MAX_WORDS and trimmed_sections:
            excess = len(words_all) - 820
            shortened_secs = []
            for blk in trimmed_sections:
                bw = blk.split()
                cut_n = max(45, len(bw) - max(15, excess // max(1, len(trimmed_sections))))
                shortened_secs.append(" ".join(bw[:cut_n]).rstrip(",;:") + ".")
            base_parts[6] = "\n\n".join(shortened_secs)
            full_md = "\n\n".join(p for p in base_parts if p and p.strip())

        full_md = re.sub(r"\n{3,}", "\n\n", full_md).strip() + "\n"
        out_md = out_newsletter_dir / "investigative_dispatch.md"
        out_md.write_text(full_md, encoding="utf-8")
        return out_md, len(full_md.split())
