"""Phase 8 Content Flywheel (`CM-P8.1`): Pure-Pillow verbatim ASR quote-card carousel PNG generator.

Supports both `1080x1350` (`4:5` social carousel) and `1080x1920` (`9:16` vertical story) formats.
Guarantees:
  - 100% grounded in contiguous `WordTiming` (`WordToken`) slices from `draft.words` (zero invented words).
  - Splits verbatim speech into `3..5` sentence-aligned slides (`1..N` when clip has fewer than 3 sentences).
  - Verified speaker attribution header (`Speaker 1`, `Speaker 1 & Speaker 2`), `[MM:SS–MM:SS]` timestamp pill,
    `k/N` slide counter, and explicit draft watermark (`status="draft"`, `draft_only=True`, `auto_published=False`).
  - Atomic `.partial.<uid>.png` writes inside `ensure_contained_path(output_dir / "flywheel" / draft_id)`.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .captions import (
    FONT_CANDIDATES,
    _load_font,
    _split_long_token,
    _wrap_tokens_by_width,
)
from .models import (
    CardFormatName,
    ClipDraftRecord,
    QuoteCardSlide,
    WordTiming,
    WordToken,
)
from .moments import SentenceSpan, split_into_sentences
from .netguard import ensure_contained_path

SAFE_DRAFT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}\.png$")

CARD_SPECS: dict[CardFormatName, tuple[int, int, str]] = {
    "1080x1350": (1080, 1350, "4:5"),
    "1080x1920": (1080, 1920, "9:16"),
}
_FORMAT_ALIASES: dict[str, CardFormatName] = {
    "1080x1350": "1080x1350",
    "4:5": "1080x1350",
    "1080x1920": "1080x1920",
    "9:16": "1080x1920",
}

REGULAR_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    *FONT_CANDIDATES,
)


class FlywheelError(RuntimeError):
    """Raised when a flywheel precondition (e.g. failed QA or rejected draft) blocks generation."""

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


class FlywheelGroundingError(ValueError):
    """Raised when quote-card or blog tokens deviate from verbatim ASR `WordTiming` grounding."""


def _load_regular_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in REGULAR_FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return _load_font(size)


def validate_safe_draft_id(draft_id: str) -> str:
    raw = draft_id or ""
    if ".." in raw or "/" in raw or "\\" in raw or raw.strip().startswith("."):
        raise PermissionError("draft_id cannot contain path traversal or hidden segments")
    clean = raw.strip()
    if not SAFE_DRAFT_ID.fullmatch(clean):
        raise ValueError("invalid draft_id")
    return clean


def normalize_card_formats(formats: Sequence[str] | None = None) -> list[CardFormatName]:
    """Normalize format selectors (`1080x1350`/`4:5`, `1080x1920`/`9:16`) while rejecting unknown sizes."""
    if formats is None:
        return ["1080x1350", "1080x1920"]
    if isinstance(formats, (str, bytes)):
        formats = [str(formats)]
    out: list[CardFormatName] = []
    for raw in formats:
        key = str(raw or "").strip().lower()
        canonical = _FORMAT_ALIASES.get(key)
        if canonical is None:
            raise ValueError(f"unsupported card format: {raw!r} (expected 1080x1350 or 1080x1920)")
        if canonical not in out:
            out.append(canonical)
    if not out:
        raise ValueError("at least one card format is required")
    return out


def format_mm_ss(ms: int) -> str:
    """Format milliseconds as `MM:SS` (or `HH:MM:SS` when >= 1 hour)."""
    if ms < 0:
        raise FlywheelGroundingError("timestamp must be non-negative")
    total_s = int(ms) // 1000
    minutes, seconds = divmod(total_s, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_timestamp_pill(start_ms: int, end_ms: int) -> str:
    """Format `[MM:SS–MM:SS]` pill strictly from verbatim slide bounds."""
    if start_ms < 0 or end_ms <= start_ms:
        raise FlywheelGroundingError("invalid slide timestamp range")
    return f"[{format_mm_ss(start_ms)}–{format_mm_ss(end_ms)}]"


def format_speaker_label(speakers: Sequence[int]) -> str:
    """Format verified speaker index(es) without inventing unverified human names."""
    if not speakers:
        raise FlywheelGroundingError("slide must have at least one verified speaker")
    labels = [f"Speaker {int(s) + 1}" for s in speakers]
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} & {labels[1]}"
    return ", ".join(labels)


def coerce_word_timings(words: Sequence[WordTiming | dict]) -> list[WordToken]:
    """Validate and coerce `WordTiming` / dict sequence into monotonic verbatim `WordToken`s."""
    if not words:
        raise FlywheelGroundingError("draft words are empty; cannot generate verbatim flywheel assets")
    coerced: list[WordToken] = []
    for idx, item in enumerate(words):
        if isinstance(item, WordToken):
            text, start_ms, end_ms, speaker = item.text, item.start_ms, item.end_ms, item.speaker
        elif isinstance(item, dict):
            if not {"text", "start_ms", "end_ms"}.issubset(item.keys()):
                raise FlywheelGroundingError(f"word[{idx}] is missing required timing keys")
            text = item["text"]
            start_ms = item["start_ms"]
            end_ms = item["end_ms"]
            speaker = item.get("speaker", 0)
        else:
            raise FlywheelGroundingError(f"word[{idx}] must be a WordToken or dict")

        if (
            not isinstance(text, str)
            or not text.strip()
            or " " in text.strip()
            or isinstance(start_ms, bool)
            or isinstance(end_ms, bool)
            or isinstance(speaker, bool)
            or not isinstance(start_ms, int)
            or not isinstance(end_ms, int)
            or not isinstance(speaker, int)
        ):
            raise FlywheelGroundingError(f"word[{idx}] contains invalid text, timestamp, or speaker type")

        clean_text = text.strip()
        if clean_text != text:
            raise FlywheelGroundingError(f"word[{idx}] contains untrimmed whitespace tampering")
        if start_ms < 0 or end_ms <= start_ms or speaker < 0:
            raise FlywheelGroundingError(f"word[{idx}] has out-of-range timestamp or speaker index")
        if coerced and (start_ms < coerced[-1].start_ms or end_ms < coerced[-1].end_ms):
            raise FlywheelGroundingError("word timestamps are non-monotonic")

        coerced.append(WordToken(text=clean_text, start_ms=start_ms, end_ms=end_ms, speaker=speaker))
    return coerced


def verify_words_match_draft_and_transcript(
    draft: ClipDraftRecord,
    words: Sequence[WordToken],
    transcript_words: Sequence[WordTiming | dict] | None = None,
) -> None:
    """Confirm `draft.words` matches `draft.quote_text`, `start_ms`, `end_ms`, `speakers`, and optional run transcript."""
    expected_quote = " ".join(w.text for w in words).strip()
    if (draft.quote_text or "").strip() != expected_quote:
        raise FlywheelGroundingError("draft quote_text does not match verbatim draft.words")
    if draft.start_ms != words[0].start_ms or draft.end_ms != words[-1].end_ms:
        raise FlywheelGroundingError("draft start_ms/end_ms do not match verbatim draft.words bounds")
    expected_speakers = sorted({w.speaker for w in words})
    if sorted(int(s) for s in draft.speakers) != expected_speakers:
        raise FlywheelGroundingError("draft speakers do not match verbatim draft.words speaker attribution")

    if transcript_words is not None:
        src_words = coerce_word_timings(transcript_words)
        n = len(words)
        target = [(w.text, w.start_ms, w.end_ms, w.speaker) for w in words]
        matched = False
        if len(src_words) >= n:
            for i in range(len(src_words) - n + 1):
                if [(sw.text, sw.start_ms, sw.end_ms, sw.speaker) for sw in src_words[i : i + n]] == target:
                    matched = True
                    break
        if not matched:
            raise FlywheelGroundingError("draft.words does not match an exact contiguous slice of source transcript")


def _partition_sentence_spans(
    spans: Sequence[SentenceSpan],
    words: Sequence[WordToken],
    *,
    min_slides: int = 3,
    max_slides: int = 5,
) -> list[tuple[int, int]]:
    """Partition sentence spans into `3..5` balanced contiguous word index ranges (or `1..S` if `S < 3`)."""
    if min_slides < 1 or max_slides < min_slides:
        raise ValueError("invalid slide count bounds")
    s_count = len(spans)
    if s_count == 0:
        raise FlywheelGroundingError("no sentence spans available for carousel")
    if s_count <= max_slides:
        # Covers both S < min_slides (1..2 sentences -> 1..2 slides, zero filler invented) and 3..5 sentences -> 3..5 slides.
        return [(sp.word_start, sp.word_end) for sp in spans]

    # S > max_slides: partition S contiguous sentences into K = max_slides balanced buckets via exact DP.
    k_target = max_slides
    counts = [sp.word_end - sp.word_start + 1 for sp in spans]
    prefix = [0]
    for c in counts:
        prefix.append(prefix[-1] + c)
    ideal = prefix[-1] / float(k_target)

    inf = float("inf")
    dp: list[list[float]] = [[inf] * (k_target + 1) for _ in range(s_count + 1)]
    parent: list[list[int]] = [[0] * (k_target + 1) for _ in range(s_count + 1)]
    dp[0][0] = 0.0

    for i in range(1, s_count + 1):
        for k in range(1, min(i, k_target) + 1):
            for prev in range(k - 1, i):
                if dp[prev][k - 1] == inf:
                    continue
                seg_words = prefix[i] - prefix[prev]
                cost = dp[prev][k - 1] + (seg_words - ideal) ** 2
                if cost < dp[i][k]:
                    dp[i][k] = cost
                    parent[i][k] = prev

    groups: list[tuple[int, int]] = []
    cur = s_count
    for k in range(k_target, 0, -1):
        prev = parent[cur][k]
        groups.append((spans[prev].word_start, spans[cur - 1].word_end))
        cur = prev
    groups.reverse()
    assert groups[0][0] == 0 and groups[-1][1] == len(words) - 1
    return groups


def verify_cards_grounding(
    slides: Sequence[QuoteCardSlide],
    draft_words: Sequence[WordTiming | dict],
    *,
    raise_on_error: bool = True,
) -> bool:
    """Confirm every rendered quote card's tokens, speakers, and timestamps appear contiguously in `draft.words`."""
    try:
        if not slides:
            raise FlywheelGroundingError("slides list is empty")
        words = coerce_word_timings(draft_words)
        by_format: dict[str, list[QuoteCardSlide]] = {}
        for slide in slides:
            if slide.format not in CARD_SPECS:
                raise FlywheelGroundingError(f"invalid card format on slide: {slide.format!r}")
            exp_w, exp_h, exp_aspect = CARD_SPECS[slide.format]
            if (slide.width, slide.height, slide.aspect_ratio) != (exp_w, exp_h, exp_aspect):
                raise FlywheelGroundingError("slide dimensions/aspect do not match format")
            if slide.status != "draft" or slide.draft_only is not True or slide.auto_published is not False:
                raise FlywheelGroundingError("slide violates draft-only / non-auto-published invariant")
            if not SAFE_FILENAME.fullmatch(slide.filename):
                raise FlywheelGroundingError(f"unsafe card filename: {slide.filename!r}")
            by_format.setdefault(slide.format, []).append(slide)

        word_tuples = [(w.text, w.start_ms, w.end_ms, w.speaker) for w in words]

        for fmt_slides in by_format.values():
            ordered = sorted(fmt_slides, key=lambda s: s.slide_index)
            total = len(ordered)
            expected_cursor = 0
            for pos, slide in enumerate(ordered, start=1):
                if slide.slide_index != pos or slide.slide_count != total:
                    raise FlywheelGroundingError("slide numbering is non-contiguous")
                tokens = [t for t in slide.quote_text.split(" ") if t]
                if not tokens or " ".join(tokens) != slide.quote_text:
                    raise FlywheelGroundingError(f"slide {pos} quote_text is empty or has tampered whitespace")

                # Verify contiguous appearance in draft.words both at declared indices and by token/timing identity
                s_idx, e_idx = slide.word_start_idx, slide.word_end_idx
                if s_idx != expected_cursor or e_idx < s_idx or e_idx >= len(words):
                    raise FlywheelGroundingError(f"slide {pos} word index bounds [{s_idx}, {e_idx}] are non-contiguous")
                if e_idx - s_idx + 1 != len(tokens):
                    raise FlywheelGroundingError(f"slide {pos} token count does not match word slice")

                src_slice = words[s_idx : e_idx + 1]
                if [w.text for w in src_slice] != tokens:
                    raise FlywheelGroundingError(f"slide {pos} quote tokens deviate from verbatim ASR words")
                # Redundant contiguous window check across word_tuples
                slice_tuples = [(w.text, w.start_ms, w.end_ms, w.speaker) for w in src_slice]
                if word_tuples[s_idx : e_idx + 1] != slice_tuples:
                    raise FlywheelGroundingError(f"slide {pos} word tuples do not match draft.words")

                if slide.start_ms != src_slice[0].start_ms or slide.end_ms != src_slice[-1].end_ms:
                    raise FlywheelGroundingError(f"slide {pos} timestamps do not match verbatim word bounds")
                expected_speakers = tuple(sorted({w.speaker for w in src_slice}))
                if tuple(slide.speakers) != expected_speakers:
                    raise FlywheelGroundingError(f"slide {pos} speakers do not match verbatim speaker attribution")
                if slide.speaker_label != format_speaker_label(expected_speakers):
                    raise FlywheelGroundingError(f"slide {pos} speaker_label does not match verified speakers")
                if slide.timestamp_pill != format_timestamp_pill(slide.start_ms, slide.end_ms):
                    raise FlywheelGroundingError(f"slide {pos} timestamp_pill does not match verbatim bounds")
                expected_cursor = e_idx + 1

            if expected_cursor != len(words):
                raise FlywheelGroundingError("carousel slides do not cover all verbatim words of the draft")
        return True
    except FlywheelGroundingError:
        if raise_on_error:
            raise
        return False


