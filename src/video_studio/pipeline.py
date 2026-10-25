"""Topic -> script -> media -> narration -> captions -> timeline -> MP4.

Every stage writes its result into the job directory atomically. A re-run skips
stages whose output already exists, so retries resume instead of starting over.
"""

import hashlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from video_studio.audio import GAP_MS, concat_wavs, wav_duration_ms
from video_studio.captions import Cue, cues_for_sentence, merge_short, to_srt
from video_studio.config import Settings
from video_studio.effects import load_library, plan_effects
from video_studio.providers.base import MediaProvider, ProviderError, Script, ScriptProvider, TTSProvider
from video_studio.render import RenderError, render, verify_output
from video_studio.templates import DEFAULT_TEMPLATE, Template, get_template
from video_studio.timeline import Asset, AudioClip, Caption, Effects, Timeline, VisualClip

log = logging.getLogger(__name__)

TAIL_MS = 600
STAGES = ("script", "media", "narration", "timeline", "render")
# Share of total wall time each stage takes on a typical offline run; used only for the progress bar.
STAGE_WEIGHTS = {"script": 0.02, "media": 0.08, "narration": 0.12, "timeline": 0.01, "render": 0.77}


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class Providers:
    script: ScriptProvider
    media: MediaProvider
    tts: TTSProvider


def build_providers(settings: Settings, template: Template | None = None) -> Providers:
    from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider

    if settings.script_provider == "openrouter":
        from video_studio.providers.openrouter_script import OpenRouterScriptProvider

        if not settings.openrouter_api_key:
            raise ProviderError("VS_OPENROUTER_API_KEY is not set", retryable=False)
        script: ScriptProvider = OpenRouterScriptProvider(settings.openrouter_api_key, settings.openrouter_model)
    else:
        script = DeterministicScriptProvider()
    if settings.media_provider == "pexels":
        from video_studio.providers.pexels import PexelsMediaProvider

        if not settings.pexels_api_key:
            raise ProviderError("VS_PEXELS_API_KEY is not set", retryable=False)
        media: MediaProvider = PexelsMediaProvider(settings.pexels_api_key)
    elif settings.media_provider == "fal":
        media = _fal_media(settings)
    else:
        media = ProceduralMediaProvider()
    wpm = (template or get_template(DEFAULT_TEMPLATE)).tts_words_per_minute
    if settings.tts_provider == "kokoro":
        import shlex

        from video_studio.providers.kokoro_proc import KokoroProcessTTS

        # Kokoro's natural pace is about 165 wpm; templates express pace in wpm.
        tts: TTSProvider = KokoroProcessTTS(
            shlex.split(settings.kokoro_command),
            settings.kokoro_model.resolve(),
            settings.kokoro_voices.resolve(),
            voice=settings.kokoro_voice,
            speed=round(wpm / 165, 3),
        )
    else:
        tts = EspeakTTS(words_per_minute=wpm)
    return Providers(script=script, media=media, tts=tts)


def _fal_media(settings: Settings) -> MediaProvider:
    from video_studio.providers.fal import (
        CostBudget,
        FalClient,
        FalImageProvider,
        FallbackMediaProvider,
        FalVideoProvider,
    )
    from video_studio.providers.offline import ProceduralMediaProvider

    if not settings.fal_api_key:
        raise ProviderError("VS_FAL_API_KEY is not set", retryable=False)
    # One budget per job: build_providers runs once per pipeline run.
    client, budget = FalClient(settings.fal_api_key), CostBudget(settings.fal_max_usd_per_job)
    if settings.pexels_api_key:
        from video_studio.providers.pexels import PexelsMediaProvider

        free: MediaProvider = PexelsMediaProvider(settings.pexels_api_key)
    else:
        free = ProceduralMediaProvider()
    # A fal failure or an exhausted budget degrades to free stock footage instead of failing the job.
    image = FallbackMediaProvider(FalImageProvider(client, budget, settings.fal_image_model), free)
    if settings.fal_video_scenes == 0:
        return image
    video = FalVideoProvider(client, budget, image, settings.fal_video_scenes, settings.fal_video_model)
    return FallbackMediaProvider(video, image)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)


