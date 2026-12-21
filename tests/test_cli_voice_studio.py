"""CLI and HTTP client tests for `video-studio voice-studio` (VS-10-006)."""

from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
from rich.console import Console

from video_studio import cli
from video_studio.client import Client, ClientConfig

VOICE_ID = str(uuid.UUID("11111111-1111-4111-8111-111111111111"))
SAMPLE_ID = str(uuid.UUID("22222222-2222-4222-8222-222222222222"))
CONSENT_ID = str(uuid.UUID("33333333-3333-4333-8333-333333333333"))
RUN_ID = str(uuid.UUID("44444444-4444-4444-8444-444444444444"))


def _voice_payload(kind: str = "cloned", name: str = "Alex Voice") -> dict[str, Any]:
    return {
        "id": VOICE_ID,
        "voice_id": f"custom:{VOICE_ID}",
        "kind": kind,
        "name": name,
        "description": "Account holder voice",
        "language": "en-us",
        "model_id": "openvoice-v2" if kind == "cloned" else "kokoro-design",
        "model_license": "MIT" if kind == "cloned" else "Apache-2.0",
        "commercial_use_permitted": True,
        "tenant_private": True,
        "voicebox_profile_id": None,
        "sample_upload_id": SAMPLE_ID if kind == "cloned" else None,
        "sample_sha256": "a" * 64 if kind == "cloned" else None,
        "sample_duration_ms": 2400 if kind == "cloned" else None,
        "consent_recording_upload_id": CONSENT_ID if kind == "cloned" else None,
        "consent_phrase_id": "vc-consent-0123456789abcdef" if kind == "cloned" else None,
        "consent_attestation": {"attested": True, "is_account_holder": True} if kind == "cloned" else None,
        "consent_attestation_sha256": "b" * 64 if kind == "cloned" else None,
        "design_spec": {"pitch_semitones": 0.5, "pace": 1.0, "warmth": 0.6},
        "watermark_id": "wm_0123456789abcdef01234567",
        "preview_url": f"/v1/voice-studio/voices/{VOICE_ID}/preview",
        "provenance": {"ai_generated": True, "license": "MIT"},
        "created_at": "2026-12-13T00:00:00Z",
        "updated_at": "2026-12-13T00:00:00Z",
    }


def _change_payload() -> dict[str, Any]:
    return {
        "id": RUN_ID,
        "source_upload_id": SAMPLE_ID,
        "target_voice_id": f"custom:{VOICE_ID}",
        "model_id": "openvoice-v2",
        "model_license": "MIT",
        "source_kind": "audio",
        "output_format": "wav",
        "output_sha256": "c" * 64,
        "duration_ms": 1800,
        "watermark_id": "wm_fedcba9876543210fedcba98",
        "output_url": f"/v1/voice-studio/changes/{RUN_ID}/output",
        "consent_attestation": {"attested": True},
        "provenance": {"ai_generated": True},
        "created_at": "2026-12-13T00:00:00Z",
    }


def _mock_client(handler) -> Client:
    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler))
    return Client(ClientConfig("http://api.test", "test-key"), http=http)


