"""Unit tests for `video-studio characters` and `video-studio photo-effects` CLI groups (VS-10-008)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

CHAR_ID = "11111111-1111-4111-8111-111111111111"
CLIP_ID = "22222222-2222-4222-8222-222222222222"
JOB_ID = "33333333-3333-4333-8333-333333333333"

SAMPLE_CHAR: dict[str, Any] = {
    "id": CHAR_ID,
    "name": "Captain Bobbin",
    "slug": "captain-bobbin",
    "kind": "rig",
    "description": "Friendly host",
    "appearance_notes": "Yellow jacket",
    "rig_id": "bobbin",
    "doodle_sheet": None,
    "default_voice": "en_US-lessac-medium",
    "depicts_real_person": False,
    "consent_attestation": None,
    "rights_basis": "original",
    "training_status": "ready",
    "training_version": 1,
    "identity_hash": "a" * 64,
    "pose_sheet_sha256": "b" * 64,
    "pose_sheet_size_bytes": 12345,
    "references": [],
    "reference_count": 0,
    "jobs_used_count": 2,
    "recent_job_ids": [JOB_ID],
    "storage_bytes": 54321,
    "trained_at": "2026-12-13T10:00:00Z",
    "created_at": "2026-12-13T09:00:00Z",
    "updated_at": "2026-12-13T10:00:00Z",
}

SAMPLE_CLIP: dict[str, Any] = {
    "id": CLIP_ID,
    "effect": "parallax_drift",
    "motion": "parallax",
    "aspect": "vertical",
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "duration_ms": 3000,
    "caption_text": "Motion preview",
    "character_id": CHAR_ID,
    "source_media_id": None,
    "source_sha256": "c" * 64,
    "output_sha256": "d" * 64,
    "output_size_bytes": 98765,
    "depicts_real_person": False,
    "consent_attestation": None,
    "rights_basis": "original",
    "verify": {"width": 1080, "height": 1920, "duration_ms": 3000},
    "provenance": {"generator": "video-studio:photo-effects"},
    "created_at": "2026-12-13T10:05:00Z",
}


def _install_mock_http(monkeypatch: pytest.MonkeyPatch, handler):
    real_init = Client.__init__
    transport = httpx.MockTransport(handler)

    def _patched_init(self, cfg: ClientConfig, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setenv("VS_API_URL", "http://mock.test")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    try:
        rc = cli.main(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_characters_cli_commands_and_json_purity(monkeypatch, capsys, tmp_path: Path):
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        p = request.url.path
        if request.method == "GET" and p == "/v1/characters/rigs":
            return httpx.Response(
                200,
                json=[
                    {"rig_id": "bobbin", "version": 1, "parts": ["body", "head", "arm_l"], "rights_basis": "original"}
                ],
            )
        if request.method == "GET" and p == "/v1/characters":
            return httpx.Response(200, json=[SAMPLE_CHAR])
        if request.method == "GET" and p == f"/v1/characters/{CHAR_ID}":
            return httpx.Response(200, json=SAMPLE_CHAR)
        if request.method == "POST" and p == "/v1/characters":
            return httpx.Response(201, json=SAMPLE_CHAR)
        if request.method == "PATCH" and p == f"/v1/characters/{CHAR_ID}":
            return httpx.Response(200, json={**SAMPLE_CHAR, "name": "Bobbin v2"})
        if request.method == "PUT" and p == f"/v1/characters/{CHAR_ID}/references":
            return httpx.Response(200, json={**SAMPLE_CHAR, "reference_count": 1})
        if request.method == "PUT" and p == f"/v1/characters/{CHAR_ID}/rig":
            return httpx.Response(200, json={**SAMPLE_CHAR, "rig_id": "custom"})
        if request.method == "POST" and p == f"/v1/characters/{CHAR_ID}/train":
            return httpx.Response(200, json={"character": SAMPLE_CHAR, "retrained": True})
        if request.method == "GET" and p == f"/v1/characters/{CHAR_ID}/pose-sheet":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nFAKEPNG", headers={"content-type": "image/png"})
        if request.method == "POST" and p == "/v1/jobs":
            body = json.loads(request.content.decode())
            assert body["character_id"] == CHAR_ID
            return httpx.Response(202, json={"id": JOB_ID, "status": "queued", "topic": body["topic"]})
        if request.method == "DELETE" and p == f"/v1/characters/{CHAR_ID}":
            return httpx.Response(200, json={"deleted": True, "id": CHAR_ID})
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler)

    rc, out, _ = _run(["characters", "rigs", "--json"], capsys)
    assert rc == 0 and json.loads(out)[0]["rig_id"] == "bobbin"

    rc, out, _ = _run(["characters", "list", "--json"], capsys)
    assert rc == 0 and json.loads(out)[0]["id"] == CHAR_ID

    rc, out, _ = _run(["characters", "show", CHAR_ID, "--json"], capsys)
    assert rc == 0 and json.loads(out)["identity_hash"] == "a" * 64

    ref_file = tmp_path / "ref.png"
    ref_file.write_bytes(b"\x89PNG\r\n\x1a\nDATA")
    rc, out, _ = _run(
        ["characters", "create", "Captain Bobbin", "--kind", "rig", "--rig-id", "bobbin", "--train", "--json"], capsys
    )
    assert rc == 0 and json.loads(out)["id"] == CHAR_ID

    rc, out, _ = _run(["characters", "update", CHAR_ID, "--name", "Bobbin v2", "--json"], capsys)
    assert rc == 0 and json.loads(out)["name"] == "Bobbin v2"

    rc, out, _ = _run(["characters", "add-reference", CHAR_ID, str(ref_file), "--label", "front", "--json"], capsys)
    assert rc == 0 and json.loads(out)["reference_count"] == 1

    svg_file = tmp_path / "character.svg"
    svg_file.write_text("<svg viewBox='0 0 100 100'/>", encoding="utf-8")
    manifest_file = tmp_path / "rig.json"
    manifest_file.write_text('{"character_id": "custom"}', encoding="utf-8")
    rc, out, _ = _run(
        ["characters", "set-rig", CHAR_ID, "--svg", str(svg_file), "--manifest", str(manifest_file), "--json"], capsys
    )
    assert rc == 0 and json.loads(out)["rig_id"] == "custom"

    rc, out, _ = _run(["characters", "train", CHAR_ID, "--json"], capsys)
    assert rc == 0 and json.loads(out)["retrained"] is True

    sheet_out = tmp_path / "sheet.png"
    rc, out, _ = _run(["characters", "pose-sheet", CHAR_ID, "-o", str(sheet_out), "--json"], capsys)
    assert rc == 0 and sheet_out.is_file() and json.loads(out)["character_id"] == CHAR_ID

    rc, out, _ = _run(["characters", "render-job", CHAR_ID, "How stars shine", "--json"], capsys)
    assert rc == 0 and json.loads(out)["id"] == JOB_ID

    rc, out, _ = _run(["characters", "delete", CHAR_ID, "--yes", "--json"], capsys)
    assert rc == 0 and json.loads(out)["deleted"] is True


def test_photo_effects_cli_commands_and_errors(monkeypatch, capsys, tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if request.method == "GET" and p == "/v1/photo-effects/presets":
            return httpx.Response(
                200,
                json=[{"id": "parallax_drift", "motion": "parallax", "look": "cinematic", "description": "2.5D drift"}],
            )
        if request.method == "POST" and p in ("/v1/photo-effects", "/v1/photo-effects/upload"):
            return httpx.Response(201, json=SAMPLE_CLIP)
        if request.method == "GET" and p == "/v1/photo-effects":
            return httpx.Response(200, json=[SAMPLE_CLIP])
        if request.method == "GET" and p == f"/v1/photo-effects/{CLIP_ID}":
            return httpx.Response(200, json=SAMPLE_CLIP)
        if request.method == "GET" and p == f"/v1/photo-effects/{CLIP_ID}/files/output.mp4":
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42", headers={"content-type": "video/mp4"})
        if request.method == "DELETE" and p == f"/v1/photo-effects/{CLIP_ID}":
            return httpx.Response(200, json={"deleted": True, "id": CLIP_ID})
        return httpx.Response(404, json={"detail": "photo-effect clip not found"})

    _install_mock_http(monkeypatch, handler)

    rc, out, _ = _run(["photo-effects", "presets", "--json"], capsys)
    assert rc == 0 and json.loads(out)[0]["id"] == "parallax_drift"

    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nIMG")
    dl_mp4 = tmp_path / "clip.mp4"
    rc, out, _ = _run(
        [
            "photo-effects",
            "create",
            "--image",
            str(img),
            "--effect",
            "parallax_drift",
            "--consent-who",
            "Jane",
            "--consent-when",
            "2026-12-13T10:00:00Z",
            "--consent-scope",
            "Demo",
            "--download",
            str(dl_mp4),
            "--json",
        ],
        capsys,
    )
    assert rc == 0 and json.loads(out)["id"] == CLIP_ID and dl_mp4.is_file()

    rc, out, _ = _run(["photo-effects", "create", "--character-id", CHAR_ID, "--effect", "noir_push", "--json"], capsys)
    assert rc == 0 and json.loads(out)["id"] == CLIP_ID

    rc, out, _ = _run(["photo-effects", "list", "--json"], capsys)
    assert rc == 0 and len(json.loads(out)) == 1

    rc, out, _ = _run(["photo-effects", "show", CLIP_ID, "--json"], capsys)
    assert rc == 0 and json.loads(out)["motion"] == "parallax"

    out_path = tmp_path / "out.mp4"
    rc, out, _ = _run(["photo-effects", "download", CLIP_ID, "-o", str(out_path), "--json"], capsys)
    assert rc == 0 and out_path.is_file()

    rc, out, _ = _run(["photo-effects", "delete", CLIP_ID, "--yes", "--json"], capsys)
    assert rc == 0 and json.loads(out)["deleted"] is True

    # Negative: missing source flags -> non-zero exit
    rc, _out, _err = _run(["photo-effects", "create", "--json"], capsys)
    assert rc != cli_output.EXIT_OK

    # Negative: HTTP 404 -> non-zero exit
    rc, _out, _err = _run(["photo-effects", "show", "99999999-9999-4999-8999-999999999999", "--json"], capsys)
    assert rc != cli_output.EXIT_OK
