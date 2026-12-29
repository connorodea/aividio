"""Tests for paid pipeline stage checkpoints and resumable artifact uploads."""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import uuid
import wave
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.config import Config
from moto import mock_aws
from PIL import Image, ImageDraw

from video_studio import render as render_mod
from video_studio.objectstore import ObjectStore, S3ObjectStore, object_key
from video_studio.pipeline_checkpoints import (
    PIPELINE_STAGES,
    CheckpointError,
    CheckpointNotFoundError,
    PipelineCheckpointStore,
    StageOutput,
    compute_stage_digest,
    run_or_reuse_stage,
    upload_with_checkpoint_resume,
)
from video_studio.timeline import Asset, AudioClip, Caption, Provenance, Timeline, VisualClip

TEST_BUCKET = "filmfusion-checkpoint-test-bucket"
FAKE_AWS_CREDS = {"aws_access_key_id": "testing", "aws_secret_access_key": "testing"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_sine_wav(path: Path, *, duration_ms: int = 1000, sample_rate: int = 22050, freq_hz: float = 440.0) -> None:
    num_samples = int(sample_rate * (duration_ms / 1000.0))
    frames = bytearray()
    for i in range(num_samples):
        sample = int(12000 * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
        frames.extend(struct.pack("<h", sample))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(bytes(frames))


def _write_scene_png(path: Path, *, label: str, width: int = 1080, height: int = 1920) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), color=(24, 42, 78))
    draw = ImageDraw.Draw(img)
    draw.rectangle([80, 240, width - 80, height - 240], outline=(235, 190, 64), width=8)
    draw.text((140, 420), label, fill=(255, 255, 255))
    img.save(path, format="PNG")


class FaultInjectingObjectStore(ObjectStore):
    """Wraps a real S3ObjectStore to count calls and inject failures after N uploads."""

    def __init__(self, inner: S3ObjectStore, *, fail_on_put_call: int | None = None) -> None:
        self._inner = inner
        self._fail_on_put_call = fail_on_put_call
        self.put_calls: list[str] = []
        self.exists_calls: list[str] = []

    def put_file(self, key: str, path: Path, content_type: str) -> None:
        call_index = len(self.put_calls) + 1
        if self._fail_on_put_call is not None and call_index == self._fail_on_put_call:
            self.put_calls.append(f"FAILED:{key}")
            raise RuntimeError(f"simulated S3 put_file network drop on call #{call_index} ({key})")
        self._inner.put_file(key, path, content_type)
        self.put_calls.append(key)

    def presigned_get(self, key: str, ttl_s: int, filename: str) -> str:
        return self._inner.presigned_get(key, ttl_s, filename)

    def exists(self, key: str) -> bool:
        self.exists_calls.append(key)
        return self._inner.exists(key)

    def get_file(self, key: str, path: Path) -> None:
        self._inner.get_file(key, path)

    def delete_prefix(self, prefix: str) -> int:
        return self._inner.delete_prefix(prefix)


@pytest.fixture()
def s3_env():
    with mock_aws():
        client = boto3.client(
            "s3",
            region_name="us-east-1",
            config=Config(signature_version="s3v4"),
            **FAKE_AWS_CREDS,
        )
        store = S3ObjectStore(bucket=TEST_BUCKET, client=client)
        store.ensure_bucket()
        yield store, client


