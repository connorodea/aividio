# ruff: noqa: F811 (imported pytest fixtures are requested by name)
"""Recorded-edit stage contracts and their input/approval boundaries."""

import pytest

from tests.test_studio_api import _speech, media_bytes, transcribed  # noqa: F401
from tests.upload_fixtures import needs_ffmpeg
from video_studio.agent import tools
from video_studio.edit_ops import Word
from video_studio.studio import editing_workflow as workflow


def _record(stage, previous=None, project="project-a", brief="Make a clear short"):
    record = {
        "stage": stage,
        "project_hash": project,
        "brief_hash": workflow.digest(brief),
        "previous_hash": previous,
        "artifact": {"summary": stage},
    }
    record["sha256"] = workflow.artifact_digest(record)
    return record


def test_approval_is_bound_to_the_exact_artifact_and_downstream_inputs():
    cut = _record("cut")
    beats = _record("beat_plan", cut["sha256"])
    look = _record("look", beats["sha256"])
    motion = _record("motion", look["sha256"])
    stages = {"cut": [cut], "beat_plan": [beats], "look": [look], "motion": [motion]}
    states = workflow.stage_states(stages, "project-a", "Make a clear short")
    assert [s["state"] for s in states[:4]] == ["complete", "complete", "needs_review", "stale"]

    look["approved_sha256"] = look["sha256"]
    assert workflow.stage_states(stages, "project-a", "Make a clear short")[3]["state"] == "needs_review"
    motion["approved_sha256"] = motion["sha256"]
    assert workflow.stage_states(stages, "project-a", "Make a clear short")[3]["state"] == "approved"

    replacement = _record("beat_plan", cut["sha256"])
    replacement["artifact"] = {"summary": "different beat plan"}
    replacement["sha256"] = workflow.artifact_digest(replacement)
    stages["beat_plan"].append(replacement)
    assert workflow.stage_states(stages, "project-a", "Make a clear short")[2]["state"] == "stale"
    assert workflow.stage_states(stages, "project-b", "Make a clear short")[0]["state"] == "stale"
    assert workflow.stage_states(stages, "project-a", "A different brief")[0]["state"] == "stale"


def test_saved_artifact_tampering_fails_closed():
    cut = _record("cut")
    cut["artifact"]["summary"] = "changed after recording"
    with pytest.raises(ValueError, match="changed"):
        workflow.stage_states({"cut": [cut]}, "project-a", "Make a clear short")


def test_beat_words_follow_playback_and_numbers_must_be_sourced():
    # Source ids can be reordered. Output times are in playback order.
    words = [(2, Word("three", 0, 500)), (0, Word("20%", 500, 1000)), (1, Word("growth", 1000, 1500))]
    beat = workflow.EditingBeat(
        start_ms=0, end_ms=1500, word_ids=[2, 0, 1], intent="Show growth", on_screen="20%", graphic_reason="Explain it"
    )
    workflow.validate_beats([beat], words, 1500)
    with pytest.raises(ValueError, match="numbers on screen"):
        workflow.validate_beats([beat.model_copy(update={"on_screen": "200%"})], words, 1500)
    with pytest.raises(ValueError, match="playback order"):
        workflow.validate_beats([beat.model_copy(update={"word_ids": [0, 2]})], words, 1500)
    with pytest.raises(ValueError, match="current cut"):
        workflow.validate_beats([beat.model_copy(update={"word_ids": [9]})], words, 1500)
    with pytest.raises(ValueError, match="inside"):
        workflow.validate_beats([beat.model_copy(update={"end_ms": 1600})], words, 1500)


def test_review_tool_always_needs_a_fresh_answer():
    name = "request_editing_review"
    assert tools.needs_user_present(name)
    assert tools.needs_answer(name, {name: "auto"}, [name])
    assert tools.needs_answer(name, {name: "check_first"}, [name])
    assert name not in tools.grantable()  # this decision is per artifact, never a standing grant


