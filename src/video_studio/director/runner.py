"""Runs the director stages in order with quality gates, retries, resume and the per-job cost cap.

Every stage writes <job>/director/<NN>_<stage>.json and its record (attempts, gate results, tokens, cost, seconds)
to <job>/director/state.json after each attempt. A rerun of the same job directory (worker retry after a crash or
a transient error) loads every passed stage's artifact and continues at the first stage that has not passed.

Stages run in retry groups: when a gate fails, its group restarts from the group's first stage with the gate's
feedback, at most `max_retries` times; then the job fails with the gate's reason. Groups:
script -> critic -> verify (critic/verifier feedback goes to the writer), assets -> vision (rejected shots are
searched again), assembly -> final QA (QA fixes are applied on the re-render). Every other stage is its own group.
"""

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel

from video_studio.config import Settings
from video_studio.director import assemble, media, plan, script, shots, timing, voice
from video_studio.director.context import Ctx, DirectorDeps
from video_studio.director.llm import Director, DirectorConfig
from video_studio.director.models import (
    AnglePlan,
    Assembly,
    AssetSet,
    Brief,
    CandidatePool,
    Critique,
    DirectorScript,
    FinalQA,
    GateResult,
    Outline,
    Published,
    ResearchArtifact,
    ShotList,
    StageRecord,
    Timing,
    Verification,
    Voice,
)
from video_studio.providers.base import ProviderError
from video_studio.research.llm import Budget, Usage
from video_studio.templates import DEFAULT_TEMPLATE, Template, get_template

log = logging.getLogger(__name__)

Run = Callable[[Ctx, str], BaseModel | None]
Gate = Callable[[Ctx, BaseModel | None], GateResult]

# name -> (label shown to users, artifact model, run, gate)
STAGES: dict[str, tuple[str, type, Run, Gate]] = {
    "brief": ("Brief", Brief, plan.run_brief, plan.gate_brief),
    "research": ("Research", ResearchArtifact, plan.run_research, plan.gate_research),
    "angle": ("Angle & hook", AnglePlan, plan.run_angle, plan.gate_angle),
    "outline": ("Outline", Outline, plan.run_outline, plan.gate_outline),
    "script": ("Script", DirectorScript, script.run_script, script.gate_script),
    "critic": ("Script critic", Critique, script.run_critic, script.gate_critic),
    "verify": ("Fact check", Verification, script.run_verify, script.gate_verify),
    "shots": ("Shot list", ShotList, shots.run_shots, shots.gate_shots),
    "assets": ("Visuals", CandidatePool, media.run_assets, media.gate_assets),
    "vision": ("Vision QA", AssetSet, media.run_vision, media.gate_vision),
    "voice": ("Voice", Voice, voice.run_voice, voice.gate_voice),
    "timing": ("Timing", Timing, timing.run_timing, timing.gate_timing),
    "assembly": ("Assembly", Assembly, assemble.run_assembly, assemble.gate_assembly),
    "final_qa": ("Final QA", FinalQA, assemble.run_final_qa, assemble.gate_final_qa),
    "publish": ("Publish", Published, assemble.run_publish, assemble.gate_publish),
}
GROUPS: list[tuple[str, ...]] = [
    ("brief",),
    ("research",),
    ("angle",),
    ("outline",),
    ("script", "critic", "verify"),
    ("shots",),
    ("assets", "vision"),
    ("voice",),
    ("timing",),
    ("assembly", "final_qa"),
    ("publish",),
]
ORDER = [s for g in GROUPS for s in g]
# Share of a typical job's wall time per stage; only for the progress bar.
WEIGHTS = {
    "brief": 0.01,
    "research": 0.05,
    "angle": 0.03,
    "outline": 0.03,
    "script": 0.05,
    "critic": 0.02,
    "verify": 0.03,
    "shots": 0.04,
    "assets": 0.08,
    "vision": 0.08,
    "voice": 0.10,
    "timing": 0.03,
    "assembly": 0.40,
    "final_qa": 0.04,
    "publish": 0.01,
}


class Cancelled(Exception):
    pass


class GateFailed(ProviderError):
    """A stage's quality gate still failed after its retries. The message is shown to the user."""

    def __init__(self, stage: str, gate: GateResult, attempts: int) -> None:
        reasons = "; ".join(gate.problems[:3]) or "no reason given"
        super().__init__(
            f"Quality gate '{STAGES[stage][0]}' failed after {attempts} attempt(s): {reasons}", retryable=False
        )
        self.stage = stage


def config_from(settings: Settings) -> DirectorConfig:
    return DirectorConfig(
        models={
            "writer": settings.director_writer_model,
            "judge": settings.director_judge_model,
            "vision": settings.director_vision_model,
            "cheap": settings.director_cheap_model,
            "orchestrator": settings.orchestrator_model,
            # The medical fact-check is a judge too: the cheap default contradicted itself (removed a hook its own
            # reason called supported), so the director uses the judge model unless one is set explicitly.
            "verify": settings.research_verify_model or settings.director_judge_model,
        },
        max_usd=settings.director_max_usd_per_job,
        candidates=settings.director_candidates,
        max_retries=settings.director_max_retries,
    )