def _execute_full_paid_pipeline(
    *,
    checkpoint_store: PipelineCheckpointStore,
    object_store: ObjectStore,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    work_dir: Path,
    topic: str,
    script_angle: str,
    call_counts: dict[str, int],
) -> dict[str, Any]:
    """Drive all 7 pipeline stages using checkpoints + resumable upload."""
    work_dir.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    stage_results: dict[str, Any] = {}

    # 1. research ($0.08)
    r_digest = compute_stage_digest(tenant_id, job_id, "research", {"topic": topic})

    def _do_research(staging: Path) -> StageOutput:
        call_counts["research"] += 1
        payload = {"topic": topic, "facts": ["Checkpoints prevent duplicate spend."]}
        (staging / "research.json").write_text(json.dumps(payload, indent=2))
        return StageOutput(artifacts=("research.json",), metadata={"fact_count": 1})

    res_research = run_or_reuse_stage(
        checkpoint_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="research",
        input_digest=r_digest,
        work_dir=work_dir,
        provider_name="perplexity-sonar",
        provider_cost_usd=0.08,
        artifact_names=("research.json",),
        execute_fn=_do_research,
    )
    digests["research"] = res_research.output_digest
    stage_results["research"] = res_research

    # 2. script ($0.14)
    s_digest = compute_stage_digest(
        tenant_id,
        job_id,
        "script",
        {"angle": script_angle},
        upstream_digests={"research": digests["research"]},
    )

    def _do_script(staging: Path) -> StageOutput:
        call_counts["script"] += 1
        facts = json.loads((work_dir / "research.json").read_text())
        script_payload = {
            "narration_text": f"{facts['facts'][0]} Angle: {script_angle}",
            "caption_text": f"Checkpoint {script_angle}",
        }
        (staging / "script.json").write_text(json.dumps(script_payload, indent=2))
        return StageOutput(artifacts=("script.json",), metadata={"angle": script_angle})

    res_script = run_or_reuse_stage(
        checkpoint_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="script",
        input_digest=s_digest,
        work_dir=work_dir,
        provider_name="llm-scriptwriter",
        provider_cost_usd=0.14,
        artifact_names=("script.json",),
        execute_fn=_do_script,
    )
    digests["script"] = res_script.output_digest
    stage_results["script"] = res_script

    # 3. narration ($0.35)
    n_digest = compute_stage_digest(
        tenant_id,
        job_id,
        "narration",
        {"voice": "studio-narrator-v1"},
        upstream_digests={"script": digests["script"]},
    )

    def _do_narration(staging: Path) -> StageOutput:
        call_counts["narration"] += 1
        _write_sine_wav(staging / "assets" / "narration.wav", duration_ms=1000, freq_hz=440.0)
        return StageOutput(artifacts=("assets/narration.wav",), metadata={"duration_ms": 1000})

    res_narration = run_or_reuse_stage(
        checkpoint_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="narration",
        input_digest=n_digest,
        work_dir=work_dir,
        provider_name="elevenlabs-tts",
        provider_cost_usd=0.35,
        artifact_names=("assets/narration.wav",),
        execute_fn=_do_narration,
    )
    digests["narration"] = res_narration.output_digest
    stage_results["narration"] = res_narration

    # 4. visuals ($0.42)
    v_digest = compute_stage_digest(
        tenant_id,
        job_id,
        "visuals",
        {"style": "clean-card"},
        upstream_digests={"script": digests["script"]},
    )

    def _do_visuals(staging: Path) -> StageOutput:
        call_counts["visuals"] += 1
        _write_scene_png(staging / "assets" / "scene_00.png", label=f"Scene: {script_angle}")
        return StageOutput(artifacts=("assets/scene_00.png",), metadata={"scene_count": 1})

    res_visuals = run_or_reuse_stage(
        checkpoint_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="visuals",
        input_digest=v_digest,
        work_dir=work_dir,
        provider_name="flux-image-gen",
        provider_cost_usd=0.42,
        artifact_names=("assets/scene_00.png",),
        execute_fn=_do_visuals,
    )
    digests["visuals"] = res_visuals.output_digest
    stage_results["visuals"] = res_visuals

    # 5. alignment ($0.06)
    a_digest = compute_stage_digest(
        tenant_id,
        job_id,
        "alignment",
        {"fps": 30},
        upstream_digests={"narration": digests["narration"], "visuals": digests["visuals"]},
    )

    def _do_alignment(staging: Path) -> StageOutput:
        call_counts["alignment"] += 1
        script_data = json.loads((work_dir / "script.json").read_text())
        img_sha = _sha256_file(work_dir / "assets" / "scene_00.png")
        wav_sha = _sha256_file(work_dir / "assets" / "narration.wav")
        tl = Timeline(
            width=1080,
            height=1920,
            fps=30,
            duration_ms=1000,
            assets=[
                Asset(
                    id="scene_00",
                    kind="image",
                    path="assets/scene_00.png",
                    sha256=img_sha,
                    provenance=Provenance(source="generated", license="owned"),
                ),
                Asset(
                    id="narration_00",
                    kind="audio",
                    path="assets/narration.wav",
                    sha256=wav_sha,
                    provenance=Provenance(source="tts", license="owned", engine="test", voice="v1", speed=1.0),
                ),
            ],
            items=[
                VisualClip(asset_id="scene_00", start_ms=0, duration_ms=1000, motion="none"),
                AudioClip(asset_id="narration_00", start_ms=0, duration_ms=1000, gain_db=0.0),
                Caption(text=script_data["caption_text"][:80], start_ms=100, duration_ms=800),
            ],
        )
        (staging / "timeline.json").write_text(tl.model_dump_json(indent=2))
        srt_text = f"1\n00:00:00,100 --> 00:00:00,900\n{script_data['caption_text']}\n"
        (staging / "captions.srt").write_text(srt_text)
        return StageOutput(artifacts=("timeline.json", "captions.srt"), metadata={"duration_ms": 1000})

    res_alignment = run_or_reuse_stage(
        checkpoint_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="alignment",
        input_digest=a_digest,
        work_dir=work_dir,
        provider_name="whisper-aligner",
        provider_cost_usd=0.06,
        artifact_names=("timeline.json", "captions.srt"),
        execute_fn=_do_alignment,
    )
    digests["alignment"] = res_alignment.output_digest
    stage_results["alignment"] = res_alignment

    # 6. render ($0.15 compute cost) -> real 1080x1920@30fps H.264+AAC MP4
    ren_digest = compute_stage_digest(
        tenant_id,
        job_id,
        "render",
        {"codec": "h264", "crf": 20},
        upstream_digests={"alignment": digests["alignment"]},
    )

    def _do_render(staging: Path) -> StageOutput:
        call_counts["render"] += 1
        tl = Timeline.model_validate_json((work_dir / "timeline.json").read_text())
        out_mp4 = staging / "output.mp4"
        render_mod.render(
            tl,
            asset_root=work_dir,
            work_dir=staging / "_ffmpeg_scratch",
            out_path=out_mp4,
            timeout_s=120,
        )
        verified = render_mod.verify_output(out_mp4, tl)
        return StageOutput(artifacts=("output.mp4",), metadata=verified)

    res_render = run_or_reuse_stage(
        checkpoint_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="render",
        input_digest=ren_digest,
        work_dir=work_dir,
        provider_name="ffmpeg-renderer",
        provider_cost_usd=0.15,
        artifact_names=("output.mp4",),
        execute_fn=_do_render,
    )
    digests["render"] = res_render.output_digest
    stage_results["render"] = res_render

    # 7. upload (resumable per-key S3 upload)
    upload_res = upload_with_checkpoint_resume(
        checkpoint_store,
        object_store,
        tenant_id=tenant_id,
        job_id=job_id,
        job_output_dir=work_dir,
    )
    return {"stages": stage_results, "upload": upload_res}