def plan_timeline(
    script: Script,
    media: list[dict],
    narration_rel: str,
    narration_sha: str,
    spans: list[tuple[int, int]],
    width: int = 1080,
    height: int = 1920,
    template: Template | None = None,
    cues: list[Cue] | None = None,
    effects: Effects | None = None,
) -> Timeline:
    """Pure function: one scene per sentence, visuals tile the timeline, captions follow speech."""
    if len(spans) != len(script.sentences) or len(media) != len(spans):
        raise ValueError("script, media and narration spans must align")
    template = template or get_template(DEFAULT_TEMPLATE)
    narration_ms = spans[-1][0] + spans[-1][1]
    duration = narration_ms + template.tail_ms
    assets = [
        Asset(
            id="narration",
            kind="audio",
            path=narration_rel,
            sha256=narration_sha,
            provenance={"source": "tts", "license": "generated"},
        )
    ]
    items: list = [AudioClip(asset_id="narration", start_ms=0, duration_ms=narration_ms)]
    for i, (m, (start, _)) in enumerate(zip(media, spans, strict=True)):
        aid = f"visual_{i:02d}"
        assets.append(Asset(id=aid, kind=m["kind"], path=m["path"], sha256=m["sha256"], provenance=m["provenance"]))
        v_start = 0 if i == 0 else start
        v_end = spans[i + 1][0] if i + 1 < len(spans) else duration
        items.append(
            VisualClip(
                asset_id=aid,
                start_ms=v_start,
                duration_ms=v_end - v_start,
                motion=template.motion_pattern[i % len(template.motion_pattern)],
            )
        )
    if cues is None:
        cues = []
        for sentence, (start, dur) in zip(script.sentences, spans, strict=True):
            cues.extend(cues_for_sentence(sentence, start, dur, template.words_per_caption))
        cues = merge_short(cues)
    for c in cues:
        items.append(Caption(text=c.text, start_ms=c.start_ms, duration_ms=c.duration_ms))
    return Timeline(
        width=width,
        height=height,
        duration_ms=duration,
        assets=assets,
        items=items,
        caption_style=template.caption_style,
        effects=effects,
    )


def plan_job_effects(
    template: Template | None, settings: Settings, seed: str, spans: list[tuple[int, int]]
) -> Effects | None:
    """The template's effects for this job, or None when effects are off or the template has none.

    Scene cuts sit where each sentence after the first starts (see plan_timeline)."""
    template = template or get_template(DEFAULT_TEMPLATE)
    if template.effects is None or settings.effects_dir is None:
        return None
    library = load_library(settings.effects_dir)
    duration = spans[-1][0] + spans[-1][1] + template.tail_ms
    return plan_effects(template.effects, library, seed, [start for start, _ in spans[1:]], duration)


_ALIGNERS: dict[str, object] = {}


def _aligned_cues(
    job_dir: Path, narration: Path, script: Script, spans: list, settings: Settings, template: Template | None
) -> list[Cue]:
    """Word-timed cues from the narration audio; recognised words are cached in words.json for resumes."""
    from video_studio.align import WhisperAligner, Word, align_cues

    words_path = job_dir / "words.json"
    if words_path.exists():
        words = [Word(**w) for w in json.loads(words_path.read_text())]
    else:
        aligner = _ALIGNERS.setdefault(settings.whisper_model, WhisperAligner(model_size=settings.whisper_model))
        words = aligner.words(narration)
        _write_json(words_path, [w.__dict__ for w in words])
    bounds = [(start, start + dur) for start, dur in spans]
    max_words = (template or get_template(DEFAULT_TEMPLATE)).words_per_caption
    return align_cues(script.sentences, bounds, words, max_words)