def _write(path: Path, data: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)


def artifact_path(job_dir: Path, stage: str) -> Path:
    return job_dir / "director" / f"{ORDER.index(stage) + 1:02d}_{stage}.json"


class State:
    def __init__(self, job_dir: Path) -> None:
        self.path = job_dir / "director" / "state.json"
        raw = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.records = {s: StageRecord.model_validate(raw.get("stages", {}).get(s, {"stage": s})) for s in ORDER}
        self.usage = [Usage(**u) for u in raw.get("usage", [])]
        self.failed: dict | None = raw.get("failed")

    def save(self, usage: list[Usage]) -> None:
        _write(
            self.path,
            {
                "version": 1,
                "stages": {s: r.model_dump(mode="json") for s, r in self.records.items()},
                "usage": [u.__dict__ for u in usage],
                "failed": self.failed,
            },
        )


def stage_summary(state: State, director: Director) -> dict:
    return {
        "pipeline": "director",
        "cost_usd": round(director.spent, 4),
        "cap_usd": director.config.max_usd,
        "degraded": director.degraded,
        "models": director.config.models,
        "failed": state.failed,
        "stages": [
            {
                "id": s,
                "label": STAGES[s][0],
                "status": r.status,
                "attempts": r.attempts,
                "score": r.score,
                "threshold": r.gates[-1].threshold if r.gates else None,
                "degraded": bool(r.gates and r.gates[-1].degraded),
                "problems": r.gates[-1].problems[:5] if r.gates else [],
                "cost_usd": round(r.cost_usd, 5),
                "tokens": r.tokens,
                "seconds": round(r.seconds, 1),
            }
            for s, r in state.records.items()
        ],
    }