def test_stage_taxonomy_and_canonical_digest_determinism():
    assert PIPELINE_STAGES == (
        "research",
        "script",
        "narration",
        "visuals",
        "alignment",
        "render",
        "upload",
    )
    t_id = uuid.uuid4()
    j_id = uuid.uuid4()

    d1 = compute_stage_digest(
        str(t_id),
        str(j_id),
        "script",
        {"b": [1, 2], "a": "hello"},
        upstream_digests={"research": "1" * 64, "visuals": "2" * 64},
    )
    d2 = compute_stage_digest(
        t_id,
        j_id,
        "script",
        {"a": "hello", "b": [1, 2]},
        upstream_digests={"visuals": "2" * 64, "research": "1" * 64},
    )
    assert d1 == d2
    assert len(d1) == 64

    # Any upstream digest or input change produces a distinct digest
    d3 = compute_stage_digest(
        t_id,
        j_id,
        "script",
        {"a": "hello", "b": [1, 2]},
        upstream_digests={"research": "9" * 64, "visuals": "2" * 64},
    )
    assert d3 != d1

    with pytest.raises(CheckpointError) as exc_stage:
        compute_stage_digest(t_id, j_id, "unknown_stage", {})
    assert exc_stage.value.status_code == 422

    with pytest.raises(CheckpointError) as exc_nan:
        compute_stage_digest(t_id, j_id, "research", {"bad": float("nan")})
    assert exc_nan.value.status_code == 422


