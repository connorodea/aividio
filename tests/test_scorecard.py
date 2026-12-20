"""Quality scorecard and publish gate (VS-15-007): derived pace bar, measured checks, persistence and the gate."""

import json
import math
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from video_studio import scorecard
from video_studio.config import get_settings
from video_studio.intel.profile import assemble_profile, save_profile
from video_studio.storage import job_dir

SRT = """1
00:00:00,000 --> 00:00:02,000
Ocean tides follow the moon.

2
00:00:02,000 --> 00:00:04,000
Two high tides arrive each day.

3
00:00:04,000 --> 00:00:06,000
The sun adds a smaller push.

4
00:00:06,000 --> 00:00:08,000
Spring tides are the strongest.

5
00:00:08,000 --> 00:00:10,000
Neap tides are the weakest.
"""
SEGMENTS = ["red", "blue", "green", "yellow", "white"]


def _make_video(dest: Path, colors: list[str], seconds: float = 2.0) -> Path:
    """A 1080x1920 MP4 with one hard cut between each colour and a sine tone under it."""
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for color in colors:
        args += ["-f", "lavfi", "-t", str(seconds), "-i", f"color=c={color}:s=1080x1920:r=30"]
    total = seconds * len(colors)
    args += ["-f", "lavfi", "-t", str(total), "-i", "sine=frequency=440:sample_rate=48000"]
    n = len(colors)
    graph = "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
    args += ["-filter_complex", graph, "-map", "[v]", "-map", f"{n}:a", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    args += ["-r", "30", "-c:a", "aac", "-shortest", str(dest)]
    subprocess.run(args, check=True, capture_output=True, timeout=120)
    return dest


@pytest.fixture(scope="module")
def cut_video(tmp_path_factory) -> Path:
    return _make_video(tmp_path_factory.mktemp("scorecard_media") / "cut.mp4", SEGMENTS)


def _job_folder(tenant_id: uuid.UUID, video: Path, *, captions: str | None = SRT) -> uuid.UUID:
    data_dir = get_settings().data_dir
    job_id = uuid.uuid4()
    folder = job_dir(data_dir, tenant_id, job_id)
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copy2(video, folder / "output.mp4")
    if captions is not None:
        (folder / "captions.srt").write_text(captions)
    (folder / "metadata.json").write_text(json.dumps({"title": "Tides"}))
    return job_id


def _measured_reference(video: Path, captions: str | None = SRT):
    """A reference profile measured from a real file, the way VS-15-001 measures one."""
    from video_studio.intel.profile import detect_hard_cuts, probe_video_stream

    probed = probe_video_stream(video)
    cuts = detect_hard_cuts(video)
    return assemble_profile(
        duration_s=probed.duration_s,
        width=probed.width,
        height=probed.height,
        fps=probed.fps,
        cut_times_s=cuts,
        captions_text=captions,
    )


# --- the derived bar -------------------------------------------------------------------------------------------------


def test_bar_comes_from_the_reference_shot_distribution_and_word_rate():
    ref = assemble_profile(
        duration_s=60.0,
        width=1080,
        height=1920,
        fps=30.0,
        cut_times_s=[3.0 * i for i in range(1, 20)],
        captions_text=" ".join(["word"] * 186),
    )
    bar = scorecard.derive_bar(ref)
    shots = ref.shot_lengths
    frame = 1 / 30
    assert bar.shot_median_s == pytest.approx((shots.p10 - frame, shots.p90 + frame))
    cut_error = 2 * math.sqrt(19) / (60.0 / 60)
    assert bar.cuts_per_min == pytest.approx((ref.cuts_per_min - cut_error, ref.cuts_per_min + cut_error))
    wpm_error = 2 * ref.wpm / math.sqrt(ref.word_count)
    assert bar.wpm == pytest.approx((ref.wpm - wpm_error, ref.wpm + wpm_error))
    assert bar.aspect == pytest.approx(1080 / 1920)
    assert bar.chapters_required is False


def test_reference_without_cuts_allows_at_most_one_cut_per_its_duration():
    ref = assemble_profile(duration_s=30.0, width=1920, height=1080, fps=24.0, cut_times_s=[])
    bar = scorecard.derive_bar(ref)
    assert bar.cuts_per_min == pytest.approx((0.0, 2 * 1 / 0.5))  # no cuts counts as one, over 0.5 minutes
    assert bar.wpm is None
    assert bar.aspect == pytest.approx(1920 / 1080)


def test_reference_with_chapters_requires_chapters():
    ref = assemble_profile(
        duration_s=600.0, width=1920, height=1080, fps=30.0, cut_times_s=[], chapters=[0.0, 200.0, 400.0]
    )
    assert scorecard.derive_bar(ref).chapters_required is True


def test_pace_checks_pass_inside_the_band_and_fail_outside_it():
    ref = assemble_profile(
        duration_s=10.0,
        width=1080,
        height=1920,
        fps=30.0,
        cut_times_s=[2.0, 4.0, 6.0, 8.0],
        captions_text=SRT,
    )
    same = assemble_profile(
        duration_s=10.0,
        width=1080,
        height=1920,
        fps=30.0,
        cut_times_s=[2.0, 4.0, 6.0, 8.0],
        captions_text=SRT,
    )
    checks = {
        c["name"]: c
        for c in scorecard.pace_checks(scorecard.derive_bar(ref), same, ref, width=1080, height=1920, chapters=0)
    }
    assert all(checks[name]["passed"] for name in ("pace_median_shot", "cuts_per_min", "wpm", "resolution"))
    assert checks["chapters"]["passed"] is None  # the reference has no chapters, so none are required

    long_take = assemble_profile(duration_s=10.0, width=1080, height=1920, fps=30.0, cut_times_s=[], captions_text=SRT)
    failing = {
        c["name"]: c
        for c in scorecard.pace_checks(scorecard.derive_bar(ref), long_take, ref, width=1080, height=1920, chapters=0)
    }
    assert failing["pace_median_shot"]["passed"] is False  # one 10 s shot against a 2 s median


def test_resolution_and_missing_words_per_minute_fail_the_check():
    ref = assemble_profile(
        duration_s=10.0, width=1080, height=1920, fps=30.0, cut_times_s=[2.0, 4.0, 6.0, 8.0], captions_text=SRT
    )
    measured = assemble_profile(duration_s=10.0, width=1080, height=1920, fps=30.0, cut_times_s=[2.0, 4.0, 6.0, 8.0])
    checks = {
        c["name"]: c
        for c in scorecard.pace_checks(scorecard.derive_bar(ref), measured, ref, width=1920, height=1080, chapters=0)
    }
    assert checks["resolution"]["passed"] is False
    assert checks["wpm"]["passed"] is False  # the candidate has no captions to count
    assert checks["wpm"]["measured"] is None


def test_chapters_required_by_the_reference_must_be_present():
    ref = assemble_profile(
        duration_s=600.0, width=1080, height=1920, fps=30.0, cut_times_s=[], chapters=[0.0, 200.0, 400.0]
    )
    measured = assemble_profile(duration_s=600.0, width=1080, height=1920, fps=30.0, cut_times_s=[])
    checks = {
        c["name"]: c
        for c in scorecard.pace_checks(scorecard.derive_bar(ref), measured, ref, width=1080, height=1920, chapters=0)
    }
    assert checks["chapters"]["passed"] is False


# --- the publish gate -----------------------------------------------------------------------------------------------


def _card(job_id, sha, status="pass", verdict="pending"):
    return {
        "schema": 1,
        "job_id": str(job_id),
        "status": status,
        "output_sha256": sha,
        "defects": [] if status == "pass" else ["pace cuts_per_min: measured 1, band [5, 9]"],
        "human_verdict": {"verdict": verdict, "note": "", "at": None},
    }


def _write_card(tenant_id, job_id, card):
    path = scorecard.scorecard_path(get_settings().data_dir, tenant_id, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(card))


def test_gate_refuses_a_video_with_no_job_or_no_scorecard():
    tenant = uuid.uuid4()
    assert "not made by a job" in scorecard.publication_block(get_settings().data_dir, tenant, None, "a" * 64)
    job = uuid.uuid4()
    reason = scorecard.publication_block(get_settings().data_dir, tenant, job, "a" * 64)
    assert "no scorecard" in reason


def test_gate_refuses_needs_review_a_different_file_and_a_rejection():
    tenant, job, sha = uuid.uuid4(), uuid.uuid4(), "b" * 64
    data = get_settings().data_dir
    _write_card(tenant, job, _card(job, sha, status="needs_review"))
    assert scorecard.publication_block(data, tenant, job, sha).startswith("needs_review:")
    _write_card(tenant, job, _card(job, sha))
    assert scorecard.publication_block(data, tenant, job, "c" * 64).startswith("the scorecard is for a different")
    assert scorecard.publication_block(data, tenant, job, sha) is None
    _write_card(tenant, job, _card(job, sha, verdict="rejected"))
    assert "rejected" in scorecard.publication_block(data, tenant, job, sha)


def test_gate_is_tenant_isolated():
    owner, other, job, sha = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), "d" * 64
    _write_card(owner, job, _card(job, sha))
    assert scorecard.publication_block(get_settings().data_dir, owner, job, sha) is None
    assert scorecard.publication_block(get_settings().data_dir, other, job, sha) is not None


