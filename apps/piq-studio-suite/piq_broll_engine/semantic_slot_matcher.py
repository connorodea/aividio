"""
Semantic Beat-to-Slot Matcher, Stage 2 Populator & Live `swap` Engine (`semantic_slot_matcher.py`)

Upgrades integrated:
- Upgrade 1: Safe `resolve_build_root()` lookup so broken `/Volumes/G-DRIVE` symlinks never raise `PermissionError`.
- Upgrade 4: Consumes Stage 1 prefetched chapter clips (`archival_source_cache/chXX_prefetch.json`) immediately!
- ROI 8: Queries and populates `~/.cache/piq_archival_vault/` deduplicated 1080p fingerprint vault so
  repeated themes across episodes resolve locally in `0ms` with `0` network bytes!
"""
from __future__ import annotations

import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import cv2
import numpy as np
from docx import Document

from .archival_vault_index import SharedArchivalVault
from .archive_video_harvester import MultiArchiveVideoHarvester
from .schemas import (
    ArchivalVideoCandidate,
    EpisodeBRollPlan,
    ExhibitDocumentSpec,
    VisualSlotAssignment,
    VisualSlotSpec,
)
from .shot_slicer_and_auditor import AdaptiveShotSlicerAndAuditor
from .visual_exhibit_animator import VisualExhibitAnimator


def _parse_docx_for_broll(docx_path: Path) -> List[Dict]:
    from studio_core.schemas import parse_docx_unified
    return [
        {
            "chapter_index": c["chapter_index"],
            "title": c["title"],
            "narration": c["narration_lines"],
            "broll_lines": c["broll_lines"],
        }
        for c in parse_docx_unified(docx_path)
    ]


def _legacy_parse_docx_for_broll_unused(docx_path: Path) -> List[Dict]:
    from studio_core.schemas import parse_docx_unified
    return [
        {
            "chapter_index": c["chapter_index"],
            "title": c["title"],
            "narration": c["narration_lines"],
            "broll_lines": c["broll_lines"],
        }
        for c in parse_docx_unified(docx_path)
    ]


def _legacy_parse_docx_for_broll_unused(docx_path: Path) -> List[Dict]:
    doc = Document(str(docx_path))
    chapters: List[Dict] = []
    cur = None
    in_narration = False

    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        low = txt.lower()
        if low.startswith("chapter ") or low.startswith("scene ") or re.match(r"^\d{2}\s*/\s*", txt):
            if cur and cur["narration"]:
                chapters.append(cur)
            cur = {"chapter_index": len(chapters) + 1, "title": txt, "narration": [], "broll_lines": []}
            in_narration = True
            continue
        if any(h in low for h in ("picture / b-roll", "picture/b-roll", "b-roll:", "visual:", "on-screen text", "visual notes")):
            in_narration = False
            continue
        if cur:
            if in_narration:
                cur["narration"].append(txt)
            else:
                cur["broll_lines"].append(txt)
    if cur and cur["narration"]:
        chapters.append(cur)
    return chapters


def _safe_dir_exists(p: Path) -> bool:
    try:
        return p.exists() and p.is_dir()
    except OSError:
        return False


