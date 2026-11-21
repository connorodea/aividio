"""Multi-Bot Clipping Pipeline orchestrator: Scout -> ASR -> Moment Finder -> Reframe/Caption -> QA -> Draft Queue."""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .asr import download_source_media, probe_media, transcribe_media
from .blog import generate_blog_draft
from .captions import render_clip_mp4
from .cards import (
    FlywheelError,
    generate_quote_cards,
    normalize_card_formats,
    validate_safe_draft_id,
)
from .handoff import HandoffError, handoff_to_notion, handoff_to_webhook
from .models import (
    ClipDraftRecord,
    HandoffReceipt,
    MomentCandidate,
    PipelineRunRequest,
    TranscriptResult,
    WordToken,
)
from .moments import (
    derive_hashtags,
    derive_title_and_highlight,
    find_highlight_moments,
    is_sentence_ending,
    score_virality,
)
from .netguard import (
    ensure_contained_path,
    sanitize_error_message,
    validate_local_media_path,
)
from .qa import verify_clip_qa
from .reframe import plan_framing
from .scout import scout_feed
from .store import ClipBotStore
from .tenants import DEFAULT_TENANT_ID, validate_tenant_id

logger = logging.getLogger(__name__)


class _KeyedLockPool:
    """Refcounted per-key threading.Lock pool preventing concurrent mutations on the same draft/watchlist."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[int, threading.Lock]] = {}

    @contextmanager
    def acquire(self, key: str):
        with self._guard:
            count, lock = self._locks.get(key, (0, threading.Lock()))
            self._locks[key] = (count + 1, lock)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._guard:
                cur_count, cur_lock = self._locks[key]
                if cur_count <= 1:
                    self._locks.pop(key, None)
                else:
                    self._locks[key] = (cur_count - 1, cur_lock)


_LOCK_POOL = _KeyedLockPool()


def _parse_utc_iso(ts: str) -> datetime | None:
    cleaned = (ts or "").strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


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

    def _effective_roots(self, allowed_roots: Sequence[Path] | None) -> list[Path] | None:
        if allowed_roots is not None:
            return list(allowed_roots)
        env_raw = os.environ.get("CLIPBOT_MEDIA_ROOT", "").strip()
        if env_raw:
            try:
                return [Path(p.strip()).expanduser().resolve() for p in env_raw.split(os.pathsep) if p.strip()]
            except (OSError, RuntimeError) as exc:
                raise ValueError("invalid allowed media root") from exc
        return None

    def run(
        self,
        req: PipelineRunRequest,
        *,
        allowed_roots: Sequence[Path] | None = None,
        tenant_id: str | None = None,
        is_admin: bool | None = None,
    ) -> list[ClipDraftRecord]:
        tid = validate_tenant_id(tenant_id or req.tenant_id or DEFAULT_TENANT_ID)
        effective_admin = req.is_admin if is_admin is None else bool(is_admin)
        held_seconds = max(0, int(req.pre_reserved_seconds))
        has_tenant = self.store.get_tenant(tid) is not None

        try:
            if req.min_seconds < 5 or req.max_seconds > 300 or req.min_seconds > req.max_seconds:
                raise ValueError("clip bounds must satisfy 5 <= min_seconds <= max_seconds <= 300")
            if req.max_clips < 1 or req.max_clips > 20:
                raise ValueError("max_clips must be between 1 and 20")

            effective_roots = self._effective_roots(allowed_roots)
            if req.srt_path:
                validate_local_media_path(req.srt_path, allowed_roots=effective_roots, kind="srt")

            src_str = req.source.strip()
            is_http = src_str.startswith(("http://", "https://"))
            if not is_http:
                media_path = validate_local_media_path(src_str, allowed_roots=effective_roots, kind="source")
                source_title = media_path.stem
                if req.asr_provider == "srt" and not body_has_srt(req):
                    sidecar = media_path.with_suffix(".srt")
                    try:
                        has_sidecar = sidecar.exists() or sidecar.is_symlink()
                    except OSError as exc:
                        raise ValueError("invalid srt path") from exc
                    if has_sidecar:
                        validate_local_media_path(str(sidecar), allowed_roots=effective_roots, kind="srt")
            else:
                media_path = Path()
                source_title = src_str

            if held_seconds == 0 and (not effective_admin or has_tenant):
                self.store.reserve_clip_seconds(
                    tid,
                    req.min_seconds,
                    is_admin=effective_admin,
                )
                held_seconds = req.min_seconds
                has_tenant = True

            run_id = uuid.uuid4().hex[:12]
            run_dir = self.output_dir / "runs" / run_id
            run_dir.mkdir(parents=True, exist_ok=True)

            with tempfile.TemporaryDirectory(prefix="clipbot-") as td:
                work_dir = Path(td)
                if is_http:
                    media_path, source_title = download_source_media(src_str, work_dir / "dl")
                    cached_source = run_dir / f"source{media_path.suffix}"
                    shutil.copy2(media_path, cached_source)
                    media_path = cached_source

                probe = probe_media(media_path)
                if not probe["has_audio"]:
                    raise ValueError("source recording has no audio stream to transcribe or render")
                has_video = bool(probe.get("has_video"))

                if self._transcriber is transcribe_media:
                    transcript = self._transcriber(
                        media_path,
                        work_dir / "asr",
                        provider=req.asr_provider,
                        language=req.language,
                        srt_path=req.srt_path,
                        allowed_roots=effective_roots,
                    )
                else:
                    transcript = self._transcriber(
                        media_path,
                        work_dir / "asr",
                        provider=req.asr_provider,
                        language=req.language,
                        srt_path=req.srt_path,
                    )

                (run_dir / "transcript.json").write_text(
                    json.dumps(
                        {**transcript.as_dict(), "media_path": str(media_path), "probe": probe},
                        indent=2,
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
                    clip_secs = max(1, math.ceil(cand.duration_ms / 1000.0))
                    consumed_from_held = min(held_seconds, clip_secs)
                    needed_extra = clip_secs - consumed_from_held
                    reserved_for_clip = 0
                    if has_tenant or not effective_admin:
                        if needed_extra > 0:
                            self.store.reserve_clip_seconds(
                                tid,
                                needed_extra,
                                is_admin=effective_admin,
                            )
                        held_seconds -= consumed_from_held
                        reserved_for_clip = clip_secs

                    try:
                        draft_id = uuid.uuid4().hex[:12]
                        effective_layout = req.layout if has_video else "quote_card"
                        framing = plan_framing(
                            media_path,
                            cand.start_ms,
                            cand.end_ms,
                            probe["width"],
                            probe["height"],
                            requested=effective_layout,
                            speaker_count=len(cand.speakers),
                            has_video=has_video,
                        )
                        mp4_out = run_dir / f"clip_{idx:02d}_{draft_id}.mp4"
                        quote_hdr = (
                            (cand.hashtags, cand.quote_text, cand.highlight_word)
                            if framing.mode == "quote_card"
                            else None
                        )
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
                            watchlist_id=req.watchlist_id,
                            tenant_id=tid,
                        )
                        self.store.save_draft(record, tenant_id=tid)
                    except Exception:
                        if reserved_for_clip > 0:
                            self.store.refund_clip_seconds(tid, reserved_for_clip)
                        raise
                    drafts.append(record)

                if held_seconds > 0:
                    self.store.refund_clip_seconds(tid, held_seconds)
                    held_seconds = 0
                return drafts
        except Exception:
            if held_seconds > 0:
                self.store.refund_clip_seconds(tid, held_seconds)
            raise

    def review_draft(
        self,
        draft_id: str,
        decision: str,
        title: str | None = None,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> ClipDraftRecord:
        """Approve or reject a draft clip (never deletes source media, never auto-publishes, blocks failed QA approval)."""
        with _LOCK_POOL.acquire(f"draft:{draft_id}"):
            return self.store.review_draft_atomic(draft_id, decision, title=title, tenant_id=tenant_id)

    def trim_draft(
        self,
        draft_id: str,
        start_ms: int,
        end_ms: int,
        title: str | None = None,
        layout: str | None = None,
        caption_style: str | None = None,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> ClipDraftRecord:
        """Re-cut an existing draft to updated `[start_ms, end_ms]` grounded strictly in the cached verbatim transcript."""
        tid = validate_tenant_id(tenant_id)
        with _LOCK_POOL.acquire(f"draft:{draft_id}"):
            draft = self.store.get_draft(draft_id, tenant_id=tid)
            if draft is None:
                raise KeyError(f"draft {draft_id} not found")
            if start_ms < 0 or end_ms <= start_ms + 1000:
                raise ValueError("end_ms must be at least 1 second after start_ms")

            run_dir = self.output_dir / "runs" / draft.run_id
            tr_file = run_dir / "transcript.json"
            if not tr_file.is_file():
                raise FileNotFoundError("run transcript metadata missing; cannot re-trim")
            stored = json.loads(tr_file.read_text(encoding="utf-8"))
            media_path = Path(stored["media_path"])
            probe = stored["probe"]
            has_video = bool(probe.get("has_video", True))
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
            if actual_end - actual_start < 1000:
                raise ValueError("trimmed spoken words must span at least 1 second")

            quote_text = " ".join(w.text for w in slice_words).strip()
            auto_title, highlight = derive_title_and_highlight(quote_text)
            wps = len(slice_words) / max(0.1, (actual_end - actual_start) / 1000.0)
            clean_end = is_sentence_ending(slice_words[-1].text, None)
            virality = score_virality(
                quote_text,
                wps,
                clean_start=not quote_text[:1].islower(),
                clean_end=clean_end,
            )
            speakers = tuple(sorted({w.speaker for w in slice_words}))
            cand = MomentCandidate(
                start_ms=actual_start,
                end_ms=actual_end,
                title=title.strip()[:200] if title and title.strip() else auto_title,
                quote_text=quote_text,
                words=slice_words,
                speakers=speakers,
                score=float(virality.total),
                reasons=("manual-trim",),
                virality=virality,
                hashtags=derive_hashtags(quote_text, draft.hashtags),
                highlight_word=highlight,
            )
            chosen_layout = (layout or draft.layout_used) if has_video else "quote_card"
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
                    has_video=has_video,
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
                span_ms = actual_end - actual_start
                qa = verify_clip_qa(
                    cand,
                    transcript,
                    mp4_out,
                    min_seconds=max(1, span_ms // 1000),
                    max_seconds=max(1, (span_ms + 999) // 1000 + 1),
                    is_draft=True,
                )

            draft.title = cand.title
            draft.quote_text = cand.quote_text
            draft.hashtags = cand.hashtags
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
            updated = self.store.update_trimmed_draft_atomic(draft, tenant_id=tid)
            try:
                fw_dir = ensure_contained_path(self.output_dir / "flywheel" / draft.id, self.output_dir)
                if fw_dir.exists() and fw_dir.is_dir() and not fw_dir.is_symlink():
                    shutil.rmtree(fw_dir, ignore_errors=True)
            except (PermissionError, OSError):
                pass
            return updated

    def generate_flywheel(
        self,
        draft_id: str,
        *,
        formats: Sequence[str] | None = None,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> dict:
        """Generate offline Phase 8 Content Flywheel quote-card PNGs + Markdown blog draft (strictly status='draft')."""
        safe_id = validate_safe_draft_id(draft_id)
        tid = validate_tenant_id(tenant_id)
        chosen_formats = normalize_card_formats(formats)
        with _LOCK_POOL.acquire(f"draft:{safe_id}"):
            draft = self.store.get_draft(safe_id, tenant_id=tid)
            if draft is None:
                raise KeyError(f"draft {safe_id} not found")
            if draft.status == "rejected":
                raise FlywheelError(
                    f"clip {safe_id} is rejected; cannot generate flywheel",
                    status_code=409,
                )
            if not bool((draft.qa or {}).get("passed")):
                raise FlywheelError(
                    f"clip {safe_id} failed QA guardrails; cannot generate flywheel",
                    status_code=409,
                )

            transcript_words: list[dict] | None = None
            tr_file = self.output_dir / "runs" / draft.run_id / "transcript.json"
            if tr_file.is_file() and not tr_file.is_symlink():
                stored_tr = json.loads(tr_file.read_text(encoding="utf-8"))
                if isinstance(stored_tr.get("words"), list):
                    transcript_words = stored_tr["words"]

            expected_words_json = json.dumps(draft.words)
            cards = generate_quote_cards(
                draft,
                self.output_dir,
                formats=chosen_formats,
                transcript_words=transcript_words,
            )
            blog = generate_blog_draft(
                draft,
                self.output_dir,
                transcript_words=transcript_words,
            )

            slide_count = cards[0].slide_count if cards else 0
            generated_at = datetime.now(UTC).isoformat()
            bundle = {
                "draft_id": safe_id,
                "tenant_id": tid,
                "status": "draft",
                "draft_only": True,
                "auto_published": False,
                "verbatim_grounded": True,
                "formats": list(chosen_formats),
                "slide_count": slide_count,
                "cards": [
                    {
                        **c.as_dict(),
                        "url": f"/v1/clipbot/drafts/{safe_id}/flywheel/cards/{c.filename}",
                    }
                    for c in cards
                ],
                "blog": blog.as_dict(),
                "blog_markdown": blog.markdown,
                "blog_path": blog.path,
                "generated_at": generated_at,
            }
            self.store.update_flywheel_atomic(
                safe_id,
                bundle,
                expected_words_json=expected_words_json,
                tenant_id=tid,
            )
            return bundle

    def get_flywheel(
        self,
        draft_id: str,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> dict:
        """Return saved flywheel metadata, card URLs, and Markdown draft for `draft_id`."""
        safe_id = validate_safe_draft_id(draft_id)
        tid = validate_tenant_id(tenant_id)
        draft = self.store.get_draft(safe_id, tenant_id=tid)
        if draft is None:
            raise KeyError(f"draft {safe_id} not found")
        if not draft.flywheel:
            raise LookupError(f"flywheel not yet generated for draft {safe_id}")
        bundle = dict(draft.flywheel)
        bundle["status"] = "draft"
        bundle["draft_only"] = True
        bundle["auto_published"] = False

        blog_path_raw = bundle.get("blog_path") or (bundle.get("blog") or {}).get("path")
        if blog_path_raw:
            safe_blog = ensure_contained_path(blog_path_raw, self.output_dir)
            if safe_blog.is_file() and not safe_blog.is_symlink():
                md_text = safe_blog.read_text(encoding="utf-8")
                bundle["blog_markdown"] = md_text
                if isinstance(bundle.get("blog"), dict):
                    bundle["blog"] = {**bundle["blog"], "markdown": md_text}

        cards_out: list[dict] = []
        for card in bundle.get("cards") or []:
            if not isinstance(card, dict):
                continue
            fname = str(card.get("filename") or "")
            cards_out.append(
                {
                    **card,
                    "url": f"/v1/clipbot/drafts/{safe_id}/flywheel/cards/{fname}",
                }
            )
        bundle["cards"] = cards_out
        return bundle

    def handoff_draft(
        self,
        draft_id: str,
        target: str = "webhook",
        webhook_url: str | None = None,
        notion_database_id: str | None = None,
        publish_mode: str = "draft",
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> HandoffReceipt:
        tid = validate_tenant_id(tenant_id)
        with _LOCK_POOL.acquire(f"draft:{draft_id}"):
            if target not in ("notion", "webhook"):
                raise ValueError("target must be 'notion' or 'webhook'")
            if publish_mode not in ("draft", "scheduled"):
                raise HandoffError("publish_mode must be 'draft' or 'scheduled'", status_code=422)
            draft = self.store.get_draft(draft_id, tenant_id=tid)
            if draft is None:
                raise KeyError(f"draft {draft_id} not found")
            if draft.status not in ("approved", "handed_off"):
                raise HandoffError(
                    f"clip {draft.id} is {draft.status!r}; approve the draft before handoff",
                    status_code=409,
                )
            if not bool((draft.qa or {}).get("passed")):
                raise HandoffError(
                    f"clip {draft.id} failed QA guardrails; cannot hand off",
                    status_code=409,
                )
            if target == "notion":
                receipt = handoff_to_notion(draft, database_id=notion_database_id, publish_mode=publish_mode)
            else:
                receipt = handoff_to_webhook(draft, webhook_url=webhook_url, publish_mode=publish_mode)
            self.store.update_handoff_atomic(draft.id, receipt.as_dict(), tenant_id=tid)
            return receipt

    def poll_watchlist(
        self,
        watchlist_id: str,
        scout_fn: Callable[..., list] = scout_feed,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
        is_admin: bool = True,
    ) -> list[ClipDraftRecord]:
        """Poll one recurring watchlist, clip unseen episodes into drafts, and persist seen_ids durably."""
        tid = validate_tenant_id(tenant_id)
        with _LOCK_POOL.acquire(f"watchlist:{watchlist_id}"):
            owner_id = uuid.uuid4().hex[:12]
            wl = self.store.try_claim_watchlist_poll(watchlist_id, owner_id, tenant_id=tid)
            if wl is None:
                return []
            now_iso = datetime.now(UTC).isoformat()
            created: list[ClipDraftRecord] = []
            last_error: str | None = None
            try:
                items = scout_fn(wl.feed_url, wl.source_type, limit=3)
                for item in items:
                    if self.store.get_watchlist(wl.id, tenant_id=tid) is None:
                        break
                    if self.store.is_watchlist_item_seen(wl.id, item.item_id):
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
                            tenant_id=tid,
                            is_admin=is_admin,
                        )
                    )
                    created.extend(drafts)
                    self.store.mark_watchlist_item_seen(wl.id, item.item_id)
            except Exception as exc:
                last_error = sanitize_error_message(exc, max_len=300)
                raise
            finally:
                self.store.release_watchlist_poll(
                    wl.id,
                    owner_id,
                    last_checked_at=now_iso,
                    last_error=last_error,
                )
            return created

    def poll_due_watchlists(
        self,
        scout_fn: Callable[..., list] = scout_feed,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, int]:
        """Run due active watchlists across all SaaS workspaces (or a specific `tenant_id`) on schedule."""
        now = datetime.now(UTC)
        polled = 0
        made = 0
        watchlists = (
            self.store.list_all_watchlists()
            if tenant_id is None
            else self.store.list_watchlists(tenant_id=tenant_id)
        )
        for wl in watchlists:
            if wl.status != "active":
                continue
            if wl.last_checked_at:
                last = _parse_utc_iso(wl.last_checked_at)
                if last is not None and (now - last) < timedelta(minutes=wl.interval_minutes):
                    continue
            polled += 1
            try:
                if wl.tenant_id == DEFAULT_TENANT_ID:
                    made += len(self.poll_watchlist(wl.id, scout_fn=scout_fn))
                else:
                    made += len(
                        self.poll_watchlist(
                            wl.id,
                            scout_fn=scout_fn,
                            tenant_id=wl.tenant_id,
                            is_admin=False,
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("watchlist %s poll failed: %s", wl.id, sanitize_error_message(exc))
                continue
        return {"polled": polled, "drafts_created": made}


def body_has_srt(req: PipelineRunRequest) -> bool:
    return bool(req.srt_path and req.srt_path.strip())
