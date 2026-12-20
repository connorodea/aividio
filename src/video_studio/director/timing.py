"""Timing stage: word-aligned captions and shot cuts.

With Whisper installed (the `asr` extra), every caption starts on its first recognised word and every cut inside a
line lands on a word start. Without it, line boundaries are still exact (each line is its own audio file) and
captions inside a line are spread by character count. Captions are phrase-aware: they break at punctuation and
never end on a function word ("the", "of", "an", ...).
"""

import hashlib
import json
import os
import re
import tempfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from video_studio.director import generated_images
from video_studio.director.caption_schedule import aligned_caption_intervals
from video_studio.director.context import Ctx, checked
from video_studio.director.models import AssetSet, CaptionCue, GateResult, ShotList, TimedShot, Timing, Voice
from video_studio.director.shot_schedule import weighted_shot_bounds
from video_studio.providers.base import ProviderError

FUNCTION_WORDS = frozenset(
    "a an the of to in on at for and or but nor is are was were be been with from by as that than its it's their "
    "your our his her my this these those not no into about over under so if then".split()
)
MIN_CAPTION_MS = 300
MIN_SHOT_MS = 1000
MAX_SHOT_MS = 7000
SPLIT_MS = 5000
SHORT_SPLIT_MS = 3500
SNAP_MS = 400
# Whisper's word timestamps are themselves off by 100-300 ms; the one-shot pipeline drifted 700-3000 ms.
MAX_DRIFT_MS = 400


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _aligner_identity(aligner: object | None, ctx: Ctx) -> dict | None:
    """Return a stable identity only for the built-in aligner with its normal model factory."""
    if aligner is None:
        return {"engine": "none", "mode": ctx.settings.director_align, "model_setting": ctx.settings.whisper_model}
    from video_studio.align import WhisperAligner, _default_model_factory

    if type(aligner) is not WhisperAligner or aligner._model_factory is not _default_model_factory:
        return None  # An arbitrary adapter has no declared stable cache identity.
    try:
        package_version = version("faster-whisper")
    except PackageNotFoundError:
        return None
    return {
        "engine": "faster-whisper",
        "version": package_version,
        "model": aligner.model_size,
        "device": aligner.device,
        "compute_type": aligner.compute_type,
        "mode": ctx.settings.director_align,
        "model_setting": ctx.settings.whisper_model,
        "language": "en",
    }


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(content)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _read_words(cache: Path, metadata: Path, audio_sha: str, identity: dict) -> list | None:
    from video_studio.align import Word

    try:
        raw = cache.read_bytes()
        meta = json.loads(metadata.read_text())
        if meta != {
            "version": 1,
            "audio_sha256": audio_sha,
            "aligner": identity,
            "words_sha256": hashlib.sha256(raw).hexdigest(),
        }:
            return None
        rows = json.loads(raw)
        if not isinstance(rows, list):
            return None
        words = []
        for row in rows:
            if (
                not isinstance(row, dict)
                or set(row) != {"text", "start_ms", "end_ms"}
                or not isinstance(row["text"], str)
                or type(row["start_ms"]) is not int
                or type(row["end_ms"]) is not int
                or row["start_ms"] < 0
                or row["end_ms"] <= row["start_ms"]
                or (words and row["start_ms"] < words[-1].end_ms)
            ):
                return None
            words.append(Word(**row))
        return words
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _aligned_words(ctx: Ctx, voice: Voice) -> tuple[list, str]:
    aligner = ctx.deps.aligner()
    if aligner is None:
        return [], "estimate"
    audio = ctx.job_dir / voice.file
    audio_sha = _sha256(audio)
    identity = _aligner_identity(aligner, ctx)
    cache, meta = words_path(ctx), ctx.dir / "timing-words-cache.json"
    if identity is not None:
        cached = _read_words(cache, meta, audio_sha, identity)
        if cached is not None:
            return cached, "whisper"
    ctx.note("timing", 0.2, "aligning words")
    words = aligner.words(audio)
    if _sha256(audio) != audio_sha:
        raise ProviderError("Narration changed during word alignment; retry the job.", retryable=True)
    raw = json.dumps([w.__dict__ for w in words]).encode()
    _atomic_write(cache, raw)
    if identity is not None:
        binding = {
            "version": 1,
            "audio_sha256": audio_sha,
            "aligner": identity,
            "words_sha256": hashlib.sha256(raw).hexdigest(),
        }
        _atomic_write(meta, json.dumps(binding, sort_keys=True).encode())
    return words, "whisper"


