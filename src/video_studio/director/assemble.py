"""Assembly (timeline + effects + ducked music -> MP4), final QA, publish.

Final QA measures the file (loudness, black and frozen picture), checks caption overlaps, compares a transcript
of the finished audio with the script (when Whisper is installed) and has a vision model score sampled frames. A
failed final QA re-runs assembly once with the fixes it can make (narration gain, caption box).
"""

import hashlib
import json
import logging
import math
import re
import shutil
import subprocess
from pathlib import Path

from video_studio.director import generated_images, prompts
from video_studio.director.context import Ctx, checked, judged
from video_studio.director.duration import DEFAULT_MAX_S
from video_studio.director.llm import CapReached
from video_studio.director.measure import Stretch, measure, sample_frames
from video_studio.director.models import (
    Assembly,
    AssetSet,
    Brief,
    FinalQA,
    FinalReview,
    GateResult,
    Published,
    ShotList,
    Timing,
    Voice,
)
from video_studio.director.review_batches import review_scene_batches
from video_studio.effects import (
    EffectsSpec,
    load_library,
    plan_bundled_audio_effects,
    plan_effects,
    supplement_missing_audio_effects,
)
from video_studio.providers.base import ProviderError
from video_studio.render import RenderError, render, verify_output
from video_studio.timeline import Asset, AudioClip, Caption, Card, Provenance, Timeline, VisualClip

log = logging.getLogger(__name__)

HOOK_TEXT_MS = 2500
MUSIC = ["music-dark-meditations"]
MUSIC_GAIN_DB = -22.0
# Whisper mishears drug and brand names ("Ozempic" -> "Ozenpik"): a medical script with every line spoken
# measured 24 % word error rate. What the check exists for is lost audio, so a line counts as heard when half its
# words are in the transcript, and the error rate is only a backstop.
MAX_WER = 0.35
HEARD_SHARE = 0.5
# Final QA is the safety net against broken or unrelated output; quality is gated where it is decided (hook,
# critic, per-shot vision). The frame judge compresses scores into about 4-7 and gave the same octopus cut 6.5
# and 6.0 on two runs, so a bar near 6.5 is a coin toss; the one-shot octopus video with no octopus scored 4.5.
FINAL_THRESHOLD = 5.0
UNRELATED_FRAME = 2.0  # a frame scored at or below this for matching the narration fails the video
QA_FRAMES = 8
CAMERA = {"push in": "zoom_in", "pull out": "zoom_out", "static": "none"}


def _motion(camera: str, fallback: str) -> str:
    cam = camera.strip().lower()
    for key, motion in CAMERA.items():
        if key in cam:
            return motion
    return fallback


def _still_motion(motion: str, kind: str, index: int) -> str:
    if kind == "image" and motion == "none":
        return "zoom_in" if index % 2 == 0 else "zoom_out"
    return motion


def effects_spec(ctx: Ctx) -> EffectsSpec | None:
    """The template's effects, plus a ducked music bed when the template has none (VS_DIRECTOR_MUSIC=auto)."""
    spec = ctx.template.effects
    if ctx.settings.director_music == "auto" and (spec is None or not spec.music):
        spec = (spec or EffectsSpec()).model_copy(update={"music": MUSIC, "music_gain_db": MUSIC_GAIN_DB, "duck": True})
    return spec


def _overlay(ctx: Ctx, where: str, text: str, claims: list[str], dropped: list[str]) -> str:
    """The overlay text, or "" when a researched video's fact-check rules reject it: it is dropped, never shown."""
    from video_studio.director.script import shown_text_problems

    problems = shown_text_problems(ctx, where, text, claims)
    if problems:
        log.warning("director: on-screen text dropped: %s", "; ".join(problems))
        dropped += problems
        return ""
    return text


