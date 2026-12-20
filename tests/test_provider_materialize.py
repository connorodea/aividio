"""Unit and integration tests for inline ProviderRef materialization, budget reservations, caching, and provenance."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image

from video_studio.config import Settings
from video_studio.provider_materialize import (
    ProviderDispatchResult,
    compute_content_hash,
    materialize_provider_clip,
    validate_provider_ref,
)
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.render import RenderError, _ffmpeg, probe
from video_studio.render_spec import ProviderRef, RenderSpec
from video_studio.render_spec_job import render_spec_sync
from video_studio.timeline import Provenance


def _make_stub_png(
    path: Path, color: tuple[int, int, int] = (30, 140, 220), size: tuple[int, int] = (320, 480)
) -> Path:
    im = Image.new("RGB", size, color)
    im.save(path, format="PNG")
    return path


def _make_stub_wav(path: Path, *, freq: float = 440.0, duration_s: float = 1.5) -> Path:
    subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:sample_rate=44100:duration={duration_s:.3f}",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:a",
            "pcm_s16le",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _make_stub_mp4(path: Path, *, color: str = "#22AA66", duration_s: float = 1.5) -> Path:
    subprocess.run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=320x480:r=30:d={duration_s:.3f}",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-x264-params",
            "threads=1:sliced-threads=0:non-deterministic=0",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def test_validate_provider_ref_rules():
    assert validate_provider_ref("image", ProviderRef(name="replicate", prompt="ocean")) is None
    assert validate_provider_ref("video", ProviderRef(name="pexels", prompt="city")) is None
    assert validate_provider_ref("audio", ProviderRef(name="deepgram", kind="tts", prompt="Hello world")) is None
    assert validate_provider_ref("audio", ProviderRef(name="procedural", kind="music")) is None

    assert validate_provider_ref("image", ProviderRef(name="unknown_vendor", prompt="x")) is not None
    assert validate_provider_ref("audio", ProviderRef(name="deepgram", kind="tts")) is not None  # missing prompt
    assert validate_provider_ref("image", ProviderRef(name="deepgram", kind="tts", prompt="hi")) is not None


def test_materialize_reserves_settles_and_caches_per_tenant(tmp_path: Path):
    calls: list[dict] = []
    cache_dir = tmp_path / "cache"
    settings = Settings(data_dir=tmp_path, replicate_image_price_usd=0.02)

    def stub_image(**kw):
        calls.append(kw)
        out = _make_stub_png(kw["work_dir"] / "gen.png", (200, 50, 80))
        return ProviderDispatchResult(
            path=out,
            kind="image",
            provenance=Provenance(source="replicate", license="AI-generated (stub)"),
            actual_usd=0.015,
            provider_request_id=f"rep_req_{len(calls)}",
            provider_meta={"step": "stub"},
        )

    budget = CostBudget(max_usd=0.10, provider="replicate", model="flux-schnell")
    ref = ProviderRef(name="replicate", model="flux-schnell", prompt="neon skyline")
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    # 1. First call misses cache -> reserves 0.02, records request id, settles to actual 0.015.
    mat1 = materialize_provider_clip(
        ref,
        clip_kind="image",
        dest_dir=tmp_path / "run1",
        dest_stem="img1",
        width=320,
        height=480,
        duration_ms=1000,
        tenant_id=tenant_a,
        settings=settings,
        budget=budget,
        cache_dir=cache_dir,
        provider_overrides={("image", "replicate"): stub_image},
    )
    assert len(calls) == 1
    assert mat1.cached is False
    assert mat1.cost_usd == pytest.approx(0.015)
    assert budget.spent_usd == pytest.approx(0.015)
    assert mat1.provenance.provider == "replicate"
    assert mat1.provenance.model == "flux-schnell"
    assert mat1.provenance.content_hash == mat1.content_hash
    assert mat1.provenance.cached is False
    assert mat1.provenance.reservation_id is not None

    # 2. Second identical call for same tenant hits content-hash cache: zero provider call, zero extra budget spend!
    mat2 = materialize_provider_clip(
        ref,
        clip_kind="image",
        dest_dir=tmp_path / "run2",
        dest_stem="img2",
        width=320,
        height=480,
        duration_ms=1000,
        tenant_id=tenant_a,
        settings=settings,
        budget=budget,
        cache_dir=cache_dir,
        provider_overrides={("image", "replicate"): stub_image},
    )
    assert len(calls) == 1
    assert mat2.cached is True
    assert mat2.cost_usd == 0.0
    assert mat2.sha256 == mat1.sha256
    assert mat2.provenance.cached is True
    assert budget.spent_usd == pytest.approx(0.015)

    # 3. Different tenant does NOT share tenant A's cache bucket (tenant isolation).
    hash_a = compute_content_hash(
        ref, tenant_id=tenant_a, clip_kind="image", provider_kind="image", width=320, height=480, duration_ms=1000
    )
    hash_b = compute_content_hash(
        ref, tenant_id=tenant_b, clip_kind="image", provider_kind="image", width=320, height=480, duration_ms=1000
    )
    assert hash_a != hash_b
    mat3 = materialize_provider_clip(
        ref,
        clip_kind="image",
        dest_dir=tmp_path / "run3",
        dest_stem="img3",
        width=320,
        height=480,
        duration_ms=1000,
        tenant_id=tenant_b,
        settings=settings,
        budget=budget,
        cache_dir=cache_dir,
        provider_overrides={("image", "replicate"): stub_image},
    )
    assert len(calls) == 2
    assert mat3.cached is False
    assert budget.spent_usd == pytest.approx(0.030)


def test_materialize_enforces_budget_cap_and_failure_states(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, replicate_image_price_usd=0.05)
    called = 0

    def should_not_run(**_kw):
        nonlocal called
        called += 1
        raise AssertionError("provider must not be invoked when budget cap is exceeded")

    tiny_budget = CostBudget(max_usd=0.01)
    with pytest.raises(RenderError, match="budget cap exceeded"):
        materialize_provider_clip(
            ProviderRef(name="replicate", prompt="over cap"),
            clip_kind="image",
            dest_dir=tmp_path / "cap",
            dest_stem="cap",
            width=320,
            height=480,
            duration_ms=1000,
            settings=settings,
            budget=tiny_budget,
            cache_dir=tmp_path / "cache",
            provider_overrides={("image", "replicate"): should_not_run},
        )
    assert called == 0

    # Non-retryable pre-billing error releases reservation -> spent returns to 0.
    def reject_unbilled(**_kw):
        raise ProviderError("bad prompt", retryable=False)

    b_rel = CostBudget(max_usd=0.50)
    with pytest.raises(RenderError, match="bad prompt"):
        materialize_provider_clip(
            ProviderRef(name="replicate", prompt="reject me"),
            clip_kind="image",
            dest_dir=tmp_path / "rel",
            dest_stem="rel",
            width=320,
            height=480,
            duration_ms=1000,
            settings=settings,
            budget=b_rel,
            cache_dir=tmp_path / "cache2",
            provider_overrides={("image", "replicate"): reject_unbilled},
        )
    assert b_rel.spent_usd == 0.0

    # Ambiguous / retryable failure marks reservation uncertain -> stays charged fail-closed!
    def network_timeout(**_kw):
        raise ProviderError("connection dropped after POST", retryable=True)

    b_unc = CostBudget(max_usd=0.50)
    with pytest.raises(RenderError, match="connection dropped"):
        materialize_provider_clip(
            ProviderRef(name="replicate", prompt="timeout me"),
            clip_kind="image",
            dest_dir=tmp_path / "unc",
            dest_stem="unc",
            width=320,
            height=480,
            duration_ms=1000,
            settings=settings,
            budget=b_unc,
            cache_dir=tmp_path / "cache3",
            provider_overrides={("image", "replicate"): network_timeout},
        )
    assert b_unc.spent_usd == pytest.approx(0.05)


@pytest.mark.render
def test_inline_provider_ref_render_end_to_end_and_provenance_in_timeline(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, replicate_image_price_usd=0.01, replicate_video_price_usd=0.04)
    budget = CostBudget(max_usd=0.50)
    cache_dir = tmp_path / "shared_cache"
    call_counts = {"image": 0, "video": 0, "tts": 0, "music": 0}

    def stub_img(**kw):
        call_counts["image"] += 1
        return ProviderDispatchResult(
            path=_make_stub_png(kw["work_dir"] / "scene.png", (20, 100, 210)),
            kind="image",
            provenance=Provenance(source="replicate", license="AI-generated (stub)"),
            actual_usd=0.008,
            provider_request_id="req_img_1",
        )

    def stub_vid(**kw):
        call_counts["video"] += 1
        return ProviderDispatchResult(
            path=_make_stub_mp4(kw["work_dir"] / "clip.mp4", color="#22AA55", duration_s=1.2),
            kind="video",
            provenance=Provenance(source="replicate", license="AI-generated video (stub)"),
            actual_usd=0.03,
            provider_request_id="req_vid_1",
        )

    def stub_tts(**kw):
        call_counts["tts"] += 1
        return ProviderDispatchResult(
            path=_make_stub_wav(kw["work_dir"] / "voice.wav", freq=520.0, duration_s=2.0),
            kind="audio",
            provenance=Provenance(source="deepgram", license="generated", engine="deepgram", voice="aura-2-thalia-en"),
            actual_usd=0.002,
            provider_request_id="req_tts_1",
        )

    def stub_music(**kw):
        call_counts["music"] += 1
        return ProviderDispatchResult(
            path=_make_stub_wav(kw["work_dir"] / "bed.wav", freq=220.0, duration_s=2.0),
            kind="audio",
            provenance=Provenance(source="procedural", license="original work (generated)"),
            actual_usd=0.0,
        )

    overrides = {
        ("image", "replicate"): stub_img,
        ("video", "replicate"): stub_vid,
        ("tts", "deepgram"): stub_tts,
        ("music", "procedural"): stub_music,
    }

    spec = RenderSpec.model_validate(
        {
            "schema_version": "2",
            "name": "Inline ProviderRef E2E",
            "seed": 11,
            "output": {"width": 320, "height": 480, "fps": 30, "format": "mp4"},
            "tracks": [
                {
                    "id": "visuals",
                    "kind": "video",
                    "clips": [
                        {
                            "id": "ai_img",
                            "kind": "image",
                            "provider": {"name": "replicate", "model": "flux-schnell", "prompt": "sunrise mountain"},
                            "start_ms": 0,
                            "duration_ms": 1000,
                        },
                        {
                            "id": "ai_vid",
                            "kind": "video",
                            "provider": {"name": "replicate", "model": "wan-2.2", "prompt": "flowing river"},
                            "start_ms": 1000,
                            "duration_ms": 1000,
                        },
                    ],
                },
                {
                    "id": "narration",
                    "kind": "audio",
                    "clips": [
                        {
                            "id": "voice_1",
                            "kind": "audio",
                            "provider": {
                                "name": "deepgram",
                                "kind": "tts",
                                "voice": "aura-2-thalia-en",
                                "prompt": "Welcome to inline provider rendering.",
                            },
                            "start_ms": 0,
                            "duration_ms": 2000,
                            "gain_db": -3.0,
                        }
                    ],
                },
                {
                    "id": "music",
                    "kind": "audio",
                    "clips": [
                        {
                            "id": "bed_1",
                            "kind": "audio",
                            "provider": {"name": "procedural", "kind": "music"},
                            "start_ms": 0,
                            "duration_ms": 2000,
                            "gain_db": -16.0,
                        }
                    ],
                },
                {
                    "id": "captions",
                    "kind": "caption",
                    "clips": [
                        {
                            "kind": "caption",
                            "text": "Inline AI assets with budget provenance",
                            "start_ms": 0,
                            "duration_ms": 2000,
                        }
                    ],
                },
            ],
        }
    )

    out1 = tmp_path / "out1.mp4"
    work1 = tmp_path / "work1"
    render_spec_sync(
        spec,
        out1,
        work1,
        settings=settings,
        budget=budget,
        provider_cache_dir=cache_dir,
        provider_overrides=overrides,
        timeout_s=120,
    )

    info = probe(out1)
    assert abs(float(info["format"]["duration"]) - 2.0) <= 0.15
    assert call_counts == {"image": 1, "video": 1, "tts": 1, "music": 1}
    assert budget.spent_usd == pytest.approx(0.04)  # 0.008 + 0.03 + 0.002 + 0.0

    # Verify timeline.json records full provenance for every materialized clip!
    tl1 = json.loads((work1 / "timeline.json").read_text(encoding="utf-8"))
    by_provider = {
        a["provenance"].get("provider"): a["provenance"] for a in tl1["assets"] if a["provenance"].get("provider")
    }
    assert {"replicate", "deepgram", "procedural"} <= set(by_provider)
    for prov in by_provider.values():
        assert prov["content_hash"]
        assert prov["cached"] is False
        assert prov["reservation_id"]

    # Second render with the same spec hits content-hash cache across all 4 clips -> zero calls & zero spend.
    out2 = tmp_path / "out2.mp4"
    work2 = tmp_path / "work2"
    render_spec_sync(
        spec,
        out2,
        work2,
        settings=settings,
        budget=budget,
        provider_cache_dir=cache_dir,
        provider_overrides=overrides,
        timeout_s=120,
    )
    assert call_counts == {"image": 1, "video": 1, "tts": 1, "music": 1}
    assert budget.spent_usd == pytest.approx(0.04)

    tl2 = json.loads((work2 / "timeline.json").read_text(encoding="utf-8"))
    cached_flags = [a["provenance"].get("cached") for a in tl2["assets"] if a["provenance"].get("provider")]
    assert cached_flags and all(flag is True for flag in cached_flags)