class SemanticStage2Populator:
    def __init__(
        self,
        build_dir: Path,
        local_pool_dirs: Optional[List[Path]] = None,
        enable_network_harvest: bool = True,
        shared_vault: Optional[SharedArchivalVault] = None,
    ):
        self.build_dir = build_dir
        self.broll_dir = build_dir / "broll_pool"
        self.broll_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = build_dir / "archival_source_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.enable_network_harvest = enable_network_harvest

        self.vault = shared_vault or SharedArchivalVault()
        self.harvester = MultiArchiveVideoHarvester(self.cache_dir, shared_vault=self.vault)
        self.auditor = AdaptiveShotSlicerAndAuditor(min_hamming_distance=8)

        try:
            from piq_engine.cli import get_build_root
            active_root = get_build_root()
        except Exception:
            active_root = build_dir.parent

        default_pools = [
            build_dir / "broll_slices",
            self.cache_dir,
            self.vault.clips_dir,
            active_root / "verified_master_sources",
            active_root / "master_broll_pool",
            Path.cwd() / "build_assets" / "verified_master_sources",
            Path.cwd() / "build_assets" / "master_broll_pool",
        ]
        seen_p = set()
        dedup_pools = []
        for p in (local_pool_dirs or default_pools):
            if _safe_dir_exists(p):
                rp = str(p.resolve())
                if rp not in seen_p:
                    seen_p.add(rp)
                    dedup_pools.append(p)
        self.local_pool_dirs = dedup_pools

    def plan_episode_slots(
        self,
        docx_path: Optional[Path] = None,
        blueprint_path: Optional[Path] = None,
    ) -> Tuple[List[VisualSlotSpec], Dict[str, Dict]]:
        audio_mf = self.build_dir / "audio" / "audio_manifest.json"
        dur_by_ch: Dict[int, float] = {}
        if audio_mf.exists():
            for item in json.loads(audio_mf.read_text(encoding="utf-8")):
                dur_by_ch[int(item["chapter_index"])] = float(item["duration"])

        vault_facts: Dict[str, Dict] = {}
        vault_p = self.build_dir / "research" / "evidence_vault.json"
        if vault_p.exists():
            vdata = json.loads(vault_p.read_text(encoding="utf-8"))
            for f in vdata.get("facts", []):
                vault_facts[str(f.get("fact_id", ""))] = f
            for c in vdata.get("contradictions", []):
                cid = str(c.get("pair_id", ""))
                vault_facts[cid] = {
                    "fact_id": cid,
                    "category": "contradiction",
                    "entity": c.get("public_speaker", "Executive Record"),
                    "date": c.get("documented_date", ""),
                    "claim_or_finding": f"PUBLIC CLAIM: {c.get('public_claim', '')}",
                    "exact_figure_or_quote": f"DOCUMENTED RECORD: {c.get('documented_reality', '')}",
                    "source_title": "Verified Contradiction Record",
                    "source_url": c.get("documented_source_url", ""),
                }

        bp_file = blueprint_path or (self.build_dir / "director_blueprint.json")
        slots: List[VisualSlotSpec] = []

        if bp_file.exists():
            bp = json.loads(bp_file.read_text(encoding="utf-8"))
            for ch in bp.get("chapters", []):
                ch_idx = int(ch["chapter_index"])
                words = len(" ".join(ch.get("spoken_narration_paragraphs", [])).split())
                est_dur = dur_by_ch.get(ch_idx, max(25.0, (words / 155.0) * 60.0))
                num_cuts = max(6, math.ceil(est_dur / 5.0))
                cut_dur = est_dur / float(num_cuts)
                req_dur = round(max(6.0, cut_dur + 0.65), 2)

                vbeats = ch.get("visual_beats", [])
                cited_ids = ch.get("cited_fact_ids", [])
                narration_sents = [
                    s.strip()
                    for s in re.split(r"(?<=[.!?])\s+", " ".join(ch.get("spoken_narration_paragraphs", [])))
                    if s.strip()
                ]
                max_exhibits = max(2, int(round(num_cuts * 0.35)))
                ch_exhibits = 0
                prev_was_exhibit = False

                for b_num in range(1, num_cuts + 1):
                    vb = vbeats[(b_num - 1) % len(vbeats)] if vbeats else {}
                    tpl = str(vb.get("v3_template", ""))
                    desc = str(vb.get("broll_description") or ch.get("chapter_title", "financial institution"))
                    ctx_sent = narration_sents[(b_num - 1) % max(1, len(narration_sents))] if narration_sents else desc

                    wants_exhibit = (
                        (b_num % 3 == 0)
                        or tpl in ("split_screen_5050", "source_badge")
                        or any(k in desc.lower() for k in ("10-k", "8-k", "filing", "footnote", "ledger", "docket", "exhibit"))
                    ) and not vb.get("source_video_url")
                    is_exhibit_beat = wants_exhibit and not prev_was_exhibit and ch_exhibits < max_exhibits
                    if is_exhibit_beat:
                        ch_exhibits += 1
                    prev_was_exhibit = is_exhibit_beat

                    fact_id = cited_ids[(b_num - 1) % len(cited_ids)] if cited_ids else ""
                    slots.append(
                        VisualSlotSpec(
                            clip_id=f"ch{ch_idx:02d}_b{b_num:02d}",
                            chapter_index=ch_idx,
                            beat_index=b_num,
                            required_duration_sec=req_dur,
                            slot_role="document_exhibit" if is_exhibit_beat else "archival_footage",
                            search_query=self._extract_archival_search_query(desc, ctx_sent),
                            narrative_context=ctx_sent,
                            v3_template=tpl,
                            preferred_source_url=str(vb.get("source_video_url", "")),
                            preferred_in_sec=float(vb.get("source_in_sec", 0.0) or 0.0),
                            preferred_out_sec=float(vb.get("source_out_sec", 0.0) or 0.0),
                            cited_fact_id=fact_id,
                        )
                    )
            return slots, vault_facts

        assert docx_path is not None and docx_path.exists(), "Provide either director_blueprint.json or an existing .docx script."
        parsed_chs = _parse_docx_for_broll(docx_path)
        for ch in parsed_chs:
            ch_idx = int(ch["chapter_index"])
            full_nar = " ".join(ch["narration"])
            words = len(full_nar.split())
            est_dur = dur_by_ch.get(ch_idx, max(25.0, (words / 155.0) * 60.0))
            num_cuts = max(6, math.ceil(est_dur / 5.0))
            cut_dur = est_dur / float(num_cuts)
            req_dur = round(max(6.0, cut_dur + 0.65), 2)

            sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", full_nar) if s.strip()]
            broll_lines = ch["broll_lines"]
            max_exhibits = max(2, int(round(num_cuts * 0.35)))
            ch_exhibits = 0
            prev_was_exhibit = False

            for b_num in range(1, num_cuts + 1):
                b_note = broll_lines[(b_num - 1) % len(broll_lines)] if broll_lines else ch["title"]
                ctx_sent = sents[(b_num - 1) % max(1, len(sents))] if sents else ch["title"]
                wants_exhibit = (b_num % 3 == 0) or any(
                    k in b_note.lower()
                    for k in ("filing", "10-k", "8-k", "footnote", "docket", "ledger", "exhibit")
                )
                is_exhibit = wants_exhibit and not prev_was_exhibit and ch_exhibits < max_exhibits
                if is_exhibit:
                    ch_exhibits += 1
                prev_was_exhibit = is_exhibit

                slots.append(
                    VisualSlotSpec(
                        clip_id=f"ch{ch_idx:02d}_b{b_num:02d}",
                        chapter_index=ch_idx,
                        beat_index=b_num,
                        required_duration_sec=req_dur,
                        slot_role="document_exhibit" if is_exhibit else "archival_footage",
                        search_query=self._extract_archival_search_query(b_note, ctx_sent),
                        narrative_context=ctx_sent,
                    )
                )
        return slots, vault_facts

    def populate_stage2(
        self,
        episode_slug: str,
        docx_path: Optional[Path] = None,
        blueprint_path: Optional[Path] = None,
    ) -> Tuple[EpisodeBRollPlan, Path]:
        slots, vault_facts = self.plan_episode_slots(docx_path=docx_path, blueprint_path=blueprint_path)
        local_videos = self._collect_local_master_videos()
        local_cursor = 0

        if self.enable_network_harvest:
            unique_queries = list(dict.fromkeys(s.search_query for s in slots if s.slot_role != "document_exhibit" and s.search_query))[:10]
            def _warm_query(q: str) -> None:
                cands = self.harvester.search_all_archives(q, per_source_limit=1)[:2]
                for c in cands[:1]:
                    self.harvester.download_candidate_to_cache(c)
            with ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(_warm_query, unique_queries))
            local_videos = self._collect_local_master_videos()

        assignments: List[VisualSlotAssignment] = []
        contact_items: List[Dict] = []
        archival_count = 0
        exhibit_count = 0

        for idx, slot in enumerate(slots):
            out_mp4 = self.broll_dir / f"{slot.clip_id}_clean1080.mp4"
            audit_json = self.broll_dir / f"{slot.clip_id}.audit.json"

            # Resume fast-path if already sliced and audited in this build_dir
            if out_mp4.exists() and out_mp4.stat().st_size > 12000 and audit_json.exists():
                try:
                    aud = json.loads(audit_json.read_text(encoding="utf-8"))
                    cap = cv2.VideoCapture(str(out_mp4))
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 45)
                    ok, mid_fr = cap.read()
                    cap.release()
                    if ok and mid_fr is not None:
                        dhash_int = int(str(aud.get("dhash", "0x0")), 16)
                        self.auditor.seen_hashes[slot.clip_id] = (dhash_int, dhash_int, dhash_int)
                        prov = str(aud.get("provider", "archival"))
                        skind = "rostrum_exhibit" if prov == "rostrum_exhibit" else "archival_video"
                        if skind == "rostrum_exhibit":
                            exhibit_count += 1
                            lbl = f"CH {slot.chapter_index:02d} | B{slot.beat_index:02d} | EXHIBIT"
                        else:
                            archival_count += 1
                            lbl = f"CH {slot.chapter_index:02d} | B{slot.beat_index:02d} | ARCHIVAL"
                        assignments.append(
                            VisualSlotAssignment(
                                clip_id=slot.clip_id,
                                chapter=slot.chapter_index,
                                beat=slot.beat_index,
                                path=str(out_mp4),
                                audit_json_path=str(audit_json),
                                source_kind=skind,
                                provider=prov,
                                source_url=str(aud.get("source_url", "")),
                                dhash=str(aud.get("dhash", "0x0")),
                                min_dist=12,
                                duration=float(aud.get("duration", slot.required_duration_sec)),
                                motion_score=float(aud.get("motion_score", 5.0)),
                                sharpness_score=float(aud.get("sharpness_score", 50.0)),
                            )
                        )
                        contact_items.append({"label": lbl, "frame": mid_fr})
                        continue
                except Exception:
                    pass

            if slot.slot_role != "document_exhibit":
                assigned, mid_frame, local_cursor = self._try_fulfill_archival_video_slot(
                    slot, out_mp4, audit_json, local_videos, local_cursor
                )
                if assigned is not None and mid_frame is not None:
                    archival_count += 1
                    assignments.append(assigned)
                    contact_items.append({"label": f"CH {slot.chapter_index:02d} | B{slot.beat_index:02d} | ARCHIVAL", "frame": mid_frame})
                    continue

            ex_spec = self._build_exhibit_spec_for_slot(slot, vault_facts, variant_index=idx)
            res = VisualExhibitAnimator.render_exhibit_with_audit(
                ex_spec,
                out_mp4=out_mp4,
                audit_json=audit_json,
                duration_sec=slot.required_duration_sec,
            )

            exhibit_count += 1
            assignments.append(
                VisualSlotAssignment(
                    clip_id=slot.clip_id,
                    chapter=slot.chapter_index,
                    beat=slot.beat_index,
                    path=str(out_mp4),
                    audit_json_path=str(audit_json),
                    source_kind="rostrum_exhibit",
                    provider="rostrum_exhibit",
                    source_url=ex_spec.source_url,
                    dhash=res["dhash"],
                    min_dist=res["min_dist"],
                    duration=slot.required_duration_sec,
                    motion_score=res["motion_score"],
                    sharpness_score=res["sharpness_score"],
                )
            )
            contact_items.append(
                {"label": f"CH {slot.chapter_index:02d} | B{slot.beat_index:02d} | EXHIBIT", "frame": res["mid_frame"]}
            )

        manifest_payload = [
            {
                "chapter": a.chapter,
                "beat": a.beat,
                "clip_id": a.clip_id,
                "path": a.path,
                "dhash": a.dhash,
                "min_dist": a.min_dist,
                "source_kind": a.source_kind,
                "provider": a.provider,
                "source_url": a.source_url,
            }
            for a in assignments
        ]
        (self.build_dir / "broll_manifest.json").write_text(
            json.dumps(manifest_payload, indent=2), encoding="utf-8"
        )

        contact_sheet_path = self.render_episode_contact_sheet(contact_items)
        plan = EpisodeBRollPlan(
            episode_slug=episode_slug,
            total_chapters=len({s.chapter_index for s in slots}),
            total_slots=len(assignments),
            archival_video_slots=archival_count,
            rostrum_exhibit_slots=exhibit_count,
            assignments=assignments,
        )
        plan.save(self.build_dir / "broll_hunter_plan.json")
        return plan, contact_sheet_path

    def swap_single_slot(self, clip_id: str, target: str) -> Dict:
        mf_path = self.build_dir / "broll_manifest.json"
        assert mf_path.exists(), f"Missing broll_manifest.json in {self.build_dir}"
        manifest = json.loads(mf_path.read_text(encoding="utf-8"))
        slot_entry = next((item for item in manifest if item.get("clip_id") == clip_id), None)
        assert slot_entry is not None, f"Clip ID '{clip_id}' not found in {mf_path}"

        out_mp4 = Path(slot_entry["path"])
        audit_json = out_mp4.with_name(f"{clip_id}.audit.json")
        old_aud = json.loads(audit_json.read_text(encoding="utf-8")) if audit_json.exists() else {}
        req_dur = float(old_aud.get("duration", 6.0))

        verdict = None
        provider = "swap_override"
        src_url = target

        if target.lower().startswith("exhibit:"):
            label = target.split(":", 1)[1].strip()
            vault_p = self.build_dir / "research" / "evidence_vault.json"
            vault_facts = {}
            if vault_p.exists():
                for f in json.loads(vault_p.read_text(encoding="utf-8")).get("facts", []):
                    vault_facts[str(f.get("fact_id", ""))] = f
            f_rec = vault_facts.get(label, {})
            spec = ExhibitDocumentSpec(
                exhibit_id=f"swap_{clip_id}",
                kicker=f"ARCHIVAL EXHIBIT // {f_rec.get('source_title', 'PRIMARY RECORD')}",
                document_title=f_rec.get("claim_or_finding") or label,
                entity_name=f_rec.get("entity", "Institutional Filing"),
                filing_date=f_rec.get("date", "Verified Record"),
                body_excerpt=f_rec.get("claim_or_finding") or f"Primary documentary exhibit requested for slot {clip_id}: {label}",
                highlighted_quote_or_figure=f_rec.get("exact_figure_or_quote") or label,
                source_citation=f_rec.get("source_title", "Verified Primary Filing"),
                source_url=f_rec.get("source_url", ""),
                theme="microfiche",
                camera_style="oblique_drift",
            )
            verdict = VisualExhibitAnimator.render_exhibit_with_audit(
                spec,
                out_mp4=out_mp4,
                audit_json=audit_json,
                duration_sec=req_dur,
            )
            provider = "rostrum_exhibit"
        elif Path(target).exists():
            verdict = self.auditor.slice_and_audit_candidate(
                raw_src=Path(target),
                clip_id=clip_id,
                out_mp4=out_mp4,
                audit_json=audit_json,
                target_dur_sec=req_dur,
                apply_safe_zone_crop=True,
                provider="local_override",
                source_url=str(Path(target).resolve()),
                enforce_dedup=False,
            )
        elif target.startswith(("http://", "https://")):
            cand = ArchivalVideoCandidate(
                candidate_id=f"swap_{clip_id}",
                provider="direct_url",
                title=f"Direct URL Swap ({clip_id})",
                page_url=target,
                download_url=target,
            )
            dl_p = self.harvester.download_candidate_to_cache(cand)
            if dl_p:
                verdict = self.auditor.slice_and_audit_candidate(
                    raw_src=dl_p,
                    clip_id=clip_id,
                    out_mp4=out_mp4,
                    audit_json=audit_json,
                    target_dur_sec=req_dur,
                    apply_safe_zone_crop=True,
                    provider="direct_url",
                    source_url=target,
                    enforce_dedup=False,
                )
        else:
            for cand in self.harvester.search_all_archives(target, per_source_limit=3):
                dl_p = self.harvester.download_candidate_to_cache(cand)
                if dl_p:
                    verdict = self.auditor.slice_and_audit_candidate(
                        raw_src=dl_p,
                        clip_id=clip_id,
                        out_mp4=out_mp4,
                        audit_json=audit_json,
                        target_dur_sec=req_dur,
                        apply_safe_zone_crop=True,
                        provider=cand.provider,
                        source_url=cand.page_url,
                        enforce_dedup=False,
                    )
                    if verdict is not None:
                        provider = cand.provider
                        src_url = cand.page_url
                        break

        if verdict is None:
            raise RuntimeError(f"Swap target '{target}' failed download or 5-point OCR/motion gate for {clip_id}.")

        slot_entry["dhash"] = verdict["dhash"]
        slot_entry["provider"] = provider
        slot_entry["source_url"] = src_url
        slot_entry["source_override"] = target
        mf_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        refreshed_items = []
        for item in manifest:
            cp = Path(item["path"])
            if cp.exists():
                cap = cv2.VideoCapture(str(cp))
                cap.set(cv2.CAP_PROP_POS_FRAMES, 45)
                ok, fr = cap.read()
                cap.release()
                if ok and fr is not None:
                    refreshed_items.append(
                        {"label": f"CH {int(item['chapter']):02d} | B{int(item['beat']):02d} | {item['clip_id']}", "frame": fr}
                    )
        cs_path = self.render_episode_contact_sheet(refreshed_items)
        return {
            "clip_id": clip_id,
            "path": str(out_mp4),
            "provider": provider,
            "dhash": verdict["dhash"],
            "contact_sheet": str(cs_path),
        }

    def render_episode_contact_sheet(self, contact_items: List[Dict]) -> Path:
        out_jpg = self.build_dir / "episode_contact_sheet.jpg"
        if not contact_items:
            return out_jpg

        cols = min(10, max(1, len(contact_items)))
        rows = int(math.ceil(len(contact_items) / float(cols)))
        cell_w, cell_h, hdr_h = 320, 180, 42
        sheet = np.full((rows * (cell_h + hdr_h), cols * cell_w, 3), 23, dtype=np.uint8)

        for idx, it in enumerate(contact_items):
            c = idx % cols
            r = idx // cols
            xs = c * cell_w
            ys = r * (cell_h + hdr_h)
            cv2.rectangle(sheet, (xs, ys), (xs + cell_w, ys + hdr_h), (32, 32, 32), -1)
            cv2.line(sheet, (xs, ys + hdr_h - 2), (xs + cell_w, ys + hdr_h - 2), (56, 155, 217), 2)
            cv2.putText(
                sheet,
                str(it["label"])[:36],
                (xs + 6, ys + 26),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.34,
                (229, 241, 246),
                1,
                cv2.LINE_AA,
            )
            thumb = cv2.resize(it["frame"], (cell_w, cell_h), interpolation=cv2.INTER_AREA)
            sheet[ys + hdr_h : ys + hdr_h + cell_h, xs : xs + cell_w] = thumb

        cv2.imwrite(str(out_jpg), sheet)
        return out_jpg

    def _get_seen_mid_dhashes(self) -> Set[int]:
        return {sig[1] for sig in self.auditor.seen_hashes.values()}

    def _try_fulfill_archival_video_slot(
        self,
        slot: VisualSlotSpec,
        out_mp4: Path,
        audit_json: Path,
        local_videos: List[Path],
        local_cursor: int,
    ) -> Tuple[Optional[VisualSlotAssignment], Optional[np.ndarray], int]:
        # 0. ROI 8: Instant semantic fingerprint match from `~/.cache/piq_archival_vault/`!
        for v_hit in self.vault.query_semantic_matches(slot.search_query, exclude_dhashes=self._get_seen_mid_dhashes(), limit=3):
            vp = Path(v_hit.clip_path)
            if vp.exists():
                res = self.auditor.slice_and_audit_candidate(
                    raw_src=vp,
                    clip_id=slot.clip_id,
                    out_mp4=out_mp4,
                    audit_json=audit_json,
                    target_dur_sec=slot.required_duration_sec,
                    apply_safe_zone_crop=False,
                    provider="piq_archival_vault",
                    source_url=v_hit.source_url or str(vp),
                )
                if res is not None:
                    return (
                        self._make_assignment(slot, out_mp4, audit_json, "archival_video", "piq_archival_vault", v_hit.source_url or str(vp), res),
                        res["mid_frame"],
                        local_cursor,
                    )

        # 0b. Upgrade 4: Check Stage 1 prefetched chapter clips (`chXX_prefetch.json`)!
        pf_file = self.cache_dir / f"ch{slot.chapter_index:02d}_prefetch.json"
        if pf_file.exists():
            try:
                pf_paths = [Path(x) for x in json.loads(pf_file.read_text(encoding="utf-8")).get("cached_clips", [])]
                for pf_p in pf_paths:
                    if pf_p.exists():
                        res = self.auditor.slice_and_audit_candidate(
                            raw_src=pf_p,
                            clip_id=slot.clip_id,
                            out_mp4=out_mp4,
                            audit_json=audit_json,
                            target_dur_sec=slot.required_duration_sec,
                            apply_safe_zone_crop=True,
                            provider="stage1_parallel_prefetch",
                            source_url=str(pf_p),
                        )
                        if res is not None:
                            self.vault.register_clip(
                                out_mp4,
                                provider="stage1_parallel_prefetch",
                                source_url=str(pf_p),
                                title=slot.search_query,
                                tags_text=slot.narrative_context,
                                dhash_hex=res["dhash"],
                                duration_sec=slot.required_duration_sec,
                            )
                            return (
                                self._make_assignment(slot, out_mp4, audit_json, "archival_video", "stage1_parallel_prefetch", str(pf_p), res),
                                res["mid_frame"],
                                local_cursor,
                            )
            except Exception:
                pass

        if self.enable_network_harvest and slot.preferred_source_url:
            pref_cand = ArchivalVideoCandidate(
                candidate_id=f"pref_{slot.clip_id}",
                provider="ytdlp_section",
                title=slot.search_query,
                page_url=slot.preferred_source_url,
                download_url=slot.preferred_source_url,
                start_sec=slot.preferred_in_sec,
                end_sec=max(slot.preferred_out_sec, slot.preferred_in_sec + slot.required_duration_sec + 3.0),
                tags=slot.search_query.split(),
            )
            dl_p = self.harvester.download_candidate_to_cache(pref_cand)
            if dl_p:
                res = self.auditor.slice_and_audit_candidate(
                    raw_src=dl_p,
                    clip_id=slot.clip_id,
                    out_mp4=out_mp4,
                    audit_json=audit_json,
                    target_dur_sec=slot.required_duration_sec,
                    apply_safe_zone_crop=True,
                    provider="ytdlp_section",
                    source_url=slot.preferred_source_url,
                )
                if res is not None:
                    self.vault.register_clip(
                        out_mp4,
                        provider="ytdlp_section",
                        source_url=slot.preferred_source_url,
                        title=slot.search_query,
                        tags_text=slot.narrative_context,
                        dhash_hex=res["dhash"],
                        duration_sec=slot.required_duration_sec,
                    )
                    return (
                        self._make_assignment(slot, out_mp4, audit_json, "archival_video", "ytdlp_section", slot.preferred_source_url, res),
                        res["mid_frame"],
                        local_cursor,
                    )

        for _ in range(min(3, len(local_videos))):
            cand_p = local_videos[local_cursor % len(local_videos)]
            local_cursor += 1
            res = self.auditor.slice_and_audit_candidate(
                raw_src=cand_p,
                clip_id=slot.clip_id,
                out_mp4=out_mp4,
                audit_json=audit_json,
                target_dur_sec=slot.required_duration_sec,
                apply_safe_zone_crop=True,
                provider="local_archival_pool",
                source_url=str(cand_p),
            )
            if res is not None:
                self.vault.register_clip(
                    out_mp4,
                    provider="local_archival_pool",
                    source_url=str(cand_p),
                    title=slot.search_query,
                    tags_text=slot.narrative_context,
                    dhash_hex=res["dhash"],
                    duration_sec=slot.required_duration_sec,
                )
                return (
                    self._make_assignment(slot, out_mp4, audit_json, "archival_video", "local_archival_pool", str(cand_p), res),
                    res["mid_frame"],
                    local_cursor,
                )

        if self.enable_network_harvest:
            for cand in self.harvester.search_all_archives(slot.search_query, per_source_limit=2)[:3]:
                dl_p = self.harvester.download_candidate_to_cache(cand)
                if not dl_p:
                    continue
                res = self.auditor.slice_and_audit_candidate(
                    raw_src=dl_p,
                    clip_id=slot.clip_id,
                    out_mp4=out_mp4,
                    audit_json=audit_json,
                    target_dur_sec=slot.required_duration_sec,
                    apply_safe_zone_crop=True,
                    provider=cand.provider,
                    source_url=cand.page_url,
                )
                if res is not None:
                    self.vault.register_clip(
                        out_mp4,
                        provider=cand.provider,
                        source_url=cand.page_url,
                        title=cand.title,
                        tags_text=f"{slot.search_query} {slot.narrative_context}",
                        dhash_hex=res["dhash"],
                        duration_sec=slot.required_duration_sec,
                        candidate_id=cand.candidate_id,
                    )
                    return (
                        self._make_assignment(slot, out_mp4, audit_json, "archival_video", cand.provider, cand.page_url, res),
                        res["mid_frame"],
                        local_cursor,
                    )

        return None, None, local_cursor

    @staticmethod
    def _make_assignment(
        slot: VisualSlotSpec,
        out_mp4: Path,
        audit_json: Path,
        source_kind: str,
        provider: str,
        source_url: str,
        res: Dict,
    ) -> VisualSlotAssignment:
        return VisualSlotAssignment(
            clip_id=slot.clip_id,
            chapter=slot.chapter_index,
            beat=slot.beat_index,
            path=str(out_mp4),
            audit_json_path=str(audit_json),
            source_kind=source_kind,
            provider=provider,
            source_url=source_url,
            dhash=res["dhash"],
            min_dist=res["min_dist"],
            duration=slot.required_duration_sec,
            motion_score=res["motion_score"],
            sharpness_score=res["sharpness_score"],
        )

    def _collect_local_master_videos(self) -> List[Path]:
        vids: List[Path] = []
        for p_dir in self.local_pool_dirs:
            try:
                for mp4 in sorted(p_dir.glob("*.mp4")):
                    if mp4.stat().st_size > 10000 and "_rostrum_raw" not in mp4.name:
                        vids.append(mp4)
            except OSError:
                continue
        return vids

    @staticmethod
    def _extract_archival_search_query(beat_desc: str, narration_sent: str) -> str:
        combined = f"{beat_desc} {narration_sent}"
        cleaned = re.sub(r"\[[^\]]+\]|\{[^}]+\}|V3=\S+", " ", combined)
        stop = {
            "the", "and", "for", "with", "from", "that", "this", "into", "over", "under",
            "when", "where", "while", "their", "there", "were", "have", "been", "shot", "wide", "pan",
        }
        tokens = [
            w for w in re.findall(r"[A-Za-z0-9\-]{4,}", cleaned)
            if w.lower() not in stop
        ]
        return " ".join(tokens[:5]) or "federal reserve treasury building"

    @staticmethod
    def _build_exhibit_spec_for_slot(
        slot: VisualSlotSpec, vault_facts: Dict[str, Dict], variant_index: int
    ) -> ExhibitDocumentSpec:
        themes = ("parchment", "microfiche")
        cam_styles = ("push_pan", "top_down_scan", "oblique_drift")
        fact = vault_facts.get(slot.cited_fact_id)
        if not fact and vault_facts:
            all_facts = list(vault_facts.values())
            fact = all_facts[variant_index % len(all_facts)]

        if fact:
            return ExhibitDocumentSpec(
                exhibit_id=f"ex_{slot.clip_id}",
                kicker=f"{str(fact.get('source_title', 'PRIMARY RECORD')).upper()} // {slot.clip_id.upper()}",
                document_title=str(fact.get("claim_or_finding") or slot.search_query)[:92],
                entity_name=str(fact.get("entity") or "Institutional Record"),
                filing_date=str(fact.get("date") or "Statutory Filing"),
                body_excerpt=slot.narrative_context[:320],
                highlighted_quote_or_figure=str(fact.get("exact_figure_or_quote") or slot.narrative_context[:140]),
                source_citation=f"{fact.get('source_title', 'Public Record')} ({fact.get('source_url', 'Verified Vault')})",
                source_url=str(fact.get("source_url", "")),
                theme=themes[variant_index % len(themes)],
                camera_style=cam_styles[variant_index % len(cam_styles)],
            )

        return ExhibitDocumentSpec(
            exhibit_id=f"ex_{slot.clip_id}",
            kicker=f"INVESTIGATIVE DOSSIER // CHAPTER {slot.chapter_index:02d} EXHIBIT {slot.beat_index:02d}",
            document_title=slot.search_query.title(),
            entity_name="Power in Question Evidentiary Record",
            filing_date=f"Beat {slot.beat_index:02d} Analysis",
            body_excerpt=slot.narrative_context[:320],
            highlighted_quote_or_figure=slot.narrative_context[:145],
            source_citation="Power in Question Primary Research Archive",
            theme=themes[variant_index % len(themes)],
            camera_style=cam_styles[variant_index % len(cam_styles)],
        )