def timing_binding(ctx: Ctx, artifact: Path) -> dict | None:
    """Bind a saved timing artifact to every input used by this stage.

    Unknown aligner implementations are not safe to resume without a stable identity.
    This detects changed inputs; it is not a worker lock or a substitute for isolation.
    """
    from video_studio.director.shots import final_script

    voice: Voice = ctx.artifacts["voice"]  # type: ignore[assignment]
    try:
        audio_sha = _sha256(ctx.job_dir / voice.file)
        artifact_sha = _sha256(artifact)
    except OSError as exc:
        raise ProviderError("Timing inputs are missing; create a new job.", retryable=False) from exc
    if audio_sha != voice.sha256:
        raise ProviderError("Narration differs from its saved voice artifact; create a new job.", retryable=False)
    identity = _aligner_identity(ctx.deps.aligner(), ctx)
    if identity is None:
        return None
    inputs = {
        "voice": voice.model_dump(mode="json"),
        "audio_sha256": audio_sha,
        "shots": ctx.artifacts["shots"].model_dump(mode="json"),
        "vision": ctx.artifacts["vision"].model_dump(mode="json"),
        "script": final_script(ctx).model_dump(mode="json"),
        "words_per_caption": ctx.template.words_per_caption,
        "tail_ms": ctx.template.tail_ms,
        "aligner": identity,
    }
    raw = json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    return {"version": 1, "inputs_sha256": hashlib.sha256(raw).hexdigest(), "timing_sha256": artifact_sha}


def _bare(word: str) -> str:
    return re.sub(r"[^\w']", "", word.lower())


def phrase_chunks(text: str, max_words: int) -> list[str]:
    chunks: list[list[str]] = []
    cur: list[str] = []
    for w in text.split():
        cur.append(w)
        if w[-1] in ",.;:!?" and len(cur) >= 2:
            chunks.append(cur)
            cur = []
        elif len(cur) >= max_words:
            carry: list[str] = []
            while len(cur) > 1 and _bare(cur[-1]) in FUNCTION_WORDS:
                carry.insert(0, cur.pop())
            chunks.append(cur)
            cur = carry
    if cur:
        if chunks and len(cur) == 1 and len(chunks[-1]) < max_words + 1:
            chunks[-1].append(cur[0])  # never leave a one-word tail caption
        else:
            chunks.append(cur)
    return [" ".join(c) for c in chunks]


def _weight(text: str) -> int:
    return max(1, len(re.sub(r"\W", "", text)))


def line_captions(text: str, start: int, end: int, words: list, max_words: int) -> list[CaptionCue]:
    chunks = phrase_chunks(text, max_words)
    rec = [w for w in words if start - 80 <= w.start_ms < end]
    n_display = sum(len(c.split()) for c in chunks)
    cues: list[CaptionCue] = []
    if rec:
        taken = 0
        starts = []
        for c in chunks:
            i0 = min(round(taken * len(rec) / n_display), len(rec) - 1)
            taken += len(c.split())
            starts.append(max(rec[i0].start_ms, start))
        return [
            CaptionCue(text=c, start_ms=s, duration_ms=d)
            for c, s, d in aligned_caption_intervals(chunks, starts, end, MIN_CAPTION_MS)
        ]
    else:
        total = sum(_weight(c) for c in chunks)
        acc, cursor = 0, start
        for c in chunks:
            acc += _weight(c)
            nxt = start + round((end - start) * acc / total)
            cues.append(CaptionCue(text=c, start_ms=cursor, duration_ms=max(1, nxt - cursor)))
            cursor = nxt
    # Merge captions too short to read into the previous one.
    merged: list[CaptionCue] = []
    for cue in cues:
        if merged and cue.duration_ms < MIN_CAPTION_MS:
            prev = merged.pop()
            cue = CaptionCue(
                text=f"{prev.text} {cue.text}",
                start_ms=prev.start_ms,
                duration_ms=cue.start_ms + cue.duration_ms - prev.start_ms,
            )
        merged.append(cue)
    return merged


