"""One-command local video cleanup & enhancement pipeline (G81).

Combines Video Studio's ``caption_pipeline`` (silence/filler trimming, emphasis zoom, reframing,
and captions) with ``emoji_sfx`` (paired keyword emoji overlays and procedural SFX mixing) in a
single local entrypoint. Reuses output-timed word timestamps from ``captions.json`` so emoji and
SFX cues remain perfectly synchronized after silence and filler cuts.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from video_studio import caption_styles as cs
from video_studio import edit_ops as eo
from video_studio.caption_pipeline import CaptionOptions, Transcriber, run_caption_pipeline
from video_studio.config import Settings, get_settings
from video_studio.emoji_sfx import (
    EmojiSfxResult,
    _atomic_output,
    _atomic_publish,
    _check_output,
    enhance_video_emoji_sfx,
    normalize_words,
    validate_output_container,
)
from video_studio.ingest import FAMILY_DEMUXERS, sniff

SilencePace = Literal["natural", "fast", "extra_fast"]
ZoomStyle = Literal["smooth", "linear", "expo", "crash", "pulse", "drift"]

_SILENCE_ALIASES: dict[str, SilencePace] = {
    "normal": "natural",
    "natural": "natural",
    "fast": "fast",
    "extra_fast": "extra_fast",
    "extra-fast": "extra_fast",
}


class LocalEnhanceOptions(BaseModel):
    """Combined switches for one-command local cleanup + enhancement."""

    model_config = ConfigDict(extra="forbid")

    remove_silences: bool = True
    silence_pace: SilencePace | None = "natural"
    remove_fillers: bool = True
    zoom: bool = True
    zoom_style: ZoomStyle = "smooth"
    style: str = cs.DEFAULT_STYLE
    aspect: str = "original"
    hook_title: bool = False
    hook_text: str | None = None
    language: str | None = None
    emojis: bool = True
    sfx: bool = True
    max_emojis: int = Field(default=20, ge=0, le=100)
    max_sfx: int = Field(default=15, ge=0, le=100)
    sfx_volume: float = Field(default=0.6, ge=0.05, le=1.0)

    @field_validator("silence_pace", mode="before")
    @classmethod
    def _normalize_silence_pace(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            key = v.strip().lower()
            if key in _SILENCE_ALIASES:
                return _SILENCE_ALIASES[key]
        return v

    def to_caption_options(self) -> CaptionOptions:
        return CaptionOptions(
            style=self.style,
            remove_silences=self.remove_silences,
            silence_pace=self.silence_pace if self.remove_silences else None,
            remove_fillers=self.remove_fillers,
            zoom=self.zoom,
            zoom_style=self.zoom_style,
            hook_title=self.hook_title,
            hook_text=self.hook_text,
            language=self.language,
            aspect=self.aspect,
        )


@dataclass(frozen=True)
class LocalEnhanceResult:
    """Summary of the full local enhance pass."""

    output_path: Path
    pipeline_result: dict[str, Any]
    emoji_sfx_result: EmojiSfxResult | None
    width: int
    height: int
    duration_ms: int
    has_audio: bool
    applied_caption_emojis: int = 0

    @property
    def total_applied_emojis(self) -> int:
        overlay_emojis = self.emoji_sfx_result.applied_emojis if self.emoji_sfx_result else 0
        return self.applied_caption_emojis + overlay_emojis


def load_timestamps_file(path: Path | str) -> list[eo.Word]:
    """Load word timestamps from a JSON file (flat list or ``{"words": [...]}`` wrapper)."""
    ts_path = Path(path)
    if not ts_path.is_file():
        raise FileNotFoundError(f"Timestamps file not found: {ts_path}")
    data = json.loads(ts_path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        raw_words = data
    elif isinstance(data, Mapping):
        raw_words = data.get("words") or data.get("word_timestamps") or []
    else:
        raise ValueError("timestamps JSON must be a list or an object with a 'words' list")
    return normalize_words(raw_words)


def _extract_output_words(job_dir: Path) -> list[eo.Word]:
    """Read output-timed words from ``captions.json`` written by ``caption_pipeline``."""
    plan_path = job_dir / "captions.json"
    if not plan_path.is_file():
        return []
    data = json.loads(plan_path.read_text(encoding="utf-8"))
    words: list[eo.Word] = []
    for page in data.get("pages") or []:
        for w in page.get("words") or []:
            words.append(eo.Word(**w))
    return words


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_local_enhance(
    input_video: Path | str,
    output_path: Path | str,
    *,
    overwrite: bool = False,
    options: LocalEnhanceOptions | None = None,
    timestamps: Path | str | Sequence[eo.Word | Mapping[str, Any]] | None = None,
    transcriber: Transcriber | None = None,
    work_dir: Path | None = None,
    settings: Settings | None = None,
) -> LocalEnhanceResult:
    """Run local cleanup, captions and paired emoji/SFX. A caller-supplied work directory must be empty.

    Set `overwrite` to replace an existing output. The source video is always protected.
    """
    src = Path(input_video)
    dst = validate_output_container(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Video file not found: {src}")
    _check_output(src, dst, overwrite)

    opts = options or LocalEnhanceOptions()
    cfg = settings or get_settings()

    # Build an offline transcriber if the caller supplied word timestamps directly or via JSON file
    resolved_transcriber = transcriber
    if resolved_transcriber is None and timestamps is not None:
        supplied_words = (
            load_timestamps_file(timestamps) if isinstance(timestamps, (str, Path)) else normalize_words(timestamps)
        )
        lang_hint = opts.language or "en"

        def _supplied_transcriber(
            _wav: Path, _language: str | None, _keep_fillers: bool
        ) -> tuple[list[eo.Word], str | None]:
            return list(supplied_words), _language or lang_hint

        resolved_transcriber = _supplied_transcriber

    managed_tmp: tempfile.TemporaryDirectory[str] | None = None
    claim = None
    if work_dir is None:
        managed_tmp = tempfile.TemporaryDirectory(prefix="vs_local_enhance_")
        job_dir = Path(managed_tmp.name)
    else:
        job_dir = Path(work_dir)
        job_dir.mkdir(parents=True, exist_ok=True)
        claim = job_dir / ".enhance.lock"
        try:
            claim.touch(exist_ok=False)
        except FileExistsError as exc:
            raise ValueError("enhance requires an empty work directory") from exc

    try:
        if claim is not None and any(path != claim for path in job_dir.iterdir()):
            raise ValueError("enhance requires an empty work directory")
        disable_caption_emojis = (not opts.emojis) or (opts.max_emojis <= 0)
        pipeline_result = run_caption_pipeline(
            source=src,
            container=FAMILY_DEMUXERS[sniff(src)],
            source_sha=_sha256_file(src),
            job_dir=job_dir,
            settings=cfg,
            options=opts.to_caption_options(),
            transcriber=resolved_transcriber,
            emojis=False if disable_caption_emojis else None,
            max_emojis=0 if disable_caption_emojis else opts.max_emojis,
        )
        staged_video = job_dir / "output.mp4"
        out_words = _extract_output_words(job_dir)
        caption_emojis = int(pipeline_result.get("applied_caption_emojis") or 0)
        remaining_emojis = max(0, opts.max_emojis - caption_emojis) if opts.emojis else 0
        run_overlay_emojis = opts.emojis and remaining_emojis > 0

        emoji_sfx_result: EmojiSfxResult | None = None
        if (run_overlay_emojis or opts.sfx) and out_words:
            with _atomic_output(src, dst, overwrite) as tmp:
                overlay = enhance_video_emoji_sfx(
                    staged_video,
                    out_words,
                    tmp,
                    overwrite=True,
                    emojis=run_overlay_emojis,
                    sfx=opts.sfx,
                    max_emojis=remaining_emojis,
                    max_sfx=opts.max_sfx,
                    sfx_volume=opts.sfx_volume,
                    timeout_s=cfg.render_timeout_s,
                )
            emoji_sfx_result = replace(overlay, output_path=dst)
            width = emoji_sfx_result.width
            height = emoji_sfx_result.height
            duration_ms = emoji_sfx_result.duration_ms
            has_audio = emoji_sfx_result.has_audio
        else:
            _atomic_publish(staged_video, dst, src=src, overwrite=overwrite)
            width = int(pipeline_result.get("width") or 0)
            height = int(pipeline_result.get("height") or 0)
            duration_ms = int(pipeline_result.get("duration_ms") or 0)
            has_audio = True

        return LocalEnhanceResult(
            output_path=dst,
            pipeline_result=pipeline_result,
            emoji_sfx_result=emoji_sfx_result,
            width=width,
            height=height,
            duration_ms=duration_ms,
            has_audio=has_audio,
            applied_caption_emojis=caption_emojis,
        )
    finally:
        if claim is not None:
            claim.unlink()
        if managed_tmp is not None:
            managed_tmp.cleanup()


__all__ = [
    "LocalEnhanceOptions",
    "LocalEnhanceResult",
    "load_timestamps_file",
    "run_local_enhance",
]