def build_timeline(ctx: Ctx, gain_db: float, caption_box: bool, dropped: list[str] | None = None) -> Timeline:
    from video_studio.director.script import title_problems
    from video_studio.director.shots import final_script

    dropped = [] if dropped is None else dropped
    script = final_script(ctx)

    voice: Voice = ctx.artifacts["voice"]  # type: ignore[assignment]
    timing: Timing = ctx.artifacts["timing"]  # type: ignore[assignment]
    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    assets: AssetSet = ctx.artifacts["vision"]  # type: ignore[assignment]
    by_shot = {s.id: s for s in shots.shots}
    chosen = {c.shot: c for c in assets.choices if c.candidate is not None}
    narration_ms = voice.lines[-1].start_ms + voice.lines[-1].duration_ms
    items: list = [AudioClip(asset_id="narration", start_ms=0, duration_ms=narration_ms, gain_db=gain_db)]
    tl_assets = [
        Asset(
            id="narration",
            kind="audio",
            path=voice.file,
            sha256=voice.sha256,
            provenance=Provenance(
                source="tts",
                license="generated",
                engine=voice.engine or ctx.settings.tts_provider,
                voice=voice.voice if ctx.settings.tts_provider == "kokoro" else None,
                speed=voice.speed,
            ),
        )
    ]
    for i, t in enumerate(timing.shots):
        c = chosen[t.shot]
        cand = c.candidate
        assert cand is not None and c.file and c.sha256
        aid = f"visual_{i:02d}"
        tl_assets.append(
            Asset(
                id=aid,
                kind=cand.kind,
                path=c.file,
                sha256=c.sha256,
                provenance=Provenance(
                    source=cand.source,
                    license=cand.license or "unknown",
                    url=cand.page,
                    author=cand.author,
                    engine=ctx.settings.openrouter_image_model if generated_images.required(ctx) else None,
                    model=cand.model,
                    visual_style=cand.visual_style,
                    quality_tier=cand.quality_tier,
                    fallback_from=cand.fallback_from,
                    fallback_reason=cand.fallback_reason,
                    qa_score=c.score if c.score is not None else cand.qa_score,
                    qa_method="director_vision" if c.score is not None else cand.qa_method,
                ),
            )
        )
        items.append(
            VisualClip(
                asset_id=aid,
                start_ms=t.start_ms,
                duration_ms=t.duration_ms,
                # A still never stays static: a held still reads as a frozen picture (final QA checks it).
                motion=_still_motion(_motion(by_shot[t.shot].camera, ctx.template.motion_for(i)), cand.kind, i),
            )
        )
    items += [Caption(text=c.text, start_ms=c.start_ms, duration_ms=c.duration_ms) for c in timing.captions]
    plan = ctx.artifacts["angle"]
    hook_claims = [c for line in script.lines if line.beat == script.lines[0].beat for c in line.claims]
    hook_text = _overlay(ctx, "on-screen hook", plan.hook.on_screen.strip(), hook_claims, dropped)  # type: ignore[attr-defined]
    if hook_text:
        items.append(
            Card(
                role="text",
                heading=hook_text[:80],
                start_ms=0,
                duration_ms=min(HOOK_TEXT_MS, timing.shots[0].duration_ms),
            )
        )
    shown = {timing.shots[0].shot}
    for t in timing.shots[1:]:
        shot = by_shot[t.shot]
        text = shot.on_screen.strip() if t.shot not in shown else ""
        text = _overlay(ctx, f"{shot.id} on-screen text", text, script.lines[shot.line].claims, dropped)
        if text:  # a shot that appears again (a split hold) does not repeat its overlay
            items.append(Card(role="text", heading=text[:80], start_ms=t.start_ms, duration_ms=t.duration_ms))
        shown.add(t.shot)
    style = ctx.template.caption_style
    if caption_box and not style.box_color:
        style = style.model_copy(update={"box_color": "#000000A0"})
    effects = None
    spec = effects_spec(ctx)
    if ctx.look is not None:
        from video_studio.templates import resolve_look

        spec, _ = resolve_look(ctx.template, ctx.look)
    cuts_ms = [t.start_ms for t in timing.shots[1:]]
    if spec is not None:
        if ctx.settings.director_music == "off" and (ctx.look is None or ctx.look.music is None):
            spec = spec.model_copy(update={"music": []})
        if ctx.settings.effects_dir is not None:
            effects = plan_effects(
                spec,
                load_library(ctx.settings.effects_dir),
                ctx.seed,
                cuts_ms,
                timing.duration_ms,
            )
            effects = supplement_missing_audio_effects(effects, spec, ctx.seed, cuts_ms, timing.duration_ms)
        else:
            effects = plan_bundled_audio_effects(spec, ctx.seed, cuts_ms, timing.duration_ms)
    if ctx.library_media and ctx.tenant_id is not None:
        from video_studio.pipeline import _merge_library_effects

        effects = _merge_library_effects(
            effects, ctx.settings, ctx.tenant_id, ctx.job_dir, ctx.template.canvas, ctx.seed, ctx.library_media
        )
    width, height = ctx.template.canvas
    tl = Timeline(
        width=width,
        height=height,
        duration_ms=timing.duration_ms,
        assets=tl_assets,
        items=items,
        caption_style=style,
        effects=effects,
    )
    if ctx.sheet is not None:
        from video_studio.research.cards import add_research_cards, cited_sources, description

        # The title goes to description.txt and script.json; the script and verify gates already check it.
        if problems := title_problems(ctx, script):
            raise ProviderError(
                f"The video's title did not pass the medical fact-check ({problems[0]}). Try a narrower topic.",
                retryable=False,
            )
        sources = cited_sources(ctx.sheet, [line.claims for line in script.lines])
        (ctx.job_dir / "description.txt").write_text(description(script.title, ctx.sheet, sources))
        tl = add_research_cards(tl, sources)
    if ctx.captions is not None:
        from video_studio.pipeline import with_caption_choice

        tl = with_caption_choice(tl, ctx.job_dir, ctx.captions)
    if ctx.brand_kit_id is not None and ctx.tenant_id is not None:
        from video_studio.brand_kit import BrandKitError, apply_brand_kit_to_timeline, brand_kit_root

        try:
            tl = apply_brand_kit_to_timeline(
                brand_kit_root(ctx.settings.data_dir),
                tenant_id=str(ctx.tenant_id),
                timeline=tl,
                job_dir=ctx.job_dir,
                kit_id=str(ctx.brand_kit_id),
            )
        except BrandKitError as exc:
            raise RenderError(str(exc)) from exc
    check_length(ctx, tl.duration_ms)
    return tl


