"""Director runner: full offline run (real ffmpeg), gate retries with feedback, resume from the failed stage, cost
cap, plan-only runs on recorded LLM replies, and the dispatch from run_pipeline. No network."""

import json
import shutil

import pytest

from tests import director_fixtures as fx
from video_studio.director import assemble
from video_studio.director.measure import MediaReport
from video_studio.director.runner import GateFailed, run_director
from video_studio.providers.base import ProviderError
from video_studio.templates import get_template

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
    from PIL import Image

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
        max_duration_ms=15_000,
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
        max_duration_ms=15_000,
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
    monkeypatch.setattr(jobs, "_max_duration_ms", lambda _tenant: 15_000)  # the scripted video is 10 s long
    tenant_id, h = make_tenant("director-fail")
    job_id = client.post("/v1/jobs", json={"topic": "Why octopuses are so intelligent"}, headers=h).json()["id"]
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
            max_duration_ms=15_000,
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
