"""Integration & unit tests for the tenant media library HTTP API (`/v1/media`) and job reuse (VS-08-006).

Covers:
- POST /v1/media upload of all 4 categories (image, clip, logo, music) + ObjectStore sync under tenant prefix
- Plan-scoped file-size (413), quota (429), magic-byte/codec validation (422), and rights attestation (422)
- GET /v1/media list/filter, GET /v1/media/items/{id}, GET /v1/media/items/{id}/content (with cold-cache recovery),
  DELETE /v1/media/items/{id} (with ObjectStore prefix purge)
- Strict 404 tenant isolation across every new endpoint and job/estimate references
- 402 paywall enforcement on /v1/media and /v1/media/items/* while preserving GET /v1/media/{token} (403 on bad token)
- End-to-end POST /v1/jobs referencing uploaded scene image+clip, RGBA logo, and ducked music bed -> real playable
  1080x1920 H.264+AAC MP4 verified by ffprobe, audible audio, timeline provenance, and sampled frame colors
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import shutil
import struct
import subprocess
import uuid
import wave
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from tests.test_media_library import FakeObjectStore
from tests.upload_fixtures import needs_ffmpeg
from video_studio import media_library as ml
from video_studio.config import get_settings
from video_studio.db import Tenant, session_scope
from video_studio.providers.base import TTSProvider
from video_studio.render import probe

pytestmark = needs_ffmpeg


def _make_clip_mp4(path: Path, *, duration_s: float = 1.5, color: str = "0x148c3c") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=1080x1920:r=30:d={duration_s}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
    )
    return path


def _make_music_wav(path: Path, *, duration_s: float = 2.0, freq_hz: float = 220.0) -> Path:
    sample_rate = 44100
    n_samples = int(sample_rate * duration_s)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            val = int(32767 * 0.22 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            frames.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames))
    return path


def _png_bytes(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), rgb).save(buf, format="PNG")
    return buf.getvalue()


def _rgba_logo_bytes(size: int = 240) -> bytes:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((12, 12, size - 12, size - 12), fill=(245, 200, 20, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _write_tone_wav(path: Path, duration_s: float = 2.0, freq_hz: float = 440.0, amplitude: float = 0.28) -> Path:
    sample_rate = 22050
    n_samples = int(sample_rate * duration_s)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            val = int(32767 * amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))
    return path


class _ToneTTS(TTSProvider):
    """Deterministic offline TTS producing an audible 22.05 kHz mono WAV for real FFmpeg renders."""

    name = "tone-test"

    def synthesize(self, text: str, out_path: Path) -> Path:
        return _write_tone_wav(out_path, duration_s=2.0, freq_hz=330.0, amplitude=0.30)


def _mean_volume_db(mp4: Path) -> float:
    proc = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", str(mp4), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    match = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", proc.stderr)
    assert match, f"volumedetect output missing mean_volume:\n{proc.stderr}"
    return float(match.group(1))


def _extract_frame(mp4: Path, at_s: float, out_png: Path) -> Image.Image:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{at_s:.3f}",
            "-i",
            str(mp4),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=True,
    )
    with Image.open(out_png) as img:
        return img.convert("RGB")


@pytest.fixture
def media_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate VS_DATA_DIR and wire a FakeObjectStore into both the HTTP API and pipeline."""
    import video_studio.api  # noqa: F401 - ensure API initializes routers before patching media_library_api
    from video_studio import media_library_api

    store = FakeObjectStore()
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    monkeypatch.setattr(media_library_api, "_object_store", lambda _s: store)
    monkeypatch.setattr("video_studio.pipeline._library_object_store", lambda _s: store)
    yield tmp_path, store
    get_settings.cache_clear()


def _upload(
    client,
    headers: dict[str, str],
    *,
    category: str,
    filename: str,
    content: bytes,
    rights_attested: str | bool = "true",
    license_basis: str = "customer-owned",
    attested_by: str | None = "Jane Doe",
    attested_at: str | None = "2026-12-13T00:00:00+00:00",
    attribution: str | None = "Studio Team",
    tags: str | None = "brand,hero",
):
    data: dict[str, str] = {
        "category": category,
        "rights_attested": str(rights_attested).lower() if isinstance(rights_attested, bool) else rights_attested,
        "license_basis": license_basis,
    }
    if attested_by is not None:
        data["attested_by"] = attested_by
    if attested_at is not None:
        data["attested_at"] = attested_at
    if attribution is not None:
        data["attribution"] = attribution
    if tags is not None:
        data["tags"] = tags
    return client.post(
        "/v1/media",
        headers=headers,
        data=data,
        files={"file": (filename, content, "application/octet-stream")},
    )