def _fit_quote_lines(
    draw: ImageDraw.ImageDraw,
    tokens: Sequence[str],
    max_w: float,
    max_h: float,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, int, list[list[str]]]:
    """Select the largest crisp studio font size that fits 100% of verbatim slide tokens without truncation."""
    for size in (58, 50, 44, 38, 33, 28, 24, 20, 17, 14):
        font = _load_font(size)
        lines = _wrap_tokens_by_width(draw, tokens, font, max_w, allow_split=(size <= 20))
        if lines is None:
            continue
        line_h = max(22, round(size * 1.38))
        if len(lines) * line_h <= max_h or size == 14:
            return font, line_h, lines
    font = _load_font(14)
    lines = _wrap_tokens_by_width(draw, tokens, font, max_w, allow_split=True) or [list(tokens)]
    return font, 20, lines


def _truncate_meta_line(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_w: float,
) -> str:
    clean = " ".join((text or "").split()).strip()
    if not clean or draw.textlength(clean, font=font) <= max_w:
        return clean
    parts = _split_long_token(draw, clean, font, max(40.0, max_w - draw.textlength("…", font=font)))
    return (parts[0].rstrip() if parts else "") + "…"


def _render_slide_image(
    slide: QuoteCardSlide,
    *,
    source_title: str,
    hashtags: str,
) -> Image.Image:
    """Render one studio quote-card PNG (`1080x1350` or `1080x1920`) using pure Pillow."""
    w, h = slide.width, slide.height
    is_vertical = h >= 1800
    img = Image.new("RGB", (w, h), (11, 14, 23))
    draw = ImageDraw.Draw(img)

    pad_x = 64
    pad_y = 110 if is_vertical else 68
    card_box = [pad_x, pad_y, w - pad_x, h - pad_y]
    draw.rounded_rectangle(card_box, radius=36, fill=(19, 25, 41), outline=(42, 55, 86), width=3)

    # Top accent bar inside card
    accent_y = pad_y + 28
    draw.rounded_rectangle([pad_x + 48, accent_y, pad_x + 208, accent_y + 8], radius=4, fill=(56, 189, 248))

    # Header row: Speaker pill + [MM:SS–MM:SS] pill on left, slide counter k/N on right
    header_y = accent_y + 34
    meta_font = _load_font(26)
    mono_font = _load_regular_font(25)

    spk_text = slide.speaker_label.upper()
    spk_w = draw.textlength(spk_text, font=meta_font)
    spk_box = [pad_x + 48, header_y, pad_x + 48 + spk_w + 36, header_y + 52]
    draw.rounded_rectangle(spk_box, radius=26, fill=(28, 42, 68), outline=(56, 189, 248), width=2)
    draw.text((spk_box[0] + 18, header_y + 11), spk_text, font=meta_font, fill=(186, 230, 253))

    ts_text = slide.timestamp_pill
    ts_w = draw.textlength(ts_text, font=mono_font)
    ts_x = spk_box[2] + 16
    ts_box = [ts_x, header_y, ts_x + ts_w + 32, header_y + 52]
    draw.rounded_rectangle(ts_box, radius=26, fill=(26, 33, 52), outline=(64, 79, 115), width=2)
    draw.text((ts_x + 16, header_y + 12), ts_text, font=mono_font, fill=(226, 232, 240))

    counter_text = f"{slide.slide_index}/{slide.slide_count}"
    cnt_w = draw.textlength(counter_text, font=meta_font)
    cnt_box = [w - pad_x - 48 - cnt_w - 36, header_y, w - pad_x - 48, header_y + 52]
    draw.rounded_rectangle(cnt_box, radius=26, fill=(31, 41, 64), outline=(71, 85, 119), width=2)
    draw.text((cnt_box[0] + 18, header_y + 11), counter_text, font=meta_font, fill=(250, 204, 21))

    # Decorative quotation mark
    quote_mark_font = _load_font(96)
    quote_top_y = header_y + (98 if is_vertical else 76)
    draw.text((pad_x + 48, quote_top_y - 24), "“", font=quote_mark_font, fill=(56, 189, 248))

    # Verbatim quote body
    footer_top_y = h - pad_y - (188 if is_vertical else 164)
    body_top = quote_top_y + 64
    body_max_h = max(240.0, float(footer_top_y - body_top - 32))
    body_max_w = float(w - 2 * (pad_x + 56))
    tokens = slide.quote_text.split(" ")
    q_font, line_h, lines = _fit_quote_lines(draw, tokens, body_max_w, body_max_h)

    total_text_h = len(lines) * line_h
    start_y = body_top + max(0.0, (body_max_h - total_text_h) / 2.0)
    for row_idx, row_tokens in enumerate(lines):
        line_str = " ".join(row_tokens)
        y = start_y + row_idx * line_h
        draw.text((pad_x + 56, y), line_str, font=q_font, fill=(248, 250, 252))

    # Divider + Source/Hashtags + Draft Watermark Footer
    draw.line([pad_x + 48, footer_top_y, w - pad_x - 48, footer_top_y], fill=(42, 55, 86), width=2)

    sub_font = _load_regular_font(24)
    tag_font = _load_font(23)
    src_line = _truncate_meta_line(draw, source_title or "Verbatim Clip Draft", sub_font, body_max_w)
    draw.text((pad_x + 48, footer_top_y + 22), src_line, font=sub_font, fill=(148, 163, 184))

    if hashtags:
        tag_line = _truncate_meta_line(draw, hashtags, tag_font, body_max_w)
        draw.text((pad_x + 48, footer_top_y + 58), tag_line, font=tag_font, fill=(56, 189, 248))

    watermark = f"DRAFT ONLY • VERBATIM ASR • {slide.aspect_ratio} • NOT AUTO-PUBLISHED"
    wm_font = _load_font(20)
    wm_line = _truncate_meta_line(draw, watermark, wm_font, body_max_w)
    draw.text((pad_x + 48, footer_top_y + 102), wm_line, font=wm_font, fill=(250, 204, 21))

    return img


