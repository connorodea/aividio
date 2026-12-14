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
import uuid
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel

from video_studio.config import Settings
from video_studio.director import assemble, generated_images, media, plan, script, shots, timing, voice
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
from video_studio.illustrate.provider import SvgKitMediaProvider
from video_studio.providers.base import ProviderError
from video_studio.research import FactSheet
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


def _check_cached_publish(ctx: Ctx, attempts: int) -> None:
    """Revalidate saved publication without rerendering, rewriting exports or calling providers."""
    published = ctx.artifacts.get("publish")
    if not isinstance(published, Published):
        gate = GateResult(passed=False, problems=["Saved publish artifact is invalid"], final=True)
    else:
        gate = assemble.gate_publish(ctx, published)
    if not gate.passed:
        raise GateFailed("publish", gate, attempts)


def _verify_published_output(ctx: Ctx, attempts: int) -> dict:
    """Probe the export and bind the returned summary to the exact reviewed bytes."""
    from video_studio.render import RenderError, verify_output
    from video_studio.timeline import Timeline

    try:
        tl = Timeline.model_validate_json((ctx.job_dir / "timeline.json").read_text())
        summary = verify_output(ctx.job_dir / "output.mp4", tl)
        hashes = assemble._qa_artifact_hashes(ctx.job_dir)
        qa = ctx.artifacts.get("final_qa")
        if not isinstance(qa, FinalQA) or hashes != qa.media.get("artifact_sha256"):
            raise ProviderError("Published video or timeline changed before final verification", retryable=False)
    except (OSError, ValueError, RenderError, ProviderError) as exc:
        raise GateFailed("publish", GateResult(passed=False, problems=[str(exc)], final=True), attempts) from exc
    assembly = ctx.artifacts.get("assembly")
    if isinstance(assembly, Assembly) and assembly.finisher is not None:
        summary.update(finisher=assembly.finisher, finisher_reason=assembly.finisher_reason)
    summary.update(
        {
            "sha256": hashes["output.mp4"],
            "captions": len(tl.captions()),
            "scenes": len(tl.visuals()),
        }
    )
    return summary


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


def resolve_director_job_type(
    job_type: str,
    *,
    upload_approved: bool = False,
) -> tuple[str | None, tuple[str, ...]]:
    """Map a legacy or Studio `job_type` to Director stages while enforcing upload approval."""
    from video_studio.stage_runner import StageApprovalError, resolve_job_type_plan

    plan = resolve_job_type_plan(job_type)
    if plan.requires_approval and not upload_approved:
        raise StageApprovalError(
            f"director job_type {plan.job_type!r} requires explicit release approval (upload_approved=True)"
        )
    valid_stages = tuple(s for s in plan.director_stages if s in ORDER)
    until = None if (plan.job_type == "full_pipeline" or not valid_stages) else valid_stages[-1]
    return until, valid_stages


class State:
    def __init__(self, job_dir: Path) -> None:
        self.path = job_dir / "director" / "state.json"
        raw = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.records = {s: StageRecord.model_validate(raw.get("stages", {}).get(s, {"stage": s})) for s in ORDER}
        self.usage = [Usage(**u) for u in raw.get("usage", [])]
        self.failed: dict | None = raw.get("failed")
        self.retry_stage: dict[str, str] = raw.get("retry_stage", {})
        self.request: dict | None = raw.get("request")
        self.script_artifact_hashes: dict[str, str] = raw.get("script_artifact_hashes", {})
        self.research_hashes: dict[str, str] = raw.get("research_hashes", {})
        self.vision_hash: str | None = raw.get("vision_hash")
        self.voice_hash: str | None = raw.get("voice_hash")
        self.assembly_hashes: dict[str, str] | None = raw.get("assembly_hashes")
        self.publication_hashes: dict[str, str] | None = raw.get("publication_hashes")
        self.cost_high_water: dict[str, float] = raw.get("cost_high_water", {})

    def save(self, usage: list[Usage]) -> None:
        _write(
            self.path,
            {
                "version": 1,
                "stages": {s: r.model_dump(mode="json") for s, r in self.records.items()},
                "usage": [u.__dict__ for u in usage],
                "failed": self.failed,
                "retry_stage": self.retry_stage,
                "request": self.request,
                "script_artifact_hashes": self.script_artifact_hashes,
                "research_hashes": self.research_hashes,
                "vision_hash": self.vision_hash,
                "voice_hash": self.voice_hash,
                "assembly_hashes": self.assembly_hashes,
                "publication_hashes": self.publication_hashes,
                "cost_high_water": self.cost_high_water,
            },
        )


