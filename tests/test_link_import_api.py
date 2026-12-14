"""Integration tests for /v1/link-imports*: rights attestation, provenance, tenant isolation, and real MP4 render."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest

from video_studio import caption_pipeline as cp
from video_studio import edit_ops as eo
from video_studio import link_import as li
from video_studio.config import get_settings
from video_studio.providers import netguard
from video_studio.storage import job_dir

pytestmark = pytest.mark.db
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg required")

RIGHTS_STATEMENT = "I own the copyright to this original video and authorize Video Studio to import and process it."


def _public_dns(_host: str, port: int, proto: int = 0):
    return [(2, 1, 6, "", ("93.184.216.34", port))]


@pytest.fixture(scope="module")
def sample_mp4(tmp_path_factory) -> Path:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    out = tmp_path_factory.mktemp("link_import_media") / "owner_clip.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=4",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-shortest",
            str(out),
        ],
        check=True,
    )
    return out


class _StubSocialAdapter:
    name = "yt-dlp"

    def __init__(self, source_mp4: Path, *, title: str = "Owner Original Video", author: str = "Owner Studio") -> None:
        self._source = source_mp4
        self._title = title
        self._author = author

    def download(
        self,
        parsed: li.ParsedImportUrl,
        dest_dir: Path,
        *,
        max_bytes: int,
        max_seconds: int,
        attestation: li.LinkRightsAttestation,
        filename_hint: str | None = None,
    ) -> li.DownloadedMedia:
        assert attestation.rights_attested is True
        dest = dest_dir / f"{uuid.uuid4().hex}.mp4"
        shutil.copyfile(self._source, dest)
        return li.DownloadedMedia(
            path=dest,
            filename=filename_hint or f"{parsed.platform}_{parsed.external_video_id or 'clip'}.mp4",
            downloader=self.name,
            source_title=self._title,
            source_author=self._author,
            external_video_id=parsed.external_video_id,
            drm_checked=True,
        )


class _StubDrmAdapter:
    name = "yt-dlp"

    def download(self, *_args, **_kwargs) -> li.DownloadedMedia:
        raise li.DrmProtectedError("DRM-protected media cannot be imported; Video Studio does not circumvent DRM")


def test_platforms_and_inspect_return_policy_and_dynamic_plan_limits(client, make_tenant, monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    _, h_free = make_tenant("li-free", plan="free")
    _, h_pro = make_tenant("li-pro", plan="pro")

    r_free = client.get("/v1/link-imports/platforms", headers=h_free)
    r_pro = client.get("/v1/link-imports/platforms", headers=h_pro)
    assert r_free.status_code == 200 and r_pro.status_code == 200
    d_free, d_pro = r_free.json(), r_pro.json()
    assert d_free["rights_attestation_required"] is True
    assert d_free["drm_circumvention_allowed"] is False
    assert d_free["ssrf_guard_enabled"] is True
    assert any(p["id"] == "youtube" for p in d_free["platforms"])
    assert d_pro["limits"]["max_video_bytes"] > d_free["limits"]["max_video_bytes"]
    assert d_pro["limits"]["max_video_seconds"] > d_free["limits"]["max_video_seconds"]

    insp = client.post(
        "/v1/link-imports/inspect",
        json={"url": "https://www.youtube.com/shorts/dQw4w9WgXcQ"},
        headers=h_pro,
    )
    assert insp.status_code == 200, insp.text
    assert insp.json()["platform"] == "youtube"
    assert insp.json()["external_video_id"] == "dQw4w9WgXcQ"
    assert insp.json()["downloader"] == "yt-dlp"

    # Negative inspect: plain HTTP, playlist, and private SSRF IP all rejected 422
    assert (
        client.post(
            "/v1/link-imports/inspect",
            json={"url": "http://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            headers=h_pro,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/link-imports/inspect",
            json={"url": "https://www.youtube.com/playlist?list=PL123"},
            headers=h_pro,
        ).status_code
        == 422
    )
    monkeypatch.setattr(netguard, "_resolve", lambda host, port, proto=0: [(2, 1, 6, "", ("127.0.0.1", port))])
    assert (
        client.post(
            "/v1/link-imports/inspect",
            json={"url": "https://internal.local/secret.mp4"},
            headers=h_pro,
        ).status_code
        == 422
    )


def test_create_enforces_rights_attestation_and_ssrf_server_side(client, make_tenant, monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    _, h = make_tenant("li-neg")

    # Missing rights_attested
    assert (
        client.post(
            "/v1/link-imports",
            json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "rights_statement": RIGHTS_STATEMENT,
                "attested_by": "owner@example.com",
            },
            headers=h,
        ).status_code
        == 422
    )

    # rights_attested = False -> 422
    r_false = client.post(
        "/v1/link-imports",
        json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "rights_attested": False,
            "rights_statement": RIGHTS_STATEMENT,
            "attested_by": "owner@example.com",
        },
        headers=h,
    )
    assert r_false.status_code == 422
    assert "rights_attested" in r_false.json()["detail"]

    # Short rights_statement -> 422
    r_short = client.post(
        "/v1/link-imports",
        json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "rights_attested": True,
            "rights_statement": "mine",
            "attested_by": "owner@example.com",
        },
        headers=h,
    )
    assert r_short.status_code == 422

    # Invalid license_basis -> 422
    assert (
        client.post(
            "/v1/link-imports",
            json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "rights_attested": True,
                "rights_statement": RIGHTS_STATEMENT,
                "attested_by": "owner@example.com",
                "license_basis": "unlicensed",
            },
            headers=h,
        ).status_code
        == 422
    )

    # Naive timestamp -> 422
    assert (
        client.post(
            "/v1/link-imports",
            json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "rights_attested": True,
                "rights_statement": RIGHTS_STATEMENT,
                "attested_by": "owner@example.com",
                "attested_at": "2026-12-13T12:00:00",
            },
            headers=h,
        ).status_code
        == 422
    )

    # SSRF private IP -> 422
    monkeypatch.setattr(netguard, "_resolve", lambda host, port, proto=0: [(2, 1, 6, "", ("169.254.169.254", port))])
    r_ssrf = client.post(
        "/v1/link-imports",
        json={
            "url": "https://metadata.example.com/clip.mp4",
            "rights_attested": True,
            "rights_statement": RIGHTS_STATEMENT,
            "attested_by": "owner@example.com",
        },
        headers=h,
    )
    assert r_ssrf.status_code == 422


@needs_ffmpeg
def test_drm_protected_link_fails_without_creating_upload(client, make_tenant, monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    monkeypatch.setattr(li, "download_adapter_override", _StubDrmAdapter())
    _, h = make_tenant("li-drm")

    r = client.post(
        "/v1/link-imports",
        json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "rights_attested": True,
            "rights_statement": RIGHTS_STATEMENT,
            "attested_by": "owner@example.com",
        },
        headers=h,
    )
    assert r.status_code == 202, r.text
    item = r.json()
    assert item["status"] == "failed"
    assert "DRM" in (item["error"] or "")
    assert item["upload_id"] is None
    # Cannot caption a failed import -> 409
    cap = client.post(f"/v1/link-imports/{item['id']}/caption", json={}, headers=h)
    assert cap.status_code == 409


@needs_ffmpeg
def test_end_to_end_link_import_provenance_tenant_isolation_and_real_mp4_caption(
    client, make_tenant, sample_mp4, monkeypatch
):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    monkeypatch.setattr(li, "download_adapter_override", _StubSocialAdapter(sample_mp4))

    # Deterministic speech transcriber so the real FFmpeg caption render needs no external model download.
    def fake_transcriber(_settings, deadline=None):
        def _fn(_wav, _language, _keep_fillers):
            return (
                [
                    eo.Word("Owner", 200, 700),
                    eo.Word("attested", 750, 1400),
                    eo.Word("video", 1450, 2000),
                    eo.Word("import", 2050, 2700),
                    eo.Word("works", 2750, 3400),
                ],
                "en",
            )

        return _fn

    monkeypatch.setattr(cp, "load_speech_model", lambda _settings: None)
    monkeypatch.setattr(cp, "whisper_transcriber", fake_transcriber)

    tenant_a, h_a = make_tenant("li-owner-a", plan="pro")
    _, h_b = make_tenant("li-other-b", plan="pro")

    payload = {
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "rights_attested": True,
        "rights_statement": RIGHTS_STATEMENT,
        "attested_by": "alice@owner.test",
        "license_basis": "owner",
        "attribution": "Alice Studio",
        "create_project": True,
        "name": "Owner YouTube Import",
        "folder": "/youtube",
    }

    r = client.post("/v1/link-imports", json=payload, headers={**h_a, "Idempotency-Key": "li-idem-1"})
    assert r.status_code == 202, r.text
    item = r.json()
    assert item["status"] == "succeeded", item.get("error")
    assert item["platform"] == "youtube"
    assert item["external_video_id"] == "dQw4w9WgXcQ"
    assert item["rights_attested"] is True
    assert item["rights_statement"] == RIGHTS_STATEMENT
    assert item["attested_by"] == "alice@owner.test"
    assert item["upload_id"] is not None
    assert item["project_id"] is not None
    assert item["sha256"] and len(item["sha256"]) == 64
    assert item["duration_ms"] and item["duration_ms"] >= 3500

    # Idempotency replay returns same import; different body with same key returns 409
    r_replay = client.post("/v1/link-imports", json=payload, headers={**h_a, "Idempotency-Key": "li-idem-1"})
    assert r_replay.status_code == 202
    assert r_replay.json()["id"] == item["id"]
    r_conflict = client.post(
        "/v1/link-imports",
        json={**payload, "rights_statement": "Different rights statement for conflict test."},
        headers={**h_a, "Idempotency-Key": "li-idem-1"},
    )
    assert r_conflict.status_code == 409

    # Provenance endpoint returns full immutable rights attestation
    prov_resp = client.get(f"/v1/link-imports/{item['id']}/provenance", headers=h_a)
    assert prov_resp.status_code == 200
    prov = prov_resp.json()
    assert prov["rights_attested"] is True
    assert prov["rights_statement"] == RIGHTS_STATEMENT
    assert prov["license_basis"] == "owner"
    assert prov["attested_by"] == "alice@owner.test"
    assert prov["drm_checked"] is True
    assert prov["sha256"] == item["sha256"]
    assert prov["provenance"]["rights_statement"] == RIGHTS_STATEMENT

    # Cross-tenant isolation: Tenant B receives strict 404 on every new resource and empty list
    assert client.get("/v1/link-imports", headers=h_b).json() == []
    assert client.get(f"/v1/link-imports/{item['id']}", headers=h_b).status_code == 404
    assert client.get(f"/v1/link-imports/{item['id']}/provenance", headers=h_b).status_code == 404
    assert client.post(f"/v1/link-imports/{item['id']}/caption", json={}, headers=h_b).status_code == 404
    assert client.delete(f"/v1/link-imports/{item['id']}", headers=h_b).status_code == 404
    assert client.get(f"/v1/uploads/{item['upload_id']}", headers=h_b).status_code == 404
    assert client.get(f"/v1/jobs/{item['job_id']}", headers=h_b).status_code == 404

    # Caption the imported video into a real 1080x1920 H.264 + AAC playable MP4 with provenance in timeline.json
    cap_resp = client.post(
        f"/v1/link-imports/{item['id']}/caption",
        json={"captions": {"style": "pop", "aspect": "9:16", "remove_silences": False, "remove_fillers": False}},
        headers=h_a,
    )
    assert cap_resp.status_code == 202, cap_resp.text
    cap_job = cap_resp.json()
    assert cap_job["status"] == "succeeded", cap_job.get("error")

    # Tenant B gets 404 on the caption job too
    assert client.get(f"/v1/jobs/{cap_job['id']}", headers=h_b).status_code == 404

    out_dir = job_dir(get_settings().data_dir, uuid.UUID(tenant_a), uuid.UUID(cap_job["id"]))
    mp4_path = out_dir / "output.mp4"
    timeline_path = out_dir / "timeline.json"
    provenance_path = out_dir / "provenance.json"
    assert mp4_path.is_file()
    assert timeline_path.is_file()
    assert provenance_path.is_file()

    # Check timeline.json provenance carries the exact recorded rights attestation statement
    tl = json.loads(timeline_path.read_text(encoding="utf-8"))
    src_prov = tl["assets"][0]["provenance"]
    assert src_prov["source"] == "link_import:youtube"
    assert RIGHTS_STATEMENT in src_prov["license"]
    assert "alice@owner.test" in src_prov["license"]
    assert src_prov["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert src_prov["upload_id"] == item["upload_id"]
    assert tl["width"] == 1080 and tl["height"] == 1920

    # Verify the rendered MP4 with real ffprobe: 1080x1920, H.264 + AAC, audible, duration within 150 ms
    probe = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(mp4_path)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    v_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert v_stream["codec_name"] == "h264"
    assert int(v_stream["width"]) == 1080 and int(v_stream["height"]) == 1920
    assert a_stream["codec_name"] == "aac"
    actual_ms = round(float(probe["format"]["duration"]) * 1000)
    assert abs(actual_ms - tl["duration_ms"]) <= 150

    # Delete soft-deletes the link import cleanly
    assert client.delete(f"/v1/link-imports/{item['id']}", headers=h_a).status_code == 204
    assert client.get(f"/v1/link-imports/{item['id']}", headers=h_a).status_code == 404


@needs_ffmpeg
def test_direct_https_link_import_works_with_pinned_transport(client, make_tenant, sample_mp4, monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", _public_dns)
    monkeypatch.setattr(li, "download_adapter_override", None)
    raw_bytes = sample_mp4.read_bytes()
    monkeypatch.setattr(
        li,
        "fetch_transport",
        httpx.MockTransport(
            lambda _req: httpx.Response(200, content=raw_bytes, headers={"content-length": str(len(raw_bytes))})
        ),
    )

    _, h = make_tenant("li-direct", plan="pro")
    r = client.post(
        "/v1/link-imports",
        json={
            "url": "https://cdn.example.com/owner/talk.mp4",
            "rights_attested": True,
            "rights_statement": RIGHTS_STATEMENT,
            "attested_by": "direct@owner.test",
            "license_basis": "authorized-license",
        },
        headers=h,
    )
    assert r.status_code == 202, r.text
    item = r.json()
    assert item["status"] == "succeeded", item.get("error")
    assert item["platform"] == "direct"
    assert item["downloader"] == "http"
    assert item["license_basis"] == "authorized-license"
    assert item["upload_id"] is not None