def _run_cli(monkeypatch, capsys, client: Client, argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: Console(no_color=True, width=120))
    rc = cli.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli_voice_studio_all_commands_json_and_human(monkeypatch, capsys, tmp_path: Path) -> None:
    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, request.url.path, body))
        path = request.url.path
        if path == "/v1/voice-studio/models":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "id": "openvoice-v2",
                            "name": "MyShell OpenVoice v2",
                            "capabilities": ["clone", "change"],
                            "license": "MIT",
                            "commercial_use": True,
                            "upstream": "https://github.com/myshell-ai/OpenVoice",
                            "provider": "openvoice",
                            "notes": "MIT",
                        }
                    ],
                    "blocked_non_commercial_models": {"xtts-v2": "CPML"},
                },
            )
        if path == "/v1/voice-studio/consent-phrase":
            return httpx.Response(
                200,
                json={
                    "phrase_id": "vc-consent-0123456789abcdef",
                    "phrase_text": (
                        "I, Alex Rivera, am the account holder and I authorize Video Studio "
                        "to clone my voice for my private workspace."
                    ),
                    "speaker_name": "Alex Rivera",
                    "policy": "Self-only cloning",
                    "min_recording_ms": 1000,
                    "max_recording_ms": 60000,
                },
            )
        if path == "/v1/voice-studio/voices":
            return httpx.Response(200, json=[_voice_payload()])
        if path == "/v1/voice-studio/voices/clone":
            return httpx.Response(201, json=_voice_payload("cloned", "Alex Voice"))
        if path == "/v1/voice-studio/voices/design":
            return httpx.Response(201, json=_voice_payload("designed", "Warm Narrator"))
        if path == f"/v1/voice-studio/voices/{VOICE_ID}":
            if request.method == "DELETE":
                return httpx.Response(204)
            if request.method == "PATCH":
                return httpx.Response(200, json=_voice_payload("cloned", body.get("name", "Alex Voice")))
            return httpx.Response(200, json=_voice_payload())
        if path == f"/v1/voice-studio/voices/{VOICE_ID}/preview":
            return httpx.Response(200, content=b"RIFF\x24\x00\x00\x00WAVEfmt ")
        if path == f"/v1/voice-studio/voices/{VOICE_ID}/synthesize":
            return httpx.Response(
                200,
                json={
                    "voice_id": f"custom:{VOICE_ID}",
                    "duration_ms": 1100,
                    "size_bytes": 16,
                    "sha256": "d" * 64,
                    "watermark_id": "wm_0123456789abcdef01234567",
                    "model_id": "openvoice-v2",
                    "model_license": "MIT",
                    "ai_generated": True,
                    "provenance": {"ai_generated": True},
                    "audio_base64": base64.b64encode(b"RIFF\x24\x00\x00\x00WAVEfmt ").decode("ascii"),
                },
            )
        if path == "/v1/voice-studio/change":
            return httpx.Response(201, json=_change_payload())
        if path == "/v1/voice-studio/changes":
            return httpx.Response(200, json=[_change_payload()])
        if path == f"/v1/voice-studio/changes/{RUN_ID}":
            if request.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(200, json=_change_payload())
        if path == f"/v1/voice-studio/changes/{RUN_ID}/output":
            return httpx.Response(200, content=b"RIFF\x24\x00\x00\x00WAVEfmt ")
        return httpx.Response(404, json={"detail": "not found"})

    client = _mock_client(handler)

    # models
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "models", "--capability", "clone", "--json"])
    assert rc == 0 and json.loads(out)["models"][0]["id"] == "openvoice-v2"
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "models"])
    assert rc == 0 and "openvoice-v2" in out

    # consent-phrase
    rc, out, _ = _run_cli(
        monkeypatch, capsys, client, ["voice-studio", "consent-phrase", "--speaker-name", "Alex Rivera", "--json"]
    )
    assert rc == 0 and json.loads(out)["phrase_id"] == "vc-consent-0123456789abcdef"

    # clone
    rc, out, _ = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "voice-studio",
            "clone",
            "Alex Voice",
            "--sample-upload-id",
            SAMPLE_ID,
            "--consent-upload-id",
            CONSENT_ID,
            "--consent-phrase-id",
            "vc-consent-0123456789abcdef",
            "--speaker-name",
            "Alex Rivera",
            "--rights-holder",
            "Alex Rivera",
            "--recorded-transcript",
            (
                "I, Alex Rivera, am the account holder and I authorize Video Studio "
                "to clone my voice for my private workspace."
            ),
            "--statement",
            "I am the account holder and authorize cloning my voice.",
            "--account-holder",
            "--json",
        ],
    )
    assert rc == 0 and json.loads(out)["kind"] == "cloned"
    assert seen[-1][2]["consent_attestation"]["is_account_holder"] is True

    # design
    rc, out, _ = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "voice-studio",
            "design",
            "Warm Narrator",
            "--description",
            "Warm calm British female narrator",
            "--gender",
            "female",
            "--pitch",
            "1.5",
            "--json",
        ],
    )
    assert rc == 0 and json.loads(out)["kind"] == "designed"

    # list & show & update
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "list", "--json"])
    assert rc == 0 and len(json.loads(out)) == 1
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "show", VOICE_ID, "--json"])
    assert rc == 0 and json.loads(out)["id"] == VOICE_ID
    rc, out, _ = _run_cli(
        monkeypatch, capsys, client, ["voice-studio", "update", VOICE_ID, "--name", "Renamed", "--json"]
    )
    assert rc == 0 and json.loads(out)["name"] == "Renamed"

    # preview & synthesize (saving WAV)
    prev_out = tmp_path / "preview.wav"
    rc, out, _ = _run_cli(
        monkeypatch, capsys, client, ["voice-studio", "preview", VOICE_ID, "-o", str(prev_out), "--json"]
    )
    assert rc == 0 and prev_out.is_file() and json.loads(out)["size_bytes"] > 0

    synth_out = tmp_path / "speech.wav"
    rc, out, _ = _run_cli(
        monkeypatch,
        capsys,
        client,
        ["voice-studio", "synthesize", VOICE_ID, "--text", "Hello world", "-o", str(synth_out), "--json"],
    )
    assert rc == 0 and synth_out.is_file() and json.loads(out)["path"] == str(synth_out)

    # change, changes, change-show, change-download, change-delete
    rc, out, _ = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "voice-studio",
            "change",
            "--source-upload-id",
            SAMPLE_ID,
            "--target-voice",
            f"custom:{VOICE_ID}",
            "--speaker-name",
            "Alex Rivera",
            "--rights-holder",
            "Alex Rivera",
            "--statement",
            "I hold voice rights and consent to convert this recording.",
            "--json",
        ],
    )
    assert rc == 0 and json.loads(out)["id"] == RUN_ID

    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "changes", "--json"])
    assert rc == 0 and len(json.loads(out)) == 1
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "change-show", RUN_ID, "--json"])
    assert rc == 0 and json.loads(out)["id"] == RUN_ID

    dl_out = tmp_path / "converted.wav"
    rc, out, _ = _run_cli(
        monkeypatch, capsys, client, ["voice-studio", "change-download", RUN_ID, "-o", str(dl_out), "--json"]
    )
    assert rc == 0 and dl_out.is_file()

    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "change-delete", RUN_ID, "--yes", "--json"])
    assert rc == 0 and json.loads(out)["deleted"] is True

    # delete voice with --yes
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["voice-studio", "delete", VOICE_ID, "--yes", "--json"])
    assert rc == 0 and json.loads(out)["deleted"] is True