def test_end_to_end_upload_failure_resumes_without_rerunning_paid_stages(s3_env, tmp_path):
    s3_store, s3_client = s3_env
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()

    counts = dict.fromkeys(("research", "script", "narration", "visuals", "alignment", "render"), 0)
    work_attempt_1 = tmp_path / "work_attempt_1"

    # Attempt 1: fail on the 2nd S3 put_file call (right after output.mp4 succeeds!)
    flaky_s3 = FaultInjectingObjectStore(s3_store, fail_on_put_call=2)
    with pytest.raises(RuntimeError, match="simulated S3 put_file network drop on call #2"):
        _execute_full_paid_pipeline(
            checkpoint_store=ckpt_store,
            object_store=flaky_s3,
            tenant_id=tenant_id,
            job_id=job_id,
            work_dir=work_attempt_1,
            topic="mitochondria",
            script_angle="concise",
            call_counts=counts,
        )

    assert counts == {
        "research": 1,
        "script": 1,
        "narration": 1,
        "visuals": 1,
        "alignment": 1,
        "render": 1,
    }
    mp4_key = object_key(tenant_id, job_id, "output.mp4")
    srt_key = object_key(tenant_id, job_id, "captions.srt")
    tl_key = object_key(tenant_id, job_id, "timeline.json")
    rs_key = object_key(tenant_id, job_id, "research.json")
    assert s3_store.exists(mp4_key)
    assert not s3_store.exists(srt_key)

    mp4_inode_attempt_1 = (work_attempt_1 / "output.mp4").stat().st_ino

    # Attempt 2: retry into a clean worker directory against healthy S3
    healthy_s3 = FaultInjectingObjectStore(s3_store, fail_on_put_call=None)
    work_attempt_2 = tmp_path / "work_attempt_2"
    retry_out = _execute_full_paid_pipeline(
        checkpoint_store=ckpt_store,
        object_store=healthy_s3,
        tenant_id=tenant_id,
        job_id=job_id,
        work_dir=work_attempt_2,
        topic="mitochondria",
        script_angle="concise",
        call_counts=counts,
    )

    # Zero paid stages re-executed!
    assert counts == {
        "research": 1,
        "script": 1,
        "narration": 1,
        "visuals": 1,
        "alignment": 1,
        "render": 1,
    }
    for stage_name, stage_res in retry_out["stages"].items():
        assert stage_res.reused is True, f"{stage_name} should have been reused"
        assert stage_res.billed_cost_usd == 0.0

    # Zero-copy hardlink proof (os.link shares exact inode on same filesystem)
    mp4_inode_attempt_2 = (work_attempt_2 / "output.mp4").stat().st_ino
    assert mp4_inode_attempt_2 == mp4_inode_attempt_1

    # Playable 1080x1920@30fps H.264+AAC verified on materialized output.mp4
    tl = Timeline.model_validate_json((work_attempt_2 / "timeline.json").read_text())
    verified = render_mod.verify_output(work_attempt_2 / "output.mp4", tl)
    assert verified["width"] == 1080
    assert verified["height"] == 1920
    assert verified["video_codec"] == "h264"
    assert verified["audio_codec"] == "aac"

    # Upload resumed: output.mp4 skipped, remaining downloadable files uploaded
    upload_res = retry_out["upload"]
    assert mp4_key in upload_res.skipped_keys
    assert mp4_key not in healthy_s3.put_calls
    assert srt_key in upload_res.uploaded_keys
    assert tl_key in upload_res.uploaded_keys
    assert rs_key in upload_res.uploaded_keys

    for key, local_name in [
        (mp4_key, "output.mp4"),
        (srt_key, "captions.srt"),
        (tl_key, "timeline.json"),
        (rs_key, "research.json"),
    ]:
        assert s3_store.exists(key)
        remote_bytes = s3_client.get_object(Bucket=TEST_BUCKET, Key=key)["Body"].read()
        assert _sha256_bytes(remote_bytes) == _sha256_file(work_attempt_2 / local_name)

    summary = ckpt_store.summarize_job_execution(tenant_id, job_id)
    expected_cost = round(0.08 + 0.14 + 0.35 + 0.42 + 0.06 + 0.15, 6)
    assert summary.billed_usd == pytest.approx(expected_cost)
    assert summary.saved_by_checkpoints_usd == pytest.approx(expected_cost)
    assert summary.stages_executed == 6
    assert summary.stages_reused == 6
    assert summary.artifacts_uploaded == 4
    assert summary.artifacts_skipped_already_remote == 1


