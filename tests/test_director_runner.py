"""Director runner: full offline run (real ffmpeg), gate retries with feedback, resume from the failed stage, cost
cap, plan-only runs on recorded LLM replies, and the dispatch from run_pipeline. No network."""

import json
import shutil
import uuid

import pytest
from PIL import Image

from tests import director_fixtures as fx
from video_studio.director import assemble
from video_studio.director.measure import MediaReport
from video_studio.director.runner import GateFailed, run_director
from video_studio.providers.base import ProviderError
from video_studio.providers.offline import ProceduralMediaProvider
from video_studio.templates import Template, get_template
from video_studio.timeline import Timeline

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


@pytest.fixture
def fast_render(monkeypatch):
    """Skip the slow encode in tests that are about control flow: render writes a stub, checks pass."""

    def fake_render(tl, asset_root, work_dir, out_path, **_kw):
        out_path.write_bytes(b"mp4")
        return out_path

    monkeypatch.setattr(assemble, "render", fake_render)
    monkeypatch.setattr(assemble, "verify_output", lambda *_a, **_k: {})
    monkeypatch.setattr(assemble, "measure", lambda _p: MediaReport(duration_s=11.0, loudness_lufs=-16.5))
    monkeypatch.setattr(
        assemble, "sample_frames", lambda _p, times, out_dir: [_jpg(out_dir, i) for i in range(len(times))]
    )
    import video_studio.render as render_mod

    monkeypatch.setattr(
        render_mod, "verify_output", lambda *_a, **_k: {"width": 1080, "height": 1920, "duration_ms": 11000}
    )


def _jpg(out_dir, i):
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"f{i}.jpg"
    Image.new("RGB", (36, 64), (10, 20, 30)).save(p)
    return p


def _run(tmp_path, replies, **kw):
    deps, chat = fx.deps(replies, **{k: kw.pop(k) for k in ("fail_tts", "cost", "stock") if k in kw})
    job = tmp_path / "job"
    config = kw.pop("config", None) or fx.config()
    out = run_director(
        "Why octopuses are so intelligent",
        job,
        deps,
        fx.settings(tmp_path),
        template=get_template("calm"),
        max_duration_ms=16_000,
        config=config,
        **kw,
    )
    return out, chat, job


@needs_ffmpeg
@pytest.mark.render
def test_full_offline_run_renders_a_verified_vertical_video(tmp_path):
    stages_seen = []
    summary, chat, job = _run(tmp_path, fx.scripted(), on_stage=stages_seen.append)
    assert (summary["width"], summary["height"]) == (1080, 1920)
    assert summary["video_codec"] == "h264" and summary["audio_codec"] == "aac"
    assert 9_000 < summary["duration_ms"] < 15_000
    d = summary["director"]
    assert [s["status"] for s in d["stages"]] == ["passed"] * 15
    scores = {s["id"]: s["score"] for s in d["stages"]}
    assert scores["angle"] == 8.0 and scores["critic"] == 8.0 and scores["final_qa"] == 8.0
    assert d["cost_usd"] == pytest.approx(0.001 * len(chat.calls))
    assert stages_seen[0] == "brief" and stages_seen[-1] == "publish"
    for name in ("output.mp4", "captions.srt", "timeline.json", "script.json", "media.json", "narration.json"):
        assert (job / name).is_file(), name
    for n in range(1, 16):
        assert len(list((job / "director").glob(f"{n:02d}_*.json"))) == 1
    tl = json.loads((job / "timeline.json").read_text())
    cards = [i for i in tl["items"] if i["type"] == "card"]
    assert [c["heading"] for c in cards] == ["Arms that think", "2/3 in arms"]
    voice = json.loads((job / "director" / "11_voice.json").read_text())
    assert 140 <= voice["wpm"] <= 160 and abs(voice["loudness_lufs"] + 16) <= 1.5
    qa = json.loads((job / "director" / "14_final_qa.json").read_text())
    assert -26 <= qa["media"]["loudness_lufs"] <= -14 and qa["media"]["problems"] == []
    # The two formerly separate PRs must bind the same actual rendered bytes.
    state = json.loads((job / "director" / "state.json").read_text())
    assert state["assembly_hashes"]["output"] == qa["media"]["artifact_sha256"]["output.mp4"]
    assert state["publication_hashes"]["output.mp4"] == summary["sha256"]
    assert state["assembly_hashes"]["timeline"] == state["publication_hashes"]["timeline.json"]


def test_landscape_canvas_reaches_offline_media_and_director_timeline(tmp_path, fast_render):
    template = Template(**{**get_template("calm").model_dump(), "canvas": (1920, 1080)})
    deps, _ = fx.deps(fx.scripted())
    deps.stock = None
    deps.fallback_media = ProceduralMediaProvider()
    job = tmp_path / "job"
    run_director(
        "Why octopuses are so intelligent",
        job,
        deps,
        fx.settings(tmp_path),
        template=template,
        max_duration_ms=16_000,
        config=fx.config(),
        until="assembly",
    )
    timeline = Timeline.model_validate_json((job / "timeline.json").read_text())
    assert (timeline.width, timeline.height) == (1920, 1080)
    assert timeline.visuals()
    for clip in timeline.visuals():
        with Image.open(job / timeline.asset(clip.asset_id).path) as image:
            assert image.size == (2304, 1296)  # procedural stills are rendered 20% larger than requested


@needs_ffmpeg
@pytest.mark.render
def test_director_job_renders_requested_lower_thirds(tmp_path, monkeypatch):
    from video_studio import pipeline
    from video_studio.brand_kit import brand_kit_root, upsert_brand_kit
    from video_studio.director.runner import CheckpointError

    tenant_id = uuid.uuid4()
    kit = upsert_brand_kit(brand_kit_root(tmp_path), tenant_id=tenant_id)
    job = tmp_path / "job"
    deps, _ = fx.deps(fx.scripted())
    monkeypatch.setattr("video_studio.director.runner.config_from", lambda _: fx.config())
    monkeypatch.setattr("video_studio.providers.budget.CostBudget.for_job", lambda *a, **kw: None)
    args = (
        "Why octopuses are so intelligent",
        job,
        pipeline.Providers(script=None, media=None, tts=None, director=deps),
        fx.settings(tmp_path),
    )
    opts = dict(template=get_template("calm"), max_duration_ms=16_000, tenant_id=tenant_id, brand_kit_id=kit.kit_id)
    overlay = {"text": "Dr. Reed", "subtitle": "Marine biology", "start_ms": 400, "duration_ms": 1600}
    summary = pipeline.run_pipeline(*args, **opts, lower_thirds=(overlay,))
    timeline = Timeline.model_validate_json((job / "timeline.json").read_text())
    assert timeline.effects and [
        (o.start_ms, o.duration_ms) for o in timeline.effects.overlays if o.asset_id.startswith("brand_lt_")
    ] == [(400, 1600)]
    assert (summary["width"], summary["height"], summary["video_codec"], summary["audio_codec"]) == (
        1080,
        1920,
        "h264",
        "aac",
    )
    assert 9000 < summary["duration_ms"] < 15000 and "-->" in (job / "captions.srt").read_text()
    with pytest.raises(CheckpointError, match="request inputs changed"):
        pipeline.run_pipeline(*args, **opts, lower_thirds=({**overlay, "text": "Different name"},))


@needs_ffmpeg
@pytest.mark.render
def test_combined_landscape_director_binds_reviewed_render(tmp_path):
    # Synthetic fixture only: exercise the real renderer and all combined release gates.
    template = Template(
        **{**get_template("calm").model_dump(), "canvas": (1920, 1080), "director_max_narration_s": 180}
    )
    deps, _ = fx.deps(fx.scripted())
    job = tmp_path / "job"
    summary = run_director(
        "Why octopuses are so intelligent",
        job,
        deps,
        fx.settings(tmp_path),
        template=template,
        max_duration_ms=16_000,
        config=fx.config(),
    )
    assert (summary["width"], summary["height"]) == (1920, 1080)
    assert summary["video_codec"] == "h264" and summary["audio_codec"] == "aac"
    assert 9_000 < summary["duration_ms"] < 15_000
    assert [stage["status"] for stage in summary["director"]["stages"]] == ["passed"] * 15
    assert not summary["director"]["degraded"]
    state = json.loads((job / "director" / "state.json").read_text())
    qa = json.loads((job / "director" / "14_final_qa.json").read_text())
    assert state["request"]["template"]["canvas"] == [1920, 1080]
    assert state["request"]["template"]["director_max_narration_s"] == 180
    assert state["publication_hashes"]["output.mp4"] == summary["sha256"]
    assert qa["media"]["artifact_sha256"]["output.mp4"] == summary["sha256"]