class CheckpointError(ProviderError):
    """A passed stage cannot be resumed without its valid persisted artifact."""

    def __init__(self, stage: str, reason: str = "artifact is missing") -> None:
        super().__init__(f"Saved {stage} {reason}; create a new job.", retryable=False)
        self.stage = stage


def _require_same_request(state: State, ctx: Ctx) -> None:
    """Bind newly created checkpoints to the immutable inputs of the requested video."""
    template = ctx.template.model_dump(mode="json")
    # Preserve the exact pre-extension fingerprint for legacy/default short templates.
    if template.get("director_max_narration_s") is None:
        template.pop("director_max_narration_s", None)
    # A default portrait canvas did not exist in older saved request fingerprints.
    # Non-default canvases remain bound, so a landscape job cannot resume as portrait.
    if template.get("canvas") == [1080, 1920]:
        template.pop("canvas")
    request = {
        "topic": ctx.topic,
        "template": template,
        "max_duration_ms": ctx.max_duration_ms,
        "seed": ctx.seed,
        "voice": ctx.deps.voice,
    }
    if generated_images.required(ctx):
        request["openrouter_image_model"] = ctx.settings.openrouter_image_model
        request["openrouter_image_review_version"] = 1
        if state.path.exists() and (state.request is None or "openrouter_image_model" not in state.request):
            raise CheckpointError("brief", "image provider was not bound to the original request")
    fallback = getattr(ctx.deps, "fallback_media", None)
    if isinstance(fallback, SvgKitMediaProvider):
        digest = fallback.manifest_digest()
        if digest is None:
            raise CheckpointError("brief", "doodle scene source has no stable manifest")
        request["doodle_manifest_sha256"] = digest
        if state.path.exists() and (state.request is None or "doodle_manifest_sha256" not in state.request):
            raise CheckpointError("brief", "doodle manifest was not bound to the original request")
    active_bible = getattr(ctx, "style_bible", None)
    if active_bible is not None:
        request["style_bible_id"] = active_bible.get("id")
        request["style_bible_version"] = active_bible.get("version")
    captions = getattr(ctx, "captions", None)
    if captions is not None:
        request["captions"] = {
            "style": captions.style,
            "emoji": captions.emoji,
            "font_id": captions.font_id,
            "font_sha256": captions.font_sha256,
        }
    look = getattr(ctx, "look", None)
    if look is not None and not look.is_default():
        request["look"] = look.model_dump(mode="json")
    library_media = getattr(ctx, "library_media", None)
    if library_media:
        request["library_media"] = library_media
    brand_kit_id = getattr(ctx, "brand_kit_id", None)
    if brand_kit_id is not None:
        request["brand_kit_id"] = str(brand_kit_id)
    character_id = getattr(ctx, "character_id", None)
    if character_id is not None:
        request["character_id"] = str(character_id)
    if state.request is not None:
        if state.request != request:
            raise CheckpointError("brief", "request inputs changed")
    elif not state.path.exists():
        # Do not retroactively attest to inputs of legacy checkpoints.
        state.request = request


def _read_passed_artifact(
    job_dir: Path, stage: str, record: StageRecord, digest: str | None = None
) -> BaseModel | None:
    path = artifact_path(job_dir, stage)
    if not path.is_file():
        raise CheckpointError(stage)
    try:
        payload = path.read_bytes()
        raw = json.loads(payload)
        # A skipped critic is the only stage allowed to persist JSON null.
        if raw is None and stage == "critic" and record.gates and record.gates[-1].degraded:
            artifact = None
        else:
            artifact = STAGES[stage][1].model_validate(raw)
    except (OSError, ValueError, TypeError) as exc:
        raise CheckpointError(stage, "artifact is invalid") from exc
    if digest is not None and hashlib.sha256(payload).hexdigest() != digest:
        raise CheckpointError(stage, "artifact differs from its approved checkpoint")
    return artifact