def test_set_verdict_validates_and_keeps_the_scorecard(tmp_path):
    tenant, job, sha = uuid.uuid4(), uuid.uuid4(), "e" * 64
    data = get_settings().data_dir
    with pytest.raises(scorecard.ScorecardError, match="no scorecard"):
        scorecard.set_verdict(data, tenant, job, "accepted")
    _write_card(tenant, job, _card(job, sha))
    with pytest.raises(scorecard.ScorecardError, match="verdict must be one of"):
        scorecard.set_verdict(data, tenant, job, "maybe")
    card = scorecard.set_verdict(data, tenant, job, "rejected", " off-brand hook ")
    assert card["human_verdict"]["verdict"] == "rejected"
    assert card["human_verdict"]["note"] == "off-brand hook"
    assert card["human_verdict"]["at"]
    assert card["status"] == "pass"


# --- measured scoring of a real video ----------------------------------------------------------------------------


def test_a_video_scored_against_its_own_profile_passes_every_measured_check(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    save_profile(data, tenant, _measured_reference(cut_video), profile_id="bold")

    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")

    assert card["status"] == "pass", card["defects"]
    assert card["defects"] == []
    assert card["reference"]["profile_id"] == "bold"
    names = {c["name"]: c for c in card["pacing"]}
    assert names["pace_median_shot"]["passed"] and names["cuts_per_min"]["passed"] and names["wpm"]["passed"]
    assert card["measured"]["width"] == 1080 and card["measured"]["height"] == 1920
    assert card["numeric"]["passed"] is True and card["technical"]["passed"] is True
    assert card["rubric"] == {"applicable": False}  # no director record: not a director job
    on_disk = json.loads((job_dir(data, tenant, job) / "scorecard.json").read_text())
    assert on_disk["output_sha256"] == card["output_sha256"]


def test_a_video_is_needs_review_against_a_reference_it_does_not_match(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    slow_reference = assemble_profile(
        duration_s=10.0, width=1080, height=1920, fps=30.0, cut_times_s=[], captions_text=SRT
    )
    save_profile(data, tenant, slow_reference, profile_id="slow")

    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="slow")

    assert card["status"] == "needs_review"
    assert any(d.startswith("pace cuts_per_min") for d in card["defects"])
    assert scorecard.publication_block(data, tenant, job, card["output_sha256"]).startswith("needs_review:")


def test_no_reference_profile_means_no_bar_and_needs_review(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)

    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="never-made")

    assert card["status"] == "needs_review"
    assert card["reference"] is None and card["bar"]["pace"] is None
    assert any("no reference profile" in d for d in card["defects"])