def test_canvas_checkpoint_compatibility(tmp_path):
    from types import SimpleNamespace

    from video_studio.director.runner import CheckpointError, State, _require_same_request

    (tmp_path / "director").mkdir()
    portrait = get_template("calm")
    landscape = Template(**{**portrait.model_dump(), "canvas": (1920, 1080)})
    ctx = SimpleNamespace(
        topic="Original topic",
        template=portrait,
        max_duration_ms=16_000,
        seed="episode-1",
        deps=SimpleNamespace(voice=None),
    )
    state = State(tmp_path)
    _require_same_request(state, ctx)
    assert "canvas" not in state.request["template"]
    assert "director_max_narration_s" not in state.request["template"]
    state.save([])
    saved = State(tmp_path)
    _require_same_request(saved, ctx)
    ctx.template = landscape
    with pytest.raises(CheckpointError, match="request inputs changed"):
        _require_same_request(saved, ctx)


def test_critic_feedback_reaches_the_rewrite(tmp_path, fast_render):
    summary, chat, _ = _run(tmp_path, fx.scripted(critic_totals=(5.0, 8.0)))
    critic = next(s for s in summary["director"]["stages"] if s["id"] == "critic")
    assert critic["attempts"] == 2 and critic["score"] == 8.0
    assert chat.calls.count("script:rewrite") == 1
    assert "make the middle line punchier" in chat.last_user["script:rewrite"]
    assert "judge score 5.0 is below 7.5" in chat.last_user["script:rewrite"]


def test_gate_fails_the_job_after_two_retries_with_a_clear_reason(tmp_path, fast_render):
    with pytest.raises(GateFailed, match=r"Quality gate 'Script critic' failed after 3 attempt\(s\)") as exc:
        _run(tmp_path, fx.scripted(critic_totals=(5.0, 5.5, 6.0)))
    assert not exc.value.retryable
    summary = json.loads((tmp_path / "job" / "director" / "summary.json").read_text())
    assert summary["failed"]["stage"] == "critic"
    critic = next(s for s in summary["stages"] if s["id"] == "critic")
    assert critic["status"] == "failed" and critic["attempts"] == 3


def test_resume_continues_at_the_failed_stage(tmp_path, fast_render):
    replies = fx.scripted()
    with pytest.raises(ProviderError, match="timed out") as exc:
        _run(tmp_path, replies, fail_tts=True)
    assert exc.value.retryable
    state = json.loads((tmp_path / "job" / "director" / "state.json").read_text())
    assert state["stages"]["vision"]["status"] == "passed" and state["stages"]["voice"]["status"] == "running"
    spent_before = sum(u["cost_usd"] for u in state["usage"])
    # The retry gets only the final-QA reply: any earlier stage running again would fail with "no recorded reply".
    summary, chat, _ = _run(tmp_path, [r for r in replies if r["step"] == "final_qa"])
    assert chat.calls == ["final_qa"]
    voice = next(s for s in summary["director"]["stages"] if s["id"] == "voice")
    assert voice["attempts"] == 2 and voice["status"] == "passed"
    assert summary["director"]["cost_usd"] == pytest.approx(spent_before + 0.001)


def test_voice_retry_corrects_the_speed(tmp_path, fast_render):
    # A voice that runs 25 % fast: the first take measures ~190 wpm, the retry slows down by the measured error.
    deps, chat = fx.deps(fx.scripted())
    deps.tts = lambda voice, speed: fx.ToneTTS(speed * 1.25)
    summary = run_director(
        "octopus",
        tmp_path / "job",
        deps,
        fx.settings(tmp_path),
        template=get_template("calm"),
        max_duration_ms=16_000,
        config=fx.config(),
    )
    voice = next(s for s in summary["director"]["stages"] if s["id"] == "voice")
    assert voice["attempts"] == 2 and voice["status"] == "passed"
    final = json.loads((tmp_path / "job" / "director" / "11_voice.json").read_text())
    assert 140 <= final["wpm"] <= 160


def test_cost_cap_degrades_judges_and_then_stops(tmp_path, fast_render):
    # Each call costs $0.15 of a $1.00 cap: judges are skipped past $0.70, and the job stops before going over.
    with pytest.raises(ProviderError, match=r"per-job cost cap \(\$1.00\)"):
        _run(tmp_path, fx.scripted(), cost=0.15)
    state = json.loads((tmp_path / "job" / "director" / "state.json").read_text())
    spent = sum(u["cost_usd"] for u in state["usage"])
    assert spent <= 1.00 + 0.15
    degraded = [s for s, r in state["stages"].items() if r["gates"] and r["gates"][-1]["degraded"]]
    assert degraded, "judges past the degrade threshold should be skipped"


def test_cheap_degraded_run_completes_under_the_cap(tmp_path, fast_render):
    # $0.12 per call: judges stop past $0.50; vision QA keeps running while a call fits; the cap holds.
    summary, chat, _ = _run(tmp_path, fx.scripted(), cost=0.12, config=fx.config(max_usd=1.0, degrade_at=0.5))
    d = summary["director"]
    stages = {s["id"]: s for s in d["stages"]}
    assert d["degraded"] and d["cost_usd"] <= 1.0
    assert "critic" not in chat.calls and stages["critic"]["degraded"]
    assert any(c.startswith("vision") for c in chat.calls)


def test_plan_only_run_on_recorded_replies(tmp_path):
    """Brief to fact check on the replies recorded from a live run (tests/fixtures/director/octopus)."""
    deps, chat = fx.deps(fx.load_recorded("octopus"))
    out = run_director(
        "Why octopuses are so intelligent",
        tmp_path / "job",
        deps,
        fx.settings(tmp_path),
        template=get_template("cinematic"),
        max_duration_ms=90_000,
        config=fx.config(),
        until="verify",
    )
    stages = {s["id"]: s for s in out["stages"]}
    assert all(
        stages[s]["status"] == "passed" for s in ("brief", "research", "angle", "outline", "script", "critic", "verify")
    )
    assert stages["shots"]["status"] == "pending"
    assert stages["angle"]["score"] >= 7 and stages["critic"]["score"] >= 7.5
    verified = json.loads((tmp_path / "job" / "director" / "07_verify.json").read_text())
    assert verified["method"] == "factcheck" and any(r["action"] == "rewritten" for r in verified["rows"])


def test_run_pipeline_dispatches_to_the_director_but_not_for_edits(tmp_path, fast_render, monkeypatch):
    from video_studio import pipeline

    calls = []
    monkeypatch.setattr("video_studio.director.runner.run_director", lambda *a, **k: calls.append(a[1]) or {"ok": 1})
    deps, _ = fx.deps([])
    providers = pipeline.Providers(script=None, media=None, tts=None, director=deps)  # type: ignore[arg-type]
    assert pipeline.run_pipeline("t", tmp_path / "new", providers, fx.settings(tmp_path)) == {"ok": 1}
    edit = tmp_path / "edit"
    edit.mkdir()
    (edit / "timeline.json").write_text("{}")
    with pytest.raises(AttributeError):  # the legacy path runs (and fails on the dummy providers), not the director
        pipeline.run_pipeline("t", edit, providers, fx.settings(tmp_path))
    assert calls == [tmp_path / "new"]