def generate_quote_cards(
    draft: ClipDraftRecord,
    output_dir: str | Path,
    *,
    formats: Sequence[str] | None = None,
    transcript_words: Sequence[WordTiming | dict] | None = None,
    min_slides: int = 3,
    max_slides: int = 5,
) -> list[QuoteCardSlide]:
    """Generate verbatim ASR quote-card PNG carousels (`1080x1350` &/or `1080x1920`) atomically on disk."""
    safe_id = validate_safe_draft_id(draft.id)
    chosen_formats = normalize_card_formats(formats)
    words = coerce_word_timings(draft.words)
    verify_words_match_draft_and_transcript(draft, words, transcript_words=transcript_words)

    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    flywheel_dir = ensure_contained_path(out_root / "flywheel" / safe_id, out_root)
    flywheel_dir.mkdir(parents=True, exist_ok=True)

    spans = split_into_sentences(words)
    ranges = _partition_sentence_spans(spans, words, min_slides=min_slides, max_slides=max_slides)
    slide_count = len(ranges)

    planned: list[QuoteCardSlide] = []
    for fmt in chosen_formats:
        width, height, aspect = CARD_SPECS[fmt]
        for idx, (w_start, w_end) in enumerate(ranges, start=1):
            slice_words = words[w_start : w_end + 1]
            quote_text = " ".join(w.text for w in slice_words)
            start_ms = slice_words[0].start_ms
            end_ms = slice_words[-1].end_ms
            speakers = tuple(sorted({w.speaker for w in slice_words}))
            speaker_label = format_speaker_label(speakers)
            ts_pill = format_timestamp_pill(start_ms, end_ms)
            filename = f"card_{fmt}_{idx:02d}.png"
            if not SAFE_FILENAME.fullmatch(filename):
                raise ValueError(f"generated unsafe filename: {filename!r}")
            final_png = ensure_contained_path(flywheel_dir / filename, flywheel_dir)
            planned.append(
                QuoteCardSlide(
                    slide_index=idx,
                    slide_count=slide_count,
                    format=fmt,
                    aspect_ratio=aspect,  # type: ignore[arg-type]
                    width=width,
                    height=height,
                    quote_text=quote_text,
                    word_start_idx=w_start,
                    word_end_idx=w_end,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    speakers=speakers,
                    speaker_label=speaker_label,
                    timestamp_pill=ts_pill,
                    filename=filename,
                    path=str(final_png),
                    status="draft",
                    draft_only=True,
                    auto_published=False,
                )
            )

    # Anti-hallucination check BEFORE touching disk
    verify_cards_grounding(planned, words, raise_on_error=True)

    written_names_by_fmt: dict[str, set[str]] = {fmt: set() for fmt in chosen_formats}
    for slide in planned:
        final_png = ensure_contained_path(Path(slide.path), flywheel_dir)
        if final_png.is_symlink():
            raise PermissionError("refusing to overwrite symlink in flywheel directory")
        uid = uuid.uuid4().hex[:8]
        stem = final_png.stem
        tmp_png = ensure_contained_path(flywheel_dir / f".{stem}.partial.{uid}.png", flywheel_dir)
        try:
            img = _render_slide_image(slide, source_title=draft.source_title, hashtags=draft.hashtags)
            img.save(tmp_png, format="PNG")
            tmp_png.replace(final_png)
            written_names_by_fmt[slide.format].add(slide.filename)
        finally:
            tmp_png.unlink(missing_ok=True)

    # Remove stale higher-numbered slides from earlier runs of the same format
    for fmt, keep_names in written_names_by_fmt.items():
        for existing in flywheel_dir.glob(f"card_{fmt}_*.png"):
            if existing.name not in keep_names and not existing.is_symlink():
                existing.unlink(missing_ok=True)

    return planned