@pytest.mark.db
def test_voice_gateway_cannot_self_approve_a_stage(client, make_tenant):
    _, headers = make_tenant("voice-editing-review")
    agent_tools = {item["name"]: item for item in client.get("/v1/agent/tools", headers=headers).json()}
    assert agent_tools["request_editing_review"]["always_ask"] is True
    assert agent_tools["request_editing_review"]["needs_grant"] is False
    status = client.get("/v1/fish-agent/status", headers=headers)
    assert "request_editing_review" not in {action["name"] for action in status.json()["actions"]}
    response = client.post(
        "/v1/fish-agent/action",
        json={"action": "request_editing_review", "arguments": {}, "confirm": True},
        headers=headers,
    )
    assert response.status_code == 409
    assert "artifact-specific user review" in response.json()["detail"]


def test_worker_retry_refuses_a_superseded_artifact(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from fastapi import HTTPException

    from video_studio import studio_workflow_api as api

    project_id, tenant_id = uuid4(), uuid4()
    body = workflow.CutStage(stage="cut", expected_revision=1, render_job_id=uuid4())
    old = {"idempotency_key": "job:old", "request_hash": workflow.digest(body.model_dump(mode="json"))}
    row = SimpleNamespace(stages={"cut": [old, {"idempotency_key": "job:new"}]}, revision=3)
    monkeypatch.setattr(api, "owned_project", lambda *args, **kwargs: object())
    monkeypatch.setattr(api, "_workflow", lambda *args, **kwargs: row)
    with pytest.raises(HTTPException, match="superseded") as error:
        api.record_stage(project_id, body, tenant_id, object(), "job:old")
    assert error.value.status_code == 409


def test_requested_render_effects_require_matching_receipts():
    from fastapi import HTTPException

    from video_studio.studio_workflow_api import _validate_render_effects

    requested = {
        "broll": [{"asset_name": "red.mp4", "start_ms": 500, "end_ms": 1500, "layout": "full"}],
        "soundtrack": {
            "music_id": "bed",
            "music_gain_db": -22,
            "duck": True,
            "cues": [{"asset_id": "hit", "start_ms": 500, "gain_db": -12}],
        },
    }
    actual = {
        "broll": [
            {
                "name": "red.mp4",
                "start_ms": 500,
                "end_ms": 1500,
                "layout": "full",
                "sha256": "a" * 64,
                "metadata_binding": "asset-sha256",
                "metadata_sha256": "d" * 64,
            }
        ],
        "audio_effects": {
            "music": {"asset_id": "bed", "gain_db": -22, "duck": True},
            "cues": [{"asset_id": "hit", "start_ms": 500, "gain_db": -12}],
            "assets": {"bed": {"sha256": "b" * 64}, "hit": {"sha256": "c" * 64}},
        },
    }
    _validate_render_effects(requested, actual)
    with pytest.raises(HTTPException, match="effects"):
        _validate_render_effects(requested, {})
    with pytest.raises(HTTPException, match="effects"):
        _validate_render_effects(requested, {**actual, "broll": []})
    with pytest.raises(HTTPException, match="effects"):
        _validate_render_effects(requested, {**actual, "audio_effects": None})
    with pytest.raises(HTTPException, match="effects"):
        _validate_render_effects(requested, {**actual, "broll": [{**actual["broll"][0], "metadata_binding": "old"}]})


def test_asset_delete_waits_for_library_snapshot(tmp_path):
    import threading

    from video_studio.asset_library import library_lock, remove_clip

    directory = tmp_path / "assets"
    directory.mkdir()
    (directory / "clip.mp4").write_bytes(b"test")
    started, finished = threading.Event(), threading.Event()

    def remove():
        started.set()
        remove_clip(directory, "clip.mp4")
        finished.set()

    with library_lock(directory):
        worker = threading.Thread(target=remove)
        worker.start()
        assert started.wait(2) and not finished.wait(0.1)
    worker.join(2)
    assert finished.is_set() and not (directory / "clip.mp4").exists()


@needs_ffmpeg
def test_broll_snapshots_metadata_and_rejects_shared_sidecars(tmp_path, media_bytes):
    import json
    import shutil
    import uuid

    from video_studio import asset_library
    from video_studio.config import get_settings
    from video_studio.render import RenderError
    from video_studio.studio.visuals import BrollPlacement, prepare, verify_snapshot

    settings = get_settings().model_copy(update={"data_dir": tmp_path})
    tenant = uuid.uuid4()
    directory = asset_library.library_dir(tmp_path, tenant)
    asset_library.add_clip(directory, "clip.mp4", media_bytes, license="license-a")
    placement = BrollPlacement(asset_name="clip.mp4", start_ms=0, end_ms=1000)
    slots, records = prepare(settings, tenant, [placement], 4000, tmp_path / "snapshot")
    asset_library.remove_clip(directory, "clip.mp4")
    asset_library.add_clip(directory, "clip.mp4", media_bytes, license="license-b")
    verify_snapshot(slots, records)
    assert records[0]["license"] == "license-a" and asset_library.list_clips(directory)[0].license == "license-b"
    assert records[0]["metadata_binding"] == "asset-sha256"
    with pytest.raises(asset_library.AssetExists):
        asset_library.add_clip(directory, "clip.mov", media_bytes, license="other-license")
    # Older libraries could contain two files sharing one sidecar.
    shutil.copyfile(directory / "clip.mp4", directory / "clip.mov")
    sidecar = directory / "clip.json"
    old_metadata = json.loads(sidecar.read_text())
    sidecar.write_text(json.dumps({**old_metadata, "asset_name": "clip.mov", "license": "other-license"}))
    with pytest.raises(RenderError, match="ambiguous"):
        prepare(settings, tenant, [placement], 4000, tmp_path / "ambiguous")
    # Simulate a delete interrupted after removing the video but before its shared sidecar.
    (directory / "clip.mov").unlink()
    with pytest.raises(RenderError, match="invalid"):
        prepare(settings, tenant, [placement], 4000, tmp_path / "interrupted-delete")

    legacy_tenant = uuid.uuid4()
    legacy_dir = asset_library.library_dir(tmp_path, legacy_tenant)
    asset_library.add_clip(legacy_dir, "clip.mp4", media_bytes, license="legacy-claim", author="old-author")
    sidecar = legacy_dir / "clip.json"
    metadata = json.loads(sidecar.read_text())
    metadata.pop("asset_name")
    metadata.pop("asset_sha256")
    sidecar.write_text(json.dumps(metadata))
    _, legacy = prepare(settings, legacy_tenant, [placement], 4000, tmp_path / "legacy")
    assert legacy[0]["metadata_binding"] == "legacy-unverified"
    assert legacy[0]["license"] is None and legacy[0]["author"] is None


@needs_ffmpeg
def test_soundtrack_rejects_missing_pack_assets(effects_pack, monkeypatch, tmp_path):
    import json

    from video_studio.config import get_settings
    from video_studio.render import RenderError
    from video_studio.studio.soundtrack import Soundtrack, mix

    pack, manifest = effects_pack
    monkeypatch.setenv("VS_EFFECTS_DIR", str(pack))
    get_settings.cache_clear()
    with pytest.raises(RenderError, match="unavailable"):
        mix(tmp_path / "output.mp4", get_settings(), Soundtrack(music_id="music-missing"), 1000, 640, 360, 30)
    asset = next(item for item in manifest["assets"] if item["kind"] == "music")
    bad_pack = tmp_path / "bad-pack"
    bad_file = bad_pack / asset["path"]
    bad_file.parent.mkdir(parents=True)
    bad_file.write_bytes(b"changed")
    (bad_pack / "effects-manifest.json").write_text(json.dumps({**manifest, "assets": [asset]}))
    monkeypatch.setenv("VS_EFFECTS_DIR", str(bad_pack))
    get_settings.cache_clear()
    with pytest.raises(RenderError, match="changed"):
        mix(tmp_path / "output.mp4", get_settings(), Soundtrack(music_id=asset["id"]), 1000, 640, 360, 30)


@pytest.mark.db
def test_cleanup_review_locks_and_refreshes_the_child(database, make_tenant):
    import uuid

    from fastapi import HTTPException
    from sqlalchemy import text, update
    from sqlalchemy.exc import DBAPIError

    from video_studio import studio_workflow_api as api
    from video_studio.db import Job, JobStatus, StudioProject, session_scope

    tenant, _ = make_tenant("cleanup-lock")
    tenant_id = uuid.UUID(tenant)
    with session_scope() as db:
        parent = StudioProject(tenant_id=tenant_id, name="original", duration_ms=1000, transcript={"words": []})
        db.add(parent)
        db.flush()
        cleanup = Job(tenant_id=tenant_id, topic="cleanup", kind="studio_cleanup", status=JobStatus.SUCCEEDED)
        db.add(cleanup)
        db.flush()
        child = StudioProject(
            tenant_id=tenant_id,
            name="cleaned",
            source_job_id=cleanup.id,
            duration_ms=1000,
            transcript=parent.transcript,
        )
        db.add(child)
        db.flush()
        parent_id, child_id, cleanup_id = parent.id, child.id, cleanup.id
        cleanup.options = {"project_id": str(parent_id)}
        cleanup.result = {
            "project_id": str(child_id),
            "parent_project_id": str(parent_id),
            "file": "output.mp4",
            "sha256": "a" * 64,
        }
        evidence = {
            "project_id": str(child_id),
            "project_hash": workflow.project_fingerprint(child),
            "cleanup_job_id": str(cleanup_id),
            "cleanup_sha256": "a" * 64,
        }

    with session_scope() as locked:
        parent = locked.get(StudioProject, parent_id)
        api._media_project(locked, tenant_id, parent, evidence, lock=True)
        for model, row_id, change in (
            (StudioProject, child_id, {"name": "changed"}),
            (Job, cleanup_id, {"detail": "changed"}),
        ):
            with session_scope() as concurrent:
                concurrent.execute(text("SET LOCAL lock_timeout = '100ms'"))
                with pytest.raises(DBAPIError) as error:
                    concurrent.execute(update(model).where(model.id == row_id).values(**change))
                assert error.value.orig.sqlstate == "55P03"
                concurrent.rollback()

    # A prior cached read must not hide a child edit committed by another session.
    with session_scope() as reader:
        parent = reader.get(StudioProject, parent_id)
        assert reader.get(StudioProject, child_id).edl is None
        with session_scope() as writer:
            writer.execute(update(StudioProject).where(StudioProject.id == child_id).values(edl={"changed": True}))
        with pytest.raises(HTTPException, match="changed"):
            api._media_project(reader, tenant_id, parent, evidence)


@pytest.mark.db
@needs_ffmpeg
def test_six_stages_use_actual_render_and_invalidate_old_approvals(
    client, make_tenant, media_bytes, monkeypatch, effects_pack, tmp_path
):
    import subprocess
    import uuid
    from io import BytesIO

    from PIL import Image

    from video_studio.config import get_settings

    pack, manifest = effects_pack
    monkeypatch.setenv("VS_EFFECTS_DIR", str(pack))
    get_settings.cache_clear()
    music_asset = next(item for item in manifest["assets"] if item["kind"] == "music")
    sound_asset = next(item for item in manifest["assets"] if item["kind"] == "sfx" and "click" in item["id"])

    def finish_without_profile(ctx, source, summary, name):
        assert not ctx.options.get("editing_look_sha256"), "profile-bound output must not be replaced"
        return {"finisher": "ffmpeg", "finisher_reason": "test"}

    monkeypatch.setattr("video_studio.studio.jobs._finish", finish_without_profile)
    tenant_id, headers = make_tenant("editing-workflow")
    other_id, other = make_tenant("other-editing-workflow")
    clip = tmp_path / "red.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x180:r=30:d=4",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        check=True,
    )
    asset = client.post(
        "/v1/assets",
        params={"filename": "red.mp4", "license": "test-license", "author": "test-author"},
        content=clip.read_bytes(),
        headers=headers,
    )
    assert asset.status_code == 201, asset.text
    assert client.get("/v1/assets", headers=other).json() == []
    from video_studio.render import RenderError
    from video_studio.studio.visuals import BrollPlacement, prepare

    placement = {"asset_name": "red.mp4", "start_ms": 500, "end_ms": 1500, "layout": "full"}
    with pytest.raises(RenderError, match="missing"):
        prepare(get_settings(), uuid.UUID(other_id), [BrollPlacement(**placement)], 3000, tmp_path / "other-snapshot")
    project = transcribed(client, headers, media_bytes)
    project_url = f"/v1/studio/projects/{project['id']}"
    base = f"{project_url}/editing-workflow"

    def save_stage(payload, *, extra_headers=None):
        response = client.post(f"{base}/stages", json=payload, headers={**headers, **(extra_headers or {})})
        assert response.status_code == 202, response.text
        stage_job = client.get(f"/v1/jobs/{response.json()['id']}", headers=headers).json()
        assert stage_job["status"] == "succeeded", stage_job.get("error")
        return response, client.get(base, headers=headers).json()

    started = client.put(base, json={"brief": "Make a clean vertical review video"}, headers=headers)
    assert started.status_code == 200, started.text
    assert started.json()["revision"] == 1
    catalog = client.get("/v1/studio/audio-effects?kind=music", headers=headers).json()
    assert any(item["id"] == music_asset["id"] and item["file_present"] for item in catalog)
    assert all("path" not in item for item in catalog)
    assert client.get(base, headers=other).status_code == 404
    assert (
        client.post(
            f"{base}/stages",
            json={"stage": "qa", "expected_revision": 1, "render_job_id": "00000000-0000-0000-0000-000000000000"},
            headers=headers,
        ).status_code
        == 409
    )

    edited = client.post(f"{project_url}/edits", json={"ops": [{"op": "remove_fillers"}]}, headers=headers)
    assert edited.status_code == 200, edited.text
    rendered = client.post(f"{project_url}/render", json={"aspect": "9:16", "caption_style": "pop"}, headers=headers)
    assert rendered.status_code == 202, rendered.text
    job_id = rendered.json()["id"]
    job = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert job["status"] == "succeeded", job["error"]

    cut = {"stage": "cut", "expected_revision": 1, "render_job_id": job_id, "notes": "removed fillers"}
    first, first_view = save_stage(cut, extra_headers={"Idempotency-Key": "same-cut"})
    assert first_view["stages"][0]["state"] == "complete"
    retry = client.post(f"{base}/stages", json=cut, headers={**headers, "Idempotency-Key": "same-cut"})
    assert retry.status_code == 202 and retry.json()["id"] == first.json()["id"]
    changed = client.post(
        f"{base}/stages", json={**cut, "notes": "different"}, headers={**headers, "Idempotency-Key": "same-cut"}
    )
    assert changed.status_code == 409

    words = client.get(f"{project_url}/transcript?edited=true", headers=headers).json()["words"]
    beat = {
        "stage": "beat_plan",
        "expected_revision": first_view["revision"],
        "beats": [
            {
                "start_ms": 0,
                "end_ms": edited.json()["project"]["edited_duration_ms"],
                "word_ids": [word["index"] for word in words],
                "intent": "Present the point",
                "on_screen": "Hello",
                "graphic_reason": "Show the opening",
            }
        ],
    }
    _, beats = save_stage(beat)
    look = {
        "stage": "look",
        "expected_revision": beats["revision"],
        "caption_style": "pop",
        "caption_profile": {"text_color": "#FFF0DD", "accent_color": "#26D1AA", "font_size": 88, "y_ratio": 0.65},
        "style": {
            "look": "clean documentary",
            "palette": "white and yellow",
            "lighting": "natural",
            "lens": "normal",
            "avoid": [],
        },
        "title_sample": "A clear title",
        "number_sample": "Example 3",
        "list_sample": "One two three",
    }
    _, view = save_stage(look)
    look_stage = view["stages"][2]
    assert look_stage["state"] == "needs_review" and len(look_stage["previews"]) == 3
    look_hash = look_stage["record"]["sha256"]
    spec = look_stage["record"]["artifact"]["evidence"]["caption_style_spec"]
    assert spec["accent_color"] == "#26D1AA" and spec["caption_style"]["font_size"] == 88
    assert (
        client.post(f"{project_url}/render", json={"editing_look_sha256": look_hash}, headers=headers).status_code
        == 409
    )
    for preview in look_stage["previews"]:
        image = client.get(preview["url"], headers=headers)
        assert image.status_code == 200 and image.headers["content-type"] == "image/png"
        with Image.open(BytesIO(image.content)) as actual:
            actual.verify()
        assert client.get(preview["url"], headers=other).status_code == 404

    motion = {"stage": "motion", "expected_revision": view["revision"], "sample_job_id": job_id}
    assert client.post(f"{base}/stages", json=motion, headers=headers).status_code == 409
    wrong = {"expected_revision": view["revision"], "artifact_sha256": "0" * 64}
    assert client.post(f"{base}/stages/look/approve", json=wrong, headers=headers).status_code == 409
    approved = client.post(
        f"{base}/stages/look/approve",
        json={**wrong, "artifact_sha256": look_stage["record"]["sha256"]},
        headers=headers,
    )
    assert approved.status_code == 200, approved.text
    sample_request = {"aspect": "9:16", "editing_look_sha256": look_hash}
    sample_headers = {**headers, "Idempotency-Key": "approved-motion-render"}
    sample = client.post(f"{project_url}/render", json=sample_request, headers=sample_headers)
    assert sample.status_code == 202, sample.text
    sample_job = client.get(f"/v1/jobs/{sample.json()['id']}", headers=headers).json()
    assert sample_job["status"] == "succeeded", sample_job.get("error")
    assert sample_job["result"]["editing_look_sha256"] == look_hash
    assert sample_job["result"]["caption_style_spec_sha256"] == workflow.digest(spec)
    assert sample_job["result"]["finisher"] == "ffmpeg"
    motion["expected_revision"] = approved.json()["revision"]
    motion["sample_job_id"] = sample_job["id"]
    _, moved = save_stage(motion)
    review_motion = {
        "expected_revision": moved["revision"],
        "artifact_sha256": moved["stages"][3]["record"]["sha256"],
    }
    accepted = client.post(f"{base}/stages/motion/approve", json=review_motion, headers=headers)
    assert accepted.status_code == 200, accepted.text

    # Cleanup derives a new project. The final render must prove it used those exact bytes.
    cleanup = client.post(f"{project_url}/cleanup", json={}, headers=headers)
    assert cleanup.status_code == 202, cleanup.text
    cleaned = client.get(f"/v1/jobs/{cleanup.json()['id']}", headers=headers).json()
    assert cleaned["status"] == "succeeded", cleaned.get("error")
    child_url = f"/v1/studio/projects/{cleaned['result']['project_id']}"
    outside = {**placement, "start_ms": 10000, "end_ms": 11000}
    assert (
        client.post(
            f"{child_url}/render",
            json={"editing_look_sha256": look_hash, "editing_workflow_project_id": project["id"], "broll": [outside]},
            headers=headers,
        ).status_code
        == 409
    )
    final_render = client.post(
        f"{child_url}/render",
        json={
            "aspect": "9:16",
            "editing_look_sha256": look_hash,
            "editing_workflow_project_id": project["id"],
            "broll": [placement],
            "soundtrack": {
                "music_id": music_asset["id"],
                "music_gain_db": -10,
                "duck": False,
                "cues": [{"asset_id": sound_asset["id"], "start_ms": 500, "gain_db": -6}],
            },
        },
        headers=headers,
    )
    assert final_render.status_code == 202, final_render.text
    final_job_id = final_render.json()["id"]
    final_job = client.get(f"/v1/jobs/{final_job_id}", headers=headers).json()
    assert final_job["status"] == "succeeded", final_job.get("error")
    assert final_job["result"]["cleanup_source_sha256"] == cleaned["result"]["sha256"]
    assert final_job["result"]["broll"][0]["name"] == "red.mp4"
    assert final_job["result"]["broll"][0]["license"] == "test-license"
    soundtrack = final_job["result"]["audio_effects"]
    assert soundtrack["music"]["asset_id"] == music_asset["id"]
    assert soundtrack["cues"][0]["asset_id"] == sound_asset["id"]
    assert soundtrack["assets"][music_asset["id"]]["sha256"] == music_asset["sha256"]
    # The synthetic bed is 220 Hz and the source is 330 Hz. Check the added sound in the encoded output.
    import numpy as np

    from video_studio.storage import job_dir

    video = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), uuid.UUID(final_job_id)) / "output.mp4"
    assert final_job["result"]["size_bytes"] == video.stat().st_size
    frame = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            "1",
            "-i",
            str(video),
            "-frames:v",
            "1",
            "-vf",
            "scale=64:64",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
    )
    mean_rgb = np.frombuffer(frame, dtype=np.uint8).reshape(64, 64, 3).mean(axis=(0, 1))
    assert mean_rgb[0] > 180 and mean_rgb[1] < 50 and mean_rgb[2] < 50
    pcm = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            "1",
            "-t",
            "1",
            "-i",
            str(video),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "s16le",
            "pipe:1",
        ]
    )
    samples = np.frombuffer(pcm, dtype="<i2").astype(float)
    spectrum = abs(np.fft.rfft(samples * np.hanning(len(samples))))
    frequencies = np.fft.rfftfreq(len(samples), 1 / 8000)
    tone = spectrum[np.argmin(abs(frequencies - 220))]
    neighbor = spectrum[np.argmin(abs(frequencies - 200))]
    assert tone > neighbor * 4
    cue_pcm = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            "0.55",
            "-t",
            "0.2",
            "-i",
            str(video),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "s16le",
            "pipe:1",
        ]
    )
    cue_samples = np.frombuffer(cue_pcm, dtype="<i2").astype(float)
    cue_spectrum = abs(np.fft.rfft(cue_samples * np.hanning(len(cue_samples))))
    cue_frequencies = np.fft.rfftfreq(len(cue_samples), 1 / 8000)
    assert (
        cue_spectrum[np.argmin(abs(cue_frequencies - 1200))] > 4 * cue_spectrum[np.argmin(abs(cue_frequencies - 1180))]
    )
    _, media = save_stage(
        {
            "stage": "media_sound",
            "render_job_id": final_job_id,
            "cleanup_job_id": cleaned["id"],
            "expected_revision": accepted.json()["revision"],
        }
    )
    assert "cleaned_audio_source_verified" in media["stages"][4]["record"]["artifact"]["checks"]
    assert "music_and_sound_effects_mixed" in media["stages"][4]["record"]["artifact"]["checks"]
    assert "tenant_broll_composited_and_hashed" in media["stages"][4]["record"]["artifact"]["checks"]
    _, q = save_stage({"stage": "qa", "render_job_id": final_job_id, "expected_revision": media["revision"]})
    qa_stage = q["stages"][5]
    assert qa_stage["state"] == "needs_review" and len(qa_stage["previews"]) == 3
    assert qa_stage["record"]["artifact"]["evidence"]["sha256"] == final_job["result"]["sha256"]
    assert "audio_listening" in qa_stage["record"]["artifact"]["unverified"]
    assert q["publication_authorized"] is False
    qa_approval = {"expected_revision": q["revision"], "artifact_sha256": qa_stage["record"]["sha256"]}
    assert client.post(f"{base}/stages/qa/approve", json=qa_approval, headers=headers).status_code == 422

    # A later edit of the cleanup child invalidates the media and QA records.
    assert client.post(f"{child_url}/edits", json={"ops": [{"op": "reset"}]}, headers=headers).status_code == 200
    changed_child = client.get(base, headers=headers).json()
    assert changed_child["stages"][4]["state"] == "stale" and changed_child["stages"][5]["state"] == "stale"
    assert client.post(f"{base}/stages/qa/approve", json=qa_approval, headers=headers).status_code == 409

    # Editing the project outside the workflow invalidates all old artifacts and approvals.
    assert client.post(f"{project_url}/edits", json={"ops": [{"op": "reset"}]}, headers=headers).status_code == 200
    stale = client.get(base, headers=headers).json()
    assert stale["stages"][0]["state"] == "stale" and stale["stages"][2]["state"] == "stale"
    assert client.post(f"{base}/stages/qa/approve", json=qa_approval, headers=headers).status_code == 409
    # A retry returns its historical job even after its look is stale; a changed request cannot reuse the key.
    replay = client.post(f"{project_url}/render", json=sample_request, headers=sample_headers)
    assert replay.status_code == 202 and replay.json()["id"] == sample_job["id"]
    changed_request = client.post(
        f"{project_url}/render", json={**sample_request, "aspect": "source"}, headers=sample_headers
    )
    assert changed_request.status_code == 409
    assert client.post(f"{project_url}/render", json=sample_request, headers=headers).status_code == 409
    assert client.delete(project_url, headers=headers).status_code == 200
    assert client.get(look_stage["previews"][0]["url"], headers=headers).status_code == 404