def test_director_is_opt_in(tmp_path, monkeypatch):
    from video_studio.config import Settings
    from video_studio.pipeline import uses_director

    monkeypatch.delenv("VS_PIPELINE", raising=False)
    assert Settings(data_dir=tmp_path, _env_file=None).pipeline == "legacy"
    assert not uses_director(Settings(data_dir=tmp_path, _env_file=None))
    # Production (OpenRouter scripts) keeps the one-shot pipeline unless VS_PIPELINE=director is set.
    assert not uses_director(Settings(data_dir=tmp_path, script_provider="openrouter", _env_file=None))
    assert not uses_director(Settings(data_dir=tmp_path, script_provider="openrouter", pipeline="auto"))
    assert not uses_director(Settings(data_dir=tmp_path, script_provider="openrouter", pipeline="legacy"))
    assert uses_director(Settings(data_dir=tmp_path, pipeline="director"))


@pytest.mark.db
def test_failed_director_job_keeps_its_stage_summary(client, make_tenant, monkeypatch, tmp_path):
    import uuid

    from video_studio import jobs
    from video_studio.config import get_settings
    from video_studio.db import Job, JobStatus, session_scope
    from video_studio.pipeline import Providers

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    # 10 s narration + 1.2 s tail + 4 s sources reserve.
    monkeypatch.setattr(jobs, "_max_duration_ms", lambda _tenant: 16_000)
    tenant_id, h = make_tenant("director-fail")
    job_id = client.post(
        "/v1/jobs", json={"topic": "Why octopuses are so intelligent", "template": "calm"}, headers=h
    ).json()["id"]
    deps, _ = fx.deps(fx.scripted(critic_totals=(5.0, 5.0, 5.0)))
    providers = Providers(script=None, media=None, tts=None, director=deps)  # type: ignore[arg-type]
    from video_studio.observability import bind

    try:
        status = jobs.execute(uuid.UUID(job_id), get_settings(), providers, final_attempt=False)
    finally:
        bind(job_id=None, tenant_id=None)  # execute binds the job to the log context; later tests log without it
    assert status == JobStatus.FAILED
    with session_scope() as db:
        job = db.get(Job, uuid.UUID(job_id))
        error, result = job.error, job.result
    assert error.startswith("Quality gate 'Script critic' failed after 3 attempt(s)")
    stages = {s["id"]: s for s in result["director"]["stages"]}
    assert stages["angle"]["status"] == "passed" and stages["critic"]["status"] == "failed"
    assert stages["critic"]["score"] == 5.0 and result["director"]["failed"]["stage"] == "critic"


def test_low_final_qa_with_nothing_a_rerender_can_fix_fails_without_retrying(tmp_path, fast_render):
    with pytest.raises(GateFailed, match=r"'Final QA' failed after 1 attempt\(s\): judge score 4.0 is below 5.0"):
        _run(tmp_path, fx.scripted(final_total=4.0))
    state = json.loads((tmp_path / "job" / "director" / "state.json").read_text())
    assert state["stages"]["final_qa"]["attempts"] == 1 and state["stages"]["assembly"]["attempts"] == 1


class _NonMedicalResearcher:
    """Research is configured but judges the topic non-medical, so nothing gets fact-checked."""

    def budget(self):
        from video_studio.research.llm import Budget

        return Budget(0.5, 600)

    def decide(self, topic, budget):
        from video_studio.research import Decision

        return Decision(False, "not a medical topic")


def test_a_medical_script_on_an_unresearched_topic_fails_visibly(tmp_path, fast_render):
    replies = fx.scripted()
    script = next(r for r in replies if r["step"] == "script")
    script["reply"]["lines"][1]["text"] = "BPC-157 rebuilt the torn tendons of every octopus arm."
    deps, chat = fx.deps(replies)
    deps.researcher = _NonMedicalResearcher()
    with pytest.raises(ProviderError, match=r"about a medical subject \(it names a regulated substance\)") as exc:
        run_director(
            "Why octopuses are so intelligent",
            tmp_path / "job",
            deps,
            fx.settings(tmp_path),
            template=get_template("calm"),
            max_duration_ms=16_000,
            config=fx.config(),
        )
    assert not exc.value.retryable and "BPC-157" not in str(exc.value)
    summary = json.loads((tmp_path / "job" / "director" / "summary.json").read_text())
    assert summary["failed"]["stage"] == "script" and "critic" not in chat.calls


HAIKU = "anthropic/claude-haiku-5.5"


def test_only_the_brief_runs_on_the_orchestrator_model(tmp_path, fast_render):
    # UPS-686: the brief is the producer call that plans the whole video, so it is the one coordinator. Every other
    # text step is a worker on Haiku 5.5; the vision steps keep their own model.
    from video_studio.director.runner import config_from

    config = config_from(fx.settings(tmp_path))
    _run(tmp_path, fx.scripted(), config=config)
    usage = json.loads((tmp_path / "job" / "director" / "state.json").read_text())["usage"]
    by_step: dict[str, set[str]] = {}
    for u in usage:
        by_step.setdefault(u["step"], set()).add(u["model"])
    assert by_step["brief"] == {"z-ai/glm-5.3"}
    for step, models in by_step.items():
        if step == "brief":
            continue
        expected = config.models["vision"] if step.startswith("vision") or step == "final_qa" else HAIKU
        assert models == {expected}, f"{step} ran on {models}"


@pytest.mark.parametrize("until", ["verify", None])
def test_missing_passed_artifact_fails_before_replaying(tmp_path, fast_render, until):
    _, _, job = _run(tmp_path, fx.scripted(), until=until)
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    output = job / "output.mp4"
    original = output.read_bytes() if output.exists() else None
    missing = job / "director" / "04_outline.json"
    missing.unlink()
    stages_seen = []

    with pytest.raises(ProviderError, match="Saved outline artifact is missing") as exc:
        _run(tmp_path, [], on_stage=stages_seen.append, until=until)

    assert not exc.value.retryable
    assert stages_seen == []
    after = json.loads(state_path.read_text())
    assert after["usage"] == before["usage"]
    assert after["stages"] == before["stages"]
    assert after["failed"]["stage"] == "outline"
    assert not missing.exists()
    if original is not None:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


def test_missing_passed_artifact_in_failed_retry_group_is_not_replayed(tmp_path, fast_render):
    with pytest.raises(GateFailed):
        _run(tmp_path, fx.scripted(critic_totals=(5.0, 5.0, 5.0)))
    job = tmp_path / "job"
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert before["stages"]["script"]["status"] == "passed"
    assert before["stages"]["critic"]["status"] == "failed"
    (job / "director" / "05_script.json").unlink()
    stages_seen = []

    with pytest.raises(ProviderError, match="Saved script artifact is missing") as exc:
        _run(tmp_path, [], on_stage=stages_seen.append)

    assert not exc.value.retryable
    assert stages_seen == []
    after = json.loads(state_path.read_text())
    assert after["usage"] == before["usage"]
    assert after["stages"] == before["stages"]
    assert after["failed"]["stage"] == "script"


@pytest.mark.parametrize("payload", ["{", "null", "{}"])
def test_invalid_passed_artifact_fails_before_provider_calls(tmp_path, payload):
    _, _, job = _run(tmp_path, fx.scripted(), until="verify")
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    (job / "director" / "04_outline.json").write_text(payload)
    stages_seen = []

    with pytest.raises(ProviderError, match="Saved outline artifact is invalid") as exc:
        _run(tmp_path, [], on_stage=stages_seen.append, until="verify")

    assert not exc.value.retryable
    assert stages_seen == []
    after = json.loads(state_path.read_text())
    assert after["usage"] == before["usage"]
    assert after["stages"] == before["stages"]
    assert after["failed"]["stage"] == "outline"


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (None, "fact sheet is missing"),
        ("{", "fact sheet is invalid"),
        ("{}", "fact sheet is invalid"),
        (
            json.dumps(
                {
                    "topic": "octopus",
                    "generated_at": "2026-01-01T00:00:00Z",
                    "models": {},
                    "subjects": [],
                    "focus_terms": [],
                    "regulatory": [],
                    "claims": [],
                    "sources": {},
                }
            ),
            "fact sheet counts do not match",
        ),
    ],
)
def test_active_research_checkpoint_requires_fact_sheet(tmp_path, payload, reason):
    _, _, job = _run(tmp_path, fx.scripted(), until="research")
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    # Exercise the legacy (unbound) checkpoint validation independently of the new digest.
    before.pop("research_hashes", None)
    state_path.write_text(json.dumps(before))
    # Simulate a passed research checkpoint with a lost or damaged evidence sidecar.
    (job / "director" / "02_research.json").write_text(json.dumps({"active": True, "claims": 3, "sources": 2}))
    if payload is not None:
        (job / "research.json").write_text(payload)
    stages_seen = []

    with pytest.raises(ProviderError, match=f"Saved research {reason}") as exc:
        _run(tmp_path, [], on_stage=stages_seen.append, until="verify")

    assert not exc.value.retryable
    assert stages_seen == []
    after = json.loads(state_path.read_text())
    assert after["usage"] == before["usage"]
    assert after["stages"] == before["stages"]
    assert after["failed"]["stage"] == "research"