def test_upstream_input_change_reuses_unchanged_prefix_and_invalidates_downstream(s3_env, tmp_path):
    s3_store, _ = s3_env
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()

    counts = dict.fromkeys(("research", "script", "narration", "visuals", "alignment", "render"), 0)
    _execute_full_paid_pipeline(
        checkpoint_store=ckpt_store,
        object_store=s3_store,
        tenant_id=tenant_id,
        job_id=job_id,
        work_dir=tmp_path / "run_1",
        topic="photosynthesis",
        script_angle="v1-intro",
        call_counts=counts,
    )
    assert all(v == 1 for v in counts.values())

    # Change ONLY script_angle while keeping research topic identical:
    # research MUST reuse (0 extra calls), while script + downstream stages re-execute!
    run_2 = _execute_full_paid_pipeline(
        checkpoint_store=ckpt_store,
        object_store=s3_store,
        tenant_id=tenant_id,
        job_id=job_id,
        work_dir=tmp_path / "run_2",
        topic="photosynthesis",
        script_angle="v2-deep-dive",
        call_counts=counts,
    )
    assert counts["research"] == 1
    assert run_2["stages"]["research"].reused is True
    for downstream in ("script", "narration", "visuals", "alignment", "render"):
        assert counts[downstream] == 2, f"expected {downstream} to re-execute"
        assert run_2["stages"][downstream].reused is False


def test_corrupted_cached_blob_self_heals_by_reexecuting_stage(tmp_path):
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()
    digest = compute_stage_digest(tenant_id, job_id, "script", {"prompt": "hello"})

    calls = 0

    def _produce(staging: Path) -> StageOutput:
        nonlocal calls
        calls += 1
        (staging / "script.json").write_text(json.dumps({"text": "authentic payload", "call": calls}))
        return StageOutput(artifacts=("script.json",), metadata={"call": calls})

    res1 = run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="script",
        input_digest=digest,
        work_dir=tmp_path / "w1",
        provider_name="llm",
        provider_cost_usd=0.20,
        artifact_names=("script.json",),
        execute_fn=_produce,
    )
    assert res1.reused is False
    assert calls == 1

    # Flip 1 byte inside the cached blob on disk (bit-rot / tamper simulation)
    rec = ckpt_store.get_stage_checkpoint(tenant_id, job_id, "script")
    blob_rel = rec.artifacts["script.json"].blob_rel_path
    blob_path = tmp_path / "checkpoints" / blob_rel
    raw = bytearray(blob_path.read_bytes())
    raw[0] ^= 0xFF
    os.chmod(blob_path, 0o644)
    blob_path.write_bytes(bytes(raw))

    # Next run detects SHA-256 mismatch, self-heals via execute_fn, and restores clean blob
    res2 = run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="script",
        input_digest=digest,
        work_dir=tmp_path / "w2",
        provider_name="llm",
        provider_cost_usd=0.20,
        artifact_names=("script.json",),
        execute_fn=_produce,
    )
    assert res2.reused is False
    assert calls == 2
    healed = json.loads((tmp_path / "w2" / "script.json").read_text())
    assert healed["text"] == "authentic payload"
    assert healed["call"] == 2

    # Subsequent run now hits the healed checkpoint cleanly
    res3 = run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="script",
        input_digest=digest,
        work_dir=tmp_path / "w3",
        provider_name="llm",
        provider_cost_usd=0.20,
        artifact_names=("script.json",),
        execute_fn=_produce,
    )
    assert res3.reused is True
    assert calls == 2


