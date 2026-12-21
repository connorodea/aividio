"""Score a finished job directory (one-shot or director pipeline) the same way, for before/after comparisons.

Usage: uv run python scripts/director_scorecard.py JOB_DIR [JOB_DIR ...] > scores.json

Per job: the director's script critic and final-QA vision judge run fresh on the job's script and frames (same
prompts and models for both pipelines), plus measurements: loudness, black/frozen picture, scene lengths, spoken
pace and caption drift against Whisper word timings. Costs a few cents per job (OpenRouter).
"""

import json
import re
import sys
from pathlib import Path

from video_studio.config import Settings
from video_studio.director import prompts
from video_studio.director.measure import measure, sample_frames
from video_studio.director.models import Critique, FinalReview
from video_studio.director.speech import pronounce
from video_studio.research.llm import Budget, OpenRouterChat
from video_studio.timeline import Timeline


def _norm(w: str) -> str:
    return re.sub(r"\W", "", w.lower())


def caption_drift(tl: Timeline, words: list) -> dict:
    """Per caption: distance from its start to the nearest recognised word with the same text within 2.5 s."""
    offs = []
    for c in tl.captions():
        first = _norm(c.text.split()[0])
        near = [w.start_ms for w in words if _norm(w.text) == first and abs(w.start_ms - c.start_ms) <= 2500]
        if first and near:
            offs.append(min(near, key=lambda t: abs(t - c.start_ms)) - c.start_ms)
    if not offs:
        return {"matched": 0}
    a = sorted(abs(o) for o in offs)
    return {
        "matched": len(offs),
        "captions": len(tl.captions()),
        "median_abs_ms": a[len(a) // 2],
        "p90_abs_ms": a[int(0.9 * (len(a) - 1))],
        "max_abs_ms": a[-1],
    }


def _stats(values: list[float]) -> dict:
    return {"mean": round(sum(values) / len(values), 2), "min": min(values), "max": max(values), "n": len(values)}


def score(job: Path, chat: OpenRouterChat, settings: Settings, aligner, repeat: int = 3) -> dict:
    tl = Timeline.model_validate_json((job / "timeline.json").read_text())
    script = json.loads((job / "script.json").read_text())
    lines = script.get("spoken") or script["sentences"]
    topic = script["title"]
    budget = Budget(1.0, 600)
    health = (job / "research.json").exists()
    listing = "\n".join(f"{i}. {t}" for i, t in enumerate(script["sentences"]))
    # Judges vary from call to call (the same cut scored 6.0 and 6.5): every judge runs `repeat` times.
    critiques = [
        chat.structured(
            "score:critic",
            settings.director_judge_model,
            prompts.CRITIC + (prompts.CRITIC_HEALTH if health else ""),
            f"Topic: {topic}\nChosen hook: {script['sentences'][0]}\n\nScript (title: {topic}):\n{listing}",
            Critique,
            budget,
            0.0,
        )
        for _ in range(repeat)
    ]
    critique = critiques[0]
    visuals = tl.visuals()
    step = max(1, len(visuals) // 8)
    picks = visuals[::step][:8]
    times = [(v.start_ms + v.duration_ms / 2) / 1000 for v in picks]
    frames = sample_frames(job / "output.mp4", times, job / "work" / "scorecard")
    caps = tl.captions()
    rows = []
    for i, t in enumerate(times):
        said = next((c.text for c in caps if c.start_ms <= t * 1000 < c.start_ms + c.duration_ms), "(no caption)")
        rows.append(f"{i}. at {t:.1f}s, caption: {said!r}")
    reviews = [
        chat.structured(
            "score:final",
            settings.director_vision_model,
            prompts.FINAL,
            f"Video topic: {topic}\nFrames:\n" + "\n".join(rows),
            FinalReview,
            budget,
            0.0,
            images=[f.read_bytes() for f in frames],
        )
        for _ in range(repeat)
    ]
    review = reviews[0]
    frames_all = [f for r in reviews for f in r.frames]
    media = measure(job / "output.mp4").to_dict()
    durations = [v.duration_ms / 1000 for v in visuals]
    narration = json.loads((job / "narration.json").read_text())
    speech_s = sum(d for _, d in narration["spans"]) / 1000
    spoken_words = sum(len(pronounce(t).split()) for t in lines)
    words = aligner.words(job / "audio" / "narration.wav") if aligner else []
    return {
        "job": job.name,
        "title": topic,
        "critic": {
            **_stats([c.total for c in critiques]),
            "total": round(sum(c.total for c in critiques) / len(critiques), 2),
            "problems": critique.problems[:4],
        },
        "final": {
            **_stats([r.total for r in reviews]),
            "total": round(sum(r.total for r in reviews) / len(reviews), 2),
            "visual_avg": round(sum(f.visual for f in frames_all) / len(frames_all), 2),
            "matches_narration_avg": round(sum(f.matches_narration for f in frames_all) / len(frames_all), 2),
            "illegible_frames": sum(not f.caption_legible for f in review.frames),
            "problems": review.problems[:4],
        },
        "duration_s": media["duration_s"],
        "loudness_lufs": media["loudness_lufs"],
        "media_problems": media["problems"],
        "scenes": len(visuals),
        "scene_avg_s": round(sum(durations) / len(durations), 2),
        "scene_max_s": round(max(durations), 2),
        "spoken_wpm": round(spoken_words / speech_s * 60, 1),
        "caption_drift": caption_drift(tl, words) if words else None,
        "cost_usd": round(budget.spent_usd, 4),
    }


def main() -> int:
    settings = Settings()
    chat = OpenRouterChat(settings.openrouter_api_key)
    try:
        from video_studio.align import WhisperAligner

        aligner = WhisperAligner(model_size="base.en")
    except ImportError:
        aligner = None
    out = [score(Path(p), chat, settings, aligner) for p in sys.argv[1:]]
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
