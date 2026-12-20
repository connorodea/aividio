"""Final visual review covers the timeline and cannot silently omit a sampled frame."""

from types import SimpleNamespace

import pytest

from video_studio.director import assemble, shots
from video_studio.director.llm import CapReached
from video_studio.director.measure import MediaReport, Stretch
from video_studio.director.models import FinalQA, FinalReview
from video_studio.providers.base import ProviderError
from video_studio.timeline import Asset, AudioClip, Provenance, Timeline, VisualClip


def _clips(count):
    return [VisualClip(asset_id="v", start_ms=i * 2000, duration_ms=2000) for i in range(count)]


@pytest.mark.parametrize("count", [1, 3, 8, 9, 15, 16, 17, 31, 200])
def test_qa_sampling_includes_first_and_last_shots(count):
    times = assemble._qa_sample_times(_clips(count))
    assert len(times) == min(count, assemble.QA_FRAMES)
    assert times == sorted(set(times))
    assert times[0] == 1.0
    assert times[-1] == 2 * count - 1
    assert all(t % 2 == 1 for t in times)


def test_no_visuals_fails_before_the_judge():
    with pytest.raises(ProviderError, match="no visual shots") as exc:
        assemble._qa_sample_times([])
    assert not exc.value.retryable


def _review(indices):
    return FinalReview.model_validate(
        {
            "frames": [{"index": i, "visual": 8, "caption_legible": True, "matches_narration": 8} for i in indices],
            "total": 9,
        }
    )


@pytest.mark.parametrize("indices", [[], [0], [0, 1], [0, 0, 2], [-1, 0, 1], [0, 1, 3], [0, 1, 2, 3]])
def test_incomplete_duplicate_or_unknown_review_indices_fail(indices):
    with pytest.raises(ProviderError, match="every sampled frame exactly once") as exc:
        assemble._validate_frame_review(_review(indices), 3)
    assert not exc.value.retryable


@pytest.mark.parametrize("indices", [[0, 1, 2], [2, 0, 1]])
def test_complete_review_is_order_independent(indices):
    assemble._validate_frame_review(_review(indices), 3)


@pytest.mark.parametrize("mode", ["complete", "incomplete", "cap", "silence", "changed"])
def test_final_qa_checks_coverage_at_the_actual_review_boundary(tmp_path, monkeypatch, mode):
    tl = Timeline(
        duration_ms=30_000,
        assets=[
            Asset(
                id="v",
                kind="image",
                path="fixture.jpg",
                sha256="0" * 64,
                provenance=Provenance(source="test", license="generated"),
            ),
            Asset(
                id="narration",
                kind="audio",
                path="fixture.wav",
                sha256="0" * 64,
                provenance=Provenance(source="test", license="generated"),
            ),
        ],
        items=[*_clips(15), AudioClip(asset_id="narration", start_ms=0, duration_ms=28_000)],
    )
    (tmp_path / "timeline.json").write_text(tl.model_dump_json())
    (tmp_path / "output.mp4").write_bytes(b"reviewed video")
    seen = []

    def sample(_out, times, dest):
        seen.extend(times)
        dest.mkdir(parents=True)
        frames = []
        for i in range(len(times)):
            frame = dest / f"frame_{i}.jpg"
            frame.write_bytes(b"fixture")
            frames.append(frame)
        return frames

    def ask(_step, _role, _system, user, _schema, _temperature, images):
        assert len(images) == 8
        assert "at 29.0s" in user
        if mode == "cap":
            raise CapReached("fixture cap")
        if mode == "changed":
            (tmp_path / "output.mp4").write_bytes(b"replacement video")
        return _review(list(range(8 if mode in {"complete", "changed"} else 7)))

    ctx = SimpleNamespace(
        job_dir=tmp_path,
        topic="fixture",
        artifacts={"assembly": SimpleNamespace(output="output.mp4", timeline="timeline.json")},
        note=lambda *_: None,
        check_cancelled=lambda _: None,
        director=SimpleNamespace(
            can_afford=lambda _: True,
            ask=ask,
            config=SimpleNamespace(threshold=lambda _, default: default),
        ),
    )
    silence = [Stretch(10, 14)] if mode == "silence" else []
    monkeypatch.setattr(assemble, "measure", lambda _: MediaReport(duration_s=30, loudness_lufs=-16, silent=silence))
    monkeypatch.setattr(assemble, "_transcript", lambda *_: None)
    monkeypatch.setattr(assemble, "sample_frames", sample)
    monkeypatch.setattr(shots, "final_script", lambda _: SimpleNamespace(lines=[]))
    if mode == "incomplete":
        with pytest.raises(ProviderError, match="every sampled frame exactly once"):
            assemble.run_final_qa(ctx, "")
    elif mode == "changed":
        with pytest.raises(ProviderError, match="artifacts changed during review") as exc:
            assemble.run_final_qa(ctx, "")
        assert not exc.value.retryable
    else:
        qa = assemble.run_final_qa(ctx, "")
        assert qa.media["artifact_sha256"] == assemble._qa_artifact_hashes(tmp_path)
        assert (qa.review is None) == (mode in {"cap", "silence"})
        assert qa.media["problems"] == (["silent mix during narration (4.000s at 10.000s)"] if silence else [])
        gate = assemble.gate_final_qa(ctx, qa)
        assert gate.passed == (mode != "silence")
        assert gate.final == (mode == "silence")
    if mode == "silence":
        assert seen == []
    else:
        assert len(seen) == 8 and seen[0] == 1 and seen[-1] == 29