def test_missing_remote_object_forces_fresh_reupload(s3_env, tmp_path):
    s3_store, s3_client = s3_env
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()

    job_dir = tmp_path / "job_out"
    job_dir.mkdir(parents=True)
    (job_dir / "output.mp4").write_bytes(b"mp4-binary-payload")
    (job_dir / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    (job_dir / "timeline.json").write_text('{"version":"1"}')

    ckpt_store.register_job(tenant_id, job_id)
    tracked_s3 = FaultInjectingObjectStore(s3_store)

    first = upload_with_checkpoint_resume(
        ckpt_store,
        tracked_s3,
        tenant_id=tenant_id,
        job_id=job_id,
        job_output_dir=job_dir,
    )
    assert len(first.uploaded_keys) == 3
    assert len(first.skipped_keys) == 0

    # Delete captions.srt directly from remote S3 bucket while local checkpoint still records it
    srt_key = object_key(tenant_id, job_id, "captions.srt")
    s3_client.delete_object(Bucket=TEST_BUCKET, Key=srt_key)
    assert not s3_store.exists(srt_key)

    tracked_s3.put_calls.clear()
    second = upload_with_checkpoint_resume(
        ckpt_store,
        tracked_s3,
        tenant_id=tenant_id,
        job_id=job_id,
        job_output_dir=job_dir,
    )
    assert second.uploaded_keys == [srt_key]
    assert len(second.skipped_keys) == 2
    assert tracked_s3.put_calls == [srt_key]
    assert s3_store.exists(srt_key)


def test_failed_stage_records_attempt_without_poisoning_retry(tmp_path):
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()
    digest = compute_stage_digest(tenant_id, job_id, "narration", {"voice": "v1"})

    attempts = 0

    def _flaky_tts(staging: Path) -> StageOutput:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient provider 503")
        (staging / "audio.wav").write_bytes(b"RIFF-fake-wav")
        return StageOutput(artifacts=("audio.wav",))

    with pytest.raises(RuntimeError, match="transient provider 503"):
        run_or_reuse_stage(
            ckpt_store,
            tenant_id=tenant_id,
            job_id=job_id,
            stage="narration",
            input_digest=digest,
            work_dir=tmp_path / "work",
            provider_name="tts",
            provider_cost_usd=0.25,
            artifact_names=("audio.wav",),
            execute_fn=_flaky_tts,
        )

    failed_rec = ckpt_store.get_stage_checkpoint(tenant_id, job_id, "narration")
    assert failed_rec.status == "failed"
    assert failed_rec.attempt_count == 1

    recovered = run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="narration",
        input_digest=digest,
        work_dir=tmp_path / "work",
        provider_name="tts",
        provider_cost_usd=0.25,
        artifact_names=("audio.wav",),
        execute_fn=_flaky_tts,
    )
    assert recovered.reused is False
    assert recovered.checkpoint.status == "completed"
    assert recovered.checkpoint.attempt_count == 2
    assert (tmp_path / "work" / "audio.wav").read_bytes() == b"RIFF-fake-wav"