def check_length(ctx: Ctx, duration_ms: int) -> None:
    """The real narration plus the tail and the sources card must fit the plan's maximum. The brief and outline
    plan for it, but only the measured voice knows; checked before rendering, like the one-shot pipeline."""
    if ctx.max_duration_ms and duration_ms > ctx.max_duration_ms:
        raise ProviderError(
            f"This video came out at {duration_ms / 1000:.1f} s, longer than your plan's maximum of "
            f"{ctx.max_duration_ms / 1000:.0f} s. Try a narrower topic or a plan with longer videos.",
            retryable=False,
        )


def run_assembly(ctx: Ctx, feedback: str) -> Assembly:
    previous = ctx.artifacts.get("final_qa")
    gain, box = 0.0, False
    prior_asm = ctx.artifacts.get("assembly")
    if isinstance(previous, FinalQA) and isinstance(prior_asm, Assembly):
        gain, box = prior_asm.narration_gain_db, prior_asm.caption_box
        lufs = previous.media.get("loudness_lufs")
        lo, hi = -26.0, -14.0
        if isinstance(lufs, (int, float)) and math.isfinite(lufs) and not lo <= lufs <= hi:
            gain = round(gain + (-16.0 - lufs), 1)
        if previous.review and sum(not f.caption_legible for f in previous.review.frames) > 0:
            box = True
    dropped: list[str] = []
    tl = build_timeline(ctx, gain, box, dropped)
    tl_path = ctx.job_dir / "timeline.json"
    out = ctx.job_dir / "output.mp4"
    out.unlink(missing_ok=True)

    def go(t: Timeline) -> None:
        from video_studio.pipeline import _effects_root_for

        render(
            t,
            ctx.job_dir,
            ctx.job_dir / "work",
            out,
            timeout_s=ctx.settings.render_timeout_s,
            progress=lambda f, d: ctx.note("assembly", f, d),
            effects_root=_effects_root_for(t, ctx.job_dir, ctx.settings),
        )

    try:
        go(tl)
    except RenderError as exc:
        if tl.effects is None:
            raise
        log.warning("director: render with effects failed (%s); rendering without them", str(exc)[-300:])
        tl = Timeline.model_validate({**tl.model_dump(mode="json"), "effects": None})
        go(tl)
    tl_path.write_text(json.dumps(tl.model_dump(mode="json"), indent=2, sort_keys=True))
    from video_studio.finisher import finish_master

    finish = finish_master(ctx.settings, out, tl.duration_ms)
    return Assembly(
        finisher=finish["finisher"],
        finisher_reason=finish["finisher_reason"],
        output="output.mp4",
        timeline="timeline.json",
        effects=tl.effects is not None,
        music=bool(tl.effects and tl.effects.music),
        narration_gain_db=gain,
        caption_box=box,
        dropped_overlays=dropped,
    )