@pytest.mark.parametrize("with_review", [False, True])
@pytest.mark.parametrize(
    ("lufs", "problems", "unheard", "overlaps", "wer", "passed", "terminal"),
    [
        (-16.0, [], [], 0, None, True, False),
        (-30.0, ["loudness -30.0 LUFS is outside -26..-14 LUFS"], [], 0, None, False, False),
        (float("-inf"), ["loudness -inf LUFS is outside -26..-14 LUFS"], [], 0, None, False, True),
        (-16.0, ["silent mix during narration (4.000s at 10.000s)"], [], 0, None, False, True),
        (-30.0, ["loudness -30.0 LUFS", "black picture 1.0s at 0.0s"], [], 0, None, False, True),
        (-16.0, [], [1], 0, None, False, True),
        (-16.0, [], [], 1, None, False, True),
        (-16.0, [], [], 0, 0.5, False, True),
    ],
)
def test_final_qa_only_retries_repairable_defects(
    with_review, lufs, problems, unheard, overlaps, wer, passed, terminal
):
    ctx = SimpleNamespace(director=SimpleNamespace(config=SimpleNamespace(threshold=lambda _, default: default)))
    qa = FinalQA(
        media={"loudness_lufs": lufs, "problems": problems},
        review=_review([0]) if with_review else None,
        unheard_lines=unheard,
        caption_overlaps=overlaps,
        transcript_wer=wer,
    )
    gate = assemble.gate_final_qa(ctx, qa)
    assert gate.passed == passed
    assert gate.final == terminal


@pytest.mark.parametrize("researched", [False, True])
@pytest.mark.parametrize("defect", ["none", "missing", "empty", "omitted", "duplicate", "unexpected"])
def test_publish_requires_complete_nonempty_manifest(tmp_path, researched, defect):
    from video_studio.director.models import Published

    ctx = SimpleNamespace(job_dir=tmp_path, sheet=object() if researched else None)
    files = assemble._publish_files(ctx)
    for name in files:
        (tmp_path / name).write_text("fixture")
    if researched:
        import json

        (tmp_path / "script.json").write_text(json.dumps({"title": "T", "sentences": ["A"], "claims": [["c1"]]}))
        (tmp_path / "verification.json").write_text(
            json.dumps({"passed": True, "final": {"title": "T", "sentences": [{"text": "A", "claims": ["c1"]}]}})
        )
    ctx.artifacts = {"final_qa": FinalQA(media={"artifact_sha256": assemble._qa_artifact_hashes(tmp_path)})}
    binding = assemble._publish_sidecar_hashes(tmp_path, files)
    target = "research.json" if researched else "captions.srt"
    if defect == "missing":
        (tmp_path / target).unlink()
    elif defect == "empty":
        (tmp_path / target).write_bytes(b"")
    elif defect == "omitted":
        files.remove(target)
    elif defect == "duplicate":
        files.append(target)
    elif defect == "unexpected":
        files.append("../outside.json")
    gate = assemble.gate_publish(ctx, Published(files=files, sidecar_sha256=binding))
    assert gate.passed == (defect == "none")
    assert gate.final == (defect != "none")


@pytest.mark.parametrize("defect", ["rejected", "wrong_title", "wrong_text", "wrong_claims", "malformed"])
def test_publish_requires_research_audit_for_exact_script(tmp_path, defect):
    import json

    from video_studio.director.models import Published

    ctx = SimpleNamespace(job_dir=tmp_path, sheet=object())
    files = assemble._publish_files(ctx)
    for name in files:
        (tmp_path / name).write_text("fixture")
    (tmp_path / "script.json").write_text(json.dumps({"title": "T", "sentences": ["A"], "claims": [["c1"]]}))
    audit = {"passed": True, "final": {"title": "T", "sentences": [{"text": "A", "claims": ["c1"]}]}}
    if defect == "rejected":
        audit["passed"] = False
    elif defect == "wrong_title":
        audit["final"]["title"] = "Other"
    elif defect == "wrong_text":
        audit["final"]["sentences"][0]["text"] = "B"
    elif defect == "wrong_claims":
        audit["final"]["sentences"][0]["claims"] = ["c2"]
    (tmp_path / "verification.json").write_text("{" if defect == "malformed" else json.dumps(audit))
    ctx.artifacts = {"final_qa": FinalQA(media={"artifact_sha256": assemble._qa_artifact_hashes(tmp_path)})}
    gate = assemble.gate_publish(ctx, Published(files=files))
    assert not gate.passed and gate.final
    assert any("Research verification" in p for p in gate.problems)