def test_symlink_and_path_traversal_rejected_with_422(s3_env, tmp_path):
    s3_store, _ = s3_env
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()
    digest = compute_stage_digest(tenant_id, job_id, "research", {"q": "x"})

    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("top-secret-host-file")

    # 1. Path traversal in artifact_names
    with pytest.raises(CheckpointError) as exc_trav:
        run_or_reuse_stage(
            ckpt_store,
            tenant_id=tenant_id,
            job_id=job_id,
            stage="research",
            input_digest=digest,
            work_dir=tmp_path / "work",
            provider_name="p",
            provider_cost_usd=0.01,
            artifact_names=("../outside_secret.txt",),
            execute_fn=lambda _s: StageOutput(artifacts=("../outside_secret.txt",)),
        )
    assert exc_trav.value.status_code == 422

    # 2. Symlink created inside staging_dir by execute_fn
    def _evil_symlink_stage(staging: Path) -> StageOutput:
        (staging / "research.json").symlink_to(outside_secret)
        return StageOutput(artifacts=("research.json",))

    with pytest.raises(CheckpointError) as exc_sym:
        run_or_reuse_stage(
            ckpt_store,
            tenant_id=tenant_id,
            job_id=job_id,
            stage="research",
            input_digest=digest,
            work_dir=tmp_path / "work",
            provider_name="p",
            provider_cost_usd=0.01,
            artifact_names=("research.json",),
            execute_fn=_evil_symlink_stage,
        )
    assert exc_sym.value.status_code == 422

    # 3. Symlink in job_output_dir during upload_with_checkpoint_resume
    job_out = tmp_path / "job_upload_sym"
    job_out.mkdir()
    (job_out / "output.mp4").symlink_to(outside_secret)
    (job_out / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nx\n")
    (job_out / "timeline.json").write_text("{}")
    with pytest.raises(CheckpointError) as exc_up_sym:
        upload_with_checkpoint_resume(
            ckpt_store,
            s3_store,
            tenant_id=tenant_id,
            job_id=job_id,
            job_output_dir=job_out,
        )
    assert exc_up_sym.value.status_code == 422


def test_strict_404_cross_tenant_and_unknown_job_isolation(s3_env, tmp_path):
    s3_store, _ = s3_env
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_alpha = uuid.uuid4()
    tenant_bravo = uuid.uuid4()
    alpha_job = uuid.uuid4()
    unknown_job = uuid.uuid4()

    digest = compute_stage_digest(tenant_alpha, alpha_job, "research", {"topic": "alpha-private"})
    run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_alpha,
        job_id=alpha_job,
        stage="research",
        input_digest=digest,
        work_dir=tmp_path / "alpha_work",
        provider_name="perplexity",
        provider_cost_usd=0.10,
        artifact_names=("research.json",),
        execute_fn=lambda s: (
            (s / "research.json").write_text('{"secret":"alpha"}'),
            StageOutput(artifacts=("research.json",)),
        )[1],
    )

    dummy_out = tmp_path / "bravo_out"
    dummy_out.mkdir()
    (dummy_out / "output.mp4").write_bytes(b"mp4")
    (dummy_out / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nx\n")
    (dummy_out / "timeline.json").write_text("{}")

    # Every store & helper method called by Tenant Bravo on Alpha's job OR on unknown_job -> strict 404
    for probe_tenant, probe_job in [(tenant_bravo, alpha_job), (tenant_alpha, unknown_job)]:
        with pytest.raises(CheckpointNotFoundError) as e1:
            ckpt_store.get_stage_checkpoint(probe_tenant, probe_job, "research")
        assert e1.value.status_code == 404

        with pytest.raises(CheckpointNotFoundError) as e2:
            ckpt_store.list_job_checkpoints(probe_tenant, probe_job)
        assert e2.value.status_code == 404

        with pytest.raises(CheckpointNotFoundError) as e3:
            ckpt_store.summarize_job_execution(probe_tenant, probe_job)
        assert e3.value.status_code == 404

        with pytest.raises(CheckpointNotFoundError) as e4:
            ckpt_store.invalidate_downstream_stages(probe_tenant, probe_job, "research")
        assert e4.value.status_code == 404

        with pytest.raises(CheckpointNotFoundError) as e5:
            ckpt_store.purge_job_checkpoints(probe_tenant, probe_job)
        assert e5.value.status_code == 404

        with pytest.raises(CheckpointNotFoundError) as e6:
            upload_with_checkpoint_resume(
                ckpt_store,
                s3_store,
                tenant_id=probe_tenant,
                job_id=probe_job,
                job_output_dir=dummy_out,
            )
        assert e6.value.status_code == 404

    # Tenant Bravo also cannot hijack alpha_job via run_or_reuse_stage or register_job -> strict 404
    bravo_digest = compute_stage_digest(tenant_bravo, alpha_job, "research", {"topic": "alpha-private"})
    with pytest.raises(CheckpointNotFoundError) as e7:
        run_or_reuse_stage(
            ckpt_store,
            tenant_id=tenant_bravo,
            job_id=alpha_job,
            stage="research",
            input_digest=bravo_digest,
            work_dir=tmp_path / "bravo_work",
            provider_name="perplexity",
            provider_cost_usd=0.10,
            artifact_names=("research.json",),
            execute_fn=lambda _s: StageOutput(artifacts=()),
        )
    assert e7.value.status_code == 404

    with pytest.raises(CheckpointNotFoundError) as e8:
        ckpt_store.register_job(tenant_bravo, alpha_job)
    assert e8.value.status_code == 404

    # Positive check: Tenant Alpha's checkpoint remains untouched
    alpha_rec = ckpt_store.get_stage_checkpoint(tenant_alpha, alpha_job, "research")
    assert alpha_rec.status == "completed"


def test_invalidate_purge_local_diff_reupload_and_copy_fallback(s3_env, tmp_path, monkeypatch):
    s3_store, s3_client = s3_env
    ckpt_store = PipelineCheckpointStore(tmp_path / "checkpoints")
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()

    # Negative or NaN cost rejected with 422
    r_digest = compute_stage_digest(tenant_id, job_id, "research", {"q": "cost-check"})
    with pytest.raises(CheckpointError) as exc_neg:
        run_or_reuse_stage(
            ckpt_store,
            tenant_id=tenant_id,
            job_id=job_id,
            stage="research",
            input_digest=r_digest,
            work_dir=tmp_path / "w",
            provider_name="p",
            provider_cost_usd=-0.01,
            execute_fn=lambda _s: None,
        )
    assert exc_neg.value.status_code == 422

    # Auto-discovery when artifact_names is None (ignores _scratch dirs) + cross-device copy fallback
    def _auto_stage(staging: Path) -> dict[str, Any]:
        (staging / "_scratch").mkdir()
        (staging / "_scratch" / "temp.bin").write_bytes(b"ignore-me")
        (staging / "research.json").write_text('{"auto":true}')
        return {"auto": True}

    res_r = run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="research",
        input_digest=r_digest,
        work_dir=tmp_path / "w_auto_1",
        provider_name="perplexity",
        provider_cost_usd=0.05,
        execute_fn=_auto_stage,
    )
    assert set(res_r.artifact_paths.keys()) == {"research.json"}

    # Simulate EXDEV on os.link -> atomic copy fallback still materializes identical bytes
    monkeypatch.setattr(os, "link", lambda *_a, **_kw: (_ for _ in ()).throw(OSError(18, "Cross-device link")))
    res_r2 = run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="research",
        input_digest=r_digest,
        work_dir=tmp_path / "w_auto_2",
        provider_name="perplexity",
        provider_cost_usd=0.05,
        execute_fn=_auto_stage,
    )
    assert res_r2.reused is True
    assert (tmp_path / "w_auto_2" / "research.json").read_text() == '{"auto":true}'
    monkeypatch.undo()

    s_digest = compute_stage_digest(tenant_id, job_id, "script", {"v": 1})
    run_or_reuse_stage(
        ckpt_store,
        tenant_id=tenant_id,
        job_id=job_id,
        stage="script",
        input_digest=s_digest,
        work_dir=tmp_path / "w_auto_2",
        provider_name="llm",
        provider_cost_usd=0.10,
        artifact_names=("script.json",),
        execute_fn=lambda s: ((s / "script.json").write_text('{"v":1}'), StageOutput(artifacts=("script.json",)))[1],
    )

    invalidated = ckpt_store.invalidate_downstream_stages(tenant_id, job_id, "research")
    assert invalidated == ["script"]
    assert ckpt_store.get_stage_checkpoint(tenant_id, job_id, "script").status == "superseded"
    assert ckpt_store.get_stage_checkpoint(tenant_id, job_id, "research").status == "completed"

    # Local byte change forces re-upload even when remote object exists; only_existing=True allows partial sets
    partial_dir = tmp_path / "partial_out"
    partial_dir.mkdir()
    (partial_dir / "output.mp4").write_bytes(b"v1-video")
    with pytest.raises(CheckpointError) as exc_missing:
        upload_with_checkpoint_resume(
            ckpt_store,
            s3_store,
            tenant_id=tenant_id,
            job_id=job_id,
            job_output_dir=partial_dir,
            only_existing=False,
        )
    assert exc_missing.value.status_code == 422

    u1 = upload_with_checkpoint_resume(
        ckpt_store,
        s3_store,
        tenant_id=tenant_id,
        job_id=job_id,
        job_output_dir=partial_dir,
        only_existing=True,
    )
    mp4_key = object_key(tenant_id, job_id, "output.mp4")
    assert u1.uploaded_keys == [mp4_key]

    # Modify local output.mp4 bytes -> must re-upload despite exists(key)==True
    (partial_dir / "output.mp4").write_bytes(b"v2-video-updated")
    u2 = upload_with_checkpoint_resume(
        ckpt_store,
        s3_store,
        tenant_id=tenant_id,
        job_id=job_id,
        job_output_dir=partial_dir,
        only_existing=True,
    )
    assert u2.uploaded_keys == [mp4_key]
    assert s3_client.get_object(Bucket=TEST_BUCKET, Key=mp4_key)["Body"].read() == b"v2-video-updated"

    # Purge removes checkpoints and job ownership cleanly
    removed = ckpt_store.purge_job_checkpoints(tenant_id, job_id)
    assert removed >= 2
    with pytest.raises(CheckpointNotFoundError):
        ckpt_store.summarize_job_execution(tenant_id, job_id)
