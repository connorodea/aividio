"""Quality scorecard and publish gate (VS-15-007).

Every finished video gets `scorecard.json` in its job folder. It holds the video's measured pace against the
template's reference profile (intel/profile.py, VS-15-001), the director's script rubric and claim check, the
final QA frame judge, the numeric checks of agent/grader.py and the technical checks of director/measure.py.

The bar is derived, never typed: pace bands come from the reference's own shot-length distribution and word
count, and the rubric, claim and frame thresholds are the ones the director's gates recorded for this job. A
video with any failing check, or with no reference profile to derive the pace bar from, is `needs_review`.

A publication may be approved only against the scorecard of the exact file it carries (the sha256 must match)
and only while no human has rejected the video in its scorecard. Nothing here uploads anything.
"""

import hashlib
import json
import math
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_studio.storage import job_dir

SCHEMA_VERSION = 1
SCORECARD_FILE = "scorecard.json"
OK = "pass"
NEEDS_REVIEW = "needs_review"
VERDICTS = ("pending", "accepted", "rejected")
# A word rate is a sample mean: its band is this many standard errors either side of the reference's rate.
WPM_STANDARD_ERRORS = 2.0


class ScorecardError(ValueError):
    """The scorecard cannot be made or read: no finished output, a bad verdict, or a missing reference."""


@dataclass(frozen=True)
class PaceBar:
    """The pace band a video must fall inside, derived from one reference profile."""

    shot_median_s: tuple[float, float]
    cuts_per_min: tuple[float, float]
    wpm: tuple[float, float] | None
    aspect: float
    aspect_tolerance: float
    chapters_required: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "shot_median_s": list(self.shot_median_s),
            "cuts_per_min": list(self.cuts_per_min),
            "wpm": list(self.wpm) if self.wpm is not None else None,
            "aspect": round(self.aspect, 6),
            "aspect_tolerance": round(self.aspect_tolerance, 6),
            "chapters_required": self.chapters_required,
        }


def derive_bar(reference: Any) -> PaceBar:
    """The pace bar a reference profile implies.

    - median shot length: the reference's p10..p90 shot lengths, widened by one reference frame (the detector's
      own resolution),
    - cuts per minute: the reference rate, plus or minus two standard errors of its cut count (a count has
      variance equal to its mean; a reference with no cuts counts as one cut, the least it can resolve),
    - words per minute: the reference rate, plus or minus two standard errors of its word count,
    - aspect ratio: the reference's, to one pixel,
    - chapters: required when the reference has any.
    """
    frame = 1.0 / reference.fps
    shots = reference.shot_lengths
    shot_band = (max(0.0, shots.p10 - frame), shots.p90 + frame)
    minutes = reference.duration_s / 60.0
    cut_error = WPM_STANDARD_ERRORS * math.sqrt(max(len(reference.cut_times_s), 1)) / minutes
    cpm_band = (max(0.0, reference.cuts_per_min - cut_error), reference.cuts_per_min + cut_error)
    wpm_band = None
    if reference.wpm is not None and reference.word_count:
        error = WPM_STANDARD_ERRORS * reference.wpm / math.sqrt(reference.word_count)
        wpm_band = (max(0.0, reference.wpm - error), reference.wpm + error)
    return PaceBar(
        shot_median_s=shot_band,
        cuts_per_min=cpm_band,
        wpm=wpm_band,
        aspect=reference.width / reference.height,
        aspect_tolerance=1.0 / min(reference.width, reference.height),
        chapters_required=bool(reference.chapter_count),
    )


def _within(value: float | None, band: tuple[float, float] | None) -> bool:
    return value is not None and band is not None and band[0] <= value <= band[1]