def test_skipped_critic_null_checkpoint_can_resume(tmp_path, fast_render):
    config = fx.config(max_usd=1.0, degrade_at=0.5)
    _run(tmp_path, fx.scripted(), cost=0.12, config=config, until="verify")
    job = tmp_path / "job"
    assert json.loads((job / "director" / "06_critic.json").read_text()) is None
    summary, chat, _ = _run(tmp_path, [], config=config, until="verify")
    assert chat.calls == []
    assert summary["failed"] is None


@pytest.mark.parametrize("status", ["pending", "running", "failed"])
@pytest.mark.parametrize("stage", ["brief", "outline", "critic", "assembly"])
def test_checkpoint_rejects_passed_stage_after_unfinished_stage(tmp_path, stage, status):
    from video_studio.director.runner import ORDER, CheckpointError, State, _require_ordered_checkpoint

    state = State(tmp_path)
    for record in state.records.values():
        record.status = "passed"
    state.records[stage].status = status

    with pytest.raises(CheckpointError, match=f"Saved {stage} checkpoint is not passed") as exc:
        _require_ordered_checkpoint(state)

    assert exc.value.stage == stage and not exc.value.retryable
    assert state.records[ORDER[ORDER.index(stage) + 1]].status == "passed"


@pytest.mark.parametrize("count", [0, 1, 4, 5, 12, 15])
def test_checkpoint_accepts_contiguous_passed_prefix(tmp_path, count):
    from video_studio.director.runner import ORDER, State, _require_ordered_checkpoint

    state = State(tmp_path)
    for stage in ORDER[:count]:
        state.records[stage].status = "passed"
    if count < len(ORDER):
        state.records[ORDER[count]].status = "running"
    _require_ordered_checkpoint(state)


@pytest.mark.parametrize("status", ["pending", "running", "failed"])
def test_checkpoint_preserves_timing_diagnostic(tmp_path, status):
    from video_studio.director.runner import State, _require_ordered_checkpoint

    state = State(tmp_path)
    for record in state.records.values():
        record.status = "passed"
    state.records["timing"].status = status
    with pytest.raises(ProviderError, match="Timing state is inconsistent with saved output") as exc:
        _require_ordered_checkpoint(state)
    assert not exc.value.retryable


@pytest.mark.parametrize(
    ("stage", "status", "until"),
    [("outline", "pending", "verify"), ("critic", "running", "verify"), ("brief", "failed", None)],
)
def test_noncontiguous_resume_stops_before_provider_calls(tmp_path, fast_render, stage, status, until):
    _, _, job = _run(tmp_path, fx.scripted(), until=until)
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    before["stages"][stage]["status"] = status
    state_path.write_text(json.dumps(before))
    output = job / "output.mp4"
    original = output.read_bytes() if output.exists() else None
    seen = []

    with pytest.raises(ProviderError, match=f"Saved {stage} checkpoint is not passed") as exc:
        _run(tmp_path, [], until=until, on_stage=seen.append)

    assert not exc.value.retryable and seen == []
    after = json.loads(state_path.read_text())
    assert after["failed"]["stage"] == stage
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    if original is not None:
        assert output.read_bytes() == original
    else:
        assert not output.exists()


@pytest.mark.parametrize("group", [("script", "critic", "verify"), ("assets", "vision"), ("assembly", "final_qa")])
def test_group_replay_invalidates_later_approvals_atomically(tmp_path, group):
    from video_studio.director.models import GateResult
    from video_studio.director.runner import ORDER, State, _begin_attempt, _require_ordered_checkpoint

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    for stage in ORDER[: ORDER.index(group[-1]) + 1]:
        record = state.records[stage]
        record.status = "passed"
        record.attempts = 1
        record.cost_usd = 0.01
        record.gates = [GateResult(passed=True)]
        record.artifact = f"{stage}.json"
    state.records[group[-1]].status = "failed"
    state.records[group[-1]].gates = [GateResult(passed=False)]
    _begin_attempt(state, group, group[0], [])

    saved = State(tmp_path)
    _require_ordered_checkpoint(saved)
    assert saved.records[group[0]].status == "running"
    assert saved.records[group[0]].attempts == 2
    for stage in group[1:]:
        record = saved.records[stage]
        assert record.status == "pending" and record.artifact is None
        assert record.attempts == 1 and record.cost_usd == 0.01
        assert len(record.gates) == 1
    assert saved.records[ORDER[ORDER.index(group[0]) - 1]].status == "passed"


def test_interrupted_group_rewrite_can_resume_without_stale_critic(tmp_path, monkeypatch):
    from video_studio.director.models import GateResult
    from video_studio.director.runner import STAGES

    label, model, run, gate = STAGES["verify"]
    monkeypatch.setitem(STAGES, "verify", (label, model, run, lambda *_: GateResult(passed=False, feedback="rewrite")))
    label, model, run_script, gate_script = STAGES["script"]

    def interrupted_rewrite(ctx, feedback):
        if feedback:
            raise ProviderError("rewrite interrupted", retryable=True)
        return run_script(ctx, feedback)

    monkeypatch.setitem(STAGES, "script", (label, model, interrupted_rewrite, gate_script))
    with pytest.raises(ProviderError, match="rewrite interrupted"):
        _run(tmp_path, fx.scripted(), until="verify")
    state_path = tmp_path / "job" / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert before["stages"]["script"]["status"] == "running"
    assert before["stages"]["critic"]["status"] == before["stages"]["verify"]["status"] == "pending"

    monkeypatch.undo()
    replies = [r for r in fx.scripted() if r["step"] in {"script", "critic", "verify:facts"}]
    next(r for r in replies if r["step"] == "script")["step"] = "script:rewrite"
    summary, chat, _ = _run(tmp_path, replies, until="verify")
    assert chat.calls == ["script:rewrite", "critic", "verify:facts"]
    assert "rewrite" in chat.last_user["script:rewrite"]
    assert "Previous script:" in chat.last_user["script:rewrite"]
    assert "Arms That Think" in chat.last_user["script:rewrite"]
    assert summary["failed"] is None
    after = json.loads(state_path.read_text())
    assert after["usage"][: len(before["usage"])] == before["usage"]
    for stage in ("script", "critic", "verify"):
        assert after["stages"][stage]["status"] == "passed"
        assert after["stages"][stage]["attempts"] == before["stages"][stage]["attempts"] + 1


@pytest.mark.parametrize(
    ("cap", "terminal", "expected"),
    [(0, False, None), (1, False, None), (2, False, (2, "latest")), (3, False, (2, "latest")), (3, True, None)],
)
def test_repair_limit_and_feedback_survive_checkpoint(tmp_path, cap, terminal, expected):
    from video_studio.director.models import GateResult
    from video_studio.director.runner import State, _retry_context

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    group = ("script", "critic", "verify")
    state.records["critic"].gates = [GateResult(passed=False, feedback="older", final=terminal)]
    state.records["script"].gates = [GateResult(passed=False, problems=["latest"])]
    state.records["script"].status = "running"
    state.retry_stage["script"] = "script"
    state.save([])
    saved = State(tmp_path)
    if expected is None:
        with pytest.raises(GateFailed) as exc:
            _retry_context(saved, group, cap)
        assert not exc.value.retryable
        assert exc.value.stage == ("critic" if terminal else "script")
    else:
        assert _retry_context(saved, group, cap) == expected