def _snap(t: int, starts: list[int], lo: int, hi: int) -> int:
    near = [s for s in starts if lo < s < hi and abs(s - t) <= SNAP_MS]
    return min(near, key=lambda s: abs(s - t)) if near else t


def run_timing(ctx: Ctx, feedback: str) -> Timing:
    from video_studio.director.shots import final_script

    voice: Voice = ctx.artifacts["voice"]  # type: ignore[assignment]
    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    assets: AssetSet = ctx.artifacts["vision"]  # type: ignore[assignment]
    script = final_script(ctx)
    if generated_images.required(ctx):
        from video_studio.director.media import gate_vision

        gate = gate_vision(ctx, assets)
        if not gate.passed:
            raise ProviderError(gate.feedback, retryable=False)
    words, method = _aligned_words(ctx, voice)
    max_words = ctx.template.words_per_caption
    captions: list[CaptionCue] = []
    for line, vl in zip(script.lines, voice.lines, strict=True):
        captions += line_captions(line.text, vl.start_ms, vl.start_ms + vl.duration_ms, words, max_words)

    narration_end = voice.lines[-1].start_ms + voice.lines[-1].duration_ms
    duration = narration_end + ctx.template.tail_ms
    usable = {c.shot for c in assets.choices if c.candidate is not None}
    starts = [w.start_ms for w in words]
    timed: list[TimedShot] = []
    for i, vl in enumerate(voice.lines):
        line_start = 0 if i == 0 else vl.start_ms
        line_end = voice.lines[i + 1].start_ms if i + 1 < len(voice.lines) else duration
        mine = [s for s in shots.shots if s.line == i and s.id in usable]
        if not mine:  # stock mode can hold the nearest available shot over a gap
            if generated_images.required(ctx):
                raise ProviderError(f"Narration line {i} has no reviewed image of its own", retryable=False)
            if timed:
                last = timed[-1]
                timed[-1] = last.model_copy(update={"duration_ms": line_end - last.start_ms})
                continue
            first = next((s for s in shots.shots if s.id in usable), None)
            if first is None:
                raise ProviderError(
                    "No usable visual was found for any shot, so there is nothing to show.", retryable=False
                )
            mine = [first]
        try:
            bounds = weighted_shot_bounds(line_start, line_end, [s.weight for s in mine], starts, SNAP_MS)
        except ValueError as exc:
            raise ProviderError(f"Cannot schedule shots for narration line {i}: {exc}", retryable=False) from exc
        for j, s in enumerate(mine):
            timed.append(TimedShot(shot=s.id, start_ms=bounds[j], duration_ms=bounds[j + 1] - bounds[j]))
    # Fold shots too short to register into their predecessor.
    folded: list[TimedShot] = []
    for t in timed:
        if not generated_images.required(ctx) and folded and t.duration_ms < MIN_SHOT_MS:
            prev = folded.pop()
            t = prev.model_copy(update={"duration_ms": prev.duration_ms + t.duration_ms})
        folded.append(t)
    clip = {c.shot: c.candidate.id for c in assets.choices if c.candidate is not None}
    if not generated_images.required(ctx):
        from video_studio.templates import is_short_form

        target_ms = SHORT_SPLIT_MS if is_short_form(ctx.template) else SPLIT_MS
        folded = split_long(
            folded,
            [s.id for s in shots.shots if s.id in usable],
            starts,
            clip,
            target_hold_ms=target_ms,
        )
    drift = None
    if method == "whisper" and words:
        drift = max((min((abs(c.start_ms - s) for s in starts), default=0) for c in captions), default=0)
    return Timing(method=method, shots=folded, captions=captions, duration_ms=duration, max_drift_ms=drift)