def run_director(
    topic: str,
    job_dir: Path,
    deps: DirectorDeps,
    settings: Settings,
    template: Template | None = None,
    max_duration_ms: int | None = None,
    seed: str | None = None,
    on_stage: Callable[[str], None] = lambda _s: None,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_progress: Callable[[float, str], None] = lambda _f, _d: None,
    config: DirectorConfig | None = None,
    until: str | None = None,
) -> dict:
    """Run (or resume) every stage. With `until`, stop after that stage's group and return the stage summary
    (a plan-only run: brief to shot list without paying for media or rendering)."""
    (job_dir / "director").mkdir(parents=True, exist_ok=True)
    state = State(job_dir)
    existing_output = (job_dir / "output.mp4").exists()
    state.failed = None  # a rerun starts clean; it is set again if this run fails
    config = config or config_from(settings)
    budget = Budget(config.max_usd, config.max_seconds)
    budget.usage = list(state.usage)  # a resumed job keeps what it already spent
    director = Director(deps.chat, config, budget)
    done_before = {s: sum(WEIGHTS[x] for x in ORDER[: ORDER.index(s)]) for s in ORDER}

    def progress(stage: str, fraction: float, detail: str) -> None:
        on_progress(round(done_before[stage] + WEIGHTS[stage] * min(max(fraction, 0.0), 1.0), 4), f"{stage}: {detail}")

    ctx = Ctx(
        topic=topic,
        job_dir=job_dir,
        settings=settings,
        template=template or get_template(DEFAULT_TEMPLATE),
        director=director,
        deps=deps,
        max_duration_ms=max_duration_ms,
        seed=seed or job_dir.name,
        progress=progress,
    )

    def load(stage: str) -> None:
        raw = json.loads(artifact_path(job_dir, stage).read_text())
        ctx.artifacts[stage] = None if raw is None else STAGES[stage][1].model_validate(raw)  # type: ignore[assignment]
        if stage == "research" and raw and raw.get("active") and (job_dir / "research.json").exists():
            from video_studio.research import FactSheet

            ctx.sheet = FactSheet.model_validate_json((job_dir / "research.json").read_text())

    def passed(stage: str) -> bool:
        saved = state.records[stage].status == "passed" and artifact_path(job_dir, stage).exists()
        if stage != "timing":
            return saved
        if not saved:
            if state.records[stage].status == "passed":
                raise ProviderError("Saved timing artifact is missing; create a new job.", retryable=False)
            if any(state.records[s].status == "passed" for s in ("assembly", "final_qa", "publish")):
                raise ProviderError(
                    "Timing state is inconsistent with saved output; create a new job.", retryable=False
                )
            return False
        try:
            previous = json.loads((ctx.dir / "timing-inputs.json").read_text())
            current = timing.timing_binding(ctx, artifact_path(job_dir, stage))
        except (OSError, ValueError, TypeError, KeyError):
            current, previous = None, None
        if current is None or previous != current:
            raise ProviderError(
                "Saved timing inputs changed or cannot be verified; create a new job to preserve existing output.",
                retryable=False,
            )
        return True

    def attempt(stage: str, feedback: str) -> GateResult:
        if stage in {"timing", "assembly"} and existing_output:
            raise ProviderError(
                "Existing video output prevents rerunning timing or assembly; create a new job.", retryable=False
            )
        if is_cancelled():
            raise Cancelled(stage)
        on_stage(stage)
        progress(stage, 0.0, "started")
        rec = state.records[stage]
        rec.status, rec.attempts = "running", rec.attempts + 1
        state.save(budget.usage)
        mark, t0 = len(budget.usage), time.monotonic()
        try:
            _, _, run, gate_fn = STAGES[stage]
            art = run(ctx, feedback)
            ctx.artifacts[stage] = art  # type: ignore[assignment]
            _write(artifact_path(job_dir, stage), None if art is None else art.model_dump(mode="json"))
            gate = gate_fn(ctx, art)
            if stage == "timing" and gate.passed:
                binding = timing.timing_binding(ctx, artifact_path(job_dir, stage))
                if binding is not None:
                    _write(ctx.dir / "timing-inputs.json", binding)
        finally:
            spent = budget.usage[mark:]
            rec.cost_usd = round(rec.cost_usd + sum(u.cost_usd for u in spent), 6)
            rec.tokens += sum(u.prompt_tokens + u.completion_tokens for u in spent)
            rec.seconds = round(rec.seconds + time.monotonic() - t0, 2)
            state.save(budget.usage)
        rec.gates.append(gate)
        rec.status = "passed" if gate.passed else "failed"
        rec.artifact = artifact_path(job_dir, stage).name
        state.save(budget.usage)
        log.info(
            "director stage",
            extra={
                "stage": stage,
                "attempt": rec.attempts,
                "passed": gate.passed,
                "score": gate.score,
                "cost_usd": round(sum(u.cost_usd for u in spent), 6),
                "tokens": sum(u.prompt_tokens + u.completion_tokens for u in spent),
                "seconds": round(time.monotonic() - t0, 2),
                "spent_usd": director.spent,
            },
        )
        return gate

    try:
        for group in GROUPS:
            start = 0
            # Failed groups bypass passed(); do not rerun timing while an old
            # downstream artifact remains marked passed and could be reused.
            if "timing" in group and state.records["timing"].status != "passed":
                if any(state.records[s].status == "passed" for s in ("assembly", "final_qa", "publish")):
                    raise ProviderError(
                        "Timing state is inconsistent with saved output; create a new job.", retryable=False
                    )
            # A group whose gate failed reruns from its first stage (the cause may sit upstream in the group);
            # one cut off mid-stage (crash, transient error) continues at that stage.
            if not any(state.records[s].status == "failed" for s in group):
                while start < len(group) and passed(group[start]):
                    load(group[start])
                    start += 1
            if start == len(group):
                if until in group:
                    break
                continue
            feedback, tries = "", 0
            while True:
                tries += 1
                failure: tuple[str, GateResult] | None = None
                for stage in group[start:]:
                    gate = attempt(stage, feedback)
                    if not gate.passed:
                        failure = (stage, gate)
                        break
                if failure is None:
                    break
                stage, gate = failure
                if tries > config.max_retries or gate.final:
                    raise GateFailed(stage, gate, tries)
                feedback, start = gate.feedback or "\n".join(gate.problems), 0
                log.info("director retry", extra={"stage": stage, "group": group[0], "try": tries + 1})
            if until in group:
                break
    except (ProviderError, Cancelled) as exc:
        if not isinstance(exc, Cancelled) and not getattr(exc, "retryable", False):
            stage = getattr(exc, "stage", None) or next((s for s in ORDER if state.records[s].status != "passed"), "")
            state.failed = {"stage": stage, "reason": str(exc)[:500]}
        state.save(budget.usage)
        _write(job_dir / "director" / "summary.json", stage_summary(state, director))
        raise

    if until is not None:
        partial = stage_summary(state, director)
        _write(job_dir / "director" / "summary.json", partial)
        return partial

    from video_studio.render import verify_output
    from video_studio.timeline import Timeline

    tl = Timeline.model_validate_json((job_dir / "timeline.json").read_text())
    out = job_dir / "output.mp4"
    summary = verify_output(out, tl)
    final_script = shots.final_script(ctx)
    summary.update(
        {
            "sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
            "captions": len(tl.captions()),
            "scenes": len(tl.visuals()),
            "title": final_script.title,
            "director": stage_summary(state, director),
        }
    )
    if ctx.sheet is not None:
        research_cost = sum(u.cost_usd for u in budget.usage if u.step.split(":")[0] in ("entities", "synthesis"))
        summary["research"] = {
            "claims": len(ctx.sheet.claims),
            "sources": len(ctx.sheet.sources),
            "cost_usd": round(research_cost, 6),
        }
    _write(job_dir / "director" / "summary.json", summary["director"])
    _write(job_dir / "verify.json", summary)
    on_progress(1.0, "verified")
    return summary