def test_legacy_failed_checkpoint_preserves_retry_budget(tmp_path):
    from video_studio.director.models import GateResult
    from video_studio.director.runner import State, _retry_context

    state = State(tmp_path)
    group = ("script", "critic", "verify")
    assert _retry_context(state, group, 2) == (0, "")
    state.records["critic"].status = "failed"
    state.records["critic"].gates = [GateResult(passed=False, feedback="repair")]
    assert _retry_context(state, group, 2) == (1, "repair")


def test_exhausted_gate_cannot_restart_on_worker_replay(tmp_path, fast_render):
    with pytest.raises(GateFailed):
        _run(tmp_path, fx.scripted(critic_totals=(5.0, 5.5, 6.0)))
    state_path = tmp_path / "job" / "director" / "state.json"
    before = json.loads(state_path.read_text())
    seen = []
    with pytest.raises(GateFailed, match="failed after 3 attempt") as exc:
        _run(tmp_path, [], on_stage=seen.append)
    assert exc.value.stage == "critic" and not exc.value.retryable
    assert seen == []
    after = json.loads(state_path.read_text())
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]


@pytest.mark.parametrize("changed", ["topic", "template", "duration", "seed", "voice", None])
def test_new_checkpoint_binds_request_inputs(tmp_path, changed):
    from types import SimpleNamespace

    from pydantic import BaseModel

    from video_studio.director.runner import CheckpointError, State, _require_same_request

    class Preset(BaseModel):
        id: str
        pacing: int

    (tmp_path / "director").mkdir()
    ctx = SimpleNamespace(
        topic="Original topic",
        template=Preset(id="calm", pacing=150),
        max_duration_ms=15_000,
        seed="episode-1",
        deps=SimpleNamespace(voice="af_sky"),
    )
    state = State(tmp_path)
    _require_same_request(state, ctx)
    state.save([])
    before = state.path.read_bytes()
    saved = State(tmp_path)
    if changed == "topic":
        ctx.topic = "Unrelated topic"
    elif changed == "template":
        ctx.template = Preset(id="calm", pacing=160)
    elif changed == "duration":
        ctx.max_duration_ms = 30_000
    elif changed == "seed":
        ctx.seed = "episode-2"
    elif changed == "voice":
        ctx.deps.voice = "af_heart"
    if changed is None:
        _require_same_request(saved, ctx)
    else:
        with pytest.raises(CheckpointError, match="Saved brief request inputs changed") as exc:
            _require_same_request(saved, ctx)
        assert not exc.value.retryable and exc.value.stage == "brief"
    assert saved.path.read_bytes() == before


def test_legacy_checkpoint_is_not_retroactively_bound(tmp_path):
    from types import SimpleNamespace

    from pydantic import BaseModel

    from video_studio.director.runner import State, _require_same_request

    class Preset(BaseModel):
        id: str

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    state.path.write_text(json.dumps({"stages": {"brief": {"stage": "brief", "status": "passed"}}}))
    saved = State(tmp_path)
    ctx = SimpleNamespace(
        topic="Unverified original topic",
        template=Preset(id="calm"),
        max_duration_ms=None,
        seed="old-job",
        deps=SimpleNamespace(voice=None),
    )
    _require_same_request(saved, ctx)
    saved.save([])
    assert State(tmp_path).request is None


def test_resume_with_different_topic_never_reuses_approved_brief(tmp_path):
    _, _, job = _run(tmp_path, fx.scripted(), until="brief")
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    deps, chat = fx.deps([])
    seen = []

    with pytest.raises(ProviderError, match="Saved brief request inputs changed") as exc:
        run_director(
            "A completely different topic",
            job,
            deps,
            fx.settings(tmp_path),
            template=get_template("calm"),
            max_duration_ms=16_000,
            config=fx.config(),
            until="brief",
            on_stage=seen.append,
        )

    assert not exc.value.retryable and chat.calls == [] and seen == []
    after = json.loads(state_path.read_text())
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    assert after["request"] == before["request"]
    assert after["failed"]["stage"] == "brief"


@pytest.mark.parametrize("stage", ["script", "critic", "verify"])
@pytest.mark.parametrize("changed", [False, True])
def test_bound_script_checkpoint_detects_valid_substitution(tmp_path, stage, changed):
    import hashlib

    from video_studio.director.runner import CheckpointError, State, _read_passed_artifact, artifact_path

    (tmp_path / "director").mkdir()
    script = {"title": "Original title", "lines": [{"beat": f"b{i}", "text": f"Line {i}."} for i in range(1, 4)]}
    payloads = {
        "script": script,
        "critic": {"scores": {}, "total": 8.0, "feedback": "original"},
        "verify": {"method": "factcheck", "script": script},
    }
    path = artifact_path(tmp_path, stage)
    path.write_text(json.dumps(payloads[stage]))
    state = State(tmp_path)
    state.records[stage].status = "passed"
    state.script_artifact_hashes[stage] = hashlib.sha256(path.read_bytes()).hexdigest()
    state.save([])
    saved = State(tmp_path)
    if changed:
        payload = json.loads(path.read_text())
        if stage == "script":
            payload["title"] = "Substitute title"
        elif stage == "critic":
            payload["total"] = 9.0
        else:
            payload["script"]["title"] = "Substitute title"
        path.write_text(json.dumps(payload))
        assert _read_passed_artifact(tmp_path, stage, saved.records[stage]) is not None
        with pytest.raises(CheckpointError, match="artifact differs from its approved checkpoint") as exc:
            _read_passed_artifact(tmp_path, stage, saved.records[stage], saved.script_artifact_hashes[stage])
        assert not exc.value.retryable and exc.value.stage == stage
    else:
        assert (
            _read_passed_artifact(tmp_path, stage, saved.records[stage], saved.script_artifact_hashes[stage])
            is not None
        )


def test_script_rewrite_clears_only_restarted_group_hashes(tmp_path):
    from video_studio.director.runner import State, _begin_attempt

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    state.script_artifact_hashes = {"script": "a", "critic": "b", "verify": "c"}
    _begin_attempt(state, ("script", "critic", "verify"), "critic", [])
    assert State(tmp_path).script_artifact_hashes == {"script": "a", "verify": "c"}
    _begin_attempt(state, ("script", "critic", "verify"), "script", [])
    assert State(tmp_path).script_artifact_hashes == {}


@pytest.mark.parametrize("stage", ["script", "critic", "verify"])
def test_script_group_substitution_stops_full_resume(tmp_path, stage):
    from video_studio.director.runner import artifact_path

    _, _, job = _run(tmp_path, fx.scripted(), until="verify")
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert set(before["script_artifact_hashes"]) == {"script", "critic", "verify"}
    path = artifact_path(job, stage)
    payload = json.loads(path.read_text())
    if stage == "script":
        payload["title"] = "Substitute title"
    elif stage == "critic":
        payload["total"] = 9.0
    else:
        payload["script"]["title"] = "Substitute title"
    path.write_text(json.dumps(payload))
    seen = []

    with pytest.raises(ProviderError, match=f"Saved {stage} artifact differs from its approved checkpoint") as exc:
        _run(tmp_path, [], until="verify", on_stage=seen.append)
    assert not exc.value.retryable and seen == []
    after = json.loads(state_path.read_text())
    assert after["usage"] == before["usage"] and after["stages"] == before["stages"]
    assert after["script_artifact_hashes"] == before["script_artifact_hashes"]