def gate_assembly(ctx: Ctx, a: Assembly) -> GateResult:
    tl = Timeline.model_validate_json((ctx.job_dir / a.timeline).read_text())
    try:
        verify_output(ctx.job_dir / a.output, tl)
    except RenderError as exc:
        return checked([str(exc)])
    return checked([])


# --- final QA --------------------------------------------------------------------------------------------------


def _norm_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower().replace("-", " "))


def was_heard(line: str, transcript: str) -> bool:
    words = [w for w in _norm_words(line) if len(w) > 2]
    if not words:
        return True
    heard = set(_norm_words(transcript))
    return sum(w in heard for w in words) / len(words) >= HEARD_SHARE


def wer(reference: str, hypothesis: str) -> float:
    r, h = _norm_words(reference), _norm_words(hypothesis)
    if not r:
        return 0.0
    prev = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        cur = [i] + [0] * len(h)
        for j, hw in enumerate(h, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (rw != hw))
        prev = cur
    return round(prev[-1] / len(r), 3)


def _caption_overlaps(tl: Timeline) -> int:
    caps = tl.captions()
    timed = sum(1 for a, b in zip(caps, caps[1:], strict=False) if b.start_ms < a.start_ms + a.duration_ms)
    # Text cards sit at y=0.2 of the frame; a caption style placed in the top third would collide with them.
    texts = [c for c in tl.cards() if c.role == "text"]
    spatial = sum(1 for _ in texts) if texts and tl.caption_style.y_ratio < 0.35 else 0
    return timed + spatial