def test_cli_voice_studio_errors_and_non_interactive_guards(monkeypatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/missing"):
            return httpx.Response(404, json={"detail": "custom voice not found"})
        if request.url.path == "/v1/voice-studio/voices/design":
            return httpx.Response(422, json={"detail": "impersonation of public figures is prohibited"})
        return httpx.Response(200, json={})

    client = _mock_client(handler)

    # 404 maps to semantic exit code 4
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["voice-studio", "show", "missing", "--json"])
    assert rc == 4
    assert out == ""
    err_doc = json.loads(err.strip().splitlines()[-1])
    assert err_doc["status"] == 404

    # 422 maps to semantic exit code 7
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        ["voice-studio", "design", "Bad", "--description", "Impersonate Morgan Freeman", "--json"],
    )
    assert rc == 7
    assert out == ""
    err_doc = json.loads(err.strip().splitlines()[-1])
    assert err_doc["status"] == 422

    # Non-interactive delete without --yes refuses without prompting (non-zero)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["voice-studio", "delete", VOICE_ID, "--no-input", "--json"])
    assert rc != 0
    assert out == ""
    assert "without --yes" in err

    # Empty update fails non-zero
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["voice-studio", "update", VOICE_ID, "--json"])
    assert rc != 0
    assert out == ""