@pytest.mark.parametrize("changed", [None, "sheet", "decision", "missing"])
def test_research_approval_binds_evidence(tmp_path, changed):
    from video_studio.director.models import ResearchArtifact
    from video_studio.director.runner import (
        CheckpointError,
        State,
        _require_passed_artifacts,
        _research_hashes,
        artifact_path,
    )

    (tmp_path / "director").mkdir()
    decision = ResearchArtifact(active=True, claims=0, sources=0)
    path = artifact_path(tmp_path, "research")
    path.write_text(decision.model_dump_json())
    sheet = tmp_path / "research.json"
    payload = {
        "topic": "original topic",
        "generated_at": "2026-01-01T00:00:00Z",
        "models": {},
        "subjects": [],
        "focus_terms": [],
        "regulatory": [],
        "claims": [],
        "sources": {},
    }
    sheet.write_text(json.dumps(payload))
    state = State(tmp_path)
    state.records["research"].status = "passed"
    state.research_hashes = _research_hashes(tmp_path, decision)
    state.save([])
    saved = State(tmp_path)
    if changed == "sheet":
        payload["topic"] = "substituted topic"
        sheet.write_text(json.dumps(payload))
        reason = "fact sheet differs from its approved checkpoint"
    elif changed == "decision":
        path.write_text(ResearchArtifact(active=False).model_dump_json())
        reason = "artifact differs from its approved checkpoint"
    elif changed == "missing":
        sheet.unlink()
        reason = "fact sheet is missing"
    else:
        _require_passed_artifacts(tmp_path, saved)
        return
    with pytest.raises(CheckpointError, match=f"Saved research {reason}") as exc:
        _require_passed_artifacts(tmp_path, saved)
    assert exc.value.stage == "research" and not exc.value.retryable
    assert State(tmp_path).research_hashes == state.research_hashes


def test_inactive_research_decision_cannot_change_on_resume(tmp_path):
    _, _, job = _run(tmp_path, fx.scripted(), until="research")
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert set(before["research_hashes"]) == {"artifact"}
    path = job / "director" / "02_research.json"
    payload = json.loads(path.read_text())
    payload["reason"] = "substituted decision"
    path.write_text(json.dumps(payload))
    seen = []
    with pytest.raises(ProviderError, match="Saved research artifact differs from its approved checkpoint"):
        _run(tmp_path, [], until="research", on_stage=seen.append)
    assert seen == []
    after = json.loads(state_path.read_text())
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    assert after["research_hashes"] == before["research_hashes"]


@pytest.mark.parametrize(
    "changed, reason",
    [
        ("none", None),
        ("bytes", "selected media differs"),
        ("missing", "selected media is missing"),
        ("outside", "selected media is outside"),
        ("symlink", "selected media is outside"),
        ("no_hash", "selected media has no integrity record"),
        ("choice", "artifact differs"),
        ("legacy_bytes", "selected media differs"),
    ],
)
def test_vision_checkpoint_binds_selected_media(tmp_path, changed, reason):
    import hashlib

    from video_studio.director.models import AssetSet, Candidate, ShotChoice
    from video_studio.director.runner import CheckpointError, State, _require_passed_artifacts, artifact_path

    job = tmp_path / "job"
    (job / "director").mkdir(parents=True)
    media = job / "visual.png"
    media.write_bytes(b"approved visual")
    digest = hashlib.sha256(media.read_bytes()).hexdigest()
    outside = tmp_path / "outside.png"
    outside.write_bytes(media.read_bytes())
    choice = ShotChoice(
        shot="s1",
        attempts=1,
        candidate=Candidate(id="c1", source="procedural", kind="image", thumb="thumb.jpg"),
        file=media.name,
        sha256=digest,
    )
    if changed == "outside":
        choice.file = "../outside.png"
    elif changed == "symlink":
        media.unlink()
        media.symlink_to(outside)
    elif changed == "no_hash":
        choice.sha256 = None
    artifact = artifact_path(job, "vision")
    # A borrowed visual may be selected by multiple shots, and dropped shots have no media.
    assets = AssetSet(
        choices=[
            choice,
            choice.model_copy(update={"shot": "s2"}),
            ShotChoice(shot="s3", attempts=1, candidate=None, dropped=True),
        ]
    )
    artifact.write_text(assets.model_dump_json())
    state = State(job)
    state.records["vision"].status = "passed"
    if changed != "legacy_bytes":
        state.vision_hash = hashlib.sha256(artifact.read_bytes()).hexdigest()
    state.save([])
    if changed in {"bytes", "legacy_bytes"}:
        media.write_bytes(b"substituted visual")
    elif changed == "missing":
        media.unlink()
    elif changed == "choice":
        choice.score = 9.0
        artifact.write_text(assets.model_dump_json())
    saved = State(job)
    if reason is None:
        _require_passed_artifacts(job, saved)
    else:
        with pytest.raises(CheckpointError, match=f"Saved vision {reason}") as exc:
            _require_passed_artifacts(job, saved)
        assert exc.value.stage == "vision" and not exc.value.retryable


@pytest.mark.parametrize("stage", ["assets", "vision"])
def test_visual_retry_invalidates_saved_approval(tmp_path, stage):
    from video_studio.director.runner import State, _begin_attempt

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    state.vision_hash = "previous"
    state.records["vision"].status = "passed"
    _begin_attempt(state, ("assets", "vision"), stage, [])
    assert State(tmp_path).vision_hash is None


def test_substituted_visual_stops_runner_before_voice(tmp_path):
    from video_studio.director.runner import artifact_path

    _, _, job = _run(tmp_path, fx.scripted(), until="vision")
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert before["vision_hash"]
    payload = json.loads(artifact_path(job, "vision").read_text())
    chosen = next(c for c in payload["choices"] if c["file"])
    (job / chosen["file"]).write_bytes(b"substituted media")
    seen = []
    with pytest.raises(ProviderError, match="Saved vision selected media differs"):
        _run(tmp_path, [], on_stage=seen.append)
    assert seen == []
    after = json.loads(state_path.read_text())
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    assert after["vision_hash"] == before["vision_hash"]


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ("none", None),
        ("legacy", None),
        ("bytes", "narration differs"),
        ("legacy_bytes", "narration differs"),
        ("missing", "narration is missing"),
        ("outside", "narration is outside"),
        ("absolute", "narration is outside"),
        ("symlink", "narration is outside"),
        ("no_hash", "narration has no integrity"),
        ("metadata", "artifact differs"),
        ("coordinated", "artifact differs"),
    ],
)
def test_voice_checkpoint_binds_narration(tmp_path, changed, reason):
    import hashlib

    from video_studio.director.models import Voice, VoiceLine
    from video_studio.director.runner import CheckpointError, State, _require_passed_artifacts, artifact_path

    job = tmp_path / "job"
    (job / "director").mkdir(parents=True)
    audio = job / "narration.wav"
    audio.write_bytes(b"approved narration")
    outside = tmp_path / "outside.wav"
    outside.write_bytes(audio.read_bytes())
    artifact = Voice(
        voice="test",
        speed=1,
        wpm=150,
        loudness_lufs=-16,
        file=audio.name,
        sha256=hashlib.sha256(audio.read_bytes()).hexdigest(),
        lines=[VoiceLine(beat="b1", file="line.wav", start_ms=0, duration_ms=1000, words=3)],
    )
    if changed == "outside":
        artifact.file = "../outside.wav"
    elif changed == "absolute":
        artifact.file = str(audio)
    elif changed == "symlink":
        audio.unlink()
        audio.symlink_to(outside)
    elif changed == "no_hash":
        artifact.sha256 = ""
    path = artifact_path(job, "voice")
    path.write_text(artifact.model_dump_json())
    state = State(job)
    state.records["voice"].status = "passed"
    if changed not in {"legacy", "legacy_bytes"}:
        state.voice_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    state.save([])
    if changed in {"bytes", "legacy_bytes", "coordinated"}:
        audio.write_bytes(b"substituted narration")
    elif changed == "missing":
        audio.unlink()
    if changed == "metadata":
        artifact.lines[0].duration_ms += 100
        path.write_text(artifact.model_dump_json())
    elif changed == "coordinated":
        artifact.sha256 = hashlib.sha256(audio.read_bytes()).hexdigest()
        path.write_text(artifact.model_dump_json())
    saved = State(job)
    if reason is None:
        _require_passed_artifacts(job, saved)
    else:
        with pytest.raises(CheckpointError, match=f"Saved voice {reason}") as exc:
            _require_passed_artifacts(job, saved)
        assert exc.value.stage == "voice" and not exc.value.retryable


