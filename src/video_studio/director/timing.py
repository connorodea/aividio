"""Timing stage: word-aligned captions and shot cuts.

With Whisper installed (the `asr` extra), every caption starts on its first recognised word and every cut inside a
line lands on a word start. Without it, line boundaries are still exact (each line is its own audio file) and
captions inside a line are spread by character count. Captions are phrase-aware: they break at punctuation and
never end on a function word ("the", "of", "an", ...).
"""

import json
import re
from pathlib import Path

from video_studio.director.context import Ctx, checked
from video_studio.director.models import AssetSet, CaptionCue, GateResult, ShotList, TimedShot, Timing, Voice
from video_studio.providers.base import ProviderError

FUNCTION_WORDS = frozenset(
    "a an the of to in on at for and or but nor is are was were be been with from by as that than its it's their "
    "your our his her my this these those not no into about over under so if then".split()
)
MIN_CAPTION_MS = 300
MIN_SHOT_MS = 1000
MAX_SHOT_MS = 7000
SPLIT_MS = 5000
SNAP_MS = 400
# Whisper's word timestamps are themselves off by 100-300 ms; the one-shot pipeline drifted 700-3000 ms.
MAX_DRIFT_MS = 400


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
        for i, c in enumerate(chunks):
            i0 = min(round(taken * len(rec) / n_display), len(rec) - 1)
            taken += len(c.split())
            i1 = min(round(taken * len(rec) / n_display), len(rec))
            c_start = max(rec[i0].start_ms, start)
            c_end = end if i == len(chunks) - 1 else max(rec[min(i1, len(rec) - 1)].start_ms, c_start + 1)
            cues.append(CaptionCue(text=c, start_ms=c_start, duration_ms=max(1, c_end - c_start)))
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
    from video_studio.align import Word
    from video_studio.director.shots import final_script

    voice: Voice = ctx.artifacts["voice"]  # type: ignore[assignment]
    shots: ShotList = ctx.artifacts["shots"]  # type: ignore[assignment]
    assets: AssetSet = ctx.artifacts["vision"]  # type: ignore[assignment]
    script = final_script(ctx)
    words: list = []
    method = "estimate"
    cache = ctx.job_dir / "words.json"
    if cache.exists():
        words, method = [Word(**w) for w in json.loads(cache.read_text())], "whisper"
    else:
        aligner = ctx.deps.aligner()
        if aligner is not None:
            ctx.note("timing", 0.2, "aligning words")
            words = aligner.words(ctx.job_dir / voice.file)
            cache.write_text(json.dumps([w.__dict__ for w in words]))
            method = "whisper"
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
        if not mine:  # this line's shots were all dropped: the previous shot holds over it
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
        total_w = sum(s.weight for s in mine)
        cursor, acc = line_start, 0.0
        for j, s in enumerate(mine):
            acc += s.weight
            end = (
                line_end
                if j == len(mine) - 1
                else _snap(round(line_start + (line_end - line_start) * acc / total_w), starts, cursor, line_end)
            )
            timed.append(TimedShot(shot=s.id, start_ms=cursor, duration_ms=end - cursor))
            cursor = end
    # Fold shots too short to register into their predecessor.
    folded: list[TimedShot] = []
    for t in timed:
        if folded and t.duration_ms < MIN_SHOT_MS:
            prev = folded.pop()
            t = prev.model_copy(update={"duration_ms": prev.duration_ms + t.duration_ms})
        folded.append(t)
    clip = {c.shot: c.candidate.id for c in assets.choices if c.candidate is not None}
    folded = split_long(folded, [s.id for s in shots.shots if s.id in usable], starts, clip)
    drift = None
    if method == "whisper" and words:
        drift = max((min((abs(c.start_ms - s) for s in starts), default=0) for c in captions), default=0)
    return Timing(method=method, shots=folded, captions=captions, duration_ms=duration, max_drift_ms=drift)


def split_long(
    timed: list[TimedShot], order: list[str], starts: list[int], clip: dict[str, str] | None = None
) -> list[TimedShot]:
    """A hold longer than SPLIT_MS (its line's other shots were dropped) is cut into parts that alternate with the
    nearest usable shot showing a different clip, so the picture still changes; cuts land on word starts."""
    clip = clip or {}
    out: list[TimedShot] = []
    for t in timed:
        if t.duration_ms <= SPLIT_MS or len(order) < 2:
            out.append(t)
            continue
        i = order.index(t.shot)
        nearest = sorted((j for j in range(len(order)) if j != i), key=lambda j: (abs(j - i), j > i))
        different = [j for j in nearest if clip.get(order[j], order[j]) != clip.get(t.shot, t.shot)]
        if not different:
            out.append(t)
            continue
        other = order[different[0]]
        parts = -(-t.duration_ms // SPLIT_MS)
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
    cursor = 0
    for s in t.shots:
        if s.start_ms != cursor:
            problems.append(f"shot {s.shot} starts at {s.start_ms} ms, expected {cursor} ms (gap or overlap)")
        cursor = s.start_ms + s.duration_ms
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