def _read_saved_fact_sheet(job_dir: Path, artifact: ResearchArtifact, digest: str | None = None) -> FactSheet | None:
    if not artifact.active:
        return None
    path = job_dir / "research.json"
    if not path.is_file():
        raise CheckpointError("research", "fact sheet is missing")
    try:
        payload = path.read_bytes()
        sheet = FactSheet.model_validate_json(payload)
    except (OSError, ValueError, TypeError) as exc:
        raise CheckpointError("research", "fact sheet is invalid") from exc
    if len(sheet.claims) != artifact.claims or len(sheet.sources) != artifact.sources:
        raise CheckpointError("research", "fact sheet counts do not match the checkpoint")
    if digest is not None and hashlib.sha256(payload).hexdigest() != digest:
        raise CheckpointError("research", "fact sheet differs from its approved checkpoint")
    return sheet


def _research_hashes(job_dir: Path, artifact: ResearchArtifact) -> dict[str, str]:
    """Bind the research decision and, when active, the exact evidence sidecar."""
    paths = {"artifact": artifact_path(job_dir, "research")}
    if artifact.active:
        paths["sheet"] = job_dir / "research.json"
    try:
        return {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in paths.items()}
    except OSError as exc:
        raise CheckpointError("research", "evidence cannot be bound") from exc


def _checkpoint_digest(state: State, stage: str) -> str | None:
    if stage == "research":
        return state.research_hashes.get("artifact")
    if stage == "vision":
        return state.vision_hash
    if stage == "voice":
        return state.voice_hash
    return state.script_artifact_hashes.get(stage)


def _require_ordered_checkpoint(state: State) -> None:
    """A saved run can only have a contiguous prefix of passed stages."""
    unfinished = None
    for stage, record in state.records.items():
        if record.status != "passed":
            if unfinished is None:
                unfinished = stage
        elif unfinished is not None:
            if unfinished == "timing":
                # Preserve the existing timing-specific diagnostic.
                raise ProviderError(
                    "Timing state is inconsistent with saved output; create a new job.", retryable=False
                )
            raise CheckpointError(unfinished, f"checkpoint is not passed before passed {stage}")


def _require_saved_visuals(job_dir: Path, assets: AssetSet) -> None:
    """Check selected media against the bytes recorded by the vision stage."""
    root = job_dir.resolve()
    checked: dict[Path, str] = {}
    for choice in assets.choices:
        if choice.candidate is None:
            continue
        if not choice.file or not choice.sha256:
            raise CheckpointError("vision", "selected media has no integrity record")
        relative = Path(choice.file)
        try:
            path = (root / relative).resolve()
            if relative.is_absolute() or not path.is_relative_to(root):
                raise CheckpointError("vision", "selected media is outside the job directory")
            if path not in checked:
                if not path.is_file():
                    raise CheckpointError("vision", "selected media is missing")
                with path.open("rb") as stream:
                    checked[path] = hashlib.file_digest(stream, "sha256").hexdigest()
        except CheckpointError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise CheckpointError("vision", "selected media cannot be read") from exc
        if checked[path] != choice.sha256:
            raise CheckpointError("vision", "selected media differs from its approved checkpoint")


def _require_saved_narration(job_dir: Path, artifact: Voice) -> None:
    """Verify approved narration before timing, including a resume before timing has passed."""
    root = job_dir.resolve()
    relative = Path(artifact.file)
    if not artifact.sha256:
        raise CheckpointError("voice", "narration has no integrity record")
    try:
        path = (root / relative).resolve()
        if relative.is_absolute() or not path.is_relative_to(root):
            raise CheckpointError("voice", "narration is outside the job directory")
        if not path.is_file():
            raise CheckpointError("voice", "narration is missing")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except CheckpointError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise CheckpointError("voice", "narration cannot be read") from exc
    if digest != artifact.sha256:
        raise CheckpointError("voice", "narration differs from its approved checkpoint")


def _assembly_hashes(job_dir: Path, artifact: Assembly) -> dict[str, str]:
    """Bind the render and timeline before a later final QA attempt can reuse them."""
    if artifact.output != "output.mp4" or artifact.timeline != "timeline.json":
        raise CheckpointError("assembly", "artifact names are invalid")
    root = job_dir.resolve()
    paths = {
        "artifact": artifact_path(job_dir, "assembly"),
        "output": root / artifact.output,
        "timeline": root / artifact.timeline,
    }
    hashes = {}
    for key, path in paths.items():
        try:
            path = path.resolve()
            if not path.is_relative_to(root):
                raise CheckpointError("assembly", "artifact is outside the job directory")
            if not path.is_file() or path.stat().st_size == 0:
                raise CheckpointError("assembly", "artifact is missing or empty")
            with path.open("rb") as stream:
                hashes[key] = hashlib.file_digest(stream, "sha256").hexdigest()
        except CheckpointError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise CheckpointError("assembly", "artifact cannot be read") from exc
    return hashes


