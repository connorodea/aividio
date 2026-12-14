"""Unit tests for `video-studio self-avatars` CLI commands (VS-10-005).

Every command is tested with mocked HTTP via httpx.MockTransport + Client (zero network/DB),
verifying `--json` emits one valid JSON document on stdout, `--yes`/non-TTY never prompts,
Whop-style `--help` works, and errors return semantic non-zero exit codes.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

AVATAR_ID = "11111111-1111-4111-8111-111111111111"
RENDER_ID = "22222222-2222-4222-8222-222222222222"

SAMPLE_AVATAR = {
    "id": AVATAR_ID,
    "name": "Alex Studio Self",
    "description": "Account holder avatar",
    "account_holder_name": "Alex Rivera",
    "source_video_sha256": "a" * 64,
    "source_video_duration_ms": 3200,
    "source_video_width": 640,
    "source_video_height": 640,
    "portrait_sha256": "b" * 64,
    "consent_recording_sha256": "c" * 64,
    "consent_recording_duration_ms": 2400,
    "consent_method": "recorded_audio_statement",
    "consent_recorded": True,
    "default_voice": "af_bella",
    "voice_consent_recorded": False,
    "style_preset": "studio_clean",
    "watermark_text": "AI-GENERATED SELF-AVATAR",
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}

SAMPLE_RENDER = {
    "id": RENDER_ID,
    "avatar_id": AVATAR_ID,
    "title": "Weekly Update",
    "script": "Hello from my custom self avatar.",
    "voice": "af_bella",
    "voice_consent_recorded": False,
    "speed": 1.0,
    "lipsync_provider": "native_self_lipsync",
    "lipsync_license": "Apache-2.0",
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "background_color": "#111827",
    "caption_style": "clean",
    "watermark_text": "AI-GENERATED SELF-AVATAR",
    "status": "succeeded",
    "output_sha256": "d" * 64,
    "duration_ms": 2500,
    "disclosure": {"ai_generated": True},
    "provenance": {"schema_version": "1.0", "lipsync_license": "Apache-2.0"},
    "artifacts": {"output.mp4": f"/v1/self-avatars/{AVATAR_ID}/renders/{RENDER_ID}/artifacts/output.mp4"},
    "error": None,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}


def _mock_client(monkeypatch, handler):
    http = httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(handler))
    c = Client(ClientConfig("http://testserver", "vs_test_key"), http=http)
    monkeypatch.setattr(cli, "_client", lambda: c)
    return c


def _single_json(raw: str):
    text = raw.strip()
    assert text, "expected JSON output on stdout"
    return json.loads(text)


def test_self_avatars_help_whop_style(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["self-avatars", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio self-avatars" in out
    for cmd in (
        "consent-template",
        "create",
        "list",
        "show",
        "update",
        "delete",
        "consent",
        "media",
        "render",
        "renders",
        "render-show",
        "provenance",
        "download",
        "render-delete",
    ):
        assert f"  {cmd}" in out


def test_self_avatars_cli_all_commands_json_and_http(monkeypatch, capsys, tmp_path: Path):
    calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        p = req.url.path
        if req.method == "GET" and p == "/v1/self-avatars/consent-template":
            return httpx.Response(200, json={"self_only": True, "deletion_on_request": True})
        if req.method == "POST" and p == "/v1/self-avatars":
            body = json.loads(req.content)
            assert body["consent_attestation"]["account_holder_confirmed"] is True
            assert body["source_video_base64"]
            assert body["consent_recording_base64"]
            return httpx.Response(201, json=SAMPLE_AVATAR)
        if req.method == "GET" and p == "/v1/self-avatars":
            return httpx.Response(200, json=[SAMPLE_AVATAR])
        if req.method == "GET" and p == f"/v1/self-avatars/{AVATAR_ID}":
            return httpx.Response(200, json=SAMPLE_AVATAR)
        if req.method == "PATCH" and p == f"/v1/self-avatars/{AVATAR_ID}":
            return httpx.Response(200, json={**SAMPLE_AVATAR, "name": "Renamed Self"})
        if req.method == "GET" and p == f"/v1/self-avatars/{AVATAR_ID}/consent":
            return httpx.Response(200, json={"avatar_id": AVATAR_ID, "consent_method": "recorded_audio_statement"})
        if req.method == "GET" and p == f"/v1/self-avatars/{AVATAR_ID}/media/portrait.png":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nfake", headers={"Content-Type": "image/png"})
        if req.method == "POST" and p == f"/v1/self-avatars/{AVATAR_ID}/renders":
            return httpx.Response(201, json=SAMPLE_RENDER)
        if req.method == "GET" and p == f"/v1/self-avatars/{AVATAR_ID}/renders":
            return httpx.Response(200, json=[SAMPLE_RENDER])
        if req.method == "GET" and p == f"/v1/self-avatars/{AVATAR_ID}/renders/{RENDER_ID}":
            return httpx.Response(200, json=SAMPLE_RENDER)
        if req.method == "GET" and p == f"/v1/self-avatars/{AVATAR_ID}/renders/{RENDER_ID}/provenance":
            return httpx.Response(200, json={"render_id": RENDER_ID, "avatar_id": AVATAR_ID, "ai_generated": True})
        if req.method == "GET" and p == f"/v1/self-avatars/{AVATAR_ID}/renders/{RENDER_ID}/artifacts/output.mp4":
            return httpx.Response(200, content=b"FAKE_MP4_BYTES", headers={"Content-Type": "video/mp4"})
        if req.method == "DELETE" and p == f"/v1/self-avatars/{AVATAR_ID}/renders/{RENDER_ID}":
            return httpx.Response(
                200,
                json={"deleted": True, "avatar_id": AVATAR_ID, "render_id": RENDER_ID, "files_removed": 5},
            )
        if req.method == "DELETE" and p == f"/v1/self-avatars/{AVATAR_ID}":
            return httpx.Response(
                200,
                json={
                    "deleted": True,
                    "avatar_id": AVATAR_ID,
                    "renders_removed": 1,
                    "files_removed": 8,
                    "source_video_purged": True,
                    "consent_recording_purged": True,
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    _mock_client(monkeypatch, handler)

    # 1. consent-template
    assert cli.main(["self-avatars", "consent-template", "--json"]) == 0
    assert _single_json(capsys.readouterr().out)["self_only"] is True

    # 2. create
    vid = tmp_path / "me.mp4"
    vid.write_bytes(b"fake-video-bytes")
    wav = tmp_path / "consent.wav"
    wav.write_bytes(b"fake-wav-bytes")
    rc = cli.main(
        [
            "self-avatars",
            "create",
            "--name",
            "Alex Studio Self",
            "--account-holder",
            "Alex Rivera",
            "--video",
            str(vid),
            "--consent-recording",
            str(wav),
            "--confirm-self",
            "--spoken-statement",
            "I, Alex Rivera, consent to creating an AI avatar of myself.",
            "--rights-confirmation",
            "I own this recording and my likeness.",
            "--json",
        ]
    )
    assert rc == 0
    assert _single_json(capsys.readouterr().out)["id"] == AVATAR_ID

    # 3. list
    assert cli.main(["self-avatars", "list", "--json"]) == 0
    assert _single_json(capsys.readouterr().out)[0]["id"] == AVATAR_ID

    # 4. show
    assert cli.main(["self-avatars", "show", AVATAR_ID, "--json"]) == 0
    assert _single_json(capsys.readouterr().out)["id"] == AVATAR_ID

    # 5. update
    assert cli.main(["self-avatars", "update", AVATAR_ID, "--name", "Renamed Self", "--json"]) == 0
    assert _single_json(capsys.readouterr().out)["name"] == "Renamed Self"

    # 6. consent
    assert cli.main(["self-avatars", "consent", AVATAR_ID, "--json"]) == 0
    assert _single_json(capsys.readouterr().out)["avatar_id"] == AVATAR_ID

    # 7. media download
    portrait_out = tmp_path / "portrait.png"
    assert (
        cli.main(["self-avatars", "media", AVATAR_ID, "portrait.png", "-o", str(portrait_out), "--yes", "--json"]) == 0
    )
    assert _single_json(capsys.readouterr().out)["kind"] == "portrait.png"
    assert portrait_out.read_bytes().startswith(b"\x89PNG")

    # 8. render (with immediate -o download)
    mp4_out = tmp_path / "out.mp4"
    rc = cli.main(
        [
            "self-avatars",
            "render",
            AVATAR_ID,
            "--title",
            "Weekly Update",
            "--script",
            "Hello from my custom self avatar.",
            "-o",
            str(mp4_out),
            "--yes",
            "--json",
        ]
    )
    assert rc == 0
    r_doc = _single_json(capsys.readouterr().out)
    assert r_doc["id"] == RENDER_ID and r_doc["downloaded_to"] == str(mp4_out)
    assert mp4_out.read_bytes() == b"FAKE_MP4_BYTES"

    # 9. renders list
    assert cli.main(["self-avatars", "renders", AVATAR_ID, "--json"]) == 0
    assert _single_json(capsys.readouterr().out)[0]["id"] == RENDER_ID

    # 10. render-show
    assert cli.main(["self-avatars", "render-show", AVATAR_ID, RENDER_ID, "--json"]) == 0
    assert _single_json(capsys.readouterr().out)["id"] == RENDER_ID

    # 11. provenance
    assert cli.main(["self-avatars", "provenance", AVATAR_ID, RENDER_ID, "--json"]) == 0
    assert _single_json(capsys.readouterr().out)["ai_generated"] is True

    # 12. download artifact
    dl_out = tmp_path / "dl.mp4"
    assert (
        cli.main(["self-avatars", "download", AVATAR_ID, RENDER_ID, "output.mp4", "-o", str(dl_out), "--yes", "--json"])
        == 0
    )
    assert _single_json(capsys.readouterr().out)["artifact"] == "output.mp4"
    assert dl_out.read_bytes() == b"FAKE_MP4_BYTES"

    # 13. render-delete
    assert cli.main(["self-avatars", "render-delete", AVATAR_ID, RENDER_ID, "--yes", "--json"]) == 0
    assert _single_json(capsys.readouterr().out)["deleted"] is True

    # 14. delete avatar
    assert cli.main(["self-avatars", "delete", AVATAR_ID, "--yes", "--json"]) == 0
    del_doc = _single_json(capsys.readouterr().out)
    assert del_doc["deleted"] is True and del_doc["consent_recording_purged"] is True


def test_self_avatars_cli_error_exit_codes(monkeypatch, capsys, tmp_path: Path):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/404"):
            return httpx.Response(404, json={"detail": "self-avatar not found"})
        return httpx.Response(422, json={"detail": "recorded consent statement required"})

    _mock_client(monkeypatch, handler)

    # HTTP 404 -> semantic exit code 4
    rc = cli.main(["self-avatars", "show", "404", "--json"])
    assert rc == 4
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    err_doc = json.loads(err_lines[-1])
    assert err_doc["status"] == 404

    # Missing --confirm-self fails locally before HTTP with non-zero exit code
    vid = tmp_path / "me.mp4"
    vid.write_bytes(b"v")
    wav = tmp_path / "c.wav"
    wav.write_bytes(b"w")
    rc = cli.main(
        [
            "self-avatars",
            "create",
            "--name",
            "Missing Confirm",
            "--account-holder",
            "Alex Rivera",
            "--video",
            str(vid),
            "--consent-recording",
            str(wav),
            "--spoken-statement",
            "I consent to my own avatar.",
            "--rights-confirmation",
            "I own this video recording.",
            "--json",
        ]
    )
    assert rc != 0
    assert "confirm-self" in capsys.readouterr().err
