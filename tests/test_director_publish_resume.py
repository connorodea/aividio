"""A completed director checkpoint must not bypass the publication gate on resume."""

import json
from types import SimpleNamespace

import pytest

from tests import director_fixtures as fx
from tests.test_director_runner import _run
from tests.test_director_runner import fast_render as fast_render
from video_studio.director import assemble
from video_studio.director.models import FinalQA, Published
from video_studio.director.runner import (
    Cancelled,
    CheckpointError,
    GateFailed,
    _check_cached_publish,
    _verify_published_output,
)


@pytest.mark.parametrize("defect", ["none", "output", "timeline", "captions", "old_qa", "null_publish"])
def test_cached_publish_rechecks_manifest_and_binding(tmp_path, defect):
    ctx = SimpleNamespace(job_dir=tmp_path, sheet=None, artifacts={})
    files = assemble._publish_files(ctx)
    for name in files:
        (tmp_path / name).write_text("fixture")
    ctx.artifacts["publish"] = Published(files=files, sidecar_sha256=assemble._publish_sidecar_hashes(tmp_path, files))
    ctx.artifacts["final_qa"] = FinalQA(media={"artifact_sha256": assemble._qa_artifact_hashes(tmp_path)})
    if defect in {"output", "timeline"}:
        name = "output.mp4" if defect == "output" else "timeline.json"
        (tmp_path / name).write_text("different bytes")
    elif defect == "captions":
        (tmp_path / "captions.srt").unlink()
    elif defect == "old_qa":
        ctx.artifacts["final_qa"].media.clear()
    elif defect == "null_publish":
        ctx.artifacts["publish"] = None
    if defect == "none":
        _check_cached_publish(ctx, 1)
    else:
        with pytest.raises(GateFailed) as exc:
            _check_cached_publish(ctx, 1)
        assert exc.value.stage == "publish" and not exc.value.retryable


@pytest.mark.parametrize("defect", ["none", "output", "captions", "old_qa"])
def test_completed_director_resume_revalidates_publication(tmp_path, fast_render, defect):
    summary, _, job = _run(tmp_path, fx.scripted())
    state_file = job / "director" / "state.json"
    before = json.loads(state_file.read_text())
    if defect == "output":
        (job / "output.mp4").write_bytes(b"different nonempty video")
    elif defect == "captions":
        (job / "captions.srt").unlink()
    elif defect == "old_qa":
        qa_path = job / "director" / "14_final_qa.json"
        qa = json.loads(qa_path.read_text())
        qa["media"].pop("artifact_sha256")
        qa_path.write_text(json.dumps(qa))
    seen = []
    if defect == "none":
        resumed, chat, _ = _run(tmp_path, [], on_stage=seen.append)
        assert resumed["sha256"] == summary["sha256"] and chat.calls == []
    else:
        # The integrated runner rejects changed media at the earlier assembly checkpoint.
        expected_stage = "assembly" if defect == "output" else "publish"
        error = GateFailed if defect == "old_qa" else CheckpointError
        with pytest.raises(error) as exc:
            _run(tmp_path, [], on_stage=seen.append)
        assert exc.value.stage == expected_stage and not exc.value.retryable
        assert json.loads(state_file.read_text())["failed"]["stage"] == expected_stage
    assert seen == []
    after = json.loads(state_file.read_text())
    assert after["usage"] == before["usage"]
    assert after["stages"] == before["stages"]
    if defect == "output":
        assert (job / "output.mp4").read_bytes() == b"different nonempty video"
    elif defect == "captions":
        assert not (job / "captions.srt").exists()


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "captions.srt",
        "media.json",
        "script.json",
        "narration.json",
        "research.json",
        "verification.json",
        "description.txt",
        "missing_binding",
        "partial_binding",
        "extra_binding",
    ],
)
def test_cached_publish_rejects_changed_nonempty_sidecars(tmp_path, defect):
    ctx = SimpleNamespace(job_dir=tmp_path, sheet=object(), artifacts={})
    files = assemble._publish_files(ctx)
    for name in files:
        (tmp_path / name).write_text("fixture")
    (tmp_path / "script.json").write_text(json.dumps({"title": "T", "sentences": ["A"], "claims": [["c1"]]}))
    (tmp_path / "verification.json").write_text(
        json.dumps({"passed": True, "final": {"title": "T", "sentences": [{"text": "A", "claims": ["c1"]}]}})
    )
    binding = assemble._publish_sidecar_hashes(tmp_path, files)
    ctx.artifacts["final_qa"] = FinalQA(media={"artifact_sha256": assemble._qa_artifact_hashes(tmp_path)})
    if defect == "missing_binding":
        binding.clear()
    elif defect == "partial_binding":
        binding.pop("media.json")
    elif defect == "extra_binding":
        binding["unexpected.json"] = "abc"
    elif defect != "none":
        # Even a still-valid research/script JSON with unchanged approved claims must match the export.
        with (tmp_path / defect).open("a") as f:
            f.write(" ")
    ctx.artifacts["publish"] = Published(files=files, sidecar_sha256=binding)
    if defect == "none":
        _check_cached_publish(ctx, 1)
    else:
        with pytest.raises(GateFailed, match="sidecars differ") as exc:
            _check_cached_publish(ctx, 1)
        assert exc.value.stage == "publish" and not exc.value.retryable