def split_long(
    timed: list[TimedShot],
    order: list[str],
    starts: list[int],
    clip: dict[str, str] | None = None,
    *,
    max_hold_ms: int = SPLIT_MS,
    target_hold_ms: int | None = None,
) -> list[TimedShot]:
    """A hold longer than `max_hold_ms` is cut into parts of at most `target_hold_ms` (default `max_hold_ms`)
    that alternate with the nearest usable shot showing a different clip; cuts land on word starts."""
    clip = clip or {}
    part_ms = target_hold_ms or max_hold_ms
    out: list[TimedShot] = []
    for t in timed:
        if t.duration_ms <= max_hold_ms or len(order) < 2:
            out.append(t)
            continue
        i = order.index(t.shot)
        nearest = sorted((j for j in range(len(order)) if j != i), key=lambda j: (abs(j - i), j > i))
        different = [j for j in nearest if clip.get(order[j], order[j]) != clip.get(t.shot, t.shot)]
        if not different:
            out.append(t)
            continue
        other = order[different[0]]
        parts = -(-t.duration_ms // part_ms)
        bounds = [t.start_ms]
        for k in range(1, parts):
            bounds.append(
                _snap(t.start_ms + t.duration_ms * k // parts, starts, bounds[-1], t.start_ms + t.duration_ms)
            )
        bounds.append(t.start_ms + t.duration_ms)
        for k in range(parts):
            sid = t.shot if k % 2 == 0 else other
            out.append(TimedShot(shot=sid, start_ms=bounds[k], duration_ms=bounds[k + 1] - bounds[k]))
    return out


def timing_problems(ctx: Ctx, t: Timing) -> list[str]:
    problems = []
    if generated_images.required(ctx):
        plan = ctx.artifacts["shots"]
        voice = ctx.artifacts["voice"]
        if [s.shot for s in t.shots] != [s.id for s in plan.shots]:
            problems.append("Timing must retain every reviewed shot in order")
        intervals = {s.id: s.line for s in plan.shots}
        for s in t.shots:
            line = intervals.get(s.shot)
            if line is None or not 0 <= line < len(voice.lines):
                problems.append(f"{s.shot}: no owning narration line")
                continue
            start = voice.lines[line].start_ms if line else 0
            end = voice.lines[line + 1].start_ms if line + 1 < len(voice.lines) else t.duration_ms
            if s.start_ms < start or s.start_ms + s.duration_ms > end:
                problems.append(f"{s.shot}: image extends beyond its own narration line {line}")
    cursor = 0
    for s in t.shots:
        if s.start_ms != cursor:
            problems.append(f"shot {s.shot} starts at {s.start_ms} ms, expected {cursor} ms (gap or overlap)")
        cursor = s.start_ms + s.duration_ms
        if s.duration_ms <= 0:
            problems.append(f"shot {s.shot} has nonpositive duration ({s.duration_ms} ms)")
        if s.duration_ms > MAX_SHOT_MS:
            problems.append(f"shot {s.shot} lasts {s.duration_ms / 1000:.1f} s; at most {MAX_SHOT_MS / 1000:.0f} s")
    if cursor != t.duration_ms:
        problems.append(f"shots end at {cursor} ms, the video at {t.duration_ms} ms")
    for a, b in zip(t.captions, t.captions[1:], strict=False):
        if b.start_ms < a.start_ms + a.duration_ms:
            problems.append(f"captions overlap at {b.start_ms} ms")
    problems += [f"caption {c.text!r} shows for {c.duration_ms} ms" for c in t.captions if c.duration_ms < 250]
    problems += [  # a sentence may end on "from?"; a caption must not stop mid-phrase on one
        f"caption {c.text!r} ends on {c.text.split()[-1]!r}"
        for c in t.captions
        if len(c.text.split()) > 1 and c.text[-1] not in ".?!,;:" and _bare(c.text.split()[-1]) in FUNCTION_WORDS
    ]
    if t.method == "whisper" and t.max_drift_ms is not None and t.max_drift_ms > MAX_DRIFT_MS:
        problems.append(f"a caption starts {t.max_drift_ms} ms away from the nearest spoken word")
    return problems


def gate_timing(ctx: Ctx, t: Timing) -> GateResult:
    gate = checked(timing_problems(ctx, t))
    gate.degraded = t.method != "whisper"
    gate.final = True  # timing is computed from the voice and the chosen shots; rerunning it changes nothing
    return gate


def words_path(ctx: Ctx) -> Path:
    return ctx.job_dir / "words.json"