def _require_saved_assembly(job_dir: Path, artifact: Assembly, state: State) -> None:
    # Legacy checkpoints lack an assembly attestation; do not manufacture one on resume.
    if state.assembly_hashes is not None and _assembly_hashes(job_dir, artifact) != state.assembly_hashes:
        raise CheckpointError("assembly", "artifact differs from its approved checkpoint")


def _require_saved_publication(
    job_dir: Path, artifact: Published, expected: dict[str, str] | None = None, *, bind: bool = False
) -> dict[str, str] | None:
    """Validate exports and bind their contents for new publication approvals."""
    required = {"output.mp4", "captions.srt", "timeline.json", "script.json", "media.json", "narration.json"}
    allowed = required | {"research.json", "verification.json", "description.txt"}
    names = set(artifact.files)
    if not required <= names or not names <= allowed or len(names) != len(artifact.files):
        raise CheckpointError("publish", "file manifest is invalid")
    root = job_dir.resolve()
    hashes: dict[str, str] = {}
    for name in artifact.files:
        try:
            path = (root / name).resolve()
            if not path.is_relative_to(root):
                raise CheckpointError("publish", f"{name} is outside the job directory")
            if not path.is_file() or path.stat().st_size == 0:
                raise CheckpointError("publish", f"{name} is missing or empty")
            if bind or expected is not None:
                with path.open("rb") as stream:
                    hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        except CheckpointError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise CheckpointError("publish", f"{name} cannot be read") from exc
    if expected is not None and hashes != expected:
        raise CheckpointError("publish", "exports differ from their approved checkpoint")
    return hashes if bind or expected is not None else None


def _require_passed_artifacts(job_dir: Path, state: State) -> None:
    # Check all stages before any provider call or retry group can mutate artifacts.
    # A failed group may otherwise bypass passed(), and downstream passed stages
    # could be reused against a different upstream artifact.
    for stage, record in state.records.items():
        if record.status == "passed":
            artifact = _read_passed_artifact(job_dir, stage, record, _checkpoint_digest(state, stage))
            if isinstance(artifact, ResearchArtifact):
                _read_saved_fact_sheet(job_dir, artifact, state.research_hashes.get("sheet"))
            if isinstance(artifact, AssetSet):
                _require_saved_visuals(job_dir, artifact)
            if isinstance(artifact, Voice):
                _require_saved_narration(job_dir, artifact)
            if isinstance(artifact, Assembly):
                _require_saved_assembly(job_dir, artifact, state)
            if isinstance(artifact, Published):
                _require_saved_publication(job_dir, artifact, state.publication_hashes)


def _begin_attempt(state: State, group: tuple[str, ...], stage: str, usage: list[Usage]) -> StageRecord:
    # A group replay invalidates downstream approvals before its first stage can
    # make a provider call. Keep attempt/cost/gate history and old files for repair.
    if stage == group[0]:
        for later in group[1:]:
            state.records[later].status = "pending"
            state.records[later].artifact = None
            state.script_artifact_hashes.pop(later, None)
    state.script_artifact_hashes.pop(stage, None)
    if stage == "vision" or (stage == group[0] and "vision" in group):
        state.vision_hash = None
    if stage == "voice":
        state.voice_hash = None
    if stage == "research":
        state.research_hashes.clear()
    if stage == "assembly":
        state.assembly_hashes = None
    if stage == "publish":
        state.publication_hashes = None
    rec = state.records[stage]
    rec.status, rec.attempts = "running", rec.attempts + 1
    state.save(usage)
    return rec


def _read_repair_script(job_dir: Path, state: State) -> DirectorScript | None:
    """Recover a prior draft as revision input, never as a passed script."""
    record = state.records["script"]
    path = artifact_path(job_dir, "script")
    if not record.gates or record.artifact != path.name:
        return None
    try:
        if not path.resolve().is_relative_to(job_dir.resolve()):
            return None
        return DirectorScript.model_validate_json(path.read_bytes())
    except (OSError, RuntimeError, ValueError, TypeError):
        # A failed/running stage's draft is optional; it must be re-generated
        # and pass every gate even when no usable previous draft survives.
        return None