def test_voice_retry_invalidates_saved_approval(tmp_path):
    from video_studio.director.runner import State, _begin_attempt

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    state.voice_hash = "previous"
    state.records["voice"].status = "passed"
    _begin_attempt(state, ("voice",), "voice", [])
    assert State(tmp_path).voice_hash is None


@needs_ffmpeg
@pytest.mark.parametrize("changed", ["audio", "metadata"])
def test_substituted_narration_stops_runner_before_timing(tmp_path, changed):
    from video_studio.director.runner import artifact_path

    _, _, job = _run(tmp_path, fx.scripted(), until="voice")
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert before["voice_hash"]
    path = artifact_path(job, "voice")
    payload = json.loads(path.read_text())
    if changed == "audio":
        (job / payload["file"]).write_bytes(b"substituted narration")
    else:
        payload["lines"][0]["duration_ms"] += 100
        path.write_text(json.dumps(payload))
    seen = []
    with pytest.raises(ProviderError, match="Saved voice"):
        _run(tmp_path, [], on_stage=seen.append)
    assert seen == []
    after = json.loads(state_path.read_text())
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    assert after["voice_hash"] == before["voice_hash"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_observed_call_cost_survives_checkpoint(tmp_path, interrupted):
    from video_studio.director.llm import CapReached, Director, DirectorConfig
    from video_studio.director.models import Critique
    from video_studio.director.runner import State
    from video_studio.research.llm import Budget, Usage

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    config = DirectorConfig(models={"writer": "test", "judge": "test"}, max_usd=0.5)

    class Chat:
        calls = 0

        def structured(self, step, model, system, user, schema, budget, temperature, images=None):
            self.calls += 1
            # A single structured call can incur multiple provider requests.
            budget.usage.extend([Usage(step, model, 10, 10, 0.16, 0.1)] * 2)
            if interrupted:
                raise ProviderError("interrupted", retryable=True)
            return schema(scores={}, total=8)

    first = Director(Chat(), config)
    if interrupted:
        with pytest.raises(ProviderError, match="interrupted"):
            first.ask("script", "writer", "", "", Critique)
    else:
        first.ask("script", "writer", "", "", Critique)
    state.cost_high_water = first.cost_high_water
    state.save(first.budget.usage)

    saved = State(tmp_path)
    budget = Budget(config.max_usd, config.max_seconds, usage=saved.usage)
    chat = Chat()
    resumed = Director(chat, config, budget, cost_high_water=saved.cost_high_water)
    assert resumed.spent == pytest.approx(0.32)
    assert resumed.expected("writer") == pytest.approx(0.32)
    assert resumed.can_afford("judge")  # Same model, distinct cost estimates.
    with pytest.raises(CapReached):
        resumed.ask("outline", "writer", "", "", Critique)
    assert chat.calls == 0
    assert resumed.spent == pytest.approx(0.32)
    snapshot = resumed.cost_high_water
    snapshot.clear()
    assert not resumed.can_afford("writer")


def test_legacy_cost_checkpoint_defaults_to_configured_reserve(tmp_path):
    from video_studio.director.llm import ROLE_COST, Director, DirectorConfig
    from video_studio.director.runner import State

    (tmp_path / "director").mkdir()
    (tmp_path / "director" / "state.json").write_text("{}")
    state = State(tmp_path)
    director = Director(None, DirectorConfig(models={}), cost_high_water=state.cost_high_water)
    assert director.expected("writer") == ROLE_COST["writer"]
    assert director.cost_high_water == {}


def test_resumed_outline_respects_observed_writer_cost(tmp_path):
    config = fx.config(max_usd=0.70, degrade_at=1.0)
    _, _, job = _run(tmp_path, fx.scripted(), until="angle", cost=0.18, config=config)
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert before["cost_high_water"]["writer"] == pytest.approx(0.18)
    assert sum(u["cost_usd"] for u in before["usage"]) == pytest.approx(0.54)
    with pytest.raises(ProviderError, match="per-job cost cap"):
        _run(tmp_path, [], until="outline", config=config)
    after = json.loads(state_path.read_text())
    assert after["usage"] == before["usage"]
    assert after["cost_high_water"] == before["cost_high_water"]


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ("none", None),
        ("legacy", None),
        ("output", "differs"),
        ("timeline", "differs"),
        ("metadata", "differs"),
        ("missing", "missing or empty"),
        ("empty", "missing or empty"),
        ("symlink", "outside"),
        ("names", "names are invalid"),
        ("partial_binding", "differs"),
    ],
)
def test_assembly_checkpoint_integrity(tmp_path, changed, reason):
    from video_studio.director.models import Assembly
    from video_studio.director.runner import (
        CheckpointError,
        State,
        _assembly_hashes,
        _require_passed_artifacts,
        artifact_path,
    )

    job = tmp_path / "job"
    (job / "director").mkdir(parents=True)
    output = job / "output.mp4"
    output.write_bytes(b"render")
    timeline = job / "timeline.json"
    timeline.write_text("{}")
    artifact = Assembly(output="output.mp4", timeline="timeline.json", effects=False, music=False)
    path = artifact_path(job, "assembly")
    path.write_text(artifact.model_dump_json())
    state = State(job)
    state.records["assembly"].status = "passed"
    if changed != "legacy":
        state.assembly_hashes = _assembly_hashes(job, artifact)
    if changed == "partial_binding":
        state.assembly_hashes.pop("timeline")
    state.save([])

    if changed == "output":
        output.write_bytes(b"substituted render")
    elif changed == "timeline":
        timeline.write_text('{"changed": true}')
    elif changed == "metadata":
        artifact.caption_box = True
        path.write_text(artifact.model_dump_json())
    elif changed == "missing":
        output.unlink()
    elif changed == "empty":
        timeline.write_text("")
    elif changed == "symlink":
        outside = tmp_path / "outside.mp4"
        outside.write_bytes(output.read_bytes())
        output.unlink()
        output.symlink_to(outside)
    elif changed == "names":
        artifact.output = "../outside.mp4"
        path.write_text(artifact.model_dump_json())

    saved = State(job)
    if reason is None:
        _require_passed_artifacts(job, saved)
    else:
        with pytest.raises(CheckpointError, match=reason) as exc:
            _require_passed_artifacts(job, saved)
        assert exc.value.stage == "assembly" and not exc.value.retryable


def test_assembly_retry_invalidates_saved_approval(tmp_path):
    from video_studio.director.runner import State, _begin_attempt

    (tmp_path / "director").mkdir()
    state = State(tmp_path)
    state.assembly_hashes = {"output": "previous"}
    state.records["assembly"].status = "passed"
    _begin_attempt(state, ("assembly", "final_qa"), "assembly", [])
    assert State(tmp_path).assembly_hashes is None


@pytest.mark.parametrize("changed", ["output.mp4", "timeline.json"])
def test_substituted_assembly_stops_runner_before_final_qa(tmp_path, fast_render, monkeypatch, changed):
    def interrupt(*args, **kwargs):
        raise ProviderError("interrupted final QA", retryable=True)

    monkeypatch.setattr(assemble, "measure", interrupt)
    with pytest.raises(ProviderError, match="interrupted final QA"):
        _run(tmp_path, fx.scripted())
    job = tmp_path / "job"
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert before["stages"]["assembly"]["status"] == "passed"
    assert before["assembly_hashes"]
    (job / changed).write_bytes(b"substituted")
    seen = []
    with pytest.raises(ProviderError, match="Saved assembly"):
        _run(tmp_path, [], on_stage=seen.append)
    assert not seen
    after = json.loads(state_path.read_text())
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    assert after["assembly_hashes"] == before["assembly_hashes"]