def pace_checks(bar: PaceBar, measured: Any, reference: Any, *, width: int, height: int, chapters: int) -> list[dict]:
    """Each pace check with its measured value, its derived band and the reference's value. `passed` is None when
    the reference cannot give that check a band, so it is not counted."""
    wpm_ok = _within(measured.wpm, bar.wpm) if bar.wpm is not None else None
    aspect_ok = abs((width / height) / bar.aspect - 1.0) <= bar.aspect_tolerance
    return [
        {
            "name": "pace_median_shot",
            "passed": _within(measured.shot_lengths.median, bar.shot_median_s),
            "measured": round(measured.shot_lengths.median, 3),
            "band": [round(x, 3) for x in bar.shot_median_s],
            "reference": round(reference.shot_lengths.median, 3),
        },
        {
            "name": "cuts_per_min",
            "passed": _within(measured.cuts_per_min, bar.cuts_per_min),
            "measured": round(measured.cuts_per_min, 3),
            "band": [round(x, 3) for x in bar.cuts_per_min],
            "reference": round(reference.cuts_per_min, 3),
        },
        {
            "name": "wpm",
            "passed": wpm_ok,
            "measured": round(measured.wpm, 1) if measured.wpm is not None else None,
            "band": [round(x, 1) for x in bar.wpm] if bar.wpm is not None else None,
            "reference": round(reference.wpm, 1) if reference.wpm is not None else None,
        },
        {
            "name": "resolution",
            "passed": aspect_ok,
            "measured": f"{width}x{height}",
            "band": [round(bar.aspect, 6), round(bar.aspect_tolerance, 6)],
            "reference": f"{reference.width}x{reference.height}",
        },
        {
            "name": "chapters",
            "passed": (chapters > 0) if bar.chapters_required else None,
            "measured": chapters,
            "band": None,
            "reference": reference.chapter_count,
        },
    ]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def scorecard_path(data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID) -> Path:
    return job_dir(data_dir, tenant_id, job_id) / SCORECARD_FILE