def _retry_context(state: State, group: tuple[str, ...], max_retries: int) -> tuple[int, str]:
    """Count persisted gate failures, not worker invocations, and restore the last repair feedback."""
    failed = [(stage, gate) for stage in group for gate in state.records[stage].gates if not gate.passed]
    if not failed:
        return 0, ""
    # New checkpoints remember the failure order across stages. For legacy checkpoints,
    # only a currently failed stage unambiguously identifies the latest failure.
    latest = state.retry_stage.get(group[0])
    if latest is None:
        latest = next((stage for stage in group if state.records[stage].status == "failed"), None)
    last = next(((stage, gate) for stage, gate in reversed(failed) if stage == latest), None)
    terminal = next(((stage, gate) for stage, gate in reversed(failed) if gate.final), None)
    if terminal is not None or len(failed) > max_retries:
        stage, gate = terminal or last or failed[-1]
        raise GateFailed(stage, gate, len(failed))
    if last is None:
        return len(failed), ""
    gate = last[1]
    return len(failed), gate.feedback or "\n".join(gate.problems)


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
    style_bible: dict | None = None,
    *,
    tenant_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    look: object | None = None,
    captions: object | None = None,
    library_media: dict | None = None,
    brand_kit_id: object | None = None,
    character_id: object | None = None,
    character_identity_hash: str | None = None,
) -> dict:
    """Run (or resume) every stage. With `until`, stop after that stage's group and return the stage summary
    (a plan-only run: brief to shot list without paying for media or rendering)."""
    from video_studio.providers.budget import CostBudget

    (job_dir / "director").mkdir(parents=True, exist_ok=True)
    state = State(job_dir)
    existing_output = (job_dir / "output.mp4").exists()
    state.failed = None  # a rerun starts clean; it is set again if this run fails
    config = config or config_from(settings)
    ledger = (
        CostBudget.for_job(
            settings,
            config.max_usd,
            tenant_id=tenant_id,
            job_id=job_id,
            provider="director",
            model=config.models.get("writer", "director"),
        )
        if tenant_id is not None
        else None
    )
    budget = Budget(config.max_usd, config.max_seconds, ledger=ledger)
    budget.usage = list(state.usage)  # a resumed job keeps what it already spent
    director = Director(deps.chat, config, budget, cost_high_water=state.cost_high_water)
    done_before = {s: sum(WEIGHTS[x] for x in ORDER[: ORDER.index(s)]) for s in ORDER}

    def progress(stage: str, fraction: float, detail: str) -> None:
        on_progress(round(done_before[stage] + WEIGHTS[stage] * min(max(fraction, 0.0), 1.0), 4), f"{stage}: {detail}")

    def check_cancelled(stage: str) -> None:
        if is_cancelled():
            raise Cancelled(stage)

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
        check_cancelled=check_cancelled,
        style_bible=style_bible,
        look=look,  # type: ignore[arg-type]
        captions=captions,  # type: ignore[arg-type]
        library_media=library_media,
        brand_kit_id=brand_kit_id,
        character_id=character_id,
        character_identity_hash=character_identity_hash,
        tenant_id=tenant_id,
    )

    def load(stage: str) -> None:
        artifact = _read_passed_artifact(job_dir, stage, state.records[stage], _checkpoint_digest(state, stage))
        ctx.artifacts[stage] = artifact  # type: ignore[assignment]
        if isinstance(artifact, ResearchArtifact):
            ctx.sheet = _read_saved_fact_sheet(job_dir, artifact, state.research_hashes.get("sheet"))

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

    def attempt(group: tuple[str, ...], stage: str, feedback: str) -> GateResult:
        if stage in {"timing", "assembly"} and existing_output:
            raise ProviderError(
                "Existing video output prevents rerunning timing or assembly; create a new job.", retryable=False
            )
        if is_cancelled():
            raise Cancelled(stage)
        on_stage(stage)
        progress(stage, 0.0, "started")
        rec = _begin_attempt(state, group, stage, budget.usage)
        mark, t0 = len(budget.usage), time.monotonic()
        try:
            _, _, run, gate_fn = STAGES[stage]
            art = run(ctx, feedback)
            ctx.artifacts[stage] = art  # type: ignore[assignment]
            path = artifact_path(job_dir, stage)
            _write(path, None if art is None else art.model_dump(mode="json"))
            digest = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if stage in {"script", "critic", "verify", "vision", "voice"}
                else None
            )
            research_hashes = _research_hashes(job_dir, art) if isinstance(art, ResearchArtifact) else None
            # Validate path containment before the publication gate opens any export.
            publication_hashes = (
                _require_saved_publication(job_dir, art, bind=True) if isinstance(art, Published) else None
            )
            gate = gate_fn(ctx, art)
            assembly_hashes = _assembly_hashes(job_dir, art) if gate.passed and isinstance(art, Assembly) else None
            if stage == "timing" and gate.passed:
                binding = timing.timing_binding(ctx, artifact_path(job_dir, stage))
                if binding is not None:
                    _write(ctx.dir / "timing-inputs.json", binding)
        finally:
            spent = budget.usage[mark:]
            rec.cost_usd = round(rec.cost_usd + sum(u.cost_usd for u in spent), 6)
            rec.tokens += sum(u.prompt_tokens + u.completion_tokens for u in spent)
            rec.seconds = round(rec.seconds + time.monotonic() - t0, 2)
            state.cost_high_water = director.cost_high_water
            state.save(budget.usage)
        rec.gates.append(gate)
        if not gate.passed:
            state.retry_stage[group[0]] = stage
        rec.status = "passed" if gate.passed else "failed"
        if gate.passed and digest is not None:
            if stage == "vision":
                state.vision_hash = digest
            elif stage == "voice":
                state.voice_hash = digest
            else:
                state.script_artifact_hashes[stage] = digest
        if gate.passed and research_hashes is not None:
            state.research_hashes = research_hashes
        if assembly_hashes is not None:
            state.assembly_hashes = assembly_hashes
        if gate.passed and publication_hashes is not None:
            state.publication_hashes = publication_hashes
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
        _require_same_request(state, ctx)
        _require_ordered_checkpoint(state)
        _require_passed_artifacts(job_dir, state)
        for group in GROUPS:
            # Cached groups must observe cancellation too; they never call attempt().
            if is_cancelled():
                raise Cancelled(group[0])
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
                if group == ("publish",):
                    _check_cached_publish(ctx, state.records["publish"].attempts)
                if until in group:
                    break
                continue
            failures, feedback = _retry_context(state, group, config.max_retries)
            if group[0] == "script" and start == 0 and feedback:
                # Unlike a same-process retry, a resumed group has no prior
                # draft in memory. Restore it only as a hint for the writer.
                draft = _read_repair_script(job_dir, state)
                if draft is not None:
                    ctx.artifacts.setdefault("script", draft)
            while True:
                failure: tuple[str, GateResult] | None = None
                for stage in group[start:]:
                    gate = attempt(group, stage, feedback)
                    if not gate.passed:
                        failure = (stage, gate)
                        break
                if failure is None:
                    break
                stage, gate = failure
                failures += 1
                if failures > config.max_retries or gate.final:
                    raise GateFailed(stage, gate, failures)
                feedback, start = gate.feedback or "\n".join(gate.problems), 0
                log.info("director retry", extra={"stage": stage, "group": group[0], "try": failures + 1})
            if until in group:
                break
        if is_cancelled():
            raise Cancelled(group[-1])
        if until is None:
            summary = _verify_published_output(ctx, state.records["publish"].attempts)
            _require_saved_publication(job_dir, ctx.artifacts["publish"], state.publication_hashes)
            if is_cancelled():
                raise Cancelled("publish")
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

    if generated_images.required(ctx):
        from video_studio.providers.openrouter_images import OpenRouterImageProvider

        summary["media_cost_usd"] = float(
            OpenRouterImageProvider.recorded_cost(ctx.dir / "candidates", job_id=job_dir.name)
        )
    final_script = shots.final_script(ctx)
    summary.update(
        {
            "title": final_script.title,
            "director": stage_summary(state, director),
        }
    )
    if brand_kit_id is not None:
        summary["brand_kit_id"] = str(brand_kit_id)
    if character_id is not None:
        summary["character_id"] = str(character_id)
        if character_identity_hash is not None:
            summary["character_identity_hash"] = str(character_identity_hash)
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