def test_another_tenants_reference_profile_is_invisible(cut_video):
    owner, other = uuid.uuid4(), uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(other, cut_video)
    save_profile(data, owner, _measured_reference(cut_video), profile_id="bold")

    card = scorecard.compute_for_job(data, other, job, reference_profile_id="bold")

    assert card["reference"] is None and card["status"] == "needs_review"


def test_a_job_without_output_cannot_be_scored():
    tenant = uuid.uuid4()
    folder = job_dir(get_settings().data_dir, tenant, uuid.uuid4())
    folder.mkdir(parents=True)
    with pytest.raises(scorecard.ScorecardError, match="no output.mp4"):
        scorecard.compute_for_job(get_settings().data_dir, tenant, uuid.uuid4(), reference_profile_id="bold")


def test_rescoring_keeps_a_human_verdict_only_for_the_same_file(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    save_profile(data, tenant, _measured_reference(cut_video), profile_id="bold")
    scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")
    scorecard.set_verdict(data, tenant, job, "rejected", "not this one")

    again = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")
    assert again["human_verdict"]["verdict"] == "rejected"

    _make_video(job_dir(data, tenant, job) / "output.mp4", ["red", "blue"])
    changed = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")
    assert changed["human_verdict"]["verdict"] == "pending"


def test_passing_scorecard_opens_the_gate_for_its_own_file(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    save_profile(data, tenant, _measured_reference(cut_video), profile_id="bold")
    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")
    gate = scorecard.with_publish_gate(data, tenant, job, card)["publish_gate"]
    assert gate == {"open": True, "reason": None}


# --- the director's own gates decide the rubric, the claim check and the final QA -----------------------------------


def _director_record(
    folder: Path,
    *,
    critic_score: float,
    critic_passed: bool = True,
    verify_method: str = "research",
    degraded: bool = False,
) -> None:
    from video_studio.director.runner import ORDER

    def gate(passed, score, threshold, **extra):
        return {"passed": passed, "score": score, "threshold": threshold, "problems": [], "degraded": degraded, **extra}

    stages = {
        "critic": {"stage": "critic", "status": "passed", "gates": [gate(critic_passed, critic_score, 7.5)]},
        "verify": {"stage": "verify", "status": "passed", "gates": [gate(True, None, None)]},
        "final_qa": {"stage": "final_qa", "status": "passed", "gates": [gate(True, 7.0, 5.0)]},
    }
    (folder / "director").mkdir(exist_ok=True)
    (folder / "director" / "state.json").write_text(json.dumps({"version": 1, "stages": stages}))

    def artifact(stage, body):
        (folder / "director" / f"{ORDER.index(stage) + 1:02d}_{stage}.json").write_text(json.dumps(body))

    artifact("critic", {"scores": {"hook": critic_score}, "total": critic_score, "problems": [], "feedback": ""})
    artifact("verify", {"method": verify_method, "rows": [{"text": "a", "action": "kept"}], "coverage": 1.0})


def test_director_record_passes_the_rubric_claims_and_final_qa_bars(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    save_profile(data, tenant, _measured_reference(cut_video), profile_id="bold")
    _director_record(job_dir(data, tenant, job), critic_score=8.0)

    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")

    assert card["status"] == "pass", card["defects"]
    assert card["rubric"]["applicable"] and card["rubric"]["passed"] and card["rubric"]["total"] == 8.0
    assert card["rubric"]["threshold"] == 7.5 and card["bar"]["rubric_min"] == 7.5
    assert card["claims"]["passed"] and card["claims"]["method"] == "research"
    assert card["final_qa"]["passed"] and card["bar"]["final_qa_min"] == 5.0


def test_a_script_below_the_directors_rubric_bar_needs_review(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    save_profile(data, tenant, _measured_reference(cut_video), profile_id="bold")
    _director_record(job_dir(data, tenant, job), critic_score=6.0, critic_passed=False)

    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")

    assert card["status"] == "needs_review"
    assert card["rubric"]["passed"] is False
    assert any(d.startswith("script rubric failed") for d in card["defects"])


def test_a_degraded_or_unchecked_claim_step_is_not_a_pass(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    save_profile(data, tenant, _measured_reference(cut_video), profile_id="bold")
    _director_record(job_dir(data, tenant, job), critic_score=8.0, verify_method="skipped")

    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")

    assert card["status"] == "needs_review"
    assert card["claims"]["passed"] is False
    assert any(d.startswith("claim check failed") for d in card["defects"])


def test_a_judgement_made_without_a_judge_is_not_a_rubric_pass(cut_video):
    tenant = uuid.uuid4()
    data = get_settings().data_dir
    job = _job_folder(tenant, cut_video)
    save_profile(data, tenant, _measured_reference(cut_video), profile_id="bold")
    _director_record(job_dir(data, tenant, job), critic_score=8.0, degraded=True)

    card = scorecard.compute_for_job(data, tenant, job, reference_profile_id="bold")

    assert card["status"] == "needs_review"
    assert card["rubric"]["passed"] is False


def test_the_worker_writes_a_scorecard_for_a_finished_video_and_never_fails_the_job(cut_video, monkeypatch):
    from types import SimpleNamespace

    from video_studio import jobs

    tenant = uuid.uuid4()
    job = _job_folder(tenant, cut_video)
    settings = get_settings()
    finished = SimpleNamespace(id=job, tenant_id=tenant, template="bold")

    jobs._write_scorecard(finished, settings)

    card = scorecard.load_scorecard(settings.data_dir, tenant, job)
    assert card is not None and card["status"] == "needs_review"  # the template has no reference profile yet

    def broken(*_args, **_kwargs):
        raise RuntimeError("ffprobe fell over")

    monkeypatch.setattr(scorecard, "compute_for_job", broken)
    jobs._write_scorecard(SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant, template="bold"), settings)