def load_scorecard(data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    """The job's saved scorecard, or None. It is always read from this tenant's own job folder."""
    path = scorecard_path(data_dir, tenant_id, job_id)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _save(path: Path, card: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(card, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _last_gate(stages: dict, stage: str) -> dict | None:
    gates = (stages.get(stage) or {}).get("gates") or []
    return gates[-1] if gates else None


def _director_artifact(folder: Path, stage: str) -> dict | None:
    from video_studio.director.runner import ORDER

    path = folder / "director" / f"{ORDER.index(stage) + 1:02d}_{stage}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _gate_clear(gate: dict) -> bool:
    """A gate that passed on a real judgement. A degraded gate (no judge, or the cost cap) passed on rules only."""
    return bool(gate.get("passed")) and not gate.get("degraded")


def _rubric(stages: dict, folder: Path) -> dict:
    gate = _last_gate(stages, "critic")
    if gate is None:
        return {"applicable": False}
    critique = _director_artifact(folder, "critic") or {}
    score, threshold = gate.get("score"), gate.get("threshold")
    passed = _gate_clear(gate) and score is not None
    return {
        "applicable": True,
        "passed": passed,
        "total": score,
        "threshold": threshold,
        "scores": critique.get("scores"),
        "problems": list(gate.get("problems") or [])[:10],
    }


def _claims(stages: dict, folder: Path) -> dict:
    gate = _last_gate(stages, "verify")
    if gate is None:
        return {"applicable": False}
    verification = _director_artifact(folder, "verify") or {}
    method = verification.get("method")
    rows = verification.get("rows") or []
    passed = _gate_clear(gate) and method not in (None, "skipped")
    return {
        "applicable": True,
        "passed": passed,
        "method": method,
        "coverage": verification.get("coverage"),
        "rows": len(rows),
        "changed": sum(1 for r in rows if isinstance(r, dict) and r.get("action") in ("rewritten", "removed")),
        "problems": list(gate.get("problems") or [])[:10],
    }


def _final_qa(stages: dict) -> dict:
    gate = _last_gate(stages, "final_qa")
    if gate is None:
        return {"applicable": False}
    return {
        "applicable": True,
        "passed": _gate_clear(gate) and gate.get("score") is not None,
        "total": gate.get("score"),
        "threshold": gate.get("threshold"),
        "problems": list(gate.get("problems") or [])[:10],
    }


def _director_stages(folder: Path) -> dict | None:
    try:
        raw = json.loads((folder / "director" / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    stages = raw.get("stages") if isinstance(raw, dict) else None
    return stages if isinstance(stages, dict) else None


def _chapter_starts(meta: dict) -> list[float]:
    from video_studio.metadata import _valid_chapters

    return [
        start_ms / 1000.0 for start_ms, _ in _valid_chapters(meta.get("chapters"), medical=bool(meta.get("medical")))
    ]


def _measure_video(folder: Path, reference: Any, meta: dict, timeout_s: float) -> Any:
    from video_studio.intel.profile import (
        DEFAULT_SCENE_THRESHOLD,
        assemble_profile,
        detect_hard_cuts,
        probe_video_stream,
    )

    video = folder / "output.mp4"
    threshold = reference.scene_threshold if reference is not None else DEFAULT_SCENE_THRESHOLD
    probed = probe_video_stream(video, timeout_s=timeout_s)
    cuts = detect_hard_cuts(video, scene_threshold=threshold, timeout_s=timeout_s)
    captions = folder / "captions.srt"
    starts = _chapter_starts(meta)
    return (
        probed,
        assemble_profile(
            duration_s=probed.duration_s,
            width=probed.width,
            height=probed.height,
            fps=probed.fps,
            cut_times_s=cuts,
            scene_threshold=threshold,
            captions_text=captions.read_text(errors="replace") if captions.is_file() else None,
            chapters=starts or None,
        ),
        len(starts),
    )


def _shape_for(reference: Any) -> str:
    if reference is None or reference.height > reference.width:
        return "vertical"
    return "landscape" if reference.width > reference.height else "square"


def _numeric(data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID, shape: str) -> dict:
    from video_studio.agent.grader import Brief, CannotMeasure, grade

    try:
        result = grade(data_dir, tenant_id, job_id, Brief(shape=shape))
    except CannotMeasure as exc:
        return {"passed": False, "checks": [{"name": "measure", "passed": False, "detail": str(exc)}]}
    return {
        "passed": result.passed,
        "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail} for c in result.checks],
    }


def _technical(folder: Path) -> dict:
    from video_studio.director.measure import measure
    from video_studio.providers.base import ProviderError

    try:
        problems = measure(folder / "output.mp4").problems()
    except ProviderError as exc:
        return {"passed": False, "problems": [f"could not measure the file: {exc}"]}
    return {"passed": not problems, "problems": problems[:20]}


def build_scorecard(
    data_dir: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    reference: Any,
    *,
    timeout_s: float = 120.0,
    previous: dict | None = None,
) -> dict:
    """Measure one finished job and return its scorecard (not yet saved). `reference` is an intel ReferenceProfile
    or None when the template has none; without one the pace bar cannot be derived and the video needs review."""
    folder = job_dir(data_dir, tenant_id, job_id)
    video = folder / "output.mp4"
    if not video.is_file():
        raise ScorecardError("the job has no output.mp4 to score")
    sha = _sha256(video)
    try:
        meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    defects: list[str] = []
    measured: dict | None = None
    pacing: list[dict] = []
    measure_error: str | None = None
    chapters = 0
    try:
        probed, candidate, chapters = _measure_video(folder, reference, meta, timeout_s)
        measured = {
            "duration_s": round(probed.duration_s, 3),
            "width": probed.width,
            "height": probed.height,
            "fps": round(probed.fps, 3),
            "cuts_per_min": round(candidate.cuts_per_min, 3),
            "median_shot_s": round(candidate.shot_lengths.median, 3),
            "wpm": round(candidate.wpm, 1) if candidate.wpm is not None else None,
            "word_count": candidate.word_count,
            "chapter_count": chapters,
        }
        if reference is not None:
            pacing = pace_checks(
                derive_bar(reference), candidate, reference, width=probed.width, height=probed.height, chapters=chapters
            )
    except Exception as exc:  # any measurement failure is a defect in the report, never a crash of the job
        measure_error = f"could not measure the video: {exc}"

    if reference is None:
        defects.append("no reference profile for this template: the pace bar cannot be derived")
    if measure_error:
        defects.append(measure_error)
    defects += [f"pace {c['name']}: measured {c['measured']}, band {c['band']}" for c in pacing if c["passed"] is False]

    stages = _director_stages(folder)
    rubric = _rubric(stages, folder) if stages is not None else {"applicable": False}
    claims = _claims(stages, folder) if stages is not None else {"applicable": False}
    final_qa = _final_qa(stages) if stages is not None else {"applicable": False}
    for name, part in (("script rubric", rubric), ("claim check", claims), ("final QA", final_qa)):
        if part.get("applicable") and not part.get("passed"):
            detail = part.get("problems") or ["below the bar or not judged"]
            defects.append(f"{name} failed: {'; '.join(detail)[:300]}")

    numeric = _numeric(data_dir, tenant_id, job_id, _shape_for(reference))
    defects += [f"numeric {c['name']}: {c['detail']}" for c in numeric["checks"] if not c["passed"]]
    technical = _technical(folder)
    defects += [f"technical: {p}" for p in technical["problems"]]

    checks_ok = [c["passed"] for c in pacing if c["passed"] is not None]
    checks_ok += [part["passed"] for part in (rubric, claims, final_qa) if part.get("applicable")]
    checks_ok += [numeric["passed"], technical["passed"]]
    passing = reference is not None and measured is not None and all(checks_ok)
    verdict = {"verdict": "pending", "note": "", "at": None}
    if previous and previous.get("output_sha256") == sha and isinstance(previous.get("human_verdict"), dict):
        verdict = previous["human_verdict"]

    return {
        "schema": SCHEMA_VERSION,
        "job_id": str(job_id),
        "status": OK if passing else NEEDS_REVIEW,
        "output_sha256": sha,
        "reference": (
            {
                "profile_id": None,
                "width": reference.width,
                "height": reference.height,
                "fps": reference.fps,
                "duration_s": reference.duration_s,
                "cuts_per_min": reference.cuts_per_min,
                "median_shot_s": reference.shot_lengths.median,
                "wpm": reference.wpm,
                "chapter_count": reference.chapter_count,
            }
            if reference is not None
            else None
        ),
        "bar": {
            "pace": derive_bar(reference).as_dict() if reference is not None else None,
            "rubric_min": rubric.get("threshold"),
            "final_qa_min": final_qa.get("threshold"),
        },
        "measured": measured,
        "pacing": pacing,
        "rubric": rubric,
        "claims": claims,
        "final_qa": final_qa,
        "numeric": numeric,
        "technical": technical,
        "defects": defects,
        "human_verdict": verdict,
        "computed_at": datetime.now(UTC).isoformat(),
    }


def compute_for_job(
    data_dir: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    reference_profile_id: str | None,
    timeout_s: float = 120.0,
) -> dict:
    """Score a job against the tenant's reference profile `reference_profile_id` and save scorecard.json.

    The profile is read from this tenant's intel directory only. A job that is re-scored keeps its human verdict
    only while the file is unchanged."""
    from video_studio.intel.profile import load_profile

    folder = job_dir(data_dir, tenant_id, job_id)
    folder.mkdir(parents=True, exist_ok=True)
    reference = load_profile(data_dir, tenant_id, reference_profile_id) if reference_profile_id else None
    previous = load_scorecard(data_dir, tenant_id, job_id)
    card = build_scorecard(data_dir, tenant_id, job_id, reference, timeout_s=timeout_s, previous=previous)
    if card["reference"] is not None:
        card["reference"]["profile_id"] = reference_profile_id
    _save(folder / SCORECARD_FILE, card)
    return card


def set_verdict(data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID, verdict: str, note: str = "") -> dict:
    """Record the human verdict on the job's current scorecard. Only `rejected` blocks publication; `accepted`
    records that a person read the report. Publication still needs its own approval."""
    if verdict not in VERDICTS:
        raise ScorecardError(f"verdict must be one of {', '.join(VERDICTS)}")
    card = load_scorecard(data_dir, tenant_id, job_id)
    if card is None:
        raise ScorecardError("no scorecard yet: run the scorecard first")
    card["human_verdict"] = {
        "verdict": verdict,
        "note": note.strip()[:500],
        "at": datetime.now(UTC).isoformat() if verdict != "pending" else None,
    }
    _save(scorecard_path(data_dir, tenant_id, job_id), card)
    return card


def with_publish_gate(data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID, card: dict) -> dict:
    """The scorecard plus whether publication is open for the file it measured, and why not."""
    reason = publication_block(data_dir, tenant_id, job_id, card.get("output_sha256") or "")
    return {**card, "publish_gate": {"open": reason is None, "reason": reason}}


def publication_block(
    data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID | None, artifact_sha256: str
) -> str | None:
    """Why a publication of this file may not be approved, or None when the gate is open.

    Quality over volume: a video needs a passing scorecard for this exact file, and no human rejection."""
    if job_id is None:
        return "this video was not made by a job, so it has no scorecard and cannot be published"
    card = load_scorecard(data_dir, tenant_id, job_id)
    if card is None:
        return "no scorecard for this video: run `video-studio scorecard run <job>` first"
    if card.get("output_sha256") != artifact_sha256:
        return "the scorecard is for a different video file: run `video-studio scorecard run <job>` again"
    if card.get("status") != OK:
        failed = "; ".join(card.get("defects") or []) or "no reason recorded"
        return f"needs_review: this video is below the quality bar ({failed[:400]})"
    verdict = (card.get("human_verdict") or {}).get("verdict")
    if verdict == "rejected":
        note = (card.get("human_verdict") or {}).get("note") or ""
        return f"a reviewer rejected this video in its scorecard{': ' + note if note else ''}"
    return None