def _transcript(ctx: Ctx, out: Path) -> str | None:
    aligner = ctx.deps.aligner()
    exe = shutil.which("ffmpeg")
    if aligner is None or exe is None:
        return None
    wav = ctx.job_dir / "work" / "final_16k.wav"
    wav.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            [exe, "-hide_banner", "-loglevel", "error", "-y", "-i", str(out), "-ac", "1", "-ar", "16000", str(wav)],
            check=True,
            capture_output=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(
            "ffmpeg timed out after 300 s extracting the audio for the final transcript", retryable=True
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RenderError(
            f"ffmpeg could not extract the final audio: {exc.stderr.decode(errors='replace')[-300:]}"
        ) from exc
    return " ".join(w.text for w in aligner.words(wav))


def _qa_sample_times(visuals: list[VisualClip]) -> list[float]:
    """Sample at most QA_FRAMES shot midpoints, including the opening and closing shots."""
    count = len(visuals)
    if not count:
        raise ProviderError("Final QA has no visual shots to review", retryable=False)
    if count <= QA_FRAMES:
        picks = visuals
    else:
        # The old fixed stride could omit the entire ending (e.g. 15 shots -> only shots 1-8).
        picks = [visuals[i * (count - 1) // (QA_FRAMES - 1)] for i in range(QA_FRAMES)]
    return [(v.start_ms + v.duration_ms / 2) / 1000 for v in picks]


def _validate_frame_review(review: FinalReview, count: int) -> None:
    """A total score is not sufficient if the reviewer omits or duplicates sampled frames."""
    if sorted(f.index for f in review.frames) != list(range(count)):
        raise ProviderError("Final QA must score every sampled frame exactly once", retryable=False)


def _deterministic_problems(qa: FinalQA) -> list[str]:
    problems = list(qa.media.get("problems", []))
    if qa.caption_overlaps:
        problems.append(f"{qa.caption_overlaps} caption overlap(s)")
    problems += [f"script line {i} is missing from the audio" for i in qa.unheard_lines]
    if qa.transcript_wer is not None and qa.transcript_wer > MAX_WER:
        problems.append(f"transcript differs from the script (word error rate {qa.transcript_wer:.0%})")
    return problems


def _terminal_qa_failure(qa: FinalQA, problems: list[str]) -> bool:
    # Assembly can change gain and caption contrast, but cannot recover missing
    # speech, broken timing, or invalid pictures. Silence has no finite gain fix.
    lufs = qa.media.get("loudness_lufs")
    finite = isinstance(lufs, (int, float)) and math.isfinite(lufs)
    return any(not (p.startswith("loudness ") and finite) for p in problems)


def _qa_artifact_hashes(job_dir: Path) -> dict[str, str]:
    """Bind the QA result to the exact rendered bytes and the timeline that was reviewed."""
    hashes = {}
    for name in ("output.mp4", "timeline.json"):
        try:
            with (job_dir / name).open("rb") as artifact:
                hashes[name] = hashlib.file_digest(artifact, "sha256").hexdigest()
        except OSError as exc:
            raise ProviderError(f"Final QA cannot read {name}", retryable=False) from exc
    return hashes


def run_final_qa(ctx: Ctx, feedback: str) -> FinalQA:
    from video_studio.director.shots import final_script

    ctx.check_cancelled("final_qa")
    a: Assembly = ctx.artifacts["assembly"]  # type: ignore[assignment]
    out = ctx.job_dir / a.output
    hashes = _qa_artifact_hashes(ctx.job_dir)
    tl = Timeline.model_validate_json((ctx.job_dir / a.timeline).read_text())
    ctx.note("final_qa", 0.1, "measuring")
    report = measure(out)
    ctx.check_cancelled("final_qa")
    # The closing sources card is a still panel by design; a frozen stretch inside it is not a defect.
    cards = [
        (c.start_ms / 1000 - 0.3, (c.start_ms + c.duration_ms) / 1000 + 0.3) for c in tl.cards() if c.role == "sources"
    ]
    report.frozen = [f for f in report.frozen if not any(a <= f.start_s and f.end_s <= b for a, b in cards)]
    script = final_script(ctx)
    heard = _transcript(ctx, out)
    ctx.check_cancelled("final_qa")
    # Whisper writes numbers as digits ("17.3%") while `say` spells them out: compare with both forms.
    error_rate = None
    if heard is not None:
        error_rate = min(
            wer(" ".join(line.spoken for line in script.lines), heard),
            wer(" ".join(line.text for line in script.lines), heard),
        )
    unheard = [
        i
        for i, line in enumerate(script.lines)
        if heard is not None and not (was_heard(line.text, heard) or was_heard(line.spoken, heard))
    ]
    narration_spans = [
        Stretch(c.start_ms / 1000, (c.start_ms + c.duration_ms) / 1000) for c in tl.audio() if c.asset_id == "narration"
    ]
    qa = FinalQA(
        media={**report.to_dict(narration_spans=narration_spans), "artifact_sha256": hashes},
        transcript_wer=error_rate,
        unheard_lines=unheard,
        caption_overlaps=_caption_overlaps(tl),
    )
    if _terminal_qa_failure(qa, _deterministic_problems(qa)):
        return qa  # Do not spend on vision when a deterministic failure is terminal.
    brief = ctx.artifacts.get("brief")
    extended = isinstance(brief, Brief) and brief.length_s > DEFAULT_MAX_S
    caps = tl.captions()

    def review_batch(offset: int, times: list[float]) -> FinalReview | None:
        ctx.check_cancelled("final_qa")
        if not ctx.director.can_afford("vision"):
            return None
        dest = ctx.job_dir / "work" / "qa"
        if extended:
            dest /= f"batch_{offset:03d}"
        frames = sample_frames(out, times, dest)
        ctx.check_cancelled("final_qa")
        listing = []
        for i, t in enumerate(times):
            ms = t * 1000
            said = next((c.text for c in caps if c.start_ms <= ms < c.start_ms + c.duration_ms), "(no caption)")
            listing.append(f"{i}. at {t:.1f}s, caption: {said!r}")
        ctx.note("final_qa", 0.6, "reviewing frames")
        system = prompts.FINAL
        if extended:
            system = system.replace("vertical short-form video", "educational video segment").replace(
                "video as a whole", "segment as a whole"
            )
        try:
            review = ctx.director.ask(
                "final_qa",
                "vision",
                system,
                f"Video topic: {ctx.topic}\nScore each numbered frame exactly once.\nFrames:\n" + "\n".join(listing),
                FinalReview,
                0.0,
                [f.read_bytes() for f in frames],
            )
        except CapReached:
            ctx.check_cancelled("final_qa")
            return None
        ctx.check_cancelled("final_qa")
        _validate_frame_review(review, len(times))
        return review

    visuals = tl.visuals()
    if extended:
        # The ordinary short-form sample can omit dozens of scenes in a long episode.
        # Check each rendered clip, in bounded requests under the existing director cap.
        times = [(v.start_ms + v.duration_ms / 2) / 1000 for v in visuals]
        review = review_scene_batches(times, review_batch)
    else:
        review = review_batch(0, _qa_sample_times(visuals)) if ctx.director.can_afford("vision") else None
    ctx.check_cancelled("final_qa")
    if _qa_artifact_hashes(ctx.job_dir) != hashes:
        raise ProviderError("Final QA artifacts changed during review", retryable=False)
    qa.review = review
    return qa


def gate_final_qa(ctx: Ctx, qa: FinalQA) -> GateResult:
    deterministic = _deterministic_problems(qa)
    if _terminal_qa_failure(qa, deterministic):
        gate = checked(deterministic)
        gate.final = True
        return gate
    threshold = ctx.director.config.threshold("final_qa", FINAL_THRESHOLD)
    if qa.review is None:
        return judged(None, threshold, [], deterministic=deterministic)
    illegible = sum(not f.caption_legible for f in qa.review.frames)
    if illegible > 1:
        deterministic.append(f"captions unreadable in {illegible} sampled frames")
    deterministic += [
        f"frame {f.index} shows something unrelated to the narration ({f.matches_narration:.0f}/10)"
        for f in qa.review.frames
        if f.matches_narration <= UNRELATED_FRAME
    ]
    gate = judged(qa.review.total, threshold, qa.review.problems, "", deterministic)
    # A re-render can fix loudness and caption contrast, not the pictures or the words: without one of those
    # problems, a retry would only pay for the same verdict again.
    fixable = illegible > 0 or any("loudness" in p for p in deterministic)
    gate.final = not gate.passed and not fixable
    return gate


# --- publish ---------------------------------------------------------------------------------------------------


def run_publish(ctx: Ctx, feedback: str) -> Published:
    """Write the files the rest of the product reads (downloads, edits, exports) in the legacy layout."""
    from video_studio.captions import Cue, to_srt
    from video_studio.director.shots import final_script

    script = final_script(ctx)
    voice: Voice = ctx.artifacts["voice"]  # type: ignore[assignment]
    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    tl = Timeline.model_validate_json((ctx.job_dir / "timeline.json").read_text())

    def write(name: str, data: object) -> None:
        (ctx.job_dir / name).write_text(json.dumps(data, indent=2, sort_keys=True))

    write(
        "script.json",
        {
            "title": script.title,
            "sentences": [line.text for line in script.lines],
            "spoken": [line.spoken for line in script.lines],
            "claims": [line.claims for line in script.lines],
            "search_terms": [s.query for s in shots.shots],
            "provider": "director",
            "research": ctx.sheet is not None,
        },
    )
    write(
        "media.json",
        [
            {
                "path": a.path,
                "kind": a.kind,
                "sha256": a.sha256,
                "provenance": a.provenance.model_dump(exclude_none=True),
            }
            for a in tl.assets
            if a.id.startswith("visual_")
        ],
    )
    write(
        "narration.json",
        {
            "spans": [[v.start_ms, v.duration_ms] for v in voice.lines],
            "sha256": voice.sha256,
            "provider": f"tts:{voice.voice}",
        },
    )
    cues = [Cue(c.text, c.start_ms, c.duration_ms) for c in tl.captions()]
    cues += [Cue(c.srt_text(), c.start_ms, c.duration_ms) for c in tl.cards() if c.role == "sources"]
    (ctx.job_dir / "captions.srt").write_text(to_srt(cues))
    files = _publish_files(ctx)
    return Published(files=files, sidecar_sha256=_publish_sidecar_hashes(ctx.job_dir, files))


def _publish_files(ctx: Ctx) -> list[str]:
    files = ["output.mp4", "captions.srt", "timeline.json", "script.json", "media.json", "narration.json"]
    # A researched episode must ship its evidence even if a file disappeared
    # between verification and publication. Never silently omit a required file.
    if ctx.sheet is not None:
        files += ["research.json", "verification.json", "description.txt"]
    return files


def _publish_sidecar_hashes(job_dir: Path, files: list[str]) -> dict[str, str]:
    """Bind exported metadata and captions; final QA already binds the video and timeline."""
    hashes = {}
    for name in files:
        if name in {"output.mp4", "timeline.json"}:
            continue
        try:
            with (job_dir / name).open("rb") as artifact:
                hashes[name] = hashlib.file_digest(artifact, "sha256").hexdigest()
        except OSError as exc:
            raise ProviderError(f"Publication cannot read {name}", retryable=False) from exc
    return hashes


def gate_publish(ctx: Ctx, p: Published) -> GateResult:
    expected = _publish_files(ctx)
    problems = [f"{name} is missing from the publish manifest" for name in expected if name not in p.files]
    if len(p.files) != len(set(p.files)) or set(p.files) - set(expected):
        problems.append("Unexpected or duplicate file in publish manifest")
    for name in expected:
        path = ctx.job_dir / name
        try:
            if not path.is_file() or path.stat().st_size == 0:
                problems.append(f"{name} is missing or empty")
        except OSError:
            problems.append(f"{name} could not be read")
    if not problems:
        qa = ctx.artifacts.get("final_qa")
        reviewed = qa.media.get("artifact_sha256") if isinstance(qa, FinalQA) else None
        if not reviewed:
            problems.append("Final QA has no artifact binding; review the rendered video again")
        else:
            try:
                if _qa_artifact_hashes(ctx.job_dir) != reviewed:
                    problems.append("Published video or timeline differs from final QA")
            except ProviderError as exc:
                problems.append(str(exc))
    if ctx.sheet is not None and not problems:
        try:
            audit = json.loads((ctx.job_dir / "verification.json").read_text())
            script = json.loads((ctx.job_dir / "script.json").read_text())
            final = audit["final"]
            lines = final["sentences"]
            if (
                audit["passed"] is not True
                or final["title"] != script["title"]
                or [line["text"] for line in lines] != script["sentences"]
                or [line["claims"] for line in lines] != script["claims"]
            ):
                problems.append("Research verification does not approve the published script")
        except (OSError, ValueError, KeyError, TypeError):
            problems.append("Research verification cannot be read or is invalid")
    if not problems:
        try:
            if _publish_sidecar_hashes(ctx.job_dir, expected) != p.sidecar_sha256:
                problems.append("Published sidecars differ from the saved export binding")
        except ProviderError as exc:
            problems.append(str(exc))
    gate = checked(problems)
    # Publication can rewrite the manifest but cannot recreate upstream evidence.
    gate.final = not gate.passed
    return gate