@pytest.mark.parametrize("defect", ["none", "output", "timeline", "missing", "probe", "no_qa"])
def test_final_verification_binds_summary_to_reviewed_bytes(tmp_path, monkeypatch, defect):
    from video_studio import render, timeline

    ctx = SimpleNamespace(job_dir=tmp_path, artifacts={})
    for name in ("output.mp4", "timeline.json"):
        (tmp_path / name).write_text("reviewed")
    hashes = assemble._qa_artifact_hashes(tmp_path)
    if defect != "no_qa":
        ctx.artifacts["final_qa"] = FinalQA(media={"artifact_sha256": hashes})
    tl = SimpleNamespace(captions=lambda: [1, 2], visuals=lambda: [1])
    monkeypatch.setattr(timeline.Timeline, "model_validate_json", lambda _: tl)

    def probe(path, parsed):
        assert parsed is tl
        if defect == "output":
            path.write_text("replacement")
        elif defect == "timeline":
            (tmp_path / "timeline.json").write_text("replacement")
        elif defect == "missing":
            path.unlink()
        elif defect == "probe":
            raise render.RenderError("invalid export")
        return {"width": 1080}

    monkeypatch.setattr(render, "verify_output", probe)

    def forbid_buffering(path):
        pytest.fail(f"Final verification buffered {path.name}")

    monkeypatch.setattr(type(tmp_path), "read_bytes", forbid_buffering)
    if defect == "none":
        assert _verify_published_output(ctx, 1) == {
            "width": 1080,
            "sha256": hashes["output.mp4"],
            "captions": 2,
            "scenes": 1,
        }
    else:
        with pytest.raises(GateFailed) as exc:
            _verify_published_output(ctx, 1)
        assert exc.value.stage == "publish" and not exc.value.retryable


@pytest.mark.parametrize("name", ["output.mp4", "timeline.json"])
def test_final_verification_failure_is_persisted_by_runner(tmp_path, fast_render, monkeypatch, name):
    from video_studio import render

    def probe(path, tl):
        (path.parent / name).write_text("replacement")
        return {"width": tl.width}

    monkeypatch.setattr(render, "verify_output", probe)
    with pytest.raises(GateFailed, match="changed before final verification") as exc:
        _run(tmp_path, fx.scripted())
    assert exc.value.stage == "publish" and not exc.value.retryable
    job = tmp_path / "job"
    state = json.loads((job / "director" / "state.json").read_text())
    summary = json.loads((job / "director" / "summary.json").read_text())
    assert state["failed"]["stage"] == summary["failed"]["stage"] == "publish"
    assert not (job / "verify.json").exists()


def test_cancelled_completed_resume_does_not_report_success(tmp_path, fast_render):
    _, _, job = _run(tmp_path, fx.scripted())
    state_path = job / "director" / "state.json"
    before = json.loads(state_path.read_text())
    verified = (job / "verify.json").read_bytes()
    seen = []
    with pytest.raises(Cancelled, match="brief"):
        _run(tmp_path, [], is_cancelled=lambda: True, on_stage=seen.append)
    after = json.loads(state_path.read_text())
    assert seen == []
    assert after["stages"] == before["stages"]
    assert after["usage"] == before["usage"]
    assert after["failed"] is None
    assert (job / "verify.json").read_bytes() == verified


@pytest.mark.parametrize(("stage", "until"), [("publish", None), ("brief", "brief")])
def test_cancelled_during_last_stage_does_not_return_success(tmp_path, fast_render, stage, until):
    cancelled = False
    seen = []

    def on_stage(name):
        nonlocal cancelled
        seen.append(name)
        if name == stage:
            cancelled = True

    with pytest.raises(Cancelled, match=stage):
        _run(tmp_path, fx.scripted(), on_stage=on_stage, is_cancelled=lambda: cancelled, until=until)
    job = tmp_path / "job"
    state = json.loads((job / "director" / "state.json").read_text())
    assert seen[-1] == stage
    assert state["stages"][stage]["status"] == "passed"
    assert state["failed"] is None
    assert not (job / "verify.json").exists()


def test_cancelled_during_final_probe_does_not_report_success(tmp_path, fast_render, monkeypatch):
    from video_studio import render

    cancelled = False

    def probe(_path, tl):
        nonlocal cancelled
        cancelled = True
        return {"width": tl.width}

    monkeypatch.setattr(render, "verify_output", probe)
    with pytest.raises(Cancelled, match="publish"):
        _run(tmp_path, fx.scripted(), is_cancelled=lambda: cancelled)
    job = tmp_path / "job"
    state = json.loads((job / "director" / "state.json").read_text())
    assert state["stages"]["publish"]["status"] == "passed"
    assert state["failed"] is None
    assert not (job / "verify.json").exists()


@pytest.mark.parametrize("name", ["captions.srt", "media.json"])
def test_final_probe_cannot_change_bound_sidecars(tmp_path, fast_render, monkeypatch, name):
    from video_studio import render

    def probe(path, tl):
        (path.parent / name).write_text("replacement sidecar")
        return {"width": tl.width}

    monkeypatch.setattr(render, "verify_output", probe)
    with pytest.raises(CheckpointError, match="Saved publish exports differ") as exc:
        _run(tmp_path, fx.scripted())
    assert exc.value.stage == "publish" and not exc.value.retryable
    job = tmp_path / "job"
    state = json.loads((job / "director" / "state.json").read_text())
    assert state["failed"]["stage"] == "publish"
    assert not (job / "verify.json").exists()
