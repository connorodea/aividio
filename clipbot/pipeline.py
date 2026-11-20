"""Multi-Bot Clipping Pipeline orchestrator: Scout -> ASR -> Moment Finder -> Reframe/Caption -> QA -> Draft Queue."""

from __future__ import annotations

import shutil
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .asr import download_source_media, probe_media, transcribe_media
from .captions import render_clip_mp4
from .handoff import handoff_to_notion, handoff_to_webhook
from .models import (
    ClipDraftRecord,
    HandoffReceipt,
    MomentCandidate,
    PipelineRunRequest,
    TranscriptResult,
    WatchlistRecord,
    WordToken,
)
from .moments import derive_hashtags, derive_title_and_highlight, find_highlight_moments, score_virality
from .qa import verify_clip_qa
from .reframe import plan_framing
from .scout import scout_feed
from .store import ClipBotStore


class ClipBotPipeline:
    """Orchestrates the Grok-style clipping pipeline while keeping all clips in draft review mode."""

    def __init__(
        self,
        output_dir: str | Path,
        store: ClipBotStore | None = None,
        transcriber_fn: Callable[..., TranscriptResult] | None = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.store = store or ClipBotStore(self.output_dir / "clipbot.db")
        self._transcriber = transcriber_fn or transcribe_media

    def run(self, req: PipelineRunRequest) -> list[ClipDraftRecord]:
        run_id = uuid.uuid4().hex[:12]
        run_dir = self.output_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="clipbot-") as td:
            work_dir = Path(td)
            src_str = req.source.strip()
            if src_str.startswith(("http://", "https://")):
                media_path, source_title = download_source_media(src_str, work_dir / "dl")
                # Keep a local cached copy in run_dir so later draft trims work offline without re-downloading
                cached_source = run_dir / f"source{media_path.suffix}"
                shutil.copy2(media_path, cached_source)
                media_path = cached_source
            else:
                media_path = Path(src_str).expanduser().resolve()
                if not media_path.is_file():
                    raise FileNotFoundError(f"source recording not found: {media_path}")
                source_title = media_path.stem

            probe = probe_media(media_path)
            if not probe["has_video"]:
                raise ValueError("source recording has no video stream to render 9:16 clips")
            if not probe["has_audio"]:
                raise ValueError("source recording has no audio stream to transcribe or render")

            transcript = self._transcriber(
                media_path,
                work_dir / "asr",
                provider=req.asr_provider,
                language=req.language,
                srt_path=req.srt_path,
            )
            # Persist full verbatim transcript on disk for future trims
            (run_dir / "transcript.json").write_text(
                __import__("json").dumps(
                    {**transcript.as_dict(), "media_path": str(media_path), "probe": probe}, indent=2
                ),
                encoding="utf-8",
            )

            moments = find_highlight_moments(
                transcript,
                min_seconds=req.min_seconds,
                max_seconds=req.max_seconds,
                max_clips=req.max_clips,
                base_hashtags=req.hashtags,
            )
            if not moments:
                raise ValueError(
                    f"no sentence-aligned highlight moments found between {req.min_seconds}s and {req.max_seconds}s"
                )

            drafts: list[ClipDraftRecord] = []
            for idx, cand in enumerate(moments, 1):
                draft_id = uuid.uuid4().hex[:12]
                framing = plan_framing(
                    media_path,
                    cand.start_ms,
                    cand.end_ms,
                    probe["width"],
                    probe["height"],
                    requested=req.layout,
                    speaker_count=len(cand.speakers),
                )
                mp4_out = run_dir / f"clip_{idx:02d}_{draft_id}.mp4"
                quote_hdr = (cand.hashtags, cand.quote_text, cand.highlight_word) if framing.mode == "quote_card" else None
                mp4_path, srt_path, vtt_path = render_clip_mp4(
                    source_path=media_path,
                    start_ms=cand.start_ms,
                    end_ms=cand.end_ms,
                    src_width=probe["width"],
                    src_height=probe["height"],
                    words=cand.words,
                    framing=framing,
                    caption_style=req.caption_style,
                    out_mp4=mp4_out,
                    work_dir=work_dir / f"render_{idx}",
                    quote_header=quote_hdr,
                )
                qa = verify_clip_qa(
                    cand,
                    transcript,
                    mp4_path,
                    min_seconds=req.min_seconds,
                    max_seconds=req.max_seconds,
                    is_draft=True,
                )
                record = ClipDraftRecord(
                    id=draft_id,
                    run_id=run_id,
                    source=req.source,
                    source_title=source_title,
                    clip_index=idx,
                    status="draft",  # Guardrail: always saved as draft, never auto-published
                    title=cand.title,
                    quote_text=cand.quote_text,
                    hashtags=cand.hashtags,
                    start_ms=cand.start_ms,
                    end_ms=cand.end_ms,
                    duration_ms=cand.duration_ms,
                    speakers=list(cand.speakers),
                    asr_provider=transcript.provider,
                    layout_used=framing.mode,
                    caption_style=req.caption_style,
                    virality=cand.virality.as_dict(),
                    qa=qa.as_dict(),
                    mp4_path=str(mp4_path),
                    srt_path=str(srt_path),
                    vtt_path=str(vtt_path),
                    words=[w.as_dict() for w in cand.words],
                )
                self.store.save_draft(record)
                drafts.append(record)
            return drafts

    def review_draft(self, draft_id: str, decision: str, title: str | None = None) -> ClipDraftRecord:
        """Approve or reject a draft clip (never deletes source media or auto-publishes)."""
        draft = self.store.get_draft(draft_id)
        if draft is None:
            raise KeyError(f"draft {draft_id} not found")
        if decision not in ("approved", "rejected", "draft"):
            raise ValueError("decision must be 'approved', 'rejected', or 'draft'")
        draft.status = decision  # type: ignore[assignment]
        if title and title.strip():
            draft.title = title.strip()[:200]
        return self.store.save_draft(draft)

    def trim_draft(
        self,
        draft_id: str,
        start_ms: int,
        end_ms: int,
        title: str | None = None,
        layout: str | None = None,
        caption_style: str | None = None,
    ) -> ClipDraftRecord:
        """Re-cut an existing draft to updated `[start_ms, end_ms]` grounded strictly in the cached verbatim transcript."""
        import json

        draft = self.store.get_draft(draft_id)
        if draft is None:
            raise KeyError(f"draft {draft_id} not found")
        if end_ms <= start_ms + 1000:
            raise ValueError("end_ms must be at least 1 second after start_ms")

        run_dir = self.output_dir / "runs" / draft.run_id
        tr_file = run_dir / "transcript.json"
        if not tr_file.is_file():
            raise FileNotFoundError("run transcript metadata missing; cannot re-trim")
        stored = json.loads(tr_file.read_text(encoding="utf-8"))
        media_path = Path(stored["media_path"])
        probe = stored["probe"]
        all_words = tuple(WordToken(**w) for w in stored["words"])
        transcript = TranscriptResult(
            words=all_words,
            language=stored["language"],
            provider=stored["provider"],
            speaker_count=stored["speaker_count"],
        )
        slice_words = tuple(w for w in all_words if w.start_ms >= start_ms and w.end_ms <= end_ms)
        if not slice_words:
            raise ValueError("no spoken words fall inside the requested trim window")

        actual_start, actual_end = slice_words[0].start_ms, slice_words[-1].end_ms
        quote_text = " ".join(w.text for w in slice_words).strip()
        auto_title, highlight = derive_title_and_highlight(quote_text)
        wps = len(slice_words) / max(0.1, (actual_end - actual_start) / 1000.0)
        virality = score_virality(
            quote_text,
            wps,
            clean_start=not quote_text[:1].islower(),
            clean_end=quote_text.endswith((".", "?", "!")),
        )
        speakers = tuple(sorted({w.speaker for w in slice_words}))
        cand = MomentCandidate(
            start_ms=actual_start,
            end_ms=actual_end,
            title=title.strip() if title and title.strip() else auto_title,
            quote_text=quote_text,
            words=slice_words,
            speakers=speakers,
            score=float(virality.total),
            reasons=("manual-trim",),
            virality=virality,
            hashtags=derive_hashtags(quote_text, draft.hashtags),
            highlight_word=highlight,
        )
        chosen_layout = layout or draft.layout_used
        chosen_style = caption_style or draft.caption_style
        with tempfile.TemporaryDirectory(prefix="clipbot-trim-") as td:
            framing = plan_framing(
                media_path,
                actual_start,
                actual_end,
                probe["width"],
                probe["height"],
                requested=chosen_layout,  # type: ignore[arg-type]
                speaker_count=len(speakers),
            )
            mp4_out = Path(draft.mp4_path)
            quote_hdr = (cand.hashtags, cand.quote_text, cand.highlight_word) if framing.mode == "quote_card" else None
            render_clip_mp4(
                source_path=media_path,
                start_ms=actual_start,
                end_ms=actual_end,
                src_width=probe["width"],
                src_height=probe["height"],
                words=slice_words,
                framing=framing,
                caption_style=chosen_style,  # type: ignore[arg-type]
                out_mp4=mp4_out,
                work_dir=Path(td),
                quote_header=quote_hdr,
            )
            qa = verify_clip_qa(
                cand,
                transcript,
                mp4_out,
                min_seconds=max(1, (actual_end - actual_start) // 1000 - 1),
                max_seconds=(actual_end - actual_start) // 1000 + 2,
                is_draft=True,
            )

        draft.title = cand.title
        draft.quote_text = cand.quote_text
        draft.start_ms = actual_start
        draft.end_ms = actual_end
        draft.duration_ms = cand.duration_ms
        draft.speakers = list(speakers)
        draft.layout_used = framing.mode
        draft.caption_style = chosen_style
        draft.virality = virality.as_dict()
        draft.qa = qa.as_dict()
        draft.words = [w.as_dict() for w in slice_words]
        draft.status = "draft"
        return self.store.save_draft(draft)

    def handoff_draft(
        self,
        draft_id: str,
        target: str = "webhook",
        webhook_url: str | None = None,
        notion_database_id: str | None = None,
        publish_mode: str = "draft",
    ) -> HandoffReceipt:
        draft = self.store.get_draft(draft_id)
        if draft is None:
            raise KeyError(f"draft {draft_id} not found")
        if target == "notion":
            receipt = handoff_to_notion(draft, database_id=notion_database_id, publish_mode=publish_mode)
        elif target == "webhook":
            receipt = handoff_to_webhook(draft, webhook_url=webhook_url, publish_mode=publish_mode)
        else:
            raise ValueError("target must be 'notion' or 'webhook'")
        draft.status = "handed_off"
        draft.handoff = receipt.as_dict()
        self.store.save_draft(draft)
        return receipt

    def poll_watchlist(
        self,
        watchlist_id: str,
        scout_fn: Callable[..., list] = scout_feed,
    ) -> list[ClipDraftRecord]:
        """Poll one recurring watchlist, clip unseen episodes into drafts, and update seen_ids."""
        wl = self.store.get_watchlist(watchlist_id)
        if wl is None:
            raise KeyError(f"watchlist {watchlist_id} not found")
        now_iso = datetime.now(UTC).isoformat()
        created: list[ClipDraftRecord] = []
        try:
            items = scout_fn(wl.feed_url, wl.source_type, limit=3)
            for item in items:
                if item.item_id in wl.seen_ids:
                    continue
                drafts = self.run(
                    PipelineRunRequest(
                        source=item.url,
                        min_seconds=wl.min_seconds,
                        max_seconds=wl.max_seconds,
                        max_clips=wl.max_clips,
                        asr_provider=wl.asr_provider,
                        layout=wl.layout,
                        caption_style=wl.caption_style,
                        watchlist_id=wl.id,
                    )
                )
                created.extend(drafts)
                wl.seen_ids.append(item.item_id)
            wl.last_checked_at = now_iso
            wl.last_error = None
        except Exception as exc:
            wl.last_checked_at = now_iso
            wl.last_error = str(exc)[:300]
            self.store.save_watchlist(wl)
            raise
        self.store.save_watchlist(wl)
        return created

    def poll_due_watchlists(self, scout_fn: Callable[..., list] = scout_feed) -> dict[str, int]:
        """Run due active watchlists on a recurring schedule."""
        now = datetime.now(UTC)
        polled = 0
        made = 0
        for wl in self.store.list_watchlists():
            if wl.status != "active":
                continue
            if wl.last_checked_at:
                last = datetime.fromisoformat(wl.last_checked_at)
                if now - last < timedelta(minutes=wl.interval_minutes):
                    continue
            polled += 1
            try:
                made += len(self.poll_watchlist(wl.id, scout_fn=scout_fn))
            except Exception:
                continue
        return {"polled": polled, "drafts_created": made}