@pytest.mark.parametrize("defect", ["none", "output", "timeline", "no_binding", "partial_binding", "no_qa"])
def test_publish_requires_exact_reviewed_artifact_bytes(tmp_path, defect):
    from video_studio.director.models import Published

    ctx = SimpleNamespace(job_dir=tmp_path, sheet=None)
    files = assemble._publish_files(ctx)
    for name in files:
        (tmp_path / name).write_text("reviewed fixture")
    hashes = assemble._qa_artifact_hashes(tmp_path)
    qa = FinalQA(media={"artifact_sha256": hashes})
    ctx.artifacts = {"final_qa": qa}
    if defect == "output":
        (tmp_path / "output.mp4").write_text("other nonempty video")
    elif defect == "timeline":
        (tmp_path / "timeline.json").write_text("other nonempty timeline")
    elif defect == "no_binding":
        qa.media.clear()
    elif defect == "partial_binding":
        hashes.pop("timeline.json")
    elif defect == "no_qa":
        ctx.artifacts.clear()
    binding = assemble._publish_sidecar_hashes(tmp_path, files)
    gate = assemble.gate_publish(ctx, Published(files=files, sidecar_sha256=binding))
    assert gate.passed == (defect == "none")
    assert gate.final == (defect != "none")
    if defect != "none":
        assert any("Final QA" in p or "final QA" in p for p in gate.problems)


@pytest.mark.parametrize("mode", ["complete", "cap", "weak", "cancel_extract", "cancel_batch", "cancel_last"])
def test_extended_final_qa_reviews_every_clip_in_bounded_batches(tmp_path, monkeypatch, mode):
    from video_studio.director.models import Brief

    tl = Timeline(
        duration_ms=100_000,
        assets=[
            Asset(
                id="v",
                kind="image",
                path="fixture.jpg",
                sha256="0" * 64,
                provenance=Provenance(source="test", license="generated"),
            ),
        ],
        items=_clips(50),
    )
    (tmp_path / "timeline.json").write_text(tl.model_dump_json())
    (tmp_path / "output.mp4").write_bytes(b"fixture")
    seen = []
    batch_sizes = []
    cancelled = False

    from video_studio.director.runner import Cancelled

    def check_cancelled(stage):
        if cancelled:
            raise Cancelled(stage)

    def sample(_out, times, dest):
        nonlocal cancelled
        seen.extend(times)
        dest.mkdir(parents=True)
        frames = []
        for i in range(len(times)):
            frame = dest / f"frame_{i}.jpg"
            frame.write_bytes(b"fixture")
            frames.append(frame)
        if mode == "cancel_extract":
            cancelled = True
        return frames

    def ask(_step, _role, system, _user, _schema, _temperature, images):
        nonlocal cancelled
        assert "educational video segment" in system
        batch_sizes.append(len(images))
        if (mode == "cancel_batch" and len(batch_sizes) == 1) or (mode == "cancel_last" and len(batch_sizes) == 7):
            cancelled = True
        if mode == "cap" and len(batch_sizes) == 2:
            raise CapReached("fixture cap")
        result = _review(list(range(len(images))))
        if mode == "weak" and len(batch_sizes) == 2:
            result.total = 2
        return result

    ctx = SimpleNamespace(
        job_dir=tmp_path,
        topic="fixture",
        artifacts={
            "assembly": SimpleNamespace(output="output.mp4", timeline="timeline.json"),
            "brief": Brief(
                audience="all viewers",
                goal="explain the topic",
                tone="clear",
                length_s=90,
                key_message="test",
            ),
        },
        note=lambda *_: None,
        check_cancelled=lambda _: None,
        director=SimpleNamespace(
            can_afford=lambda _: True,
            ask=ask,
            config=SimpleNamespace(threshold=lambda _, default: default),
        ),
    )
    monkeypatch.setattr(assemble, "measure", lambda _: MediaReport(duration_s=100, loudness_lufs=-16))
    monkeypatch.setattr(assemble, "_transcript", lambda *_: None)
    monkeypatch.setattr(assemble, "sample_frames", sample)
    monkeypatch.setattr(shots, "final_script", lambda _: SimpleNamespace(lines=[]))
    ctx.check_cancelled = check_cancelled
    if mode.startswith("cancel_"):
        with pytest.raises(Cancelled, match="final_qa"):
            assemble.run_final_qa(ctx, "")
        expected = {"cancel_extract": [], "cancel_batch": [8], "cancel_last": [8] * 6 + [2]}
        assert batch_sizes == expected[mode]
        assert len(seen) == (8 if mode == "cancel_extract" else sum(batch_sizes))
    elif mode == "cap":
        with pytest.raises(ProviderError, match="budget exhausted after 8/50"):
            assemble.run_final_qa(ctx, "")
        assert batch_sizes == [8, 8]
    else:
        qa = assemble.run_final_qa(ctx, "")
        assert seen == list(range(1, 100, 2))
        assert batch_sizes == [8] * 6 + [2]
        assert [frame.index for frame in qa.review.frames] == list(range(50))
        assert assemble.gate_final_qa(ctx, qa).passed == (mode == "complete")