@pytest.mark.parametrize(
    ("status", "change", "restored"),
    [
        ("passed", "none", True),
        ("failed", "none", True),
        ("running", "none", True),
        ("running", "missing", False),
        ("running", "invalid", False),
        ("running", "external", False),
        ("running", "no_record", False),
        ("running", "no_gate", False),
    ],
)
def test_saved_repair_script_is_only_a_revision_hint(tmp_path, status, change, restored):
    from types import SimpleNamespace

    from video_studio.director.context import revision
    from video_studio.director.models import DirectorScript, GateResult
    from video_studio.director.runner import State, _read_repair_script, artifact_path

    job = tmp_path / "job"
    (job / "director").mkdir(parents=True)
    state = State(job)
    path = artifact_path(job, "script")
    draft = DirectorScript(
        title="Prior draft",
        lines=[{"beat": i, "text": f"Original line {i}."} for i in range(1, 4)],
    )
    path.write_text(draft.model_dump_json())
    record = state.records["script"]
    record.status = status
    record.attempts = 1
    record.artifact = path.name
    record.gates = [GateResult(passed=status != "failed")]
    if change == "missing":
        path.unlink()
    elif change == "invalid":
        path.write_text("{}")
    elif change == "external":
        outside = tmp_path / "outside.json"
        path.rename(outside)
        path.symlink_to(outside)
    elif change == "no_record":
        record.artifact = None
    elif change == "no_gate":
        record.gates = []
    state.save([])
    original_state = state.path.read_bytes()
    saved = State(job)

    result = _read_repair_script(job, saved)
    ctx = SimpleNamespace(artifacts={"script": result} if result is not None else {})
    prompt = revision(ctx, "script", "Repair the middle line.", "script")
    assert "Repair the middle line." in prompt
    assert ("Previous script:" in prompt) == restored
    assert ("Prior draft" in prompt) == restored
    assert result == (draft if restored else None)
    assert saved.records["script"].status == status
    assert state.path.read_bytes() == original_state


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("none", None),
        ("optional", None),
        ("omitted", "manifest is invalid"),
        ("duplicate", "manifest is invalid"),
        ("unexpected", "manifest is invalid"),
        ("traversal", "manifest is invalid"),
        ("missing", "captions.srt is missing or empty"),
        ("empty", "captions.srt is missing or empty"),
        ("directory", "captions.srt is missing or empty"),
        ("external", "captions.srt is outside"),
        ("missing_optional", "description.txt is missing or empty"),
    ],
)
def test_publication_checkpoint_requires_deliverables(tmp_path, change, reason):
    from video_studio.director.models import Published
    from video_studio.director.runner import CheckpointError, _require_saved_publication

    job = tmp_path / "job"
    job.mkdir()
    files = ["output.mp4", "captions.srt", "timeline.json", "script.json", "media.json", "narration.json"]
    for name in files:
        (job / name).write_text("fixture")
    captions = job / "captions.srt"
    if change == "optional":
        files += ["research.json", "verification.json", "description.txt"]
        for name in files[-3:]:
            (job / name).write_text("fixture")
    elif change == "omitted":
        files.remove("captions.srt")
    elif change == "duplicate":
        files.append("captions.srt")
    elif change == "unexpected":
        files.append("state.json")
    elif change == "traversal":
        files.append("../outside.txt")
    elif change == "missing":
        captions.unlink()
    elif change == "empty":
        captions.write_text("")
    elif change == "directory":
        captions.unlink()
        captions.mkdir()
    elif change == "external":
        outside = tmp_path / "outside.srt"
        captions.rename(outside)
        captions.symlink_to(outside)
    elif change == "missing_optional":
        files.append("description.txt")

    if reason is None:
        _require_saved_publication(job, Published(files=files))
    else:
        with pytest.raises(CheckpointError, match=reason) as exc:
            _require_saved_publication(job, Published(files=files))
        assert exc.value.stage == "publish" and not exc.value.retryable


@pytest.mark.parametrize("change", ["missing", "empty", "omitted"])
def test_completed_director_cannot_report_missing_exports_as_success(tmp_path, fast_render, change):
    _, _, job = _run(tmp_path, fx.scripted())
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    original = (job / "output.mp4").read_bytes()
    captions = job / "captions.srt"
    if change == "missing":
        captions.unlink()
    elif change == "empty":
        captions.write_text("")
    else:
        manifest = job / "director" / "15_publish.json"
        data = json.loads(manifest.read_text())
        data["files"].remove("captions.srt")
        manifest.write_text(json.dumps(data))

    seen = []
    with pytest.raises(ProviderError, match="Saved publish") as exc:
        _run(tmp_path, [], on_stage=seen.append)
    assert not exc.value.retryable and not seen
    after = json.loads(state_path.read_text())
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    assert after["failed"]["stage"] == "publish"
    assert (job / "output.mp4").read_bytes() == original


def test_director_never_approves_empty_export_on_first_run(tmp_path, fast_render, monkeypatch):
    from video_studio.director.runner import STAGES

    label, model, run, gate = STAGES["publish"]

    def empty_captions(ctx, feedback):
        artifact = run(ctx, feedback)
        (ctx.job_dir / "captions.srt").write_text("")
        return artifact

    monkeypatch.setitem(STAGES, "publish", (label, model, empty_captions, gate))
    with pytest.raises(ProviderError, match="Saved publish captions.srt is missing or empty") as exc:
        _run(tmp_path, fx.scripted())
    assert not exc.value.retryable
    state = json.loads((tmp_path / "job" / "director" / "state.json").read_text())
    assert state["stages"]["publish"]["status"] != "passed"
    assert state["failed"]["stage"] == "publish"


@pytest.mark.parametrize(
    "change",
    ["none", "captions.srt", "script.json", "media.json", "narration.json", "description.txt", "remove", "add"],
)
def test_publication_digest_binds_export_content(tmp_path, change):
    from video_studio.director.models import Published
    from video_studio.director.runner import CheckpointError, State, _require_saved_publication

    job = tmp_path / "job"
    (job / "director").mkdir(parents=True)
    files = ["output.mp4", "captions.srt", "timeline.json", "script.json", "media.json", "narration.json"]
    files.append("description.txt")
    for name in files:
        (job / name).write_text("original " + name)
    artifact = Published(files=files)
    state = State(job)
    state.publication_hashes = _require_saved_publication(job, artifact, bind=True)
    state.save([])
    saved = State(job)
    assert saved.publication_hashes == state.publication_hashes
    assert set(saved.publication_hashes) == set(files)
    if change == "remove":
        artifact.files.remove("description.txt")
    elif change == "add":
        (job / "verification.json").write_text("extra")
        artifact.files.append("verification.json")
    elif change != "none":
        (job / change).write_text("substituted but nonempty")
    if change == "none":
        assert _require_saved_publication(job, artifact, saved.publication_hashes) == saved.publication_hashes
    else:
        with pytest.raises(CheckpointError, match="exports differ") as exc:
            _require_saved_publication(job, artifact, saved.publication_hashes)
        assert exc.value.stage == "publish" and not exc.value.retryable
    # Old checkpoints have no byte-level attestation; preserve availability-only behavior.
    assert _require_saved_publication(job, artifact) is None


def test_completed_director_rejects_substituted_nonempty_caption(tmp_path, fast_render):
    _, _, job = _run(tmp_path, fx.scripted())
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    assert "captions.srt" in before["publication_hashes"]
    captions = job / "captions.srt"
    captions.write_text("1\n00:00:00,000 --> 00:00:01,000\nUnapproved caption\n")
    seen = []
    with pytest.raises(ProviderError, match="Saved publish exports differ") as exc:
        _run(tmp_path, [], on_stage=seen.append)
    assert not exc.value.retryable and not seen
    after = json.loads(state_path.read_text())
    assert after["publication_hashes"] == before["publication_hashes"]
    assert after["stages"] == before["stages"] and after["usage"] == before["usage"]
    assert after["failed"]["stage"] == "publish"
