"""Unit and full-stack integration tests for VS-10-005 (Custom avatar of yourself).

Covers:
- Positive & negative unit tests for self-only consent attestation, impersonation/public-figure
  blocking, commercial-only lip-sync enforcement, watermark rules, and media probing (ffprobe + volumedetect).
- Full-stack HTTP API + PostgreSQL integration tests:
  - Enrollment from recorded video + separate audible recorded consent statement (base64 & /v1/uploads).
  - Negative server-side enforcement (missing consent, silent consent, duplicate video-as-consent,
    non-self/third-party, public figures, non-commercial models, unconsented voicebox: voice).
  - Reuse of VS-10-011 voicebox consent attestation & tenant Voicebox connection check.
  - Real playable 1080x1920 H.264 + AAC MP4 render verified via ffprobe, volumedetect, container
    AI-disclosure tags, preview.png, metadata.json, provenance.json, and captions.srt.
  - Deletion on request (render deletion & full avatar purge wiping DB rows + all files on disk).
  - Strict 404 cross-tenant isolation across REST, GraphQL, and MCP.
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import pytest
from PIL import Image

from video_studio import self_avatars as sa
from video_studio.db import VoiceboxConnection, session_scope
from video_studio.proc import run_bounded

VALID_STATEMENT = (
    "I, Alex Rivera, am the account holder and I consent to creating an AI avatar of myself from my own recording."
)
VALID_RIGHTS = "I confirm I am the account holder and own this video recording and likeness."


def _make_recorded_video(
    path: Path, *, duration_s: float = 2.5, with_audio: bool = True, color: str = "0x336699"
) -> Path:
    """Create a real playable H.264 (+ optional audible AAC) MP4 recording via ffmpeg + run_bounded."""
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=320x320:d={duration_s}:r=24",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_s}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "96k"]
    else:
        cmd += ["-an"]
    cmd += ["-shortest", str(path)]
    res = run_bounded(cmd, timeout=120.0, text=True)
    assert res.returncode == 0, res.stderr
    return path


def _make_consent_wav(path: Path, *, duration_s: float = 2.2, silent: bool = False, freq: int = 330) -> Path:
    """Create a real WAV consent recording (audible tone or pure silence)."""
    src = (
        f"anullsrc=r=22050:cl=mono:d={duration_s}"
        if silent
        else f"sine=frequency={freq}:sample_rate=22050:duration={duration_s}"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        src,
        "-c:a",
        "pcm_s16le",
        str(path),
    ]
    res = run_bounded(cmd, timeout=120.0, text=True)
    assert res.returncode == 0, res.stderr
    return path


def _b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _valid_attestation(*, method: str = "recorded_audio_statement", **overrides) -> dict:
    doc = {
        "account_holder_name": "Alex Rivera",
        "account_holder_confirmed": True,
        "spoken_statement": VALID_STATEMENT,
        "recorded_at": (datetime.now(UTC) - timedelta(minutes=2)).isoformat(),
        "rights_confirmation": VALID_RIGHTS,
        "consent_method": method,
    }
    doc.update(overrides)
    return doc


@pytest.fixture(scope="module")
def sample_media(tmp_path_factory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("self-avatar-media")
    return {
        "video": _make_recorded_video(d / "self_video.mp4", duration_s=2.5, with_audio=True),
        "video_silent": _make_recorded_video(d / "no_audio.mp4", duration_s=2.5, with_audio=False),
        "video_short": _make_recorded_video(d / "short.mp4", duration_s=1.0, with_audio=True),
        "consent_wav": _make_consent_wav(d / "consent.wav", duration_s=2.2, silent=False),
        "consent_silent": _make_consent_wav(d / "consent_silent.wav", duration_s=2.2, silent=True),
        "consent_video": _make_recorded_video(
            d / "consent_video.mp4", duration_s=2.3, with_audio=True, color="0x447755"
        ),
    }


# ---------- Unit Tests (positive & negative) ----------


def test_consent_template_policy_fields():
    tpl = sa.consent_template_payload()
    assert tpl["self_only"] is True
    assert tpl["requires_recorded_video"] is True
    assert tpl["requires_recorded_consent_statement"] is True
    assert tpl["deletion_on_request"] is True
    assert "wav2lip" in tpl["prohibited_non_commercial_providers"]
    assert "sadtalker" in tpl["prohibited_non_commercial_providers"]
    assert tpl["commercial_lipsync_providers"][0]["license"] == "Apache-2.0"
    assert tpl["voice_consent_reuse"]["consent_required_prefixes"] == ["voicebox:"]


def test_consent_attestation_positive_and_negative():
    ok = sa.SelfAvatarConsentAttestation(**_valid_attestation())
    assert ok.account_holder_confirmed is True
    assert ok.recorded_at.tzinfo is not None

    with pytest.raises(ValueError, match="account_holder_confirmed"):
        sa.SelfAvatarConsentAttestation(**_valid_attestation(account_holder_confirmed=False))

    with pytest.raises(ValueError, match="timezone-aware"):
        sa.SelfAvatarConsentAttestation(**_valid_attestation(recorded_at="2026-01-01T12:00:00"))

    with pytest.raises(ValueError, match="future"):
        sa.SelfAvatarConsentAttestation(
            **_valid_attestation(recorded_at=(datetime.now(UTC) + timedelta(hours=2)).isoformat())
        )

    with pytest.raises(ValueError, match="first-person self-consent"):
        sa.SelfAvatarConsentAttestation(**_valid_attestation(spoken_statement="Hello testing microphone levels today."))


@pytest.mark.parametrize(
    "bad_text",
    [
        "Elon Musk official presenter",
        "Taylor Swift avatar",
        "Impersonate the CEO",
        "Deepfake of a politician",
        "Recording on behalf of my friend Sam",
        "Avatar of another person without permission",
    ],
)
def test_impersonation_and_third_party_blocked(bad_text: str):
    with pytest.raises(sa.SelfAvatarValidationError):
        sa.check_impersonation_and_self_only(bad_text, field="name")


@pytest.mark.parametrize("bad_provider", ["wav2lip", "wav2lip_gan", "sadtalker", "liveportrait_nc", "roop"])
def test_non_commercial_lipsync_providers_rejected(bad_provider: str):
    with pytest.raises(sa.SelfAvatarValidationError, match="non-commercial|prohibited"):
        sa.validate_lipsync_provider(bad_provider)


def test_watermark_requires_ai_disclosure_token():
    assert sa.validate_watermark_text("AI-GENERATED SELF-AVATAR") == "AI-GENERATED SELF-AVATAR"
    assert sa.validate_watermark_text("Synthetic Presenter") == "Synthetic Presenter"
    with pytest.raises(sa.SelfAvatarValidationError, match="AI disclosure"):
        sa.validate_watermark_text("My Studio Channel")


def test_media_probes_positive_and_negative(sample_media):
    vp = sa.probe_source_video(sample_media["video"])
    assert vp.width == 320 and vp.height == 320 and vp.duration_ms >= 2000

    with pytest.raises(sa.SelfAvatarValidationError, match="audio track"):
        sa.probe_source_video(sample_media["video_silent"])

    with pytest.raises(sa.SelfAvatarValidationError, match="too short"):
        sa.probe_source_video(sample_media["video_short"])

    cp = sa.probe_consent_recording(sample_media["consent_wav"], consent_method="recorded_audio_statement")
    assert cp.has_audio is True and cp.mean_volume_db > -70.0

    with pytest.raises(sa.SelfAvatarValidationError, match="silent"):
        sa.probe_consent_recording(sample_media["consent_silent"], consent_method="recorded_audio_statement")

    with pytest.raises(sa.SelfAvatarValidationError, match="no video stream"):
        sa.probe_consent_recording(sample_media["consent_wav"], consent_method="recorded_video_statement")

    cv = sa.probe_consent_recording(sample_media["consent_video"], consent_method="recorded_video_statement")
    assert cv.has_video is True and cv.has_audio is True


# ---------- Full-Stack Integration Tests (HTTP API + Postgres + Real MP4 + Isolation + Deletion) ----------


def test_self_avatar_end_to_end_real_mp4_isolation_and_deletion(client, make_tenant, sample_media, tmp_path):
    _tid_a, headers_a = make_tenant("tenant-a", plan="business")
    _tid_b, headers_b = make_tenant("tenant-b", plan="business")

    # 1. Auth guard + consent template
    assert client.get("/v1/self-avatars/consent-template").status_code == 401
    r = client.get("/v1/self-avatars/consent-template", headers=headers_a)
    assert r.status_code == 200
    assert r.json()["self_only"] is True
    assert r.json()["deletion_on_request"] is True

    # 2. Enroll custom self-avatar from recorded video + separate audible consent recording
    payload = {
        "name": "Alex Studio Self",
        "description": "Account holder's own presenter avatar",
        "source_video_base64": _b64(sample_media["video"]),
        "source_video_filename": "self_video.mp4",
        "consent_recording_base64": _b64(sample_media["consent_wav"]),
        "consent_recording_filename": "consent.wav",
        "consent_attestation": _valid_attestation(),
        "default_voice": "af_bella",
        "style_preset": "studio_clean",
        "watermark_text": "AI-GENERATED SELF-AVATAR",
    }
    created = client.post("/v1/self-avatars", headers=headers_a, json=payload)
    assert created.status_code == 201, created.text
    avatar = created.json()
    avatar_id = avatar["id"]
    assert avatar["account_holder_name"] == "Alex Rivera"
    assert avatar["consent_recorded"] is True
    assert len(avatar["source_video_sha256"]) == 64
    assert len(avatar["consent_recording_sha256"]) == 64
    assert avatar["source_video_sha256"] != avatar["consent_recording_sha256"]

    # List, show, update, consent, and media downloads
    assert any(a["id"] == avatar_id for a in client.get("/v1/self-avatars", headers=headers_a).json())
    assert client.get(f"/v1/self-avatars/{avatar_id}", headers=headers_a).status_code == 200

    upd = client.patch(
        f"/v1/self-avatars/{avatar_id}",
        headers=headers_a,
        json={"name": "Alex Primary Self", "style_preset": "editorial_warm"},
    )
    assert upd.status_code == 200
    assert upd.json()["name"] == "Alex Primary Self"
    assert upd.json()["style_preset"] == "editorial_warm"

    consent_res = client.get(f"/v1/self-avatars/{avatar_id}/consent", headers=headers_a)
    assert consent_res.status_code == 200
    assert consent_res.json()["consent_recording_sha256"] == avatar["consent_recording_sha256"]
    assert consent_res.json()["consent_attestation"]["account_holder_confirmed"] is True

    portrait_res = client.get(f"/v1/self-avatars/{avatar_id}/media/portrait.png", headers=headers_a)
    assert portrait_res.status_code == 200 and portrait_res.headers["content-type"].startswith("image/png")
    assert client.get(f"/v1/self-avatars/{avatar_id}/media/source_video", headers=headers_a).status_code == 200
    assert client.get(f"/v1/self-avatars/{avatar_id}/media/consent_recording", headers=headers_a).status_code == 200
    assert client.get(f"/v1/self-avatars/{avatar_id}/media/unknown", headers=headers_a).status_code == 422

    # 3. Render a REAL playable 1080x1920 H.264 + AAC MP4 through the API
    render_res = client.post(
        f"/v1/self-avatars/{avatar_id}/renders",
        headers=headers_a,
        json={
            "title": "Weekly Engineering Update",
            "script": "Hello everyone. This is my consented custom self avatar sharing our weekly build update.",
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "caption_style": "clean",
        },
    )
    assert render_res.status_code == 201, render_res.text
    render_doc = render_res.json()
    render_id = render_doc["id"]
    assert render_doc["status"] == "succeeded"
    assert render_doc["lipsync_provider"] == "native_self_lipsync"
    assert render_doc["lipsync_license"] == "Apache-2.0"
    assert render_doc["disclosure"]["ai_generated"] is True
    assert render_doc["provenance"]["consent_recording_sha256"] == avatar["consent_recording_sha256"]

    # Download and ffprobe-verify the rendered MP4, preview.png, captions.srt, and provenance.json
    mp4_bytes = client.get(f"/v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/output.mp4", headers=headers_a)
    assert mp4_bytes.status_code == 200
    mp4_file = tmp_path / "rendered_self_avatar.mp4"
    mp4_file.write_bytes(mp4_bytes.content)

    probe = run_bounded(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(mp4_file)],
        timeout=120.0,
        text=True,
    )
    assert probe.returncode == 0
    meta = json.loads(probe.stdout)
    v_stream = next(s for s in meta["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in meta["streams"] if s["codec_type"] == "audio")
    assert v_stream["codec_name"] == "h264"
    assert v_stream["pix_fmt"] == "yuv420p"
    assert int(v_stream["width"]) == 1080
    assert int(v_stream["height"]) == 1920
    assert a_stream["codec_name"] == "aac"

    actual_ms = int(round(float(meta["format"]["duration"]) * 1000))
    timeline_ms = render_doc["provenance"]["timeline_duration_ms"]
    assert abs(actual_ms - timeline_ms) <= 150, f"duration drift: actual={actual_ms}ms vs timeline={timeline_ms}ms"

    # Container AI-generated disclosure metadata tags present
    tags = {k.lower(): v for k, v in (meta["format"].get("tags") or {}).items()}
    assert "ai-generated" in tags.get("comment", "").lower()
    assert avatar["consent_recording_sha256"] in tags.get("comment", "")
    assert "apache-2.0" in tags.get("comment", "").lower()

    # Audible audio stream verified via volumedetect
    vol = run_bounded(
        ["ffmpeg", "-v", "info", "-i", str(mp4_file), "-vn", "-af", "volumedetect", "-f", "null", "-"],
        timeout=120.0,
        text=True,
    )
    mean_m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", vol.stderr or "")
    assert mean_m is not None and float(mean_m.group(1)) > -55.0

    # Verify preview.png, captions.srt, provenance endpoint
    prev_res = client.get(f"/v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/preview.png", headers=headers_a)
    assert prev_res.status_code == 200
    prev_path = tmp_path / "preview.png"
    prev_path.write_bytes(prev_res.content)
    with Image.open(prev_path) as im:
        assert im.size == (1080, 1920)
        assert len(set(im.resize((32, 32)).convert("RGB").tobytes())) > 10

    srt_res = client.get(f"/v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/captions.srt", headers=headers_a)
    assert srt_res.status_code == 200 and "-->" in srt_res.text

    prov_res = client.get(f"/v1/self-avatars/{avatar_id}/renders/{render_id}/provenance", headers=headers_a)
    assert prov_res.status_code == 200 and prov_res.json()["ai_generated"] is True

    # 4. Strict 404 cross-tenant isolation on EVERY resource
    assert client.get("/v1/self-avatars", headers=headers_b).json() == []
    assert client.get(f"/v1/self-avatars/{avatar_id}", headers=headers_b).status_code == 404
    assert client.patch(f"/v1/self-avatars/{avatar_id}", headers=headers_b, json={"name": "Hijack"}).status_code == 404
    assert client.get(f"/v1/self-avatars/{avatar_id}/consent", headers=headers_b).status_code == 404
    assert client.get(f"/v1/self-avatars/{avatar_id}/media/portrait.png", headers=headers_b).status_code == 404
    assert client.get(f"/v1/self-avatars/{avatar_id}/media/consent_recording", headers=headers_b).status_code == 404
    assert (
        client.post(
            f"/v1/self-avatars/{avatar_id}/renders",
            headers=headers_b,
            json={"title": "Hijack", "script": "Trying to render another tenant's self avatar."},
        ).status_code
        == 404
    )
    assert client.get(f"/v1/self-avatars/{avatar_id}/renders", headers=headers_b).status_code == 404
    assert client.get(f"/v1/self-avatars/{avatar_id}/renders/{render_id}", headers=headers_b).status_code == 404
    assert (
        client.get(f"/v1/self-avatars/{avatar_id}/renders/{render_id}/provenance", headers=headers_b).status_code == 404
    )
    assert (
        client.get(
            f"/v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/output.mp4", headers=headers_b
        ).status_code
        == 404
    )
    assert client.delete(f"/v1/self-avatars/{avatar_id}/renders/{render_id}", headers=headers_b).status_code == 404
    assert client.delete(f"/v1/self-avatars/{avatar_id}", headers=headers_b).status_code == 404

    # 5. Deletion on request: delete full avatar and verify DB + disk purge
    from video_studio.config import get_settings

    root_dir = sa.self_avatar_root(get_settings(), uuid.UUID(_tid_a), uuid.UUID(avatar_id))
    assert root_dir.is_dir()

    del_res = client.delete(f"/v1/self-avatars/{avatar_id}", headers=headers_a)
    assert del_res.status_code == 200
    receipt = del_res.json()
    assert receipt["deleted"] is True
    assert receipt["renders_removed"] == 1
    assert receipt["files_removed"] >= 8
    assert receipt["source_video_purged"] is True
    assert receipt["consent_recording_purged"] is True
    assert not root_dir.exists()

    # Subsequent reads return 404
    assert client.get(f"/v1/self-avatars/{avatar_id}", headers=headers_a).status_code == 404
    assert client.get(f"/v1/self-avatars/{avatar_id}/renders/{render_id}", headers=headers_a).status_code == 404


def test_self_avatar_negative_server_side_enforcement_and_voicebox_reuse(client, make_tenant, sample_media):
    tid_a, headers_a = make_tenant("neg-a", plan="business")
    _tid_b, headers_b = make_tenant("neg-b", plan="business")

    base = {
        "name": "Self Test",
        "source_video_base64": _b64(sample_media["video"]),
        "source_video_filename": "self.mp4",
        "consent_recording_base64": _b64(sample_media["consent_wav"]),
        "consent_recording_filename": "consent.wav",
        "consent_attestation": _valid_attestation(),
    }

    # Missing consent recording
    no_consent_rec = {k: v for k, v in base.items() if not k.startswith("consent_recording")}
    assert client.post("/v1/self-avatars", headers=headers_a, json=no_consent_rec).status_code == 422

    # Missing source video
    no_video = {k: v for k, v in base.items() if not k.startswith("source_video")}
    assert client.post("/v1/self-avatars", headers=headers_a, json=no_video).status_code == 422

    # Silent consent recording rejected
    silent_rec = {**base, "consent_recording_base64": _b64(sample_media["consent_silent"])}
    r = client.post("/v1/self-avatars", headers=headers_a, json=silent_rec)
    assert r.status_code == 422 and "silent" in r.text.lower()

    # Duplicate source video submitted as consent recording rejected
    dup_rec = {
        **base,
        "consent_recording_base64": base["source_video_base64"],
        "consent_recording_filename": "self.mp4",
    }
    r = client.post("/v1/self-avatars", headers=headers_a, json=dup_rec)
    assert r.status_code == 422 and "separate" in r.text.lower()

    # account_holder_confirmed=False rejected
    not_self = {**base, "consent_attestation": _valid_attestation(account_holder_confirmed=False)}
    assert client.post("/v1/self-avatars", headers=headers_a, json=not_self).status_code == 422

    # Public figure rejected
    pub_fig = {**base, "name": "Elon Musk Clone"}
    assert client.post("/v1/self-avatars", headers=headers_a, json=pub_fig).status_code == 422

    # Voicebox voice WITHOUT consent_attestation rejected (VS-10-011 rule)
    vb_no_consent = {**base, "default_voice": "voicebox:my_voice"}
    r = client.post("/v1/self-avatars", headers=headers_a, json=vb_no_consent)
    assert r.status_code == 422 and "voice_consent_attestation" in r.text

    # Voicebox voice WITH consent but no VoiceboxConnection rejected
    vb_no_conn = {
        **base,
        "default_voice": "voicebox:my_voice",
        "voice_consent_attestation": "I am the account holder and consent to using my Voicebox profile.",
    }
    r = client.post("/v1/self-avatars", headers=headers_a, json=vb_no_conn)
    assert r.status_code == 422 and "voicebox" in r.text.lower()

    # Connect Voicebox for tenant A -> now enrollment succeeds!
    with session_scope() as db:
        db.add(VoiceboxConnection(tenant_id=uuid.UUID(tid_a), base_url="https://voicebox.example.com"))
    r = client.post("/v1/self-avatars", headers=headers_a, json=vb_no_conn)
    assert r.status_code == 201, r.text
    avatar_id = r.json()["id"]
    assert r.json()["voice_consent_recorded"] is True

    # Non-commercial lip-sync provider rejected on render
    r_nc = client.post(
        f"/v1/self-avatars/{avatar_id}/renders",
        headers=headers_a,
        json={
            "title": "Bad Model",
            "script": "Testing commercial model enforcement.",
            "voice": "af_bella",
            "lipsync_provider": "wav2lip",
        },
    )
    assert r_nc.status_code == 422 and "non-commercial" in r_nc.text.lower()

    # Watermark without AI disclosure token rejected
    r_wm = client.patch(
        f"/v1/self-avatars/{avatar_id}",
        headers=headers_a,
        json={"watermark_text": "My Plain Brand"},
    )
    assert r_wm.status_code == 422 and "disclosure" in r_wm.text.lower()

    # Cross-tenant upload ID rejected with 404
    up_init = client.post(
        "/v1/uploads",
        headers=headers_b,
        json={"filename": "b_video.mp4", "size_bytes": sample_media["video"].stat().st_size},
    )
    assert up_init.status_code == 201
    b_upload_id = up_init.json()["id"]
    cross_up = {
        "name": "Cross Upload",
        "source_video_upload_id": b_upload_id,
        "consent_recording_base64": _b64(sample_media["consent_wav"]),
        "consent_recording_filename": "consent.wav",
        "consent_attestation": _valid_attestation(),
    }
    assert client.post("/v1/self-avatars", headers=headers_a, json=cross_up).status_code == 404


def test_self_avatar_graphql_and_mcp_parity_and_isolation(client, make_tenant, sample_media):
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.client import Client, ClientConfig
    from video_studio.mcp_server import build_server

    _tid_a, headers_a = make_tenant("gql-a", plan="business")
    _tid_b, headers_b = make_tenant("gql-b", plan="business")

    def _mcp_server(headers):
        def factory() -> Client:
            cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
            client.headers.update(headers)
            return Client(cfg, http=client)

        return build_server(factory)

    def _call(srv, tool: str, **args):
        async def go():
            async with create_connected_server_and_client_session(srv._mcp_server) as sess:
                return await sess.call_tool(tool, args)

        return anyio.run(go)

    srv_a = _mcp_server(headers_a)
    srv_b = _mcp_server(headers_b)

    # MCP create + consent + render
    tpl_res = _call(srv_a, "get_self_avatar_consent_template")
    assert not tpl_res.isError
    assert json.loads(tpl_res.content[0].text)["self_only"] is True

    create_res = _call(
        srv_a,
        "create_self_avatar",
        name="MCP Self",
        account_holder_name="Alex Rivera",
        spoken_statement=VALID_STATEMENT,
        rights_confirmation=VALID_RIGHTS,
        recorded_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        source_video_base64=_b64(sample_media["video"]),
        source_video_filename="self.mp4",
        consent_recording_base64=_b64(sample_media["consent_wav"]),
        consent_recording_filename="consent.wav",
    )
    assert not create_res.isError, create_res.content
    aid = json.loads(create_res.content[0].text)["id"]

    # GraphQL read for Tenant A succeeds; Tenant B gets NOT_FOUND
    gql_q = """
    query($id: UUID!) {
      selfAvatarConsentTemplate { selfOnly deletionOnRequest }
      selfAvatar(id: $id) { id name accountHolderName consentRecorded }
      selfAvatarConsent(avatarId: $id) { avatarId consentMethod }
    }
    """
    r_a = client.post("/v1/graphql", headers=headers_a, json={"query": gql_q, "variables": {"id": aid}})
    assert r_a.status_code == 200
    body_a = r_a.json()
    assert not body_a.get("errors"), body_a
    assert body_a["data"]["selfAvatar"]["id"] == aid
    assert body_a["data"]["selfAvatarConsentTemplate"]["selfOnly"] is True

    r_b = client.post("/v1/graphql", headers=headers_b, json={"query": gql_q, "variables": {"id": aid}})
    assert r_b.status_code == 200
    assert r_b.json()["errors"][0]["extensions"]["status"] == 404

    # MCP cross-tenant get returns not_found
    mcp_b = _call(srv_b, "get_self_avatar", avatar_id=aid)
    assert mcp_b.isError
    assert json.loads(mcp_b.content[0].text)["error"]["code"] == "not_found"

    # GraphQL mutation delete_self_avatar purges avatar cleanly
    gql_del = """
    mutation($id: UUID!) {
      deleteSelfAvatar(id: $id) { deleted avatarId sourceVideoPurged consentRecordingPurged }
    }
    """
    r_del = client.post("/v1/graphql", headers=headers_a, json={"query": gql_del, "variables": {"id": aid}})
    assert r_del.status_code == 200
    d_body = r_del.json()
    assert not d_body.get("errors"), d_body
    assert d_body["data"]["deleteSelfAvatar"]["deleted"] is True
    assert d_body["data"]["deleteSelfAvatar"]["consentRecordingPurged"] is True