def run_pipeline(
    topic: str,
    job_dir: Path,
    providers: Providers,
    settings: Settings,
    on_stage: Callable[[str], None] = lambda _s: None,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_progress: Callable[[float, str], None] = lambda _f, _d: None,
    template: Template | None = None,
    max_duration_ms: int | None = None,
    seed: str | None = None,
) -> dict:
    """Run (or resume) every stage. `seed` picks this job's effects; it defaults to the job directory name
    (the job id), so a job keeps its look across retries while different jobs vary."""
    job_dir.mkdir(parents=True, exist_ok=True)
    done_before = {s: sum(STAGE_WEIGHTS[x] for x in STAGES[: STAGES.index(s)]) for s in STAGES}

    def report(stage: str, fraction: float, detail: str) -> None:
        on_progress(round(done_before[stage] + STAGE_WEIGHTS[stage] * fraction, 4), f"{stage}: {detail}")

    def checkpoint(stage: str) -> None:
        if is_cancelled():
            raise Cancelled(stage)
        on_stage(stage)
        report(stage, 0.0, "started")

    checkpoint("script")
    script_path = job_dir / "script.json"
    if not script_path.exists():
        s = providers.script.generate(topic)
        _write_json(script_path, {**asdict(s), "provider": providers.script.name})
    raw = json.loads(script_path.read_text())
    script = Script(title=raw["title"], sentences=raw["sentences"], search_terms=raw["search_terms"])

    checkpoint("media")
    media_path = job_dir / "media.json"
    if not media_path.exists():
        terms = script.search_terms or [script.title]
        media = []
        for i in range(len(script.sentences)):
            report("media", i / len(script.sentences), f"visual {i + 1}/{len(script.sentences)}")
            r = providers.media.fetch(terms[i % len(terms)], i, job_dir / "media", 1080, 1920)
            media.append(
                {
                    "path": str(r.path.relative_to(job_dir)),
                    "kind": r.kind,
                    "sha256": _sha256(r.path),
                    "provenance": r.provenance.model_dump(exclude_none=True),
                }
            )
        _write_json(media_path, media)
    media = json.loads(media_path.read_text())

    checkpoint("narration")
    narr_meta = job_dir / "narration.json"
    narration = job_dir / "audio" / "narration.wav"
    if not narr_meta.exists():
        tail = (template or get_template(DEFAULT_TEMPLATE)).tail_ms
        parts: list[Path] = []
        total = 0
        for i, s in enumerate(script.sentences):
            report("narration", i / len(script.sentences), f"line {i + 1}/{len(script.sentences)}")
            part = providers.tts.synthesize(s, job_dir / "audio" / f"line_{i:02d}.wav")
            dur = wav_duration_ms(part)
            if dur <= 0:
                raise ProviderError(f"TTS produced empty audio for {part.name}", retryable=True)
            projected = total + (GAP_MS if parts else 0) + dur
            # Always keep the first sentence; stop before a sentence that would push past the plan's length.
            if max_duration_ms is not None and parts and projected + tail > max_duration_ms:
                script = Script(title=script.title, sentences=script.sentences[:i], search_terms=script.search_terms)
                _write_json(script_path, {**raw, "sentences": script.sentences, "truncated_to_ms": max_duration_ms})
                media = media[:i]
                _write_json(media_path, media)
                break
            parts.append(part)
            total = projected
        spans = concat_wavs(parts, narration)
        _write_json(narr_meta, {"spans": spans, "sha256": _sha256(narration), "provider": providers.tts.name})
    narr = json.loads(narr_meta.read_text())

    checkpoint("timeline")
    tl_path = job_dir / "timeline.json"
    if not tl_path.exists():
        spans = [tuple(s) for s in narr["spans"]]
        cues = None
        if settings.caption_timing == "whisper":
            cues = _aligned_cues(job_dir, narration, script, spans, settings, template)
        effects = plan_job_effects(template, settings, seed or job_dir.name, spans)
        tl = plan_timeline(
            script,
            media,
            str(narration.relative_to(job_dir)),
            narr["sha256"],
            spans,
            template=template,
            cues=cues,
            effects=effects,
        )
        _write_json(tl_path, tl.model_dump(mode="json"))
    tl = Timeline.model_validate_json(tl_path.read_text())

    checkpoint("render")
    out = job_dir / "output.mp4"
    srt = job_dir / "captions.srt"
    if not out.exists():

        def render_timeline(tl: Timeline) -> None:
            render(
                tl,
                job_dir,
                job_dir / "work",
                out,
                timeout_s=settings.render_timeout_s,
                progress=lambda f, d: report("render", f, d),
                effects_root=settings.effects_dir,
            )

        try:
            render_timeline(tl)
        except RenderError as exc:
            if tl.effects is None:
                raise
            # A pack file that passes the size/checksum checks can still be unreadable to ffmpeg. Effects are
            # optional, so drop them for good (a retry reads timeline.json and must not hit the same file).
            log.warning("effects: render failed with effects (%s); re-rendering without them", str(exc)[-300:])
            tl = Timeline.model_validate({**tl.model_dump(mode="json"), "effects": None})
            _write_json(tl_path, tl.model_dump(mode="json"))
            render_timeline(tl)
    srt.write_text(to_srt([Cue(c.text, c.start_ms, c.duration_ms) for c in tl.captions()]))
    summary = verify_output(out, tl)
    summary.update(
        {"sha256": _sha256(out), "captions": len(tl.captions()), "scenes": len(tl.visuals()), "title": script.title}
    )
    _write_json(job_dir / "verify.json", summary)
    on_progress(1.0, "verified")
    return summary