def test_media_upload_list_get_download_delete_and_object_store_sync(client, make_tenant, media_env, tmp_path):
    data_root, store = media_env
    tenant_id, headers = make_tenant("media-crud", plan="pro")

    img_bytes = _png_bytes(640, 360, (24, 90, 210))
    clip_bytes = _make_clip_mp4(tmp_path / "clip.mp4", duration_s=1.5, color="0x148c3c").read_bytes()
    logo_bytes = _rgba_logo_bytes(200)
    music_bytes = _make_music_wav(tmp_path / "bed.wav", duration_s=2.0).read_bytes()

    r_img = _upload(client, headers, category="image", filename="hero.png", content=img_bytes, tags="hero,intro")
    assert r_img.status_code == 201, r_img.text
    img_item = r_img.json()
    assert img_item["category"] == "image"
    assert img_item["tenant_id"] == tenant_id
    assert img_item["object_key"] == f"tenants/{tenant_id}/media/{img_item['media_id']}/source"
    assert img_item["sha256"] == hashlib.sha256(img_bytes).hexdigest()
    assert img_item["width"] == 640 and img_item["height"] == 360
    assert img_item["attestation"]["rights_attested"] is True
    assert img_item["attestation"]["attested_by"] == "Jane Doe"
    assert img_item["attestation"]["license_basis"] == "customer-owned"
    assert img_item["provenance"]["source"] == "tenant-media-library"
    assert img_item["provenance"]["upload_id"] == img_item["media_id"]
    assert "customer-owned;attested_by=Jane Doe;" in img_item["provenance"]["license"]
    assert img_item["object_key"] in store.objects

    r_clip = _upload(client, headers, category="clip", filename="broll.mp4", content=clip_bytes, tags="broll")
    assert r_clip.status_code == 201, r_clip.text
    assert r_clip.json()["video_codec"] == "h264"

    r_logo = _upload(client, headers, category="logo", filename="mark.png", content=logo_bytes, tags="brand")
    assert r_logo.status_code == 201, r_logo.text
    assert r_logo.json()["has_alpha"] is True

    r_music = _upload(
        client,
        headers,
        category="music",
        filename="score.wav",
        content=music_bytes,
        license_basis="cleared-commercial-license",
        tags="music,bed",
    )
    assert r_music.status_code == 201, r_music.text
    assert r_music.json()["duration_ms"] >= 1900

    # List & filter
    assert len(client.get("/v1/media", headers=headers).json()) == 4
    assert [i["category"] for i in client.get("/v1/media?category=logo", headers=headers).json()] == ["logo"]
    assert [i["filename"] for i in client.get("/v1/media?tag=hero", headers=headers).json()] == ["hero.png"]
    assert [i["filename"] for i in client.get("/v1/media?q=score", headers=headers).json()] == ["score.wav"]
    assert len(client.get("/v1/media?limit=2&offset=1", headers=headers).json()) == 2

    # Get single item
    got = client.get(f"/v1/media/items/{img_item['media_id']}", headers=headers)
    assert got.status_code == 200
    assert got.json()["sha256"] == img_item["sha256"]

    # Cold-cache recovery on GET /v1/media/items/{id}/content
    local_source = data_root / "tenants" / tenant_id / "media" / img_item["media_id"] / "source"
    assert local_source.is_file()
    local_source.unlink()
    assert not local_source.exists()

    dl = client.get(f"/v1/media/items/{img_item['media_id']}/content", headers=headers)
    assert dl.status_code == 200
    assert dl.content == img_bytes
    assert dl.headers["content-type"].startswith("image/png")

    # Delete removes from catalog and ObjectStore prefix
    deleted = client.delete(f"/v1/media/items/{img_item['media_id']}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "media_id": img_item["media_id"]}
    assert img_item["object_key"] not in store.objects
    assert client.get(f"/v1/media/items/{img_item['media_id']}", headers=headers).status_code == 404
    assert client.delete(f"/v1/media/items/{img_item['media_id']}", headers=headers).status_code == 404


def test_media_negative_attestation_magic_bytes_and_plan_limits(client, make_tenant, media_env, monkeypatch):
    _data_root, _store = media_env
    _tid, headers = make_tenant("media-neg", plan="free")
    png = _png_bytes(64, 64, (200, 40, 40))

    # Missing / false rights attestation -> 422
    r = _upload(client, headers, category="image", filename="a.png", content=png, rights_attested=False)
    assert r.status_code == 422

    # Blank attested_by -> 422
    r = _upload(client, headers, category="image", filename="a.png", content=png, attested_by="   ")
    assert r.status_code == 422

    # Invalid license_basis -> 422
    r = _upload(client, headers, category="image", filename="a.png", content=png, license_basis="stolen")
    assert r.status_code == 422

    # Naive attested_at (no timezone) -> 422
    r = _upload(client, headers, category="image", filename="a.png", content=png, attested_at="2026-12-13T00:00:00")
    assert r.status_code == 422

    # Unsupported category -> 422
    r = _upload(client, headers, category="executable", filename="a.png", content=png)
    assert r.status_code == 422

    # Empty upload -> 422
    r = _upload(client, headers, category="image", filename="empty.png", content=b"")
    assert r.status_code == 422

    # Spoofed HLS playlist claiming to be a video clip -> 422
    hls = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:10.0,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"
    r = _upload(client, headers, category="clip", filename="evil.mp4", content=hls)
    assert r.status_code == 422

    # Plan per-file size limit -> 413; item count limit -> 429
    tight_free = ml.MediaPlanLimit(
        plan_name="free",
        max_image_bytes=len(png) - 10,
        max_logo_bytes=len(png) + 1024,
        max_clip_bytes=1024 * 1024,
        max_music_bytes=1024 * 1024,
        max_clip_seconds=60,
        max_music_seconds=60,
        max_library_bytes=1024 * 1024,
        max_items=1,
    )
    monkeypatch.setitem(ml.MEDIA_PLAN_LIMITS, "free", tight_free)

    r_big = _upload(client, headers, category="image", filename="too-big.png", content=png)
    assert r_big.status_code == 413

    r_ok = _upload(client, headers, category="logo", filename="fits.png", content=png)
    assert r_ok.status_code == 201

    r_cap = _upload(client, headers, category="logo", filename="second.png", content=png)
    assert r_cap.status_code == 429


def test_media_tenant_isolation_paywall_and_signed_token_route_preserved(client, make_tenant, media_env):
    _tid_a, headers_a = make_tenant("tenant-a", plan="pro")
    tid_b, headers_b = make_tenant("tenant-b", plan="pro")

    png = _png_bytes(120, 120, (30, 160, 90))
    created = _upload(client, headers_a, category="image", filename="secret.png", content=png)
    assert created.status_code == 201
    mid = created.json()["media_id"]

    # Tenant B gets strict 404 on every resource & job reference
    assert client.get("/v1/media", headers=headers_b).json() == []
    assert client.get(f"/v1/media/items/{mid}", headers=headers_b).status_code == 404
    assert client.get(f"/v1/media/items/{mid}/content", headers=headers_b).status_code == 404
    assert client.delete(f"/v1/media/items/{mid}", headers=headers_b).status_code == 404

    job_cross = client.post(
        "/v1/jobs",
        headers=headers_b,
        json={"topic": "Cross tenant probe", "scene_media_ids": [mid]},
    )
    assert job_cross.status_code == 404

    est_cross = client.post(
        "/v1/jobs/estimate",
        headers=headers_b,
        json={"topic": "Cross tenant estimate", "scene_media_ids": [mid]},
    )
    assert est_cross.status_code == 404

    # Wrong category for role -> 422 (using tenant A's image as music_media_id)
    bad_role = client.post(
        "/v1/jobs",
        headers=headers_a,
        json={"topic": "Wrong role test", "music_media_id": mid},
    )
    assert bad_role.status_code == 422

    # Unpaid tenant receives 402 on /v1/media AND /v1/media/items/{id}
    with session_scope() as db:
        t = db.get(Tenant, uuid.UUID(tid_b))
        assert t is not None
        t.billing_status = "unpaid"
        db.commit()
    assert client.get("/v1/media", headers=headers_b).status_code == 402
    assert client.get(f"/v1/media/items/{mid}", headers=headers_b).status_code == 402
    assert client.delete(f"/v1/media/items/{mid}", headers=headers_b).status_code == 402

    # Existing signed download token route GET /v1/media/{token} remains intact (403 on bad token)
    assert client.get("/v1/media/not-a-token").status_code == 403
    assert client.get("/v1/media/abc.def").status_code == 403


def test_end_to_end_api_job_renders_playable_mp4_with_library_scene_logo_and_music(
    client, make_tenant, media_env, tmp_path, monkeypatch
):
    """Upload image, clip, RGBA logo, and music via POST /v1/media, create a job via POST /v1/jobs,
    execute it through jobs.execute(), download via signed /v1/media/{token}, and verify MP4 + provenance."""
    from dataclasses import replace

    from video_studio import jobs as jobs_mod
    from video_studio.db import JobStatus
    from video_studio.pipeline import build_providers
    from video_studio.templates import get_template

    data_root, _store = media_env
    tenant_id, headers = make_tenant("e2e-media", plan="business")

    # 1. Upload all 4 categories via POST /v1/media
    img_bytes = _png_bytes(1080, 1920, (20, 75, 220))  # Sapphire blue
    clip_bytes = _make_clip_mp4(tmp_path / "emerald.mp4", duration_s=3.5, color="0x129944").read_bytes()
    logo_bytes = _rgba_logo_bytes(260)  # Gold RGBA circle
    music_bytes = _make_music_wav(tmp_path / "bed.wav", duration_s=8.0).read_bytes()

    img = _upload(client, headers, category="image", filename="sapphire.png", content=img_bytes).json()
    clip = _upload(client, headers, category="clip", filename="emerald.mp4", content=clip_bytes).json()
    logo = _upload(client, headers, category="logo", filename="badge.png", content=logo_bytes).json()
    music = _upload(
        client,
        headers,
        category="music",
        filename="lofi.wav",
        content=music_bytes,
        license_basis="cleared-commercial-license",
        attested_by="Audio Lead",
    ).json()

    # Force cold-cache recovery from ObjectStore for the image during job render
    local_img = data_root / "tenants" / tenant_id / "media" / img["media_id"] / "source"
    local_img.unlink()

    # 2. Enqueue via POST /v1/jobs (stub Celery dispatch so we run jobs.execute directly with deterministic TTS)
    enqueued: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda jid: enqueued.append(jid))

    script = "Sapphire waves roll in calmly.\n\nEmerald forests rise behind the shore."
    idem_key = f"media-e2e-{uuid.uuid4().hex[:10]}"
    payload = {
        "topic": "Ocean and Forest",
        "template": "bold",
        "script": script,
        "effects": False,
        "scene_media_ids": [img["media_id"], clip["media_id"]],
        "logo_media_id": logo["media_id"],
        "logo_corner": "top-right",
        "music_media_id": music["media_id"],
        "music_gain_db": -16.0,
        "music_duck": True,
    }
    resp = client.post("/v1/jobs", headers={**headers, "Idempotency-Key": idem_key}, json=payload)
    assert resp.status_code == 202, resp.text
    job_doc = resp.json()
    job_id = uuid.UUID(job_doc["id"])
    assert enqueued == [job_id]
    assert job_doc["options"]["scene_media_ids"] == [img["media_id"], clip["media_id"]]
    assert job_doc["options"]["logo_media_id"] == logo["media_id"]
    assert job_doc["options"]["music_media_id"] == music["media_id"]

    # Replay with same idempotency key succeeds; replay with different media returns 409
    replay_ok = client.post("/v1/jobs", headers={**headers, "Idempotency-Key": idem_key}, json=payload)
    assert replay_ok.status_code == 202 and replay_ok.json()["id"] == job_doc["id"]
    replay_conflict = client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": idem_key},
        json={**payload, "scene_media_ids": [clip["media_id"]]},
    )
    assert replay_conflict.status_code == 409

    # 3. Execute the job with offline deterministic ToneTTS + real FFmpeg render
    settings = get_settings()
    base_providers = build_providers(settings, get_template("bold"), visuals="stock")
    providers = replace(base_providers, tts=_ToneTTS(), director=None)
    status_out = jobs_mod.execute(job_id, settings, providers, final_attempt=True)
    assert status_out == JobStatus.SUCCEEDED

    # 4. Inspect finished job & download output.mp4 + timeline.json through the API
    done = client.get(f"/v1/jobs/{job_id}", headers=headers)
    assert done.status_code == 200
    assert done.json()["status"] == "succeeded"

    files_resp = client.get(f"/v1/jobs/{job_id}/files", headers=headers)
    assert files_resp.status_code == 200
    file_links = files_resp.json()["files"]
    assert "output.mp4" in file_links and "timeline.json" in file_links

    mp4_url = file_links["output.mp4"].removeprefix("http://testserver")
    tl_url = file_links["timeline.json"].removeprefix("http://testserver")
    mp4_bytes = client.get(mp4_url).content
    tl_json = client.get(tl_url).json()

    out_mp4 = tmp_path / "downloaded_output.mp4"
    out_mp4.write_bytes(mp4_bytes)

    # 5. Verify ffprobe: 1080x1920, H.264 + AAC, audible audio, duration within 150 ms of timeline
    info = probe(out_mp4)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert int(v_stream["width"]) == 1080
    assert int(v_stream["height"]) == 1920
    assert v_stream["codec_name"] == "h264"
    assert v_stream["pix_fmt"] == "yuv420p"
    assert a_stream["codec_name"] == "aac"
    actual_ms = round(float(info["format"]["duration"]) * 1000)
    assert abs(actual_ms - int(tl_json["duration_ms"])) <= 150
    assert _mean_volume_db(out_mp4) > -45.0

    # 6. Verify provenance of every library asset in timeline.json carries the rights attestation
    scene_assets = [a for a in tl_json["assets"] if a["id"].startswith("visual_")]
    assert len(scene_assets) == 2
    assert scene_assets[0]["provenance"]["source"] == "tenant-media-library"
    assert scene_assets[0]["provenance"]["upload_id"] == img["media_id"]
    assert "attested_by=Jane Doe" in scene_assets[0]["provenance"]["license"]
    assert scene_assets[1]["provenance"]["upload_id"] == clip["media_id"]

    fx_assets = {a["provenance"]["upload_id"]: a for a in tl_json["effects"]["assets"]}
    assert logo["media_id"] in fx_assets
    assert music["media_id"] in fx_assets
    assert "cleared-commercial-license;attested_by=Audio Lead;" in fx_assets[music["media_id"]]["provenance"]["license"]
    assert tl_json["effects"]["music"]["duck"] is True

    # 7. Verify sampled frames actually show the Sapphire image, Emerald clip, and Gold corner logo
    f1 = _extract_frame(out_mp4, 0.8, tmp_path / "frame1.png")
    f2 = _extract_frame(out_mp4, 3.0, tmp_path / "frame2.png")
    # Center-top pixel of scene 1 should be sapphire blue (B >> R, B >> G)
    r1, g1, b1 = f1.getpixel((540, 400))
    assert b1 > r1 + 80 and b1 > g1 + 60, f"expected sapphire scene 1 pixel, got {(r1, g1, b1)}"
    # Center-top pixel of scene 2 should be emerald green (G >> R, G >> B)
    r2, g2, b2 = f2.getpixel((540, 400))
    assert g2 > r2 + 50 and g2 > b2 + 30, f"expected emerald scene 2 pixel, got {(r2, g2, b2)}"
    # Top-right logo center (margin 48, logo scaled to ~259px -> center around x=902, y=177) should be gold
    rl, gl, bl = f1.getpixel((902, 177))
    assert rl > 180 and gl > 140 and bl < 90, f"expected gold RGBA logo pixel in top-right, got {(rl, gl, bl)}"

    # Save reproducible evidence copy if lane evidence dir is writable
    evidence_dir = Path("/Volumes/GDriveODEA/lanes/video-studio-cli-loop-24h/p2-vs-08-006/evidence")
    if evidence_dir.parent.exists():
        evidence_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_mp4, evidence_dir / "output.mp4")
        shutil.copy2(tmp_path / "frame1.png", evidence_dir / "scene1_sapphire_logo.png")
        shutil.copy2(tmp_path / "frame2.png", evidence_dir / "scene2_emerald_logo.png")
        (evidence_dir / "timeline.json").write_text(json.dumps(tl_json, indent=2) + "\n")


@pytest.mark.db
def test_watermark_upload_resolve_delete_and_signed_download_route(client, make_tenant, media_env):
    _, headers = make_tenant("wm-resolve")
    resp = _upload(
        client,
        headers,
        category="watermark",
        filename="brandmark.png",
        content=_rgba_logo_bytes(160),
        tags="brand,corner",
    )
    assert resp.status_code == 201, resp.text
    item = resp.json()
    media_id = item["media_id"]

    # Static /v1/media/resolve must route to media library lookup, not /v1/media/{token} (403)
    resolved = client.get(
        "/v1/media/resolve",
        headers=headers,
        params={"category": "watermark", "name": "brandmark", "tag": "corner"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["media_id"] == media_id

    # Signed media download route still handles invalid tokens with 403
    bad_signed = client.get("/v1/media/not-a-valid-token")
    assert bad_signed.status_code == 403

    # Delete via HTTP and verify subsequent lookup returns 404
    deleted = client.delete(f"/v1/media/items/{media_id}", headers=headers)
    assert deleted.status_code in (200, 204), deleted.text

    gone = client.get(
        "/v1/media/resolve",
        headers=headers,
        params={"category": "watermark", "name": "brandmark", "tag": "corner"},
    )
    assert gone.status_code == 404
